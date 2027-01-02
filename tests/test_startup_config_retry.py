"""启动时读 Firestore 配置失败：分清「真配置错误」和「暂时读不到」。

以前 `main._load_bot_config` 接住任何异常都 `sys.exit(1)`，而 1 按 run.sh 的约定是
「配置错误、不重启」—— 开机 @reboot 时网络还没通，bot 就永远起不来。现在：

- bot 文档不存在 / 文档内容解析不了 → 仍 exit 1；
- 网络 / 超时 / 5xx / 权限暂时失败 → 进程内退避重试，仍不行 exit 75（EX_TEMPFAIL），run.sh 重启；
- run.sh 对 75 重启、计入连续失败（>10 次照样停）、不打 `.dirty_restart`。
"""

import os
import socket
import subprocess
from pathlib import Path

import pytest
from google.api_core import exceptions as gexc
from google.auth import exceptions as aexc

from closecrab import main as M
from closecrab.infra import config_store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _loader(seq):
    """按顺序返回 / 抛出 seq 里的东西的假 load_bot_config_from_firestore，并记调用次数。"""
    calls = []

    def fake(bot_name):
        calls.append(bot_name)
        item = seq[min(len(calls), len(seq)) - 1]
        if isinstance(item, BaseException):
            raise item
        return item

    return fake, calls


def _run(monkeypatch, seq, delays=(2, 4, 8)):
    fake, calls = _loader(seq)
    monkeypatch.setattr(config_store, "load_bot_config_from_firestore", fake)
    slept = []
    try:
        cfg = M._load_bot_config("bot1", retry_delays=delays, sleep=slept.append)
        code = None
    except SystemExit as e:
        cfg, code = None, e.code
    return cfg, code, calls, slept


# ── 1. 分类 ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("exc", [
    gexc.ServiceUnavailable("503"),
    gexc.DeadlineExceeded("timeout"),
    gexc.InternalServerError("500"),
    gexc.TooManyRequests("429"),
    gexc.ResourceExhausted("quota"),
    gexc.PermissionDenied("403"),
    gexc.Unauthenticated("401"),
    gexc.RetryError("gave up", cause=gexc.ServiceUnavailable("503")),
    aexc.TransportError("metadata server unreachable"),
    aexc.RefreshError("token"),
    aexc.DefaultCredentialsError("could not determine credentials"),
    ConnectionError("refused"),
    TimeoutError("timed out"),
    socket.gaierror(-3, "Temporary failure in name resolution"),
])
def test_transient_errors(exc):
    assert M._is_transient_config_error(exc)


@pytest.mark.parametrize("exc", [
    KeyError("name"),
    TypeError("'NoneType' object is not subscriptable"),
    ValueError("bad value"),
    AttributeError("x"),
    gexc.NotFound("404"),
    gexc.InvalidArgument("400"),
])
def test_config_errors_are_not_transient(exc):
    assert not M._is_transient_config_error(exc)


def test_wrapped_transient_cause_counts():
    try:
        try:
            raise socket.gaierror(-3, "dns")
        except socket.gaierror as inner:
            raise RuntimeError("wrapper") from inner
    except RuntimeError as outer:
        assert M._is_transient_config_error(outer)


# ── 2. _load_bot_config 的行为 ───────────────────────────────────────────

def test_ok_first_try(monkeypatch):
    cfg, code, calls, slept = _run(monkeypatch, [{"name": "bot1"}])
    assert cfg == {"name": "bot1"} and code is None
    assert calls == ["bot1"] and slept == []


def test_not_found_exits_1_without_retry(monkeypatch):
    cfg, code, calls, slept = _run(monkeypatch, [None])
    assert code == 1 and len(calls) == 1 and slept == []


def test_malformed_doc_exits_1_without_retry(monkeypatch):
    cfg, code, calls, slept = _run(monkeypatch, [KeyError("channels")])
    assert code == 1 and len(calls) == 1 and slept == []


def test_transient_then_ok_retries_with_backoff(monkeypatch):
    seq = [gexc.ServiceUnavailable("503"), aexc.TransportError("no route"), {"name": "bot1"}]
    cfg, code, calls, slept = _run(monkeypatch, seq)
    assert cfg == {"name": "bot1"} and code is None
    assert len(calls) == 3 and slept == [2, 4]


