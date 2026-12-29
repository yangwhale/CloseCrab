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

"""② 升级版选项卡 `<ask-form>`：规格解析 → A2UI 卡片 → 文字版 → 回传还原成一句话。

标签内容是一个 JSON 对象（写法见 `docs/a2ui-app-handoff.md` 和 system prompt）：

    {"q": "这周先做哪几个？", "type": "multi", "min": 1,
     "options": [{"label": "选项卡", "full": "先做升级版选项卡"}, "看板"],
     "note": true, "skip": "都先不做"}

| type | 组件（全部 Basic 清单） | 回来的值 |
|---|---|---|
| `single` | `ChoicePicker`（mutuallyExclusive）＋ 可选 `TextField`（`"note": true` ＝ 单选加补充） | 一个选项 |
| `multi` | `ChoicePicker`（multipleSelection），`min` / `max` | 若干选项 |
| `slider` | `Slider`（`min` `max` `step` `unit` `default`）＋ 一行 `Text` 显示当前值 | 数 |
| `datetime` | `DateTimeInput`（`mode`: date / time / both，`default`） | ISO 8601 字符串 |

官方清单里没有的类型（表格、评分、颜色……）不支持；`<ask-user>` 照旧管 2–4 个按钮的简单单选，
`single`、没有补充输入、≤4 个选项、没有跳过按钮的 `<ask-form>` 直接降级成 `<ask-user>`（`degrade_to_ask_user`）。

**回传不信 App**：选项值只认服务端发出去的 `o1`…`oN`，数值卡在区间里，日期能解析，补充截 200 字。
"""

from __future__ import annotations

import datetime as _dt
import json
import math
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from . import a2ui

TYPES = ("single", "multi", "slider", "datetime")
Q_MAX = 80
LABEL_MAX = 16
FULL_MAX = 80
OPTIONS_MIN, OPTIONS_MAX = 2, 8
NOTE_MAX = 200
ASK_USER_DEGRADE_MAX = 4

SUBMIT = "ask_submit"
SKIP = "ask_skip"
SUBMIT_ID = "submit"
SKIP_ID = "skip"

_HKT = ZoneInfo("Asia/Hong_Kong")


class FormError(ValueError):
    """`<ask-form>` 写得不对（给日志和模型看）。"""


class ActionRejected(ValueError):
    """App 回传的值不合法。`reason` 是回给 App 的短码，`str(e)` 是给人看的原因。"""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason


