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

"""App「表情回应」第一期的纯逻辑（2026-12-16，Chris 14:42 / 14:46「最小可用」）。

设计稿：App 仓库 `docs/quote-design.md` §13。只给 bot 回复点表情，一人可以点多个不同的，再点一下撤回。

    RPC      `cc.react` `{v:1, id, emoji, on}` → `{ok, id, reactions}`（`channels/livekit.py` 注册）
    数据包    `cc.line.react` `{v:1, id, reactions}`：整份状态，发给房间里所有 App
    影子      行上可缺字段 `reactions: {emoji: ts}`（`app_chat_shadow.set_reaction`）

第二期（12-16 16:02）：常用排里的 7 个会让 bot 开一轮（语义表 `core/reactions.py`，同一条回复 2 秒内连点合并、
撤回不触发，`channels/livekit.py`）；bot 也能回点用户的消息（`<react emoji="…"/>`，影子 user 行的 `reactions`、
同一个 `cc.line.react` 数据包，多一个 `by:"bot"` 和 `hint`）。飞书原消息仍不同步用户在 App 上点的表情。
"""

from __future__ import annotations

import json as _json
import re
from typing import Optional

RPC = "cc.react"
LINE_TOPIC = "cc.line.react"
CAP = "react"

#: 只有 COMMON 触发新一轮；顺序同 App CCReactionRules.catalog。
COMMON = ("👍", "✅", "❤️", "😂", "🎉", "❓", "❌")
MORE = (
    "😏", "😎", "🤦", "🤭", "🍉", "🐶", "🤔", "👌", "👏", "🙏", "🔥", "💯",
    "👀", "😅", "😮", "😢", "👎", "💪", "🙂", "😁", "😆", "🤣", "😊", "😉",
    "😜", "😝", "🥰", "😍", "😘", "😚", "🤗", "🫡", "🤫", "😇", "🤓", "🤑",
    "🥳", "🤩", "😋", "🤤", "😌", "🙄", "😑", "😐", "😶", "😳", "😬", "🥺",
    "😔", "😞", "😭", "😤", "😠", "😡", "🤯", "😱", "😨", "😓", "😰", "😵",
    "😷", "🤢", "🤮", "🤧", "😴", "😪", "🥱", "🤷", "🤡", "💀", "👋", "🤝",
    "🤜", "✌️", "🫰", "🙌", "✋", "☝️", "💔", "💋", "🌹", "☀️", "🌙", "🍋",
    "☕", "🍺", "🧋", "🎂", "🎁", "🧧", "🏆", "💣", "🎆", "🎵", "🏀", "⚽",
)
ALLOWED = COMMON + MORE

_VS16 = "\ufe0f"   # 变体选择符 16（❤️ ＝ U+2764 U+FE0F）
#: 去掉变体符后的写法 → 表里的写法（App 那边 `❤` / `❤️` 都认）。
_CANON = {e.replace(_VS16, ""): e for e in ALLOWED}
_ID_RE = re.compile(r"^[0-9A-Za-z_.:-]{1,128}$")   # 同 app_quote._ID_RE


def canonical(emoji) -> Optional[str]:  # noqa: ANN001
    """白名单里的写法；不认识返回 None。"""
    if not isinstance(emoji, str):
        return None
    return _CANON.get(emoji.strip().replace(_VS16, ""))


def parse_request(payload) -> tuple[Optional[dict], str]:  # noqa: ANN001
    """`cc.react` 入参 → `({id, emoji, on}, "")`；不合法 → `(None, "bad_request")`。"""
    try:
        req = _json.loads(payload or "{}")
    except Exception:  # noqa: BLE001
        return None, "bad_request"
    if not isinstance(req, dict) or req.get("v", 1) != 1:
        return None, "bad_request"
    lid, emoji, on = req.get("id"), canonical(req.get("emoji")), req.get("on", True)
    if not isinstance(lid, str) or not _ID_RE.fullmatch(lid) or emoji is None or not isinstance(on, bool):
        return None, "bad_request"
    return {"id": lid, "emoji": emoji, "on": on}, ""


def clean(reactions) -> dict:  # noqa: ANN001
    """影子 / 回包里的 `reactions`：只留白名单里的表情，值是 unix 秒（float）。"""
    if not isinstance(reactions, dict):
        return {}
    out: dict = {}
    for k, v in reactions.items():
        e = canonical(k)
        if e and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[e] = round(float(v), 3)
    return out


def apply(reactions, emoji: str, on: bool, now: float) -> dict:  # noqa: ANN001
    """点 / 撤回一个表情后的整份状态。已经点过再点 on 不改时间（幂等）。"""
    out = clean(reactions)
    if on:
        out.setdefault(emoji, round(now, 3))
    else:
        out.pop(emoji, None)
    return out


#: 同一条回复连点的合并窗口（秒）：窗口里最后一下之后再等这么久才开一轮。
DEBOUNCE_SEC = 2.0
#: `cc.line.react` 里 `hint` 的长度（user 行正文开头）。App 本机打的字是 SDK 起的 UUID、跟影子 `cca-<流 id>` 对不上，
#: 按这段开头找本机那一行（同 App `CCQuoteRules.target` 的 40 字）。
HINT_CHARS = 40


def line_payload(line_id: str, reactions: dict, *, by_bot: bool = False, hint: str = "",
                 rrev: int | None = None) -> bytes:
    """`cc.line.react`。`by_bot`：bot 给用户那行点的（第二期），带 `by:"bot"`，user 行再带 `hint`（正文开头）。
    `rrev`：表情版本（S4，影子行的 rrev），新 App 按它判新旧；老 App 忽略。"""
    obj: dict = {"v": 1, "id": line_id, "reactions": clean(reactions)}
    if isinstance(rrev, int):
        obj["rrev"] = rrev
    if by_bot:
        obj["by"] = "bot"
        h = (hint or "").strip()[:HINT_CHARS]
        if h:
            obj["hint"] = h
    return _json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


class Debouncer:
    """同一条回复短时间连点合并成一轮（纯逻辑，时钟由调用方给）。

    - `click(id, emoji, on, now)`：只管会开一轮的表情（`core/reactions.APP_TRIGGER`），别的直接忽略。
      点 ⇒ 记下（按点的先后，重复点不重复记），窗口从这一下重新算；撤回 ⇒ 从待发里去掉，去光了整条作废。
    - `due(now)`：窗口到了的 `[(id, [emoji…])]`，取走即删。调用方发之前再按影子现状过一遍（窗口里在别的设备撤了的不发）。
    """

    def __init__(self, window: float = DEBOUNCE_SEC):
        self.window = window
        self._pending: dict[str, tuple[list[str], float]] = {}

    def click(self, line_id: str, emoji: str, on: bool, now: float) -> bool:
        """返回这一下是不是排进了待发（调用方据此安排 `window` 秒后来取）。"""
        from ..core.reactions import APP_TRIGGER
        if emoji not in APP_TRIGGER:
            return False
        items, _ = self._pending.get(line_id, ([], now))
        if on:
            items = items + [emoji] if emoji not in items else items
            self._pending[line_id] = (items, now)
            return True
        items = [e for e in items if e != emoji]
        if items:
            self._pending[line_id] = (items, self._pending[line_id][1])
        else:
            self._pending.pop(line_id, None)
        return False

    def due(self, now: float) -> list[tuple[str, list[str]]]:
        out = [(k, v[0]) for k, v in self._pending.items() if now - v[1] >= self.window - 1e-6]
        for k, _ in out:
            del self._pending[k]
        return out

    def pending(self) -> dict:
        return {k: list(v[0]) for k, v in self._pending.items()}
