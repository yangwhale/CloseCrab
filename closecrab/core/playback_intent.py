"""播放控制口令的识别（纯匹配，不碰播放器）。执行那一半在 `playback_commands.py`。

跟急停词表（`stop_commands.py`）、App 引用（`voice/app_quote.py`）、三个通道共用：它们只要判断
「这句是不是口令」和回执类型 `ControlReply`，不该为此把播放器拖进来（docs/architecture.md R3）。
为什么只认整句、「继续」为什么要看状态、回执为什么不能出声，见 `playback_commands.py` 的说明。
"""

from __future__ import annotations

import re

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
