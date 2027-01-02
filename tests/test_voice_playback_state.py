#!/usr/bin/env python3
"""服务端播放状态 —— 所有设备跟着它走（Chris 2026-12-15 11:07 / 11:10）。

起因：「原来播的是远程直播流，所以不管在 MacBook 上点还是在手机上点，都能同步操作播放：在 MacBook 上点个重播，
手机上就能听见声音。」预合成上线后每台 App 各自本地播，Mac 上点重播只有 Mac 响。
他定的方向：**服务器端维护一个播放状态，任何一个设备的操作都去更改这个播放状态，其他设备都跟服务器端的播放状态保持一致。**

这份测试钉三层：
  ① `playstate.PlayState` 纯状态机（钟可注入）：锚点 ＋ 时间戳、版本号单调、每次变化都广播；
  ② `choose_mode`：什么时候各自本地放、什么时候服务端推直播流（老 App 兼容）；
  ③ 接上真的 consumer / `_play_job` / `UnifiedPlayer`：Chris 的场景 —— Mac 点重播一条旧回复 → 服务端状态换成这段
     → 手机（有文件）按状态本地放 / （没文件）听直播流；Mac 点暂停 → 状态停住 → 手机停。
App 那一半（收到状态 → 本地该做什么）在 agent-starter-swift `Tests/CCPlaySyncTests.swift`。
"""
import asyncio
import json
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.playback import playstate as PS  # noqa: E402
from closecrab.playback import speak_queue  # noqa: E402

SEC = 48000 * 2 * 2
FRAME_S = 0.004


class Clock:
    def __init__(self, t=1_000_000):
        self.t = t

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += int(s * 1000)


# ── ① 纯状态机 ─────────────────────────────────────────────────────────────

def test_anchor_position_and_version():
    c = Clock()
    st = PS.PlayState(clock=c)
    seen = []
    st.listener = seen.append
    v0 = st.ver
    st.start("A", 7, PS.LOCAL, 30.0)
    assert st.position() == 0
    c.adv(2.5)
    assert abs(st.position() - 2.5) < 1e-9, "在放：位置 ＝ pos ＋ (现在 − at)"
    assert st.pause()
    c.adv(10)
    assert abs(st.position() - 2.5) < 1e-9, "停着：钟不走"
    assert not st.pause(), "停着再停不算变化"
    assert st.resume()
    c.adv(1)
    assert abs(st.position() - 3.5) < 1e-9
    assert st.seek_by(-10)
    assert st.position() == 0, "夹在 0"
    assert st.seek_to(99)
    assert st.position() == 30, "夹在总长"
    vers = [s["ver"] for s in seen]
    assert vers == sorted(vers) and len(set(vers)) == len(vers) and vers[0] > v0, "每次变化版本号严格递增"
    snap = seen[-1]
    for k in ("ver", "now", "fid", "seq", "st", "pos", "at", "dur", "mode", "hold", "q", "queued"):
        assert k in snap
    assert snap["fid"] == "A" and snap["mode"] == "local" and snap["seq"] == 7


def test_end_keeps_fid_and_unknown_duration_is_null():
    c = Clock()
    st = PS.PlayState(clock=c)
    st.start("A", 1, PS.LIVE, None)
    assert st.snapshot()["dur"] is None, "还在合成：总长如实给 null，不编分母"
    c.adv(3)
    assert st.set_dur("A", 12.0) and abs(st.position() - 3) < 1e-9, "定总长不动位置"
    assert not st.set_dur("B", 5.0), "不是当前段不动"
    assert st.end("A")
    s = st.snapshot()
    assert s["st"] == "idle" and s["fid"] == "A", "放完 fid 保留（界面画重播）"
    assert not st.end("A") and not st.pause(), "空闲时暂停不算数"


def test_end_due_uses_clock_and_pause_stops_it():
    c = Clock()
    st = PS.PlayState(clock=c)
    st.start("A", 1, PS.LOCAL, 5.0)
    c.adv(5.2)
    assert not st.end_due("A", 0.5), "余量内不算完"
    st.pause()
    c.adv(100)
    assert not st.end_due("A", 0.5), "停着钟不走：多久都不算完（暂停 ＝ 整个队列停）"
    st.resume()
    c.adv(0.6)          # 停住时位置夹在总长 5.0，继续后再走满 0.5 秒余量
    assert st.end_due("A", 0.5)
    assert not st.end_due("B", 0.5)


