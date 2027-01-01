#!/usr/bin/env python3
"""步骤页「点一行展开」的服务端（2026-12-15，Chris 07:26「你看这个显示的是不是有截断？」）。

要钉住的：
  1. 每个工具调用存完整参数（Bash 多行长命令、Read/Edit/Write 路径和关键参数、Agent 描述＋prompt 前 2000 字），
     详情跟 `format_step` 的行逐条对得上
  2. 结果头 40 ＋ 尾 20 行、≤ 8 KB、中间「… 省略 N 行 …」；ANSI 剥掉；中文按字节切不切坏字
  3. 内存上限：单轮 2 MiB 丢最早的、全进程 16 MiB 整轮丢最旧的、行进省略段时详情跟着丢
  4. 脱敏：token / key= / password / Bearer / 私钥块 / URL 密码 / 常见密钥格式（样本全是编的）
  5. `cc.turn.step.detail`：按 tool_use id 配结果（并行调用不配错）、分页拼回来一字不差且每页 < 15 KiB、
     没有 n 回 bad_request、找不到回 not_found
  6. 重启后降级：只剩 Firestore 的截断版 ⇒ full=false ＋ note，内容是截断版
  7. 一行摘要：截断落在空白上、补「…」；多行命令补「 …」
  8. BotCore `_record_sub_step` 真的把详情记进内存

跑法：`python3 -m pytest -q test_step_detail.py`
"""
import asyncio
import json
import sys
import types

import pytest

sys.path.insert(0, ".")
from closecrab.core import step_detail as D  # noqa: E402
from closecrab.core import step_format as SF  # noqa: E402
from closecrab.core import turn_steps as TS  # noqa: E402


def _a(*blocks, parent=None):
    d = {"type": "assistant", "message": {"content": list(blocks)}}
    if parent:
        d["parent_tool_use_id"] = parent
    return d


def _tool(name, inp, tid):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _res(text, tid, err=False, parent=None):
    d = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": err}]}}
    if parent:
        d["parent_tool_use_id"] = parent
    return d


def _feed(st, log, d):
    lines = SF.format_step(d)
    return st.append(log, lines, details=D.step_details(d))


LONG_CMD = ("cd /tmp/work && sed -e \"s/document('a')/document(sys.argv[2])/\" -e \"s#/tmp/work/log_#/tmp/work/'+sys.argv[2]+'_#\" "
            "scan.py > scan2.py && python3 scan2.py --flag-one --flag-two\npython3 -c \"\nimport json\nprint(json.dumps({}))\n\"")


# ── 1. 完整参数 ＋ 跟 format_step 对齐 ──────────────────────────────────

def test_details_align_with_format_step_for_mixed_events():
    evs = [
        _a({"type": "text", "text": "先看看"}, _tool("Bash", {"command": "ls"}, "t1"),
           {"type": "text", "text": "   "}, _tool("Read", {"file_path": "/x/a.py"}, "t2")),
        _res("a\nb", "t1"),
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t9",
                                                  "content": [{"type": "text", "text": "list content"}]}]}},
        {"type": "user", "message": {"content": "plain string result"}},
        {"type": "system", "subtype": "init"},
    ]
    for d in evs:
        assert len(D.step_details(d)) == len(SF.format_step(d)), d
    dets = D.step_details(evs[0])
    assert dets[0] is None and dets[1]["k"] == "call" and dets[2]["tool"] == "Read"


def test_bash_full_command_kept_even_though_line_is_clipped():
    d = _a(_tool("Bash", {"command": LONG_CMD}, "t1"))
    line = SF.format_step(d)[0]
    det = D.step_details(d)[0]
    assert det["cmd"] == LONG_CMD and det["id"] == "t1"
    assert "print(json.dumps({}))" not in line          # 摘要只有第一行
    assert line.endswith("…`")                         # 被截了就有「…」


