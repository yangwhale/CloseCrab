#!/usr/bin/env python3
"""App 外接麦模式的即时应答（Chris 12-22 12:00 / 12:03：插着外接麦时锁屏只拿麦克风，发一句话希望马上有个响应；
不用模型、简单稳定优先，照 Zello 那套）。`channels/livekit.py` 的 `_voice_extmic` / `_say_instant_ack`。

协议：App（iOS）外接麦模式开着时，`cc.voice` 字节流 attributes 带 `cc.extmic` = `1`。

要钉住的：
  1. 带 `cc.extmic=1` 且判出有人声（转写之前，17:23 起；拿不准的等转出文字）⇒ 从 `instant_ack` 词库挑一句、走中间提示那一档念（不带 fid、不走 Zello 兜底），
     消息照常交给 bot
  2. 不带（或不是 `1`）⇒ 不念，跟原来一样
  3. 没人声 ⇒ 念「没听到声音，再说一遍？」（17:11 起，只在这个模式）；转写失败 ⇒ 不念应答；都不交给 bot
  4. 低优先级：正式回复在播（`hint_allowed` 不放行）⇒ 不念，消息照常交

跑法：`python3 -m pytest -q test_app_voice_extmic.py`。不起 LiveKit、不调 STT。
"""
import asyncio
import sys
import tempfile as _tf

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.channels import livekit as L  # noqa: E402
from closecrab.voice import instant_ack as IA  # noqa: E402
from _livekit_harness import GOOD, ByteReader, Env, FakeSTT  # noqa: E402
from test_app_files import room, shadow, store  # noqa: E402,F401

AUDIO = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000
ALL_ACKS = set(IA.APP_ACKS)


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch):
    monkeypatch.setattr(L, "_VOICE_ARCHIVE_ROOT", _tf.mkdtemp(prefix="cc-voice-archive-test-"))
    monkeypatch.setattr(L, "archive_voice_corpus", lambda p: None)
    monkeypatch.setattr(L.app_audio, "save_voice", lambda *a, **k: None)


def voice(env, sid, attrs=None):
    r = ByteReader(AUDIO, sid=sid)
    r.info.attributes = dict(attrs or {})
    return asyncio.run(env.lk._deliver_voice(r, GOOD))


def test_parse_flag():
    assert L._VOICE_EXTMIC_ATTR == "cc.extmic"
    assert L._voice_extmic({"cc.extmic": "1"}) is True
    assert L._voice_extmic({"cc.extmic": " 1 "}) is True
    for bad in (None, {}, {"cc.extmic": "0"}, {"cc.extmic": ""}, {"cc.extmic": "true"}):
        assert L._voice_extmic(bad) is False


def test_extmic_says_instant_ack_as_hint(store, room, shadow, caplog):
    env = Env(feishu=None)
    try:
        with caplog.at_level("INFO", logger="closecrab.channels.livekit"):
            assert voice(env, "EM1", {"cc.extmic": "1"}) is True
            assert env.wait(lambda: len(env.handled) == 1)
        assert len(env.vc.hints) == 1
        ack, zello_fallback = env.vc.hints[0]
        assert ack in ALL_ACKS
        assert zello_fallback is False
        # 中间提示那一档：没走 say_route（正式回复那档带 fid）
        assert all(t != ack for t, _ in env.vc.said)
        assert any("即时应答（外接麦）: " + ack in r.getMessage() for r in caplog.records)
        # 消息照常交给 bot
        assert env.handled[0].content.splitlines()[-1] == "帮我看下明天天气"
    finally:
        env.close()


def test_greeting_picks_short(store, room, shadow):
    env = Env(feishu=None, stt=FakeSTT(text="你好"))
    try:
        assert voice(env, "EM2", {"cc.extmic": "1"}) is True
        assert env.wait(lambda: len(env.handled) == 1)
        assert env.vc.hints and env.vc.hints[0][0] in IA._APP_SHORT
    finally:
        env.close()


@pytest.mark.parametrize("attrs", [None, {"cc.extmic": "0"}, {"cc.text": "补一句"}])
def test_without_flag_no_ack(store, room, shadow, attrs):
    env = Env(feishu=None)
    try:
        assert voice(env, "EM3", attrs) is True
        assert env.wait(lambda: len(env.handled) == 1)
        assert env.vc.hints == []
    finally:
        env.close()


@pytest.mark.parametrize("stt,want", [
    (FakeSTT(text="", status="no_voice"), [L._VOICE_NO_VOICE_SPOKEN]),
    (FakeSTT(text="   ", status="ok"), [L._VOICE_NO_VOICE_SPOKEN]),
    (FakeSTT(text="", status="failed"), []), (FakeSTT(raises=True), [])])
