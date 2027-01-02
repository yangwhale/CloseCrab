"""自重启前等语音播完：用户暂停着不算「在播」。

回归（2027-01-01 小爱同学）：03:20 App 打断暂停了一段回复，之后没人按继续；那段卡在
`wait_playout` 里等继续，`_current_speak_task` / `_reply_in_flight` 一直是真的。06:01 自重启
`wait_voice_idle` 就等满 180 秒上限，日志还说「正式输出正在播（播放器）」—— 其实没出声。

用真的 `UnifiedPlayer`（只把出口换成假的）。
"""
import asyncio

import pytest

SEC = 48000 * 2 * 2


@pytest.fixture
def rig(monkeypatch, tmp_path):
    from closecrab.playback import speak_queue
    from closecrab.playback import output as P
    from closecrab.playback.player import Sink, UnifiedPlayer

    player = UnifiedPlayer([Sink(name="livekit", write=lambda pcm: None, online=lambda: True)],
                           buf_dir=str(tmp_path), frame_interval_s=0.004)
    player.start()
    monkeypatch.setattr(P, "_player", player)
    monkeypatch.setattr(P, "_hold_next", False)
    monkeypatch.setattr(speak_queue, "_speak_queue", None)
    monkeypatch.setattr(speak_queue, "_tts_active", False)
    monkeypatch.setattr(speak_queue, "_current_reply_fid", "")
    # 一段回复正卡在 consumer 里（_play_job → wait_playout）
    monkeypatch.setattr(speak_queue, "_current_speak_task", object())
    monkeypatch.setattr(speak_queue, "_reply_in_flight", True)
    assert P.begin("fid-1")
    P.feed(b"\x01" * (10 * SEC))
    yield speak_queue, P
    P.stop()
    player.close()


def test_paused_counts_as_idle(rig):
    speak_queue, P = rig
    assert P.pause()
    waited = asyncio.run(speak_queue.wait_voice_idle(timeout=5.0, poll=0.01))
    assert waited < 1.0
    assert speak_queue.hint_allowed() == (False, "用户暂停着")


def test_really_playing_still_waits(rig):
    speak_queue, P = rig
    waited = asyncio.run(speak_queue.wait_voice_idle(timeout=0.3, poll=0.01))
    assert waited >= 0.28
    assert speak_queue.hint_allowed() == (False, "正式输出正在播（播放器）")