def test_reanchor_only_when_drift_large():
    c = Clock()
    st = PS.PlayState(clock=c)
    st.start("A", 1, PS.LIVE, None)
    v = st.ver
    c.adv(2)
    assert not st.reanchor(1.8), "差 0.2 秒不重发"
    assert st.ver == v
    assert st.reanchor(1.0), "播放器欠载落后 1 秒：对表"
    assert abs(st.position() - 1.0) < 1e-9


def test_hold_and_queue_broadcast_on_change_only():
    st = PS.PlayState(clock=Clock())
    seen = []
    st.listener = seen.append
    assert st.set_hold(True) and not st.set_hold(True)
    assert st.set_queue(["B", "C"]) and not st.set_queue(["B", "C"])
    st.start("B", 2, PS.LIVE, 3.0)
    assert st.snapshot()["q"] == ["C"], "开播的段从队列里拿掉"
    assert st.snapshot()["hold"] is False, "开播即落在这段上，hold 清掉"
    assert len(seen) == 3


# ── ② 怎么出声 ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("apps,got,sync,complete,avatar,want", [
    (["mac", "phone"], {"mac", "phone"}, {"mac", "phone"}, True, False, "local"),
    (["mac", "phone"], {"mac"}, {"mac", "phone"}, True, False, "live"),           # 手机没文件 → 直播流
    (["mac", "phone"], {"mac", "phone"}, {"mac"}, True, False, "live"),           # 手机是老 App → 直播流
    (["old"], {"old"}, set(), True, False, "local"),                               # 只有一台老 App：照 12-14
    ([], set(), set(), True, False, "live"),
    (["mac"], {"mac"}, {"mac"}, False, False, "live"),                             # 缺字的段
    (["mac"], {"mac"}, {"mac"}, True, True, "live"),                               # 挂着数字人
])
def test_choose_mode(apps, got, sync, complete, avatar, want):
    assert PS.choose_mode(complete=complete, apps=apps, got=got, sync=sync, avatar=avatar) == want


# ── ③ 接上真的 consumer / 播放器 ───────────────────────────────────────────

@pytest.fixture
def rig(monkeypatch, tmp_path):
    from closecrab.playback import replay_buf
    from closecrab.playback import speak_queue
    from closecrab.app import playsync
    from closecrab.app import reply_audio
    from closecrab.livekit import identity as lk_identity
    from closecrab.livekit import room as lk_room
    from closecrab.livekit import state as lk_state
    from closecrab.playback import output as P
    from closecrab.playback.player import Sink, UnifiedPlayer

    ev = []
    states = []
    player = UnifiedPlayer([Sink(name="livekit", write=lambda pcm: None, online=lambda: True)],
                           buf_dir=str(tmp_path), frame_interval_s=FRAME_S)
    player.start()
    monkeypatch.setattr(P, "_player", player)
    monkeypatch.setattr(P, "_hold_next", False)
    monkeypatch.setattr(P, "outlets", lambda: {"livekit": not P._livekit_suppressed})
    monkeypatch.setattr(replay_buf, "_BUF_DIR", str(tmp_path))
    monkeypatch.setattr(replay_buf, "_maybe_gc_buf_dir", lambda: None)
    monkeypatch.setattr(replay_buf, "_maybe_gc_tts_cache", lambda: None)
    monkeypatch.setattr(speak_queue, "_pipeline", None)
    monkeypatch.setattr(speak_queue, "_pipeline_loop", None)
    monkeypatch.setattr(speak_queue, "_skip_fids", {})
    monkeypatch.setattr(speak_queue, "_current_reply_fid", "")
    monkeypatch.setattr(speak_queue, "_drop_before", None)
    monkeypatch.setattr(speak_queue, "_reply_in_flight", False)
    monkeypatch.setattr(speak_queue, "_tts_interrupted", False)

    secs = {}

    async def fake_tts(text, backend=""):
        await asyncio.sleep(0.01)
        yield b"\x01" * int(secs.get(text, 3) * SEC)
    monkeypatch.setattr(speak_queue, "_tts_pcm_stream", fake_tts)
    monkeypatch.setattr(speak_queue, "_synth_job_stream", lambda job: fake_tts(job.text))

    monkeypatch.setattr(playsync, "publish_reply_turn",
                        lambda fid, seq, mode, paused=False: ev.append(("turn", fid, mode)))
    monkeypatch.setattr(playsync, "publish_reply_stop", lambda seq: ev.append(("stop_app",)))
    monkeypatch.setattr(reply_audio, "publish_reply_audio_pcm",
                        lambda fid, pcm, seq, **kw: ev.append(("push", fid)) or True)
    monkeypatch.setattr(lk_room, "is_connected", lambda: True)
    monkeypatch.setattr(lk_state, "_connected", True)
    apps = ["mac", "phone"]
    monkeypatch.setattr(lk_identity, "_current_apps", lambda: list(apps))
    playsync.forget_reply_acks()
    playsync._sync_apps.clear()
    monkeypatch.setattr(PS.STATE, "listener", states.append)

    yield types.SimpleNamespace(M=playsync, P=P, player=player, ev=ev, states=states, secs=secs,
                                apps=apps, tmp=tmp_path)
    player.close()
    playsync.forget_reply_acks()
    playsync._sync_apps.clear()


