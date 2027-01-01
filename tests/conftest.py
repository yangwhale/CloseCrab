"""pytest 全局。

测试里不许真调标题模型（`core/turn_title.py`）。

BotCore 每一轮开始都会起一个后台任务调 Haiku 生成短标题；测试走的是假 worker，
不拦的话每个跑一轮的测试都会去连 Vertex。要测标题的用例自己注入假客户端。
"""
import os
from pathlib import Path

import pytest

# 不少老用例按仓库根的相对路径读源码（`io.open("closecrab/...")`；新写法用 `tests/_src.py::source_of`）。
# sys.path 由 pytest.ini 的 pythonpath 管；这里只把 cwd 钉在仓库根，从别的目录跑也一样。
REPO_ROOT = Path(__file__).resolve().parent.parent
os.chdir(REPO_ROOT)


@pytest.fixture(autouse=True)
def _no_real_title_model(monkeypatch):
    try:
        from closecrab.infra import info_scorer
    except Exception:  # noqa: BLE001
        yield
        return

    async def _none():
        return None
    # BotCore 把 info_scorer.get_client 交给 turn_title.generate（调用时才取属性），换掉它就不会去连 Vertex
    monkeypatch.setattr(info_scorer, "get_client", _none)
    yield


@pytest.fixture(autouse=True)
def _fresh_play_state():
    """服务端播放状态是全进程一份（`voice/playstate.STATE`）：每个测试从空白开始，别让上一个测试留下的「在放」
    把下一个测试的暂停判成「停住当前段」而不是「下一段先停住」。"""
    try:
        from closecrab.playback import playstate
    except Exception:  # noqa: BLE001
        yield
        return
    playstate.STATE.reset()
    yield
    playstate.STATE.reset()


@pytest.fixture(autouse=True)
def _no_real_understand_ack(monkeypatch):
    """测试里不许真调理解复述的模型（`app/understand_ack.py`）：没 key 它直接返回空串。要测的用例自己设 key / 换函数。"""
    monkeypatch.delenv("LITELLM_KEY", raising=False)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    yield


def _voice_client_module():
    try:
        from closecrab.bot import voice_client as B
    except Exception:  # noqa: BLE001
        return None
    return B


_VC_HOOK_KEY = pytest.StashKey()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_setup(item):
    """`bot_voice_client.get_client` 是全进程一份的钩子，好几处会换成假的（`_livekit_harness.Env`
    自己换、close() 还原；用例里又常 `monkeypatch.setattr` 再换一次）。

    还原**不能**放在 autouse fixture 里：fixture 的拆除顺序是建立顺序的逆序，而 `monkeypatch`
    早被前面的 autouse fixture（`_no_real_title_model`）建好了，所以它总是**最后**拆。于是
    「Env 装假货 L1 → 用例 monkeypatch 换成 L2（记下旧值 L1）」之后，拆除是
    「Env.close 还原成真的 → 还原 fixture 还原成真的 → monkeypatch 撤销成 L1」，钩子停在一个
    没人管的 FakeVoiceClient 上，后面的文件（讲课舞台、播放状态、自重启……）全被它污染。
    这里挂在 runtest 钩子上：进 setup 之前记下、所有 fixture 拆完之后还原，跟 fixture 顺序无关。"""
    B = _voice_client_module()
    if B is not None:
        item.stash[_VC_HOOK_KEY] = B.get_client
    yield


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    yield
    B = _voice_client_module()
    orig = item.stash.get(_VC_HOOK_KEY, None)
    if B is not None and orig is not None:
        B.get_client = orig
