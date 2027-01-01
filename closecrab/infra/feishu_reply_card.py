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

"""飞书富文本回复卡片（纯函数，不连飞书）：markdown → 卡片 JSON。表格→column_set，分隔线→hr，标题→header。

原来是 `HostChannel` 的静态方法。`infra/feishu_notify.py`（bot 不在时直发飞书）也要用，
以前为此反过来 import 主通道（docs/architecture.md R6）。`HostChannel._build_reply_card` 仍是它的别名。
"""

import re

_MD_PATTERN = re.compile(r'\*\*|`[^`]|~~|\[.+?\]\(.+?\)')
# 与 OpenClaw shouldUseCard 完全对齐：fenced 代码块 OR markdown 表格（含分隔行）
_CARD_REQUIRED_PATTERN = re.compile(
    r'```[\s\S]*?```|\|.+\|[\r\n]+\|[-:| ]+\|'
)


def _md_table_to_column_sets(table_lines: list[str]) -> list[dict]:
    """将 markdown 表格转换为 column_set 元素列表（真正的表格效果）。"""
    # 解析表头
    headers = [h.strip() for h in table_lines[0].strip('|').split('|')]
    headers = [h for h in headers if h]  # 去掉空字符串
    # 跳过分隔行（|---|---|）
    data_start = 1
    if len(table_lines) > 1 and re.match(r'^[\s|:\-]+$', table_lines[1]):
        data_start = 2
    rows = []
    for line in table_lines[data_start:]:
        cells = [c.strip() for c in line.strip('|').split('|')]
        cells = [c for c in cells if c or cells.index(c) > 0]  # 保留非空
        # 去掉首尾空字符串（split('|') 产生的）
        if cells and cells[0] == '':
            cells = cells[1:]
        if cells and cells[-1] == '':
            cells = cells[:-1]
        rows.append(cells)

    num_cols = len(headers)
    elements = []

    def _make_row(cells: list[str], bold: bool = False, bg: str = 'default') -> dict:
        columns = []
        for ci in range(num_cols):
            cell_text = cells[ci] if ci < len(cells) else ''
            # column_set 内的 lark_md 不支持行内代码，去掉反引号
            cell_text = cell_text.replace('`', '')
            if bold:
                cell_text = f'**{cell_text}**'
            columns.append({
                'tag': 'column',
                'width': 'weighted',
                'weight': 1,
                'vertical_align': 'center',
                'elements': [{
                    'tag': 'div',
                    'text': {'tag': 'lark_md', 'content': cell_text}
                }]
            })
        return {
            'tag': 'column_set',
            'flex_mode': 'none',
            'background_style': bg,
            'columns': columns,
        }

    # 表头行
    elements.append(_make_row(headers, bold=True, bg='grey'))
    # 数据行（灰白交替）
    for ri, row in enumerate(rows):
        bg = 'default' if ri % 2 == 0 else 'grey'
        elements.append(_make_row(row, bold=False, bg=bg))

    return elements

def _flush_text_buffer(buf: list[str], elements: list[dict]):
    """将累积的文本行 flush 为 div + lark_md 元素。"""
    text = '\n'.join(buf).strip()
    if not text:
        return
    while text:
        if len(text) <= 4500:
            elements.append({
                'tag': 'div',
                'text': {'tag': 'lark_md', 'content': text}
            })
            break
        split_at = text.rfind('\n', 0, 4500)
        if split_at == -1:
            split_at = 4500
        elements.append({
            'tag': 'div',
            'text': {'tag': 'lark_md', 'content': text[:split_at]}
        })
        text = text[split_at:].lstrip('\n')

def build_reply_card(text: str) -> dict:
    """构建富文本回复卡片。表格→column_set，分隔线→hr，标题→header。"""
    lines = text.split('\n')

    # 提取第一个 # 标题作为卡片 header
    header_title = None
    content_lines = []
    for line in lines:
        if header_title is None:
            m = re.match(r'^#{1,2}\s+(.+)$', line)
            if m:
                header_title = m.group(1).strip()
                continue
        content_lines.append(line)

    # 逐行解析，直接生成元素列表
    elements = []
    text_buf = []  # 累积普通文本行
    i = 0
    while i < len(content_lines):
        line = content_lines[i]

        # 分隔线 --- 或 ────── → flush + hr
        if re.match(r'^[─━\-]{3,}$', line.strip()):
            _flush_text_buffer(text_buf, elements)
            text_buf = []
            elements.append({'tag': 'hr'})
            i += 1
            continue

        # ## Header → **Header**
        m = re.match(r'^#{1,6}\s+(.+)$', line)
        if m:
            text_buf.append(f'**{m.group(1)}**')
            i += 1
            continue

        # markdown 表格 → flush text，然后生成 column_set
        if re.match(r'^\s*\|.+\|', line):
            _flush_text_buffer(text_buf, elements)
            text_buf = []
            table_lines = []
            while i < len(content_lines) and re.match(r'^\s*\|.+\|', content_lines[i]):
                table_lines.append(content_lines[i])
                i += 1
            elements.extend(_md_table_to_column_sets(table_lines))
            continue

        # 代码块 ```...``` → 单独用 markdown 组件渲染
        # 飞书 lark_md(div.text)不支持 fenced code block, 会把 ``` 围栏和内容
        # 原样当普通文字吐出来; 而 markdown 组件(tag: markdown)支持代码块(7.6+)。
        # 所以这里先 flush 前面的普通文本(继续走 lark_md), 代码块自己走 markdown。
        # 官方语法对照见 docs: lark_md ⊂ markdown 组件。
        if line.strip().startswith('```'):
            _flush_text_buffer(text_buf, elements)
            text_buf = []
            code_lines = [line]
            i += 1
            while i < len(content_lines):
                code_lines.append(content_lines[i])
                if content_lines[i].strip().startswith('```'):
                    i += 1
                    break
                i += 1
            else:
                # 未闭合围栏: 补一个, 避免 markdown 组件解析异常
                code_lines.append('```')
            elements.append({
                'tag': 'markdown',
                'content': '\n'.join(code_lines),
            })
            continue

        # > 引用 → 💬 粗体
        m2 = re.match(r'^>\s*(.+)$', line)
        if m2:
            text_buf.append(f'**💬 {m2.group(1)}**')
            i += 1
            continue

        text_buf.append(line)
        i += 1

    # flush 剩余文本
    _flush_text_buffer(text_buf, elements)

    card = {
        'config': {'wide_screen_mode': True},
        'elements': elements,
    }
    if header_title:
        card['header'] = {
            'title': {'tag': 'plain_text', 'content': header_title},
            'template': 'indigo',
        }
    return card
