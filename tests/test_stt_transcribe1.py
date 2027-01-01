"""Transcribe 1 主引擎：抛异常才兜底到 Chirp 3；返回空（没人声）不兜底。"""
from closecrab.speech import stt as S


def _eng():
    return S.STTEngine(engine="transcribe1", project="p")


def test_t1_ok(monkeypatch):
    e = _eng()
    monkeypatch.setattr(e, "_transcribe_t1", lambda f: "你好")
    monkeypatch.setattr(e, "_transcribe_chirp3", lambda f: (_ for _ in ()).throw(AssertionError("不该兜底")))
    assert e._transcribe_with_fallback("x") == ("你好", False)


def test_t1_empty_no_fallback(monkeypatch):
    e = _eng()
    monkeypatch.setattr(e, "_transcribe_t1", lambda f: "")
    monkeypatch.setattr(e, "_transcribe_chirp3", lambda f: (_ for _ in ()).throw(AssertionError("不该兜底")))
    assert e._transcribe_with_fallback("x") == ("", False)


def test_t1_error_falls_back_to_chirp3(monkeypatch):
    e = _eng()
    def boom(f):
        raise RuntimeError("404")
    monkeypatch.setattr(e, "_transcribe_t1", boom)
    monkeypatch.setattr(e, "_transcribe_chirp3", lambda f: "兜底")
    assert e._transcribe_with_fallback("x") == ("兜底", False)


def test_t1_and_chirp3_both_fail(monkeypatch):
    e = _eng()
    def boom(f):
        raise RuntimeError("x")
    monkeypatch.setattr(e, "_transcribe_t1", boom)
    monkeypatch.setattr(e, "_transcribe_chirp3", boom)
    assert e._transcribe_with_fallback("x") == ("", True)


def test_vocab_capped_1000():
    v = S._t1_vocabulary()
    assert 0 < len(v) <= 1000 and all(isinstance(x, str) for x in v)
