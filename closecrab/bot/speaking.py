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

"""BotCore 的语音出口（念回复、念提示）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import logging
from typing import Optional

from ..core.types import UnifiedMessage

from .lecture import _HeldCard, _SegPlan

log = logging.getLogger("closecrab.core.bot")


class SpeakingMixin:
    # ── 说话（2026-12-09 App 解耦第 3 步：从飞书通道挪到 BotCore）────────────
    #
    # 念不念、念哪段，看消息上的「语音模式」标记 `metadata["speech"]`（见 core/speech.py）。
    # 念就调 Voice Client（`get_client().say_route / say`）。通道不再直接调 Voice Client：
    # 念了之后 BotCore 告诉每个通道「这段 fid 在播」（`Channel.on_bot_speech`），
    # 通道自己决定要不要画点什么（飞书：播放控制卡片 + 进度卡片）。

    async def speak_reply(self, msg: UnifiedMessage, result: str, *,
                          speech: Optional[str] = None) -> str:
        """一轮回复显示完之后调：按 `msg.metadata["speech"]` 决定念不念、念哪段。

        `speech` 给了就用它、不看 metadata —— 给那些「回复要念、但这一轮原来没有中间播报」
        的路（飞书 inbox 派活、卡片按钮答案、后台回报）：标记挂到 metadata 上会顺带装上中间播报。
        返回哪条路收下了（``"player"`` / ``"zello"`` / ``""``），见 `speak_text`。
        通道显示完回复再调它（飞书：回复卡片 patch 完之后），声音和画面的先后照旧。

        这一轮有讲课分段计划（`dispatch_ui` 按 show 卡切的）且整段念：每段各自交给播放器（`_speak_segments`）。
        """
        from ..core.speech import SPEECH_VOICE, is_inbox_turn, pick_reply_display, pick_reply_speech
        plan = self._take_held_cards(msg.user_id)
        mode = speech if speech is not None else msg.metadata.get("speech")
        # 别的 bot 经收件箱派来的这一轮：最终回复只显示、不念（Chris 2027-01-01 13:03 —— 满屏提交号、
        # 文件名、类名念出来没法听）。返回 "" ⇒ 调用方照「没进播放器」把文字发出去（`finish_reply` 扇给 App 一行
        # `ccm-`，影子 source=inbox、spoken=false）。发件人叫 chris、以 -voice 结尾的也照 bot 算，见 `is_inbox_turn`。
        if is_inbox_turn(msg):
            log.info("收件箱触发的这一轮：回复只显示不念（%d 字）", len(result or ""))
            if plan is not None:
                self._release_cards(plan.cards, "收件箱轮不念")
            return ""
        if plan is not None:
            if mode == SPEECH_VOICE:
                try:
                    route = await self._speak_segments(msg, plan, mode)
                except Exception:  # noqa: BLE001
                    log.warning("讲课分段失败，退回整段念", exc_info=True)
                    route = None
                if route is not None:
                    return route
            self._release_cards(plan.cards, "这一轮不分段")
        # `<display>` 块（2027-01-01）：统一出口已经把标签剥掉、念的那份另记着（`_split_display`），这里换回来。
        text = pick_reply_speech(self._speech_source(result or ""), mode)
        if not text:
            return ""
        # 显示和念分两份（Chris 12-21 22:34：语音模式回复里的代码块 App 里一行都没有）：
        # 念的照旧过滤，推 App 的是跟飞书卡片同一份的完整回复，见 `pick_reply_display`。
        display = pick_reply_display(result or "", mode) or None
        return await self.speak_text(text, user_key=msg.user_id, msg=msg, display=display)

    @staticmethod
    def _clean_segment(raw: str, hide_ids=()) -> str:  # noqa: ANN001
        """一段原文过一遍 `_handle_message_locked` 在 `dispatch_ui` 之后对整条回复做的剥离（`<send-file>` → 提示行、
        `<react>`）。这里只取文字，不再发文件、不再挂表情（整条回复那一遍已经做过）。
        `hide_ids`：`show` 卡片引用的 att id，成功时不印「📎 已发到 App：…」，校验失败仍保留「⚠️ 没发 …」。"""
        from ..core import reactions
        from ..core.send_file import parse
        try:
            t = parse(raw or "", hide_ids=hide_ids).text
        except Exception:  # noqa: BLE001
            log.debug("解析 <send-file> 失败，只剥标签", exc_info=True)
            from ..core.send_file import strip
            t = strip(raw or "")
        return reactions.strip(t)

    async def _speak_segments(self, msg: UnifiedMessage, plan: "_SegPlan", mode: str) -> Optional[str]:
        """讲课投屏分段（`closecrab/ui/card_timing.py`）：每段一个 fid，各自交给播放器（马上开始合成，后面的段在前面播的
        时候就合成好），文字先不推；登记一条 `Chain`，播放器每段结束时按顺序放出「下一节的卡 ＋ 这一节的文字」。
        一张卡 ＝ 一节的开头（第一张卡之前是前言段，不带卡）；每节的 TTS 合成完，录音挂进这一节的卡（`_HeldCard.attach_audio`）。

        返回 ``"player"``；播放器没收下第一段（没有语音出口）返回 None —— 调用方退回整段念、卡片走老路。"""
        from ..core.speech import keep_tagged_paragraphs_for_tts, pick_reply_display, pick_reply_speech
        from ..core.display_tags import DisplayFilter
        from ..core.line_ids import new_line_body
        from closecrab.ui import card_timing
        # 1) 段 → (念的, 显示的)；没字可念的段（例如整段是代码块）文字并进前一段（没有前一段就并进后一段）
        #    段是 `dispatch_ui` 按卡切的原文，`<display>` 标签还在，而且开闭可能落在两段里 —— 用流式过滤器按顺序过。
        steps: list = []                     # ("seg", 念, 显示, fid) / ("card", _HeldCard)
        carry = ""
        f_speak, f_show = DisplayFilter(False), DisplayFilter(True)
        last_text = max((k for k, it in enumerate(plan.items) if not isinstance(it, _HeldCard)), default=-1)
        for k, it in enumerate(plan.items):
            if isinstance(it, _HeldCard):
                steps.append(("card", it))
                continue
            raw_sp, raw_dp = f_speak.feed(it or ""), f_show.feed(it or "")
            if k == last_text:
                raw_sp, raw_dp = raw_sp + f_speak.flush(), raw_dp + f_show.flush()
            t = self._clean_segment(raw_dp, hide_ids=plan.card_atts)
            if not t.strip():
                continue
            t_sp = self._clean_segment(raw_sp, hide_ids=plan.card_atts)
            sp = keep_tagged_paragraphs_for_tts(pick_reply_speech(t_sp, mode) or "") if t_sp.strip() else ""
            dp = pick_reply_display(t, mode) or sp
            if not sp.strip():
                prev = next((i for i in range(len(steps) - 1, -1, -1) if steps[i][0] == "seg"), None)
                if prev is not None:
                    k, s0, d0, f0 = steps[prev]
                    steps[prev] = (k, s0, (d0 + "\n\n" + dp).strip(), f0)
                else:
                    carry = (carry + "\n\n" + dp).strip()
                continue
            if carry:
                dp, carry = (carry + "\n\n" + dp).strip(), ""
            steps.append(("seg", sp, dp, new_line_body()))
        segs = [x for x in steps if x[0] == "seg"]
        if not segs:
            return None
        turn_log = str((msg.metadata.get("turn_log") if msg is not None else "") or "")
        from .voice_client import get_client
        vc = get_client()

        unspoken: set = set()                # 没进播放器的段（文字照样按顺序出，影子 spoken=false）

        def _text_emit(fid: str, dp: str):  # noqa: ANN202
            def go() -> None:
                from ..voice import livekit_out
                livekit_out.publish_reply_text(dp, fid, log=turn_log, queued=True, spoken=fid not in unspoken)
            return go

        chain = card_timing.bind([
            card_timing.Step(emit=_text_emit(x[3], x[2]), fid=x[3], label=f"段 {x[3]}") if x[0] == "seg"
            else card_timing.Step(emit=(lambda c=x[1]: (setattr(c, "done", True), c.push(now=True))),
                                  label=f"卡 {x[1].sid}")
            for x in steps])
        # 卡 ＝ 这一节的开头：紧跟在卡后面的那一段就是这一节的讲解；建卡阶段即把 `stage{deck,fid,idx,total,...}`
        # 绑定到每张 show 卡（不等 TTS 合成完），并登记音频回调。交给播放器之前登记，合成再快也接得住。
        audio_fids = []
        total_cards = sum(1 for x in steps if x[0] == "card")
        card_idx = 0
        for i, x in enumerate(steps):
            if x[0] != "card":
                continue
            card_idx += 1
            c = x[1]
            fid_k = steps[i + 1][3] if (i + 1 < len(steps) and steps[i + 1][0] == "seg") else ""
            if c.store is not None:
                try:
                    e = c.store.get(c.sid)
                    if e is not None:
                        from closecrab.ui import cards as ui_cards
                        stage = ui_cards.show_stage_payload(
                            ui_cards.UICard.from_dict(e.spec),
                            deck=turn_log, fid=fid_k, idx=card_idx, total=total_cards,
                        )
                        if stage:
                            c.store.set_stage(c.sid, stage)
                except Exception:  # noqa: BLE001
                    log.debug("绑定 show 卡 stage 元数据失败 %s", c.sid, exc_info=True)
            if fid_k:
                card_timing.want_audio(fid_k, lambda pcm, c=c, f=fid_k: c.attach_audio(f, pcm))
                audio_fids.append(fid_k)
        # 前言段是空的（第一节就是卡）：卡先推出去，再开始讲
        card_timing.lead(chain)
        # 2) 交给播放器：第一段不进播放器 ⇒ 整个退回老路
        for n, (_k, sp, dp, fid) in enumerate(segs):
            try:
                route = vc.say_route(sp, fid=fid, zello_fallback=False, turn_log=turn_log, display=dp,
                                     publish_text=False, feishu_card=(n == 0))
            except Exception:  # noqa: BLE001
                log.debug("say_route 失败", exc_info=True)
                route = ""
            if route != "player":
                if n == 0:
                    card_timing.cancel(chain)
                    card_timing.drop_audio(audio_fids)
                    return None
                unspoken.add(fid)
                card_timing.finish(fid, "没进播放器")      # 文字照样按顺序出，只是没声音
        log.info("讲课分段：%d 段、%d 张卡，fid=%s", len(segs), len(plan.cards), [x[3] for x in segs])
        card_timing.start(chain)
        # 3) 告诉各通道「这段在播」：同一条回复只报一次（飞书只挂一张播放控制卡）
        live = False
        try:
            from ..core.speech import heard_live
            ls = vc.live_listeners()
            live = heard_live(streaming=True, zello_took=False, discord_connected=bool(ls.get("discord")),
                              livekit_listener=bool(ls.get("livekit")))
        except Exception:  # noqa: BLE001
            log.debug("判断语音听众失败，按没人听处理", exc_info=True)
        spoken = "\n\n".join(x[1] for x in segs)
        for ch in list(self._channels):
            try:
                await ch.on_bot_speech(msg.user_id, spoken, fid=segs[0][3], heard_live=live, msg=msg)
            except Exception:  # noqa: BLE001
                log.exception("通知通道「这段在播」失败: %s", type(ch).__name__)
        return "player"

    async def speak_text(self, text: str, *, user_key: str = "",
                         msg: Optional[UnifiedMessage] = None,
                         display: Optional[str] = None) -> str:
        """念一段（正式回复那一档：带 fid，落盘可重播、上进度条、推 App）。

        原来是飞书的 `_send_voice_summary` 前半段，一个字没改：先滤（只念带情绪标签的段落，
        漏标签的补 [casually]）→ 新 fid → `say_route` → 判有没有真人在流式听 →
        告诉各通道「这段在播」。返回哪条路收下了：``"player"``（统一播放器，App 的回复
        文字和整段音频也由它推）/ ``"zello"`` / ``""``（一个出口都不在线）。

        `display`：推 App 聊天框 / 影子行的那份文字（完整回复，含代码块 / 表格）。
        不给就跟原来一样用念的那份（过滤后的）—— 提示、后台回报这些本来就只有一份。
        """
        from ..core.speech import heard_live, keep_tagged_paragraphs_for_tts
        from ..core.display_tags import drop_blocks
        text = keep_tagged_paragraphs_for_tts(drop_blocks(text or ""))
        if not text or not text.strip():
            return ""
        from ..core.line_ids import new_line_body
        fid = new_line_body()  # 这次播报的 buffer 标识 (落盘 + 重播)；毫秒 ＋ 随机，同一毫秒两段不撞（S1）
        # 这段回复属于哪一轮（`_handle_message_locked` 记在消息上）。不是某一轮的回复
        # （后台子 agent 跑完的回报、提示）就是空串 —— App 认作「不属于任何一轮」，不拿它去猜。
        turn_log = str((msg.metadata.get("turn_log") if msg is not None else "") or "")
        route = ""
        vc = None
        try:
            from .voice_client import get_client
            vc = get_client()
            route = vc.say_route(text, fid=fid, turn_log=turn_log, display=display)
        except Exception:
            log.debug("say_route 失败", exc_info=True)
        streaming = route == "player"
        zello_took = route == "zello"
        if zello_took:
            log.info("Voice summary via Zello (Discord offline, fid=%s)", fid)
        # 「播放器收下了」≠「有人听见了」—— 判据在 `speech.heard_live()` 里。
        discord_on = livekit_listener = False
        if streaming and vc is not None:
            try:
                ls = vc.live_listeners()
                discord_on, livekit_listener = bool(ls.get("discord")), bool(ls.get("livekit"))
            except Exception:
                log.debug("判断语音听众失败，按没人听处理", exc_info=True)
        live = heard_live(streaming=streaming, zello_took=zello_took,
                          discord_connected=discord_on, livekit_listener=livekit_listener)
        for ch in list(self._channels):
            try:
                await ch.on_bot_speech(user_key, text, fid=fid, heard_live=live, msg=msg)
            except Exception:
                log.exception("通知通道「这段在播」失败: %s", type(ch).__name__)
        if not live:
            log.info("Voice summary: 没人在流式听，不再补发飞书语音（user=%s）", user_key[:12])
        return route

    async def _speak_hint(self, msg: UnifiedMessage, text: str) -> None:
        """中间步骤的低优先级播报（开场白、工具提示）。**正式回复在播的时候整条丢掉。**

        Chris 2026-09-22 08:25：
        「长的播报代表他正在忙着；中间那个步骤的语音是为了在闲着的时候
         告诉我他正在干活。所以有语音播报的时候，不需要中间步骤的输出。」

        闸门只此一份，问过了再分给各路（统一播放器 ＋ 通道自己的路，例如飞书那条
        LiveKit broadcast page）—— 复制一份迟早分叉，表现是「有时候挡得住有时候挡不住」。
        无 fid ＝ 只出声那一档：不落盘、不可回放、不占进度条。中间播报原来就不走 Zello 独立路径。
        开场白里的 `<display>` 块不念（`drop_blocks`）。
        """
        from ..core.display_tags import drop_blocks
        text = drop_blocks(text or "")
        if not text or not text.strip():
            return
        try:
            from .voice_client import get_client
            ok, why = get_client().hint_allowed()
        except Exception:
            # 问不到就照原样放行 —— 闸门坏掉不该让中间播报整个哑掉。
            log.debug("问 hint_allowed 失败，中间播报照常放行", exc_info=True)
            ok, why = True, ""
        if not ok:
            log.info("中间播报丢弃（%s）: %s", why, text[:30])
            return
        try:
            from .voice_client import get_client
            get_client().say(text, zello_fallback=False)
        except Exception:
            log.debug("中间播报交给 Voice Client 失败", exc_info=True)
        for ch in list(self._channels):
            try:
                await ch.on_bot_speech(msg.user_id, text, fid="", heard_live=False, msg=msg)
            except Exception:
                log.debug("中间播报通知通道失败: %s", type(ch).__name__, exc_info=True)

    def _voice_hint_callbacks(self, msg: UnifiedMessage):
        """语音模式这一轮的两个中间播报回调：工具提示（同 tool 连发 ≥2 次跳过）、开场白。"""
        last_tool = [None]
        repeat = [0]

        async def on_tool_use(tool_name: str, _tool_input: dict):
            if tool_name == last_tool[0]:
                repeat[0] += 1
                if repeat[0] >= 2:
                    return
            else:
                last_tool[0] = tool_name
                repeat[0] = 0
            try:
                from .tool_voice_phrases import pick_tool_voice_phrase
                phrase = pick_tool_voice_phrase(tool_name)
            except Exception as e:
                log.debug(f"pick_tool_voice_phrase failed: {e}")
                return
            if not phrase:
                return
            log.info(f"text-voice broadcast hint: tool={tool_name} → {phrase!r}")
            await self._speak_hint(msg, phrase)

        async def on_voice_opening_text(text: str):
            # 兜底：中途开场白是「先说一句我在干嘛」，不会有几千字。超长的多半
            # 是混进流里的非回复文本（后台 agent 的报告），念出来就是十几分钟
            # 噪音（2026-11-06：5504 字念了 16 分半）。不念，留给最终回复。
            if len(text) > 2000:
                log.warning(f"text-voice broadcast opening skipped: {len(text)}c "
                            f"too long for an opener: {text[:60]!r}")
                return
            log.info(f"text-voice broadcast opening: {text[:60]!r}")
            await self._speak_hint(msg, text)

        return on_tool_use, on_voice_opening_text
