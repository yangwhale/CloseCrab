"""播放控制口令直通播放器，不进模型。

用户（打字、说话、或者语音助手转过来的）只说了一句「暂停」「后退」这类口令时，
直接调 `BotVoiceClient.intent`（跟飞书按钮、App 同一套换算、同一个执行入口 `rpc`），回一句很短的确认，
**不进 worker**。查状态（在不在播、是不是暂停着）仍直接读 `closecrab.playback.output`。
效果跟飞书卡片上那五个按钮完全一样：暂停 / 继续（从断点）/ 重播当前段 /
前进 10 秒 / 后退 10 秒。

## 为什么放在 BotCore 最前面、拿 per-user lock 之前

bot 正在干长活的时候 lock 被占着，口令要排到长活结束才生效 —— 那就失去了意义。
播放器本身是线程安全的，跟 worker 也没有共享状态，抢在 lock 前面做没有竞态。

## 只认整句，不认「包含」

「暂停一下讲讲这个」是一个问题，不是口令。正常聊天里提到「暂停」两个字不能误触发，
所以只做**整句精确匹配**（去掉 channel/时间/来源前缀、标点、空白、大小写之后）。

## 「停」不是播放口令，「继续」要看播放器状态

Chris 2026-11-30 定的划分：「停」「停停」「stop」「停止」这一类**一律是急停任务**
（见 `stop_commands.py`），不在这张表里；「停一下」「先停一下」「别播了」这类
**一律是暂停播放**，不看播放器状态。

「继续」平时用来让 agent 接着干活，所以只在播放器**正在播或者暂停着**的时候才当
播放口令，播放器空闲时照常交给模型。其余口令不看状态：没在播就如实回「现在没有在播」。

## 句末语气词

语音转写常带语气词：「别播了呀」「停一下呀」。归一化时去掉**句末**的
「呀、啊、吧、嘛、哈、啦」再比对（可以连着好几个）。「了」是词的一部分
（「别播了」「不要了」），**不去**。

⚠️ 判「正在播或暂停」看的是 `progress()[2]`（`_state != IDLE`），**不是**
`progress() is not None`：播完之后播放器故意保留 fid 和位置（卡片的重播按钮要用），
`progress()` 那时仍然非 None。拿它判的话，播过一次之后「继续」就永远被吃掉了。

## 回执不能出声

回执是 `ControlReply`（str 子类）。各 channel 拿到它就只发文字、跳过 TTS 和
voice-summary —— 否则新合成的那句「已暂停」会把刚暂停的播放顶掉。
"""

from __future__ import annotations

import logging

from closecrab.core.playback_intent import (
    _NEED_ACTIVE, _NOT_PLAYING, _REPLIES, BACK, FORWARD, PAUSE, REPLAY, RESUME, ControlReply, match,
)

log = logging.getLogger("closecrab.core.playback_commands")


# ── 播放器接线 ─────────────────────────────────────────────────────────
# 拿不到 / 没起过的播放器一律当「空闲」。**不能**为了查一下状态就把播放器
# 实例化出来 —— `get_player()` 会起一条 20ms 的播放线程，没语音的 bot 不该有它。

def _playback():
    try:
        from closecrab.playback import output as playback
        return playback
    except Exception:
        log.debug("playback 模块不可用", exc_info=True)
        return None


def _player_started(pb) -> bool:
    return pb is not None and getattr(pb, "_player", None) is not None


def _progress(pb):
    if not _player_started(pb):
        return None
    try:
        return pb.progress()
    except Exception:
        log.debug("读播放进度失败", exc_info=True)
        return None


def _is_active(pb) -> bool:
    """正在播或暂停着（播放器还咬着一段音频）。播完 / 空闲 → False。"""
    pr = _progress(pb)
    return bool(pr and pr[2])


def _is_paused(pb) -> bool:
    if not _player_started(pb):
        return False
    try:
        return bool(pb.is_paused())
    except Exception:
        log.debug("问播放器是否暂停失败，按没暂停算", exc_info=True)
        return False


def _client():
    from closecrab.bot.voice_client import get_client
    return get_client()


#: 口令动作 → 意图（`BotVoiceClient.intent`）。跟飞书卡片按钮、App 上的同名键是同一个意图。
_INTENT = {PAUSE: "pause", RESUME: "resume", REPLAY: "replay", FORWARD: "forward", BACK: "rewind"}


def _do(pb, action: str) -> tuple[bool, str]:
    """执行动作，返回 (成功与否, fid)。

    2026-12-15 起走 `BotVoiceClient.intent`：按 App 的规则（`playstate.command_for` ＝ App 的 `CCPlaySync.command`）
    看服务端播放状态换算成同一条 `cc.playback.*`，再进唯一执行入口 `rpc` —— 跟飞书卡片按钮、App 一字不差。
    """
    if not _player_started(pb):
        return False, ""
    pr = _progress(pb)
    fid = pr[3] if pr else ""
    intent = _INTENT.get(action)
    if intent is None:
        return False, fid
    ok, _method = _client().intent(intent)
    return ok, fid


def try_handle(text: str) -> ControlReply | None:
    """是播放口令就执行并返回回执；不是（或者是有歧义的词但播放器空闲）返回 None。

    任何异常都吞掉并返回 None —— 这条旁路坏了，消息照常进模型，不能把对话卡死。
    """
    try:
        m = match(text)
        if m is None:
            return None
        action, word = m
        pb = _playback()
        if word in _NEED_ACTIVE and not _is_active(pb):
            log.info("口令「%s」但播放器空闲，交给模型", word)
            return None
        ok, fid = _do(pb, action)
        if ok:
            reply = _REPLIES[action]
        elif action == PAUSE and _is_paused(pb):
            reply = "⏸ 已经是暂停状态"
        elif action == RESUME and _is_active(pb) and not _is_paused(pb):
            reply = "▶️ 正在播"
        else:
            reply = _NOT_PLAYING
        log.info("播放口令「%s」→ %s ok=%s fid=%s", word, action, ok, fid)
        return ControlReply(reply, action=action, ok=ok, fid=fid)
    except Exception:
        log.warning("播放口令处理异常，交给模型", exc_info=True)
        return None
