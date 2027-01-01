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

"""主通道 host：多阶段任务的数据类和常量、日志缓冲。

拆法见 docs/architecture.md 3.3.1。
"""

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

log = logging.getLogger("closecrab.channels.host")


class _LogBuffer:
    """日志攒批器（复用 Discord 版逻辑，适配飞书发送）。"""

    def __init__(self, send_fn, interval: float = 30.0):
        self._send_fn = send_fn  # async fn(text) -> None
        self._interval = interval
        self._buffer: list[str] = []
        self._task: asyncio.Task | None = None

    async def add(self, line: str):
        self._buffer.append(line)
        if not self._task:
            self._task = asyncio.create_task(self._flush_after_delay())

    async def flush(self):
        if self._task:
            self._task.cancel()
            self._task = None
        await self._do_flush()

    async def send_now(self, text: str):
        await self.flush()
        try:
            await self._send_fn(text[:2000])
        except Exception as e:
            log.debug(f"Log send failed: {e}")

    async def _flush_after_delay(self):
        try:
            await asyncio.sleep(self._interval)
        except asyncio.CancelledError:
            return      # 是 flush() 提前刷新时取消的定时器：本任务就此结束，没人 await 它
        await self._do_flush()
        self._task = None

    async def _do_flush(self):
        if not self._buffer:
            return
        lines = self._buffer[-15:]
        self._buffer.clear()
        text = "\n\n".join(lines)
        if len(text) > 1900:
            text = text[:1900] + "\n…"
        try:
            await self._send_fn(text)
        except Exception as e:
            log.debug(f"Log flush failed: {e}")


# =====================================================================
# 多阶段任务协议 (V1) — 详见 docs/inbox-task-protocol.md
# =====================================================================
_TASK_GC_DELAY_SEC = 1800  # done 后保留 30 min 供 UI 引用, 然后清
# 永远等不到 done 的 task 的硬上限。超过就停止跟踪 —— 这不是判它失败，是承认
# 已经跟丢了。没有这条，一个漏发 done 的 task 会在 registry 里活到进程重启，
# 每次「有别的流量 → 又静默十分钟」就重报一次警，永不停止。
_TASK_MAX_AGE_SEC = 6 * 3600
# V22: 全局 watchdog — 把 fleet 当一个 bot. 只要任何 bot 还在发 inbox 消息
# (progress/done/任何 from_bot), 全局 activity 就被刷新. 全 fleet 静默 N 分钟
# 且 _task_registry 还有 active task → 报警让 jarvis 自查 (找静默 task).
# 临时测试值: 30s + 10s tick. 测试完改回 production 值 (600s + 60s tick).
_GLOBAL_INBOX_SILENCE_TIMEOUT_SEC = int(os.environ.get("CC_WATCHDOG_SILENCE_SEC", "600"))  # 10 min, prod
_GLOBAL_WATCHDOG_TICK_SEC = int(os.environ.get("CC_WATCHDOG_TICK_SEC", "60"))      # 60s tick, prod


@dataclass
class _TaskState:
    """单个多阶段任务的内存状态。jarvis 重启即丢 (V1 接受)。"""
    task_id: str
    task_name: str
    worker_bot: str           # 发起方 bot name (即 inbox 的 from_bot)
    kickoff_at: datetime
    last_update_at: datetime
    chat_id: str
    main_card_id: str = ""    # kickoff 主消息 id (V1 用 _send_long, id 暂存空)
    # progress_buffer: [{seq:int, label:str, content:str, ts:datetime}, ...]
    progress_buffer: list = field(default_factory=list)
    status: str = "active"    # "active" | "done" | "timeout"
    # 上次为这条 task 报过警的时刻。报过就不再重复报，除非之后又收到新进展。
    alerted_at: Optional[datetime] = None
