"""App 本地播放握手和服务端播放状态广播（设计见 docs/voice-reply-pipeline.md、docs/voice-playback-state.md）。

回执簿（哪台 App 回过 got / done、谁把哪段停着、谁认服务端状态）、`local_ready` / `wait_local_done`、
`cc.reply.turn` / `cc.reply.stop` / `cc.playback.state` 三种数据包、`cc.reply.got` / `cc.reply.done` 两个 RPC。

⚠️ import 这个模块有副作用：把 `publish_play_state` 挂成 `playstate.STATE` 的监听器。
`room.start()` 开头会 import 一次，保证连房间之前已经挂上。
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import threading
import time

from ..livekit import identity as lk_identity, room as lk_room, state
from ..livekit.identity import is_app_identity
from ..playback import playstate
from .reply_audio import _REPLY_AUDIO_FID_RE

log = logging.getLogger("closecrab.voice.livekit_out")


# ── 回复语音提前推 ＋ App 本地按序播放（2026-12-14，设计见 docs/voice-reply-pipeline.md）──────────
#
# 合成流水线（`tts_pipeline`）每合成完一段就调 `publish_reply_audio_pcm` 把完整音频推给 App
# （跟上面 `cc.reply-audio` 同一个 topic，多带 `seq` / `pre`）。新 App 写完盘回 RPC `cc.reply.got`。
# 轮到这段播时，服务端串行 consumer 问 `local_ready(fid)`：房间里每个 App 都回过 got → 发
# `cc.reply.turn {mode:"local"}`，这一路不推流，等 App 回 `cc.reply.done`；否则 `mode:"live"` 照旧推流。
# 老 App 不回 got ⇒ 永远 live，跟原来一样。

REPLY_TURN_TOPIC = "cc.reply.turn"
REPLY_STOP_TOPIC = "cc.reply.stop"
_REPLY_RPC_GOT = "cc.reply.got"
_REPLY_RPC_DONE = "cc.reply.done"
#: 记最近多少段的 got / done（按 fid）。
_REPLY_ACK_KEEP = 200

_ack_lock = threading.Lock()
_got: dict[str, set[str]] = {}      # fid → 回过 got 的 App identity
_done: dict[str, set[str]] = {}     # fid → 回过 done 的 App identity
_paused: dict[str, set[str]] = {}   # fid → 此刻把这段停着的 App identity（`cc.playback.pause {fid}`）


def _ack(book: dict, fid: str, who: str) -> None:
    with _ack_lock:
        book.setdefault(fid, set()).add(who)
        while len(book) > _REPLY_ACK_KEEP:
            book.pop(next(iter(book)))


def note_reply_got(fid: str, who: str) -> None:
    """App `who` 已把 `fid` 的完整音频写进本地（RPC `cc.reply.got`）。"""
    if fid and who:
        _ack(_got, fid, who)


def note_reply_done(fid: str, who: str) -> None:
    """App `who` 本地播完 / 放弃了 `fid`（RPC `cc.reply.done`）。"""
    if fid and who:
        _ack(_done, fid, who)
        note_local_pause(fid, who, False)


def note_local_pause(fid: str, who: str, paused: bool) -> None:
    """App `who` 把 `fid` 停了 / 放开了（`cc.playback.pause|resume {fid}`，2026-12-14 晚）。"""
    if not fid or not who or not _REPLY_AUDIO_FID_RE.match(fid):
        return
    if paused:
        _ack(_paused, fid, who)
        return
    with _ack_lock:
        s = _paused.get(fid)
        if s is not None:
            s.discard(who)
            if not s:
                _paused.pop(fid, None)


def clear_local_pause(fid: str) -> None:
    """`fid` 不再有谁停着（飞书 / 口令按了继续：服务端状态接着放，所有设备跟着放，旧账作废，2026-12-15）。"""
    if not fid:
        return
    with _ack_lock:
        _paused.pop(fid, None)


def mark_local_paused(fid: str) -> None:
    """这段轮到 App 本地播，但用户暂停着（两段之间按的暂停，`playback._hold_next`）：房间里每台 App 都记成停着，
    `wait_local_done` 停着的时间不算超时（App 收到 `cc.reply.turn paused` 也是装好先停住）。"""
    for who in lk_identity._current_apps():
        note_local_pause(fid, who, True)


def local_paused(fid: str) -> bool:
    """房间里此刻有 App 把 `fid` 停着。"""
    apps = set(lk_identity._current_apps())
    with _ack_lock:
        who = set(_paused.get(fid, ()))
    return bool(apps & who)


def forget_reply_acks() -> None:
    with _ack_lock:
        _got.clear()
        _done.clear()
        _paused.clear()
        _sync_apps.clear()


#: 认服务端播放状态的 App（调过 `cc.playback.state`，或 got 带 `sync`）。identity 每次连接都是新的，旧的留着无害。
_sync_apps: set[str] = set()
_SYNC_KEEP = 200


def note_sync_app(who: str) -> None:
    if not who:
        return
    with _ack_lock:
        _sync_apps.add(who)
        while len(_sync_apps) > _SYNC_KEEP:
            _sync_apps.pop()


def all_apps_sync() -> bool:
    """房间里的 App 全都认服务端状态（且至少有一台）。"""
    apps = lk_identity._current_apps()
    with _ack_lock:
        return bool(apps) and all(a in _sync_apps for a in apps)


def local_ready(fid: str) -> bool:
    """这段能交给 App 本地播吗（规则在 `playstate.choose_mode`）：连着、没挂数字人、房间里有 App、
    **每个** App 都回过 got，而且（2026-12-15 起）每台都认服务端状态、或者房间里只有一台。

    有一个老 App（不会回 got）或者还没写完盘的，就是 False —— 照旧推流，谁都不落下。
    两台以上有一台不认服务端状态（老 App）也是 False：它本地播的段别的设备停不了、它也跟不上别人的暂停 / 重播。
    """
    if not fid or not state._connected:
        return False
    apps = lk_identity._current_apps()
    with _ack_lock:
        got = set(_got.get(fid, ()))
        sync = set(_sync_apps)
    return playstate.choose_mode(complete=True, apps=apps, got=got, sync=sync) == playstate.LOCAL


async def wait_local_done(fid: str, timeout: float, *, poll: float = 0.1,
                          cancelled=lambda: False, follow_state: bool = False) -> str:  # noqa: ANN001
    """【任意 loop】等 App 把 `fid` 本地播完。返回结束原因：done / no_app / timeout / cancelled。

    房间里的 App 全回了 done、或者一个 App 都不在了（断线 / 走了，没人可等）就返回。

    ⭐ 有 App 把这段停着（`note_local_pause`）的时间**不算进 `timeout`**（2026-12-14 晚）：原来用户在 App 上
    暂停超过「时长 ＋ 15 秒」，这里就当它播完了、往下轮，下一段要是直播就直接响起来 —— 暂停不住。
    停着不放也不会把队列焊死：新一轮输入 barge-in 走 `cancelled`。
    """
    t0 = last = time.monotonic()
    paused_s = 0.0
    while True:
        if cancelled():
            return "cancelled"
        apps = lk_identity._current_apps()
        if not apps:
            return "no_app"
        with _ack_lock:
            done = set(_done.get(fid, ()))
        if all(a in done for a in apps):
            return "done"
        # 2026-12-15：服务端播放状态是钟。别的段顶上来（重播 / 停止）就不等了；
        # 房间里全是认状态的新 App 时按服务端的钟判放完（新 App 不回 done，暂停时钟是停的）。
        # `follow_state`：调用方（`_play_job`）在服务端状态里开了这段。
        if follow_state:
            s_fid, s_st, _m = playstate.STATE.current()
            if s_fid != fid:
                return "replaced"
            if s_st == playstate.IDLE:
                return "stopped"
            if playstate.STATE.end_due(fid, _LOCAL_CLOCK_GRACE_S) and all_apps_sync():
                return "clock"
        now = time.monotonic()
        if local_paused(fid) or playstate.STATE.is_paused(fid):
            paused_s += now - last
        last = now
        if now - t0 - paused_s >= timeout:
            return "timeout"
        await asyncio.sleep(poll)


#: 按服务端的钟判「放完了」时多等的余量：设备起播比服务端晚一点点（读文件、补延迟），别把最后半个字切掉。
_LOCAL_CLOCK_GRACE_S = 0.5


# ── 服务端播放状态广播（2026-12-15，设计见 docs/voice-playback-state.md）────────────
PLAY_STATE_TOPIC = "cc.playback.state"


def publish_play_state(snap: dict) -> bool:
    """【任意线程】把服务端播放状态发给房间里所有人（reliable）。`playstate.STATE` 每变一次调一次。"""
    return lk_room._publish_reliable(PLAY_STATE_TOPIC, snap)


playstate.STATE.listener = publish_play_state


def reply_turn_payload(fid: str, seq: int, mode: str, paused: bool = False) -> dict:
    """`cc.reply.turn` 的内容。mode：local（App 播本地）/ live（听推流）/ none（这段没有语音，跳过）/
    skip（这段不播了：用户跳过、或者暂停着发了新消息，整段音频照样在 App 上可重播 —— 2026-12-14 22:49）。
    `paused`（只在为真时带）：用户暂停着，这段装好先停在 0 秒。老 App 不认 skip / paused，忽略即可。"""
    d = {"v": 1, "fid": fid, "seq": int(seq), "mode": mode}
    if paused:
        d["paused"] = True
    return d


def publish_reply_turn(fid: str, seq: int, mode: str, paused: bool = False) -> bool:
    """轮到这段了，告诉 App 怎么播。"""
    return lk_room._publish_reliable(REPLY_TURN_TOPIC, reply_turn_payload(fid, seq, mode, paused))


def publish_reply_stop(seq: int) -> bool:
    """打断：`seq` 及以前的段全部作废，App 停本地播放、丢掉排着的。"""
    return lk_room._publish_reliable(REPLY_STOP_TOPIC, {"v": 1, "seq": int(seq)})


def _register_reply_rpc(room) -> None:  # noqa: ANN001
    """App → bot：`cc.reply.got {fid}`（完整音频写盘了）、`cc.reply.done {fid}`（本地播完 / 放弃）。"""

    def _fid_of(data) -> str:  # noqa: ANN001
        try:
            fid = str((_json.loads(data.payload or "{}") or {}).get("fid", "") or "")
        except Exception:  # noqa: BLE001
            log.debug("数据包 JSON 解析失败，取不到 fid", exc_info=True)
            return ""
        return fid if _REPLY_AUDIO_FID_RE.match(fid) else ""

    async def _got_rpc(data) -> str:  # noqa: ANN001
        """`{fid}`（老的）或 `{fids:[…], sync:true}`（新 App 连上时报一遍本地有哪些段，2026-12-15 ——
        identity 每次连接都换，不报的话重连后旧段永远判成「有设备没文件」、重播只能走直播流）。"""
        fid = _fid_of(data)
        who = str(getattr(data, "caller_identity", "") or "")
        try:
            body = _json.loads(data.payload or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("RPC 数据包 JSON 解析失败，按空包处理", exc_info=True)
            body = {}
        fids = [f for f in (body.get("fids") or []) if isinstance(f, str) and _REPLY_AUDIO_FID_RE.match(f)]
        if not is_app_identity(who) or not (fid or fids):
            return _json.dumps({"ok": False, "error": "bad_request"})
        if body.get("sync"):
            note_sync_app(who)
        for f in ([fid] if fid else []) + fids[:100]:
            note_reply_got(f, who)
        return _json.dumps({"ok": True})

    async def _done_rpc(data) -> str:  # noqa: ANN001
        fid = _fid_of(data)
        who = str(getattr(data, "caller_identity", "") or "")
        if not fid or not is_app_identity(who):
            return _json.dumps({"ok": False, "error": "bad_request"})
        note_reply_done(fid, who)
        return _json.dumps({"ok": True})

    for name, fn in ((_REPLY_RPC_GOT, _got_rpc), (_REPLY_RPC_DONE, _done_rpc)):
        try:
            room.local_participant.register_rpc_method(name, fn)
        except Exception:  # noqa: BLE001
            log.exception("注册 RPC 失败: %s", name)
