#!/usr/bin/env python3
"""回复文字不等语音排队、回复带上它属于哪一轮（2026-12-14）。

起因（Chris 12-14 15:35）：「前面的子任务不跑完，后面那几个任务的回复也出不来 …… 声音归声音，
文字归文字，不能因为还没轮到它发声，就连文字也不推。」以及「后面执行的任务会把前面任务的显示弄没，
连按钮都不见了」。

jarvis bot.log（UTC，+8 ＝ HKT）：07:30:31 那段回复第 2 批 Gemini 连回 0 字节、Qwen3 兜底 120 秒
连不上，一段卡了 258 秒（07:34:50 才发完音频）。回复文字原来在 `_do_speak` 开播时才发，
`_do_speak` 是单 consumer 串行的 —— 07:30:35 / 39、07:31:33 / 35、07:32:10 那五条回复的文字
全在队里压着，07:35:07 起才轮到第一条。

要钉住的：
  1. `stream_speak_text` 收下一条完整回复（有 fid）就**当场**发文字（`publish_reply_text`，queued=True），
     不管队列有没有在消费；工具提示音（无 fid）不发；没收下（没出口）不发（交给 `finish_reply` 补）
  2. `_do_speak` 不再发回复文字（不然同一段发两遍）
  3. `publish_reply_text`：影子行带 `log`；连着时先发 `cc.reply.meta` 数据包（reliable）再发文字，
     文字 attributes 带 `cc.log`；`log=None`（不知道）不带 `log` 键、空串（不属于任何一轮）带空串
  4. BotCore：跑一轮时把日志 id 记进 `msg.metadata["turn_log"]`，`speak_text` 把它交给播放器；
     没有一轮的回复（后台子 agent 回报、提示）给空串
"""
import asyncio
import inspect
import json
import os
import sys
import threading
import types

sys.path.insert(0, ".")
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.playback import speak_queue  # noqa: E402
from closecrab.app import chat_shadow as app_chat_shadow  # noqa: E402
from closecrab.app import reply_text  # noqa: E402
from closecrab.livekit import room as lk_room  # noqa: E402
from closecrab.livekit import state as lk_state  # noqa: E402


# ── 1. 收下就发文字，不等队列 ─────────────────────────────────────────────

@pytest.fixture
def sidecar(monkeypatch):
    """一个在跑的语音线程循环 ＋ 一条**没人消费**的说话队列（模拟前面那段 TTS 卡住）。"""
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    q = asyncio.run_coroutine_threadsafe(_make_queue(), loop).result(2)
    monkeypatch.setattr(speak_queue, "_voice_loop", loop)
    monkeypatch.setattr(speak_queue, "_speak_queue", q)
    monkeypatch.setattr(speak_queue, "_feishu_ref", None)
    monkeypatch.setattr(lk_room, "is_connected", lambda: True)
    got = []
    monkeypatch.setattr(reply_text, "publish_reply_text", lambda text, fid, **kw: got.append((text, fid, kw)))
    yield types.SimpleNamespace(loop=loop, q=q, got=got)
    loop.call_soon_threadsafe(loop.stop)
    th.join(2)


async def _make_queue():
    return asyncio.Queue()


def _qsize(sc):
    return asyncio.run_coroutine_threadsafe(_q_size(sc.q), sc.loop).result(2)


async def _q_size(q):
    await asyncio.sleep(0)
    return q.qsize()


def test_reply_text_published_on_accept_even_if_queue_is_stuck(sidecar):
    # 三轮回复连着来，队列一条都没消费（前面那段 TTS 卡着）
    assert speak_queue.stream_speak_text("[casually] 又派了三个", fid="f1", turn_log="LOG1") is True
    assert speak_queue.stream_speak_text("[casually] 刚才那条", fid="f2", turn_log="LOG2") is True
    assert speak_queue.stream_speak_text("[casually] 子助手一跑完了", fid="f3", turn_log="") is True
    # 文字是**同步**发出去的 —— 返回时就已经在了，不靠消费者
    assert [(t, f) for t, f, _ in sidecar.got] == [
        ("[casually] 又派了三个", "f1"), ("[casually] 刚才那条", "f2"), ("[casually] 子助手一跑完了", "f3")]
    assert [kw for _, _, kw in sidecar.got] == [
        {"log": "LOG1", "queued": True, "spoken": True}, {"log": "LOG2", "queued": True, "spoken": True},
        {"log": "", "queued": True, "spoken": True}]
    # 声音照旧进队排着
    assert _qsize(sidecar) == 3


def test_hint_without_fid_does_not_publish_text(sidecar, monkeypatch):
    monkeypatch.setattr(speak_queue, "hint_allowed", lambda: (True, ""))
    assert speak_queue.stream_speak_text("[casually] 我看看") is True
    assert sidecar.got == []


def test_not_accepted_does_not_publish_text(sidecar, monkeypatch):
    """一个出口都不在：返回 False，文字交给 BotCore.finish_reply 走 ccm- 那条路，这里不发（否则两遍）。"""
    monkeypatch.setattr(lk_room, "is_connected", lambda: False)
    assert speak_queue.stream_speak_text("[casually] 好", fid="f9", turn_log="L") is False
    assert sidecar.got == []


def test_feishu_card_failure_still_counts_as_accepted(sidecar, monkeypatch):
    """入队、文字都发了之后飞书进度卡片挂不上：仍返回 True —— 返回 False 调用方会再补发一遍文字。"""
    monkeypatch.setattr(speak_queue, "_feishu_ref", object())
    monkeypatch.setattr(speak_queue, "_feishu_loop", sidecar.loop)
    monkeypatch.setattr(speak_queue, "_feishu_chat_id", "oc_x")

    def boom(fid):
        raise RuntimeError("card")
    monkeypatch.setattr(speak_queue, "_notify_feishu_voice_card", boom)
    assert speak_queue.stream_speak_text("[casually] 好", fid="f8", turn_log="L") is True
    assert len(sidecar.got) == 1


