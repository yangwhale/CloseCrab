#!/usr/bin/env python3
"""JetskiACPWorker macOS / agy 兼容单元测试。

跑法：`python3 test_jetski_macos.py` 或 `pytest test_jetski_macos.py`
"""
import os
import subprocess
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from closecrab.workers import jetski_acp as J  # noqa: E402
from closecrab.workers.jetski_acp import (  # noqa: E402
    DEFAULT_JETSKI_BIN,
    JetskiACPWorker,
    _MACOS_JETSKI_BIN,
    _parse_ps_etime,
    _resolve_jetski_bin,
)


def test_parse_ps_etime():
    assert _parse_ps_etime("04:59") == 299.0
    assert _parse_ps_etime("05:01") == 301.0
    assert _parse_ps_etime("1:02:03") == 3723.0
    assert _parse_ps_etime("2-01:00:05") == 2 * 86400 + 3605.0


def test_resolve_bin_darwin_prefers_usr_local():
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch.object(sys, "platform", "darwin"), \
            mock.patch("os.access", side_effect=lambda p, m: p == _MACOS_JETSKI_BIN), \
            mock.patch("shutil.which", return_value="/Users/x/.jetski/jetski/bin/jetski"):
        os.environ.pop("JETSKI_BIN", None)
        assert _resolve_jetski_bin() == _MACOS_JETSKI_BIN


def test_resolve_bin_darwin_falls_back_to_agy():
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch.object(sys, "platform", "darwin"), \
            mock.patch("os.access", return_value=False), \
            mock.patch("shutil.which", side_effect=lambda n: "/opt/homebrew/bin/agy" if n == "agy" else None):
        os.environ.pop("JETSKI_BIN", None)
        assert _resolve_jetski_bin() == "/opt/homebrew/bin/agy"


def test_resolve_bin_linux_unchanged():
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch.object(sys, "platform", "linux"), \
            mock.patch("shutil.which", return_value=None):
        os.environ.pop("JETSKI_BIN", None)
        assert _resolve_jetski_bin() == DEFAULT_JETSKI_BIN


def test_build_cmd_internal_vs_agy():
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("JETSKI_INTERNAL", None)
        w_jetski = JetskiACPWorker(jetski_bin="/usr/local/bin/jetski", bot_name="")
        assert w_jetski._build_cmd() == [
            "/usr/local/bin/jetski", "acp", "--is_google_internal", "--dangerously-skip-permissions"
        ]
        w_agy = JetskiACPWorker(jetski_bin="/Users/x/.local/bin/agy", bot_name="")
        assert w_agy._build_cmd() == [
            "/Users/x/.local/bin/agy", "acp", "--dangerously-skip-permissions"
        ]

    with mock.patch.dict(os.environ, {"JETSKI_INTERNAL": "0"}):
        assert w_jetski._build_cmd() == [
            "/usr/local/bin/jetski", "acp", "--dangerously-skip-permissions"
        ]
    with mock.patch.dict(os.environ, {"JETSKI_INTERNAL": "1"}):
        assert w_agy._build_cmd() == [
            "/Users/x/.local/bin/agy", "acp", "--is_google_internal", "--dangerously-skip-permissions"
        ]


def test_watchdog_macos_kills_timed_out_shell_subtree_only():
    w = JetskiACPWorker(jetski_bin="/usr/local/bin/jetski", bot_name="")
    w._proc = mock.Mock(pid=100, returncode=None)
    w._prompt_done = False

    ps_out = "\n".join([
        "  100     1 10:00 /usr/local/bin/jetski",
        "  200   100 09:50 /usr/local/bin/node",       # long-lived MCP: keep
        "  201   100 00:15 /bin/zsh",                  # fresh shell: keep
        "  202   100 06:00 /bin/zsh",                  # timed-out shell: kill
        "  203   202 05:59 /usr/bin/sleep",            # child of timed-out shell: kill
        "  300     1 20:00 /bin/bash",                 # unrelated process: keep
    ])
    fake_ps = subprocess.CompletedProcess(["ps"], 0, stdout=ps_out, stderr="")
    killed = []

    with mock.patch("os.path.isdir", return_value=False), \
            mock.patch.object(J, "_CMD_TIMEOUT", 300.0), \
            mock.patch("subprocess.run", return_value=fake_ps) as run_mock, \
            mock.patch.object(w, "_kill", side_effect=lambda pid, why: killed.append(pid)):
        w._watchdog()
        assert killed == [202, 203]
        assert run_mock.call_count == 1
        # Second call within 5s is throttled and does not respawn ps
        w._watchdog()
        assert run_mock.call_count == 1


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