def test_transient_then_not_found_is_still_config_error(monkeypatch):
    cfg, code, calls, slept = _run(monkeypatch, [gexc.DeadlineExceeded("t"), None])
    assert code == 1 and len(calls) == 2 and slept == [2]


def test_transient_forever_exits_tempfail(monkeypatch, capsys):
    cfg, code, calls, slept = _run(monkeypatch, [gexc.DeadlineExceeded("t")])
    assert code == M.EXIT_CONFIG_TEMPFAIL == 75
    assert len(calls) == 4 and slept == [2, 4, 8]     # 首次 ＋ 3 次重试
    assert "exit 75" in capsys.readouterr().err


def test_default_delays_total_about_a_minute():
    assert sum(M._CONFIG_READ_RETRY_DELAYS) <= 90
    assert M._CONFIG_READ_RETRY_DELAYS == tuple(sorted(M._CONFIG_READ_RETRY_DELAYS))


# ── 3. run.sh 对退出码的处理（抽出重启循环真跑，python3 / sleep 换成桩） ───────

def _restart_loop_src() -> str:
    src = (REPO_ROOT / "run.sh").read_text()
    start = src.index("FAIL_COUNT=0\n\nwhile true; do")
    end = src.index("\ndone", start) + len("\ndone")
    return src[start:end]


def _run_loop(tmp_path: Path, codes: list[int]):
    """跑 run.sh 的重启循环：假 python3 依次按 codes 退出（用完就一直用最后一个）。"""
    home = tmp_path / "home"
    (home / ".claude/closecrab/bot1").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "n"
    state.write_text("0")
    (bin_dir / "python3").write_text(
        "#!/bin/bash\n"
        f"n=$(cat '{state}'); n=$((n+1)); echo $n > '{state}'\n"
        f"codes=({' '.join(map(str, codes))})\n"
        "i=$((n-1)); [ $i -ge ${#codes[@]} ] && i=$((${#codes[@]}-1))\n"
        "exit ${codes[$i]}\n")
    (bin_dir / "sleep").write_text(f"#!/bin/bash\necho \"$1\" >> '{tmp_path}/slept'\n")
    for f in ("python3", "sleep"):
        os.chmod(bin_dir / f, 0o755)
    script = (
        "set -u\nBOT_NAME=bot1\n"
        "_source_local_env() { :; }\n_ensure_cron_daemon() { :; }\n"
        + _restart_loop_src() + "\n")
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    runs = int(state.read_text())
    slept = (tmp_path / "slept").read_text().split() if (tmp_path / "slept").exists() else []
    dirty = (home / ".claude/closecrab/bot1/.dirty_restart").exists()
    return r, runs, slept, dirty


def test_run_sh_restarts_on_75_without_dirty_flag(tmp_path):
    r, runs, slept, dirty = _run_loop(tmp_path, [75, 75, 143])
    assert runs == 3, r.stdout + r.stderr
    assert slept == ["30", "30"]
    assert not dirty
    assert "temporarily unreadable (exit 75)" in r.stdout


def test_run_sh_75_still_hits_failure_cap(tmp_path):
    r, runs, slept, dirty = _run_loop(tmp_path, [75])
    assert runs == 10, r.stdout + r.stderr          # FAIL_COUNT 到 10 就停
    assert "Too many failures" in r.stdout


def test_run_sh_exit_1_still_not_restarted(tmp_path):
    r, runs, slept, dirty = _run_loop(tmp_path, [1])
    assert runs == 1 and slept == []
    assert "config error (exit 1)" in r.stdout


def test_run_sh_other_crash_still_marks_dirty(tmp_path):
    r, runs, slept, dirty = _run_loop(tmp_path, [2, 143])
    assert runs == 2 and dirty


def test_exit_code_documented():
    assert "| `75` |" in (REPO_ROOT / "CLAUDE.md").read_text()
    assert "`75` = 启动时暂时读不到 Firestore 配置" in (REPO_ROOT / ".claude/rules/deploy.md").read_text()
