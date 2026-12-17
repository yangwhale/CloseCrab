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

"""App 发来的消息在 BotCore 里排队时的状态，以及「取消一条排队中的消息」（Chris 12-17 01:00）。

bot 跑一轮要几分钟，这期间主人连发的几条在每用户锁上排队。App 可以按**行 id**（全局唯一，不按文字猜）
取消其中某几条：还在排队 ⇒ 摘掉、不交给 bot；已经在跑 ⇒ 告诉 App「去长按处理中卡片停」；处理完了 ⇒ done。

状态机（一个 id）：
    queued ──start()──▶ running ──finish()──▶ done
       └────cancel()──▶ cancelled（start() 见到就返回 False，这条不交给 bot）

`cancel` 和 `start` 在同一把 `threading.Lock` 里判和改：取消（livekit 线程的 RPC）和拿到锁开跑（BotCore 的 loop）
谁先谁后都只有一个结果，不会出现「标了取消却交给了 bot」或「已经在跑却标成取消」。
"""

from __future__ import annotations

import threading
import time
from typing import Optional

QUEUED, RUNNING, DONE, CANCELLED = "queued", "running", "done", "cancelled"
#: 取消后、原来那条已经在拿锁时被丢掉了（`start()` 返回过 False）。对外仍算 cancelled；
#: 「重发」据此分清：原来那条还在排队 ⇒ 原地复活即可；已经丢掉 ⇒ 要重新交一遍（12-17 jarvis-lab 实测：不分就会处理两遍）
DROPPED = "dropped"
#: 只记最近这么多条（够覆盖排队的那几条；老的 done 先丢）。
_KEEP = 500

_lock = threading.Lock()
_states: dict[str, tuple[str, float]] = {}


def _trim_locked() -> None:
    if len(_states) <= _KEEP:
        return
    for k, _ in sorted(_states.items(), key=lambda kv: kv[1][1])[: len(_states) - _KEEP]:
        del _states[k]


def enqueue(line_id: str) -> None:
    """消息收下、交给 BotCore 之前调。同一个 id 再来（App 重发）不改已有状态。"""
    if not line_id:
        return
    with _lock:
        _states.setdefault(line_id, (QUEUED, time.time()))
        _trim_locked()


def start(line_id: str) -> bool:
    """BotCore 拿到每用户锁、交给 worker 之前调。返回 False ＝ 这条已被取消，不要交给 bot。
    没登记过的 id（老路径、别的通道）一律放行。"""
    if not line_id:
        return True
    with _lock:
        st = _states.get(line_id)
        if st and st[0] in (CANCELLED, DROPPED):
            _states[line_id] = (DROPPED, time.time())
            return False
        _states[line_id] = (RUNNING, time.time())
        return True


def finish(line_id: str) -> None:
    if not line_id:
        return
    with _lock:
        st = _states.get(line_id)
        if st and st[0] == RUNNING:
            _states[line_id] = (DONE, time.time())


def cancel(line_id: str) -> str:
    """取消一条。返回 `cancelled`（成功摘掉）/ `running` / `done` / `unknown`（没登记过：太老或不是 App 发的）。
    已经是 cancelled 的再取消一次照样回 `cancelled`（幂等，两台设备同时点也只有一个结果）。"""
    with _lock:
        st = _states.get(line_id)
        if st is None:
            return "unknown"
        if st[0] in (QUEUED, CANCELLED):
            _states[line_id] = (CANCELLED, time.time())
            return CANCELLED
        if st[0] == DROPPED:
            return CANCELLED
        return st[0]


def requeue(line_id: str) -> str:
    """已取消的那条重新排队（App「重发」，Chris 12-17 14:55）。返回：
    - `revived`：原来那条还在排队等锁（还没被丢）⇒ 改回 queued，它会在**原来的位置**照常跑，调用方**不要**再交一遍；
    - `requeued`：原来那条已经被丢掉 ⇒ 改回 queued，调用方重新交给 BotCore（排到队尾）；
    - `running` / `done` / `queued`（本来就在排）/ `unknown`。
    跟 `cancel` / `start` 同一把锁：取消、重发、拿锁开跑谁先谁后都只有一个结果，不会处理两遍。"""
    with _lock:
        st = _states.get(line_id)
        if st is None:
            return "unknown"
        if st[0] == CANCELLED:
            _states[line_id] = (QUEUED, time.time())
            return "revived"
        if st[0] == DROPPED:
            _states[line_id] = (QUEUED, time.time())
            return "requeued"
        return st[0]


def mark_dropped(line_id: str) -> None:
    """重发没交出去（BotCore 没就绪）：记成「已取消且已丢掉」，下次重发会重新交。"""
    with _lock:
        _states[line_id] = (DROPPED, time.time())


def state(line_id: str) -> Optional[str]:
    """对外的状态：dropped 也报 cancelled。"""
    with _lock:
        st = _states.get(line_id)
        if not st:
            return None
        return CANCELLED if st[0] == DROPPED else st[0]


def reset() -> None:
    """测试用。"""
    with _lock:
        _states.clear()
