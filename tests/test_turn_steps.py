#!/usr/bin/env python3
"""App 步骤详情页的服务端（2026-12-14，设计稿 MVP ①②③④⑧⑨ ＋ 拍板第 5、11 条）。

要钉住的：
  1. 200 行上限改成头 50 ＋ 尾 150，中间一行「⋯ 省略 N 行 ⋯」—— Firestore 日志、飞书卡片、
     Control Board 三处吃的是同一份（`cap_steps`）
  2. `sub` 改用 Agent 调用 id 的**后** 12 位（Vertex 上前 12 位全一样）
  3. 派活那一行的下标（`spawns_in` 的 `i`）跟 `format_step` 的输出逐条对得上
  4. `cc.turn.steps`：先内存后 Firestore、14 KB 分页拼回来跟原文一字不差、`subs` / `spawns` 只在该带时带、
     找不到回 not_found
  5. 状态机：task_started 带 tool_use_id 时对 id（后台 Bash 不再抢 Agent 的配对）、tu / bg / n / last / par
  6. BotCore 一轮：cc.bot.step 带 log ＋ 连续序号 n、派活那包带 spawn、快照带同一个 log、
     子 agent 的工具调用不播语音、日志收尾多写 ctx_pct / turn_no / model、被打断记 interrupted

跑法：`python3 -m pytest -q test_turn_steps.py`
"""
import asyncio
import json
import sys
import tempfile
import types

sys.path.insert(0, ".")
from closecrab.core import step_format as SF  # noqa: E402
from closecrab.core import turn_steps as TS  # noqa: E402
from closecrab.core.agent_state import AgentState  # noqa: E402

VTX_A = "toolu_vrtx_013qSNEGm3siYVuQ4p1mKPYT"
VTX_B = "toolu_vrtx_0114JzHye6RRin5TxKRVRR2r"


def _a(*blocks, parent=None):
    d = {"type": "assistant", "message": {"content": list(blocks)}}
    if parent:
        d["parent_tool_use_id"] = parent
    return d


def _tool(name, inp, tid="toolu_x"):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _res(text, parent=None):
    d = {"type": "user", "message": {"content": [{"type": "tool_result", "content": text}]}}
    if parent:
        d["parent_tool_use_id"] = parent
    return d


# ── 1. 头 50 ＋ 尾 150 ──────────────────────────────────────────────

def test_cap_steps_keeps_head_and_tail():
    lines = [f"⚡ Bash: `{i}`" for i in range(260)]
    out = SF.cap_steps(lines)
    assert len(out) == 201
    assert out[:50] == lines[:50]
    assert out[50] == "⋯ 省略 60 行 ⋯" and SF.parse_omit(out[50]) == 60
    assert out[51:] == lines[-150:]
    # 飞书卡片只画最后 20 行：截了跟没截一样
    assert out[-20:] == lines[-20:]


def test_cap_steps_boundary_and_width():
    lines = [str(i) for i in range(200)]
    assert SF.cap_steps(lines) == lines                       # 恰好 200：不插省略行
    out = SF.cap_steps(lines + ["x"])
    assert len(out) == 201 and SF.parse_omit(out[50]) == 1      # 201：省 1 行
    assert SF.cap_steps(["a" * 900])[0] == "a" * 500            # 每行截 500
    assert SF.parse_omit("⋯ 省略 x 行 ⋯") is None and SF.parse_omit("⚡ Bash") is None


# ── 2. 短钥匙 ──────────────────────────────────────────────────────

def test_short_tu_uses_tail_not_head():
    assert VTX_A[:12] == VTX_B[:12]                             # 原来的前 12 位：撞
    assert SF.short_tu(VTX_A) != SF.short_tu(VTX_B)
    assert SF.short_tu(VTX_A) == "SGm3siYVuQ4p1mKPYT"[-12:]
    assert SF.short_tu("") == "" and SF.short_tu(None) == ""


# ── 3. 派活那一行的下标 ─────────────────────────────────────────────

def test_spawns_index_matches_format_step():
    d = _a({"type": "text", "text": "分两路查"},
           {"type": "text", "text": "   "},                     # 空白段不出行，也不占下标
           _tool("Bash", {"command": "ls"}, "t1"),
           _tool("Agent", {"description": "查导航", "run_in_background": True,
                           "subagent_type": "general-purpose"}, VTX_A),
           _tool("Agent", {"description": "查协议"}, VTX_B))
    lines = SF.format_step(d)
    sp = SF.spawns_in(d)
    assert [s["sub"] for s in sp] == [SF.short_tu(VTX_A), SF.short_tu(VTX_B)]
    for s in sp:
        assert lines[s["i"]].startswith("🤖 Agent: ")
    assert sp[0]["desc"] == "查导航" and sp[0]["bg"] is True and sp[0]["kind"] == "general-purpose"
    assert sp[1]["bg"] is False
    assert SF.spawns_in(_res("x")) == []