def test_read_edit_write_agent_key_params():
    r = D.call_detail("Read", {"file_path": "/a/b.py", "offset": 10, "limit": 50})
    assert r.splitlines() == ["/a/b.py", "offset: 10", "limit: 50"]
    e = D.call_detail("Edit", {"file_path": "/a/b.py", "old_string": "x = 1\ny = 2", "new_string": "x = 3",
                               "replace_all": True})
    assert "/a/b.py" in e and "replace_all: true" in e and "x = 1\ny = 2" in e and "new_string（1 行）" in e
    w = D.call_detail("Write", {"file_path": "/a/c.txt", "content": "\n".join(f"L{i}" for i in range(100))})
    assert "content（100 行）" in w and "L0" in w and "L99" in w and "… 省略 40 行 …" in w
    prompt = "做一件事。" * 1000            # 5000 字
    a = D.call_detail("Agent", {"description": "查日志", "subagent_type": "general-purpose", "prompt": prompt,
                                "run_in_background": True})
    assert "description: 查日志" in a and "run_in_background: true" in a
    body = a.split("── prompt ──\n", 1)[1]
    assert body.startswith(prompt[:2000]) and "… 省略 3000 字 …" in body
    o = D.call_detail("WebSearch", {"query": "q" * 50})
    assert o == "query: " + "q" * 50


def test_huge_heredoc_command_is_head_tail_clipped():
    cmd = "cat > f <<'EOF'\n" + "y" * 40_000 + "\nEOF"
    out = D.call_detail("Bash", {"command": cmd})
    assert len(out) < D.CMD_MAX + 100 and out.startswith("cat > f") and out.endswith("EOF") and "省略" in out


# ── 2. 结果头尾 ─────────────────────────────────────────────────────────

def test_result_head40_tail20_marker():
    text = "\n".join(f"line {i}" for i in range(500))
    out, n, om = D.head_tail(text)
    ls = out.split("\n")
    assert n == 500 and om == 440 and len(ls) == 61
    assert ls[:40] == [f"line {i}" for i in range(40)]
    assert ls[40] == "… 省略 440 行 …"
    assert ls[41:] == [f"line {i}" for i in range(480, 500)]
    # 不超的原样（61 行以内不折）
    small = "\n".join(str(i) for i in range(60))
    assert D.head_tail(small) == (small, 60, 0)


def test_result_byte_cap_with_cjk_and_long_lines():
    text = "\n".join("中文结果" * 300 for _ in range(30))       # 30 行、每行 3.6 KB
    out, n, om = D.head_tail(text)
    assert len(out.encode("utf-8")) <= D.OUT_MAX_BYTES + 100
    assert "省略" in out and "字" in out and "�" not in out
    assert out.startswith("中文结果") and out.endswith("中文结果")


def test_ansi_and_control_chars_stripped():
    raw = "\x1b[31mred\x1b[0m ok\r\n\x1b]0;title\x07next\x08"
    assert D.strip_ansi(raw) == "red ok\nnext"
    det = D.step_details(_res(raw, "t1"))[0]
    assert det["out"] == "red ok\nnext" and det["id"] == "t1"


# ── 3. 内存上限 ─────────────────────────────────────────────────────────

def test_turn_cap_evicts_oldest_details(monkeypatch):
    monkeypatch.setattr(TS, "TURN_DETAIL_BYTES", 20_000)
    st = TS.TurnStepStore()
    st.begin("L")
    for i in range(10):
        _feed(st, "L", _a(_tool("Bash", {"command": f"echo {i} " + "z" * 5000}, f"t{i}")))
    t = st._turns["L"]
    assert t.dbytes <= 20_000 and t.dropped > 0
    assert 0 not in t.details and 9 in t.details               # 丢的是最早的
    old = st.detail("L", 0)
    assert old["full"] is False and old["note"] == TS.DETAIL_GONE
    assert old["cmd"].startswith("echo 0 ") and len(old["cmd"]) < 200   # 只剩摘要
    assert st.detail("L", 9)["full"] is True


