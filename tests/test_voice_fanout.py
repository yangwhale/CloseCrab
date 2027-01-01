#!/usr/bin/env python3
"""_do_speak 三个出口的分流规则 —— 六种组合，含负例（全关时一帧都不该写）。

Discord / Zello 互斥，LiveKit 并联。改 `_fanout()` / `playback.py` 的出口之前先跑这个。

不碰真网络：把三个出口和 TTS 流全换成假的，只看 PCM 落到了谁手上。
"""
import asyncio, sys, types
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))

import pytest

from closecrab.voice import discord_voice_sidecar as D
from closecrab.voice import zello_voice_sidecar as Z
from closecrab.voice import livekit_out as L

CHUNK = b"\x01\x02" * 1920      # 20ms 48k 立体声


async def run_case(dc: bool, zl: bool, lk: bool):
    got = {"dc": 0, "zl": 0, "lk": 0}

    class FakeSource:
        def write(self, b): got["dc"] += len(b)
        # 2026-09-13 起 _do_speak 不再自己分流，交给统一播放器（playback.py）：
        # Discord 出口认的是 `_persistent_source` 属性、写之前看 buffered()（空了先垫追帧静音）。
        # 报「py-cord 那边还有货」，不垫 —— 这里只数真 PCM。
        def buffered(self): return len(CHUNK)
        def clear(self): pass

    src = FakeSource() if dc else None
    D._persistent_source = src
    D._get_persistent_source = lambda: src
    D.is_voice_connected = lambda: dc
    Z.is_connected = lambda: zl
    Z.zello_buf_write_threadsafe = lambda b: got.__setitem__("zl", got["zl"] + len(b))
    Z.zello_signal_done_threadsafe = lambda: None
    L.is_connected = lambda: lk
    L.write_threadsafe = lambda b: got.__setitem__("lk", got["lk"] + len(b))
    L.clear = lambda: None

    async def fake_stream(text):
        for _ in range(5):
            yield CHUNK
    D._gemini_tts_stream = fake_stream
    D._buf_path = lambda fid: None

    await D._do_speak("测试", backend="gemini")
    return got


# (discord, zello, livekit) → 期望 (dc, zl, lk) 各收到几字节
CASES = [
    ((True,  False, False), (5, 0, 0), "只有 Discord"),
    ((True,  False, True ), (5, 0, 5), "Discord + LiveKit 并联"),
    ((False, False, True ), (0, 0, 5), "只有 LiveKit（Discord 关着）"),
    ((False, True,  True ), (0, 5, 5), "Zello 顶上 + LiveKit 并联"),
    ((True,  True,  False), (5, 0, 0), "Discord 在，Zello 让位"),
    ((False, False, False), (0, 0, 0), "负例：全关，一帧都不该写"),
]

# run_case 直接改三个模块的属性；每个用例结束放回去，别漏给同进程后面的测试。
_PATCHED = {
    D: ("_persistent_source", "_get_persistent_source", "is_voice_connected", "_gemini_tts_stream", "_buf_path"),
    Z: ("is_connected", "zello_buf_write_threadsafe", "zello_signal_done_threadsafe"),
    L: ("is_connected", "write_threadsafe", "clear"),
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


@pytest.mark.parametrize("flags,want,name", CASES, ids=[c[2] for c in CASES])
def test_fanout(flags, want, name):
    n = len(CHUNK)
    got = asyncio.run(run_case(*flags))
    exp = {"dc": want[0] * n, "zl": want[1] * n, "lk": want[2] * n}
    print(f"{'✅' if got == exp else '❌'} {name:32} 期望 {want}  实得 "
          f"({got['dc']//n}, {got['zl']//n}, {got['lk']//n})")
    assert got == exp, name


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-s"]))
