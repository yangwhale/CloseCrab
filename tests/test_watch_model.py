"""模型分档的测试（design §6.5，用例编号 T241-T246）。

不碰 Firestore、不起真 agent：db() 和 subprocess.run 都打桩，跑完是毫秒级。

2027-01-01 跟上 scripts/watch-task.py 08-08 之后的有意改动（测试一直没跟，18 条挂着）：
  9d6c25e 同名覆盖要先 get() 看旧文档；探针超时记 TIMEOUT 不再伪装成 SKIP
  2082133 创建时要求本机有 claude（claude_bin()），探针用绝对路径
  63f558d 探针退出码非零升级为错误（假 subprocess 结果要带 returncode）
  a0308bc 每条任务必须有 host，没有的在 tick 里直接删（_is_mine({}) 变 False）
  881943c 不守契约记 MALFORMED（仍然播报，连续 3 轮才终止）
  b79d795 DONE 只写 inbox（跟标记 done 同一个事务 _finalize_done），不再另推 chat
"""
import argparse
import importlib.util
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("watch_task", _ROOT / "scripts" / "watch-task.py")
wt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wt)


# ── 打桩 ────────────────────────────────────────────────────────────────────

class _FakeDoc:
    def __init__(self, sink):
        self.sink = sink

    def get(self):
        # 9d6c25e：create 先看同名文档在不在跑。假库里永远是空的
        return types.SimpleNamespace(exists=False, to_dict=lambda: None)

    def set(self, doc):
        self.sink.update(doc)


class _FakeColl:
    def __init__(self, sink):
        self.sink = sink

    def document(self, _name):
        return _FakeDoc(self.sink)


def _fake_db(sink):
    db = types.SimpleNamespace()
    db.collection = lambda _c: _FakeColl(sink)
    return db


def _create(argv_extra):
    """跑一次真实的 create 命令行，返回落库的 doc。"""
    sink = {}
    argv = ["watch-task.py", "create", "--name", "t", "--prompt", "p",
            "--notify-bot", "jarvis"] + argv_extra
    # 2082133：本机没装 claude 就拒绝创建。测试不该看这台机器装没装
    with mock.patch.object(wt, "db", lambda: _fake_db(sink)), \
         mock.patch.object(wt, "claude_bin", lambda: "/fake/bin/claude"), \
         mock.patch.object(sys, "argv", argv):
        wt.main()
    return sink


def _proc(stdout="", returncode=0, stderr=""):
    """假的 subprocess.run 结果。63f558d 起 run_probe 先看退出码。"""
    return types.SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)


def _snap(task):
    """假的 stream() 元素。a0308bc 起没 host 的文档要走 s.reference.delete()。"""
    return types.SimpleNamespace(to_dict=lambda: task,
                                 reference=types.SimpleNamespace(delete=lambda: None))


# ── T241 / T245：默认档 + 向后兼容 ──────────────────────────────────────────

def test_t241_default_is_cheapest_tier():
    assert _create([])["model"] == "haiku"
    assert wt.DEFAULT_MODEL == "haiku"


def _tick_with(task: dict) -> dict:
    """跑真实的 cmd_tick，返回探针收到的参数。

    只打桩 _claim（并发抢占另有测试）和 run_probe 本体 —— 中间那句
    `task.get("model") or DEFAULT_MODEL` 是真代码，这才是被测对象。
    """
    seen, updated = {}, {}

    class _Ref:
        def update(self, upd):
            updated.update(upd)

    class _Q:
        def stream(self):
            return [_snap(task)]

    class _C:
        def where(self, *a):
            return _Q()

        def document(self, _n):
            return _Ref()

    d = types.SimpleNamespace(collection=lambda _c: _C())

    def fake_probe(prompt, prev, skips, model):
        seen.update(prompt=prompt, model=model)
        return "SKIP", ""

    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "_claim", lambda *a: task), \
         mock.patch.object(wt, "run_probe", fake_probe):
        wt.cmd_tick(argparse.Namespace(dry_run=False))
    return seen


def _base_task(**over):
    t = {"name": "t", "prompt": "p", "last_report": "", "consecutive_skips": 0,
         "interval_sec": 120, "notify_bot": "jarvis", "status": "active",
         "created_at": wt.NOW(), "next_fire_at": wt.NOW() - wt.timedelta(seconds=1),
         "max_age_sec": 0, "host": wt.this_host()}   # a0308bc：必须有归属机器
    t.update(over)
    return t


def test_t245_task_without_model_field_still_runs():
    """老任务库里没有 model 字段，按默认档跑，不要求数据迁移。"""
    assert _tick_with(_base_task())["model"] == "haiku"


