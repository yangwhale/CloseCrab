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

"""DingTalk (钉钉) Channel implementation.

Handles:
- Message receiving via Stream long connection (dingtalk-stream SDK)
- Message sending (text + markdown)
- Text commands (/status, /end, /restart, /stop, /context, /sessions)
- Emergency stop keywords
- Interactive tool prompts (ExitPlanMode / AskUserQuestion)
- Progress reporting (text-based, no card)
"""

import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import dingtalk_stream
from dingtalk_stream import (
    AckMessage,
    ChatbotMessage,
    ChatbotHandler,
)

from .base import Channel
from ..core.model_display import shorten_model_name
from ..core.auth import allowlist_permits
from ..core.types import UnifiedMessage
from ..core.playback_intent import is_control_reply
from ..speech.stt import STTEngine

if TYPE_CHECKING:
    from ..bot.botcore import BotCore

log = logging.getLogger("closecrab.channels.dingtalk")

# 急刹车关键词 (复用)
_STOP_KEYWORDS = {"停", "停停", "停停停", "停止", "停止执行", "停止任务", "stop", "取消", "算了", "打住", "急刹车", "停下", "别做了", "不要了"}

# 文本指令
_TEXT_COMMANDS = {"/status", "/end", "/restart", "/stop", "/context", "/sessions"}

def load_dingtalk_style() -> str:
    """加载钉钉聊天风格规则。"""
    for path in [Path.home() / ".claude/skills/chat-style/SKILL.md"]:
        try:
            content = path.read_text()
            parts = content.split("---", 2)
            body = parts[2].strip() if len(parts) >= 3 else content
            return f"你正在通过钉钉与用户交互。\n\n{body}"
        except FileNotFoundError:
            continue
    return "你正在通过钉钉与用户交互，请用简短对话式风格回复，不要用表格。"


def _extract_stop_and_rest(content: str) -> tuple[bool, str]:
    stripped = content.strip()
    for kw in _STOP_KEYWORDS:
        if stripped.lower() == kw:
            return True, ""
        for sep in (" ", "，", ",", "、", "。", "\n"):
            if stripped.lower().startswith(kw + sep):
                return True, stripped[len(kw) + len(sep):].strip()
    return False, content


def _format_interactive_prompt(info: dict) -> str:
    tool = info.get("tool", "")
    inp = info.get("input", {})

    if tool == "ExitPlanMode":
        plan_content = inp.get("plan", "")
        header = "📋 **方案已就绪，等你审批**\n"
        footer = "\n回复「可以了」继续执行，或说明需要修改的地方。"
        if plan_content:
            max_plan_len = 4000 - len(header) - len(footer)
            if len(plan_content) > max_plan_len:
                plan_content = plan_content[:max_plan_len] + "\n…(方案过长已截断)"
            return f"{header}\n{plan_content}{footer}"
        return f"{header}回复「可以了」继续执行，或说明需要修改的地方。"

    if tool == "AskUserQuestion":
        questions = inp.get("questions", [])
        if not questions:
            return "❓ Claude 想问你一个问题。回复任意内容继续。"
        parts = ["❓ **Claude 想确认一下：**\n"]
        for i, q in enumerate(questions):
            text = q.get("question", "")
            options = q.get("options", [])
            if len(questions) > 1:
                parts.append(f"**Q{i+1}: {text}**")
            else:
                parts.append(f"**{text}**")
            for j, opt in enumerate(options):
                label = opt.get("label", "")
                desc = opt.get("description", "")
                parts.append(f"{j+1}. {label}" + (f" — {desc}" if desc else ""))
            parts.append("")
        parts.append("回复选项编号或直接说你的想法。")
        return "\n".join(parts)

    return f"🔧 Claude 需要你的输入 ({tool})。回复任意内容继续。"


class _DingTalkMsgHandler(ChatbotHandler):
    """钉钉消息处理器，桥接 SDK 回调到 DingTalkChannel。"""

    def __init__(self, channel: "DingTalkChannel"):
        super().__init__()
        self._channel = channel

    async def process(self, callback: dingtalk_stream.CallbackMessage):
        """SDK 回调入口。"""
        data = json.loads(callback.data) if isinstance(callback.data, str) else callback.data
        msg = ChatbotMessage.from_dict(data)
        # 把 dingtalk_client 绑定到消息上，方便后续发卡片
        msg._dt_client = self.dingtalk_client

        if self._channel._loop:
            asyncio.run_coroutine_threadsafe(
                self._channel._handle_message_async(msg), self._channel._loop
            )

        return AckMessage.STATUS_OK, "ok"


