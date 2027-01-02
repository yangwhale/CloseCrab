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

"""「用户最后活跃时刻」：App 闲置休眠的全局联动（2026-12-19，Chris 14:41）。

Chris 常在 Mac 上操作、在手机上听。手机 App 后台闲置 30 分钟会主动休眠（App 仓库 `CCIdleSleep`），
只看手机自己的话，他在 Mac 上忙着、手机照样睡了。所以任何一台 App 上的操作都要让手机的计时从零开始：

    App 有用户操作 → RPC `cc.attention`（App 端节流，最多 60 秒一次）
    这边收到 `cc.attention` / `lk.chat` / `cc.voice` / `cc.post` / `cc.react` / `cc.turn.stop` / `cc.playback.*`
        （后面几样本身就是用户动作，直接记，不用 App 另发）
      → 记「用户最后活跃时刻」（**服务端钟**，毫秒）
      → 写成 bot 那张嘴（`<bot>-speaker`）的参与者属性 `cc.attention` = `{"t":<ms>}`（限频 20 秒）
    手机在这个房间里看到属性 → 闲置计时起点 ＝ max(本机最后互动, t)

## 为什么用参与者属性

有持久性：手机重连 / 中途进房立刻拿到现值（跟 `cc.bot.state` / `cc.status` 同一个参与者、同一套机制），
不用另起数据包和补发逻辑。限频 20 秒：手机计时精度是分钟级，属性每变一次全房间都要收一条信令。

## 跨房间、跨机器：不做服务端共享

手机的闲置计时是**全局一份**，它同时连着勾选的全部房间 —— 任何一个房间广播的 t 都会复位它（手机取最大值）。
所以每个 bot 只管自己房间里收到的操作就够了，不需要 cc-tw / gLinux 上的 bot 之间经 Firestore 互通
（那样多一路写入和延迟，还要处理两台机器的钟差）。代价：Mac 上操作的那个房间手机没勾（没连）时收不到。

## 边界

手机一旦已经休眠（房间断开），这边广播什么它都收不到 —— 没有推送，只能等用户把手机 App 拿回前台。
不认识 `cc.attention` 的老 App 不发 RPC、也不读这个属性，互不影响。
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import threading
import time
from typing import Callable, Optional

log = logging.getLogger("closecrab.voice.app_attention")

RPC = "cc.attention"
ATTR = "cc.attention"

#: 属性两次写入至少隔多久（秒）。期间来的操作只抬高 `last_ms`，窗口到点补写最后那份。
PUBLISH_MIN_INTERVAL = 20.0


class Attention:
    """最后活跃时刻 ＋ 属性写入的限频记账。线程安全（流处理器在 livekit 线程，别的入口可能在别处）。

    时钟可注入，测试不用真等。
    """

    def __init__(self, wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self._wall = wall
        self._mono = mono
        self._lock = threading.Lock()
        self.last_ms = 0
        self.last_src = ""
        self._pub_ms = 0                     # 上一次写出去的值
        self._pub_at: Optional[float] = None  # 上一次写出去的时刻（monotonic）
        self._pending = False                # 已经排了一次写入（含窗口里等着的那次）

    def note(self, src: str, now_ms: Optional[int] = None) -> bool:
        """记一次用户操作。时刻只往前走（同一毫秒 / 更早的不算新）。返回是否更新了。"""
        ms = int(now_ms if now_ms is not None else self._wall() * 1000)
        with self._lock:
            if ms <= self.last_ms:
                return False
            self.last_ms = ms
            self.last_src = src
            return True

    def plan(self) -> Optional[float]:
        """要不要排一次写入：返回要等的秒数（0 ＝ 立刻）；不用排（没新值 / 已经排着）返回 None。"""
        with self._lock:
            if self.last_ms <= self._pub_ms or self._pending:
                return None
            self._pending = True
            if self._pub_at is None:
                return 0.0
            return max(0.0, PUBLISH_MIN_INTERVAL - (self._mono() - self._pub_at))

    def take(self) -> Optional[tuple[str, int, int]]:
        """到点写的那一刻取值：`(属性值, 这次的 ms, 上一次写出的 ms)`；没有新值返回 None。"""
        with self._lock:
            self._pending = False
            if self.last_ms <= self._pub_ms:
                return None
            prev = self._pub_ms
            self._pub_ms = self.last_ms
            self._pub_at = self._mono()
            return self.attr_value_locked(), self.last_ms, prev

    def failed(self, ms: int, prev: int) -> None:
        """写失败：退回去，下一次操作会重新排。"""
        with self._lock:
            if self._pub_ms == ms:
                self._pub_ms = prev

    def reset_published(self) -> None:
        """重连了（参与者是新的，旧属性没了）：当作从没写过，有值就立刻再写一次。"""
        with self._lock:
            self._pub_ms = 0
            self._pub_at = None
            self._pending = False

    def attr_value_locked(self) -> str:
        return _json.dumps({"t": self.last_ms}, separators=(",", ":"))

    def attr_value(self) -> str:
        with self._lock:
            return self.attr_value_locked()


STATE = Attention()


def note(src: str, who: Optional[str] = None) -> None:
    """【任意线程】记一次用户操作并（限频地）广播。`who` 给了就只认 App 用户（机器参与者不算）。"""
    from ..livekit import identity as lk_identity
    if who is not None and not lk_identity.is_app_identity(who):
        return
    if STATE.note(src):
        _schedule()


def _schedule() -> None:
    from ..livekit import room as lk_room
    wait = STATE.plan()
    if wait is None:
        return

    async def _job(room) -> None:  # noqa: ANN001
        if wait > 0:
            # 窗口里的那次另起一个 task 去等，别占着 `run_in_room` 的这一跳（它只该做一下就走）。
            asyncio.get_running_loop().create_task(_publish(room, wait))
            return
        await _publish(room, 0.0)

    if not lk_room.run_in_room(_job):
        STATE.reset_published()     # 没连上：连上时 `register` 会补写


async def _publish(room, delay: float = 0.0) -> None:  # noqa: ANN001
    if delay > 0:
        await asyncio.sleep(delay)
    got = STATE.take()
    if got is None:
        return
    value, ms, prev = got
    try:
        await room.local_participant.set_attributes({ATTR: value})
    except Exception as e:      # noqa: BLE001
        STATE.failed(ms, prev)
        log.warning("写 %s 属性失败: %s", ATTR, e)


def register(room) -> None:  # noqa: ANN001
    """在房间连接上注册 `cc.attention`（`livekit.room._session` 每次连上调一次），并补写一次属性。"""
    async def _rpc(data) -> str:  # noqa: ANN001
        who = str(getattr(data, "caller_identity", "") or "")
        from ..livekit import identity as lk_identity
        if not lk_identity.is_app_identity(who):
            return _json.dumps({"ok": False, "error": "not_app"})
        note("rpc", who)
        return _json.dumps({"ok": True, "t": STATE.last_ms})

    try:
        room.local_participant.register_rpc_method(RPC, _rpc)
        log.info("用户活跃 RPC 已注册: %s", RPC)
    except Exception:
        log.exception("注册 RPC 失败: %s", RPC)
    STATE.reset_published()
    if STATE.last_ms:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if STATE.plan() is not None:
            loop.create_task(_publish(room, 0.0))
