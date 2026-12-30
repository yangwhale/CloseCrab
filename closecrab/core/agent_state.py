"""Bot 在忙什么 —— 从 stream-json 事件里攒出一份「此刻的状态」。

给 iOS 那块大屏用：主 turn 在干啥、起了几个子 agent、各自跑完没有、
是在跑还是在等你点确认。

## 为什么单独一个纯逻辑模块

这里**不 import livekit、不 import 任何 IO**，所以能在开发机上直接跑测试。
状态机错一格的后果是「屏幕上显示的和实际不符」——那种错只能靠测试拦，
靠真机看是看不出来的（它看起来永远很合理）。

## 事件是怎么来的（2026-09-20 实测抓的原始流，不是猜的）

派一个子 agent，CLI 依次吐出：

    assistant   tool_use name=Agent          id=toolu_xxx
    system      subtype=task_started         task_id=af70… subagent_type=general-purpose
    user        parent_tool_use_id=toolu_xxx subagent_type=… task_description=…
    system      subtype=task_updated         task_id=af70…
    system      subtype=task_notification    task_id=af70… status=completed summary=…
    result      subtype=success              num_turns=2

**有专门的任务生命周期事件**，不用从 `parent_tool_use_id` 硬推。

⚠️ 2026-09-20 实测时 `task_started` 里**没有** tool_use_id，只能靠「Agent 工具调用
之后紧跟着的那条 task_started 就是它」这个顺序假设配对。**CLI 2.1.280（2026-12-14 实测）
已经带了** `tool_use_id` / `is_backgrounded` / `spawn_depth`，`task_progress` 带
`usage.tool_uses` —— 有 id 就直接对 id，没有才退回顺序假设。连不上照旧记一笔
`unlinked`，不假装连上了。

## 2026-12-14：给 App 步骤详情页的分层导航补字段

`tasks[]` 每条加 `tu`（派它的 Agent 调用 id 的短钥匙，跟 `cc.bot.step.sub` 同一把，
见 `step_format.short_tu`）、`bg`（后台）、`n`（已调几次工具）、`last`（最新一步原样那行，80 字）、
`par`（父 agent 的 tu，孙 agent 才有）。快照顶层加 `log`（这一轮的日志 id）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .step_format import format_step, short_tu

__all__ = ["AgentState", "TaskView", "describe_tool"]


def describe_tool(name: str, inp: dict) -> str:
    """一个工具调用 → 一句人话。

    给屏幕看的，所以是「在读 xxx.py」不是 `Read(file_path=...)`。
    不认识的工具**如实说不认识**（显示工具名），不要编一个动词上去。
    """
    import os

    def _base(p: Any) -> str:
        return os.path.basename(str(p)) if p else ""

    n = name or ""
    if n in ("Read", "Write", "Edit", "NotebookEdit"):
        verb = {"Read": "在读", "Write": "在写", "Edit": "在改",
                "NotebookEdit": "在改"}[n]
        return f"{verb} {_base(inp.get('file_path'))}".strip()
    if n == "Bash":
        cmd = str(inp.get("command", "")).strip().split("\n")[0]
        return f"在跑 {cmd[:60]}" if cmd else "在跑命令"
    if n in ("Grep", "Glob"):
        return f"在搜 {str(inp.get('pattern', ''))[:40]}"
    if n in ("WebSearch",):
        return f"在搜网页 {str(inp.get('query', ''))[:40]}"
    if n in ("WebFetch",):
        return f"在读网页 {str(inp.get('url', ''))[:50]}"
    if n in ("Agent", "Task"):
        return f"在派活 {str(inp.get('description', ''))[:40]}"
    if n == "TodoWrite":
        return "在列计划"
    if n == "Skill":
        return f"在用 {inp.get('skill', '')}"
    # MCP 工具按前缀归类。不归的话它们全挤在「其它」里，
    # 而查 wiki 和搜网页在屏幕上应该是两回事。
    low = n.lower()
    if "wiki" in low:
        return "在查 wiki"
    if any(k in low for k in ("search", "tavily", "jina", "brave")):
        return "在搜网页"
    if any(k in low for k in ("browser", "chrome", "playwright")):
        return "在开浏览器"
    if any(k in low for k in ("image", "multimodal", "vision")):
        return "在看图"
    return f"在用 {n}" if n else "在忙"


@dataclass
class TaskView:
    """一个子 agent。"""

    task_id: str
    kind: str = ""              # subagent_type
    what: str = ""              # 派它去干什么
    started_at: float = 0.0
    done_at: Optional[float] = None
    status: str = "running"     # running / completed / failed
    summary: str = ""           # 干完之后那一句
    activity: str = ""          # 此刻在干啥（连得上才有，见模块文档）
    tool_use_id: str = ""       # 跟 parent_tool_use_id 对上用的
    background: bool = False    # 后台跑的（run_in_background / is_backgrounded）
    tool_uses: int = 0          # 已调几次工具（自己数 ＋ task_progress 校准，取大的）
    last_step: str = ""         # 最新一步，原样那行（`format_step` 的格式），截 80
    parent_tu: str = ""         # 父 agent 的 Agent 调用 id（孙 agent 才有）

    @property
    def is_subagent(self) -> bool:
        """真子 agent，还是后台任务。

        ⚠️ **`task_started` 不只发给子 agent** —— 后台 Bash 也发。
        2026-09-20 上线第一分钟就被真实数据抓到：屏幕上显示「1 个子 agent
        已完成」，而那其实是一条后台命令，摘要写的是那条命令的描述。

        判别依据是 `subagent_type`：真子 agent 带（`general-purpose` 之类），
        后台任务不带。**这条是从实测事件里读出来的，不是约定。**
        """
        return bool(self.kind)

    @property
    def running(self) -> bool:
        return self.done_at is None

    @property
    def waiting(self) -> bool:
        return self.running and self.status == "waiting"

    def elapsed(self, now: float) -> float:
        return (self.done_at or now) - self.started_at


@dataclass
class AgentState:
    """**一个 turn 的状态。** 喂原始事件进去，读属性出来。

    `on_event` 返回「**耐久状态**变了没有」—— 变了才值得走参与者属性
    （每改一次都是一趟信令）。滚动的流水另有出口，不看这个返回值。
    """

    turn_active: bool = False
    turn_started_at: float = 0.0
    turn_ended_at: Optional[float] = None
    #: 在等人点确认（批准工具 / 选方案 / 回答问题）。等的是什么放这里。
    waiting_for: str = ""
    #: bot 举手时给的推荐答案（`<ask-user>摘要|答案一|答案二</ask-user>`），0~4 个。
    #: 只在 `waiting_for` 非空时有意义 —— 快照里也只在那时带出去，
    #: 所以各处清 `waiting_for` 时不用记得顺手清它。
    wait_options: list = field(default_factory=list)
    #: 跟 `wait_options` 一一对应的按钮短标签。
    wait_labels: list = field(default_factory=list)
    #: 主 agent 此刻在干啥（最后一个**不带父 ID** 的工具调用）
    main_activity: str = ""
    tasks: dict[str, TaskView] = field(default_factory=dict)
    #: 有子 agent 的活动挂不到任何一条任务上的次数。**不藏起来。**
    unlinked: int = 0
    #: 这一轮**被派去干什么** —— 就是用户那句话。
    #:
    #: ⚠️ Chris 2026-09-20：「这个主 agent 为什么不能拥有 Task 和 Summary？
    #: 后面总是跟着一句『在跑命令』之类的，那也看不出来任务到底在干啥。」
    #: 他说得对，而且**不是「做不到」是「没送」** —— 子 agent 的任务来自
    #: 派活时那句描述、摘要来自它的回报，主 turn 这两样都有对应物：
    #:   任务 = 用户原话（`_pure_text`，去掉 channel / 时间那些标记之后）
    #:   摘要 = 回复的第一句
    #: 之前那一格填的是「此刻在调哪个工具」，那是**过程**不是**任务**。
    task: str = ""
    #: 这一轮**做成了什么** —— 回复的第一句。turn 结束时才有。
    summary: str = ""
    #: 这一轮的日志 id（Firestore `logs/{id}`；没开库时是内存里的 `mem-…`）。App 拿它调
    #: `cc.turn.steps` 拉完整步骤。BotCore 在 `begin_turn` 之后设。
    log: str = ""
    #: 这一轮的概括式短标题（「装 App 73992c3」），App 步骤页顶上那行。一轮开始时 BotCore 起后台任务
    #: 调小模型生成（`core/turn_title.py`），回来才有 —— 空串＝还没有 / 生成失败，App 用截断规则兜底。
    title: str = ""

    _pending_agent_tool: list = field(default_factory=list, repr=False)
    _by_tool_use: dict = field(default_factory=dict, repr=False)

    # ── 生命周期 ──────────────────────────────────────────────

    def begin_turn(self, now: Optional[float] = None, *, task: str = "") -> None:
        now = time.time() if now is None else now
        self.task = task[:80]
        self.summary = ""
        self.log = ""
        self.title = ""
        self.turn_active = True
        self.turn_started_at = now
        self.turn_ended_at = None
        self.waiting_for = ""
        self.main_activity = "在想"
        self.tasks.clear()
        self.unlinked = 0
        self._pending_agent_tool.clear()
        self._by_tool_use.clear()

    def end_turn(self, now: Optional[float] = None, *, summary: str = "") -> None:
        now = time.time() if now is None else now
        if summary:
            self.summary = summary[:80]
        self.turn_active = False
        self.turn_ended_at = now
        self.waiting_for = ""
        self.main_activity = ""
        # ⚠️ **不清 tasks。** turn 结束之后那块屏还要显示「刚才派了 3 个、
        #    都干完了」。清掉的话屏幕会在结束那一瞬间变空，
        #    看起来像什么都没发生过。
        for t in self.tasks.values():
            if t.running and not self._lives_on(t):
                # turn 都结束了还挂着 running 的，是我们漏收了收尾事件。
                # 标成 unknown 而不是 completed —— 不知道就说不知道。
                t.status = "unknown"
                t.done_at = now
        # ⚠️ **后台子 agent（和它派的孙 agent）不标 unknown。** 它们本来就会在这一轮结束后接着跑，
        #    跑完 CLI 会在两轮之间发 `task_notification`，由 `on_idle_event` 收（2026-12-14 晚）。
        #    原来这里一律标 unknown、done_at 定在这一刻，之后再也没人更新：
        #    App 上三个后台子助手早跑完了，卡片还写着「后台继续中 · 1 步 · 10秒」。

    def _lives_on(self, t: TaskView) -> bool:
        """这一轮结束后它还会接着跑：后台子 agent，或者祖上有一个后台子 agent 的孙 agent。"""
        seen: set[str] = set()
        cur: Optional[TaskView] = t
        while cur is not None and cur.task_id not in seen:
            seen.add(cur.task_id)
            if cur.is_subagent and cur.background:
                return True
            cur = self._by_tool_use.get(cur.parent_tu) if cur.parent_tu else None
        return False

    def adopt_background(self, prev: Optional["AgentState"]) -> None:
        """新的一轮开始时，把上一轮还在跑的后台子 agent（连同它的孙 agent）接过来。

        两轮之间 worker 收到的事件由上一轮的状态收（`on_idle_event`）；但新一轮一开始，
        事件全进这一轮的状态机 —— 上一轮的后台子 agent 跑完时发的 `task_notification`
        在这里对不上任何 task_id，会被当成一条「后台命令」补进来，它真正的状态没人更新。
        接过来以后它照样在 `tasks` 里（带 `tu`，App 按 `tu` 认它是哪一轮的哪张卡片）。
        """
        if prev is None or prev is self:
            return
        for tid, t in prev.tasks.items():
            if t.running and prev._lives_on(t) and tid not in self.tasks:
                self.tasks[tid] = t
                if t.tool_use_id:
                    self._by_tool_use[t.tool_use_id] = t

    def rebind_task(self, task_id: str, tool_use_id: str) -> bool:
        """把一条任务的钥匙改成派它的那个 Agent 调用（SendMessage 恢复的子 agent，见
        `turn_steps.note_task_started`）。CLI 给恢复的那条 `task_started` 带的是 SendMessage 的 id，
        快照里的 `tu` 就对不上它的步骤和角标 —— 2026-12-14 16:11：步骤页把它算成在跑，角标却不算。"""
        t = self.tasks.get(task_id or "")
        if t is None or not tool_use_id or t.tool_use_id == tool_use_id:
            return False
        t.tool_use_id = tool_use_id
        self._by_tool_use[tool_use_id] = t
        return True

    #: 两轮之间能收的系统事件（任务生命周期）。`task_started` 另外判，见 `on_idle_event`。
    _IDLE_SYSTEM = ("task_progress", "task_notification", "task_completed", "task_updated")

    def on_idle_event(self, d: dict, now: Optional[float] = None) -> bool:
        """两轮之间（这一轮已经结束）收到的事件。返回耐久状态有没有变。

        只收**后台子 agent 那一侧**的：任务生命周期（`system` 的 task_progress / task_notification…）
        和带 `parent_tool_use_id` 的 assistant / user 事件（数工具次数、最新一步、它又派了谁）。
        ⛔ **不收主 agent 的、不收 `result`**：两轮之间 CLI 收到通知会自己跑一小段主 agent
        （汇报结论），那段的 `result` 喂进 `on_event` 会走 `end_turn`，主 agent 的工具会改写 `act`。
        `task_started` 只认孙 agent（它的 Agent 调用刚从子 agent 的事件里排进待配对）——
        主 agent 两轮之间派的不归这一轮。
        """
        now = time.time() if now is None else now
        t = d.get("type", "")
        sub = d.get("subtype", "")
        if t == "system":
            if sub in self._IDLE_SYSTEM:
                # 只认这一轮自己的任务：两轮之间那段主 agent 起的后台命令不往这一轮里补。
                if (d.get("task_id") or "") not in self.tasks:
                    return False
                return self._on_system(d, sub, now)
            if sub == "task_started":
                tuid = d.get("tool_use_id") or ""
                if d.get("_resumed") or (tuid and any(p[0] == tuid for p in self._pending_agent_tool)):
                    return self._on_system(d, sub, now)
            return False
        if t in ("assistant", "user") and d.get("parent_tool_use_id"):
            return self.on_event(d, now)
        if t == "assistant" and d.get("_polled"):
            # Jetski 主 agent 两轮之间派的：没有别的轮次可归，挂在这一轮。只排配对，不动 `act`。
            act = self.main_activity
            self._on_assistant(d, "", now)
            self.main_activity = act
        return False

    # ── 喂事件 ────────────────────────────────────────────────

    def on_event(self, d: dict, now: Optional[float] = None) -> bool:
        """喂一条原始 stream-json 事件。返回耐久状态有没有变。"""
        now = time.time() if now is None else now
        t = d.get("type", "")
        sub = d.get("subtype", "")
        parent = d.get("parent_tool_use_id") or ""

        if t == "system":
            return self._on_system(d, sub, now)
        if t == "result":
            self.end_turn(now)
            return True
        if t == "assistant":
            return self._on_assistant(d, parent, now)
        if t == "user" and parent:
            # 子 agent 那一侧的消息。带着 task_description，
            # 是我们唯一能拿到「它被派去干什么」的地方。
            task = self._by_tool_use.get(parent)
            if task is None:
                self.unlinked += 1
                return False
            desc = d.get("task_description") or ""
            if desc and not task.what:
                task.what = desc[:60]
                return True
        return False

    # ── 内部 ──────────────────────────────────────────────────

    def _on_system(self, d: dict, sub: str, now: float) -> bool:
        tid = d.get("task_id") or ""
        if sub == "task_started" and tid and d.get("_resumed") and tid in self.tasks:
            # 跑完的子 agent 又被叫醒了（Jetski，见 `jetski_subagents`）
            task = self.tasks[tid]
            task.status, task.done_at, task.summary = "running", None, ""
            return True
        if sub == "task_started" and tid:
            task = TaskView(task_id=tid, kind=d.get("subagent_type") or "",
                            started_at=now)
            tuid = d.get("tool_use_id") or ""
            pending = None
            if tuid:
                # CLI 2.1.280 起直接带 id：对 id，不靠顺序。对不上（后台 Bash 的 task_started
                # 带的是那条 Bash 的 id）就不碰待配对队列 —— 原来的顺序假设会把它错配到
                # 下一个 Agent 调用上。
                for i, p in enumerate(self._pending_agent_tool):
                    if p[0] == tuid:
                        pending = self._pending_agent_tool.pop(i)
                        break
            elif self._pending_agent_tool:
                # 老 CLI 不带 id：跟刚才那个 Agent 工具调用配对。**顺序假设，见模块文档。**
                pending = self._pending_agent_tool.pop(0)
            if pending is not None:
                tuid, what, par, bg = pending
                task.what = what
                task.parent_tu = par
                task.background = bg
            elif d.get("_resumed"):
                task.parent_tu = d.get("_parent_tu") or ""
            if tuid:
                task.tool_use_id = tuid
                if pending is not None or task.is_subagent:
                    self._by_tool_use[tuid] = task
            if d.get("is_backgrounded") is not None:
                task.background = bool(d.get("is_backgrounded"))
            if not task.what and d.get("description"):
                task.what = str(d.get("description"))[:60]
            self.tasks[tid] = task
            return True
        if sub == "task_progress":
            task = self.tasks.get(tid) if tid else None
            if task is None and d.get("tool_use_id"):
                task = self._by_tool_use.get(d.get("tool_use_id"))
            if task is None:
                return False
            usage = d.get("usage") or {}
            n = usage.get("tool_uses") if isinstance(usage, dict) else None
            if isinstance(n, int) and n > task.tool_uses:
                task.tool_uses = n
                return True
            return False
        if sub in ("task_notification", "task_completed") and tid:
            task = self.tasks.get(tid)
            if task is None:
                # 收尾先到、开始没见着。补一条，别丢 —— 但它没有
                # `subagent_type`，所以会落进「后台任务」那一栏，不算子 agent。
                task = TaskView(task_id=tid, started_at=now)
                self.tasks[tid] = task
            status = d.get("status") or "completed"
            task.status = status
            task.summary = (d.get("summary") or "")[:120]
            if status == "waiting":         # swarm 成员在等人点名：没在干活，也没跑完
                task.done_at, task.activity = None, ""
            elif status != "running":
                task.done_at = now
                task.activity = ""
            return True
        return False

    def _on_assistant(self, d: dict, parent: str, now: float) -> bool:
        changed = False
        for block in (d.get("message", {}) or {}).get("content", []) or []:
            if not isinstance(block, dict):
                continue
            bt = block.get("type")
            if bt == "thinking":
                if not parent and self.main_activity != "在想":
                    self.main_activity = "在想"
                    changed = True
                continue
            if bt != "tool_use":
                continue

            name = block.get("name", "")
            inp = block.get("input", {}) or {}
            what = describe_tool(name, inp)

            if parent:
                task = self._by_tool_use.get(parent)
                if task is None:
                    self.unlinked += 1
                else:
                    task.activity = what
                    task.tool_uses += 1
                    line = format_step({"type": "assistant", "message": {"content": [block]}})
                    if line:
                        task.last_step = line[0][:80]
                    changed = True
                if name in ("Agent", "Task"):
                    # 子 agent 又派了孙 agent：同样排进待配对，记下父亲是谁（§8 递归规则）。
                    self._pending_agent_tool.append(
                        (block.get("id", ""), str(inp.get("description", ""))[:60],
                         parent, bool(inp.get("run_in_background"))))
                continue

            # 主 agent 自己的工具
            if name in ("Agent", "Task"):
                self._pending_agent_tool.append(
                    (block.get("id", ""), str(inp.get("description", ""))[:60],
                     "", bool(inp.get("run_in_background"))))
            if name in ("ExitPlanMode", "AskUserQuestion"):
                self.waiting_for = ("等你批准方案" if name == "ExitPlanMode"
                                    else "等你回答")
                changed = True
            self.main_activity = what
            changed = True
        return changed

    def on_permission_request(self, tool: str) -> bool:
        """要人点「允许」了。由 worker 的 control_request 那条路调。"""
        self.waiting_for = f"等你允许 {tool}"
        return True

    def on_permission_resolved(self) -> bool:
        if not self.waiting_for:
            return False
        self.waiting_for = ""
        return True

    # ── 出口 ──────────────────────────────────────────────────

    def snapshot(self, now: Optional[float] = None,
                 owner_of: Optional[Callable[[str], Optional[str]]] = None) -> dict:
        """给客户端看的一份。**字段短，因为要塞进参与者属性。**

        `owner_of`：子 agent 短钥匙 → 它的步骤记在哪一轮（`TurnStepStore.owner_of`），填 `tasks[].log`。
        这里不碰 IO，由 BotCore 传进来；不传就是空串。
        """
        now = time.time() if now is None else now

        def _log(t: TaskView) -> str:
            if owner_of is None or not t.is_subagent or not t.tool_use_id:
                return ""
            try:
                return owner_of(short_tu(t.tool_use_id)) or ""
            except Exception:  # noqa: BLE001 —— 查不到就当不知道，快照照发
                return ""
        subs = [t for t in self.tasks.values() if t.is_subagent]
        bgs = [t for t in self.tasks.values() if not t.is_subagent]
        return {
            "v": 1,
            "on": self.turn_active,
            "wait": self.waiting_for,
            # 推荐答案：app 用它替换那两颗固定的快捷回复（没有就照旧显示固定的）。
            "opts": list(self.wait_options) if self.waiting_for else [],
            # 按钮上的短标签，跟 opts 一一对应。**另开一个键而不是把 opts 改成对象数组** ——
            # 已经装出去的 app 把 opts 解成字符串数组，改类型会让整份快照解不出来。
            "optl": list(self.wait_labels) if self.waiting_for else [],
            "act": self.main_activity,
            # 主 turn 的任务和摘要。**跟子 agent 那两格是同一个语义** ——
            # 跑着的时候看「被派去干什么」，干完了看「做成了什么」。
            "task": self.task,
            "sum": self.summary,
            "sec": round((self.turn_ended_at or now) - self.turn_started_at, 1)
                   if self.turn_started_at else 0.0,
            # 子 agent 和后台任务**分开数**。混在一起的话，跑一条后台命令
            # 屏幕上就多一个「子 agent」，而那是假的。
            # 在等人点名的 swarm 成员两边都不算，有才多一个 `wait`。
            "subs": {"run": sum(1 for t in subs if t.running and not t.waiting),
                     "done": sum(1 for t in subs if not t.running),
                     **({"wait": w} if (w := sum(t.waiting for t in subs)) else {})},
            "bg": {"run": sum(1 for t in bgs if t.running),
                   "done": sum(1 for t in bgs if not t.running)},
            "tasks": [
                {
                    "id": t.task_id[:8],
                    "sub": t.is_subagent,
                    "kind": t.kind,
                    "what": t.what,
                    "act": t.activity,
                    "st": t.status,
                    "sec": round(t.elapsed(now), 1),
                    "sum": t.summary,
                    # ⑧ 跟步骤对上的钥匙和卡片上那几格（2026-12-14）。
                    "tu": short_tu(t.tool_use_id),
                    "bg": t.background,
                    "n": t.tool_uses,
                    "last": t.last_step,
                    "par": short_tu(t.parent_tu),
                    # 它的步骤记在哪一轮（2026-12-30）。App 本机没见过那一轮（重装 / 重开过）时
                    # 拿它调 `cc.turn.steps`；空串＝不知道（后台命令、服务端内存里没有那一轮）。
                    "log": _log(t),
                }
                for t in self.tasks.values()
            ],
            # ⚠️ 这个数不为 0 就说明「某个子 agent 在干啥」那一栏不完整。
            #    **要显示出来**，不然屏幕会安静地少掉一部分。
            "unlinked": self.unlinked,
            # 这一轮的日志 id，App 拿它调 `cc.turn.steps`。空串＝不知道（老路径 / 后台回复那份）。
            "log": self.log,
            # 这一轮的短标题（2026-12-14 晚）。空串＝还没生成好 / 失败，App 用截断兜底。
            "title": self.title,
        }
