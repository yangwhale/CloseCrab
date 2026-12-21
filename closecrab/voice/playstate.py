"""回复语音的「服务端播放状态」—— 所有设备跟着它走（2026-12-15，Chris 11:07 / 11:10）。

设计见 `docs/voice-playback-state.md`。这个文件是**纯逻辑**（只依赖标准库，时钟可注入），
接线在 `playback.py`（按钮）、`discord_voice_sidecar._play_job`（轮到谁）、`livekit_out`（广播 / RPC）。

## 为什么要它

预合成上线（12-14）以后，后面的段推到每台 App、各自本地播；在 Mac 上点重播只有 Mac 本地放，
戴着耳机的手机听不到（Chris：「原来播的是远程直播流……MacBook 上点个重播，手机上就能听见声音」）。
他否掉了「遥控器 / 出声设备」：**服务器端维护一个播放状态，任何一个设备的操作都去改这个状态，
其他设备都跟服务器端的播放状态保持一致。**

## 状态长什么样

    fid / seq   当前段（空 ＝ 从没放过）
    st          playing / paused / idle（idle 时 fid 保留 ＝ 刚放完的那段，界面靠它画「重播」）
    pos, at     状态改变那一刻的位置（秒）＋ 服务端时间戳（毫秒）。各设备自己往前推：
                playing 时 位置 ＝ pos ＋ (服务端现在 − at)；paused / idle 时 ＝ pos
    dur         总长（秒）；还在合成 ＝ None（「别编一个分母」）
    mode        这段怎么出声：local ＝ 每台 App 播自己的本地文件（服务端 LiveKit 这一路不推流）；
                live ＝ 服务端推直播流，所有 App 听流
    hold        暂停按在两段之间：下一段装好先停在 0 秒
    queue       排在当前段后面的段（fid 列表）
    ver         版本号，每次变化 ＋1，只增不减（起点是启动时的毫秒时间，重启后也比之前的大）

位置用「锚点 ＋ 时间戳」而不是一直推位置：状态只在有人操作 / 换段时变，几秒一包都不用发，
设备拿到一包就能自己算出任意时刻的位置；断线回来拉一次就对齐。
"""

from __future__ import annotations

import threading
import time
from typing import Callable

PLAYING = "playing"
PAUSED = "paused"
IDLE = "idle"

LOCAL = "local"
LIVE = "live"

#: 队列里最多带几个 fid（数据包不要太大；App 只拿它画「待播」。12-21 起 ⏭ 不再按队列置灰）。
QUEUE_MAX = 20


def _now_ms() -> int:
    return int(time.time() * 1000)


