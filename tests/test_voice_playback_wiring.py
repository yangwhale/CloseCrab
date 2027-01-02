#!/usr/bin/env python3
"""接线回归 —— `playback.py` 把统一播放器接到真出口上，这里测那层接线。

播放逻辑本身在 `test_voice_player.py` 里测过了（假出口、离线、10 倍速）。这份测的
是**只有接上真东西才会坏的那些地方**：

- 出口只剩 LiveKit（Zello、Discord 语音 2027-01-02 归档；Discord 的追帧垫 / 暂停补静音用例随之删掉）
- 暂停时 LiveKit 真安静、位置不动
- 直播段边合成边播，LiveKit 一字不差收到全部实音
- 位置写回 sidecar 那份 `_progress`，飞书进度条照旧读得到
- 打断：一帧不再写、排队的音频清掉

外部模块用假的，塞进 `sys.modules` —— 连 `from . import xxx` 那条导入路径
一起测到，不是 monkeypatch 掉函数了事。
"""
import importlib
import os
import struct
import sys
import time
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FRAME = 3840
SILENCE = b"\x00" * FRAME


def fake_modules():
    """造两个假模块并注册进 sys.modules，让 playback 的懒加载真的能 import 到。
    LiveKit 那个假模块同时顶 `livekit.room`（`is_connected`）和 `livekit.speaker`（`write_threadsafe` / `clear`）。"""
    dvs = types.ModuleType("closecrab.voice.discord_voice_sidecar")
    dvs.progress = {"fid": "", "played": 0, "total": 0, "active": False}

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

    lko = types.ModuleType("closecrab.livekit.fake")
    lko._online = False
    lko.frames = []
    lko.cleared = 0
    lko.is_connected = lambda: lko._online
    lko.write_threadsafe = lko.frames.append

    def _clear():
        lko.cleared += 1
        lko.frames.clear()
    lko.clear = _clear

    for full, mod in zip(_FAKED, (dvs, lko, lko)):
        pkg_name, leaf = full.rsplit(".", 1)
        sys.modules[full] = mod
        setattr(importlib.import_module(pkg_name), leaf, mod)
    return dvs, lko


DVS = LKO = playback = None
_FAKED = ("closecrab.voice.discord_voice_sidecar", "closecrab.livekit.room", "closecrab.livekit.speaker")
_MISSING = object()


def _install():
    """装假模块并导入 playback。pytest 下由 fixture 调、用完 _uninstall；脚本跑法在 main() 里调。
    （以前在模块顶层装：pytest 收集阶段就把假模块塞进 sys.modules，整轮后面的测试全拿到假货。）"""
    global DVS, LKO, playback
    saved = {}
    for full in _FAKED:
        pkg_name, leaf = full.rsplit(".", 1)
        saved[full] = (sys.modules.get(full, _MISSING), getattr(importlib.import_module(pkg_name), leaf, _MISSING))
    DVS, LKO = fake_modules()
    from closecrab.playback import output as _pb
    playback = _pb
    return saved


def _uninstall(saved):
    import shutil
    try:
        playback.get_player().close()
    finally:
        playback._player = None          # 关掉的单例别留给后面的人；下次 get_player() 重新建
        shutil.rmtree(BUF, ignore_errors=True)
        for full, (mod, attr) in saved.items():
            pkg_name, n = full.rsplit(".", 1)
            pkg = importlib.import_module(pkg_name)
            if mod is _MISSING:
                sys.modules.pop(full, None)
            else:
                sys.modules[full] = mod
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


def reset(*, livekit=False):
    """每个用例开始前把出口和播放器都归零。"""
    p = playback.get_player()
    p.stop_playback()
    p.buf_dir = BUF
    DVS.progress.update(fid="", played=0, total=0, active=False)
    LKO._online = livekit
    LKO.frames.clear()
    LKO.cleared = 0
    return p


results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"{'✅' if cond else '❌'} {name}" + (f"  — {detail}" if detail else ""))


# ── 1. 出口：只剩 LiveKit ──────────────────────────────────────────────
def t_outlets():
    reset(livekit=True)
    outs = playback.outlets()
    check("只有 LiveKit 一个出口", outs == {"livekit": True}, str(outs))

    reset()
    check("全离线时 any_online() 为 False", not playback.any_online())


# ── 3. 暂停：LiveKit 真安静，位置不动 ──────────────────────────────────
def t_pause_keeps_livekit_quiet():
    reset(livekit=True)
    write_buf("pz", ramp(100))
    playback.replay("pz")
    time.sleep(0.2)
    playback.pause()
    time.sleep(0.05)                        # 让已经在路上的那一帧落地
    n_lk = len(LKO.frames)
    pos = playback.progress()[0]
    time.sleep(0.4)
    got_lk = len(LKO.frames) - n_lk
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


# ── 6. barge-in：闭嘴，队列一起清 ──────────────────────────────────────
def t_interrupt():
    reset(livekit=True)
    write_buf("bi", ramp(200))
    playback.replay("bi")
    time.sleep(0.2)
    playback.stop()
    time.sleep(0.05)
    n_lk = len(LKO.frames)
    time.sleep(0.2)
    check("打断后 LiveKit 一帧不再写", len(LKO.frames) == n_lk,
          f"又写了 {len(LKO.frames) - n_lk} 帧")
    check("打断时排队的音频清了", LKO.cleared >= 1, f"livekit={LKO.cleared}")


# ── pytest 入口：每个 t_ 一个用例（`python3 <本文件>` 的脚本跑法照旧走 main()）──

def _run(fn):
    start = len(results)
    fn()
    bad = [n for n, ok, _ in results[start:] if not ok]
    assert not bad, f"失败: {bad}"


def test_outlets():
    _run(t_outlets)


def test_pause_keeps_livekit_quiet():
    _run(t_pause_keeps_livekit_quiet)


def test_progress_bridge():
    _run(t_progress_bridge)


def test_live_playout():
    _run(t_live_playout)


def test_interrupt():
    _run(t_interrupt)


def main():
    saved = _install()
    try:
        for fn in (t_outlets, t_pause_keeps_livekit_quiet,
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
