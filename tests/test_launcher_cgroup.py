"""Tests for systemd transient-scope cgroup isolation in launcher.sh and run.sh.

All tests run against isolated temporary directories, temporary bot names,
temporary PID files, and temporary transient user systemd units (never touching
live bots, /tmp/closecrab-cron-daemon.pid, or jetski-hub.service).
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LAUNCHER_SRC = REPO_ROOT / "scripts" / "launcher.sh"
RUN_SRC = REPO_ROOT / "run.sh"

# 每个用例真起 launcher（固定 sleep 2 等启动），整文件二十来秒。
pytestmark = [pytest.mark.slow, pytest.mark.timeout(60)]

# ── 收尾：测试起的假 bot / 假 cron-daemon 一个都不许留 ─────────────────────────
# 以前只靠 finally 里的 `_kill_by_script_path(proj / "run.sh")`，但 launcher 是
# `cd proj && ./run.sh <bot>` 起的，命令行里是相对路径 `./run.sh`，按绝对路径 pgrep
# 永远匹配不上；`_kill_pidfile` 又只在 finally 跑到时才生效。外层超时把 pytest 杀掉
# （SIGKILL，finally 不执行）时，setsid 出去的假 run.sh 就成了孤儿一直睡着
# （线上见过 utbot-<pid>-lg-yes-0 / -lg-err-0）。
# 现在按「进程属于谁」认：用例给环境打上 _OWNER_ENV=<pytest pid>，子孙进程都继承；
# 每个用例结束按 tmp_path 扫 /proc 收掉，模块开始前再把「主人已经不在了」的残留收掉。
_OWNER_ENV = "CC_LAUNCHER_TEST_OWNER"
_LEGACY_NAME = re.compile(r"(?:run\.sh|launcher\.sh)\b.*\butbot[-_](\d+)")


def _proc_info(pid: int) -> tuple[str, str, str] | None:
    """(cwd, cmdline, environ)；读不到（进程没了 / 不是自己的）返回 None。"""
    base = f"/proc/{pid}"
    try:
        if os.stat(base).st_uid != os.getuid():
            return None
        cwd = os.readlink(f"{base}/cwd")
        with open(f"{base}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\0", b" ").decode(errors="replace")
        with open(f"{base}/environ", "rb") as f:
            env = f.read().decode(errors="replace")
    except OSError:
        return None
    return cwd, cmd, env


def _pids_matching(pred) -> list[int]:
    if not os.path.isdir("/proc"):
        return []
    me = {os.getpid(), os.getppid()}
    out = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) in me:
            continue
        info = _proc_info(int(name))
        if info and pred(*info):
            out.append(int(name))
    return out


def _kill_all(pids: list[int]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = []
        for p in pids:
            try:
                os.kill(p, sig)
                alive.append(p)
            except OSError:
                pass
        if not alive:
            return
        deadline = time.time() + 1.0
        while time.time() < deadline and any(_alive(p) for p in alive):
            time.sleep(0.05)
        pids = [p for p in alive if _alive(p)]


def _owner_dead(env: str, cwd: str, cmd: str) -> bool:
    """残留判定：进程的主人（起它的 pytest）已经不在了。只认测试沙箱里的进程。"""
    tmp_root = "/pytest-of-"
    if tmp_root not in cwd and tmp_root not in cmd:
        return False
    for item in env.split("\0"):
        if item.startswith(_OWNER_ENV + "="):
            owner = item.split("=", 1)[1]
            return owner.isdigit() and not _alive(int(owner))
    # 加标记之前的老残留：bot 名里带着当年 pytest 的 pid（utbot-<pid>-...）
    m = _LEGACY_NAME.search(cmd)
    return bool(m) and "/test_launcher" in cwd and not _alive(int(m.group(1)))


@pytest.fixture(scope="module", autouse=True)
def _sweep_stale_test_processes():
    _kill_all(_pids_matching(lambda cwd, cmd, env: _owner_dead(env, cwd, cmd)))
    yield


@pytest.fixture(autouse=True)
def _reap_sandbox_processes(tmp_path: Path, monkeypatch):
    """用例里所有 env=dict(os.environ, ...) 都会带上主人标记；结束时把 tmp_path 里起的进程全收掉。"""
    monkeypatch.setenv(_OWNER_ENV, str(os.getpid()))
    yield
    root = str(tmp_path)
    _kill_all(_pids_matching(lambda cwd, cmd, env: root in cwd or root in cmd or root in env))


def _make_exec(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        path.unlink()
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _extract_run_helpers() -> str:
    """Extract _SD_RUN_PREFIX .. _ensure_cron_daemon from run.sh without running loop."""
    text = RUN_SRC.read_text(encoding="utf-8")
    start = text.index("_SD_RUN_PREFIX=()")
    end = text.index("# ── Bot 重启循环")
    return text[start:end]


def _setup_sandbox(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    proj = tmp_path / "proj"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    proj.mkdir()
    home.mkdir()
    bin_dir.mkdir()
    (proj / "scripts").mkdir()
    shutil.copy2(LAUNCHER_SRC, proj / "scripts" / "launcher.sh")
    # Fake firestore-query.py supporting bot-exists / registry-set / status
    _make_exec(
        proj / "scripts" / "firestore-query.py",
        "#!/usr/bin/env python3\nimport sys\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "if cmd == 'status': print('mock-status-ok')\n"
        "sys.exit(0)\n",
    )
    # Fake run.sh that mimics real run.sh (records pid/pgid/sid/stdin/env, handles SIGTERM,
    # optionally spawns a fake cron-daemon via the real _ensure_cron_daemon helper).
    _make_exec(
        proj / "run.sh",
        "#!/usr/bin/env bash\n"
        'BOT="$1"\n'
        'SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
        'echo "FAKE_RUN_STARTED bot=$BOT pid=$$"\n'
        'echo "FAKE_RUN_STDERR bot=$BOT" >&2\n'
        'STDIN_TARGET="$(readlink /proc/self/fd/0 2>/dev/null || true)"\n'
        'python3 - "$BOT" "$STDIN_TARGET" <<\'PY\'\n'
        "import json, os, pathlib, sys\n"
        "bot, stdin_t = sys.argv[1], sys.argv[2]\n"
        "out = pathlib.Path(os.environ['HOME']) / '.claude' / 'closecrab' / bot / 'meta.json'\n"
        "out.parent.mkdir(parents=True, exist_ok=True)\n"
        "cg = pathlib.Path('/proc/self/cgroup').read_text().strip() if pathlib.Path('/proc/self/cgroup').exists() else ''\n"
        "out.write_text(json.dumps({\n"
        "  'pid': os.getppid(),\n"
        "  'pgid': os.getpgrp(),\n"
        "  'sid': os.getsid(0),\n"
        "  'cgroup': cg,\n"
        "  'stdin': stdin_t,\n"
        "  'marker': os.environ.get('CC_TEST_MARKER', ''),\n"
        "  'xdg': os.environ.get('XDG_RUNTIME_DIR'),\n"
        "  'dbus': os.environ.get('DBUS_SESSION_BUS_ADDRESS'),\n"
        "}))\n"
        "PY\n"
        'if [ -n "${CC_TEST_LAUNCH_CRON:-}" ]; then\n'
        '  source "$SCRIPT_DIR/run_helpers.sh"\n'
        '  BOT_NAME="$BOT"\n'
        '  _ensure_cron_daemon\n'
        'fi\n'
        'trap "exit 0" INT TERM\n'
        # launcher stop 发 SIGTERM 给整组：python 子进程退出，bash 随后 exit 0。
        'python3 -c "import signal, sys, time\n'
        'signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n'
        'signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n'
        'while True: time.sleep(0.2)"\n'
        'exit 0\n',
    )
    (proj / "run_helpers.sh").write_text(_extract_run_helpers(), encoding="utf-8")
    _make_exec(
        proj / "scripts" / "cron-daemon.py",
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, signal, sys, time\n"
        "pid_file = pathlib.Path(os.environ['CLOSECRAB_CRON_PID_FILE'])\n"
        "pid_file.write_text(str(os.getpid()))\n"
        "cg = pathlib.Path('/proc/self/cgroup').read_text().strip() if pathlib.Path('/proc/self/cgroup').exists() else ''\n"
        "meta = pid_file.with_suffix('.meta.json')\n"
        "meta.write_text(json.dumps({\n"
        "  'pid': os.getpid(), 'pgid': os.getpgrp(), 'sid': os.getsid(0),\n"
        "  'cgroup': cg, 'marker': os.environ.get('CC_TEST_MARKER', ''),\n"
        "  'xdg': os.environ.get('XDG_RUNTIME_DIR'),\n"
        "  'dbus': os.environ.get('DBUS_SESSION_BUS_ADDRESS'),\n"
        "}))\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "signal.signal(signal.SIGINT, lambda *_: sys.exit(0))\n"
        "try:\n"
        "  while True: time.sleep(0.2)\n"
        "finally:\n"
        "  pid_file.unlink(missing_ok=True)\n",
    )
    log_file = tmp_path / "sd-calls.log"
    return proj, home, bin_dir, log_file


def _install_fake_systemd_run(
    bin_dir: Path, log_file: Path, *, probe_rc: int = 0, reject_oom_policy: bool = False
) -> None:
    _make_exec(
        bin_dir / "systemd-run",
        f"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
with open({str(log_file)!r}, "a", encoding="utf-8") as fp:
    fp.write(json.dumps({{
        "args": args,
        "xdg": os.environ.get("XDG_RUNTIME_DIR"),
        "dbus": os.environ.get("DBUS_SESSION_BUS_ADDRESS"),
    }}) + "\\n")
if "--" not in args:
    sys.exit(2)
sd_opts = args[:args.index("--")]
if {reject_oom_policy!r} and any("OOMPolicy=" in a for a in sd_opts):
    sys.exit(1)
cmd = args[args.index("--") + 1:]
if cmd == ["true"]:
    sys.exit({probe_rc})
os.execvp(cmd[0], cmd)
""",
    )


