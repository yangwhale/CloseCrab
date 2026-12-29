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

"""A2UI 卡片（第一批：② 升级版选项卡 `<ask-form>`、③ 操作确认卡 `<confirm-action>`；第二批：场景卡 `<ui-card>`）。

设计见 `docs/a2ui-proposal.md`（以开头「12-29 已定」为准），跨端接口见
`docs/livekit-cross-end-contract.md` 的 `cc.ui` / `cc.ui.action` / §5g（卡片是聊天影子里的 `cck-` 行），
App 对接见 `docs/a2ui-app-handoff.md`。

| 模块 | 职责 |
|---|---|
| `a2ui` | 包官方 SDK：用 `a2ui.builder.v1_0` 构造组件、`a2ui.core.schema.v1_0` 构造消息，`a2ui.core` 严格校验 |
| `tags` | 回复里三种标签的**唯一**一份正则（BotCore 统一出口、voice 兜底都调这里） |
| `ask_form` | ② 的规格解析、卡片模板、文字版、回传还原成一句话 |
| `confirm` | ③ 的规格解析、一次性票据、卡片模板、文字版 |
| `cards` | `<ui-card>` 场景卡：模板白名单（bg_board / lesson / checklist / table / show）、data 校验、媒体 URL 白名单、文字版、回传还原 |
| `store` | 每张卡的当前状态（落盘），按状态现拼完整快照；处理 `cc.ui.action` |

只用 A2UI 官方 Basic 清单里的组件，不写自定义组件（12-29 已定第 2 条）。
"""
