"""watch-task --skip-if-unchanged 的测试（汇报经理设计第二步）。

不碰 Firestore、不起真 agent：db() / _claim / run_probe 都打桩。核心断言是
「盯的文件没变时 run_probe 一次都没被调用」，变了才调用。
"""
import argparse
import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("watch_task_skip", _ROOT / "scripts" / "watch-task.py")
wt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wt)


class _Store:
    """一条任务的 Firestore 文档，tick 写回的 update 会合并进来，下一轮接着读。"""

    def __init__(self, task):
        self.task = task

    def db(self):
        store = self

        class _Ref:
            def update(self, upd):
                store.task.update(upd)

        class _Q:
            def stream(self):
                return [types.SimpleNamespace(to_dict=lambda: dict(store.task),
                                              reference=None)]

        class _C:
            def where(self, *a):
                return _Q()

            def document(self, _n):
                return _Ref()

        return types.SimpleNamespace(collection=lambda _c: _C())


def _task(watch_file=None, **over):
    t = {"name": "mgr", "prompt": "p", "last_report": "", "consecutive_skips": 0,
         "interval_sec": 60, "notify_bot": "jarvis", "status": "active",
         "host": wt.this_host(), "created_at": wt.NOW(), "max_age_sec": 0,
         "stall_after": 10 ** 9}
    if watch_file:
        t["skip_if_unchanged"] = str(watch_file)
    t.update(over)
    return t


def _tick(store, verdict="SKIP"):
    """跑一轮真实的 cmd_tick，返回 (探针调用次数, tick 输出的 acted)。"""
    calls = []
    store.task["next_fire_at"] = wt.NOW() - wt.timedelta(seconds=1)  # 让它到期

    def fake_probe(prompt, prev, skips, model):
        calls.append(model)
        return verdict, ""

    printed = []
    with mock.patch.object(wt, "db", store.db), \
         mock.patch.object(wt, "_claim", lambda d, n, c: dict(store.task)), \
         mock.patch.object(wt, "run_probe", fake_probe), \
         mock.patch("builtins.print", lambda *a, **k: printed.append(a)):
        wt.cmd_tick(argparse.Namespace(dry_run=False))
    return len(calls), printed


def _bump(p: Path):
    """保证 mtime 真的变了（有的文件系统 mtime 精度粗）。"""
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


def test_unchanged_file_does_not_start_probe(tmp_path):
    f = tmp_path / "inbox.jsonl"
    f.write_text("a\n")
    store = _Store(_task(f))

    n, _ = _tick(store)                      # 第一轮没有指纹，必须起
    assert n == 1
    assert store.task["skip_sig"] == wt.file_sig(str(f))

    for _ in range(5):                       # 文件没动：一次都不起
        n, _ = _tick(store)
        assert n == 0
    assert store.task["unchanged_skips"] == 5
    assert store.task["consecutive_skips"] == 6   # 跟真 SKIP 一样计数

    with open(f, "a") as fh:                 # 追加一行：起
        fh.write("b\n")
    n, _ = _tick(store)
    assert n == 1
    n, _ = _tick(store)                      # 又不变了：不起
    assert n == 0


def test_touch_wakes_probe(tmp_path):
    """经理想攒一批时 touch 收件箱，下一轮必须还会醒。"""
    f = tmp_path / "inbox.jsonl"
    f.write_text("a\n")
    store = _Store(_task(f))
    _tick(store)
    _bump(f)
    n, _ = _tick(store)
    assert n == 1


def test_timeout_does_not_record_signature(tmp_path):
    """探针超时 = 那一轮没看完，下一轮即使文件没变也得再起。"""
    f = tmp_path / "inbox.jsonl"
    f.write_text("a\n")
    store = _Store(_task(f))
    n, _ = _tick(store, verdict="TIMEOUT")
    assert n == 1 and "skip_sig" not in store.task
    n, _ = _tick(store)
    assert n == 1


