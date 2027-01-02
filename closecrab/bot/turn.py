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

"""BotCore 的执行一轮（`_handle_message_locked` 原样搬来，闭包不拆）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging

from ..core.types import UnifiedMessage


log = logging.getLogger("closecrab.core.bot")


class TurnMixin:

    async def _handle_message_locked(
        self,
        msg: UnifiedMessage,
        user_key: str,
        on_progress,
        on_tui_step,
    ) -> str:
        worker = await self._get_or_create_worker(user_key)
        # Track turn duration for finalize-time persistence to firestore.
        _turn_start = asyncio.get_event_loop().time()
        # 上一轮（或不经 BotCore 的后台轮）留下的「被打断」标记不算这一轮的。
        self._interrupted_turns.discard(user_key)

        # 异常重启后第一条消息：加前缀让 CC 跳过旧 teammate 上下文
        # `original_user_text` 是用户的原话（永不变），用于 firestore log doc
        # 和 SessionIndex 持久化；`content` 是可能被 dirty restart / S1 recall
        # 修改后的版本，仅传给 worker.send()。分离两者防止递归污染：如果把
        # 拼了 recall block 的 content 写回 db，下次 backfill 会把 recall
        # block 再灌进 SessionIndex，下次 recall 又命中自己 → 雪球。
        original_user_text = msg.content
        content = msg.content
        dirty_flag = self._state_dir / ".dirty_restart"
        if dirty_flag.exists():
            content = (
                "[System: Bot was restarted due to a crash. "
                "Any previous undelivered teammate messages in context are stale. "
                "Ignore them and focus only on the user's message below.]\n\n"
                + content
            )
            dirty_flag.unlink()
            log.info("Dirty restart detected, prefixed user message with stale context warning")

        # S1 Background Review: auto-recall relevant history from FTS5
        # index and prepend as a context block. Silent-skip on any failure
        # so this can never block the worker.send() path.
        # 短消息 (<30 字纯文本) 跳过 S1 — 语音模式简单问题不需要跨 session 记忆
        from closecrab.core.step_format import pure_user_text as _pure_user_text
        _pure_text = _pure_user_text(original_user_text)
        _skip_s1 = len(_pure_text) < 30
        if _skip_s1:
            log.info("S1 recall skipped: short message (%d chars < 30)", len(_pure_text))
        else:
            try:
                from closecrab.infra.session_recall import recall_history
                loop = asyncio.get_event_loop()
                seen_ids = self._recall_seen.setdefault(msg.user_id, set())
                recall_block = await loop.run_in_executor(
                    None,
                    lambda: recall_history(
                        self.bot_name,
                        msg.user_id,
                        original_user_text,
                        limit=5,
                        days=60,
                        exclude_ids=seen_ids,
                    ),
                )
                if recall_block:
                    content = recall_block + "\n\n---\n\n" + content
                    log.info(
                        "S1 recall: injected %d chars (%d history lines)",
                        len(recall_block),
                        recall_block.count("\n"),
                    )
            except Exception as e:
                log.debug("S1 recall skipped: %s", e)

        # 多媒体讲课模式关闭时：仅在送给 worker 的 `content` 前注入轮次级纯语音指令，
        # 不污染 `original_user_text` / Firestore 日志 / S1 召回，免重启即时生效。
        content = self._apply_lecture_media_directive(content, msg)

        on_input_needed = msg.metadata.get("on_input_needed")

        on_log = msg.metadata.get("on_log")

        # 流式回复：每次 LLM turn 输出 text 时 fire（delta, accumulated_full）。
        # 用于 channel 在原地刷新卡片，让用户看到回复"打字机式"逐段填充，而
        # 不是等 30 秒后突然 pop 一大段。仅 Claude Code worker 支持（其他 worker
        # 没接 on_text_chunk 也无害——参数会被 **_kwargs 吃掉）。
        on_text_chunk = msg.metadata.get("on_text_chunk")

        # voice 路径专用: 每次 Claude 触发一个 tool_use 时调一句, 让 voice
        # 模式可以"边跑边话痨" (例如调 Bash → 念"命令跑起来啦"给用户)。
        # callback 签名: async (tool_name: str, tool_input: dict) -> None
        # Channel 自己负责选模板 + 跨 loop 推 ChatChunk + 去重, BotCore 只
        # 负责精准在 tool_use 时刻 fire。
        on_tool_use = msg.metadata.get("on_tool_use")

        # voice 路径专用: Claude 在第一个 tool_use 之前输出的第一段 text
        # (开场白如"好我去查")立刻 fire callback, voice 让 TTS 抢先念。
        # 这是物理上比 tool hint 更早的信号 (Claude 总是先文字后 tool),
        # 用户体验上接近"立刻应答"。
        # callback 签名: async (text: str) -> None
        #
        # 触发条件: 缓存第一段 text, *仅* 在后续真的见到 tool_use 时才 fire。
        # 关键: 没 tool_use 的简单问答场景 (例如"现在几点"), 整段回复就是 final,
        # 不该 fire opening — 否则 voice 会先念 opening 再念 final 一次, 重复。
        # 由 final chunk (step 5) 唯一负责推 TTS。
        on_voice_opening_text = msg.metadata.get("on_voice_opening_text")
        # 语音模式（`metadata["speech"] == "voice"`）的中间播报由 BotCore 自己念
        # （2026-12-09 从飞书通道挪过来）。通道显式给了回调就用通道的。
        from ..core.speech import SPEECH_VOICE
        if msg.metadata.get("speech") == SPEECH_VOICE and not (on_tool_use or on_voice_opening_text):
            on_tool_use, on_voice_opening_text = self._voice_hint_callbacks(msg)
        _voice_open_state = {
            "text_pushed": False,        # opening 已 fire (避免重复 fire)
            "tool_use_seen": False,      # 标记已经见到 tool_use
            "pending_opening": "",       # 缓存的第一段 text, 等 tool_use 来才 fire
            "pending_raw": "",           # 流式碎片攒的开场白原文（见到 tool_use 时才成 pending_opening）
        }

        # 收集中间步骤用于 Firestore 日志
        steps: list[str] = []

        # 实时日志：对话开始时创建 log doc，每个 step 实时追加
        # fire-and-forget: 不阻塞 worker.send()，后台写 Firestore
        log_ref = None
        _log_create_fut = None
        if self._db:
            try:
                from google.cloud.firestore import SERVER_TIMESTAMP
                log_ref = self._db.collection("bots").document(self.bot_name).collection("logs").document()
                loop = asyncio.get_event_loop()
                _log_data = {
                    "timestamp": SERVER_TIMESTAMP,
                    "session_id": worker.session_id or "",
                    "user": original_user_text[:5000],
                    "assistant": "",
                    "source": msg.channel_type,
                    "status": "running",
                    "steps": [],
                }
                _log_ref = log_ref
                _log_create_fut = asyncio.ensure_future(
                    loop.run_in_executor(None, lambda: _log_ref.set(_log_data)))
                log.info(f"Live log doc created: {log_ref.id}")
            except Exception as e:
                log.warning(f"Failed to create live log doc: {e}")
                log_ref = None

        # 这一轮的日志 id：App 步骤详情页靠它认「这一轮」、调 `cc.turn.steps` 拉完整步骤。
        # 没开 Firestore 时也给一个（只在内存里，`mem-` 开头），App 照样能看正在跑的这一轮。
        import uuid as _uuid
        turn_log_id = log_ref.id if log_ref is not None else f"mem-{_uuid.uuid4().hex[:20]}"
        # 记到消息上：这一轮的回复交给播放器 / App 时（`speak_text` → `publish_reply_text`）带上它，
        # App 按它把回复气泡挂到这一轮的「步骤」图标上，不再按到达先后猜（2026-12-14）。
        if isinstance(msg.metadata, dict):
            msg.metadata["turn_log"] = turn_log_id
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        _turn_store = _get_turn_store()
        self._ensure_turn_store_loader(_turn_store)

        # App 底部那行小灰字（cc.status）：开始时刻给出去，耗时由 App 自己算。
        # 过程中只在 ctx / 轮次变了时再发（`_on_step` 里，这里先限一道 1 秒、app/status.py 再限 3 秒）。
        import time as _time
        _status_started = _time.time()
        _status_last = [0.0]
        try:
            from closecrab.core.app_status import build_app_status as _bas
            _st0 = _bas(self.get_context_usage(user_key), busy=True, started_at=_status_started)
        except Exception:
            log.debug("构造 App 状态快照失败，用空快照", exc_info=True)
            _st0 = {}
        _turn_store.begin(turn_log_id, task=_pure_text, started=_status_started,
                          worker=_st0.get("worker", ""), model=_st0.get("model", ""))

        # 这一轮 bot 在忙什么 —— 发给 iOS 那块大屏。
        # **纯逻辑对象，不碰 IO**，发送在下面 `_publish_bot_state` 里，
        # 而且发不出去不影响这一轮（那一路是旁路）。
        # （2026-12-14 挪到建日志之后：第一份快照就要带上 `log`。）
        from closecrab.core.agent_state import AgentState
        agent_state = AgentState()
        # 这一轮的「任务」就是用户那句话（去掉 channel / 时间那些前缀）。
        agent_state.begin_turn(task=_pure_text)
        agent_state.log = turn_log_id
        # 不是 Chris 回话的轮：别的 bot 派来的（inbox）、系统事件（自重启后的续接轮）、
        # 系统通知（他给回复点了表情）。他没回答的那个举手留着，这一轮结束时恢复。
        # （2027-01-02：自重启续接轮原来不在豁免里，一开头就把重启前留下的按钮清掉了。）
        _head = (msg.content or "")[:300]
        _from_bot = any(t in _head for t in ("[from: Inbox", "[系统事件]", "[系统通知]"))
        if not _from_bot:
            self._open_ask.pop(user_key, None)
        # 上一轮还在跑的后台子 agent 接过来（它在这一轮里跑完时，通知要对得上它），
        # 并且记下这一轮的状态 —— 这一轮结束后，两轮之间的子 agent 事件由它收（`_on_idle_sub_event`）。
        agent_state.adopt_background(getattr(self, "_last_agent_state", None))
        self._last_agent_state = agent_state

        def _publish_bot_state() -> None:
            try:
                from closecrab.bot.voice_client import get_client
                get_client().publish_state(self._state_snapshot(agent_state))
            except Exception:
                # ⚠️ 状态显示坏了**绝不能**影响回答。这里吞掉是故意的，
                #    但要留一行 debug —— 悄悄不发和「发了没人收」得分得开。
                log.debug("发 bot 状态失败", exc_info=True)

        _publish_bot_state()
        self.publish_app_status(user_key, busy=True, started_at=_status_started)
        # 这一轮的短标题：后台调小模型，**不等它**，回来再补推一份状态（见 `_spawn_turn_title_task`）。
        self._spawn_turn_title_task(original_user_text, turn_log_id, agent_state, log_ref, _log_create_fut)

        async def _on_step(d: dict):
            # ⭐ 先喂状态机再做别的。它是纯逻辑、不会抛，放最前面是为了
            #    **哪怕后面的格式化出问题，状态也已经更新过了**。
            try:
                if agent_state.on_event(d):
                    _publish_bot_state()
                    if d.get("_polled"):
                        self._publish_state_later(agent_state)
            except Exception:
                log.debug("状态机吃事件出错", exc_info=True)
            # 子 agent 归哪一轮：新派的记下 agentId；SendMessage 恢复的对回原来的 Agent 调用
            # （重启过、派它的那一轮不在内存里了，就归这一轮），状态机里的钥匙也改回去（2026-12-14 16:11）。
            if d.get("type") == "system" and d.get("subtype") == "task_started":
                try:
                    from closecrab.core import turn_steps as _ts
                    _orig = _ts.note_task_started(_ts.get_store(), d, turn_log_id,
                                                  lookup=self._transcript_agent_lookup(worker))
                    if _orig:
                        log.info("子 agent %s 被恢复（SendMessage）→ 对回原来的 Agent 调用 %s",
                                 str(d.get("task_id"))[:12], _orig[-12:])
                        if agent_state.rebind_task(str(d.get("task_id") or ""), _orig):
                            _publish_bot_state()
                except Exception:
                    log.debug("记子 agent 归属失败", exc_info=True)
                # Jetski 重新点名的子 agent / swarm 成员挂到点名它的这一轮，跟新派的一样记一行派活（见 `_claim_resumed_sub`）
                if d.get("_resumed"):
                    try:
                        _claim = self._claim_resumed_sub(d, turn_log_id)
                        if _claim:
                            await _emit_steps(*_claim)
                    except Exception:
                        log.debug("重新点名的子 agent 改挂这一轮失败", exc_info=True)
            _now = _time.monotonic()
            if _now - _status_last[0] >= 1.0:
                _status_last[0] = _now
                self.publish_app_status(user_key, busy=True, started_at=_status_started)

            # voice hook: 在 d 还是 raw 的时候, 同时处理两个 voice 信号:
            #   (1) 第一个 tool_use 之前的第一段 text → opening 立即推 TTS
            #   (2) 每个 tool_use → tool hint 立即推 TTS
            # 都在 format_step 之前 fire, 这样即使 step 因为某些原因没生成
            # (如格式化时被过滤), voice 提示也不会丢。
            # 同一 d 可能同时含 text + tool_use (Claude 一次输出多个 block),
            # 必须按 block 顺序处理才能正确判定 "tool_use 之前"。
            # ⚠️ 只播主 agent 的（Chris 2026-12-14 拍板第 11 条）：子 agent 的工具调用 / 文字
            #    也走这条路（带 parent_tool_use_id），6 路并行时会连着播一串「在执行命令」。
            #    子 agent 的过程只在 App / 飞书卡片里看。
            _is_sub = bool(d.get("parent_tool_use_id"))
            if d.get("type") == "assistant" and not _is_sub:
                for block in d.get("message", {}).get("content", []):
                    bt = block.get("type", "")
                    if bt == "text" and _sf.is_text_chunk(d):
                        # 流式 worker（ACP）的碎片：开场白要攒到第一个 tool_use 为止的整段，
                        # 原来只缓存第一个碎片，念出来是半句（「两件任务合并结果（2026-」）。
                        if (on_voice_opening_text
                                and not _voice_open_state["text_pushed"]
                                and not _voice_open_state["tool_use_seen"]):
                            _voice_open_state["pending_raw"] += block.get("text", "") or ""
                    elif bt == "text":
                        # 缓存第一段 text (不 fire), 等真的见到 tool_use 再 fire。
                        # 没 tool_use 时 pending_opening 永远不会被消费, final
                        # chunk 单独推, 不重复。
                        if (on_voice_opening_text
                                and not _voice_open_state["text_pushed"]
                                and not _voice_open_state["tool_use_seen"]
                                and not _voice_open_state["pending_opening"]):
                            # 举手标记一般在回复末尾，但开场白也剥一遍 —— 这段会直接进 TTS。
                            from closecrab.core.ask_user import strip_ask_user
                            from closecrab.core.send_file import strip as _strip_send_file
                            from closecrab.core.reactions import strip as _strip_react
                            from closecrab.ui.tags import strip_ui_tags
                            text = _strip_react(_strip_send_file(strip_ask_user(strip_ui_tags(
                                block.get("text", "") or "")))).strip()
                            if text:
                                _voice_open_state["pending_opening"] = text
                    elif bt == "tool_use":
                        if _voice_open_state["pending_raw"] and not _voice_open_state["pending_opening"]:
                            from closecrab.core.ask_user import strip_ask_user
                            from closecrab.core.send_file import strip as _strip_send_file
                            from closecrab.core.reactions import strip as _strip_react
                            from closecrab.ui.tags import strip_ui_tags
                            _voice_open_state["pending_opening"] = _strip_react(_strip_send_file(
                                strip_ask_user(strip_ui_tags(_voice_open_state["pending_raw"])))).strip()
                        # 见到 tool_use, 把缓存的 opening 推出去 (一次性)。
                        if (on_voice_opening_text
                                and not _voice_open_state["text_pushed"]
                                and _voice_open_state["pending_opening"]):
                            _voice_open_state["text_pushed"] = True
                            opening = _voice_open_state["pending_opening"]
                            try:
                                await on_voice_opening_text(opening)
                            except Exception as e:
                                log.debug(f"on_voice_opening_text callback failed: {e}")
                        _voice_open_state["tool_use_seen"] = True
                        if on_tool_use:
                            tname = block.get("name", "")
                            tinput = block.get("input", {}) or {}
                            if tname:
                                try:
                                    await on_tool_use(tname, tinput)
                                except Exception as e:
                                    log.debug(f"on_tool_use callback failed for {tname}: {e}")

            # 流式 worker 的文字碎片：先攒成一段，遇到下一个别的步骤 / 一轮结束再记一行（见 `TextRun`）。
            # 原来一个碎片记一行，步骤页上一段汇报被切成几十个 ●（2026-12-14 20:38 tommy 那一轮 61 行）。
            if _sf.is_text_chunk(d):
                if not self._sub_step_owned(d):
                    return
                for _ev, _lines in _text_run.feed(d):
                    await _emit_steps(_ev, _lines)
                return
            # 轮询来的子 agent 事件会插在主 agent 的流式文字中间，别把那段话切开。
            if not d.get("_polled"):
                for _ev, _lines in _text_run.close():
                    await _emit_steps(_ev, _lines)

            new_steps = _sf.format_step(d)
            if not new_steps:
                return
            # 子 agent 的行、但谁也认领不了（重启前派的，还没被 SendMessage 恢复过）：不记进这一轮 ——
            # 原来退回记到正在跑的这一轮，App 就在这一轮多出一个它（2026-12-14 16:11 截图）。宁可不显示。
            if not self._sub_step_owned(d):
                return
            await _emit_steps(d, new_steps)

        _text_run = _sf.TextRun()

        async def _emit_steps(d: dict, new_steps: list[str]):
            """记几行：这一轮的 steps（Firestore / 卡片）＋ 内存那份 ＋ 发给 App。"""
            _n0 = len(steps)
            for s in new_steps:
                steps.append(_sf.clip_line(s))
            # 内存记一份（带每行是谁的，`cc.turn.steps` 先读这里）＋ 发给 App。
            # 子 agent 的行记到**派它的那一轮**（上一轮派出的后台子 agent 在这一轮冒出来时也是）。
            self._record_sub_step(d, new_steps, turn_log_id, fallback_n=_n0)

            # TUI 进度推送到 channel（跟 Firestore 日志同一份：头 50 ＋ 尾 150，飞书卡片只画最后 20 行）。
            # 💬 行在卡片里仍按 500 截（卡片的版是按 500 一行排的）。
            if on_tui_step:
                try:
                    await on_tui_step(_sf.cap_steps(steps, text_width=_sf.LINE_WIDTH))
                except Exception as e:
                    log.debug(f"on_tui_step callback failed: {e}")

            # 实时 flush 到 Firestore（参数绑定避免闭包竞态）
            if log_ref:
                snapshot = _sf.cap_steps(steps)
                try:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, lambda ss=snapshot: log_ref.update({
                        "steps": ss,
                    }))
                except Exception as e:
                    log.debug(f"Live step update failed: {e}")

        result = ""
        #: bot 在回复里举手了（`<ask-user/>`）⇒ 摘要；没举手 ⇒ None。见 `core/ask_user.py`。
        _ask: str | None = None
        _ask_opts: list[str] = []
        _ask_labels: list[str] = []
        try:
            result = await worker.send(content, on_event=on_progress,
                                       on_input_needed=on_input_needed,
                                       on_log=on_log,
                                       on_step=_on_step,
                                       on_text_chunk=on_text_chunk)

            # API Error 静默重试：瞬时的 API Error（529 / 超时 / 断流）先自己重发
            # 同一 prompt，最多 3 次、等待递增；三次都失败才把错误原样交给用户。
            # Usage Policy 拒答不重试 —— 重发大概率还是拒，交给下面的 fallback。
            try:
                from closecrab.bot.usage_policy_fallback import is_usage_policy_refusal as _is_upr
            except Exception:
                log.debug("导入 usage_policy_fallback 失败，不识别拒答", exc_info=True)
                _is_upr = lambda _r: False  # noqa: E731
            for _attempt in range(1, 4):
                if not (result or "").lstrip().startswith("API Error") or _is_upr(result):
                    break
                _wait = 5 * _attempt
                log.warning(
                    f"API Error on user={user_key} (retry {_attempt}/3 in {_wait}s): "
                    f"{(result or '')[:200]}"
                )
                await asyncio.sleep(_wait)
                result = await worker.send(content, on_event=on_progress,
                                           on_input_needed=on_input_needed,
                                           on_log=on_log,
                                           on_step=_on_step,
                                           on_text_chunk=on_text_chunk)

            # Usage Policy fallback. Vertex's RLHF guardrail can flip the
            # final `result` event into an "API Error...Usage Policy" text
            # *after* the model already streamed a real answer. We recover
            # either (a) free, from the worker's accumulated stream text
            # (strip the refusal tail, use the real partial), or (b) ~5s,
            # SDK re-issue against the fallback model. Replaces ``result``
            # so finalize/session_index/reply paths see the recovered
            # reply, not the API Error. Failures leave ``result`` untouched
            # so the user sees the original error and can retry.
            try:
                from closecrab.bot.usage_policy_fallback import is_usage_policy_refusal, try_fallback
                if is_usage_policy_refusal(result):
                    partial = getattr(worker, "_last_accumulated_reply", "") or ""
                    log.warning(
                        f"Usage Policy refusal detected on user={user_key} "
                        f"len={len(result)} partial_len={len(partial)} "
                        f"— invoking fallback"
                    )
                    fb_reply = await try_fallback(
                        user_text=original_user_text,
                        system_prompt=self._system_prompt,
                        partial_reply=partial,
                        primary_model=getattr(worker, "_model", None),
                    )
                    if fb_reply:
                        result = fb_reply
                        log.info(
                            f"Usage Policy fallback succeeded: "
                            f"new_len={len(result)}"
                        )
            except Exception as e:
                # Never let fallback machinery break the main path.
                log.debug(f"Usage Policy fallback hook failed: {e}")

            # ⭐ 举手标记的统一剥离点。**所有 channel 的最终回复都从这里返回**，
            #    所以飞书 / Discord / 钉钉 / web / voice 都拿到干净的文本，
            #    Firestore 日志、session 索引、摘要也都是干净的。置位在下面 finally 里
            #    （要排在 end_turn 之后，end_turn 会清 waiting_for）。
            from closecrab.core.ask_user import parse_ask_user
            _parsed = parse_ask_user(result or "")
            result, _ask, _ask_opts, _ask_labels = (
                _parsed.text, _parsed.summary, _parsed.options, _parsed.labels)
            # A2UI 卡片标签（`<ask-form>` / `<confirm-action>`）同一个出口剥：App 上推卡片，飞书拿文字版。
            # 写了 `<ask-form>` ⇒ 以它为准（`<ask-user>` 只留摘要不留按钮）；能降级的单选直接当 `<ask-user>`。
            # 语音模式（整段念）下按 show 卡切段、一段一段发（开关 `ui_card_sync`，见 `closecrab/ui/card_timing.py`）。
            result, _ui_ask = self.dispatch_ui(result, user_key, timed=self.cards_timed(msg),
                                               turn_log=turn_log_id)
            if _ui_ask is not None:
                _ask, _ask_opts, _ask_labels = _ui_ask
            if _ask:
                log.info("bot 举手等用户: %s %s", _ask, _ask_opts or "")
            # `<send-file>` 同一个统一出口剥（App 附件第一期）：标签原地换成「📎 已发到 App：名」/
            # 「⚠️ 没发 名：原因」，发得出去的交给接了 App 的通道推过去。
            result = self.dispatch_send_files(result, user_key)
            # `<react emoji="…"/>`（App 表情回应第二期）同一个出口剥：表情挂到这一轮那条用户消息上。
            result = self.dispatch_react(result, msg)
            # `<display>` 块（2027-01-01）同一个出口剥：各通道显示的、日志、inbox 回执都是去掉标签的那份；
            # 念的那份（块整个删掉）记在 `_speech_alt`，`speak_reply` 按显示文字换回来。
            result = self._split_display(result)
        finally:
            # 还没交出去的那段话（流式 worker 的最后一段通常就是结论）先记下来，再收尾。
            try:
                for _ev, _lines in _text_run.close():
                    await _emit_steps(_ev, _lines)
            except Exception:
                log.debug("收尾记最后一段话失败", exc_info=True)
            # ⚠️ **无论怎么结束，都要把「跑完了」发出去。**
            #    正常路径上 `result` 事件会让状态机自己收尾，但被打断、
            #    抛异常、或者哪个 worker 压根不发 result 的时候就到不了 ——
            #    那时候屏幕会永远停在「还在跑」，而那比不显示更糟。
            try:
                if agent_state.turn_active:
                    # 「摘要」取回复的第一句 —— 不做二次总结（那要再调一次
                    # 模型，为一行状态不值），第一句通常就是结论。
                    _first = (result or "").strip().split("\n")[0].strip()
                    agent_state.end_turn(summary=_first)
                # 举手 ⇒ 「等你回话」。用户下一条消息进来时 `begin_turn` 会清掉
                # （每个 turn 一个新的 AgentState，开头就发一份 wait 为空的快照）。
                if _ask:
                    agent_state.waiting_for = _ask
                    agent_state.wait_options = list(_ask_opts)
                    agent_state.wait_labels = list(_ask_labels)
                    self._open_ask[user_key] = (_ask, list(_ask_opts), list(_ask_labels))
                elif _from_bot and user_key in self._open_ask:
                    # 非回话轮（inbox / 系统事件）自己没举手：把 Chris 还没回答的按钮放回去（只放 App 状态，
                    # 飞书那张按钮卡当时已经发过，不重发）。
                    _oa, _oo, _ol = self._open_ask[user_key]
                    agent_state.waiting_for = _oa
                    agent_state.wait_options = list(_oo)
                    agent_state.wait_labels = list(_ol)
                # ⚠️ 不在下一轮**开头**清：channel 发完正文才来取，而这期间同一个 user_key 的下一轮
                #    （例如别的 bot 的 inbox 回执）可能已经拿到锁开跑 —— 开头一清，按钮卡就被吞了
                #    （2026-10-06 实测：卡片没出来）。改成每轮**结尾**覆盖：有就记、没有就清。
                if _ask and _ask_opts:
                    self._pending_ask[user_key] = (_ask, list(_ask_opts), list(_ask_labels))
                else:
                    self._pending_ask.pop(user_key, None)
                _publish_bot_state()
            except Exception:
                log.debug("收尾发 bot 状态失败", exc_info=True)
            # 底部状态行回到空闲（去掉耗时，ctx / 轮次是这一轮跑完后的值）。
            # 跟上面一样：无论怎么结束都发，停在「⏱ 还在计时」比不显示更糟。
            self.publish_app_status(user_key, busy=False)

            # 这一轮怎么结束的：被「停」打断的单独记 interrupted（原来跟出错混在 error 里）。
            _was_interrupted = user_key in self._interrupted_turns
            self._interrupted_turns.discard(user_key)
            _final_status = ("interrupted" if _was_interrupted
                             else ("done" if result else "error"))
            _final_extra: dict = {}
            try:
                from closecrab.core.app_status import build_app_status as _bas2
                _u = self.get_context_usage(user_key) or {}
                _st = _bas2(_u, busy=False)
                if "usage_pct" in _u:
                    _final_extra["ctx_pct"] = _st["ctx_pct"]
                if _st.get("turns"):
                    _final_extra["turn_no"] = _st["turns"]
                if _st.get("model"):
                    _final_extra["model"] = _st["model"]
                if _st.get("worker") and _st["worker"] != "?":
                    _final_extra["worker"] = _st["worker"]
            except Exception:
                log.debug("收尾取 ctx / 轮次失败", exc_info=True)
            try:
                _turn_store.finish(
                    turn_log_id, status=_final_status,
                    duration=round(asyncio.get_event_loop().time() - _turn_start, 2),
                    ctx_pct=_final_extra.get("ctx_pct"), turn_no=_final_extra.get("turn_no"),
                    worker=_final_extra.get("worker", ""), model=_final_extra.get("model", ""))
            except Exception:
                log.debug("内存步骤收尾失败", exc_info=True)

            # 无论成功/异常/中断，都 finalize log doc
            if log_ref:
                try:
                    final_steps = _sf.cap_steps(steps)
                    final_status = _final_status
                    duration_s = round(
                        asyncio.get_event_loop().time() - _turn_start, 2
                    )
                    # Pull worker usage snapshot. Each worker exposes _usage
                    # differently; normalize to a flat dict of int/float for
                    # firestore. Empty dict if worker hasn't tracked yet.
                    worker_usage: dict = {}
                    raw_usage = getattr(worker, "_usage", None) or {}
                    if isinstance(raw_usage, dict):
                        for k, v in raw_usage.items():
                            if isinstance(v, (int, float)) and not k.startswith("_"):
                                worker_usage[k] = v
                    loop = asyncio.get_event_loop()
                    update_payload = {
                        "assistant": (result or "")[:10000],
                        "status": final_status,
                        "steps": final_steps,
                        "duration_seconds": duration_s,
                        "usage": worker_usage,
                        "worker_type": type(worker).__name__,
                    }
                    # 步骤详情页信息条那几格（2026-12-14，设计稿 ④）：跟 App 底部状态行同一份口径
                    # （`build_app_status`），缺的不写 —— 老读者不受影响，App 那一格不画。
                    update_payload.update(_final_extra)
                    await loop.run_in_executor(
                        None, lambda: log_ref.update(update_payload)
                    )
                    log.info(
                        f"Live log finalized: {log_ref.id} status={final_status} "
                        f"steps={len(final_steps)} dur={duration_s}s "
                        f"usage_keys={list(worker_usage.keys())}"
                    )
                except Exception as e:
                    log.warning(f"Failed to finalize live log: {e}")

                # Mirror turn to local FTS5 session index (fire-and-forget,
                # never block firestore path). Lets `session-grep.py` answer
                # "what did we discuss about X last month" without RPC.
                try:
                    from closecrab.infra.session_search import SessionIndex
                    idx = SessionIndex(self.bot_name)
                    await loop.run_in_executor(
                        None,
                        lambda: idx.index_turn(
                            user_id=msg.user_id,
                            channel=msg.channel_type,
                            # Use original_user_text, not the padded content.
                            # See comment at log_ref.set() above — same
                            # anti-pollution requirement.
                            user_text=original_user_text,
                            assistant_text=(result or ""),
                            log_id=log_ref.id,
                        ),
                    )
                    # S1.2: kick off a background haiku call to score the
                    # turn's info density. Detached task — never awaited,
                    # so a slow LLM never blocks the next turn. The scorer
                    # writes back to the same log_id row when it returns.
                    self._spawn_density_scoring_task(
                        log_id=log_ref.id,
                        user_text=original_user_text,
                        assistant_text=(result or ""),
                    )
                except Exception as e:
                    log.debug(f"Session index write skipped: {e}")
            elif self._db and result:
                # fallback: 如果创建 live doc 失败，走老逻辑
                try:
                    await self._log_conversation(
                        # Same anti-pollution rule: persist user's actual
                        # words, not the S1-recall-padded content.
                        user_message=original_user_text,
                        assistant_response=result,
                        session_id=worker.session_id,
                        source=msg.channel_type,
                        steps=steps,
                    )
                except Exception as e:
                    log.warning(f"Conversation log failed: {e}")

            # 保存 session 映射（无论成功失败都要保存）
            self._save_active_sessions()

            # 更新 context usage 到 registry（供 Control Board 显示）
            try:
                ctx = worker.get_context_usage()
                if ctx and self._db:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, lambda: self._db.collection("registry").document(self.bot_name).set({
                        "context_usage": ctx,
                    }, merge=True))
            except Exception as e:
                log.debug(f"Context usage registry update failed: {e}")

        log.info(
            f"Message handled: user={user_key} "
            f"session={worker.session_id} "
            f"reply_len={len(result)} steps={len(steps)}"
        )

        return result
