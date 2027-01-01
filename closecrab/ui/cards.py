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

"""通用场景卡 `<ui-card>{"template": "<名字>", "data": {...}}</ui-card>`：服务端模板 ＋ 模型填数据。

模板白名单（不在里面的整张丢掉、写日志）：

| 模板 | 场景（`docs/a2ui-proposal.md`） | 用到的 Basic 组件 |
|---|---|---|
| `bg_board` | §5.1 后台助手看板 | `Tabs`（在跑 / 已收官）、`Column` ＋ `Divider`（一行一个助手）、`Modal`（详情：未决事项）、`Button` |
| `lesson` | §5.4 讲课卡 | `Image`（配图）、`Video`（动画）、`AudioPlayer`（这节录音）、`Modal` ＋ `TextField`（追问） |
| `checklist` | §5.6 生活小卡（购物清单 / 待办） | `CheckBox`（每项一个）、`Button`（提交） |
| `table` | §5.5 报告和对比表 | `Row` × `Text`（网格，列 `weight=1` 等宽）、`Divider`、`Button`（最多 2 个） |
| `show` | §5.4 讲课投屏（讲到哪弹哪张图 / 表 / 动画，`scripts/lecture-show.py` 产出） | `Image` / `Video` / 表格网格、`AudioPlayer`（这一节的讲解录音，可选、服务端补）、`Modal`（放大看） |

**布局规矩**（12-29 第三轮，Chris 在 Mac 上看过之后）：
- **不用会自带滚动的容器**：官方 Swift 渲染器的竖向 `List` 是 `ScrollView ＋ LazyVStack`，嵌在聊天行里会吞掉滚轮、可能塌高，
  所以一律用 `Column`（行间夹 `Divider`）。`Tabs` 的页签条是横向 `ScrollView`，只包两个胶囊按钮，内容区不滚，保留。
- **按钮统一**：同一行的按钮都是 `Button`，主次只靠 `variant`（主按钮 `primary`，其余不写 ＝ `default`），不用 `borderless`
  （它在 Swift 默认样式里是没有底色和内边距的蓝字，跟旁边的按钮一大一小）。`Modal` 的入口也是一个同样的 `Button`。
- **没有主题入口**：v1.0 把 `createSurface` 的 `theme` / `primaryColor` 删了（v1.0 Evolution Guide），颜色字体只能由 App 外壳定。

**不信模型**：`data` 里只认每个模板列出的字段，类型不对的丢掉、超长的截断；结构（组件树、按钮、动作名）全由这里拼。
媒体（`image` / `video` / `poster` / `audio`）只收 https ＋ 域名白名单 ＋ 对应扩展名（官方 Swift 渲染器 0.14.0 走 AVFoundation，
只放得了 mp4 / mov 和 mp3），不合格的那一块显示「（媒体不可用）」。
`show` 例外：它的 `src` **只**收 `cc-file://<att id>`（私有通道推过去的附件，书是机密内容），任何 https 都当不合格。
可选的 `audio`（这一节的讲解录音）同样只收 `cc-file://`，由服务端在这一节 TTS 合成完后补进卡里、原地更新（`card_timing`）。

**回传**：每个模板一份动作白名单（`ACTIONS`），名字 ＋ 按钮 id 都对得上才认。
- checklist「提交」、lesson「追问…→ 发送」还原成一句完整的人话（同 `<ask-form>`）；
- 看日报 / 下一节 / 重听 转成 `[卡片] …` 的用户消息；
- `Modal` 的开关在 App 本地：弹出按钮的 action 是本地纯函数调用（`functionCall`），渲染器不会回传任何东西。
"""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from . import a2ui

log = logging.getLogger("closecrab.ui.cards")

TEMPLATES = ("bg_board", "lesson", "checklist", "table", "show")

#: 模板 → {action 名: 按钮 id（`rep_*` 表示 `rep_<行号>`）}
ACTIONS: dict[str, dict[str, str]] = {
    "bg_board": {"bg_report": "rep_*"},
    "lesson": {"lesson_next": "next", "lesson_replay": "replay", "lesson_ask": "ask_send"},
    "checklist": {"list_submit": "submit"},
    "table": {"table_pick": "act_*"},
    "show": {},                 # 只有「放大看」（Modal，本地），没有回传
}

MEDIA_HOSTS_BASE = frozenset({"upload.wikimedia.org", "commons.wikimedia.org"})
MEDIA_EXT = {
    "image": (".png", ".jpg", ".jpeg", ".gif", ".webp"),
    "video": (".mp4", ".mov", ".m4v"),
    "audio": (".mp3",),
}
URL_MAX = 600
MEDIA_UNAVAILABLE = "（媒体不可用）"

BG_AGENTS_MAX = 12
BG_PENDING_MAX = 8
LIST_ITEMS_MAX = 20
ASK_MAX = 300
ASKED_KEEP = 5

#: table：卡上最多画这么多（超了截断、卡上提示「完整表见文字版」）；文字版（飞书 / 影子行 text）最多到 *_KEEP
TABLE_ROWS_MAX = 12
TABLE_COLS_MAX = 6
TABLE_ROWS_KEEP = 40
TABLE_COLS_KEEP = 10
TABLE_CELL_MAX = 24
TABLE_ACTIONS_MAX = 2
TABLE_CUT_HINT = "完整表见文字版"