def test_is_tool_line():
    assert SF.is_tool_line("⚡ Bash: `ls`")
    assert not SF.is_tool_line("   ↳ ok")
    assert not SF.is_tool_line("💬 好")
    assert not SF.is_tool_line(SF.omit_marker(3))


# ── 4. cc.turn.steps ───────────────────────────────────────────────

def test_store_sequence_and_paging_roundtrip():
    st = TS.TurnStepStore()
    st.begin("L1", task="查一下", started=100.0, worker="CC", model="Opus 5.5")
    all_lines, all_subs = [], []
    for i in range(300):
        sub = "subA" if i % 3 == 0 else ""
        line = f"⚡ Bash: `echo {i} {'长' * 120}`"
        n = st.append("L1", [line], sub)
        assert n == i                                           # 序号连续
        all_lines.append(line)
        all_subs.append(sub)
    st.spawn("L1", [{"sub": "subA", "desc": "查导航", "bg": True, "kind": "gp", "par": "", "n": 0}])
    got, subs, since, pages = [], [], 0, 0
    while True:
        p = st.page("L1", since)
        assert len(json.dumps(p, ensure_ascii=False, separators=(",", ":")).encode()) <= TS.STEPS_BYTES_BUDGET
        if since == 0:
            assert p["spawns"][0]["sub"] == "subA" and p["spawns"][0]["at"] == 0
            assert p["task"] == "查一下" and p["worker"] == "CC" and p["status"] == "running"
        else:
            assert "spawns" not in p
        got += p["steps"]
        subs += p["subs"]
        pages += 1
        if not p["more"]:
            break
        since = p["next"]
    assert pages > 1
    assert got == all_lines and subs == all_subs                 # 拼回来一字不差


def test_store_no_subs_key_when_all_main_and_fields_omitted():
    st = TS.TurnStepStore()
    st.begin("L2")
    st.append("L2", ["⚡ Bash: `ls`", "   ↳ a"])
    p = st.page("L2")
    assert "subs" not in p and "spawns" not in p
    assert "ctx_pct" not in p and "model" not in p              # 缺省不发
    st.finish("L2", status="interrupted", duration=3.5, ctx_pct=74, turn_no=40, model="Opus 5.5")
    p = st.page("L2")
    assert (p["status"], p["duration"], p["ctx_pct"], p["turn_no"], p["model"]) == \
        ("interrupted", 3.5, 74, 40, "Opus 5.5")
    assert st.page("nope") is None
    assert st.append("nope", ["x"]) == -1


def test_store_evicts_oldest_turn():
    st = TS.TurnStepStore(max_turns=3)
    for i in range(5):
        st.begin(f"L{i}")
    assert not st.has("L0") and not st.has("L1") and st.has("L4")


def test_store_mem_cap_inserts_omit_and_maps_spawn_index(monkeypatch):
    monkeypatch.setattr(TS, "MEM_HEAD", 3)
    st = TS.TurnStepStore()
    st.begin("L")
    t = st._turns["L"]
    from collections import deque
    t.tail = deque(maxlen=4)
    for i in range(10):
        st.append("L", [str(i)])
    st.spawn("L", [{"sub": "a", "n": 1}, {"sub": "b", "n": 5}, {"sub": "c", "n": 8}])
    p = st.page("L")
    assert p["steps"] == ["0", "1", "2", "⋯ 省略 3 行 ⋯", "6", "7", "8", "9"] and p["omitted"] == 3
    at = {s["sub"]: s["at"] for s in p["spawns"]}
    assert at == {"a": 1, "b": None, "c": 6}                     # 落在省掉那段的给 None


def test_store_db_fallback():
    st = TS.TurnStepStore()
    calls = []

    def loader(log_id):
        calls.append(log_id)
        if log_id != "DB1":
            return None
        return {"steps": ["⚡ Bash: `ls`", "   ↳ ok", 3], "status": "done", "duration_seconds": 12.5,
                "worker_type": "ClaudeCodeWorker", "user": "老问题", "ctx_pct": 61, "turn_no": 41,
                "model": "Opus 5.5"}
    st.loader = loader
    assert st.page("DB1") is None
    assert st.load_from_db("DB1") is True
    p = st.page("DB1")
    assert p["src"] == "db" and p["steps"] == ["⚡ Bash: `ls`", "   ↳ ok"]    # 非字符串丢掉
    assert p["worker"] == "CC" and p["task"] == "老问题" and p["duration"] == 12.5
    assert "subs" not in p
    assert st.load_from_db("NOPE") is False

    def boom(_):
        raise RuntimeError("firestore down")
    st.loader = boom
    assert st.load_from_db("X") is False                         # 异常不冒出来


