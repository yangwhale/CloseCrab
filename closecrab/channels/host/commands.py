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

"""主通道 host：斜杠命令。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import json
import logging
import os
import time
from typing import Optional

from .rules import (
    _MODEL_ALIASES,
)

log = logging.getLogger("closecrab.channels.host")


class CommandsMixin:

    # ── 文本指令处理 ──

    async def _handle_text_command(self, cmd: str, user_key: str, chat_id: str, message_id: str, arg: str = ""):
        """处理文本指令。arg 为命令后的剩余文本（如 /model 的模型名）。"""
        if cmd == "/status":
            info = self._core.get_status()
            card = self._build_status_card(info)
            await self._async_send_card(chat_id, card)

        elif cmd == "/end":
            result = await self._core.end_session(user_key)
            await self._async_send_text(chat_id, result or "No active session.")

        elif cmd == "/restart":
            if not self._open_id_allowed(user_key):
                await self._async_send_text(chat_id, "Not authorized.")
                return
            await self._say_restart_status("🔄 正在重启…", chat_id)
            await asyncio.sleep(0.5)        # App 那行在另一个线程发，给它一点时间，别跟着进程一起没了
            from ...bot import self_restart as _sr
            _sr.write_notice(self._state_path, chat_id)
            log.info(f"Restart requested by {user_key}")
            # 留个条：boot 时读它 → 暖 worker + 主动报到，不用用户先开口
            if self._state_path:
                try:
                    (self._state_path / ".restart_greet").write_text(
                        json.dumps({
                            "user_key": user_key,
                            "chat_id": chat_id,
                            "ts": time.time(),
                        })
                    )
                except Exception as e:
                    log.warning(f"Failed to write .restart_greet marker: {e}")
            self._restart_requested = True
            # 停止 event loop，让 run() 的 finally 块清理资源
            if self._loop:
                self._loop.stop()

        elif cmd == "/stop":
            interrupted = await self._core.interrupt_worker(user_key)
            if interrupted:
                await self._async_send_text(chat_id, "⏹ 已中断当前操作。")
            else:
                await self._async_send_text(chat_id, "当前没有正在执行的操作。")

        elif cmd == "/docs":
            from ...constants import G
            await self._async_send_text(chat_id, f"{G.CC_PAGES_URL}/pages/index.html")

        elif cmd == "/discordon":
            # 运行时连进 Discord General 语音频道 + 持久化 voice_sidecar=true。
            # to_thread: 连接要等 ~数秒，别阻塞飞书 event loop。多 bot 通用 (各用各 token)。
            from ...bot.voice_client import get_client
            await self._async_send_text(chat_id, "正在连 Discord 语音频道…")
            ok, msg = await asyncio.to_thread(get_client().enable, "discord")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/discordoff":
            # 断开 Discord 语音 + 持久化 voice_sidecar=false (重启后也不连)。
            from ...bot.voice_client import get_client
            ok, msg = await asyncio.to_thread(get_client().disable, "discord")
            await self._async_send_text(chat_id, msg)


        elif cmd == "/zelloon":
            from ...bot.voice_client import get_client
            await self._async_send_text(chat_id, "正在连 Zello closecrab 频道…")
            ok, msg = await asyncio.to_thread(get_client().enable, "zello")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/zellooff":
            from ...bot.voice_client import get_client
            ok, msg = await asyncio.to_thread(get_client().disable, "zello")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/lkon":
            # 给 LiveKit 房间**额外加**一路音频输出。跟 /discordon 不是二选一 ——
            # 两边都开就两边都出声，Discord 关了就只往 LiveKit 灌。
            from ...bot.voice_client import get_client
            await self._async_send_text(chat_id, "正在接进 LiveKit 房间…")
            ok, msg = await asyncio.to_thread(get_client().enable, "livekit")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/lkoff":
            from ...bot.voice_client import get_client
            ok, msg = await asyncio.to_thread(get_client().disable, "livekit")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/hlson":
            from ...bot.voice_client import get_client
            _, msg = get_client().enable("hls")
            from ...constants import G
            await self._async_send_text(chat_id, f"{msg}\n{G.CC_PAGES_URL}/assets/live/stream.m3u8")

        elif cmd == "/hlsoff":
            from ...bot.voice_client import get_client
            _, msg = get_client().disable("hls")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/context":
            usage = self._core.get_context_usage(user_key)
            if not usage:
                await self._async_send_text(chat_id, "No active session.")
                return
            # 并发拉 prompt-audit breakdown (Chris R5 增强可观测性)
            audit_data = await self._fetch_prompt_audit()
            card = self._build_context_card(usage, user_key, audit_data)
            await self._async_send_card(chat_id, card)

        elif cmd == "/sessions":
            await self._handle_sessions_command(user_key, chat_id)

        elif cmd == "/voice":
            await self._handle_voice_command(user_key, chat_id)

        elif cmd == "/cmp":
            import time as _time
            await self._async_send_text(chat_id, "🗜 Compact 中... (预计 ~60s, 1MB ctx)")
            _start = _time.monotonic()
            _stop = asyncio.Event()

            async def _heartbeat():
                # 每 15s 报一次进度，直到 stop 被 set
                while not _stop.is_set():
                    try:
                        await asyncio.wait_for(_stop.wait(), timeout=15.0)
                        return  # stop set 期间内 → 退出
                    except asyncio.TimeoutError:
                        elapsed = int(_time.monotonic() - _start)
                        try:
                            await self._async_send_text(
                                chat_id, f"🗜 还在压缩... ({elapsed}s elapsed)"
                            )
                        except Exception:
                            log.debug("压缩心跳消息发送失败，停止心跳", exc_info=True)
                            return  # send 失败就停

            hb_task = asyncio.create_task(_heartbeat())
            try:
                result = await self._core.compact_user_session(user_key)
            finally:
                _stop.set()
                try:
                    await asyncio.wait_for(hb_task, timeout=2.0)
                except asyncio.TimeoutError:
                    hb_task.cancel()
                except asyncio.CancelledError:
                    hb_task.cancel()
                    if getattr(asyncio.current_task(), "cancelling", lambda: 0)():
                        raise       # 本任务被取消：别再发「Compacted」
            elapsed = int(_time.monotonic() - _start)
            await self._async_send_text(
                chat_id, f"✅ Compacted in {elapsed}s | {result[:400]}"
            )

        elif cmd in ("/low", "/medium", "/high", "/xhigh"):
            level = cmd[1:]  # 去掉前导 /
            result = await self._core.set_effort(user_key, level)
            await self._async_send_text(chat_id, result)

        elif cmd == "/model":
            if not arg:
                lines = [
                    "**用法**: `/model <简写或全名>` 热切模型（不重启不丢 session）",
                    "回退默认: `/model default`",
                    "",
                    "| 简写 | Model ID | 说明 |",
                    "| --- | --- | --- |",
                ]
                for alias, (mid, desc) in _MODEL_ALIASES.items():
                    lines.append(f"| **{alias}** | `{mid}` | {desc} |")
                lines.append("")
                lines.append("例: `/model O46` 切到 Opus 4.6")
                await self._async_send_text(chat_id, "\n".join(lines))
                return
            resolved = _MODEL_ALIASES.get(arg.strip().upper(), (arg, ""))[0]
            result = await self._core.set_model(user_key, resolved)
            await self._async_send_text(chat_id, result)

        elif cmd == "/think":
            if not arg:
                await self._async_send_text(
                    chat_id,
                    "用法 `/think <tokens>` 设思考预算上限（对下一条消息生效）。\n"
                    "例: `/think 0`（基本关思考，秒回）/ `/think 2000`（轻思考）/ "
                    "`/think 32000`（深思考）。",
                )
                return
            try:
                n = int(arg.split()[0])
            except ValueError:
                await self._async_send_text(chat_id, "tokens 必须是整数，例 `/think 2000`。")
                return
            result = await self._core.set_thinking(user_key, n)
            await self._async_send_text(chat_id, result)

        elif cmd == "/mode":
            raw = arg.split()[0].lower() if arg else ""
            _alias = {
                "p": "plan", "plan": "plan",
                "d": "default", "default": "default",
                "a": "acceptEdits", "acceptedits": "acceptEdits",
                "b": "bypassPermissions", "bypass": "bypassPermissions",
                "bypasspermissions": "bypassPermissions",
            }
            if raw not in _alias:
                await self._async_send_text(
                    chat_id,
                    "**`/mode <模式>` 热切权限模式**（不重启不丢 session）\n"
                    "- `/mode P` — plan 计划模式（只读，先出方案给你审批）\n"
                    "- `/mode D` — default 默认（敏感操作逐个审批）\n"
                    "- `/mode A` — acceptEdits 自动批准改文件，跑命令仍审批\n"
                    "- `/mode B` — bypassPermissions 全自动（当前 bot 默认）\n"
                    "宽松度 P < D < A < B。可用全名或单字母。",
                )
                return
            result = await self._core.set_permission_mode_cmd(user_key, _alias[raw])
            await self._async_send_text(chat_id, result)

        elif cmd == "/mcp":
            parts = arg.split() if arg else []
            sub = parts[0].lower() if parts else "status"
            if sub == "status":
                result = await self._core.mcp_status_cmd(user_key)
                await self._async_send_text(chat_id, result)
            elif sub == "reconnect":
                if len(parts) < 2:
                    await self._async_send_text(
                        chat_id,
                        "用法 `/mcp reconnect <name>` 重连指定 MCP server。\n"
                        "先用 `/mcp` 看 server 名字。",
                    )
                    return
                result = await self._core.mcp_reconnect_cmd(user_key, parts[1])
                await self._async_send_text(chat_id, result)
            else:
                await self._async_send_text(
                    chat_id,
                    "用法 `/mcp` 查 MCP 连接状态，"
                    "`/mcp reconnect <name>` 重连挂掉的 server（不重启不丢 session）。",
                )

    async def _handle_voice_command(self, user_key: str, chat_id: str):
        """/voice 命令: 签 LiveKit JWT, 把加入链接发回飞书。

        浏览器点击链接 -> 加入 room -> voice IO 起 AgentSession ->
        STT/TTS 同步对话, 同时 transcript 和 result 推飞书 (内部双推)。
        """
        if self._voice_io is None:
            await self._async_send_text(
                chat_id,
                "⚠️ Voice IO 未启用。请确认 Firestore 配置里 livekit.enabled=true。",
            )
            return

        try:
            # URL 由 voice_io 一家拼 —— 这里以前自己拼了一份
            # `?bot=X&openId=Y`，跟现役前端只认 `?room=` 的契约对不上，
            # 结果是每次都进随机房间、接电话的是默认人格，而且不报错。
            # 两处各拼一份 URL 就迟早漂到这个下场，所以只留一个出口。
            url = self._voice_io.make_join_url()
        except Exception as e:
            log.error(f"build voice url failed: {e}", exc_info=True)
            await self._async_send_text(chat_id, f"⚠️ 生成 voice 链接失败: {e}")
            return

        text = (
            f"🎤 点这里加入语音通话:\n{url}\n\n"
            "进去后允许麦克风, 直接说话即可。挂断浏览器 tab 关掉即可。"
        )
        await self._async_send_text(chat_id, text)
        log.info(f"/voice command: sent join URL to {user_key}")

    async def _handle_switch_session(self, user_key: str, target_sid: str):
        """处理卡片回调中的 session 切换。"""
        chat_id = self._user_chats.get(user_key)
        if not chat_id:
            log.warning(f"switch_session: no known chat for {user_key}")
            return
        try:
            result = await self._core.switch_session(user_key, target_sid)
            await self._async_send_text(chat_id, result)
        except Exception as e:
            log.error(f"Session switch failed: {e}", exc_info=True)
            await self._async_send_text(chat_id, f"切换失败: {e}")

    async def _handle_sessions_command(self, user_key: str, chat_id: str):
        """处理 /sessions 命令 — 用卡片展示 session 列表。"""
        is_gemini = self._core._worker_type == "gemini"

        if is_gemini:
            await self._handle_sessions_command_gemini(user_key, chat_id)
        else:
            await self._handle_sessions_command_claude(user_key, chat_id)

    async def _handle_sessions_command_claude(self, user_key: str, chat_id: str):
        """Claude worker 的 /sessions — 扫描 .jsonl 文件。"""
        active = self._core.session_mgr.get_active(user_key)
        mgr = self._core.session_mgr
        all_sessions = mgr.get_all_sessions(limit=25)

        if not all_sessions and not active:
            await self._async_send_text(chat_id, "No sessions found.")
            return

        bot_ids = mgr.get_bot_session_ids()
        lines = []
        if active:
            tag = "[bot]" if active in bot_ids else "[cli]"
            summary = mgr.get_summary(active)
            lines.append(f"**Active:** `{active[:8]}…` `{tag}` — {summary}")

        options = []
        for i, s in enumerate(all_sessions):
            sid = s["id"]
            if sid == active:
                continue
            tag = "[bot]" if sid in bot_ids else "[cli]"
            summary = s["summary"]
            label = summary[:50] if len(summary) <= 50 else f"{summary[:47]}..."
            lines.append(f"{i+1}. `{sid[:8]}…` `{tag}` — {summary}")
            if len(options) < 10:
                options.append({"text": label, "value": sid})

        card = self._build_sessions_card(
            lines,
            options,
            expected_user_open_id=user_key,
            expected_chat_id=chat_id,
        )
        await self._async_send_card(chat_id, card)

    async def _handle_sessions_command_gemini(self, user_key: str, chat_id: str):
        """Gemini worker 的 /sessions — 通过 ACP session/list 查询。"""
        worker = self._core._workers.get(user_key)
        active = self._core.session_mgr.get_active(user_key)

        gemini_sessions = []
        if worker and hasattr(worker, "list_sessions") and worker.is_alive():
            try:
                gemini_sessions = await worker.list_sessions(limit=25)
            except Exception as e:
                log.warning(f"Gemini list_sessions failed: {e}")

        if not gemini_sessions and not active:
            await self._async_send_text(chat_id, "No sessions found.")
            return

        lines = []
        if active:
            summary = ""
            for s in gemini_sessions:
                if s["id"] == active:
                    summary = s.get("summary", "")
                    break
            if not summary:
                summary = self._core.session_mgr.get_summary(active)
            lines.append(f"**Active:** `{active[:8]}…` — {summary or '(current session)'}")

        options = []
        for i, s in enumerate(gemini_sessions):
            sid = s["id"]
            if sid == active:
                continue
            summary = s.get("summary", "") or s.get("title", "") or "(no title)"
            label = summary[:50] if len(summary) <= 50 else f"{summary[:47]}..."
            lines.append(f"{i+1}. `{sid[:8]}…` — {summary}")
            if len(options) < 10:
                options.append({"text": label, "value": sid})

        card = self._build_sessions_card(
            lines,
            options,
            expected_user_open_id=user_key,
            expected_chat_id=chat_id,
        )
        await self._async_send_card(chat_id, card)

    async def _fetch_prompt_audit(self) -> Optional[dict]:
        """跑 prompt-audit.py --json 拿 cold-start prompt breakdown.

        Chris 2026-05-21 需求: /context 卡片增加 9 段 breakdown 观测.
        异步 subprocess 5s 超时, 失败返回 None (卡片仍显示总量).
        """
        try:
            script = os.path.expanduser("~/CloseCrab/scripts/prompt-audit.py")
            if not os.path.exists(script):
                return None
            proc = await asyncio.create_subprocess_exec(
                "python3", script, "--bot", self._bot_name, "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode != 0:
                return None
            return json.loads(stdout.decode())
        except Exception:
            log.debug("读 cold-start 用量审计失败，卡片不带这部分", exc_info=True)
            return None