def test_store_cap_drops_oldest_turn_first(monkeypatch):
    monkeypatch.setattr(TS, "STORE_DETAIL_BYTES", 30_000)
    st = TS.TurnStepStore()
    for lid in ("A", "B", "C"):
        st.begin(lid)
        _feed(st, lid, _a(_tool("Bash", {"command": "w" * 12_000}, "t" + lid)))
    assert not st._turns["A"].details and st._turns["B"].details and st._turns["C"].details
    assert st.detail_bytes_total() <= 30_000
    # 正在记的这一轮自己就超了全进程上限：只丢别的轮次，这一轮留着（它有自己的单轮上限）
    st.begin("D")
    for i in range(4):
        _feed(st, "D", _a(_tool("Bash", {"command": "v" * 12_000}, f"tD{i}")))
    assert len(st._turns["D"].details) == 4 and not st._turns["B"].details and not st._turns["C"].details


def test_details_follow_lines_into_omitted_middle(monkeypatch):
    monkeypatch.setattr(TS, "MEM_HEAD", 2)
    monkeypatch.setattr(TS, "MEM_TAIL", 3)
    st = TS.TurnStepStore()
    st.begin("L")
    # deque 的 maxlen 在 _Turn 建好时就定了：照常 begin 后改掉
    st._turns["L"].tail = TS.deque(maxlen=3)
    for i in range(8):
        _feed(st, "L", _a(_tool("Bash", {"command": f"c{i}"}, f"t{i}")))
    t = st._turns["L"]
    assert sorted(t.details) == [0, 1, 5, 6, 7]
    steps = st.page("L")["steps"]
    assert SF.parse_omit(steps[2]) == 3
    assert st.detail("L", 2)["error"] == "not_tool"           # 省略行点不开
    assert st.detail("L", 3)["cmd"] == "c5"                    # 省略行后面的下标对回真实那一行


# ── 4. 脱敏（全部是编的假值）────────────────────────────────────────────

FAKE_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2
FAKE_SK = "sk-ant-" + "x9" * 20
FAKE_AWS = "AKIA" + "ABCDEFGHIJ012345"
FAKE_GOOG = "AIza" + "S" * 35
FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlc2lnbmF0dXJl"  # precommit: allow


@pytest.mark.parametrize("raw,gone", [
    ('curl -H "Authorization: Bearer abc123def456ghi789" https://example.com', "abc123def456ghi789"),
    ("export GITHUB_TOKEN=" + FAKE_GH, FAKE_GH),
    ("echo " + FAKE_GH, FAKE_GH),
    ("password=hunter2hunter2 user=bob", "hunter2hunter2"),
    ('{"api_key": "abcd-efgh-ijkl-mnop"}', "abcd-efgh-ijkl-mnop"),
    ("mytool --token s3cr3tvalue --verbose", "s3cr3tvalue"),
    ("mytool --password='p@ss word 1'", "p@ss word 1"),
    ("key=0123456789abcdef", "0123456789abcdef"),
    ("client_secret: zzzzyyyyxxxx1", "zzzzyyyyxxxx1"),
    ("postgres://admin:Sup3rS3cret@db.example.com/x", "Sup3rS3cret"),
    ("ANTHROPIC=" + FAKE_SK, FAKE_SK),
    ("aws " + FAKE_AWS, FAKE_AWS),
    ("g=" + FAKE_GOOG, FAKE_GOOG),
    ("jwt " + FAKE_JWT, FAKE_JWT),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----",  # precommit: allow
     "b3BlbnNzaC1rZXktdjEAAAAA"),  # precommit: allow
])
def test_redact_patterns(raw, gone):
    out = D.redact(raw)
    assert gone not in out and D.MASK in out, out


@pytest.mark.parametrize("raw", [
    "max_tokens=100000", "Basic authentication is fine", "monkey=banana12", "total tokens: 12345",
    "the key insight is simple", "token budget exceeded", "ls -la /tmp",
])
def test_redact_leaves_normal_text(raw):
    assert D.redact(raw) == raw


def test_redaction_applies_to_stored_cmd_and_out():
    st = TS.TurnStepStore()
    st.begin("L")
    _feed(st, "L", _a(_tool("Bash", {"command": "curl -H 'Authorization: Bearer tok3n1234567890' x"}, "t1")))
    _feed(st, "L", _res("GITHUB_TOKEN=" + FAKE_GH + "\nok", "t1"))
    d = st.detail("L", 0)
    assert "tok3n1234567890" not in d["cmd"] and FAKE_GH not in d["out"] and d["full"]
    # 内存里本来就没存原文
    assert FAKE_GH not in json.dumps(st._turns["L"].details, ensure_ascii=False)


