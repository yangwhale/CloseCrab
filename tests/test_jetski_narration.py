#!/usr/bin/env python3
"""Jetski 回复去掉工具调用之间的过场话。

跑法：`python3 test_jetski_narration.py` 或 `pytest test_jetski_narration.py`
"""
import asyncio
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.workers.jetski_acp import JetskiACPWorker, _TOOL_MARK  # noqa: E402

M = _TOOL_MARK
drop = JetskiACPWorker._drop_narration


def test_no_tools_unchanged():
    assert drop("直接回答") == "直接回答"


def test_short_narration_dropped():
    r = drop(f"先看下 BUILD。{M}还在跑，等它完成。{M}main 入口在 main.go。")
    assert r == "main 入口在 main.go。"


def test_long_segment_before_tool_kept():
    table = "| a | b |\n" * 40
    r = drop(f"让我查一下{M}{table}{M}已保存到 /tmp/x.md")
    assert table.strip() in r and r.endswith("已保存到 /tmp/x.md")
    assert "让我查一下" not in r


def test_only_marks_becomes_empty_notice():
    w = JetskiACPWorker(bot_name="")

    async def fake(self, *a, **k):
        return f"{M}{M}"
    with mock.patch.object(JetskiACPWorker, "_send_inner", fake):
        assert asyncio.run(w.send("x")) == "（Jetski 已执行完毕，没有文字回复）"


def test_interrupt_empty_preserved():
    w = JetskiACPWorker(bot_name="")

    async def fake(self, *a, **k):
        return ""
    with mock.patch.object(JetskiACPWorker, "_send_inner", fake):
        assert asyncio.run(w.send("x")) == ""


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
