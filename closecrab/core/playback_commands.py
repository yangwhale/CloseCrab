"""播放控制口令直通播放器，不进模型。

用户（打字、说话、或者语音助手转过来的）只说了一句「暂停」「后退」这类口令时，
直接调 `BotVoiceClient.intent`（跟飞书按钮、App 同一套换算、同一个执行入口 `rpc`），回一句很短的确认，
**不进 worker**。查状态（在不在播、是不是暂停着）仍直接读 `closecrab.voice.playback`。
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
import re

log = logging.getLogger("closecrab.core.playback_commands")

# 前进/后退：`intent("forward"/"rewind")` 不带 seconds，即 10 秒，跟飞书卡片按钮、
# App、手表同一个口径（`bot_voice_client.DEFAULT_SEEK_SECONDS`，Chris 12-09 13:03 统一）。回执文案「前进 10 秒」
# 跟着它走，改步长要一起改。

PAUSE, RESUME, REPLAY, FORWARD, BACK = "pause", "resume", "replay", "forward", "back"

# 口令表：动作 → 近义词。比对前两边都过一遍 normalize()。
_COMMANDS: dict[str, tuple[str, ...]] = {
    PAUSE: ("暂停播放", "暂停", "停一下", "先停一下", "别播了", "别念了", "pause"),
    RESUME: ("开始播放", "继续播放", "继续", "重新开始", "接着放", "接着念",
             "resume", "play"),
    REPLAY: ("重新播放", "重播", "从头播", "从头念", "再放一遍", "从头再播一遍", "再播一遍", "从头再放一遍", "再念一遍", "从头再念一遍", "能不能从头再播一遍", "从头开播", "从头放", "从头开始播", "重新开播", "再来一遍", "再放一次", "再播一次",
             "replay"),
    FORWARD: ("前进", "快进", "向前", "往前", "向前10秒", "快进一点", "forward"),
    BACK: ("后退", "快退", "向后", "往后", "向后10秒", "倒回去", "back", "rewind"),
}

# 跟任务控制撞车的词：只在播放器正在播 / 暂停着的时候才拦。
# 「停」不在这里也不在口令表里 —— 它一律是急停任务（stop_commands.py）。
_NEED_ACTIVE = frozenset({"继续"})

# 跟 bot.py 里 `_pure_text` 同一套前缀，外加 System 头（dirty restart 那种）。
_PREFIX_RE = re.compile(r"\[(?:channel|当前时间|位置|from|来自|system)[^\]]*\]", re.I)
# 标点、符号、空白统统去掉。保留字母数字和汉字。
_STRIP_RE = re.compile(r"[\W_]+", re.UNICODE)
# 句末语气词（去完标点之后再去）。「了」不在里面：它是「别播了」「不要了」的一部分。
_TRAIL_PARTICLES_RE = re.compile(r"[呀啊吧嘛哈啦]+$")

_REPLIES = {
    PAUSE: "⏸ 已暂停",
    RESUME: "▶️ 继续",
    REPLAY: "🔁 重新播放",
    FORWARD: "⏩ 前进 10 秒",
    BACK: "⏪ 后退 10 秒",
}
_NOT_PLAYING = "现在没有在播"


class ControlReply(str):
    """播放口令的回执。channel 见到它：只发文字，不进 TTS / voice-summary。

    做成 str 子类是为了不认识它的调用方（web、将来新加的 channel）照常当文本用。
    ⚠️ 任何字符串操作（strip、切片、拼接）都会退化成普通 str，所以 channel
    要在拿到 `handle_message` 返回值的**第一时间**判 `is_control_reply()`。
    """

    action: str = ""
    ok: bool = False
    fid: str = ""

    def __new__(cls, text: str, *, action: str, ok: bool, fid: str = ""):
        obj = super().__new__(cls, text)
        obj.action = action
        obj.ok = ok
        obj.fid = fid
        return obj


def is_control_reply(x) -> bool:
    return isinstance(x, ControlReply)


def normalize(text: str) -> str:
    """去前缀、去标点空白、去句末语气词、转小写。只剩「一句话的骨架」用来整句比对。"""
    if not text:
        return ""
    s = _PREFIX_RE.sub("", text)
    s = _STRIP_RE.sub("", s).lower()
    return _TRAIL_PARTICLES_RE.sub("", s)


_LOOKUP: dict[str, tuple[str, str]] = {}
for _action, _words in _COMMANDS.items():
    for _w in _words:
        _key = normalize(_w)
        assert _key not in _LOOKUP, f"口令重复: {_w}"
        _LOOKUP[_key] = (_action, _w)


def match(text: str) -> tuple[str, str] | None:
    """整句匹配。返回 (动作, 命中的口令原词) 或 None。不看播放器状态。"""
    key = normalize(text)
    if not key:
        return None
    return _LOOKUP.get(key)


# ── 播放器接线 ─────────────────────────────────────────────────────────
# 拿不到 / 没起过的播放器一律当「空闲」。**不能**为了查一下状态就把播放器
# 实例化出来 —— `get_player()` 会起一条 20ms 的播放线程，没语音的 bot 不该有它。

def _playback():
    try:
        from closecrab.voice import playback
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
    from closecrab.voice.bot_voice_client import get_client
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