class PlayState:
    """一个房间的播放状态。线程安全：任何线程都能改，改完同步调 `listener(snapshot)`（在锁外）。"""

    def __init__(self, clock: Callable[[], int] = _now_ms):
        self._clock = clock
        self._lock = threading.Lock()
        self.ver = clock()
        self.fid = ""
        self.seq = 0
        self.st = IDLE
        self.pos = 0.0
        self.at = clock()
        self.dur: float | None = None
        self.mode = ""
        self.hold = False
        self.queue: list[str] = []
        #: 主监听：LiveKit 广播 `cc.playback.state`（`livekit_out` 启动时挂上）。
        self.listener: Callable[[dict], None] | None = None
        #: 其他旁听者（飞书语音卡片跟着状态刷新，2026-12-15）。每次变化都按顺序调，一个出错不影响别的。
        self._extra: list[Callable[[dict], None]] = []

    def reset(self) -> None:
        """回到刚启动的样子（测试用；版本号不回退）。"""
        with self._lock:
            now = self._clock()
            self.ver = max(self.ver + 1, now)
            self.fid, self.seq, self.st = "", 0, IDLE
            self.pos, self.at, self.dur = 0.0, now, None
            self.mode, self.hold, self.queue = "", False, []

    # ── 读 ────────────────────────────────────────────────────────────

    def _position(self, now: int) -> float:
        if self.st != PLAYING:
            p = self.pos
        else:
            p = self.pos + max(0, now - self.at) / 1000.0
        if self.dur is not None:
            p = min(p, self.dur)
        return max(0.0, p)

    def position(self) -> float:
        with self._lock:
            return self._position(self._clock())

    def snapshot(self) -> dict:
        with self._lock:
            return self._snap(self._clock())

    def _snap(self, now: int) -> dict:
        return {
            "v": 1, "ver": self.ver, "now": now,
            "fid": self.fid, "seq": self.seq, "st": self.st,
            "pos": round(self.pos, 3), "at": self.at,
            "dur": (round(self.dur, 3) if self.dur is not None else None),
            "mode": self.mode, "hold": self.hold,
            "q": list(self.queue[:QUEUE_MAX]), "queued": len(self.queue),
        }

    def current(self) -> tuple[str, str, str]:
        """(fid, st, mode)，一次读齐。"""
        with self._lock:
            return self.fid, self.st, self.mode

    def is_playing(self, fid: str = "") -> bool:
        with self._lock:
            return self.st == PLAYING and (not fid or self.fid == fid)

    def is_paused(self, fid: str = "") -> bool:
        with self._lock:
            return self.st == PAUSED and (not fid or self.fid == fid)

    def end_due(self, fid: str, grace: float) -> bool:
        """`fid` 按服务端的钟已经放完（含 `grace` 秒余量）。停着的不算（钟停了）；总长未知的不算。"""
        with self._lock:
            if self.fid != fid or self.st != PLAYING or self.dur is None:
                return False
            # 不用 `_position`（它夹在总长以内，永远到不了 总长＋余量）
            raw = self.pos + max(0, self._clock() - self.at) / 1000.0
            return raw >= self.dur + grace - 1e-9

    # ── 改：每个都返回「变没变」，变了版本号 ＋1 并通知 ─────────────────────

    def _commit(self, now: int) -> dict:
        self.ver = max(self.ver + 1, now)
        return self._snap(now)

    def add_listener(self, fn: Callable[[dict], None]) -> None:
        """再挂一个旁听者（不顶掉主监听 `listener`）。同一个函数挂两次只算一次。"""
        with self._lock:
            if fn not in self._extra:
                self._extra.append(fn)

    def remove_listener(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            if fn in self._extra:
                self._extra.remove(fn)

    def _notify(self, snap: dict | None) -> None:
        if snap is None:
            return
        fns = [self.listener, *list(self._extra)]
        for fn in fns:
            if fn is None:
                continue
            try:
                fn(snap)
            except Exception:  # noqa: BLE001  旁路：广播 / 刷卡片失败不影响播放
                pass

    def start(self, fid: str, seq: int, mode: str, dur: float | None,
              paused: bool = False, pos: float = 0.0) -> None:
        """轮到一段（含重播）：从 `pos` 开始放；`paused` ＝ 装好先停住（暂停按在两段之间）。"""
        with self._lock:
            now = self._clock()
            self.fid, self.seq, self.mode = fid, int(seq), mode
            self.dur = dur if (dur is None or dur > 0) else None
            self.st = PAUSED if paused else PLAYING
            self.pos, self.at = max(0.0, pos), now
            self.hold = False
            self.queue = [q for q in self.queue if q != fid]
            snap = self._commit(now)
        self._notify(snap)

    def pause(self, pos: float | None = None) -> bool:
        """停住。`pos` ＝ 真实出声的位置（播放器报的）；不给就按钟算。只有在放才算数。"""
        with self._lock:
            if self.st != PLAYING:
                return False
            now = self._clock()
            self.pos = self._position(now) if pos is None else self._clamp(pos)
            self.at, self.st = now, PAUSED
            snap = self._commit(now)
        self._notify(snap)
        return True

    def resume(self, pos: float | None = None) -> bool:
        """接着放。只有停着才算数。"""
        with self._lock:
            if self.st != PAUSED:
                return False
            now = self._clock()
            if pos is not None:
                self.pos = self._clamp(pos)
            self.at, self.st = now, PLAYING
            snap = self._commit(now)
        self._notify(snap)
        return True

    def seek_to(self, pos: float) -> bool:
        """跳到 `pos` 秒（夹在 0…总长）。空闲时不动。"""
        with self._lock:
            if self.st == IDLE or not self.fid:
                return False
            now = self._clock()
            self.pos, self.at = self._clamp(pos), now
            snap = self._commit(now)
        self._notify(snap)
        return True

    def seek_by(self, seconds: float) -> bool:
        with self._lock:
            if self.st == IDLE or not self.fid:
                return False
            now = self._clock()
            self.pos, self.at = self._clamp(self._position(now) + seconds), now
            snap = self._commit(now)
        self._notify(snap)
        return True

    def reanchor(self, pos: float, min_drift: float = 0.5) -> bool:
        """直播段：播放器真实位置跟钟差出 `min_drift` 秒（合成跟不上、欠载停了一下）就重新对表。"""
        with self._lock:
            if self.st != PLAYING:
                return False
            now = self._clock()
            if abs(self._position(now) - pos) < min_drift:
                return False
            self.pos, self.at = self._clamp(pos), now
            snap = self._commit(now)
        self._notify(snap)
        return True

    def set_dur(self, fid: str, dur: float | None) -> bool:
        """直播段合成完了，总长定下来。"""
        with self._lock:
            if self.fid != fid or dur is None or dur <= 0 or self.dur == dur:
                return False
            now = self._clock()
            # 先按旧的钟把位置结出来，再换分母（不然夹位置时用错总长）
            self.pos, self.at = self._position(now), now
            self.dur = dur
            snap = self._commit(now)
        self._notify(snap)
        return True

    def end(self, fid: str = "") -> bool:
        """这段结束（放完 / 跳过 / 停止 / 打断）：回到空闲，fid 保留。`fid` 给了就只在它是当前段时才动。"""
        with self._lock:
            if self.st == IDLE or (fid and self.fid != fid):
                return False
            now = self._clock()
            self.pos = self._position(now)
            self.at, self.st = now, IDLE
            snap = self._commit(now)
        self._notify(snap)
        return True

    def set_hold(self, on: bool) -> bool:
        with self._lock:
            if self.hold == bool(on):
                return False
            self.hold = bool(on)
            snap = self._commit(self._clock())
        self._notify(snap)
        return True

    def set_queue(self, fids: list[str]) -> bool:
        with self._lock:
            fids = [f for f in fids if f]
            if fids == self.queue:
                return False
            self.queue = fids
            snap = self._commit(self._clock())
        self._notify(snap)
        return True

    def touch(self) -> dict:
        """不改内容、只重发一遍（有设备新进房间）。版本号不变。"""
        return self.snapshot()

    def _clamp(self, p: float) -> float:
        p = max(0.0, float(p))
        if self.dur is not None:
            p = min(p, self.dur)
        return p


def choose_mode(*, complete: bool, apps: list[str], got: set[str], sync: set[str],
                avatar: bool = False) -> str:
    """这段（或这次重播）怎么出声。

    - local：合成完整、没挂数字人、房间里有 App、**每台**都有这段的完整文件，而且
      ① 每台都认服务端状态（`cc.playback.state`），或者 ② 房间里只有一台 App。
    - 否则 live：服务端推直播流，房间里所有设备听同一条流 —— 天然同步，老 App 照旧。

    为什么 ② 也给 local：只有一台设备就谈不上谁跟谁同步，老 App 收 `cc.reply.turn local` 本地播，
    跟 12-14 起的行为一样（省流量、信号差也不卡）。两台以上只要有一台不认状态，就退回直播流：
    老 App 本地播的段别的设备停不了它、它也跟不上别人的暂停 / 重播（那正是 Chris 11:07 说的毛病）。
    """
    if not complete or avatar or not apps:
        return LIVE
    if not all(a in got for a in apps):
        return LIVE
    if len(apps) == 1 or all(a in sync for a in apps):
        return LOCAL
    return LIVE


#: 不会读状态的「哑终端」（飞书卡片、语音 / 文字口令）能说的意图。App 自己在本机按同一套规则换算（`CCPlaySync.command`）。
INTENTS = frozenset({"toggle", "pause", "resume", "replay", "skip", "stop", "forward", "rewind"})


def command_for(intent: str, fid: str | None, snap: dict,
                seconds: float = 10.0) -> tuple[str, dict] | None:
    """意图 ＋ 此刻的服务端状态 → 该发哪条 `cc.playback.*`（方法名不带前缀，入参）。None ＝ 没事可做。

    ⭐ 逐条照抄 App 的 `CCPlaySync.command` ＋ `CCPlaySync.rpc`（agent-starter-swift `CCPlaySync.swift`）。
    飞书卡片、语音口令换算出来的跟 App 按同一颗键发出来的**一字不差**，再交给同一个执行入口
    （`BotVoiceClient.rpc`）——「用同样的 API 调同样的接口」（Chris 12-15 11:50）。改一边要改另一边，
    `test_voice_playback_entrypoints.py` 钉着这张对照表。

    `fid` ＝ 点的是哪段（飞书卡片就是卡片那段；None ＝ 一颗键，不点名）。`seconds` 只给 forward / rewind 用。
    """
    cur = str(snap.get("fid") or "") or None
    st = snap.get("st") or IDLE
    hold = bool(snap.get("hold"))

    def _f(f: str | None) -> dict:
        return {"fid": f} if f else {}

    if intent == "toggle":
        if st == PLAYING:
            return ("pause", _f(cur))
        if st == PAUSED:
            return ("resume", _f(cur))
        if hold:
            return ("resume", {})
        f = fid or cur
        return ("replay", {"fid": f}) if f else None
    if intent == "pause":
        if st == PLAYING:
            return ("pause", _f(cur))
        return None if st == PAUSED else ("pause", {})
    if intent == "resume":
        if fid and (fid != (cur or "") or st == IDLE):
            return ("replay", {"fid": fid})        # 点的是别的段（或放完了）：从头放它
        if st == PAUSED:
            return ("resume", _f(cur))
        if st == PLAYING:
            return None
        if hold:
            return ("resume", {})
        return ("replay", {"fid": cur}) if cur else None
    if intent == "replay":
        f = fid or cur
        return ("replay", {"fid": f}) if f else None
    if intent == "skip":
        return ("skip", _f(fid or cur))
    if intent == "stop":
        return ("stop", {})
    if intent in ("forward", "rewind"):
        if st == IDLE or (fid and fid != cur):
            return None
        sec = abs(float(seconds))
        return ("seek", {"sec": sec if intent == "forward" else -sec})
    raise ValueError(f"未知播放意图: {intent}")


def card_view(fid: str, snap: dict, now: int | None = None) -> dict:
    """飞书语音卡片（属于 `fid` 那段）此刻该画成什么样 —— 只看服务端状态，跟 App 的气泡同一个来源。

    返回 {"role", "playing", "paused", "note"}：
      role     current（状态就是这段）/ queued（排着）/ other（别的段在管、或这段早放完了）
      playing  这段在出声 → 卡片主键画 ⏸；否则画 ▶️
      note     底下那行小字；None ＝ 不改（别的段在放时，这张卡片保留它最后一次的进度）
    在放的位置按 `pos ＋ (now − at)` 自己推（同 App），总长未知就不编分母。
    """
    cur = snap.get("fid") or ""
    st = snap.get("st") or IDLE
    if fid and fid == cur:
        if now is None:
            now = int(snap.get("now") or _now_ms())
        pos = float(snap.get("pos") or 0.0)
        if st == PLAYING:
            pos += max(0, now - int(snap.get("at") or now)) / 1000.0
        dur = snap.get("dur")
        if dur is not None:
            pos = min(pos, float(dur))
        pos = max(0.0, pos)
        if dur is None or float(dur) <= 0:
            note = f"{pos:.0f}s ⏳ 生成中" if pos >= 1 else "⏳ 生成中"
        else:
            note = f"{pos:.0f}/{float(dur):.0f}s"
        if st == PAUSED:
            note = "⏸ " + note
        return {"role": "current", "playing": st == PLAYING, "paused": st == PAUSED, "note": note}
    if fid and fid in (snap.get("q") or []):
        return {"role": "queued", "playing": False, "paused": False, "note": "排队中"}
    return {"role": "other", "playing": False, "paused": False, "note": None}


#: 全进程一份（一个 bot 进程只连一个房间）。
STATE = PlayState()
