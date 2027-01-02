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

"""主通道 host：给 BotCore 和 App 用的回调（会话主人、显示用户消息、念了哪段、App 那一轮）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import logging
from typing import Optional

from ...core.types import UnifiedMessage

log = logging.getLogger("closecrab.channels.host")


class AppHooksMixin:

    # ── 会话挂多个通道：App（LiveKit 通道）进来的消息在飞书这边怎么显示、怎么跑 ──
    #
    # 2026-12-09 App 解耦（设计文档第 2 步）。原来是 voice/livekit_out.py 经 main.py 那座桥直接拿到
    # 飞书频道对象，自己回显、自己注入。现在 LiveKit 通道只交给 BotCore，BotCore 再调下面
    # 这几个能力。**用户看到的一切跟原来逐字一样**：回显那行、进度卡、回复卡、念。

    def _owner_chat(self, user_key: str) -> str:
        """主人跟 bot 的私聊 chat_id；还没私聊过返回 ""。每次现取。"""
        return (self._user_chats or {}).get(user_key, "") if user_key else ""

    def session_owner(self) -> str:
        """主人：allowed_open_ids 第一个，没有就退回最近活跃的那位（跟语音大脑桥同一个认法）。"""
        open_id = next(iter(self._allowed_open_ids or ()), "")
        if not open_id and self._user_chats:
            open_id = list(self._user_chats.keys())[-1]
        return open_id

    async def show_user_message(self, user_key: str, msg: UnifiedMessage) -> None:
        """在主人私聊里回显一行「你在 App 里说了什么」。

        Chris 2026-10-06：点 app / 通知上的快捷回复，bot 收到也处理了，但飞书里只看得见 bot 的回复，
        看不见自己回了啥 —— 合成消息不会出现在聊天记录里（它不是真的从飞书发出来的）。
        语音那条跟飞书语音消息那行「🎤 语音识别: …」同一个用意：看得见识别得对不对。
        回显只走文字（send_message → _send_long），不进语音。失败由 BotCore 记一笔、不挡处理。
        """
        chat_id = self._owner_chat(user_key)
        if not chat_id:
            return
        text = msg.metadata.get("display_text", "")
        if msg.metadata.get("source") == "inbox":
            # BotCore.broadcast_external 扇过来的（别的通道收到的 inbox）—— 跟这边 inbox 那行一个写法
            line = f"📨 {msg.metadata.get('sender') or 'inbox'}: {text}"
        elif msg.metadata.get("voice"):
            line = f"📱🎤 CloseCrab 语音：{text}"
        else:
            line = f"📱 CloseCrab：{text}"
        # App「引用」（2026-12-15）：飞书挂不了原生引用（这条不是飞书消息），下一行用文字写引了谁的什么
        if msg.metadata.get("quote"):
            from ...app.quote import echo_line
            echo = echo_line(msg.metadata["quote"])
            if echo:
                line = f"{line}\n{echo}"
        await self.send_message(chat_id, line)

    async def show_notice(self, user_key: str, text: str) -> None:
        chat_id = self._owner_chat(user_key)
        if chat_id:
            await self.send_message(chat_id, text)

    async def on_bot_speech(self, user_key: str, text: str, *, fid: str = "",
                            heard_live: bool = False, msg: Optional[UnifiedMessage] = None) -> None:
        """BotCore 念了一段（2026-12-09 第 3 步：说话挪到 BotCore，飞书只管显示）。

        原来 `_send_voice_summary` 里「念」之后的那半段，一个字没改：
          - 正式回复（fid 非空）：**有人真在听**才发暂停/继续/重播控制卡片（控制的是服务器侧
            那个统一播放器）；
          - 中间播报（fid 空）：什么都不做。
        （2027-01-02 前两种都还往浏览器 /voice 的 broadcast page 推一份，随浏览器语音通话归档。）
        发到哪个聊天：这一轮消息自己的 chat（群里派活就回群里），没有就主人的私聊。
        """
        if not fid:
            return
        chat_id = ""
        if msg is not None and msg.channel_type == "feishu":
            chat_id = msg.metadata.get("chat_id", "") or ""
        chat_id = chat_id or self._owner_chat(user_key)
        if not chat_id:
            return
        # 反查 open_id (供控制卡片签名)
        open_id = next(
            (oid for oid, cid in self._user_chats.items() if cid == chat_id), None
        )
        if heard_live and fid not in self._voice_cards:
            try:
                card = self._build_voice_control_card(open_id, chat_id, fid=fid)
                card_id = await self._async_send_card_with_id(chat_id, card)
                if card_id:
                    self._voice_cards[fid] = card_id
                    asyncio.create_task(
                        self._register_voice_card(fid, card_id, open_id, chat_id)
                    )
            except Exception:
                log.exception("发送语音控制卡片失败")

    async def host_turn(self, msg: UnifiedMessage) -> bool:
        """把 App 进来的这条当成主人在私聊里发的一条，走飞书自己的整条处理路径。

        内容（`msg.content`）是 LiveKit 通道拼好的、带 `[channel: …]` 头的那几行，原样注入 ——
        跟原来 `voice/livekit_out.py` 调 `inject_synthetic_text` 一字不差。主人还没跟 bot 私聊过
        （没有 chat_id）就接不了，返回 False，由 BotCore 自己跑、回复回到 App。
        """
        chat_id = self._owner_chat(msg.user_id)
        if not chat_id:
            return False
        await self.inject_synthetic_text(
            msg.user_id, chat_id, msg.content,
            source=msg.metadata.get("source", "closecrab-app"),
            voice=bool(msg.metadata.get("voice")),
            app_line=str(msg.metadata.get("app_line") or ""),
        )
        return True
