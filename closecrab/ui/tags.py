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

"""回复里卡片标签的**唯一一份**正则：`<ask-form>{JSON}</ask-form>`、`<confirm-action>{JSON}</confirm-action>`、
`<ui-card>{"template": …, "data": {…}}</ui-card>`（场景卡，`cards.py`）。

剥离点跟 `<ask-user>` 一样不止一个（BotCore 统一出口、后台回复、voice 开场白和 TTS 兜底），
全部调这里，免得哪一处漏了让 TTS 念出一串 JSON。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

__all__ = ["UITags", "extract_ui_tags", "strip_ui_tags"]

_PAIRED = re.compile(r"<\s*(ask-form|confirm-action|ui-card)\s*>(.*?)<\s*/\s*\1\s*>", re.IGNORECASE | re.DOTALL)
# 落单的开 / 闭标签（模型写漏了另一半）：只剥标签本身
_SINGLE = re.compile(r"<\s*/?\s*(?:ask-form|confirm-action|ui-card)\s*/?\s*>", re.IGNORECASE)


@dataclass
class UITags:
    text: str
    #: 每个 `<ask-form>` 的 JSON 解析结果；解析失败的是 `str`（错误说明）
    forms: list = field(default_factory=list)
    confirms: list = field(default_factory=list)
    #: 每个 `<ui-card>` 的 JSON（同上，失败是 `str`）
    cards: list = field(default_factory=list)
    #: 每个 `<ui-card>` 在**原文**里的 `(起, 止)`（跟 `cards` 一一对应）——讲课投屏按 show 卡切段用
    #: （`split_at`，`closecrab/ui/card_timing.py`）
    card_spans: list = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.forms or self.confirms or self.cards)


def _load(body: str):  # noqa: ANN202
    body = body.strip()
    # 模型偶尔包一层 ```json 代码块
    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", body)
    try:
        obj = json.loads(body)
    except ValueError as e:
        return f"JSON 解析失败: {e}"
    if not isinstance(obj, dict):
        return "标签内容必须是一个 JSON 对象"
    return obj


def extract_ui_tags(text: str) -> UITags:
    """剥掉所有卡片标签，取出各自的 JSON。没有标签 ⇒ 原文原样返回、`found` 为假。"""
    if not text or "<" not in text:
        return UITags(text or "")
    out = UITags(text)
    hit = False

    def _take(m: re.Match) -> str:
        nonlocal hit
        hit = True
        kind = m.group(1).lower()
        if kind == "ui-card":
            out.card_spans.append((m.start(), m.end()))
        {"ask-form": out.forms, "confirm-action": out.confirms, "ui-card": out.cards}[kind].append(_load(m.group(2)))
        return ""

    s = _PAIRED.sub(_take, text)
    s, n = _SINGLE.subn("", s)
    if not (hit or n):
        return out
    out.text = _tidy(s)
    return out


def _tidy(s: str) -> str:
    s = re.sub(r"[ \t]+\n", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def split_at(text: str, spans: list) -> list:
    """按给定的卡片位置（`card_spans` 里挑出来的，按先后）把原文切成 `len(spans) + 1` 段，每段剥掉所有卡片标签、
    收拾空白（同 `extract_ui_tags`）。段可能是空串（卡片在开头 / 结尾 / 两张卡挨着）。"""
    out, pos = [], 0
    for a, b in spans:
        out.append(text[pos:a])
        pos = b
    out.append(text[pos:])
    return [_tidy(_SINGLE.sub("", _PAIRED.sub("", t))) for t in out]


def strip_ui_tags(text: str) -> str:
    """只剥不取（voice 兜底、开场白）。"""
    return extract_ui_tags(text).text


def strip_voice_summary_and_file(text: str) -> str:
    """剥掉 <voice-summary> 和 <voice-file> 标签（飞书才用，voice 别念），
    以及举手标记 <ask-user…>、卡片标签 <ask-form> / <confirm-action>（BotCore 已统一剥过，这里兜底，
    正则只有 core/ask_user 和本文件各一份）、send-file / react 标签。

    原来在 `voice/livekit_io.py`（浏览器 /voice 通话），2027-01-02 那个模块归档前挪到这里（放 ui 不放
    core/speech：要调本文件的 `strip_ui_tags`，core 不能依赖 ui）。处理逻辑没改。"""
    from ..core.ask_user import strip_ask_user
    from ..core.send_file import strip as _strip_send_file
    from ..core.reactions import strip as _strip_react
    text = strip_ui_tags(text)
    text = re.sub(r"<voice-summary>.*?</voice-summary>", "", text, flags=re.DOTALL)
    text = re.sub(r"<voice-file>.*?</voice-file>", "", text)
    return _strip_react(_strip_send_file(strip_ask_user(text))).strip()