# ── 5. RPC：配对、分页、错误 ────────────────────────────────────────────

def test_parallel_calls_paired_by_tool_use_id():
    st = TS.TurnStepStore()
    st.begin("L")
    _feed(st, "L", _a(_tool("Bash", {"command": "slow"}, "tA"), _tool("Bash", {"command": "fast"}, "tB")))
    _feed(st, "L", _res("fast done", "tB"))
    _feed(st, "L", _res("slow done", "tA", err=True))
    a, b = st.detail("L", 0), st.detail("L", 1)
    assert (a["cmd"], a["out"], a["err"]) == ("slow", "slow done", True)
    assert (b["cmd"], b["out"], b["err"]) == ("fast", "fast done", False)
    # App 按先后配错了（把第 2 行结果给了第 0 行）：服务端按 id 配的优先
    assert st.detail("L", 0, r=2)["out"] == "slow done"
    # 点结果那一行也能拿到命令
    assert st.detail("L", 3)["cmd"] == "slow"


def test_pending_tool_has_no_out_but_is_full():
    st = TS.TurnStepStore()
    st.begin("L")
    _feed(st, "L", _a(_tool("Bash", {"command": "sleep 100"}, "t1")))
    d = st.detail("L", 0)
    assert d["full"] and d["pending"] and d["out"] == "" and d["has_out"] is False


