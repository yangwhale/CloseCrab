#!/usr/bin/env python3
"""AgyACPWorker 单元测试。

跑法：`python3 test_agy_worker.py` 或 `pytest test_agy_worker.py`
"""
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.workers.agy_acp import TOKEN_FILE, AgyACPWorker, _resolve_agy_bin  # noqa: E402
from closecrab.workers.jetski_acp import JetskiACPWorker  # noqa: E402


def test_resolve_bin_order():
    assert _resolve_agy_bin("/opt/agy") == "/opt/agy"
    with mock.patch.dict(os.environ, {"AGY_BIN": "/env/agy"}):
        assert _resolve_agy_bin() == "/env/agy"
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("AGY_BIN", None)
        with mock.patch("shutil.which", return_value="/usr/bin/agy"):
            assert _resolve_agy_bin() == "/usr/bin/agy"
        with mock.patch("shutil.which", return_value=None):
            assert _resolve_agy_bin() == str(Path.home() / ".local" / "bin" / "agy")


def _home_logged_in(*app_dirs):
    """假 HOME，在给定的 ~/.gemini/<dir>/ 下放一份登录凭据。"""
    import tempfile
    home = Path(tempfile.mkdtemp())
    for d in app_dirs:
        (home / ".gemini" / d).mkdir(parents=True)
        (home / ".gemini" / d / TOKEN_FILE).write_text("x")
    return home


def test_build_cmd_default_app_data_dir():
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch("pathlib.Path.home", return_value=_home_logged_in("antigravity")):
        os.environ.pop("AGY_APP_DATA_DIR", None)
        os.environ.pop("JETSKI_EXTRA_ARGS", None)
        w = AgyACPWorker(agy_bin="/x/agy", bot_name="")
        assert w._build_cmd() == [
            "/x/agy", "acp", "--app_data_dir", "antigravity", "--dangerously-skip-permissions"
        ]


def test_build_cmd_ignores_jetski_extra_args():
    with mock.patch.dict(os.environ, {"JETSKI_EXTRA_ARGS": "--flag-a", "AGY_APP_DATA_DIR": ""}):
        w = AgyACPWorker(agy_bin="/x/agy", bot_name="")
        assert w._build_cmd() == ["/x/agy", "acp", "--dangerously-skip-permissions"]


def test_app_data_dir_without_login_falls_back():
    # 无头机器只在默认目录登录过：指向桌面版目录会 Authentication required
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch("pathlib.Path.home", return_value=_home_logged_in("antigravity-cli")):
        os.environ.pop("AGY_APP_DATA_DIR", None)
        w = AgyACPWorker(agy_bin="/x/agy", bot_name="")
        assert w._build_cmd() == ["/x/agy", "acp", "--dangerously-skip-permissions"]


def test_explicit_app_data_dir_wins():
    with mock.patch.dict(os.environ, {"AGY_APP_DATA_DIR": "from-env"}), \
            mock.patch("pathlib.Path.home", return_value=_home_logged_in("custom", "from-env")):
        w = AgyACPWorker(agy_bin="/x/agy", app_data_dir="custom", bot_name="")
        assert "--app_data_dir" in w._build_cmd()
        assert w._build_cmd()[w._build_cmd().index("--app_data_dir") + 1] == "custom"


def test_own_workspace_dir(tmp_path=None):
    import tempfile
    home = Path(tempfile.mkdtemp())
    with mock.patch("pathlib.Path.home", return_value=home):
        w = AgyACPWorker(agy_bin="/x/agy", bot_name="tester")
    assert w._gemini_cwd == str(home / ".closecrab" / "agy-workspace" / "tester")
    assert Path(w._gemini_cwd).is_dir()


def test_is_jetski_subclass():
    assert issubclass(AgyACPWorker, JetskiACPWorker)


def test_brain_dir_matches_effective_app_data_dir():
    home_cli = _home_logged_in("antigravity-cli")
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch("pathlib.Path.home", return_value=home_cli):
        os.environ.pop("AGY_APP_DATA_DIR", None)
        w = AgyACPWorker(agy_bin="/x/agy", bot_name="tiemu")
        assert w._async_subs is True
        assert w._watch is not None
        assert w._watch._brain == home_cli / ".gemini" / "antigravity-cli" / "brain"

    home_app = _home_logged_in("antigravity")
    with mock.patch.dict(os.environ, {}, clear=False), \
            mock.patch("pathlib.Path.home", return_value=home_app):
        os.environ.pop("AGY_APP_DATA_DIR", None)
        w = AgyACPWorker(agy_bin="/x/agy", bot_name="tiemu")
        assert w._watch._brain == home_app / ".gemini" / "antigravity" / "brain"

    home_custom = _home_logged_in("custom")
    with mock.patch("pathlib.Path.home", return_value=home_custom):
        w = AgyACPWorker(agy_bin="/x/agy", app_data_dir="custom", bot_name="tiemu")
        assert w._watch._brain == home_custom / ".gemini" / "custom" / "brain"


def test_async_subagents_scope():
    home = _home_logged_in("antigravity-cli")
    with mock.patch("pathlib.Path.home", return_value=home):
        w_tiemu = AgyACPWorker(agy_bin="/x/agy", bot_name="tiemu")
        w_tommy = AgyACPWorker(agy_bin="/x/agy", bot_name="tommy")
        assert w_tiemu._async_subs is True and w_tiemu._watch is not None
        assert w_tommy._async_subs is False and w_tommy._watch is None


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")
