"""scripts/manager.py 的测试：收件箱追加、经验追加、停机原因判定、违约续建写经验。

不碰 Firestore、不起 watch-task：经理目录指到 tmp，watch_doc / _run_watch 打桩。
"""
import importlib.util
import json
from pathlib import Path
from unittest import mock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("manager", _ROOT / "scripts" / "manager.py")
mg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mg)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOSECRAB_MANAGERS_DIR", str(tmp_path))
    return tmp_path


def _hire(root, name="m1", **kw):
    calls = []

    def fake_watch(args, boss):
        calls.append(args)
        return {"name": name}

    argv = ["hire", name, "--boss-bot", "jarvis"] + [x for k, v in kw.items()
                                                     for x in (f"--{k}", str(v))]
    with mock.patch.object(mg, "_run_watch", fake_watch):
        mg.main(argv)
    return calls


def test_hire_creates_files_and_watch_args(root, capsys):
    calls = _hire(root, **{"display-name": "老王"})
    d = root / "m1"
    for fn in ("profile.md", "inbox.jsonl", "cursor", "reported.md", "config.json"):
        assert (d / fn).exists(), fn
    prof = (d / "profile.md").read_text()
    for sec in ("## 性格", "## 服务对象偏好", "## 经验"):
        assert sec in prof
    args = calls[0]
    assert args[:3] == ["create", "--name", "m1"]
    assert args[args.index("--model") + 1] == "sonnet"
    assert args[args.index("--interval") + 1] == "60"
    assert args[args.index("--max-age") + 1] == "86400"
    assert args[args.index("--notify-bot") + 1] == "jarvis"
    assert args[args.index("--skip-if-unchanged") + 1] == str(d / "inbox.jsonl")
    assert args[args.index("--skip-max-idle") + 1] == "600"
    prompt = args[args.index("--prompt") + 1]
    assert prompt.startswith("【输出契约")
    assert "BOT_NAME=jarvis python3" in prompt and "[老王汇报]" in prompt
    assert "reported.md" in prompt and "lvl=told 或 decided" in prompt


def test_hire_keeps_existing_files(root):
    d = root / "m1"
    d.mkdir()
    (d / "inbox.jsonl").write_text('{"x":1}\n')
    (d / "cursor").write_text("1\n")
    (d / "profile.md").write_text("# 旧档案\n## 经验\n- 旧经验\n")
    _hire(root)
    assert (d / "inbox.jsonl").read_text() == '{"x":1}\n'
    assert (d / "cursor").read_text() == "1\n"
    assert "旧经验" in (d / "profile.md").read_text()


def test_report_and_mark(root, capsys):
    _hire(root)
    mg.main(["report", "m1", "sub-a", "urgent", "要拍板"])
    mg.main(["mark", "m1", "told", "说过了"])
    rows = [json.loads(x) for x in (root / "m1" / "inbox.jsonl").read_text().splitlines()]
    assert rows[0]["src"] == "sub-a" and rows[0]["lvl"] == "urgent" and rows[0]["msg"] == "要拍板"
    assert rows[1]["src"] == "jarvis" and rows[1]["lvl"] == "told"
    assert set(rows[0]) == {"t", "src", "lvl", "msg"}


def test_learn_appends_inside_experience_section(root, capsys):
    d = root / "m1"
    d.mkdir()
    (d / "profile.md").write_text("# x\n## 经验（按日期追加）\n- 第一条\n\n## 附录\n- 别动\n")
    mg.main(["learn", "m1", "新的", "一条"])
    lines = (d / "profile.md").read_text().splitlines()
    i = next(i for i, x in enumerate(lines) if "新的 一条" in x)
    assert lines[i - 1] == "- 第一条"
    assert lines.index("## 附录") > i
    assert lines[i].startswith("- 20")


def test_stop_reason():
    assert mg.stop_reason(None)[0] == "missing"
    assert mg.stop_reason({"status": "active"})[0] == "running"
    assert mg.stop_reason({"status": "expired"})[0] == "expired"
    assert mg.stop_reason({"status": "failed", "last_error": "探针连续 3 轮没有按契约输出"})[0] == "violation"
    assert mg.stop_reason({"status": "failed", "last_error": "RuntimeError: x"})[0] == "failed"


def test_rehire_after_violation_learns_once(root, capsys):
    _hire(root)
    doc = {"status": "failed", "last_error": "探针连续 3 轮没有按契约输出 SKIP/REPORT/DONE，最后一次输出：好的我来汇报",
           "failed_at": "2026-12-05 12:00:00+00:00"}
    with mock.patch.object(mg, "watch_doc", lambda n: doc), \
         mock.patch.object(mg, "_run_watch", lambda a, b: {"name": "m1"}):
        mg.main(["rehire", "m1"])
        mg.main(["rehire", "m1"])            # 同一次停机，不重复写
    prof = (root / "m1" / "profile.md").read_text()
    assert prof.count("系统记录：违约被停") == 1
    assert "好的我来汇报" in prof
