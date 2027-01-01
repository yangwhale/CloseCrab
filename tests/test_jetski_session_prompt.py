#!/usr/bin/env python3
"""Jetski/agy 会话提示词不叠加的单测。

ACP server 把 session/new 时的 systemPrompt.append 冻结在会话里，load 时再传一份
（哪怕只差一个字）就会叠成两整份。所以：
  1. session/new 带 append，并记下规则段 / 记忆段的哈希
  2. session/load 永远不带 append
  3. 只有 MEMORY.md 段变 → 照常 load；规则段变 → 默认新建会话，JETSKI_PROMPT_CHANGE=keep 时照常 load

跑法：`python3 -m pytest test_jetski_session_prompt.py -q`
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.workers import jetski_acp  # noqa: E402
from closecrab.workers.jetski_acp import JetskiACPWorker, _MEMORY_MARKER  # noqa: E402

RULES = "你的名字是 **tommy**。规则若干。"


def _prompt(rules=RULES, memory="- 记忆 A"):
    return f"{rules}{_MEMORY_MARKER}索引说明\n\n{memory}"


def _worker(home: Path, prompt: str) -> JetskiACPWorker:
    with mock.patch("pathlib.Path.home", return_value=home):
        w = JetskiACPWorker(jetski_bin="/x/jetski", bot_name="tester", system_prompt=prompt)
    w._initialized = True
    w._proc = mock.Mock(returncode=None)
    w.calls = []

    async def fake_rpc(method, params, timeout=30):
        w.calls.append((method, params))
        sid = params.get("sessionId", "sid-new")
        return {"result": {"sessionId": sid}}

    w._rpc = fake_rpc
    return w


def _run(home, coro):
    with mock.patch("pathlib.Path.home", return_value=home):
        return asyncio.run(coro)


def test_marker_matches_main():
    src = (Path(__file__).parent.parent / "closecrab" / "main.py").read_text(encoding="utf-8")
    assert _MEMORY_MARKER.strip("\n") in src


def test_new_sends_append_load_does_not():
    home = Path(tempfile.mkdtemp())
    w = _worker(home, _prompt())
    assert _run(home, w._create_new_session())
    method, params = w.calls[-1]
    assert method == "session/new"
    assert params["_meta"]["antigravity"]["systemPrompt"]["append"] == _prompt()

    w2 = _worker(home, _prompt())
    assert _run(home, w2._try_load_session("sid-new", []))
    method, params = w2.calls[-1]
    assert method == "session/load"
    assert "_meta" not in params


def test_memory_change_still_loads():
    home = Path(tempfile.mkdtemp())
    assert _run(home, _worker(home, _prompt())._create_new_session())
    w = _worker(home, _prompt(memory="- 记忆 A\n- 记忆 B"))
    assert _run(home, w._try_load_session("sid-new", []))
    assert w.calls[-1][0] == "session/load"
    assert "_meta" not in w.calls[-1][1]


def test_rules_change_creates_new_by_default():
    home = Path(tempfile.mkdtemp())
    assert _run(home, _worker(home, _prompt())._create_new_session())
    w = _worker(home, _prompt(rules=RULES + "新规则。"))
    with mock.patch.object(jetski_acp, "_PROMPT_CHANGE_POLICY", "new"):
        assert not _run(home, w._try_load_session("sid-new", []))
    assert w.calls == []          # 连 load 都不发


def test_rules_change_keep_policy_loads():
    home = Path(tempfile.mkdtemp())
    assert _run(home, _worker(home, _prompt())._create_new_session())
    w = _worker(home, _prompt(rules=RULES + "新规则。"))
    with mock.patch.object(jetski_acp, "_PROMPT_CHANGE_POLICY", "keep"):
        assert _run(home, w._try_load_session("sid-new", []))
    assert "_meta" not in w.calls[-1][1]


def test_unrecorded_legacy_session_loads_without_append():
    home = Path(tempfile.mkdtemp())
    w = _worker(home, _prompt())
    assert _run(home, w._try_load_session("legacy-sid", []))
    assert w.calls[-1][0] == "session/load"
    assert "_meta" not in w.calls[-1][1]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