class _Room:
    def __init__(self):
        self.fns = {}
        self.local_participant = self

    def register_rpc_method(self, name, fn):
        self.fns[name] = fn


def test_rpc_handler_mem_db_and_errors(monkeypatch):
    st = TS.TurnStepStore()
    monkeypatch.setattr(TS, "_store", st)
    st.begin("MEM")
    st.append("MEM", ["⚡ Bash: `ls`"])
    st.loader = lambda lid: {"steps": ["📖 Read: `a`"], "status": "done"} if lid == "DB" else None
    room = _Room()
    TS.register_turn_steps_rpc(room)
    fn = room.fns["cc.turn.steps"]

    def call(payload):
        return json.loads(asyncio.run(fn(types.SimpleNamespace(payload=payload, caller_identity="app"))))
    r = call('{"log":"MEM"}')
    assert r["ok"] and r["src"] == "mem" and r["steps"] == ["⚡ Bash: `ls`"]
    r = call('{"log":"DB"}')
    assert r["ok"] and r["src"] == "db" and r["steps"] == ["📖 Read: `a`"]
    assert call('{"log":"NOPE"}') == {"ok": False, "log": "NOPE", "error": "not_found"}
    assert call("{}")["error"] == "bad_request"
    assert call("not json")["error"] == "bad_request"


def test_pure_user_text_strips_channel_tags():
    # 2026-12-14 飞书语音那一轮的原文（jarvis logs/BRAFeLZOAZ8kI5YLgohc）
    raw = "[channel: voice]\n[当前时间: 2026-12-14 11:34 HKT]\n[from: 飞书私聊]\n启动两个sub agent 试试"
    assert SF.pure_user_text(raw) == "启动两个sub agent 试试"
    # App 转进来的：两层标记
    raw2 = ("[from: 飞书私聊]\n[channel: voice]\n[当前时间: 2026-12-14 11:27 HKT]\n"
            "[from: CloseCrab App · 按住说话]\nHello hello hello.")
    assert SF.pure_user_text(raw2) == "Hello hello hello."
    assert SF.pure_user_text("") == "" and SF.pure_user_text(None) == ""
    assert SF.pure_user_text("[Attached image: a.jpg]") == "[Attached image: a.jpg]"   # 别的方括号不动


def test_store_db_fallback_task_without_tags():
    st = TS.TurnStepStore()
    st.loader = lambda lid: {"steps": ["⚡ Bash: `ls`"], "status": "done",
                             "user": "[channel: voice]\n[当前时间: 2026-12-14 11:34 HKT]\n[from: 飞书私聊]\n启动两个sub agent 试试"}
    assert st.load_from_db("DB2") is True
    assert st.page("DB2")["task"] == "启动两个sub agent 试试"


class _Loop:
    def __init__(self):
        self.sent = []

    def is_closed(self):
        return False

    def call_soon_threadsafe(self, fn, text):
        self.sent.append(json.loads(text))


def test_publish_state_new_turn_not_throttled(monkeypatch):
    """上一轮刚收尾、下一轮紧接着开始：新一轮第一份快照（换了 log）不许被 0.5 秒限频吞掉。"""
    from closecrab.app import status as app_status
    from closecrab.livekit import state as lk_state
    loop = _Loop()
    monkeypatch.setattr(lk_state, "_connected", True)
    monkeypatch.setattr(lk_state, "_loop", loop)
    monkeypatch.setattr(app_status, "_last_state_json", None)
    monkeypatch.setattr(app_status, "_last_state_at", 0.0)
    monkeypatch.setattr(app_status, "_last_state_log", None)
    app_status.publish_agent_state({"on": True, "log": "A", "task": "上一句", "act": "x"})
    app_status.publish_agent_state({"on": True, "log": "A", "task": "上一句", "act": "y"})    # 同一轮中间态：限频拦掉
    app_status.publish_agent_state({"on": False, "log": "A", "task": "上一句"})              # 收尾：照发
    app_status.publish_agent_state({"on": True, "log": "B", "task": "这一句"})               # 换轮：照发
    app_status.publish_agent_state({"on": True, "log": "B", "task": "这一句", "act": "z"})   # 同一轮中间态：拦
    assert [(p["log"], p["on"], p.get("act")) for p in loop.sent] == [
        ("A", True, "x"), ("A", False, None), ("B", True, None)]
    assert loop.sent[-1]["task"] == "这一句"


