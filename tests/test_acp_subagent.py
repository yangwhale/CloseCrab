#!/usr/bin/env python3
"""jetski / agy 派子 agent 时，步骤页要能看到子助手（2026-12-15）。

Chris 07:22：「为啥 hulk 的这个 worker 在跑 sub agent 的时候，在我们的监控里，就是 step 里，
根本显示不出 sub agent 来。」

hulk（jetski worker）12-15 07:20 那一轮派了 3 个子助手，Firestore `steps` 只有 5 行：两条 Bash、
两条 ↳、一段 💬 —— **派活那一行都没有**。两层原因：

  1. worker 层：`GeminiACPWorker._handle_notification` 见到 title 里带 `subagent` 的工具调用直接
     `return`（只为了给 send() 延长 deadline），一行步骤都不发 ⇒ BotCore 什么都没收到。
  2. CLI 层：ACP 上只有 `tool_call name=invoke_subagent`（带 Role / Prompt / TypeName）和约 1 秒后的
     `tool_call_update completed`（没有 content），子 agent 内部的步骤、结束通知都不回传
     （样本见 `test_acp_subagent_jetski.json`，实测原始流）。

修法（`closecrab/workers/acp_subagent.py`，挂在 jetski / agy 共同的父类 GeminiACPWorker 上）：
派活翻成 Claude worker 那套 —— `Agent` 工具调用（带 id）＋ `task_started` ＋ 子助手页里一行任务；
这一轮正常结束时发 `task_notification completed`。BotCore / turn_steps / App 一行不用改。

跑法：`python3 -m pytest -q test_acp_subagent.py`
"""
import asyncio
import copy
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.core import step_format as SF  # noqa: E402
from closecrab.core import turn_steps as TS  # noqa: E402
from closecrab.core.agent_state import AgentState  # noqa: E402
from closecrab.workers import acp_subagent as AS  # noqa: E402
from closecrab.workers.gemini_acp import GeminiACPWorker  # noqa: E402

SAMPLE = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "test_acp_subagent_jetski.json"), encoding="utf-8"))
EVENTS = SAMPLE["events"]
TU_A = "call_12890115143034230061"
TU_B = "call_12890115143034232182"


def _updates():
    return [e["params"]["update"] for e in EVENTS if e.get("method") == "session/update"]


def _tool_updates():
    return [u for u in _updates() if u["sessionUpdate"] in ("tool_call", "tool_call_update")]


def _make(kind):
    if kind == "jetski":
        from closecrab.workers.jetski_acp import JetskiACPWorker
        return JetskiACPWorker(jetski_bin="/x/jetski", bot_name="")
    from closecrab.workers.agy_acp import AgyACPWorker
    return AgyACPWorker(agy_bin="/x/agy", bot_name="")


def _feed(w, events, finish=True, ok=True):
    """样本里的 session/update 依次喂给 worker 的 _handle_notification，收 on_step 事件。"""
    got, logs = [], []

    async def on_step(d):
        got.append(d)

    async def on_log(t):
        logs.append(t)

    async def go():
        w._acp_subs.reset()
        acc = []
        for e in events:
            if e.get("method") == "session/update":
                await w._handle_notification(e, acc, on_step=on_step, on_log=on_log)
        if finish:
            await w._emit_subagent_done(on_step, ok=ok)
    asyncio.run(go())
    return got, logs


# ── 1. 样本本身：CLI 给了什么、没给什么 ─────────────────────────────────

def test_sample_shape_is_what_cli_sends():
    tools = _tool_updates()
    assert [(u["sessionUpdate"], u["status"]) for u in tools] == [
        ("tool_call", "in_progress"), ("tool_call_update", "completed")] * 2
    assert {u["toolCallId"] for u in tools} == {TU_A, TU_B}
    for u in tools:
        assert u["name"] == "invoke_subagent" and u["kind"] == "other" and u["title"] == "Run invoke_subagent"
        assert not u.get("content")                     # completed 不带结果
        assert {"Role", "Prompt", "TypeName"} <= set(u["rawInput"])
    # 没有任何带父子关系的字段 / 子 agent 自己的更新
    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)
    assert not any("parent" in k.lower() for u in _updates() for k in keys(u))
    assert {u["sessionUpdate"] for u in _updates()} <= {
        "usage_update", "session_info_update", "agent_thought_chunk", "agent_message_chunk",
        "tool_call", "tool_call_update"}


# ── 2. 纯函数 ──────────────────────────────────────────────────────────

def test_is_subagent_call():
    tc = _tool_updates()[0]
    assert AS.is_subagent_call(tc)
    assert AS.is_subagent_call({k: v for k, v in tc.items() if k != "name"})   # 只有 title 也认
    assert not AS.is_subagent_call({**tc, "name": "manage_subagents", "title": "Run manage_subagents"})
    assert not AS.is_subagent_call({**tc, "sessionUpdate": "agent_message_chunk"})
    assert not AS.is_subagent_call({"sessionUpdate": "tool_call", "kind": "execute", "title": "ls"})


