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

"""从 Jetski 的会话记录里看子 agent 在干什么、谁跑完了、又派了谁。

ACP 流里只有「派出去了」（见 `acp_subagent`）。Jetski 把每个会话逐步追加到
`~/.gemini/jetski/brain/<会话 id>/.system_generated/logs/transcript.jsonl`，这里只读、按偏移增量读，
只跟本次派出的会话，翻成 Claude worker 那套子 agent 事件。

记录的结构（2026-12-30 统计本机 178 份记录）：

    PLANNER_RESPONSE  模型的一步：content（说的话）＋ tool_calls=[{name, args}]，没有 toolCallId；
                      args 的值各自又是一段 JSON，太长会截成 `…\\n<truncated N bytes>`
    GENERIC           工具结果。第 k 个调用的结果在 step_index ＝ 那一步 + 1 + k（67 次派活全部对上）；
                      status=RUNNING ＝ 转成了后台任务，正文里有 task id
    SYSTEM_MESSAGE    `[Message] … sender=<会话或任务 id> priority=… content=…`：别的会话 / 后台任务来信

## 「跑完」的判据

子 agent 汇报（send_message）之后可能接着干，所以不拿汇报当跑完。跑完 ＝ 这个会话空闲：
最后一步是**不带工具调用**的 PLANNER_RESPONSE，没有没回来的工具、没结束的后台任务、没跑完的孙 agent，
并且安静了 `QUIET_S` 秒。这跟 ACP server 判断「整棵会话树空闲、可以返回 session/prompt」是同一件事，
只是按单个会话判。之后又被叫醒（又出现一步 PLANNER_RESPONSE）就改回在跑。

## swarm 成员

`swarm` 工具加的成员也是一个个会话，读法一样，只是会话 id 来自主会话目录下的
`.system_generated/swarm/members.json`。它们空闲时不算跑完，是在公告板上等人点名：状态记 `waiting`。
判据同上，另外 `swarm_wait` 的结果之后不会再有一步 PLANNER_RESPONSE，也算停下 —— Jetski 自己的
`swarm status` 也是看会话停没停，不看 members.json 里的 `wake_mode`（没调 swarm_wait 就停下的仍写着 working）。
一处不同：后台任务还没结束的，这里仍算在跑。被叫醒（来信）就改回在跑。

对不上号的子 agent（文件没有、格式变了、Role / Prompt 匹配不到）只显示「在跑」，等整轮收尾时一起结束。

读文件的是 `read_new` / `read_roster`，放线程里跑；其余是纯逻辑，都在 event loop 里调。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Iterable, Optional

from .acp_subagent import (DONE_NOTE, _agent_tool_use, _get, _sub_line, _sub_result, _task_done,
                           _task_started)

__all__ = ["SubagentWatch", "read_new", "read_roster", "transcript_path", "QUIET_S"]

#: 空闲多久算跑完。来信和后台任务的结果会在一两秒内把会话叫醒，留出这点时间免得刚标完成又改回来。
QUIET_S = 2.0
#: 一次最多读这么多字节，剩下的下一轮再读。
READ_MAX = 2 * 1024 * 1024
#: 跑完的还留着看多少个：主 agent 可能再用 send_message 叫醒它们。
KEEP_DONE = 30
WAITING_NOTE = "在等人点名"

_UUID = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_CONV_IN_RESULT = re.compile(r'"conversationId":\s*"([0-9a-f-]{36})"')
_TASK_IN_RESULT = re.compile(r"background task with task id:\s*(\S+/task-\d+)")
_MESSAGE = re.compile(r"\[Message\] timestamp=\S+ sender=(\S+) priority=MESSAGE_PRIORITY_(\w+) content=")
_ALL_STOPPED = "All your subagents and background tasks have been stopped"
_TASKS_STOPPED = "All your background tasks have been stopped"
_STILL_RUNNING = "Background command is still running"
_TRUNCATED = re.compile(r"\n<truncated \d+ bytes>\s*$")
_RESULT_HEAD = re.compile(r"^(?:(?:Created|Completed) At: \S+\s*\n)+")

_NAMES = {
    "run_command": ("Bash", {"CommandLine": "command", "toolSummary": "description"}),
    "read_file": ("Read", {"Path": "file_path"}),
    "view_file": ("Read", {"Path": "file_path", "AbsolutePath": "file_path"}),
    "write_file": ("Write", {"Path": "file_path", "Content": "content"}),
    "edit_file": ("Edit", {"Path": "file_path", "Target": "old_string", "Replacement": "new_string"}),
    "replace_file_content": ("Edit", {"TargetFile": "file_path"}),
    "grep_search": ("Grep", {"Query": "pattern", "SearchPath": "path"}),
    "list_dir": ("Glob", {"DirectoryPath": "pattern"}),
    "search_web": ("WebSearch", {"query": "query"}),
}


def transcript_path(brain: Path, conv: str) -> Path:
    return brain / conv / ".system_generated" / "logs" / "transcript.jsonl"


def read_new(sources: Iterable[tuple[str, Path, int]]) -> list[tuple[str, int, int, list[dict]]]:
    """【阻塞，放线程里跑】每个 `(会话 id, 路径, 偏移)` 读新增的整行，返回 `(会话 id, 旧偏移, 新偏移, 行)`。

    没写完的半行留到下次；不是 JSON 对象的行跳过；文件变短了（被重写）就从现在的末尾接着看，不重放。
    """
    out = []
    for conv, path, off in sources:
        try:
            size = os.stat(path).st_size
            if size == off:
                continue
            if size < off:
                out.append((conv, off, size, []))
                continue
            with open(path, "rb") as f:
                f.seek(off)
                data = f.read(READ_MAX)
        except OSError:
            continue
        end = data.rfind(b"\n") + 1
        if not end:
            # 一行就超过上限：跳过这一截，后面残余的半行解析不了会被丢掉。
            if len(data) >= READ_MAX:
                out.append((conv, off, off + len(data), []))
            continue
        rows = []
        for raw in data[:end].split(b"\n"):
            if not raw.strip():
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if isinstance(d, dict) and isinstance(d.get("step_index"), int):
                rows.append(d)
        out.append((conv, off, off + end, rows))
    return out


def read_roster(path: Optional[Path], stamp: Any) -> Optional[tuple[Any, dict]]:
    """【阻塞】swarm 名单。没有、没变（`stamp` 相同）或读不懂都返回 None。"""
    if path is None:
        return None
    try:
        st = os.stat(path)
        if (st.st_mtime_ns, st.st_size) == stamp:
            return None
        members = json.loads(path.read_text(encoding="utf-8")).get("members")
    except (OSError, ValueError, AttributeError):
        return None
    return ((st.st_mtime_ns, st.st_size), members) if isinstance(members, dict) else None


def _hash(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:12]


def _decode(v: Any) -> Any:
    """args 的值是一段 JSON；太长的被截断过，把剩下的那截解出来。"""
    if not isinstance(v, str):
        return v
    try:
        return json.loads(v)
    except ValueError:
        pass
    cut = _TRUNCATED.sub("", v)
    if cut.startswith('"'):
        for n in range(7):                  # 可能正好切在一个转义序列中间
            try:
                return json.loads(cut[:len(cut) - n] + '"')
            except ValueError:
                continue
    return cut


def _args(call: dict) -> dict:
    a = call.get("args")
    return {str(k): _decode(v) for k, v in a.items()} if isinstance(a, dict) else {}


def _norm(s: Any) -> str:
    return re.sub(r"\s+", "", str(s or ""))


def _same_task(a: dict, rec: dict) -> bool:
    if a["desc"] != rec["desc"]:
        return False
    want, got = _norm(a["prompt"]), _norm(rec["prompt"])
    return want == got or (rec["cut"] and len(got) >= 20 and want.startswith(got))


def _tool_input(name: str, args: dict) -> tuple[str, dict]:
    if name == "call_mcp_tool":
        inner = args.get("Arguments")
        return str(args.get("ToolName") or name), inner if isinstance(inner, dict) else {}
    if name == "send_message":              # 收件人只是一串会话 id
        return name, {"Message": args.get("Message") or ""}
    if name == "post_message":
        return name, {"text": args.get("text") or ""}
    cc, keys = _NAMES.get(name, (name, None))
    if keys is None:
        return cc, {k: v for k, v in args.items() if k not in ("toolSummary", "toolAction")}
    return cc, {keys[k]: v for k, v in args.items() if k in keys}


def _first_line(s: str) -> str:
    return next((x.strip() for x in s.splitlines() if x.strip()), "")


class _Node:
    """一个会话。根是主会话，不对外发事件。"""

    def __init__(self, a: Optional[dict], parent: Optional["_Node"], conv: str = ""):
        self.a = a or {}
        self.parent = parent
        self.conv = conv
        self.name = ""
        self.kids: list[_Node] = []
        self.offset = 0
        self.verified = False           # 子会话第一条消息跟派活的 Prompt 对上了
        self.lost = False               # 对不上，步骤未知
        self.calls: dict[int, tuple[str, dict, str, Any]] = {}   # 结果的 step_index → (工具, args, id, 孙 agent)
        self.tasks: dict[str, bool] = {}                         # 后台任务 → 是不是一次性定时器
        self.idle = False
        self.errored = False
        self.last_at = 0.0
        self.tools = 0
        self.report = ""
        self.said = ""
        self.done = False
        # swarm 成员
        self.swarm = False
        self.waiting = False
        self.killed = False
        self.halted = False             # 停下的 / 上个进程留下的：收到来信才算又活了
        self.announced = True           # App 上立过卡片

    @property
    def busy(self) -> bool:
        return not self.done and not self.waiting

    @property
    def tu(self) -> str:
        return self.a.get("tu", "")


class SubagentWatch:

    def __init__(self, brain: Optional[Path] = None):
        self._brain = brain or Path.home() / ".gemini" / "jetski" / "brain"
        self._root = _Node(None, None)
        self._nodes: dict[str, _Node] = {}      # tu → 在跑的 ＋ 最近跑完的
        self._seen: set[str] = set()            # 登记过的 tu：收尾之后迟到的 update 不能再登记一次
        self._stamp: Any = None                 # members.json 上次读到的版本
        self._briefs: dict[str, str] = {}
        self._unclaimed: list[_Node] = []       # 主会话记录里派出的、还没跟 ACP 那条对上的

    # ── 由 worker 调 ─────────────────────────────────────────────

    def begin(self, session_id: str) -> None:
        """新的一轮、上一轮没有留下在跑的：从主会话记录现在的末尾开始看。"""
        fresh = session_id != self._root.conv
        if fresh:
            self._nodes.clear()
            self._stamp = None
            self._briefs.clear()
        for n in [n for n in self._nodes.values() if n.busy]:
            self._forget(n)
        kids = [n for n in self._root.kids if n.tu in self._nodes]
        self._root = _Node(None, None, session_id)
        self._root.kids = kids
        for n in kids:
            n.parent = self._root
        self._unclaimed = []
        self._seen.clear()
        try:
            self._root.offset = os.stat(transcript_path(self._brain, session_id)).st_size
        except OSError:
            pass
        if fresh:
            self._sync_members(read_roster(*self.roster()), dormant=True)

    @property
    def open_count(self) -> int:
        """在跑的。"""
        return sum(n.busy for n in self._nodes.values())

    @property
    def alive_count(self) -> int:
        """在跑的 ＋ 在等的。"""
        return sum(not n.done for n in self._nodes.values())

    def register(self, a: dict) -> None:
        """ACP 上看到主 agent 派了一个（`subagent_args` 的结果）；事件已经由 `ACPSubagentTracker` 发过。"""
        if a["tu"] and a["tu"] not in self._seen:
            self._seen.add(a["tu"])
            n = _Node(a, self._root)
            self._root.kids.append(n)
            self._nodes[a["tu"]] = n

    def drop(self, tu: str) -> None:
        """派出失败（ACP 上已经报过）。"""
        n = self._nodes.get(tu)
        if n is not None:
            self._forget(n)

    def sources(self) -> list[tuple[str, Path, int]]:
        nodes = [self._root] + [n for n in self._nodes.values() if n.conv and not n.killed]
        return [(n.conv, transcript_path(self._brain, n.conv), n.offset) for n in nodes
                if _UUID.match(n.conv)]

    def roster(self) -> tuple[Optional[Path], Any]:
        """`read_roster` 的参数。"""
        conv = self._root.conv
        path = self._brain / conv / ".system_generated" / "swarm" / "members.json"
        return (path if _UUID.match(conv) else None), self._stamp

    def feed(self, chunks: list[tuple[str, int, int, list[dict]]], now: Optional[float] = None,
             roster: Optional[tuple[Any, dict]] = None) -> list[dict]:
        """`read_new` 读到的新行 → 事件。没有新行也要调，「安静了多久」靠它推进。"""
        now = time.monotonic() if now is None else now
        out: list[dict] = []
        by_conv = {n.conv: n for n in [self._root, *self._nodes.values()] if n.conv}
        for conv, old, new, rows in chunks:
            n = by_conv.get(conv)
            if n is None or n.offset != old:
                continue
            n.offset = new
            for d in rows:
                if n.conv != conv:          # 核对不上，已经解绑
                    break
                out += self._row(n, d, now)
        self._claim()
        out += self._sync_members(roster)
        out += self._settle(now)
        return out

    def finish(self, status: str) -> list[dict]:
        """整棵树一起收尾：completed（server 说全空闲了）/ stopped / unknown。先孙后子。"""
        out: list[dict] = []
        for n in self._deep_first():
            if n.done:
                continue
            if n.swarm and status == "completed":
                out += self._park(n)
            else:
                out += self._close(n, "failed" if status == "completed" and n.errored else status)
        return out

    # ── swarm 成员 ───────────────────────────────────────────────

    def _sync_members(self, roster: Optional[tuple[Any, dict]], dormant: bool = False) -> list[dict]:
        """`dormant`：进程刚起来，名单上的都是上个进程留下的，没人在跑；先不显示，被叫醒再说。"""
        if not roster:
            return []
        self._stamp, members = roster
        out: list[dict] = []
        known = {n.name: n for n in self._nodes.values() if n.swarm}
        for name, m in members.items():
            if not isinstance(m, dict) or m.get("role") == "coordinator":
                continue
            conv = str(m.get("conversation_id") or "")
            killed = bool(m.get("killed")) or "KILLED" in (m.get("desired_state"), m.get("phase"))
            n = known.get(name)
            if n is not None and n.conv == conv:
                if killed and not n.killed:
                    n.killed = True
                    if not n.done:
                        out += self._close(n, "stopped")
                continue
            if killed or not _UUID.match(conv) or conv == self._root.conv:
                continue
            brief = self._briefs.get(name) or self._briefs.get(re.sub(r"-\d+$", "", name), "")
            n = _Node({"tu": _hash(conv), "desc": str(name)[:80], "prompt": brief, "kind": "swarm", "bg": True},
                      known.get(str(m.get("added_by") or ""), self._root), conv)
            n.name, n.swarm, n.verified = name, True, True
            known[name] = self._nodes[n.tu] = n
            n.parent.kids.append(n)
            if dormant:
                n.done = n.halted = True
                n.announced = False
                try:
                    n.offset = os.stat(transcript_path(self._brain, conv)).st_size
                except OSError:
                    pass
            else:
                out += self._announce(n)
        return out

    def _announce(self, n: _Node) -> list[dict]:
        n.announced = True
        spawn = _agent_tool_use(n.a)
        if n.parent.tu:
            spawn["parent_tool_use_id"] = n.parent.tu
        out = [spawn, _task_started(n.a)]
        return out + [_sub_line(n.a, f"任务：{n.a['prompt']}")] if n.a["prompt"] else out

    def _park(self, n: _Node) -> list[dict]:
        if n.waiting:
            return []
        n.waiting = True
        return [_task_done(n.a, "waiting", WAITING_NOTE)]

    # ── 一行记录 ─────────────────────────────────────────────────

    def _row(self, n: _Node, d: dict, now: float) -> list[dict]:
        kind, step = d.get("type"), d["step_index"]
        content = d.get("content") if isinstance(d.get("content"), str) else ""
        root = n is self._root
        if not root and not n.verified:
            if _norm(n.a["prompt"])[:40] not in _norm(content):
                self._unbind(n)
                return []
            n.verified = True
        if n.halted:
            if kind not in ("SYSTEM_MESSAGE", "USER_INPUT"):
                return []                   # 停下那一刻正在写的最后几行
            n.calls.clear()
            n.tasks.clear()
        n.last_at = now
        if kind == "PLANNER_RESPONSE":
            return self._planner(n, d, step, content)
        if d.get("source") == "MODEL":
            return self._result(n, d, step, content)
        if root:
            # 主会话的来信跟这里无关；「全都停了」那条是上一轮的，晚一轮才写进来，不能算到新派的头上。
            return []
        return self._message(n, kind, content)

    def _planner(self, n: _Node, d: dict, step: int, content: str) -> list[dict]:
        root = n is self._root
        out: list[dict] = []
        if n.done or n.waiting:
            out += self._reopen(n)
        # 进程重启后 step_index 会退回去重新数，更大的那些不会再有结果了。
        for i in [i for i in n.calls if i >= step]:
            del n.calls[i]
        calls = [c for c in d.get("tool_calls") or [] if isinstance(c, dict)]
        n.errored = False
        n.idle = not calls and d.get("status") == "DONE"
        if content.strip():
            n.said = content.strip()
            if not root:
                out.append(_sub_line(n.a, n.said))
        for k, c in enumerate(calls):
            name, args = str(c.get("name") or ""), _args(c)
            tid = _hash(f"{n.conv}:{step}:{k}:{n.tools}")
            n.tools += 1
            kid = None
            if name == "invoke_subagent":
                role, prompt = _get(args, "Role"), _get(args, "Prompt")
                raw = (c.get("args") or {}).get("Prompt")
                kid = _Node({"tu": tid, "prompt": prompt, "bg": True,
                             "cut": isinstance(raw, str) and bool(_TRUNCATED.search(raw)),
                             "desc": (role or _first_line(prompt))[:80],
                             "kind": _get(args, "TypeName") or "subagent"}, n)
                if root:
                    self._unclaimed.append(kid)
                else:
                    n.kids.append(kid)
                    self._nodes[tid] = kid
                    out.append(dict(_agent_tool_use(kid.a), parent_tool_use_id=n.tu))
                    out += [_task_started(kid.a), _sub_line(kid.a, f"任务：{prompt}")]
            elif not root and name != "swarm_wait":     # 「在等」是状态，不占最新一步
                cc, inp = _tool_input(name, args)
                out.append({"type": "assistant", "parent_tool_use_id": n.tu, "message": {"content": [
                    {"type": "tool_use", "id": tid, "name": cc, "input": inp}]}})
                if name == "send_message" and args.get("Recipient") == n.parent.conv:
                    n.report = str(args.get("Message") or "").strip()
            elif name == "swarm" and args.get("action") == "add":
                self._briefs[str(args.get("name") or "")] = str(args.get("brief") or "")
            n.calls[step + 1 + k] = (name, args, tid, kid)
        return out

    def _result(self, n: _Node, d: dict, step: int, content: str) -> list[dict]:
        name, args, tid, kid = n.calls.pop(step, ("", {}, "", None))
        if not name:
            return []
        status = d.get("status")
        text = _RESULT_HEAD.sub("", content).strip() or str(d.get("error") or "")
        out: list[dict] = []
        if kid is not None:
            m = _CONV_IN_RESULT.search(content)
            if m and _UUID.match(m[1]):
                kid.conv = m[1]
            elif status in ("ERROR", "CANCELED") and kid.tu in self._nodes:
                out += self._close(kid, "failed", f"派出失败：{_first_line(text)}"[:120])
            return out
        if status == "RUNNING":
            m = _TASK_IN_RESULT.search(content)
            if m and args.get("IsDaemon") is not True and str(args.get("IsDaemon")).lower() != "true":
                n.tasks[m[1]] = name == "schedule" and not args.get("CronExpression")
        elif status == "DONE" and name == "swarm_wait" and text.startswith("Waiting for"):
            n.idle = True
        elif status == "DONE" and name == "manage_task" and args.get("Action") == "kill":
            n.tasks.pop(str(args.get("TaskId")), None)
        elif status == "DONE" and name == "manage_subagents" and args.get("Action") in ("kill", "kill_all"):
            ids = args.get("ConversationIds")
            for k in n.kids:
                if not k.done and (args["Action"] == "kill_all" or isinstance(ids, list) and k.conv in ids):
                    out += self._close_tree(k, "stopped")
        if n is not self._root and text:
            out.append({"type": "user", "parent_tool_use_id": n.tu, "message": {"content": [
                {"type": "tool_result", "tool_use_id": tid, "content": text,
                 "is_error": status == "ERROR"}]}})
        return out

    def _message(self, n: _Node, kind: Any, content: str) -> list[dict]:
        if kind == "ERROR_MESSAGE":         # 后面多半会重试；就此停下的话由 finish 标出错
            n.errored = True
            return []
        if kind == "USER_INPUT":
            return self._wake(n)
        out: list[dict] = []
        for m in _MESSAGE.finditer(content):
            sender, prio, body = m[1], m[2], content[m.end():].lstrip()
            if sender == "system" and body.startswith("[Notice]"):
                if _ALL_STOPPED in body or _TASKS_STOPPED in body:
                    n.tasks.clear()
                if _ALL_STOPPED in body:
                    for k in n.kids:
                        if not k.done:
                            out += self._close_tree(k, "stopped")
                continue
            if sender in n.tasks and not body.startswith(_STILL_RUNNING):
                if body.startswith("Task id ") or n.tasks[sender]:
                    del n.tasks[sender]
            if prio != "LOW":
                out += self._wake(n)
        return out

    def _wake(self, n: _Node) -> list[dict]:
        n.idle = n.halted = False
        return self._reopen(n) if n.swarm and not n.busy else []

    # ── 对号、收尾 ───────────────────────────────────────────────

    def _claim(self) -> None:
        """主会话记录里的派活 ↔ ACP 上的 tool_call：没有共同的 id，按 Role ＋ Prompt 认，同样的按先后。"""
        for k in [k for k in self._unclaimed if k.conv]:
            for n in self._root.kids:
                if not (n.conv or n.done or n.lost) and _same_task(n.a, k.a):
                    n.conv = k.conv
                    self._unclaimed.remove(k)
                    break

    def _unbind(self, n: _Node) -> None:
        n.conv = ""
        n.idle = False
        n.lost = True

    def _deep_first(self) -> list[_Node]:
        out: list[_Node] = []

        def walk(n: _Node) -> None:
            for k in n.kids:
                walk(k)
            if n is not self._root and n.tu in self._nodes:
                out.append(n)
        walk(self._root)
        return out

    def _settle(self, now: float) -> list[dict]:
        out: list[dict] = []
        for n in self._deep_first():
            if (n.done or not n.conv or not n.idle or n.calls or n.tasks
                    or any(k.busy for k in n.kids) or now - n.last_at < QUIET_S):
                continue
            if n.swarm:
                out += self._park(n)
                continue
            out += self._close(n, "completed")
            if n.parent is not None:
                n.parent.last_at = max(n.parent.last_at, now)   # 父 agent 马上会收到它的汇报
        return out

    def _close(self, n: _Node, status: str, note: str = "") -> list[dict]:
        text = n.report or n.said
        if not note:
            note = {"stopped": "已停止", "unknown": "中断了，结果不明", "failed": "出错停下了"}.get(
                status, _first_line(text)[:120] or DONE_NOTE)
        out = [_sub_result(n.a, text if status == "completed" and text else note),
               _task_done(n.a, status, note)]
        n.done = True
        if status == "completed" and n.conv:
            old = [x for x in self._nodes.values() if x.done and not x.swarm]
            for x in old[:max(0, len(old) - KEEP_DONE)]:
                self._forget(x)
        else:
            self._forget(n)
        return out

    def _close_tree(self, n: _Node, status: str) -> list[dict]:
        out: list[dict] = []
        for k in list(n.kids):
            if not k.done:
                out += self._close_tree(k, status)
        return out + self._close(n, status)

    def _forget(self, n: _Node) -> None:
        n.done = True
        if n.swarm:                         # 还在名单上，被点名会再醒
            n.halted, n.waiting = True, False
        else:
            self._nodes.pop(n.tu, None)

    def _reopen(self, n: _Node) -> list[dict]:
        n.done = n.waiting = False
        if not n.announced:
            return self._announce(n)
        n.report = ""
        self._nodes.pop(n.tu, None)         # 挪到最后，算最近的
        self._nodes[n.tu] = n
        return [dict(_task_started(n.a), _resumed=True, _parent_tu=n.parent.tu if n.parent else ""),
                {"type": "system", "subtype": "task_progress", "task_id": n.tu,
                 "usage": {"tool_uses": n.tools}}]