# ── 5. 状态机 ──────────────────────────────────────────────────────

def test_agent_state_pairs_by_tool_use_id_and_new_fields():
    s = AgentState()
    s.begin_turn(now=0, task="查")
    s.log = "L1"
    s.on_event(_a(_tool("Agent", {"description": "查导航", "run_in_background": True}, VTX_A)), now=1)
    s.on_event(_a(_tool("Agent", {"description": "查协议"}, VTX_B)), now=1)
    # 后台 Bash 的 task_started 带的是它自己那条 Bash 的 id —— 不能抢走 Agent 的配对
    s.on_event({"type": "system", "subtype": "task_started", "task_id": "bash1",
                "tool_use_id": "toolu_bashxxxxxxxxxx"}, now=2)
    # 两个子 agent 的 task_started 倒着到：对 id 不对顺序
    s.on_event({"type": "system", "subtype": "task_started", "task_id": "tB", "tool_use_id": VTX_B,
                "subagent_type": "general-purpose", "is_backgrounded": False}, now=2)
    s.on_event({"type": "system", "subtype": "task_started", "task_id": "tA", "tool_use_id": VTX_A,
                "subagent_type": "general-purpose", "is_backgrounded": True}, now=2)
    s.on_event(_a(_tool("Grep", {"pattern": "Nav"}, "g1"), parent=VTX_A), now=3)
    s.on_event(_a(_tool("Read", {"file_path": "/x/CCRootView.swift"}, "r1"), parent=VTX_A), now=4)
    # 孙 agent：子 agent A 又派一个
    s.on_event(_a(_tool("Agent", {"description": "查 Mac"}, "toolu_vrtx_01GRANDCHILDxyz"), parent=VTX_A), now=5)
    s.on_event({"type": "system", "subtype": "task_started", "task_id": "tG",
                "tool_use_id": "toolu_vrtx_01GRANDCHILDxyz", "subagent_type": "general-purpose"}, now=5)
    s.on_event({"type": "system", "subtype": "task_progress", "task_id": "tB",
                "usage": {"tool_uses": 7}}, now=6)
    snap = s.snapshot(now=7)
    assert snap["log"] == "L1"
    by = {t["id"]: t for t in snap["tasks"]}
    a, b, g = by["tA"], by["tB"], by["tG"]
    assert a["what"] == "查导航" and a["tu"] == SF.short_tu(VTX_A) and a["bg"] is True
    assert a["n"] == 3                                            # Grep ＋ Read ＋ 派孙 agent
    assert a["last"].startswith("🤖 Agent: 查 Mac")
    assert b["what"] == "查协议" and b["bg"] is False and b["n"] == 7    # task_progress 校准
    assert g["what"] == "查 Mac" and g["par"] == SF.short_tu(VTX_A)
    assert by["bash1"]["sub"] is False and by["bash1"]["what"] == ""
    assert snap["unlinked"] == 0


def test_agent_state_old_cli_without_id_falls_back_to_order():
    s = AgentState()
    s.begin_turn(now=0)
    s.on_event(_a(_tool("Agent", {"description": "老路"}, VTX_A)), now=1)
    s.on_event({"type": "system", "subtype": "task_started", "task_id": "t1",
                "subagent_type": "general-purpose"}, now=2)
    s.on_event(_a(_tool("Bash", {"command": "ls"}, "b"), parent=VTX_A), now=3)
    t = s.snapshot(now=4)["tasks"][0]
    assert t["what"] == "老路" and t["tu"] == SF.short_tu(VTX_A) and t["n"] == 1


# ── 6. BotCore 一轮 ────────────────────────────────────────────────

class _VC:
    """假 Voice Client：记 publish_step / publish_state / say。"""

    def __init__(self):
        self.steps, self.states, self.hints, self.status = [], [], [], []

    def publish_step(self, p):
        self.steps.append(p)

    def publish_state(self, s):
        self.states.append(s)

    def publish_status(self, s):
        self.status.append(s)

    def say(self, text, fid="", backend=""):
        self.hints.append(text)
        return True

    def say_route(self, text, fid="", backend="", *, turn_log=None, display=None):
        self.routed = getattr(self, "routed", []) + [(text, fid, turn_log)]
        return ""

    def hint_allowed(self):
        return True, ""

    def live_listeners(self):
        return {"livekit": False}

    def interrupt(self, *a, **k):
        pass


class _Doc:
    def __init__(self, store, path):
        self.store, self.path, self.id = store, path, path.rsplit("/", 1)[-1]

    def collection(self, name):
        return _Coll(self.store, f"{self.path}/{name}")

    def set(self, data, merge=False):
        self.store.setdefault(self.path, {}).update(data)

    def update(self, data):
        self.store.setdefault(self.path, {}).update(data)


