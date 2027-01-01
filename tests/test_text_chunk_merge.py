#!/usr/bin/env python3
"""流式 worker 的文字碎片合并成一行步骤（2026-12-14 晚）。

Chris 20:38：「为啥感觉这个日志都是半截的呢？」—— tommy（agy worker）那一轮的汇报在步骤页里
被切成 61 行、每行一个 ●，切口在词中间（「PID `4」/「4345」）。ACP worker 每个
`agent_message_chunk` 发一次 on_step，BotCore 一个碎片记一行。

样本：`test_text_chunk_merge_tommy.json` —— Firestore `bots/tommy/logs/XzJcnBigBWzmTf2Yu8lu`
那一轮的真实步骤序列（89 行，其中 61 个文字碎片），碎片边上的空白按 `assistant` 对回来。

要钉住的：
  1. ACP worker 给 `agent_message_chunk` 打 `_chunk`，`agent_message`（整段）不打
  2. `TextRun`：碎片原样拼接；超过 2000 字切行、切口原样保留（拼回去一字不差）；换 agent 先交上一段
  3. BotCore 一轮：真实样本 61 个碎片 → 2 行 💬（3034 字 > 一行 2000），工具行一行不少、顺序不乱；
     cc.bot.step 序号照旧连续；Firestore / 内存 / 飞书卡片三份一致；卡片里 💬 仍按 500 截
  4. Claude 那种整段 text（不带 `_chunk`）照旧一条一行，不合并
  5. 500 字上限：💬 行放到 2000，工具行仍 500；整份超 700 KB 时 💬 退回 500（守 Firestore 1 MiB）
  6. 语音开场白攒整段，不再只念第一个碎片

跑法：`python3 -m pytest -q test_text_chunk_merge.py`
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, ".")
from closecrab.core import step_format as SF  # noqa: E402
from closecrab.core import turn_steps as TS  # noqa: E402
from test_turn_steps import _DB, _a, _res, _tool, _turn  # noqa: E402

SAMPLE = json.load(open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "test_text_chunk_merge_tommy.json"), encoding="utf-8"))
ASSISTANT = SAMPLE["assistant"].strip()


def _chunk(text, parent=None):
    d = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, "_chunk": True}
    if parent:
        d["parent_tool_use_id"] = parent
    return d


def _events():
    """样本 → 事件序列。工具行用一个 Bash 调用代替（只关心顺序和条数），↳ 原样。"""
    out, k = [], 0
    for kind, text in SAMPLE["seq"]:
        if kind == "chunk":
            out.append(_chunk(text))
        elif kind == "result":
            out.append(_res(text))
        else:
            k += 1
            out.append(_a(_tool("Bash", {"command": f"step{k}"}, f"t{k}")))
    return out


def _says(lines):
    return [x for x in lines if x.startswith("💬")]


# ── 1. worker 打标记 ──────────────────────────────────────────────────

def test_acp_worker_marks_message_chunks_only():
    from closecrab.workers.agy_acp import AgyACPWorker
    w = AgyACPWorker(agy_bin="/x/agy", bot_name="")
    got = []

    async def on_step(d):
        got.append(d)

    async def go():
        acc = []
        for st, txt in (("agent_message_chunk", "PID `4"), ("agent_message_chunk", "4345` 运行正常"),
                        ("agent_message", "整段")):
            await w._handle_notification(
                {"method": "session/update",
                 "params": {"update": {"sessionUpdate": st, "content": {"type": "text", "text": txt}}}},
                acc, on_step=on_step)
    asyncio.run(go())
    assert [SF.is_text_chunk(d) for d in got] == [True, True, False]
    assert SF.chunk_text(got[0]) + SF.chunk_text(got[1]) == "PID `44345` 运行正常"


def test_is_text_chunk_needs_mark_and_text_only():
    assert not SF.is_text_chunk(_a({"type": "text", "text": "x"}))                 # Claude 整段
    d = _a({"type": "text", "text": "x"}, _tool("Bash", {"command": "ls"}))
    d["_chunk"] = True
    assert not SF.is_text_chunk(d)                                                  # 混了工具
    assert SF.is_text_chunk(_chunk(" x "))
    assert SF.chunk_text(_chunk(" x ")) == " x "                                    # 原文不 strip


# ── 2. TextRun ───────────────────────────────────────────────────────

def _run_all(run, events):
    out = []
    for d in events:
        out += run.feed(d)
    out += run.close()
    return out


def test_textrun_joins_raw_and_strips_ends():
    out = _run_all(SF.TextRun(), [_chunk("\n  在 4"), _chunk("4.786 连上 "), _chunk("wcd。\n")])
    assert [x[1] for x in out] == [["💬 在 44.786 连上 wcd。"]]
    assert "parent_tool_use_id" not in out[0][0]


def test_textrun_whitespace_only_gives_nothing():
    assert _run_all(SF.TextRun(), [_chunk("  "), _chunk("\n\n")]) == []
    assert SF.TextRun().close() == []


def test_textrun_overflow_split_is_lossless():
    run = SF.TextRun(width=50)
    text = "第一段" * 14 + "\n\n" + "第二段很长" * 30 + "。"
    pieces = [text[i:i + 7] for i in range(0, len(text), 7)]
    out = _run_all(run, [_chunk(p) for p in pieces])
    lines = [ln for _, ls in out for ln in ls]
    assert len(lines) > 2
    assert all(len(ln) <= 52 for ln in lines)                                      # 💬 ＋ 空格 ＋ 50
    assert "".join(ln[2:] for ln in lines) == text.strip()                         # 拼回去一字不差
    assert lines[0].endswith("\n")                                                  # 优先切在换行后


def test_textrun_switch_agent_flushes_previous():
    run = SF.TextRun()
    out = run.feed(_chunk("主的"))
    assert out == []
    out = run.feed(_chunk("子的", parent="toolu_A"))
    assert out[0][1] == ["💬 主的"] and "parent_tool_use_id" not in out[0][0]
    out = run.close()
    assert out[0][1] == ["💬 子的"] and out[0][0]["parent_tool_use_id"] == "toolu_A"


def test_textrun_on_real_sample():
    out = _run_all(SF.TextRun(), [_chunk(t) for k, t in SAMPLE["seq"] if k == "chunk"])
    lines = [ln for _, ls in out for ln in ls]
    assert len(ASSISTANT) == 3034
    assert len(lines) == 2 and all(len(x) <= SF.TEXT_WIDTH for x in lines)
    assert "".join(x[2:] for x in lines) == ASSISTANT


# ── 3. BotCore 一轮（真实样本）─────────────────────────────────────────

def test_botcore_real_tommy_turn_merges_61_chunks():
    db = _DB()
    vc, tui, _ = _turn(_events(), speech=None, db=db)
    doc = [v for k, v in db.data.items() if "/logs/" in k][0]
    steps = doc["steps"]
    n_tool = sum(1 for k, _ in SAMPLE["seq"] if k != "chunk")
    assert len(steps) == n_tool + 2                                     # 原来 89 行，现在 28 ＋ 2
    says = _says(steps)
    assert len(says) == 2 and "".join(x[2:] for x in says) == ASSISTANT
    # 文字在最后（样本里汇报就在最后一个工具之后），工具行顺序没乱
    assert steps[-2:] == says
    assert [s for s in steps if not s.startswith("💬")][:3] == ["⚡ Bash: `step1`", "⚡ Bash: `step2`",
                                                                "   ↳ Duration: 16s"]
    # 实时包：序号连续、拼起来就是 Firestore 那份（每行 180 截）
    expect, flat = 0, []
    for p in vc.steps:
        assert p["n"] == expect
        expect += len(p["lines"])
        flat += p["lines"]
    assert flat == [s[:180] for s in steps]
    # 内存那份（cc.turn.steps）跟 Firestore 一样
    page = TS.get_store().page(vc.steps[0]["log"])
    assert page["steps"] == steps and not page["more"]
    # 飞书卡片：同样的行，💬 按 500 截
    assert [len(x) for x in _says(tui[-1])] == [500, 500]


def test_botcore_text_between_tools_is_one_line_each_segment():
    ev = [_chunk("先看下 "), _chunk("BUILD"), _a(_tool("Bash", {"command": "ls"}, "b")), _res("a"),
          _chunk("结论："), _chunk("没问题")]
    db = _DB()
    _turn(ev, speech=None, db=db)
    steps = [v for k, v in db.data.items() if "/logs/" in k][0]["steps"]
    assert steps == ["💬 先看下 BUILD", "⚡ Bash: `ls`", "   ↳ a", "💬 结论：没问题"]


def test_botcore_interrupted_turn_still_records_last_text():
    db = _DB()
    _turn([_a(_tool("Bash", {"command": "ls"}, "b")), _chunk("跑到一半"), _chunk("被打断")],
          speech=None, db=db, interrupt=True)
    d = [v for k, v in db.data.items() if "/logs/" in k][0]
    assert d["status"] == "interrupted" and d["steps"][-1] == "💬 跑到一半被打断"


# ── 4. Claude 整段照旧 ───────────────────────────────────────────────

def test_botcore_claude_full_blocks_not_merged():
    db = _DB()
    _turn([_a({"type": "text", "text": "第一段"}), _a({"type": "text", "text": "第二段"})], speech=None, db=db)
    steps = [v for k, v in db.data.items() if "/logs/" in k][0]["steps"]
    assert steps == ["💬 第一段", "💬 第二段"]


# ── 5. 长度上限 ──────────────────────────────────────────────────────

def test_cap_steps_text_width_and_byte_guard():
    out = SF.cap_steps(["💬 " + "字" * 3000, "⚡ Bash: `" + "a" * 900])
    assert len(out[0]) == SF.TEXT_WIDTH and len(out[1]) == SF.LINE_WIDTH
    assert len(SF.cap_steps(["💬 " + "字" * 3000], text_width=500)[0]) == 500
    big = ["💬 " + "字" * 2000] * 200                                    # 200 × 6 KB ＝ 1.2 MB
    out = SF.cap_steps(big)
    assert all(len(x) == 500 for x in out)
    assert sum(len(x.encode()) for x in out) < SF.STEPS_MAX_BYTES
    assert SF.format_step(_a({"type": "text", "text": "x" * 3000}))[0] == "💬 " + "x" * SF.TEXT_WIDTH


def test_store_keeps_long_text_line():
    st = TS.TurnStepStore()
    st.begin("L")
    st.append("L", ["💬 " + "字" * 1998, "⚡ Bash: `" + "a" * 900])
    p = st.page("L")
    assert len(p["steps"][0]) == 2000 and len(p["steps"][1]) == 500


# ── 6. 语音开场白 ────────────────────────────────────────────────────

def test_voice_opening_collects_whole_chunked_paragraph(monkeypatch):
    spoken = []

    async def opening(text):
        spoken.append(text)

    async def tool_hint(name, inp):
        pass

    import closecrab.bot.botcore as B
    orig = B.BotCore._voice_hint_callbacks
    monkeypatch.setattr(B.BotCore, "_voice_hint_callbacks", lambda self, msg: (tool_hint, opening))
    try:
        _turn([_chunk("两件任务合并结果（2026-"), _chunk("12-14）：先看下"), _a(_tool("Bash", {"command": "ls"}, "b")),
               _chunk("后面的话")], speech="voice")
    finally:
        monkeypatch.setattr(B.BotCore, "_voice_hint_callbacks", orig)
    assert spoken == ["两件任务合并结果（2026-12-14）：先看下"]


# ── 7. kilo 的分段 flush 也打标记，拼回去等于原文 ──────────────────────

def test_kilo_partial_flushes_are_chunks_and_lossless(tmp_path):
    from closecrab.workers.kilo import KiloWorker
    w = KiloWorker(kilo_bin="/x/kilo", work_dir=str(tmp_path), state_dir=str(tmp_path))
    got = []

    async def on_step(d):
        got.append(d)
    w._callbacks = {"on_step": on_step}
    text = ("第一句话说得比较长一些，" * 15 + "。\n") * 3

    async def go():
        for i in range(0, len(text), 9):
            await w._on_part_delta({"partID": "p1", "messageID": "m1", "field": "text", "delta": text[i:i + 9]})
        await w._flush_text_buffers()
    asyncio.run(go())
    assert len(got) >= 2 and all(SF.is_text_chunk(d) for d in got)
    out = _run_all(SF.TextRun(), got)
    assert [ln for _, ls in out for ln in ls] == ["💬 " + text.strip()]
