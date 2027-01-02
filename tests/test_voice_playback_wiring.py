#!/usr/bin/env python3
"""接线回归 —— `playback.py` 把统一播放器接到真出口上，这里测那层接线。

播放逻辑本身在 `test_voice_player.py` 里测过了（假出口、离线、10 倍速）。这份测的
是**只有接上真东西才会坏的那些地方**：

- Discord 和 LiveKit 并联
- 追帧垫：py-cord 那边空了就先垫静音，不空一帧都不加
- 暂停时 Discord 仍要收到帧，否则 py-cord 的 idle 自停会把播放掐了
- 直播段边合成边播，LiveKit 一字不差收到全部实音
- 位置写回 sidecar 那份 `_progress`，飞书进度条照旧读得到

两个外部模块用假的，塞进 `sys.modules` —— 连 `from . import xxx` 那条导入路径
一起测到，不是 monkeypatch 掉函数了事。
"""
import os
import struct
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FRAME = 3840
SILENCE = b"\x00" * FRAME


# ── 假的 py-cord 持久 source：只记账，不真发包 ──────────────────────────
class FakeSource:
    def __init__(self):
        self.buf = bytearray()
        self.frames = []          # 每次 write 的内容，顺序保留
        self.cleared = 0

    def write(self, pcm):
        self.buf.extend(pcm)
        self.frames.append(pcm)

    def buffered(self):
        return len(self.buf)

    def clear(self):
        self.buf.clear()
        self.cleared += 1

    def drain_one(self):
        """模拟 py-cord 播放线程每 20ms 取走一帧。"""
        if len(self.buf) >= FRAME:
            del self.buf[:FRAME]


def fake_modules():
    """造两个假模块并注册进 sys.modules，让 playback 的懒加载真的能 import 到。"""
    import closecrab.voice as pkg

    dvs = types.ModuleType("closecrab.voice.discord_voice_sidecar")
    dvs.progress = {"fid": "", "played": 0, "total": 0, "active": False}
    dvs._persistent_source = None
    dvs._dc_connected = False
    dvs._sidecar_loop = None
    dvs._sidecar_bot = None
    dvs.is_voice_connected = lambda: dvs._dc_connected

    def _set_progress(fid=None, *, played=None, total=None, active=None):
        if fid is not None:
            dvs.progress["fid"] = fid
        if played is not None:
            dvs.progress["played"] = played
        if total is not None:
            dvs.progress["total"] = total
        if active is not None:
            dvs.progress["active"] = active
    dvs._set_progress = _set_progress
    dvs._get_persistent_source = lambda: dvs._persistent_source

    lko = types.ModuleType("closecrab.voice.livekit_out")
    lko._online = False
    lko.frames = []
    lko.cleared = 0
    lko.is_connected = lambda: lko._online
    lko.write_threadsafe = lko.frames.append

    def _clear():
        lko.cleared += 1
        lko.frames.clear()
    lko.clear = _clear

    for name, mod in (("discord_voice_sidecar", dvs), ("livekit_out", lko)):
        sys.modules[f"closecrab.voice.{name}"] = mod
        setattr(pkg, name, mod)
    return dvs, lko


DVS = LKO = playback = None
_FAKED = ("discord_voice_sidecar", "livekit_out")
_MISSING = object()


def _install():
    """装假模块并导入 playback。pytest 下由 fixture 调、用完 _uninstall；脚本跑法在 main() 里调。
    （以前在模块顶层装：pytest 收集阶段就把假模块塞进 sys.modules，整轮后面的测试全拿到假货。）"""
    global DVS, LKO, playback
    import closecrab.voice as pkg
    saved = {n: (sys.modules.get(f"closecrab.voice.{n}", _MISSING), getattr(pkg, n, _MISSING))
             for n in _FAKED}
    DVS, LKO = fake_modules()
    from closecrab.playback import output as _pb
    playback = _pb
    return saved


