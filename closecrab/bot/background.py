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

"""BotCore 的后台回复、空闲时自重启。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
import time



log = logging.getLogger("closecrab.core.bot")


class BackgroundMixin:

    # ── 自重启 marker：所有轮次收尾 + 空闲兜底（逻辑本体 bot/self_restart.py） ──
    #
    # 通道自己的收尾（飞书人类消息 / inbox、Discord、钉钉）各自调主通道的
    # `check_self_restart`；不经通道收尾的轮次由这里补：
    #   - 后台汇报轮（task-notification 触发、`_deliver_bg_result` 送出）
    #   - App（LiveKit）进来、没有通道肯接、BotCore 自己跑的轮（`submit_from_channel`）
    # 再加 `_self_restart_idle_loop` 兜底：以后再有新的轮次类型漏检，最多晚几十秒。
    # 2026-12-14 23:20 / 12-15 12:2x 两次：marker 写在后台汇报轮里，一直躺到下一条人类消息。

    def _turn_running(self) -> bool:
        """有没有轮次在跑：任何 per-user 锁被占着、任何 worker 在 send、或 CLI 两轮之间自己开的那一轮还没出 result。"""
        if any(lk.locked() for lk in (getattr(self, "_user_task_locks", None) or {}).values()):
            return True
        for w in list((getattr(self, "_workers", None) or {}).values()):
            try:
                busy = w.is_busy
                if callable(busy):
                    busy = busy()
                if busy:
                    return True
                bg_open = getattr(w, "_bg_turn_open", None)
                if callable(bg_open) and bg_open():
                    return True
            except Exception:  # noqa: BLE001
                log.debug("查 worker 是否忙失败，按不忙算", exc_info=True)
                continue
        return False

    async def after_turn(self, user_key: str = "", chat_id: str = "") -> None:
        """一轮跑完（回复已发出）后调：主通道消费 `.self_restart`。永远不抛。

        还有别的轮在跑就不动 —— marker 可能是那一轮写的，它自己收尾时会读；
        这时候重启会把它的回复切掉。空闲兜底会再兜一次。
        """
        self._last_turn_activity = time.monotonic()
        ch = getattr(self, "_channel", None)
        if ch is None or self._turn_running():
            return
        try:
            await ch.check_self_restart(user_key, chat_id)
        except Exception:  # noqa: BLE001
            log.warning("轮次收尾检查自重启 marker 失败", exc_info=True)

    async def _self_restart_idle_loop(self) -> None:
        """空闲兜底：每 `IDLE_POLL_S` 秒看一次，没有轮在跑且安静够 `IDLE_GRACE_S` 才让主通道消费 marker。

        安静期是让给正常收尾的：锁一放，通道还要发回复、再自己读 marker，这几秒不能抢。
        续接目标拿不到（没有本轮 chat）由通道回退（飞书：会话主人 / 最近活跃的私聊）。
        """
        from . import self_restart as _sr
        while True:
            try:
                await asyncio.sleep(_sr.IDLE_POLL_S)
                await self._self_restart_idle_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("空闲检查自重启 marker 失败", exc_info=True)

    async def _self_restart_idle_tick(self) -> bool:
        """空闲兜底的一拍。返回这一拍有没有交给通道去消费。"""
        from . import self_restart as _sr
        ch = getattr(self, "_channel", None)
        if ch is None or not _sr.pending(getattr(self, "_state_dir", None)):
            return False
        if self._turn_running():
            self._last_turn_activity = time.monotonic()
            return False
        if time.monotonic() - self._last_turn_activity < _sr.IDLE_GRACE_S:
            return False
        log.info("空闲兜底发现未消费的 .self_restart，交给主通道")
        await ch.check_self_restart("", "")
        return True

    async def _deliver_bg_result(self, user_key: str, text: str) -> None:
        """后台回复的出口：送出去，再消费这一轮可能写下的 `.self_restart`。

        后台汇报轮不经任何通道的收尾，原来这里不查 marker —— 写在这种轮里的自重启
        要等下一条人类消息才执行（2026-12-14 23:20 → 23:50）。
        """
        try:
            await self._send_bg_result(user_key, text)
        finally:
            await self.after_turn(user_key)

    async def _send_bg_result(self, user_key: str, text: str) -> None:
        """后台回复（task-notification 触发、不经 handle_message）的出口。

        跟主路径一样剥掉举手标记；举了手就发一份「等你回话」的状态。
        ⚠️ 这时候如果这个用户正有一轮在跑（lock 被占着），**不发状态** ——
        那一轮自己的快照才是对的，这里新建的空状态会把「在跑」盖成「没在跑」。
        """
        from closecrab.core.ask_user import parse_ask_user
        _parsed = parse_ask_user(text or "")
        text, ask = _parsed.text, _parsed.summary
        text, _ui_ask = self.dispatch_ui(text, user_key)
        if _ui_ask is not None:
            ask = _ui_ask[0]
            _parsed.summary, _parsed.options, _parsed.labels = _ui_ask[0], list(_ui_ask[1]), list(_ui_ask[2])
        text = self.dispatch_send_files(text, user_key)
        # 后台回复没有「触发这一轮的用户消息」，`<react/>` 只剥不挂
        from ..core.reactions import strip as _strip_react
        text = _strip_react(text)
        text = self._split_display(text)   # `<display>`：显示去标签，念的那份另记（同主出口）
        if ask and _parsed.options:
            # 先记下推荐答案，channel 发完正文立刻 pop 出来补按钮卡（飞书）。
            # 早先后台回复只把按钮推给 app，飞书上看不到按钮（2026-11-09）。
            self._pending_ask[user_key] = (ask, list(_parsed.options), list(_parsed.labels))
            self._open_ask[user_key] = (ask, list(_parsed.options), list(_parsed.labels))
        if self._channel and text.strip():
            await self._channel.send_to_user(user_key, text)
        if not ask:
            return
        lock = self._user_task_locks.get(user_key)
        if lock is not None and lock.locked():
            log.info("后台回复举手了但这一轮还在跑，不覆盖状态: %s", ask)
            return
        try:
            from closecrab.core.agent_state import AgentState
            from closecrab.bot.voice_client import get_client
            # 在上一轮那份上举手（不新建空的）：新建的那份没有 `log` / `tasks`，
            # 一发出去 App 上那一轮后台子助手的状态就没了（2026-12-14 晚）。
            st = getattr(self, "_last_agent_state", None)
            if st is None or st.turn_active:
                st = AgentState()
            st.waiting_for = ask
            st.wait_options = list(_parsed.options)
            st.wait_labels = list(_parsed.labels)
            get_client().publish_state(self._state_snapshot(st))
            log.info("后台回复举手等用户: %s", ask)
        except Exception:
            log.debug("后台回复发「等你」状态失败", exc_info=True)