#: show：媒体**只**收私有通道推过去的附件 `cc-file://<att id>`（同一条回复里 `<send-file id="<att id>">` 推的那个），
#: 不收任何 https —— 书是机密内容，不能有公开地址。
CC_FILE_PREFIX = "cc-file://"
SHOW_KINDS = ("image", "video", "table")
SHOW_CELL_MAX = 60
#: 全屏动态画板（Live Lecture Stage）表格全文单格字符上限（解决放大看 60 字截断），仍受 TABLE_ROWS_KEEP × TABLE_COLS_KEEP（40×10）上限约束。
SHOW_STAGE_CELL_MAX = 300


def cc_file_ref(v: Any) -> str:
    """`cc-file://<att id>` 合格返回原样，否则空串。att id 规则同附件仓库（`[0-9a-zA-Z_-]{1,64}`）。"""
    if not isinstance(v, str):
        return ""
    v = v.strip()
    if not v.startswith(CC_FILE_PREFIX):
        return ""
    att = v[len(CC_FILE_PREFIX):]
    if not att or len(att) > 64 or not all(c.isascii() and (c.isalnum() or c in "_-") for c in att):
        return ""
    return v


class CardError(ValueError):
    """`<ui-card>` 写得不对（给日志看）。"""


class ActionRejected(ValueError):
    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason


def _clip(s: Any, n: int) -> str:
    if s is None or isinstance(s, (dict, list, bool)):
        return ""
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[:n - 1] + "…"


def _int(v: Any, lo: int, hi: int) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, str) and v.strip().isdigit():
        v = int(v.strip())
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if not isinstance(v, int) or not lo <= v <= hi:
        return None
    return v


# ── 媒体 URL 白名单 ────────────────────────────────────────────────────────

_cc_host_cache: tuple[float, str] = (0.0, "")


def _cc_pages_host() -> str:
    """`config/global.cc_pages_url` 的域名（10 分钟缓存；读不到就是空）。"""
    global _cc_host_cache
    now = time.monotonic()
    if _cc_host_cache[0] and now - _cc_host_cache[0] < 600:
        return _cc_host_cache[1]
    host = ""
    try:
        from closecrab.constants import G
        u = G.CC_PAGES_URL or ""
        host = (urllib.parse.urlsplit(u if "//" in u else "https://" + u).hostname or "").lower() if u else ""
    except Exception as e:  # noqa: BLE001
        log.debug("读 cc_pages_url 失败（只用基础白名单）: %s", e)
    _cc_host_cache = (now, host)
    return host


def media_hosts() -> frozenset[str]:
    h = _cc_pages_host()
    return MEDIA_HOSTS_BASE | {h} if h else MEDIA_HOSTS_BASE


def media_url(url: Any, kind: str) -> str:
    """合格返回规范化后的 URL，否则返回空串。只收 https、白名单域名、默认端口、无账号、对应扩展名。"""
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if not url or len(url) > URL_MAX or any(c.isspace() or ord(c) < 32 for c in url):
        return ""
    try:
        p = urllib.parse.urlsplit(url)
        port = p.port
    except ValueError:
        return ""
    if p.scheme != "https" or p.username or p.password or port not in (None, 443):
        return ""
    if (p.hostname or "").lower() not in media_hosts():
        return ""
    path = urllib.parse.unquote(p.path).lower()
    if not path.endswith(MEDIA_EXT[kind]):
        return ""
    return url


# ── 规格 ──────────────────────────────────────────────────────────────────

@dataclass
class UICard:
    template: str
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"template": self.template, "data": self.data}

    @classmethod
    def from_dict(cls, d: dict) -> "UICard":
        return cls(template=d["template"], data=dict(d.get("data") or {}))


def _media_field(src: dict, key: str, kind: str, out: dict) -> None:
    """模型给了这个字段才放进来：合格 ⇒ URL；不合格 ⇒ 空串（卡上显示「媒体不可用」）。"""
    if key not in src:
        return
    u = media_url(src.get(key), kind)
    if not u:
        log.info("<ui-card> 媒体 %s 不合格（https ＋ 白名单域名 ＋ 扩展名），显示为不可用: %.120s", key, src.get(key))
    out[key] = u


def _parse_bg_board(d: dict) -> dict:
    raw = d.get("agents")
    if not isinstance(raw, list):
        raise CardError("bg_board 要有 agents 数组")
    agents = []
    for a in raw[:BG_AGENTS_MAX]:
        if not isinstance(a, dict):
            continue
        name = _clip(a.get("name"), 16)
        if not name:
            continue
        status = str(a.get("status") or "running").strip().lower()
        pend = a.get("pending") if isinstance(a.get("pending"), list) else []
        agents.append({
            "name": name,
            "area": _clip(a.get("area"), 24),
            "round": _int(a.get("round"), 0, 99999),
            "version": _clip(a.get("version"), 10),
            "private": a.get("private") if isinstance(a.get("private"), bool) else None,
            "status": "done" if status in ("done", "finished", "收官", "已收官") else "running",
            "last": _clip(a.get("last"), 60),
            "pending": [p for p in (_clip(x, 60) for x in pend[:BG_PENDING_MAX]) if p],
        })
    if not agents:
        raise CardError("bg_board 至少要有一个带 name 的助手")
    return {"title": _clip(d.get("title"), 20) or "后台助手", "updated": _clip(d.get("updated"), 20),
            "agents": agents}


def _parse_lesson(d: dict) -> dict:
    no = _int(d.get("no"), 1, 999)
    title = _clip(d.get("title"), 30)
    if no is None or not title:
        raise CardError("lesson 要有 no（节号，1–999）和 title")
    total = _int(d.get("total"), 1, 999)
    out: dict = {"no": no, "total": total if total and total >= no else None, "title": title,
                 "thread": _clip(d.get("thread"), 80), "image_alt": _clip(d.get("image_alt"), 40),
                 "audio_desc": _clip(d.get("audio_desc"), 40)}
    _media_field(d, "image", "image", out)
    _media_field(d, "video", "video", out)
    _media_field(d, "poster", "image", out)
    _media_field(d, "audio", "audio", out)
    return out


