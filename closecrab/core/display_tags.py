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

"""`<display>…</display>`：只显示、不念的块（Chris 2027-01-01 13:03）。

回复里的技术细节（提交号、文件路径、符号名、命令、表格）放进这个块：
**显示**那份去掉标签、留内容；**念**那份连标签带内容一起删。每段内容只出现一次 ——
要么念，要么只显示（不是 `<voice-summary>` 那种「念全文再念一遍总结」，那个早被否了）。

两种用法：

- 整段文字：`split(text) -> (shown, spoken)`、`strip_tags`、`drop_blocks`。
- 流式（一段一段来，开闭标签可能被切在两段中间）：`DisplayFilter(keep_content=…)`，
  `feed(chunk)` 返回这次能放出去的部分，最后 `flush()`。标签的前半截留在缓冲里等下一段。

规则：
- 标签不分大小写，`>` 前可以有空白（`<display >`）。
- **没闭合**的 `<display>`：后面全部算块内 —— 念的那份全删（宁可少念，不念满屏哈希），显示的那份照常显示。
- 多出来的 `</display>`：只删标签。块里再写 `<display>`：只删标签、仍在块内。
- 紧贴在反引号后面的标签（`` `<display>` ``）当字面文字，不当标签 —— bot 讲这个功能本身时不至于把后文吞掉。
- 标签单独占一行时，连那一行的换行一起去掉，显示上不留空行。
"""

from __future__ import annotations

import re

_TAG_RE = re.compile(r"</?display\s*>", re.IGNORECASE)
_PREFIXES = ("<display", "</display")


def has_tags(text: str) -> bool:
    return bool(text) and _TAG_RE.search(text) is not None


def _maybe_tag_prefix(s: str) -> bool:
    """`s`（以 `<` 开头、到缓冲末尾）可能是一个还没来全的标签吗。"""
    low = s.lower()
    for t in _PREFIXES:
        if t.startswith(low):
            return True
        if low.startswith(t) and not low[len(t):].strip():
            return True
    return False


class DisplayFilter:
    """流式过滤器。`keep_content=True` ⇒ 显示用（去标签留内容）；False ⇒ 念用（块内全删）。"""

    def __init__(self, keep_content: bool):
        self.keep = keep_content
        self.inside = False
        self._buf = ""
        self._prev = ""          # 上一个已消费的输入字符（判反引号、判行首）
        self._skip_nl = False    # 上一段以「单独一行的标签」结尾：下一段开头的换行吃掉

    def feed(self, chunk: str) -> str:
        self._buf += chunk or ""
        return self._drain(final=False)

    def flush(self) -> str:
        return self._drain(final=True)

    def _drain(self, final: bool) -> str:
        buf = self._buf
        out: list[str] = []
        i = 0

        def emit(s: str) -> None:
            if s and (self.keep or not self.inside):
                out.append(s)

        def prev_at(j: int) -> str:
            return buf[j - 1] if j > 0 else self._prev

        while i < len(buf):
            if self._skip_nl:
                self._skip_nl = False
                if buf[i] == "\n":
                    i += 1
                    continue
            j = buf.find("<", i)
            if j < 0:
                emit(buf[i:])
                i = len(buf)
                break
            emit(buf[i:j])
            m = _TAG_RE.match(buf, j)
            if m is None:
                if not final and _maybe_tag_prefix(buf[j:]):
                    i = j          # 可能是被切开的标签：留到下一段
                    break
                emit("<")
                i = j + 1
                continue
            if prev_at(j) == "`":  # 行内代码里的字面标签
                emit(m.group(0))
                i = m.end()
                continue
            line_start = prev_at(j) in ("", "\n")
            self.inside = not m.group(0).startswith("</")
            i = m.end()
            if line_start:
                if i < len(buf):
                    if buf[i] == "\n":
                        i += 1
                elif not final:
                    self._skip_nl = True
        if i > 0:
            self._prev = buf[i - 1]
        self._buf = buf[i:]
        if final and self._buf:
            emit(self._buf)        # 到最后也没凑成标签：当普通文字
            self._buf = ""
        if final:
            self._skip_nl = False
        return "".join(out)


def _run(text: str, keep: bool) -> str:
    f = DisplayFilter(keep)
    return f.feed(text or "") + f.flush()


def strip_tags(text: str) -> str:
    """显示用：去掉标签、留内容。没有标签原样返回。"""
    if not has_tags(text):
        return text or ""
    return _run(text, True)


def drop_blocks(text: str) -> str:
    """念用：块（含标签）整个删掉；没闭合的从 `<display>` 删到末尾。没有标签原样返回。"""
    if not has_tags(text):
        return text or ""
    return _run(text, False).strip()


def split(text: str) -> tuple[str, str]:
    """`(显示的, 念的)`。"""
    return strip_tags(text), drop_blocks(text)
