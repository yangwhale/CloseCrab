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

"""BotCore 的App 状态推送、子 agent 步骤。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
from pathlib import Path
from typing import Optional



log = logging.getLogger("closecrab.core.bot")


class AppStateMixin:

    def publish_app_status(self, user_key: str = "", *, busy: bool = False,
                           started_at: Optional[float] = None) -> None:
        """发 App 底部那行状态（`cc.status`，见 `core/app_status.py`）。

        `user_key` 空 ＝ 会话主人（`session_key()`）—— LiveKit 通道启动时发空闲那份用。
        ⚠️ 这一路是旁路：任何异常都吞掉留 debug，**绝不能**影响回答。
        """
        try:
            from closecrab.core.app_status import build_app_status
            from closecrab.bot.voice_client import get_client
            uk = user_key or self.session_key()
            usage = self.get_context_usage(uk) or {}
            get_client().publish_status(build_app_status(usage, busy=busy, started_at=started_at))
        except Exception:
            log.debug("发底部状态行失败", exc_info=True)

    def _ensure_turn_store_loader(self, store) -> None:  # noqa: ANN001
        """给 `cc.turn.steps` 装「内存里没有就读 Firestore」的读库函数（有库才装，装一次）。"""
        if self._db is None or store.loader is not None:
            return
        db, name = self._db, self.bot_name

        def _load(log_id: str):
            snap = db.collection("bots").document(name).collection("logs").document(log_id).get()
            return snap.to_dict() if getattr(snap, "exists", False) else None
        store.loader = _load

    def _record_sub_step(self, d: dict, lines: list[str], turn_log_id: Optional[str],
                         fallback_n: int = 0) -> Optional[str]:
        """一包步骤记进内存那份（`cc.turn.steps`）并发给 App（`cc.bot.step`），返回记到了哪一轮。

        - 主 agent 的行记到 `turn_log_id`（正在跑的这一轮）；
        - **子 agent 的行记到派它的那一轮**（`TurnStepStore.owner_of`）。后台子 agent 在派它的那一轮
          结束后还会接着跑，原来那之后的步骤一行都不记（worker 在两轮之间收到的事件直接丢掉），
          App 里那个子 agent 的页面就停在头几步 —— Chris 2026-12-14 13:53：「都不再显示每一个 Agent
          的详细步骤了」（12:11 派出的后台助手跑了 12 分钟，那一轮只记下它头 6 行）。
          在下一轮里冒出来的也记回原来那一轮，不再在新一轮补一张「不知道谁派的」卡片。
          找不到是谁派的（重启后内存没了）才退回 `turn_log_id`；两样都没有就不记。
        - 序号 `n` 用内存那份的（记到别的轮次时跟这一轮的 Firestore 行数无关）；
          内存里没有这一轮时用 `fallback_n`。
        """
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        store = _get_turn_store()
        parent = d.get("parent_tool_use_id") or ""
        sub = _sf.short_tu(parent) if parent else ""
        # 子 agent 的行只记到认领它的那一轮（派它的 / SendMessage 恢复它的），**不退回正在跑的这一轮**：
        # 重启后内存没了，原来退回 `turn_log_id`，那个子 agent 就挂到了一轮跟它无关的回复下面
        # （2026-12-14 16:11：只派了一个子助手，步骤页却是「2 个子助手」）。认领不了就不记。
        target = store.owner_of(sub) if sub else turn_log_id
        if not target:
            return None
        n0 = fallback_n
        # 每行的完整版（完整命令 / 结果头尾，已脱敏）只进内存，App 点开那一行时用 `cc.turn.step.detail` 取。
        # 条数跟 lines 对不上（`TextRun` 交出来的合成事件）就不记 —— 那几行都是说的话，本来也没有详情。
        details = None
        try:
            from closecrab.core.step_detail import step_details
            details = step_details(d)
            if len(details) != len(lines):
                details = None
        except Exception:
            log.debug("算步骤详情失败", exc_info=True)
        try:
            got = store.append(target, lines, sub, details=details)
            if got >= 0:
                n0 = got
        except Exception:
            log.debug("记内存步骤失败", exc_info=True)
        spawn = [{"sub": sp["sub"], "desc": sp["desc"], "bg": sp["bg"], "kind": sp["kind"],
                  "par": sub, "n": n0 + sp["i"]} for sp in _sf.spawns_in(d)]
        if spawn:
            try:
                store.spawn(target, spawn)
            except Exception:
                log.debug("记子 agent 失败", exc_info=True)
        # 流水也发一份给大屏。**走不可靠档** —— 这类东西过期就没用，
        # 丢了也无所谓，而且频率高，走属性等于拿信令刷屏。
        # `sub`：是哪个子 agent 干的（派它的 Agent 调用 id 后 12 位，空＝主 agent）；
        # `log` ＋ `n`（本包第一行是那一轮第几行）：App 靠序号发现丢行、一轮结束拉完整版补齐；
        # `spawn`：这一包里派出的子 agent，App 先把卡片立起来（2026-12-14）。
        try:
            from closecrab.bot.voice_client import get_client
            pkt = {"v": 1, "log": target, "n": n0, "sub": sub, "lines": [x[:180] for x in lines]}
            if spawn:
                pkt["spawn"] = spawn
            get_client().publish_step(pkt)
        except Exception:
            log.debug("发流水失败", exc_info=True)
        return target

    @staticmethod
    def _state_snapshot(st) -> dict:  # noqa: ANN001
        """`cc.bot.state` 那一份，`tasks[].log` 填每个子 agent 的步骤记在哪一轮（`TurnStepStore.owner_of`）。"""
        from closecrab.core.turn_steps import get_store as _get_turn_store
        return st.snapshot(owner_of=_get_turn_store().owner_of)

    @staticmethod
    def _claim_resumed_sub(d: dict, log_id: Optional[str]) -> Optional[tuple[dict, list[str]]]:
        """Jetski 重新点名的子 agent / swarm 成员（`task_started` 带 `_resumed`，见 `jetski_subagents._reopen`）
        改挂到点名它的那一轮 `log_id`。要改挂就返回一条合成的派活事件和它那一行，调用方照新派的子 agent 记
        （`_record_sub_step` 把它记成这一轮的 spawn、发 `cc.bot.step.spawn`）；不用改挂返回 None。

        原来它的步骤一直记回最早派它的那一轮：swarm 成员一晚上被点名几十次，每次干的活都堆在第一次那一轮里，
        App 只有本机见过那一轮才点得开（`CCSidebarTasks.spawnLog`）。2026-12-30 17:58 hulk 重启前建的
        gpu / infer / train / checker 在 17:33 被点名、记在 17:32 那一轮；App 17:54 重装后没见过那一轮，
        四个都点不开，17:56 新加的 reader 正常。改挂以后 `owner_of` 新的轮次优先，它之后的步骤也记到这一轮。
        同一轮里反复点名（成员停下又被叫醒）不再记 —— 已经挂在这一轮了。
        """
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        if not log_id or d.get("type") != "system" or d.get("subtype") != "task_started":
            return None
        tu = str(d.get("tool_use_id") or d.get("task_id") or "")
        kind = str(d.get("subagent_type") or "")
        if not tu or not kind:
            return None
        store = _get_turn_store()
        par = str(d.get("_parent_tu") or "")
        # 孙 agent 跟着父亲走（`_record_sub_step` 也是按父亲认领的那一轮记）
        target = store.owner_of(_sf.short_tu(par)) if par else log_id
        if not target or store.owner_of(_sf.short_tu(tu)) == target:
            return None
        ev = {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": tu, "name": "Agent",
            "input": {"description": str(d.get("description") or "")[:80], "subagent_type": kind,
                      "run_in_background": bool(d.get("is_backgrounded"))}}]}}
        if par:
            ev["parent_tool_use_id"] = par
        lines = _sf.format_step(ev)
        return (ev, lines) if lines else None

    @staticmethod
    def _sub_step_owned(d: dict) -> bool:
        """主 agent 的事件，或者有一轮认领了它的子 agent 的事件。"""
        parent = d.get("parent_tool_use_id") or ""
        if not parent:
            return True
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        return _get_turn_store().owner_of(_sf.short_tu(parent)) is not None

    def _transcript_agent_lookup(self, worker):  # noqa: ANN001
        """给 `turn_steps.note_task_started` 的兜底：在这个 worker 的 CLI 会话记录里查 agentId 是谁派的。
        只有 Claude worker 有会话记录（`~/.claude/projects/<cwd 把 / 换成 ->/<session>.jsonl`）。"""
        sid = getattr(worker, "session_id", None)
        cwd = getattr(worker, "_work_dir", None) or self._work_dir
        if not sid or not cwd:
            return None
        import re as _re
        path = Path.home() / ".claude" / "projects" / _re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{sid}.jsonl"

        def _lookup(agent_id: str):
            from closecrab.core.turn_steps import agent_tool_use_from_transcript
            return agent_tool_use_from_transcript(str(path), agent_id)
        return _lookup

    def _on_idle_sub_event(self, d: dict) -> None:
        """worker 两轮之间收到的子 agent 事件（后台子 agent 还在跑）：照样记步骤、发给 App。

        也喂给上一轮的状态机（`AgentState.on_idle_event`）并重发快照 —— 后台子 agent 跑完时 CLI 发
        `system/task_notification`，原来两轮之间没人收，App 卡片永远停在「后台继续中 · 1 步」
        （2026-12-14 晚 Chris 截图）。
        """
        self._feed_idle_state(d)
        if d.get("_resumed"):
            # 两轮之间被点名的（主 agent 收工后在公告板上点了它的名）：挂到上一轮，也就是点名它的那一轮。
            try:
                last = getattr(getattr(self, "_last_agent_state", None), "log", None)
                claim = self._claim_resumed_sub(d, last)
                if claim:
                    self._record_sub_step(claim[0], claim[1], last)
            except Exception:
                log.debug("重新点名的子 agent 改挂上一轮失败", exc_info=True)
            return
        if d.get("type") not in ("assistant", "user"):
            return
        try:
            from closecrab.core import step_format as _sf
            lines = _sf.format_step(d)
            if not lines:
                return
            own = None
            if d.get("_polled") and not d.get("parent_tool_use_id"):
                own = getattr(getattr(self, "_last_agent_state", None), "log", None)
            target = self._record_sub_step(d, lines, own)
            # 每个子 agent 第一次在两轮之间出声时留一行 info，好在日志里确认这条路真的在走
            sub = _sf.short_tu(d.get("parent_tool_use_id") or "")
            seen = self.__dict__.setdefault("_idle_sub_seen", set())
            if sub not in seen:
                seen.add(sub)
                log.info(f"后台子 agent {sub} 两轮之间的步骤 → 记到 {target or '（找不到派它的那一轮，不记）'}")
        except Exception:
            log.debug("记后台子 agent 步骤失败", exc_info=True)

    def _feed_idle_state(self, d: dict) -> None:
        """两轮之间的子 agent 事件喂给上一轮的状态机，变了就重发快照（`_publish_idle_state`）。"""
        st = getattr(self, "_last_agent_state", None)
        # Jetski 的子 agent 事件是轮询来的，会落在 send() 返回到这一轮收尾之间；丢了就没有第二次。
        if st is None or (st.turn_active and not d.get("_polled")):
            return
        try:
            if not st.on_idle_event(d):
                return
        except Exception:
            log.debug("两轮之间喂状态机出错", exc_info=True)
            return
        if st.turn_active:
            self._publish_state_later(st)
            return
        self._publish_idle_state(urgent=d.get("type") == "system")

    def _publish_state_later(self, st) -> None:  # noqa: ANN001
        """这一轮还在跑时，过 0.6 秒补发一份快照。轮询一次会冒出一串事件，`publish_state` 的
        0.5 秒限频只放第一份过去、被拦的不补发 —— 几个子 agent 同时跑完时屏幕会停在旧状态。"""
        if getattr(self, "_state_later_pending", False):
            return

        def _later():
            self._state_later_pending = False
            if st is not getattr(self, "_last_agent_state", None) or not st.turn_active:
                return
            try:
                from closecrab.bot.voice_client import get_client
                get_client().publish_state(self._state_snapshot(st))
            except Exception:
                log.debug("补发 bot 状态失败", exc_info=True)
        try:
            asyncio.get_running_loop().call_later(0.6, _later)
        except RuntimeError:
            return
        self._state_later_pending = True

    def _publish_idle_state(self, urgent: bool = False, _retry: int = 0) -> None:
        """发上一轮的快照（两轮之间后台子 agent 有变化时）。

        - 有一轮正在跑（任何用户的锁被占着）⇒ 先不发：那一轮自己的快照才是对的（同 `_deliver_bg_result`）。
          一轮的 `result` 到了之后锁还要占一会儿（发回复、TTS），子 agent 偏偏在这时跑完的话不能就此丢掉 ——
          过 1.5 秒再看一次（最多 40 次），锁放了就补发；那时已经开始了新一轮就不用补了（`turn_active` 换人了）。
        - 子 agent 每调一次工具都会变（步数、最新一步），限 1 秒一次、补发最后一份；
          任务状态变了（跑完 / 出错，`urgent`）立刻发。
        """
        import asyncio as _asyncio
        import time as _time
        st = getattr(self, "_last_agent_state", None)
        if st is None or st.turn_active:
            return
        now = _time.monotonic()
        locked = any(lk.locked() for lk in self._user_task_locks.values())
        early = not urgent and now - getattr(self, "_idle_state_at", 0.0) < 1.0
        if locked or early:
            if getattr(self, "_idle_state_pending", False) or _retry >= 40:
                return
            try:
                loop = _asyncio.get_running_loop()
            except RuntimeError:
                return
            self._idle_state_pending = True

            def _later():
                self._idle_state_pending = False
                self._publish_idle_state(urgent=True, _retry=_retry + 1)
            loop.call_later(1.5, _later)
            return
        self._idle_state_at = now
        try:
            from closecrab.bot.voice_client import get_client
            get_client().publish_state(self._state_snapshot(st))
        except Exception:
            log.debug("两轮之间发 bot 状态失败", exc_info=True)
