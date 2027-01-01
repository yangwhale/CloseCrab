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

"""聊天行 id 的主体和 A2UI 卡片行前缀（纯函数 / 常量）。

聊天影子（`voice/app_chat_shadow.py`）、A2UI 状态存储（`ui/store.py`）、BotCore、两个通道都要起行 id，
以前都去 import 聊天影子借这两个名字，把 ui / core 拖到了上层（docs/architecture.md R5）。
"""

import secrets
import time


def new_line_body() -> str:
    """一行的 id 主体（设计稿 app-chat-pipeline §0.1 / S1）：`<毫秒 hex>-<8 位随机 hex>`。

    服务端起 id 的地方（`ccr-` / `ccm-` / `ccn-` / `ccu-` / `ccf-` 的主体、回复的 fid、飞书接手那一轮的合成消息 id）
    一律用它：只有毫秒的写法同一毫秒两行会撞，撞了影子按同 id 覆盖、两条消息并成一条。
    字符集 `[0-9a-f-]`、长 20 左右，满足 `app_files.valid_id`。"""
    return f"{int(time.time() * 1000):x}-{secrets.token_hex(4)}"


#: A2UI 卡片行的段 id 前缀（`cck-<id 主体>`）
UI_PREFIX = "cck"
