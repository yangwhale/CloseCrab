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

"""App「引用」第一期的纯逻辑（2026-12-15，Chris 23:25 拍板「6 点全按推荐」）。

设计稿：App 仓库 `docs/quote-design.md`（R1–R16）。这里只放不碰网络、不碰房间的部分，
`channels/livekit.py` 调它：

    parse_quote      App 送来的 `quote` 对象（`cc.post` 的字段 / `cc.voice` 的 attribute `cc.quote`）→ 白名单后的 dict
    title            `[引用消息 · 你的回复]` 那一行（R8：比飞书多写「谁的什么」）
    truncate         ≤ 2000 字原样；超了留前 1500 ＋ 后 400，中间一行写省略了多少字（R9）
    block            交给 bot 的引用块：标题行 ＋ `> ` 引用（文字 / 语音），或标题行 ＋ `[Attached …]`（文件 / 图片，R10）
    preview          影子 / `cc.line.quote` 里存的那份：只留白名单键，文字截 200 字，**没有服务器路径**（R14）
    echo_line        飞书回显的第二行「「引用 Jarvis：…」」（R16）
    is_control_body  用户自己的正文是不是急停词 / 播放口令 / 文本命令（R11：这种情况引用整个不带）

格式跟飞书引用回复（`host.py` 里 `[引用消息]\\n> …\\n\\n正文`）同一个套路，所有 worker 都认识。
"""

from __future__ import annotations

import json as _json
import logging
import re
from typing import Optional

log = logging.getLogger("closecrab.voice.app_quote")

#: 数据包 bot → 其他 App：一行聊天带的引用（紧挨在对应那条 `lk.transcription` 之前发，同 `cc.line.atts`）。
LINE_QUOTE_TOPIC = "cc.line.quote"
#: `<房间>-speaker` 的参与者属性：服务端支持哪些能力（JSON 数组）。新 App 看到 `quote` 才走结构化引用，
#: 否则把引用折进正文（R15）。以后加能力往这个数组里加。
CAPS_ATTR = "cc.caps"
CAPS = ("quote", "react", "pipeline2", "stop", "cancel", "voiceack", "resubmit", "voiceatts", "a2ui", "voice",
        "lecture_mode", "live_stage")   # live_stage ＝ 讲课投屏 show 卡带 stage 元数据（deck/fid/idx/total/table 全文）且支持 cc.playback.skip(scope="section") 与 replay(queue=[...])（2027-01-01）； lecture_mode ＝ 多媒体讲课模式开关（cc.profile.set 收 lecture_media、参与者属性 cc.lecture_media="1"|"0"、/api/rooms 带 lecture_media，2027-01-01）； voice ＝ `cc.profile.set` 收 `voice`（App 给每个 bot 换 TTS 声音，12-31）； a2ui ＝ 有 `cc.ui` 卡片流 ＋ `cc.ui.action`，卡片是影子里的 `cck-` 行、带 `ui` 字段（A2UI v1.0，12-29）； voiceatts ＝ `cc.voice` 认 attribute `cc.atts` / `cc.text`（按住说话带上输入框里的附件和字，合成一条，Chris 12-21）； resubmit ＝ 有 cc.line.resubmit（已取消的按原编号重发，12-17）； voiceack ＝ `cc.line.get ccv-<clip>` 在语音收 / 转写期间回 pending（App 凭它判「没有送达」，12-17）； react ＝ 表情回应（`app_react`，2026-12-16）；pipeline2 ＝ 聊天页重写的服务端（行带 oseq/trev/rrev、cc.history latest、cc.line.get，设计稿 app-chat-pipeline S10）；stop ＝ 有 cc.turn.stop（长按「处理中」卡片停这一轮）；cancel ＝ 有 cc.line.cancel（取消排队中的消息）
#: `cc.voice` 字节流 attributes 里带引用的键（值是 `quote` 对象的 JSON 字符串）。
VOICE_ATTR = "cc.quote"

FROMS = ("bot", "me", "notice")
KINDS = ("text", "voice", "image", "file")
ATT_KINDS = ("image", "file")

#: 交给 bot 之前的截断（R9）。
LIMIT = 2000
HEAD = 1500
TAIL = 400
#: App 送来的引用文字服务端最多收这么多（App 自己截 1500；再长就是不守约，照截断规则处理）。
IN_TEXT_MAX = 6000
#: 影子 / `cc.line.quote` 里的预览只留 200 字（显示两行够了，跳回原文靠 id）。
PREVIEW_MAX = 200
NAME_MAX = 40
ECHO_MAX = 60

