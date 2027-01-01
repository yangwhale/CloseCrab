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

"""BotCore 的起标题、打分、写对话日志。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
from typing import Optional



log = logging.getLogger("closecrab.core.bot")


class TurnMetaMixin:

    def _spawn_turn_title_task(self, user_text: str, log_id: str, state, log_ref=None,  # noqa: ANN001
                               log_create_fut=None) -> Optional[asyncio.Task]:
        """一轮开始时起一个后台任务生成这一轮的短标题（`core/turn_title.py`），**不阻塞这一轮**。

        回来以后：写进这一轮的状态（`cc.bot.state.title`）并立刻推一次（这一轮已经被下一轮顶掉了就不推 ——
        推旧快照会把 App 上「在跑」盖掉）、写进内存步骤（`cc.turn.steps` 回包的 `title`）、写进 Firestore
        `logs/{id}.title`（等建日志那次 `set` 落地之后再 `update`，免得被它整份覆盖）。
        生成失败 / 超时什么都不写，App 用截断规则兜底。所有 worker、所有 channel 都走这里。
        """
        if not log_id:
            return None

        async def _run() -> None:
            from closecrab.core import turn_title
            from closecrab.infra import info_scorer
            title = await turn_title.generate(user_text, get_client=info_scorer.get_client)
            if not title:
                return
            log.info("这一轮的标题: %s → %s", log_id, title)
            try:
                from closecrab.core.turn_steps import get_store as _gs
                _gs().set_title(log_id, title)
            except Exception:  # noqa: BLE001
                log.debug("标题写内存步骤失败", exc_info=True)
            try:
                if state is not None and getattr(state, "log", "") == log_id:
                    state.title = title
                    if getattr(self, "_last_agent_state", None) is state:
                        from closecrab.bot.voice_client import get_client
                        get_client().publish_state(self._state_snapshot(state))
            except Exception:  # noqa: BLE001
                log.debug("标题推状态失败", exc_info=True)
            if log_ref is not None:
                try:
                    if log_create_fut is not None:
                        await asyncio.wait_for(asyncio.shield(log_create_fut), timeout=30)
                    await asyncio.get_event_loop().run_in_executor(
                        None, lambda: log_ref.update({"title": title}))
                except Exception as e:  # noqa: BLE001
                    log.warning("标题写 Firestore 失败 %s: %s", log_id, e)

        try:
            task = asyncio.ensure_future(_run())
        except Exception:  # noqa: BLE001
            log.debug("起标题任务失败", exc_info=True)
            return None
        self._title_tasks = getattr(self, "_title_tasks", set())
        self._title_tasks.add(task)
        task.add_done_callback(self._title_tasks.discard)
        return task

    def _spawn_density_scoring_task(
        self, log_id: str, user_text: str, assistant_text: str
    ) -> None:
        """Detached background task: haiku scores info density, writes back.

        Never awaited — runs after the turn's finalize block returns, so
        even a 20s timeout in the scorer can't delay the next user message.
        Silent on every failure (scoring is optional; recall has a neutral
        0.5 fallback for NULL densities).
        """
        if not log_id or not (user_text or assistant_text):
            return

        async def _score_and_update():
            try:
                from closecrab.infra.info_scorer import score_turn
                from closecrab.infra.session_search import SessionIndex
                user_s, asst_s = await score_turn(user_text, assistant_text)
                if user_s is None and asst_s is None:
                    return
                idx = SessionIndex(self.bot_name)
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    lambda: idx.update_density_by_log_id(
                        log_id, info_density_user=user_s,
                        info_density_assistant=asst_s,
                    ),
                )
                log.debug(
                    "info_density scored log=%s user=%s asst=%s",
                    log_id, user_s, asst_s,
                )
            except Exception as e:
                log.debug("density scoring task failed: %s", e)

        try:
            asyncio.create_task(_score_and_update())
        except RuntimeError:
            # Event loop closed (shutting down) — drop silently
            pass

    async def _log_conversation(
        self,
        user_message: str,
        assistant_response: str,
        session_id: Optional[str],
        source: str = "",
        steps: Optional[list[str]] = None,
    ):
        """异步写一条对话日志到 Firestore bots/{bot_name}/logs subcollection。

        每轮对话（一次 user + assistant）= 一个独立 document。
        steps 包含中间工具调用过程（读文件、跑命令等）。
        """
        try:
            from google.cloud.firestore import SERVER_TIMESTAMP
            doc = {
                "timestamp": SERVER_TIMESTAMP,
                "session_id": session_id or "",
                "user": user_message[:5000],
                "assistant": assistant_response[:10000],
                "source": source,
            }
            if steps:
                # 每条 step 截断防超大，头 50 ＋ 尾 150（中间一行「省略 N 行」）
                from closecrab.core.step_format import cap_steps
                doc["steps"] = cap_steps(steps)
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, lambda: (
                self._db.collection("bots").document(self.bot_name)
                .collection("logs").add(doc)
            ))
            log.info(f"Conversation log written: session={session_id[:8] if session_id else '?'} "
                     f"steps={len(steps) if steps else 0}")
        except Exception as e:
            log.warning(f"Failed to write conversation log: {e}", exc_info=True)
