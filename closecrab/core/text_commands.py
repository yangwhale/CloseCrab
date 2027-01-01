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

"""斜杠命令表（纯数据）。

- `_TEXT_COMMANDS`：主通道 host 自己处理的文本指令（`channels/host/commands.py` 的 `_handle_text_command`）；
- `_BOTCORE_COMMANDS`：BotCore 处理的讲课 / 投屏开关。

放在 core 是因为 App 的引用判定（`voice/app_quote.is_control_body`）也要查这两张表，
以前它为此反过来 import 主通道（docs/architecture.md R7）。
"""

#: 主通道的文本指令
_TEXT_COMMANDS = {"/status", "/end", "/restart", "/stop", "/docs", "/context", "/sessions", "/voice", "/cmp", "/low", "/medium", "/high", "/xhigh", "/model", "/think", "/mode", "/mcp", "/discordon", "/discordoff", "/zelloon", "/zellooff", "/hlson", "/hlsoff", "/lkon", "/lkoff"}

#: BotCore 处理的命令（讲课 / 投屏卡片开关）
_BOTCORE_COMMANDS = {"/cardsync", "/lecture", "/lstatus", "/lon", "/loff"}
