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

"""主通道 host：进度和状态卡片。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import logging
from datetime import datetime
from typing import Optional

from ...core.model_display import shorten_model_name as _shorten_model_name
from ...core.model_display import shorten_worker_name as _shorten_worker_name
from .feishu_cards import (
    _create_feishu_card_envelope,
)

log = logging.getLogger("closecrab.channels.host")


class ProgressCardsMixin:

    async def _finalize_progress_card(self, card_id: str, log_context: str = "") -> None:
        """安全终结进度卡片：先删除（带 timeout），失败则 patch 成 ✅ 完成态卡片。

        Why: fallback 路径里 _async_delete_message 之前是 silent except，飞书 API
        偶发失败会让卡片冻结在最后一帧 timer（用户看到的"357s 卡死"）。这里两段
        兜底：删失败就改成短的 "✅ 完成" 卡，至少让 UI 终结，不再误导用户。
        """
        if not card_id:
            return
        try:
            await asyncio.wait_for(
                self._async_delete_message(card_id), timeout=10,
            )
            return
        except Exception as e:
            log.warning(
                f"Progress card delete failed "
                f"(card_id={card_id}, ctx={log_context}): {type(e).__name__}: {e}"
            )
        try:
            done_card = self._build_progress_card(
                current_action="✅ 已完成", history=[], elapsed=0,
                header_text="✅ 完成", usage={},
            )
            await asyncio.wait_for(
                self._async_update_card(card_id, done_card), timeout=5,
            )
        except Exception as e:
            log.warning(
                f"Progress card terminal-patch fallback also failed "
                f"(card_id={card_id}, ctx={log_context}): {type(e).__name__}: {e}"
            )

    # ── Interactive Cards ──

    def _build_status_card(self, info: dict) -> dict:
        """构建 /status 状态卡片。"""
        bot_name = info.get("bot_name", "default")
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"Bot Status: {bot_name}"},
                "template": "green",
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Status:** Online"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Workers:** {info.get('active_workers', 0)}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Model:** {_shorten_model_name(info.get('backbone_model', '')) or '?'}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Worker:** {info.get('worker_type', 'claude')}"}},
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": f"Checked at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"},
                    ],
                },
            ],
        }

    def _build_context_card(
        self, usage: dict, user_key: str, audit_data: Optional[dict] = None,
    ) -> dict:
        """构建 /context 上下文使用量卡片。

        audit_data: prompt-audit.py --json 输出, 含 9 段 token breakdown.
        缺失则只显示总量 (向后兼容).
        """
        total = usage["total_context_tokens"]
        window = usage["context_window"]
        pct = usage["usage_pct"]

        bar_len = 20
        filled = int(bar_len * pct / 100)
        bar = "█" * filled + "░" * (bar_len - filled)

        if pct < 50:
            template = "green"
        elif pct < 80:
            template = "orange"
        else:
            template = "red"

        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"`{bar}` **{pct}%**\n"
                        f"**{total:,}** / {window:,} tokens\n"
                        f"Input: {usage['input_tokens']:,} | "
                        f"Cache read: {usage['cache_read_input_tokens']:,} | "
                        f"Cache create: {usage['cache_creation_input_tokens']:,}\n"
                        f"Output: {usage['output_tokens']:,} | "
                        f"Turns: {usage['turns']} | "
                        f"Cost: ${usage['cost_usd']:.4f}"
                    ),
                },
            },
        ]

        # Cold-start prompt breakdown (audit_data 来自 prompt-audit.py --json)
        if audit_data and "sections" in audit_data:
            sections = audit_data["sections"]
            est_total = sum(s.get("est_tokens", s.get("tokens", 0)) for s in sections.values())
            # 按 token 降序排
            sorted_secs = sorted(
                sections.items(),
                key=lambda x: -x[1].get("est_tokens", x[1].get("tokens", 0)),
            )
            # markdown table 格式 — 飞书 lark_md 会自动转 column_set
            lines = [
                f"---",
                f"**Cold-start prompt breakdown** (估算 {est_total:,} tokens):",
                f"",
                f"| 段 | tokens | 占比 |",
                f"|---|---|---|",
            ]
            for name, s in sorted_secs:
                tk = s.get("est_tokens", s.get("tokens", 0))
                pct_sec = 100 * tk / est_total if est_total else 0
                # 去掉前缀数字 "1. "
                clean_name = name.split(". ", 1)[-1] if ". " in name else name
                lines.append(f"| {clean_name} | {tk:,} | {pct_sec:.1f}% |")
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": "\n".join(lines)},
            })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "Context Window Usage"},
                "template": template,
            },
            "elements": elements,
        }

    def _build_sessions_card(
        self,
        lines: list[str],
        options: list[dict],
        *,
        expected_user_open_id: Optional[str] = None,
        expected_chat_id: Optional[str] = None,
        expected_chat_type: Optional[str] = None,
    ) -> dict:
        """构建 /sessions 卡片（含下拉切换）。"""
        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "\n".join(lines[:20]),
                },
            },
        ]

        if options:
            elements.append({"tag": "hr"})
            elements.append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "切换到..."},
                        "options": [
                            {
                                "text": {"tag": "plain_text", "content": opt["text"][:30]},
                                "value": opt["value"],
                            }
                            for opt in options
                        ],
                        "value": _create_feishu_card_envelope(
                            "switch_session",
                            expected_user_open_id=expected_user_open_id,
                            expected_chat_id=expected_chat_id,
                            expected_chat_type=expected_chat_type,
                        ),
                    },
                ],
            })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "All Sessions"},
                "template": "blue",
            },
            "elements": elements,
        }

    def _build_progress_card(self, current_action: str, history: list, elapsed: float = 0,
                             header_text: str = "⏳ 处理中...", usage: dict | None = None,
                             reply_text: str = "") -> dict:
        """构建实时进度卡片 (Living Progress Card)。

        Args:
            reply_text: 流式回复正文（CC 每个 LLM turn 输出的 text 累积）。非空时
                在进度区下方插入「💬 实时回复」段，让用户看到字"打字机式"逐段
                填充而不是憋几十秒突然 pop。Truncate 到最后 1500 字符避免卡片
                JSON 超 28KB（飞书上限）。
        """
        u = usage or {}
        ctx_pct = u.get("usage_pct", 0)
        turns = u.get("turns", 0)

        elements = []

        # 已完成步骤，保留最近 5 条，正常显示（不加删除线）
        if history:
            done_text = "\n".join(history[-5:])
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": done_text},
            })

        # 当前步骤（加粗高亮）
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**{current_action}**"},
        })

        # V1.2 (2026-05-21): 流式回复预览段已移除, 防止跟独立 final reply 消息重复
        # (Chris UX 反馈: 上下两段显示一样的东西). `reply_text` 参数保留兼容 caller,
        # `on_text_chunk` / `_pending_reply_text` 也保留 (未来可能用于其他渲染需求).
        # 用户体验: 卡片只显示 Steps (tool 调用) + status, final reply 走独立消息.
        _ = reply_text  # 显式标记参数仍被接收 (静默 unused 警告)

        # 底部状态栏：耗时 · 上下文 · 轮次 · Worker · Model
        elements.append({"tag": "hr"})
        time_str = f"{elapsed:.0f}s" if elapsed >= 1 else "刚开始"
        wt = u.get("worker_type", "")
        w_label = _shorten_worker_name(wt)
        # 优先用 sessions.json 里的真实 model（OpenClaw 路径），fallback backbone_model
        m_label = _shorten_model_name(u.get("session_model") or u.get("backbone_model", ""))
        parts = [f"⏱ {time_str}", f"📊 ctx {ctx_pct:.0f}%", f"🔄 T{turns}"]
        if w_label:
            parts.append(f"👷 {w_label}")
        if m_label:
            parts.append(f"🧠 {m_label}")
        elements.append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": " · ".join(parts)}],
        })

        # header 只保留螃蟹动画文字，不追加 ctx 百分比

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": header_text},
                "template": "turquoise",
            },
            "elements": elements,
        }

    def _build_error_card(self, error: str, context: str = "") -> dict:
        """构建错误卡片（红色醒目）。"""
        elements = [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**{error}**"},
            },
        ]

        if context:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": context},
            })

        elements.append({"tag": "hr"})
        elements.append({
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": f"{datetime.now().strftime('%H:%M:%S')} | 如需帮助请重试"},
            ],
        })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "⚠️ 出错了"},
                "template": "red",
            },
            "elements": elements,
        }
