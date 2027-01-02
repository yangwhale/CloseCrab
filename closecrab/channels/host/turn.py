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

"""主通道 host：一轮对话的主体（`_handle_message_async` 原样搬来）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import json
import logging
import random
from typing import Optional

from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

from ...core.types import UnifiedMessage
from ...core.playback_intent import is_control_reply
from ...core.step_format import split_channel_header
from ...core.speech import SPEECH_SUMMARY, SPEECH_VOICE
from .rules import (
    _TEXT_COMMANDS, _extract_stop_and_rest, _format_interactive_prompt, should_barge_in,
)
from .feishu_cards import (
    _CRAB_FRAMES, _TIP_CHANGE_EVERY, _WITTY_TIPS, _format_progress, _get_progress_throttle, _make_header,
)

log = logging.getLogger("closecrab.channels.host")


class TurnMixin:

    async def _run_voice_message_with_card(
        self,
        chat_id: str,
        user_key: str,
        content: str,
        on_input_needed_cb=None,
        on_tool_use_cb=None,
        on_voice_opening_text_cb=None,
    ) -> str:
        """voice 路径专用: 跑 worker 时挂上和文本路径一样的小螃蟹进度卡片。

        文本路径 _handle_message_async 里那一坨 progress card lifecycle (建初
        始卡 → on_progress/on_tui_step 缓存 → _card_update_loop 每 N 秒动画
        合并刷新 → 关闭卡片) 是 voice 用户最关心的"我没死"反馈, 但 voice
        路径之前直接调 _core.handle_message 跳过了它。这个 helper 把那段
        生命周期搬到这里, voice 的 _do_feishu_side 调它就好。

        关键约束:
          - 必须在 feishu loop 里被 await (voice 用 _cross_loop 跨过来)。所有
            _async_send_card / _async_update_card 走的是 feishu loop 的 executor。
          - 不发回复消息; 不剥 voice tag; raw result 原样返回。voice 自己负责
            strip_voice_summary_and_file + 推飞书 + TTS。
          - on_input_needed_cb 由 voice 用 _make_input_callback 提前构造好传入,
            helper 不重新构造 (保留现有 ExitPlanMode/AskUserQuestion 卡片审批)。

        刻意复制 _handle_message_async 里的 card 段落, 不抽公共 helper —
        文本/inbox/voice 三处 lifecycle 微妙差异 (是否走 stop/cmd/team-msg/
        echo) 难以一刀切, 强统一会引入回归。等三处都稳定再 refactor。
        """
        _start_time = asyncio.get_running_loop().time()
        _progress_card_id: list = [None]
        _anim_task: list = [None]

        # ── Living Progress Card (unified update loop) ──
        _progress_history: list = []
        _pending_action: list = ["🧠 思考中..."]  # 缓存当前 action 文本
        _pending_tui: list = [None]                # TUI 模式优先 (lines 列表)
        _card_dirty = [True]

        def _get_usage_info() -> dict:
            try:
                return self._core.get_context_usage(user_key) or {}
            except Exception:
                log.debug("读 context 用量失败，进度卡不显示用量", exc_info=True)
                return {}

        async def on_progress(text: str):
            formatted = _format_progress(text)
            _pending_action[0] = formatted
            _pending_tui[0] = None
            _card_dirty[0] = True

        async def on_tui_step(lines: list):
            _pending_tui[0] = lines
            _card_dirty[0] = True

        # voice 也接日志频道 (跟文本路径一致)
        _log = self._log_buffer

        async def on_log(text: str):
            if _log:
                await _log.add(text)

        # 卡片更新循环 (节流统一出口, 避免高频 API)
        _anim_frame = [0]
        _tip_idx = [random.randint(0, len(_WITTY_TIPS) - 1)]
        _tip_counter = [0]

        async def _card_update_loop():
            try:
                while True:
                    await asyncio.sleep(_get_progress_throttle())
                    if not _progress_card_id[0]:
                        continue

                    _anim_frame[0] = (_anim_frame[0] + 1) % len(_CRAB_FRAMES)
                    _tip_counter[0] += 1
                    if _tip_counter[0] >= _TIP_CHANGE_EVERY:
                        _tip_counter[0] = 0
                        _tip_idx[0] = random.randint(0, len(_WITTY_TIPS) - 1)

                    now = asyncio.get_running_loop().time()
                    elapsed = now - _start_time
                    header = _make_header(_CRAB_FRAMES[_anim_frame[0]], _tip_idx[0])

                    # TUI 模式 > progress 模式
                    if _pending_tui[0] is not None:
                        lines = _pending_tui[0]
                        display = lines[-20:] if len(lines) > 20 else lines
                        history = display[:-1] if len(display) > 1 else []
                        current = display[-1] if display else "🧠 思考中..."
                    else:
                        history = _progress_history
                        current = _pending_action[0]

                    card = self._build_progress_card(
                        current_action=current,
                        history=history,
                        elapsed=elapsed,
                        header_text=header,
                        usage=_get_usage_info(),
                    )

                    # 把当前 action 提交到 history
                    if _card_dirty[0] and _pending_tui[0] is None:
                        action = _pending_action[0]
                        if action != "🧠 思考中..." and (
                            not _progress_history or _progress_history[-1] != action
                        ):
                            _progress_history.append(action)
                            if len(_progress_history) > 20:
                                _progress_history[:] = _progress_history[-20:]

                    _card_dirty[0] = False

                    try:
                        # 10s timeout（防 PatchCard API hang 让 loop 卡死）
                        await asyncio.wait_for(
                            self._async_update_card(_progress_card_id[0], card),
                            timeout=10,
                        )
                    except Exception:
                        log.debug("voice 进度卡刷新失败（下一帧再试）", exc_info=True)
            except asyncio.CancelledError:
                pass

        # BotCore.handle_message 不会主动调 reply, voice 自己发, 这里 noop
        async def _noop_reply(_text: str):
            pass

        content_with_override = "[channel: voice]\n" + content

        metadata = {
            "chat_id": chat_id,
            "from_voice": True,
            "on_progress": on_progress,
            "on_tui_step": on_tui_step,
            "on_input_needed": on_input_needed_cb,
            "on_log": on_log if _log else None,
            "on_tool_use": on_tool_use_cb,
            "on_voice_opening_text": on_voice_opening_text_cb,
        }
        msg = UnifiedMessage(
            channel_type="feishu",
            user_id=user_key,
            content=content_with_override,
            reply=_noop_reply,
            metadata=metadata,
        )

        # 发送初始 progress card
        init_card = self._build_progress_card(
            current_action="🧠 思考中...",
            history=[],
            elapsed=0,
            header_text=_make_header(_CRAB_FRAMES[0], random.randint(0, len(_WITTY_TIPS) - 1)),
            usage=self._core.get_context_usage(user_key) or {},
        )
        _progress_card_id[0] = await self._async_send_card_with_id(chat_id, init_card)

        # 启动更新循环
        _anim_task[0] = asyncio.create_task(_card_update_loop())

        try:
            result = await self._core.handle_message(msg)
        except Exception as e:
            log.error(f"_run_voice_message_with_card worker failed: {e}", exc_info=True)
            result = "嗯抱歉,我这边出了点问题。"
        finally:
            # 停止更新循环
            if _anim_task[0]:
                _anim_task[0].cancel()
                try:
                    await _anim_task[0]
                except asyncio.CancelledError:
                    pass
                except Exception:
                    log.debug("voice 进度卡更新循环收尾出错（不影响回复）", exc_info=True)
            # 删除 progress card（失败 fallback 到 ✅ 完成态）
            await self._finalize_progress_card(_progress_card_id[0], log_context="voice")

        return result or ""

    async def _handle_message_async(
        self,
        data: P2ImMessageReceiveV1,
        merged_items: Optional[list] = None,
    ):
        """异步处理飞书消息。"""
        try:
            event = data.event
            if not event or not event.message:
                return

            message = event.message
            sender = event.sender

            # 启动守护：on_channel_ready 前收到的消息回复提示
            if not self._ready:
                chat_id = message.chat_id
                if chat_id:
                    try:
                        await self._async_send_text(chat_id, f"⏳ {self._bot_name} 正在启动，请稍后再试～")
                    except Exception:
                        log.debug("启动中提示发送失败", exc_info=True)
                return

            # 解析基本信息
            chat_id = message.chat_id
            chat_type = message.chat_type  # "p2p" (私聊) or "group" (群聊)
            msg_type = message.message_type  # "text", "audio", "file", etc.
            message_id = message.message_id
            sender_open_id = sender.sender_id.open_id if sender and sender.sender_id else ""
            sender_type = sender.sender_type if sender else ""  # "user" or "app"

            log.info(f"MSG: sender={sender_open_id} type={sender_type} "
                     f"chat={chat_id} chat_type={chat_type} msg_type={msg_type} "
                     f"merged_count={len(merged_items) if merged_items else 1}")

            # 忽略 bot 自身消息
            if sender_open_id == self._bot_open_id:
                return

            # Team bot 消息处理
            is_team_msg = False
            if sender_type == "app" and sender_open_id in self._known_team_bots:
                # 检查是否 @了自己
                mentions = message.mentions or []
                mentioned_self = any(
                    m.id and m.id.open_id == self._bot_open_id
                    for m in mentions
                )
                if mentioned_self:
                    is_team_msg = True
                    log.info(f"TEAM MSG from bot {sender_open_id}")
                else:
                    return  # 未知 bot 或没 @自己
            elif sender_type == "app":
                return  # 其他 bot 消息忽略

            # 鉴权
            if not is_team_msg:
                if not self._open_id_allowed(sender_open_id):
                    # P2-1: 用户撤回原消息时不应 silent fail，fallback 到顶层 send
                    self._reply_text(
                        message_id,
                        "You are not authorized to use this bot.",
                        fallback_chat_id=chat_id,
                    )
                    log.warning(f"Unauthorized: {sender_open_id}")
                    return

            # 群聊需要 @bot 或在 auto_respond_chats 中
            is_mentioned = False
            if merged_items:
                is_mentioned = any(
                    any(m.id and m.id.open_id == self._bot_open_id for m in (it.event.message.mentions or []))
                    for it in merged_items if it.event and it.event.message
                )
            elif message.mentions:
                is_mentioned = any(
                    m.id and m.id.open_id == self._bot_open_id
                    for m in message.mentions
                )

            is_auto_chat = chat_id in self._auto_respond_chats

            if not is_team_msg and chat_type == "group" and not is_mentioned and not is_auto_chat:
                return

            # ── barge-in：**只在用户真的开口时**才掐掉正在念的 ──────────────
            # 语音通话那条路早就有 barge-in（`livekit_io.py` 里 CloseCrabLLM
            # flush 时调），但飞书语音消息走的是 STT → BotCore 这条，一路上没有
            # 任何地方碰得到 TTS 队列。而队列里的 reply 是**永不过期**的
            # （`discord_voice_sidecar.py` 里 `is_reply` 那个判断），于是上一轮
            # 的回复会一直排着，等这一轮说完才轮到它播 —— 听感就是「永远慢一拍」。
            # 只对真人私聊触发：群里别人说话不该掐掉正在念给本人听的内容。
            #
            # ⛔⛔ 2026-09-17 现场报的 bug：**打字也被当成了抢麦。**
            #   原来的判据是「私聊里用户发了消息」，没有区分他是用嘴还是用手。
            #   于是上一轮的正式回复正念到一半，用户在飞书里敲一行字，
            #   那一段语音就被当场掐断 —— 而他压根没开口，两个通道根本不冲突。
            #   现场原话：「这东西得排队输出，你不能把上一个正在输出的突然给停。」
            #
            # ⭐⭐⭐ 判据：**barge-in 的触发条件是「同一个通道被抢占」，
            #   不是「有新输入进来」。** 用嘴抢麦 → 该停；用手打字 → 该排队。
            #   ⭐ 排队这条链本来就是通的（单 consumer ＋ `wait_playout`），
            #     所以这里只要**不去掐它**，队列自己会把两段前后串好。
            #
            # ⚠️ 合并消息（同时发了语音和图）里只要有一条是语音，就算开口。
            if should_barge_in(sender_type, chat_type, msg_type, merged_items):
                try:
                    from ...bot.voice_client import get_client
                    get_client().interrupt(f"feishu:{msg_type}", queue="all")
                except Exception:
                    log.debug("barge-in 失败（语音栈可能没起）", exc_info=True)
            elif sender_type == "user" and chat_type == "p2p":
                log.info("不 barge-in：用户是打字不是开口（msg_type=%s）—— "
                         "让上一段念完，这一轮排在它后面", msg_type)

            # 解析消息内容（单条或合并多模态消息）
            if merged_items:
                extracted_parts = []
                for it in merged_items:
                    if it.event and it.event.message:
                        part = await self._parse_single_message_content(it.event.message)
                        if part:
                            extracted_parts.append(part)
                content = "\n\n".join(extracted_parts)
            else:
                content = await self._parse_single_message_content(message)

            if not content:
                return

            # 引用消息处理: 飞书 message.parent_id 标记 chris 在引用某条原消息.
            # 拉原消息内容 prepend 到 content, 让 Worker 看到完整上下文. 没这段
            # Worker 只看到 user 当前文字, 不知道在问哪条消息 → 答非所问.
            parent_id = getattr(message, "parent_id", "") or ""
            if parent_id:
                quoted_text = await self._fetch_quoted_message_text(parent_id)
                if quoted_text:
                    # 多行 quoted 每行加 "> " 前缀, 跟 markdown blockquote 一致
                    quoted_block = "\n".join(f"> {line}" for line in quoted_text.split("\n"))
                    content = f"[引用消息]\n{quoted_block}\n\n{content}"
                    log.info(
                        f"Injected quoted message (parent_id={parent_id[:16]}..., "
                        f"quoted_len={len(quoted_text)})"
                    )

            # 提前声明，确保 exception handler 可安全访问
            _progress_card_id: list = [None]
            _anim_task: list = [None]

            # 记录用户活跃 chat（移到 dict 末尾以标记为最近活跃）
            user_key = sender_open_id
            self._user_chats.pop(user_key, None)
            self._user_chats[user_key] = chat_id
            self._save_user_chats()

            # 注入消息来源
            raw_content = content
            if is_team_msg:
                content = f"[Teammate {sender_open_id} 的回复]\n\n{content}"
            else:
                if chat_type == "p2p":
                    content = f"[from: 飞书私聊]\n{content}"
                else:
                    content = f"[from: 飞书群 {chat_id}]\n{content}"

            # 用户暂停着又发来新消息（打字 / App 按住说话 / 点选项都走到这里）⇒ 人回来了：解除暂停、
            # 丢掉停着的和排着的旧段，这一轮的回复照常立刻播（Chris 2026-12-14 22:45 / 22:49）。
            # 不暂停时什么都不做（打字不打断正在念的）；播放口令、单独的急停词不算。
            if sender_type == "user" and chat_type == "p2p" and not is_team_msg:
                try:
                    from ...bot.voice_client import get_client
                    get_client().user_message(raw_content, f"feishu:{msg_type}")
                except Exception:
                    log.debug("解除暂停失败（语音栈可能没起）", exc_info=True)

            # 急刹车 / 文本指令 / 退出词都只看用户自己的正文：外部注入的合成消息（App 打字、
            # 按住说话、Zello）开头带 `[channel: …][当前时间: …][from: …]` 头，不剥的话
            # 「停」「/restart」的第一个词是 `[channel:`，一个都认不出。飞书原生消息没有这串头，不受影响。
            # team 消息不剥（bot 间派活里一句带头的「停」不该急停）。
            _ctl_header, _ctl_body = ("", raw_content.strip()) if is_team_msg \
                else split_channel_header(raw_content)

            # 急刹车
            is_stop, rest_content = _extract_stop_and_rest(_ctl_body)
            if is_stop:
                pending = self._pending_input.get(user_key)
                if pending and not pending.done():
                    pending.cancel()
                interrupted = await self._core.interrupt_worker(user_key)
                if interrupted:
                    await self._async_send_text(chat_id, "⏹ 已中断。")
                    if rest_content:
                        _ctl_body = rest_content
                        # 注入消息的那串头接回去（跟没急停时交给模型的格式一样）
                        rest_content = _ctl_header + rest_content
                        if is_team_msg:
                            content = f"[Teammate {sender_open_id} 的回复]\n\n{rest_content}"
                        elif chat_type == "p2p":
                            content = f"[from: 飞书私聊]\n{rest_content}"
                        else:
                            content = f"[from: 飞书群 {chat_id}]\n{rest_content}"
                        raw_content = rest_content
                    else:
                        return

            # 交互式工具回复拦截（用原始内容，不带 [from:] 前缀）
            pending = self._pending_input.get(user_key)
            if pending and not pending.done():
                pending.set_result(raw_content)
                log.info(f"Interactive input fulfilled: {raw_content[:80]}")
                return

            # 文本指令处理
            cmd = _ctl_body.split()[0].lower().rstrip("。.!！?？,，") if _ctl_body else ""
            if cmd in _TEXT_COMMANDS:
                arg = _ctl_body[len(cmd):].strip()
                await self._handle_text_command(cmd, user_key, chat_id, message_id, arg)
                return

            # 退出命令
            if _ctl_body.lower() in ("exit", "quit", "bye", "退出", "结束"):
                result = await self._core.end_session(user_key)
                await self._async_send_text(chat_id, result or "Session ended.")
                return

            # 文字 voice mode 开关 (per-user 状态, 持久化到 Firestore, 跨重启保持)
            # 去尾标点 (中英文句号/感叹号/问号/逗号), 用户语音转写常带终标点
            normalized = raw_content.strip().lower().rstrip("。.!！?？,，")
            # typo 容错: "语音" 常被打成 "语言"
            if normalized in (
                "开启语音模式", "开启语言模式",
                "/voice-mode-on", "/voice-on",
            ):
                self._text_voice_mode_users.add(user_key)
                self._persist_voice_mode_users()
                await self._async_send_text(
                    chat_id,
                    "🎤 已开启语音模式。后续回复用口语风格 + 情绪标签, "
                    "整段合成一条语音消息给你。说\"关闭语音模式\"恢复正常。",
                )
                return
            if normalized in (
                "关闭语音模式", "关闭语言模式",
                "/voice-mode-off", "/voice-off",
            ):
                self._text_voice_mode_users.discard(user_key)
                self._persist_voice_mode_users()
                await self._async_send_text(chat_id, "✅ 已关闭语音模式, 恢复正常回复。")
                return
            # 单说"语音模式" / "语言模式" 当 toggle: 当前关→开, 当前开→关
            if normalized in ("语音模式", "语言模式", "/voice-mode"):
                if user_key in self._text_voice_mode_users:
                    self._text_voice_mode_users.discard(user_key)
                    self._persist_voice_mode_users()
                    await self._async_send_text(
                        chat_id, "✅ 已关闭语音模式, 恢复正常回复。",
                    )
                else:
                    self._text_voice_mode_users.add(user_key)
                    self._persist_voice_mode_users()
                    await self._async_send_text(
                        chat_id,
                        "🎤 已开启语音模式。后续回复用口语风格 + 情绪标签, "
                        "整段合成一条语音消息给你。再说\"语音模式\"可关闭。",
                    )
                return

            # 始终注入 channel 标记 (规则在 system prompt 的"交互模式"段), 对称设计:
            # voice mode → [channel: voice] 走口语 + 情绪标签 + TTS;
            # 否则     → [channel: text]  走正常 markdown 文字.
            # 时刻都有标签, 避免"有时有有时无"让模型困惑.
            #
            # 例外: 外部注入、声明了「用嘴说的」的合成消息 (App 按住说话, 见
            # inject_synthetic_text(voice=True)) 自带完整的 [channel: voice] 头,
            # 这里强制语音模式且不再套第二层头 —— 套了第一行就成了 [channel: text]。
            _injected_voice = message_id in self._voice_injected_ids
            self._voice_injected_ids.discard(message_id)
            in_voice_mode = _injected_voice or user_key in self._text_voice_mode_users
            if not _injected_voice:
                _channel_tag = "voice" if in_voice_mode else "text"
                from datetime import datetime, timezone, timedelta
                _hkt = datetime.now(timezone(timedelta(hours=8)))
                _hkt_str = _hkt.strftime("%Y-%m-%d %H:%M HKT")
                content = f"[channel: {_channel_tag}]\n[当前时间: {_hkt_str}]\n" + content

            # 日志
            _log = self._log_buffer
            _start_time = asyncio.get_running_loop().time()
            if _log:
                preview = content[:1800]
                if len(content) > 1800:
                    preview += f"… ({len(content)} chars)"
                asyncio.create_task(
                    _log.send_now(f"📩 **{sender_open_id}** ({chat_type}):\n{preview}")
                )

            # 日志回调
            async def on_log(text: str):
                if _log:
                    await _log.add(text)

            # ── Living Progress Card (unified update loop) ──
            _progress_history: list = []
            # 缓冲区：on_progress / on_tui_step 只写这里，不直接调 API
            _pending_action: list = ["🧠 思考中..."]  # [current_action_text]
            _pending_tui: list = [None]  # [lines] or None
            _pending_reply_text: list = [""]  # [full_accumulated_text] from on_text_chunk
            _card_dirty = [True]  # 首次发送后立即标脏以触发第一帧

            def _get_usage_info() -> dict:
                """获取当前 session 的 usage 信息。"""
                try:
                    return self._core.get_context_usage(user_key) or {}
                except Exception:
                    log.debug("读 context 用量失败，进度卡不显示用量", exc_info=True)
                    return {}

            async def on_progress(text: str):
                """只缓存进度文本，不调飞书 API。由 _card_update_loop 统一刷新。"""
                formatted = _format_progress(text)
                _pending_action[0] = formatted
                _pending_tui[0] = None  # progress 模式优先于 tui 模式
                _card_dirty[0] = True

            async def on_tui_step(lines: list[str]):
                """只缓存 TUI 行，不调飞书 API。由 _card_update_loop 统一刷新。"""
                _pending_tui[0] = lines
                _card_dirty[0] = True

            async def on_text_chunk(delta: str, full: str):
                """流式 LLM text 累积回调。只写缓冲区，由 _card_update_loop 统一刷新。

                full = 本次 send() 内所有 assistant turn 的 text 拼接。每来一段就
                整体替换缓冲区（不做 append，由 worker 维护累积），让 progress card
                在原地展示"打字机式"逐段填充的回复。
                """
                # `<display>` 标签不显示（内容留着）；最终卡片拿的是 BotCore 剥好的那份
                from ...core.display_tags import strip_tags as _strip_display
                _pending_reply_text[0] = _strip_display(full or "")
                _card_dirty[0] = True

            # 交互式工具回调
            async def on_input_needed(info: dict) -> Optional[str]:
                tool = info.get("tool", "")
                inp = info.get("input", {})

                # 尝试用卡片（ExitPlanMode 和 AskUserQuestion）
                # 卡片 envelope 签名：锁定 only user_key 在 only chat_id 中
                # 的本次对话能点。chat_type ("p2p"|"group") 用于额外校验。
                if tool == "ExitPlanMode":
                    plan_content = inp.get("plan", "")
                    card = self._build_plan_approval_card(
                        plan_content,
                        expected_user_open_id=user_key,
                        expected_chat_id=chat_id,
                        expected_chat_type=chat_type,
                    )
                    self._last_interactive_card[user_key] = card
                    await self._async_send_card(chat_id, card)
                elif tool == "AskUserQuestion":
                    card = self._build_ask_question_card(
                        inp,
                        expected_user_open_id=user_key,
                        expected_chat_id=chat_id,
                        expected_chat_type=chat_type,
                    )
                    self._last_interactive_card[user_key] = card
                    await self._async_send_card(chat_id, card)
                else:
                    prompt_text = _format_interactive_prompt(info)
                    await self._async_send_text(chat_id, prompt_text)

                future = asyncio.get_running_loop().create_future()
                self._pending_input[user_key] = future
                try:
                    response = await asyncio.wait_for(future, timeout=300)
                    return response
                except asyncio.TimeoutError:
                    await self._async_send_text(chat_id, "⏰ 等待回复超时（5 分钟），自动继续。")
                    return "继续"
                except asyncio.CancelledError:
                    # 等的 future 被取消（/stop、新消息顶掉）＝ 没有回答，返回 None；
                    # 当前任务自己被取消（worker 关停）必须往上抛，不能吞成「没回答」接着跑
                    if getattr(asyncio.current_task(), "cancelling", lambda: 0)():
                        raise
                    return None
                finally:
                    self._pending_input.pop(user_key, None)
                    self._last_interactive_card.pop(user_key, None)

            # 回复函数
            async def reply_fn(text: str):
                await self._send_long(chat_id, text)

            # Team 消息路由：用最近活跃用户的 key，保持上下文连贯
            if is_team_msg:
                if self._user_chats:
                    # dict 保持插入顺序，最后一个 key 是最近活跃的
                    user_key = list(self._user_chats.keys())[-1]
                elif self._allowed_open_ids:
                    user_key = next(iter(self._allowed_open_ids))
                else:
                    log.error(f"Team msg from {sender_open_id} but no known users, dropping")
                    return

            # voice mode 中间过程播报（开场白 + 工具提示）2026-12-09 起由 BotCore 念：
            # 它看 metadata["speech"] == "voice" 自己装回调、自己问闸门、自己调 Voice Client，
            # 飞书只在 on_bot_speech 里推 LiveKit broadcast page（路径 B）。见 BotCore._speak_hint。

            # 构造 UnifiedMessage
            metadata = {
                "chat_id": chat_id,
                "on_progress": on_progress,
                "on_tui_step": on_tui_step,
                "on_input_needed": on_input_needed,
                "on_log": on_log if _log else None,
                "on_text_chunk": on_text_chunk,
                # 语音模式标记（BotCore 据此念回复、念中间播报）：语音模式整段念；
                # 否则念 <voice-summary> 或去格式的正文（2026-12-06 起的现行为）。
                "speech": SPEECH_VOICE if in_voice_mode else SPEECH_SUMMARY,
            }
            if is_team_msg:
                metadata["is_team_task"] = True
                metadata["from_bot"] = sender_open_id

            # 主人在私聊里亲手发的（真飞书消息 om_…，不是 App 注入 / inbox / 卡片按钮）→ 同步到 App。
            _mirror = (chat_type == "p2p" and not is_team_msg and bool(raw_content)
                       and str(message_id or "").startswith("om_")
                       and user_key == self._core.session_key())
            if _mirror:
                metadata["display_text"] = raw_content
                metadata["source"] = "feishu"
                metadata["voice"] = msg_type == "audio"
            # bot 回点表情（`<react/>`，App 表情回应第二期）挂到哪：飞书原消息（只认真消息 om_…，
            # `react_to_user` 判）；App 注入的那条带着 App 上那一行的段 id。
            metadata["message_id"] = str(message_id or "")
            _app_line = (getattr(self, "_injected_app_lines", None) or {}).pop(str(message_id or ""), "")
            if _app_line:
                metadata["app_line"] = _app_line
            _app_synth_src = (getattr(self, "_app_synth_sources", None) or {}).pop(str(message_id or ""), "")
            _app_synth = (chat_type == "p2p" and not is_team_msg
                          and (bool(_app_synth_src) or bool(_app_line)
                               or str(message_id or "").startswith("closecrab-app-")))

            msg = UnifiedMessage(
                channel_type="feishu",
                user_id=user_key,
                content=content,
                reply=reply_fn,
                metadata=metadata,
            )
            if _mirror:
                await self._core.mirror_user_message(msg, self)
            # 用户开口了：之前还挂着的推荐答案卡收起按钮（从 app / 通知 / 打字回答都走到这里）。
            await self._close_ask_card(user_key, content)

            # ── 统一卡片更新循环（动画 + 进度合并为单一出口）──
            _anim_frame = [0]
            _tip_idx = [random.randint(0, len(_WITTY_TIPS) - 1)]
            _tip_counter = [0]

            async def _card_update_loop():
                """唯一的卡片更新出口：每 tick 合并动画帧 + 最新进度，发一次 API。"""
                try:
                    while True:
                        await asyncio.sleep(_get_progress_throttle())
                        if not _progress_card_id[0]:
                            continue

                        # 推进动画帧（每 tick 都转）
                        _anim_frame[0] = (_anim_frame[0] + 1) % len(_CRAB_FRAMES)
                        _tip_counter[0] += 1
                        if _tip_counter[0] >= _TIP_CHANGE_EVERY:
                            _tip_counter[0] = 0
                            _tip_idx[0] = random.randint(0, len(_WITTY_TIPS) - 1)

                        now = asyncio.get_running_loop().time()
                        elapsed = now - _start_time
                        header = _make_header(_CRAB_FRAMES[_anim_frame[0]], _tip_idx[0])

                        # 确定当前显示内容：TUI 模式 > progress 模式
                        if _pending_tui[0] is not None:
                            lines = _pending_tui[0]
                            display = lines[-20:] if len(lines) > 20 else lines
                            history = display[:-1] if len(display) > 1 else []
                            current = display[-1] if display else "🧠 思考中..."
                        else:
                            history = _progress_history
                            current = _pending_action[0]

                        card = self._build_progress_card(
                            current_action=current,
                            history=history,
                            elapsed=elapsed,
                            header_text=header,
                            usage=_get_usage_info(),
                            reply_text=_pending_reply_text[0],
                        )

                        # 如果有新进度，先提交到 history（在发 API 之前）
                        if _card_dirty[0] and _pending_tui[0] is None:
                            action = _pending_action[0]
                            if action != "🧠 思考中..." and (not _progress_history or _progress_history[-1] != action):
                                _progress_history.append(action)
                                if len(_progress_history) > 20:
                                    _progress_history[:] = _progress_history[-20:]

                        _card_dirty[0] = False

                        # 唯一的 API 调用点：更新卡片，失败就跳过等下次
                        try:
                            # 10s timeout（防 PatchCard API hang 让 loop 卡死）
                            await asyncio.wait_for(
                                self._async_update_card(_progress_card_id[0], card),
                                timeout=10,
                            )
                        except Exception:
                            log.debug("进度卡刷新失败（下一帧再试）", exc_info=True)
                except asyncio.CancelledError:
                    pass

            # 发送初始 Progress Card
            init_card = self._build_progress_card(
                current_action="🧠 思考中...",
                history=[],
                elapsed=0,
                header_text=_make_header(_CRAB_FRAMES[0], random.randint(0, len(_WITTY_TIPS) - 1)),
                usage=self._core.get_context_usage(user_key) or {},
            )
            # 启动统一更新循环 (card_id 为 None 时自动跳过更新)
            _anim_task[0] = asyncio.create_task(_card_update_loop())

            # 进度卡片后台创建，不阻塞 BotCore 调用 (省 ~900ms)
            async def _create_card_bg():
                _progress_card_id[0] = await self._async_send_card_with_id(chat_id, init_card)
            _card_bg_task = asyncio.create_task(_create_card_bg())

            result = await self._core.handle_message(msg)

            # 停止卡片更新循环
            if _anim_task[0]:
                _anim_task[0].cancel()

            # 播放口令（暂停/后退…）：BotCore 毫秒级直接返回，**只发文字不出声** ——
            # 新合成的回执会把刚暂停的播放顶掉。进度卡是后台建的，这时多半还没建好，
            # 得等它建完再删，否则会留下一张永远「思考中」的卡。
            if is_control_reply(result):
                try:
                    await asyncio.wait_for(_card_bg_task, timeout=10)
                except Exception:
                    log.debug("等进度卡建好超时 / 出错，直接收尾", exc_info=True)
                await self._finalize_progress_card(
                    _progress_card_id[0], log_context="playback-cmd",
                )
                await reply_fn(str(result))
                # ControlReply 绝不进 TTS / 播放器（不会发 ccr-），必须把文字回执显式同步到 App
                # （特别是从 App 注入或 feishu_link=off 时，否则 App 侧完全无回音）。
                if _mirror or _app_synth:
                    _ctrl_origin = (
                        _app_synth_src if _app_synth_src
                        else ("closecrab-app-voice" if (_app_synth and _injected_voice)
                              else ("closecrab-app" if _app_synth else "feishu"))
                    )
                    await self._fanout(
                        "reply", str(result), origin=_ctrl_origin, user_key=user_key,
                    )
                self._kick_voice_progress(result, user_key, chat_id)
                return

            # P1-3: 处理完给原消息加 ✅ 表示完成
            # 失败 graceful（API 限流/无权限不影响主流程）
            # P3-2 修复: reaction 合成消息的 fake message_id 不是真飞书 ID（含 :reaction: 标记），
            #          飞书 API 会返回 99992354 拒绝；跳过 ack 避免污染日志
            if message_id and ":reaction:" not in message_id:
                async def _done_reaction():
                    await self._async_add_reaction(message_id, "DONE")
                asyncio.create_task(_done_reaction())

            if result:
                raw_result = result
                result, voice_file = self._extract_voice_file(result)
                result, voice_text = self._extract_voice_summary(result)

                # 流式 UI 收尾：把 progress card 原地 patch 为最终 reply card。
                # 用户体验：同一张卡从「思考中 → 工具历史 → 流式预览」最后变成
                # 「完整富文本回复」，不再删卡再发新消息。卡片 JSON 超 28KB 或
                # patch 失败时 fallback 到旧路径（删卡 + 发新消息）。
                patched = False
                if _progress_card_id[0]:
                    try:
                        final_card = self._build_reply_card(result)
                        card_json = json.dumps(final_card)
                        if len(card_json) <= 28000:
                            patched = await self._async_update_card(
                                _progress_card_id[0], final_card,
                            )
                        else:
                            log.info(
                                f"Final reply card too large ({len(card_json)}B), "
                                f"fallback to delete+send"
                            )
                    except Exception as e:
                        log.warning(f"Final card patch failed: {e}", exc_info=True)

                if not patched:
                    # Fallback: 删 progress card + 发新消息（与改造前行为一致）
                    # 删失败时 fallback 到 ✅ 完成态，避免卡片冻在 timer
                    await self._finalize_progress_card(
                        _progress_card_id[0], log_context="text-fallback",
                    )
                    await reply_fn(result)

                if voice_file:
                    asyncio.create_task(self._send_voice_file(chat_id, voice_file))

                # 回复显示完了 → BotCore 按 metadata["speech"] 决定念不念、念哪段
                # （语音模式整段念；否则念 <voice-summary> 或去格式的正文）。2026-12-09 第 3 步。
                # 主人私聊里的这一轮再同步到 App（没念出来的那种，念了的由播放器推）。
                asyncio.create_task(self._core.finish_reply(
                    msg, raw_result, self, shown=result if _mirror else None))
                # bot 举手且带了推荐答案：正文后面补一张按钮卡。
                await self._send_ask_options_card(chat_id, user_key)
            else:
                # 空 result：删 progress card（无内容可保留）
                await self._finalize_progress_card(
                    _progress_card_id[0], log_context="text-empty",
                )

            # 日志
            if _log:
                await _log.flush()
                elapsed = asyncio.get_running_loop().time() - _start_time
                chars = len(result) if result else 0
                reply_preview = ""
                if result:
                    lines = result.strip().split("\n")
                    preview_lines = lines[:5]
                    preview_text = "\n".join(preview_lines)
                    if len(preview_text) > 400:
                        preview_text = preview_text[:400] + "…"
                    if len(lines) > 5:
                        preview_text += f"\n… (+{len(lines) - 5} lines)"
                    reply_preview = f"\n```\n{preview_text}\n```"
                await _log.send_now(
                    f"✅ 回复完成 ({chars} chars, {elapsed:.1f}s){reply_preview}"
                )

            # 回复已发出 → 检测模型本轮是否写了 .self_restart marker。
            # 放最后：保证用户先收到回复，再走干净的 exit-42 重启通道。
            await self._check_self_restart(user_key, chat_id)

        except Exception as e:
            # 异常时也要停止 dots 动画
            if _anim_task[0]:
                _anim_task[0].cancel()
            log.error(f"Error handling message: {e}", exc_info=True)
            if self._log_buffer:
                await self._log_buffer.flush()
                await self._log_buffer.send_now(f"❌ Error: {e}")
            try:
                chat_id = data.event.message.chat_id if data.event and data.event.message else None
                if chat_id:
                    # 尝试将 progress card 原地更新为 error card
                    error_card = self._build_error_card(
                        error=str(e),
                        context="处理消息时发生异常",
                    )
                    card_id = _progress_card_id[0]
                    if card_id:
                        try:
                            await self._async_update_card(card_id, error_card)
                            return
                        except Exception:
                            log.debug("把进度卡改成错误卡失败，改发新的错误卡", exc_info=True)
                    # fallback: 发新 error card
                    sent = await self._async_send_card_with_id(chat_id, error_card)
                    if not sent:
                        await self._async_send_text(chat_id, f"⚠️ Error: {e}")
            except Exception:
                log.warning("出错后给用户报错（错误卡和文字）也失败了，用户看不到这次的错误", exc_info=True)
