"""一条 stream-json 事件 → 几行「过程」文字（steps），以及跟 steps 有关的几条小规则。

原来 `_format_step` 是 `BotCore._handle_message_locked` 里的局部函数；2026-12-14 做 App
步骤详情页时抽出来，好单测、好复用（状态机要拿它算子 agent 的「最新一步」）。

这一行同时送三个地方：App（`cc.bot.step`，每行截 180）、飞书进度卡片（最后 20 行）、
Firestore 日志 `steps`（每行截 500，头 50 ＋ 尾 150，见 `cap_steps`）。

纯逻辑，不碰 IO。
"""
from __future__ import annotations

import re

__all__ = [
    "STEP_EMOJI", "format_step", "short_tu", "spawns_in", "cap_steps",
    "omit_marker", "parse_omit", "STEPS_HEAD", "STEPS_TAIL", "is_tool_line",
    "pure_user_text",
]

STEP_EMOJI = {
    "Read": "📖", "Write": "✏️", "Edit": "✏️",
    "Bash": "⚡", "Grep": "🔍", "Glob": "🔍",
    "Agent": "🤖", "WebSearch": "🌐", "WebFetch": "🌐",
    "TodoWrite": "📝", "Skill": "🎯",
    "GitHub": "🐙", "Wiki": "📚", "Jina": "🔍",
    "Context7": "📖", "Playwright": "🎭",
}

#: Firestore 日志 `steps` 的上限：保留开头 50 行 ＋ 最后 150 行，中间换成一行「省略 N 行」。
#: 原来是 `steps[:200]` —— 留头丢尾，长任务最后那段（结论）反而进不了日志，
#: 而且过了 200 行实时更新就不再变（Chris 2026-12-14 拍板改头尾）。
STEPS_HEAD = 50
STEPS_TAIL = 150

_OMIT_RE = re.compile(r"^⋯ 省略 (\d+) 行 ⋯$")


#: 用户那句话前面通道加的标记：`[channel: voice]`、`[当前时间: …]`、`[from: 飞书私聊]`、`[来自 …]`。
_USER_TAG_RE = re.compile(r"\[(?:channel|当前时间|from|来自)[^\]]*\]\s*")


def pure_user_text(text: str) -> str:
    """用户原话去掉通道标记 —— 「这一轮的任务」就是它（App 步骤详情页顶上那行「任务：」）。

    BotCore 一轮开始时用它（也拿长度判要不要做 S1 回忆）；`cc.turn.steps` 从 Firestore
    读历史轮次时也用它 —— 日志 `user` 存的是带标记的原文，不去掉的话「任务：」后面
    先是一串 `[channel: voice] [当前时间: …]`，正文被挤到看不见。
    """
    return _USER_TAG_RE.sub("", text or "").strip()


def omit_marker(n: int) -> str:
    """中间被省掉的那一行。App / Control Board 认这个格式画成灰字分隔条。"""
    return f"⋯ 省略 {n} 行 ⋯"


def parse_omit(line: str) -> int | None:
    """是省略行就返回省了几行，否则 None。"""
    m = _OMIT_RE.match(line or "")
    return int(m.group(1)) if m else None


def cap_steps(steps: list[str], head: int = STEPS_HEAD, tail: int = STEPS_TAIL,
              width: int = 500) -> list[str]:
    """头 `head` 行 ＋ 省略行 ＋ 尾 `tail` 行；不超过 head+tail 原样返回（每行截 `width`）。

    省略行只在真省了东西时出现，所以结果最多 head+tail+1 行。
    """
    if len(steps) <= head + tail:
        return [s[:width] for s in steps]
    omitted = len(steps) - head - tail
    return ([s[:width] for s in steps[:head]] + [omit_marker(omitted)]
            + [s[:width] for s in steps[-tail:]])


def short_tu(tool_use_id: str) -> str:
    """Agent 调用 id 的短钥匙 —— `cc.bot.step.sub`、`tasks[].tu`、`spawn[].sub` 三处同一把。

    ⚠️ **取后 12 位，不是前 12 位。** Vertex 上的 id 长这样 `toolu_vrtx_013qSNEGm3siYVuQ4p1mKPYT`，
    前 12 位全是 `toolu_vrtx_0`，所有子 agent 撞成同一个（2026-12-14 查 bot.log 确认）。
    App 在这之前解了 `sub` 但没用，所以改口径不影响已装的 App。
    """
    s = str(tool_use_id or "")
    return s[-12:]


def _first(content) -> str | None:  # noqa: ANN001
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                raw = block.get("content", "")
                return raw if isinstance(raw, str) else None
    return None