def _parse_checklist(d: dict) -> dict:
    raw = d.get("items")
    if not isinstance(raw, list):
        raise CardError("checklist 要有 items 数组")
    items, seen = [], set()
    for it in raw[:LIST_ITEMS_MAX]:
        if isinstance(it, dict):
            label, checked = _clip(it.get("label"), 24), it.get("checked") is True
        else:
            label, checked = _clip(it, 24), False
        if not label or label in seen:
            continue
        seen.add(label)
        items.append({"label": label, "checked": checked})
    if not items:
        raise CardError("checklist 至少要有一项")
    return {"title": _clip(d.get("title"), 16) or "清单", "done_word": _clip(d.get("done_word"), 6) or "已完成",
            "submit": _clip(d.get("submit"), 8) or "提交", "items": items}


def _cell(v: Any, n: int = TABLE_CELL_MAX) -> str:
    """表格单元格：数字照写，其余按字符串截断；去掉 `*` `` ` `` `|`，免得把表头加粗 / markdown 表格弄坏。"""
    if isinstance(v, bool):
        v = "是" if v else "否"
    elif isinstance(v, (int, float)):
        v = f"{v:g}" if isinstance(v, float) else str(v)
    return _clip(v, n).replace("*", "").replace("`", "").replace("|", "／")