def _install_fake_loginctl(bin_dir: Path, linger: str = "yes", rc: int = 0) -> None:
    _make_exec(
        bin_dir / "loginctl",
        f"#!/usr/bin/env bash\necho {linger!r}\nexit {rc}\n",
    )


def _kill_by_script_path(script_path: Path) -> None:
    """Safely kill any lingering process launched from an exact unique pytest temp path."""
    needle = str(script_path)
    assert "/pytest-of-" in needle or "/tmp/" in needle
    for _ in range(2):
        r = subprocess.run(["pgrep", "-f", needle], capture_output=True, text=True)
        pids = [int(x) for x in r.stdout.split() if x.isdigit() and int(x) != os.getpid()]
        if not pids:
            return
        for p in pids:
            try:
                os.kill(p, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.05)


def _install_fake_uname(bin_dir: Path, value: str) -> None:
    _make_exec(bin_dir / "uname", f"#!/usr/bin/env bash\necho {value}\n")


def _install_fake_systemctl_degraded(bin_dir: Path) -> None:
    _make_exec(
        bin_dir / "systemctl",
        "#!/usr/bin/env bash\n"
        'if [[ "${2:-}" == "is-system-running" ]]; then echo degraded; exit 1; fi\n'
        "exit 1\n",
    )


def _kill_pidfile(pidfile: Path) -> None:
    if not pidfile.exists():
        return
    try:
        pid = int(pidfile.read_text().strip())
    except (ValueError, OSError):
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _path_without(names: set[str], extra_bin: Path) -> str:
    """Create a symlink bin dir containing standard tools minus excluded names."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry or not os.path.isdir(entry):
            continue
        for fname in os.listdir(entry):
            if fname in names:
                continue
            dst = extra_bin / fname
            if dst.exists() or dst.is_symlink():
                continue
            src = os.path.join(entry, fname)
            if os.access(src, os.X_OK):
                try:
                    os.symlink(src, dst)
                except OSError:
                    pass
    return str(extra_bin)


def _wait_file(path: Path, timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and path.stat().st_size > 0:
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {path}")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_json_lines(path: Path) -> list[dict]:
    import json
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.mark.skipif(bool(os.environ.get("GITHUB_ACTIONS")),
                    reason="GitHub runner 的 systemd 用户会话与本机不同，假 systemd-run 的调用参数对不上；本机照常跑")
def test_launcher_uses_systemd_run_in_degraded_state_and_lifecycle(tmp_path: Path) -> None:
    import json
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_systemctl_degraded(bin_dir)
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=0)

    bot = f"utbot-{os.getpid()}-a"
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["CC_TEST_MARKER"] = "kept-env"
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    meta_file = home / ".claude" / "closecrab" / bot / "meta.json"
    nohup_file = home / ".claude" / "closecrab" / bot / "nohup.out"

    try:
        # start via _local_start
        r = subprocess.run(["bash", launcher, "_local_start", bot], env=env, capture_output=True, text=True, check=True)
        assert f"Bot '{bot}' started" in r.stdout
        _wait_file(meta_file)
        pid = int(pidfile.read_text().strip())
        meta = json.loads(meta_file.read_text())
        assert pid == meta["pid"]
        assert meta["pgid"] == pid
        assert meta["sid"] == pid
        assert meta["marker"] == "kept-env"
        if Path("/proc/self/fd/0").exists():
            assert meta["stdin"] == "/dev/null"

        ps_cmd = subprocess.check_output(["ps", "-o", "command=", "-p", str(pid)], text=True).strip()
        assert f"run.sh {bot}" in ps_cmd

        out_text = nohup_file.read_text()
        assert f"FAKE_RUN_STARTED bot={bot} pid={pid}" in out_text
        assert f"FAKE_RUN_STDERR bot={bot}" in out_text

        calls = _read_json_lines(log_file)
        assert len(calls) == 2  # probe + actual launch
        assert calls[0]["args"] == ["--user", "--scope", "--quiet", "--collect", "-p", "OOMPolicy=continue", "--", "true"]
        launch_args = calls[1]["args"]
        assert "--user" in launch_args and "--scope" in launch_args
        assert "--quiet" in launch_args and "--collect" in launch_args
        assert "-p" in launch_args and "OOMPolicy=continue" in launch_args
        unit_arg = next(a for a in launch_args if a.startswith("--unit="))
        unit1 = unit_arg.split("=", 1)[1]
        assert re.match(rf"^closecrab-{re.escape(bot)}-\d+-\d+$", unit1), unit1
        assert launch_args[launch_args.index("--") + 1:] == ["./run.sh", bot]

        # duplicate start is a no-op
        r_dup = subprocess.run(["bash", launcher, "_local_start", bot], env=env, capture_output=True, text=True, check=True)
        assert "already running" in r_dup.stdout
        assert int(pidfile.read_text().strip()) == pid
        assert len(_read_json_lines(log_file)) == 2

        # status shows PID
        r_st = subprocess.run(["bash", launcher, "status"], env=env, capture_output=True, text=True, check=True)
        assert f"{bot} (PID: {pid})" in r_st.stdout

        # restart replaces PID with a new supervisor and distinct unit name
        r_rs = subprocess.run(["bash", launcher, "restart", bot], env=env, capture_output=True, text=True, check=True)
        assert f"Bot '{bot}' stopped" in r_rs.stdout
        assert f"Bot '{bot}' started" in r_rs.stdout
        pid2 = int(pidfile.read_text().strip())
        assert pid2 != pid and _alive(pid2) and not _alive(pid)
        calls2 = _read_json_lines(log_file)
        unit2 = next(a for a in calls2[-1]["args"] if a.startswith("--unit=")).split("=", 1)[1]
        assert unit2 != unit1

        # stop cleanly terminates and removes pidfile
        r_stop = subprocess.run(["bash", launcher, "stop", bot], env=env, capture_output=True, text=True, check=True)
        assert f"Bot '{bot}' stopped" in r_stop.stdout
        assert not pidfile.exists()
        assert not _alive(pid2)
    finally:
        _kill_pidfile(pidfile)
        _kill_by_script_path(proj / "run.sh")


def test_launcher_fallback_when_systemd_run_probe_fails(tmp_path: Path) -> None:
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=1)

    bot = f"utbot-{os.getpid()}-fb1"
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        pid = int(pidfile.read_text().strip())
        assert _alive(pid)
        calls = _read_json_lines(log_file)
        assert len(calls) == 2  # probe_with_oom + probe_plain, then fell back
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
        assert not _alive(pid)
    finally:
        _kill_pidfile(pidfile)
        _kill_by_script_path(proj / "run.sh")


def test_launcher_fallback_when_systemd_run_missing_and_macos(tmp_path: Path) -> None:
    proj, home, bin_dir, _ = _setup_sandbox(tmp_path)
    clean_bin = tmp_path / "clean_bin"
    clean_bin.mkdir()
    _path_without({"systemd-run"}, clean_bin)
    _install_fake_uname(clean_bin, "Darwin")

    bot = f"utbot-{os.getpid()}-mac"
    env = dict(os.environ, HOME=str(home), PATH=str(clean_bin))
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        pid = int(pidfile.read_text().strip())
        assert _alive(pid)
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
        assert not _alive(pid)
    finally:
        _kill_pidfile(pidfile)


def test_launcher_macos_skips_systemd_run_even_if_present(tmp_path: Path) -> None:
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Darwin")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=0)

    bot = f"utbot-{os.getpid()}-mac2"
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        assert _read_json_lines(log_file) == []
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
    finally:
        _kill_pidfile(pidfile)

    # Verify _next_scope_unit sanitizes disallowed chars and increments sequence in same shell
    src = LAUNCHER_SRC.read_text(encoding="utf-8")
    start = src.index("_SD_RUN_PREFIX=()")
    end = src.index("_local_start()")
    snippet = tmp_path / "l_helpers.sh"
    snippet.write_text(src[start:end], encoding="utf-8")
    r = subprocess.run(
        ["bash", "-c", f'source "{snippet}"; _next_scope_unit "closecrab-a/b c"; echo "A=$_SD_UNIT"; _next_scope_unit "closecrab-a/b c"; echo "B=$_SD_UNIT"'],
        capture_output=True, text=True, check=True,
    )
    kv = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    assert kv["A"].startswith("closecrab-a-b-c-")
    assert kv["B"].startswith("closecrab-a-b-c-") and kv["B"].endswith("-2")
    assert kv["A"] != kv["B"]


def test_launcher_fallback_perl_without_setsid_or_systemd(tmp_path: Path) -> None:
    if shutil.which("perl") is None:
        pytest.skip("perl not installed")
    proj, home, _, _ = _setup_sandbox(tmp_path)
    clean_bin = tmp_path / "no_setsid_bin"
    clean_bin.mkdir()
    _path_without({"systemd-run", "setsid"}, clean_bin)
    _install_fake_uname(clean_bin, "Darwin")

    bot = f"utbot-{os.getpid()}-perl"
    env = dict(os.environ, HOME=str(home), PATH=str(clean_bin))
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        pid = int(pidfile.read_text().strip())
        assert _alive(pid)
        assert os.getpgid(pid) == pid
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
        assert not _alive(pid)
    finally:
        _kill_pidfile(pidfile)


def test_ensure_cron_daemon_uses_scope_and_is_idempotent_and_unique(tmp_path: Path) -> None:
    import json
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=0)
    cron_pidfile = tmp_path / "cron.pid"
    cron_meta = tmp_path / "cron.meta.json"

    env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CLOSECRAB_CRON_PID_FILE=str(cron_pidfile),
        CC_TEST_MARKER="cron-env-ok",
    )
    script = f"""
