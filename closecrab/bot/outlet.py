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

"""BotCore 的统一出口：剥标签、卡片、举手、发文件。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
from typing import Any, Optional

from ..core.types import UnifiedMessage

from .lecture import MAX_CARDS_PER_REPLY, _HeldCard, _SegPlan

log = logging.getLogger("closecrab.core.bot")


class OutletMixin:
    #: `<display>` 块「显示的那份 → 念的那份」最多记多少条（`_split_display` / `_speech_source`）
    _SPEECH_ALT_MAX = 32

    def _split_display(self, text: str) -> str:
        """`<display>` 块：返回给各通道显示的那份（去标签留内容），念的那份（块整个删掉）按显示文字记下，
        `speak_reply` → `_speech_source` 换回来。没有标签原样返回。"""
        from ..core.display_tags import has_tags, split
        if not has_tags(text or ""):
            return text
        shown, spoken = split(text)
        from collections import OrderedDict
        alt = getattr(self, "_speech_alt", None)
        if alt is None:
            alt = self._speech_alt = OrderedDict()
        alt[shown] = spoken
        alt.move_to_end(shown)
        while len(alt) > self._SPEECH_ALT_MAX:
            alt.popitem(last=False)
        return shown

    def _speech_source(self, result: str) -> str:
        """显示文字 → 念的原文（去掉 `<display>` 块的那份）；没记过就是它自己。"""
        alt = getattr(self, "_speech_alt", None) or {}
        return alt.get(result, result)

    def dispatch_send_files(self, text: str, user_key: str = "") -> str:
        """剥 `<send-file>`，发得出去的交给接了 App 的通道（`send_files`），返回剥干净的文字。永远不抛。

        挑通道：第一个有 `send_files` 且 `can_send_files()` 为真的（现在只有 LiveKit 通道）。
        一个都没有 ⇒ 提示行改成「没发：这个 bot 没接 App」。拷文件、出缩略图在通道那边异步做，不挡回复。
        """
        try:
            from ..core.send_file import mark_undeliverable, parse
            show_atts = set(self.__dict__.setdefault("_show_card_atts", {}).pop(user_key, None) or ())
            suppressed = set(self.__dict__.setdefault("_suppressed_show_atts", {}).pop(user_key, None) or ())
            parsed = parse(text or "", hide_ids=show_atts, drop_ids=suppressed)
            if not parsed.files:
                return parsed.text if parsed.dropped else text
            ok = parsed.ok_files
            target = None
            for ch in list(getattr(self, "_channels", None) or []):
                can = getattr(ch, "can_send_files", None)
                if callable(can) and getattr(ch, "send_files", None) is not None:
                    try:
                        if can():
                            target = ch
                            break
                    except Exception:  # noqa: BLE001
                        log.debug("问通道 can_send_files 失败，跳过这个通道", exc_info=True)
                        continue
            if ok and target is None:
                parsed = mark_undeliverable(parsed, "这个 bot 没接 App")
            elif ok:
                # 讲课分段里配套的 show 卡（`dispatch_ui` 挂着的 `cc-file://<id>`）：附件先拷进仓库，附件行跟着卡片发
                _plan = self.__dict__.get("_held_cards", {}).get(user_key)
                later = {c.att for c in (_plan.cards if _plan is not None else []) if c.att}
                files = [(f.path, f.caption, f.att_id) for f in ok if not (f.att_id and f.att_id in later)]
                deferred = [(f.path, f.caption, f.att_id) for f in ok if f.att_id and f.att_id in later]
                calls = []
                if files:
                    calls.append(target.send_files(user_key, files))
                if deferred:
                    calls.append(target.send_files(user_key, deferred, defer_line=True))
                for coro in calls:
                    fut = asyncio.ensure_future(coro)
                    fut.add_done_callback(lambda f: f.cancelled() or (f.exception() and log.warning(
                        "<send-file> 推给 App 失败: %s", f.exception())))
            log.info("<send-file>: %d 个，发 %d 个，拒 %s", len(parsed.files), len(parsed.ok_files),
                     [(f.name, f.reason) for f in parsed.files if not f.ok])
            return parsed.text
        except Exception:  # noqa: BLE001
            log.warning("<send-file> 处理失败，只剥标签", exc_info=True)
            from ..core.send_file import strip
            return strip(text or "")

    def dispatch_ui(self, text: str, user_key: str = "", *,
                    timed: bool = False,
                    turn_log: str = "") -> tuple[str, Optional[tuple[str, list[str], list[str]]]]:
        """剥 `<ask-form>` / `<confirm-action>` / `<ui-card>`（`closecrab/ui/`），返回 `(剥干净的文字, 举手覆盖)`。永远不抛。

        - App（有 `push_ui` 的通道，现在只有 LiveKit）：建卡、推 `cc.ui`。卡片内容**不进**正文，所以 TTS 不念。
        - 飞书等没有卡片的端：**只收正文**，卡片标签照旧剥掉，不再补发文字版（Chris 12-29 18:31：飞书渲染不了这些卡）。
          `<ask-user>` 的飞书原生按钮卡不受影响（能降级的单选照旧走它）。
        - 举手覆盖 `(摘要, 完整答案, 按钮字)`：有 `<ask-form>` 就是它的问题（锁屏 / 通知照常提醒「等你回话」）；
          能降级成 `<ask-user>` 的单选带上按钮，不能降级的不带按钮（选项在卡上）。没有表单 ⇒ None。
        - 接了 App 但官方 SDK 没装 / 卡片校验不过 ⇒ 文字版接在正文后面（降级，App 上不丢问题）。
        - `timed=True`（这一轮整段念、开关 `ui_card_sync` 开着）：讲课投屏分段 —— `template: show` 的 `<ui-card>`
          先建卡不推，正文在这些卡的位置切开，连同卡片按顺序挂到 `_held_cards`（`_SegPlan`）；`speak_reply` 把每段
          各自交给播放器（各自一个 fid、一行、一段音频），卡片是它后面那一节的开头：前一段播完、这一节开讲之前推，
          这一节合成完录音挂进卡里（`closecrab/ui/card_timing.py`）。别的 `<ui-card>` 和 `<ask-form>` / `<confirm-action>` 照旧立刻推，不参与切段。
        一条回复里每个 `<ask-form>` / `<confirm-action>` / `<ui-card>` 各出一张卡（每种最多 MAX_CARDS_PER_REPLY 张；
        `<ui-card>` 模板不在白名单的整张丢掉、写日志，不举手）；
        能降级成 `<ask-user>` 的只有第一个简单单选，其余一律出卡片。
        """
        self.__dict__.setdefault("_show_card_atts", {}).pop(user_key, None)
        self.__dict__.setdefault("_suppressed_show_atts", {}).pop(user_key, None)
        try:
            from closecrab.ui.tags import extract_ui_tags
            tags = extract_ui_tags(text or "")
        except Exception:  # noqa: BLE001
            log.warning("卡片标签解析失败，原文照发", exc_info=True)
            return text, None
        if not tags.found:
            return tags.text, None
        out = tags.text
        ask: Optional[tuple[str, list[str], list[str]]] = None
        held: list = []
        show_atts: set[str] = set()
        suppressed_show_atts: set[str] = set()
        try:
            from closecrab.ui import a2ui, ask_form, confirm
            from closecrab.ui.store import get_store
            target = None
            for ch in list(getattr(self, "_channels", None) or []):
                if callable(getattr(ch, "push_ui", None)):
                    target = ch
                    break
            can_card = target is not None and a2ui.available()
            if target is not None and not a2ui.available():
                log.warning("A2UI SDK 不可用（%s），卡片退回文字版", a2ui.import_error())
            for raw in tags.forms[:MAX_CARDS_PER_REPLY]:
                try:
                    form = ask_form.parse(raw)
                except ask_form.FormError as e:
                    log.warning("<ask-form> 写得不对，丢弃: %s", e)
                    continue
                deg = ask_form.degrade_to_ask_user(form) if ask is None else None
                if deg is not None:
                    log.info("<ask-form> 是简单单选，降级成 <ask-user>: %s", form.q)
                    ask = deg
                    continue
                if ask is None:
                    ask = (form.q[:40], [], [])
                if can_card:
                    store = get_store(self.bot_name)
                    sid = store.create_ask_form(form)
                    if not self._push_ui_checked(target, sid, store):
                        out = (out + "\n\n" + ask_form.text_version(form)).strip()
                    log.info("<ask-form> → 卡片 %s（%s）: %s", sid, form.type, form.q)
                elif target is not None:      # 接了 App 但 SDK 不可用：文字版进正文，App 上也看得到
                    out = (out + "\n\n" + ask_form.text_version(form)).strip()
            for raw in tags.confirms[:MAX_CARDS_PER_REPLY]:
                try:
                    spec = confirm.parse(raw, self.bot_name)
                except confirm.ConfirmError as e:
                    log.warning("<confirm-action> 写得不对，丢弃: %s", e)
                    continue
                if can_card:
                    store = get_store(self.bot_name)
                    sid = store.create_confirm(spec)
                    if not self._push_ui_checked(target, sid, store):
                        out = (out + "\n\n" + confirm.text_version(spec)).strip()
                    log.info("<confirm-action> → 确认卡 %s（%s）", sid, spec.kind)
                elif target is not None:
                    out = (out + "\n\n" + confirm.text_version(spec)).strip()
            from closecrab.ui import cards as ui_cards
            hold_ok = timed and callable(getattr(target, "push_ui_now", None))
            media_on = self.lecture_media_enabled()
            parsed_cards: list[tuple[int, Any]] = []
            for i, raw in enumerate(tags.cards):
                try:
                    card = ui_cards.parse(raw)
                except ui_cards.CardError as e:
                    if i < MAX_CARDS_PER_REPLY:
                        log.warning("<ui-card> 不认识或写得不对，整张丢弃: %s", e)
                    continue
                if card.template == "show" and not media_on:
                    for key in ("src", "audio"):
                        ref = str((card.data or {}).get(key) or "")
                        if ref.startswith(ui_cards.CC_FILE_PREFIX):
                            suppressed_show_atts.add(ref[len(ui_cards.CC_FILE_PREFIX):])
                    log.info("多媒体讲课模式已关闭，硬闸拦截 show 卡: %s", (card.data or {}).get("title") or "")
                    continue
                if i < MAX_CARDS_PER_REPLY:
                    parsed_cards.append((i, card))
            show_total = sum(1 for _, c in parsed_cards if c.template == "show")
            show_idx = 0
            for i, card in parsed_cards:
                if card.template == "show":
                    show_idx += 1
                    for key in ("src", "audio"):
                        ref = str((card.data or {}).get(key) or "")
                        if ref.startswith(ui_cards.CC_FILE_PREFIX):
                            show_atts.add(ref[len(ui_cards.CC_FILE_PREFIX):])
                if can_card:
                    store = get_store(self.bot_name)
                    sid = store.create_ui_card(card)
                    if card.template == "show":
                        stage = ui_cards.show_stage_payload(card, deck=turn_log, fid="",
                                                            idx=show_idx, total=show_total)
                        if stage:
                            store.set_stage(sid, stage)
                    hold = hold_ok and card.template == "show" and i < len(tags.card_spans)
                    if not self._push_ui_checked(target, sid, store, hold=hold):
                        out = (out + "\n\n" + ui_cards.text_version(card)).strip()
                        hold = False
                    if hold:
                        src = str((card.data or {}).get("src") or "")
                        att = src[len("cc-file://"):] if src.startswith("cc-file://") else ""
                        held.append((tags.card_spans[i], _HeldCard(sid=sid, att=att, target=target, store=store)))
                    log.info("<ui-card> → 场景卡 %s（%s）%s", sid, card.template, "，讲课分段：等前一段播完再推" if hold else "")
                elif target is not None:
                    out = (out + "\n\n" + ui_cards.text_version(card)).strip()
        except Exception:  # noqa: BLE001
            log.warning("卡片处理失败，只剥标签", exc_info=True)
        if show_atts:
            self.__dict__.setdefault("_show_card_atts", {})[user_key] = show_atts
        if suppressed_show_atts:
            self.__dict__.setdefault("_suppressed_show_atts", {})[user_key] = suppressed_show_atts
        if held:
            try:
                from closecrab.ui.tags import split_at
                segs = split_at(text or "", [sp for sp, _ in held])
                items: list = [segs[0]]
                for (_sp, c), seg in zip(held, segs[1:]):
                    items += [c, seg]
                self._hold_cards(user_key, _SegPlan(items, card_atts=show_atts))
            except Exception:  # noqa: BLE001
                log.warning("讲课分段切段失败，卡片一次推完", exc_info=True)
                self._release_cards([c for _, c in held], "切段失败")
        return out, ask

    def _push_ui_checked(self, target, sid: str, store, *, hold: bool = False) -> bool:  # noqa: ANN001
        """校验快照（官方 a2ui-core，STRICT）后交给通道推。校验不过返回 False（调用方退回文字版）。
        `hold=True`：只校验不推（讲课分段的 show 卡，等前一段播完 `push_ui_now`）。"""
        from closecrab.ui import a2ui
        snap = store.snapshot(sid)
        if snap is None:
            return False
        err = a2ui.validate(snap[0])
        if err:
            log.error("卡片 %s 没通过 A2UI 校验，不推: %s", sid, err)
            return False
        if hold:
            return True
        try:
            target.push_ui(sid)
        except Exception:  # noqa: BLE001
            log.warning("推卡片 %s 失败", sid, exc_info=True)
            return False
        return True

    def dispatch_react(self, text: str, msg: UnifiedMessage) -> str:
        """剥 `<react emoji="…"/>`，第一个白名单里的表情交给每个通道的 `react_to_user`（各自认这条用户消息：
        飞书原消息 / Discord 原消息 / App 那一行），返回剥干净的文字。永远不抛；挂表情异步做，不挡回复。"""
        try:
            from ..core.reactions import parse
            tag = parse(text or "")
            if not tag.raw:
                return tag.text
            if tag.emoji is None:
                log.info("<react> 表情不在白名单，只剥不挂: %s", tag.raw)
                return tag.text
            log.info("<react> %s（这一轮写了 %d 个，只认第一个）", tag.emoji, len(tag.raw))
            for ch in list(getattr(self, "_channels", None) or []):
                fn = getattr(ch, "react_to_user", None)
                if not callable(fn):
                    continue
                fut = asyncio.ensure_future(fn(msg, tag.emoji))
                fut.add_done_callback(lambda f: f.cancelled() or (f.exception() and log.warning(
                    "<react> 挂表情失败: %s", f.exception())))
            return tag.text
        except Exception:  # noqa: BLE001
            log.warning("<react> 处理失败，只剥标签", exc_info=True)
            from ..core.reactions import strip
            try:
                return strip(text or "")
            except Exception:  # noqa: BLE001
                log.debug("剥 <react> 标签也失败，原样返回", exc_info=True)
                return text

    def pop_pending_ask(self, user_key: str) -> tuple[str, list[str], list[str]] | None:
        """取走这一轮的推荐答案（摘要, 完整答案, 按钮字），没有就 None。取一次就没了。

        给 channel 在发完正文之后补一张按钮卡用（飞书，Chris 2026-10-06：「app 上那个选标签回复，
        飞书上也加一个」）。正文里的 `<ask-user>` 标记已经被剥掉，channel 拿不到选项，只能从这里取。
        """
        return self._pending_ask.pop(user_key, None)
