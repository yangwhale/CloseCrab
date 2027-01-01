"""`bot_voice_client.get_client` 钩子的测试隔离（`tests/conftest.py` 的 runtest 钩子）。

回归：`Env` 先把钩子换成假货、用例再 `monkeypatch.setattr` 换一次时，fixture 的拆除顺序会让
monkeypatch 最后撤销、把钩子恢复成 `Env` 的假货，漏到后面的文件。两个用例按定义顺序跑：
第一个制造这个局面，第二个确认钩子已经回到真的。
"""
from closecrab.bot import voice_client as B

_REAL = B.get_client


def test_env_then_monkeypatch_swaps_hook(monkeypatch):
    from _livekit_harness import Env
    e = Env(feishu=None)
    try:
        monkeypatch.setattr(B, "get_client", lambda: "second-fake")
        assert B.get_client() == "second-fake"
    finally:
        e.close()


def test_hook_is_real_again_in_next_test():
    assert B.get_client is _REAL