def test_t245b_task_model_is_honored_by_tick():
    """反过来：写了档位就必须按那个档跑，不能被默认值盖掉。"""
    assert _tick_with(_base_task(model="opus"))["model"] == "opus"


# ── T242：档位真的传到命令行 ────────────────────────────────────────────────

@pytest.mark.parametrize("tier", wt.MODEL_TIERS)
def test_t242_tier_reaches_cli(tier):
    assert _create(["--model", tier])["model"] == tier

    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["env"] = kw.get("env") or {}
        return _proc("SKIP")

    with mock.patch.object(wt.subprocess, "run", fake_run):
        wt.run_probe("prompt", "", 0, tier)

    cmd = captured["cmd"]
    assert Path(cmd[0]).name == "claude"   # 2082133 起是 claude_bin() 解析出的绝对路径
    assert "--model" in cmd and cmd[cmd.index("--model") + 1] == tier


# ── T243 / T246：非法档位必须报错，不能静默退回默认 ─────────────────────────

def test_t243_unknown_tier_rejected():
    with pytest.raises(SystemExit) as e:
        _create(["--model", "gpt-4"])
    assert e.value.code != 0


def test_t246_none_tier_points_at_cron_tool():
    """none 档在 watch 里是退化形态（每轮直投 = cron job），要给出去处。"""
    with pytest.raises(argparse.ArgumentTypeError) as e:
        wt._model_tier("none")
    assert "cron-tool" in str(e.value)


def test_tier_is_case_insensitive():
    assert wt._model_tier("HAIKU") == "haiku"
    assert wt._model_tier(" Opus ") == "opus"


# ── T244：ANTHROPIC_BETAS 必须被剥掉 ────────────────────────────────────────

def test_t244_anthropic_betas_stripped():
    """本机设了 context-1m 的 beta 头，haiku 不支持，带着调直接 400。

    这条只在默认档（haiku）上才有防护价值 —— opus/sonnet 带着都正常，
    所以漏了不会立刻炸，只会让最常跑的那一档静默失败。
    """
    captured = {}

    def fake_run(cmd, **kw):
        captured["env"] = kw.get("env") or {}
        return _proc("SKIP")

    with mock.patch.dict("os.environ", {"ANTHROPIC_BETAS": "context-1m-2025-08-07",
                                        "KEEP_ME": "1"}), \
         mock.patch.object(wt.subprocess, "run", fake_run):
        wt.run_probe("prompt", "", 0, "haiku")

    assert "ANTHROPIC_BETAS" not in captured["env"], "剥离被改掉了，haiku 档会 400"
    assert captured["env"].get("KEEP_ME") == "1", "只该剥这一个变量，别把环境清空"


# ── 契约解析：模型不守规矩时不能把进展吞掉 ──────────────────────────────────

@pytest.mark.parametrize("stdout,want_verdict", [
    ("SKIP", "SKIP"),
    ("REPORT\n第 3 层跑完了", "REPORT"),
    ("DONE: 训练结束，MFU 42%", "DONE"),
    ("我觉得应该还在跑", "MALFORMED"),       # 没守契约 → 881943c 起单独记 MALFORMED（照样播报，不吞）
    ("先自检一句\nSKIP", "SKIP"),             # 514bbde：最后一行恰好是 SKIP 按 SKIP 收
    ("", "SKIP"),                            # 空输出 → 静默
])
def test_probe_contract_parsing(stdout, want_verdict):
    with mock.patch.object(wt.subprocess, "run",
                           lambda cmd, **kw: _proc(stdout)):
        verdict, _ = wt.run_probe("p", "", 0, "haiku")
    assert verdict == want_verdict


def test_probe_timeout_degrades_to_skip():
    """探针超时不能当成有进展去播报，也不能崩掉整个 tick。

    9d6c25e 起单独记 TIMEOUT（不播报，跟 SKIP 一样安静，但连续 3 轮就终止交接），
    不再伪装成 SKIP —— 那样每轮都超时的探针会一路静默到 max_age。"""
    def boom(cmd, **kw):
        raise wt.subprocess.TimeoutExpired(cmd, 1)

    with mock.patch.object(wt.subprocess, "run", boom):
        assert wt.run_probe("p", "", 0, "haiku") == ("TIMEOUT", "")


def test_probe_nonzero_exit_is_an_error_not_a_report():
    """63f558d：`Not logged in`（退出码 1）以前被当成一条正经播报。"""
    with mock.patch.object(wt.subprocess, "run",
                           lambda cmd, **kw: _proc("Not logged in", returncode=1)):
        with pytest.raises(RuntimeError, match="退出码 1"):
            wt.run_probe("p", "", 0, "haiku")


