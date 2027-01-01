#!/usr/bin/env python3
"""jetski 派了子 agent 之后不能占住前台（2026-12-30）。

假 ACP server 按实测的协议行为走：有子 agent 在跑时 `session/prompt` 不返回；再来一条 prompt，
旧的立刻 end_turn，新的接管；`session/cancel` 全停。

跑法：`python3 -m pytest -q test_jetski_async_subagents.py`
"""
import asyncio
import os
import stat
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.workers import jetski_acp as J  # noqa: E402

SERVER = r'''
import json, os, sys, threading, time
lock = threading.Lock(); state = {"open": None, "sub": None, "gen": 0}
SUB = float(os.environ.get("FAKE_SUB_S", "2"))
def out(o):
    with lock:
        sys.stdout.write(json.dumps(o) + "\n"); sys.stdout.flush()
def upd(**u): out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s", "update": u}})
def say(t):
    upd(sessionUpdate="agent_message_chunk", content={"type": "text", "text": t})
    upd(sessionUpdate="usage_update", used=1, size=10)
def end(reason="end_turn"):
    i, state["open"] = state["open"], None
    if i is not None: out({"jsonrpc": "2.0", "id": i, "result": {"stopReason": reason}})
def sub_done(gen):
    time.sleep(SUB)
    if gen != state["gen"]: return
    if os.environ.get("FAKE_DIE"): os._exit(1)
    state["sub"] = None; say("子助手完成"); time.sleep(0.05); end()
for line in sys.stdin:
    m = json.loads(line); k = m.get("method"); i = m.get("id")
    if k == "session/prompt":
        text = m["params"]["prompt"][0]["text"]
        end(); state["open"] = i
        if "派" in text:
            t = dict(toolCallId="t1", name="invoke_subagent", title="Run invoke_subagent", kind="other",
                     rawInput={"Prompt": "p", "Role": "r"})
            upd(sessionUpdate="tool_call", status="in_progress", **t)
            upd(sessionUpdate="tool_call_update", status="completed", **t)
            state["sub"] = 1; state["gen"] += 1
            threading.Thread(target=sub_done, args=(state["gen"],), daemon=True).start()
            say("已派出")
        else:
            say("回答:" + text[-2:])
            if not state["sub"]: end()
    elif k == "session/cancel":
        state["gen"] += 1; state["sub"] = None; end("cancelled")
    elif k == "session/new":
        out({"jsonrpc": "2.0", "id": i, "result": {"sessionId": "s"}})
    elif i is not None and k:
        out({"jsonrpc": "2.0", "id": i, "result": {}})
    elif i is not None:
        sys.stderr.write("STRAY RESPONSE %s\n" % line)
'''


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(J, "_SETTLE_S", 0.3)
    exe = tmp_path / "fake"
    exe.write_text(f"#!{sys.executable}\n{SERVER}")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)

    def _make(bot="hulk", sub_s=2.0, die=False):
        monkeypatch.setenv("FAKE_SUB_S", str(sub_s))
        monkeypatch.setenv("FAKE_DIE", "1") if die else monkeypatch.delenv("FAKE_DIE", raising=False)
        w = J.JetskiACPWorker(jetski_bin=str(exe), work_dir=str(tmp_path), bot_name=bot)
        w.bg, w.steps = [], []

        async def cb(t):
            w.bg.append(t)
        w.set_bg_result_callback(cb)
        w.set_bg_step_callback(w.steps.append)
        return w
    return _make


def _statuses(w):
    return [d["status"] for d in w.steps if d.get("subtype") == "task_notification"]


async def _timed(coro):
    t = time.monotonic()
    return await coro, time.monotonic() - t


def test_release_then_background_report(make):
    async def go():
        w = make(sub_s=5)
        reply, dt = await _timed(w.send("派一个"))
        assert reply == "已派出" and dt < 4 and not w.is_busy
        await asyncio.sleep(5)
        assert w.bg == ["子助手完成"] and _statuses(w) == ["completed"] and w._held_id is None
        assert await w.send("再问 42") == "回答:42"      # 之后照常
        await w.stop()
    asyncio.run(go())


def test_new_message_while_subagent_runs(make):
    async def go():
        w = make(sub_s=8)
        assert await w.send("派一个") == "已派出"
        for q in ("11", "22"):
            reply, dt = await _timed(w.send(f"插话 {q}"))
            assert reply == f"回答:{q}" and dt < 3
        assert w.bg == [] and _statuses(w) == []
        await asyncio.sleep(8)
        assert w.bg == ["子助手完成"] and _statuses(w) == ["completed"]
        assert "STRAY" not in open(w._stderr_path).read()
        await w.stop()
    asyncio.run(go())


def test_stop_kills_everything(make):
    async def go():
        w = make(sub_s=5)
        await w.send("派一个")
        assert await w.interrupt()
        await asyncio.sleep(5)
        assert w.bg == [] and _statuses(w) == ["stopped"] and w._held_id is None
        assert await w.send("再问 42") == "回答:42"
        await w.stop()
    asyncio.run(go())


def test_process_death_is_reported(make):
    async def go():
        w = make(sub_s=4, die=True)
        await w.send("派一个")
        await asyncio.sleep(4.5)
        assert len(w.bg) == 1 and "中断" in w.bg[0] and _statuses(w) == ["unknown"]
        await w.stop()
    asyncio.run(go())


def test_other_bots_unchanged(make):
    async def go():
        w = make(bot="tommy", sub_s=1.5)
        reply, dt = await _timed(w.send("派一个"))
        assert "子助手完成" in reply and dt > 1.4 and w.bg == []
        await w.stop()
    asyncio.run(go())
