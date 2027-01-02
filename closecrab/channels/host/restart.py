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

"""主通道 host：自重启收尾。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import json
import logging

from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

from .rules import (
    _SELF_RESTART_COOLDOWN,
)

log = logging.getLogger("closecrab.channels.host")


class RestartMixin:

    async def _check_self_restart(self, user_key: str, chat_id: str):
        """turn 结束 + 回复已发出后调用：检测模型写下的 .self_restart marker。

        逻辑本体在 `core/self_restart.consume_marker`（三个主通道共用）：读完即删、
        冷却锁（boot 后 _SELF_RESTART_COOLDOWN 秒内拒绝并说出来）、note 写进
        .restart_greet 供重启后续接、等语音播完、再走和 /restart 一样的干净通道
        （_restart_requested=True + loop.stop() → exit 42）。绝不 kill 自己。
        这里只交代两件飞书自己的事：提示发到哪个 chat、怎么停。
        """
        from ...bot import self_restart as _sr

        async def _notify(text: str) -> None:
            await self._say_restart_status(text, chat_id)

        def _request() -> None:
            self._restart_requested = True
            if self._loop:
                self._loop.stop()

        await _sr.consume_marker(
            self._state_path, self._boot_time,
            user_key=user_key, chat_id=chat_id,
            notify=_notify,
            request_restart=_request,
            cooldown=_SELF_RESTART_COOLDOWN,
        )

    async def _say_restart_status(self, text: str, chat_id: str) -> None:
        """重启状态写一行：飞书 ＋ 会话挂着的其他通道（App 聊天里的提示行）。不念、不跑 LLM。

        Chris 12-22 17:14：重启时只有飞书看得到状态，App 上什么都没有。"""
        try:
            await self._fanout("notice", text, origin="notice")
        except Exception as e:  # noqa: BLE001
            log.warning("重启状态同步到其他通道失败: %s", e)
        if chat_id:
            await self._async_send_text(chat_id, text)

    async def _post_restart_notice(self) -> None:
        """boot 后补一行「重启完成」。有意重启才有（`core/self_restart.write_notice`）；App 那路连上房间再发，最多等 20 秒
        （没连上也发：影子里记着，App 重连后补拉得到）。"""
        from ...bot import self_restart as _sr
        info = _sr.take_notice(self._state_path)
        if info is None:
            return
        loop = asyncio.get_running_loop()
        text = _sr.done_text(info, await loop.run_in_executor(None, _sr.code_version))
        from ...livekit import room as lk_room
        deadline = loop.time() + 20.0
        while not lk_room.is_connected() and loop.time() < deadline:
            await asyncio.sleep(0.2)
        _sr.speak(_sr.SPEAK_AFTER)
        chat_id = str(info.get("chat_id") or "") or self._self_restart_target()[1]
        try:
            await self._say_restart_status(text, chat_id)
        except Exception as e:  # noqa: BLE001
            log.warning("「重启完成」发不出去: %s", e)

    def _self_restart_target(self, user_key: str = "", chat_id: str = "") -> tuple[str, str]:
        """后台汇报轮 / 空闲兜底这类拿不到本轮 chat 的地方，补一个续接目标。

        顺序：给了 chat_id 就用；给了 user_key 用他跟 bot 的私聊；都没有就用会话主人
        （allowed_open_ids 第一个，否则最近活跃那位，`session_owner`）的私聊；再不行
        用最近活跃的那个私聊。一个都没有 ⇒ ("", "")：照样重启，只是提示和续接发不出去
        （`_post_restart_greet` boot 时会再按同样顺序补一次）。
        """
        uk = user_key or ""
        cid = chat_id or ""
        if not cid and uk:
            cid = self._owner_chat(uk)
        if not cid:
            owner = self.session_owner()
            if owner and self._owner_chat(owner):
                uk, cid = owner, self._owner_chat(owner)
        if not cid and self._user_chats:
            uk, cid = next(reversed(self._user_chats.items()))
        if cid and not uk:
            uk = next((oid for oid, c in (self._user_chats or {}).items() if c == cid), "")
        return uk, cid

    async def check_self_restart(self, user_key: str = "", chat_id: str = "") -> None:
        """BotCore 在后台汇报轮 / App 轮收尾、以及空闲兜底时调（见 `BotCore.after_turn`）。"""
        if getattr(self, "_restart_requested", False):
            return
        from ...bot import self_restart as _sr
        if not _sr.pending(getattr(self, "_state_path", None)):
            return
        uk, cid = self._self_restart_target(user_key, chat_id)
        await self._check_self_restart(uk, cid)

    async def _post_restart_greet(self):
        """boot 时消费 .restart_greet marker：跑一个真 LLM turn 报到。

        只有用户显式 /restart 才会留下 marker，崩溃重启走 .dirty_restart
        另一条路径（下条消息加前缀）。读到就删，一次性消费。

        关键：不是发硬编码字符串 + 只 spawn 子进程（那样 LLM 没真正
        prefill，用户第一句仍要现付 prefill）。这里构造一条合成消息走
        完整 `_handle_message_async`，让模型实际处理一遍 —— prefill 完成
        且被服务端 cache，报到语是模型真说的，用户下一句直接命中暖 cache。
        套路同 emoji reaction 合成事件。
        """
        if not self._state_path:
            return
        marker = self._state_path / ".restart_greet"
        if not marker.exists():
            return
        try:
            info = json.loads(marker.read_text())
        except Exception as e:
            log.warning(f"Failed to read .restart_greet marker: {e}")
            try:
                marker.unlink()
            except Exception:
                log.debug("删坏掉的 .restart_greet 失败", exc_info=True)
            return
        # 先删 marker，避免 turn 中途崩溃导致下次 boot 重复报到
        try:
            marker.unlink()
        except Exception:
            log.warning("删 .restart_greet 失败，下次启动可能重复报到", exc_info=True)

        user_key = info.get("user_key") or ""
        chat_id = info.get("chat_id") or ""
        if not user_key or not chat_id:
            # 后台汇报轮 / 空闲兜底触发的自重启，写 marker 时可能拿不到 chat：
            # boot 时按同样的回退顺序再补一次，补不到才放弃（续接留言只记日志）。
            user_key, chat_id = self._self_restart_target(user_key, chat_id)
        if not user_key or not chat_id:
            log.warning(f"Post-restart greet: 找不到续接目标，留言丢弃: {str(info.get('note') or '')[:80]!r}")
            return

        note = (info.get("note") or "").strip()
        if note:
            # 自重启续接：不只是打招呼，要把重启前留给自己的任务接着做完
            synthetic_text = (
                "[系统事件] 你刚刚【自己触发了重启】并已恢复，session 健在。"
                "下面是你重启前留给自己的续接留言。重启只是整个流程里的一步，"
                "别停在“重启成功”就收尾——请据此把任务接着往下做完：\n\n"
                f"{note}\n\n"
                "（这不是用户提问。「重启好了」已经念过、聊天里也显示了，别再说一遍你回来了。先用一句话说在继续什么，"
                "然后立刻继续执行，不要复述这条系统事件。）"
            )
        else:
            synthetic_text = (
                "[系统事件] 你刚刚被用户通过 /restart 重启完毕，session 已恢复。"
                "请主动跟用户打个招呼报到：一句话、自然口语、可带点性格，"
                "让他知道你回来了、随时待命。这不是用户提问，不要追问任何东西，"
                "也不要复述这条系统事件。"
            )
        synthetic_id = (
            f"restart-greet:{int(asyncio.get_running_loop().time()*1000)}"
        )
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
                    "sender_id": {"open_id": user_key},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "create_time": "0",
                    "chat_id": chat_id,
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": synthetic_text}),
                    "mentions": [],
                },
            },
        }
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
        except Exception as e:
            log.warning(f"Post-restart greet synthetic event failed: {e}")
            return
        log.info(f"Post-restart greet: running warm-up turn for {user_key}")
        try:
            await self._handle_message_async(synthetic_event)
        except Exception as e:
            log.warning(f"Post-restart greet turn failed: {e}")

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested
