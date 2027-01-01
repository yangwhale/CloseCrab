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

from .step_format import clip_line, is_tool_line, omit_marker, pure_user_text, short_tu
from .step_detail import detail_bytes, redact

log = logging.getLogger("closecrab.core.turn_steps")

__all__ = ["TurnStepStore", "get_store", "STEPS_RPC", "STEPS_BYTES_BUDGET",
           "register_turn_steps_rpc", "DETAIL_RPC", "TURN_DETAIL_BYTES", "STORE_DETAIL_BYTES"]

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

# ── 一行的完整版（`cc.turn.step.detail`，2026-12-15）──────────────────────
#
# 每行步骤（`format_step` 那一行摘要）旁边，内存里另存一份**详情**（`step_detail.step_details`）：
# 工具调用的完整参数、工具结果的头 40 ＋ 尾 20 行（≤ 8 KB）。**只在内存，Firestore 不变。**
#
# 上限和淘汰（防内存无界；正常一轮几十到几百 KB，碰不到）：
#   - **单轮 2 MiB**（`TURN_DETAIL_BYTES`）：超了按记下的先后丢**最早**的详情，那几行退回只剩摘要；
#   - **全进程 16 MiB**（`STORE_DETAIL_BYTES`）：超了从**最旧的一轮**起整轮丢详情（正在记的这一轮不动，
#     它自己有单轮上限）；
#   - 跟着行一起走：轮次被挤出内存（`MAX_TURNS`）、行落进中间省略段（`MEM_HEAD`/`MEM_TAIL`）时详情一起丢；
#   - Firestore 读回来的轮次（重启后）本来就没有详情 ⇒ 回包标 `full: false`、给截断版。
# 计量只数正文字节（`detail_bytes`），Python 对象头另算，所以实际占用比这个数大一些（同量级）。
DETAIL_RPC = "cc.turn.step.detail"
TURN_DETAIL_BYTES = 2 * 1024 * 1024
STORE_DETAIL_BYTES = 16 * 1024 * 1024
#: 详情拿不到时回包里的那句话（App 照抄显示）。
DETAIL_GONE = "完整内容已不可用（bot 重启过或已被淘汰），下面是截断版"


def _dumps(o) -> str:  # noqa: ANN001
    return _json.dumps(o, ensure_ascii=False, separators=(",", ":"))


