#!/usr/bin/env python3
"""jetski 的子 agent 要实时出现在 App 的 agent 列表里（2026-12-30）。

一轮里派了 9 个，全在后台跑，App 一个都没显示：放行之后这一轮就结束了，状态机把它们全标成「不明」。
这里断言 `AgentState.snapshot()` —— App 收到的就是它。会话记录全是按真实结构造的假数据。

跑法：`python3 -m pytest -q test_jetski_subagent_progress.py`
"""
import asyncio
import inspect
import json
import os
import stat
import sys
import uuid
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.core import turn_steps as TS  # noqa: E402
from closecrab.core.agent_state import AgentState  # noqa: E402
from closecrab.bot.botcore import BotCore  # noqa: E402
from closecrab.core.step_format import short_tu  # noqa: E402
from closecrab.workers import jetski_acp as J  # noqa: E402
from closecrab.workers import jetski_subagents as JS  # noqa: E402
from closecrab.workers.acp_subagent import ACPSubagentTracker, subagent_args  # noqa: E402

MAIN = str(uuid.UUID(int=1))
A, B, C, G = (str(uuid.UUID(int=i)) for i in (10, 11, 12, 13))


# ── 造记录 ─────────────────────────────────────────────────────

class Log:
    """往假的会话记录里追加行，结构照 Jetski 写的。"""

    def __init__(self, brain, conv):
        self.path = JS.transcript_path(brain, conv)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conv, self.n = conv, 0

    def raw(self, s):
        with open(self.path, "a") as f:
            f.write(s)

    def row(self, source, kind, status="DONE", **kw):
        self.raw(json.dumps({"step_index": self.n, "source": source, "type": kind, "status": status, **kw}) + "\n")
        self.n += 1

    def plan(self, text="", *calls, status="DONE"):
        tc = [{"name": n, "args": {k: json.dumps(v, ensure_ascii=False) for k, v in a.items()}} for n, a in calls]
        self.row("MODEL", "PLANNER_RESPONSE", status, content=text, **({"tool_calls": tc} if tc else {}))

    def result(self, text="ok", status="DONE"):
        self.row("MODEL", "GENERIC", status, content=f"Created At: x\nCompleted At: y\n{text}")

    def spawned(self, conv):
        self.result(f'Created the following subagent:\n{{\n  "conversationId": "{conv}",\n  "logAbsoluteUri": "x"\n}}')

    def bg_task(self, n):
        self.result(f"Tool is running as a background task with task id: {self.conv}/task-{n}\n", "RUNNING")

    def message(self, sender, text, prio="HIGH"):
        self.row("SYSTEM", "SYSTEM_MESSAGE",
                 content=f"[Message] timestamp=t sender={sender} priority=MESSAGE_PRIORITY_{prio} content={text}")


def _spawn(role, prompt):
    return "invoke_subagent", {"Role": role, "Prompt": prompt, "TypeName": "self"}


def _acp(tu, role, prompt, status="in_progress"):
    return {"sessionUpdate": "tool_call", "toolCallId": tu, "name": "invoke_subagent", "status": status,
            "rawInput": {"Role": role, "Prompt": prompt, "TypeName": "self"}}


