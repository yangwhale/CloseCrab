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

"""表情回应的两个方向（2026-12-16，App 表情回应第二期，Chris 16:02）。纯函数，不碰网络。

**用户 → bot**：用户给 bot 的回复点了表情，合成一条 `[系统通知]` 交给 bot 开一轮。飞书（`feishu._REACTION_TO_TEXT`）
和 App（`channels/livekit` 的 `cc.react`）共用这里的语义文字，两边说法一致：

    👍 ✅  认可 / 照办        ❌  否决 / 不要这么做        ❓  没看懂 / 要解释
    ❤️ 🎉 😂  情绪，简短回应   👌  确认收到（飞书）          🤔  深入分析（飞书）

App 网格里其余的表情只记录、不开一轮（`APP_TRIGGER` 之外）；撤回不触发；同一条回复短时间连点合并成一条（`livekit`）。

**bot → 用户**：bot 在回复里写 `<react emoji="❤️"/>`，BotCore 在统一出口剥掉（所有通道都剥），
把表情挂到「触发这一轮的那条用户消息」上：App 那条（影子 `reactions` ＋ `cc.line.react`）、飞书原消息（`_add_reaction`）、
Discord 原消息（`add_reaction`）。一轮只认第一个合法的；不在白名单里的只剥不挂。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# ── 用户 → bot：语义 ────────────────────────────────────────────────────────

_NOT_A_QUESTION = "这是用户的表态信号，不是新问题，也不是 yes/no 问题，不要回单字答案。"

#: 语义键 → (一句话语义, 怎么做)。飞书和 App 共用。
SEMANTICS: dict[str, tuple[str, str]] = {
    "approve": ("认可 / 做得对 / 照办",
                "如果那条回复在等用户拿主意或提了方案，按「批准」路径继续执行；如果只是汇报或闲聊，简短确认收到即可。"),
    "reject": ("否决 / 不要这么做",
               "停止或撤回那条回复里提议的、正在做的事，简短确认；拿不准用户要什么就问一句怎么改。"),
    "explain": ("没看懂 / 需要解释",
                "把那条回复讲清楚：换个说法、补上关键背景，不要原样重复。"),
    "emotion": ("情绪表达（喜欢 / 庆祝 / 好笑），不是指令",
                "简短回应一句即可（也可以只回一个表情），不要展开，也不要因此继续干活。"),
    "ack": ("确认收到", "简短回应即可，不要展开。"),
    "think": ("希望进一步分析或深入思考刚才的话题", "请展开分析。"),
}

#: App 上会开一轮的表情 → 语义键。不在这里的（网格里的 🤔 👌 👏 …）只记录、不触发。
APP_TRIGGER: dict[str, str] = {
    "👍": "approve", "✅": "approve",
    "❌": "reject",
    "❓": "explain",
    "❤️": "emotion", "🎉": "emotion", "😂": "emotion",
}

#: 飞书 emoji_type → (显示用的表情, 语义键)。emoji_type 都在飞书官方表情列表里
#: （open.feishu.cn「表情文案说明」emojis-introduce）：原来的 `X` / `QUESTION` / `AGREE` / `NO_GOOD` 不在表里，
#: 永远等不到，换成表里的 `CrossMark` / `WHAT` / `Yes` / `No`。`WHAT` 是按名字选的（官方表只列代号不列字形）。
FEISHU_TRIGGER: dict[str, tuple[str, str]] = {
    "THUMBSUP": ("👍", "approve"),
    "CheckMark": ("✅", "approve"),
    "Yes": ("Yes", "approve"),
    "LGTM": ("LGTM", "approve"),
    "CrossMark": ("❌", "reject"),
    "No": ("No", "reject"),
    "WHAT": ("❓", "explain"),
    "HEART": ("❤️", "emotion"),
    "PARTY": ("🎉", "emotion"),
    "LOL": ("😂", "emotion"),
    "OK": ("👌", "ack"),
    "THINKING": ("🤔", "think"),
}

SNIPPET_CHARS = 60


def snippet(text: str, n: int = SNIPPET_CHARS) -> str:
    """回复片段：压成一行，超了截断加「…」。"""
    s = re.sub(r"\s+", " ", text or "").strip()
    return s if len(s) <= n else s[:n].rstrip() + "…"


def notice(items: list[tuple[str, str]], snip: str = "", *, latest: bool = True) -> str:
    """合成交给 bot 的那条系统通知。`items` ＝ [(显示用的表情, 语义键)]，一般一个；同一条回复连点几个时合并成一条。

        [系统通知] 用户给你上一条回复（「方案 B 的显存估算是 92 GB…」）加了 👍 反应。语义：认可 / 做得对 / 照办。……
    """
    where = "上一条回复" if latest else "之前的一条回复"
    if snip:
        where += f"（「{snip}」）"
    emojis = " ".join(e for e, _ in items)
    if len(items) == 1:
        sem, todo = SEMANTICS[items[0][1]]
        body = f"语义：{sem}。{todo}"
    else:
        body = "语义：" + "；".join(f"{e} {SEMANTICS[k][0]}" for e, k in items) + "。按这几个信号合起来理解，一次回应即可。"
    return f"[系统通知] 用户给你{where}加了 {emojis} 反应。{body}{_NOT_A_QUESTION}"


def feishu_notice(emoji_type: str) -> str:
    """飞书 reaction → 系统通知。认识的走同一张语义表；不认识的给通用模板（原样保留原来的写法）。"""
    hit = FEISHU_TRIGGER.get(emoji_type)
    if hit:
        return notice([hit])
    return (f"[系统通知] 用户给你上一条回复加了 {emoji_type} emoji 反应。"
            f"这是用户的表态信号，不是新问题。如果上一条回复在等用户决策，"
            f"按这个 emoji 的语义推断意图；否则简短确认收到即可。不要回单字答案。")


# ── bot → 用户：`<react emoji="…"/>` ─────────────────────────────────────────

#: `<react emoji="❤️"/>` / `<react emoji='👍'></react>` / `<react emoji="✅">`。属性值不限内容，白名单在挂的时候判。
_TAG_RE = re.compile(
    r"<\s*react\b[^>]*?\bemoji\s*=\s*(?:\"([^\"]*)\"|'([^']*)')[^>]*?/?\s*>(?:\s*<\s*/\s*react\s*>)?",
    re.IGNORECASE)
#: 落单的 / 没写 emoji 的 / 闭合标签 —— 也剥掉，别露给用户。
_STRAY_RE = re.compile(r"<\s*/?\s*react\b[^>]*>", re.IGNORECASE)

#: bot 能挂的表情 → 飞书 emoji_type（都在官方表情列表里）。不在这里的只在 App 上挂，飞书不挂。
FEISHU_TYPE: dict[str, str] = {
    "👍": "THUMBSUP", "✅": "CheckMark", "❤️": "HEART", "😂": "LOL", "🎉": "PARTY",
    "❓": "WHAT", "❌": "CrossMark", "😏": "WITTY", "😎": "PROUD", "🤦": "FACEPALM",
    "🤭": "CHUCKLE", "🍉": "EatingFood", "🐶": "HUSKY", "🤔": "THINKING", "👌": "OK",
    "👏": "APPLAUSE", "🙏": "THANKS", "🔥": "Fire", "💯": "Hundred", "👀": "GLANCE",
    "😅": "EMBARRASSED", "😮": "WOW", "😢": "CRY", "👎": "ThumbsDown", "💪": "MUSCLE",
    "🙂": "SMILE", "😁": "BeamingFace", "😆": "LAUGH", "🤣": "LOL", "😊": "BLUSH",
    "😉": "WINK", "😜": "TRICK", "😝": "TONGUE", "🥰": "LOVE", "😍": "OBSESSED",
    "😘": "KISS", "😚": "SMOOCH", "🤗": "HUG", "🫡": "SaluteFace", "🤫": "SHHH",
    "😇": "INNOCENTSMILE", "🤓": "SMART", "🤑": "MONEY", "🥳": "Partying", "🤩": "PRAISE",
    "😋": "EatingFood", "🤤": "DROOL", "😌": "JOYFUL", "🙄": "LOOKDOWN", "😑": "SPEECHLESS",
    "😐": "DULL", "😶": "SILENT", "😳": "XBLUSH", "😬": "EMBARRASSED", "🥺": "WRONGED",
    "😔": "FROWN", "😞": "FROWN", "😭": "SOB", "😤": "HAUGHTY", "😠": "ANGRY",
    "😡": "SCOWL", "🤯": "SHOCKED", "😱": "TERROR", "😨": "PETRIFIED", "😓": "ColdSweat",
    "😰": "SWEAT", "😵": "DIZZY", "😷": "SICK", "🤢": "SICK", "🤮": "PUKE",
    "🤧": "SICK", "😴": "SLEEP", "😪": "DROWSY", "🥱": "YAWN", "🤷": "Shrug",
    "🤡": "ClownFace", "💀": "SKULL", "👋": "WAVE", "🤝": "SHAKE", "🤜": "FISTBUMP",
    "✌️": "YEAH", "🫰": "FINGERHEART", "🙌": "HIGHFIVE", "✋": "MeMeMe", "☝️": "OneSecond",
    "💔": "HEARTBROKEN", "💋": "LIPS", "🌹": "ROSE", "☀️": "GeneralSun", "🌙": "GeneralMoonRest",
    "🍋": "Lemon", "☕": "Coffee", "🍺": "BEER", "🧋": "BubbleTea", "🎂": "CAKE",
    "🎁": "GIFT", "🧧": "REDPACKET", "🏆": "Trophy", "💣": "BOMB", "🎆": "FIREWORKS",
    "🎵": "Music", "🏀": "Basketball", "⚽": "Soccer",
}


@dataclass
class ReactTag:
    text: str              # 剥干净的回复
    emoji: Optional[str]   # 第一个合法的（已过 `app_react.canonical`）；没有 / 都不合法 ⇒ None
    raw: list[str]         # 所有写了的 emoji 属性值（日志用）


def _tidy(text: str) -> str:
    """剥完标签后收拾：行尾空白、连续三行以上空行压成一行空行。"""
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse(text: str) -> ReactTag:
    """剥 `<react …/>`，取第一个白名单里的表情。没有标签时原样返回（不动空白）。"""
    from ..voice.app_react import canonical
    if not text or "react" not in text.lower():
        return ReactTag(text or "", None, [])
    raw: list[str] = []
    for m in _TAG_RE.finditer(text):
        raw.append((m.group(1) if m.group(1) is not None else m.group(2) or "").strip())
    if not raw and not _STRAY_RE.search(text):
        return ReactTag(text, None, [])
    out = _STRAY_RE.sub("", _TAG_RE.sub("", text))
    emoji = next((e for e in (canonical(r) for r in raw) if e), None)
    return ReactTag(_tidy(out), emoji, raw)


def strip(text: str) -> str:
    """只剥标签（要念出来的文字、后台回复用）。"""
    return parse(text).text