def _uninstall(saved):
    import shutil
    import closecrab.voice as pkg
    try:
        playback.get_player().close()
    finally:
        playback._player = None          # 关掉的单例别留给后面的人；下次 get_player() 重新建
        shutil.rmtree(BUF, ignore_errors=True)
        for n, (mod, attr) in saved.items():
            if mod is _MISSING:
                sys.modules.pop(f"closecrab.voice.{n}", None)
            else:
                sys.modules[f"closecrab.voice.{n}"] = mod
            if attr is _MISSING:
                if hasattr(pkg, n):
                    delattr(pkg, n)
            else:
                setattr(pkg, n, attr)


@pytest.fixture(scope="module", autouse=True)
def _fake_outlets():
    saved = _install()
    yield
    _uninstall(saved)

BUF = "/tmp/playback-wiring-test"


def ramp(nframes):
    return b"".join(struct.pack("<h", i % 30000 + 1) * (FRAME // 2)
                    for i in range(nframes))


def write_buf(fid, data):
    os.makedirs(BUF, exist_ok=True)
    p = os.path.join(BUF, f"{fid}.pcm")
    with open(p, "wb") as f:
        f.write(data)
    return p


def reset(*, discord=False, livekit=False):
    """每个用例开始前把出口和播放器都归零。"""
    p = playback.get_player()
    p.stop_playback()
    p.buf_dir = BUF
    DVS._dc_connected = discord
    DVS._persistent_source = FakeSource() if discord else None
    DVS.progress.update(fid="", played=0, total=0, active=False)
    LKO._online = livekit
    LKO.frames.clear()
    LKO.cleared = 0
    return p


def drain_discord(seconds):
    """一边等一边模拟 py-cord 每 20ms 取一帧 —— 不取的话 buffer 只涨不落，
    追帧垫那条用例会看不出区别。"""
    t0 = time.time()
    while time.time() - t0 < seconds:
        src = DVS._persistent_source
        if src is not None:
            src.drain_one()
        time.sleep(0.02)


results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {detail}" if detail else ""))


# ── 1. 出口：Discord 和 LiveKit 并联 ──────────────────────────────────
def t_outlets():
    reset(discord=True, livekit=True)
    outs = playback.outlets()
    check("两路都在线", outs == {"discord": True, "livekit": True}, str(outs))

    reset(discord=False, livekit=True)
    outs = playback.outlets()
    check("只有 LiveKit", outs == {"discord": False, "livekit": True}, str(outs))

    reset()
    check("全离线时 any_online() 为 False", not playback.any_online())


# ── 2. 追帧垫：空了才垫，不空一帧都不加 ────────────────────────────────
def t_lead():
    reset(discord=True)
    src = DVS._persistent_source
    write_buf("lead", ramp(20))
    playback.replay("lead")
    time.sleep(0.06)                       # 让它写进头两三帧，先不取走
    first = src.frames[0] if src.frames else b""
    check("第一次写之前先垫了静音（py-cord 那边本来是空的）",
          first == SILENCE * 5, f"首次写入 {len(first)}B，期望 {5 * FRAME}B 静音")
    n_before = len(src.frames)
    time.sleep(0.06)
    # buffer 里还压着垫的 5 帧，不该再垫
    padded = sum(1 for f in src.frames[n_before:] if f == SILENCE * 5)
    check("buffer 没空就一帧都不再垫", padded == 0,
          f"又垫了 {padded} 次")
    playback.stop()


# ── 3. 暂停：Discord 仍收帧（防 idle 自停），LiveKit 真安静 ────────────
def t_pause_keeps_discord_alive():
    reset(discord=True, livekit=True)
    src = DVS._persistent_source
    write_buf("pz", ramp(100))
    playback.replay("pz")
    drain_discord(0.2)
    playback.pause()
    n_dc, n_lk = len(src.frames), len(LKO.frames)
    pos = playback.progress()[0]
    drain_discord(0.4)                      # 暂停期间持续 20 帧左右
    got_dc = len(src.frames) - n_dc
    got_lk = len(LKO.frames) - n_lk
    check("暂停时 Discord 仍在收帧（否则 py-cord 2 秒后自停）", got_dc >= 10,
          f"暂停 0.4s 收到 {got_dc} 帧")
    # 只验「全是静音」不验「恰好一帧」—— buffer 万一被取空，追帧垫会合法地
    # 一次写 5 帧，那也还是静音。
    check("暂停时给 Discord 的是静音，不是往下播",
          all(not f.strip(b"\x00") for f in src.frames[n_dc:]), f"{got_dc} 帧")
    check("暂停时 LiveKit 真安静", got_lk == 0, f"LiveKit 多收了 {got_lk} 帧")
    check("暂停期间位置不动", abs(playback.progress()[0] - pos) < 1e-9,
          f"{pos:.3f} → {playback.progress()[0]:.3f}")
    playback.stop()


# ── 4. 进度桥接：飞书那条读进度的路不能断 ──────────────────────────────
def t_progress_bridge():
    reset(livekit=True)
    write_buf("pg", ramp(30))
    playback.replay("pg")
    time.sleep(0.2)
    check("位置写回了 sidecar 的 _progress", DVS.progress["fid"] == "pg"
          and DVS.progress["played"] > 0 and DVS.progress["active"],
          str(DVS.progress))
    time.sleep(0.8)
    check("播完后 active 翻 False、fid 保留（卡片靠它显示已播完）",
          not DVS.progress["active"] and DVS.progress["fid"] == "pg",
          str(DVS.progress))


# ── 5. 直播段：边合成边播，播完 LiveKit 收齐全部实音 ──────────────────
def t_live_playout():
    reset(livekit=True)
    playback.begin("zd")
    playback.feed(ramp(25))
    playback.end()                          # 生成完了，但还差半秒才播完
    t0 = time.time()
    while time.time() - t0 < 3 and playback.progress()[2]:
        time.sleep(0.02)
    time.sleep(0.1)
    check("播完后播放器放手", not playback.progress()[2], str(playback.progress()))
    check("LiveKit 收到了全部实音",
          b"".join(f for f in LKO.frames if f.strip(b"\x00")) == ramp(25),
          f"实音 {sum(1 for f in LKO.frames if f.strip(bytes(1)))} 帧")


# ── 6. barge-in：三路一起闭嘴，队列一起清 ──────────────────────────────
def t_interrupt():
    reset(discord=True, livekit=True)
    src = DVS._persistent_source
    write_buf("bi", ramp(200))
    playback.replay("bi")
    drain_discord(0.2)
    playback.stop()
    n_dc, n_lk = len(src.frames), len(LKO.frames)
    time.sleep(0.2)
    check("打断后 Discord 一帧不再写", len(src.frames) == n_dc,
          f"又写了 {len(src.frames) - n_dc} 帧")
    check("打断后 LiveKit 一帧不再写", len(LKO.frames) == n_lk,
          f"又写了 {len(LKO.frames) - n_lk} 帧")
    check("打断时两路排队的音频都清了", src.cleared >= 1 and LKO.cleared >= 1,
          f"discord={src.cleared} livekit={LKO.cleared}")


# ── pytest 入口：每个 t_ 一个用例（`python3 <本文件>` 的脚本跑法照旧走 main()）──

def _run(fn):
    start = len(results)
    fn()
    bad = [n for n, ok, _ in results[start:] if not ok]
    assert not bad, f"失败: {bad}"


def test_outlets():
    _run(t_outlets)


def test_lead():
    _run(t_lead)


def test_pause_keeps_discord_alive():
    _run(t_pause_keeps_discord_alive)


def test_progress_bridge():
    _run(t_progress_bridge)


def test_live_playout():
    _run(t_live_playout)


def test_interrupt():
    _run(t_interrupt)


def main():
    saved = _install()
    try:
        for fn in (t_outlets, t_lead, t_pause_keeps_discord_alive,
                   t_progress_bridge, t_live_playout, t_interrupt):
            print(f"\n── {fn.__name__} ──")
            fn()
    finally:
        _uninstall(saved)
    bad = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(bad)}/{len(results)} 通过"
          + ("" if not bad else f" —— 失败: {bad}"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