class Rig:
    """假的主会话 ＋ 状态机：一轮里派出，这一轮结束，之后的事件按「两轮之间」喂。"""

    def __init__(self, brain):
        self.brain, self.t = brain, 1000.0
        self.main = Log(brain, MAIN)
        self.watch = JS.SubagentWatch(brain)
        self.watch.begin(MAIN)
        self.tracker = ACPSubagentTracker(background=True)
        self.st = AgentState()
        self.st.begin_turn(task="x")
        self.evs = []

    def spawn(self, *items):
        """items: (tu, role, prompt, conv)"""
        self.main.plan("派活", *[_spawn(r, p) for _, r, p, _ in items])
        for tu, role, prompt, _ in items:
            for ev in self.tracker.on_update(_acp(tu, role, prompt)):
                self.st.on_event(ev)
            self.watch.register(dict(subagent_args(_acp(tu, role, prompt)), bg=True))
        logs = []
        for _, _, prompt, conv in items:
            self.main.spawned(conv)
            log = Log(self.brain, conv)
            log.message(MAIN, prompt)
            logs.append(log)
        return logs

    def feed(self, evs):
        self.evs += evs
        for ev in evs:
            ev = dict(ev, _polled=True)
            (self.st.on_event if self.st.turn_active else self.st.on_idle_event)(ev)

    def poll(self, dt=1.0):
        self.t += dt
        for _ in range(3):                  # 主 → 子 → 孙，每读一次才知道下一层的会话 id
            self.feed(self.watch.feed(JS.read_new(self.watch.sources()), self.t))
        return self.tasks()

    def tasks(self):
        return {t["what"]: t for t in self.st.snapshot()["tasks"]}

    def subs(self):
        return self.st.snapshot()["subs"]


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def test_still_running_after_turn_ends_and_finish_one_by_one(rig):
    a, b, c = rig.spawn(("call_a", "甲", "干甲活", A), ("call_b", "乙", "干乙活", B), ("call_c", "丙", "干丙活", C))
    rig.poll()
    rig.st.end_turn()
    assert rig.subs() == {"run": 3, "done": 0} and all(t["bg"] for t in rig.tasks().values())

    b.plan("先看看", ("run_command", {"CommandLine": "ls /x", "toolSummary": "List"}))
    t = rig.poll()["乙"]
    assert t["n"] == 1 and "ls /x" in t["last"] and "ls /x" in t["act"] and t["st"] == "running"

    b.result("f1")
    b.plan("", ("send_message", {"Recipient": MAIN, "Message": "乙的结论\n细节"}))
    b.result()
    assert rig.poll(5)["乙"]["st"] == "running"         # 汇报了，但这个会话还没停
    b.plan("好了")
    rig.poll()
    t = rig.poll(JS.QUIET_S)
    assert t["乙"]["st"] == "completed" and t["乙"]["sum"] == "乙的结论"
    assert rig.subs() == {"run": 2, "done": 1}

    a.plan("甲做完了")                                   # 没有汇报就停下，也算跑完
    rig.poll()
    assert rig.poll(3)["甲"]["sum"] == "甲做完了" and rig.subs() == {"run": 1, "done": 2}

    rig.feed(rig.watch.finish("stopped"))
    assert {k: v["st"] for k, v in rig.tasks().items()} == {"甲": "completed", "乙": "completed", "丙": "stopped"}


def test_waits_for_background_task_and_reopens_when_woken(rig):
    a, = rig.spawn(("call_a", "甲", "干甲活", A))
    rig.st.end_turn()
    a.plan("", ("run_command", {"CommandLine": "sleep 60"}))
    a.bg_task(2)
    a.plan("等它跑完")
    rig.poll()
    a.message(f"{A}/task-2", "Background command is still running after 30s: sleep 60")
    a.plan("继续等")
    assert rig.poll(30)["甲"]["st"] == "running" and rig.poll(30)["甲"]["st"] == "running"
    a.message(f"{A}/task-2", 'Task id "x" finished with result: ok')
    rig.poll()
    assert rig.poll(30)["甲"]["st"] == "running"         # 被叫醒了，下一步还没写出来
    a.plan("完")
    rig.poll()
    assert rig.poll(3)["甲"]["st"] == "completed"

    a.message(MAIN, "再补一件")
    a.plan("", ("run_command", {"CommandLine": "date"}))
    t = rig.poll()["甲"]
    assert t["st"] == "running" and t["n"] == 2 and rig.subs() == {"run": 1, "done": 0}


def test_grandchild_hangs_under_its_parent(rig):
    a, b = rig.spawn(("call_a", "甲", "干甲活", A), ("call_b", "乙", "干乙活", B))
    rig.st.end_turn()
    b.plan("", ("read_file", {"Path": "/x/y.py"}), _spawn("孙", "干孙活"))
    b.result("body")
    b.spawned(G)
    g = Log(rig.brain, G)
    g.message(B, "干孙活")
    rig.poll()
    g.plan("", ("grep_search", {"Query": "foo"}))
    t = rig.poll()
    assert t["孙"]["par"] == t["乙"]["tu"] == short_tu("call_b") and t["孙"]["sub"] and t["孙"]["n"] == 1
    assert "foo" in t["孙"]["last"] and t["甲"]["n"] == 0
    b.plan("等孙助手")
    rig.poll()
    assert rig.poll(30)["乙"]["st"] == "running"         # 孙助手没跑完，父亲不算完
    g.result("hit")
    g.plan("孙做完了")
    rig.poll()
    t = rig.poll(3)
    assert t["孙"]["st"] == "completed" and t["乙"]["st"] == "running"
    b.message(G, "孙的汇报")
    b.plan("都好了")
    rig.poll()
    assert rig.poll(3)["乙"]["st"] == "completed" and rig.subs() == {"run": 1, "done": 2}


