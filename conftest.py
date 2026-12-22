"""pytest 全局：测试里不许真调标题模型（`core/turn_title.py`）。

BotCore 每一轮开始都会起一个后台任务调 Haiku 生成短标题；测试走的是假 worker，
不拦的话每个跑一轮的测试都会去连 Vertex。要测标题的用例自己注入假客户端。
"""
import pytest


@pytest.fixture(autouse=True)
def _no_real_title_model(monkeypatch):
    try:
        from closecrab.core import turn_title
    except Exception:  # noqa: BLE001
        yield
        return

    async def _none():
        return None
    monkeypatch.setattr(turn_title, "_default_client", _none)
    yield


@pytest.fixture(autouse=True)
def _fresh_play_state():
    """服务端播放状态是全进程一份（`voice/playstate.STATE`）：每个测试从空白开始，别让上一个测试留下的「在放」
    把下一个测试的暂停判成「停住当前段」而不是「下一段先停住」。"""
    try:
        from closecrab.voice import playstate
    except Exception:  # noqa: BLE001
        yield
        return
    playstate.STATE.reset()
    yield
    playstate.STATE.reset()


@pytest.fixture(autouse=True)
def _no_real_understand_ack(monkeypatch):
    """测试里不许真调理解复述的模型（`voice/understand_ack.py`）：没 key 它直接返回空串。要测的用例自己设 key / 换函数。"""
    monkeypatch.delenv("LITELLM_KEY", raising=False)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    yield
