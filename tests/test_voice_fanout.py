#!/usr/bin/env python3
"""_do_speak 出口的分流规则 —— 两种组合，含负例（全关时一帧都不该写）。

只剩 LiveKit 一个出口（Zello、Discord 语音 2027-01-02 归档）。改 `playback.py` 的出口之前先跑这个。

不碰真网络：把出口和 TTS 流全换成假的，只看 PCM 落到了谁手上。
"""
import asyncio, sys
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))

import pytest

from closecrab.playback import replay_buf
from closecrab.playback import speak_queue
from closecrab.playback import synth
from closecrab.livekit import room as lk_room
from closecrab.livekit import speaker as lk_speaker

CHUNK = b"\x01\x02" * 1920      # 20ms 48k 立体声


async def run_case(lk: bool):
    got = {"lk": 0}
    lk_room.is_connected = lambda: lk
    lk_speaker.write_threadsafe = lambda b: got.__setitem__("lk", got["lk"] + len(b))
    lk_speaker.clear = lambda: None

    async def fake_stream(text):
        for _ in range(5):
            yield CHUNK
    synth._gemini_tts_stream = fake_stream
    replay_buf._buf_path = lambda fid: None

    await speak_queue._do_speak("测试", backend="gemini")
    return got


# livekit → 期望 lk 收到几帧
CASES = [
    (True, 5, "只有 LiveKit"),
    (False, 0, "负例：全关，一帧都不该写"),
]

# run_case 直接改模块的属性；每个用例结束放回去，别漏给同进程后面的测试。
_PATCHED = {
    synth: ("_gemini_tts_stream",),
    replay_buf: ("_buf_path",),
    lk_room: ("is_connected",),
    lk_speaker: ("write_threadsafe", "clear"),
}


@pytest.fixture(autouse=True)
def _restore_outlets(monkeypatch):
    from closecrab.playback import output as playback
    had_player = playback._player is not None
    for mod, names in _PATCHED.items():
        for n in names:
            monkeypatch.setattr(mod, n, getattr(mod, n))
    yield
    # _do_speak → playback.feed() 会建出进程级的统一播放器单例（带 voice-player 线程）；
    # 原来没有就收掉，别把一个正在「播」的播放器留给后面的测试。
    if not had_player and playback._player is not None:
        playback._player.close()
        playback._player = None


@pytest.mark.parametrize("lk,want,name", CASES, ids=[c[2] for c in CASES])
def test_fanout(lk, want, name):
    n = len(CHUNK)
    got = asyncio.run(run_case(lk))
    print(f"{'✅' if got['lk'] == want * n else '❌'} {name:32} 期望 {want}  实得 {got['lk'] // n}")
    assert got == {"lk": want * n}, name


def test_outlets_only_livekit():
    from closecrab.playback import output as playback
    assert set(playback.outlets()) == {"livekit"}


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-s"]))
