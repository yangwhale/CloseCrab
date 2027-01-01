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

"""App 通道：收 App 的语音（`cc.voice` 字节流）：落盘、转写、交给 bot。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.AppChannel.__init__` 里初始化（docs/architecture.md 3.3.3）。
"""

from __future__ import annotations
import asyncio
import json as _json
import logging
import os
import tempfile
import time
from typing import Optional

from ...speech.stt import archive_voice_corpus
from ...app import attention as app_attention, history_audio as app_audio, chat_shadow as app_chat_shadow, files as app_files, quote as app_quote
from ...core import app_queue
from . import publish
from .protocol import (
    _SeenIds, _VOICE_ATTS_WAIT, _VOICE_FAIL_SPOKEN, _VOICE_MAX_BYTES, _VOICE_MIN_BYTES, _VOICE_MIN_SECONDS, _VOICE_NO_VOICE_SPOKEN, _VOICE_UNCLEAR_SPOKEN, _hkt_now, _missing_atts_line, _parse_voice_bundle, _post_content, _say_extmic_hint, _voice_bundle_content, _voice_content, _voice_extmic, _voice_suffix, _wav_seconds,
)
from .publish import (
    _mark_queued, _publish_to_other_devices, _publish_transcript, _say_understand_ack, _seg_id,
)

log = logging.getLogger("closecrab.channels.livekit")

#: App 语音原件留最近多少段（复盘「静音被编成一段话」这类误判用）。
_VOICE_ARCHIVE_KEEP = 20
_VOICE_ARCHIVE_ROOT = os.path.expanduser("~/voice-regression/audio")


