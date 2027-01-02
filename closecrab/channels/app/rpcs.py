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

"""App 通道：App 调的 RPC：行的取回 / 取消 / 重交、位置、停止、A2UI 卡片、能力声明、表情。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.AppChannel.__init__` 里初始化（docs/architecture.md 3.3.3）。
"""

from __future__ import annotations
import asyncio
import json as _json
import logging
import time

from ...core.types import UnifiedMessage
from ...app import attention as app_attention, chat_shadow as app_chat_shadow, files as app_files, quote as app_quote, react as app_react, card_push as app_ui
from ...app import reply_text
from ...livekit import room as lk_room
from ...core import app_queue
from ...livekit.identity import app_identities
from . import publish
from .protocol import (
    BOOT_ATTR, CONTRACT_VERSION, CONTRACT_VERSION_ATTR, TURN_STOP_TIMEOUT, _BOOT_ID, _GESTURE_ATTR, _GESTURE_LABEL_ATTR, _RESUBMIT_KEEP, _hkt_now, _loc_line, _parse_loc, _say_gesture_confirm,
)
from .publish import (
    _mark_queued, _seg_id,
)

log = logging.getLogger("closecrab.channels.livekit")


class RpcMixin:

    async def _rpc_line_cancel(self, data) -> str:  # noqa: ANN001
        """RPC `cc.line.cancel {id}`：取消一条还在排队的 App 消息（按行 id，不按文字）。

        回包 `{ok:true, status:"cancelled"|"running"|"done"|"unknown"}`：cancelled ＝ 摘掉了、不会交给 bot（影子状态改
        cancelled 并推 `cc.line.state`）；running ＝ 正在处理（App 提示「长按处理中卡片停止」）；done ＝ 已处理完；
        unknown ＝ 不是这次进程收下的（太老 / 服务端重启过）。`{ok:false, error:"bad_request"}`。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("cc.line.cancel 入参不是合法 JSON", exc_info=True)
            req = {}
        line_id = req.get("id") if isinstance(req, dict) else None
        if not publish.is_app_identity(caller) or not isinstance(line_id, str) or not app_files.valid_id(line_id):
            return _json.dumps({"ok": False, "error": "bad_request"})
        status = app_queue.cancel(line_id)
        if status == app_queue.CANCELLED:
            row = app_chat_shadow.set_state(line_id, "cancelled")
            if row:
                reply_text.publish_line_state(row)
        log.info("cc.line.cancel %s (from=…%s) → %s", line_id, caller[-8:], status)
        return _json.dumps({"ok": True, "status": status})

    def _remember_resubmit(self, seg: str, make) -> None:  # noqa: ANN001
        self._resubmit[seg] = make
        self._resubmit.move_to_end(seg)
        while len(self._resubmit) > _RESUBMIT_KEEP:
            self._resubmit.popitem(last=False)

    async def _rpc_line_resubmit(self, data) -> str:  # noqa: ANN001
        """RPC `cc.line.resubmit {id}`：已取消的那条按**同一个编号**重新交给 bot（App「已取消 · 重发」）。

        回包 `{ok:true, status:"resubmitted"|"running"|"queued"|"done"|"unknown"}`：resubmitted ＝ 重新排进去了（影子状态
        改回 received 并推 `cc.line.state`，之后照常推 queued / submitted）；unknown ＝ 这个进程没收过它（重启过 / 太老），
        App 提示重新发。`{ok:false, error:"bad_request"|"not_ready"}`。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("cc.line.resubmit 入参不是合法 JSON", exc_info=True)
            req = {}
        line_id = req.get("id") if isinstance(req, dict) else None
        if not publish.is_app_identity(caller) or not isinstance(line_id, str) or not app_files.valid_id(line_id):
            return _json.dumps({"ok": False, "error": "bad_request"})
        make = self._resubmit.get(line_id)
        if make is None:
            status = "unknown"
        else:
            status = app_queue.requeue(line_id)
        if status in ("revived", "requeued"):
            row = app_chat_shadow.set_state(line_id, "received")
            if row:
                reply_text.publish_line_state(row)
            _mark_queued(line_id, self._core)
        if status == "revived":
            # 原来那条还在排队等锁：原地复活，它到时照常跑，不再交第二遍
            status = "resubmitted"
        elif status == "requeued":
            if self._post(make(), "App 重发") is None:
                app_queue.mark_dropped(line_id)
                row = app_chat_shadow.set_state(line_id, "cancelled")
                if row:
                    reply_text.publish_line_state(row)
                return _json.dumps({"ok": False, "error": "not_ready"})
            status = "resubmitted"
        log.info("cc.line.resubmit %s (from=…%s) → %s", line_id, caller[-8:], status)
        return _json.dumps({"ok": True, "status": status})

    async def _rpc_loc(self, data) -> str:  # noqa: ANN001
        """RPC `cc.loc {name, tz}`：App 位置变了时调一次。记下来，下一条交给 bot 的消息带上位置行（`_inject_loc`）。
        回包 `{ok:true}` / `{ok:false, error:"bad_request"}`。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        if not publish.is_app_identity(caller):
            return _json.dumps({"ok": False, "error": "bad_request"})
        loc = _parse_loc(str(getattr(data, "payload", "") or ""))
        if loc is None:
            return _json.dumps({"ok": False, "error": "bad_request"})
        # 跟上次交给 bot 的位置一样就不再插：App 每次重连、每隔半小时、几台设备各自都会调 cc.loc，
        # 地名没变也照调；上下文里已经有了，再插一行纯属浪费（Chris 12-28 11:18）。
        line = _loc_line(loc)
        if line == getattr(self, "_loc_last_line", None):
            self._loc_pending = None
            log.info("App 位置未变 (from=…%s)，不再插: %s", caller[-8:], line)
            return _json.dumps({"ok": True})
        self._loc_pending = loc
        log.info("App 位置更新 (from=…%s): %s", caller[-8:], line)
        return _json.dumps({"ok": True})

    async def _rpc_turn_stop(self, data) -> str:  # noqa: ANN001
        """RPC `cc.turn.stop {log?}`：停掉当前前台这一轮（App 长按「处理中」卡片）。

        走跟打字急停同一个出口 `BotCore.interrupt_worker`（worker 软中断，默认放过后台子 agent / 后台任务，3ae9e07），
        但**不往聊天里写一行「停」**。回包 `{ok:true, stopped:bool}`（false ＝ 当时没有在跑的一轮）/
        `{ok:false, error:"bad_request"|"not_ready"|"timeout"|"failed"}`。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        if not publish.is_app_identity(caller):
            return _json.dumps({"ok": False, "error": "bad_request"})
        app_attention.note("cc.turn.stop", caller)
        core = self._core
        fut = self._post(core.interrupt_worker(core.session_key()), "停止这一轮")
        if fut is None:
            return _json.dumps({"ok": False, "error": "not_ready"})
        try:
            stopped = bool(await asyncio.wait_for(asyncio.wrap_future(fut), TURN_STOP_TIMEOUT))
        except asyncio.TimeoutError:
            return _json.dumps({"ok": False, "error": "timeout"})
        except Exception as e:  # noqa: BLE001
            log.warning("cc.turn.stop 失败: %s", e)
            return _json.dumps({"ok": False, "error": "failed"})
        log.info("cc.turn.stop (from=…%s) → stopped=%s", caller[-8:], stopped)
        return _json.dumps({"ok": True, "stopped": stopped})

    async def _rpc_line_get(self, data) -> str:  # noqa: ANN001
        """RPC `cc.line.get {id}`（S5）：引用跳转、未确认核对、重启后核对用。
        回 `{status: "pending"}`（cc.post 还在处理）/ `{status: "line", line}` / `"unknown"`（影子没加载完）/ `"gone"`。"""
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("cc.line.get 入参不是合法 JSON", exc_info=True)
            req = {}
        line_id = req.get("id") if isinstance(req, dict) else None
        if not isinstance(line_id, str) or not app_files.valid_id(line_id):
            return app_files.dumps({"ok": False, "error": "bad_request"})
        if line_id.startswith("cca-"):
            p = self._posts.get(line_id[4:])
            if p is not None and not p[0].done():
                return app_files.dumps({"ok": True, "status": "pending"})
        s = app_chat_shadow.get()
        if line_id.startswith("ccv-") and line_id[4:] in self._voice_inflight:
            # 语音流在收 / 在转写：影子里还没有这一行 ⇒ pending（有了就照常回 line）
            if s is None or s.get_line(line_id) is None:
                return app_files.dumps({"ok": True, "status": "pending"})
        if s is None:
            return app_files.dumps({"ok": True, "status": "unknown"})
        if not s._loaded.is_set():
            await asyncio.get_running_loop().run_in_executor(None, s.wait_loaded, app_chat_shadow.LOAD_WAIT)
        return app_files.dumps(s.line_status(line_id))

    # ── A2UI 卡片（`<ask-form>` / `<confirm-action>`，closecrab/ui/） ─────────────

    def push_ui(self, sid: str) -> bool:
        """【任意线程】BotCore 建好一张卡后调：等这一轮回复进了影子，再把卡片记成影子里的一行、经 `cc.ui` 推给所有 App
        （`app_ui.enqueue_new_card`）。"""
        from ...ui.store import get_store
        app_ui.enqueue_new_card(get_store(getattr(self._core, "bot_name", None)), sid)
        return True

    def push_ui_now(self, sid: str) -> None:
        """【任意线程】讲课投屏分段：前一段播完，这张 show 卡现在就记影子并推（`closecrab/ui/card_timing.py`）。"""
        from ...ui.store import get_store
        app_ui.push_card_now(get_store(getattr(self._core, "bot_name", None)), sid)

    async def _rpc_ui_action(self, data) -> str:  # noqa: ANN001
        """RPC `cc.ui.action`：App 在卡片上点了按钮。入参 `{"message": <A2UI v1.0 renderer→agent 消息>, "gesture"?}`。

        回 `{ok, result: "sent_to_model"|"logged"|"rejected", sid?, line?, reason?, detail?}`。通过校验 ⇒ 改影子里卡片那一行、
        新快照推给所有 App（另一台设备上的卡同步变只读）→ 那句人话作为用户的一行记进影子、显示在所有 App 上 → 交给 bot 开一轮。
        确认卡只做票据校验和告诉模型，不执行任何动作（见 `closecrab/ui/confirm.py`）。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        if not publish.is_app_identity(caller):
            return _json.dumps({"ok": False, "result": "rejected", "reason": "bad_request"})
        req = app_ui.parse_json(data)
        if req is None:
            return _json.dumps({"ok": False, "result": "rejected", "reason": "bad_request"})
        app_attention.note(app_ui.ACTION_RPC, caller)
        from ...ui.store import get_store
        store = get_store(getattr(self._core, "bot_name", None))
        try:
            res = store.handle_action(req)
        except Exception:  # noqa: BLE001
            log.exception("cc.ui.action 处理失败")
            return _json.dumps({"ok": False, "result": "rejected", "reason": "failed"})
        if res.changed:
            app_ui.publish_card(store, res.sid)
        log.info("cc.ui.action %s (from=…%s) → %s", res.sid or "-", caller[-8:], res.reply())
        if res.ok and res.result == "sent_to_model":
            if self._core_loop() is None:
                log.warning("卡片回答收下了但 bot 主通道还没就绪: %s", res.shown[:60])
            else:
                seg = _seg_id("cca")
                _mark_queued(seg, self._core)
                if self._post(self._submit_ui_answer(res.model_text, res.shown, seg, res.kind), "卡片回答") is not None:
                    publish._publish_line(res.shown, seg, source="app")
                    if res.gesture:
                        _say_gesture_confirm({_GESTURE_ATTR: res.gesture, _GESTURE_LABEL_ATTR: res.gesture_label})
        return _json.dumps(res.reply(), ensure_ascii=False)

    async def _submit_ui_answer(self, model_text: str, shown: str, seg: str, kind: str) -> None:
        """【BotCore 的 loop】卡片回答 → BotCore。头三行同打字那条，`[from: …]` 标出是哪种卡。"""
        src = {"confirm": "确认卡", "ui_card": "场景卡"}.get(kind, "卡片回答")
        content = f"[channel: text]\n[当前时间: {_hkt_now()}]\n[from: CloseCrab App · {src}]\n{model_text}"
        msg = self._make_msg(content, shown, voice=False, source="closecrab-app", app_line=seg)
        msg.metadata["ui_kind"] = kind
        await self._core.submit_from_channel(msg, self)

    async def _publish_caps(self, room) -> None:  # noqa: ANN001
        try:
            await room.local_participant.set_attributes({app_quote.CAPS_ATTR: app_quote.caps_value(),
                                                         BOOT_ATTR: _BOOT_ID,
                                                         CONTRACT_VERSION_ATTR: CONTRACT_VERSION})
            log.info("能力属性已写: %s=%s %s=%s %s=%s", app_quote.CAPS_ATTR, app_quote.caps_value(), BOOT_ATTR, _BOOT_ID,
                     CONTRACT_VERSION_ATTR, CONTRACT_VERSION)
        except Exception as e:  # noqa: BLE001
            log.warning("写能力属性 %s 失败（新 App 会把引用折进正文，不丢）: %s", app_quote.CAPS_ATTR, e)

    async def _rpc_react(self, data) -> str:  # noqa: ANN001
        """RPC `cc.react`：给 bot 的一行点 / 撤回表情。回包 `{ok:true, id, reactions}` /
        `{ok:false, error:"bad_request"|"not_found"|"not_bot"|"not_ready"}`。成功后整份状态发给所有 App。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        req, err = app_react.parse_request(getattr(data, "payload", ""))
        if err or not publish.is_app_identity(caller):
            return _json.dumps({"ok": False, "error": err or "bad_request"})
        app_attention.note("cc.react", caller)
        row, err = app_chat_shadow.set_reaction(req["id"], req["emoji"], req["on"])
        if row is None:
            log.info("cc.react %s %s → %s", req["id"], req["emoji"], err)
            return _json.dumps({"ok": False, "id": req["id"], "error": err})
        reactions = row.get("reactions") or {}
        payload = app_react.line_payload(req["id"], reactions, rrev=row.get("rrev"))

        async def _do(room) -> None:  # noqa: ANN001
            dest = app_identities(room)
            if not dest:
                return
            try:
                await room.local_participant.publish_data(payload, reliable=True, topic=app_react.LINE_TOPIC,
                                                          destination_identities=dest)
            except Exception as e:  # noqa: BLE001
                log.warning("cc.line.react 发送失败 %s: %s", req["id"], e)

        lk_room.run_in_room(_do)
        log.info("cc.react %s %s %s (from=…%s) → %s", req["id"], req["emoji"], "on" if req["on"] else "off",
                 caller[-8:], "".join(reactions))
        self._react_clicked(req["id"], req["emoji"], req["on"])
        return _json.dumps({"ok": True, "id": req["id"], "reactions": reactions, "rrev": row.get("rrev", 0)}, ensure_ascii=False)

    # ── 表情 → bot 开一轮（第二期） ───────────────────────────────────────────

    def _react_clicked(self, line_id: str, emoji: str, on: bool) -> None:
        """【livekit loop】`cc.react` 成功后：会开一轮的表情排进合并窗口，窗口到了再看要不要开。"""
        if self._react_debounce is None:
            self._react_debounce = app_react.Debouncer()
        if not self._react_debounce.click(line_id, emoji, on, time.monotonic()):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return      # 测试直接调、不在 loop 里：由测试自己 `_react_flush`
        self._spawn(self._react_later(self._react_debounce.window))

    async def _react_later(self, delay: float) -> None:
        await asyncio.sleep(delay + 0.05)
        self._react_flush(time.monotonic())

    def _react_flush(self, now: float) -> list:
        """窗口到了的那几条：按影子现状再过一遍（窗口里在别的设备撤了的去掉），剩下的合成一条交给 BotCore。返回交出去的 `[(id, 通知)]`（测试用）。"""
        from ...core import reactions as RX
        out = []
        for line_id, emojis in (self._react_debounce.due(now) if self._react_debounce else []):
            row = app_chat_shadow.get_line(line_id)
            still = set((row or {}).get("reactions") or {})
            items = [(e, RX.APP_TRIGGER[e]) for e in emojis if e in still]
            if not items:
                log.info("表情 %s 在合并窗口里撤光了，不开一轮: %s", "".join(emojis), line_id)
                continue
            text = RX.notice(items, RX.snippet((row or {}).get("text", "")),
                             latest=app_chat_shadow.is_latest_bot(line_id))
            display = f"{' '.join(e for e, _ in items)}（表情回应）"
            if self._post(self._submit_reaction(text, display), "App 表情回应") is None:
                continue
            log.info("App 表情 → bot: %s %s", line_id, "".join(e for e, _ in items))
            out.append((line_id, text))
        return out

    async def _submit_reaction(self, notice: str, display: str) -> None:
        """【BotCore 的 loop】表情回应 → BotCore。头三行同打字那条，`[from: …]` 标「表情回应」。"""
        content = f"[channel: text]\n[当前时间: {_hkt_now()}]\n[from: CloseCrab App · 表情回应]\n{notice}"
        msg = self._make_msg(content, display, voice=False, source="closecrab-app")
        msg.metadata["reaction"] = True
        await self._core.submit_from_channel(msg, self)

    # ── bot → 用户：`<react/>`（第二期） ─────────────────────────────────────

    async def react_to_user(self, msg: UnifiedMessage, emoji: str) -> bool:
        """【BotCore 的 loop】bot 这一轮写了 `<react emoji="…"/>`：挂到这一轮那条用户消息（App 上的那一行）上。
        `msg.metadata["app_line"]` 是那行的段 id（App 打字 `cca-` / 按住说话 `ccv-` / 飞书同步过来的 `ccu-`）；
        没有 ⇒ 这一轮不是用户在 App / 飞书私聊里说的话（表情回应、inbox、后台），不挂。"""
        line_id = str(msg.metadata.get("app_line") or "")
        if not line_id:
            return False
        row, err = app_chat_shadow.set_reaction(line_id, emoji, True, side="user")
        if row is None:
            log.info("<react> %s → %s 没挂上: %s", emoji, line_id, err)
            return False
        payload = app_react.line_payload(line_id, row.get("reactions") or {}, by_bot=True, hint=row.get("text", ""),
                                         rrev=row.get("rrev"))

        async def _do(room) -> None:  # noqa: ANN001
            dest = app_identities(room)
            if not dest:
                return
            try:
                await room.local_participant.publish_data(payload, reliable=True, topic=app_react.LINE_TOPIC,
                                                          destination_identities=dest)
            except Exception as e:  # noqa: BLE001
                log.warning("cc.line.react (bot) 发送失败 %s: %s", line_id, e)

        lk_room.run_in_room(_do)
        log.info("<react> %s → App %s", emoji, line_id)
        return True
