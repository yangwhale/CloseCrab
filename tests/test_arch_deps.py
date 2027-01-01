"""scripts/arch-deps.py 的自测：在临时目录里造一个小 closecrab 包，核对四个子命令的判断。

不碰真仓库的代码，只验证脚本本身：循环、分层违规（含基线）、搬迁表预演、import 核对。
"""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "arch-deps.py"


def _load():
    spec = importlib.util.spec_from_file_location("arch_deps", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pkg(tmp: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    for d in {p.parent for p in tmp.rglob("*.py")}:
        (d / "__init__.py").touch()
    return tmp


def _run(*args, root: Path):
    return subprocess.run([sys.executable, str(SCRIPT), *args, "--root", str(root)],
                          capture_output=True, text=True, timeout=60)


def test_edge_kinds_and_cycles(tmp_path):
    root = _pkg(tmp_path, {
        "closecrab/core/a.py": "from closecrab.core import b\n",
        "closecrab/core/b.py": "def f():\n    from closecrab.core import a\n",
        "closecrab/core/c.py": "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from closecrab.core import a\n",
    })
    m = _load()
    _, edges = m.scan(root)
    kinds = {(e["src"], e["dst"]): e["kind"] for e in edges if not e.get("intra") and not e.get("attr")}
    assert kinds[("closecrab.core.a", "closecrab.core.b")] == "top"
    assert kinds[("closecrab.core.b", "closecrab.core.a")] == "lazy"
    assert kinds[("closecrab.core.c", "closecrab.core.a")] == "type"
    out = json.loads(_run("cycles", "--json", root=root).stdout)
    assert out["top"] == []
    assert out["top+lazy"] == [["closecrab.core.a", "closecrab.core.b"]]


def test_layers_reverse_dependency_and_baseline(tmp_path):
    root = _pkg(tmp_path, {
        "closecrab/core/x.py": "def f():\n    from closecrab.bot import y\n",
        "closecrab/bot/y.py": "from closecrab.core import x\n",
    })
    r = _run("layers", "--strict", "--json", root=root)
    assert r.returncode == 1
    viol = json.loads(r.stdout)["violations"]
    assert [(v["src"], v["dst"]) for v in viol] == [("closecrab.core.x", "closecrab.bot.y")]
    base = tmp_path / "baseline.txt"
    _run("layers", "--write-baseline", str(base), root=root)
    r = _run("layers", "--strict", "--baseline", str(base), root=root)
    assert r.returncode == 0, r.stdout


def test_planned_moves_with_symbol_split(tmp_path):
    # 旧 voice/big.py 拆成两份：helper 下沉到 core，其余进 bot；拆完 core 不再依赖 bot
    root = _pkg(tmp_path, {
        "closecrab/voice/big.py": "def helper():\n    return 1\n\ndef run():\n    return helper()\n",
        "closecrab/core/use.py": "def f():\n    from closecrab.voice.big import helper\n    return helper()\n",
    })
    moves = tmp_path / "moves.tsv"
    moves.write_text("closecrab.voice.big\tclosecrab.bot.big\nclosecrab.core.use\t=\n", encoding="utf-8")
    r = _run("layers", "--json", "--planned", str(moves), root=root)
    assert [(v["src"], v["dst"]) for v in json.loads(r.stdout)["violations"]] == [
        ("closecrab.core.use", "closecrab.bot.big")]
    moves.write_text(moves.read_text() + "closecrab.voice.big:helper\tclosecrab.core.helpers\n", encoding="utf-8")
    r = _run("layers", "--json", "--planned", str(moves), root=root)
    assert json.loads(r.stdout)["violations"] == []


def test_check_imports_finds_broken_lazy_import(tmp_path):
    root = _pkg(tmp_path, {
        "closecrab/a/m.py": "X = 1\n",
        "closecrab/a/u.py": ("from closecrab.a import m\n"
                             "def g():\n"
                             "    from closecrab.a.m import Y\n"
                             "    from closecrab.a import gone\n"
                             "    return m.X, m.Z\n"),
        "closecrab/a/ok.py": ("def h():\n"
                              "    m = object()\n"       # 同名局部变量不算模块别名
                              "    return m.anything\n"),
    })
    ext = tmp_path / "ext" / "script.py"
    ext.parent.mkdir()
    ext.write_text("from closecrab.a.moved import X\n", encoding="utf-8")
    r = _run("check-imports", str(ext.parent), root=root)
    assert r.returncode == 1
    lines = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    assert any("u.py:3" in ln and "没有 Y" in ln for ln in lines)
    assert any("u.py:4" in ln and "没有 gone" in ln for ln in lines)
    assert any("u.py:5" in ln and "没有 Z" in ln for ln in lines)
    assert any("script.py:1" in ln and "模块不存在" in ln for ln in lines)
    assert not any("ok.py" in ln for ln in lines)