def test_subagent_args():
    a = AS.subagent_args(_tool_updates()[0])
    assert a["tu"] == TU_A and a["desc"] == "Subagent A Command Runner"
    assert a["prompt"].startswith("Run the shell command `ls /tmp | head -3`")
    assert a["kind"] == "self" and a["bg"] is False
    # 没 Role ⇒ Prompt 第一行；没 TypeName ⇒ subagent（kind 非空才算子 agent）
    b = AS.subagent_args({"toolCallId": "c1", "rawInput": {"prompt": "第一行\n第二行"}})
    assert b["desc"] == "第一行" and b["kind"] == "subagent"
    assert AS.subagent_args({"toolCallId": "c", "args": {"Prompt": "p", "Background": True}})["bg"] is True


def test_tracker_spawn_once_done_at_finish():
    t = AS.ACPSubagentTracker()
    tc, upd = _tool_updates()[0], _tool_updates()[1]
    ev = t.on_update(tc)
    assert [e["type"] for e in ev] == ["assistant", "system", "assistant"]
    assert ev[0]["message"]["content"][0] == {
        "type": "tool_use", "id": TU_A, "name": "Agent",
        "input": {"description": "Subagent A Command Runner", "prompt": tc["rawInput"]["Prompt"],
                  "subagent_type": "self", "run_in_background": False}}
    assert ev[1]["subtype"] == "task_started" and ev[1]["tool_use_id"] == TU_A and ev[1]["subagent_type"]
    assert ev[2]["parent_tool_use_id"] == TU_A
    assert t.on_update(upd) == []          # completed ＝ 派出去了，不收尾
    assert t.on_update(tc) == []           # 重复的不再立一次
    done = t.finish()
    assert [e.get("subtype") or e["type"] for e in done] == ["user", "task_notification"]
    assert done[1]["status"] == "completed" and done[1]["task_id"] == TU_A
    assert t.finish() == []


def test_tracker_failed_and_not_ok():
    t = AS.ACPSubagentTracker()
    tc = _tool_updates()[0]
    t.on_update(tc)
    ev = t.on_update({**tc, "sessionUpdate": "tool_call_update", "status": "failed",
                      "error": {"message": "quota"}})
    assert ev[-1]["subtype"] == "task_notification" and ev[-1]["status"] == "failed"
    assert "quota" in ev[-1]["summary"]
    assert t.finish() == []
    t.on_update(_tool_updates()[2])
    assert t.finish(ok=False) == [] and t.open_count == 0     # 中断 / 报错：不硬说完成


# ── 3. worker：jetski 和 agy 走同一条路 ─────────────────────────────────

@pytest.mark.parametrize("kind", ["jetski", "agy"])
def test_worker_emits_claude_style_subagent_events(kind):
    got, logs = _feed(_make(kind), EVENTS)
    agents = [b for d in got if d["type"] == "assistant" and not d.get("parent_tool_use_id")
              for b in d["message"]["content"] if b.get("type") == "tool_use"]
    assert [(b["name"], b["id"]) for b in agents] == [("Agent", TU_A), ("Agent", TU_B)]
    started = [d for d in got if d.get("subtype") == "task_started"]
    assert [d["task_id"] for d in started] == [TU_A, TU_B]
    done = [d for d in got if d.get("subtype") == "task_notification"]
    assert [(d["task_id"], d["status"]) for d in done] == [(TU_A, "completed"), (TU_B, "completed")]
    # 收尾在最后（这一轮的最后一段话之后）
    assert got[-1]["subtype"] == "task_notification"
    subs = {d["parent_tool_use_id"] for d in got if d.get("parent_tool_use_id")}
    assert subs == {TU_A, TU_B}
    # 派活 / 派出确认都不再记成普通工具行（原来是一行都没有，也不能变成「Run invoke_subagent」）
    assert not any(b.get("name") == "Run invoke_subagent" for d in got
                   for b in (d.get("message") or {}).get("content", []))
    assert sum(t.startswith("🤖 **Agent**") for t in logs) == 2


@pytest.mark.parametrize("kind", ["jetski", "agy"])
def test_manage_subagents_is_a_normal_step_now(kind):
    """原来 title 带 subagent 的工具一律吞掉不记。查 / 停子 agent 是普通工具调用，照记一行。"""
    tc = copy.deepcopy(EVENTS[[i for i, e in enumerate(EVENTS)
                               if e.get("params", {}).get("update", {}).get("sessionUpdate") == "tool_call"][0]])
    u = tc["params"]["update"]
    u.update(name="manage_subagents", title="Run manage_subagents", toolCallId="call_m1",
             rawInput={"Action": "list"}, args={"Action": "list"})
    got, _ = _feed(_make(kind), [tc])
    lines = [x for d in got for x in SF.format_step(d)]
    assert lines and "manage_subagents" in lines[0]
    assert not any(d.get("subtype") for d in got)


