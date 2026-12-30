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

"""ACP 子 agent（Antigravity 系 CLI 的 `invoke_subagent`）→ Claude worker 那套子 agent 事件。

Chris 2026-12-15 07:22：「hulk 跑 sub agent 的时候，step 里根本显示不出 sub agent 来。」

## CLI 实际吐什么（2026-12-15 拿 ACP server 2026.12.14 实测抓的原始流）

派一个子 agent，ACP 里**只有这两条**：

    tool_call         toolCallId=call_…  name=invoke_subagent  kind=other  title="Run invoke_subagent"
                      status=in_progress  args/rawInput={Role, Prompt, TypeName, Model?}
    tool_call_update  同一个 toolCallId  status=completed  （约 1 秒后，**没有 content**）

`completed` 只表示「派出去了」—— 子 agent 在 CLI 里异步跑，它内部的工具调用、文字、
结束通知都**不经 ACP 回传**（没有 parentToolCallId 之类的父子关系字段，`session/list`
里也看不到子会话）。主 agent 收到子 agent 的结果后接着说话，最后才回 `session/prompt`
的 response —— 也就是说**这一轮会一直挂着，直到它派的子 agent 全部跑完**。

## 能做到哪一步

- 派活：一行 `🤖 Agent: <Role>`，带 tool_use id ⇒ BotCore 记 spawn，App 立起子助手卡片和 tab；
- 开始：`system/task_started`（`subagent_type` 非空 ⇒ 算子 agent，不算后台命令）⇒ 角标 +1；
- 子助手页里：一行它被派去干的活（Prompt 原文），带 `parent_tool_use_id`；
- 结束：这一轮的 `session/prompt` 正常回来时，所有还开着的子 agent 发 `task_notification
  status=completed`，子助手页补一行说明。**拿不到内部步骤和结果原文** —— CLI 不给。
  中途派出失败（tool_call_update status=failed/error）的当场标失败。

纯逻辑，不碰 IO；`GeminiACPWorker` 在收到 tool_call 和这一轮结束时调。jetski / agy 都继承它。
"""
from __future__ import annotations

from typing import Any, Optional

__all__ = ["is_subagent_call", "subagent_args", "ACPSubagentTracker", "SUBAGENT_TOOLS",
           "DONE_NOTE"]

#: 派子 agent 的工具名。`manage_subagents`（查 / 停已派出的）不是派活，照普通工具记。
SUBAGENT_TOOLS = ("invoke_subagent",)

#: 结束时补在子助手页里的那一行（也作卡片上的摘要）。
DONE_NOTE = "已完成 · CLI 不回传子助手的内部步骤和结果原文，结论见主助手的回复"


def _tool_name(update: dict) -> str:
    name = str(update.get("name") or "")
    if name:
        return name
    # 老版本 / 没带 name 的：title 是「Run <tool>」
    title = str(update.get("title") or "")
    return title[4:].strip() if title.startswith("Run ") else ""


def is_subagent_call(update: dict) -> bool:
    """这条 ACP `tool_call` / `tool_call_update` 是不是在派子 agent。"""
    if not isinstance(update, dict):
        return False
    if update.get("sessionUpdate") not in ("tool_call", "tool_call_update"):
        return False
    return _tool_name(update) in SUBAGENT_TOOLS


def _get(d: Any, *keys: str) -> str:
    """大小写不敏感地取第一个非空字段（CLI 用 `Prompt` / `Role`，留着兼容小写写法）。"""
    if not isinstance(d, dict):
        return ""
    low = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        v = low.get(k.lower())
        if v not in (None, ""):
            return str(v)
    return ""


def subagent_args(update: dict) -> dict:
    """从 tool_call 里取 `{tu, desc, prompt, kind, bg}`。

    - `desc`：`Role`（「Subagent A Command Runner」这种短名）；没有就取 Prompt 第一行前 80 字
    - `kind`：`TypeName`（`self` ＝ 跟主 agent 同样的能力）；空就记 `subagent` ——
      状态机靠 kind 非空认「这是子 agent，不是后台命令」
    - `bg`：CLI 的子 agent 都是异步跑、但这一轮会等它跑完，所以按前台算；
      参数里显式带了后台标记才算后台（jetski 提前放行时不等，见 `ACPSubagentTracker(background=True)`）
    """
    args = update.get("rawInput") or update.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    prompt = _get(args, "Prompt", "prompt", "task", "instruction")
    role = _get(args, "Role", "description", "name", "title")
    desc = role or (prompt.strip().split("\n")[0] if prompt else "")
    bg_raw = _get(args, "run_in_background", "Background", "background")
    return {
        "tu": str(update.get("toolCallId") or ""),
        "desc": desc[:80],
        "prompt": prompt,
        "kind": _get(args, "TypeName", "subagent_type", "type") or "subagent",
        "bg": bg_raw.lower() in ("true", "1", "yes"),
    }