# ── host 钉死（三台 daemon 抢同一张表时，执行必须落在对的机器）─────────────

def test_task_pinned_to_creating_host():
    doc = _create([])
    assert doc["host"] == wt.this_host(), "创建时必须记下是哪台机器"


def test_foreign_host_task_skipped():
    assert wt._is_mine({"host": "some-other-box.example.com"}) is False


def test_own_host_task_claimed():
    assert wt._is_mine({"host": wt.this_host()}) is True


def test_legacy_task_without_host_still_runs():
    """老任务没有 host 字段。原来的规矩是「不限机器照跑」；a0308bc 有意改成硬隔离：
    没归属的是脏数据（实测三台各跑过一次），tick 里直接删，不认领、不跑探针。"""
    assert wt._is_mine({}) is False
    deleted, probed = [], []
    task = _base_task()
    task.pop("host")

    class _Q:
        def stream(self):
            return [types.SimpleNamespace(
                to_dict=lambda: task,
                reference=types.SimpleNamespace(delete=lambda: deleted.append(1)))]

    class _C:
        def where(self, *a):
            return _Q()

    d = types.SimpleNamespace(collection=lambda _c: _C())
    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "_sweep", lambda *a: 0), \
         mock.patch.object(wt, "run_probe", lambda *a: probed.append(1) or ("SKIP", "")):
        wt.cmd_tick(argparse.Namespace(dry_run=False))
    assert deleted == [1] and probed == []


def test_host_filter_runs_before_claim():
    """别台机器的任务：既不能跑探针，**也不能被 claim**。

    先 claim 再跳过的话 next_fire_at 已被推到下一周期，真正该跑的那台
    这一轮就被饿死 —— 而且静默无感。
    """
    claimed, probed = [], []
    task = _base_task(host="some-other-box.example.com")

    class _Ref:
        def update(self, upd):
            pass

    class _Q:
        def stream(self):
            return [_snap(task)]

    class _C:
        def where(self, *a):
            return _Q()

        def document(self, _n):
            return _Ref()

    d = types.SimpleNamespace(collection=lambda _c: _C())

    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "_claim", lambda *a: claimed.append(1) or task), \
         mock.patch.object(wt, "run_probe", lambda *a: probed.append(1) or ("SKIP", "")):
        wt.cmd_tick(argparse.Namespace(dry_run=False))

    assert probed == [], "不该在别台机器的任务上起探针"
    assert claimed == [], "更不该 claim 它 —— 会把 next_fire_at 推走饿死正主"


# ── R2 审计：--name 直接当 Firestore 文档 ID，必须守它的规矩 ───────────────

@pytest.mark.parametrize("bad", ["a/b", "__x__", ".", "..", "", "   "])
def test_invalid_task_name_rejected(bad):
    """不校验的话会在 set() 那一刻甩一整页 gRPC 堆栈，看不出是名字起错了。"""
    with pytest.raises(argparse.ArgumentTypeError):
        wt._task_name(bad)


@pytest.mark.parametrize("ok", ["t80", "pool-check", "训练_1", "a__b", "__x", "x__"])
def test_valid_task_name_accepted(ok):
    """防过度收紧：只有首尾都是双下划线才是保留形式。"""
    assert wt._task_name(ok) == ok


def test_task_name_too_long_rejected():
    with pytest.raises(argparse.ArgumentTypeError, match="1500"):
        wt._task_name("x" * 1501)


# ═══════════════════════════════════════════════════════════════════════════
# R3 审计：失败模式。问题不是「会不会失败」，是「失败一半会留下什么」
# ═══════════════════════════════════════════════════════════════════════════

def _tick_failure(task, probe=("DONE", "跑完了"), chat_raises=False, inbox_raises=False):
    ev = {"chat": 0, "inbox": 0, "update": None, "raised": None}

    class _Ref:
        def update(self, u):
            ev["update"] = u

    class _Q:
        def stream(self):
            return [_snap(task)]

    class _C:
        def where(self, *a):
            return _Q()

        def document(self, _n):
            return _Ref()

    d = types.SimpleNamespace(collection=lambda _c: _C())

    def chat(*a, **k):
        ev["chat"] += 1
        if chat_raises:
            raise RuntimeError("feishu 挂了")

    def inbox(*a, **k):
        ev["inbox"] += 1
        if inbox_raises:
            raise RuntimeError("firestore 写失败")

    def finalize_done(*a, **k):
        # b79d795：DONE 的 inbox 交接和「标记 done」在同一个事务里（_finalize_done）
        ev["inbox"] += 1
        if inbox_raises:
            raise RuntimeError("firestore 写失败")
        ev["update"] = {"status": "done"}
        return True

    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "_sweep", lambda *a: 0), \
         mock.patch.object(wt, "_claim", lambda *a: task), \
         mock.patch.object(wt, "run_probe", lambda *a: probe), \
         mock.patch.object(wt, "notify_chat", chat), \
         mock.patch.object(wt, "notify_voice", lambda *a, **k: None), \
         mock.patch.object(wt, "notify_inbox", inbox), \
         mock.patch.object(wt, "_finalize_done", finalize_done), \
         mock.patch.object(wt, "_finalize_error", lambda *a, **k: True):
        try:
            wt.cmd_tick(argparse.Namespace(dry_run=False))
        except Exception as e:
            ev["raised"] = repr(e)
    return ev


