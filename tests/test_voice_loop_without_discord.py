#!/usr/bin/env python3
"""语音线程跟 Discord 拆开（2026-12-09）的回归。

事故：12-09 13:16 关掉 Discord 语音之后，jarvis 的回复只剩飞书 ogg，`TTS 出口`
日志一条都没有 —— 说话队列和它的事件循环挂在 Discord sidecar 线程上，Discord
一关它们就不存在，`stream_speak_text` 第一道门就返回 False，LiveKit（App）跟着哑了。

这里测三件事：

1. Discord 关着时，`stream_speak_text` 照样收下，**LiveKit 那一路真的收到 PCM**
   （走真的 `_do_speak` + 真的统一播放器；只 mock 掉 TTS 后端和 livekit_out 的出网部分）。
2. Discord 开 / 关切换，语音线程是同一条、一直活着；关掉之后 LiveKit 照样能说话。
3. 打断三档（all / hints / keep）在新线程上照旧。

不连真 Discord、不连真 LiveKit 房间。
"""
import asyncio
import os
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.voice import discord_voice_sidecar as dvs  # noqa: E402
from closecrab.voice import livekit_out  # noqa: E402
from closecrab.playback import output as playback  # noqa: E402
from closecrab.bot.voice_client import BotVoiceClient  # noqa: E402

FRAME = 3840  # 20ms 48k stereo s16


