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

"""主通道 host：收件箱和多阶段任务协议。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import logging
import random
import re
from datetime import datetime, timezone
from typing import Optional

from ...core.types import UnifiedMessage
from ...core.playback_intent import is_control_reply
from ...core.speech import SPEECH_SUMMARY
from .feishu_cards import (
    _CRAB_FRAMES, _TIP_CHANGE_EVERY, _WITTY_TIPS, _format_progress, _get_progress_throttle, _make_header,
)
from .tasks import (
    _TASK_GC_DELAY_SEC, _TaskState,
)

log = logging.getLogger("closecrab.channels.host")


class InboxMixin:

    @staticmethod
    def _inbox_debounce_key(item: dict) -> Optional[str]:
        """待合并的归到同一个 buffer；直通的返回 None。

        **必须用 build_key 而不是 should_debounce 来区分。** InboundDebouncer 的
        直通分支会先 `self._buffers.pop(key)`，把同 key 下已攒的东西拖出来跟自己
        拼成一批再 flush。对用户消息路径这是对的（都是同类文本，控制指令理应把
        前面攒的一起冲掉）；对 inbox 是错的——一条 phase 消息会把正在攒的独立
        任务卷走合并，V1 协议的顺序语义当场破坏。

        返回 None 走的是另一条路：单条立即 flush，完全不碰 buffer。
        """
        return "inbox" if InboxMixin._should_debounce_inbox(item) else None

    @staticmethod
    def _should_debounce_inbox(item: dict) -> bool:
        """只合并「无 phase 的独立任务」。

        V1 多阶段协议的 kickoff / progress / done 带顺序语义，揉进一个 turn 会
        破坏它；系统命令（一律拒绝）和回执各有短路分支，合并了会走错路。这些一律零延迟直通。
        """
        if item.get("phase"):
            return False
        ins = item.get("instruction") or ""
        if ins.startswith("[system:restart]") or ins.startswith("✅ 任务完成:"):
            return False
        # （发件人叫 chris / chrisya、或以 -voice 结尾的都不再特殊对待：inbox 里没有真人，照 bot 合并。）
        return True

    async def _on_inbox_debounced_flush(self, items: list) -> None:
        """把窗口内累积的独立任务合成一次 turn。

        合并后 agent 一次看到全部，可以自己排优先级、共用一次 cold start；
        原来是 N 次 turn 且被 per-user lock 串行。
        """
        if not items:
            return
        if len(items) == 1:
            await self._on_inbox_message_impl(**items[0])
            return

        log.info(f"INBOX DEBOUNCE flush: merging {len(items)} independent tasks into one turn")
        n = len(items)
        parts = [f"[本轮有 {n} 件任务同时到期，合并在一次处理]"]
        for i, it in enumerate(items, 1):
            parts.append(f"\n【{i}/{n} · 来自 {it.get('from_bot','?')}】\n{it.get('instruction','')}")
        merged = {**items[-1], "instruction": "\n".join(parts)}

        # 先执行再结记录，跟 _execute_task 自己的顺序一致（handle_message 完成
        # 后才 mark_done）。反过来写会在崩溃时留下「已完成，merged into X」的
        # 不实记录，而 X 其实从没跑过。
        #
        # 不必担心这期间被重复投递：firestore_inbox 在派发前就把消息置成
        # processing 了（firestore_inbox.py:231），而重订阅只查 pending。
        await self._on_inbox_message_impl(**merged)

        loop = asyncio.get_running_loop()
        for it in items[:-1]:
            if self._inbox and it.get("record_id"):
                try:
                    await loop.run_in_executor(
                        None, self._inbox.mark_done, it["record_id"],
                        f"merged into {items[-1].get('record_id')}",
                    )
                except Exception as e:
                    log.warning(f"inbox merge mark_done failed: {e}")

    async def _execute_task(self, task_id: str, summary: str, description: str,
                           chat_id: str, id_type: str = "chat_id",
                           inbox_from: str = "", inbox_record_id: str = "",
                           inbox_display: Optional[str] = None):
        """执行飞书任务：发进度卡片 → 调 Claude → 更新任务 → 完成。

        inbox 触发的（`inbox_from` 非空）：收到的指令和最终回复同时扇出到别的通道（App），
        见 `BotCore.broadcast_external`。`inbox_display` 是给别的通道看的那行指令：
        None ＝ 用指令原文；"" ＝ 不显示（多阶段 done 那条已经单独发过汇总，prompt 本身太长）。
        """
        user_key = list(self._user_chats.keys())[-1] if self._user_chats else chat_id
        log.info(f"_execute_task: task={task_id[:8]}, user={user_key}, chat={chat_id}, id_type={id_type}")

        # 如果是 open_id 模式，先发一条消息获取真正的 chat_id
        if id_type == "open_id":
            loop = asyncio.get_running_loop()
            mid = await loop.run_in_executor(
                None, self._send_text, chat_id, f"📋 开始执行任务: {summary}", "open_id"
            )
            if mid:
                # 从 message_id 获取 chat_id（通过 get message API）
                try:
                    from lark_oapi.api.im.v1 import GetMessageRequest
                    req = GetMessageRequest.builder().message_id(mid).build()
                    resp = await loop.run_in_executor(None, self._client.im.v1.message.get, req)
                    if resp.success() and resp.data and resp.data.items:
                        real_chat_id = resp.data.items[0].chat_id
                        if real_chat_id:
                            chat_id = real_chat_id
                            self._user_chats[user_key] = chat_id
                            self._save_user_chats()
                            log.info(f"Resolved open_id to chat_id: {chat_id}")
                except Exception as e:
                    log.warning(f"Failed to resolve chat_id from message: {e}")

        instruction = summary
        if description:
            instruction += f"\n\n{description}"

        # inbox 触发的一轮：收到的指令同时显示到别的通道（App）。2026-12-10 Chris：
        # inbox 消息本身触发一个新 turn，往哪个通道显示只是岔路，谁开着就给谁推。
        # inbox 里没有真人（from 是写入方自填的），一律 human=False。
        _inbox_origin = "inbox"
        if inbox_from:
            shown_instr = instruction if inbox_display is None else inbox_display
            if shown_instr:
                await self._fanout(
                    "incoming", shown_instr, sender=inbox_from, origin=_inbox_origin,
                    human=False, user_key=user_key)

        # 发送进度卡片
        _start_time = asyncio.get_running_loop().time()
        _progress_card_id: list = [None]
        _progress_history: list = []
        # V18: placeholder 必须 sanitize, 否则 done turn 把整个 markdown prompt
        # 当 summary 传进来时, summary[:40] 会截到 `**`/`` ` ``/`\n\n` 中间, 外层
        # `**{...}**` 包裹后飞书 lark_md 因跨行 + 孤儿反引号渲染失败, 全字符裸露.
        _safe_pl = re.sub(r"[`*_#~|<>\\]+", "", summary)
        _safe_pl = re.sub(r"\s+", " ", _safe_pl).strip()
        _pending_action: list = [f"📋 执行任务: {_safe_pl[:40]}"]
        _card_dirty = [True]
        _anim_task: list = [None]

        init_card = self._build_progress_card(
            current_action=_pending_action[0],
            history=[], elapsed=0,
            header_text=_make_header(_CRAB_FRAMES[0], random.randint(0, len(_WITTY_TIPS) - 1)),
            usage=self._core.get_context_usage(user_key) or {},
        )
        _progress_card_id[0] = await self._async_send_card_with_id(chat_id, init_card)

        async def on_progress(text: str):
            """只缓存进度文本，由 _card_update_loop 统一刷新。"""
            _pending_action[0] = _format_progress(text)
            _card_dirty[0] = True

        async def on_log(text: str):
            if self._log_buffer:
                await self._log_buffer.add(text)

        async def reply_fn(text: str):
            await self._send_long(chat_id, text)

        # 统一卡片更新循环（动画 + 进度合并）
        _anim_frame = [0]
        _tip_idx = [random.randint(0, len(_WITTY_TIPS) - 1)]
        _tip_counter = [0]

        async def _card_update_loop_inbox():
            try:
                while True:
                    await asyncio.sleep(_get_progress_throttle())
                    if not _progress_card_id[0]:
                        continue
                    _anim_frame[0] = (_anim_frame[0] + 1) % len(_CRAB_FRAMES)
                    _tip_counter[0] += 1
                    if _tip_counter[0] >= _TIP_CHANGE_EVERY:
                        _tip_counter[0] = 0
                        _tip_idx[0] = random.randint(0, len(_WITTY_TIPS) - 1)
                    now = asyncio.get_running_loop().time()
                    header = _make_header(_CRAB_FRAMES[_anim_frame[0]], _tip_idx[0])
                    current = _pending_action[0]
                    card = self._build_progress_card(
                        current_action=current, history=_progress_history,
                        elapsed=now - _start_time, header_text=header,
                        usage=self._core.get_context_usage(user_key) or {},
                    )
                    if _card_dirty[0]:
                        # V17: skip initial "📋 执行任务:" placeholder — it's already shown
                        # as current_action; appending it to history caused the visible
                        # "duplicate display" bug (current + history[0] both render the
                        # same task summary, second one with markdown bold).
                        is_initial_placeholder = current.startswith("📋 执行任务:")
                        if (not is_initial_placeholder
                                and (not _progress_history or _progress_history[-1] != current)):
                            _progress_history.append(current)
                            if len(_progress_history) > 20:
                                _progress_history[:] = _progress_history[-20:]
                        _card_dirty[0] = False
                    try:
                        # 10s timeout: 飞书 PatchCard API 偶发 hang，没 timeout
                        # 整个 loop 会卡死，elapsed 冻在最后一帧
                        await asyncio.wait_for(
                            self._async_update_card(_progress_card_id[0], card),
                            timeout=10,
                        )
                    except Exception:
                        log.debug("inbox 进度卡刷新失败（下一帧再试）", exc_info=True)
            except asyncio.CancelledError:
                pass

        _anim_task[0] = asyncio.create_task(_card_update_loop_inbox())

        # 构造消息送入 Claude：一律贴 Inbox 来源头（is_inbox_turn 靠它判「只显示不念」）。
        sender_tag = f"Inbox · {inbox_from}" if inbox_from else "Inbox"
        # bot-to-bot 始终文字模式 (无 TTS), 显式贴 [channel: text] 保持对称
        content = f"[channel: text]\n[from: {sender_tag}]\n{instruction}"
        metadata = {
            "chat_id": chat_id,
            "on_progress": on_progress,
            "on_input_needed": self._make_input_callback(chat_id, user_key, is_inbox=bool(inbox_from)),
            "on_log": on_log if self._log_buffer else None,
        }
        msg = UnifiedMessage(
            channel_type="feishu",
            user_id=user_key,
            content=content,
            reply=reply_fn,
            metadata=metadata,
        )

        result = None
        try:
            result = await self._core.handle_message(msg)
        except Exception as e:
            log.error(f"Task execution failed: {e}", exc_info=True)
            result = f"任务执行失败: {e}"
        finally:
            if _anim_task[0]:
                _anim_task[0].cancel()

        # 删除进度卡片（失败 fallback 到 ✅ 完成态，避免 357s 冻屏）
        await self._finalize_progress_card(_progress_card_id[0], log_context="inbox")

        # 提取语音文件/语音总结 + 发送结果
        if is_control_reply(result):
            # 播放口令（「暂停」之类）的回执：只发文字，**绝不进 TTS** ——
            # 新合成的语音会顶掉刚暂停的播放。
            await reply_fn(str(result))
            self._kick_voice_progress(result, user_key, chat_id)
            if inbox_from:
                await self._fanout(
                    "reply", str(result), origin=_inbox_origin, user_key=user_key)
        elif result:
            raw_result = result
            result, voice_file = self._extract_voice_file(result)
            result, voice_text = self._extract_voice_summary(result)
            await reply_fn(result)
            if voice_file:
                asyncio.create_task(self._send_voice_file(chat_id, voice_file))
            # 念不念、念哪段交给 BotCore（2026-12-09 第 3 步）。inbox 轮 BotCore 只显示不念（is_inbox_turn）。
            # inbox 触发的：念完（或没念）再把回复同步到别的通道 —— 播放器收下的由它推 ccr-，
            # 没收下的由 finish_reply 补一条（跟主人私聊那条路同一个规矩，BotCore 一处管）。
            _speech = SPEECH_SUMMARY
            if inbox_from:
                asyncio.create_task(self._core.finish_reply(
                    msg, raw_result, self, shown=result, speech=_speech, origin=_inbox_origin))
            else:
                asyncio.create_task(self._core.speak_reply(msg, raw_result, speech=_speech))
            # inbox / 定时器触发的回复里举手（<ask-user> 带推荐答案）也补按钮卡。
            # 之前只有用户直接发消息、点卡片、后台回报三条路径会补，经理转来的「需拍板」
            # 回复因此一直没有按钮（Chris 2026-12-06：「他怎么不弹出那个选择的按钮？」）。
            await self._send_ask_options_card(chat_id, user_key)

        # Inbox 回执允许 ~8000 字（firestore_inbox.mark_done 还会冸底到 10000）。
        # 以前是 2000，给 MCP 多源调研这种长结果会被切掉 sub-agent 报告末尾。
        result_summary = (result or "已完成")[:8000]

        # Inbox 回执：通知发送者任务已完成
        if inbox_from and inbox_record_id and self._inbox:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, self._inbox.mark_done, inbox_record_id, result_summary
            )
            # 自己给自己发的 inbox（watch-task 的 notify_bot 就是本 bot）不写回执：
            # 回执绕一圈落回自己的收件箱，被渲染成「XXX 回报」卡片，把原文和刚
            # 发出去的回复又贴一遍。发送者就是自己时没有第二个人需要被通知。
            if inbox_from != self._bot_name:
                await loop.run_in_executor(
                    None, self._inbox.send_to, inbox_from,
                    f"✅ 任务完成: {summary}\n结果: {result_summary}",
                    f"{task_id}-receipt" if task_id else "",
                )

        log.info(f"Task {task_id[:8]} completed: {summary[:60]}")

        # 跟 _handle_message_async 末尾同一件事：回复发出后消费自重启 marker。
        #
        # 为什么要在这儿也来一遍：2026-09-12 我在一个 watch-task 触发的 turn 里
        # 调了 self-restart.py，脚本回「本轮回复发出后会走 exit-42 干净重启」，
        # 然后什么都没发生 —— 修好的代码一直没上生产，下一轮 watch 报回来的还是
        # 旧行为，看上去像「修复无效」。
        #
        # 真因是这个检测只挂在人类消息那条路上（_handle_message_async）。
        # inbox / watch-task / cron 触发的 turn 全走 _execute_task，碰不到它，
        # marker 就静静躺在盘上等下一条人类消息。**不是失败，是根本没被调用**，
        # 所以日志里连一行警告都没有。
        await self._check_self_restart(user_key, chat_id)

    async def _fanout(self, kind: str, text: str, **kw) -> None:
        """inbox 回合里「往这边显示」的同时，扇出到会话挂着的其他通道（App）。

        扇出本身在 `BotCore.broadcast_external` 一处（谁开着推给谁，飞书 / Discord / LiveKit 对等），
        这里只是个不许失败的薄壳：显示岔路出错不能把 inbox 处理带崩。
        """
        fn = getattr(self._core, "broadcast_external", None)
        if fn is None:
            return
        try:
            await fn(kind, text, self, **kw)
        except Exception as e:  # noqa: BLE001
            log.warning(f"inbox {kind} 同步到其他通道失败（不影响处理）: {e}")

    async def _on_inbox_notify(self, from_bot: str, text: str, record_id: str, *, to: str = "",
                               id_type: str = "", card: bool = False, plain: bool = False) -> None:
        """「只通知、不触发 turn」的消息（`scripts/feishu-notify.py` 交过来的，2026-12-10）。

        Chris 12-10：后台 agent 用 feishu-notify 发的进度，CC App 里没有。现在脚本先交给在跑的 bot：
        这里**照脚本原样**发飞书（同一个收件人、同一套文字 / 卡片 —— `feishu_notify.send_text`，脚本直发也是它），
        再以 notice 扇给会话挂着的其他通道（App 里 `ccn-` 左侧收件箱气泡）。
        **不跑 LLM、不进 `_on_inbox_message`、不占 per-user lock、不进防抖。**
        """
        from ...infra import feishu_notify
        loop = asyncio.get_running_loop()
        text = (text or "").strip()
        result = "notified"
        if text and to:
            try:
                err = await loop.run_in_executor(
                    None, lambda: feishu_notify.send_text(self._client, to, id_type or feishu_notify.id_type_of(to),
                                                          text, card=card, plain=plain))
            except Exception as e:  # noqa: BLE001
                err = str(e)
            if err:
                log.warning(f"notify 发飞书失败（App 照样显示）: {err}")
                result = f"feishu failed: {err}"
        if text:
            await self._fanout("notice", text, sender=from_bot, origin="inbox")
        if self._inbox:
            await loop.run_in_executor(None, self._inbox.mark_done, record_id, result)

    async def _on_inbox_message(
        self,
        from_bot: str,
        instruction: str,
        record_id: str,
        task_id: str = "",
        task_name: str = "",
        phase: str = "",
        phase_seq: int = 0,
        phase_label: str = "",
        parent_task_id: str = "",
    ):
        """Inbox 入口：独立任务先过防抖合并，其余直通。

        真正的处理逻辑在 `_on_inbox_message_impl`。这层只负责判断该不该攒一下。
        """
        item = {
            "from_bot": from_bot, "instruction": instruction, "record_id": record_id,
            "task_id": task_id, "task_name": task_name, "phase": phase,
            "phase_seq": phase_seq, "phase_label": phase_label,
            "parent_task_id": parent_task_id,
        }
        await self._inbox_debouncer.enqueue(item)

    async def _on_inbox_message_impl(
        self,
        from_bot: str,
        instruction: str,
        record_id: str,
        task_id: str = "",
        task_name: str = "",
        phase: str = "",
        phase_seq: int = 0,
        phase_label: str = "",
        parent_task_id: str = "",
    ):
        """处理 inbox 收到的消息.

        路由优先级:
        1. 系统命令 ([system:restart]) 一律拒绝 —— inbox 的 from 是写入方自填的，
           不能凭它重启进程（同机重启走 scripts/self-restart.py --bot）
        2. 老式回执 (✅ 任务完成:) 短路 — 向后兼容老 receipt 协议
        3. 有 phase 字段 -> 走多阶段任务协议 V1 (kickoff/progress/done)
        4. 无 phase 字段 -> 老 fallback (单条消息当独立任务执行)
        """
        log.info(
            f"Processing inbox message from {from_bot} "
            f"phase={phase or 'none'} task_id={task_id}: {instruction[:60]}"
        )
        # V22: 任何 inbox 消息都是 fleet 还活着的证据, 刷全局 activity 时间
        self._last_inbox_activity_at = datetime.now(timezone.utc)
        loop = asyncio.get_running_loop()

        # 经 inbox 的重启指令一律拒绝（2027-01-01 起）：inbox 的 from 由写入方
        # 自填，任何能写 messages 集合的进程都能借它重启别的 bot。不执行、不交给模型。
        if instruction.startswith("[system:restart]"):
            log.warning(
                f"Rejected inbox restart command from {from_bot!r} "
                f"(record {record_id}): restart via inbox is disabled"
            )
            if self._inbox:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id,
                    "❌ rejected: restart via inbox is disabled",
                )
            return

        # 回执消息：展示给用户，但不再执行（防止乒乓循环）
        if instruction.startswith("✅ 任务完成:"):
            log.info(f"Receipt from {from_bot}: {instruction[:80]}")
            if self._inbox:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id, "receipt acknowledged"
                )
            # 通知用户
            chat_id = next(reversed(self._user_chats.values()), "")
            if chat_id:
                await self._send_long(chat_id, f"📬 **{from_bot}** 回报：\n{instruction}")
            await self._fanout(
                "notice", f"📬 {from_bot} 回报：{instruction}", sender=from_bot)
            return

        # 多阶段任务协议 V1 分流
        if phase == "kickoff":
            await self._handle_task_kickoff(
                from_bot, task_id, task_name, instruction, record_id
            )
            return
        if phase == "progress":
            await self._handle_task_progress(
                from_bot, task_id, phase_seq, phase_label, instruction, record_id
            )
            return
        if phase == "done":
            await self._handle_task_done(
                from_bot, task_id, phase_seq, phase_label, instruction, record_id
            )
            return

        # Fallback: 无 phase -> 老行为, 单条消息当独立任务
        chat_id = next(reversed(self._user_chats.values()), "")

        # inbox 不能急停（2027-01-01 起，任何发件人都不行）：from 是写入方自填的。
        # 真人急停直接在飞书 / Discord / App 里说。

        if not chat_id:
            log.warning(f"No user chat for inbox task, skipping")
            if self._inbox:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id, "❌ 无可用的用户会话"
                )
            return

        # inbox 的 from 是写入方自填的，发件人叫 chris / chrisya 也不当真人：
        # 不再合成「主人私聊」事件，一律按 bot 派来的活处理（is_inbox_turn，只显示不念）。
        await self._execute_task(
            task_id=task_id, summary=instruction, description="",
            chat_id=chat_id, id_type="chat_id",
            inbox_from=from_bot,
            inbox_record_id=record_id,
        )

    # ===================================================================
    # 多阶段任务协议 V1 — 3 个 phase handler + helpers
    # 详见 docs/inbox-task-protocol.md
    # ===================================================================

    def _resolve_task_chat(self, from_bot: str) -> str:
        """找一个合适的 chat_id 渲染 task timeline.

        策略: 用最近活跃的用户 chat (与老 fallback 一致). V1 不支持
        per-task 独立 channel, 后续可扩展.
        """
        return next(reversed(self._user_chats.values()), "")

    def _build_task_aggregation_markdown(
        self, task: _TaskState,
        done_text: str = "", done_label: str = "",
        kickoff_text: str = "",
    ) -> str:
        """V1.1: task 聚合卡片 markdown (kickoff/progress/done 都更新同一卡片).

        Progress 按 `phase_seq` 排序展示, 乱序到达也能整齐 1, 2, 3...
        done 时加 ✅ 完成区域. progress content > 300 字符截断.
        """
        kickoff_ts = task.kickoff_at.strftime("%H:%M:%S")
        last_ts = task.last_update_at.strftime("%H:%M:%S")
        status_emoji = "✅" if task.status == "done" else "⏳"
        header_line = f"# {status_emoji} {task.task_name or '(unnamed task)'}"

        lines = [
            header_line,
            "",
            f"**来自** `{task.worker_bot}` | **ID** `{task.task_id}` | "
            f"**开始** {kickoff_ts} | **更新** {last_ts}",
            "",
        ]

        # Kickoff text (仅显示, 不污染 progress 时间线)
        if kickoff_text:
            kickoff_short = kickoff_text[:200]
            lines.extend([f"> {kickoff_short}", ""])

        # Progress 时间线 (按 seq 排序)
        if task.progress_buffer:
            lines.append(f"## 进度时间线 (共 {len(task.progress_buffer)} 项)")
            lines.append("")
            for b in task.progress_buffer:
                ts = b["ts"].strftime("%H:%M:%S")
                label = b.get("label") or "(无标签)"
                content = (b.get("content") or "").strip()
                lines.append(f"**✓ {b['seq']}. {label}** _{ts}_")
                if content:
                    # 截断 + blockquote
                    content_short = content[:300]
                    truncated = " ..." if len(content) > 300 else ""
                    for cl in content_short.split("\n")[:5]:
                        lines.append(f"> {cl}")
                    if truncated:
                        lines.append(f"> {truncated}")
                lines.append("")
        else:
            lines.extend(["_(还没有进度)_", ""])

        # Done 区域 (仅 status==done 时显示)
        if task.status == "done":
            lines.append("---")
            lines.append("")
            done_label_text = f" — {done_label}" if done_label else ""
            lines.append(f"## ✅ 完成{done_label_text} _{last_ts}_")
            lines.append("")
            if done_text:
                done_short = done_text[:500]
                truncated = " ..." if len(done_text) > 500 else ""
                lines.append(done_short + truncated)
        else:
            lines.append("_等待更多进度..._")

        return "\n".join(lines)

    async def _send_or_patch_task_card(
        self, task: _TaskState,
        kickoff_text: str = "", done_text: str = "", done_label: str = "",
    ) -> None:
        """V1.1: 发或 patch task 聚合卡片. 失败 fallback 走 _send_long.

        - main_card_id 空 -> _async_send_card_with_id 发新卡, 存 id
        - main_card_id 有 -> _async_update_card patch 卡片
        - 任何失败 -> 用 _send_long 发当前 markdown 当兜底, 至少用户看得到
        """
        if not task.chat_id:
            return  # 没 chat, kickoff handler 已 warn 过
        md = self._build_task_aggregation_markdown(
            task, done_text=done_text, done_label=done_label,
            kickoff_text=kickoff_text,
        )
        card = self._build_reply_card(md)

        if not task.main_card_id:
            # 发新主卡
            try:
                mid = await self._async_send_card_with_id(task.chat_id, card)
                if mid:
                    task.main_card_id = mid
                    return
            except Exception as e:
                log.warning(f"Task aggregation card send failed: {e}")
            # fallback: 至少发个文本不让用户看不见
            try:
                await self._send_long(task.chat_id, md)
            except Exception as e:
                log.warning(f"Task aggregation fallback _send_long failed: {e}")
            return

        # patch 已有主卡
        try:
            await self._async_update_card(task.main_card_id, card)
        except Exception as e:
            log.warning(
                f"Task aggregation card patch failed "
                f"(task={task.task_id}, card={task.main_card_id}): {e}"
            )

    async def _handle_task_kickoff(
        self, from_bot: str, task_id: str, task_name: str,
        kickoff_text: str, record_id: str,
    ):
        """Kickoff: 注册 task, 发聚合主卡片, mark inbox done. 不触发 Claude turn."""
        chat_id = self._resolve_task_chat(from_bot)
        loop = asyncio.get_running_loop()

        if not chat_id:
            log.warning(
                f"Task kickoff {task_id} from {from_bot}: no user chat, "
                f"still register task in memory"
            )

        # V1.1: 先注册 task (拿到 _TaskState 对象), 再发聚合卡 (拿 main_card_id 存进去)
        now = datetime.now(timezone.utc)
        task = _TaskState(
            task_id=task_id,
            task_name=task_name,
            worker_bot=from_bot,
            kickoff_at=now,
            last_update_at=now,
            chat_id=chat_id,
            progress_buffer=[],
            status="active",
        )
        self._task_registry[task_id] = task

        # 发聚合主卡片 — 把 main_card_id 写入 task 供后续 patch
        await self._send_or_patch_task_card(task, kickoff_text=kickoff_text)
        await self._fanout(
            "notice", f"📨 {from_bot} 开始任务「{task_name or task_id}」"
                      + (f"：{kickoff_text[:200]}" if kickoff_text else ""), sender=from_bot)

        if self._inbox:
            await loop.run_in_executor(
                None, self._inbox.mark_done, record_id, "kickoff received"
            )
        # V21: global ticker (channel.start 启动) 扫 _task_registry 找超时任务,
        # 不再 per-task watchdog. last_update_at 字段就是 ticker 的判断依据.
        log.info(
            f"Task kickoff registered: id={task_id} name={task_name!r} "
            f"from={from_bot} chat={chat_id or 'N/A'} "
            f"card={task.main_card_id or 'N/A'}"
        )

    async def _handle_task_progress(
        self, from_bot: str, task_id: str, phase_seq: int,
        phase_label: str, content: str, record_id: str,
    ):
        """Progress: buffer 写入 + 发小消息. 关键: 不触发 Claude turn (省 token)."""
        task = self._task_registry.get(task_id)
        loop = asyncio.get_running_loop()

        if not task:
            # 孤立 progress (jarvis 重启 / 没收到 kickoff). 走 fallback 独立处理.
            log.warning(
                f"Orphan progress task_id={task_id} from {from_bot}, "
                f"fallback to independent task"
            )
            chat_id = self._resolve_task_chat(from_bot)
            if not chat_id:
                if self._inbox:
                    await loop.run_in_executor(
                        None, self._inbox.mark_done, record_id,
                        "❌ orphan progress + 无用户 chat",
                    )
                return
            await self._execute_task(
                task_id=task_id,
                summary=f"[孤立进度 task_id={task_id}] {content}",
                description="",
                chat_id=chat_id, id_type="chat_id",
                inbox_from=from_bot, inbox_record_id=record_id,
            )
            return

        # 写 buffer (相同 seq 后到覆盖先到, 按 seq 排序)
        task.progress_buffer = [
            b for b in task.progress_buffer if b["seq"] != phase_seq
        ]
        task.progress_buffer.append({
            "seq": phase_seq,
            "label": phase_label,
            "content": content,
            "ts": datetime.now(timezone.utc),
        })
        task.progress_buffer.sort(key=lambda b: b["seq"])
        task.last_update_at = datetime.now(timezone.utc)
        # V21: ticker 直接看 last_update_at, 不需要每 progress 都 reset asyncio.Task.

        # V1.1: patch 主聚合卡片 (旁路 BotCore, 不触发 turn)
        # 进度内容按 seq 排序整齐展示, 即使乱序到达
        await self._send_or_patch_task_card(task)
        await self._fanout(
            "notice", f"⏳ {from_bot}「{task.task_name or task_id}」进度 {phase_seq}"
                      + (f" {phase_label}" if phase_label else "")
                      + (f"：{content.strip()[:200]}" if (content or "").strip() else ""), sender=from_bot)

        if self._inbox:
            await loop.run_in_executor(
                None, self._inbox.mark_done, record_id,
                f"progress {phase_seq} buffered",
            )
        log.info(
            f"Task progress buffered: id={task_id} seq={phase_seq} "
            f"label={phase_label!r} buffer_size={len(task.progress_buffer)}"
        )

    async def _handle_task_done(
        self, from_bot: str, task_id: str, phase_seq: int,
        phase_label: str, done_text: str, record_id: str,
    ):
        """Done: 组装完整 prompt, 调 _execute_task 触发 1 次 Claude turn."""
        task = self._task_registry.get(task_id)
        loop = asyncio.get_running_loop()

        if not task:
            # 孤立 done (jarvis 重启 / 没收到 kickoff/progress). 走 fallback.
            log.warning(
                f"Orphan done task_id={task_id} from {from_bot}, "
                f"fallback to independent task"
            )
            chat_id = self._resolve_task_chat(from_bot)
            if not chat_id:
                if self._inbox:
                    await loop.run_in_executor(
                        None, self._inbox.mark_done, record_id,
                        "❌ orphan done + 无用户 chat",
                    )
                return
            await self._execute_task(
                task_id=task_id,
                summary=f"[孤立 done task_id={task_id}] {done_text}",
                description="",
                chat_id=chat_id, id_type="chat_id",
                inbox_from=from_bot, inbox_record_id=record_id,
            )
            return

        task.status = "done"
        task.last_update_at = datetime.now(timezone.utc)
        # V21: ticker 看 status != "active" 就跳过, 不需要单独 cancel watchdog.

        # V19: done 一到立即撤主聚合卡. 不再 patch ✅ 完成区域 (省一次 API call).
        # 理由 (chris 拍板): done summary 内容跟接下来 jarvis 综合分析 reply
        # 高度重叠, 留着主卡是冗余. 视觉: 进度卡 → [done 立即消失] → 螃蟹卡
        # (jarvis 综合中) → reply. jarvis turn 失败也无所谓 — 用户已经在 inbox
        # done 触发的 user prompt 里看到了 done 原文 (作为新 turn 的输入).
        if task.main_card_id:
            try:
                await self._async_delete_message(task.main_card_id)
                log.info(
                    f"Task main card deleted on done (V19): "
                    f"task={task.task_id} card={task.main_card_id}"
                )
            except Exception as e:
                log.warning(
                    f"Task main card delete failed "
                    f"(task={task.task_id}, card={task.main_card_id}): {e}"
                )
            task.main_card_id = None

        prompt = self._assemble_done_prompt(task, done_text, phase_label)
        chat_id = task.chat_id or self._resolve_task_chat(from_bot)
        # 别的通道（App）看一行汇总就够了；下面那轮的 prompt 是整段组装稿，不再当指令显示一遍。
        await self._fanout(
            "notice", f"✅ {from_bot}「{task.task_name or task_id}」完成"
                      + (f" — {phase_label}" if phase_label else "")
                      + (f"：{done_text.strip()[:300]}" if (done_text or "").strip() else ""), sender=from_bot)

        # _execute_task 的 summary 字段就是 prompt body, 直接传组装好的 prompt
        # 这是一个新的螃蟹动画卡 (LLM 处理 turn), 跟聚合卡区分
        await self._execute_task(
            task_id=record_id,  # 用 firestore record_id 做防重 dedup
            summary=prompt,
            description="",
            chat_id=chat_id, id_type="chat_id",
            inbox_from=from_bot, inbox_record_id=record_id,
            inbox_display="",
        )

        # GC: 保留 30 min 供 UI 引用, 然后从 registry 移除
        asyncio.create_task(self._gc_task_state(task_id, delay=_TASK_GC_DELAY_SEC))

    def _assemble_done_prompt(
        self, task: _TaskState, done_text: str, done_label: str,
    ) -> str:
        """组装多阶段任务的总结 prompt 给 Claude."""
        now = datetime.now(timezone.utc)
        lines = [
            f"# 多阶段任务完成 — {task.task_name}",
            "",
            f"由 `{task.worker_bot}` 执行 | task_id=`{task.task_id}`",
            f"开始: {task.kickoff_at.isoformat(timespec='seconds')}",
            f"结束: {now.isoformat(timespec='seconds')}",
            f"完成标签: {done_label or '(unspecified)'}",
            "",
            f"## 过程回顾 (共 {len(task.progress_buffer)} 个阶段)",
            "",
        ]
        for b in task.progress_buffer:
            lines.extend([
                f"### 阶段 {b['seq']}: {b['label'] or '(无标签)'}",
                f"_{b['ts'].isoformat(timespec='seconds')}_",
                "",
                b["content"],
                "",
            ])
        lines.extend([
            "## 最终结论",
            "",
            done_text,
            "",
            "---",
            "请基于以上完整过程给我综合分析与下一步建议。",
        ])
        return "\n".join(lines)

    async def _gc_task_state(self, task_id: str, delay: float):
        """延迟清 _task_registry 条目, 释放内存."""
        try:
            await asyncio.sleep(delay)
            task = self._task_registry.pop(task_id, None)
            if task:
                log.info(
                    f"Task state GCed: id={task_id} name={task.task_name!r}"
                )
        except asyncio.CancelledError:
            pass
