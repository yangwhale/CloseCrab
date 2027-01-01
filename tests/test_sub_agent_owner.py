#!/usr/bin/env python3
"""子 agent 只算在派它的那一轮、或者 SendMessage 恢复它的那一轮（2026-12-14）。

起因（Chris 12-14 16:13 截图）：16:11 那一轮 jarvis 只派了一个子助手「用户消息支持选中复制」，
回复下面角标 1，点开步骤页却是「2 个子助手 · 2 在跑」，多出一个「1 查第二批回复卡住和图…」——
那是 16:04 那一轮派出的（`toolu_vrtx_01FVtNGqbjYmiqw9zBEMiiJT`，agentId `ade650ce790b720ea`），
16:06 jarvis 重启，重启报到那一轮（RQhNUpCp7j16icIuqaEZ）用 SendMessage 把它恢复了。

服务端两处错（bot.log 08:07:29「后台子 agent iqw9zBEMiiJT 两轮之间的步骤 → 找不到派它的那一轮，不记」）：
  1. 重启后内存里没有它是谁派的。`_record_sub_step` 找不到就**退回正在跑的那一轮**：16:11 那一轮
     （aY8oDviY8BYHjMkRoNI4）跑着时它的步骤全记了进去，App 给这些「不知道谁派的」行补了一张卡片、一个 tab；
     角标只数 spawns，所以是 1。
  2. SendMessage 恢复时 CLI 发的 `task_started` 带的是 **SendMessage 那次调用的 id**，它的步骤带的却是
     **原来那个 Agent 调用的 id**（拿真 CLI 实测：task_id 不变、tool_use_id 换成 SendMessage 的、
     恢复后子 agent 的 parent_tool_use_id 还是原来的）——快照里的 `tu` 跟步骤、角标对不上。

跑法：`python3 -m pytest -q test_sub_agent_owner.py`
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.core import step_format as SF  # noqa: E402
from closecrab.core import turn_steps as TS  # noqa: E402
from closecrab.core.agent_state import AgentState  # noqa: E402
from test_turn_steps import _a, _res, _tool, _turn  # noqa: E402

ORIG = "toolu_vrtx_01FVtNGqbjYmiqw9zBEMiiJT"       # 16:05:20 那一轮派我的 Agent 调用
AGENT = "ade650ce790b720ea"                         # 我的 agentId（task_started.task_id）
SEND = "toolu_vrtx_01Qp6R5PEfH7kucmhFb46RQC"        # 16:06:41 重启报到那一轮的 SendMessage
NEW = "toolu_vrtx_01Kq7wVhZ3bGtNmXabtXrzsUA"        # 16:12:12 那一轮派的「用户消息支持选中复制」
NEW_AGENT = "a5be0c11d2f3e4a77"
DESC = "查第二批回复卡住和图标缺失"

#: 会话记录里那一行（原样的结构，正文截短）
TRANSCRIPT_LINE = {
    "type": "user", "isSidechain": False, "timestamp": "2026-12-14T08:05:20.287Z",
    "message": {"role": "user", "content": [{
        "tool_use_id": ORIG, "type": "tool_result",
        "content": [{"type": "text", "text":
                     "Async agent launched successfully. (This tool result is internal metadata — never quote "
                     "or paste any part of it, including the agentId below, into a user-facing reply.)\n"
                     f"agentId: {AGENT} (internal ID - do not mention to user. Use SendMessage with to: "
                     f"'{AGENT}', summary: '<5-10 word recap>' to continue this agent.)"}]}]},
}


def _started(task_id, tu, desc, kind="general-purpose"):
    d = {"type": "system", "subtype": "task_started", "task_id": task_id, "tool_use_id": tu,
         "description": desc, "is_backgrounded": True, "spawn_depth": 1, "task_type": "local_agent"}
    if kind:
        d["subagent_type"] = kind
    return d


def _bash(cmd, tid, parent=None):
    return _a(_tool("Bash", {"command": cmd}, tid), parent=parent)


@pytest.fixture
def fresh_store(monkeypatch):
    """进程刚起来（重启后）：内存那份是空的。"""
    st = TS.TurnStepStore()
    monkeypatch.setattr(TS, "_store", st)
    return st


@pytest.fixture
def transcript(monkeypatch):
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps({"type": "queue-operation", "operation": "enqueue"}) + "\n")
        f.write(json.dumps(TRANSCRIPT_LINE, ensure_ascii=False) + "\n")
    from closecrab.bot.botcore import BotCore
    monkeypatch.setattr(BotCore, "_transcript_agent_lookup",
                        lambda self, w: (lambda aid: TS.agent_tool_use_from_transcript(path, aid)))
    yield path
    os.unlink(path)


def _logs(vc):
    return list(dict.fromkeys(p["log"] for p in vc.steps))


def _subs_in(page):
    return set(page.get("subs") or [""] * len(page["steps"]))


# ── 1. 16:06 重启报到那一轮 SendMessage 恢复我 → 16:11 那一轮派新的 ─────────────

RESUME_TURN = [
    _a(_tool("SendMessage", {"to": AGENT, "message": "bot 刚才又重启了一次（16:06 HKT），把你打断了。"}, SEND)),
    _started(AGENT, SEND, DESC),
    _res('{"success":true,"message":"Resuming agent ade650c","resumedAgentId":"ade650ce790b720ea"}'),
    _bash("cd ~/CloseCrab && git status --short", "toolu_s1", parent=ORIG),
    _res(" M closecrab/workers/claude_code.py", parent=ORIG),
]

TURN_1611 = [
    _a({"type": "text", "text": "你说得对，自己发的消息也应该能选中、能复制。"},
       _tool("Agent", {"description": "用户消息支持选中复制", "run_in_background": True,
                       "subagent_type": "general-purpose"}, NEW)),
    _started(NEW_AGENT, NEW, "用户消息支持选中复制"),
    _res("Async agent launched successfully."),
    # 16:11 这一轮跑着时，我（16:04 派、16:06 恢复）还在干活
    _bash("cd ~/CloseCrab && sed -n 900,1120p closecrab/workers/claude_code.py", "toolu_s2", parent=ORIG),
    _res("async with self._lock:", parent=ORIG),
    _bash("cd ~/agent-starter-swift && git status --short", "toolu_n1", parent=NEW),
]


def test_1606_resume_then_1611_new_turn_counts_only_its_own(fresh_store, transcript):
    vc1, _, _ = _turn(RESUME_TURN)
    vc2, _, _ = _turn(TURN_1611)
    (resume_log,) = _logs(vc1)
    log_1611 = vc2.steps[0]["log"]
    # 16:11 那一轮期间的实时包：它自己的，加上记回恢复我那一轮的我的步骤
    assert set(_logs(vc2)) == {log_1611, resume_log}
    me, new = SF.short_tu(ORIG), SF.short_tu(NEW)

    # 恢复我的那一轮认领了我（重启后派我的那一轮不在内存里）
    assert fresh_store.owner_of(me) == resume_log
    p1 = fresh_store.page(resume_log)
    assert [s["sub"] for s in p1["spawns"]] == [me]
    assert p1["spawns"][0]["desc"] == DESC and p1["spawns"][0]["bg"] is True
    assert me in _subs_in(p1)
    # 快照里我的钥匙是原来那个 Agent 调用（跟步骤、角标同一把），不是 SendMessage 的
    last = [s for s in vc1.states if s.get("tasks")][-1]
    assert [t["tu"] for t in last["tasks"]] == [me]

    # 16:11 那一轮：只有它自己派的那一个 —— spawns、行、实时包都没有我
    p2 = fresh_store.page(log_1611)
    assert [s["sub"] for s in p2["spawns"]] == [new]
    assert me not in _subs_in(p2)
    assert all(p["sub"] != me for p in vc2.steps if p["log"] == log_1611)
    # 我在 16:11 那一轮期间的步骤记回恢复我的那一轮
    rows_me = [ln for ln, s in zip(fresh_store.page(resume_log)["steps"],
                                   fresh_store.page(resume_log)["subs"]) if s == me]
    assert "⚡ Bash: `cd ~/CloseCrab && sed -n 900,1120p closecrab/workers/claude_code.py`" in rows_me


def test_unclaimed_sub_after_restart_is_not_shown(fresh_store):
    """重启后没被恢复、也查不到是谁派的：它的步骤不挂到正在跑的这一轮上（宁可不显示）。"""
    vc, _, _ = _turn(TURN_1611)
    (log_1611,) = _logs(vc)
    me = SF.short_tu(ORIG)
    p = fresh_store.page(log_1611)
    assert [s["sub"] for s in p["spawns"]] == [SF.short_tu(NEW)]
    assert me not in _subs_in(p)
    assert fresh_store.owner_of(me) is None
    assert all(pk["sub"] != me for pk in vc.steps)


FONT = "toolu_vrtx_0196s3AuGLEYNeAJeovMYJsP"        # 16:15:56 「聊天字体对齐飞书」——派它的那一轮被通知轮顶掉了
SEND_1623 = "toolu_vrtx_01X6Eb454pQx5Ld8SCgmen1N"   # 16:24:00 jjb66F9dT6TOPPxdWDQu 那一轮的 SendMessage


def _turn_1623(with_resume):
    ev = [_a(_tool("SendMessage", {"to": AGENT, "message": "又复现了一次，可以拿来当证据。",
                                    "summary": "补充 16:22 复现证据"}, SEND_1623))]
    if with_resume:
        ev.append(_started(AGENT, SEND_1623, DESC))
    ev += [_res('{"success":true}'),
           _bash("cd ~/.claude/closecrab/jarvis && grep -n Live bot.log", "toolu_s5", parent=ORIG),
           _a(_tool("Write", {"file_path": "/home/alice/agent-starter-swift/VoiceAgent/CloseCrab/CCTypography.swift",
                              "content": "x"}, "toolu_f1"), parent=FONT),
           _a({"type": "text", "text": "[seriously] 对，这个问题还没修好。"})]
    return ev


def test_1623_sendmessage_turn_no_fake_sub_agents(fresh_store):
    """16:23 那一轮只调了一次 SendMessage（给还在跑的我，CLI 不发 task_started）：步骤页原来多出两个
    「Agent(子助手) · 状态不明 · 1 步」—— 我的 Bash 和字体助手的 Write 被记进了这一轮。现在两样都不记。"""
    vc, _, _ = _turn(_turn_1623(with_resume=False))
    log_1623 = vc.steps[0]["log"]
    p = fresh_store.page(log_1623)
    assert p.get("spawns") is None
    assert _subs_in(p) == {""}
    assert all(pk["sub"] == "" for pk in vc.steps)
    assert len(p["steps"]) == 3          # SendMessage、↳ 结果、说的话；没有别人的行


def test_1623_sendmessage_resume_counts_with_original_desc(fresh_store, transcript):
    """同一轮，如果 SendMessage 恢复了一个已经停下的我（CLI 发 task_started）：算在这一轮、带原来的描述、
    钥匙是原来那个 Agent 调用（快照里有它的状态，不是「状态不明」）；字体助手照旧不记。"""
    vc, _, _ = _turn(_turn_1623(with_resume=True))
    log_1623 = vc.steps[0]["log"]
    me = SF.short_tu(ORIG)
    p = fresh_store.page(log_1623)
    assert [(s["sub"], s["desc"], s["bg"]) for s in p["spawns"]] == [(me, DESC, True)]
    assert _subs_in(p) == {"", me}
    assert SF.short_tu(FONT) not in _subs_in(p)
    last = [s for s in vc.states if s.get("tasks")][-1]
    assert [(t["tu"], t["what"], t["st"]) for t in last["tasks"]] == [(me, DESC, "running")]
    # SendMessage 那一行换成我的卡片（App 用 at 定位）
    assert "SendMessage" in p["steps"][p["spawns"][0]["at"]], p["steps"]


def test_unclaimed_sub_between_turns_not_recorded(fresh_store):
    from closecrab.bot.botcore import BotCore
    d = _bash("ls", "toolu_s3", parent=ORIG)
    assert BotCore._sub_step_owned(d) is False
    assert BotCore._sub_step_owned(_bash("ls", "m")) is True


def test_record_sub_step_never_falls_back_to_running_turn(fresh_store):
    """`_record_sub_step` 本身也不退回正在跑的这一轮（两条入口都靠它兜底）。"""
    from closecrab.bot.botcore import BotCore
    fresh_store.begin("aY8oDviY8BYHjMkRoNI4")
    d = _bash("ls", "toolu_s4", parent=ORIG)
    assert BotCore._record_sub_step(None, d, ["⚡ Bash: `ls`"], "aY8oDviY8BYHjMkRoNI4") is None
    assert fresh_store.page("aY8oDviY8BYHjMkRoNI4")["steps"] == []
    # 主 agent 的照常记到这一轮
    assert BotCore._record_sub_step(None, _bash("ls", "m"), ["⚡ Bash: `ls`"],
                                    "aY8oDviY8BYHjMkRoNI4") == "aY8oDviY8BYHjMkRoNI4"


# ── 2. 归属规则本身 ─────────────────────────────────────────────────────────

def test_same_process_resume_stays_with_spawning_turn():
    st = TS.TurnStepStore()
    st.begin("ld27Ba8twOf0pOpGOvjP")
    st.spawn("ld27Ba8twOf0pOpGOvjP", [{"sub": SF.short_tu(ORIG), "desc": DESC, "bg": True, "n": 3}])
    assert TS.note_task_started(st, _started(AGENT, ORIG, DESC), "ld27Ba8twOf0pOpGOvjP") is None
    st.begin("RQhNUpCp7j16icIuqaEZ")
    got = TS.note_task_started(st, _started(AGENT, SEND, DESC), "RQhNUpCp7j16icIuqaEZ",
                               lookup=lambda aid: pytest.fail("内存里有就不该翻会话记录"))
    assert got == ORIG
    assert st.owner_of(SF.short_tu(ORIG)) == "ld27Ba8twOf0pOpGOvjP"
    assert st.page("RQhNUpCp7j16icIuqaEZ").get("spawns") is None


def test_resume_unknown_everywhere_records_nothing():
    st = TS.TurnStepStore()
    st.begin("RQhN")
    assert TS.note_task_started(st, _started(AGENT, SEND, DESC), "RQhN", lookup=lambda aid: None) is None
    assert st.page("RQhN").get("spawns") is None


def test_background_bash_task_started_ignored():
    st = TS.TurnStepStore()
    st.begin("L")
    d = _started("btq0ysoop", "toolu_bash", "后台运行延迟任务", kind="")
    assert TS.note_task_started(st, d, "L", lookup=lambda aid: ORIG) is None
    assert st.agent_tool_use("btq0ysoop") is None


def test_transcript_lookup(transcript):
    assert TS.agent_tool_use_from_transcript(transcript, AGENT) == ORIG
    assert TS.agent_tool_use_from_transcript(transcript, "a0000000000000000") is None
    assert TS.agent_tool_use_from_transcript("/nonexistent/x.jsonl", AGENT) is None


def test_agent_state_rebind_to_original_tool_use():
    st = AgentState()
    st.begin_turn(task="重启报到")
    st.on_event(_a(_tool("SendMessage", {"to": AGENT}, SEND)))
    st.on_event(_started(AGENT, SEND, DESC))
    assert [t["tu"] for t in st.snapshot()["tasks"]] == [SF.short_tu(SEND)]
    assert st.rebind_task(AGENT, ORIG) is True
    assert [t["tu"] for t in st.snapshot()["tasks"]] == [SF.short_tu(ORIG)]
    # 恢复后的步骤带原来的 id：对得上这条任务
    st.on_event(_bash("git status", "toolu_s1", parent=ORIG))
    assert st.tasks[AGENT].tool_uses == 1 and st.unlinked == 0
    assert st.rebind_task(AGENT, ORIG) is False
    assert st.rebind_task("nope", ORIG) is False


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
