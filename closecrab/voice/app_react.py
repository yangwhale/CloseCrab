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

bot 不知道、不触发一轮；飞书原消息也不同步（理由见设计稿 §13.3）。
"""

from __future__ import annotations

import json as _json
import re
from typing import Optional

RPC = "cc.react"
LINE_TOPIC = "cc.line.react"
CAP = "react"

#: 常用 6 个（编辑菜单第一页 / 卡片那一排）＋ 更多 12 个。两端同一张表（App `CCReactionRules`）。
COMMON = ("👍", "❤️", "😂", "🎉", "❓", "❌")
MORE = ("🤔", "👌", "👏", "🙏", "🔥", "💯", "👀", "✅", "😅", "😮", "😢", "👎")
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


def line_payload(line_id: str, reactions: dict) -> bytes:
    return _json.dumps({"v": 1, "id": line_id, "reactions": clean(reactions)}, ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")
