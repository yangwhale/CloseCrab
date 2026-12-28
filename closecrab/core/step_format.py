"""一条 stream-json 事件 → 几行「过程」文字（steps），以及跟 steps 有关的几条小规则。

原来 `_format_step` 是 `BotCore._handle_message_locked` 里的局部函数；2026-12-14 做 App
步骤详情页时抽出来，好单测、好复用（状态机要拿它算子 agent 的「最新一步」）。

这一行同时送三个地方：App（`cc.bot.step`，每行截 180）、飞书进度卡片（最后 20 行）、
Firestore 日志 `steps`（工具行截 500、💬 行截 2000，头 50 ＋ 尾 150，见 `cap_steps`）。

纯逻辑，不碰 IO。
"""
from __future__ import annotations

import re

__all__ = [
    "STEP_EMOJI", "format_step", "short_tu", "spawns_in", "cap_steps",
    "omit_marker", "parse_omit", "STEPS_HEAD", "STEPS_TAIL", "is_tool_line",
    "pure_user_text", "TEXT_WIDTH", "LINE_WIDTH", "STEPS_MAX_BYTES", "clip_line",
    "is_text_chunk", "chunk_text", "TextRun", "clip_words",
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

#: 一行步骤的长度上限。工具行 / 结果行 500 字；**说的话（💬）2000 字**（2026-12-14 晚）——
#: 流式 worker 的一段话现在合并成一行（见 `TextRun`），500 字装不下一段像样的汇报；
#: 超过 2000 的接着切成下一行（App 把相邻的 💬 行拼回一块）。
LINE_WIDTH = 500
TEXT_WIDTH = 2000
#: Firestore 一个文档上限 1 MiB。201 行 × 2000 字 × 3 字节最坏会超，`cap_steps` 拼完超过这个字节数
#: 就把 💬 行退回 500 字（正常一轮几十 KB，碰不到）。
STEPS_MAX_BYTES = 700_000

_OMIT_RE = re.compile(r"^⋯ 省略 (\d+) 行 ⋯$")


#: 用户那句话前面通道加的标记：`[channel: voice]`、`[当前时间: …]`、`[位置: …]`、`[from: 飞书私聊]`、`[来自 …]`。
#: `[位置: …]` 是 App 有新位置时插在时间下面的（`livekit._inject_loc`）；漏了它，剥头停在那一行，
#: App 里打的 `/restart` 第一个词成了 `[位置:`，命令一个都认不出（2026-12-28）。
_USER_TAG_RE = re.compile(r"\[(?:channel|当前时间|位置|from|来自)[^\]]*\]\s*")


def pure_user_text(text: str) -> str:
    """用户原话去掉通道标记 —— 「这一轮的任务」就是它（App 步骤详情页顶上那行「任务：」）。

    BotCore 一轮开始时用它（也拿长度判要不要做 S1 回忆）；`cc.turn.steps` 从 Firestore
    读历史轮次时也用它 —— 日志 `user` 存的是带标记的原文，不去掉的话「任务：」后面
    先是一串 `[channel: voice] [当前时间: …]`，正文被挤到看不见。
    """
    return _USER_TAG_RE.sub("", text or "").strip()


#: 开头连着的一串通道标记（只认开头，正文里出现的 `[from: …]` 不动）。
_LEADING_TAGS_RE = re.compile(r"^(?:\s*\[(?:channel|当前时间|位置|from|来自)[^\]]*\])+\s*")


def split_channel_header(text: str) -> tuple[str, str]:
    """`(开头那串通道标记, 正文)`。没有标记就是 `("", 去掉首尾空白的原文)`。

    急停词 / `/命令` / 退出词按「正文第一个词 / 整句」判，判之前要先拿掉这串头 ——
    App 打字（`[channel: text][当前时间: …][from: CloseCrab App]`）和按住说话
    （`[channel: voice]…`）交过来时都带着它，不剥的话第一个词是 `[channel:`，一个都认不出。
    规则跟 `pure_user_text` 同一套标记，但只剥开头：`header + 正文` 能原样拼回去。
    """
    t = text or ""
    m = _LEADING_TAGS_RE.match(t)
    if not m:
        return "", t.strip()
    return m.group(0), t[m.end():].strip()


def omit_marker(n: int) -> str:
    """中间被省掉的那一行。App / Control Board 认这个格式画成灰字分隔条。"""
    return f"⋯ 省略 {n} 行 ⋯"


def parse_omit(line: str) -> int | None:
    """是省略行就返回省了几行，否则 None。"""
    m = _OMIT_RE.match(line or "")
    return int(m.group(1)) if m else None


def clip_line(line: str, width: int = LINE_WIDTH, text_width: int = TEXT_WIDTH) -> str:
    """一行截到上限：💬 行 `text_width`，别的 `width`。"""
    return line[:text_width] if line.startswith("💬") else line[:width]


def cap_steps(steps: list[str], head: int = STEPS_HEAD, tail: int = STEPS_TAIL,
              width: int = LINE_WIDTH, text_width: int = TEXT_WIDTH,
              max_bytes: int = STEPS_MAX_BYTES) -> list[str]:
    """头 `head` 行 ＋ 省略行 ＋ 尾 `tail` 行；不超过 head+tail 原样返回（每行按 `clip_line` 截）。

    省略行只在真省了东西时出现，所以结果最多 head+tail+1 行。
    拼完超过 `max_bytes`（UTF-8）就把 💬 行也截到 `width` —— 守 Firestore 1 MiB 的文档上限。
    飞书 / Discord 进度卡片传 `text_width=width`（卡片原来按 500 一行排的版，长行会把卡片撑爆）。
    """
    if len(steps) <= head + tail:
        out = [clip_line(s, width, text_width) for s in steps]
    else:
        omitted = len(steps) - head - tail
        out = ([clip_line(s, width, text_width) for s in steps[:head]] + [omit_marker(omitted)]
               + [clip_line(s, width, text_width) for s in steps[-tail:]])
    if text_width > width and sum(len(x.encode("utf-8")) for x in out) > max_bytes:
        out = [x[:width] for x in out]
    return out


def clip_words(s: str, width: int) -> str:
    """截到 `width` 字以内，被截了末尾补「…」（占一个字，总长仍 ≤ width）。

    切口优先落在最后 40% 里的空白上 —— 原来硬切 `[:150]`，切在词中间（`&& py`，Chris 2026-12-15 截图）；
    中日文没有空格，就按字切（本来就是字边界）。
    """
    if len(s) <= width:
        return s
    cut = s[: width - 1]
    sp = max(cut.rfind(" "), cut.rfind("\t"))
    if sp >= int(width * 0.6):
        cut = cut[:sp]
    return cut.rstrip() + "…"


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
                # 保留完整段落（含 \n\n 段落分隔），截断到 TEXT_WIDTH。
                preview = block["text"].strip()[:TEXT_WIDTH]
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
                    # 只留第一行、150 字；被截了就补「…」，切口尽量落在空白上（别切在词中间）。
                    # 完整命令在 `step_detail`（内存，App 点开那一行时取）。
                    full = inp["command"].strip("\n")
                    first = full.split("\n")[0]
                    cmd = clip_words(first, 150)
                    if cmd == first and len(full) > len(first):
                        cmd = first.rstrip() + " …"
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
            first = clip_words(raw.strip().split("\n")[0], 100)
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



# ── 流式 worker 的文字碎片合并成一段（2026-12-14 晚）───────────────────────
#
# Chris 20:38：「为啥感觉这个日志都是半截的呢？」—— tommy（agy worker，Gemini）那一轮的汇报
# 在步骤页里被切成 61 行、每行一个 ●，切口在词中间（「PID `4」/「4345」）。根因：ACP worker
# （gemini / jetski / agy）每收到一个 `agent_message_chunk` 就发一次 on_step，BotCore 一个 chunk
# 记一行。ClaudeCodeWorker 一个 text block 才发一次，所以 Claude 的 bot 没这个问题。
#
# 修法：worker 给流式碎片打上 `"_chunk": True`，BotCore 用 `TextRun` 把相邻的碎片攒成一段，
# 等到下一个不是碎片的步骤（工具调用 / 工具结果）或者一轮结束，再作为**一行** 💬 记下来、发给 App。
# 只攒打了标记的：Claude / dsh 那种一条事件就是一整段的不动（两段之间本来就该分开）。

def is_text_chunk(d: dict) -> bool:
    """是不是一个流式文字碎片：worker 打了 `_chunk` 标记、而且内容只有 text block。"""
    if not d.get("_chunk") or d.get("type") != "assistant":
        return False
    blocks = (d.get("message", {}) or {}).get("content", []) or []
    return bool(blocks) and all(isinstance(b, dict) and b.get("type") == "text" for b in blocks)


def chunk_text(d: dict) -> str:
    """碎片原文（**不 strip** —— 碎片边上的空格 / 换行是正文的一部分）。"""
    return "".join(str(b.get("text") or "") for b in (d.get("message", {}) or {}).get("content", []) or [])


class TextRun:
    """正在攒的那一段话。一次只攒一段：换了 agent（`parent_tool_use_id` 变了）就先把上一段交出去。

    `feed(d)` / `close()` 都返回 `[(event, lines)]`：要记下来的行，以及记的时候当成哪条事件
    （只带 `parent_tool_use_id`，BotCore 拿它认是谁的行）。

    行的写法跟 `format_step` 对一整段 text 的写法一样：`💬 ` ＋ 去掉头尾空白的原文。
    超过 `width` 的一段切成几行，**切口原样保留**（中间那几行不 strip），App 按顺序拼回去一字不差；
    切的位置优先挑最后 20% 里的换行。
    """

    def __init__(self, width: int = TEXT_WIDTH - 2):     # 留出「💬 」两个字
        self.width = width
        self._parent: str | None = None
        self._buf = ""
        self._first = True       # 这一段还没交出过行（第一行要去掉开头空白）

    @property
    def open(self) -> bool:
        return self._parent is not None

    def _event(self) -> dict:
        d: dict = {"type": "assistant", "message": {"content": []}}
        if self._parent:
            d["parent_tool_use_id"] = self._parent
        return d

    def feed(self, d: dict) -> list[tuple[dict, list[str]]]:
        out: list[tuple[dict, list[str]]] = []
        parent = str(d.get("parent_tool_use_id") or "")
        if self.open and parent != self._parent:
            out += self.close()
        if not self.open:
            self._parent, self._buf, self._first = parent, "", True
        self._buf += chunk_text(d)
        if self._first:
            self._buf = self._buf.lstrip()
        # 超长：切出整行（留至少一点在缓冲里，结尾 strip 交给 close）
        while len(self._buf) > self.width:
            cut = self.width
            nl = self._buf.rfind("\n", int(self.width * 0.8), self.width)
            if nl > 0:
                cut = nl + 1
            seg, self._buf = self._buf[:cut], self._buf[cut:]
            out.append((self._event(), [f"💬 {seg}"]))
            self._first = False
        return out

    def close(self) -> list[tuple[dict, list[str]]]:
        if not self.open:
            return []
        ev = self._event()
        text = self._buf.rstrip() if not self._first else self._buf.strip()
        self._parent, self._buf, self._first = None, "", True
        return [(ev, [f"💬 {text}"])] if text.strip() else []
