"""App 诊断日志远程上传（cc.diag，12-24）：落盘、只收 App、超限不收、REQUEST 读取。"""
import asyncio
import sys
import types

sys.path.insert(0, ".")

from closecrab.channels.app import channel as LC, publish as LPub, diag as LD  # noqa: E402


class _Reader:
    def __init__(self, chunks, name="diag-1.log", attrs=None):
        self._chunks = chunks
        self.info = types.SimpleNamespace(name=name, attributes=attrs or {})

    def __aiter__(self):
        async def gen():
            for c in self._chunks:
                yield c
        return gen()


def _lk(monkeypatch, tmp_path):
    monkeypatch.setattr(LD, "DIAG_DIR", str(tmp_path))
    monkeypatch.setattr(LD, "DIAG_REQUEST", str(tmp_path / "REQUEST"))
    monkeypatch.setattr(LPub, "is_app_identity", lambda who: who == "app-user")
    return LC.AppChannel.__new__(LC.AppChannel)


def test_saves_app_diag(monkeypatch, tmp_path):
    lk = _lk(monkeypatch, tmp_path)
    p = asyncio.run(lk._deliver_diag(_Reader([b"line1\n", b"line2\n"], attrs={"cc.device": "iPhone 17"}), "app-user"))
    assert p and open(p, "rb").read() == b"line1\nline2\n" and "/iPhone_17/" in p


def test_rejects_non_app_and_oversize(monkeypatch, tmp_path):
    lk = _lk(monkeypatch, tmp_path)
    assert asyncio.run(lk._deliver_diag(_Reader([b"x"]), "someone")) == ""
    monkeypatch.setattr(LD, "DIAG_MAX_BYTES", 4)
    assert asyncio.run(lk._deliver_diag(_Reader([b"12345"]), "app-user")) == ""


def test_take_request(monkeypatch, tmp_path):
    _lk(monkeypatch, tmp_path)
    assert LD._take_diag_request() == 0
    (tmp_path / "REQUEST").write_text("45")
    assert LD._take_diag_request() == 45 and not (tmp_path / "REQUEST").exists()
    (tmp_path / "REQUEST").write_text("99999")
    assert LD._take_diag_request() == 1440