def test_stop_marks_whole_tree(rig):
    a, = rig.spawn(("call_a", "甲", "干甲活", A))
    a.plan("", _spawn("孙", "干孙活"))
    a.spawned(G)
    rig.poll()
    rig.st.end_turn()
    rig.feed(rig.watch.finish("stopped"))
    assert {t["st"] for t in rig.tasks().values()} == {"stopped"} and rig.subs()["run"] == 0
    a.plan("停之前的最后一步")
    assert rig.poll(9)["甲"]["st"] == "stopped" and rig.watch.open_count == 0


def test_killed_by_manage_subagents(rig):
    rig.spawn(("call_a", "甲", "干甲活", A), ("call_b", "乙", "干乙活", B))
    rig.st.end_turn()
    rig.poll()
    rig.main.plan("", ("manage_subagents", {"Action": "kill", "ConversationIds": [A]}))
    rig.main.result()
    t = rig.poll()
    assert t["甲"]["st"] == "stopped" and t["乙"]["st"] == "running"


def test_failed_grandchild_and_error_stop(rig):
    a, = rig.spawn(("call_a", "甲", "干甲活", A))
    rig.st.end_turn()
    a.plan("", _spawn("孙", "干孙活"))
    a.result("no quota", "ERROR")
    assert rig.poll()["孙"]["st"] == "failed"
    a.row("SYSTEM", "ERROR_MESSAGE", content="boom")
    assert rig.poll(60)["甲"]["st"] == "running"         # 多半会重试
    rig.feed(rig.watch.finish("completed"))
    assert rig.tasks()["甲"]["st"] == "failed"


def test_same_role_matched_by_prompt_and_truncated_prompt(rig):
    long = "第一行\n" + "很长的任务说明" * 40
    rig.main.plan("", _spawn("同名", "另一个任务"), _spawn("同名", long))
    path = rig.main.path
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    raw = json.dumps(long, ensure_ascii=False)
    rows[0]["tool_calls"][1]["args"]["Prompt"] = raw[:100] + "\n<truncated 200 bytes>"
    path.write_text("".join(json.dumps(x) + "\n" for x in rows))
    # ACP 上的先后故意跟记录里相反
    for tu, p in (("call_long", long), ("call_other", "另一个任务")):
        rig.watch.register(dict(subagent_args(_acp(tu, "同名", p)), bg=True))
    for conv, p in ((A, "另一个任务"), (B, long)):
        rig.main.spawned(conv)
        Log(rig.brain, conv).message(MAIN, p)
    rig.poll()
    assert {n.tu: n.conv for n in rig.watch._nodes.values()} == {"call_long": B, "call_other": A}


def test_unmatched_or_broken_records_stay_running(rig):
    a, b = rig.spawn(("call_a", "甲", "干甲活", A), ("call_b", "乙", "干乙活", B))
    rig.st.end_turn()
    a.path.unlink()                                     # 文件没有
    b.path.write_text("")
    b.n = 0
    b.message(MAIN, "完全不相干的任务")                    # 第一条对不上派活的 Prompt
    b.plan("别人的步骤", ("run_command", {"CommandLine": "ls"}))
    rig.poll()
    t = rig.poll(60)
    assert all(x["st"] == "running" and x["n"] == 0 and not x["last"] for x in t.values())
    rig.feed(rig.watch.finish("completed"))
    assert rig.subs() == {"run": 0, "done": 2}


