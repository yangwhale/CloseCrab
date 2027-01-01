# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""App 通道：收 App 的附件和 `cc.post`、把附件发回 App。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.AppChannel.__init__` 里初始化（docs/architecture.md 3.3.3）。
"""

from __future__ import annotations
import asyncio
import threading
import json as _json
import logging
import os
import time
from typing import Optional

from ...app import attention as app_attention, chat_shadow as app_chat_shadow, files as app_files, quote as app_quote
from ...voice import livekit_out
from ...voice.livekit_out import _app_identities
from . import publish
from .protocol import (
    _CHAT_DEDUP_TTL, _hkt_now, _post_content, post_ack,
)
from .publish import (
    _mark_queued, _publish_line_quote, _seg_id,
)

log = logging.getLogger("closecrab.channels.livekit")


class FilesInMixin:

    def _on_file_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        self._spawn(self._deliver_file_up(reader, participant_identity))

    # ── 图片和文件：App → bot（`cc.file.up` ＋ `cc.post`） ─────────────────────

    def _ack_file(self, sender: str, att_id: str, status: str, size: Optional[int] = None) -> None:
        """【任意线程】`cc.file.ack` 只发给发送方（reliable）。没连上就算了 —— App 等不到回执照样发 cc.post。"""
        payload = app_files.ack_payload(att_id, status, size)

        async def _do(room) -> None:  # noqa: ANN001
            try:
                await room.local_participant.publish_data(
                    payload, reliable=True, topic=app_files.ACK_TOPIC, destination_identities=[sender])
            except Exception as e:  # noqa: BLE001
                log.warning("cc.file.ack 发送失败 %s: %s", att_id, e)

        livekit_out.run_in_room(_do)

    async def _deliver_file_up(self, reader, sender: str) -> str:  # noqa: ANN001
        """读完一个 `cc.file.up` 字节流，落进附件仓库并回执。返回 ack 状态（测试用）。

        跟 `cc.voice` 同一套习惯：**先读完再判**（超上限、发送方不对也读完，只是不写盘），
        发送方精确匹配 App identity，流 id ＝ att id；同一个 id 已经在仓库里 ⇒ 直接回 ok（重传幂等）。"""
        info = getattr(reader, "info", None)
        att_id = str(getattr(info, "stream_id", "") or "")
        attrs = dict(getattr(info, "attributes", None) or {})
        ok_sender = publish._app_sender_ok(sender)
        existing = app_files.find_meta(att_id) if (ok_sender and app_files.valid_id(att_id)) else None
        up = None
        if ok_sender and existing is None and app_files.valid_id(att_id):
            up = app_files.Upload(att_id, str(getattr(info, "name", "") or ""),
                                  str(getattr(info, "mime_type", "") or ""), attrs.get("kind", "file"))
        try:
            async for chunk in reader:
                if up is not None:
                    up.write(chunk)
        except Exception as e:      # noqa: BLE001
            log.warning("读 App 附件流失败 (from=%s id=%s): %s", sender, att_id[:16], e)
            if up is not None:
                up.abort()
            status = "failed"
            self._note_upload(att_id, status)
            if ok_sender and att_id:
                self._ack_file(sender, att_id, status)
            return status

        if not ok_sender:
            log.debug("cc.file.up 丢弃：发送方 %r 不是 app 用户", sender)
            status, meta = "bad_sender", None
        elif not app_files.valid_id(att_id):
            log.warning("cc.file.up 丢弃：流 id 不合法 %r", att_id[:70])
            status, meta = "failed", None
        elif existing is not None:
            status, meta = "ok", existing
            log.info("App 附件重传，已有同 id 的，直接回 ok: %s", att_id)
        elif app_files.room_name() is None:
            up.abort()
            log.warning("收到 App 附件但附件仓库没配置（没连上房间？），丢弃 %s", att_id)
            status, meta = "failed", None
        else:
            status, meta = await asyncio.get_running_loop().run_in_executor(None, up.finish)
            if status == "too_big":
                log.warning("App 附件 %s 超过上限（%d 字节，kind=%s），丢弃", att_id, up.size, up.kind)
            elif status == "ok" and meta:
                log.info("App 附件已收 %s: %s %s %d KB", att_id, meta["kind"], meta["name"], meta["size"] // 1024)
        self._note_upload(att_id, status)
        if att_id:
            self._ack_file(sender, att_id, status, (meta or {}).get("size"))
        return status

    def _note_upload(self, att_id: str, status: str) -> None:
        now = time.monotonic()
        for k in [k for k, (_s, t) in self._upload_status.items() if now - t > _CHAT_DEDUP_TTL]:
            del self._upload_status[k]
        if att_id:
            self._upload_status[att_id] = (status, now)

    @staticmethod
    def parse_post(payload) -> tuple[Optional[dict], str]:  # noqa: ANN001
        """`cc.post` 入参校验：返回 `(请求, 错误)`，错误空串 ＝ 合法。"""
        try:
            req = _json.loads(payload or "{}")
        except Exception:  # noqa: BLE001
            log.debug("cc.post 入参不是合法 JSON", exc_info=True)
            return None, "bad_request"
        if not isinstance(req, dict):
            return None, "bad_request"
        cid = req.get("cid")
        atts = req.get("atts") or []
        text = req.get("text") or ""
        if not app_files.valid_id(cid) or not isinstance(atts, list) or not isinstance(text, str):
            return None, "bad_request"
        if any(not app_files.valid_id(a) for a in atts):
            return None, "bad_request"
        ids = list(dict.fromkeys(atts))          # 去重、保序
        if len(ids) > app_files.MAX_ATTS:
            return None, "too_many"
        text = text.strip()
        if len(text) > app_files.TEXT_MAX_CHARS:
            return None, "bad_request"
        if not text and not ids:
            return None, "bad_request"
        quote = None
        if req.get("quote") is not None:
            # 引用不合法不拒整条：正文照发，只是不带引用（App 那边气泡上照样画着引用）
            quote = app_quote.parse_quote(req.get("quote"))
            if quote is None:
                log.warning("cc.post cid=%s 的引用不合法，忽略", cid)
        return {"cid": cid, "atts": ids, "text": text, "quote": quote}, ""

    async def _rpc_post(self, data) -> str:  # noqa: ANN001
        """RPC `cc.post`：「这几个附件 ＋ 这段字是一条消息」。等附件到齐（最多 30 秒）后合成一条交给 BotCore。

        回包：`{"ok":true,"id":"cca-<cid>"}` / `{"ok":false,"error":"missing","ids":[…]}` /
        `"too_many"` / `"not_ready"` / `"bad_request"`。同一个 cid 再来（App 重试）⇒ 成功过的原样回 ok、
        不再交第二遍；`missing` 不记账（App 补传后用同一个 cid 再发）。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        req, err = self.parse_post(getattr(data, "payload", ""))
        if err or not publish._app_sender_ok(caller):
            return app_files.dumps({"ok": False, "error": err or "bad_request"})
        app_attention.note("cc.post", caller)   # 发消息本身就是「用户在关注」（手机闲置计时复位，`app_attention`）
        cid = req["cid"]
        now = time.monotonic()
        for k in [k for k, (_f, t) in self._posts.items() if now - t > _CHAT_DEDUP_TTL]:
            del self._posts[k]
        prev = self._posts.get(cid)
        if prev is not None:
            return await asyncio.shield(prev[0])
        fut = asyncio.get_running_loop().create_future()
        self._posts[cid] = (fut, now)
        try:
            resp = await self._do_post(req, caller)
        except Exception:  # noqa: BLE001
            log.exception("cc.post 处理异常 cid=%s", cid)
            resp = app_files.dumps({"ok": False, "error": "not_ready"})
        if '"ok":true' not in resp:
            self._posts.pop(cid, None)           # 失败不记账，App 重试会重新处理
        fut.set_result(resp)
        return resp

    async def _do_post(self, req: dict, caller: str) -> str:
        cid, ids, text = req["cid"], req["atts"], req["text"]
        if self._core_loop() is None:
            return app_files.dumps({"ok": False, "error": "not_ready"})
        metas, missing = await self._await_atts(ids, app_files.POST_WAIT)
        if missing:
            log.warning("cc.post cid=%s 缺附件 %s", cid, missing)
            return app_files.dumps({"ok": False, "error": "missing", "ids": missing})
        ordered = [metas[i] for i in ids]
        atts = [app_files.public_att(m) for m in ordered]
        native_av = self._native_av()
        lines = [app_files.attached_line(m, native_av=native_av) for m in ordered]
        qblock, qprev = self._quote_parts(req.get("quote"), text)
        content = _post_content(text, lines, app_files.header_suffix(atts), _hkt_now(), qblock)
        display = app_files.human_text(atts, text)
        seg = f"cca-{cid}"
        # 先记影子、再交 bot（S8 第①步的内存那一半）：回包要带这一行的 oseq / trev / ts（S2）。
        # 影子的 text 只放正文（不拼引用）：引用丢了只是少一块显示，正文里不会混进 `>`（设计 §6）
        row = app_chat_shadow.record(seg, "user", "app", display, atts=atts, quote=qprev, state="received")
        _mark_queued(seg, self._core)
        self._remember_resubmit(seg, lambda: self._submit_post(content, display, atts, qprev, seg))
        if self._post(self._submit_post(content, display, atts, qprev, seg), "App 消息") is None:
            app_chat_shadow.set_state(seg, "failed")
            return app_files.dumps({"ok": False, "error": "not_ready"})
        self._publish_post_to_others(display, seg, atts, caller, qprev)
        log.info("App 消息 (cc.post) → bot (from=…%s): %d 个附件，%d 字%s", caller[-8:], len(atts), len(text),
                 f"，引用 {qprev['kind']} {qprev['id']}" if qprev else "")
        return app_files.dumps(post_ack(seg, row))

    async def _await_atts(self, ids: list, wait: float, *, stop_on_failed: bool = True) -> tuple[dict, list]:
        """等这几个附件落进仓库，最多 `wait` 秒。返回 `(id → meta, 还缺的 id)`。
        `stop_on_failed`：有一个已经明确失败（too_big / failed / bad_sender）就不再等 —— `cc.post` 要据此马上回 missing；
        带附件的语音传 False：`failed`（读流断了）App 会重传，接着等；只有缺的全是重传也没用的（too_big / bad_sender）才提前收手。
        `cc.post`（livekit loop）和带附件的语音（BotCore 的 loop）都用；只读文件系统和 `_upload_status`。"""
        metas: dict[str, dict] = {}
        deadline = time.monotonic() + wait
        while True:
            for i in ids:
                if i not in metas:
                    m = app_files.find_meta(i)
                    if m is not None:
                        metas[i] = m
            missing = [i for i in ids if i not in metas]
            if not missing or time.monotonic() >= deadline:
                break
            st = [self._upload_status.get(i, ("", 0))[0] for i in missing]
            if stop_on_failed and any(x in ("too_big", "failed", "bad_sender") for x in st):
                break           # 已经明确失败的（too_big / failed）不用等满 30 秒
            if not stop_on_failed and all(x in ("too_big", "bad_sender") for x in st):
                break
            await asyncio.sleep(0.2)
        return metas, missing

    async def _submit_post(self, content: str, display: str, atts: list,
                           quote: Optional[dict] = None, seg: str = "") -> None:
        """【BotCore 的 loop】合成好的那一条 → BotCore（文字、附件、引用是**一条**消息）。"""
        msg = self._make_msg(content, display, voice=False, source="closecrab-app", app_line=seg)
        msg.metadata["attachments"] = list(atts)
        if quote:
            msg.metadata["quote"] = quote     # 结构化引用（预览，无路径）：飞书回显那行「「引用 …」」用
        await self._core.submit_from_channel(msg, self)
        # 「已交给 bot」由 BotCore 拿到每用户锁、开跑那一刻标（`core/app_queue` ＋ `_app_queue_state`）；
        # 这里不再补标 —— 排队时被取消的那条，跑完这一句会把 cancelled 冲成 submitted（12-17 jarvis-lab 实测）。

    def _publish_post_to_others(self, line: str, seg: str, atts: list, sender: str,
                                quote: Optional[dict] = None) -> None:
        """主人在一台设备上用 `cc.post` 发的一条，同步给房间里其他 App：
        `cc.line.quote`（带引用时）→ `cc.line.atts` ＋ `lk.transcription` ＋ 缩略图（带附件时）/ 只有 `lk.transcription`。"""
        async def _do(room) -> None:  # noqa: ANN001
            dest = [i for i in _app_identities(room) if i != sender]
            if not dest:
                return
            if quote:
                await _publish_line_quote(room, seg, quote, dest)
            extra = app_chat_shadow.attrs_for(seg)
            if atts:
                await app_files.publish_atts_line(room, seg, line, atts, dest, extra=extra)
                return
            try:
                await room.local_participant.send_text(
                    line, topic="lk.transcription", destination_identities=dest,
                    attributes={"lk.transcription_final": "true", "lk.segment_id": seg, **extra})
            except Exception as e:  # noqa: BLE001
                log.warning("同步到其他设备的 App 失败 %s: %s", seg, e)

        livekit_out.run_in_room(_do)

    # ── 图片和文件：bot → App（`<send-file>`） ─────────────────────────────────

    def can_send_files(self) -> bool:
        """这个 bot 接了 App（LiveKit 开着、附件仓库有房间）才发得出去。没连上也算：存进仓库和影子，App 回来补拉。"""
        return app_files.room_name() is not None

    async def send_files(self, user_key: str, files: list, defer_line: bool = False) -> list:
        """【BotCore 的 loop】BotCore 剥出来的 `<send-file>`（已过黑名单）：拷进附件仓库、记一行 `ccf-`、推给在线 App。
        `files` 是 `[(绝对路径, 说明[, 指定的 att id]), …]`（指定 id 的是讲课投屏，`<ui-card>` 用 `cc-file://<id>` 引用它）。
        `defer_line=True`（讲课投屏分段：配套的 show 卡要等前一段播完才推，`closecrab/ui/card_timing.py`）：照样先拷进
        仓库（卡片到了 `cc.file.get` 立刻取得到），但 `ccf-` 那一行先不发，等 `release_files` —— 紧挨在卡片前面出。
        返回登记成功的 atts（测试用）。"""
        loop = asyncio.get_running_loop()
        atts = []
        for item in files:
            path, cap = item[0], item[1]
            aid = item[2] if len(item) > 2 and app_files.valid_id(item[2]) else ""
            meta = await loop.run_in_executor(
                None, lambda p=path, c=cap, a=aid: app_files.import_file(p, src="bot", cap=c or "", att_id=a))
            if meta is None:
                log.warning("<send-file> 登记失败: %s", os.path.basename(path))
                continue
            atts.append(app_files.public_att(meta))
        if not atts:
            return []
        if defer_line:
            self._defer_att_lines(atts)
            return atts
        seg = _seg_id("ccf")
        publish._publish_line(app_files.bot_line_text(atts), seg, source="app", atts=atts)
        log.info("<send-file> → App: %s", [a["name"] for a in atts])
        return atts

    def _deferred(self) -> tuple:
        d = self.__dict__.get("_att_defer")
        if d is None:
            d = self.__dict__.setdefault("_att_defer", (threading.Lock(), {}, set()))
        return d          # (锁, att id → 已登记的 att, 已到点但还没登记完的 att id)

    def _defer_att_lines(self, atts: list) -> None:
        lock, parked, early = self._deferred()
        now = []
        with lock:
            for a in atts:
                aid = str(a.get("id") or "")
                if aid in early:
                    early.discard(aid)
                    now.append(a)
                else:
                    parked[aid] = a
        if now:
            self._publish_att_line(now)

    def release_files(self, att_ids: list) -> None:
        """【任意线程】配套的卡片到点了：先发它的附件行（`ccf-`）。还没拷完的，拷完立刻发。"""
        lock, parked, early = self._deferred()
        now = []
        with lock:
            for aid in att_ids or []:
                a = parked.pop(aid, None)
                if a is not None:
                    now.append(a)
                elif aid:
                    early.add(aid)
        if now:
            self._publish_att_line(now)

    @staticmethod
    def _publish_att_line(atts: list) -> None:
        publish._publish_line(app_files.bot_line_text(atts), _seg_id("ccf"), source="app", atts=atts)
        log.info("<send-file> → App（跟着卡片）: %s", [a["name"] for a in atts])