def test_delegation_return_value_still_extends_deadline():
    w = _make("jetski")
    tc = next(e for e in EVENTS if e.get("params", {}).get("update", {}).get("sessionUpdate") == "tool_call")

    async def go():
        return await w._handle_notification(tc, [])
    assert asyncio.run(go()) is True


@pytest.mark.parametrize("kind,stop", [("jetski", "end_turn"), ("agy", "end_turn"),
                                       ("jetski", "cancelled"), ("agy", "cancelled")])
def test_full_send_loop_with_sample(kind, stop, monkeypatch):
    """send() 整条读循环：样本按 NDJSON 读进来，最后的 response 一到，两个子 agent 都收尾。"""
    w = _make(kind)
    q = [copy.deepcopy(e) for e in EVENTS]

    class P:
        returncode = None
        pid = 2 ** 22 + 12345

    w._proc, w._started, w._initialized, w._acp_session_id = P(), True, True, "SESSION"

    async def fake_send_json(self, obj):
        pass

    async def fake_read(self, timeout=30):
        if not q:
            return None
        m = q.pop(0)
        if "result" in m:
            m["id"] = self._req_id
            m["result"]["stopReason"] = stop
        return m
    monkeypatch.setattr(GeminiACPWorker, "_send_json", fake_send_json)
    monkeypatch.setattr(GeminiACPWorker, "_read_line", fake_read)
    got = []

    async def on_step(d):
        got.append(d)
    reply = asyncio.run(w.send("派两个子 agent", on_step=on_step))
    assert "Subagent" in reply
    done = [d for d in got if d.get("subtype") == "task_notification"]
    # 正常结束：两个都收尾；被取消：一个都不硬说完成（BotCore 结束这一轮时标「不知道」）
    assert [d["task_id"] for d in done] == ([TU_A, TU_B] if stop == "end_turn" else [])
    assert [d["task_id"] for d in got if d.get("subtype") == "task_started"] == [TU_A, TU_B]


# ── 4. 端到端：worker 的事件进 BotCore → App 看到卡片、tab、角标 ───────────

@pytest.fixture
def fresh_store(monkeypatch):
    st = TS.TurnStepStore()
    monkeypatch.setattr(TS, "_store", st)
    return st


@pytest.mark.parametrize("kind", ["jetski", "agy"])
def test_botcore_shows_subagents(kind, fresh_store):
    from test_turn_steps import _turn
    got, _ = _feed(_make(kind), EVENTS)
    vc, tui, _ = _turn(got)
    log_id = vc.steps[0]["log"]
    sa, sb = SF.short_tu(TU_A), SF.short_tu(TU_B)
    assert sa != sb
    # 实时包：派活那一包带 spawn，n 指向「🤖 Agent: …」那一行
    flat = [(ln, p["sub"]) for p in vc.steps for ln in p["lines"]]
    spawn = [s for p in vc.steps for s in p.get("spawn", [])]
    assert [(s["sub"], s["desc"]) for s in spawn] == [(sa, "Subagent A Command Runner"),
                                                     (sb, "Subagent B Host Inspector")]
    for s in spawn:
        assert flat[s["n"]] == (f"🤖 Agent: {s['desc']}", "")
    # 子助手页里有它的任务和收尾两行
    for sub in (sa, sb):
        mine = [ln for ln, s in flat if s == sub]
        assert mine[0].startswith("💬 任务：Run the shell command") and mine[-1].startswith("   ↳ 已完成")
    # 内存那份（cc.turn.steps）带 spawns / subs
    page = TS.get_store().page(log_id)
    assert {s["sub"] for s in page["spawns"]} == {sa, sb}
    assert set(page["subs"]) == {"", sa, sb}
    # 状态快照：两个子 agent，都完成，tu 对得上步骤的 sub
    last = vc.states[-1]
    assert last["subs"] == {"run": 0, "done": 2}
    tasks = {t["tu"]: t for t in last["tasks"]}
    assert set(tasks) == {sa, sb}
    assert all(t["sub"] and t["st"] == "completed" and not t["bg"] for t in tasks.values())
    assert tasks[sa]["what"] == "Subagent A Command Runner"
    # Firestore / 飞书卡片那份也有派活行
    assert any(x.startswith("🤖 Agent: Subagent A") for x in tui[-1])


def test_agent_state_interrupted_turn_leaves_unknown():
    """这一轮被打断 / 报错（没收尾）：BotCore 结束这一轮时标「不知道」，不假装完成。"""
    got, _ = _feed(_make("jetski"), EVENTS, ok=False)
    st = AgentState()
    st.begin_turn(task="x")
    for d in got:
        st.on_event(d)
    st.end_turn()
    assert {t.status for t in st.tasks.values()} == {"unknown"}
    assert all(t.is_subagent for t in st.tasks.values())
