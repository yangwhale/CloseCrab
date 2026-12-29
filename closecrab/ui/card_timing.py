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

"""讲课投屏分段：一条回复按 show 卡切成几段，「一段话 ＋ 一段音频 ＋ 一张卡」依次发（2026-12-29）。

Chris 20:24：一段讲稿里插了两张卡，其实就是两节；虽然是一个 turn 返回的，也该拆开 —— 每节一段话、
一段独立音频（能单独重听）、一张卡，依次发。所以不再估「念到第几个字」推卡（12-29 下午那一版），
而是**每段各是一个 fid**（各自一行影子、一段 TTS、一份重播缓存），卡片挂在两段之间：

    段 1 的文字（开头就发）→ 段 1 播完 → 卡 1（及配套附件行）→ 段 2 的文字 → 段 2 播完 → 卡 2 → 段 3 的文字 …

`Chain` 就是这串步骤。BotCore（`_speak_segments`）把每段交给播放器（合成马上开始，后面几段在前面播的时候
提前合成好），文字先不推，登记一条 `Chain`；播放器每段结束时调 `finish(fid)`，这里按顺序把能放的步骤放出去。
影子里每行的 `oseq` 是第一次记的时候定的，步骤按顺序记，所以「段1、卡1、段2、卡2、段3」天然排好。

**打断 / 跳过 / 停止**（`finish(..., stop=True)`）：返回这条回复后面还没播的段的 fid，播放器把它们标成跳过
（`discord_voice_sidecar._finish_cards`）——它们不再出声，但轮到时照样 `finish`，文字、卡片、附件按顺序
全部落影子推 App；音频照样合成完推 App、可重播（同「跳过本段」）。barge-in 清队列时那几段的 `finish`
可能比当前段先到：这里按顺序等，当前段一结束就一口气放完。

**兜底（不丢卡）**：登记后 `MAX_HOLD_S` 还没放完的一次放完。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

log = logging.getLogger("closecrab.ui.card_timing")

#: 登记后最多挂这么久（秒），没放出去的一次放完 —— 兜住「某段永远不 finish」之类没想到的路
MAX_HOLD_S = 30 * 60.0


@dataclass
class Step:
    """一步：`fid` 非空 ＝ 一段话（`emit` 推它的文字；放出去之后要等这段播完才往下）；空 ＝ 一张卡（`emit` 推卡）。"""
    emit: Callable[[], None]
    fid: str = ""
    label: str = ""
    emitted: bool = False


@dataclass
class Chain:
    steps: list
    finished: set = field(default_factory=set)
    cursor: int = 0
    started: bool = False
    timer: Optional[threading.Timer] = None
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def fids(self) -> list:
        return [s.fid for s in self.steps if s.fid]

    @property
    def done(self) -> bool:
        return self.cursor >= len(self.steps)


_lock = threading.Lock()
_bound: dict[str, Chain] = {}       # 每段的 fid → 它所在的 Chain


def _emit(st: Step, why: str) -> None:
    st.emitted = True
    try:
        st.emit()
        log.info("讲课分段：放出 %s（%s）", st.label or (st.fid and f"段 {st.fid}") or "卡片", why)
    except Exception:  # noqa: BLE001
        log.warning("讲课分段：放 %s 失败", st.label or st.fid or "卡片", exc_info=True)


def _unbind(ch: Chain) -> None:
    with _lock:
        for f in ch.fids:
            if _bound.get(f) is ch:
                _bound.pop(f, None)
    if ch.timer is not None:
        ch.timer.cancel()


def _advance(ch: Chain, why: str) -> None:
    """从游标往下放：段先推文字，没播完就停在这；卡直接推。全放完就注销。"""
    with ch.lock:
        if not ch.started:
            return
        while ch.cursor < len(ch.steps):
            st = ch.steps[ch.cursor]
            if not st.emitted:
                _emit(st, why)
            if st.fid and st.fid not in ch.finished:
                return
            ch.cursor += 1
    _unbind(ch)


def bind(steps: list) -> Chain:
    """登记（先不放）。交给播放器**之前**调：某段万一立刻结束，`finish` 也认得它。"""
    ch = Chain(list(steps))
    with _lock:
        for f in ch.fids:
            _bound[f] = ch
    t = threading.Timer(MAX_HOLD_S, flush, args=(ch, "挂太久"))
    t.daemon = True
    ch.timer = t
    t.start()
    log.info("讲课分段：%d 段、%d 张卡", len(ch.fids), len(ch.steps) - len(ch.fids))
    return ch


def start(ch: Chain) -> None:
    """都交给播放器了：开始放（第一段的文字、排在它前面的卡）。"""
    with ch.lock:
        ch.started = True
    _advance(ch, "开始")


def finish(fid: str, why: str = "这段结束", stop: bool = False) -> list:
    """【任意线程】这段结束了（播完 / 跳过 / 打断 / 没进播放器 / 合成失败）。往下放能放的。

    `stop=True`（用户跳过 / 停止 / 搁置了这段）：返回同一条回复后面还没结束的段的 fid —— 调用方让它们别再出声。
    不认识的 fid 返回 []。"""
    with _lock:
        ch = _bound.get(fid)
    if ch is None:
        return []
    with ch.lock:
        ch.finished.add(fid)
        rest = []
        if stop:
            fids = ch.fids
            rest = [f for f in fids[fids.index(fid) + 1:] if f not in ch.finished]
    _advance(ch, why)
    return rest


def flush(ch: Chain, why: str) -> None:
    """不管播没播完，剩下的按顺序一次放完（兜底）。"""
    with ch.lock:
        ch.started = True
        while ch.cursor < len(ch.steps):
            st = ch.steps[ch.cursor]
            if not st.emitted:
                _emit(st, why)
            ch.cursor += 1
    _unbind(ch)


def cancel(ch: Chain) -> None:
    """不放了（调用方自己退回老路，自己负责卡片）。"""
    with ch.lock:
        ch.cursor = len(ch.steps)
    _unbind(ch)


def pending(fid: str) -> bool:
    with _lock:
        return fid in _bound


def reset_for_tests() -> None:
    with _lock:
        chs = list({id(c): c for c in _bound.values()}.values())
        _bound.clear()
    for c in chs:
        if c.timer is not None:
            c.timer.cancel()