def test_half_line_garbage_and_rewritten_file(rig):
    a, = rig.spawn(("call_a", "甲", "干甲活", A))
    rig.st.end_turn()
    a.raw('not json\n[1]\n{"no": "step"}\n')
    row = json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                      "content": "说话", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"ls"'}}]})
    a.raw(row[:40])
    assert rig.poll()["甲"]["n"] == 0
    a.raw(row[40:] + "\n")
    assert rig.poll()["甲"]["n"] == 1
    a.path.write_text(row + "\n")                       # 变短了：不重放
    assert rig.poll()["甲"]["n"] == 1
    # 字段类型全乱
    a.raw(json.dumps({"step_index": 9, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": {"x": 1},
                      "tool_calls": ["x", {"name": None, "args": [1]}]}) + "\n")
    rig.poll()


# ── 整条链路：假 ACP server ＋ 真 worker ＋ BotCore 的两轮之间那条路 ─────────────

SERVER = r'''
import json, os, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
JS = SimpleNamespace(transcript_path=lambda b, c: b / c / ".system_generated/logs/transcript.jsonl")
brain = Path(os.environ["HOME"]) / ".gemini/jetski/brain"
if os.environ.get("NO_LOG"): brain = Path(os.environ["HOME"]) / "elsewhere"
main = Log(brain, MAIN); state = {"open": None, "gen": 0}
def out(o): sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def upd(**u): out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": MAIN, "update": u}})
def end(reason="end_turn"):
    i, state["open"] = state["open"], None
    if i is not None: out({"jsonrpc": "2.0", "id": i, "result": {"stopReason": reason}})
def work(gen):
    logs = {}
    for c, p in ((A, "p1"), (B, "p2")):
        logs[c] = Log(brain, c); logs[c].message(MAIN, p)
        logs[c].plan("", ("run_command", {"CommandLine": "echo " + p}))
    for c, dt in ((A, 4), (B, 2.5)):
        time.sleep(dt)
        if gen != state["gen"]: return
        logs[c].result(); logs[c].plan("done " + c[-2:])
    time.sleep(1); end()
for line in sys.stdin:
    m = json.loads(line); k = m.get("method"); i = m.get("id")
    if k == "session/prompt":
        end(); state["open"] = i
        main.plan("", _spawn("r1", "p1"), _spawn("r2", "p2"))
        for tu, r, p in (("t1", "r1", "p1"), ("t2", "r2", "p2")):
            for st, kind in (("in_progress", "tool_call"), ("completed", "tool_call_update")):
                upd(sessionUpdate=kind, status=st, toolCallId=tu, name="invoke_subagent",
                    title="Run invoke_subagent", kind="other", rawInput={"Prompt": p, "Role": r})
        main.spawned(A); main.spawned(B); state["gen"] += 1
        threading.Thread(target=work, args=(state["gen"],), daemon=True).start()
        upd(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "已派出"})
        upd(sessionUpdate="usage_update", used=1, size=10)
    elif k == "session/cancel":
        state["gen"] += 1; end("cancelled")
    elif i is not None and k:
        out({"jsonrpc": "2.0", "id": i, "result": {"sessionId": MAIN} if k == "session/new" else {}})
'''


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(J, "_WATCH_S", 0.1)
    monkeypatch.setattr(JS, "QUIET_S", 0.3)
    monkeypatch.setattr(TS, "_store", TS.TurnStepStore())
    from closecrab.bot import voice_client as bot_voice_client
    monkeypatch.setattr(bot_voice_client, "get_client", lambda: MagicMock())
    exe = tmp_path / "fake"
    head = f"MAIN, A, B = {MAIN!r}, {A!r}, {B!r}\n" + inspect.getsource(Log) + inspect.getsource(_spawn)
    exe.write_text(f"#!{sys.executable}\nimport json\n{head}\n{SERVER}")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)

    core = BotCore.__new__(BotCore)
    core._user_task_locks = {}

    def make(name="hulk"):
        w = J.JetskiACPWorker(jetski_bin=str(exe), work_dir=str(tmp_path), bot_name=name)
        w.set_bg_step_callback(core._on_idle_sub_event)
        return w

    async def turn(w, text="派"):
        st = AgentState()
        st.begin_turn(task=text)
        st.log = uuid.uuid4().hex
        TS.get_store().begin(st.log)
        st.adopt_background(getattr(core, "_last_agent_state", None))
        core._last_agent_state = st

        async def on_step(d):
            from closecrab.core.step_format import format_step
            st.on_event(d)
            core._record_sub_step(d, format_step(d), st.log)
        reply = await w.send(text, on_step=on_step)
        st.end_turn()
        return reply
    core.make, core.turn = make, turn
    core.view = lambda: {t["what"]: t["st"] for t in core._last_agent_state.snapshot()["tasks"]}
    return core