def _archive_app_voice(path: str, root: str | None = None, keep: int | None = None) -> str | None:
    """把 App 发来的一段原样存一份，**总共只留最近 `keep` 段**。返回存下的 wav 路径，失败 None。

    规格跟飞书语音语料（`utils/stt.archive_voice_corpus`）一样：`app-<日期>/NNN.wav` ＋
    `NNN.json`，48 kHz 单声道，**先 wav 后 json**（推送进程拿 json 当 wav 写完的判据）；
    另外留一份原始 m4a（`NNN.m4a`），重放到 STT 时跟线上收到的字节完全一样。
    2026-12-07 静音被转写成解说词那几段没留下来，没法复盘 —— 这个就是补那个洞。不受 STT_AB_DEBUG 控制。
    """
    import glob
    import shutil
    import subprocess
    import wave
    from datetime import datetime
    root = root or _VOICE_ARCHIVE_ROOT
    keep = _VOICE_ARCHIVE_KEEP if keep is None else keep
    try:
        day = datetime.now().strftime("%Y%m%d")
        out = os.path.join(root, f"app-{day}")
        os.makedirs(out, exist_ok=True)
        # 序号取已有最大值 + 1，不能数文件个数 —— 删旧的之后个数会变小，新的就覆盖了别人
        nums = [int(os.path.basename(f)[:3]) for f in glob.glob(os.path.join(out, "[0-9][0-9][0-9].json"))]
        seq = max(nums, default=0) + 1
        wav = os.path.join(out, f"{seq:03d}.wav")
        # 绝对路径 + close_fds=False → posix_spawn，避开 macOS fork 带 gRPC 线程的崩溃（见 voice/livekit_out.py）
        subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path,
                        "-ac", "1", "-ar", "48000", wav], check=True, timeout=30, close_fds=False)
        shutil.copyfile(path, os.path.join(out, f"{seq:03d}{os.path.splitext(path)[1] or '.m4a'}"))
        with wave.open(wav) as w:
            dur = w.getnframes() / w.getframerate()
        with open(os.path.join(out, f"{seq:03d}.json"), "w") as f:
            _json.dump({"seq": seq, "dur_sec": round(dur, 2), "source": "closecrab-app",
                        "bytes": os.path.getsize(path),
                        "wall": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, f)
        # 只留最近 keep 段：按 json 的修改时间排（跨日期目录）
        metas = sorted(glob.glob(os.path.join(root, "app-*", "*.json")), key=os.path.getmtime)
        for m in metas[:-keep] if keep > 0 else metas:
            base = m[:-5]
            for f in glob.glob(base + ".*"):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        log.info("App 语音已存档: %s (%.1fs)", wav, dur)
        return wav
    except Exception as e:  # noqa: BLE001
        log.warning("App 语音存档失败（不影响转写）: %s", e)
        return None


class VoiceInMixin:

    def _on_voice_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        """`register_byte_stream_handler` 的回调：同步的，读流另起 task。"""
        self._spawn(self._deliver_voice(reader, participant_identity))

    async def _transcribe(self, path: str, on_voiced=None) -> tuple[str, str]:  # noqa: ANN001
        """跟飞书语音消息同一个 STT 引擎、同一条语料存档旁路。返回 `(文字, 状态)`，
        状态 `ok` / `no_voice`（整段静音或 STT 判无人声）/ `failed`，见 `STTEngine.transcribe_checked`。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, archive_voice_corpus, path)
        if self._stt is None:
            log.warning("LiveKit 通道没有 STT 引擎，App 语音转不了")
            return "", "failed"
        if on_voiced is None:
            return await loop.run_in_executor(None, self._stt.transcribe_checked, path)
        return await loop.run_in_executor(
            None, lambda: self._stt.transcribe_checked(
                path, on_voiced=lambda secs: loop.call_soon_threadsafe(on_voiced, secs)))

    async def _voice_to_bot(self, path: str, notify=None, clip_id: str = "", sender: str = "",  # noqa: ANN001
                            quote: Optional[dict] = None, atts: Optional[list] = None, typed: str = "",
                            extmic: bool = False) -> bool:
        """【BotCore 的 loop】存档 → 转写 → 交给 BotCore。失败要说出来。返回是否交出去了。临时文件最后删。

        `notify(status, text)`：转写一出结果就调（回传给 App 聊天框，见 `_publish_transcript`），
        ok / no_voice / failed 都调；异常不影响主流程。
        `quote`：这段语音带的引用（`cc.voice` attribute `cc.quote`，已过 `parse_quote`）。转写失败 / 没人声时跟着作废
        （除非带着附件或字 —— 那时照常跟着那一条走）。
        `atts` / `typed`：输入框里一起带过来的附件 id 和字（`cc.atts` / `cc.text`，见 `_parse_voice_bundle`）。
        转写的同时等附件到齐，合成**一条**交给 bot；没人声 / 转写失败时附件和字照常作为一条发。
        `extmic`：App 外接麦模式开着（`cc.extmic=1`）—— 没人声念 `_VOICE_NO_VOICE_SPOKEN`，判出过人声但转写为空念 `_VOICE_UNCLEAR_SPOKEN`。词库即时应答 12-22 20:44 起不念，由理解复述代替。
        """
        def _tell_app(status: str, text: str) -> None:
            if notify is None:
                return
            try:
                notify(status, text)
            except Exception as e:  # noqa: BLE001
                log.warning("转写结果回传回调异常: %s", e)

        acked: list = []

        def _early_ack(secs: float) -> None:
            # 只记「判出过有人声」（转写为空时念「没听清」而不是「没听到声音」）。
            # 词库即时应答 12-22 20:44 起不念了：理解复述（`_say_understand_ack`）更准，两句重叠（Chris）。
            acked.append(1)

        att_ids = list(atts or [])
        # 附件跟转写并行地等（App 托盘一出现就在传，多半早到了）
        att_wait = (asyncio.ensure_future(self._await_atts(att_ids, _VOICE_ATTS_WAIT, stop_on_failed=False))
                    if att_ids else None)
        try:
            wav = None
            try:
                wav = await asyncio.get_running_loop().run_in_executor(None, _archive_app_voice, path)
            except Exception as e:  # noqa: BLE001
                log.warning("App 语音存档异常: %s", e)
            secs = _wav_seconds(wav)
            if secs is not None and secs < _VOICE_MIN_SECONDS:
                log.info("App 语音只有 %.2f 秒，不转写、按没人声处理: %s", secs, path)
                text, status = "", "no_voice"
            else:
                try:
                    text, status = await self._transcribe(path, _early_ack if extmic else None)
                    text = (text or "").strip()
                except Exception as e:  # noqa: BLE001
                    log.warning("App 语音转写异常: %s", e)
                    text, status = "", "failed"
            if status == "ok" and not text:
                status = "no_voice"
            _tell_app(status, text)
            if status == "ok":
                # 理解复述：并行让快模型回一句「听懂了要干什么」，不挡交给 bot 这条主路（12-22 20:37）
                asyncio.ensure_future(_say_understand_ack(text))
            got: list = []
            missing: list = []
            if att_wait is not None:
                metas, missing = await att_wait
                got = [metas[i] for i in att_ids if i in metas]
                if missing:
                    log.warning("App 语音 ccv-%s 带的附件没到齐：缺 %s", clip_id[:8], missing)
                    self._tell_missing_atts(len(missing))
            if status != "ok" and (got or typed):
                # 语音没听到 / 没识别出来，但一起带了附件或字：那几样照常作为一条发（不能因为语音是静音就把图也丢了）
                return await self._voice_bundle_without_speech(status, clip_id, sender, quote, got, typed, len(missing))
            if status != "ok":
                # 没人声（静音判据或 STT 返回空）和转写失败分开说；两种都**不交给 bot** ——
                # 2026-12-07 一段静音被转写成一大段无关解说词，交进去 bot 就认真回答了一段幻觉。
                no_voice = status == "no_voice"
                log.warning("App 语音%s: %s", "没人声" if no_voice else "转写失败", path)
                written = ("🎤 CloseCrab App 这段语音里没听到声音" if no_voice
                           else "⚠️ CloseCrab App 的语音没识别出来，请再说一遍或改打字")
                # 这段语音在影子里也记一行（同一个 `ccv-<clip>`、带 oseq，状态 rejected）：发送方 App 用 `cc.line.get`
                # 核对得到、按序号落定，不再一直留在待发尾段钉在最底下（Chris 12-17 01:02）；别的设备也看得到「没听清」。
                if clip_id:
                    seg = f"ccv-{clip_id}"
                    placeholder = "（没听到声音）" if no_voice else "（没识别出来）"
                    app_chat_shadow.record(seg, "user", "voice", placeholder, voice_ref=clip_id, state="rejected")
                    self._voice_inflight.discard(clip_id)
                    app_queue.finish(seg)
                    if sender:
                        _publish_to_other_devices(f"🎤 {placeholder}", seg, sender)
                # 12-07 负责人定：没人声只写一行，不念（不往 App 推语音）；转写失败才念。
                # 12-22 17:11 起外接麦模式例外：没人声也念一句（锁屏看不见那行字）。
                if no_voice and extmic:
                    try:
                        _say_extmic_hint(_VOICE_UNCLEAR_SPOKEN if acked else _VOICE_NO_VOICE_SPOKEN)
                    except Exception as e:  # noqa: BLE001
                        log.warning("没人声提示（外接麦）念不出来: %s", e)
                await self._core.notify_session(self._core.session_key(), written, self,
                                                spoken="" if no_voice else _VOICE_FAIL_SPOKEN)
                return False
            # 影子：转写记一份，语音只记 clip id（音频不进 Firestore）。App 本地有这个 clip 就不重复画。
            seg = f"ccv-{clip_id or _seg_id('x')}"
            qblock, qprev = self._quote_parts(quote, text)
            pub = [app_files.public_att(m) for m in got]
            said = "\n".join(t for t in (text, typed) if t)
            # 带附件的：影子正文用 `cc.post` 同一种兜底写法（「[图片] 名 转写」），老 App 画成「图 ＋ 说明」
            shadow_text = app_files.human_text(pub, said) if pub else said
            app_chat_shadow.record(seg, "user", "voice", shadow_text, voice_ref=clip_id, quote=qprev,
                                   atts=pub or None)
            self._voice_inflight.discard(clip_id)
            _mark_queued(seg, self._core)
            # 原件按 clip id 存一份（30 天 / 2000 段 / 1 GiB），别的设备补拉到这行时用 `cc.audio` 取。
            if clip_id:
                try:
                    await asyncio.get_running_loop().run_in_executor(None, app_audio.save_voice, clip_id, path)
                except Exception as e:  # noqa: BLE001
                    log.warning("App 语音原件按 clip id 存档异常: %s", e)
            if sender:
                if pub:
                    self._publish_post_to_others(app_files.human_text(pub, f"🎤 {said}"), seg, pub, sender, qprev)
                else:
                    _publish_to_other_devices(f"🎤 {said}", seg, sender, quote=qprev)
            if att_ids or typed:
                native_av = self._native_av()
                content = _voice_bundle_content(text, typed, [app_files.attached_line(m, native_av=native_av) for m in got],
                                                app_files.header_suffix(pub), _hkt_now(), qblock, len(missing))
                log.info("App 语音 ccv-%s 带 %d 个附件%s 合成一条交给 bot", clip_id[:8], len(pub),
                         f"、{len(typed)} 字" if typed else "")
            else:
                content = _voice_content(text, _hkt_now(), qblock)
            display = app_files.human_text(pub, said) if pub else said

            def _voice_msg():
                m = self._make_msg(content, display, voice=True, source="closecrab-app-voice", app_line=seg)
                if pub:
                    m.metadata["attachments"] = list(pub)
                if qprev:
                    m.metadata["quote"] = qprev
                return m

            self._remember_resubmit(seg, lambda: self._core.submit_from_channel(_voice_msg(), self))
            await self._core.submit_from_channel(_voice_msg(), self)
            return True
        finally:
            if att_wait is not None and not att_wait.done():
                att_wait.cancel()
            if clip_id:
                self._voice_inflight.discard(clip_id)
            try:
                os.unlink(path)
            except OSError:
                pass

    def _tell_missing_atts(self, n: int) -> None:
        """【BotCore 的 loop】带附件的语音有附件没到：App 聊天里一行居中提示，别的通道也写一行（不念）。"""
        line = f"⚠️ 有 {n} 个附件没收到（上传失败或超时），语音照常发了"
        try:
            publish._publish_line(line, _seg_id("ccn"), source="notice")
        except Exception as e:  # noqa: BLE001
            log.warning("缺附件提示发不到 App: %s", e)
        self._spawn_core(self._core.notify_session(self._core.session_key(), line, self))

    async def _voice_bundle_without_speech(self, status: str, clip_id: str, sender: str, quote: Optional[dict],
                                           got: list, typed: str, missing: int) -> bool:
        """【BotCore 的 loop】语音没人声 / 没识别出来，但一起带了附件或字：照 `cc.post` 的格式把它们作为一条交给 bot。
        影子里还是那一行 `ccv-<clip>`（App 本机那条就是它，核对得上），正文写明语音没听到。"""
        no_voice = status == "no_voice"
        placeholder = "（没听到声音）" if no_voice else "（没识别出来）"
        seg = f"ccv-{clip_id or _seg_id('x')}"
        pub = [app_files.public_att(m) for m in got]
        qblock, qprev = self._quote_parts(quote, typed)
        native_av = self._native_av()
        extra = [app_files.attached_line(m, native_av=native_av) for m in got]
        if not no_voice:
            extra.append("[另有一段语音没识别出来]")
        if missing:
            extra.append(_missing_atts_line(missing))
        content = _post_content(typed, extra, app_files.header_suffix(pub), _hkt_now(), qblock)
        shown = "\n".join(t for t in (f"🎤 {placeholder}", typed) if t)
        shadow_text = app_files.human_text(pub, shown) if pub else shown
        app_chat_shadow.record(seg, "user", "voice", shadow_text, voice_ref=clip_id, quote=qprev, atts=pub or None)
        if clip_id:
            self._voice_inflight.discard(clip_id)
        _mark_queued(seg, self._core)
        if sender:
            if pub:
                self._publish_post_to_others(shadow_text, seg, pub, sender, qprev)
            else:
                _publish_to_other_devices(shadow_text, seg, sender, quote=qprev)
        display = app_files.human_text(pub, typed) if pub else typed
        log.info("App 语音 ccv-%s %s，带的 %d 个附件%s 照常作为一条交给 bot", clip_id[:8],
                 "没人声" if no_voice else "没识别出来", len(pub), f"、{len(typed)} 字" if typed else "")
        self._remember_resubmit(seg, lambda: self._submit_post(content, display, pub, qprev, seg))
        await self._submit_post(content, display, pub, qprev, seg)
        return True

    async def _deliver_voice(self, reader, sender: str) -> bool:  # noqa: ANN001
        """读完一段 `cc.voice` 字节流，过滤后落临时文件，交给 BotCore 的 loop 转写并处理。返回是否投递了。

        跟 `_deliver_chat` 同一个顺序：**先读完再判**（超上限也读完、只是不再攒），
        stream id 去重放在最后，被拒的不占 id，投递失败把 id 还回去。
        """
        info0 = getattr(reader, "info", None)
        sid0 = str(getattr(info0, "stream_id", "") or "")
        # 「App 开始发 → 服务端见到流头」延迟（发送方时钟，含两边钟差）：攒数据给 App 定「没有送达」阈值（12-17）
        t_head = time.time()
        try:
            sent_ms = int(getattr(info0, "timestamp", 0) or 0)
        except (TypeError, ValueError):
            sent_ms = 0
        if sent_ms:
            log.info("App 语音流头到达: ccv-%s 发送方时间差 %+d ms", sid0[:8], int(t_head * 1000) - sent_ms)
        # 同一个 id 已经在收（补发撞上第一次）⇒ 不是这次加的，这次失败也不能把它摘掉
        mine = bool(sid0) and sid0 not in self._voice_inflight
        if mine:
            self._voice_inflight.add(sid0)
        posted = False
        try:
            posted = await self._deliver_voice_inner(reader, sender)
            return posted
        finally:
            if mine and not posted:
                self._voice_inflight.discard(sid0)

    async def _deliver_voice_inner(self, reader, sender: str) -> bool:  # noqa: ANN001
        t_read0 = time.time()
        buf = bytearray()
        over = False
        try:
            async for chunk in reader:
                if over:
                    continue
                buf.extend(chunk)
                if len(buf) > _VOICE_MAX_BYTES:
                    over = True
                    buf = bytearray()
        except Exception as e:      # noqa: BLE001
            log.warning("读 App 语音流失败 (from=%s): %s", sender, e)
            return False
        if not publish._app_sender_ok(sender):
            log.debug("cc.voice 丢弃：发送方 %r 不是 app 用户", sender)
            return False
        app_attention.note("cc.voice")         # 用户在关注（`app_attention`）
        if self._core_loop() is None:
            log.warning("收到 App 语音但 bot 主通道还没就绪，丢弃")
            return False

        if over:
            log.warning("App 语音超过 %d 字节上限，丢弃", _VOICE_MAX_BYTES)
            self._post(self._notice("⚠️ CloseCrab App 的这段语音太长了，没处理，请分段说"), "App 语音提示")
            return False
        if len(buf) < _VOICE_MIN_BYTES:
            log.info("App 语音只有 %d 字节，当空录音丢弃", len(buf))
            return False

        info = getattr(reader, "info", None)
        sid = str(getattr(info, "stream_id", "") or "")
        if self._voice_seen is None:
            self._voice_seen = _SeenIds()
        if sid and not self._voice_seen.admit(sid, time.monotonic()):
            log.info("App 语音 stream id 重复，忽略: %s", sid[:16])
            return False
        # 补发（App 按同一个 clip id 重发）：影子里已经有这一行 ⇒ 第一次其实到了，不再交给 bot 一遍。
        # 去重表只记 10 分钟，影子按 id 记得更久。
        shadow = app_chat_shadow.get()
        if sid and shadow is not None and shadow.get_line(f"ccv-{sid}") is not None:
            log.info("App 语音补发但影子里已有这一行，忽略: ccv-%s", sid[:16])
            return False

        suffix = _voice_suffix(str(getattr(info, "mime_type", "") or ""), str(getattr(info, "name", "") or ""))
        try:
            fd, path = tempfile.mkstemp(suffix=suffix, prefix="closecrab_app_voice_", dir="/tmp")
            with os.fdopen(fd, "wb") as f:
                f.write(buf)
        except OSError as e:
            if sid:
                self._voice_seen.forget(sid)
            log.warning("App 语音落盘失败: %s", e)
            return False

        quote = None
        raw_quote = (getattr(info, "attributes", None) or {}).get(app_quote.VOICE_ATTR)
        if raw_quote:
            quote = app_quote.parse_quote(raw_quote)
            if quote is None:
                log.warning("App 语音带的引用不合法，忽略（%d 字节）", len(str(raw_quote)))
        att_ids, typed = _parse_voice_bundle(getattr(info, "attributes", None))
        extmic = _voice_extmic(getattr(info, "attributes", None))
        coro = self._voice_to_bot(path, notify=lambda st, tx: _publish_transcript(sender, sid, st, tx),
                                  clip_id=sid, sender=sender, quote=quote, atts=att_ids, typed=typed,
                                  extmic=extmic)
        if self._post(coro, "App 语音") is None:
            if sid:
                self._voice_seen.forget(sid)
            try:
                os.unlink(path)
            except OSError:
                pass
            return False
        log.info("App 语音 → bot (from=…%s): %d 字节 %s%s%s", sender[-8:], len(buf), suffix,
                 f"，带 {len(att_ids)} 个附件" if att_ids else "", "，外接麦模式" if extmic else "")
        log.info("App 语音读流用时: ccv-%s %.2f s（%d 字节）", sid[:8], time.time() - t_read0, len(buf))
        return True