def format_step(d: dict) -> list[str]:
    """从原始 stream-json 事件提取 step 文本，返回新增的 step 列表。

    保留完整路径和关键信息，但不展示 raw 文件内容（行号、diff 原文）。
    （逐字搬自 `bot.py` 原来那个局部函数。）
    """
    new_steps: list[str] = []
    t = d.get("type", "")
    if t == "assistant":
        for block in (d.get("message", {}) or {}).get("content", []) or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type", "")
            if bt == "text" and (block.get("text", "") or "").strip():
                # 保留完整段落（含 \n\n 段落分隔），截断到 500 字符。
                preview = block["text"].strip()[:500]
                new_steps.append(f"💬 {preview}")
            elif bt == "tool_use":
                name = block.get("name", "")
                inp = block.get("input", {}) or {}
                emoji = STEP_EMOJI.get(name, "🔧")
                if name in ("Read", "Write", "Edit") and "file_path" in inp:
                    fpath = inp["file_path"]
                    if name == "Edit" and "old_string" in inp:
                        old_lines = inp["old_string"].count("\n") + 1
                        new_lines = inp.get("new_string", "").count("\n") + 1
                        new_steps.append(f"{emoji} Edit: `{fpath}` ({old_lines}→{new_lines} 行)")
                    else:
                        new_steps.append(f"{emoji} {name}: `{fpath}`")
                elif name == "Bash" and "command" in inp:
                    cmd = inp["command"].split("\n")[0][:150]
                    new_steps.append(f"{emoji} Bash: `{cmd}`")
                elif name == "Grep" and "pattern" in inp:
                    detail = f"/{inp['pattern'][:60]}/"
                    if inp.get("path"):
                        detail += f" in {inp['path']}"
                    new_steps.append(f"{emoji} Grep: {detail}")
                elif name == "Glob" and "pattern" in inp:
                    detail = inp["pattern"]
                    if inp.get("path"):
                        detail += f" in {inp['path']}"
                    new_steps.append(f"{emoji} Glob: {detail}")
                elif name == "Agent":
                    detail = (inp.get("description", "") or inp.get("prompt", "")[:80])[:80]
                    new_steps.append(f"{emoji} Agent: {detail}")
                elif name == "WebSearch":
                    new_steps.append(f"{emoji} WebSearch: {inp.get('query', '')[:100]}")
                elif name == "WebFetch":
                    new_steps.append(f"{emoji} WebFetch: {inp.get('url', '')[:100]}")
                else:
                    params = ", ".join(f"{k}={str(v)[:60]}" for k, v in list(inp.items())[:3])
                    new_steps.append(f"{emoji} {name}: {params}" if params else f"{emoji} {name}")
    elif t == "user":
        # tool_result: 只显示简短状态，不展示 raw 内容（行号、文件全文等）
        raw = _first((d.get("message", {}) or {}).get("content", ""))
        if raw and raw.strip():
            first = raw.strip().split("\n")[0][:100]
            new_steps.append(f"   ↳ {first}")
    return new_steps


def is_tool_line(line: str) -> bool:
    """是不是一行工具调用（不是 ↳ 结果、不是 💬 说的话、不是省略行）。App 数「N 步」的口径。"""
    s = line or ""
    return bool(s) and not s.startswith("   ↳") and not s.startswith("💬") and parse_omit(s) is None


def spawns_in(d: dict) -> list[dict]:
    """这条事件里派出的子 agent（`Agent` / `Task` 工具调用），每个一份 `{sub, tu, desc, i, bg, kind}`。

    `i` ＝ 派活那一行在 `format_step(d)` 返回列表里的下标（App 用它把那一行换成子 agent 卡片）。

    `sub` ＝ `short_tu(tool_use id)`，跟子 agent 自己那些步骤的 `cc.bot.step.sub` 是同一把钥匙 ——
    App 收到这一条就能先把子 agent 卡片立起来，不用等它的第一条步骤。
    `bg` 看 `run_in_background`（`task_started.is_backgrounded` 更准，状态机那边会补）。
    """
    if d.get("type") != "assistant":
        return []
    out: list[dict] = []
    offset = 0      # 这个 block 产出的那一行在 `format_step(d)` 结果里的下标（规则跟它逐条对应）
    for block in (d.get("message", {}) or {}).get("content", []) or []:
        if not isinstance(block, dict):
            continue
        bt = block.get("type", "")
        if bt == "text":
            if (block.get("text", "") or "").strip():
                offset += 1
            continue
        if bt != "tool_use":
            continue
        i = offset
        offset += 1
        if block.get("name") not in ("Agent", "Task"):
            continue
        inp = block.get("input", {}) or {}
        tu = str(block.get("id", "") or "")
        if not tu:
            continue
        desc = str(inp.get("description", "") or inp.get("prompt", "") or "")[:80]
        out.append({"sub": short_tu(tu), "tu": tu, "desc": desc, "i": i,
                    "bg": bool(inp.get("run_in_background")),
                    "kind": str(inp.get("subagent_type", "") or "")})
    return out

