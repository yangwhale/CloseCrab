"""按日志 id 拉一轮的全部步骤 —— App 步骤详情页的数据源（RPC `cc.turn.steps`）。

Chris 2026-12-14 批的设计稿（「CloseCrab App · 步骤详情页设计」MVP 第 ② 条）：

- App 实时收的 `cc.bot.step` 走不可靠档、丢了不补、每行只有 180 字；
- Firestore 日志里那份 `steps` 工具行 500 字、💬 行 2000 字，但 App 不直连 Firestore；
- ⇒ 新加一个 RPC：**先看内存里最近几轮，没有再读 Firestore `logs/{log}`**，照 `cc.history`
  的规矩按 14 KB 分页（LiveKit RPC 回包上限 15 KiB）。

内存这份比 Firestore 那份多两样东西：每行是谁的（`subs`，主 agent 为空串）和这一轮派出的
子 agent（`spawns`）—— App 靠它们在一轮结束「拉完整版替换」之后仍能分层显示。Firestore 那份
是纯字符串数组（第二步才结构化），回包里就不带这两样，App 照旧显示一层。

线程：BotCore 在主 loop 里写，RPC 在 LiveKit 自己那条线程的 loop 里读 —— 全部走一把锁。
读 Firestore 是阻塞调用，RPC 那边放 executor 里跑（`load_from_db`）。

纯逻辑 ＋ 一个可注入的读库函数，不 import livekit / firestore，能直接单测。
"""
from __future__ import annotations

import json as _json
import logging
import threading
from collections import OrderedDict, deque
from typing import Callable, Optional

from .step_format import clip_line, omit_marker, pure_user_text, short_tu

log = logging.getLogger("closecrab.core.turn_steps")

__all__ = ["TurnStepStore", "get_store", "STEPS_RPC", "STEPS_BYTES_BUDGET",
           "register_turn_steps_rpc"]

STEPS_RPC = "cc.turn.steps"
#: 回包按这个字节数截（同 `cc.history`，LiveKit RPC 回包上限 15 KiB，留 1 KiB 余量）。
STEPS_BYTES_BUDGET = 14_000
#: 内存里留最近几轮。设计稿：App 只对最近 20 轮回复挂「N 步 ›」，多留几轮给切房间 / 重连。
MAX_TURNS = 30
#: 一轮在内存里最多留多少行（头 50 ＋ 尾 2950）。超过的中间换成省略行 —— 只是防内存无界，
#: 实测最长的一轮几百行（设计稿 §0 体量表），正常碰不到。
MEM_HEAD = 50
MEM_TAIL = 2950
#: Firestore 读回来的缓存几轮（翻页时不用每页都读一次库）。
DB_CACHE = 10


def _dumps(o) -> str:  # noqa: ANN001
    return _json.dumps(o, ensure_ascii=False, separators=(",", ":"))


class _Turn:
    """一轮。只在 `TurnStepStore` 的锁里改。"""

    __slots__ = ("log", "status", "started", "duration", "ctx_pct", "turn_no", "worker",
                 "model", "task", "title", "head", "tail", "total", "spawns", "src")

    def __init__(self, log_id: str, *, src: str = "mem"):
        self.log = log_id
        self.status = "running"
        self.started: Optional[float] = None
        self.duration: Optional[float] = None
        self.ctx_pct: Optional[int] = None
        self.turn_no: Optional[int] = None
        self.worker = ""
        self.model = ""
        self.task = ""
        self.title = ""                                         # 概括式短标题（`turn_title`，可能晚到 / 没有）
        self.head: list[tuple[str, str]] = []                  # (行, sub)
        self.tail: deque = deque(maxlen=MEM_TAIL)
        self.total = 0                                          # 这一轮一共收过几行（含被省掉的）
        self.spawns: "OrderedDict[str, dict]" = OrderedDict()   # sub → {sub, desc, bg, kind, par, n}
        self.src = src

    # 实时行的序号（`cc.bot.step.n`）是「这一轮第几行」，从 0 起、含被省掉的。
    def append(self, lines: list[str], sub: str) -> int:
        n0 = self.total
        for line in lines:
            if len(self.head) < MEM_HEAD:
                self.head.append((line, sub))
            else:
                self.tail.append((line, sub))
            self.total += 1
        return n0

    def display(self) -> tuple[list[str], list[str], int]:
        """（行, 每行的 sub, 省掉了几行）。省了的话中间插一行省略行（sub 为空）。"""
        rows = list(self.head)
        omitted = self.total - len(self.head) - len(self.tail)
        if omitted > 0:
            rows.append((omit_marker(omitted), ""))
        rows.extend(self.tail)
        return [r[0] for r in rows], [r[1] for r in rows], max(omitted, 0)

    def display_index(self, n: int) -> Optional[int]:
        """实时序号 → `display()` 里的下标；落在被省掉的那段就是 None。"""
        omitted = self.total - len(self.head) - len(self.tail)
        if n < len(self.head):
            return n
        if omitted <= 0:
            return n
        first_tail = self.total - len(self.tail)
        if n >= first_tail:
            return len(self.head) + 1 + (n - first_tail)
        return None