def _page_all(st, log, n, r=None, budget=TS.STEPS_BYTES_BUDGET):
    cmd, out, off, pages = "", "", 0, []
    for _ in range(1000):
        p = st.detail_page(log, n, r, off, budget)
        raw = json.dumps(p, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        assert len(raw) <= budget, len(raw)
        pages.append(p)
        cmd += p["cmd_part"]
        out += p["out_part"]
        if not p["more"]:
            break
        assert p["next"] > off
        off = p["next"]
    assert not pages[-1]["more"]
    return cmd, out, pages


def test_detail_paging_roundtrip_exact():
    st = TS.TurnStepStore()
    st.begin("L")
    cmd = "python3 - <<'EOF'\n" + "\n".join(f'print("第{i}行 \\t \\"quoted\\"")' for i in range(400)) + "\nEOF"
    _feed(st, "L", _a(_tool("Bash", {"command": cmd}, "t1")))
    out_text = "\n".join(f"结果 {i} \t \"q\" 😀" + "长" * 60 for i in range(300))
    _feed(st, "L", _res(out_text, "t1"))
    full = st.detail("L", 0)
    got_cmd, got_out, pages = _page_all(st, "L", 0)
    assert len(pages) >= 2
    assert got_cmd == full["cmd"] == cmd and got_out == full["out"]
    assert all(p["cmd_len"] == len(cmd) and p["out_len"] == len(full["out"]) for p in pages)
    assert len(full["out"].encode("utf-8")) <= D.OUT_MAX_BYTES + 200
    # 小预算也能拼回来（每页至少前进一个字）
    c2, o2, _ = _page_all(st, "L", 0, budget=700)
    assert (c2, o2) == (got_cmd, got_out)


class _Room:
    def __init__(self):
        self.fns = {}
        self.local_participant = self

    def register_rpc_method(self, name, fn):
        self.fns[name] = fn


def test_rpc_handler_registered_and_errors(monkeypatch):
    st = TS.TurnStepStore()
    monkeypatch.setattr(TS, "_store", st)
    st.begin("MEM")
    _feed(st, "MEM", _a(_tool("Bash", {"command": "echo hi"}, "t1")))
    _feed(st, "MEM", _res("hi", "t1"))
    st.loader = lambda lid: {"steps": ["⚡ Bash: `echo hi`", "   ↳ hi"], "status": "done"} if lid == "DB" else None
    room = _Room()
    TS.register_turn_steps_rpc(room)
    assert set(room.fns) == {"cc.turn.steps", "cc.turn.step.detail"}
    fn = room.fns["cc.turn.step.detail"]

    def call(payload):
        return json.loads(asyncio.run(fn(types.SimpleNamespace(payload=payload, caller_identity="app"))))
    r = call('{"log":"MEM","n":0}')
    assert r["ok"] and r["full"] and r["cmd_part"] == "echo hi" and r["out_part"] == "hi" and not r["more"]
    r = call('{"log":"DB","n":0,"r":1}')
    assert r["ok"] and r["src"] == "db" and r["full"] is False and r["note"] == TS.DETAIL_GONE
    assert r["cmd_part"] == "echo hi" and r["out_part"] == "hi"
    assert call('{"log":"NOPE","n":0}')["error"] == "not_found"
    assert call('{"log":"MEM"}')["error"] == "bad_request"
    assert call("garbage")["error"] == "bad_request"
    assert call('{"log":"MEM","n":99}')["error"] == "bad_index"


# ── 6. 重启后降级 ───────────────────────────────────────────────────────

def test_after_restart_only_truncated_version():
    st = TS.TurnStepStore()
    long_line = "⚡ Bash: `" + "a" * 140 + "…`"
    st.loader = lambda lid: {"steps": [long_line, "   ↳ first line of result only", "💬 说的话"],
                             "status": "done"}
    assert st.detail("OLD", 0) is None          # 内存没有 ⇒ 调用方去读库
    assert st.load_from_db("OLD")
    d = st.detail("OLD", 0, r=1)
    assert d["ok"] and d["src"] == "db" and d["full"] is False and d["note"] == TS.DETAIL_GONE
    assert d["cmd"] == "a" * 140 + "…" and d["tool"] == "Bash"
    assert d["out"] == "first line of result only" and d["has_out"]
    assert st.detail("OLD", 2)["error"] == "not_tool"


# ── 7. 一行摘要的截法 ───────────────────────────────────────────────────

def test_summary_line_cut_on_whitespace_with_ellipsis():
    cmd = "cd /tmp/work && " + " ".join(f"word{i:03d}" for i in range(40))
    line = SF.format_step(_a(_tool("Bash", {"command": cmd}, "t")))[0]
    body = line[len("⚡ Bash: `"):-1]
    assert body.endswith("…") and len(body) <= 150
    kept = body[:-1]
    assert cmd.startswith(kept) and cmd[len(kept)] == " "      # 切口在空格上，不切在词中间
    # 多行命令：第一行不长也补「 …」
    line = SF.format_step(_a(_tool("Bash", {"command": 'python3 -c "\nprint(1)\n"'}, "t")))[0]
    assert line == '⚡ Bash: `python3 -c " …`'
    # 短命令原样
    assert SF.format_step(_a(_tool("Bash", {"command": "ls"}, "t")))[0] == "⚡ Bash: `ls`"
    # 结果行
    res = SF.format_step(_res("x " * 200, "t"))[0]
    assert res.endswith("…") and len(res) <= len("   ↳ ") + 100
    # 中文没有空格：按字切
    assert SF.clip_words("中" * 200, 100) == "中" * 99 + "…"


# ── 8. BotCore 把详情记进去 ─────────────────────────────────────────────

def test_botcore_record_sub_step_stores_details(monkeypatch):
    from closecrab.bot.botcore import BotCore
    st = TS.TurnStepStore()
    monkeypatch.setattr(TS, "_store", st)
    st.begin("L")
    d = _a(_tool("Bash", {"command": LONG_CMD}, "t1"))
    assert BotCore._record_sub_step(None, d, SF.format_step(d), "L") == "L"
    r = _res("out", "t1")
    BotCore._record_sub_step(None, r, SF.format_step(r), "L")
    got = st.detail("L", 0)
    assert got["full"] and got["cmd"] == LONG_CMD and got["out"] == "out"
    # TextRun 交出来的合成事件（条数对不上）：照记行，不记详情
    BotCore._record_sub_step(None, {"type": "assistant", "message": {"content": []}}, ["💬 一段话"], "L")
    assert st.page("L")["steps"][-1] == "💬 一段话" and 2 not in st._turns["L"].details