set -u
SCRIPT_DIR={str(proj)!r}
BOT_NAME=utbot
source "{proj / 'run_helpers.sh'}"
_ensure_cron_daemon
echo "U1=$_SD_UNIT"
for i in $(seq 1 50); do [ -f "{cron_pidfile}" ] && break; sleep 0.05; done
p1=$(cat "{cron_pidfile}")
# Second call while alive must be a no-op
_ensure_cron_daemon
p1b=$(cat "{cron_pidfile}")
[ "$p1" = "$p1b" ]
# Kill first and relaunch in the same shell (possibly same second) -> unique unit
kill -TERM "$p1" 2>/dev/null || true
for i in $(seq 1 50); do kill -0 "$p1" 2>/dev/null || break; sleep 0.05; done
rm -f "{cron_pidfile}" "{cron_meta}"
_ensure_cron_daemon
echo "U2=$_SD_UNIT"
"""
    try:
        r = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
        # Second run started in background; wait for both pidfile and meta from 2nd launch
        _wait_file(cron_pidfile)
        _wait_file(cron_meta)
        m = dict(line.split("=", 1) for line in r.stdout.splitlines() if line.startswith(("U1=", "U2=")))
        assert m["U1"].startswith("closecrab-cron-daemon-")
        assert m["U2"] != m["U1"]
        meta = json.loads(cron_meta.read_text())
        assert meta["marker"] == "cron-env-ok"
        calls = _read_json_lines(log_file)
        # 2 launches * (probe + launch) = 4; idempotent middle call made 0 calls
        assert len(calls) == 4
    finally:
        _kill_pidfile(cron_pidfile)
        _kill_by_script_path(proj / "scripts" / "cron-daemon.py")


def test_ensure_cron_daemon_fallback_when_probe_fails(tmp_path: Path) -> None:
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=1)
    cron_pidfile = tmp_path / "cron.pid"
    env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CLOSECRAB_CRON_PID_FILE=str(cron_pidfile),
    )
    try:
        subprocess.run(
            ["bash", "-c", f'SCRIPT_DIR={str(proj)!r}; BOT_NAME=ut; source "{proj / "run_helpers.sh"}"; _ensure_cron_daemon'],
            env=env, check=True, capture_output=True,
        )
        _wait_file(cron_pidfile)
        cpid = int(cron_pidfile.read_text().strip())
        assert _alive(cpid)
        assert len(_read_json_lines(log_file)) == 2  # probe_with_oom + probe_plain
    finally:
        _kill_pidfile(cron_pidfile)
        _kill_by_script_path(proj / "scripts" / "cron-daemon.py")


def test_unit_name_sanitization_and_unset_xdg_dbus(tmp_path: Path) -> None:
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=0)
    bot = f"utbot_{os.getpid()}"
    env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
    env["HOME"] = str(home)
    env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    rt = Path(f"/run/user/{os.getuid()}")
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        calls = _read_json_lines(log_file)
        if rt.is_dir():
            assert calls[0]["xdg"] == str(rt)
            if (rt / "bus").is_socket():
                assert calls[0]["dbus"] == f"unix:path={rt}/bus"
            # Auto-filled XDG/DBUS must be stripped before exec'ing run.sh
            import json
            meta_file = home / ".claude" / "closecrab" / bot / "meta.json"
            _wait_file(meta_file)
            meta = json.loads(meta_file.read_text())
            assert meta["xdg"] is None
            if (rt / "bus").is_socket():
                assert meta["dbus"] is None
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
    finally:
        _kill_pidfile(pidfile)
        _kill_by_script_path(proj / "run.sh")

    # Verify _next_scope_unit sanitizes disallowed chars and increments sequence in same shell
    src = LAUNCHER_SRC.read_text(encoding="utf-8")
    start = src.index("_SD_RUN_PREFIX=()")
    end = src.index("_local_start()")
    snippet = tmp_path / "l_helpers.sh"
    snippet.write_text(src[start:end], encoding="utf-8")
    r = subprocess.run(
        ["bash", "-c", f'source "{snippet}"; _next_scope_unit "closecrab-a/b c"; echo "A=$_SD_UNIT"; _next_scope_unit "closecrab-a/b c"; echo "B=$_SD_UNIT"'],
        capture_output=True, text=True, check=True,
    )
    kv = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    assert kv["A"].startswith("closecrab-a-b-c-")
    assert kv["B"].startswith("closecrab-a-b-c-") and kv["B"].endswith("-2")
    assert kv["A"] != kv["B"]


def _real_user_systemd_available() -> bool:
    if sys.platform != "linux" or shutil.which("systemd-run") is None or shutil.which("systemctl") is None:
        return False
    env = dict(os.environ)
    rt = f"/run/user/{os.getuid()}"
    if not env.get("XDG_RUNTIME_DIR") and os.path.isdir(rt):
        env["XDG_RUNTIME_DIR"] = rt
    if not env.get("DBUS_SESSION_BUS_ADDRESS") and os.path.exists(f"{rt}/bus"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={rt}/bus"
    r = subprocess.run(
        ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--", "true"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
    )
    return r.returncode == 0


@pytest.mark.integration  # 真起 user systemd 的 transient unit，默认不跑
@pytest.mark.parametrize("hub_exit_mode", ["stop", "exit42"])
def test_real_cgroup_escape_from_control_group_service(tmp_path: Path, hub_exit_mode: str) -> None:
    import json
    # 以前是模块级 skipif：收集阶段就真调一次 systemd-run，哪怕这个用例根本没选中
    if not _real_user_systemd_available():
        pytest.skip("real systemd --user unavailable")
    proj, home, _, _ = _setup_sandbox(tmp_path)
    bot = f"cc-cgtest-{os.getpid()}-{hub_exit_mode}"
    parent_unit = f"cc-fake-hub-{os.getpid()}-{hub_exit_mode}.service"
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    meta_file = home / ".claude" / "closecrab" / bot / "meta.json"
    cron_pidfile = tmp_path / "cron.pid"
    cron_meta_file = tmp_path / "cron.meta.json"
    hub_info = tmp_path / "hub.info"
    hub_done = tmp_path / "hub.done"

    tail = "exit 42" if hub_exit_mode == "exit42" else "while true; do sleep 0.5; done"
    hub_script = _make_exec(
        tmp_path / "fake-hub.sh",
        f"""#!/usr/bin/env bash
