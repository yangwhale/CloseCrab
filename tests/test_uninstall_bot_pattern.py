"""`uninstall.sh` 第 1 步找在跑的 bot：进程匹配模式要跟 run.sh 的真实启动命令对得上。

以前写的是 `python3 -m closecrab\\.main`，而 run.sh 起的是 `python3 -m closecrab --bot <name>`，
一个都找不到。**这里绝不执行 uninstall.sh**（它会删装好的东西、停本机所有 bot）：
只读出模式，对 run.sh 的命令行做匹配，再用一个命令行一模一样、实际只是 sleep 的假进程跑一次
只读的 `pgrep -f`。
"""
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UNINSTALL = (ROOT / "uninstall.sh").read_text(encoding="utf-8")
RUN_SH = (ROOT / "run.sh").read_text(encoding="utf-8")


def _pattern() -> str:
    m = re.search(r"^BOT_PROC_PATTERN='([^']+)'$", UNINSTALL, re.M)
    assert m, "uninstall.sh 要把进程匹配模式写在 BOT_PROC_PATTERN 一处"
    return m.group(1)


def test_every_pgrep_uses_the_single_pattern():
    pgreps = re.findall(r"pgrep -f (\S+)", UNINSTALL)
    assert pgreps and all(p == '"$BOT_PROC_PATTERN"' for p in pgreps), pgreps


def test_pattern_matches_run_sh_launch_command():
    m = re.search(r'^\s*(python3 -m closecrab --bot "\$BOT_NAME")', RUN_SH, re.M)
    assert m, "run.sh 的启动命令变了：同步改 uninstall.sh 的 BOT_PROC_PATTERN 和这个测试"
    cmdline = m.group(1).replace('"$BOT_NAME"', "jarvis")
    assert re.search(_pattern(), cmdline)
    assert not re.search(r"python3 -m closecrab\.main", cmdline)   # 旧模式确实对不上


def test_pattern_matches_macos_framework_python():
    # macOS：python3 是 framework shim，真进程的 argv[0] 是 …/Python
    mac = "/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python -m closecrab --bot jarvis"
    assert re.search(_pattern(), mac)
    assert not re.search(_pattern(), "sh -c : python3 -m closecrab --bot jarvis")   # 旁边的 shell 不算


@pytest.mark.skipif(not shutil.which("pgrep"), reason="没有 pgrep")
def test_pgrep_finds_process_with_run_sh_cmdline(tmp_path):
    # 假包 closecrab：`python3 -m closecrab --bot <name>` 只是睡着，命令行跟真 bot 一模一样
    pkg = tmp_path / "closecrab"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "__main__.py").write_text("import time\ntime.sleep(30)\n")
    py3 = shutil.which("python3") or sys.executable
    proc = subprocess.Popen(["python3", "-m", "closecrab", "--bot", "utbot-uninstall-probe"],
                            cwd=tmp_path, env={"PATH": str(Path(py3).parent), "PYTHONPATH": ""},
                            stdin=subprocess.DEVNULL)
    # 命令行里只是「带着这串字」的 shell 不能被当成 bot（模式锚在行首）
    bystander = subprocess.Popen(["sh", "-c", "sleep 30; : python3 -m closecrab --bot utbot-uninstall-probe"],
                                 stdin=subprocess.DEVNULL)
    try:
        time.sleep(0.5)
        assert proc.poll() is None and bystander.poll() is None
        out = subprocess.run(["pgrep", "-f", _pattern()], capture_output=True, text=True).stdout.split()
        assert str(proc.pid) in out
        assert str(bystander.pid) not in out
    finally:
        for p in (proc, bystander):
            p.kill()
            p.wait(5)
