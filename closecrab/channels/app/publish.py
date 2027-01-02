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

"""App 通道：往 App 发行：段 id、发一行（先记影子）、发给其他设备、转写结果、排队标记、理解复述。

拆法见 docs/architecture.md 3.3.1。
"""

from __future__ import annotations
import asyncio
import logging
from typing import Optional

from ...app import chat_shadow as app_chat_shadow, files as app_files, quote as app_quote
from ...app import reply_text
from ...livekit import room as lk_room
from ...core import app_queue, line_ids
from ...livekit.identity import app_identities, is_app_identity
from .protocol import (
    QUEUED_AFTER, _TRANSCRIPT_TOPIC, _echo_line, _say_extmic_hint, _transcript_payload,
)

log = logging.getLogger("closecrab.channels.livekit")


async def _say_understand_ack(text: str) -> None:
    """转写出来后并行要一句理解复述（`app/understand_ack.py`），回来了就按中间提示那一档念：
    正式回复在播 / 在排队就丢，排着没念的被正式回复清掉，所以晚到不会撞上。三秒没回来不念。"""
    try:
        from ...app.understand_ack import understand
        ack = await understand(text)
        if ack:
            _say_extmic_hint(ack)
    except Exception as e:  # noqa: BLE001
        log.warning("理解复述失败: %s", e)


def _publish_transcript(sender: str, clip_id: str, status: str, text: str) -> None:
    """【任意线程】把转写结果发回给发送方 App。没连上 / 没有 id 就算了（这一路是旁路）。"""
    payload = _transcript_payload(clip_id, status, text) if clip_id else None

    async def _do(room) -> None:  # noqa: ANN001
        try:
            if payload is not None:   # 老版 App 不带 id：只发下面那行聊天框回显
                await room.local_participant.publish_data(
                    payload.encode("utf-8"), reliable=True, topic=_TRANSCRIPT_TOPIC,
                    destination_identities=[sender])
        except Exception as e:  # noqa: BLE001
            log.warning("转写结果回传 App 失败: %s", e)
        # 新版 App（带 clip id）把转写直接写进自己那个语音气泡里，再回显一行就是同一句话两遍
        # （负责人 12-07 22:51 要去重）。只给老版 App（不带 id、收不到上面那条）补聊天框回显。
        if payload is not None:
            return
        # 走 LiveKit 的 lk.transcription 文本流 —— 老版 App 的聊天框（session.messages）本来就收它。
        line = _echo_line(status, text)
        try:
            seg = f"ccv-{clip_id or line_ids.new_line_body()}"
            await room.local_participant.send_text(
                line, topic="lk.transcription", destination_identities=[sender],
                attributes={"lk.transcription_final": "true", "lk.segment_id": seg,
                            **app_chat_shadow.attrs_for(seg)})
        except Exception as e:  # noqa: BLE001
            log.warning("回显到 App 聊天框失败: %s", e)

    lk_room.run_in_room(_do)


#: 段 id 前缀 → 影子里的 side。App 按前缀决定画法（ChatView.swift）：
#:   ccu- 右边（主人说的）  ccm- / ccr- 左边（bot）  ccn- 居中灰字（提示 / 回执 / 别的 bot 来的指令）
_SIDE_BY_PREFIX = {"ccu": "user", "ccm": "bot", "ccr": "bot", "ccn": "notice", "cca": "user", "ccv": "user",
                   "ccf": "bot", "cck": "bot"}


def _seg_id(prefix: str) -> str:
    """段 id：前缀 ＋ `line_ids.new_line_body()`（毫秒 hex ＋ 8 位随机 hex，S1）。
    原来是毫秒 ＋ 进程内计数，计数器重启归零，跨重启可能撞。"""
    return f"{prefix}-{line_ids.new_line_body()}"


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _publish_line(line: str, segment_id: str, *, source: str = "", voice_ref: str = "",
                  atts: Optional[list] = None, turn_log: Optional[str] = None) -> None:
    """【任意线程】往 App 聊天框发一行（房间里所有人）。没连上就算了（旁路）。

    **先记影子**（`app_chat_shadow`，同一个段 id）：App 不在场时发的行，回来后靠 `cc.history` 补出来。
    side 由段 id 前缀定（`_SIDE_BY_PREFIX`），`source` 是这一行从哪条路来的（原样交给影子，
    由 `app_chat_shadow.source_of` 归成 app / voice / feishu / inbox）。

    `atts`（附件元数据）非空时：`cc.line.atts` → `lk.transcription` → 缩略图，发给房间里所有 App。
    附件标记里的服务器路径在这里兜底抹掉（正常调用方已经先登记、换成「[图片]」了）。
    """
    if app_files.has_marker(line):
        line = app_files.scrub_markers(line)[0]
    side = _SIDE_BY_PREFIX.get(segment_id.split("-", 1)[0], "bot")
    row = app_chat_shadow.record(segment_id, side, source, line, voice_ref=voice_ref, atts=atts, log=turn_log)
    extra = app_chat_shadow.line_attrs(row)   # S7：cc.oseq / cc.trev / cc.ts …，新 App 读，老 App 忽略

    async def _do(room) -> None:  # noqa: ANN001
        if atts:
            await app_files.publish_atts_line(room, segment_id, line, list(atts), app_identities(room), extra=extra)
            return
        try:
            await room.local_participant.send_text(
                line, topic="lk.transcription",
                attributes={"lk.transcription_final": "true", "lk.segment_id": segment_id, **extra})
        except Exception as e:  # noqa: BLE001
            log.warning("同步到 App 聊天框失败: %s", e)

    lk_room.run_in_room(_do)


