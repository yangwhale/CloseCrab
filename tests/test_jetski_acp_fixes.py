#!/usr/bin/env python3
"""Jetski / Gemini ACP worker 回归测试。

覆盖：
  1. session/request_permission 兼容 optionId/id，优先选 allow*，畸形字段兜底 "allow" 且在后台回路正常回包。
  2. turns 在提前放行模式下每轮加 1，不因后台结束重复计数，中断或报错时不乱加。
  3. config_option_update 刷新当前模型（含 model + thought_level 组合）并同步期望模型，
     下一轮 send() 不会覆盖回旧模型；set_model_live 与握手前更新仍保持预期。
  4. currentModelId == "auto" 时动态返回 availableModels / config_option_update 里的显示名，
     其余 modelId 保持原串，并同时写入 session_model 供状态栏读取。
"""
import asyncio
import json
import os
import stat
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.core.app_status import build_app_status  # noqa: E402
from closecrab.workers import jetski_acp as J  # noqa: E402
from closecrab.workers.gemini_acp import GeminiACPWorker  # noqa: E402

FAKE_SERVER = r'''
import json, os, sys, threading, time

lock = threading.Lock()
state = {
    "open": None,
    "sub": None,
    "gen": 0,
    "pending_perm": None,
    "set_models": [],
    "perm_replies": [],
}
SUB = float(os.environ.get("FAKE_SUB_S", "4.0"))
INIT_MODEL = os.environ.get("FAKE_INIT_MODEL", "model-alpha")
AUTO_NAME = os.environ.get("FAKE_AUTO_NAME", "Smart Default")
PRE_CONFIG = os.environ.get("FAKE_PRE_CONFIG", "")
LOG_PATH = os.environ["FAKE_LOG_PATH"]
TRIGGER_PATH = os.environ.get("FAKE_TRIGGER_PATH", "")

def record(kind, val):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": kind, "val": val}) + "\n")

def out(o):
    with lock:
        sys.stdout.write(json.dumps(o) + "\n")
        sys.stdout.flush()

def upd(**u):
    out({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s", "update": u}})

def say(t):
    upd(sessionUpdate="agent_message_chunk", content={"type": "text", "text": t})
    upd(sessionUpdate="usage_update", used=2, size=100)

def end(reason="end_turn"):
    i, state["open"] = state["open"], None
    if i is not None:
        out({"jsonrpc": "2.0", "id": i, "result": {"stopReason": reason}})

def sub_worker(gen, mode):
    if mode in ("perm", "switch_beta", "switch_auto") and TRIGGER_PATH:
        deadline = time.monotonic() + 10.0
        while not os.path.exists(TRIGGER_PATH) and time.monotonic() < deadline:
            if gen != state["gen"]:
                return
            time.sleep(0.02)
    else:
        time.sleep(0.05)
    if gen != state["gen"]:
        return
    if mode == "perm":
        state["pending_perm"] = 9001
        out({
            "jsonrpc": "2.0",
            "id": 9001,
            "method": "session/request_permission",
            "params": {
                "options": [
                    {"kind": "reject_once", "optionId": "deny-1"},
                    {"kind": "allow_once", "optionId": "allow-1"},
                ]
            },
        })
    elif mode == "switch_beta":
        upd(
            sessionUpdate="config_option_update",
            configOptions=[
                {
                    "id": "model",
                    "currentValue": "model-beta",
                    "options": [{"value": "auto", "name": "Updated Auto"}],
                },
                {"id": "thought_level", "currentValue": "high"},
            ],
        )
    elif mode == "switch_auto":
        upd(
            sessionUpdate="config_option_update",
            configOptions=[
                {
                    "id": "model",
                    "currentValue": "auto",
                    "options": [{"value": "auto", "name": "Updated Auto"}],
                },
                {"id": "thought_level", "currentValue": "high"},
            ],
        )
    time.sleep(SUB)
    if gen != state["gen"]:
        return
    state["sub"] = None
    say("done")
    time.sleep(0.05)
    end()

for line in sys.stdin:
    m = json.loads(line)
    k = m.get("method")
    i = m.get("id")
    if k is None and i is not None:
        if i == state["pending_perm"]:
            state["pending_perm"] = None
        record("perm_reply", m.get("result"))
        continue
    if k == "initialize":
        out({"jsonrpc": "2.0", "id": i, "result": {"agentInfo": {"name": "fake", "version": "1"}}})
    elif k in ("session/new", "session/load"):
        if PRE_CONFIG:
            upd(
                sessionUpdate="config_option_update",
                configOptions=[{"id": "model", "currentValue": PRE_CONFIG}],
            )
        avail = [
            {"modelId": "model-alpha", "name": "Alpha Display"},
            {"modelId": "model-beta-high", "name": "Beta High Display"},
            {"modelId": "model-gamma", "name": "Gamma Display"},
        ]
        auto_entry = {"modelId": "auto"}
        if AUTO_NAME:
            auto_entry["name"] = AUTO_NAME
        avail.append(auto_entry)
        sid = (m.get("params") or {}).get("sessionId") or os.environ.get("FAKE_SESSION_ID", "s")
        out({
            "jsonrpc": "2.0",
            "id": i,
            "result": {
                "sessionId": sid,
                "models": {"currentModelId": INIT_MODEL, "availableModels": avail},
            },
        })
    elif k == "session/set_model":
        record("set_model", m["params"]["modelId"])
        out({"jsonrpc": "2.0", "id": i, "result": {}})
    elif k == "session/prompt":
        if state["pending_perm"] is not None:
            out({"jsonrpc": "2.0", "id": i, "error": {"code": -1, "message": "waiting for a permission or question answer"}})
            continue
        text = m["params"]["prompt"][0]["text"]
        record("prompt", text)
        end()
        state["open"] = i
        if text.startswith("bg:"):
            mode = text.split(":", 1)[1]
            t = dict(toolCallId="t1", name="invoke_subagent", title="Run subagent", kind="other",
                     rawInput={"Prompt": "p", "Role": "r"})
            upd(sessionUpdate="tool_call", status="in_progress", **t)
            upd(sessionUpdate="tool_call_update", status="completed", **t)
            state["sub"] = 1
            state["gen"] += 1
            threading.Thread(target=sub_worker, args=(state["gen"], mode), daemon=True).start()
            say("started")
        elif text == "err":
            state["open"] = None
            out({"jsonrpc": "2.0", "id": i, "error": {"code": 500, "message": "boom"}})
        elif text == "slow":
            def finish_slow(gen):
                time.sleep(5)
                if gen == state["gen"]:
                    say("late")
                    end()
            state["gen"] += 1
            threading.Thread(target=finish_slow, args=(state["gen"],), daemon=True).start()
        elif text == "switch_beta":
            upd(
                sessionUpdate="config_option_update",
                configOptions=[
                    {"id": "model", "currentValue": "model-beta"},
                    {"id": "thought_level", "currentValue": "high"},
                ],
            )
            say("switched")
            if not state["sub"]:
                end()
        else:
            say("ok:" + text)
            if not state["sub"]:
                end()
    elif k == "session/cancel":
        state["gen"] += 1
        state["sub"] = None
        end("cancelled")
    elif i is not None:
        out({"jsonrpc": "2.0", "id": i, "result": {}})
'''