async def _until(cond, s=10.0):
    for _ in range(int(s / 0.05)):
        if cond():
            return True
        await asyncio.sleep(0.05)
    return False


def test_worker_reports_each_one(bot):
    async def go():
        w = bot.make()
        assert await bot.turn(w) == "已派出"
        assert bot.view() == {"r1": "running", "r2": "running"}
        assert await _until(lambda: bot.view() == {"r1": "completed", "r2": "running"})
        assert w._held_id is not None
        assert await _until(lambda: bot.view() == {"r1": "completed", "r2": "completed"})
        page = TS.get_store().page(bot._last_agent_state.log)
        assert any("echo p2" in s and sub == short_tu("t2") for s, sub in zip(page["steps"], page["subs"]))
        await _until(lambda: w._watch_task.done())
        assert w._watch_task.done()                     # 没有在跑的就不再读
        await w.stop()
    asyncio.run(go())


def test_worker_stop_and_shutdown(bot):
    async def go():
        w = bot.make()
        await bot.turn(w)
        await w.interrupt()
        assert bot.view() == {"r1": "stopped", "r2": "stopped"}
        await _until(lambda: w._held_id is None)
        await bot.turn(w)
        await w.stop()
        assert bot.view() == {"r1": "stopped", "r2": "stopped"}
    asyncio.run(go())


def test_worker_stop_in_the_middle_of_a_turn(bot, monkeypatch):
    monkeypatch.setattr(J.JetskiACPWorker, "_release_early", lambda self: False)

    async def go():
        w = bot.make()
        t = asyncio.create_task(bot.turn(w))
        assert await _until(lambda: getattr(bot, "_last_agent_state", None) and len(bot.view()) == 2)
        await w.interrupt()
        await t
        assert bot.view() == {"r1": "stopped", "r2": "stopped"}
        await w.stop()
    asyncio.run(go())


def test_worker_without_records_falls_back(bot, monkeypatch):
    monkeypatch.setenv("NO_LOG", "1")

    async def go():
        w = bot.make()
        assert await bot.turn(w) == "已派出"
        await asyncio.sleep(2.5)
        assert bot.view() == {"r1": "running", "r2": "running"}
        assert await _until(lambda: bot.view() == {"r1": "completed", "r2": "completed"})
        await w.stop()
    asyncio.run(go())


def test_other_bots_do_not_read_records(bot):
    async def go():
        w = bot.make("tommy")
        await bot.turn(w)                               # 照旧等全部跑完才返回，前台、一起收尾
        snap = bot._last_agent_state.snapshot()
        assert w._watch is None and w._watch_task is None
        assert snap["subs"] == {"run": 0, "done": 2}
        assert all(not t["bg"] and t["st"] == "completed" and t["n"] == 0 for t in snap["tasks"])
        await w.stop()
    asyncio.run(go())


def test_event_between_send_return_and_turn_end_is_kept():
    core = BotCore.__new__(BotCore)
    core._user_task_locks = {}
    st = core._last_agent_state = AgentState()
    st.begin_turn(task="x")
    for ev in ACPSubagentTracker(background=True).on_update(_acp("call_a", "甲", "p")):
        st.on_event(ev)
    done = {"type": "system", "subtype": "task_notification", "task_id": "call_a", "status": "completed"}
    core._feed_idle_state(done)                         # Claude worker 的行为不变
    assert st.snapshot()["subs"]["run"] == 1
    core._feed_idle_state(dict(done, _polled=True))
    assert st.snapshot()["subs"] == {"run": 0, "done": 1}