class _Turn:
    """一轮。只在 `TurnStepStore` 的锁里改。"""

    __slots__ = ("log", "status", "started", "duration", "ctx_pct", "turn_no", "worker",
                 "model", "task", "title", "head", "tail", "total", "spawns", "src",
                 "details", "ids", "dbytes", "dropped")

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
        self.details: "OrderedDict[int, dict]" = OrderedDict()  # 序号 n → 详情（按记下的先后，淘汰从头丢）
        self.ids: dict[str, int] = {}                           # tool_use id → 调用那一行的序号
        self.dbytes = 0                                         # details 的正文字节数
        self.dropped = 0                                        # 因为上限丢掉过几条详情

    # 实时行的序号（`cc.bot.step.n`）是「这一轮第几行」，从 0 起、含被省掉的。
    def append(self, lines: list[str], sub: str, details: Optional[list] = None) -> int:
        n0 = self.total
        for i, line in enumerate(lines):
            if len(self.head) < MEM_HEAD:
                self.head.append((line, sub))
            else:
                if len(self.tail) == self.tail.maxlen:
                    # 最早那条尾行要被挤进省略段了：它的详情也不留
                    self._drop_detail(self.total - len(self.tail))
                self.tail.append((line, sub))
            n = self.total
            self.total += 1
            det = details[i] if details and i < len(details) else None
            if det:
                self._add_detail(n, det)
        return n0

    def _add_detail(self, n: int, det: dict) -> None:
        det = dict(det)
        tid = str(det.get("id") or "")
        if det.get("k") == "call" and tid:
            self.ids[tid] = n
        elif det.get("k") == "res" and tid and tid in self.ids:
            call_n = self.ids[tid]
            det["call"] = call_n
            call = self.details.get(call_n)
            if call is not None:
                call["res"] = n
        det["_b"] = detail_bytes(det)
        self.details[n] = det
        self.dbytes += det["_b"]
        while self.dbytes > TURN_DETAIL_BYTES and self.details:
            old_n, old = self.details.popitem(last=False)
            self.dbytes -= old.get("_b", 0)
            self.dropped += 1

    def _drop_detail(self, n: int) -> None:
        old = self.details.pop(n, None)
        if old is not None:
            self.dbytes -= old.get("_b", 0)

    def drop_all_details(self) -> None:
        self.dropped += len(self.details)
        self.details.clear()
        self.ids.clear()
        self.dbytes = 0

    def seq_of(self, idx: int) -> Optional[int]:
        """`display()` 里的下标 → 实时序号；是省略行就 None（`display_index` 的反过来）。"""
        omitted = self.total - len(self.head) - len(self.tail)
        if idx < 0:
            return None
        if idx < len(self.head) or omitted <= 0:
            return idx if idx < self.total else None
        if idx == len(self.head):
            return None
        n = self.total - len(self.tail) + (idx - len(self.head) - 1)
        return n if n < self.total else None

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

    def append(self, log_id: str, lines: list[str], sub: str = "",
               details: Optional[list] = None) -> int:
        """记几行，返回第一行的序号（`cc.bot.step.n`）。这一轮不在内存里就返回 -1。

        `details`：跟 `lines` 逐条对应的详情（`step_detail.step_details`，说的话那几行是 None）；
        条数对不上就整包不记详情（宁可看不到完整版，也不挂错行）。
        """
        with self._lock:
            t = self._turns.get(log_id)
            if t is None:
                return -1
            if details is not None and len(details) != len(lines):
                details = None
            n0 = t.append([clip_line(x) for x in lines], sub or "", details)
            if details:
                self._enforce_store_cap(keep=t)
            return n0

    def _enforce_store_cap(self, keep: "_Turn") -> None:
        """全进程详情超过 `STORE_DETAIL_BYTES`：从最旧的一轮起整轮丢详情（`keep` 那一轮不动）。锁里调。"""
        total = sum(x.dbytes for x in self._turns.values())
        if total <= STORE_DETAIL_BYTES:
            return
        for t in self._turns.values():
            if t is keep or not t.details:
                continue
            total -= t.dbytes
            t.drop_all_details()
            log.info("步骤详情超过全进程上限，丢掉 %s 那一轮的详情", t.log)
            if total <= STORE_DETAIL_BYTES:
                break

    def detail_bytes_total(self) -> int:
        with self._lock:
            return sum(x.dbytes for x in self._turns.values())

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
                log.debug("换算 worker 显示名失败，留空", exc_info=True)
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

    # ── 一行的完整版（`cc.turn.step.detail`）────────────────────────────

    def detail(self, log_id: str, idx: int, r: Optional[int] = None) -> Optional[dict]:
        """某一行的完整版（不分页）；这一轮内存和缓存里都没有就 None（调用方再去读库）。

        - `idx`：`cc.turn.steps` 回包 `steps[]` 的下标（App 的 `Row.idx`）。可以是工具调用那一行，
          也可以是一行结果（配不上工具的那种）。
        - `r`：App 自己配到这个工具底下的那行结果的下标（可缺）。服务端按 tool_use id 配上的优先，
          配不上（老事件没有 id / 详情被淘汰）才用它。
        - 回包：`{ok, log, n, line, tool, cmd, out, has_out, pending?, lines?, omitted?, err?, full, note?, src}`。
          `full: false` ＝ 至少一半只剩截断版（重启后从 Firestore 读的 / 被淘汰了），`note` 是给人看的那句话。
        """
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            return {"ok": False, "log": log_id, "error": "bad_request"}
        with self._lock:
            t = self._turns.get(log_id) or self._db.get(log_id)
            if t is None:
                return None
            steps, _subs, _ = t.display()
            if not 0 <= idx < len(steps):
                return {"ok": False, "log": log_id, "n": idx, "error": "bad_index"}
            line = steps[idx]
            is_res = line.startswith("   ↳")
            if not is_res and not is_tool_line(line):
                return {"ok": False, "log": log_id, "n": idx, "error": "not_tool"}
            n = t.seq_of(idx)
            det = t.details.get(n) if n is not None else None

            def _line_at(seq: Optional[int]) -> str:
                if seq is None:
                    return ""
                di = t.display_index(seq)
                return steps[di] if di is not None and 0 <= di < len(steps) else ""

            r_line, r_det = "", None
            if r is not None:
                try:
                    ri = int(r)
                except (TypeError, ValueError):
                    ri = -1
                if 0 <= ri < len(steps) and steps[ri].startswith("   ↳"):
                    r_line = steps[ri]
                    rn = t.seq_of(ri)
                    cand = t.details.get(rn) if rn is not None else None
                    # App 配的那行结果：服务端知道它其实是别的调用的结果，就不认
                    if cand is not None and cand.get("call") in (None, n):
                        r_det = cand

            if is_res:
                res, res_line = (det if det and det.get("k") == "res" else None), line
                call_n = res.get("call") if res else None
                call = t.details.get(call_n) if call_n is not None else None
                call_line = _line_at(call_n) if call_n is not None else ""
            else:
                call = det if det and det.get("k") == "call" else None
                call_line = line
                res_n = call.get("res") if call else None
                res = t.details.get(res_n) if res_n is not None else None
                res_line = _line_at(res_n) if res_n is not None else ""
                if res is None and r_det is not None:
                    res = r_det
                if not res_line:
                    res_line = r_line
            src = t.src

        out: dict = {"ok": True, "log": log_id, "n": idx, "line": line, "src": src}
        tool = (call or {}).get("tool") or _tool_name(call_line)
        if tool:
            out["tool"] = tool
        out["cmd"] = call["cmd"] if call else redact(_strip_line(call_line))
        if res is not None:
            out["out"] = res.get("out", "")
            out["lines"] = int(res.get("lines") or 0)
            if res.get("omitted"):
                out["omitted"] = int(res["omitted"])
            out["err"] = bool(res.get("err"))
        elif res_line:
            out["out"] = redact(res_line[len("   ↳"):].strip())
        else:
            out["out"] = ""
        out["has_out"] = res is not None or bool(res_line)
        full = (call is not None or (is_res and not call_line)) and (res is not None or not res_line)
        if not is_res and call is not None and res is None and not res_line:
            out["pending"] = True        # 工具还没回结果
        out["full"] = bool(full)
        if not full:
            out["note"] = DETAIL_GONE
        return out

    def detail_page(self, log_id: str, idx: int, r: Optional[int] = None, off: int = 0,
                    budget: int = STEPS_BYTES_BUDGET) -> Optional[dict]:
        """`detail` 的分页版（RPC 回包）。`cmd` ＋ `out` 当成一串，按字符（Unicode 码点）从 `off` 起切，
        每页 JSON ≤ `budget` 字节：回 `cmd_part` / `out_part`（这一页落在哪一截就给哪一截），
        `cmd_len` / `out_len`（两截总长）、`off`、`next`、`more`。App 把各页的两截分别接起来；
        中途两截总长变了（结果刚到 / 被淘汰）就从 0 重拉。"""
        d = self.detail(log_id, idx, r)
        if d is None or not d.get("ok"):
            return d
        cmd, outp = d.pop("cmd", ""), d.pop("out", "")
        whole = cmd + outp
        try:
            off = max(0, min(int(off or 0), len(whole)))
        except (TypeError, ValueError):
            off = 0
        head = dict(d, cmd_len=len(cmd), out_len=len(outp), off=off)
        skeleton = dict(head, cmd_part="", out_part="", next=len(whole), more=True)
        size = len(_dumps(skeleton).encode("utf-8"))
        i = off
        while i < len(whole):
            cost = len(_dumps(whole[i]).encode("utf-8")) - 2
            if size + cost > budget and i > off:
                break
            size += cost
            i += 1
        cut = len(cmd)
        cmd_part = whole[off:min(i, cut)] if off < cut else ""
        out_part = whole[max(off, cut):i] if i > cut else ""
        return dict(head, cmd_part=cmd_part, out_part=out_part, next=i, more=i < len(whole))