def _clip(s: Any, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


@dataclass
class Option:
    value: str
    label: str
    full: str


@dataclass
class AskForm:
    q: str
    type: str
    options: list[Option] = field(default_factory=list)
    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit: str = ""
    mode: str = "both"
    note: bool = False
    skip: str = ""
    submit: str = "提交"
    answer: str = ""
    default: Any = None

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["options"] = [o.__dict__ for o in self.options]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "AskForm":
        d = dict(d)
        d["options"] = [Option(**o) for o in d.get("options") or []]
        return cls(**d)


def _num(v: Any, what: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise FormError(f"{what} 必须是数")
    return float(v)


def parse(obj: Any) -> AskForm:
    """标签里的 JSON → `AskForm`。写错了抛 `FormError`。文字超长截断，不算错。"""
    if not isinstance(obj, dict):
        raise FormError(obj if isinstance(obj, str) else "内容必须是 JSON 对象")
    q = _clip(obj.get("q"), Q_MAX)
    if not q:
        raise FormError("缺 q（问题）")
    typ = str(obj.get("type") or "single").strip().lower()
    if typ not in TYPES:
        raise FormError(f"type 只支持 {'/'.join(TYPES)}，收到 {typ!r}")
    f = AskForm(q=q, type=typ, note=bool(obj.get("note")),
                skip=_clip(obj.get("skip"), LABEL_MAX),
                submit=_clip(obj.get("submit"), LABEL_MAX) or "提交",
                answer=_clip(obj.get("answer"), FULL_MAX))
    if typ in ("single", "multi"):
        raw = obj.get("options")
        if not isinstance(raw, list):
            raise FormError("single / multi 要有 options 数组")
        seen: set[str] = set()
        for o in raw[:OPTIONS_MAX]:
            if isinstance(o, dict):
                label, full = _clip(o.get("label"), LABEL_MAX), _clip(o.get("full"), FULL_MAX)
            else:
                label, full = _clip(o, LABEL_MAX), _clip(o, FULL_MAX)
            label = label or _clip(full, LABEL_MAX)
            full = full or label
            if not full or full in seen:
                continue
            seen.add(full)
            f.options.append(Option(value=f"o{len(f.options) + 1}", label=label, full=full))
        if len(f.options) < OPTIONS_MIN:
            raise FormError(f"options 至少 {OPTIONS_MIN} 个（去重去空后）")
        n = len(f.options)
        if typ == "multi":
            lo = int(obj.get("min", 1) or 0)
            hi = int(obj.get("max", n) or n)
            lo, hi = max(0, min(lo, n)), max(1, min(hi, n))
            if lo > hi:
                raise FormError("min 不能大于 max")
            f.min, f.max = float(lo), float(hi)
        d = obj.get("default")
        if d is not None:
            wanted = d if isinstance(d, list) else [d]
            vals = [o.value for o in f.options for w in wanted if w in (o.label, o.full)]
            f.default = vals[:1] if typ == "single" else vals
    elif typ == "slider":
        f.min = _num(obj.get("min", 0), "min")
        if "max" not in obj:
            raise FormError("slider 要有 max")
        f.max = _num(obj["max"], "max")
        if not f.max > f.min:
            raise FormError("max 必须大于 min")
        if obj.get("step") is not None:
            f.step = _num(obj["step"], "step")
            if f.step <= 0:
                raise FormError("step 必须大于 0")
        f.unit = _clip(obj.get("unit"), 8).replace("$", "")
        d = obj.get("default")
        f.default = min(max(_num(d, "default"), f.min), f.max) if d is not None else f.min
    else:  # datetime
        mode = str(obj.get("mode") or "both").lower()
        if mode not in ("date", "time", "both"):
            raise FormError("mode 只支持 date / time / both")
        f.mode = mode
        d = obj.get("default")
        if d:
            try:
                _parse_dt(str(d), mode)
            except ValueError as e:
                raise FormError(f"default 不是合法的 ISO 8601: {e}") from e
            f.default = str(d)
        else:
            f.default = ""
    return f


def degrade_to_ask_user(f: AskForm) -> tuple[str, list[str], list[str]] | None:
    """`<ask-user>` 表达得了的就交给它（快捷回复条、锁屏、手表、飞书按钮卡都现成）。返回 (摘要, 完整答案, 按钮字)。"""
    if f.type != "single" or f.note or f.skip or len(f.options) > ASK_USER_DEGRADE_MAX:
        return None
    opts = list(f.options)
    if f.default:
        opts.sort(key=lambda o: o.value not in f.default)   # 推荐的放第一个（摆头选第一个）
    return _clip(f.q, 40), [o.full for o in opts], [_clip(o.label, 10) for o in opts]


# ── 卡片 ──────────────────────────────────────────────────────────────────

def _steps(f: AskForm) -> int | None:
    if not f.step:
        return None
    n = (f.max - f.min) / f.step
    k = round(n)
    if k >= 1 and abs(n - k) < 1e-6 and k <= 1000:
        return int(k)
    return None


def _fmt_num(v: float, f: AskForm) -> str:
    integral = (f.step is None or float(f.step).is_integer()) and float(f.min or 0).is_integer()
    if integral and float(v).is_integer():
        return str(int(v))
    return f"{v:.4g}"


def initial_data(f: AskForm) -> dict:
    if f.type in ("single", "multi"):
        d: dict = {"choice": list(f.default or [])}
    elif f.type == "slider":
        d = {"value": f.default}
    else:
        d = {"value": f.default or ""}
    if f.note:
        d["note"] = ""
    return d


def build_messages(sid: str, f: AskForm, state: str = "open", answer_text: str = "") -> list[dict]:
    """当前状态下这张卡的完整快照（`a2ui.surface_messages`）。`state` ∈ open / answered / skipped。"""
    N = a2ui.N
    if state != "open":
        mark = "✅ 已选：" if state == "answered" else "⏭ 跳过："
        root = N.Card(id="root", child=N.Column(id="col", children=[
            N.Text(id="q", text=f.q, variant="caption"),
            N.Text(id="done", text=mark + (answer_text or "")),
        ]))
        return a2ui.surface_messages(sid, root, {})

    kids: list = [N.Text(id="q", text=f.q)]
    ctx: dict[str, Any] = {}
    checks = None
    if f.type in ("single", "multi"):
        multi = f.type == "multi"
        kids.append(N.ChoicePicker(
            id="pick", variant="multipleSelection" if multi else "mutuallyExclusive",
            options=[a2ui._b.ChoicePickerOption(label=o.label if o.label == o.full else f"{o.label} — {o.full}",
                                                value=o.value) for o in f.options],
            value=a2ui.bind("/choice")))
        ctx["choice"] = a2ui.bind("/choice")
        lo = 1 if not multi else int(f.min or 0)
        hi = None if not multi else int(f.max) if f.max is not None else None
        if lo or hi:
            msg = "选一个" if not multi else (f"选 {lo}–{hi} 个" if hi and lo else f"至少选 {lo} 个" if lo else f"最多选 {hi} 个")
            checks = [a2ui._b.CheckRule(condition=a2ui._b.Length(value=a2ui.bind("/choice"), min=lo or None,
                                                                    max=hi, catalog_id=None), message=msg)]
    elif f.type == "slider":
        kids.append(N.Slider(id="slider", min=f.min, max=f.max, steps=_steps(f), value=a2ui.bind("/value")))
        kids.append(N.Text(id="slider_val", variant="caption",
                           text=a2ui._b.FormatString(value="当前：${/value}" + f.unit, catalog_id=None)))
        ctx["value"] = a2ui.bind("/value")
    else:
        kids.append(N.DateTimeInput(id="dt", value=a2ui.bind("/value"),
                                    enableDate=f.mode in ("date", "both"),
                                    enableTime=f.mode in ("time", "both")))
        ctx["value"] = a2ui.bind("/value")
        checks = [a2ui._b.CheckRule(condition=a2ui._b.Required(value=a2ui.bind("/value"), catalog_id=None),
                                    message="先选时间")]
    if f.note:
        kids.append(N.TextField(id="note", label="补充（可不填）", value=a2ui.bind("/note")))
        ctx["note"] = a2ui.bind("/note")
    buttons = [N.Button(id=SUBMIT_ID, variant="primary", child=N.Text(id="submit_t", text=f.submit),
                        action=a2ui.event_action(SUBMIT, ctx), checks=checks)]
    if f.skip:
        # 跟「提交」同一种 Button，主次只靠 variant（提交 primary、跳过 default），不用 borderless（会变成一大一小）
        buttons.append(N.Button(id=SKIP_ID, child=N.Text(id="skip_t", text=f.skip),
                                action=a2ui.event_action(SKIP)))
    kids.append(N.Row(id="btns", justify="end", children=buttons))
    root = N.Card(id="root", child=N.Column(id="col", children=kids))
    return a2ui.surface_messages(sid, root, initial_data(f))


def text_version(f: AskForm) -> str:
    """没有卡片的端（飞书等）看到的：问题 ＋ 编号选项，打字回答。"""
    lines = [f"❓ {f.q}"]
    if f.type in ("single", "multi"):
        if f.type == "multi":
            lo, hi = int(f.min or 0), int(f.max or len(f.options))
            lines[0] += f"（可多选，{lo}–{hi} 个）" if lo else f"（可多选，最多 {hi} 个）"
        for i, o in enumerate(f.options, 1):
            star = "（推荐）" if f.default and o.value in f.default else ""
            lines.append(f"{i}. {o.label}" + (f" — {o.full}" if o.full != o.label else "") + star)
        hint = "回复编号（多个用逗号隔开）" if f.type == "multi" else "回复编号"
        lines.append(hint + ("，可以再补一句说明" if f.note else "") + "；也可以直接打字回答。")
    elif f.type == "slider":
        rng = f"{_fmt_num(f.min, f)}–{_fmt_num(f.max, f)}{f.unit}"
        rec = f"，推荐 {_fmt_num(f.default, f)}{f.unit}" if f.default is not None else ""
        lines.append(f"范围 {rng}{rec}。直接回复数值。")
    else:
        eg = {"date": "2026-12-30", "time": "09:00", "both": "2026-12-30 09:00"}[f.mode]
        rec = f"，推荐 {_fmt_dt(_parse_dt(f.default, f.mode), f.mode)}" if f.default else ""
        lines.append(f"回复{ {'date': '日期', 'time': '时间', 'both': '日期和时间'}[f.mode] }（如 {eg}）{rec}。")
    if f.skip:
        lines.append(f"不想选就回复「{f.skip}」。")
    return "\n".join(lines)


# ── 回传 ──────────────────────────────────────────────────────────────────

def _parse_dt(s: str, mode: str):  # noqa: ANN202
    s = (s or "").strip()
    if not s:
        raise ValueError("空")
    if mode == "time":
        if "T" in s:
            s = s.split("T", 1)[1]
        return _dt.time.fromisoformat(s)
    if mode == "date":
        return _dt.date.fromisoformat(s[:10])
    v = _dt.datetime.fromisoformat(s)
    if v.tzinfo is not None:
        v = v.astimezone(_HKT).replace(tzinfo=None)
    return v


def _fmt_dt(v, mode: str) -> str:  # noqa: ANN001
    if mode == "time":
        return v.strftime("%H:%M")
    if mode == "date":
        return v.isoformat()
    return v.strftime("%Y-%m-%d %H:%M")


@dataclass
class Answer:
    state: str            # answered / skipped
    sentence: str         # 一句完整的人话：聊天里右边气泡、交给模型的正文
    model_text: str       # 交给模型的整段（人话 ＋ 一行结构化附注）
    short: str            # 手势确认念的短标签


def resolve(f: AskForm, name: str, source_id: str, context: Any) -> Answer:
    """App 回传的 action → `Answer`。不合法抛 `ActionRejected`。"""
    if name == SKIP:
        if not f.skip or source_id != SKIP_ID:
            raise ActionRejected("bad_action", "这张卡没有跳过按钮")
        sentence = f.skip
        return Answer("skipped", sentence, _model_text(f, sentence, {"skip": True}), _clip(f.skip, 12))
    if name != SUBMIT or source_id != SUBMIT_ID:
        raise ActionRejected("bad_action", f"这张卡没有 {name!r} 这个动作")
    ctx = context if isinstance(context, dict) else {}
    note = ctx.get("note") if f.note else None
    if note is not None and not isinstance(note, str):
        raise ActionRejected("bad_value", "补充必须是文字")
    note = _clip(note, NOTE_MAX) if note else ""
    if f.type in ("single", "multi"):
        ch = ctx.get("choice")
        if isinstance(ch, str):
            ch = [ch]
        if not isinstance(ch, list) or not all(isinstance(x, str) for x in ch):
            raise ActionRejected("bad_value", "选项值格式不对")
        by_val = {o.value: o for o in f.options}
        if len(set(ch)) != len(ch) or any(x not in by_val for x in ch):
            raise ActionRejected("bad_value", "有不在这张卡上的选项")
        picked = [by_val[x] for x in sorted(ch, key=lambda v: int(v[1:]))]
        if f.type == "single" and len(picked) != 1:
            raise ActionRejected("bad_value", "只能选一个")
        if f.type == "multi" and not (int(f.min or 0) <= len(picked) <= int(f.max or len(f.options))):
            raise ActionRejected("bad_value", f"要选 {int(f.min or 0)}–{int(f.max or len(f.options))} 个")
        if not picked:
            sentence = "一个都不选"
        else:
            sentence = "；".join(o.full for o in picked)
        short = "、".join(o.label for o in picked)[:12] or "都不选"
        values: Any = [o.value for o in picked]
    elif f.type == "slider":
        v = ctx.get("value")
        if isinstance(v, str):
            try:
                v = float(v.strip())
            except ValueError:
                v = None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ActionRejected("bad_value", "数值格式不对")
        if not (f.min - 1e-9 <= v <= f.max + 1e-9):
            raise ActionRejected("bad_value", f"数值要在 {_fmt_num(f.min, f)}–{_fmt_num(f.max, f)} 之间")
        if f.step:
            v = f.min + round((v - f.min) / f.step) * f.step
            v = min(max(v, f.min), f.max)
        shown = _fmt_num(v, f) + f.unit
        sentence = f.answer.replace("{value}", shown) if "{value}" in f.answer else f"{f.q.rstrip('？?')}：{shown}"
        short, values = shown, v
    else:
        raw = ctx.get("value")
        if not isinstance(raw, str):
            raise ActionRejected("bad_value", "时间格式不对")
        try:
            shown = _fmt_dt(_parse_dt(raw, f.mode), f.mode)
        except ValueError as e:
            raise ActionRejected("bad_value", f"时间不是合法的 ISO 8601: {e}") from e
        sentence = f.answer.replace("{value}", shown) if "{value}" in f.answer else f"{f.q.rstrip('？?')}：{shown}"
        short, values = shown, raw
    if note:
        sentence += f"；补充：{note}"
    return Answer("answered", sentence, _model_text(f, sentence, {"values": values, "note": note or None}), short)


def _model_text(f: AskForm, sentence: str, extra: dict) -> str:
    meta = {"type": f.type, **{k: v for k, v in extra.items() if v is not None}}
    return (f"{sentence}\n[卡片回答 · 来自 <ask-form>（不是确认票据）· 问题「{f.q}」· "
            f"{json.dumps(meta, ensure_ascii=False)}]")
