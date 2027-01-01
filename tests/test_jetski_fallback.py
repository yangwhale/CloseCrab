#!/usr/bin/env python3
"""Jetski / agy worker 起不来时不再退回 dsh（2026-12-30 起 dsh 从部署移除）。

覆盖：
  1. jetski start() 抛错 → 坏掉的 jetski 被 stop，报 RuntimeError 带原因，不起 dsh
  2. jetski 正常起来 → 原样返回
  3. 别的 worker 起不来照常往上抛
  4. _get_or_create_worker 失败时不往 _workers 里存东西

跑法：`python3 test_jetski_fallback.py` 或 `pytest test_jetski_fallback.py`
"""
import asyncio
import contextlib
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.bot import botcore as B  # noqa: E402
from closecrab.workers.dsh_worker import DSHWorker  # noqa: E402
from closecrab.workers.jetski_acp import JetskiACPWorker  # noqa: E402


class _SessionMgr:
    def __init__(self):
        self.asked = []

    def get_active(self, user_key, worker_type=None):
        self.asked.append(worker_type)
        return {"dsh": "dsh-sid", "jetski": "jetski-sid"}.get(worker_type)


def _core(worker_type="jetski"):
    core = B.BotCore.__new__(B.BotCore)
    core._worker_type = worker_type
    core._work_dir = "/tmp"
    core._timeout = 60
    core._system_prompt = "sp"
    core._backbone_model = "opus-5.5-high"
    core.bot_name = "jetski-test"
    core.session_mgr = _SessionMgr()
    core._workers = {}
    core._locks = {}
    core._channel = None
    core._save_active_sessions = lambda: None
    return core


@contextlib.contextmanager
def _stubs(jetski_fails):
    """把 jetski / dsh 的 start/stop 换成记账桩，退出时还原。"""
    calls = []

    async def jetski_start(self, session_id=None):
        calls.append("jetski.start")
        if jetski_fails:
            raise RuntimeError("Jetski ACP initialize failed: boom")
        return "j"

    async def jetski_stop(self):
        calls.append("jetski.stop")

    async def dsh_start(self, session_id=None):
        calls.append("dsh.start")
        return "d"

    with mock.patch.object(JetskiACPWorker, "start", jetski_start), \
            mock.patch.object(JetskiACPWorker, "stop", jetski_stop), \
            mock.patch.object(DSHWorker, "start", dsh_start):
        yield calls


def test_jetski_failure_raises_no_dsh():
    with _stubs(jetski_fails=True) as calls:
        core = _core()
        w = core._create_worker(session_id="jetski-sid")
        try:
            asyncio.run(core._start_worker(w, "u1"))
        except RuntimeError as e:
            assert "打不开" in str(e) and "boom" in str(e)
        else:
            raise AssertionError("jetski failure must raise")
        assert calls == ["jetski.start", "jetski.stop"]


def test_jetski_success_keeps_jetski():
    with _stubs(jetski_fails=False) as calls:
        core = _core()
        w = core._create_worker(session_id="jetski-sid")
        got = asyncio.run(core._start_worker(w, "u1"))
        assert got is w
        assert calls == ["jetski.start"]


def test_other_worker_failure_still_raises():
    core = _core("dsh")

    async def boom(self, session_id=None):
        raise RuntimeError("dsh down")
    with mock.patch.object(DSHWorker, "start", boom):
        try:
            asyncio.run(core._start_worker(core._create_worker(), "u1"))
        except RuntimeError as e:
            assert "dsh down" in str(e)
        else:
            raise AssertionError("dsh failure must propagate")


def test_get_or_create_worker_no_fallback_stored():
    with _stubs(jetski_fails=True) as calls:
        core = _core()
        try:
            asyncio.run(core._get_or_create_worker("u1"))
        except RuntimeError:
            pass
        assert "dsh.start" not in calls
        assert not isinstance(core._workers.get("u1"), DSHWorker)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
