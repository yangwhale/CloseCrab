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

"""主通道 host：计划确认、提问卡片、按钮回调。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import logging
import re
from typing import Optional

from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from ...core.types import UnifiedMessage
from ...core.playback_intent import is_control_reply
from ...core.speech import SPEECH_SUMMARY, SPEECH_VOICE
from .rules import (
    _format_interactive_prompt,
)
from .feishu_cards import (
    _create_feishu_card_envelope, _decode_feishu_card_action, _format_progress, _get_progress_throttle,
)

log = logging.getLogger("closecrab.channels.host")


class InteractiveMixin:

    def _make_input_callback(self, chat_id: str, user_key: str, is_inbox: bool = False):
        """为 inbox/飞书 task 消息创建 on_input_needed 回调。

        is_inbox=True: bot-to-bot 派活，没有真用户在线答 ExitPlanMode/AskUserQuestion。
        走 fast-path 立即返回 sane default，避免 5 min × N control_request 累积
        触发 BotCore 1800s user lock timeout（Round 1 case-3 实测 28 min 死锁）。
        """
        async def on_input_needed(info: dict) -> Optional[str]:
            tool = info.get("tool", "")
            inp = info.get("input", {})
            # Inbox 来源：bot 间派活没有真人能答控制请求，立即 auto-approve
            if is_inbox:
                if tool == "ExitPlanMode":
                    return "approved"
                elif tool == "AskUserQuestion":
                    qs = inp.get("questions", []) or []
                    parts = []
                    for q in qs:
                        opts = q.get("options") or []
                        label = opts[0].get("label", "继续") if opts else "继续"
                        parts.append(label)
                    return "\n".join(parts) if parts else "继续"
                return "继续"
            # inbox 路径没有原始消息的 chat_type 信息，envelope 仅锁定 u+h+e。
            if tool == "ExitPlanMode":
                card = self._build_plan_approval_card(
                    inp.get("plan", ""),
                    expected_user_open_id=user_key,
                    expected_chat_id=chat_id,
                )
                self._last_interactive_card[user_key] = card
                await self._async_send_card(chat_id, card)
            elif tool == "AskUserQuestion":
                card = self._build_ask_question_card(
                    inp,
                    expected_user_open_id=user_key,
                    expected_chat_id=chat_id,
                )
                self._last_interactive_card[user_key] = card
                await self._async_send_card(chat_id, card)
            else:
                prompt_text = _format_interactive_prompt(info)
                await self._async_send_text(chat_id, prompt_text)
            future = asyncio.get_running_loop().create_future()
            self._pending_input[user_key] = future
            try:
                return await asyncio.wait_for(future, timeout=300)
            except asyncio.TimeoutError:
                await self._async_send_text(chat_id, "⏰ 等待回复超时（5 分钟），自动继续。")
                return "继续"
            except asyncio.CancelledError:
                # 等的 future 被取消（/stop、新消息顶掉）＝ 没有回答，返回 None；
                # 当前任务自己被取消（worker 关停）必须往上抛，不能吞成「没回答」接着跑
                if getattr(asyncio.current_task(), "cancelling", lambda: 0)():
                    raise
                return None
            finally:
                self._pending_input.pop(user_key, None)
                self._last_interactive_card.pop(user_key, None)
        return on_input_needed

    def _on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        """卡片回调事件（在 SDK 线程中执行）。

        处理按钮点击：
        - 有 pending_input 时：直接 resolve future（ExitPlanMode / AskUserQuestion 流程）
        - 无 pending_input 时：把按钮答案当作新用户消息路由到 bot core

        Envelope 校验：所有新卡片用 _create_feishu_card_envelope 包装，回调时
        用 _decode_feishu_card_action 校验发起人、会话、过期时间。校验失败
        立即用 toast 拒绝，不路由消息。legacy 卡片向后兼容（旧 worker 启动
        时已发出的卡片可能没 envelope）。
        """
        try:
            action = data.event.action
            value = action.value or {}
            operator = data.event.operator
            open_id = operator.open_id if operator else ""
            context = data.event.context
            chat_id = context.open_chat_id if context else ""

            decoded = _decode_feishu_card_action(
                value,
                operator_open_id=open_id,
                chat_id=chat_id,
            )

            if decoded["kind"] == "invalid":
                reason = decoded.get("reason", "malformed")
                toast_map = {
                    "stale": "卡片已过期，请重新触发",
                    "wrong_user": "只有原始发起人可以操作此卡片",
                    "wrong_conversation": "此卡片不能在当前会话使用",
                    "malformed": "卡片数据异常，请重试",
                }
                msg = toast_map.get(reason, "卡片不可用")
                log.warning(
                    f"Card action rejected: reason={reason} from={open_id} "
                    f"chat={chat_id} value_keys={list(value.keys())}"
                )
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "error", "content": msg}}
                )

            action_type = decoded.get("action", "") or ""
            answer_payload = decoded.get("answer")
            log.info(
                f"Card action: {action_type} from {open_id} "
                f"kind={decoded['kind']} chat={chat_id}"
            )

            if action_type in ("approve_plan", "reject_plan", "ask_answer"):
                user_key = open_id
                # legacy 模式 answer 可能在 value 里；structured 模式从 decoded 拿
                if answer_payload is not None:
                    answer = answer_payload
                else:
                    answer = value.get("answer", "可以了")
                # 整个 pending 检查+路由必须在 event loop 线程执行，避免跨线程竞态
                def _handle_pending(uid=open_id, ukey=user_key, ans=answer):
                    pending = self._pending_input.get(ukey)
                    if pending and not pending.done():
                        pending.set_result(ans)
                        log.info(f"Card action fulfilled pending input: {ans[:80]}")
                    else:
                        self._route_card_answer_as_message(uid, ans)
                        log.info(f"Card action routed as message: {ans[:80]}")
                self._loop.call_soon_threadsafe(_handle_pending)

                # 返回更新后的卡片，保留内容，移除按钮防止重复点击
                if action_type == "approve_plan":
                    result_text = "✅ 已批准，开始执行"
                    template = "green"
                elif action_type == "reject_plan":
                    result_text = "✏️ 已标记需要修改，请回复修改意见"
                    template = "orange"
                else:
                    result_text = f"✅ 已选择：{answer}"
                    template = "green"

                # 从缓存取原卡片 elements，去掉 action 按钮，加结果 note
                cached = self._last_interactive_card.pop(open_id, None)
                self._open_ask_cards.pop(open_id, None)   # 点的就是这张，回调直接改卡，不用再收
                if cached and "elements" in cached:
                    # 保留非 action 的 elements（方案内容、分割线等）
                    kept = [e for e in cached["elements"] if e.get("tag") != "action"]
                    kept.append({
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": result_text}],
                    })
                else:
                    kept = [{
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": result_text}],
                    }]

                return P2CardActionTriggerResponse({
                    "toast": {"type": "info", "content": "收到"},
                    "card": {
                        "type": "raw",
                        "data": {
                            "config": {"wide_screen_mode": True},
                            "header": {
                                "title": {"tag": "plain_text", "content": result_text},
                                "template": template,
                            },
                            "elements": kept,
                        },
                    },
                })

            elif action_type == "switch_session":
                # select_static 选中的值在 action.option 中
                target_sid = action.option or ""
                if target_sid and self._loop:
                    user_key = open_id
                    asyncio.run_coroutine_threadsafe(
                        self._handle_switch_session(user_key, target_sid),
                        self._loop,
                    )
                    return P2CardActionTriggerResponse(
                        {"toast": {"type": "info", "content": f"切换到 {target_sid[:8]}…"}}
                    )

            elif action_type in ("voice_toggle", "voice_pause", "voice_resume", "voice_replay",
                                 "voice_rewind", "voice_forward", "voice_skip"):
                # 2026-12-15（Chris 11:50「飞书那几个按钮做得跟 App 一样，用同样的 API 调同样的接口」）：
                # 卡片是个不会读状态的哑终端 —— 按钮只说「意图 ＋ 这张卡片是哪段」，由 `BotVoiceClient.intent`
                # 按 App 的同一套规则（`playstate.command_for` ＝ App 的 `CCPlaySync.command`）看服务端播放状态
                # 换算成同一条 `cc.playback.*`，再进唯一执行入口 `rpc`。改的是服务端状态，状态一变就广播：
                # 每台 App 跟着走，这张卡片（和别的卡片）也由状态监听刷新，不用这里再拉进度条。
                # voice_pause / voice_resume 是老卡片上那两颗键（不带 fid），翻历史还点得到，照不点名处理。
                fid = (decoded.get("metadata") or {}).get("fid", "") or ""
                ok, msg = self._voice_card_press(action_type, fid)
                if fid:
                    self._kick_voice_card(fid)
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "info" if ok else "warning", "content": msg}}
                )

            return P2CardActionTriggerResponse(
                {"toast": {"type": "info", "content": "收到"}}
            )
        except Exception as e:
            log.error(f"Card action error: {e}", exc_info=True)
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": str(e)}}
            )

    def _route_card_answer_as_message(self, open_id: str, answer: str):
        """将卡片按钮答案作为新用户消息路由到 bot core。"""
        if not self._loop:
            return
        chat_id = self._user_chats.get(open_id)
        if not chat_id:
            log.warning(f"Card answer routing: no chat_id for {open_id}")
            return

        async def _handle():
            _start = asyncio.get_running_loop().time()
            _last_prog = [0.0]
            _prog_history: list = []
            _card_id: list = [None]

            async def _on_progress(text: str):
                now = asyncio.get_running_loop().time()
                if now - _last_prog[0] < _get_progress_throttle():
                    return
                _last_prog[0] = now
                formatted = _format_progress(text)
                card = self._build_progress_card(
                    current_action=formatted,
                    history=_prog_history,
                    elapsed=now - _start,
                    usage=self._core.get_context_usage(open_id) or {},
                )
                if _card_id[0]:
                    try:
                        ok = await self._async_update_card(_card_id[0], card)
                        if ok:
                            _prog_history.append(formatted)
                    except Exception:
                        log.debug("进度卡更新失败，跳过这一帧", exc_info=True)
                        pass  # 更新失败就跳过，不删旧发新
                    return
                # 首次发送
                try:
                    _card_id[0] = await self._async_send_card_with_id(chat_id, card)
                    _prog_history.append(formatted)
                except Exception:
                    log.debug("首次发送进度卡失败，本轮没有进度卡", exc_info=True)

            reply_fn_local = lambda text: self._send_long(chat_id, text)

            metadata = {
                "chat_id": chat_id,
                "on_progress": _on_progress,
                "on_input_needed": self._make_input_callback(chat_id, open_id),
                "on_log": None,
            }
            # 卡片按钮答案跟随用户当前模式, 保持标签对称
            _tag = "voice" if open_id in self._text_voice_mode_users else "text"
            msg = UnifiedMessage(
                channel_type="feishu",
                user_id=open_id,
                content=f"[channel: {_tag}]\n{answer}",
                reply=reply_fn_local,
                metadata=metadata,
            )

            # 发送 progress card
            init_card = self._build_progress_card(
                current_action="🧠 思考中...",
                history=[],
                elapsed=0,
                usage=self._core.get_context_usage(open_id) or {},
            )
            _card_id[0] = await self._async_send_card_with_id(chat_id, init_card)

            try:
                result = await self._core.handle_message(msg)
            except Exception as e:
                log.error(f"Card answer handling error: {e}", exc_info=True)
                if _card_id[0]:
                    try:
                        error_card = self._build_error_card(str(e), "处理卡片选择时发生异常")
                        await self._async_update_card(_card_id[0], error_card)
                    except Exception:
                        log.debug("卡片选择出错后更新错误卡也失败了", exc_info=True)
                return

            # 删除 progress card
            if _card_id[0]:
                try:
                    await self._async_delete_message(_card_id[0])
                except Exception:
                    log.debug("删除进度卡失败", exc_info=True)

            if is_control_reply(result):
                # 播放口令：只发文字，不进 TTS（见 _handle_message_async 同名分支）
                await self._send_long(chat_id, str(result))
                if open_id == self._core.session_key() and chat_id == self._owner_chat(open_id):
                    await self._fanout("reply", str(result), origin="feishu", user_key=open_id)
                self._kick_voice_progress(result, open_id, chat_id)
            elif result:
                raw_result = result
                result, voice_file = self._extract_voice_file(result)
                result, voice_text = self._extract_voice_summary(result)
                await self._send_long(chat_id, result)
                if voice_file:
                    asyncio.create_task(self._send_voice_file(chat_id, voice_file))
                # 语音模式的用户点卡片按钮回答，回复也要整段念出来 —— 跟文字主路径同一条规则。
                # 原来这里只念 <voice-summary>，语音模式下回复里没有这个标签，于是点完按钮就没声音了
                # （Chris 2026-10-06：「为啥不输出音频呢」）。念交给 BotCore（第 3 步）。
                asyncio.create_task(self._core.speak_reply(
                    msg, raw_result,
                    speech=SPEECH_VOICE if open_id in self._text_voice_mode_users else SPEECH_SUMMARY))
                await self._send_ask_options_card(chat_id, open_id)

        asyncio.run_coroutine_threadsafe(_handle(), self._loop)

    def _build_plan_approval_card(
        self,
        plan_content: str = "",
        *,
        expected_user_open_id: Optional[str] = None,
        expected_chat_id: Optional[str] = None,
        expected_chat_type: Optional[str] = None,
    ) -> dict:
        """构建 ExitPlanMode 方案审批卡片，展示方案内容。

        expected_* 用于卡片 envelope 签名（防伪），传入则只有原用户在原会话
        15 分钟内能点。caller 一般传 (user_open_id, chat_id, chat_type)。
        """
        elements = []

        # 方案内容：转换 markdown → lark_md 格式
        if plan_content:
            # # Header → **Header**（lark_md 不支持 # 标题）
            lines = plan_content.split('\n')
            converted = []
            for line in lines:
                m = re.match(r'^(#{1,6})\s+(.+)$', line)
                if m:
                    converted.append(f'**{m.group(2)}**')
                else:
                    converted.append(line)
            md_content = '\n'.join(converted)

            # 截断防止卡片过长，分多个 div（单个 div 限 4500 字符）
            if len(md_content) > 6000:
                md_content = md_content[:6000] + "\n\n…（方案过长，已截断）"
            while md_content:
                chunk_size = min(len(md_content), 4500)
                if chunk_size < len(md_content):
                    split_at = md_content.rfind('\n', 0, chunk_size)
                    if split_at == -1:
                        split_at = chunk_size
                else:
                    split_at = chunk_size
                elements.append({
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": md_content[:split_at]},
                })
                md_content = md_content[split_at:].lstrip('\n')
        else:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": "Claude 的实施方案已准备好，请审批。"},
            })

        approve_value = _create_feishu_card_envelope(
            "approve_plan",
            answer="可以了",
            expected_user_open_id=expected_user_open_id,
            expected_chat_id=expected_chat_id,
            expected_chat_type=expected_chat_type,
        )
        reject_value = _create_feishu_card_envelope(
            "reject_plan",
            answer="__REJECT__",
            expected_user_open_id=expected_user_open_id,
            expected_chat_id=expected_chat_id,
            expected_chat_type=expected_chat_type,
        )

        elements.append({"tag": "hr"})
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "✅ 批准执行"},
                    "type": "primary",
                    "value": approve_value,
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "✏️ 需要修改"},
                    "type": "danger",
                    "value": reject_value,
                },
            ],
        })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "📋 方案已就绪，请审批"},
                "template": "blue",
            },
            "elements": elements,
        }

    def _build_ask_question_card(
        self,
        inp: dict,
        *,
        expected_user_open_id: Optional[str] = None,
        expected_chat_id: Optional[str] = None,
        expected_chat_type: Optional[str] = None,
    ) -> dict:
        """构建 AskUserQuestion 问题卡片。

        expected_* 参数同 _build_plan_approval_card，用于卡片 envelope 签名。
        """
        questions = inp.get("questions", [])
        elements = []

        # 整张卡片是否含多选问题 — 影响底部 hint 文案
        has_multi = any(q.get("multiSelect", False) for q in questions)

        for i, q in enumerate(questions):
            text = q.get("question", "")
            options = q.get("options", [])
            multi = q.get("multiSelect", False)

            # 多选问题在标题加 [多选] 标记，提示用户用文字回复
            title_prefix = "🔢 [多选] " if multi else ""
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**{title_prefix}{text}**"},
            })

            if options:
                if multi:
                    # 多选：不渲染按钮（飞书没有原生 multi-checkbox + 提交 UI 的简洁实现），
                    # 把选项列成带编号的文本，让用户打字回复（host.py 的 `_pending_input` 已承接文字 → pending future）
                    opt_lines = []
                    for j, opt in enumerate(options):
                        label = opt.get("label", "")
                        desc = opt.get("description", "")
                        line = f"`{j+1}.` **{label}**"
                        if desc:
                            line += f" — {desc}"
                        opt_lines.append(line)
                    elements.append({
                        "tag": "div",
                        "text": {"tag": "lark_md", "content": "\n".join(opt_lines)},
                    })
                else:
                    # 单选：保留按钮 UI（点一个就 resolve future）
                    actions = []
                    for j, opt in enumerate(options):
                        label = opt.get("label", "")
                        desc = opt.get("description", "")
                        btn_text = f"{j+1}. {label}"
                        actions.append({
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": btn_text[:20]},
                            "type": "default",
                            "value": _create_feishu_card_envelope(
                                "ask_answer",
                                answer=label,
                                expected_user_open_id=expected_user_open_id,
                                expected_chat_id=expected_chat_id,
                                expected_chat_type=expected_chat_type,
                            ),
                        })
                    elements.append({"tag": "action", "actions": actions})

        elements.append({"tag": "hr"})
        hint = (
            "多选题请用文字回复，例如：`1,3,4` 或 `A、C、D` 或 `第一个和第三个`"
            if has_multi
            else "点击按钮或直接回复文字"
        )
        elements.append({
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": hint},
            ],
        })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "❓ Claude 想确认一下"},
                "template": "orange",
            },
            "elements": elements,
        }

    async def _send_ask_options_card(self, chat_id: str, user_key: str) -> None:
        """bot 举手且带了推荐答案 ⇒ 正文发完之后补一张带按钮的卡。

        Chris 2026-10-06：「app 上那个选 A/B/C/D 回复的，飞书上也加一个，顺道的事。」
        点按钮走现成的 `ask_answer` 回调（`_on_card_action`）：把**完整答案**当作这个用户的新消息
        交给 bot，卡片收起按钮、标「✅ 已选择：…」。按钮上写短的按钮字，完整答案列在卡片正文里。
        """
        if not chat_id or self._core is None:
            return
        # A2UI 卡片（`<ask-form>` / `<confirm-action>` / `<ui-card>`）飞书不补文字版（Chris 12-29 18:31：
        # 飞书渲染不了这些卡，只收正文；卡片只在 App 上，见 closecrab/ui/）。
        try:
            pending = self._core.pop_pending_ask(user_key)
        except Exception:
            log.debug("取推荐答案失败", exc_info=True)
            return
        if not pending:
            return
        summary, options, labels = pending
        log.info("推荐答案按钮卡 → %s：%s %s", chat_id[-8:], summary, labels or options)
        lines = []
        actions = []
        for i, full in enumerate(options):
            label = (labels[i] if i < len(labels) else "") or full
            lines.append(f"{i + 1}. **{label}**" + (f" — {full}" if full != label else ""))
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": f"{i + 1}. {label}"[:20]},
                "type": "primary" if i == 0 else "default",
                "value": _create_feishu_card_envelope(
                    "ask_answer",
                    answer=full,
                    expected_user_open_id=user_key,
                    expected_chat_id=chat_id,
                    # 默认有效期太短：人常常过半小时才回来点（2026-10-06 点的时候已「卡片已过期」）。
                    # 给一天 —— 过时的选择题由 bot 自己判断（回答原样作为新消息进来，bot 看得懂上下文）。
                    expires_in_ms=24 * 3600 * 1000,
                ),
            })
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"❓ {summary}"[:60]},
                "template": "orange",
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
                {"tag": "action", "actions": actions},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": "点按钮回答，或者直接回复文字"}]},
            ],
        }
        # 点完之后 `_on_card_action` 从这里取原卡片，去掉按钮、加「已选择」。
        self._last_interactive_card[user_key] = card
        try:
            mid = await self._async_send_card_with_id(chat_id, card)
        except Exception as e:
            log.warning(f"推荐答案按钮卡发送失败: {e}")
            return
        if mid:
            # 记下来：用户从别处（app 按钮 / 通知 / 直接打字）回答了，这张卡也要收起按钮（`_close_ask_card`）。
            self._open_ask_cards[user_key] = (mid, card)

    async def _close_ask_card(self, user_key: str, content) -> None:
        """用户已经开口了（任何渠道）⇒ 把还挂着的推荐答案卡收起按钮、标上回了什么。

        Chris 2026-10-06：「我在手机 app 上点了回答之后，飞书这边的按钮会消失吗？」—— 原来不会，
        卡片一直挂着两颗能点的按钮，像是还在等。点卡片本身的按钮由 `_on_card_action` 收起；
        这里管的是**从别处回答**：app 快捷回复、通知按钮、直接打字/说话（都会走到 `_handle_message_async`）。
        """
        entry = self._open_ask_cards.pop(user_key, None)
        if not entry:
            return
        mid, card = entry
        self._last_interactive_card.pop(user_key, None)
        text = content if isinstance(content, str) else ""
        # 去掉 channel / 时间 / 来源那几行方括号头，只留用户说的话。
        said = " ".join(ln.strip() for ln in text.splitlines()
                        if ln.strip() and not ln.strip().startswith("[")).strip()
        note = f"✅ 已回复：{said[:40]}" if said else "✅ 已回复"
        kept = [e for e in card.get("elements", []) if e.get("tag") not in ("action", "note")]
        kept.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
        done = dict(card, elements=kept,
                    header={"title": card["header"]["title"], "template": "green"})
        try:
            await self._async_update_card(mid, done)
        except Exception as e:
            log.debug(f"收起推荐答案卡失败: {e}")
