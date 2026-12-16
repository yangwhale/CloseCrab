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

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.types import UnifiedMessage


class Channel(ABC):
    """一个通道（飞书 / Discord / 钉钉 / 网页 / LiveKit-App）。

    下面四个抽象方法每个通道都要实现。再往下几个是**可选能力**，默认什么都不做 ——
    它们是「一个会话（人 × bot）挂多个通道」用的：别的通道（目前只有 App）进来的
    用户消息，BotCore 会同步给这个会话挂着的其他通道显示，见 `BotCore.submit_from_channel`。
    """

    @abstractmethod
    async def start(self):
        ...

    @abstractmethod
    async def stop(self):
        ...

    @abstractmethod
    async def send_message(self, target: str, text: str):
        ...

    @abstractmethod
    async def send_to_user(self, user_key: str, text: str):
        ...

    # ── 可选能力：一个会话挂多个通道（2026-12-09 App 解耦） ────────────────

    def session_owner(self) -> str:
        """这个通道认的「主人」的会话 key（BotCore 的 user_key）。

        App 进来的消息要落到同一个会话（同一个 worker），就靠它：BotCore 问一圈挂着的
        通道，第一个答得上来的说了算。答不上来返回 ""。
        """
        return ""

    async def show_user_message(self, user_key: str, msg: "UnifiedMessage") -> None:
        """显示一条**从别的通道进来的**用户消息（这个通道自己决定怎么画）。

        `msg.metadata["display_text"]` 是用户原话（不带 `[channel: …]` 那几行头），
        `msg.metadata["source"]` 是来源（如 `closecrab-app`），`msg.metadata["voice"]`
        表示是不是用嘴说的。默认不显示。
        """
        return None

    async def show_notice(self, user_key: str, text: str) -> None:
        """显示一行别的通道发生的提示（例如「App 的语音没识别出来」）。默认不显示。"""
        return None

    async def show_bot_reply(self, user_key: str, text: str) -> None:
        """显示 bot 在**别的通道**里给的一条回复（那一轮没念出来时才调；念了的由播放器推）。默认不显示。"""
        return None

    async def show_external(self, user_key: str, kind: str, text: str, *,
                            sender: str = "", origin: str = "", human: bool = False) -> None:
        """显示一件**在别的通道里发生的事**（2026-12-10，`BotCore.broadcast_external` 调）。

        Chris 的口径：inbox 消息本身触发一个新 turn，往哪个通道显示只是显示流的岔路，
        谁开着就给谁推。`kind`：

            incoming  收到的一条指令 / 消息（`sender` 是谁发的，例如别的 bot 名；`human` 真人）
            reply     bot 对它的回复
            notice    进度 / 回执这类提示

        `origin` 是这件事从哪条路来的（``inbox`` / ``voice`` / ``feishu`` …）。
        默认实现转给上面三个老方法（incoming 拼一条 `UnifiedMessage`，`metadata["source"] = origin`），
        想画得不一样的通道（LiveKit）自己覆盖。
        """
        if kind == "incoming":
            from ..core.types import UnifiedMessage

            async def _noop(_t: str) -> None:
                return None
            msg = UnifiedMessage(
                channel_type=origin or "inbox", user_id=user_key, content=text, reply=_noop,
                metadata={"display_text": text, "source": origin, "sender": sender,
                          "human": human, "voice": False})
            await self.show_user_message(user_key, msg)
        elif kind == "reply":
            await self.show_bot_reply(user_key, text)
        elif kind == "notice":
            await self.show_notice(user_key, text)

    async def react_to_user(self, msg: "UnifiedMessage", emoji: str) -> bool:
        """bot 这一轮写了 `<react emoji="…"/>`（App 表情回应第二期，`core/reactions.py`）：把表情挂到
        触发这一轮的那条用户消息上（飞书原消息 / Discord 原消息 / App 那一行）。BotCore 对每个通道都调一次，
        各自看 `msg.metadata` 认不认得这条。返回挂上了没有；默认什么都不做（钉钉没有表情回应接口）。"""
        return False

    async def host_turn(self, msg: "UnifiedMessage") -> bool:
        """由这个通道来跑一轮别的通道进来的消息（进度、回复、语音都按它自己的流程）。

        返回 True 表示接下了；默认 False —— 那 BotCore 自己跑，回复交回来源通道。
        """
        return False

    async def on_bot_speech(self, user_key: str, text: str, *, fid: str = "",
                            heard_live: bool = False, msg: "UnifiedMessage | None" = None) -> None:
        """BotCore 刚念了一段（说话归 BotCore，见 `BotCore.speak_text` / `_speak_hint`）。

        通道自己决定要不要显示点什么（飞书：播放控制卡片）。`fid` 非空是正式回复
        （可重播、上进度条），空是中间播报；`heard_live` 是有没有真人正在流式听；
        `msg` 是这一轮的消息（没有就是 None，例如提示音）。默认什么都不做。
        """
        return None

    async def check_self_restart(self, user_key: str = "", chat_id: str = "") -> None:
        """主通道：有模型写下的 `.self_restart` marker 就消费它并走 exit 42 重启。

        BotCore 在**每一种**轮次收尾（后台汇报轮、App 轮）和空闲兜底时调
        （`BotCore.after_turn` / `_self_restart_idle_loop`）。`user_key` / `chat_id`
        可能是空的（后台汇报轮拿不到 chat），通道自己找个合理的地方发提示。
        逻辑本体在 `core/self_restart.consume_marker`。默认（副通道、网页）什么都不做。
        """
        return None