def test_missing_file_is_a_state(tmp_path):
    """文件不存在也算一种指纹：一直不存在就不起，出现了才起。"""
    f = tmp_path / "nope.jsonl"
    store = _Store(_task(f))
    assert _tick(store)[0] == 1
    assert _tick(store)[0] == 0
    f.write_text("x\n")
    assert _tick(store)[0] == 1


def test_without_flag_probe_runs_every_tick(tmp_path):
    """不带参数的老任务行为不变：每轮都起，不写任何新字段。"""
    store = _Store(_task())
    for _ in range(3):
        assert _tick(store)[0] == 1
    assert "skip_sig" not in store.task and "unchanged_skips" not in store.task


def test_create_stores_absolute_path(tmp_path, monkeypatch):
    sink = {}

    class _Doc:
        def get(self):
            return types.SimpleNamespace(exists=False, to_dict=lambda: {})

        def set(self, doc):
            sink.update(doc)

    d = types.SimpleNamespace(collection=lambda _c: types.SimpleNamespace(document=lambda _n: _Doc()))
    monkeypatch.chdir(tmp_path)
    argv = ["watch-task.py", "create", "--name", "t", "--prompt", "p", "--notify-bot", "jarvis",
            "--skip-if-unchanged", "inbox.jsonl"]
    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "claude_bin", lambda: "/bin/true"), \
         mock.patch.object(sys, "argv", argv), \
         mock.patch("builtins.print", lambda *a, **k: None):
        wt.main()
    assert sink["skip_if_unchanged"] == str(tmp_path / "inbox.jsonl")


def test_create_without_flag_has_no_field():
    sink = {}

    class _Doc:
        def get(self):
            return types.SimpleNamespace(exists=False, to_dict=lambda: {})

        def set(self, doc):
            sink.update(doc)

    d = types.SimpleNamespace(collection=lambda _c: types.SimpleNamespace(document=lambda _n: _Doc()))
    argv = ["watch-task.py", "create", "--name", "t", "--prompt", "p", "--notify-bot", "jarvis"]
    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "claude_bin", lambda: "/bin/true"), \
         mock.patch.object(sys, "argv", argv), \
         mock.patch("builtins.print", lambda *a, **k: None):
        wt.main()
    assert "skip_if_unchanged" not in sink


def test_max_idle_forces_probe_even_if_unchanged(tmp_path):
    """--skip-max-idle：文件没变，但距上次真跑超过上限，也要起一次（给「先攒着」兜底）。"""
    f = tmp_path / "inbox.jsonl"
    f.write_text("a\n")
    store = _Store(_task(f, skip_max_idle_sec=600))
    assert _tick(store)[0] == 1
    assert _tick(store)[0] == 0                       # 刚跑过，没变：不起
    store.task["last_probe_at"] -= wt.timedelta(seconds=601)
    assert _tick(store)[0] == 1                       # 超过 600 s：起
    assert _tick(store)[0] == 0                       # 计时重置：又不起


def test_create_stores_max_idle(tmp_path):
    sink = {}

    class _Doc:
        def get(self):
            return types.SimpleNamespace(exists=False, to_dict=lambda: {})

        def set(self, doc):
            sink.update(doc)

    d = types.SimpleNamespace(collection=lambda _c: types.SimpleNamespace(document=lambda _n: _Doc()))
    argv = ["watch-task.py", "create", "--name", "t", "--prompt", "p", "--notify-bot", "jarvis",
            "--skip-if-unchanged", str(tmp_path / "x"), "--skip-max-idle", "600"]
    with mock.patch.object(wt, "db", lambda: d), \
         mock.patch.object(wt, "claude_bin", lambda: "/bin/true"), \
         mock.patch.object(sys, "argv", argv), \
         mock.patch("builtins.print", lambda *a, **k: None):
        wt.main()
    assert sink["skip_max_idle_sec"] == 600
