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

"""主通道 host：消息入口和防抖：飞书消息 / 表情 / 菜单事件、合成消息注入。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import json
import logging
from pathlib import Path
from typing import Optional

from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
from lark_oapi.api.im.v1.model.p2_im_message_reaction_created_v1 import (
    P2ImMessageReactionCreatedV1,
)

from .rules import (
    _TEXT_COMMANDS, _extract_stop_and_rest,
)

log = logging.getLogger("closecrab.channels.host")


class InboundMixin:

    def _open_id_allowed(self, open_id: str) -> bool:
        """飞书白名单判定：空名单拒绝所有人，显式 allow_all 才开放（core/auth.allowlist_permits）。"""
        from ...core.auth import allowlist_permits
        return allowlist_permits(self._allowed_open_ids, open_id,
                                 getattr(self, "_allow_all", False))

    # ── 消息接收事件处理 ──

    # P3-2: 我们自己用 DONE 做完成 ack，听到这个 emoji 必须忽略，
    # 否则 bot 给自己加 reaction → 触发 reaction event → bot 觉得有人 react →
    # 又 ack 一次 → 死循环。
    _OWN_ACK_EMOJI_TYPES = {"DONE"}

    # 用户 → bot 的语义映射（reaction 当作"快捷指令"）在 `core/reactions.py`，跟 App 的 `cc.react` 共用一张语义表
    # （2026-12-16 App 表情回应第二期）。未列出的 emoji 转一句通用的「用户加了 emoji Y」，由 LLM 自行判断。
    # 必须明确告诉模型这是用户表态信号，不是 yes/no 问题 —— 早期写「请理解为：批准」让 R1 这类模型回了 NO。
    # 原来表里的 X / QUESTION / AGREE / NO_GOOD 不在飞书官方表情列表里（永远等不到），已换成表里的代号。

    def _on_reaction_event(self, data: P2ImMessageReactionCreatedV1) -> None:
        """SDK 线程入口：reaction 事件 → 合成消息事件 → 进 BotCore。

        镜像 OpenClaw extensions/feishu/src/monitor.account.ts:resolveReactionSyntheticEvent。
        过滤逻辑保留与 OpenClaw 一致：app/operator_type=app/自反应/ack emoji 一律忽略。
        """
        if self._loop is None:
            log.warning("reaction event but loop not ready, dropping")
            return
        try:
            evt = data.event
            if not evt:
                return
            emoji_type = evt.reaction_type.emoji_type if evt.reaction_type else None
            message_id = evt.message_id
            user_open_id = evt.user_id.open_id if evt.user_id else None
            operator_type = evt.operator_type
            app_id = evt.app_id
        except Exception as e:
            log.warning(f"reaction event parse failed: {e}")
            return

        log.info(
            f"REACTION raw: user={user_open_id} emoji={emoji_type} "
            f"target_msg={message_id} op_type={operator_type} app_id={app_id}"
        )

        if not emoji_type or not message_id or not user_open_id:
            log.debug(f"reaction event missing required fields, ignored")
            return

        # 自反应：bot 自己加的 EYES/DONE 也会触发此回调，必须丢弃
        if operator_type == "app":
            log.debug(f"REACTION ignored: operator_type=app")
            return
        if user_open_id == self._bot_open_id:
            log.debug(f"REACTION ignored: from self (bot_open_id)")
            return
        if app_id and self._app_id and app_id == self._app_id:
            log.debug(f"REACTION ignored: from self (app_id match)")
            return
        if emoji_type in self._OWN_ACK_EMOJI_TYPES:
            log.debug(f"REACTION ignored: own ack emoji {emoji_type}")
            return

        log.info(
            f"REACTION dispatch: user={user_open_id} emoji={emoji_type} target_msg={message_id}"
        )
        asyncio.run_coroutine_threadsafe(
            self._handle_reaction_async(message_id, emoji_type, user_open_id),
            self._loop,
        )

    async def _handle_reaction_async(
        self, message_id: str, emoji_type: str, user_open_id: str
    ) -> None:
        """异步：reaction → lookup 原消息拿 chat_id → 合成 P2ImMessageReceiveV1 → 路由。

        约束（与 OpenClaw 对齐）：只对 bot 自己发出的消息上的 reaction 响应，避免
        群聊里别人互相 reaction 触发 bot。
        """
        # 鉴权：reactor 必须在白名单
        if not self._open_id_allowed(user_open_id):
            log.info(f"reaction from unauthorized {user_open_id}, ignored")
            return

        # 查原消息（取 chat_id + 验证是否 bot 自己的消息）
        try:
            from lark_oapi.api.im.v1 import GetMessageRequest
            req = GetMessageRequest.builder().message_id(message_id).build()
            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message.get, req
            )
            if not resp.success() or not resp.data or not resp.data.items:
                log.info(f"reaction target {message_id} not found, ignored")
                return
            original = resp.data.items[0]
            target_chat_id = original.chat_id
            target_sender_id = (
                original.sender.id if original.sender else None
            )
            target_sender_type = (
                original.sender.sender_type if original.sender else None
            )
            # SDK 的 Message 不返回 chat_type，飞书 p2p/group 的 chat_id 都是 oc_ 前缀，
            # 必须调 chat.get 查 chat_mode 才能区分（缓存避免每次 reaction 都打 API）
            target_chat_type = await self._resolve_chat_type(target_chat_id)
        except Exception as e:
            log.warning(f"reaction lookup failed for {message_id}: {e}")
            return

        # 安全边界：只对 bot 发出的消息响应（避免群里别人间互相 reaction 触发 bot）
        is_bot_msg = (
            target_sender_type == "app"
            or target_sender_id == self._bot_open_id
        )
        if not is_bot_msg:
            log.info(
                f"reaction on non-bot message {message_id} (sender={target_sender_id}), ignored"
            )
            return

        if not target_chat_id:
            log.info(f"reaction target {message_id} missing chat_id, ignored")
            return

        # 语义映射：未识别的 emoji 用通用模板
        from ...core.reactions import feishu_notice
        synthetic_text = feishu_notice(emoji_type)

        # 构造伪 P2ImMessageReceiveV1，最小字段，复用 _handle_message_async
        synthetic_id = f"{message_id}:reaction:{emoji_type}:{int(asyncio.get_running_loop().time()*1000)}"
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": user_open_id},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "root_id": message_id,
                    "parent_id": message_id,
                    "create_time": "0",
                    "chat_id": target_chat_id,
                    "chat_type": target_chat_type or "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": synthetic_text}),
                    "mentions": [],
                },
            },
        }
        # 用 SDK 的反序列化器将 dict → P2ImMessageReceiveV1
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
        except Exception as e:
            log.warning(f"reaction synthetic event construct failed: {e}")
            return

        await self._handle_message_async(synthetic_event)

    async def inject_synthetic_text(self, open_id: str, chat_id: str, text: str,
                                    source: str = "", voice: bool = False, app_line: str = ""):
        """外部注入一条文字消息到消息处理流程，当作 open_id 在 chat_id 里发的一条私聊。

        通用接口，调用方有 CloseCrab App 的文字消息（`channels/app/`，LiveKit `lk.chat`）
        和 App 的按住说话（`channels/app/`，`cc.voice`）。
        `source` 只用来拼合成消息 id 和打日志，方便在日志里分清是谁注入的；
        不给就是 `injected-<毫秒>`（2027-01-02 前默认是 Zello 的 `zello-stt`，随 Zello 归档改掉）。

        `voice=True`：这条是用嘴说的（已经过 STT），`text` 自带完整的头
        （`[channel: voice]` 开头）。处理时强制走语音模式 —— 不再套一层
        `[channel: ...]` 头、整段回复送 TTS —— 跟主人有没有开文字语音模式无关。

        `app_line`：这条在 App 上那一行的段 id（App 表情回应第二期）。带进这一轮的 `metadata["app_line"]`，
        bot 回点表情（`<react/>`）时 LiveKit 通道按它挂到 App 那一行上。
        """
        import time as _t
        _t0 = _t.monotonic()
        from ...core.line_ids import new_line_body
        synthetic_id = f"{source or 'injected'}-{new_line_body()}"   # 同一毫秒两条不串（S1）
        if voice:
            self._voice_injected_ids.add(synthetic_id)
        if app_line:
            if not hasattr(self, "_injected_app_lines"):
                self._injected_app_lines = {}
            self._injected_app_lines[synthetic_id] = app_line
        if str(source or "").startswith("closecrab-app") or app_line:
            if not hasattr(self, "_app_synth_sources"):
                self._app_synth_sources = {}
            if len(self._app_synth_sources) > 200:
                for _k in list(self._app_synth_sources)[: len(self._app_synth_sources) - 100]:
                    self._app_synth_sources.pop(_k, None)
            self._app_synth_sources[synthetic_id] = str(source or "closecrab-app")
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": open_id},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "chat_id": chat_id,
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": text}),
                    "mentions": [],
                },
            },
        }
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
        except Exception as e:
            log.warning(f"inject_synthetic_text construct failed: {e}")
            return
        log.info("[%s inject] event 构造: %.0fms, 进入 _handle_message_async",
                 source, (_t.monotonic() - _t0) * 1000)
        await self._handle_message_async(synthetic_event)
        log.info("[%s inject] _handle_message_async 完成: %.0fms", source,
                 (_t.monotonic() - _t0) * 1000)

    def _on_bot_menu_clicked(self, data) -> None:
        """P3-5: bot 自定义菜单点击事件回调（SDK 线程）。

        飞书 app 后台「机器人能力 → 自定义菜单」配置 event_key。
        约定：event_key 为 _TEXT_COMMANDS 里的命令名（带 / 或不带均可），
        如 `/restart` `restart` `voice`。未知 key 当普通文本输入处理。

        飞书 menu 事件不带 chat_id，需要从 _user_chats 反查用户最近活跃 chat。
        """
        if self._loop is None:
            log.warning("bot menu event but loop not ready, dropping")
            return
        try:
            evt = data.event
            if not evt:
                return
            operator = evt.operator
            user_open_id = ""
            if operator:
                op_id = getattr(operator, "operator_id", None) or getattr(operator, "id", None)
                if op_id:
                    user_open_id = getattr(op_id, "open_id", "") or ""
                if not user_open_id:
                    user_open_id = getattr(operator, "open_id", "") or ""
            event_key = (evt.event_key or "").strip()
            log.info(f"BOT_MENU click: user={user_open_id} key={event_key!r}")
            if not user_open_id or not event_key:
                log.debug("bot menu event missing operator open_id or event_key, ignored")
                return
            asyncio.run_coroutine_threadsafe(
                self._handle_bot_menu_async(user_open_id, event_key),
                self._loop,
            )
        except Exception as e:
            log.error(f"_on_bot_menu_clicked failed: {e}", exc_info=True)

    async def _handle_bot_menu_async(self, user_open_id: str, event_key: str) -> None:
        """处理 bot menu 点击：鉴权 → 找 chat → 转为文本命令或合成消息。"""
        # 鉴权
        if not self._open_id_allowed(user_open_id):
            log.warning(f"BOT_MENU unauthorized: {user_open_id}")
            return

        # 找用户最近活跃 chat
        chat_id = self._user_chats.get(user_open_id)
        if not chat_id:
            log.warning(
                f"BOT_MENU dropped: no known chat for user {user_open_id} "
                f"(用户从未跟 bot 私聊过)"
            )
            return

        # 命令规范化：event_key=restart / Restart / /restart → /restart
        normalized = event_key.lower().strip()
        if not normalized.startswith("/"):
            normalized = "/" + normalized

        if normalized in _TEXT_COMMANDS:
            log.info(f"BOT_MENU dispatch as text command: {normalized}")
            # _handle_text_command 需要 message_id 用于 reply；这里没有原消息，传空
            await self._handle_text_command(normalized, user_open_id, chat_id, "")
            return

        # 未知 event_key → 当作普通文本消息合成 inbound 走正常流程
        log.info(f"BOT_MENU unknown event_key {event_key!r}, treating as text input")
        synthetic_id = f"botmenu:{event_key}:{int(asyncio.get_running_loop().time()*1000)}"
        # chat_type 用 chat.get 查（与 reaction 一致）
        chat_type = await self._resolve_chat_type(chat_id)
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": user_open_id},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "create_time": "0",
                    "chat_id": chat_id,
                    "chat_type": chat_type or "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": event_key}),
                    "mentions": [],
                },
            },
        }
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
            # 菜单触发不走 debouncer（用户点击是明确意图）
            await self._handle_message_async(synthetic_event)
        except Exception as e:
            log.warning(f"BOT_MENU synthetic event construct failed: {e}")

    def _on_message_event(self, data: P2ImMessageReceiveV1) -> None:
        """WebSocket 消息事件回调（在 SDK 线程中执行）。

        将处理调度到 asyncio event loop，经过 InboundDebouncer 合并连发。
        """
        if self._loop is None:
            try:
                sender_id = data.event.sender.sender_id.open_id if data.event and data.event.sender and data.event.sender.sender_id else "?"
                chat_id = data.event.message.chat_id if data.event and data.event.message else "?"
            except Exception:
                log.debug("事件里取不到发送者 / 会话 ID（只影响这条日志）", exc_info=True)
                sender_id, chat_id = "?", "?"
            log.error(f"Event loop not ready, dropping message from {sender_id} in chat {chat_id}")
            return
        asyncio.run_coroutine_threadsafe(
            self._inbound_debouncer.enqueue(data), self._loop
        )

    def _build_debounce_key(self, data: P2ImMessageReceiveV1) -> Optional[str]:
        """同一 chat 内同一 sender 的消息进一个 buffer。"""
        try:
            evt = data.event
            if not evt or not evt.message or not evt.sender or not evt.sender.sender_id:
                return None
            sender = evt.sender.sender_id.open_id
            chat = evt.message.chat_id
            if not sender or not chat:
                return None
            return f"{chat}::{sender}"
        except Exception:
            log.debug("事件结构不全，取不到防抖 key，这条不防抖", exc_info=True)
            return None

    def _should_debounce_msg(self, data: P2ImMessageReceiveV1) -> bool:
        """只对真人用户的普通消息防抖，合并短时间内的多模态连发。

        跳过：
        - team bot（sender_type=app）：bot 互发不需要合并
        - 特殊控制命令（例如以 / 或 停止 开头的消息）：不防抖，立即冲刷处理
        """
        try:
            evt = data.event
            if not evt or not evt.message or not evt.sender:
                return False
            if evt.sender.sender_type == "app":
                return False
            msg_type = evt.message.message_type
            if msg_type not in ("text", "image", "media", "audio", "file", "post"):
                return False
            if msg_type == "text":
                raw = evt.message.content or "{}"
                try:
                    text = (json.loads(raw) if raw else {}).get("text", "")
                    is_stop, _ = _extract_stop_and_rest(text)
                    if text.startswith("/") or is_stop:
                        return False
                except Exception:
                    log.debug("解析消息文本失败，按普通消息防抖", exc_info=True)
            return True
        except Exception:
            log.debug("判断要不要防抖出错，这条不防抖", exc_info=True)
            return False

    async def _on_debounced_flush(self, items: list) -> None:
        """Debouncer flush 回调：合并 items 后调用 _handle_message_async。

        - 1 条：直通
        - N 条：合并所有文本与多模态附件后统一 dispatch
        """
        if not items:
            return
        if len(items) == 1:
            await self._handle_message_async(items[0])
            return

        try:
            log.info(f"DEBOUNCE flush: merging {len(items)} multimodal messages")
            await self._handle_message_async(items[-1], merged_items=items)
        except Exception as e:
            log.error(f"debounced flush failed: {e}", exc_info=True)
            for item in items:
                try:
                    await self._handle_message_async(item)
                except Exception:
                    log.warning("防抖合并失败后逐条重放也失败，这条消息没处理", exc_info=True)

    async def _parse_single_message_content(self, message) -> str:
        """解析单条消息内容（文本、语音、图片、视频、附件、富文本、位置）。"""
        msg_type = getattr(message, "message_type", "") or ""
        chat_id = getattr(message, "chat_id", "") or ""
        content = ""
        if msg_type == "text":
            try:
                content_json = json.loads(message.content)
                content = content_json.get("text", "")
            except (json.JSONDecodeError, TypeError):
                content = message.content or ""
            # 去掉 @bot 的 mention 占位符
            if message.mentions:
                for m in message.mentions:
                    if m.key:
                        content = content.replace(m.key, "").strip()

        elif msg_type == "audio":
            # 只有后端模型原生吃音频（Gemini）才透传附件；dsh 挂 Claude 时
            # 透传会让 read_multimodal 失败，必须退回 STT。
            if self._core and self._core.supports_native_audio():
                file_info = await self._download_attachment(message)
                if file_info:
                    path, fname = file_info
                    content = f"[Attached file: {fname} (saved at {path})]"
                else:
                    if chat_id:
                        await self._async_send_text(chat_id, "⚠️ 音频下载失败")
                    return ""
            else:
                # 传统 worker：下载并 STT
                voice_text = await self._process_audio(message)
                if voice_text is None:
                    if chat_id:
                        await self._async_send_text(chat_id, "🎤 没听到声音（这段语音里没有清晰的人声）")
                    return ""
                if voice_text:
                    if chat_id:
                        await self._async_send_text(chat_id, f"🎤 语音识别: {voice_text}")
                    content = voice_text
                else:
                    if chat_id:
                        await self._async_send_text(chat_id, "⚠️ 语音识别失败")
                    return ""

        elif msg_type in ("file", "image", "media"):
            # 文件、图片或视频附件：下载到 /tmp
            file_info = await self._download_attachment(message)
            if file_info:
                path, fname = file_info
                content = f"[Attached file: {fname} (saved at {path})]"
                is_av = msg_type == "media" or Path(fname).suffix.lower() in (
                    ".ogg", ".mp3", ".wav", ".m4a", ".flac", ".aac",
                    ".mp4", ".webm", ".mov",
                )
                if is_av and self._core and \
                        not self._core.supports_native_audio():
                    content += (
                        " [NOTE: the current backbone model has no native "
                        "audio/video understanding — do NOT call "
                        "read_multimodal on this file; tell the user the "
                        "backend must be switched to a Gemini model first.]"
                    )
            else:
                if chat_id:
                    await self._async_send_text(chat_id, "⚠️ 附件下载失败")
                return ""

        elif msg_type == "post":
            # 富文本消息（图文混合、带格式文本等）
            try:
                post_json = json.loads(message.content) if message.content else {}
                # 飞书 post 有 locale 包装: {"zh_cn": {"title": ..., "content": [...]}}
                post_body = None
                for locale in ("zh_cn", "en_us", "ja_jp"):
                    if locale in post_json:
                        post_body = post_json[locale]
                        break
                if not post_body and "content" in post_json:
                    post_body = post_json  # 无 locale 包装

                if not post_body:
                    content = "(无法解析富文本消息)"
                else:
                    text_parts = []
                    image_keys = []
                    title = post_body.get("title", "")
                    if title:
                        text_parts.append(title)

                    for paragraph in post_body.get("content", []):
                        para_texts = []
                        for elem in paragraph:
                            tag = elem.get("tag", "")
                            if tag == "text":
                                para_texts.append(elem.get("text", ""))
                            elif tag == "a":
                                link_text = elem.get("text", "")
                                href = elem.get("href", "")
                                para_texts.append(f"{link_text}({href})" if href else link_text)
                            elif tag == "at":
                                # 跳过 @bot 自身
                                uid = elem.get("user_id", "")
                                if uid != self._bot_open_id:
                                    para_texts.append(elem.get("text", f"@{uid}"))
                            elif tag == "img":
                                key = elem.get("image_key", "")
                                if key:
                                    image_keys.append(key)
                        if para_texts:
                            text_parts.append("".join(para_texts))

                    # 下载嵌入的图片
                    for img_key in image_keys:
                        file_info = await self._download_resource_by_key(
                            message.message_id, img_key, "image", ".jpg",
                        )
                        if file_info:
                            path, fname = file_info
                            text_parts.append(f"[Attached image: {fname} (saved at {path})]")
                        else:
                            text_parts.append(f"[Failed to download image: {img_key}]")

                    content = "\n".join(text_parts)
            except Exception as e:
                log.error(f"Post message parse failed: {e}", exc_info=True)
                content = "(富文本消息解析失败)"

            # 去掉 @bot 的 mention 占位符
            if message.mentions:
                for m in message.mentions:
                    if m.key:
                        content = content.replace(m.key, "").strip()

        elif msg_type == "location":
            try:
                loc_data = json.loads(message.content)
                lat = loc_data.get("latitude", "")
                lon = loc_data.get("longitude", "")
                name = loc_data.get("name", "")
                addr = loc_data.get("address", "")
                content = f"[用户分享了位置] {name} {addr} (lat={lat}, lon={lon})"
                log.info(f"Location message: {content}")
            except Exception as e:
                log.warning(f"Location parse failed: {e}")
                content = "(位置消息解析失败)"

        else:
            log.info(f"Unsupported msg_type: {msg_type}")
            return ""

        return content
