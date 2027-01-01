"""一行步骤的「完整版」：工具调用的完整参数 ＋ 工具结果的头尾 —— App 步骤页「点一行展开」的料。

Chris 2026-12-15 07:26：「你看这个显示的是不是有截断？」—— 步骤页里 Bash 命令在中间断掉
（`scan.py > scan2.py && py)`），结果只有一行、截 100 字。那是 `format_step` 给 Firestore / 飞书卡片 /
实时推送用的一行摘要，**本来就该短**（Claude Code CLI 默认也是省略显示、ctrl+o 展开）。
这里做的就是那个「展开」：

- **只放内存**（`TurnStepStore`），Firestore 日志不变（文档 1 MiB 上限，一轮几百个结果放不下）；
- 每个工具调用留**完整参数**（Bash 完整命令、Read/Edit/Write 的路径和关键参数、Agent 的描述和 prompt 前 2000 字）；
- 每个结果留**头 40 行 ＋ 尾 20 行**、总长 ≤ 8 KB，中间写「… 省略 N 行 …」；
- 返回前**脱敏**（token / key= / password / Bearer / 私钥块 / 常见云厂商密钥格式）—— 记的时候就脱，
  内存里根本不存原文。

纯逻辑，不碰 IO，能直接单测（`tests/test_step_detail.py`）。
"""
from __future__ import annotations

import json as _json
import re
from typing import Optional

from .step_format import _first

__all__ = ["step_details", "call_detail", "result_detail", "head_tail", "redact", "strip_ansi",
           "OUT_HEAD", "OUT_TAIL", "OUT_MAX_BYTES", "CMD_MAX", "PROMPT_MAX", "detail_bytes"]

#: 结果留头几行 ＋ 尾几行（中间一行「… 省略 N 行 …」）。
OUT_HEAD = 40
OUT_TAIL = 20
#: 结果拼好后的 UTF-8 字节上限（行数没超、但单行巨长时按字节再切一次）。
OUT_MAX_BYTES = 8 * 1024
#: 命令 / 参数的字符上限。Bash 命令「完整」保存，但带一整段 heredoc 的命令能有几十 KB ——
#: 超过这个数也按头尾切（头 2/3、尾 1/3），中间写「… 省略 N 字 …」。
CMD_MAX = 16_000
#: Agent 的 prompt 留前多少字。
PROMPT_MAX = 2000
#: Edit 的 old/new、Write 的内容各自的字节上限（照结果的头尾规则切）。
EDIT_MAX_BYTES = 3 * 1024

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def strip_ansi(s: str) -> str:
    """去掉 ANSI 转义（颜色 / 光标 / OSC 标题）和别的控制字符（保留换行和 tab）；`\\r\\n` → `\\n`。"""
    s = _ANSI_RE.sub("", s or "")
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("", s)


# ── 脱敏 ───────────────────────────────────────────────────────────────
#
# 仓库里原有的两个「脱敏」都不适用：`scripts/firestore-dump.py` 的 `redact` 按**字段名**整值替换（结构化数据），
# `channels/web.py` 的 `sanitize_outbound` 删的是内部地址不是凭据。这里是对**自由文本**按模式替换。
# 宁可多脱：误伤一个长得像 key 的值只是看不到，漏一个真 key 就进了手机。

MASK = "[已脱敏]"

_SECRET_KEY = (r"(?:[A-Za-z0-9_.-]*?(?:token|secret|password|passwd|passphrase|pwd|api[_-]?key|apikey"
               r"|access[_-]?key|private[_-]?key|client[_-]?secret|auth[_-]?key|credentials?|session[_-]?key)"
               r"|key)")