class _Coll:
    _n = 0

    def __init__(self, store, path):
        self.store, self.path = store, path

    def document(self, name=None):
        if name is None:
            _Coll._n += 1
            name = f"LOG{_Coll._n}"
        return _Doc(self.store, f"{self.path}/{name}")


class _DB:
    def __init__(self):
        self.data = {}

    def collection(self, name):
        return _Coll(self.data, name)


def _turn(events, *, speech="voice", interrupt=False, db=None, reply="[casually] 完事", usage=None, after=None):
    from closecrab.core.auth import Auth
    from closecrab.bot.botcore import BotCore
    from closecrab.core.session import SessionManager
    from closecrab.core.types import UnifiedMessage
    from closecrab.channels.base import Channel
    from _livekit_harness import install_voice_client

    class Rec(Channel):
        async def start(self): pass
        async def stop(self): pass
        async def send_message(self, target, text): pass
        async def send_to_user(self, user_key, text): pass

    tui = []

    class W:
        session_id = "s"
        _usage = {}
        is_busy = True

        def is_alive(self):
            return True

        def get_context_usage(self):
            return usage

        async def send(self, content, on_step=None, **kw):
            for d in events:
                await on_step(d)
            if interrupt:
                await core.interrupt_worker("u" * 30)
                return ""
            return reply

        async def interrupt(self):
            pass

    vc = _VC()

    async def go():
        nonlocal core
        core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()), db=db,
                       bot_name="jarvis", backbone_model="claude-opus-5-5")
        await core.on_channel_ready(Rec())
        w = W()
        core._workers["u" * 30] = w

        async def _w(uk):
            return w
        core._get_or_create_worker = _w
        core._save_active_sessions = lambda: None
        md = {"speech": speech} if speech else {}

        async def _tui(lines):
            tui.append(lines)
        md["on_tui_step"] = _tui

        async def _r(t):
            pass
        msg = UnifiedMessage(channel_type="feishu", user_id="u" * 30,
                             content="[channel: voice]\n帮我查一下这个很长很长很长很长很长很长的东西",
                             reply=_r, metadata=md)
        out = await core.handle_message(msg)
        if after:
            await after(core, msg)
        return out
    core = None
    restore = install_voice_client(vc)
    try:
        result = asyncio.run(go())
    finally:
        restore()
    return vc, tui, result


EVENTS = [
    _a(_tool("Bash", {"command": "ls"}, "b1")),
    _res("a.txt"),
    _a({"type": "text", "text": "派两个"},
       _tool("Agent", {"description": "查导航", "run_in_background": True}, VTX_A),
       _tool("Agent", {"description": "查协议"}, VTX_B)),
    {"type": "system", "subtype": "task_started", "task_id": "tA", "tool_use_id": VTX_A,
     "subagent_type": "general-purpose", "is_backgrounded": True},
    _a(_tool("Grep", {"pattern": "Nav"}, "g1"), parent=VTX_A),
    _res("CCRootView.swift:608", parent=VTX_A),
    _a(_tool("Read", {"file_path": "/x/y.swift"}, "r1"), parent=VTX_B),
    _a(_tool("Edit", {"file_path": "/x/z.swift", "old_string": "a", "new_string": "b"}, "e1")),
]