class Run:
    def __init__(self, rig):
        self.r = rig
        self.task = None

    async def __aenter__(self):
        speak_queue._speak_queue = asyncio.Queue()
        speak_queue._voice_loop = asyncio.get_running_loop()
        self.task = asyncio.create_task(speak_queue._speak_consumer())
        return self

    async def __aexit__(self, *exc):
        for _ in range(100):
            if self.task.done():
                break
            self.task.cancel()
            await asyncio.sleep(0.01)
        speak_queue._speak_queue = None
        speak_queue._voice_loop = None

    async def say(self, fid, secs=3):
        self.r.secs[fid] = secs
        await speak_queue._enqueue_speak(fid, fid)

    async def until(self, cond, timeout=5.0, what=""):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"等不到：{what}；状态 {PS.STATE.snapshot()}，事件 {self.r.ev}")


def _old_segment(rig, fid, secs=3.0):
    """一条早就放完的旧回复：服务端重播缓存在。"""
    with open(os.path.join(str(rig.tmp), f"{fid}.pcm"), "wb") as f:
        f.write(b"\x03" * int(secs * SEC))


def _both_new_apps(rig, have=("mac", "phone"), fid="OLD"):
    for a in rig.apps:
        rig.M.note_sync_app(a)
    for a in have:
        rig.M.note_reply_got(fid, a)


def _last(rig):
    return rig.states[-1] if rig.states else {}


def test_chris_mac_replays_old_reply_phone_has_file_plays_local(rig):
    """Chris 11:07：Mac 上点重播一条旧回复 → 服务端状态换成这段（local）→ 手机收到状态在本地放。
    服务端 LiveKit 这一路不推流（不然手机听两遍）。Mac 点暂停 → 状态停住 → 手机跟着停。"""
    _old_segment(rig, "OLD", 3)
    _both_new_apps(rig)

    async def go():
        async with Run(rig) as R:
            assert speak_queue.request_replay("OLD") is True, "Mac 点重播（任何设备的 RPC 都进这里）"
            await R.until(lambda: _last(rig).get("fid") == "OLD" and _last(rig).get("st") == "playing",
                          what="状态换成 OLD 在放")
            s = _last(rig)
            assert s["mode"] == "local" and s["pos"] == 0 and s["dur"] and abs(s["dur"] - 3) < 0.01
            assert rig.P._livekit_suppressed, "local：LiveKit 这一路让出来，不推流"
            await asyncio.sleep(0.3)
            # Mac 点暂停（`cc.playback.pause {fid}` → BotVoiceClient.control → playback.pause）
            assert rig.P.pause() is True
            p = _last(rig)
            assert p["st"] == "paused" and p["fid"] == "OLD" and 0.2 < p["pos"] < 1.0, p
            assert not rig.P.hold_next_pending(), "停的是这段，不是「下一段先停住」"
            await asyncio.sleep(3.5)
            assert PS.STATE.is_paused("OLD"), "停着：服务端不按钟判放完、不往下轮"
            assert rig.P.resume() is True
            await R.until(lambda: PS.STATE.current()[1] == "idle", timeout=6, what="放完回到空闲")
            return list(rig.ev)
    ev = asyncio.run(go())
    assert ("turn", "OLD", "local") in ev