#: 段 id：`ccr-…` / `cca-…` / `ccv-…` / 本机 UUID 等。比附件的 REF_RE 宽一点（字节流 id 可能带冒号）。
_ID_RE = re.compile(r"^[0-9A-Za-z_.:-]{1,128}$")
_ATT_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")   # 同 app_files.REF_RE


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "…"


def parse_quote(raw) -> Optional[dict]:  # noqa: ANN001
    """App 送来的引用 → 干净的 dict；不合法返回 None（调用方照常发正文，只是不带引用）。

    `raw` 可以是 dict（`cc.post` 里的字段）或 JSON 字符串（`cc.voice` 的 attribute）。
    输出键：`id from name kind part text att`（`att` ＝ `{id, kind, name}`，只有文件 / 图片有）。
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, (str, bytes)):
        try:
            raw = _json.loads(raw)
        except Exception:  # noqa: BLE001
            log.warning("引用 JSON 解析失败，忽略这条引用", exc_info=True)
            return None
    if not isinstance(raw, dict):
        return None
    if raw.get("v", 1) != 1:
        log.warning("引用版本 %r 不认识，忽略", raw.get("v"))
        return None
    qid, frm, kind = raw.get("id"), raw.get("from"), raw.get("kind")
    if not isinstance(qid, str) or not _ID_RE.fullmatch(qid):
        return None
    if frm not in FROMS or kind not in KINDS:
        return None
    name = raw.get("name")
    name = _clip(name, NAME_MAX) if isinstance(name, str) else ""
    text = raw.get("text")
    text = text.strip()[:IN_TEXT_MAX] if isinstance(text, str) else ""
    out: dict = {"id": qid, "from": frm, "name": name, "kind": kind,
                 "part": raw.get("part") is True, "text": text}
    if kind in ("text", "voice"):
        if not text:
            return None
    else:
        att = raw.get("att")
        if not isinstance(att, dict) or not isinstance(att.get("id"), str) \
                or not _ATT_ID_RE.fullmatch(att["id"]):
            return None
        akind = att.get("kind") if att.get("kind") in ATT_KINDS else kind
        aname = att.get("name") if isinstance(att.get("name"), str) else ""
        out["att"] = {"id": att["id"], "kind": akind, "name": aname[:200]}
    return out


def title(q: dict, *, expired_name: Optional[str] = None) -> str:
    """标题行。`expired_name` 给了 ＝ 引用的文件服务端已经清理掉了，写进标题里明说（设计 §3.3）。"""
    frm, kind = q.get("from"), q.get("kind")
    if kind in ("image", "file"):
        word = "图片" if kind == "image" else "文件"
        who = "你发的" if frm == "bot" else "我发的"
        if expired_name is not None:
            nm = f" {expired_name}" if expired_name else ""
            return f"[引用消息 · {who}{word}{nm}（服务端已清理，内容拿不到了）]"
        return f"[引用消息 · {who}{word}]"
    if frm == "notice":
        return "[引用消息 · 提示]"
    if frm == "me":
        return "[引用消息 · 我说的（语音转写）]" if kind == "voice" else "[引用消息 · 我说的]"
    return "[引用消息 · 你的回复中的一段]" if q.get("part") else "[引用消息 · 你的回复]"


def truncate(text: str) -> str:
    """≤ LIMIT 字原样；超了留前 HEAD 字 ＋ 后 TAIL 字，中间一行 `……（中间省略 N 字）……`。"""
    text = text or ""
    if len(text) <= LIMIT:
        return text
    omitted = len(text) - HEAD - TAIL
    return f"{text[:HEAD]}\n……（中间省略 {omitted} 字）……\n{text[-TAIL:]}"


def quote_lines(text: str) -> str:
    """每行前面加 `> `；空行写成 `>`，保证整块不断。"""
    return "\n".join(f"> {ln}" if ln.strip() else ">" for ln in (text or "").split("\n"))


def source_text(q: dict, shadow_row: Optional[dict]) -> str:
    """引用文字从哪来（设计 §3.2）：整条引用、影子里找得到那一行、而且那行是纯文字 ⇒ 用影子里的原文
    （服务端为准，不怕 App 截过）；否则用 App 给的。带附件的行影子文字里有「[图片] 名」标签，不用它。"""
    if (not q.get("part") and shadow_row and not shadow_row.get("atts")
            and isinstance(shadow_row.get("text"), str) and shadow_row["text"].strip()):
        return shadow_row["text"].strip()
    return q.get("text") or ""


def block(q: dict, *, full_text: str = "", attached_line: Optional[str] = None) -> str:
    """交给 bot 的引用块（不含后面的空行和正文）。

    文字 / 语音：标题行 ＋ `> ` 块（`full_text` 截断后）。
    文件 / 图片：`attached_line` 给了（附件还在）⇒ 标题行 ＋ 那一行 `[Attached …(saved at …)]`（不加 `> `，
    跟普通附件行逐字一样）；没给 ⇒ 过期写法的标题行一行。
    """
    if q.get("kind") in ("image", "file"):
        if attached_line:
            return f"{title(q)}\n{attached_line}"
        return title(q, expired_name=(q.get("att") or {}).get("name", ""))
    return f"{title(q)}\n{quote_lines(truncate(full_text or q.get('text') or ''))}"


def with_body(quote_block: str, body: str) -> str:
    """引用块 ＋ 空一行 ＋ 正文（正文可空：只带附件、或语音转写）。"""
    body = body or ""
    return f"{quote_block}\n\n{body}" if body else quote_block


PREVIEW_KEYS = ("id", "from", "name", "kind", "part", "text", "att")


def preview(q: Optional[dict]) -> Optional[dict]:
    """影子行 / `cc.line.quote` 里的那份：白名单键、文字截 200 字、**不含服务器路径**。"""
    if not isinstance(q, dict) or not isinstance(q.get("id"), str) or not q.get("id"):
        return None
    out: dict = {}
    for k in PREVIEW_KEYS:
        v = q.get(k)
        if v is None:
            continue
        if k == "part":
            if v is True:
                out["part"] = True
        elif k == "att":
            if isinstance(v, dict) and isinstance(v.get("id"), str):
                out["att"] = {kk: str(v[kk])[:200] for kk in ("id", "kind", "name")
                              if isinstance(v.get(kk), str)}
        elif k == "text":
            if isinstance(v, str) and v.strip():
                out["text"] = _clip(v, PREVIEW_MAX)
        elif isinstance(v, str):
            out[k] = v[:200] if k != "name" else v[:NAME_MAX]
    if out.get("from") not in FROMS or out.get("kind") not in KINDS:
        return None
    return out


def line_quote_payload(seg_id: str, q: dict) -> bytes:
    return _json.dumps({"v": 1, "id": seg_id, "quote": q}, ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")


def caps_value() -> str:
    return _json.dumps(list(CAPS), separators=(",", ":"))


def _who(q: dict) -> str:
    frm = q.get("from")
    if frm == "me":
        return "我"
    if frm == "notice":
        return "提示"
    return q.get("name") or "bot"


def echo_line(q: Optional[dict]) -> str:
    """飞书回显的第二行：「「引用 Jarvis：方案 B 的显存估算是…」」。文件写「[文件] 名」，图片「[图片] 名」。"""
    if not isinstance(q, dict):
        return ""
    kind = q.get("kind")
    if kind in ("image", "file"):
        nm = (q.get("att") or {}).get("name", "")
        what = f"{'[图片]' if kind == 'image' else '[文件]'} {nm}".rstrip()
    else:
        what = ("[语音] " if kind == "voice" else "") + (q.get("text") or "").replace("\n", " ")
    return f"「引用 {_who(q)}：{_clip(what, ECHO_MAX)}」"


# ── R11：急停词 / 命令只看用户自己的正文 ────────────────────────────────────

_EXIT_WORDS = {"exit", "quit", "bye", "退出", "结束"}
_BOTCORE_COMMANDS = {"/cardsync", "/lecture", "/lstatus", "/lon", "/loff"}


def is_control_body(text: str) -> bool:
    """正文本身是不是一条控制口令：急停词（整句）、播放口令（整句）、`/命令`、退出。

    是的话这一条**不带引用**交给 bot —— 跟没引用时逐字一样，急停 / 命令的判断不会被前面的引用块挡住
    （飞书那边引用 ＋「停」就失效，设计 §0.1 发现 1）。判不了（模块导入失败）一律当不是。
    """
    t = (text or "").strip()
    if not t:
        return False
    if t.lower() in _EXIT_WORDS:
        return True
    try:
        from ..core import playback_commands, stop_commands
        if stop_commands.match(t) or playback_commands.match(t):
            return True
    except Exception:  # noqa: BLE001
        log.warning("急停 / 播放口令判定失败，当普通正文", exc_info=True)
    first = t.split()[0].lower()
    if first.startswith("/"):
        if first in _BOTCORE_COMMANDS:
            return True
        try:
            from ..channels.host import _TEXT_COMMANDS
            return first in _TEXT_COMMANDS
        except Exception:  # noqa: BLE001
            log.debug("读不到主通道文本命令表，按 / 开头判", exc_info=True)
            return len(first) > 1 and "/" not in first[1:]
    return False
