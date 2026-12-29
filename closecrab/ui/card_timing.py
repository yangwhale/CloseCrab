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

    前言段的文字（开头就发）→ 前言播完 → 卡 1（及配套附件行）→ 第 1 节的文字 → 第 1 节播完 → 卡 2 → 第 2 节的文字 …

**卡片在它那一节的开头**（Chris 21:34 拍板）：jarvis 写讲稿时把卡写在要讲它的那段话**前面**，一张卡 ＝ 一节的开头，
卡后面到下一张卡（或正文结尾）之间的文字就是这一节的讲解；第一张卡之前的文字是前言段，不带卡。前言为空时开头的卡
在第一段交给播放器之前就推（`lead`）：先出图，再开始讲。这一节的 TTS 合成完以后，音频存进 App 附件仓库
（跟 `<send-file id=…>` 同一条私有通道），卡片原地更新、加一个 AudioPlayer（`cc-file://<音频 id>`）——
回头翻聊天记录时，看图和听讲解在同一张卡里（`want_audio` / `audio_ready`）。

`Chain` 就是这串步骤。BotCore（`_speak_segments`）把每段交给播放器（合成马上开始，后面几段在前面播的时候
提前合成好），文字先不推，登记一条 `Chain`；播放器每段结束时调 `finish(fid)`，这里按顺序把能放的步骤放出去。
影子里每行的 `oseq` 是第一次记的时候定的，步骤按顺序记，所以「前言、卡1、第1节、卡2、第2节」天然排好。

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


def lead(ch: Chain) -> None:
    """交给播放器**之前**调：开头那几张卡（前言段为空、第一节就是卡）先放出去 —— 先出图，再开始讲。
    只放到第一段为止，第一段的文字等 `start`（播放器收下之后）。"""
    with ch.lock:
        while ch.cursor < len(ch.steps) and not ch.steps[ch.cursor].fid:
            st = ch.steps[ch.cursor]
            if not st.emitted:
                _emit(st, "开头的卡")
            ch.cursor += 1


# ── 卡里挂这一节的录音（2026-12-29 21:34）──────────────────────────────────────
#
# 一张 show 卡 ＝ 一节的开头，卡后面那一段（它的 fid）就是这一节的讲解。这一段 TTS 合成完（播放器 / 合成流水线
# 调 `audio_ready(fid, pcm)`）⇒ 调登记的回调：存进 App 附件仓库、原地更新卡片（加 AudioPlayer）。
# 跟 `Chain` 分开存：被跳过的段 `finish` 早就到了、Chain 早注销了，合成却可能还没完 —— 合成完照样挂进卡里。
# 没合成出来（失败 / barge-in 取消）就永远不调，卡里只有图。

#: 登记后最多等这么久（秒）；过了就不要了
AUDIO_KEEP_S = 60 * 60.0
_audio: dict[str, tuple] = {}       # fid → (回调(pcm), 截止时刻 monotonic)


def want_audio(fid: str, cb: Callable[[bytes], None]) -> None:
    """这一段合成完把完整 PCM（48k / 立体声 / s16）交给 `cb`（在后台线程里调，阻塞没关系）。"""
    import time
    now = time.monotonic()
    with _lock:
        for f in [f for f, (_c, dl) in _audio.items() if dl < now]:
            _audio.pop(f, None)
        _audio[fid] = (cb, now + AUDIO_KEEP_S)


def drop_audio(fids: list) -> None:
    with _lock:
        for f in fids or []:
            _audio.pop(f, None)


def wants_audio(fid: str) -> bool:
    with _lock:
        return bool(fid) and fid in _audio


def audio_ready(fid: str, pcm: bytes) -> bool:
    """【任意线程】这一段的完整音频合成好了。有卡在等就交给它（后台线程），返回 True；没有返回 False。只认第一次。"""
    import time
    if not fid or not pcm:
        return False
    with _lock:
        got = _audio.pop(fid, None)
    if got is None or got[1] < time.monotonic():
        return False
    cb = got[0]

    def run() -> None:
        try:
            cb(pcm)
        except Exception:  # noqa: BLE001
            log.warning("讲课分段：段 %s 的录音挂进卡片失败", fid, exc_info=True)
    threading.Thread(target=run, daemon=True, name=f"card-audio-{fid[:12]}").start()
    return True


def pending(fid: str) -> bool:
    with _lock:
        return fid in _bound


def reset_for_tests() -> None:
    with _lock:
        chs = list({id(c): c for c in _bound.values()}.values())
        _bound.clear()
        _audio.clear()
    for c in chs:
        if c.timer is not None:
            c.timer.cancel()
