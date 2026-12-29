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

"""`<ui-card>` 跟着语音播放的进度弹出（2026-12-29，Chris 18:28：「一边讲一边把图发出来，两个得配套」）。

原来 `BotCore.dispatch_ui` 在回复一出来就把所有卡推给 App，讲稿还要念好几分钟，图早早全堆在屏幕上。
现在语音模式下的 `<ui-card>` 按它在正文里的位置推：

1. **解析时**（`dispatch_ui`）：建卡、记进影子（位置排在这一轮回复后面，按正文顺序），但**先不推**
   （`push_ui(sid, hold=True)`）；同时算出卡片前面有几个「能念出来的字」（`anchor_chars`）。
2. **交给播放器时**（`BotCore.speak_text`）：这一轮挂着的卡按那段回复的 fid 登记（`bind`）。
3. **播放时**（`discord_voice_sidecar._play_job` 里的 `_card_watch`）：合成流水线知道这段切成了哪几批、
   每批从第几秒开始（`SynthJob.piece_start_s`）；卡片挂到它所在的那一批上，播放位置到了这一批的开头就推
   （`tick`）。只按批对齐，不精确到字 —— 一批最多 300 字。
4. **兜底**（`finish`）：这段结束（播完、跳过、打断、搁置、合成失败、根本没进播放器）时，没推的一次推完，
   卡片不会丢。登记后 `MAX_HOLD_S` 还没推完的也一次推完。

字数怎么对齐：正文到 TTS 要过好几道过滤（剥 `<send-file>` / `<react>` / `<voice-file>`、丢代码块表格、
补情绪标签、去 markdown），偏移按「原文」算会越走越歪。这里拿卡片前面那段原文**过同样的过滤**再数能念的字
（去掉情绪标签、标点、空白，跟 `discord_voice_sidecar._speakable_len` 同一个口径），每批也按同一个口径数，
所以两边数的是同一种东西。
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger("closecrab.ui.card_timing")

#: 播放位置离这一批开头还有这么多秒就推（卡片在网络上走、App 渲染要一点时间）
LEAD_S = 0.3
#: 登记后最多挂这么久（秒），到点没推的一次推完 —— 兜住「这段永远轮不到」之类没想到的路
MAX_HOLD_S = 30 * 60.0

_NON_SPEAKABLE_RE = re.compile(r"\[[A-Za-z][A-Za-z _-]*\]|[\W_]")


def speakable_len(s: str) -> int:
    """能念出来的字数：去掉情绪标签（`[thinking]`）、标点、空白。口径同 `discord_voice_sidecar._speakable_len`。"""
    return len(_NON_SPEAKABLE_RE.sub("", s or ""))


def anchor_chars(prefix: str) -> int:
    """卡片前面那段原文（已剥卡片标签）→ TTS 念到这张卡之前要念多少个能念的字。永远不抛。"""
    try:
        from closecrab.core import reactions, send_file
        from closecrab.core.speech import SPEECH_VOICE, keep_tagged_paragraphs_for_tts, pick_reply_speech
        t = send_file.strip(prefix or "")
        t = reactions.strip(t)
        t = pick_reply_speech(t, SPEECH_VOICE)
        t = keep_tagged_paragraphs_for_tts(t)
        try:
            from closecrab.voice.gemini_tts import _clean_text_for_tts
            t = _clean_text_for_tts(t)
        except Exception:  # noqa: BLE001 —— 没装 genai 的环境：少一道清洗，字数差得不多
            pass
        return speakable_len(t)
    except Exception:  # noqa: BLE001
        log.debug("算卡片位置失败，按原文数", exc_info=True)
        return speakable_len(prefix or "")


def batch_index(anchor: int, pieces: list[str]) -> Optional[int]:
    """卡片挂在第几批（0 起）：第一批「累计能念的字数」超过 `anchor` 的那一批 ——
    卡片正好落在两批之间时挂到后一批（念到它的那一刻就是后一批开头）。在全部文字之后 ⇒ None（播完再推）。"""
    if anchor <= 0:
        return 0
    acc = 0
    for i, p in enumerate(pieces):
        acc += speakable_len(p)
        if acc > anchor:
            return i
    return None


@dataclass
class HeldCard:
    sid: str
    anchor: int
    release: Callable[[], None]
    att: str = ""                 # 配套 `<send-file id=…>` 的 att id（卡片 `src` 的 `cc-file://<id>`）：附件行跟卡片一起出
    batch: Optional[int] = None
    mapped: bool = False
    done: bool = False


class _Entry:
    def __init__(self, cards: list[HeldCard]) -> None:
        self.cards = cards
        self.plan_ver: Optional[int] = None
        self.timer: Optional[threading.Timer] = None


_lock = threading.Lock()
_bound: dict[str, _Entry] = {}


def _fire(cards: list[HeldCard], why: str, fid: str) -> None:
    for c in cards:
        try:
            c.release()
            log.info("卡片 %s 推出（%s，fid=%s，第 %s 批）", c.sid, why, fid,
                     "末尾" if c.batch is None else c.batch + 1)
        except Exception:  # noqa: BLE001
            log.warning("推卡片 %s 失败", c.sid, exc_info=True)


def bind(fid: str, cards: list[HeldCard]) -> None:
    """这段回复（fid）带的卡。按正文顺序给。"""
    if not fid or not cards:
        return
    e = _Entry(list(cards))
    t = threading.Timer(MAX_HOLD_S, finish, args=(fid, "挂太久"))
    t.daemon = True
    e.timer = t
    with _lock:
        old = _bound.pop(fid, None)
        _bound[fid] = e
    if old is not None:
        _finish_entry(fid, old, "同一 fid 重新登记")
    t.start()
    log.info("卡片按播放时机推：fid=%s %d 张，位置（能念的字）%s", fid, len(cards), [c.anchor for c in cards])


def pending(fid: str) -> bool:
    with _lock:
        e = _bound.get(fid)
        return e is not None and any(not c.done for c in e.cards)


def tick(fid: str, pos: float, job) -> int:  # noqa: ANN001
    """【语音线程】这段播到第 `pos` 秒了：推该推的。`job` 是 `tts_pipeline.SynthJob`（要 `pieces` /
    `plan_ver` / `piece_start_s(i)` / `finished`）。返回这次推了几张。"""
    due: list[HeldCard] = []
    why = "播到了"
    with _lock:
        e = _bound.get(fid)
        if e is None:
            return 0
        pieces = getattr(job, "pieces", None)
        ver = getattr(job, "plan_ver", 0)
        if pieces is None:
            if not getattr(job, "finished", False):
                return 0
            # 合成完了也没报切批（别的 TTS 后端）：不知道哪句在第几秒，开播就一次推完
            due = [c for c in e.cards if not c.done]
            why = "没有分批信息，开播一次推完"
        elif e.plan_ver is not None and e.plan_ver != ver:
            # 断点续合成重新切了批：老的批号对不上了，剩下的一次推完
            due = [c for c in e.cards if not c.done]
            why = "重新切批，剩下的一次推完"
        else:
            if e.plan_ver is None:
                e.plan_ver = ver
                for c in e.cards:
                    c.batch = batch_index(c.anchor, pieces)
                    c.mapped = True
            for c in e.cards:
                if c.done:
                    continue
                if c.batch is None:
                    break                        # 在全部文字之后：等这段结束；后面的卡也在它后面
                start = job.piece_start_s(c.batch)
                if start is None or pos + LEAD_S < start:
                    break                        # 按正文顺序推：前一张没到，后面的也不推
                due.append(c)
        for c in due:
            c.done = True
    if due:
        _fire(due, why, fid)
    return len(due)


def finish(fid: str, why: str = "这段结束") -> int:
    """【任意线程】这段结束了（播完 / 跳过 / 打断 / 没进播放器……）：没推的一次推完。返回推了几张。"""
    with _lock:
        e = _bound.pop(fid, None)
    if e is None:
        return 0
    return _finish_entry(fid, e, why)


def _finish_entry(fid: str, e: _Entry, why: str) -> int:
    if e.timer is not None:
        e.timer.cancel()
    with _lock:
        rest = [c for c in e.cards if not c.done]
        for c in rest:
            c.done = True
    if rest:
        _fire(rest, why, fid)
    return len(rest)


def reset_for_tests() -> None:
    with _lock:
        es = list(_bound.values())
        _bound.clear()
    for e in es:
        if e.timer is not None:
            e.timer.cancel()