def test_spawned_between_turns_joins_the_last_turn(monkeypatch):
    monkeypatch.setattr(TS, "_store", TS.TurnStepStore())
    core = BotCore.__new__(BotCore)
    core._user_task_locks = {}
    st = core._last_agent_state = AgentState()
    st.begin_turn(task="x")
    st.log = "log1"
    TS.get_store().begin("log1")
    st.end_turn()
    for ev in ACPSubagentTracker(background=True).on_update(_acp("call_a", "甲", "p")):
        core._on_idle_sub_event(dict(ev, _polled=True))
    snap = st.snapshot()
    assert snap["subs"] == {"run": 1, "done": 0} and snap["act"] == "" and not snap["on"]
    assert TS.get_store().owner_of(short_tu("call_a")) == "log1"


# ── swarm 成员 ───────────────────────────────────────────────────

def _roster(rig, **members):
    """members: 名字=会话 id，或 (会话 id, 其余字段)"""
    d = {"coordinator": {"conversation_id": MAIN, "role": "coordinator"}}
    for name, m in members.items():
        conv, kw = m if isinstance(m, tuple) else (m, {})
        # wake_mode / phase 故意给「在干活」：状态不许从这里抄
        d[name] = {"conversation_id": conv, "role": "worker", "phase": "RUNNING", "wake_mode": "working", **kw}
    p = JS.transcript_path(rig.brain, MAIN).parents[1] / "swarm" / "members.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"title": "t", "members": d}))


def _poll_swarm(rig, dt=1.0):
    rig.t += dt
    for _ in range(2):
        rig.feed(rig.watch.feed(JS.read_new(rig.watch.sources()), rig.t, JS.read_roster(*rig.watch.roster())))
    return rig.tasks()


@pytest.fixture
def swarm(rig):
    rig.main.plan("", ("swarm", {"action": "add", "name": "red", "brief": "干红活"}),
                  ("swarm", {"action": "add", "name": "blue", "brief": "干蓝活"}))
    rig.main.result()
    rig.main.result()
    _roster(rig, red=A, blue=B)
    logs = Log(rig.brain, A), Log(rig.brain, B)
    for x in logs:
        x.message(MAIN, "你是 swarm 的成员")
    _poll_swarm(rig)
    rig.st.end_turn()
    return rig, *logs


def test_swarm_member_waiting_is_neither_running_nor_done(swarm):
    rig, red, blue = swarm
    assert rig.subs() == {"run": 2, "done": 0} and rig.tasks()["red"]["kind"] == "swarm"
    assert any("干红活" in str(e) for e in rig.evs)
    red.plan("", ("post_message", {"text": "@blue 做好了"}), ("swarm_wait", {"since": 3}))
    red.result('{"status":"posted"}')
    red.result("Waiting for a message that calls on you by name posted after #3.")
    blue.plan("我停一下")                                # 没调 swarm_wait 就停下，也是在等
    _poll_swarm(rig)
    t = _poll_swarm(rig, 3)
    assert t["red"]["st"] == t["blue"]["st"] == "waiting" and t["red"]["sum"] == "在等人点名"
    assert "@blue 做好了" in t["red"]["last"]
    assert rig.subs() == {"run": 0, "done": 0, "wait": 2} and rig.watch.open_count == 0

    st = AgentState()                                   # 新的一轮：在等的照样接过来
    st.begin_turn(task="y")
    st.adopt_background(rig.st)
    rig.st = st
    assert rig.subs()["wait"] == 2
    rig.watch.begin(MAIN)
    blue.message("system", "[swarm] new board message #4")
    t = _poll_swarm(rig)
    assert t["blue"]["st"] == "running" and rig.subs() == {"run": 1, "done": 0, "wait": 1}
    rig.feed(rig.watch.finish("completed"))             # server 说全空闲了 ⇒ 在等，不是完成
    assert rig.subs() == {"run": 0, "done": 0, "wait": 2}


def test_swarm_member_with_background_task_is_running(swarm):
    rig, red, _ = swarm
    red.plan("", ("run_command", {"CommandLine": "sleep 60"}), ("swarm_wait", {}))
    red.bg_task(1)
    red.result("Waiting for a message posted after #3.")
    _poll_swarm(rig)
    assert _poll_swarm(rig, 9)["red"]["st"] == "running"