class DingTalkChannel(Channel):
    """钉钉平台适配器。

    使用 dingtalk-stream SDK 的 WebSocket 长连接接收消息，
    通过 webhook / OpenAPI 发送消息和卡片。
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        core: "BotCore",
        stt_engine: STTEngine | None = None,
        bot_name: str = "default",
        allowed_staff_ids: set[str] | None = None,
        state_dir: str | None = None,
        allow_all: bool = False,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self._core = core
        self._bot_name = bot_name
        self._stt = stt_engine or STTEngine()
        self._restart_requested = False
        self._boot_time = time.time()  # self-restart 冷却基准
        self._ready = False
        self._allowed_staff_ids = allowed_staff_ids or set()
        # 白名单为空＝拒绝所有人；显式 allow_all: true 才开放（core/auth.allowlist_permits）
        self._allow_all = allow_all is True
        if self._allow_all:
            log.warning("dingtalk: allow_all=true — accepting messages from ANY staff id")
        elif not self._allowed_staff_ids:
            log.warning("dingtalk: allowlist is empty — all senders will be rejected")

        # user_key -> 最后一条 incoming_message（用于主动发消息）
        self._user_last_msg: dict[str, ChatbotMessage] = {}
        # user_key -> asyncio.Future（交互式工具回复等待）
        self._pending_input: dict[str, asyncio.Future] = {}
        # asyncio event loop 引用
        self._loop: asyncio.AbstractEventLoop | None = None

        # dingtalk stream client
        self._dt_client: dingtalk_stream.DingTalkStreamClient | None = None

        # 状态持久化
        self._state_dir = Path(state_dir) if state_dir else None
        if self._state_dir:
            self._state_dir.mkdir(parents=True, exist_ok=True)

    def _build_stream_client(self):
        """构建 DingTalk Stream 客户端。"""
        credential = dingtalk_stream.Credential(self._client_id, self._client_secret)
        self._dt_client = dingtalk_stream.DingTalkStreamClient(credential)

        # 注册消息处理器
        msg_handler = _DingTalkMsgHandler(self)
        self._dt_client.register_callback_handler(
            ChatbotMessage.TOPIC, msg_handler
        )

    # ── 消息发送 ──

    def _reply_text_sync(self, incoming_msg: ChatbotMessage, text: str):
        """通过 session_webhook 回复文本。"""
        if not incoming_msg or not incoming_msg.session_webhook:
            log.warning("No session_webhook available for reply")
            return
        import requests
        try:
            payload = {
                "msgtype": "text",
                "text": {"content": text},
            }
            resp = requests.post(incoming_msg.session_webhook, json=payload, timeout=10)
            if resp.status_code != 200:
                log.error(f"Reply text failed: {resp.status_code} {resp.text}")
        except Exception as e:
            log.error(f"Reply text exception: {e}")

    def _reply_markdown_sync(self, incoming_msg: ChatbotMessage, title: str, text: str):
        """通过 session_webhook 回复 markdown。"""
        if not incoming_msg or not incoming_msg.session_webhook:
            log.warning("No session_webhook available for markdown reply")
            return
        import requests
        try:
            payload = {
                "msgtype": "markdown",
                "markdown": {"title": title, "text": text},
            }
            resp = requests.post(incoming_msg.session_webhook, json=payload, timeout=10)
            if resp.status_code != 200:
                log.error(f"Reply markdown failed: {resp.status_code} {resp.text}")
        except Exception as e:
            log.error(f"Reply markdown exception: {e}")

    async def _async_reply_text(self, incoming_msg: ChatbotMessage, text: str):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._reply_text_sync, incoming_msg, text)

    async def _async_reply_markdown(self, incoming_msg: ChatbotMessage, title: str, text: str):
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._reply_markdown_sync, incoming_msg, title, text)

    _MD_PATTERN = re.compile(r'\*\*|`[^`]|~~|\[.+?\]\(.+?\)')

    @staticmethod
    def _has_markdown(text: str) -> bool:
        return bool(DingTalkChannel._MD_PATTERN.search(text))

    async def _send_long(self, incoming_msg: ChatbotMessage, content: str):
        """发送长消息。含 markdown 时用 markdown 格式，否则纯文本。"""
        content = content.strip()
        if not content:
            return

        # 转换 markdown 标题
        lines = content.split('\n')
        converted = []
        for line in lines:
            m = re.match(r'^(#{1,6})\s+(.+)$', line)
            if m:
                level = len(m.group(1))
                converted.append(f'{"#" * level} {m.group(2)}')
            else:
                converted.append(line)
        content = '\n'.join(converted)

        if self._has_markdown(content) or '#' in content:
            # 钉钉 markdown 消息有长度限制，分片发
            chunks = []
            while content:
                if len(content) <= 4000:
                    chunks.append(content)
                    break
                split_at = content.rfind("\n", 0, 4000)
                if split_at == -1:
                    split_at = 4000
                chunks.append(content[:split_at])
                content = content[split_at:].lstrip("\n")
            for i, chunk in enumerate(chunks):
                await self._async_reply_markdown(incoming_msg, "回复", chunk)
                if i < len(chunks) - 1:
                    await asyncio.sleep(0.3)
        else:
            # 纯文本
            chunks = []
            while content:
                if len(content) <= 2000:
                    chunks.append(content)
                    break
                split_at = content.rfind("\n", 0, 2000)
                if split_at == -1:
                    split_at = 2000
                chunks.append(content[:split_at])
                content = content[split_at:].lstrip("\n")
            for i, chunk in enumerate(chunks):
                await self._async_reply_text(incoming_msg, chunk)
                if i < len(chunks) - 1:
                    await asyncio.sleep(0.3)

    def _make_input_callback(self, msg: ChatbotMessage, user_key: str, is_inbox: bool = False):
        """为 dingtalk 用户消息（含未来 inbox 派活）创建 on_input_needed 回调。

        is_inbox=True: bot-to-bot 派活，没有真用户在线答 ExitPlanMode/AskUserQuestion。
        走 fast-path 立即返回 sane default，避免 5 min × N control_request 累积
        触发 BotCore 1800s user lock timeout（feishu Round 1 case-3 实测 28 min 死锁，
        commit 361a38f 修了 feishu，同病同方修 dingtalk）。

        当前 dingtalk 未集成 inbox handler，所以 is_inbox 默认 False，调用方行为不变；
        未来加 dingtalk inbox 集成时直接传 is_inbox=True 即可，API 已就位。
        """
        async def on_input_needed(info: dict) -> Optional[str]:
            tool = info.get("tool", "")
            inp = info.get("input", {})
            # Inbox 来源：bot 间派活没有真人能答控制请求，立即 auto-approve
            if is_inbox:
                if tool == "ExitPlanMode":
                    return "approved"
                elif tool == "AskUserQuestion":
                    qs = inp.get("questions", []) or []
                    parts = []
                    for q in qs:
                        opts = q.get("options") or []
                        label = opts[0].get("label", "继续") if opts else "继续"
                        parts.append(label)
                    return "\n".join(parts) if parts else "继续"
                return "继续"
            prompt_text = _format_interactive_prompt(info)
            await self._async_reply_text(msg, prompt_text)

            future = asyncio.get_running_loop().create_future()
            self._pending_input[user_key] = future
            try:
                response = await asyncio.wait_for(future, timeout=300)
                return response
            except asyncio.TimeoutError:
                await self._async_reply_text(msg, "⏰ 等待回复超时（5 分钟），自动继续。")
                return "继续"
            except asyncio.CancelledError:
                # 等的 future 被取消（/stop、新消息顶掉）＝ 没有回答，返回 None；
                # 当前任务自己被取消（worker 关停）必须往上抛，不能吞成「没回答」接着跑
                if getattr(asyncio.current_task(), "cancelling", lambda: 0)():
                    raise
                return None
            finally:
                self._pending_input.pop(user_key, None)
        return on_input_needed

    # ── 消息接收处理 ──

    async def _handle_message_async(self, msg: ChatbotMessage):
        """异步处理钉钉消息。"""
        try:
            # 启动守护
            if not self._ready:
                self._reply_text_sync(msg, f"⏳ {self._bot_name} 正在启动，请稍后再试～")
                return

            sender_id = msg.sender_staff_id or msg.sender_id or ""
            conversation_type = msg.conversation_type  # "1" 单聊, "2" 群聊
            message_type = msg.message_type or "text"

            log.info(f"MSG: sender={sender_id} conv_type={conversation_type} "
                     f"msg_type={message_type} conv_id={msg.conversation_id}")

            # 鉴权：白名单为空一律拒绝（不再「名单空就跳过」）
            if not allowlist_permits(self._allowed_staff_ids, sender_id, self._allow_all):
                self._reply_text_sync(msg, "You are not authorized to use this bot.")
                log.warning(f"Unauthorized: {sender_id}")
                return

            # 解析消息内容
            content = ""
            if message_type == "text":
                if msg.text:
                    content = msg.text.content if hasattr(msg.text, 'content') else str(msg.text)
                else:
                    content = ""
            elif message_type == "richText":
                if msg.rich_text_content:
                    text_parts = msg.get_text_list() if hasattr(msg, 'get_text_list') else []
                    content = "\n".join(text_parts) if text_parts else str(msg.rich_text_content)
                else:
                    content = ""
            else:
                log.info(f"Unsupported msg_type: {message_type}")
                return

            if not content:
                return

            # 去掉 @bot 文本
            if msg.at_users:
                for at in msg.at_users:
                    if hasattr(at, 'dingtalk_id') and at.dingtalk_id:
                        content = content.replace(f"@{at.dingtalk_id}", "").strip()

            if not content:
                return

            # 记录用户信息
            user_key = sender_id
            self._user_last_msg[user_key] = msg

            # 注入消息来源
            raw_content = content
            if conversation_type == "1":
                content = f"[from: 钉钉私聊]\n{content}"
            else:
                content = f"[from: 钉钉群 {msg.conversation_id}]\n{content}"

            # 急刹车
            is_stop, rest_content = _extract_stop_and_rest(raw_content)
            if is_stop:
                pending = self._pending_input.get(user_key)
                if pending and not pending.done():
                    pending.cancel()
                interrupted = await self._core.interrupt_worker(user_key)
                if interrupted:
                    await self._async_reply_text(msg, "⏹ 已中断。")
                    if rest_content:
                        if conversation_type == "1":
                            content = f"[from: 钉钉私聊]\n{rest_content}"
                        else:
                            content = f"[from: 钉钉群 {msg.conversation_id}]\n{rest_content}"
                        raw_content = rest_content
                    else:
                        return

            # 交互式工具回复拦截
            pending = self._pending_input.get(user_key)
            if pending and not pending.done():
                pending.set_result(raw_content)
                log.info(f"Interactive input fulfilled: {raw_content[:80]}")
                return

            # 文本指令处理
            cmd = raw_content.strip().split()[0].lower() if raw_content.strip() else ""
            if cmd in _TEXT_COMMANDS:
                await self._handle_text_command(cmd, user_key, msg)
                return

            # 退出命令
            if raw_content.lower() in ("exit", "quit", "bye", "退出", "结束"):
                result = await self._core.end_session(user_key)
                await self._async_reply_text(msg, result or "Session ended.")
                return

            # ── TUI-style 进度（增量发送，钉钉不支持消息编辑） ──
            _tui_last_update = [0.0]
            _tui_sent_count = [0]  # 已发送到第几条 step

            async def on_tui_step(lines: list[str]):
                now = asyncio.get_running_loop().time()
                # 节流：至少 5 秒发一次（钉钉 webhook 限流较严）
                if _tui_sent_count[0] > 0 and now - _tui_last_update[0] < 5:
                    return
                # 只发新增的 steps
                new_lines = lines[_tui_sent_count[0]:]
                if not new_lines:
                    return
                _tui_last_update[0] = now
                _tui_sent_count[0] = len(lines)
                # 截取最多 10 条新 step，避免单条消息过长
                if len(new_lines) > 10:
                    new_lines = new_lines[-10:]
                content = "\n".join(f"- {l}" for l in new_lines)
                # markdown 限 4000 字符
                if len(content) > 3800:
                    content = content[-3800:]
                await self._async_reply_markdown(msg, "进度", f"⏳ **进度更新**\n\n{content}")

            # 交互式工具回调
            on_input_needed = self._make_input_callback(msg, user_key)

            # 回复函数
            async def reply_fn(text: str):
                await self._send_long(msg, text)

            # 构造 UnifiedMessage
            metadata = {
                "conversation_id": msg.conversation_id,
                "on_tui_step": on_tui_step,
                "on_input_needed": on_input_needed,
                "on_log": None,
            }

            unified_msg = UnifiedMessage(
                channel_type="dingtalk",
                user_id=user_key,
                content=content,
                reply=reply_fn,
                metadata=metadata,
            )

            result = await self._core.handle_message(unified_msg)

            # 钉钉没有 TTS，播放口令回执（ControlReply）跟普通回复走同一条文字路径即可。
            # 这里显式判一下是为了三平台对称：将来钉钉加了语音，这一支不能进 TTS。
            if is_control_reply(result):
                await reply_fn(str(result))
            elif result:
                await reply_fn(result)

            # 回复已发出 → 消费模型本轮写下的 .self_restart marker（同飞书 _handle_message_async）
            await self.check_self_restart(user_key, msg.conversation_id or "")

        except Exception as e:
            log.error(f"Error handling message: {e}", exc_info=True)
            try:
                await self._async_reply_text(msg, f"⚠️ Error: {e}")
            except Exception:
                log.debug("出错后回复错误提示也失败了", exc_info=True)

    # ── 文本指令 ──

    async def _handle_text_command(self, cmd: str, user_key: str, msg: ChatbotMessage):
        if cmd == "/status":
            info = self._core.get_status()
            status_md = (
                f"### Bot Status: {info.get('bot_name', 'default')}\n\n"
                f"**Status:** Online\n"
                f"**Workers:** {info.get('active_workers', 0)}\n"
                f"**Model:** {shorten_model_name(info.get('backbone_model', '')) or '?'}\n"
                f"**Worker:** {info.get('worker_type', 'claude')}\n\n"
                f"---\nChecked at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            )
            await self._async_reply_markdown(msg, "Status", status_md)

        elif cmd == "/end":
            result = await self._core.end_session(user_key)
            await self._async_reply_text(msg, result or "No active session.")

        elif cmd == "/restart":
            await self._async_reply_text(msg, "Restarting bot...")
            log.info(f"Restart requested by {user_key}")
            self._restart_requested = True
            if self._loop:
                self._loop.stop()

        elif cmd == "/stop":
            interrupted = await self._core.interrupt_worker(user_key)
            if interrupted:
                await self._async_reply_text(msg, "⏹ 已中断当前操作。")
            else:
                await self._async_reply_text(msg, "当前没有正在执行的操作。")

        elif cmd == "/context":
            usage = self._core.get_context_usage(user_key)
            if not usage:
                await self._async_reply_text(msg, "No active session.")
                return
            pct = usage["usage_pct"]
            total = usage["total_context_tokens"]
            window = usage["context_window"]
            bar_len = 20
            filled = int(bar_len * pct / 100)
            bar = "█" * filled + "░" * (bar_len - filled)
            ctx_md = (
                f"### Context Window Usage\n\n"
                f"`{bar}` **{pct}%**\n"
                f"**{total:,}** / {window:,} tokens\n"
                f"Input: {usage['input_tokens']:,} | "
                f"Cache read: {usage['cache_read_input_tokens']:,} | "
                f"Cache create: {usage['cache_creation_input_tokens']:,}\n"
                f"Output: {usage['output_tokens']:,} | "
                f"Turns: {usage['turns']} | "
                f"Cost: ${usage['cost_usd']:.4f}"
            )
            await self._async_reply_markdown(msg, "Context", ctx_md)

        elif cmd == "/sessions":
            active = self._core.session_mgr.get_active(user_key)
            is_gemini = self._core._worker_type == "gemini"

            if is_gemini:
                worker = self._core._workers.get(user_key)
                all_sessions = []
                if worker and hasattr(worker, "list_sessions") and worker.is_alive():
                    try:
                        gemini_sessions = await worker.list_sessions(limit=25)
                        all_sessions = [
                            {"id": s["id"], "summary": s.get("summary") or s.get("title") or "(no title)"}
                            for s in gemini_sessions
                        ]
                    except Exception as e:
                        log.warning(f"Gemini list_sessions failed: {e}")
                bot_ids = set()
            else:
                all_sessions = self._core.session_mgr.get_all_sessions(limit=25)
                bot_ids = self._core.session_mgr.get_bot_session_ids()

            lines = []
            if active:
                tag = "[bot]" if active in bot_ids else ("[gemini]" if is_gemini else "[cli]")
                summary = ""
                for s in all_sessions:
                    if s["id"] == active:
                        summary = s.get("summary", "")
                        break
                if not summary:
                    summary = self._core.session_mgr.get_summary(active)
                lines.append(f"**Active:** `{active[:8]}…` `{tag}` — {summary or '(current session)'}")

            for i, s in enumerate(all_sessions):
                sid = s["id"]
                if sid == active:
                    continue
                tag = "[bot]" if sid in bot_ids else ("[gemini]" if is_gemini else "[cli]")
                lines.append(f"{i+1}. `{sid[:8]}…` `{tag}` — {s['summary']}")

            text = "\n".join(lines) if lines else "No sessions found."
            await self._async_reply_markdown(msg, "Sessions", f"### All Sessions\n\n{text}")

    # ── Channel interface ──

    async def start(self):
        log.info("Starting DingTalk channel...")

    async def stop(self):
        log.info("Stopping DingTalk channel...")

    async def send_message(self, target: str, text: str):
        """发送消息。target 是 user_id，查找 last_msg 来回复。"""
        msg = self._user_last_msg.get(target)
        if msg:
            await self._send_long(msg, text)
        else:
            log.warning(f"send_message: no known msg for {target}")

    async def send_to_user(self, user_key: str, text: str):
        await self.send_message(user_key, text)

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested

    async def check_self_restart(self, user_key: str = "", chat_id: str = "") -> None:
        """消费模型写下的 .self_restart marker（逻辑本体 core/self_restart.consume_marker）。

        钉钉只能借某位用户最后一条消息的 session_webhook 回话：给了 user_key 且有他的消息就发给他，
        否则发给最近活跃的那位，都没有就只记日志。停法同 /restart：
        `_restart_requested=True` + `loop.stop()` → exit 42。
        钉钉 boot 时没有续接轮，所以不写 .restart_greet，留言直接写进提示里。
        """
        if getattr(self, "_restart_requested", False):
            return
        from ..bot import self_restart as _sr
        state_dir = getattr(self, "_state_dir", None) or getattr(getattr(self, "_core", None), "_state_dir", None)
        if not _sr.pending(state_dir):
            return
        if not (user_key and user_key in self._user_last_msg) and self._user_last_msg:
            user_key = next(reversed(self._user_last_msg))
        target = user_key if user_key in self._user_last_msg else ""

        async def _notify(text: str) -> None:
            await self.send_message(target, text)

        def _request() -> None:
            self._restart_requested = True
            if self._loop:
                self._loop.stop()

        await _sr.consume_marker(
            state_dir, getattr(self, "_boot_time", _sr.PROCESS_START),
            user_key=user_key or "", chat_id=chat_id or "",
            notify=_notify if target else None,
            request_restart=_request, write_greet=False,
        )

    def run(self, core=None):
        """启动钉钉 channel（阻塞式）。"""
        self._build_stream_client()

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop

        # 通知 Core
        loop.run_until_complete(self._core.on_channel_ready(self))
        self._ready = True

        log.info(f"DingTalk channel ready: bot={self._bot_name}")

        # 启动 Stream（在后台线程，因为 start_forever() 阻塞）
        try:
            def _run_stream():
                self._dt_client.start_forever()

            stream_thread = threading.Thread(
                target=_run_stream, daemon=True, name="dingtalk-stream"
            )
            stream_thread.start()
            loop.run_forever()
        except KeyboardInterrupt:
            log.info("DingTalk channel stopped by KeyboardInterrupt")
            # 必须重新抛出。吞掉它 → run() 正常返回 → main.py 的 exit_code 停在 0
            # → run.sh 把 0 判成「异常退出」，于是每次 `launcher.sh stop`（它发的是
            # SIGINT）都会：打一个假的 .dirty_restart 崩溃标记、把 FAIL_COUNT +1、
            # 而且**不退出反而 5 秒后重启**。那个假标记会给下一条用户消息前面插一句
            # 「本 bot 因崩溃重启，忽略之前的 teammate 消息」—— 一句不实的指令。
            # FAIL_COUNT 攒到 10 还会让 run.sh 彻底罢工。
            # 抛出去 main.py 就能判成 130，run.sh 认「信号停止，不重启」。
            # finally 里的清理在异常传播前照常执行。
            raise
        except SystemExit as e:
            if e.code == 42:
                log.info("Restart requested")
                self._restart_requested = True
        finally:
            loop.run_until_complete(self._core.shutdown())
            loop.close()