#!/usr/bin/env python3
"""软中断默认放过后台子 agent（interrupt control_request 带 spare_background_tasks，2026-12-16）。

实测（CLI 2.1.346，独立进程，主 agent 派一个 run_in_background 子 agent 跑 90 s，再前台跑 60 s 时中断）：
  - 不带字段：子 agent 立刻 `task_updated status=killed`，之后 SendMessage 续跑被拒
    （"was stopped and won't be resumed"）
  - 带 `spare_background_tasks: true`：前台 Bash `stopped`、本轮 `error_during_execution`，
    子 agent 不受影响，照常跑完两步、`task_notification completed`，CLI 再自己开一轮汇报

跑法：`python3 -m pytest -q test_claude_interrupt_spare_bg.py`
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.workers.claude_code import ClaudeCodeWorker  # noqa: E402


class _Proc:
    def poll(self):
        return None


class _Sock:
    def __init__(self):
        self.sent = []

    def sendall(self, b):
        self.sent.append(b)


def _worker():
    w = ClaudeCodeWorker(claude_bin="/bin/true", timeout=5)
    w.proc = _Proc()
    w.sock_in = _Sock()
    return w


def _last_request(w):
    msg = json.loads(w.sock_in.sent[-1].decode())
    assert msg["type"] == "control_request"
    return msg["request"]


def test_default_spares_background_tasks():
    w = _worker()
    assert asyncio.run(w.interrupt()) is True
    assert _last_request(w) == {"subtype": "interrupt", "spare_background_tasks": True}
    # 没有 send() 在等：不记「被中断」（否则下一条消息的回复会被当成中断回执吞掉，2026-12-28）
    assert w._interrupted is False
    w._waiting = True
    assert asyncio.run(w.interrupt()) is True
    assert w._interrupted is True


def test_full_stop_path_omits_field():
    w = _worker()
    assert asyncio.run(w.interrupt(spare_background=False)) is True
    assert _last_request(w) == {"subtype": "interrupt"}