def _agent_tool_use(a: dict) -> dict:
    return {"type": "assistant", "message": {"content": [{
        "type": "tool_use", "id": a["tu"], "name": "Agent",
        "input": {"description": a["desc"], "prompt": a["prompt"],
                  "subagent_type": a["kind"], "run_in_background": a["bg"]},
    }]}}


def _task_started(a: dict) -> dict:
    return {"type": "system", "subtype": "task_started", "task_id": a["tu"],
            "tool_use_id": a["tu"], "subagent_type": a["kind"],
            "description": a["desc"], "is_backgrounded": a["bg"]}


def _sub_line(a: dict, text: str) -> dict:
    """子助手页里的一行（带 `parent_tool_use_id`，BotCore 记到它名下）。不打 `_chunk`：整段一行。"""
    return {"type": "assistant", "parent_tool_use_id": a["tu"],
            "message": {"content": [{"type": "text", "text": text}]}}


def _sub_result(a: dict, text: str) -> dict:
    return {"type": "user", "parent_tool_use_id": a["tu"],
            "message": {"content": [{"type": "tool_result", "content": text}]}}


def _task_done(a: dict, status: str, summary: str) -> dict:
    return {"type": "system", "subtype": "task_notification", "task_id": a["tu"],
            "tool_use_id": a["tu"], "status": status, "summary": summary}


class ACPSubagentTracker:
    """一轮里派出的子 agent。`on_update` / `finish` 返回要依次喂给 on_step 的事件。"""

    def __init__(self, background: bool = False) -> None:
        self._background = background        # 这一轮不等它们跑完（jetski 提前放行）
        self._open: dict[str, dict] = {}     # toolCallId → subagent_args，派出了、还没收尾
        self._seen: set[str] = set()

    def reset(self) -> None:
        self._open.clear()
        self._seen.clear()

    @property
    def open_count(self) -> int:
        return len(self._open)

    def _args(self, update: dict) -> dict:
        a = subagent_args(update)
        return dict(a, bg=True) if self._background else a

    def is_open(self, tu: str) -> bool:
        return tu in self._open

    def spawned(self, update: dict) -> Optional[dict]:
        """这条 update 是不是第一次见到的派活（是就返回 subagent_args）。不改状态。"""
        if not is_subagent_call(update):
            return None
        a = self._args(update)
        if not a["tu"] or a["tu"] in self._seen:
            return None
        return a

    def on_update(self, update: dict) -> list[dict]:
        if not is_subagent_call(update):
            return []
        a = self._args(update)
        tu = a["tu"]
        if not tu:
            return []
        status = str(update.get("status") or "")
        out: list[dict] = []
        if tu not in self._seen:
            # 第一次见到（通常是 tool_call in_progress；万一先到的是 update 也照样立卡片）
            self._seen.add(tu)
            self._open[tu] = a
            out += [_agent_tool_use(a), _task_started(a)]
            if a["prompt"]:
                out.append(_sub_line(a, f"任务：{a['prompt']}"))
        if status in ("failed", "error", "cancelled") and tu in self._open:
            a = self._open.pop(tu)
            err = update.get("error")
            if isinstance(err, dict):
                err = err.get("message")
            msg = f"派出失败：{err}" if err else "派出失败"
            out += [_sub_result(a, msg), _task_done(a, "failed", msg[:120])]
        # completed 只表示「派出去了」，子 agent 还在跑 —— 不收尾，等 finish
        return out

    def finish(self, ok: bool = True) -> list[dict]:
        """这一轮结束（`session/prompt` 回来了）。`ok=False`（报错 / 中断 / 超时）不发收尾：
        BotCore 结束这一轮时会把还开着的标成「不知道」，比硬说「完成」诚实。"""
        if not ok:
            self._open.clear()
            return []
        out: list[dict] = []
        for a in self._open.values():
            out += [_sub_result(a, DONE_NOTE), _task_done(a, "completed", DONE_NOTE)]
        self._open.clear()
        return out
