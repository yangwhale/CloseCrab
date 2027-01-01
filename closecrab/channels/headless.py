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

"""「只开 LiveKit」的主通道（`active_channel: livekit`）。

主通道的职责是持有事件循环、阻塞 `run(core)`；真正跟人说话的是挂在 livekit_out 上的
`LiveKitChannel`（App 那一路，main.py 无条件挂）。以前只开 LiveKit 的 bot 借 `web`
当主通道（jarvis-lab 那种），代价是多开一个**不鉴权**的 HTTP 端口 —— 在
无浏览器的 VM 上无所谓，放到笔记本上就是任何网页都能往 127.0.0.1 上 POST 指令给 agent。
这个通道什么都不监听，不要任何平台凭据，本地一键版（`scripts/local-stack.sh`）用它。

`/restart` 走模型写的 `.self_restart` marker（`check_self_restart`），停法同 web：
置位 `_restart_requested` 再停 loop，main.py 见位就 exit 42。
"""

import asyncio
import logging

from .base import Channel

log = logging.getLogger("closecrab.channels.headless")


class HeadlessChannel(Channel):
    def __init__(self, core, bot_name: str = "default"):
        self._core = core
        self._bot_name = bot_name
        self._restart_requested = False
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested

    async def start(self):
        return None

    async def stop(self):
        return None

    async def send_message(self, target: str, text: str):
        # 没有自己的界面；要给人看的话都由 LiveKitChannel（App）那一路发。
        log.info("headless: 无界面，丢弃发往 %s 的一条消息（%d 字）", target, len(text or ""))

    async def send_to_user(self, user_key: str, text: str):
        await self.send_message(user_key, text)

    async def check_self_restart(self, user_key: str = "", chat_id: str = "") -> None:
        if self._restart_requested:
            return
        from ..core import self_restart as _sr
        state_dir = getattr(self._core, "_state_dir", None)
        if not _sr.pending(state_dir):
            return

        async def _request() -> None:
            self._restart_requested = True
            if self._loop:
                self._loop.call_soon_threadsafe(self._loop.stop)

        await _sr.consume_marker(
            state_dir, _sr.PROCESS_START, user_key=user_key or "", chat_id=chat_id or "",
            notify=None, request_restart=_request,
        )

    def run(self, core=None):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._core.on_channel_ready(self))
            log.info("Headless channel ready: bot=%s（只走 LiveKit / App）", self._bot_name)
            loop.run_forever()
        except KeyboardInterrupt:
            log.info("Headless channel interrupted")
        finally:
            try:
                loop.run_until_complete(self._core.shutdown())
            finally:
                loop.close()
