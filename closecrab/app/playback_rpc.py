"""App 遥控服务端播放器的 RPC（`cc.playback.*`）：pause / resume / stop / skip / replay / seek 原样交给
`BotVoiceClient.rpc`，另有 progress / state 两个只读查询。连上房间时由 `room._session` 注册。
"""

from __future__ import annotations

import json as _json
import logging

from ..livekit.identity import is_app_identity
from ..playback import playstate
from . import attention as app_attention
from .playsync import note_sync_app

log = logging.getLogger("closecrab.voice.livekit_out")


# ── 客户端遥控播放器（RPC） ────────────────────────────────────────────

# 方法名统一前缀，别跟 LiveKit 自己的 `lk.*` 撞。
_RPC_PREFIX = "cc.playback."


def _playback_engine():
    """语音线程那个模块（加载过才有；没加载过说明从没出过声，不为查状态去拉起它）。"""
    import sys as _sys
    return _sys.modules.get("closecrab.voice.discord_voice_sidecar")


def _register_playback_rpc(room) -> None:  # noqa: ANN001
    """把服务端播放器的那几个控制暴露成 RPC，让 app 能遥控。

    ## 为什么是 RPC 而不是数据消息

    这几个都是**动作**，而且调用方要知道成没成 —— 暂停在「已经播完了」
    之后按下去应该返回 false，不是静默无事发生。数据消息是单向的，
    给不了这个回执。

    ## 为什么挂在这条流上

    `playback` 管的就是**这条出口在播什么**，控制它的入口挂在同一个
    参与者身上最直白。飞书卡片上那五个按钮操作的也是同一个播放器 ——
    所以手机上按暂停、飞书卡片上的进度条会跟着停，两边本来就是一个东西。

    ⚠️ **不在这一层做鉴权。** 能进这个房间就说明已经拿到过房间 token，
    而房间 token 是 bot 自己签给指定用户的。在这儿再判一次 identity
    只会多一处会跟签发逻辑跑偏的地方。

    ## 都走 `BotVoiceClient.rpc`（唯一执行入口，2026-12-15）

    改状态的六个方法（pause / resume / stop / skip / replay / seek）这里只解包、校验入参，原样交给
    `BotVoiceClient.rpc(method, payload, who)`。飞书卡片按钮、语音 / 文字口令先按 App 的规则
    （`playstate.command_for` ＝ App 的 `CCPlaySync.command`）换算成**同一条** RPC，再进同一个 `rpc` ——
    Chris 12-15 11:50：「飞书那几个按钮做得跟 App 一样，用同样的 API 调同样的接口」。
    `seek` 收 `{sec}`（新 App）或比例 `{delta}`（老 App，-1..1）。client 每次现取，不在注册时捕获。
    """
    from ..bot.voice_client import get_client

    def _reply(ok: bool, **extra) -> str:
        return _json.dumps({"ok": bool(ok), **extra})

    def _body_who(data) -> tuple[dict, str]:  # noqa: ANN001
        try:
            body = _json.loads(data.payload or "{}")
        except Exception:
            log.debug("播放控制数据包 JSON 解析失败，按空包处理", exc_info=True)
            body = {}
        if not isinstance(body, dict):
            body = {}
        return body, str(getattr(data, "caller_identity", "") or "")

    def _handler(method: str):
        """pause / resume / stop / skip / replay / seek：入参原样交给 `BotVoiceClient.rpc`（唯一执行入口，2026-12-15）。
        飞书卡片按钮、语音 / 文字口令换算成同一条 RPC 后也进那里 —— 不再各有一套判断。"""
        async def _h(data) -> str:  # noqa: ANN001
            body, who = _body_who(data)
            # 播放控制是用户动作（任何一台 App 上按的）：记一笔「用户在关注」，手机闲置计时复位（`app_attention`）。
            app_attention.note(f"cc.playback.{method}", who)
            if method == "seek":
                # 入参校验在这里回清楚的错误文字（App 会打日志），执行仍在 rpc。
                if "sec" in body:
                    try:
                        sec = float(body.get("sec"))
                    except Exception:
                        log.debug("seek 参数 sec 解析失败", exc_info=True)
                        return _reply(False, error="sec 不是数字")
                    if not -3600 <= sec <= 3600:
                        return _reply(False, error="sec 超出范围")
                else:
                    try:
                        frac = float(body.get("delta", 0))
                    except Exception:
                        log.debug("seek 参数 delta 解析失败", exc_info=True)
                        return _reply(False, error="delta 不是数字")
                    if not -1.0 <= frac <= 1.0:
                        return _reply(False, error="delta 要在 -1..1 之间")
            if method == "skip":
                if _playback_engine() is None:
                    return _reply(False, error="语音栈没起")
                scope = body.get("scope")
                if scope not in (None, "", "turn", "section"):
                    return _reply(False, error="scope 只能是 turn 或 section")
            if method == "replay":
                q = body.get("queue")
                if q is not None and (not isinstance(q, list) or len(q) > 16
                                      or not all(isinstance(x, str) and bool(x.strip()) for x in q)):
                    return _reply(False, error="queue 必须是最多 16 个非空 fid 的数组")
                if not body.get("fid"):
                    pr = get_client().progress()
                    if not pr or not pr.fid:
                        return _reply(False, error="没有可重播的段")
            return _reply(get_client().rpc(method, body, who=who))
        return _h

    async def _progress(data) -> str:   # noqa: ANN001
        # (played_s, total_s, active, fid, paused)；拿不到就是现在没在播。
        pr = get_client().progress()
        if not pr:
            m = _playback_engine()
            return _reply(True, active=False,
                          queued=int(m.pending_reply_count()) if m is not None else 0)
        played, total, active, fid, paused = pr
        m = _playback_engine()
        queued = int(m.pending_reply_count()) if m is not None else 0
        # total<=0 表示还在生成、总长未知 —— 如实传，**别编一个分母**，
        # 客户端才不会把「15/16s」显示成快播完了。
        # ⚠️ `active` 和 `paused` 是**两位独立的信息**，不要用一位去推另一位：
        #      active=True,  paused=False → 正在出声
        #      active=True,  paused=True  → 停住了，但随时能继续
        #      active=False               → 空了，没东西可继续
        #    只发 `active` 的话，客户端分不出前两种 —— 2026-09-22 的
        #    「暂停之后按钮不变成播放」就是这么来的。
        return _reply(True, active=bool(active), paused=paused,
                      played=round(played, 2),
                      total=(round(total, 2) if total > 0 else None), fid=fid,
                      queued=queued)

    async def _state(data) -> str:      # noqa: ANN001
        """拉一次服务端播放状态（2026-12-15）。新 App 连上 / 重连 / 发现版本号断了时调；也是校时样本：
        App 记下发出和收到的时刻，回包里的 `now` 落在两者中点附近（见 docs/voice-playback-state.md「校时」）。
        调过的 App 记为「认服务端状态」，`choose_mode` 才敢让多台设备各自本地播。"""
        who = str(getattr(data, "caller_identity", "") or "")
        if is_app_identity(who):
            note_sync_app(who)
        snap = playstate.STATE.snapshot()
        return _reply(True, state=snap, now=snap["now"])

    handlers = {name: _handler(name) for name in ("pause", "resume", "stop", "replay", "seek", "skip")}
    handlers.update({"progress": _progress, "state": _state})
    for name, fn in handlers.items():
        try:
            room.local_participant.register_rpc_method(_RPC_PREFIX + name, fn)
        except Exception:
            log.exception("注册 RPC 失败: %s%s", _RPC_PREFIX, name)
    log.info("播放控制 RPC 已注册: %s", ", ".join(_RPC_PREFIX + n for n in handlers))
