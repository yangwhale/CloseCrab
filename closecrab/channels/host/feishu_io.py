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

"""主通道 host：飞书平台收发：发 / 改 / 删消息和卡片、表情、引用、下载附件、长消息分段（以后把飞书拆成插件就从这里下手）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import json
import logging
import re
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Optional

import lark_oapi as lark
from lark_oapi import ws as lark_ws
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    CreateMessageReactionRequest,
    CreateMessageReactionRequestBody,
    DeleteMessageReactionRequest,
    DeleteMessageRequest,
    Emoji,
    GetMessageResourceRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
    PatchMessageRequest,
    PatchMessageRequestBody,
)

from ...core.types import UnifiedMessage
from ...infra.feishu_reply_card import _CARD_REQUIRED_PATTERN, _MD_PATTERN, build_reply_card
from ...core.speech import SPEECH_SUMMARY, SPEECH_VOICE
from .text_chunking import chunk_text_for_outbound

log = logging.getLogger("closecrab.channels.host")

# 飞书纯文本消息长度上限（飞书 API 实际允许 ~30k，但 4000 与 OpenClaw 对齐，保留缓冲）
FEISHU_TEXT_CHUNK_LIMIT = 4000


# 飞书输出风格
FEISHU_STYLE_SKILL = Path.home() / ".claude/skills/feishu-style/SKILL.md"


def load_feishu_style() -> str:
    """从 feishu-style skill 文件加载格式规则，fallback 到 chat-style。"""
    for path in [FEISHU_STYLE_SKILL, Path.home() / ".claude/skills/chat-style/SKILL.md"]:
        try:
            content = path.read_text()
            parts = content.split("---", 2)
            body = parts[2].strip() if len(parts) >= 3 else content
            return f"你正在通过飞书与用户交互。\n\n{body}"
        except FileNotFoundError:
            continue
    return "你正在通过飞书与用户交互，请用简短对话式风格回复，不要用表格。"


class FeishuIOMixin:

    def _build_ws_client(self):
        """构建 WebSocket 客户端和事件处理器。"""
        handler_builder = lark.EventDispatcherHandler.builder("", "")

        # 注册消息接收事件
        handler_builder.register_p2_im_message_receive_v1(self._on_message_event)

        # 注册卡片回调
        handler_builder.register_p2_card_action_trigger(self._on_card_action)

        # P3-2: reaction → 合成 inbound（用户给 bot 消息加 emoji 当作一次输入）
        handler_builder.register_p2_im_message_reaction_created_v1(
            self._on_reaction_event
        )

        # P3-5: bot menu（左下角"+"菜单按钮）→ 合成命令
        # 飞书 app 后台「机器人能力 → 自定义菜单」配置菜单项，event_key 决定动作
        try:
            handler_builder.register_p2_application_bot_menu_v6(
                self._on_bot_menu_clicked
            )
        except Exception as e:
            log.debug(f"bot_menu_v6 register failed (SDK 旧版本忽略): {e}")

        event_handler = handler_builder.build()

        self._ws_client = lark_ws.Client(
            app_id=self._app_id,
            app_secret=self._app_secret,
            event_handler=event_handler,
            domain=self._domain,
            log_level=lark.LogLevel.INFO,
        )

    # ── 消息发送 ──

    def _send_text(self, chat_id: str, text: str, id_type: str = "chat_id") -> Optional[str]:
        """同步发送文本消息，返回 message_id（失败返回 None）。"""
        body = CreateMessageRequestBody.builder() \
            .receive_id(chat_id) \
            .msg_type("text") \
            .content(json.dumps({"text": text})) \
            .build()
        req = CreateMessageRequest.builder() \
            .receive_id_type(id_type) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.create(req)
        if not resp.success():
            log.error(f"Send text failed: {resp.code} {resp.msg}")
            return None
        return resp.data.message_id if resp.data else None

    def _delete_message(self, message_id: str) -> bool:
        """同步撤回/删除消息。"""
        req = DeleteMessageRequest.builder().message_id(message_id).build()
        resp = self._client.im.v1.message.delete(req)
        if not resp.success():
            log.warning(f"Delete message failed: {resp.code} {resp.msg}")
            return False
        return True

    def _send_card(self, chat_id: str, card: dict, id_type: str = "chat_id") -> Optional[str]:
        """同步发送 Interactive Card，返回 message_id。"""
        body = CreateMessageRequestBody.builder() \
            .receive_id(chat_id) \
            .msg_type("interactive") \
            .content(json.dumps(card)) \
            .build()
        req = CreateMessageRequest.builder() \
            .receive_id_type(id_type) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.create(req)
        if not resp.success():
            log.error(f"Send card failed: {resp.code} {resp.msg}")
            return None
        return resp.data.message_id if resp.data else None

    # 飞书"被引用消息已撤回/不存在"错误码（OpenClaw 实测）：
    # - 230011: The message was withdrawn
    # - 231003: The message is not found
    _REPLY_FALLBACK_CODES = (230011, 231003)

    def _reply_text(
        self,
        message_id: str,
        text: str,
        fallback_chat_id: Optional[str] = None,
        fallback_id_type: str = "chat_id",
    ) -> bool:
        """同步回复指定消息。被引用消息撤回/删除时自动 fallback 到顶层 send。

        参数:
          message_id: 要 reply 的目标消息 ID
          text: 文本内容
          fallback_chat_id: 失败 fallback 用的目标 chat/user ID（None 不 fallback）
          fallback_id_type: chat_id 或 open_id（与 _send_text 一致）
        """
        body = ReplyMessageRequestBody.builder() \
            .msg_type("text") \
            .content(json.dumps({"text": text})) \
            .build()
        req = ReplyMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.reply(req)
        if resp.success():
            return True

        # reply 失败：被撤回/不存在 → 退回到顶层 send（保留 toast 友好度）
        if resp.code in self._REPLY_FALLBACK_CODES and fallback_chat_id:
            log.info(
                f"Reply target {message_id} unavailable (code={resp.code} {resp.msg}), "
                f"falling back to top-level send"
            )
            sent_id = self._send_text(fallback_chat_id, text, fallback_id_type)
            return sent_id is not None

        log.error(f"Reply failed: {resp.code} {resp.msg}")
        return False

    async def _async_send_text(self, chat_id: str, text: str):
        """异步发送文本消息（在 executor 中运行同步 API）。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._send_text, chat_id, text)

    async def _async_send_text_with_id(self, chat_id: str, text: str) -> Optional[str]:
        """异步发送文本消息，返回 message_id。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._send_text, chat_id, text)

    async def _async_delete_message(self, message_id: str):
        """异步删除消息。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._delete_message, message_id)

    def _update_card(self, message_id: str, card: dict) -> bool:
        """同步更新已发送的卡片消息内容（原地替换，使用 PatchMessage API）。"""
        body = PatchMessageRequestBody.builder() \
            .content(json.dumps(card)) \
            .build()
        req = PatchMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.patch(req)
        if not resp.success():
            log.warning(f"Update card failed: {resp.code} {resp.msg}")
            return False
        return True

    @staticmethod
    def build_mentioned_text(targets: list[dict], message: str) -> str:
        """构造文本消息的 @mention 前缀。

        targets: [{"open_id": "ou_xxx", "name": "Alice"}, ...]
        返回 "<at user_id=\"ou_xxx\">Alice</at> <at ...>Bob</at> message"

        镜像 OpenClaw extensions/feishu/src/mention.ts:buildMentionedMessage。
        飞书 text 消息内的 <at user_id="..."> 标签会被自动渲染为 mention。
        """
        if not targets:
            return message
        parts = [
            f'<at user_id="{t["open_id"]}">{t.get("name", "")}</at>'
            for t in targets if t.get("open_id")
        ]
        if not parts:
            return message
        return " ".join(parts) + " " + message

    @staticmethod
    def build_mentioned_card_text(targets: list[dict], message: str) -> str:
        """构造 lark_md 卡片正文的 @mention 前缀。

        卡片格式与 text 不同：<at id=OPEN_ID></at>（不带 user_id 属性，name 内嵌）。
        镜像 OpenClaw extensions/feishu/src/mention.ts:buildMentionedCardContent。
        """
        if not targets:
            return message
        parts = [
            f'<at id={t["open_id"]}></at>'
            for t in targets if t.get("open_id")
        ]
        if not parts:
            return message
        return " ".join(parts) + " " + message

    def _edit_text(self, message_id: str, text: str) -> bool:
        """同步原地编辑一条 text 消息（用 PatchMessage API）。

        典型场景：进度条原地刷新（"已读 3 文件 → 已读 12 文件"），不刷屏。
        镜像 OpenClaw extensions/feishu/src/send.ts:editMessageFeishu。

        飞书侧约束：被 patch 的消息 msg_type 必须与 content 格式匹配。
        本方法只用于编辑 text 类型消息，content 格式 {"text": "..."}。
        编辑卡片用 _update_card。
        """
        body = PatchMessageRequestBody.builder() \
            .content(json.dumps({"text": text})) \
            .build()
        req = PatchMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.patch(req)
        if not resp.success():
            log.warning(f"Edit text failed: {resp.code} {resp.msg}")
            return False
        return True

    async def _async_edit_text(self, message_id: str, text: str) -> bool:
        """异步原地编辑 text 消息。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._edit_text, message_id, text)

    def _add_reaction(self, message_id: str, emoji_type: str) -> Optional[str]:
        """同步给消息加 emoji 反应，返回 reaction_id 用于后续删除。

        emoji_type 是飞书 enum 字符串（SMILE / THUMBSUP / HEART / OK / DONE 等）。
        见 https://open.feishu.cn/document/server-docs/im-v1/message-reaction/emojis-introduce
        """
        try:
            req = CreateMessageReactionRequest.builder().message_id(message_id).request_body(
                CreateMessageReactionRequestBody.builder().reaction_type(
                    Emoji.builder().emoji_type(emoji_type).build()
                ).build()
            ).build()
            resp = self._client.im.v1.message_reaction.create(req)
            if not resp.success():
                log.warning(f"Add reaction failed: {resp.code} {resp.msg}")
                return None
            return resp.data.reaction_id if resp.data else None
        except Exception as e:
            log.warning(f"Add reaction exception: {e}")
            return None

    def _remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        """同步删除一个 emoji 反应。"""
        try:
            req = DeleteMessageReactionRequest.builder() \
                .message_id(message_id).reaction_id(reaction_id).build()
            resp = self._client.im.v1.message_reaction.delete(req)
            if not resp.success():
                log.warning(f"Remove reaction failed: {resp.code} {resp.msg}")
                return False
            return True
        except Exception as e:
            log.warning(f"Remove reaction exception: {e}")
            return False

    async def _async_add_reaction(self, message_id: str, emoji_type: str) -> Optional[str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._add_reaction, message_id, emoji_type,
        )

    async def react_to_user(self, msg: UnifiedMessage, emoji: str) -> bool:
        """bot 这一轮写了 `<react emoji="…"/>`（App 表情回应第二期）：给触发这一轮的飞书原消息加表情。

        只认真消息（`om_…`）—— App 注入 / inbox / 表情回应合成的那条在飞书里不存在。表情换成飞书 emoji_type
        （`core/reactions.FEISHU_TYPE`，都在官方表情列表里），没有对应的不加。bot 自己加的 reaction 回调里按
        operator_type=app 丢掉，不会自己触发自己。"""
        from ...core.reactions import FEISHU_TYPE
        mid = str(msg.metadata.get("message_id") or "")
        etype = FEISHU_TYPE.get(emoji)
        # 飞书 reaction 合成的那条 id 是 `om_…:reaction:…`（`_handle_reaction_async`），也是 om_ 开头，要排除
        if not re.fullmatch(r"om_[0-9A-Za-z_-]+", mid) or not etype:
            return False
        rid = await self._async_add_reaction(mid, etype)
        log.info("<react> %s(%s) → 飞书 %s: %s", emoji, etype, mid, "ok" if rid else "失败")
        return bool(rid)

    async def _async_remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._remove_reaction, message_id, reaction_id,
        )

    async def _async_send_card(self, chat_id: str, card: dict):
        """异步发送卡片消息。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._send_card, chat_id, card)

    async def _async_send_card_with_id(self, chat_id: str, card: dict, id_type: str = "") -> Optional[str]:
        """异步发送卡片，返回 message_id。id_type 自动推断: ou_ → open_id, oc_ → chat_id。"""
        if not id_type:
            id_type = "open_id" if chat_id.startswith("ou_") else "chat_id"
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._send_card, chat_id, card, id_type)

    async def _async_update_card(self, message_id: str, card: dict) -> bool:
        """异步更新卡片消息。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._update_card, message_id, card)

    async def _fetch_quoted_message_text(self, message_id: str) -> str:
        """拉被引用消息的文本内容. 用于把 chris 引用的上下文一并传给 Worker.

        飞书 message event 带 `parent_id` 字段标记引用源消息, 但 SDK 不自动 fetch
        被引消息内容. 没这个 helper 时 Worker 只看到当前 user message, 不知道
        chris 在引用什么 → 答非所问 ("ACP initialize failed 怎么来的?" 但 worker
        看不到引用的报错文本, 自信地胡编 — 2026-05-24 实测).

        支持类型:
          - text: 拿 content.text
          - post (富文本): flatten 所有 text element
          - interactive (bot 卡片): 拿 header.title 或 elements 的 text

        失败 (消息被撤回 / API 错 / 不支持类型) 返回空 string, 调用方 fallback 到
        只发当前 text. 永不抛异常阻塞消息处理.
        """
        if not message_id:
            return ""
        try:
            from lark_oapi.api.im.v1 import GetMessageRequest
            req = GetMessageRequest.builder().message_id(message_id).build()
            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message.get, req
            )
            if not resp.success() or not resp.data or not resp.data.items:
                return ""
            item = resp.data.items[0]
            mtype = item.msg_type or ""
            body_content = ""
            if item.body and item.body.content:
                body_content = item.body.content
            if not body_content:
                return ""
            data = json.loads(body_content)
            if mtype == "text":
                return (data.get("text") or "").strip()
            elif mtype == "post":
                # post 富文本: flatten 所有 paragraph 的 text element
                # locale 包装: {"zh_cn": {"title": ..., "content": [[{...},{...}], ...]}}
                # 或者直接 {"title":..., "content": [...]}
                body = None
                for locale in ("zh_cn", "en_us", "ja_jp"):
                    if locale in data:
                        body = data[locale]
                        break
                if body is None:
                    body = data
                title = body.get("title", "") or ""
                parts = [title] if title else []
                for paragraph in body.get("content", []) or []:
                    if not isinstance(paragraph, list):
                        continue
                    para_text = []
                    for elem in paragraph:
                        if isinstance(elem, dict) and elem.get("tag") == "text":
                            para_text.append(elem.get("text", "") or "")
                    if para_text:
                        parts.append("".join(para_text))
                return "\n".join(parts).strip()
            elif mtype == "interactive":
                # bot 发的卡片 — 提取 header.title 作为概要
                header = data.get("header") or {}
                title = (header.get("title") or {}).get("content", "") or ""
                # 也试 elements 第一段 plain_text
                elements = data.get("elements") or data.get("body", {}).get("elements", []) or []
                extra = []
                for el in elements[:3]:  # 只取前 3 段避免过长
                    if isinstance(el, dict):
                        if el.get("tag") == "div":
                            txt = (el.get("text") or {}).get("content", "")
                            if txt:
                                extra.append(txt)
                summary = title
                if extra:
                    summary = (title + "\n" + "\n".join(extra)).strip() if title else "\n".join(extra)
                return summary[:500]  # 卡片可能很长, 截断
            elif mtype in ("image", "file", "audio", "media"):
                return f"[引用了一个 {mtype} 消息]"
            else:
                return f"[引用了 {mtype} 类型消息, 无法提取文本]"
        except Exception as e:
            log.warning(f"_fetch_quoted_message_text({message_id}) failed: {e}")
            return ""

    async def _async_reply_text(self, message_id: str, text: str):
        """异步回复消息。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._reply_text, message_id, text)

    @staticmethod
    def _has_markdown(text: str) -> bool:
        """检测文本是否包含 markdown 格式（粗体/inline code/删除线/链接）。"""
        return bool(_MD_PATTERN.search(text))

    @staticmethod
    def _should_use_card(text: str) -> bool:
        """更严格的 card 需求检测：fenced 代码块或 markdown 表格必须走 card，
        否则纯文本发送会出现"一行乱码"（表格列对不齐、代码缩进丢失）。

        镜像 OpenClaw extensions/feishu/src/outbound.ts:shouldUseCard。
        """
        return bool(_CARD_REQUIRED_PATTERN.search(text))

    #: 别名：测试和脚本按类属性调用（`HostChannel._build_reply_card` / `self._build_reply_card`）
    _build_reply_card = staticmethod(build_reply_card)

    async def _send_long(self, chat_id: str, content: str):
        """发送长消息。含 markdown 时自动用富文本卡片，否则纯文本。"""
        content = content.strip()
        if not content:
            return

        # markdown 内容用卡片发送，失败则 fallback 到纯文本
        # 用 _has_markdown OR _should_use_card：前者捕粗体/inline/链接，后者捕表格/代码块
        if self._has_markdown(content) or self._should_use_card(content):
            card = self._build_reply_card(content)
            card_json = json.dumps(card)
            if len(card_json) > 28000:
                # 卡片 JSON 超 28KB，飞书 API 大概率拒绝，直接走纯文本
                log.warning(f"Card JSON too large ({len(card_json)} bytes), fallback to plain text")
            else:
                msg_id = await self._async_send_card_with_id(chat_id, card)
                if msg_id:
                    return
                log.warning("Card send failed, fallback to plain text")
            # fallback: 去掉 markdown 格式标记后按纯文本分割发送（继续走下面的纯文本逻辑）

        # 纯文本：边界感知切分（优先换行 → 空格 → 硬切，与 OpenClaw 对齐）
        chunks = chunk_text_for_outbound(content, FEISHU_TEXT_CHUNK_LIMIT)
        for i, chunk in enumerate(chunks):
            await self._async_send_text(chat_id, chunk)
            if i < len(chunks) - 1:
                await asyncio.sleep(0.3)

    async def _resolve_chat_type(self, chat_id: str) -> str:
        """查 chat_mode 区分 p2p vs group（飞书两者 chat_id 都是 oc_ 前缀）。

        缓存在 self._chat_type_cache（永久 — chat_mode 不会变）。
        失败时返回 "p2p"（保守默认，让消息能通过 group @bot 过滤）。
        """
        if not chat_id:
            return "p2p"
        if not hasattr(self, "_chat_type_cache"):
            self._chat_type_cache = {}
        if chat_id in self._chat_type_cache:
            return self._chat_type_cache[chat_id]
        try:
            from lark_oapi.api.im.v1 import GetChatRequest
            req = GetChatRequest.builder().chat_id(chat_id).build()
            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.chat.get, req
            )
            if resp.success() and resp.data and resp.data.chat_mode:
                chat_type = "group" if resp.data.chat_mode == "group" else "p2p"
            else:
                chat_type = "p2p"
        except Exception as e:
            log.debug(f"chat.get failed for {chat_id}: {e}, defaulting to p2p")
            chat_type = "p2p"
        self._chat_type_cache[chat_id] = chat_type
        return chat_type

    @staticmethod
    def _convert_image_to_jpeg(data: bytes) -> tuple[bytes, str]:
        """将图片数据转换为 JPEG 格式。

        Vertex AI 可能不支持 PNG，统一转 JPEG 最安全。
        返回 (jpeg_bytes, suffix)。如果转换失败则原样返回。
        """
        try:
            from PIL import Image
            img = Image.open(BytesIO(data))
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGB")
            out = BytesIO()
            img.save(out, format="JPEG", quality=95)
            return out.getvalue(), ".jpg"
        except Exception as e:
            log.warning(f"Image JPEG conversion failed, using original: {e}")
            return data, ".png"

    async def _download_attachment(self, message) -> Optional[tuple[str, str]]:
        """下载文件、图片、视频或音频附件。"""
        try:
            content_json = json.loads(message.content) if message.content else {}
            file_key = content_json.get("file_key", "")
            image_key = content_json.get("image_key", "")
            file_name = content_json.get("file_name", "")
            msg_type = getattr(message, "message_type", "") or ""

            if file_key:
                resource_type = "file"
                key = file_key
                if not file_name:
                    if msg_type == "media":
                        file_name = "video.mp4"
                    elif msg_type == "audio":
                        file_name = "voice.ogg"
                    else:
                        file_name = "attachment"
            elif image_key:
                resource_type = "image"
                key = image_key
                file_name = f"{image_key}.jpg"
            else:
                return None

            req = GetMessageResourceRequest.builder() \
                .message_id(message.message_id) \
                .file_key(key) \
                .type(resource_type) \
                .build()

            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message_resource.get, req
            )

            if not resp.success() or not resp.file:
                log.error(f"Download file failed: {resp.code} {resp.msg}")
                return None

            data = resp.file.read() if hasattr(resp.file, "read") else resp.file

            # 图片类型：转换为 JPEG（Vertex AI 兼容性）
            if resource_type == "image":
                data, suffix = self._convert_image_to_jpeg(data)
                file_name = Path(file_name).stem + suffix
            else:
                suffix = Path(file_name).suffix
                if not suffix:
                    if msg_type == "media":
                        suffix = ".mp4"
                    elif msg_type == "audio":
                        suffix = ".ogg"
                    else:
                        suffix = ".bin"

            prefix = "feishu_video_" if msg_type == "media" else ("feishu_audio_" if msg_type == "audio" else "feishu_")
            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=suffix, dir="/tmp", prefix=prefix
            )
            tmp.write(data)
            tmp.close()

            log.info(f"File downloaded: {file_name} -> {tmp.name}")
            return tmp.name, file_name

        except Exception as e:
            log.error(f"File download failed: {e}", exc_info=True)
            return None

    async def _download_resource_by_key(
        self, message_id: str, file_key: str,
        resource_type: str = "image", suffix: str = ".jpg",
    ) -> Optional[tuple[str, str]]:
        """通过 file_key/image_key 下载消息中的资源。"""
        try:
            req = GetMessageResourceRequest.builder() \
                .message_id(message_id) \
                .file_key(file_key) \
                .type(resource_type) \
                .build()

            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message_resource.get, req
            )

            if not resp.success() or not resp.file:
                log.error(f"Download resource failed: {resp.code} {resp.msg}")
                return None

            data = resp.file.read() if hasattr(resp.file, "read") else resp.file

            # 图片类型：转换为 JPEG（Vertex AI 兼容性）
            if resource_type == "image":
                data, suffix = self._convert_image_to_jpeg(data)

            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=suffix, dir="/tmp", prefix="feishu_"
            )
            tmp.write(data)
            tmp.close()

            fname = f"{file_key}{suffix}"
            log.info(f"Resource downloaded: {fname} -> {tmp.name}")
            return tmp.name, fname

        except Exception as e:
            log.error(f"Resource download failed: {e}", exc_info=True)
            return None

    async def send_message(self, target: str, text: str):
        """发送消息到指定 chat。"""
        await self._send_long(target, text)

    async def send_to_user(self, user_key: str, text: str):
        """发送消息给用户 (BotCore bg callback 用)。

        后台任务通知（task-notification）触发的回复走这里而不是主回复路径，
        所以语音处理要在这里再做一遍，规则与主路径一致：voice mode 整段念，
        否则只念 <voice-summary>。早先这里只发文字 —— 后台回复永远没有声音，
        标签还原样露在卡片里。
        """
        chat_id = self._user_chats.get(user_key)
        if not chat_id:
            log.warning(f"send_to_user: no known chat for {user_key}")
            return
        raw_text = text
        text, voice_file = self._extract_voice_file(text)
        text, voice_text = self._extract_voice_summary(text)
        if text:
            await self._send_long(chat_id, text)
            await self._send_ask_options_card(chat_id, user_key)
        if voice_file:
            asyncio.create_task(self._send_voice_file(chat_id, voice_file))
        # 念交给 BotCore（2026-12-09 第 3 步），规则跟主路径一样。
        msg = UnifiedMessage(channel_type="feishu", user_id=user_key, content="",
                             reply=lambda t: self._send_long(chat_id, t),
                             metadata={"chat_id": chat_id})
        asyncio.create_task(self._core.speak_reply(
            msg, raw_text,
            speech=SPEECH_VOICE if user_key in self._text_voice_mode_users else SPEECH_SUMMARY))

    def _fetch_bot_info(self):
        """获取 bot 自身的 open_id。失败时设置占位符防止回复自身消息的无限循环。"""
        try:
            req = lark.BaseRequest.builder() \
                .http_method(lark.HttpMethod.GET) \
                .uri("/open-apis/bot/v3/info") \
                .token_types({lark.AccessTokenType.TENANT}) \
                .build()
            resp = self._client.request(req)
            if resp.success():
                data = json.loads(resp.raw.content)
                bot_info = data.get("bot", {})
                self._bot_open_id = bot_info.get("open_id", "")
                if not self._bot_open_id:
                    self._bot_open_id = "_UNKNOWN_BOT_"
                    log.error("Bot info returned empty open_id, using placeholder")
                else:
                    log.info(f"Bot info: open_id={self._bot_open_id}, "
                             f"name={bot_info.get('app_name', '')}")
            else:
                self._bot_open_id = "_UNKNOWN_BOT_"
                log.error(f"Failed to get bot info: {resp.code} {resp.msg}, using placeholder")
        except Exception as e:
            self._bot_open_id = "_UNKNOWN_BOT_"
            log.error(f"Failed to fetch bot info: {e}, using placeholder", exc_info=True)
