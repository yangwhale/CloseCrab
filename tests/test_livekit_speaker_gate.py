"""`livekit/speaker.py` 的本地音轨闸门：没在说话就不发包。

2026-09-24：`_pump` 注释说「不补静音，安静就该真安静」，但原生 AudioSource
队列空了会自己产零帧 —— 这一路没人说话时满速发静音，整天不停。
修法是说完就 mute、有音频要播再 unmute，打开时先垫一小段静音预热。

断言：
  1. 刚连上 → 轨是静音的
  2. 来了音频 → 先打开，再放
  3. 打开后**先垫 _WARMUP_MS 的静音**再放真声音（不垫会削第一个字）
  4. 一秒没新音频、且播放器说这段播完了 → 关掉（不然跟没做一样）
  6/7. TTS 句间停顿、播放器还在播 → 不许关；播完才关（09-24 的事故）
  （原来还有 5：数字人接管出口时本地轨不许打开 —— 数字人 2027-01-02 归档，那条随之删掉。）

跑法：`python3 -m pytest tests/test_livekit_speaker_gate.py`（或 `python3 tests/test_livekit_speaker_gate.py`）（不起 LiveKit、不发网络）。
"""
import asyncio
import sys

import pytest

pytestmark = pytest.mark.slow   # 真等 _pump 的 1 秒空闲判定，三个场景约 5 秒

sys.path.insert(0, ".")
from closecrab.livekit import speaker as lk_speaker  # noqa: E402
from closecrab.livekit import state as lk_state  # noqa: E402

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    ok, fail = (ok + 1, fail) if cond else (ok, fail + 1)
    print("  ✅" if cond else "  ❌", name, "" if cond else f"— {detail}")
    if not cond:
        _failed.append(f"{name} — {detail}" if detail else name)


_failed: list = []


def _done():
    """一个 test_ 里所有 check 跑完再判：失败的条目一起列出来。"""
    bad = list(_failed)
    _failed.clear()
    assert not bad, "失败：\n" + "\n".join(bad)


class FakeTrack:
    def __init__(self):
        self.muted = False
        self.log = []

    def mute(self):
        self.muted = True
        self.log.append("mute")

    def unmute(self):
        self.muted = False
        self.log.append("unmute")


class FakeSource:
    def __init__(self, track):
        self.track = track
        self.frames = []          # (是否全零, 当时轨是否静音)

    async def capture_frame(self, frame):
        data = bytes(frame.data.cast("B")) if hasattr(frame.data, "cast") else bytes(frame.data)
        self.frames.append((not any(data), self.track.muted))


def _reset():
    trk = FakeTrack()
    src = FakeSource(trk)
    lk_state._track, lk_state._source = trk, src
    assert not hasattr(lk_state, "_sink") and not hasattr(lk_speaker, "_set_sink"), "数字人出口已归档"

    lk_state._pending = bytearray()
    lk_state._has_data = asyncio.Event()
    lk_state._stopping = False
    return trk, src


async def _feed(ms):
    lk_state._pending.extend(b"\x01\x02" * (lk_speaker._OUT_RATE * ms // 1000))
    lk_state._has_data.set()


async def scenario_main():
    trk, src = _reset()
    lk_speaker._gate(False, "刚连上")
    check("1. 刚连上时轨是静音的", trk.muted)

    dead = asyncio.Event()
    pump = asyncio.create_task(lk_speaker._pump(dead))
    await asyncio.sleep(0.05)
    await _feed(100)                       # 100ms 真音频 = 5 帧
    await asyncio.sleep(0.3)
    check("2. 来了音频先打开", trk.log[:2] == ["mute", "unmute"], trk.log)
    warm = lk_speaker._WARMUP_MS // lk_speaker._FRAME_MS
    head = src.frames[:warm]
    check("3a. 打开后先垫静音帧", len(head) == warm and all(z for z, _ in head),
          f"前 {warm} 帧: {head}")
    check("3b. 垫完才是真声音", src.frames[warm:warm + 1] and not src.frames[warm][0],
          src.frames[warm:warm + 2])
    check("3c. 放声音时轨是开着的", all(not m for _, m in src.frames), src.frames[:3])

    await asyncio.sleep(1.3)               # 超过 _pump 的 1 秒空闲判定
    check("4. 一秒没新音频就关掉", trk.muted and trk.log[-1] == "mute", trk.log)
    dead.set()
    await asyncio.wait_for(pump, 3)


async def scenario_tts_gap():
    """6. 2026-09-24 的真实事故：TTS 句间停了好几秒，播放器仍在播这一段 → **不许关**。
       7. 播放器说播完了（或暂停了）→ 才关。"""
    trk, src = _reset()
    lk_speaker._gate(False, "刚连上")
    playing = {"v": True}
    orig = lk_speaker._still_playing
    lk_speaker._still_playing = lambda: playing["v"]
    try:
        dead = asyncio.Event()
        pump = asyncio.create_task(lk_speaker._pump(dead))
        await asyncio.sleep(0.05)
        await _feed(100)
        await asyncio.sleep(1.5)            # 缓冲空了超过一秒，但播放器还在播
        check("6. 句间停顿（播放器仍在播）不许关轨", not trk.muted, trk.log)
        playing["v"] = False                # 这一段真播完了
        await asyncio.sleep(1.3)
        check("7. 播放器说播完了才关", trk.muted, trk.log)
        dead.set()
        await asyncio.wait_for(pump, 3)
    finally:
        lk_speaker._still_playing = orig


@pytest.fixture(autouse=True)
def _restore_livekit_state():
    """_reset() 直接改 `livekit.state` 的模块全局；用完放回去，别漏给同进程后面的测试。"""
    names = ("_track", "_source", "_pending", "_has_data", "_stopping")
    saved = {n: getattr(lk_state, n) for n in names if hasattr(lk_state, n)}
    from closecrab.playback import output as playback
    had_player = playback._player is not None
    yield
    for n, v in saved.items():
        setattr(lk_state, n, v)
    # _pump 每秒问一次 `_still_playing()` → playback.player_progress() → get_player()，
    # 会顺手建出进程级的统一播放器单例（带一条 voice-player 线程）。原来没有就收掉，
    # 不然后面的测试（播放口令、三端对称那几份）会撞上一个本不该存在的播放器。
    if not had_player and playback._player is not None:
        playback._player.close()
        playback._player = None


def test_gate_main():
    _failed.clear()
    asyncio.run(scenario_main())
    _done()


def test_gate_tts_gap():
    _failed.clear()
    asyncio.run(scenario_tts_gap())
    _done()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-s"]))