def test_swarm_kill_stop_and_wake_again(swarm):
    rig, red, blue = swarm
    _roster(rig, red=(A, {"killed": True, "phase": "KILLED"}), blue=B)
    t = _poll_swarm(rig)
    assert t["red"]["st"] == "stopped" and t["blue"]["st"] == "running"
    rig.feed(rig.watch.finish("stopped"))
    blue.plan("停下那一刻的半截", ("run_command", {"CommandLine": "ls"}))
    red.plan("同上")
    t = _poll_swarm(rig)
    assert t["blue"]["st"] == t["red"]["st"] == "stopped" and t["blue"]["n"] == 0
    blue.message(MAIN, "@blue 接着干")
    assert _poll_swarm(rig)["blue"]["st"] == "running" and rig.subs() == {"run": 1, "done": 1}


def test_swarm_left_over_from_last_process_shows_only_when_woken(rig):
    _roster(rig, red=A, blue=B)
    red = Log(rig.brain, A)
    red.plan("以前的步骤", ("run_command", {"CommandLine": "ls"}))
    rig.watch = JS.SubagentWatch(rig.brain)
    rig.watch.begin(MAIN)
    assert _poll_swarm(rig) == {} and rig.watch.alive_count == 0
    red.message(MAIN, "@red 醒醒")
    red.plan("", ("run_command", {"CommandLine": "pwd"}))
    t = _poll_swarm(rig)
    assert list(t) == ["red"] and t["red"]["st"] == "running" and t["red"]["n"] == 1


def test_broken_roster_is_ignored(rig):
    p = JS.transcript_path(rig.brain, MAIN).parents[1] / "swarm" / "members.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    for bad in ('{"members": [1]}', "[]", '{"members": {"x": 1, "y": {"conversation_id": "../../etc"}}}', '{"mem'):
        p.write_text(bad)
        assert _poll_swarm(rig) == {}


# ── 重启前建的 swarm 成员，重启后被点名：挂到点名它的那一轮（2026-12-30）──────────
#
# hulk 17:27 重启前建了 gpu / infer / train / checker。17:33 被点名，派活那一行记在 17:32 那一轮
# （Firestore logs/c9jY2zFAMiCyxT3anMMw 的 steps 里有「🤖 Agent: checker / gpu / infer / train」），
# 之后每次再被点名步骤都记回那一轮。App 17:54 重装后本机没有那一轮，四个箭头全灰
# （「这一轮的步骤不在本机」）；17:56 新加的 reader 派在 17:55 那一轮，App 见过，正常。

def _swarm_events(rig):
    """读一次记录和名单，返回这次冒出来的事件（不喂状态机，交给 BotCore）。"""
    rig.t += 1.0
    out = []
    for _ in range(2):
        out += rig.watch.feed(JS.read_new(rig.watch.sources()), rig.t, JS.read_roster(*rig.watch.roster()))
    return [dict(e, _polled=True) for e in out]


@pytest.fixture
def restarted(rig, monkeypatch):
    """重启前建的成员 red：上个进程留下的步骤，新进程起来时只登记、不显示。"""
    monkeypatch.setattr(TS, "_store", TS.TurnStepStore())
    _roster(rig, red=A)
    red = Log(rig.brain, A)
    red.message(MAIN, "你是 swarm 的成员")
    red.plan("上个进程里的活", ("run_command", {"CommandLine": "ls /old"}))
    rig.watch = JS.SubagentWatch(rig.brain)
    rig.watch.begin(MAIN)
    assert _swarm_events(rig) == []
    return rig, red


def _park(rig, red):
    """red 调 swarm_wait 停下，安静够久 ⇒ 在等。返回这期间冒出来的事件。"""
    red.plan("", ("swarm_wait", {"since": 3}))
    red.result("Waiting for a message that calls on you by name posted after #3.")
    out = _swarm_events(rig)
    rig.t += JS.QUIET_S + 1
    return out + _swarm_events(rig)