def test_botcore_step_packets_log_sequence_spawn_and_voice_filter():
    vc, tui, _ = _turn(EVENTS)
    logs = {p["log"] for p in vc.steps}
    assert len(logs) == 1
    log_id = logs.pop()
    assert log_id.startswith("mem-")                              # 没开库也有 id
    assert all(s.get("log") == log_id for s in vc.states)         # 快照带同一个 log
    # 序号连续、不重不漏
    expect = 0
    flat = []
    for p in vc.steps:
        assert p["n"] == expect
        expect += len(p["lines"])
        flat += [(ln, p["sub"]) for ln in p["lines"]]
    # 子 agent 的步骤带后 12 位
    assert ("🔍 Grep: /Nav/", SF.short_tu(VTX_A)) in flat
    assert ("📖 Read: `/x/y.swift`", SF.short_tu(VTX_B)) in flat
    # 派活那包带 spawn，n 指向那一行
    sp = [s for p in vc.steps for s in p.get("spawn", [])]
    assert [s["sub"] for s in sp] == [SF.short_tu(VTX_A), SF.short_tu(VTX_B)]
    for s in sp:
        assert flat[s["n"]][0].startswith("🤖 Agent: ") and s["par"] == ""
    assert sp[0]["bg"] is True and sp[0]["desc"] == "查导航"
    # 状态快照里 tasks 带 tu / bg
    last_tasks = [s for s in vc.states if s.get("tasks")][-1]["tasks"]
    assert last_tasks[0]["tu"] == SF.short_tu(VTX_A) and last_tasks[0]["bg"] is True
    # 语音：只播主 agent 的（Bash、Agent、Edit + 开场白），子 agent 的 Grep / Read 不播
    from closecrab.bot.tool_voice_phrases import pick_tool_voice_phrase
    sub_phrases = {pick_tool_voice_phrase("Grep"), pick_tool_voice_phrase("Read")} - \
        {pick_tool_voice_phrase("Bash"), pick_tool_voice_phrase("Agent"), pick_tool_voice_phrase("Edit")}
    assert not (set(vc.hints) & sub_phrases), vc.hints
    assert len(vc.hints) >= 1
    # 内存那份能被 RPC 读到，带 subs / spawns，状态 done
    p = TS.get_store().page(log_id)
    assert p["status"] == "done" and p["steps"] == [x[0] for x in flat]
    assert p["subs"] == [x[1] for x in flat]
    assert {s["sub"] for s in p["spawns"]} == {SF.short_tu(VTX_A), SF.short_tu(VTX_B)}
    assert tui and tui[-1] == [x[0] for x in flat]


def test_botcore_sub_agent_tools_never_voice_even_when_only_sub():
    events = [_a(_tool("Grep", {"pattern": "x"}, "g"), parent=VTX_A),
              _a(_tool("Read", {"file_path": "/a"}, "r"), parent=VTX_A),
              _a({"type": "text", "text": "[casually] 子 agent 说的话"},
                 _tool("Bash", {"command": "ls"}, "b"), parent=VTX_A)]
    vc, _, _ = _turn(events)
    assert vc.hints == []


def test_botcore_finalize_writes_fields_cap_and_interrupted():
    db = _DB()
    many = [_a(_tool("Bash", {"command": f"echo {i}"}, f"b{i}")) for i in range(260)]
    usage = {"usage_pct": 73.6, "turns": 40, "session_model": "claude-opus-5-5[1m]"}
    vc, tui, _ = _turn(many, speech=None, db=db, usage=usage)
    docs = [v for k, v in db.data.items() if "/logs/" in k]
    assert len(docs) == 1
    d = docs[0]
    assert d["status"] == "done"
    assert len(d["steps"]) == 201 and SF.parse_omit(d["steps"][50]) == 60
    assert d["steps"][-1] == "⚡ Bash: `echo 259`"                 # 尾巴（结论那段）留下来了
    assert (d["ctx_pct"], d["turn_no"], d["model"], d["worker"]) == (74, 40, "Opus 5.5", "CC")
    assert len(tui[-1]) == 201 and tui[-1][-20:] == [f"⚡ Bash: `echo {i}`" for i in range(240, 260)]
    # 快照里的 log 就是 Firestore 文档 id
    log_id = vc.steps[0]["log"]
    assert any(k.endswith("/logs/" + log_id) for k in db.data)

    db2 = _DB()
    _, _, result = _turn(EVENTS[:2], speech=None, db=db2, interrupt=True)
    d2 = [v for k, v in db2.data.items() if "/logs/" in k][0]
    assert result == "" and d2["status"] == "interrupted"


def test_botcore_no_usage_omits_fields():
    db = _DB()
    _turn(EVENTS[:2], speech=None, db=db, usage=None)
    d = [v for k, v in db.data.items() if "/logs/" in k][0]
    assert "ctx_pct" not in d and "turn_no" not in d
    assert d["model"] == "Opus 5.5"                               # 退回 backbone_model


# ── 7. 后台子 agent 在派它的那一轮结束后的步骤（2026-12-14 13:53 Chris：「都不再显示每一个 Agent 的详细步骤」）──
#
# 真实样本：12:11 那一轮（AYAVzto3ds4dqaRy3sQo）派出后台助手「步骤区改成终端风格」，一轮 40 秒就结束了，
# 后台助手接着跑了 12 分钟（04:12:27 → 04:24:21 UTC），这 12 分钟一行步骤都没记 —— worker 两轮之间
# 收到的事件进 `_handle_background_event`，原来只认 task-notification 和 result，子 agent 的全丢。
# App 里点那个子助手只看得到头 6 行（`cc.turn.steps: AYAV… → 9 行`，13:43 再拉还是 9 行）。