_REDACT_RULES: list[tuple[re.Pattern, str]] = [
    # PEM 私钥块（整块）
    (re.compile(r"-----BEGIN ([A-Z0-9 ]*)PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
     r"-----BEGIN \1PRIVATE KEY----- " + MASK + r" -----END \1PRIVATE KEY-----"),
    # Authorization 头
    # （值里得带数字，不然「Basic authentication」这种正文也被吃掉）
    (re.compile(r"\b(Bearer|Basic|bearer|[Tt]oken)\s+(?=[A-Za-z._~+/=-]*\d)[A-Za-z0-9._~+/=-]{8,}"), r"\1 " + MASK),
    # URL 里的 user:password@
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+):[^\s@/]+@"), r"\1:" + MASK + "@"),
    # 命令行参数 --token xxx / --password=xxx
    (re.compile(r"(?i)(--?(?:[a-z0-9-]*-)?(?:token|password|passwd|secret|api-key|apikey|access-key|private-key))"
                r"(=|\s+)(?!-)(\"[^\"]*\"|'[^']*'|\S+)"), r"\1\2" + MASK),
    # 键值：key=xxx / token: xxx / "api_key": "xxx" / export FOO_TOKEN=xxx
    (re.compile(r"(?i)(?<![A-Za-z0-9])(" + _SECRET_KEY + r")(?![A-Za-z0-9])([\"']?\s*[:=]\s*)"
                r"(\"[^\"\n]{4,}\"|'[^'\n]{4,}'|[^\s\"',;&|)}\]]{4,})"),
     r"\1\2" + MASK),
    # 常见格式的密钥（不靠前面的键名也认）
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}"), MASK),                       # Anthropic / OpenAI
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"), MASK),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), MASK),                                  # AWS access key id
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}"), MASK),                                         # Google API key
    (re.compile(r"\bya29\.[0-9A-Za-z._-]{20,}"), MASK),                                     # Google OAuth access token
    (re.compile(r"\b1//0[0-9A-Za-z_-]{20,}"), MASK),                                        # Google refresh token
    (re.compile(r"\bxox[abprs]-[0-9A-Za-z-]{10,}"), MASK),                                  # Slack
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), MASK),  # JWT
]


def redact(s: str) -> str:
    """把常见凭据换成 `[已脱敏]`。键名留着（看得出那里本来有个什么），只换值。"""
    if not s:
        return s
    for pat, repl in _REDACT_RULES:
        s = pat.sub(repl, s)
    return s


# ── 头尾截取 ───────────────────────────────────────────────────────────

def _omit_lines(n: int) -> str:
    return f"… 省略 {n} 行 …"


def _omit_chars(n: int) -> str:
    return f"… 省略 {n} 字 …"


def _cut_bytes_head(s: str, limit: int) -> str:
    """前面一截，UTF-8 不超过 `limit` 字节，切在字符边界；能落在换行上就落在换行上。"""
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s
    head = b[:limit].decode("utf-8", errors="ignore")
    nl = head.rfind("\n")
    return head[: nl + 1] if nl >= len(head) * 0.6 else head


def _cut_bytes_tail(s: str, limit: int) -> str:
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s
    tail = b[len(b) - limit:].decode("utf-8", errors="ignore")
    nl = tail.find("\n")
    return tail[nl + 1:] if 0 <= nl <= len(tail) * 0.4 else tail


def head_tail(text: str, head: int = OUT_HEAD, tail: int = OUT_TAIL,
              max_bytes: int = OUT_MAX_BYTES) -> tuple[str, int, int]:
    """（截好的字, 原文共几行, 省掉了几行）。

    先按行：超过 head+tail 行就留头 `head` 行、尾 `tail` 行，中间一行「… 省略 N 行 …」；
    再按字节：拼好还超过 `max_bytes`（几行巨长的行）就头留约 60%、尾留约 35%，中间「… 省略 N 字 …」。
    """
    text = strip_ansi(text or "").rstrip("\n")
    lines = text.split("\n") if text else []
    total = len(lines)
    omitted = 0
    if total > head + tail:
        omitted = total - head - tail
        h, t = "\n".join(lines[:head]), "\n".join(lines[-tail:]) if tail else ""
    else:
        h, t = text, ""
    out = h + (("\n" + _omit_lines(omitted) + ("\n" + t if t else "")) if omitted else "")
    if len(out.encode("utf-8")) <= max_bytes:
        return out, total, omitted
    # 按字节再切：头尾各自切，省掉的字数按原来那两截算
    whole = h + "\n" + t if omitted else h
    hh = _cut_bytes_head(h, int(max_bytes * 0.6))
    tt = _cut_bytes_tail(t if omitted else h[len(hh):], int(max_bytes * 0.35))
    dropped = len(whole) - len(hh) - len(tt) - (1 if omitted else 0)
    mid = _omit_lines(omitted) + "，" + _omit_chars(max(dropped, 0)) if omitted else _omit_chars(max(dropped, 0))
    out = hh.rstrip("\n") + "\n" + mid + ("\n" + tt.lstrip("\n") if tt else "")
    return out, total, omitted


def _clip_chars(s: str, limit: int) -> str:
    """字符数超过 `limit` 就头 2/3 ＋「… 省略 N 字 …」＋ 尾 1/3。"""
    if len(s) <= limit:
        return s
    h = int(limit * 2 / 3)
    t = limit - h
    return s[:h] + "\n" + _omit_chars(len(s) - h - t) + "\n" + s[len(s) - t:]