# ── 2. 开播时不再发 ───────────────────────────────────────────────────────

def test_do_speak_no_longer_publishes_reply_text():
    code = "\n".join(l.split("#", 1)[0] for l in inspect.getsource(speak_queue._do_speak).splitlines())
    assert "publish_reply_text" not in code


# ── 3. publish_reply_text：影子带 log、先发 meta 再发文字 ───────────────────

class _LP:
    def __init__(self):
        self.calls = []

    async def publish_data(self, data, *, reliable=False, topic=""):
        self.calls.append(("data", topic, reliable, json.loads(data.decode("utf-8"))))

    async def send_text(self, text, *, topic="", attributes=None):
        self.calls.append(("text", topic, text, dict(attributes or {})))


@pytest.fixture
def room(monkeypatch):
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    lp = _LP()
    monkeypatch.setattr(lk_state, "_connected", True)
    monkeypatch.setattr(lk_state, "_loop", loop)
    monkeypatch.setattr(lk_state, "_room", types.SimpleNamespace(local_participant=lp))
    rec = []
    monkeypatch.setattr(app_chat_shadow, "record", lambda *a, **kw: rec.append((a, kw)))
    yield types.SimpleNamespace(lp=lp, rec=rec, loop=loop)
    loop.call_soon_threadsafe(loop.stop)
    th.join(2)


def _drain(loop):
    for _ in range(3):
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.01), loop).result(2)


def test_publish_reply_text_sends_meta_then_text_with_log(room):
    reply_text.publish_reply_text("[casually] 又派了三个子助手", "f1", log="LOG1", queued=True)
    _drain(room.loop)
    assert room.rec == [(("ccr-f1", "bot", "voice", "又派了三个子助手"), {"log": "LOG1", "spoken": False})]
    assert room.lp.calls == [
        ("data", "cc.reply.meta", True, {"v": 1, "fid": "f1", "queued": True, "log": "LOG1"}),
        ("text", "lk.transcription", "又派了三个子助手",
         {"lk.transcription_final": "true", "lk.segment_id": "ccr-f1", "cc.log": "LOG1"}),
    ]


def test_publish_reply_text_without_log_keeps_old_shape(room):
    """老调用方（不传 log）：meta 不带 log 键（App 照老规矩按先后猜），文字 attributes 跟原来一样。"""
    reply_text.publish_reply_text("[casually] 好", "f2", source="app")
    _drain(room.loop)
    assert room.rec == [(("ccr-f2", "bot", "app", "好"), {"log": None, "spoken": False})]
    assert room.lp.calls == [
        ("data", "cc.reply.meta", True, {"v": 1, "fid": "f2", "queued": False}),
        ("text", "lk.transcription", "好", {"lk.transcription_final": "true", "lk.segment_id": "ccr-f2"}),
    ]


def test_reply_meta_payload_none_vs_empty():
    assert reply_text.reply_meta_payload("a", None, False) == {"v": 1, "fid": "a", "queued": False}
    assert reply_text.reply_meta_payload("a", "", True) == {"v": 1, "fid": "a", "queued": True, "log": ""}
    assert reply_text.reply_meta_payload("a", "L", True)["log"] == "L"


def test_shadow_row_carries_log_only_when_given():
    # 用真影子类（假 Firestore）：照 test_app_chat_shadow 的造法
    from test_app_chat_shadow import _shadow
    sh, _ = _shadow()
    a = sh.record("ccr-1", "bot", "voice", "好", log="LOG1")
    b = sh.record("ccr-2", "bot", "voice", "好", log="")
    c = sh.record("ccm-3", "bot", "inbox", "好")
    assert a["log"] == "LOG1" and b["log"] == "" and "log" not in c
    rows = {r["id"]: r for r in sh.since(0)["lines"]}
    assert rows["ccr-1"]["log"] == "LOG1" and rows["ccr-2"]["log"] == "" and "log" not in rows["ccm-3"]


# ── 4. BotCore 把这一轮的日志 id 交给播放器 ─────────────────────────────────

def test_botcore_turn_reply_carries_its_log_id():
    from test_turn_steps import EVENTS, _turn

    async def after(core, msg):
        await core.speak_reply(msg, "[casually] 又派了三个")

    vc, _, _ = _turn(EVENTS, after=after)
    log_id = {p["log"] for p in vc.steps}.pop()
    assert vc.routed == [("[casually] 又派了三个", vc.routed[0][1], log_id)]
    assert log_id.startswith("mem-")


def test_botcore_reply_without_turn_gets_empty_log():
    """后台子 agent 跑完的回报：飞书 send_to_user 现造一个 msg 去念，没跑过一轮 ⇒ 空串（App 不拿它猜）。"""
    from closecrab.core.auth import Auth
    from closecrab.bot.botcore import BotCore
    from closecrab.core.session import SessionManager
    from closecrab.core.types import UnifiedMessage
    from _livekit_harness import FakeVoiceClient, install_voice_client
    import tempfile

    async def _r(t):
        pass

    async def go():
        core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
        msg = UnifiedMessage(channel_type="feishu", user_id="u", content="", reply=_r, metadata={})
        await core.speak_reply(msg, "[casually] 子助手一跑完了", speech="voice")
        await core.speak_text("[casually] 提示一句")              # 没有 msg
    vc = FakeVoiceClient()
    restore = install_voice_client(vc)
    try:
        asyncio.run(go())
    finally:
        restore()
    assert vc.turn_logs == ["", ""]


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
