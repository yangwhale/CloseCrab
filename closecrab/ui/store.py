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

"""卡片仓库：每张卡（surface）的规格 ＋ 当前状态，按状态现拼完整快照；处理 `cc.ui.action`。

- 存的是**状态**不是消息：`snapshot()` 每次按当前状态用模板重新拼 `[deleteSurface, createSurface]`，
  首发、状态变化、`cc.history` 补拉（影子行 `ui.msgs`）都是同一种包。
- 每张卡在 App 聊天影子里占**一行**（`line_id` ＝ `cck-<id 主体>`，side=bot，字段 `ui` 存当前快照），跟普通消息同一套
  `seq` / `oseq` / `trev`：排序、`cc.history` 补拉、改状态都走影子（`voice/app_ui.publish_card`）。这里的 `seq` 只是本地版本号。
- 落盘：`~/.claude/closecrab/<bot>/ui/surfaces.json`（只留最近 200 张、30 天内，跟聊天影子一致）——服务端自己校验回传用的规格和状态，
  重启后还能回答。票据另存（`confirm.TicketStore`），重启**不**影响票据校验。
- 线程：BotCore 的 loop 建卡、LiveKit 的 loop 处理回传 ⇒ 一把 `threading.Lock`。
- 防重：被收下（交给模型）的回传记一笔 `(sid, name, 按钮 id, context)`，`DEDUPE_S` 秒内再来一模一样的 ⇒
  `{ok: true, result: "ignored", reason: "duplicate"}`，不交给 bot、不改卡。只在内存里（重启清零无妨）。
  讲课追问每次问题不同 ⇒ context 不同，不受影响。
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import a2ui, ask_form, cards, confirm

log = logging.getLogger("closecrab.ui.store")

KEEP_N = 200
KEEP_S = 30 * 24 * 3600   # 跟聊天影子的保留期一致：历史里看得到的卡都还能答
GESTURES = ("wobble",)
#: 防重：同一张卡、同一个动作（name ＋ 按钮 id）、同样的 context，在这么多秒内只认第一次（12-29 Chris 连点三次「看日报」开了三轮）
DEDUPE_S = 5.0

KIND_ASK = "ask_form"
KIND_CONFIRM = "confirm"
KIND_CARD = "ui_card"
PLACE = {KIND_ASK: "inline", KIND_CONFIRM: "sheet", KIND_CARD: "inline"}


@dataclass
class ActionResult:
    ok: bool
    result: str = "rejected"          # sent_to_model / rejected / logged
    reason: str = ""
    detail: str = ""
    sid: str = ""
    seq: int = 0
    kind: str = ""
    shown: str = ""                   # 聊天里右边那句（用户「说」的话）
    model_text: str = ""              # 交给模型的整段
    gesture: str = ""
    gesture_label: str = ""
    line: str = ""                    # 这张卡在聊天影子里的行 id（cck-…）
    changed: bool = False             # 卡片状态变了 ⇒ 要把新快照推给所有 App

    def reply(self) -> dict:
        d: dict[str, Any] = {"ok": self.ok, "result": self.result}
        if self.sid:
            d["sid"] = self.sid
        if self.line:
            d["line"] = self.line
        if self.reason:
            d["reason"] = self.reason
        if self.detail and not self.ok:
            d["detail"] = self.detail
        return d


@dataclass
class Entry:
    sid: str
    kind: str
    spec: dict
    state: str
    created: float
    seq: int = 1
    answer: str = ""
    ticket: str = ""
    expires: float = 0.0
    line_id: str = ""
    extra: dict = field(default_factory=dict)
    stage: dict = field(default_factory=dict)


def _new_line_id() -> str:
    from ..voice.app_chat_shadow import UI_PREFIX, new_line_body
    return f"{UI_PREFIX}-{new_line_body()}"


def _new_sid() -> str:
    # 标识符要合 UAX #31（字母开头、只有字母数字下划线）：v1.0 的 id 规则，surfaceId 也照这个来，省得 App 那边踩
    return "ccui_" + secrets.token_hex(8)


class SurfaceStore:
    def __init__(self, path: str | os.PathLike | None, tickets: confirm.TicketStore, bot_name: str = "") -> None:
        self.path = Path(path) if path else None
        self.tickets = tickets
        self.bot_name = bot_name
        self._lock = threading.Lock()
        self._entries: dict[str, Entry] = {}
        self._recent: dict[tuple, float] = {}      # 防重：(sid, name, src, context JSON) → 第一次收下的时刻
        self._load()

    # ── 持久化 ────────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self.path:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                rows = json.load(f)
            for r in rows if isinstance(rows, list) else []:
                e = Entry(**r)
                self._entries[e.sid] = e
            log.info("卡片仓库已加载 %d 张: %s", len(self._entries), self.path)
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError) as e:
            log.warning("卡片仓库读不了，从空的开始: %s", e)

    def _save_locked(self) -> None:
        now = time.time()
        rows = sorted(self._entries.values(), key=lambda e: e.created)
        rows = [e for e in rows if now - e.created <= KEEP_S][-KEEP_N:]
        self._entries = {e.sid: e for e in rows}
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump([e.__dict__ for e in rows], f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("卡片仓库落盘失败（只影响重启后补拉）: %s", e)

    # ── 建卡 ──────────────────────────────────────────────────────────────

    def create_ask_form(self, form: ask_form.AskForm, now: float | None = None) -> str:
        now = time.time() if now is None else now
        with self._lock:
            sid = _new_sid()
            self._entries[sid] = Entry(sid=sid, kind=KIND_ASK, spec=form.to_dict(), state="open", created=now,
                                       line_id=_new_line_id())
            self._save_locked()
        return sid

    def create_confirm(self, spec: confirm.ConfirmSpec, now: float | None = None) -> str:
        now = time.time() if now is None else now
        sid = _new_sid()
        rec = self.tickets.issue(spec, sid, now=now)
        with self._lock:
            self._entries[sid] = Entry(sid=sid, kind=KIND_CONFIRM, spec=spec.to_dict(), state=confirm.PENDING,
                                       created=now, ticket=rec["ticket"], expires=rec["expires"],
                                       line_id=_new_line_id())
            self._save_locked()
        return sid

    def create_ui_card(self, card: cards.UICard, now: float | None = None) -> str:
        now = time.time() if now is None else now
        with self._lock:
            sid = _new_sid()
            self._entries[sid] = Entry(sid=sid, kind=KIND_CARD, spec=card.to_dict(), state="open", created=now,
                                       line_id=_new_line_id())
            self._save_locked()
        return sid

    def update_card_data(self, sid: str, fields: dict) -> dict | None:
        """场景卡的 `data` 补几个字段（例：讲课投屏 show 卡补上这一节的录音 `audio` / `audio_desc`），重过一遍模板的
        解析（不合格的字段照样被丢），`seq` ＋1。返回旧的 `data`（调用方校验不过时用 `restore_card_data` 退回）；
        没这张卡 / 不是场景卡 / 解析后没变化返回 None。"""
        with self._lock:
            e = self._entries.get(sid)
            if e is None or e.kind != KIND_CARD:
                return None
            old = dict(e.spec.get("data") or {})
            try:
                card = cards.parse({"template": e.spec.get("template"), "data": {**old, **(fields or {})}})
            except cards.CardError as ex:
                log.warning("卡片 %s 补字段失败: %s", sid, ex)
                return None
            if card.data == old:
                return None
            e.spec = {**e.spec, "data": card.data}
            e.seq += 1
            self._save_locked()
            return old

    def restore_card_data(self, sid: str, data: dict) -> None:
        with self._lock:
            e = self._entries.get(sid)
            if e is not None and e.kind == KIND_CARD:
                e.spec = {**e.spec, "data": dict(data)}
                e.seq += 1
                self._save_locked()

    def set_stage(self, sid: str, stage: dict) -> bool:
        """为 `show` 卡片绑定动态画板元数据（`deck` / `fid` / `idx` / `total` / 媒体与全文表格）。"""
        if not isinstance(stage, dict) or not stage:
            return False
        with self._lock:
            e = self._entries.get(sid)
            if e is None or e.kind != KIND_CARD:
                return False
            e.stage = dict(stage)
            self._save_locked()
            return True

    # ── 快照 ──────────────────────────────────────────────────────────────

    def get(self, sid: str) -> Entry | None:
        with self._lock:
            return self._entries.get(sid)

    def snapshot(self, sid: str, now: float | None = None) -> tuple[list[dict], dict] | None:
        """`(A2UI 消息数组, 卡片元数据)`；没有这张卡 ⇒ None。确认卡过了期在这里落成 expired（seq ＋1）。
        元数据 `{sid, kind, state, place, line, text}`：`line` 是聊天影子行 id，`text` 是当前状态的文字版。"""
        now = time.time() if now is None else now
        with self._lock:
            e = self._entries.get(sid)
            if e is None:
                return None
            if e.kind == KIND_CONFIRM and e.state == confirm.PENDING and now > e.expires:
                e.state, e.seq = "expired", e.seq + 1
                self._save_locked()
            kind, spec, state, answer = e.kind, dict(e.spec), e.state, e.answer
            ticket, expires, line_id, extra = e.ticket, e.expires, e.line_id, dict(e.extra or {})
            stage = dict(e.stage) if isinstance(e.stage, dict) and e.stage else None
        if kind == KIND_CARD:
            card = cards.UICard.from_dict(spec)
            msgs = cards.build_messages(sid, card, state, extra)
            text = cards.text_version(card, state, extra)
        elif kind == KIND_ASK:
            form = ask_form.AskForm.from_dict(spec)
            msgs = ask_form.build_messages(sid, form, state, answer)
            text = ask_form.text_version(form) if state == "open" else \
                f"❓ {form.q}\n" + ("✅ 已选：" if state == "answered" else "⏭ 跳过：") + answer
        else:
            cs = confirm.ConfirmSpec.from_dict(spec)
            msgs = confirm.build_messages(sid, cs, ticket, expires, state, now=now)
            text = confirm.text_version(cs) if state == confirm.PENDING else \
                f"🔒 {cs.title}\n" + {confirm.CONFIRMED: "✅ 已确认", confirm.CANCELLED: "❌ 已取消"}.get(state, "⌛ 已过期，没有执行")
        meta = {"sid": sid, "kind": kind, "state": state, "place": PLACE[kind], "line": line_id, "text": text}
        if kind == KIND_CARD:
            meta["template"] = spec.get("template", "")
        if stage:
            meta["stage"] = stage
        return msgs, meta

    def text_version(self, sid: str) -> str:
        e = self.get(sid)
        if e is None:
            return ""
        if e.kind == KIND_ASK:
            return ask_form.text_version(ask_form.AskForm.from_dict(e.spec))
        if e.kind == KIND_CARD:
            return cards.text_version(cards.UICard.from_dict(e.spec), e.state, e.extra)
        return confirm.text_version(confirm.ConfirmSpec.from_dict(e.spec))

    # ── 回传 ──────────────────────────────────────────────────────────────

    def handle_action(self, payload: Any, now: float | None = None) -> ActionResult:
        """`cc.ui.action` 的入参（已 JSON 解析）→ 结果。调用方已核过调用者是 App 用户。

        入参：`{"message": <A2UI v1.0 renderer→agent 消息>, "gesture"?: "wobble"}`。
        `message` 是 `error` ⇒ 只记日志（App 渲染出错时报上来）。
        """
        now = time.time() if now is None else now
        if not isinstance(payload, dict) or not isinstance(payload.get("message"), dict):
            return ActionResult(False, reason="bad_request", detail="缺 message")
        msg = payload["message"]
        if msg.get("version") != a2ui.PROTOCOL_VERSION:
            return ActionResult(False, reason="bad_version", detail=f"只认 A2UI {a2ui.PROTOCOL_VERSION}")
        if isinstance(msg.get("error"), dict):
            log.warning("App 报 A2UI 渲染错误: %s", json.dumps(msg["error"], ensure_ascii=False)[:500])
            return ActionResult(True, result="logged")
        act = msg.get("action")
        if not isinstance(act, dict):
            return ActionResult(False, reason="bad_request", detail="只收 action / error")
        sid, name, src = act.get("surfaceId"), act.get("name"), act.get("sourceComponentId")
        if not all(isinstance(x, str) and x for x in (sid, name, src)):
            return ActionResult(False, reason="bad_request", detail="action 缺 surfaceId / name / sourceComponentId")
        gesture = payload.get("gesture") or ""
        if gesture and gesture not in GESTURES:
            return ActionResult(False, sid=sid, reason="bad_request", detail="不认识的手势")
        ctx = act.get("context") if isinstance(act.get("context"), dict) else {}

        try:
            key = (sid, name, src, json.dumps(ctx, sort_keys=True, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            key = (sid, name, src, repr(ctx))

        with self._lock:
            e = self._entries.get(sid)
            if e is None:
                return ActionResult(False, sid=sid, reason="unknown_surface", detail="这张卡已经不在了")
            first = self._recent.get(key)
            if first is not None and 0 <= now - first < DEDUPE_S:
                log.info("cc.ui.action 重复（%.1f 秒内同卡同动作同内容），不再交给 bot: %s %s", now - first, sid, name)
                return ActionResult(True, result="ignored", reason="duplicate", sid=sid, seq=e.seq, kind=e.kind,
                                    gesture=gesture, line=e.line_id)
            base = ActionResult(False, sid=sid, seq=e.seq, kind=e.kind, gesture=gesture, line=e.line_id)
            if e.kind == KIND_ASK:
                r = self._ask_locked(e, base, name, src, ctx, gesture)
            elif e.kind == KIND_CARD:
                r = self._card_locked(e, base, name, src, ctx, gesture)
            else:
                r = self._confirm_locked(e, base, name, src, ctx, gesture, now)
            if r.ok and r.result == "sent_to_model":
                self._recent = {k: t for k, t in self._recent.items() if now - t < DEDUPE_S}
                self._recent[key] = now
            return r

    def _ask_locked(self, e: Entry, r: ActionResult, name: str, src: str, ctx: dict, gesture: str) -> ActionResult:
        if e.state != "open":
            r.reason, r.detail = "already_answered", "这张卡已经回答过了"
            return r
        form = ask_form.AskForm.from_dict(e.spec)
        if gesture and not form.default and form.type in ("single", "multi"):
            r.reason, r.detail = "gesture_not_allowed", "这张卡没有推荐项，不能用手势回答"
            return r
        try:
            ans = ask_form.resolve(form, name, src, ctx)
        except ask_form.ActionRejected as ex:
            r.reason, r.detail = ex.reason, str(ex)
            return r
        e.state, e.answer, e.seq = ans.state, ans.sentence, e.seq + 1
        self._save_locked()
        r.ok, r.result, r.seq, r.changed = True, "sent_to_model", e.seq, True
        r.shown, r.model_text, r.gesture_label = ans.sentence, ans.model_text, ans.short
        return r

    def _card_locked(self, e: Entry, r: ActionResult, name: str, src: str, ctx: dict, gesture: str) -> ActionResult:
        if gesture:
            r.reason, r.detail = "gesture_not_allowed", "场景卡只能用手点"
            return r
        card = cards.UICard.from_dict(e.spec)
        try:
            ans = cards.resolve(card, e.state, dict(e.extra or {}), name, src, ctx)
        except cards.ActionRejected as ex:
            r.reason, r.detail = ex.reason, str(ex)
            return r
        e.state, e.extra = ans.state, ans.extra
        if ans.changed:
            e.seq += 1
            e.answer = ans.sentence
        self._save_locked()
        r.ok, r.result, r.seq, r.changed = True, "sent_to_model", e.seq, ans.changed
        r.shown, r.model_text = ans.sentence, ans.model_text
        return r

    def _confirm_locked(self, e: Entry, r: ActionResult, name: str, src: str, ctx: dict, gesture: str,
                        now: float) -> ActionResult:
        if gesture:
            r.reason, r.detail = "gesture_not_allowed", "确认卡只能用手点"
            return r
        expected = {confirm.APPROVE: confirm.APPROVE_ID, confirm.CANCEL: confirm.CANCEL_ID}
        if expected.get(name) != src:
            r.reason, r.detail = "bad_action", f"这张卡没有 {name!r} 这个动作"
            return r
        ticket = ctx.get("ticket")
        if ticket != e.ticket:
            # 卡上发出去的票据跟回来的对不上：伪造或串卡。不碰票据表。
            r.reason, r.detail = "bad_ticket", "票据对不上"
            return r
        approve = name == confirm.APPROVE
        ok, reason, rec = self.tickets.decide(ticket, e.sid, approve, now=now)
        if not ok:
            r.reason = reason
            r.detail = {"expired": "已过期，没有执行", "already_used": "这张卡已经处理过了"}.get(reason, "票据无效")
            if reason == "expired" and e.state == confirm.PENDING:
                e.state, e.seq = "expired", e.seq + 1
                self._save_locked()
                r.seq, r.changed = e.seq, True
            return r
        e.state = confirm.CONFIRMED if approve else confirm.CANCELLED
        e.seq += 1
        self._save_locked()
        spec = confirm.ConfirmSpec.from_dict(e.spec)
        r.shown, r.model_text = confirm.model_text(spec, ticket, approve, float(rec.get("decided", now)))
        r.ok, r.result, r.seq, r.changed = True, "sent_to_model", e.seq, True
        return r


# ── 每个 bot 进程一份 ─────────────────────────────────────────────────────

_STORE: SurfaceStore | None = None
_STORE_LOCK = threading.Lock()


def get_store(bot_name: str | None = None) -> SurfaceStore:
    """本进程的卡片仓库（第一次调时按 bot 名定落盘位置）。"""
    global _STORE
    with _STORE_LOCK:
        if _STORE is None:
            name = bot_name or os.environ.get("BOT_NAME") or "default"
            base = Path.home() / ".claude" / "closecrab" / name / "ui"
            _STORE = SurfaceStore(base / "surfaces.json", confirm.TicketStore(confirm.default_ticket_path(name)),
                                  bot_name=name)
        return _STORE


def reset_store_for_tests(store: SurfaceStore | None = None) -> None:
    global _STORE
    with _STORE_LOCK:
        _STORE = store
