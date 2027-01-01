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

"""BotCore 的斜杠命令的实现（打断、结束会话、压缩、effort / model / thinking / 权限、MCP、切会话）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import logging



log = logging.getLogger("closecrab.core.bot")


class CommandsMixin:

    async def interrupt_worker(self, user_key: str) -> bool:
        """急刹车：中断本 bot 所有忙碌的 worker。

        @谁谁停 → 谁就停。每个 bot 只管自己的 worker。
        """
        # 立即切断语音输出与 TTS 排队
        # 只停播、不清队列（跟原来一样）；语音模块没加载过就什么都不做，见 interrupt。
        try:
            from closecrab.bot.voice_client import get_client
            get_client().interrupt("stop", queue="keep")   # 三路一起停，不只是 Discord
        except Exception as e:
            log.debug(f"Sidecar interrupt failed: {e}")

        interrupted = False
        for wk, worker in list(self._workers.items()):
            if worker.is_busy or wk == user_key:
                if worker.is_busy:
                    # 这一轮的日志收尾时记 `interrupted`，跟出错分开（步骤详情页信息条）。
                    self._interrupted_turns.add(wk)
                sid_before = worker.session_id
                log.info(f"interrupt_worker: stopping worker {wk}, "
                         f"session_id={sid_before}, alive={worker.is_alive()}")
                await worker.interrupt()
                log.info(f"interrupt_worker: done, session_id={worker.session_id} "
                         f"(preserved={worker.session_id == sid_before})")
                interrupted = True
        return interrupted

    async def end_session(self, user_key: str) -> str:
        """结束用户的当前 session 并归档。"""
        if user_key in self._workers:
            worker = self._workers[user_key]
            session_id = worker.session_id
            await worker.stop()
            del self._workers[user_key]
            self._recall_seen.pop(user_key, None)  # 新对话重新召回
            if session_id:
                self.session_mgr.archive(user_key, session_id)
            return "Session ended. Use /sessions to view history."
        return "No active session."

    async def compact_user_session(self, user_key: str) -> str:
        """触发 user 当前 session 的 manual /compact。

        直接调 worker.send("/compact")，**绕过** handle_message 的 S1 recall
        和 dirty-restart wrapper —— 必须发裸 "/compact"，CC binary 才会 intercept
        为 slash command 而不是当文本传给 LLM。
        """
        if user_key not in self._workers:
            return "No active session to compact."
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "send"):
            return f"Worker {type(worker).__name__} does not support /compact."
        try:
            result = await worker.send("/compact")
        except Exception as e:
            log.error(f"compact_user_session failed: {e}")
            return f"Compact failed: {e}"
        return result or "Compacted (no result text)"

    async def set_effort(self, user_key: str, level: str) -> str:
        """设置 user 当前 session 的 effort level (low/medium/high/xhigh)。

        走 worker.set_effort_level()，发 apply_flag_settings control_request
        （交互式 client 改 effort 的同款机制）。**不能用 /effort slash**：headless
        stream-json 模式下 /effort 命中 local-jsx 变体被 gate，返回 "isn't
        available in this environment"。control_request 对**下一条消息**生效。
        仅 claude worker 支持；其他 worker 返回不支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再设。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_effort_level"):
            return f"Worker {type(worker).__name__} 不支持 effort（仅 claude worker）。"
        try:
            await worker.set_effort_level(level)
        except Exception as e:
            log.error(f"set_effort failed: {e}")
            return f"设置失败: {e}"
        return f"✅ effort → {level}（对下一条消息生效）"

    async def set_model(self, user_key: str, model: str) -> str:
        """运行时热切当前 session 的模型，**不重启、不丢 session**。

        走 worker.set_model_live()，发 set_model control_request（binary 直接改
        mainLoopModelForSession）。换 model 一直是重启第一大理由，这条让它零重启。
        model 传 alias（剥掉 @ 后缀）或 "default"。对**下一条消息**生效。
        仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再切。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_model_live"):
            return f"Worker {type(worker).__name__} 不支持热切 model（仅 claude worker）。"
        alias = model.split("@", 1)[0].strip()
        if not alias:
            return "model 不能为空。用法 `/model <alias>` 或 `/model default`。"
        try:
            await worker.set_model_live(alias)
        except Exception as e:
            log.error(f"set_model failed: {e}")
            return f"切换失败: {e}"
        return f"✅ model → {alias}（对下一条消息生效，无需重启）"

    async def set_thinking(self, user_key: str, n: int) -> str:
        """设当前 session 思考预算上限，对下一条消息生效，不重启不丢 session。

        走 worker.set_thinking_live()，发 set_max_thinking_tokens control_request。
        比 effort 更细：语音模式调低秒回，文字恢复高值。仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再设。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_thinking_live"):
            return f"Worker {type(worker).__name__} 不支持 thinking 预算（仅 claude worker）。"
        try:
            await worker.set_thinking_live(n)
        except Exception as e:
            log.error(f"set_thinking failed: {e}")
            return f"设置失败: {e}"
        return f"✅ thinking 上限 → {n} tokens（对下一条消息生效）"

    async def set_permission_mode_cmd(self, user_key: str, mode: str) -> str:
        """切当前 session 权限模式，对下一条消息生效，不重启不丢 session。

        走 worker.set_permission_mode_live()，发 set_permission_mode control_request。
        mode: default / plan / acceptEdits / bypassPermissions。仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再切。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_permission_mode_live"):
            return f"Worker {type(worker).__name__} 不支持权限模式切换（仅 claude worker）。"
        try:
            await worker.set_permission_mode_live(mode)
        except Exception as e:
            log.error(f"set_permission_mode failed: {e}")
            return f"切换失败: {e}"
        return f"✅ 权限模式 → {mode}（对下一条消息生效）"

    async def mcp_status_cmd(self, user_key: str) -> str:
        """查当前 session 的 MCP server 连接状态（带外查询，不重启不丢 session）。

        走 worker.mcp_status()，发 mcp_status control_request 等 control_response。
        仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再查。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "mcp_status"):
            return f"Worker {type(worker).__name__} 不支持 MCP 状态查询（仅 claude worker）。"
        try:
            servers = await worker.mcp_status()
        except Exception as e:
            log.error(f"mcp_status failed: {e}")
            return f"查询失败: {e}"
        if not servers:
            return "当前没有挂载任何 MCP server。"
        lines = [f"MCP servers（{len(servers)}）："]
        for s in servers:
            if isinstance(s, dict):
                name = s.get("name", "?")
                status = s.get("status", "?")
                icon = "🟢" if status == "connected" else "🔴"
                ntools = len(s.get("tools", []) or [])
                lines.append(f"{icon} {name} — {status}（{ntools} tools）")
            else:
                lines.append(f"• {s}")
        return "\n".join(lines)

    async def mcp_reconnect_cmd(self, user_key: str, name: str) -> str:
        """重连指定 MCP server（带外，不重启进程不丢 session）。

        走 worker.mcp_reconnect(name)，发 mcp_reconnect control_request。
        仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再重连。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "mcp_reconnect"):
            return f"Worker {type(worker).__name__} 不支持 MCP 重连（仅 claude worker）。"
        try:
            await worker.mcp_reconnect(name)
        except Exception as e:
            log.error(f"mcp_reconnect failed: {e}")
            return f"重连失败: {e}"
        return f"✅ 已发起重连 MCP server `{name}`，用 /mcp 查最新状态。"

    async def switch_session(self, user_key: str, target_session_id: str) -> str:
        """切换用户到指定 session。"""
        # 归档当前 session
        if user_key in self._workers:
            old_worker = self._workers[user_key]
            old_sid = old_worker.session_id
            await old_worker.stop()
            del self._workers[user_key]
            if old_sid:
                self.session_mgr.archive(user_key, old_sid)
        self._recall_seen.pop(user_key, None)  # 切 session = 新对话，重新召回

        # 启动目标 session
        worker = self._create_worker(session_id=target_session_id)
        if self._channel:
            async def _bg_cb(text, uk=user_key):
                await self._deliver_bg_result(uk, text)
            worker.set_bg_result_callback(_bg_cb)
        worker = await self._start_worker(worker, user_key)
        self._workers[user_key] = worker
        self._save_active_sessions()

        summary = self.session_mgr.get_summary(target_session_id)
        return f"Switched to session `{target_session_id[:8]}...`\n> {summary}"