def _val(v) -> str:  # noqa: ANN001
    if isinstance(v, str):
        return v
    try:
        return _json.dumps(v, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(v)


# ── 工具调用 / 结果 → 详情 ─────────────────────────────────────────────

def call_detail(name: str, inp: dict) -> str:
    """一个工具调用的完整参数（已脱敏）。Bash 是命令本身，别的是「键: 值」一行一个。"""
    inp = inp if isinstance(inp, dict) else {}
    if name == "Bash" and "command" in inp:
        text = _clip_chars(str(inp.get("command") or ""), CMD_MAX)
    elif name in ("Read", "Write", "Edit") and "file_path" in inp:
        parts = [str(inp.get("file_path") or "")]
        for k in ("offset", "limit", "pages", "replace_all"):
            if inp.get(k) not in (None, "", False):
                parts.append(f"{k}: {_val(inp[k])}")
        if name == "Edit":
            for k in ("old_string", "new_string"):
                if k in inp:
                    body, n, _ = head_tail(str(inp.get(k) or ""), max_bytes=EDIT_MAX_BYTES)
                    parts.append(f"── {k}（{n} 行）──\n{body}")
        elif name == "Write" and "content" in inp:
            body, n, _ = head_tail(str(inp.get("content") or ""), max_bytes=EDIT_MAX_BYTES)
            parts.append(f"── content（{n} 行）──\n{body}")
        text = "\n".join(parts)
    elif name in ("Agent", "Task"):
        parts = []
        for k in ("description", "subagent_type", "model", "run_in_background"):
            if inp.get(k) not in (None, "", False):
                parts.append(f"{k}: {_val(inp[k])}")
        prompt = str(inp.get("prompt") or "")
        if prompt:
            more = len(prompt) - PROMPT_MAX
            parts.append("── prompt ──\n" + prompt[:PROMPT_MAX] + (f"\n{_omit_chars(more)}" if more > 0 else ""))
        text = "\n".join(parts)
    else:
        text = "\n".join(f"{k}: {_clip_chars(_val(v), 2000)}" for k, v in inp.items())
        text = _clip_chars(text, CMD_MAX)
    return redact(strip_ansi(text))


def _result_text(content) -> str:  # noqa: ANN001
    """tool_result 的 content 拼成字：字符串原样；块数组只取 text 块（图片写一行占位）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    out.append(str(b.get("text") or ""))
                elif b.get("type") == "image":
                    out.append("[图片]")
            elif isinstance(b, str):
                out.append(b)
        return "\n".join(out)
    return ""


def result_detail(text: str, *, err: bool = False, tool_use_id: str = "") -> dict:
    body, n, omitted = head_tail(text)
    d = {"k": "res", "out": redact(body), "lines": n, "omitted": omitted, "err": bool(err)}
    if tool_use_id:
        d["id"] = tool_use_id
    return d


def step_details(d: dict) -> list[Optional[dict]]:
    """跟 `format_step(d)` 逐条对应的详情（说的话那几行是 None）。

    - 工具调用：`{k: "call", tool, cmd, id}`
    - 工具结果：`{k: "res", out, lines, omitted, err, id?}`（`id` ＝ 它回的那个 tool_use id，用来配对）

    规则必须跟 `format_step` 一条一条对上（哪种 block 出一行），`test_step_detail` 钉着。
    """
    out: list[Optional[dict]] = []
    t = d.get("type", "")
    if t == "assistant":
        for block in (d.get("message", {}) or {}).get("content", []) or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type", "")
            if bt == "text" and (block.get("text", "") or "").strip():
                out.append(None)
            elif bt == "tool_use":
                name = str(block.get("name", "") or "")
                out.append({"k": "call", "tool": name, "cmd": call_detail(name, block.get("input", {}) or {}),
                            "id": str(block.get("id") or "")})
    elif t == "user":
        content = (d.get("message", {}) or {}).get("content", "")
        raw = _first(content)
        if raw and raw.strip():
            tid, err = "", False
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        tid, err = str(b.get("tool_use_id") or ""), bool(b.get("is_error"))
                        break
            out.append(result_detail(_result_text(raw), err=err, tool_use_id=tid))
    return out


def detail_bytes(det: dict) -> int:
    """这条详情大约占多少内存（只数正文，够做上限账）。"""
    return len((det.get("cmd") or "").encode("utf-8")) + len((det.get("out") or "").encode("utf-8")) + 64
