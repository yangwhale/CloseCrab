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

"""③ 操作确认卡 `<confirm-action>`：一次性票据 ＋ 卡片模板 ＋ 文字版。

    <confirm-action>{"kind": "restart_bot", "what": "重启以加载新代码",
                     "impact": "后台 2 个助手会被打断", "reversible": false}</confirm-action>

**这一层只做「问、记、验」，不执行任何动作。** 用户点「确认」后，服务端校验票据、把票据标成
已确认，然后给模型一条消息「用户已确认：…（票据 …）」，由模型照现有流程去做（重启走
`self-restart.py`、装 App 走原来的流程）。真正动手的脚本若要硬校验，调
`scripts/ui-ticket-check.py <票据> --kind <kind>`：只放行「已确认、没用过、没过期」的票据，放行即作废。

票据：`secrets.token_urlsafe(16)`（128 位随机），绑定 `kind` / `target` / `surfaceId` / 过期时间，
只存服务端（本机文件，0600），**单次有效**。过期、重放（已确认 / 已取消 / 已用过）、伪造（表里没有、
或者跟这张卡对不上）一律拒绝。

第一期白名单只有两种：`restart_bot`（重启本 bot）、`install_app`（装 CloseCrab App）。
卡片只用 Basic 清单的 `Card` `Column` `Row` `Icon` `Text` `Button`（12-29 已定：不做自定义组件）。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import a2ui

log = logging.getLogger("closecrab.ui.confirm")

#: kind → 卡片标题（`{target}` 由服务端填，不信模型）
KINDS = {
    "restart_bot": "重启 bot（{target}）",
    "install_app": "安装 CloseCrab App{target_suffix}",
}
TTL_S = 5 * 60            # 卡片上的票据多久没点就过期
CONFIRMED_TTL_S = 10 * 60  # 点了确认之后，执行侧多久内来核对仍算数
FIELD_MAX = 120
KEEP_S = 24 * 3600         # 票据记录留多久（审计用），过了就清

APPROVE = "confirm_approve"
CANCEL = "confirm_cancel"
APPROVE_ID = "approve"
CANCEL_ID = "cancel"

PENDING, CONFIRMED, CANCELLED, CONSUMED = "pending", "confirmed", "cancelled", "consumed"


class ConfirmError(ValueError):
    pass


def _clip(s: Any, n: int = FIELD_MAX) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


@dataclass
class ConfirmSpec:
    kind: str
    target: str
    title: str
    what: str
    impact: str
    reversible: bool

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: dict) -> "ConfirmSpec":
        return cls(**d)


def parse(obj: Any, bot_name: str) -> ConfirmSpec:
    """标签 JSON → `ConfirmSpec`。kind 不在白名单抛 `ConfirmError`。`target` 由服务端定：
    `restart_bot` 永远是本 bot（模型写别的也不认）；`install_app` 可带设备说明（如「iPhone 和 Mac」）。"""
    if not isinstance(obj, dict):
        raise ConfirmError(obj if isinstance(obj, str) else "内容必须是 JSON 对象")
    kind = str(obj.get("kind") or "").strip()
    if kind not in KINDS:
        raise ConfirmError(f"kind 只支持 {'/'.join(KINDS)}，收到 {kind!r}")
    if kind == "restart_bot":
        target = bot_name
        title = KINDS[kind].format(target=target)
    else:
        target = _clip(obj.get("target"), 30)
        title = KINDS[kind].format(target_suffix=f"（{target}）" if target else "")
    what = _clip(obj.get("what")) or title
    impact = _clip(obj.get("impact")) or "（没写）"
    rev = obj.get("reversible")
    return ConfirmSpec(kind=kind, target=target, title=title, what=what, impact=impact,
                       reversible=bool(rev) if isinstance(rev, bool) else False)


# ── 票据 ──────────────────────────────────────────────────────────────────

class TicketStore:
    """票据表：本机 JSON 文件（0600）。bot 进程签发 / 确认，执行侧脚本核对 / 作废 —— 两个进程，所以落盘。

    读改写都在 `fcntl.flock` 下做（跨进程）＋ 进程内锁。表很小（只留 24 小时），整份读写。
    """

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    @contextlib.contextmanager
    def _locked(self):  # noqa: ANN202
        import fcntl
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            fd = os.open(self.path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                data = self._read()
                box = {"data": data, "dirty": False}
                yield box
                if box["dirty"]:
                    self._write(box["data"])
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

    def _read(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning("票据表读不了，按空表处理（旧票据全部失效，偏保守）: %s", e)
            return {}

    def _write(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    @staticmethod
    def _gc(data: dict, now: float) -> None:
        for t in [t for t, r in data.items() if now - float(r.get("issued", 0)) > KEEP_S]:
            data.pop(t, None)

    def issue(self, spec: ConfirmSpec, sid: str, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        ticket = "t_" + secrets.token_urlsafe(16)
        rec = {"kind": spec.kind, "target": spec.target, "title": spec.title, "sid": sid,
               "issued": now, "expires": now + TTL_S, "status": PENDING}
        with self._locked() as box:
            self._gc(box["data"], now)
            box["data"][ticket] = rec
            box["dirty"] = True
        return {"ticket": ticket, **rec}

    def get(self, ticket: str) -> dict | None:
        with self._locked() as box:
            r = box["data"].get(ticket)
            return dict(r) if r else None

    def decide(self, ticket: str, sid: str, approve: bool, now: float | None = None) -> tuple[bool, str, dict | None]:
        """App 点了确认 / 取消。返回 `(ok, reason, 记录)`：reason ∈ ok / unknown_ticket / wrong_surface /
        expired / already_used。只有 pending 且没过期、且票据属于这张卡才放行。"""
        now = time.time() if now is None else now
        if not isinstance(ticket, str) or not ticket.startswith("t_"):
            return False, "unknown_ticket", None
        with self._locked() as box:
            r = box["data"].get(ticket)
            if r is None:
                return False, "unknown_ticket", None
            if r.get("sid") != sid:
                return False, "wrong_surface", dict(r)
            if r.get("status") != PENDING:
                return False, "already_used", dict(r)
            if now > float(r.get("expires", 0)):
                return False, "expired", dict(r)
            r["status"] = CONFIRMED if approve else CANCELLED
            r["decided"] = now
            box["dirty"] = True
            return True, "ok", dict(r)

    def consume(self, ticket: str, kind: str, target: str | None = None,
                now: float | None = None) -> tuple[bool, str]:
        """执行侧硬校验：已确认、kind（和 target，给了的话）对得上、确认后 `CONFIRMED_TTL_S` 内 ⇒ 放行并作废。
        返回 `(ok, reason)`：reason ∈ ok / unknown_ticket / wrong_kind / wrong_target / not_confirmed / expired / already_used。"""
        now = time.time() if now is None else now
        with self._locked() as box:
            r = box["data"].get(ticket) if isinstance(ticket, str) else None
            if r is None:
                return False, "unknown_ticket"
            if r.get("kind") != kind:
                return False, "wrong_kind"
            if target is not None and r.get("target") != target:
                return False, "wrong_target"
            st = r.get("status")
            if st == CONSUMED:
                return False, "already_used"
            if st != CONFIRMED:
                return False, "not_confirmed"
            if now > float(r.get("decided", 0)) + CONFIRMED_TTL_S:
                return False, "expired"
            r["status"] = CONSUMED
            r["consumed"] = now
            box["dirty"] = True
            return True, "ok"


def default_ticket_path(bot_name: str) -> Path:
    return Path.home() / ".claude" / "closecrab" / bot_name / "ui" / "tickets.json"


# ── 卡片 ──────────────────────────────────────────────────────────────────

def _hm(ts: float) -> str:
    from zoneinfo import ZoneInfo
    import datetime as _dt
    return _dt.datetime.fromtimestamp(ts, ZoneInfo("Asia/Hong_Kong")).strftime("%H:%M")


def build_messages(sid: str, spec: ConfirmSpec, ticket: str, expires: float, state: str = PENDING,
                   now: float | None = None) -> list[dict]:
    """确认卡的完整快照。pending 且没过期才有按钮；其余状态是只读的一行结论。"""
    N = a2ui.N
    now = time.time() if now is None else now
    head = N.Row(id="head", align="center", children=[
        N.Icon(id="lock", name="lock"),
        N.Text(id="brand", variant="caption", text="需要你确认 · CloseCrab"),
    ])
    body = [
        head,
        N.Text(id="title", text=f"**{spec.title}**"),
        N.Text(id="what", text=f"做什么：{spec.what}"),
        N.Text(id="impact", text=f"影响：{spec.impact}"),
        N.Text(id="rev", text=f"能撤回吗：{'能' if spec.reversible else '不能'}"),
    ]
    if state == PENDING and now > expires:
        state = "expired"
    if state == PENDING:
        body.append(N.Text(id="ttl", variant="caption", text=f"有效期 5 分钟（到 {_hm(expires)}）"))
        body.append(N.Row(id="btns", justify="end", children=[
            N.Button(id=CANCEL_ID, child=N.Text(id="cancel_t", text="取消"),
                     action=a2ui.event_action(CANCEL, {"ticket": ticket})),
            N.Button(id=APPROVE_ID, variant="primary", child=N.Text(id="approve_t", text="确认"),
                     action=a2ui.event_action(APPROVE, {"ticket": ticket})),
        ]))
    else:
        mark = {CONFIRMED: "✅ 已确认", CONSUMED: "✅ 已确认", CANCELLED: "❌ 已取消"}.get(state, "⌛ 已过期，没有执行")
        body.append(N.Text(id="done", text=mark))
    root = N.Card(id="root", child=N.Column(id="col", children=body))
    return a2ui.surface_messages(sid, root, {})


def text_version(spec: ConfirmSpec) -> str:
    """飞书等非 App 端：同样的内容 ＋ 编号选项，打字回答（软确认，由模型判断；不产生票据）。"""
    return "\n".join([
        f"🔒 需要你确认：{spec.title}",
        f"做什么：{spec.what}",
        f"影响：{spec.impact}",
        f"能撤回吗：{'能' if spec.reversible else '不能'}",
        "1. 确认",
        "2. 取消",
        "回复编号；在 CloseCrab App 里点确认卡也可以。",
    ])


def model_text(spec: ConfirmSpec, ticket: str, approve: bool, decided: float) -> tuple[str, str]:
    """点了之后 → `(聊天里右边那句, 交给模型的整段)`。"""
    if approve:
        shown = f"确认：{spec.title}"
        body = (f"{shown}\n[确认卡 · 用户在 App 上点了「确认」· 票据 {ticket} · kind={spec.kind} · "
                f"target={spec.target} · {CONFIRMED_TTL_S // 60} 分钟内有效（到 {_hm(decided + CONFIRMED_TTL_S)}）]\n"
                f"照原来的流程去做；执行前可以跑 `python3 ~/CloseCrab/scripts/ui-ticket-check.py {ticket} "
                f"--kind {spec.kind}` 核对票据（放行即作废）。")
    else:
        shown = f"取消：{spec.title}"
        body = f"{shown}\n[确认卡 · 用户在 App 上点了「取消」· 票据 {ticket} 已作废 · 不要执行]"
    return shown, body