def test_no_voice_says_so_failed_no_ack(store, room, shadow, stt, want):
    env = Env(feishu=None, stt=stt)
    try:
        voice(env, "EM4", {"cc.extmic": "1"})
        assert env.wait(lambda: len(stt.paths) == 1)
        env.wait(lambda: False, timeout=0.3)
        assert [h[0] for h in env.vc.hints] == want
        assert env.handled == []
    finally:
        env.close()


def test_ack_before_transcription(store, room, shadow):
    """判出有人声就应，这时转写还没回来（Chris 12-22 17:23）；转写回来不再应第二句。"""
    import time
    seen = []

    def during():
        t0 = time.monotonic()
        while not env.vc.hints and time.monotonic() - t0 < 2:
            time.sleep(0.01)
        seen.append(len(env.vc.hints))
    env = Env(feishu=None, stt=FakeSTT(voiced=3.0, during=during))
    try:
        assert voice(env, "EM8", {"cc.extmic": "1"}) is True
        assert env.wait(lambda: len(env.handled) == 1)
        assert seen == [1], "转写还没回来就已经应了"
        assert len(env.vc.hints) == 1 and env.vc.hints[0][0] in IA._APP_MID
    finally:
        env.close()


def test_voiced_but_empty_transcript_says_unclear(store, room, shadow):
    env = Env(feishu=None, stt=FakeSTT(text="", status="no_voice", voiced=9.0))
    try:
        voice(env, "EM9", {"cc.extmic": "1"})
        assert env.wait(lambda: len(env.vc.hints) == 2)
        assert env.vc.hints[0][0] in IA._APP_LONG
        assert env.vc.hints[1][0] == L._VOICE_UNCLEAR_SPOKEN
        assert env.handled == []
    finally:
        env.close()


def test_real_stt_calls_back_only_when_sure(monkeypatch):
    from closecrab.utils import stt as ST
    e = ST.STTEngine.__new__(ST.STTEngine)
    order = []
    e._transcribe_with_fallback = lambda p: order.append("转写") or ("你好", False)
    for sure, want in ((True, ["应 4.0", "转写"]), (False, ["转写"])):
        order.clear()
        monkeypatch.setattr(ST, "audio_has_voice", lambda p, info=None: info.update(sure=sure, speech=4.0) or True)
        assert e.transcribe_checked("x", on_voiced=lambda s: order.append(f"应 {s}"))[1] == "ok"
        assert order == want


def test_every_ack_gets_used_and_no_immediate_repeat():
    for secs, pool in ((1.0, IA._APP_SHORT), (4.0, IA._APP_MID), (20.0, IA._APP_LONG)):
        IA._bags.clear()
        got = [IA.pick_ack_by_seconds(secs) for _ in range(len(pool) * 5)]
        assert set(got[:len(pool)]) == set(pool), "一轮之内每句都用到"
        assert all(a != b for a, b in zip(got, got[1:])), "不连着重复"
    assert len(set(IA.APP_ACKS)) == len(IA.APP_ACKS) == 40
    assert all(len(a) <= 30 for a in IA.APP_ACKS), "超过 30 字不进语音缓存"


def test_no_voice_without_extmic_stays_silent(store, room, shadow):
    env = Env(feishu=None, stt=FakeSTT(text="", status="no_voice"))
    try:
        voice(env, "EM7")
        env.wait(lambda: False, timeout=0.3)
        assert env.vc.hints == [] and env.vc.said == [] and env.handled == []
    finally:
        env.close()


def test_low_priority_dropped_while_reply_playing(store, room, shadow, caplog):
    env = Env(feishu=None)
    env.vc.hint_ok = False
    try:
        with caplog.at_level("INFO", logger="closecrab.channels.livekit"):
            assert voice(env, "EM5", {"cc.extmic": "1"}) is True
            assert env.wait(lambda: len(env.handled) == 1)
        assert env.vc.hints == []
        assert any("即时应答（外接麦）不念" in r.getMessage() for r in caplog.records)
    finally:
        env.close()


def test_ack_failure_does_not_block_message(store, room, shadow):
    env = Env(feishu=None)

    def boom(*a, **k):
        raise RuntimeError("播放器挂了")
    env.vc.say = boom
    try:
        assert voice(env, "EM6", {"cc.extmic": "1"}) is True
        assert env.wait(lambda: len(env.handled) == 1)
    finally:
        env.close()


def test_hint_is_flushed_by_reply_in_real_queue():
    """统一播放器那一档的规矩（`discord_voice_sidecar`）：不带 fid 的提示排在队里时，正式回复入队会把它清掉。"""
    from closecrab.voice import discord_voice_sidecar as D
    q = asyncio.Queue()
    orig = D._speak_queue
    D._speak_queue = q
    try:
        q.put_nowait(D._SpeakItem(text="Copy that，马上整！", fid="", is_reply=False))
        q.put_nowait(D._SpeakItem(text="正式回复", fid="f1", is_reply=True))
        assert D._flush_hints_from_queue() == 1
        assert [it.fid for it in q._queue] == ["f1"]
    finally:
        D._speak_queue = orig
