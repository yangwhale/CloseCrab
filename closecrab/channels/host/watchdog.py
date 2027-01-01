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

"""主通道 host：全局看门狗。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import logging
from datetime import datetime, timezone

from .tasks import (
    _GLOBAL_INBOX_SILENCE_TIMEOUT_SEC, _GLOBAL_WATCHDOG_TICK_SEC, _TASK_MAX_AGE_SEC, _TaskState,
)

log = logging.getLogger("closecrab.channels.host")


class WatchdogMixin:

    def _watchdog_select(self, now: datetime) -> list["_TaskState"]:
        """挑出这一轮该报警的 task（顺带把超龄的停掉）。

        抽成独立方法是为了能直接测：ticker 本体是个带 sleep 的无限循环，测试里
        跑不了，而**判定规则**恰恰是这里最容易写错的部分。测试照抄一份判定
        等于测了个不存在的系统。

        防 spam 按 **task** 计，不按 fire 时刻计。老逻辑用一个全局
        `_last_watchdog_fired_at`，要求「上次 fire 之后又有新 inbox activity」
        才允许再 fire —— 但那个 activity 可以来自**完全无关的**消息。
        2026-08-08 实测：10:41 报了一次 7205ecb3，10:59 一条发给别人的 cron
        回执刷新了时钟，11:10 同一条 task 又报一次，内容一字不差。只要 fleet
        偶尔有点流量，一条漏发 done 的 task 就能永远报下去。

        报警的价值在于「告诉你一件你还不知道的事」。同一条 task 没有新进展
        就没有新信息，报第二次纯属噪音。
        """
        for t in self._task_registry.values():
            if (t.status == "active"
                    and (now - t.kickoff_at).total_seconds() > _TASK_MAX_AGE_SEC):
                t.status = "timeout"
                log.warning(
                    f"Task tracking abandoned (no done in {_TASK_MAX_AGE_SEC}s): "
                    f"id={t.task_id} name={t.task_name!r} worker={t.worker_bot}"
                )
        return [
            t for t in self._task_registry.values()
            if t.status == "active"
            and (t.alerted_at is None or t.last_update_at > t.alerted_at)
        ]

    async def _global_watchdog_ticker(self) -> None:
        """V22: 全局看门狗 — 把整个 fleet 当一个 bot 处理.

        Chris 设计核心: 只要 fleet 里**任何** bot 还在发 inbox 消息, 全局
        activity 时间被刷新, 不算超时. **全 fleet 都静默** + 还有 active task
        没 done → 报警让 jarvis 自查谁挂了.

        条件 fire:
          1. _task_registry 还有 status='active' 的 task (有派出去的活)
          2. (now - _last_inbox_activity_at) > _GLOBAL_INBOX_SILENCE_TIMEOUT_SEC
          3. 这些 task 里**至少有一条还没被报过**, 或报过之后又收到了新进展
             (防 spam 按 task 计, 不按 fire 时刻计 —— 理由见下面代码里的注释)

        另有硬上限 _TASK_MAX_AGE_SEC: 超时的 task 标 timeout 停止跟踪, 免得
        一条漏发 done 的 task 在 registry 里活到进程重启。

        Fire 行为:
          - 不撤主卡 (让 jarvis 自己看 active task 清单当诊断 anchor)
          - 不标 task status=timeout (chris: 不 prejudge, 让 jarvis 判断)
          - 按 chat_id 分组, 每组派 1 个 self-diagnose turn (带 active task 清单)

        与 V20/V21 区别: V20/V21 是 per-task 计时 (last_update_at), V22 是
        fleet 维度 (last_inbox_activity_at). 副作用: 1 bot 挂 + 别的 bot 还活
        时 V22 不 fire (符合 chris 直觉: 多 bot 派活时只要有 reply 就先处理那个,
        全静默才报警).
        """
        log.info(
            f"Global watchdog ticker started: tick={_GLOBAL_WATCHDOG_TICK_SEC}s "
            f"silence_timeout={_GLOBAL_INBOX_SILENCE_TIMEOUT_SEC}s"
        )
        while True:
            try:
                await asyncio.sleep(_GLOBAL_WATCHDOG_TICK_SEC)
            except asyncio.CancelledError:
                log.info("Global watchdog ticker cancelled")
                return

            try:
                now = datetime.now(timezone.utc)

                fresh = self._watchdog_select(now)
                if not fresh:
                    continue

                if not self._last_inbox_activity_at:
                    continue  # 没收过 inbox 消息

                silent_for = (now - self._last_inbox_activity_at).total_seconds()
                if silent_for < _GLOBAL_INBOX_SILENCE_TIMEOUT_SEC:
                    continue

                log.warning(
                    f"Global watchdog fire: fleet silent {silent_for:.0f}s, "
                    f"{len(fresh)} unreported task(s): "
                    f"{[t.task_id for t in fresh]}"
                )
                for t in fresh:
                    t.alerted_at = now

                # 按 chat_id 分组 (不同 chat 不合并 self-diagnose turn)
                by_chat: dict[str, list[_TaskState]] = {}
                for t in fresh:
                    chat = t.chat_id or self._resolve_task_chat(t.worker_bot)
                    if chat:
                        by_chat.setdefault(chat, []).append(t)

                for chat_id, tasks in by_chat.items():
                    asyncio.create_task(
                        self._fire_global_watchdog(chat_id, tasks, silent_for)
                    )
            except Exception as e:
                log.error(f"Watchdog ticker iteration failed: {e}", exc_info=True)

    def _heartbeat_ages(self, workers: list[str]) -> dict[str, float | None]:
        """每个 worker 的心跳距今多少秒。查不到给 `None`。

        **阻塞调用**（Firestore 同步客户端），调用方负责丢进 executor。
        """
        from closecrab.constants import FIRESTORE_DATABASE, FIRESTORE_PROJECT
        from google.cloud import firestore

        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        now = datetime.now(timezone.utc).timestamp()
        out: dict[str, float | None] = {}
        for w in workers:
            try:
                d = db.collection("registry").document(w).get()
                ls = (d.to_dict() or {}).get("last_seen") if d.exists else None
                if ls is None:
                    out[w] = None
                elif hasattr(ls, "timestamp"):
                    out[w] = now - ls.timestamp()
                else:
                    out[w] = now - float(ls)
            except Exception:       # noqa: BLE001
                # 单个查不到不该让整条报警失败 —— 它落进 unknown 那一档，
                # 文案里会如实写「查不到」。
                out[w] = None
        return out

    async def _fire_global_watchdog(
        self, chat_id: str, tasks: list[_TaskState], silent_for: float,
    ) -> None:
        """V22: 全 fleet 静默 → 派 jarvis 自查 turn. 不撤主卡, 让 jarvis 看清单."""
        now = datetime.now(timezone.utc)
        silent_min = silent_for / 60
        worker_set = sorted({t.worker_bot for t in tasks})

        # ⭐ **先分清是「挂了」还是「活干完没闭环」，再决定怎么说。**
        #
        #    这两种情况同时满足 fire 条件（有 active task ＋ 全 fleet 静默），
        #    原来的文案都说「大概率有 worker 挂了」。tommy 2026-09-20 连着
        #    两次被叫起来，两次都得手动跑 registry ＋ 翻日志排除，两次都是
        #    后者。**假警报的代价不是浪费一次诊断，是把真警报变得不可信。**
        #
        #    判据就是它每次手动查的那个：registry 的心跳。挪到报警之前。
        from closecrab.core.fleet_health import advice, classify_silence, headline
        try:
            ago = await asyncio.get_running_loop().run_in_executor(
                None, self._heartbeat_ages, worker_set)
        except Exception as e:      # noqa: BLE001
            # 查不到心跳**不能不报** —— 宁可退回旧文案，也不能把一次可能是
            # 真故障的静默吞掉。
            log.warning(f"Watchdog 查心跳失败，退回不分类的文案: {e}")
            ago = {w: None for w in worker_set}
        verdict = classify_silence(ago)

        lines = [
            headline(verdict, len(tasks), silent_min),
            "",
            f"派出去的 **{len(tasks)} 个任务** 都还没收到 done，"
            f"而且 fleet 里**任何 bot** 都没在最近 {silent_min:.0f} min 发消息回来。",
            "",
            f"涉及 worker: {', '.join(f'`{w}`' for w in worker_set)}",
            "",
            "## 还在等的任务清单",
            "",
        ]
        for t in tasks:
            elapsed_min = (now - t.kickoff_at).total_seconds() / 60
            last_update_min = (now - t.last_update_at).total_seconds() / 60
            prog_summary = ", ".join(
                f"seq{b['seq']}({b.get('label') or '?'})"
                for b in t.progress_buffer
            ) or "无"
            lines.extend([
                f"### {t.task_name}",
                f"- worker: `{t.worker_bot}` | task_id: `{t.task_id}`",
                f"- 派活: {t.kickoff_at.isoformat(timespec='seconds')} "
                f"({elapsed_min:.1f} min 前)",
                f"- 最后更新: {t.last_update_at.isoformat(timespec='seconds')} "
                f"({last_update_min:.1f} min 前)",
                f"- 已收 progress ({len(t.progress_buffer)} 个): {prog_summary}",
                "",
            ])
        lines.extend([
            "## 建议下一步",
            "",
        ])
        lines.extend(advice(verdict, [t.task_id for t in tasks]))
        lines.append("")
        if verdict.needs_rescue and len(worker_set) > 1:
            lines.append(
                f"⚠️ **{len(worker_set)} 个 worker 都静默** — 可能是共享基础设施问题 "
                f"(host 死 / OpenClaw Gateway port 18789 死 / Anthropic API 全 region 5xx). "
                f"先查 host 级 (ps + uptime + Gateway 18789), 再 per-worker 排查."
            )
        else:
            wb = worker_set[0]
            lines.append(
                f"请主动诊断 `{wb}`: 查进程 (ps aux), 查最近日志 "
                f"(~/.claude/closecrab/{wb}/bot.log), 必要时重启它. "
                f"如果是远程 bot 通过 SSH 查."
            )

        prompt = "\n".join(lines)
        anchor_task_id = tasks[0].task_id
        try:
            await self._execute_task(
                task_id=f"watchdog-fleet-{anchor_task_id}-{int(now.timestamp())}",
                summary=prompt,
                description="",
                chat_id=chat_id, id_type="chat_id",
                inbox_from="",
                inbox_record_id="",
            )
        except Exception as e:
            log.error(f"Global watchdog self-diagnose failed: {e}", exc_info=True)
