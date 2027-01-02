"""读 Firestore 失败 ≠ 没有这个 bot。

以前 `load_bot_config_from_firestore` 把读失败（凭据 / 网络 / IAM）吞成 None，启动时报
「bot not found in Firestore」，查错方向全错。现在读失败往上抛，`main._load_bot_config`
报真实原因。

2027-01-02 起退出码分两种：这里用的本地 `PermissionError` 不算「暂时读不到」，仍是 1；
网络 / 超时 / 5xx / gRPC 的 403 这类先重试、仍不行 exit 75，见 `test_startup_config_retry.py`。
"""
import types

import pytest

from closecrab import main as M
from closecrab.infra import config_store as C


class _Boom:
    def __init__(self, **kw):
        raise PermissionError("403 Missing or insufficient permissions")


class _Empty:
    def __init__(self, **kw):
        pass

    def collection(self, _):
        doc = types.SimpleNamespace(exists=False, to_dict=lambda: None)
        return types.SimpleNamespace(document=lambda _n: types.SimpleNamespace(get=lambda: doc))


def test_read_failure_raises(monkeypatch):
    monkeypatch.setattr(C.firestore, "Client", _Boom)
    with pytest.raises(PermissionError):
        C.load_bot_config_from_firestore("b")


def test_main_reports_read_failure_not_missing(monkeypatch, capsys):
    monkeypatch.setattr(C.firestore, "Client", _Boom)
    with pytest.raises(SystemExit) as ei:
        M._load_bot_config("b")
    assert ei.value.code == 1
    err = capsys.readouterr()
    assert "failed" in err.err and "PermissionError" in err.err
    assert "not found" not in err.out + err.err


def test_missing_bot_still_not_found(monkeypatch, capsys):
    monkeypatch.setattr(C.firestore, "Client", _Empty)
    assert C.load_bot_config_from_firestore("b") is None
    with pytest.raises(SystemExit) as ei:
        M._load_bot_config("b")
    assert ei.value.code == 1
    assert "not found" in capsys.readouterr().out