def test_left_over_member_resumed_in_a_later_turn_moves_to_that_turn(restarted):
    from test_turn_steps import _turn
    rig, red = restarted
    sub = short_tu(JS._hash(A))

    # 第 1 次点名（17:33）：上个进程留下的，当新成员立卡片，挂在这一轮
    red.message(MAIN, "@red 写样章")
    red.plan("", ("run_command", {"CommandLine": "pwd"}))
    ev1 = _swarm_events(rig)
    ev1 += _park(rig, red)
    assert any(e.get("subtype") == "task_notification" and e.get("status") == "waiting" for e in ev1)
    vc1, _, _ = _turn(ev1)
    log1 = vc1.steps[0]["log"]
    assert TS.get_store().owner_of(sub) == log1

    # 第 2 次点名（17:56，另一轮）：走 `_reopen` 的 `_resumed`，要改挂到这一轮
    rig.watch.begin(MAIN)
    red.message(MAIN, "@red 写整本")
    red.plan("", ("run_command", {"CommandLine": "make book"}))
    ev2 = _swarm_events(rig)
    assert any(e.get("_resumed") for e in ev2)
    # 同一轮里停下又被叫醒：不再立第二张卡片
    ev2 += _park(rig, red)
    red.message(MAIN, "@red 再改一处")
    red.plan("", ("run_command", {"CommandLine": "make fix"}))
    ev2 += _swarm_events(rig)
    assert sum(bool(e.get("_resumed")) for e in ev2) == 2
    main = {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "m1", "name": "swarm", "input": {"action": "post"}}]}}
    vc2, _, _ = _turn([main] + ev2)
    log2 = vc2.steps[0]["log"]
    assert log2 != log1

    store = TS.get_store()
    assert store.owner_of(sub) == log2
    p2 = store.page(log2)
    assert [s["sub"] for s in p2["spawns"]] == [sub] and p2["spawns"][0]["desc"] == "red"
    assert p2["steps"].count("🤖 Agent: red") == 1
    rows2 = [ln for ln, s in zip(p2["steps"], p2["subs"]) if s == sub]
    assert any("make book" in x for x in rows2) and any("make fix" in x for x in rows2)
    # 第 1 次点名那一轮只留第 1 次的活
    p1 = store.page(log1)
    rows1 = [ln for ln, s in zip(p1["steps"], p1["subs"]) if s == sub]
    assert any("pwd" in x for x in rows1) and not any("make" in x for x in rows1)
    # App 实时收到这一轮的派活包，本机就有这一轮可点
    assert [sp["sub"] for p in vc2.steps if p["log"] == log2 for sp in p.get("spawn", [])] == [sub]
    # 快照里每个子 agent 带它的步骤记在哪一轮
    last = [s for s in vc2.states if s.get("tasks")][-1]
    (t,) = [t for t in last["tasks"] if t["tu"] == sub]
    assert t["log"] == log2


def test_left_over_member_resumed_between_turns_joins_the_last_turn(restarted):
    """两轮之间被点名（主 agent 收工后在公告板上点名）：挂到上一轮。"""
    rig, red = restarted
    sub = short_tu(JS._hash(A))
    store = TS.get_store()
    core = BotCore.__new__(BotCore)
    core._user_task_locks = {}

    def turn(log_id):
        st = core._last_agent_state = AgentState()
        st.begin_turn(task="x")
        st.log = log_id
        store.begin(log_id)
        st.end_turn()
        return st

    turn("log1")
    red.message(MAIN, "@red 醒醒")                     # 第 1 次点名：当新成员立卡片
    red.plan("", ("run_command", {"CommandLine": "pwd"}))
    for ev in _swarm_events(rig) + _park(rig, red):
        core._on_idle_sub_event(ev)
    assert store.owner_of(sub) == "log1" and rig.watch._nodes[JS._hash(A)].waiting

    st = turn("log2")
    red.message(MAIN, "@red 再来")                     # 第 2 次点名：`_resumed`
    red.plan("", ("run_command", {"CommandLine": "make again"}))
    evs = _swarm_events(rig)
    assert any(e.get("_resumed") for e in evs)
    for ev in evs:
        core._on_idle_sub_event(ev)
    assert store.owner_of(sub) == "log2"
    p2 = store.page("log2")
    assert [s["sub"] for s in p2["spawns"]] == [sub]
    rows = [ln for ln, s in zip(p2["steps"], p2["subs"]) if s == sub]
    assert any("make again" in x for x in rows)
    assert not any("make again" in x for x in store.page("log1")["steps"])
    assert st.snapshot(owner_of=store.owner_of)["tasks"][0]["log"] == "log2"
    assert st.snapshot()["tasks"][0]["log"] == ""       # 不传查法就是不知道