def test_chris_mac_replays_old_reply_phone_without_file_hears_live(rig):
    """同一个场景，手机上没有这段的文件（比如刚换设备）：服务端从重播缓存推直播流，手机照样听得到。"""
    _old_segment(rig, "OLD", 2)
    _both_new_apps(rig, have=("mac",))
    fed = []
    rig.player.sinks[0].write = lambda pcm: fed.append(len(pcm))

    async def go():
        async with Run(rig) as R:
            assert speak_queue.request_replay("OLD")
            await R.until(lambda: _last(rig).get("fid") == "OLD", what="状态换成 OLD")
            assert _last(rig)["mode"] == "live"
            await R.until(lambda: sum(fed) > SEC // 2, what="直播流推出去了")
            assert not rig.P._livekit_suppressed
            assert rig.P.pause()
            assert _last(rig)["st"] == "paused" and rig.player.is_paused, "直播段：播放器和状态一起停"
            n = sum(fed)
            await asyncio.sleep(0.3)
            assert sum(fed) == n, "停了就不再推"
            rig.P.resume()
            await R.until(lambda: PS.STATE.current()[1] == "idle", timeout=6, what="放完")
    asyncio.run(go())


def test_old_app_in_room_forces_live_for_everyone(rig):
    """两台设备里有一台是不认服务端状态的老 App：退回直播流（老 App 行为不变坏，两台照样同步）。"""
    _old_segment(rig, "OLD", 1)
    rig.M.note_sync_app("mac")
    for a in rig.apps:
        rig.M.note_reply_got("OLD", a)

    async def go():
        async with Run(rig) as R:
            speak_queue.request_replay("OLD")
            await R.until(lambda: _last(rig).get("fid") == "OLD", what="状态换成 OLD")
            return _last(rig)["mode"]
    assert asyncio.run(go()) == "live"


def test_replay_while_another_segment_plays_then_queue_continues(rig):
    """正放着 A、后面排着 B：重播旧段 → A 让路（可重播），OLD 放完接着放 B。"""
    _old_segment(rig, "OLD", 1)

    async def go():
        async with Run(rig) as R:
            await R.say("A", 5)
            await R.say("B", 1)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            assert _last(rig)["q"] == ["B"], "队列也在状态里"
            assert speak_queue.request_replay("OLD")
            await R.until(lambda: PS.STATE.current()[0] == "OLD", what="OLD 顶上")
            await R.until(lambda: PS.STATE.current()[0] == "B", timeout=6, what="OLD 放完接着放 B")
            return [s["fid"] for s in rig.states if s["st"] == "playing"]
    order = asyncio.run(go())
    seq = [f for i, f in enumerate(order) if i == 0 or order[i - 1] != f]
    assert seq == ["A", "OLD", "B"], seq
    assert ("turn", "A", "skip") in rig.ev, "A 让路：告诉 App 这段不播了"


def test_replay_current_segment_rewinds_to_zero(rig):
    async def go():
        async with Run(rig) as R:
            await R.say("A", 5)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            await asyncio.sleep(0.4)
            rig.P.pause()
            assert PS.STATE.position() > 0.5
            assert speak_queue.request_replay("A")
            return PS.STATE.snapshot()
    s = asyncio.run(go())
    assert s["fid"] == "A" and s["st"] == "playing" and s["pos"] < 0.3


def test_replay_unknown_segment_refused(rig):
    async def go():
        async with Run(rig):
            return speak_queue.request_replay("GONE")
    assert asyncio.run(go()) is False, "服务端没缓存、App 也没全有：回 False（App 退回 cc.audio 取回来自己放）"


def test_local_segment_pause_seek_by_state_and_clock_end(rig):
    """正常轮到的段走 local（两台新 App 都有文件）：暂停 / ±秒数都只改状态；放完按服务端的钟判（新 App 不回 done）。"""
    rig.M.note_sync_app("mac")
    rig.M.note_sync_app("phone")
    orig = rig.M.local_ready

    async def go():
        async with Run(rig) as R:
            R.task.cancel()
            await asyncio.sleep(0.02)
            await R.say("A", 2)
            await R.until(lambda: ("push", "A") in rig.ev, what="合成完推 App")
            for a in rig.apps:
                rig.M.note_reply_got("A", a)
            R.task = asyncio.create_task(speak_queue._speak_consumer())
            await R.until(lambda: PS.STATE.current()[:3] == ("A", "playing", "local"), what="A local")
            await asyncio.sleep(0.3)
            assert rig.P.seek_seconds(-10), "按秒挪：状态夹到 0"
            assert PS.STATE.position() < 0.1
            assert rig.P.pause()
            assert PS.STATE.is_paused("A")
            await asyncio.sleep(2.8)
            assert PS.STATE.current()[0] == "A", "停着不按钟往下轮"
            rig.P.resume()
            t0 = time.monotonic()
            await R.until(lambda: PS.STATE.current()[1] == "idle", timeout=5, what="按钟放完")
            return time.monotonic() - t0
    took = asyncio.run(go())
    assert orig is rig.M.local_ready
    assert 1.8 < took < 3.5, f"继续后约 2 秒＋余量放完（{took:.2f}s）"


def test_rpcs_state_pull_marks_sync_and_got_batch(rig):
    """`cc.playback.state` 回状态 ＋ 服务端时间（校时样本），调过的 App 记成认状态；got 可一次报一批。"""
    from closecrab.app import playback_rpc
    from closecrab.app import playsync
    regs = {}

    class LP:
        def register_rpc_method(self, name, fn):
            regs[name] = fn
    room = types.SimpleNamespace(local_participant=LP())
    playback_rpc._register_playback_rpc(room)
    playsync._register_reply_rpc(room)
    who = "voice_assistant_user_12345678-1234-1234-1234-123456789abc"
    PS.STATE.start("A", 3, PS.LIVE, 4.0)

    who2 = "voice_assistant_user_22345678-1234-1234-1234-123456789abc"

    def call(name, payload, caller=who):
        d = types.SimpleNamespace(payload=json.dumps(payload), caller_identity=caller)
        return json.loads(asyncio.run(regs[name](d)))
    r = call("cc.playback.state", {})
    assert r["ok"] and r["state"]["fid"] == "A" and isinstance(r["now"], int)
    assert who in playsync._sync_apps
    r = call("cc.reply.got", {"fids": ["X1", "X2", "../bad"], "sync": True}, caller=who2)
    assert r["ok"] and who2 in playsync._got["X1"] and who2 in playsync._got["X2"] and "../bad" not in playsync._got
    assert who2 in playsync._sync_apps, "got 带 sync 也算认服务端状态"
    call("cc.reply.got", {"fid": "X3"}, caller="voice_assistant_user_32345678-1234-1234-1234-123456789abc")
    assert "voice_assistant_user_32345678-1234-1234-1234-123456789abc" not in playsync._sync_apps, "老 App 的 got 不算"
    assert call("cc.reply.got", {})["ok"] is False


def test_seek_rpc_accepts_seconds(rig):
    from closecrab.app import playback_rpc
    regs = {}

    class LP:
        def register_rpc_method(self, name, fn):
            regs[name] = fn
    playback_rpc._register_playback_rpc(types.SimpleNamespace(local_participant=LP()))
    PS.STATE.start("A", 3, PS.LOCAL, 30.0)

    def call(payload):
        d = types.SimpleNamespace(payload=json.dumps(payload), caller_identity="x")
        return json.loads(asyncio.run(regs["cc.playback.seek"](d)))
    assert call({"sec": 10})["ok"]
    assert 9.9 < PS.STATE.position() < 10.5
    assert call({"sec": "x"})["ok"] is False


def test_state_is_published_on_livekit_topic(monkeypatch):
    # 第 9 批 9d 起主监听由装配层显式挂（不再是 import playsync 的副作用），这里照 main.py 装一次。
    from closecrab.app import playsync, wiring
    from closecrab.livekit import room as lk_room
    monkeypatch.setattr(lk_room, "_plugins", [])
    monkeypatch.setattr(PS.STATE, "listener", None)
    wiring.install()
    sent = []
    monkeypatch.setattr(lk_room, "_publish_reliable", lambda topic, payload: sent.append((topic, payload)) or True)
    assert PS.STATE.listener is playsync.publish_play_state
    PS.STATE.start("A", 1, PS.LIVE, None)
    assert sent and sent[-1][0] == "cc.playback.state" and sent[-1][1]["fid"] == "A"


def test_live_gate_ignores_local_state(monkeypatch):
    """LiveKit 音轨开关只看播放器：App 本地播（状态在放、播放器空着）时音轨照样关，不白发静音包。
    （第 9 批 9c 起判据在 `output.player_sounding`，由 `get_player()` 挂成 speaker 的探针。）"""
    from closecrab.playback import output as P
    from closecrab.playback.player import Sink, UnifiedPlayer
    pl = UnifiedPlayer([Sink(name="x", write=lambda b: None, online=lambda: True)], frame_interval_s=FRAME_S)
    monkeypatch.setattr(P, "_player", pl)
    PS.STATE.start("A", 1, PS.LOCAL, 10.0)
    assert P.progress()[2] is True, "对外的进度认状态"
    assert P.player_sounding() is False, "音轨开关不认"


def test_snapshot_op_marks_explicit_vs_reanchor():
    """2026-12-27：快照带 `op`，App 放本地缓存时据此只跟显式操作、不跟服务端对表。"""
    from closecrab.playback.playstate import PlayState
    t = [1_000_000]
    ps = PlayState(clock=lambda: t[0])
    seen = []
    ps.listener = seen.append
    ps.start("f1", 1, "live", 30.0)
    t[0] += 2000
    ps.reanchor(1.0)              # 钟算 2.0s，播放器报 1.0s → 对表
    ps.seek_by(10)
    ps.pause()
    ps.resume()
    ps.set_dur("f1", 40.0)
    ps.end("f1")
    assert [s["op"] for s in seen] == ["start", "reanchor", "seek", "pause", "resume", "dur", "end"]
    assert ps.snapshot()["op"] == "end"