BG = "toolu_vrtx_01DR3qz7eNXCnFSFuAtoZd1s"          # 那次后台助手的真实调用 id
AYAV = [                                             # 那一轮实际记下的 9 行（Firestore steps 原样）对应的事件
    _a(_tool("Read", {"file_path": "/tmp/feishu_bb6fkg9t.jpg"}, "r0")),
    _res("[image]"),
    _a(_tool("Agent", {"description": "步骤区改成终端风格", "run_in_background": True}, BG)),
    {"type": "system", "subtype": "task_started", "task_id": "tBG", "tool_use_id": BG,
     "subagent_type": "general-purpose", "is_backgrounded": True},
    _a(_tool("Bash", {"command": "cd ~/agent-starter-swift && git log --oneline -5"}, "s1"), parent=BG),
    _res("deb124c 步骤详情页：修「任务」串轮；视觉改成浅色分组＋系统 inspector", parent=BG),
    _a({"type": "text", "text": "Now find CCTurnSteps (the pure logic) and its tests."}, parent=BG),
]
# 一轮结束之后后台助手接着干的（原来全丢）
AFTER = [
    _a(_tool("Read", {"file_path": "/home/alice/agent-starter-swift/VoiceAgent/CloseCrab/CCTurnSteps.swift"}, "s2"),
       parent=BG),
    _res("1\timport Foundation", parent=BG),
    _a(_tool("Write", {"file_path": "/home/alice/agent-starter-swift/VoiceAgent/CloseCrab/CCTermLines.swift"}, "s3"),
       parent=BG),
    _res("File created successfully", parent=BG),
]


def _flat(vc, log_id):
    return [(ln, p["sub"]) for p in vc.steps if p["log"] == log_id for ln in p["lines"]]


def test_store_owner_of_newest_turn_first():
    st = TS.TurnStepStore()
    st.begin("L1")
    st.spawn("L1", [{"sub": "aaa", "n": 0}])
    st.begin("L2")
    assert st.owner_of("aaa") == "L1" and st.owner_of("zzz") is None and st.owner_of("") is None
    st.spawn("L2", [{"sub": "aaa", "n": 0}])                 # 同一个钥匙又出现在新一轮：认新的
    assert st.owner_of("aaa") == "L2"


def test_bg_sub_steps_after_turn_end_go_to_spawning_turn():
    sub = SF.short_tu(BG)

    async def after(core, msg):
        for d in AFTER:
            core._on_idle_sub_event(d)
        core._on_idle_sub_event({"type": "result", "result": "x"})          # 不是子 agent 的不记
        core._on_idle_sub_event(_a(_tool("Bash", {"command": "ls"}, "m")))  # 主 agent 的（没有 parent）不记
    vc, _, _ = _turn(AYAV, after=after)
    log_id = vc.steps[0]["log"]
    # 序号接着那一轮往下走，不重不漏
    expect = 0
    for p in vc.steps:
        assert p["log"] == log_id and p["n"] == expect
        expect += len(p["lines"])
    flat = _flat(vc, log_id)
    late = [ln for ln, s in flat[-4:] if s == sub]
    assert late == ["📖 Read: `/home/alice/agent-starter-swift/VoiceAgent/CloseCrab/CCTurnSteps.swift`",
                    "   ↳ 1\timport Foundation",
                    "✏️ Write: `/home/alice/agent-starter-swift/VoiceAgent/CloseCrab/CCTermLines.swift`",
                    "   ↳ File created successfully"], flat
    # RPC 拉那一轮（App 一轮结束、或者点进历史轮次时拉的）：后来的步骤在里面、记在那个子 agent 名下
    p = TS.get_store().page(log_id)
    sub_rows = [ln for ln, s in zip(p["steps"], p["subs"]) if s == sub]
    assert len(sub_rows) == 7 and sub_rows[-1] == "   ↳ File created successfully"
    assert p["steps"] == [x[0] for x in flat]