class TurnStepStore:
    """最近几轮的步骤（内存）＋ 按需读 Firestore。一个进程一份（`get_store()`）。"""

    def __init__(self, max_turns: int = MAX_TURNS):
        self._lock = threading.Lock()
        self._turns: "OrderedDict[str, _Turn]" = OrderedDict()
        self._db: "OrderedDict[str, _Turn]" = OrderedDict()
        self._max = max_turns
        #: `fn(log_id) -> dict | None`，返回 Firestore `logs/{log_id}` 的文档内容。BotCore 有库时设。
        self.loader: Optional[Callable[[str], Optional[dict]]] = None
        #: 子 agent 的 agentId（`task_started.task_id`）→ 派它的那个 Agent 调用的完整 id。
        #: SendMessage 恢复一个子 agent 时，CLI 发的 `task_started` 带的是 **SendMessage 那次调用的 id**，
        #: 而它恢复后的步骤 `parent_tool_use_id` 仍是**原来那个 Agent 调用的 id**（2026-12-14 实测）——
        #: 靠这张表把两边对上。只在内存里，重启后由 `BotCore` 从 CLI 的会话记录里补。
        self._agents: "OrderedDict[str, str]" = OrderedDict()

    # ── 写（BotCore，主 loop）────────────────────────────────────────────

    def begin(self, log_id: str, *, task: str = "", started: Optional[float] = None,
              worker: str = "", model: str = "") -> None:
        if not log_id:
            return
        with self._lock:
            t = _Turn(log_id)
            t.task = (task or "")[:200]
            t.started = started
            t.worker, t.model = worker or "", model or ""
            self._turns[log_id] = t
            self._turns.move_to_end(log_id)
            while len(self._turns) > self._max:
                self._turns.popitem(last=False)

    def append(self, log_id: str, lines: list[str], sub: str = "") -> int:
        """记几行，返回第一行的序号（`cc.bot.step.n`）。这一轮不在内存里就返回 -1。"""
        with self._lock:
            t = self._turns.get(log_id)
            if t is None:
                return -1
            return t.append([clip_line(x) for x in lines], sub or "")

    def spawn(self, log_id: str, items: list[dict]) -> None:
        """记这一轮派出的子 agent。`items` 每条 `{sub, desc, bg, kind, par, n}`（n ＝ 派活那一行的序号）。"""
        with self._lock:
            t = self._turns.get(log_id)
            if t is None:
                return
            for it in items:
                sub = str(it.get("sub") or "")
                if sub:
                    t.spawns[sub] = {"sub": sub, "desc": str(it.get("desc") or "")[:80],
                                     "bg": bool(it.get("bg")), "kind": str(it.get("kind") or ""),
                                     "par": str(it.get("par") or ""), "n": int(it.get("n") or 0)}

    def note_agent(self, agent_id: str, tool_use_id: str) -> None:
        """记下 agentId → 派它的 Agent 调用 id（见 `_agents`）。只留最近 500 个。"""
        if not agent_id or not tool_use_id:
            return
        with self._lock:
            self._agents[agent_id] = tool_use_id
            self._agents.move_to_end(agent_id)
            while len(self._agents) > 500:
                self._agents.popitem(last=False)

    def agent_tool_use(self, agent_id: str) -> Optional[str]:
        with self._lock:
            return self._agents.get(agent_id or "")

    def last_n(self, log_id: str) -> int:
        """这一轮最后一行的序号（还没有行、或者不在内存里就是 -1）。"""
        with self._lock:
            t = self._turns.get(log_id)
            return t.total - 1 if t is not None else -1

    def owner_of(self, sub: str) -> Optional[str]:
        """哪一轮派出了这个子 agent（`sub` 短钥匙）。新的轮次优先；内存里没有就 None。

        后台子 agent 在派它的那一轮结束后还会接着跑（实测 12 分钟），它后面的步骤要记回派它的那一轮，
        App 在那一轮的子 agent 页里才看得到 —— 见 `BotCore._record_sub_step`。
        """
        if not sub:
            return None
        with self._lock:
            for log_id in reversed(self._turns):
                if sub in self._turns[log_id].spawns:
                    return log_id
        return None

    def set_title(self, log_id: str, title: str) -> bool:
        """记下这一轮的短标题（`turn_title.generate` 回来以后）。这一轮不在内存里就 False。"""
        if not title:
            return False
        with self._lock:
            t = self._turns.get(log_id)
            if t is None:
                return False
            t.title = title[:40]
            return True

    def finish(self, log_id: str, *, status: str, duration: Optional[float] = None,
               ctx_pct: Optional[int] = None, turn_no: Optional[int] = None,
               worker: str = "", model: str = "") -> None:
        with self._lock:
            t = self._turns.get(log_id)
            if t is None:
                return
            t.status = status
            t.duration = duration
            t.ctx_pct = ctx_pct
            t.turn_no = turn_no
            if worker:
                t.worker = worker
            if model:
                t.model = model

    # ── 读（RPC，LiveKit 线程）──────────────────────────────────────────

    def has(self, log_id: str) -> bool:
        with self._lock:
            return log_id in self._turns or log_id in self._db

    def load_from_db(self, log_id: str) -> bool:
        """【阻塞】内存里没有时从 Firestore 读一轮进缓存。读到返回 True。异常只 log。"""
        fn = self.loader
        if fn is None or not log_id:
            return False
        try:
            doc = fn(log_id)
        except Exception:   # noqa: BLE001 —— 旁路，不许冒出去
            log.warning("cc.turn.steps 读 Firestore 失败: %s", log_id, exc_info=True)
            return False
        if not doc:
            return False
        t = _Turn(log_id, src="db")
        steps = [str(x) for x in (doc.get("steps") or []) if isinstance(x, str)]
        t.append(steps, "")
        t.status = str(doc.get("status") or "")
        dur = doc.get("duration_seconds")
        t.duration = float(dur) if isinstance(dur, (int, float)) else None
        cp = doc.get("ctx_pct")
        t.ctx_pct = int(cp) if isinstance(cp, (int, float)) else None
        tn = doc.get("turn_no")
        t.turn_no = int(tn) if isinstance(tn, (int, float)) else None
        t.model = str(doc.get("model") or "")
        wk = str(doc.get("worker") or "")
        if not wk and doc.get("worker_type"):
            try:
                from ..utils.model_display import shorten_worker_name
                wk = shorten_worker_name(_worker_alias(str(doc.get("worker_type"))))
            except Exception:   # noqa: BLE001
                wk = ""
        t.worker = wk
        # 日志 `user` 是带 `[channel: …][当前时间: …][from: …]` 的原文；跟内存那份（BotCore 传进来的
        # 已经去过标记）口径对齐，不然历史轮次的「任务：」后面全是标记。
        t.task = pure_user_text(str(doc.get("user") or ""))[:200]
        t.title = str(doc.get("title") or "")[:40]
        with self._lock:
            self._db[log_id] = t
            self._db.move_to_end(log_id)
            while len(self._db) > DB_CACHE:
                self._db.popitem(last=False)
        return True

    def page(self, log_id: str, since: int = 0, budget: int = STEPS_BYTES_BUDGET) -> Optional[dict]:
        """RPC 回包（dict）；内存和缓存里都没有这一轮就 None（调用方再去读库）。

        - `since`：从 `steps` 的第几行开始（第一页 0）。`more` 为真就拿 `next` 当 `since` 再调。
        - 字段缺省就不发（老日志没有 ctx_pct / turn_no / model），App 那一格不画。
        - `subs` 只在内存那份、而且有子 agent 的行时才带（跟 `steps` 一一对应，空串＝主 agent）；
          `spawns` 只在第一页带。
        - 单独一行就超预算的截短到放得下（工具行 ≤500 字、💬 行 ≤2000 字 ≈ 6 KB，实际碰不到）。
        """
        try:
            since = max(0, int(since or 0))
        except (TypeError, ValueError):
            since = 0
        with self._lock:
            t = self._turns.get(log_id) or self._db.get(log_id)
            if t is None:
                return None
            steps, subs, omitted = t.display()
            spawns = []
            if since == 0:
                for sp in t.spawns.values():
                    item = dict(sp)
                    item["at"] = t.display_index(item.pop("n", 0))
                    spawns.append(item)
            head = {"ok": True, "log": t.log, "src": t.src, "status": t.status,
                    "total": len(steps)}
            for k, v in (("started", t.started), ("duration", t.duration),
                         ("ctx_pct", t.ctx_pct), ("turn_no", t.turn_no),
                         ("worker", t.worker), ("model", t.model), ("task", t.task),
                         ("title", t.title)):
                if v not in (None, ""):
                    head[k] = v
            if omitted:
                head["omitted"] = omitted
        with_subs = any(subs)
        if spawns:
            head["spawns"] = spawns
        out_steps: list[str] = []
        out_subs: list[str] = []
        skeleton = dict(head, steps=[], more=True, next=len(steps))
        if with_subs:
            skeleton["subs"] = []
        size = len(_dumps(skeleton).encode("utf-8"))
        i = since
        while i < len(steps):
            line = steps[i]
            cost = len(_dumps(line).encode("utf-8")) + 1
            if with_subs:
                cost += len(_dumps(subs[i]).encode("utf-8")) + 1
            if size + cost > budget:
                if out_steps:
                    break
                # 单独一行就放不下：截短到放得下（字符数按字节粗估，宁短勿超）
                room = max(0, budget - size - 8)
                line = line[: max(1, room // 4)]
                cost = len(_dumps(line).encode("utf-8")) + 1 + (len(_dumps(subs[i]).encode("utf-8")) + 1
                                                               if with_subs else 0)
            out_steps.append(line)
            if with_subs:
                out_subs.append(subs[i])
            size += cost
            i += 1
        resp = dict(head, steps=out_steps, more=i < len(steps), next=i)
        if with_subs:
            resp["subs"] = out_subs
        return resp


# ── 子 agent 归哪一轮（2026-12-14）─────────────────────────────────────────

def agent_tool_use_from_transcript(path: str, agent_id: str) -> Optional[str]:
    """在 CLI 的会话记录（`~/.claude/projects/<cwd>/<session>.jsonl`）里找：派出 agentId 的是哪个 Agent 调用。

    Agent 调用的结果里写着 `agentId: <id>`（「Async agent launched successfully … agentId: ade650ce790b720ea」），
    那条 tool_result 的 `tool_use_id` 就是答案。只在重启后内存里没有这张表时用（SendMessage 恢复子 agent）。
    找不到 / 读不了就 None —— 不猜。
    """
    if not path or not agent_id:
        return None
    needle = f"agentId: {agent_id}"
    found: Optional[str] = None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if needle not in line:
                    continue
                try:
                    d = _json.loads(line)
                except ValueError:
                    continue
                content = (d.get("message") or {}).get("content")
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_result":
                        continue
                    if needle in _dumps(b.get("content")) and b.get("tool_use_id"):
                        found = str(b["tool_use_id"])    # 同一个 agentId 只会被派一次；保留最后一个以防万一
    except OSError:
        return None
    return found


def note_task_started(store: "TurnStepStore", d: dict, turn_log: Optional[str],
                      lookup: Optional[Callable[[str], Optional[str]]] = None) -> Optional[str]:
    """一轮里收到 `system/task_started` 时调：记下子 agent 归哪一轮。返回值见下。

    CLI 的两种 `task_started`（2026-12-14 拿真 CLI 实测）：
      - **新派的**：`tool_use_id` ＝ 刚才那个 Agent 调用（它已经作为 spawn 记进某一轮）⇒ 记 agentId → 这个 id，返回 None；
      - **SendMessage 恢复的**：`task_id` 还是那个 agentId，`tool_use_id` 却是 **SendMessage 那次调用**，
        而它恢复后的步骤 `parent_tool_use_id` 仍是原来那个 Agent 调用 ⇒ 查回原来的 id（内存表，没有就 `lookup`
        翻会话记录）并返回它，调用方拿去把状态机里这条任务的钥匙改回原来的（App 按钥匙对角标和步骤）。
        **归属**：派它的那一轮还在内存里就仍归那一轮（步骤照旧记回去）；不在了（重启过）就归**恢复它的这一轮** ——
        补一条 spawn，它后面的步骤记到这里。原来的 id 也查不到 ⇒ 什么都不记（它的步骤就不显示，
        宁可不显示也不挂到无关的轮次上）。
    不是子 agent（后台 Bash 也发 task_started，不带 `subagent_type`）就不管。
    """
    if d.get("type") != "system" or d.get("subtype") != "task_started":
        return None
    tid = str(d.get("task_id") or "")
    tu = str(d.get("tool_use_id") or "")
    kind = str(d.get("subagent_type") or "")
    if not tid or not tu or not kind:
        return None
    if store.owner_of(short_tu(tu)):
        store.note_agent(tid, tu)
        return None
    orig = store.agent_tool_use(tid)
    if not orig and lookup is not None:
        try:
            orig = lookup(tid)
        except Exception:  # noqa: BLE001 —— 查不到就当没有
            orig = None
    if not orig or orig == tu:
        return None
    store.note_agent(tid, orig)
    sub = short_tu(orig)
    if store.owner_of(sub) is None and turn_log:
        store.spawn(turn_log, [{"sub": sub, "desc": str(d.get("description") or "")[:80],
                                "bg": bool(d.get("is_backgrounded")), "kind": kind, "par": "",
                                "n": store.last_n(turn_log)}])
    return orig


def _worker_alias(worker_type: str) -> str:
    """日志里存的是 worker 类名（`ClaudeCodeWorker`），缩写函数认的是配置名（claude / openclaw …）。"""
    m = {"ClaudeCodeWorker": "claude", "GeminiACPWorker": "gemini", "OpenClawWorker": "openclaw",
         "KiloWorker": "kilo", "DSHWorker": "dsh", "JetskiACPWorker": "jetski", "AgyACPWorker": "agy"}
    return m.get(worker_type, worker_type)


_store: Optional[TurnStepStore] = None
_store_lock = threading.Lock()


def get_store() -> TurnStepStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = TurnStepStore()
        return _store


def register_turn_steps_rpc(room) -> None:  # noqa: ANN001
    """在房间连接上注册 `cc.turn.steps`。`livekit_out._session` 每次连上调一次。

    入参 JSON `{"log": str, "since": int?}`；回包见 `TurnStepStore.page`。
    找不到 `{"ok": false, "log", "error": "not_found"}`；没给 log `error: "bad_request"`。
    预期调用方：App 的步骤详情页（`CCTurnSteps`）—— 进页面、一轮结束、点历史回复的「N 步 ›」时各调一次。
    """
    import asyncio

    async def _steps(data) -> str:  # noqa: ANN001
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:   # noqa: BLE001
            req = {}
        if not isinstance(req, dict):
            req = {}
        log_id = str(req.get("log") or "")[:64]
        if not log_id:
            return _dumps({"ok": False, "log": "", "error": "bad_request"})
        store = get_store()
        resp = store.page(log_id, req.get("since", 0))
        if resp is None and store.loader is not None:
            ok = await asyncio.get_running_loop().run_in_executor(None, store.load_from_db, log_id)
            if ok:
                resp = store.page(log_id, req.get("since", 0))
        if resp is None:
            return _dumps({"ok": False, "log": log_id, "error": "not_found"})
        log.info("cc.turn.steps: %s since=%s → %d 行 src=%s more=%s (from=%s)", log_id,
                 req.get("since", 0), len(resp["steps"]), resp["src"], resp["more"],
                 getattr(data, "caller_identity", "?"))
        return _dumps(resp)

    try:
        room.local_participant.register_rpc_method(STEPS_RPC, _steps)
        log.info("步骤详情 RPC 已注册: %s", STEPS_RPC)
    except Exception:
        log.exception("注册 RPC 失败: %s", STEPS_RPC)