def _publish_to_other_devices(line: str, segment_id: str, sender: str, quote: Optional[dict] = None) -> None:
    """【任意线程】主人在一台设备（手机）上说的话，同步显示到房间里的其他 App（Mac 等）。

    Chris 12-10 21:22：飞书手机端和电脑端是同步的，CloseCrab 的手机和 Mac 也该一样。只发给除发送方以外的
    App 用户（`is_app_identity`）；发送方自己已经画过这条，不回给它。影子在调用方已记过，这里不重复记。
    段 id 前缀 `cca-`（打字）/ `ccv-`（语音转写），App 把它们和 `ccu-` 一样画在右边。
    `quote`（引用预览）给了就先发一包 `cc.line.quote`，再发这行字（同 `cc.line.atts` 的顺序）。
    """
    async def _do(room) -> None:  # noqa: ANN001
        try:
            dest = [ident for ident in list(getattr(room, "remote_participants", {}) or {})
                    if ident != sender and is_app_identity(ident)]
            if not dest:
                return
            if quote:
                await _publish_line_quote(room, segment_id, quote, dest)
            await room.local_participant.send_text(
                line, topic="lk.transcription", destination_identities=dest,
                attributes={"lk.transcription_final": "true", "lk.segment_id": segment_id,
                            **app_chat_shadow.attrs_for(segment_id)})
        except Exception as e:  # noqa: BLE001
            log.warning("同步到其他设备的 App 失败: %s", e)

    lk_room.run_in_room(_do)


async def _publish_line_quote(room, segment_id: str, quote: dict, dest: list) -> None:  # noqa: ANN001
    """【livekit loop】数据包 `cc.line.quote {v, id, quote}`，紧挨在那行 `lk.transcription` 之前发（reliable）。
    App 的 SDK 读不到 `lk.transcription` 的 attributes，所以跟 `cc.line.atts` / `cc.reply.meta` 一样另发一包。
    老 App 没有这个 topic 的处理器，直接丢 —— 只是看不到引用块，正文不受影响。"""
    if not dest:
        return
    try:
        await room.local_participant.publish_data(
            app_quote.line_quote_payload(segment_id, quote), reliable=True,
            topic=app_quote.LINE_QUOTE_TOPIC, destination_identities=list(dest))
    except Exception as e:  # noqa: BLE001
        log.warning("cc.line.quote 发送失败 %s: %s", segment_id, e)


def _mark_queued(seg: str, core=None) -> None:  # noqa: ANN001
    """【livekit loop】收下一条 App 消息：登记进排队表；`QUEUED_AFTER` 秒后还没开跑、**而且 bot 确实在忙**，
    才把影子状态改成 queued 并推给 App（不在忙却没开跑的，是急停词 / 命令这类不进锁的消息，不该挂「排队中」）。"""
    app_queue.enqueue(seg)

    def _busy() -> bool:
        try:
            return any(getattr(w, "is_busy", False) for w in list(getattr(core, "_workers", {}).values()))
        except Exception:  # noqa: BLE001
            log.debug("查 worker 忙不忙失败，按不忙算", exc_info=True)
            return False

    def _later() -> None:
        if app_queue.state(seg) == app_queue.QUEUED and _busy():
            row = app_chat_shadow.set_state(seg, "queued")
            if row:
                reply_text.publish_line_state(row)
                log.info("排队中已推给 App: %s", seg)
    try:
        asyncio.get_running_loop().call_later(QUEUED_AFTER, _later)
    except RuntimeError:
        pass   # 不在事件循环里（测试直接调）