def _read_events(path):
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


@pytest.fixture
def make_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(J, "_SETTLE_S", 0.3)
    exe = tmp_path / "fake_acp"
    exe.write_text(f"#!{sys.executable}\n{FAKE_SERVER}", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    counter = [0]

    def _make(bot="hulk", model="", init_model="model-alpha", auto_name="Smart Default",
              sub_s=3.5, pre_config="", session_id=None, fake_session_id="s"):
        counter[0] += 1
        log_path = str(tmp_path / f"events_{counter[0]}.jsonl")
        trigger_path = tmp_path / f"trigger_{counter[0]}"
        monkeypatch.setenv("FAKE_LOG_PATH", log_path)
        monkeypatch.setenv("FAKE_TRIGGER_PATH", str(trigger_path))
        monkeypatch.setenv("FAKE_SUB_S", str(sub_s))
        monkeypatch.setenv("FAKE_INIT_MODEL", init_model)
        monkeypatch.setenv("FAKE_AUTO_NAME", auto_name)
        monkeypatch.setenv("FAKE_PRE_CONFIG", pre_config)
        monkeypatch.setenv("FAKE_SESSION_ID", fake_session_id)
        w = J.JetskiACPWorker(jetski_bin=str(exe), work_dir=str(tmp_path),
                              bot_name=bot, model=model, session_id=session_id)
        w.bg = []

        async def cb(t):
            w.bg.append(t)

        w.set_bg_result_callback(cb)
        w.trigger = lambda: trigger_path.write_text("1", encoding="utf-8")
        return w, log_path

    return _make


# ── Bug 1: session/request_permission ────────────────────────────

@pytest.mark.parametrize("params,expected", [
    ({"options": [{"optionId": "opt-a"}]}, "opt-a"),
    ({"options": [{"id": "legacy-a"}]}, "legacy-a"),
    ({"options": [
        {"kind": "reject_once", "optionId": "deny"},
        {"kind": "allow_once", "optionId": "yes-once"},
    ]}, "yes-once"),
    ({"options": [
        {"kind": "allow_once"},
        {"kind": "allow_always", "optionId": "yes-always"},
    ]}, "yes-always"),
    ({"options": [
        {"kind": "reject_once", "id": "deny"},
        {"kind": "allow_once", "id": "yes-legacy"},
    ]}, "yes-legacy"),
    ({"options": [{"optionId": "first"}, {"optionId": "second"}]}, "first"),
    ({"options": [{"optionId": 123, "id": "str-id"}]}, "str-id"),
    ({"options": [{"kind": 42, "optionId": "num-kind"}]}, "num-kind"),
    ({"options": [{}]}, "allow"),
    ({"options": [{"kind": "allow_once", "optionId": ""}]}, "allow"),
    ({"options": ["bad"]}, "allow"),
    ({"options": []}, "allow"),
    ({"options": None}, "allow"),
    ({"options": "bad"}, "allow"),
    ({}, "allow"),
    (None, "allow"),
])
def test_permission_option_selection(params, expected):
    async def go():
        w = GeminiACPWorker.__new__(GeminiACPWorker)
        sent = []

        async def fake_send(obj):
            sent.append(obj)

        w._send_json = fake_send
        await w._handle_server_request({
            "jsonrpc": "2.0",
            "id": 7,
            "method": "session/request_permission",
            "params": params,
        })
        assert sent == [{
            "jsonrpc": "2.0",
            "id": 7,
            "result": {"outcome": {"outcome": "selected", "optionId": expected}},
        }]

    asyncio.run(go())


def test_permission_in_background_loop_does_not_wedge_session(make_worker):
    async def go():
        w, log_path = make_worker(sub_s=3.5)
        try:
            assert await w.send("bg:perm") == "started"
            assert w._held_id is not None
            w.trigger()
            await asyncio.sleep(0.4)
            events = _read_events(log_path)
            assert any(
                e["kind"] == "perm_reply"
                and e["val"] == {"outcome": {"outcome": "selected", "optionId": "allow-1"}}
                for e in events
            )
            assert await w.send("ping") == "ok:ping"
        finally:
            await w.stop()

    asyncio.run(go())


# ── Bug 2: turns counting ────────────────────────────────────────

def test_turns_increment_on_early_release_and_not_duplicated(make_worker):
    async def go():
        w, _ = make_worker(sub_s=4.5)
        try:
            assert w.get_context_usage()["turns"] == 0
            assert await w.send("bg:none") == "started"
            assert w.get_context_usage()["turns"] == 1
            assert await w.send("steer") == "ok:steer"
            assert w.get_context_usage()["turns"] == 2
            await asyncio.sleep(5.0)
            assert w.get_context_usage()["turns"] == 2
            assert await w.send("normal") == "ok:normal"
            assert w.get_context_usage()["turns"] == 3
        finally:
            await w.stop()

    asyncio.run(go())


def test_turns_not_incremented_on_error_or_interrupt(make_worker):
    async def go():
        w, _ = make_worker(bot="other")
        try:
            assert await w.send("hello") == "ok:hello"
            assert w.get_context_usage()["turns"] == 1

            res = await w.send("err")
            assert "boom" in res
            assert w.get_context_usage()["turns"] == 1

            task = asyncio.create_task(w.send("slow"))
            await asyncio.sleep(0.2)
            assert await w.interrupt()
            await task
            assert w.get_context_usage()["turns"] == 1
        finally:
            await w.stop()

    asyncio.run(go())


# ── Bug 3 & 4: config_option_update & auto display name ──────────

def test_config_update_unit_rules(tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path):
        w = J.JetskiACPWorker(jetski_bin="/x/fake", bot_name="hulk", model="model-alpha")
    w._available_models = ["model-alpha", "model-beta-high", "model-gamma", "auto"]
    w._current_model = "model-alpha"
    w._acp_session_id = "s"

    # model + thought_level 命中 available_models
    w._apply_config_update({
        "configOptions": [
            {
                "id": "model",
                "currentValue": "model-beta",
                "options": [
                    {"value": "auto", "name": "Smart Default"},
                    {"value": "model-beta", "name": "Beta Display"},
                ],
            },
            {
                "id": "thought_level",
                "currentValue": "high",
                "options": [{"value": "high", "name": "High Effort"}],
            },
        ]
    })
    assert w._current_model == "model-beta-high"
    assert w._model == "model-beta-high"
    assert "high" not in w._model_names

    # model + thought_level 未命中 available_models → 退回 model
    w._apply_config_update({
        "configOptions": [
            {"id": "model", "currentValue": "model-gamma"},
            {"id": "thought_level", "currentValue": "ultra"},
        ]
    })
    assert w._current_model == "model-gamma"
    assert w._model == "model-gamma"

    # 畸形或缺少 model 的更新不影响当前状态
    w._apply_config_update({"configOptions": None})
    w._apply_config_update({"configOptions": ["bad", {"id": "thought_level", "currentValue": "low"}]})
    assert w._current_model == "model-gamma"


def test_server_model_switch_not_reverted_on_next_send(make_worker):
    async def go():
        w, log_path = make_worker(bot="other", model="model-alpha", init_model="model-alpha")
        try:
            assert await w.send("switch_beta") == "switched"
            u = w.get_context_usage()
            assert w._current_model == "model-beta-high"
            assert u["model"] == "model-beta-high"
            assert u["session_model"] == "model-beta-high"

            assert await w.send("next") == "ok:next"
            set_models = [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"]
            assert set_models == []
        finally:
            await w.stop()

    asyncio.run(go())



def test_pending_set_model_live_preserved_across_server_config_update(make_worker):
    async def go():
        w, log_path = make_worker(model="model-alpha", init_model="model-alpha", sub_s=4.5)
        try:
            assert await w.send("bg:switch_beta") == "started"
            assert w._held_id is not None
            await w.set_model_live("model-gamma")
            # 触发后台推送 config_option_update(model-beta-high)
            w.trigger()
            await asyncio.sleep(0.4)
            assert w._current_model == "model-beta-high"
            assert w._model == "model-gamma"

            assert await w.send("next") == "ok:next"
            set_models = [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"]
            assert set_models == ["model-gamma"]
            assert w._current_model == "model-gamma"
        finally:
            await w.stop()

    asyncio.run(go())


def test_idle_set_model_live_and_handshake_pre_config(make_worker):
    async def go():
        # session/new 完成前推的 config_option_update 不应覆盖初始 model
        w, log_path = make_worker(
            bot="other", model="model-alpha", init_model="model-beta-high", pre_config="model-gamma"
        )
        try:
            assert await w.send("hi") == "ok:hi"
            assert w._current_model == "model-alpha"
            await w.set_model_live("model-gamma")
            assert w._current_model == "model-gamma"
            set_models = [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"]
            assert set_models == ["model-alpha", "model-gamma"]
        finally:
            await w.stop()

    asyncio.run(go())


def test_auto_model_display_name_and_fallback(make_worker):
    async def go():
        w, _ = make_worker(bot="other", init_model="auto", auto_name="Smart Default")
        try:
            assert await w.send("hi") == "ok:hi"
            u = w.get_context_usage()
            assert u["model"] == "Smart Default"
            assert u["session_model"] == "Smart Default"
            u["worker_type"] = "jetski"
            assert build_app_status(u, busy=False)["model"] == "Smart Default"

            # 非 auto 模型保持原 modelId
            await w.set_model_live("model-alpha")
            u2 = w.get_context_usage()
            assert u2["model"] == "model-alpha"
            assert u2["session_model"] == "model-alpha"
        finally:
            await w.stop()

        # auto 无 name 时退回 "auto"
        w2, _ = make_worker(bot="other", init_model="auto", auto_name="")
        try:
            assert await w2.send("hi") == "ok:hi"
            assert w2.get_context_usage()["model"] == "auto"
        finally:
            await w2.stop()

    asyncio.run(go())


def test_background_switch_to_auto_updates_display_name(make_worker):
    async def go():
        w, log_path = make_worker(model="model-alpha", init_model="model-alpha", sub_s=4.5)
        try:
            assert await w.send("bg:switch_auto") == "started"
            assert w._held_id is not None
            w.trigger()
            await asyncio.sleep(0.4)
            u = w.get_context_usage()
            assert w._current_model == "auto"
            assert u["model"] == "Updated Auto"
            assert u["session_model"] == "Updated Auto"
            assert await w.send("after") == "ok:after"
            set_models = [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"]
            assert set_models == []
        finally:
            await w.stop()

    asyncio.run(go())


# ── Transcript 增量模型同步 ───────────────────────────────────────

def _append_transcript(tmp_path, conv_id, row):
    from closecrab.workers.jetski_subagents import transcript_path
    p = transcript_path(tmp_path / ".gemini" / "jetski" / "brain", conv_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return p


def test_transcript_model_incremental_and_auto_display(tmp_path, monkeypatch):
    """按偏移增量读取主会话 transcript（不重读旧行），auto 仍显示服务端名，子/swarm 会话不混入。"""
    import time as _time
    import uuid
    monkeypatch.setenv("HOME", str(tmp_path))
    main_id = str(uuid.UUID(int=101))
    child_id = str(uuid.UUID(int=102))

    w = J.JetskiACPWorker(jetski_bin="/x/fake", bot_name="hulk", model="")
    w._available_models = ["model-alpha", "model-beta-high", "model-gamma", "auto"]
    w._model_names = {"auto": "Smart Default"}
    w._current_model = "auto"
    w._acp_session_id = main_id
    w._reset_model_watch(main_id, from_end=True)

    # 读不到 transcript 时行为不变
    assert w.get_context_usage()["session_model"] == "Smart Default"

    offsets = []
    orig_read_new = J.read_new

    def spy_read_new(sources):
        for _, _, off in sources:
            offsets.append(off)
        return orig_read_new(sources)

    monkeypatch.setattr(J, "read_new", spy_read_new)

    # 子 agent / swarm 成员的 transcript 写入不影响主会话
    _append_transcript(tmp_path, child_id, {
        "step_index": 1, "type": "PLANNER_RESPONSE", "model": "model-gamma",
    })
    assert w.get_context_usage()["session_model"] == "Smart Default"

    # 主会话非 PLANNER_RESPONSE 行（如工具调用记录）忽略
    p = _append_transcript(tmp_path, main_id, {
        "step_index": 1, "type": "GENERIC", "model": "model-gamma",
    })
    off1 = p.stat().st_size
    assert w.get_context_usage()["session_model"] == "Smart Default"
    assert w._model_offset == off1

    # 写入新模型（如 swarm 切模型）
    p = _append_transcript(tmp_path, main_id, {
        "step_index": 2, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
        "created_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(_time.time())),
    })
    off2 = p.stat().st_size
    u = w.get_context_usage()
    assert u["model"] == "model-beta-high" and u["session_model"] == "model-beta-high"
    assert w._model == "model-beta-high"
    assert w._current_model == "auto"  # 尚未发 session/set_model 固定到服务端

    # 再读一次无新数据时直接从 off2 stat 返回，不回退到 0
    offsets.clear()
    assert w.get_context_usage()["session_model"] == "model-beta-high"
    assert offsets == [off2]

    # 切回 auto：仍显示服务端给的显示名
    _append_transcript(tmp_path, main_id, {
        "step_index": 3, "type": "PLANNER_RESPONSE", "model": "auto",
    })
    u2 = w.get_context_usage()
    assert u2["model"] == "Smart Default" and u2["session_model"] == "Smart Default"
    assert w._model == "auto"


def test_transcript_switch_pinned_before_next_prompt_and_survives_old_model(make_worker, tmp_path):
    """会话内切模型后，下一次 send() 先发 session/set_model 固定，再发 session/prompt（含提前放行与非空旧 _model）。"""
    import uuid
    main_id = str(uuid.UUID(int=201))

    async def go():
        # 情况 A：model=""，初始 auto，提前放行期间主会话 transcript 切到 model-beta-high
        w, log_path = make_worker(
            bot="hulk", model="", init_model="auto", sub_s=4.5, fake_session_id=main_id
        )
        try:
            assert await w.send("bg:none") == "started"
            assert w.get_context_usage()["session_model"] == "Smart Default"
            _append_transcript(tmp_path, main_id, {
                "step_index": 2, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
            })
            assert w.get_context_usage()["session_model"] == "model-beta-high"
            # 切后马上发下一条消息：必须先 set_model 再 prompt
            assert await w.send("followup") == "ok:followup"
            ev = [(e["kind"], e["val"]) for e in _read_events(log_path)
                  if e["kind"] in ("set_model", "prompt")]
            assert ev == [
                ("prompt", "bg:none"),
                ("set_model", "model-beta-high"),
                ("prompt", "followup"),
            ]
            assert w._current_model == "model-beta-high"
        finally:
            await w.stop()

        # 情况 B：初始有显式 _model="model-alpha"，未调用 get_context_usage 直接 send() 也能读到并固定
        main_id2 = str(uuid.UUID(int=202))
        w2, log_path2 = make_worker(
            bot="other", model="model-alpha", init_model="auto", fake_session_id=main_id2
        )
        try:
            assert await w2.send("first") == "ok:first"
            _append_transcript(tmp_path, main_id2, {
                "step_index": 2, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
            })
            assert await w2.send("second") == "ok:second"
            set_models = [e["val"] for e in _read_events(log_path2) if e["kind"] == "set_model"]
            assert set_models == ["model-alpha", "model-beta-high"]
        finally:
            await w2.stop()

    asyncio.run(go())


def test_user_set_model_live_beats_older_and_inflight_transcript(make_worker, tmp_path):
    """用户 set_model_live 优先：更早偏移与晚刷盘的旧时间戳记录不能改回去，挂起期间的在途记录也不能覆盖。"""
    import uuid
    main_id = str(uuid.UUID(int=301))

    async def go():
        w, log_path = make_worker(
            bot="other", model="", init_model="auto", fake_session_id=main_id
        )
        try:
            assert await w.send("hi") == "ok:hi"
            # 写入一条尚未读取的旧记录
            _append_transcript(tmp_path, main_id, {
                "step_index": 2, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
            })
            # 用户手动切到 model-gamma（空闲立即生效）
            await w.set_model_live("model-gamma")
            assert w.get_context_usage()["session_model"] == "model-gamma"
            assert w._model == "model-gamma"

            # 晚刷盘但 created_at 更早的旧记录不能改回去
            _append_transcript(tmp_path, main_id, {
                "step_index": 3, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
                "created_at": "2020-01-01T00:00:00Z",
            })
            assert w.get_context_usage()["session_model"] == "model-gamma"
            assert w._model == "model-gamma"

            # 1b: 同一秒内开始的旧步骤晚刷盘（created_at == int(floor)）不能改回 _model
            import time as _time
            same_sec = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(w._model_floor_ts))
            _append_transcript(tmp_path, main_id, {
                "step_index": 31, "type": "PLANNER_RESPONSE", "model": "model-alpha",
                "created_at": same_sec,
            })
            assert w.get_context_usage()["session_model"] == "model-alpha"
            assert w._model == "model-gamma" and w._user_model_pending is True
            assert await w.send("after-same-sec") == "ok:after-same-sec"
            assert w.get_context_usage()["session_model"] == "model-gamma"

            # 1a: 空闲 set_model_live 后，后台唤醒仍用旧模型且时间戳更晚，不能改回 _model
            _append_transcript(tmp_path, main_id, {
                "step_index": 32, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
                "created_at": "2099-01-01T00:00:00Z",
            })
            assert w.get_context_usage()["session_model"] == "model-beta-high"
            assert w._model == "model-gamma" and w._user_model_pending is True
            assert await w.send("after-later-bg") == "ok:after-later-bg"
            assert w.get_context_usage()["session_model"] == "model-gamma"
            assert [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"] == ["model-gamma"]

            # 收到 model-gamma 确认后清除 pending，同一批后续切到 auto 能正常接管；再切回 model-gamma 清空旧显示
            _append_transcript(tmp_path, main_id, {
                "step_index": 4, "type": "PLANNER_RESPONSE", "model": "model-gamma",
            })
            _append_transcript(tmp_path, main_id, {
                "step_index": 5, "type": "PLANNER_RESPONSE", "model": "auto",
            })
            assert w.get_context_usage()["session_model"] == "Smart Default"
            assert w._model == "auto" and w._user_model_pending is False
            await w.set_model_live("model-gamma")
            assert w.get_context_usage()["session_model"] == "model-gamma"
        finally:
            await w.stop()

        # 挂起（_held_id 非空）期间调用 set_model_live：在途旧模型 transcript 不能覆盖用户指定
        main_id2 = str(uuid.UUID(int=302))
        w2, log_path2 = make_worker(
            bot="hulk", model="", init_model="auto", sub_s=4.5, fake_session_id=main_id2
        )
        try:
            assert await w2.send("bg:none") == "started"
            await w2.set_model_live("model-gamma")
            _append_transcript(tmp_path, main_id2, {
                "step_index": 2, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
            })
            w2.get_context_usage()
            assert w2._model == "model-gamma"
            assert await w2.send("after") == "ok:after"
            set_models = [e["val"] for e in _read_events(log_path2) if e["kind"] == "set_model"]
            assert set_models == ["model-gamma"]
        finally:
            await w2.stop()

    asyncio.run(go())


def test_transcript_resume_and_unreadable_fallback(make_worker, tmp_path):
    """session/load 且未配置 model 时恢复 transcript 最新模型；transcript 不可读时不报错、保持原行为。"""
    import uuid
    main_id = str(uuid.UUID(int=401))
    _append_transcript(tmp_path, main_id, {
        "step_index": 1, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
    })

    async def go():
        w, log_path = make_worker(
            bot="other", model="", init_model="auto", session_id=main_id
        )
        try:
            assert (await w.send("resume-hi")).endswith("resume-hi")
            assert w._current_model == "model-beta-high"
            set_models = [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"]
            assert set_models == ["model-beta-high"]
        finally:
            await w.stop()

        # 配置了显式 model 时，session/load 不被历史 transcript 覆盖
        w2, log_path2 = make_worker(
            bot="other", model="model-alpha", init_model="auto", session_id=main_id
        )
        try:
            assert (await w2.send("resume-pin")).endswith("resume-pin")
            assert w2._current_model == "model-alpha"
            set_models = [e["val"] for e in _read_events(log_path2) if e["kind"] == "set_model"]
            assert set_models == ["model-alpha"]
        finally:
            await w2.stop()

        # transcript 不可读（替换成目录触发 OSError）时保持原行为
        from closecrab.workers.jetski_subagents import transcript_path
        bad_id = str(uuid.UUID(int=402))
        bad_p = transcript_path(tmp_path / ".gemini" / "jetski" / "brain", bad_id)
        bad_p.mkdir(parents=True, exist_ok=True)
        w3, _ = make_worker(bot="other", model="", init_model="auto", fake_session_id=bad_id)
        try:
            assert await w3.send("ok") == "ok:ok"
            assert w3.get_context_usage()["session_model"] == "Smart Default"
        finally:
            await w3.stop()

    asyncio.run(go())


def test_unchanged_config_update_keeps_transcript_switched_model(make_worker, tmp_path):
    """服务端推来 model 未变（chosen == prev）的 config_option_update 时，不能冲掉 swarm 切过去的 _model。"""
    import uuid
    main_id = str(uuid.UUID(int=501))

    async def go():
        w, log_path = make_worker(
            bot="other", model="", init_model="auto", fake_session_id=main_id
        )
        try:
            assert await w.send("hi") == "ok:hi"
            # _model 为空且无 transcript 切换时，沿用旧行为同步为 chosen
            w._apply_config_update({
                "configOptions": [{"id": "model", "currentValue": "auto"}],
            })
            assert w._model == "auto"

            # transcript 观察到切换到 model-beta-high
            _append_transcript(tmp_path, main_id, {
                "step_index": 2, "type": "PLANNER_RESPONSE", "model": "model-beta-high",
            })
            assert w.get_context_usage()["session_model"] == "model-beta-high"
            assert w._model == "model-beta-high"

            # 无关配置更新（model 仍是 auto）不能把 _model 冲回 auto
            w._apply_config_update({
                "configOptions": [
                    {"id": "model", "currentValue": "auto"},
                    {"id": "mode", "currentValue": "plan"},
                ],
            })
            assert w._model == "model-beta-high"
            assert w._transcript_model == "model-beta-high"
            assert w.get_context_usage()["session_model"] == "model-beta-high"

            # 下一次 send() 仍把 model-beta-high 固定到服务端
            assert await w.send("next") == "ok:next"
            assert [e["val"] for e in _read_events(log_path) if e["kind"] == "set_model"] == ["model-beta-high"]
        finally:
            await w.stop()

    asyncio.run(go())