def _wait(pred, timeout=5.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _on_loop(fn, *a):
    """在语音线程的循环上同步跑一个普通函数，拿返回值。"""
    import concurrent.futures
    fut = concurrent.futures.Future()

    def _call():
        try:
            fut.set_result(fn(*a))
        except Exception as e:  # pragma: no cover
            fut.set_exception(e)
    dvs._sidecar_loop.call_soon_threadsafe(_call)
    return fut.result(timeout=5)


def _qsize():
    return _on_loop(lambda: dvs._speak_queue.qsize())


def _queue_items():
    return _on_loop(lambda: [(i.text, i.is_reply) for i in dvs._speak_queue._queue])


@pytest.fixture(scope="module")
def voice_loop():
    """起一次真的语音线程（不带 IPC，免得在 /tmp 留 socket）。Discord 一直是关的。"""
    assert dvs._sidecar_bot is None
    th = dvs.start_voice_loop("")
    assert th is not None and th.is_alive()
    assert dvs.is_voice_loop_running()
    return th


@pytest.fixture
def lk(monkeypatch, voice_loop):
    """LiveKit 假出口：在线，收到的 PCM 记下来。Discord 保持关着。"""
    got = []
    monkeypatch.setattr(livekit_out, "is_connected", lambda: True)
    monkeypatch.setattr(livekit_out, "write_threadsafe", lambda pcm: got.append(bytes(pcm)))
    monkeypatch.setattr(livekit_out, "clear", lambda: None)
    monkeypatch.setattr(livekit_out, "publish_reply_text", lambda text, fid: None)
    monkeypatch.setattr(livekit_out, "publish_reply_audio", lambda fid, path: None)
    monkeypatch.setattr(dvs, "_sidecar_bot", None)
    yield got
    # 收尾：清队列、停播，别把状态留给下一条
    dvs.barge_in("test-teardown")
    _wait(lambda: _qsize() == 0 and dvs._current_speak_task is None, timeout=5)


# ── 1. Discord 关着，LiveKit 照样出声 ─────────────────────────────────────

def test_discord_off_livekit_receives_pcm(lk, monkeypatch):
    nframes = 10
    tone = (b"\x10\x00" * (FRAME // 2))

    async def fake_tts(text):
        for _ in range(nframes):
            await asyncio.sleep(0)
            yield tone

    monkeypatch.setattr(dvs, "_gemini_tts_stream", fake_tts)
    assert not dvs.is_voice_connected(), "前提：Discord 关着"
    assert dvs.is_sidecar_running() is False

    fid = "t" + uuid.uuid4().hex[:12]
    try:
        ok = dvs.stream_speak_text("[calm] Discord 关着也要出声", fid=fid, backend="gemini")
        assert ok is True, "Discord 关着、LiveKit 在线时 stream_speak_text 必须收下"
        # 播放器按 20ms 一帧往外推，等 LiveKit 收齐
        assert _wait(lambda: sum(len(b) for b in lk) >= nframes * FRAME, timeout=10), \
            f"LiveKit 只收到 {sum(len(b) for b in lk)}B，应有 {nframes * FRAME}B"
        # 收到的就是 TTS 出来的那段音频（LiveKit 不补静音）
        assert b"".join(lk)[: nframes * FRAME] == tone * nframes
        # 正式回复要落盘（重播 / 推 App 用）
        assert _wait(lambda: os.path.exists(dvs._buf_path(fid)), timeout=5)
    finally:
        try:
            os.unlink(dvs._buf_path(fid))
        except OSError:
            pass


def test_no_outlet_still_rejected(voice_loop, monkeypatch):
    """反例：语音线程活着，但一个出口都没有 —— 照旧不收（闸门没被放成恒真）。"""
    monkeypatch.setattr(livekit_out, "is_connected", lambda: False)
    monkeypatch.setattr(dvs, "_sidecar_bot", None)
    assert dvs.stream_speak_text("没人听", fid="x1") is False


def test_gate_does_not_need_discord_client(voice_loop, monkeypatch):
    """闸门看的是循环，不是 `_sidecar_bot`。循环没了才拒。"""
    monkeypatch.setattr(livekit_out, "is_connected", lambda: True)
    monkeypatch.setattr(dvs, "_sidecar_bot", None)
    monkeypatch.setattr(dvs, "_sidecar_loop", None)
    assert dvs.stream_speak_text("循环都没了", fid="x2") is False


# ── 2. Discord 开 / 关不影响语音线程 ──────────────────────────────────────

class _FakeBot:
    """够 `_spawn_sidecar_thread` / `stop_sidecar` 用的假 discord.Bot。"""

    def __init__(self):
        self.guilds = []
        self.started = threading.Event()
        self._closed = None
        self.close_calls = 0

    async def start(self, token):
        self._closed = asyncio.Event()
        self.started.set()
        await self._closed.wait()

    async def close(self):
        self.close_calls += 1
        if self._closed is not None:
            self._closed.set()


def test_discord_toggle_keeps_voice_loop(lk, monkeypatch):
    pytest.importorskip("discord")
    bots = []

    def fake_build(bot_name, guild_id="", voice_channel_id=""):
        b = _FakeBot()
        bots.append(b)
        return b

    monkeypatch.setattr(dvs, "_build_bot", fake_build)
    for name in ("_install_receive_probe", "_install_ssrc_rotation_patch",
                 "_install_dave_py_backend"):
        monkeypatch.setattr(dvs, name, lambda: None)
    monkeypatch.setattr(dvs, "apply_tts_voice", lambda b: None)
    persisted = []
    monkeypatch.setattr(dvs, "_persist_sidecar_enabled", lambda b, v: persisted.append(v))

    loop_before = dvs._sidecar_loop
    thread_before = dvs._sidecar_thread

    # /discordon 那条路：挂到同一条语音线程上，不另开线程
    th = dvs._spawn_sidecar_thread("testbot", "tok", "", "")
    assert th is thread_before
    assert _wait(lambda: bots and bots[0].started.is_set())
    assert dvs._sidecar_bot is bots[0] and dvs.is_sidecar_running()

    # /discordoff：只撤 Discord
    ok, _ = BotVoiceClient("testbot").disable("discord")
    assert ok and persisted[-1] is False
    assert bots[0].close_calls >= 1
    assert dvs._sidecar_bot is None and not dvs.is_sidecar_running()
    assert dvs._sidecar_loop is loop_before, "关 Discord 不许换掉 / 关掉语音线程的循环"
    assert dvs._sidecar_thread is thread_before and thread_before.is_alive()
    assert dvs.is_voice_loop_running()

    # 关掉之后 LiveKit 照样能说话（真的走到 consumer）
    spoken = []

    async def fake_do_speak(text, fid="", backend=""):
        spoken.append(text)

    monkeypatch.setattr(dvs, "_do_speak", fake_do_speak)
    assert dvs.stream_speak_text("关了 Discord 还能说", fid="r-after-off") is True
    assert _wait(lambda: spoken == ["关了 Discord 还能说"])

    # 再开：还是同一条线程，新的 Discord 客户端挂回去
    th2 = dvs._spawn_sidecar_thread("testbot", "tok", "", "")
    assert th2 is thread_before
    assert _wait(lambda: len(bots) == 2 and bots[1].started.is_set())
    assert dvs._sidecar_bot is bots[1]

    ok, _ = dvs.stop_sidecar("testbot")
    assert ok and dvs._sidecar_bot is None and dvs.is_voice_loop_running()


def test_start_voice_loop_is_idempotent(voice_loop):
    assert dvs.start_voice_loop("") is voice_loop
    assert dvs.start_voice_loop("other") is voice_loop


# ── 3. 打断三档 ──────────────────────────────────────────────────────────

@pytest.fixture
def blocking_speak(lk, monkeypatch):
    """把 `_do_speak` 换成一直不返回的假货，让 consumer 卡在第一条上。"""
    state = {"started": [], "cancelled": []}

    async def fake_do_speak(text, fid="", backend=""):
        state["started"].append(text)
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            state["cancelled"].append(text)
            raise

    monkeypatch.setattr(dvs, "_do_speak", fake_do_speak)
    stops = []
    monkeypatch.setattr(playback, "stop", lambda: stops.append(1) or True)
    state["stops"] = stops
    return state


def test_interrupt_all_drops_queue_and_cancels(blocking_speak):
    st = blocking_speak
    assert dvs.stream_speak_text("正在念的", fid="a1")
    assert _wait(lambda: st["started"] == ["正在念的"])
    assert dvs.stream_speak_text("排着的一", fid="a2")
    assert dvs.stream_speak_text("排着的二", fid="a3")
    assert _wait(lambda: _qsize() == 2)

    BotVoiceClient("t").interrupt("feishu:audio", queue="all")
    assert _wait(lambda: _qsize() == 0), "all 档要清空队列"
    assert _wait(lambda: st["cancelled"] == ["正在念的"]), "all 档要 cancel 正在念的"
    assert st["stops"], "all 档要停播放器"


def test_interrupt_hints_keeps_replies(blocking_speak):
    st = blocking_speak
    # 在念一条提示音；后面排两条提示音（reply 一入队就会把 hint 清掉，所以分开测）
    assert dvs.stream_speak_text("在念的提示", fid="")
    assert _wait(lambda: st["started"] == ["在念的提示"])
    assert dvs.stream_speak_text("提示一", fid="")
    assert dvs.stream_speak_text("提示二", fid="")
    assert _wait(lambda: _qsize() == 2)

    BotVoiceClient("t").interrupt("voice-new-message", queue="hints")
    assert _wait(lambda: _qsize() == 0), "hints 档要丢掉没播的提示"
    assert st["stops"], "hints 档要停播放器"
    assert st["cancelled"] == [], "hints 档不 cancel consumer"

    # 正式回复排着时，hints 档不碰它
    assert dvs.stream_speak_text("正式回复", fid="h-r1")
    assert _wait(lambda: _qsize() == 1)
    BotVoiceClient("t").interrupt("voice-new-message", queue="hints")
    time.sleep(0.1)
    assert _queue_items() == [("正式回复", True)]


def test_interrupt_keep_only_stops(blocking_speak):
    st = blocking_speak
    assert dvs.stream_speak_text("在念的", fid="k1")
    assert _wait(lambda: st["started"] == ["在念的"])
    assert dvs.stream_speak_text("排着的", fid="k2")
    assert _wait(lambda: _qsize() == 1)

    BotVoiceClient("t").interrupt("stop", queue="keep")
    time.sleep(0.1)
    assert st["stops"], "keep 档要停播放器"
    assert _qsize() == 1, "keep 档不碰队列"
    assert st["cancelled"] == []


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"]))