def test_bg_sub_steps_in_later_turn_go_back_to_spawning_turn():
    sub = SF.short_tu(BG)
    second = {}

    async def after(core, msg):
        # 下一轮：主 agent 自己干一件事，中间夹着上一轮那个后台助手的步骤
        events = [_a(_tool("Bash", {"command": "date"}, "m1")), _res("Mon Dec 14"), *AFTER[:2]]

        class W2:
            session_id = "s"
            _usage = {}
            is_busy = True

            def is_alive(self):
                return True

            def get_context_usage(self):
                return None

            async def send(self, content, on_step=None, **kw):
                for d in events:
                    await on_step(d)
                return "好"

            async def interrupt(self):
                pass
        w2 = W2()

        async def _w(uk):
            return w2
        core._get_or_create_worker = _w
        core._workers[msg.user_id] = w2
        second["n_before"] = len(vc_ref[0].steps)
        await core.handle_message(msg)

    vc_ref = [None]
    import test_turn_steps as me
    orig = me._VC

    class VC2(orig):
        def __init__(self):
            super().__init__()
            vc_ref[0] = self
    me._VC = VC2
    try:
        vc, _, _ = _turn(AYAV, after=after)
    finally:
        me._VC = orig
    logs = list(dict.fromkeys(p["log"] for p in vc.steps))
    first, new = logs[0], [x for x in logs if x != logs[0]]
    assert len(new) == 1
    new = new[0]
    # 新一轮里只有主 agent 自己的两行；后台助手那两行记回派它的那一轮
    assert _flat(vc, new) == [("⚡ Bash: `date`", ""), ("   ↳ Mon Dec 14", "")]
    assert [ln for ln, s in _flat(vc, first) if s == sub][-2:] == [
        "📖 Read: `/home/alice/agent-starter-swift/VoiceAgent/CloseCrab/CCTurnSteps.swift`",
        "   ↳ 1\timport Foundation"]
    # 两轮各自的序号都连续
    for lg in (first, new):
        expect = 0
        for p in vc.steps:
            if p["log"] == lg:
                assert p["n"] == expect
                expect += len(p["lines"])
    pnew = TS.get_store().page(new)
    assert pnew["steps"] == ["⚡ Bash: `date`", "   ↳ Mon Dec 14"] and "subs" not in pnew


def test_worker_idle_sub_events_go_to_step_callback():
    from closecrab.workers.claude_code import ClaudeCodeWorker
    w = ClaudeCodeWorker.__new__(ClaudeCodeWorker)
    w._bg_result_callback = None
    w._saw_bg_task_notification = False
    got = []
    w.set_bg_step_callback(got.append)
    for d in AFTER:
        w._handle_background_event(d)
    prog = {"type": "system", "subtype": "task_progress", "task_id": "tBG", "usage": {"tool_uses": 3}}
    w._handle_background_event(prog)                                          # 任务生命周期：也交给回调（12-14 晚）
    w._handle_background_event({"type": "system", "subtype": "init"})          # 别的系统事件：不归它
    w._handle_background_event(_a(_tool("Bash", {"command": "ls"}, "m")))     # 主 agent：不归它
    assert got == AFTER + [prog]
    # 没装回调（别的调用方）照旧丢掉、不抛
    w2 = ClaudeCodeWorker.__new__(ClaudeCodeWorker)
    w2._bg_result_callback = None
    w2._saw_bg_task_notification = False
    w2._bg_step_callback = None
    w2._handle_background_event(AFTER[0])


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))


# ── 8. 后台子 agent 跑完，App 卡片要从「后台继续中」变「完成」（2026-12-14 晚 Chris 截图）──
#
# 06:35 那一轮（YwlqEB1b…）派了甲乙丙三个后台子助手，06:35:57 这一轮就结束了；06:36:16–47 三个都跑完、
# 汇报也发了，App 卡片却一直是「后台继续中 · 1 步 · 10秒」：结束时那份快照把它们标成 unknown、
# 步数冻在 1，两轮之间 CLI 发的 `task_notification` 被 worker 丢掉，快照再没变过。

def test_bg_sub_completion_after_turn_end_republishes_state():
    import asyncio as _aio

    async def after(core, msg):
        n_before = len(vc_ref[0].states)
        last = vc_ref[0].states[-1]
        assert last["on"] is False and last["tasks"][0]["st"] == "running", "后台的结束时不标 unknown"
        assert last["tasks"][0]["n"] == 1
        for d in AFTER:
            core._on_idle_sub_event(d)
        core._on_idle_sub_event({"type": "system", "subtype": "task_notification", "task_id": "tBG",
                                 "tool_use_id": BG, "status": "completed", "summary": "改好了"})
        core._on_idle_sub_event({"type": "result", "result": "后台助手改好了"})   # 两轮之间那段主 agent：不碰
        await _aio.sleep(0)
        new_states = vc_ref[0].states[n_before:]
        assert new_states, "两轮之间状态变了要重发"
        fin = new_states[-1]
        t = fin["tasks"][0]
        assert fin["on"] is False and fin["log"] == last["log"], "还是那一轮的快照"
        assert t["st"] == "completed" and t["sum"] == "改好了"
        assert t["n"] == 3, "步数跟着两轮之间的工具调用涨"
        second["ok"] = True

    second = {}
    vc_ref = [None]
    import test_turn_steps as me
    orig = me._VC

    class VC2(orig):
        def __init__(self):
            super().__init__()
            vc_ref[0] = self
    me._VC = VC2
    try:
        _turn(AYAV, after=after)
    finally:
        me._VC = orig
    assert second.get("ok")