def _strip_line(line: str) -> str:
    r"""一行摘要去掉前面的图标和工具名：`⚡ Bash: \`ls\`` → `ls`（截断版兜底时给 App 当命令显示）。"""
    s = line or ""
    if s.startswith("   ↳"):
        return s[len("   ↳"):].strip()
    sp = s.find(" ")
    rest = s[sp + 1:] if sp >= 0 else s
    c = rest.find(": ")
    if c > 0 and " " not in rest[:c]:
        rest = rest[c + 2:]
    if len(rest) >= 2 and rest.startswith("`") and rest.endswith("`"):
        rest = rest[1:-1]
    return rest


def _tool_name(line: str) -> str:
    s = line or ""
    sp = s.find(" ")
    if sp < 0:
        return ""
    rest = s[sp + 1:]
    c = rest.find(":")
    name = rest[:c] if c > 0 else rest
    return name if name and " " not in name else ""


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
            log.debug("cc.turn.steps 入参不是合法 JSON，按空请求处理", exc_info=True)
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

    async def _detail(data) -> str:  # noqa: ANN001
        """`cc.turn.step.detail {log, n, r?, off?}` —— 一行的完整命令和结果（`TurnStepStore.detail_page`）。"""
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:   # noqa: BLE001
            log.debug("cc.turn.step.detail 入参不是合法 JSON，按空请求处理", exc_info=True)
            req = {}
        if not isinstance(req, dict):
            req = {}
        log_id = str(req.get("log") or "")[:64]
        if not log_id or "n" not in req:
            return _dumps({"ok": False, "log": log_id, "error": "bad_request"})
        store = get_store()
        args = (log_id, req.get("n"), req.get("r"), req.get("off", 0))
        resp = store.detail_page(*args)
        if resp is None and store.loader is not None:
            ok = await asyncio.get_running_loop().run_in_executor(None, store.load_from_db, log_id)
            if ok:
                resp = store.detail_page(*args)
        if resp is None:
            return _dumps({"ok": False, "log": log_id, "error": "not_found"})
        log.info("cc.turn.step.detail: %s n=%s off=%s → full=%s more=%s (from=%s)", log_id, req.get("n"),
                 req.get("off", 0), resp.get("full"), resp.get("more"), getattr(data, "caller_identity", "?"))
        return _dumps(resp)

    for name, fn in ((STEPS_RPC, _steps), (DETAIL_RPC, _detail)):
        try:
            room.local_participant.register_rpc_method(name, fn)
            log.info("步骤详情 RPC 已注册: %s", name)
        except Exception:
            log.exception("注册 RPC 失败: %s", name)