def _parse_table(d: dict, cell_max: int = TABLE_CELL_MAX) -> dict:
    cols_raw, rows_raw = d.get("columns"), d.get("rows")
    if not isinstance(cols_raw, list) or not isinstance(rows_raw, list):
        raise CardError("table 要有 columns 数组和 rows 二维数组")
    cols_all = [_cell(c, max(16, cell_max // 2)) for c in cols_raw]
    while cols_all and not cols_all[-1]:
        cols_all.pop()
    if not cols_all:
        raise CardError("table 至少要有一列")
    ncols_total = len(cols_all)
    cols = [c or f"列{i + 1}" for i, c in enumerate(cols_all[:TABLE_COLS_KEEP])]
    rows_ok = [r for r in rows_raw if isinstance(r, list) and any(_cell(x) for x in r)]
    if not rows_ok:
        raise CardError("table 至少要有一行")
    rows = [[_cell(r[j], cell_max) if j < len(r) else "" for j in range(len(cols))] for r in rows_ok[:TABLE_ROWS_KEEP]]
    hl = d.get("highlight_row")
    hi: int | None = None
    if isinstance(hl, str) and not hl.strip().isdigit():
        key = _cell(hl)
        hi = next((i for i, r in enumerate(rows) if key and r[0] == key), None)
    else:
        n = _int(hl, 1, len(rows))
        hi = n - 1 if n is not None else None
    acts, seen = [], set()
    raw_acts = d.get("actions") if isinstance(d.get("actions"), list) else []
    for a in raw_acts:
        if len(acts) >= TABLE_ACTIONS_MAX:
            break
        if isinstance(a, dict):
            label, reply, prim = _clip(a.get("label"), 12), _clip(a.get("reply"), 60), a.get("primary") is True
        else:
            label, reply, prim = _clip(a, 12), "", False
        if not label or label in seen:
            continue
        seen.add(label)
        acts.append({"label": label, "reply": reply or label, "primary": prim})
    if acts and not any(a["primary"] for a in acts):
        acts[0]["primary"] = True           # 没指定就第一个是主按钮
    first = True
    for a in acts:                          # 最多一个主按钮
        if a["primary"] and not first:
            a["primary"] = False
        first = first and not a["primary"]
    return {"title": _clip(d.get("title"), 30), "columns": cols, "rows": rows, "highlight": hi,
            "note": _clip(d.get("note"), 80), "actions": acts,
            "n_rows": len(rows_ok), "n_cols": ncols_total}


def _parse_show(d: dict) -> dict:
    """讲课投屏：一张卡一个可视元素。`kind` ＝ image / video（`src` 必须是 `cc-file://<att id>`）或 table（columns ＋ rows）。"""
    kind = str(d.get("kind") or "").strip().lower()
    if kind not in SHOW_KINDS:
        raise CardError(f"show 的 kind 只支持 {'/'.join(SHOW_KINDS)}")
    title = _clip(d.get("title"), 40)
    if not title:
        raise CardError("show 要有 title")
    out: dict = {"kind": kind, "title": title, "caption": _clip(d.get("caption"), 160),
                 "section": _clip(d.get("section"), 40)}
    if kind == "table":
        t = _parse_table({"columns": d.get("columns"), "rows": d.get("rows")}, cell_max=SHOW_CELL_MAX)
        full = _parse_table({"columns": d.get("stage_columns") or d.get("columns"),
                             "rows": d.get("stage_rows") or d.get("rows")}, cell_max=SHOW_STAGE_CELL_MAX)
        out.update(columns=t["columns"], rows=t["rows"], n_rows=t["n_rows"], n_cols=t["n_cols"],
                   note=_clip(d.get("note"), 80),
                   stage_columns=full["columns"], stage_rows=full["rows"])
        return _show_audio(d, out)
    src = cc_file_ref(d.get("src"))
    if not src:
        log.info("<ui-card> show 的 src 不是 cc-file://<att id>，显示为不可用: %.120s", d.get("src"))
    out["src"] = src
    return _show_audio(d, out)


def _show_audio(d: dict, out: dict) -> dict:
    """可选的「这一节的讲解录音」（`audio` ＝ `cc-file://<att id>`，`audio_desc` ＝ 播放器上的说明）。
    正常是服务端在这一节 TTS 合成完后补进来的（`closecrab/ui/card_timing.py`），不合格的直接不要。"""
    audio = cc_file_ref(d.get("audio"))
    if audio:
        out["audio"] = audio
        out["audio_desc"] = _clip(d.get("audio_desc"), 40) or out["title"]
    return out


def show_stage_payload(card: UICard, *, deck: str = "", fid: str = "", idx: int = 1, total: int = 1) -> dict:
    """构造 `show` 卡片的动态画板元数据（写入影子行 `row.ui["stage"]`）。非 `show` 卡返回空 dict。

    - `deck`：所属回合日志 id（同 `cc.reply.meta.log`）；`fid`：紧跟此卡的讲解段 fid（建卡即绑定，不等音频合成完）；
    - `idx` / `total`：本回合第几张 / 共几张（1-based）；
    - `table`：仅表格卡带全文结构（≤40 行 × 10 列、单格 ≤300 字），供全屏画板完整显示不截断。
    """
    if card.template != "show":
        return {}
    d = card.data or {}
    stage: dict[str, Any] = {
        "deck": str(deck or ""),
        "fid": str(fid or ""),
        "idx": max(1, int(idx)),
        "total": max(1, int(total)),
        "kind": d.get("kind", "image"),
        "title": d.get("title", ""),
    }
    if d.get("section"):
        stage["section"] = d["section"]
    if d.get("caption"):
        stage["caption"] = d["caption"]
    if d.get("kind") == "table":
        cols = d.get("stage_columns") or d.get("columns") or []
        rows = d.get("stage_rows") or d.get("rows") or []
        tbl: dict[str, Any] = {
            "columns": list(cols[:TABLE_COLS_KEEP]),
            "rows": [list(r[:TABLE_COLS_KEEP]) for r in rows[:TABLE_ROWS_KEEP]],
            "n_rows": int(d.get("n_rows") or len(rows)),
            "n_cols": int(d.get("n_cols") or len(cols)),
        }
        if d.get("note"):
            tbl["note"] = d["note"]
        stage["table"] = tbl
    elif d.get("src"):
        stage["src"] = d["src"]
    return stage


_PARSERS = {"bg_board": _parse_bg_board, "lesson": _parse_lesson, "checklist": _parse_checklist,
            "table": _parse_table, "show": _parse_show}


def parse(obj: Any) -> UICard:
    """标签 JSON → `UICard`。模板不在白名单 / 缺必填字段抛 `CardError`（调用方整张丢掉、写日志）。"""
    if not isinstance(obj, dict):
        raise CardError(obj if isinstance(obj, str) else "内容必须是 JSON 对象")
    tpl = str(obj.get("template") or "").strip()
    if tpl not in TEMPLATES:
        raise CardError(f"template 只支持 {'/'.join(TEMPLATES)}，收到 {tpl[:40]!r}")
    data = obj.get("data")
    if not isinstance(data, dict):
        raise CardError("data 必须是 JSON 对象")
    return UICard(template=tpl, data=_PARSERS[tpl](data))


# ── 卡片 ──────────────────────────────────────────────────────────────────

def _noop_action():  # noqa: ANN202
    """Modal 弹出按钮的 action：本地纯函数（Basic 清单的 `not`），渲染器求值即丢，不回传。
    官方 Swift 渲染器的 Button 在 Modal 的 trigger 里会先跑自己的 action 再弹出（`A2UIButton.swift`），
    用 event 就会多发一条 `cc.ui.action`；Button 的 action 又是必填，所以用这个。"""
    b = a2ui._b
    return b.Action(function_call=b.Not(value=False, catalog_id=None))


def _media_block(N, id_: str, url: str | None, make):  # noqa: ANN001, ANN202
    if url is None:
        return None
    if not url:
        return N.Text(id=id_, variant="caption", text=MEDIA_UNAVAILABLE)
    return make()


def _bg_meta(a: dict) -> str:
    bits = []
    if a.get("area"):
        bits.append(f"负责：{a['area']}")
    if a.get("round") is not None:
        bits.append(f"第 {a['round']} 轮")
    if a.get("version"):
        bits.append(a["version"])
    if a.get("private") is not None:
        bits.append("Private" if a["private"] else "Public")
    return " · ".join(bits)


def _bg_row(N, i: int, a: dict):  # noqa: ANN001, ANN202
    p = f"a{i}_"
    head = f"**{a['name']}**" + (" · 🔒 Private" if a.get("private") else " · Public" if a.get("private") is False else "")
    kids = [N.Text(id=p + "name", text=head)]
    meta = " · ".join(x for x in [f"负责：{a['area']}" if a.get("area") else "",
                                  f"第 {a['round']} 轮" if a.get("round") is not None else "",
                                  f"文档 {a['version']}" if a.get("version") else ""] if x)
    if meta:
        kids.append(N.Text(id=p + "meta", variant="caption", text=meta))
    if a.get("last"):
        kids.append(N.Text(id=p + "last", text=f"最新：{a['last']}"))
    pend = a.get("pending") or []
    if pend:
        # 用 Column 不用 List：官方 Swift 渲染器的竖向 List 自带 ScrollView，而 Modal 的 sheet 本身就包着 ScrollView
        plist = N.Column(id=p + "plist", children=[N.Text(id=f"{p}pi{j}", text=f"{j + 1}. {t}")
                                                   for j, t in enumerate(pend)])
    else:
        plist = N.Text(id=p + "pnone", text="没有未决事项")
    detail = N.Modal(
        id=p + "detail",
        trigger=N.Button(id=p + "detail_btn",      # 跟「看日报」同一种 Button、同一个 variant（default）
                         child=N.Text(id=p + "detail_t", text=f"详情（{len(pend)}）"), action=_noop_action()),
        content=N.Column(id=p + "dcol", children=[
            N.Text(id=p + "dtitle", text=f"**{a['name']} · 未决事项**"),
            N.Text(id=p + "dmeta", variant="caption", text=_bg_meta(a) or a["name"]),
            N.Divider(id=p + "ddiv"),
            plist,
        ]))
    kids.append(N.Row(id=p + "btns", justify="end", children=[
        N.Button(id=f"rep_{i}", child=N.Text(id=p + "rep_t", text="看日报"),
                 action=a2ui.event_action("bg_report", {"agent": i})),
        detail,
    ]))
    return N.Column(id=p + "row", children=kids)


def _bg_build(d: dict, state: str, extra: dict):  # noqa: ANN202, ARG001
    N = a2ui.N
    agents = d["agents"]
    running = [(i, a) for i, a in enumerate(agents) if a["status"] == "running"]
    done = [(i, a) for i, a in enumerate(agents) if a["status"] == "done"]

    def page(key: str, rows: list, empty: str):  # noqa: ANN202
        if not rows:
            return N.Text(id=f"{key}_empty", variant="caption", text=empty)
        kids: list = []
        for k, (i, a) in enumerate(rows):
            if k:
                kids.append(N.Divider(id=f"{key}_div{k}"))
            kids.append(_bg_row(N, i, a))
        return N.Column(id=f"{key}_list", children=kids)   # 不用 List：Swift 的竖向 List 自带 ScrollView

    head = f"**{d['title']}** · {len(running)} 个在跑 · {len(done)} 个已收官"
    kids = [N.Text(id="head", text=head)]
    if d.get("updated"):
        kids.append(N.Text(id="updated", variant="caption", text=f"更新于 {d['updated']}"))
    kids.append(N.Tabs(id="tabs", tabs=[
        a2ui._b.TabItem(title=f"在跑（{len(running)}）", child=page("run", running, "现在没有在跑的助手")),
        a2ui._b.TabItem(title=f"已收官（{len(done)}）", child=page("done", done, "还没有收官的")),
    ]))
    return N.Card(id="root", child=N.Column(id="col", children=kids)), {}


def _lesson_title(d: dict) -> str:
    return f"第 {d['no']} 节" + (f" / 共 {d['total']} 节" if d.get("total") else "") + f" · {d['title']}"


def _lesson_build(d: dict, state: str, extra: dict):  # noqa: ANN202
    N = a2ui.N
    kids: list = [N.Text(id="head", text=f"📖 **{_lesson_title(d)}**")]
    if d.get("thread"):
        kids.append(N.Text(id="thread", text=f"主线：{d['thread']}"))
    img = _media_block(N, "img", d.get("image"), lambda: N.Image(
        id="img", url=d["image"], description=d.get("image_alt") or d["title"], fit="contain",
        variant="mediumFeature"))
    vid = _media_block(N, "vid", d.get("video"), lambda: N.Video(
        id="vid", url=d["video"], **({"posterUrl": d["poster"]} if d.get("poster") else {})))
    aud = _media_block(N, "aud", d.get("audio"), lambda: N.AudioPlayer(
        id="aud", url=d["audio"], description=d.get("audio_desc") or f"第 {d['no']} 节讲课录音"))
    kids += [x for x in (img, vid, aud) if x is not None]
    asked = extra.get("asked") or []
    if asked:
        kids.append(N.Text(id="asked", variant="caption",
                           text=f"已追问 {extra.get('asked_n', len(asked))} 次 · 最近：{_clip(asked[-1], 40)}"))
    if state == "advanced":
        kids.append(N.Text(id="done", variant="caption", text="➡️ 已进入下一节"))
        return N.Card(id="root", child=N.Column(id="col", children=kids)), {}
    ask = N.Modal(
        id="ask",
        trigger=N.Button(id="ask_open", child=N.Text(id="ask_open_t", text="追问…"), action=_noop_action()),
        content=N.Column(id="ask_col", children=[
            N.Text(id="ask_title", text=f"追问 · 第 {d['no']} 节《{d['title']}》"),
            N.TextField(id="ask_q", label="你的问题", value=a2ui.bind("/ask")),
            N.Row(id="ask_btns", justify="end", children=[
                N.Button(id="ask_send", variant="primary", child=N.Text(id="ask_send_t", text="发送"),
                         action=a2ui.event_action("lesson_ask", {"q": a2ui.bind("/ask")}),
                         checks=[a2ui._b.CheckRule(condition=a2ui._b.Required(value=a2ui.bind("/ask"), catalog_id=None),
                                                   message="先写问题")]),
            ]),
        ]))
    kids.append(N.Row(id="btns", justify="end", children=[
        N.Button(id="replay", child=N.Text(id="replay_t", text="重听"), action=a2ui.event_action("lesson_replay")),
        ask,
        N.Button(id="next", variant="primary", child=N.Text(id="next_t", text="下一节"),
                 action=a2ui.event_action("lesson_next")),
    ]))
    return N.Card(id="root", child=N.Column(id="col", children=kids)), {"ask": ""}


def _check_build(d: dict, state: str, extra: dict):  # noqa: ANN202
    N = a2ui.N
    items = d["items"]
    kids: list = [N.Text(id="head", text=f"**{d['title']}**")]
    if state == "submitted":
        got = set(extra.get("checked") or [])
        for i, it in enumerate(items, 1):
            kids.append(N.Text(id=f"t{i}", text=("✅ " if it["label"] in got else "⬜ ") + it["label"]))
        kids.append(N.Text(id="done", variant="caption", text=f"已提交 · {d['done_word']} {len(got)} / {len(items)} 项"))
        return N.Card(id="root", child=N.Column(id="col", children=kids)), {}
    boxes = [N.CheckBox(id=f"c{i}", label=it["label"], value=a2ui.bind(f"/i{i}")) for i, it in enumerate(items, 1)]
    kids.append(N.Column(id="items", children=boxes))   # 不用 List：同 bg_board
    ctx = {f"i{i}": a2ui.bind(f"/i{i}") for i in range(1, len(items) + 1)}
    kids.append(N.Row(id="btns", justify="end", children=[
        N.Button(id="submit", variant="primary", child=N.Text(id="submit_t", text=d["submit"]),
                 action=a2ui.event_action("list_submit", ctx)),
    ]))
    data = {f"i{i}": bool(it["checked"]) for i, it in enumerate(items, 1)}
    return N.Card(id="root", child=N.Column(id="col", children=kids)), data


def _table_cut_text(d: dict) -> str:
    nr, nc = d["n_rows"], d["n_cols"]
    if nr <= TABLE_ROWS_MAX and nc <= TABLE_COLS_MAX:
        return ""
    return (f"共 {nr} 行 × {nc} 列，卡上只显示前 {min(nr, TABLE_ROWS_MAX)} 行 × {min(nc, TABLE_COLS_MAX)} 列，"
            f"{TABLE_CUT_HINT}")


def _table_build(d: dict, state: str, extra: dict):  # noqa: ANN202
    """网格 ＝ `Column`（表头 `Row` ＋ `Divider` ＋ 每行一个 `Row`，行间夹 `Divider`）；每格一个 `Text`、`weight=1` 等宽。
    推荐行：第一格前加「⭐」、整行加粗。Basic 清单没有 Table 组件，这是只用官方组件的拼法。"""
    N = a2ui.N
    ncol = min(len(d["columns"]), TABLE_COLS_MAX)
    rows = d["rows"][:TABLE_ROWS_MAX]
    hi = d.get("highlight")
    kids: list = []
    if d.get("title"):
        kids.append(N.Text(id="head", text=f"**{d['title']}**"))
    grid: list = [N.Row(id="hrow", align="start", children=[
        N.Text(id=f"h{j}", text=f"**{d['columns'][j]}**", weight=1) for j in range(ncol)])]
    grid.append(N.Divider(id="hdiv"))
    for i, r in enumerate(rows):
        if i:
            grid.append(N.Divider(id=f"rdiv{i}"))
        mark = i == hi
        cells = []
        for j in range(ncol):
            t = r[j] or "—"
            if mark:
                t = ("⭐ " if j == 0 else "") + f"**{t}**"
            cells.append(N.Text(id=f"r{i}c{j}", text=t, weight=1))
        grid.append(N.Row(id=f"row{i}", align="start", children=cells))
    kids.append(N.Column(id="grid", align="stretch", children=grid))
    cut = _table_cut_text(d)
    if cut:
        kids.append(N.Text(id="cut", variant="caption", text=cut))
    if d.get("note"):
        kids.append(N.Text(id="note", text=d["note"]))
    acts = d.get("actions") or []
    if state == "picked":
        kids.append(N.Text(id="done", variant="caption", text=f"已选：{extra.get('picked') or '—'}"))
    elif acts:
        btns = []
        for k, a in enumerate(acts):
            kw = {"variant": "primary"} if a["primary"] else {}
            btns.append(N.Button(id=f"act_{k}", child=N.Text(id=f"act_{k}_t", text=a["label"]),
                                 action=a2ui.event_action("table_pick", {"i": k}), **kw))
        kids.append(N.Row(id="btns", justify="end", children=btns))
    return N.Card(id="root", child=N.Column(id="col", children=kids)), {}


def _show_grid(N, p: str, d: dict):  # noqa: ANN001, ANN202
    """show 的表格网格（同 `_table_build` 的拼法，id 带前缀好在 Modal 里再画一份）。"""
    ncol = min(len(d["columns"]), TABLE_COLS_MAX)
    grid: list = [N.Row(id=p + "hrow", align="start", children=[
        N.Text(id=f"{p}h{j}", text=f"**{d['columns'][j]}**", weight=1) for j in range(ncol)])]
    grid.append(N.Divider(id=p + "hdiv"))
    for i, r in enumerate(d["rows"][:TABLE_ROWS_MAX]):
        if i:
            grid.append(N.Divider(id=f"{p}rdiv{i}"))
        grid.append(N.Row(id=f"{p}row{i}", align="start", children=[
            N.Text(id=f"{p}r{i}c{j}", text=r[j] or "—", weight=1) for j in range(ncol)]))
    return N.Column(id=p + "grid", align="stretch", children=grid)


def _show_visual(N, p: str, d: dict, big: bool):  # noqa: ANN001, ANN202
    if d["kind"] == "table":
        return _show_grid(N, p, d)
    if not d.get("src"):
        return N.Text(id=p + "na", variant="caption", text=MEDIA_UNAVAILABLE)
    if d["kind"] == "video":
        return N.Video(id=p + "vid", url=d["src"])
    return N.Image(id=p + "img", url=d["src"], description=d.get("caption") or d["title"], fit="contain",
                   variant="largeFeature" if big else "mediumFeature")


_SHOW_ICON = {"image": "🖼", "video": "🎬", "table": "📊"}


def _show_build(d: dict, state: str, extra: dict):  # noqa: ANN202, ARG001
    """标题 → （节名）→ 可视元素 → 图注 →（表格截断提示）→（这一节的讲解录音 AudioPlayer）→「放大看」（Modal：同一个元素再画一份大的 ＋ 图注）。"""
    N = a2ui.N
    kids: list = [N.Text(id="head", text=f"{_SHOW_ICON[d['kind']]} **{d['title']}**")]
    if d.get("section"):
        kids.append(N.Text(id="sec", variant="caption", text=d["section"]))
    kids.append(_show_visual(N, "v_", d, big=False))
    if d.get("caption"):
        kids.append(N.Text(id="cap", text=d["caption"]))
    cut = _table_cut_text(d) if d["kind"] == "table" else ""
    if d["kind"] == "table" and (cut or d.get("note")):
        kids.append(N.Text(id="cut", variant="caption", text=d.get("note") or cut))
    if d.get("audio"):
        # 这一节的讲解录音（跟聊天里这一节气泡的重播是同一段音频）；先不带推出，合成完原地补上
        kids.append(N.AudioPlayer(id="aud", url=d["audio"], description=d.get("audio_desc") or d["title"]))
    if d["kind"] != "table" and not d.get("src"):
        return N.Card(id="root", child=N.Column(id="col", children=kids)), {}
    zoom_kids = [N.Text(id="z_title", text=f"**{d['title']}**"), _show_visual(N, "z_", d, big=True)]
    if d.get("caption"):
        zoom_kids.append(N.Text(id="z_cap", text=d["caption"]))
    kids.append(N.Row(id="btns", justify="end", children=[N.Modal(
        id="zoom",
        trigger=N.Button(id="zoom_btn", child=N.Text(id="zoom_t", text="放大看"), action=_noop_action()),
        content=N.Column(id="z_col", children=zoom_kids))]))
    return N.Card(id="root", child=N.Column(id="col", children=kids)), {}


_BUILDERS = {"bg_board": _bg_build, "lesson": _lesson_build, "checklist": _check_build, "table": _table_build,
             "show": _show_build}


def build_messages(sid: str, card: UICard, state: str = "open", extra: dict | None = None) -> list[dict]:
    root, data = _BUILDERS[card.template](card.data, state, extra or {})
    return a2ui.surface_messages(sid, root, data)


# ── 文字版（飞书等） ───────────────────────────────────────────────────────

def text_version(card: UICard, state: str = "open", extra: dict | None = None) -> str:
    d, extra = card.data, extra or {}
    if card.template == "bg_board":
        run = [a for a in d["agents"] if a["status"] == "running"]
        done = [a for a in d["agents"] if a["status"] == "done"]
        lines = [f"🤖 {d['title']} · {len(run)} 个在跑 · {len(done)} 个已收官"
                 + (f"（更新于 {d['updated']}）" if d.get("updated") else "")]
        for label, group in (("在跑", run), ("已收官", done)):
            if not group:
                continue
            lines.append(f"【{label}】")
            for a in group:
                meta = _bg_meta(a)
                lines.append(f"• {a['name']}" + (f" — {meta}" if meta else ""))
                if a.get("last"):
                    lines.append(f"  最新：{a['last']}")
                if a.get("pending"):
                    lines.append("  未决：" + "；".join(a["pending"]))
        lines.append("要看谁的日报，回复「看日报 + 名字」。")
        return "\n".join(lines)
    if card.template == "table":
        cols, hi = d["columns"], d.get("highlight")
        lines = [f"📊 {d['title']}"] if d.get("title") else []
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("|" + "---|" * len(cols))
        for i, r in enumerate(d["rows"]):
            cells = [c or "—" for c in r]
            if i == hi:
                cells = [("⭐ " if j == 0 else "") + f"**{c}**" for j, c in enumerate(cells)]
            lines.append("| " + " | ".join(cells) + " |")
        if d["n_rows"] > len(d["rows"]) or d["n_cols"] > len(cols):
            lines.append(f"（原表 {d['n_rows']} 行 × {d['n_cols']} 列，这里只列前 {len(d['rows'])} 行 × {len(cols)} 列）")
        if d.get("note"):
            lines.append(d["note"])
        if state == "picked":
            lines.append(f"✅ 已选：{extra.get('picked') or '—'}")
        elif d.get("actions"):
            lines.append("回复「" + "」或「".join(a["label"] for a in d["actions"]) + "」。")
        return "\n".join(lines)
    if card.template == "show":
        # 文字版不带 src（cc-file 引用对飞书没意义）；图 / 动画本身由同一条回复的 <send-file> 作为附件发到 App
        lines = [f"{_SHOW_ICON[d['kind']]} {d['title']}" + (f"（{d['section']}）" if d.get("section") else "")]
        if d.get("caption"):
            lines.append(d["caption"])
        if d["kind"] == "table":
            cols = d["columns"]
            lines.append("| " + " | ".join(cols) + " |")
            lines.append("|" + "---|" * len(cols))
            lines += ["| " + " | ".join(c or "—" for c in r) + " |" for r in d["rows"]]
            if d.get("note"):
                lines.append(d["note"])
        return "\n".join(lines)
    if card.template == "lesson":
        lines = [f"📖 {_lesson_title(d)}"]
        if d.get("thread"):
            lines.append(f"主线：{d['thread']}")
        for key, label in (("image", "配图"), ("video", "动画"), ("audio", "录音")):
            if key in d:
                lines.append(f"{label}：{d[key] or MEDIA_UNAVAILABLE}")
        if state == "advanced":
            lines.append("➡️ 已进入下一节")
        else:
            lines.append("回复「下一节」「重听」，或者直接追问。")
        return "\n".join(lines)
    got = set(extra.get("checked") or [])
    lines = [f"📝 {d['title']}"]
    for i, it in enumerate(d["items"], 1):
        on = it["label"] in got if state == "submitted" else it["checked"]
        lines.append(f"{i}. {'☑' if on else '☐'} {it['label']}")
    lines.append(f"✅ 已提交：{d['done_word']} {len(got)} 项" if state == "submitted"
                 else f"回复{d['done_word']}的编号（多个用逗号隔开）。")
    return "\n".join(lines)


# ── 回传 ──────────────────────────────────────────────────────────────────

@dataclass
class Answer:
    sentence: str            # 聊天里右边那句、交给模型的正文
    model_text: str          # 交给模型的整段
    state: str               # 新状态（可能不变）
    extra: dict              # 新的 extra
    changed: bool            # 卡片要不要重推


def _model_text(card: UICard, sentence: str, meta: dict) -> str:
    return (f"{sentence}\n[卡片操作 · 来自 <ui-card> {card.template} · "
            f"{json.dumps(meta, ensure_ascii=False)}]")


def resolve(card: UICard, state: str, extra: dict, name: str, src: str, ctx: Any) -> Answer:
    """App 回传的 action → `Answer`。动作不在这个模板的白名单 / 值不合法抛 `ActionRejected`。"""
    allowed = ACTIONS[card.template]
    want = allowed.get(name)
    if want is None or not (src == want or (want.endswith("*") and src.startswith(want[:-1]))):
        raise ActionRejected("bad_action", f"这张卡没有 {name!r} 这个动作")
    if state != "open":
        raise ActionRejected("already_answered", "这张卡已经处理过了")
    ctx = ctx if isinstance(ctx, dict) else {}
    d, extra = card.data, dict(extra or {})

    if name == "bg_report":
        try:
            i = int(src[len("rep_"):])
        except ValueError:
            raise ActionRejected("bad_action", "按钮 id 不对") from None
        if not 0 <= i < len(d["agents"]) or ctx.get("agent") != i:
            raise ActionRejected("bad_value", "没有这个助手")
        a = d["agents"][i]
        sentence = f"[卡片] 看日报：{a['name']}"
        meta = {"name": a["name"], "area": a.get("area") or None, "round": a.get("round"),
                "version": a.get("version") or None, "status": a["status"]}
        return Answer(sentence, _model_text(card, sentence, {k: v for k, v in meta.items() if v is not None}),
                      state, extra, False)

    if name == "table_pick":
        acts = d.get("actions") or []
        try:
            k = int(src[len("act_"):])
        except ValueError:
            raise ActionRejected("bad_action", "按钮 id 不对") from None
        if not 0 <= k < len(acts) or ctx.get("i") != k:
            raise ActionRejected("bad_value", "没有这个按钮")
        a = acts[k]
        sentence = f"[卡片] {a['reply']}"
        extra["picked"] = a["label"]
        meta = {"table": d.get("title") or None, "button": a["label"],
                "highlight": d["rows"][d["highlight"]][0] if d.get("highlight") is not None else None}
        return Answer(sentence, _model_text(card, sentence, {k2: v for k2, v in meta.items() if v is not None}),
                      "picked", extra, True)

    if card.template == "lesson":
        where = f"第 {d['no']} 节《{d['title']}》"
        meta = {"no": d["no"], "title": d["title"]}
        if d.get("thread"):
            meta["thread"] = d["thread"]
        if name == "lesson_next":
            sentence = "[卡片] 下一节"
            return Answer(sentence, _model_text(card, f"{sentence}（刚讲完{where}）", meta), "advanced", extra, True)
        if name == "lesson_replay":
            sentence = f"[卡片] 重听{where}"
            return Answer(sentence, _model_text(card, sentence, meta), state, extra, False)
        q = ctx.get("q")
        if not isinstance(q, str) or not q.strip():
            raise ActionRejected("bad_value", "问题不能是空的")
        q = _clip(q, ASK_MAX)
        sentence = f"[讲课追问] {where}：{q}"
        body = sentence + (f"\n（这一节的主线：{d['thread']}）" if d.get("thread") else "")
        asked = (list(extra.get("asked") or []) + [q])[-ASKED_KEEP:]
        extra.update(asked=asked, asked_n=int(extra.get("asked_n") or 0) + 1)
        return Answer(sentence, _model_text(card, body, meta), state, extra, True)

    # checklist
    items = d["items"]
    keys = {f"i{i}" for i in range(1, len(items) + 1)}
    if any(k not in keys for k in ctx):
        raise ActionRejected("bad_value", "有不在这张卡上的项")
    if any(not isinstance(v, bool) for v in ctx.values()):
        raise ActionRejected("bad_value", "勾选值必须是 true / false")
    picked = [it["label"] for i, it in enumerate(items, 1) if ctx.get(f"i{i}") is True]
    rest = [it["label"] for i, it in enumerate(items, 1) if ctx.get(f"i{i}") is not True]
    sentence = f"{d['title']}{d['done_word']}：{'、'.join(picked)}" if picked else f"{d['title']}：一项都没勾"
    extra["checked"] = picked
    return Answer(sentence, _model_text(card, sentence, {"checked": picked, "unchecked": rest}),
                  "submitted", extra, True)