set -euo pipefail
cat /proc/self/cgroup > {str(hub_info)!r}
export HOME={str(home)!r}
export CC_TEST_MARKER=real-escape
export CC_TEST_LAUNCH_CRON=1
export CLOSECRAB_CRON_PID_FILE={str(cron_pidfile)!r}
bash {str(proj / 'scripts' / 'launcher.sh')!r} _local_start {bot!r} > {str(tmp_path / 'launcher.out')!r} 2>&1
echo ok > {str(hub_done)!r}
{tail}
""",
    )
    try:
        subprocess.run(
            [
                "systemd-run", "--user", "--quiet", "--collect",
                f"--unit={parent_unit}",
                "--property=Type=simple",
                "--property=KillMode=control-group",
                "--property=Delegate=yes",
                "--property=DelegateSubgroup=server",
                "--property=Restart=no",
                "--", str(hub_script),
            ],
            stdin=subprocess.DEVNULL, check=True, timeout=15,
        )
        _wait_file(hub_done, timeout=10.0)
        _wait_file(meta_file, timeout=5.0)
        _wait_file(cron_meta_file, timeout=5.0)

        hub_cg = hub_info.read_text().strip()
        assert parent_unit in hub_cg

        bot_pid = int(pidfile.read_text().strip())
        bot_meta = json.loads(meta_file.read_text())
        cron_pid = int(cron_pidfile.read_text().strip())
        cron_meta = json.loads(cron_meta_file.read_text())

        assert bot_pid == bot_meta["pid"]
        assert bot_meta["pgid"] == bot_pid == bot_meta["sid"]
        assert parent_unit not in bot_meta["cgroup"]
        assert re.search(rf"closecrab-{re.escape(bot)}-\d+-\d+\.scope$", bot_meta["cgroup"]), bot_meta["cgroup"]
        bot_scope = bot_meta["cgroup"].rsplit("/", 1)[-1]
        assert subprocess.check_output(
            ["systemctl", "--user", "show", bot_scope, "-p", "OOMPolicy", "--value"],
            stdin=subprocess.DEVNULL, text=True,
        ).strip() == "continue"

        assert parent_unit not in cron_meta["cgroup"]
        assert cron_meta["cgroup"] != bot_meta["cgroup"]
        assert re.search(r"closecrab-cron-daemon-\d+-\d+(?:-\d+)?\.scope$", cron_meta["cgroup"]), cron_meta["cgroup"]
        cron_scope = cron_meta["cgroup"].rsplit("/", 1)[-1]
        assert subprocess.check_output(
            ["systemctl", "--user", "show", cron_scope, "-p", "OOMPolicy", "--value"],
            stdin=subprocess.DEVNULL, text=True,
        ).strip() == "continue"
        assert cron_meta["marker"] == "real-escape"

        if hub_exit_mode == "stop":
            subprocess.run(["systemctl", "--user", "stop", parent_unit], stdin=subprocess.DEVNULL, check=True, timeout=15)
        else:
            # Wait for parent service to finish exiting with 42 and be killed/collected
            deadline = time.time() + 10.0
            while time.time() < deadline:
                st = subprocess.run(
                    ["systemctl", "--user", "is-active", parent_unit],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                ).stdout.strip()
                if st in ("inactive", "failed"):
                    break
                time.sleep(0.1)
        time.sleep(0.5)

        assert _alive(bot_pid), "bot was killed when parent service stopped/exited!"
        assert _alive(cron_pid), "cron-daemon was killed when parent service stopped/exited!"

        # Stopping bot via launcher must leave cron-daemon alive
        env = dict(os.environ, HOME=str(home))
        subprocess.run(["bash", str(proj / "scripts" / "launcher.sh"), "_local_stop", bot], env=env, check=True, capture_output=True)
        assert not _alive(bot_pid)
        assert _alive(cron_pid), "cron-daemon should survive stopping the bot that started it!"
    finally:
        _kill_pidfile(pidfile)
        _kill_pidfile(cron_pidfile)
        _kill_by_script_path(proj / "run.sh")
        _kill_by_script_path(proj / "scripts" / "cron-daemon.py")
        subprocess.run(["systemctl", "--user", "stop", parent_unit], stdin=subprocess.DEVNULL, capture_output=True)
        subprocess.run(["systemctl", "--user", "reset-failed", parent_unit], stdin=subprocess.DEVNULL, capture_output=True)


def test_launcher_oom_policy_fallback_on_old_systemd(tmp_path: Path) -> None:
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=0, reject_oom_policy=True)

    bot = f"utbot-{os.getpid()}-oldsd"
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        pid = int(pidfile.read_text().strip())
        assert _alive(pid)
        calls = _read_json_lines(log_file)
        assert len(calls) == 3  # probe_with_oom (fail) + probe_plain (ok) + launch_plain
        assert any("OOMPolicy=continue" in a for a in calls[0]["args"])
        assert not any("OOMPolicy=" in a for a in calls[1]["args"])
        assert not any("OOMPolicy=" in a for a in calls[2]["args"])
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
        assert not _alive(pid)
    finally:
        _kill_pidfile(pidfile)
        _kill_by_script_path(proj / "run.sh")


@pytest.mark.parametrize(
    "linger,linger_rc,in_user_svc,expect_scope",
    [
        ("no", 0, False, False),
        ("no", 0, True, True),
        ("yes", 0, False, True),
        ("", 1, False, False),
        ("", 1, True, True),
    ],
)
def test_launcher_linger_guard(
    tmp_path: Path, linger: str, linger_rc: int, in_user_svc: bool, expect_scope: bool
) -> None:
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, linger, rc=linger_rc)
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=0)
    uid = os.getuid()
    cg_file = tmp_path / "self.cgroup"
    if in_user_svc:
        cg_file.write_text(f"0::/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/jetski-hub.service/server\n")
    else:
        cg_file.write_text(f"0::/user.slice/user-{uid}.slice/session-12.scope\n")

    bot = f"utbot-{os.getpid()}-lg-{linger or 'err'}-{int(in_user_svc)}"
    env = dict(
        os.environ,
        HOME=str(home),
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CLOSECRAB_SELF_CGROUP_FILE=str(cg_file),
    )
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        assert _alive(int(pidfile.read_text().strip()))
        calls = _read_json_lines(log_file)
        assert len(calls) == (2 if expect_scope else 0), (linger, linger_rc, in_user_svc, calls)
        subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True)
    finally:
        _kill_pidfile(pidfile)
        _kill_by_script_path(proj / "run.sh")


def test_cron_daemon_oom_policy_fallback_and_linger_and_env_unset(tmp_path: Path) -> None:
    import json
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    uid = os.getuid()
    cg_session = tmp_path / "cg.session"
    cg_session.write_text(f"0::/user.slice/user-{uid}.slice/session-99.scope\n")
    cron_pidfile = tmp_path / "cron.pid"
    cron_meta = tmp_path / "cron.meta.json"

    base_env = {k: v for k, v in os.environ.items() if k not in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")}
    base_env.update(
        HOME=str(home),
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CLOSECRAB_CRON_PID_FILE=str(cron_pidfile),
        CLOSECRAB_SELF_CGROUP_FILE=str(cg_session),
    )
    invoke = f'SCRIPT_DIR={str(proj)!r}; BOT_NAME=ut; source "{proj / "run_helpers.sh"}"; _ensure_cron_daemon'
    try:
        # 1) Linger=no outside user@UID.service -> skip systemd-run
        _install_fake_loginctl(bin_dir, "no")
        _install_fake_systemd_run(bin_dir, log_file, probe_rc=0)
        subprocess.run(["bash", "-c", invoke], env=base_env, check=True, capture_output=True)
        _wait_file(cron_pidfile)
        assert _read_json_lines(log_file) == []
        _kill_by_script_path(proj / "scripts" / "cron-daemon.py")
        cron_pidfile.unlink(missing_ok=True)
        cron_meta.unlink(missing_ok=True)

        # 2) Linger=yes + old systemd rejecting OOMPolicy + unset XDG/DBUS -> plain scope, no env leak
        _install_fake_loginctl(bin_dir, "yes")
        _install_fake_systemd_run(bin_dir, log_file, probe_rc=0, reject_oom_policy=True)
        subprocess.run(["bash", "-c", invoke], env=base_env, check=True, capture_output=True)
        _wait_file(cron_meta)
        calls = _read_json_lines(log_file)
        assert len(calls) == 3
        assert any("OOMPolicy=continue" in a for a in calls[0]["args"])
        assert not any("OOMPolicy=" in a for a in calls[2]["args"])
        meta = json.loads(cron_meta.read_text())
        assert meta["xdg"] is None
        assert meta["dbus"] is None
    finally:
        _kill_pidfile(cron_pidfile)
        _kill_by_script_path(proj / "scripts" / "cron-daemon.py")


def test_can_use_user_systemd_identical_in_launcher_and_run() -> None:
    def _extract(path: Path) -> str:
        text = path.read_text(encoding="utf-8")
        m = re.search(r"(_SD_RUN_PREFIX=\(\)\n_SD_UNSET_ARGS=\(\)\n_SD_UNIT=\"\"\n.*?\n\})", text, flags=re.S)
        assert m, f"block not found in {path}"
        return m.group(1)

    assert _extract(LAUNCHER_SRC) == _extract(RUN_SRC)


def _graceful_run_sh(proj: Path, marker: Path) -> None:
    """跟真 run.sh 一样：bash 本身不 trap，前台跑一个接 SIGTERM 做「优雅关闭」的 python。
    python 收到 TERM 后先睡 1.5 秒（模拟 core.shutdown 停 worker）再写标记、exit 143。
    launcher 要是只等 run.sh 或者在这之前就 kill -9，标记就不会出现。"""
    _make_exec(
        proj / "run.sh",
        "#!/usr/bin/env bash\n"
        'python3 -c "import signal, sys, time\n'
        "def _bye(*_):\n"
        "    time.sleep(1.5)\n"
        f"    open({str(marker)!r}, 'w').write('graceful')\n"
        "    sys.exit(143)\n"
        "signal.signal(signal.SIGTERM, _bye)\n"
        'while True: time.sleep(0.2)"\n',
    )


def test_launcher_stop_is_graceful(tmp_path: Path) -> None:
    """`launcher stop` 要让 main.py 的优雅关闭跑完：以前发 SIGINT，而 `_local_start` 以后台任务起的
    run.sh 进来时 SIGINT 就是 SIG_IGN（线上 SigIgn=0x7），信号等于没发，总是 5 秒后 kill -9 整组。
    现在发 SIGTERM（143＝不重启）并等整组退出。"""
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=1)   # 走 setsid 回退，和没开 linger 的机器一样
    marker = tmp_path / "graceful"
    _graceful_run_sh(proj, marker)
    bot = f"utbot-{os.getpid()}-graceful"
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        pid = int(pidfile.read_text().strip())
        r = subprocess.run(["bash", launcher, "stop", bot], env=env, check=True, capture_output=True, text=True)
        assert "Force killing" not in r.stdout, r.stdout
        assert marker.read_text() == "graceful", "bot 的优雅关闭没跑完（被 kill -9 收的）"
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
    finally:
        _kill_pidfile(pidfile)


def test_launcher_stop_all_stops_running_bots(tmp_path: Path) -> None:
    """`launcher stop all`：以前在顶层写了 `local name=...`，bash 报错、name 为空，一个都不停。"""
    proj, home, bin_dir, log_file = _setup_sandbox(tmp_path)
    _install_fake_uname(bin_dir, "Linux")
    _install_fake_loginctl(bin_dir, "yes")
    _install_fake_systemd_run(bin_dir, log_file, probe_rc=1)
    marker = tmp_path / "graceful"
    _graceful_run_sh(proj, marker)
    bot = f"utbot-{os.getpid()}-stopall"
    env = dict(os.environ, HOME=str(home), PATH=f"{bin_dir}:{os.environ['PATH']}")
    launcher = str(proj / "scripts" / "launcher.sh")
    pidfile = home / ".claude" / "closecrab" / bot / "bot.pid"
    try:
        subprocess.run(["bash", launcher, "_local_start", bot], env=env, check=True, capture_output=True)
        r = subprocess.run(["bash", launcher, "stop", "all"], env=env, capture_output=True, text=True)
        assert "can only be used in a function" not in r.stderr, r.stderr
        assert f"Bot '{bot}' stopped" in r.stdout, r.stdout + r.stderr
        assert marker.read_text() == "graceful"
        assert not pidfile.exists()
    finally:
        _kill_pidfile(pidfile)