def test_r3_done_does_handoff_before_chat():
    """先交接、后播报。反过来的话 chat 成功而 inbox 失败，用户已经看到
    「跑完了」但任务没标 done，下一轮重跑会把同一条结论再播一遍。"""
    ev = _tick_failure(_base_task())
    # b79d795 起 DONE 只交接不播报：主进程消化完自己会说（以前一次 DONE 渲染四遍）
    assert ev["inbox"] == 1 and ev["chat"] == 0
    assert ev["update"]["status"] == "done"

    # inbox 失败时，chat 一次都不该发出去
    ev = _tick_failure(_base_task(), inbox_raises=True)
    assert ev["inbox"] == 1 and ev["chat"] == 0, "inbox 没成，不该先告诉用户跑完了"
    assert ev["update"] is None, "更不该标 done —— 交接就永久丢了"


def test_r3_probe_crash_does_not_kill_the_round():
    """一条任务的异常不能冒出 cmd_tick。持续坏掉的那条会永久饿死其它所有任务。"""
    def boom(*a):
        raise RuntimeError("claude CLI 不见了")

    class _Ref:
        def update(self, u):
            pass

    class _Q:
        def stream(self):
            return [_snap(_base_task())]

    class _C:
        def where(self, *a):
            return _Q()

        def document(self, _n):
            return _Ref()

    d = types.SimpleNamespace(collection=lambda _c: _C())
    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "_sweep", lambda *a: 0), \
         mock.patch.object(wt, "_claim", lambda *a: _base_task()), \
         mock.patch.object(wt, "run_probe", boom), \
         mock.patch.object(wt, "_finalize_error", lambda *a, **k: True), \
         mock.patch.object(wt, "notify_chat", lambda *a, **k: None):
        wt.cmd_tick(argparse.Namespace(dry_run=False))   # 不许抛


def test_r3_notify_chat_swallows_its_own_failure():
    """chat 是旁路播报，不该有能力打断主链路 —— 测真函数不是 mock。"""
    def boom(*a, **k):
        raise RuntimeError("feishu-notify 起不来")

    with mock.patch.object(wt.subprocess, "run", boom):
        wt.notify_chat("t", "body", "jarvis")   # 不许抛


def test_test_fixtures_never_fire_for_real():
    """R5 自己撞出来的：端到端夹具真的把一条 inbox 交接推给了活的 bot，
    烧掉一个完整 turn，内容还是一个假日志。cron-tool 早有这条守卫，
    watch-task 一直没有。"""
    probed = []

    class _Ref:
        def update(self, u):
            pass

    class _Q:
        def stream(self):
            return [_snap(_base_task(test_run_id="t1"))]

    class _C:
        def where(self, *a):
            return _Q()

        def document(self, _n):
            return _Ref()

    d = types.SimpleNamespace(collection=lambda _c: _C())
    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "_sweep", lambda *a: 0), \
         mock.patch.object(wt, "_claim", lambda *a: probed.append("claim") or None), \
         mock.patch.object(wt, "run_probe", lambda *a: probed.append("probe") or ("SKIP", "")):
        wt.cmd_tick(argparse.Namespace(dry_run=False))
    assert probed == [], "夹具既不该被 claim 也不该起探针"


def test_test_fixtures_still_visible_in_dry_run():
    """dry-run 什么都不写，看夹具正是它的用途 —— 别把排障工具也堵死。"""
    class _Q:
        def stream(self):
            return [_snap(_base_task(test_run_id="t1"))]

    class _C:
        def where(self, *a):
            return _Q()

    d = types.SimpleNamespace(collection=lambda _c: _C())
    import io, contextlib
    buf = io.StringIO()
    with mock.patch.object(wt, "db", lambda: d), contextlib.redirect_stdout(buf):
        wt.cmd_tick(argparse.Namespace(dry_run=True))
    assert '"would_probe": true' in buf.getvalue().lower()
