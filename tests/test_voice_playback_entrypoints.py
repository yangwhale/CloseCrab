#!/usr/bin/env python3
"""播放控制的所有入口走同一个「改状态」入口（Chris 2026-12-15 11:50）。

「飞书那几个按钮跟 App 不同步……最好把飞书那几个按钮做得跟 CloseCrab App 一样，用同样的 API 调同样的接口。」

这份测试钉四件事：
  ① `playstate.command_for`（飞书卡片 / 语音口令的意图换算）跟 App 的 `CCPlaySync.command` 一字不差（对照表）；
  ② 飞书卡片按钮、语音 / 文字口令、App 的 `cc.playback.*` RPC 最后都进 `BotVoiceClient.rpc`，
     改的是服务端播放状态：版本号涨、广播出去、App 收到 / 拉到的是同一份状态；
  ③ 飞书点重播一条旧回复，跟 App 点重播效果一样（状态换成它、local / live 判得一样、事件一样）；
  ④ 飞书卡片跟着状态刷新：App 上暂停 → 卡片主键变 ▶️、进度带 ⏸；每张卡片只有一个刷新任务；patch 有节流。
"""
from _src import source_of  # noqa: E402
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
# 复用「服务端播放状态」那份测试搭好的真 consumer / 真播放器（fixture 导进来就能用）
from test_voice_playback_state import (  # noqa: E402,F401
    Run, _both_new_apps, _last, _old_segment, rig,
)
from closecrab.playback import speak_queue  # noqa: E402


# ── ① 意图换算 ＝ App 的 CCPlaySync.command ──────────────────────────────────

def _s(fid="", st="idle", hold=False, q=(), shelved=None, pause_by=""):
    return {"fid": fid, "st": st, "hold": hold, "q": list(q), "shelved": dict(shelved or {}), "pause_by": pause_by}


# (意图, 点名的 fid, 状态) → App 发的 (方法, 入参)。逐条照 agent-starter-swift `CCPlaySync.command` / `rpc` 抄。
APP_TABLE = [
    ("toggle", None, _s("A", "playing"), ("pause", {"fid": "A"})),
    ("toggle", None, _s("A", "paused"), ("resume", {"fid": "A"})),
    ("toggle", None, _s("A", "idle", hold=True), ("resume", {})),
    ("toggle", None, _s("A", "idle"), ("replay", {"fid": "A"})),
    ("toggle", "B", _s("A", "idle"), ("replay", {"fid": "B"})),
    ("toggle", None, _s("", "idle"), None),
    ("pause", None, _s("A", "playing"), ("pause", {"fid": "A"})),
    ("pause", "B", _s("A", "playing"), ("pause", {"fid": "A"})),      # 停的是此刻在放的
    ("pause", None, _s("A", "paused"), None),                         # 已经停着：不发
    ("pause", None, _s("A", "idle"), ("pause", {})),                  # 两段之间：下一段先停住
    ("resume", "B", _s("A", "playing"), ("replay", {"fid": "B"})),    # 点的是别的段：从头放它
    ("resume", "A", _s("A", "idle"), ("replay", {"fid": "A"})),       # 放完了：从头放
    ("resume", "A", _s("A", "paused"), ("resume", {"fid": "A"})),
    ("resume", None, _s("A", "paused"), ("resume", {"fid": "A"})),
    ("resume", None, _s("A", "playing"), None),
    ("resume", None, _s("A", "idle", hold=True), ("resume", {})),
    ("resume", None, _s("A", "idle"), ("replay", {"fid": "A"})),
    ("resume", None, _s("", "idle"), None),
    ("replay", "OLD", _s("A", "playing"), ("replay", {"fid": "OLD"})),
    ("replay", None, _s("A", "idle"), ("replay", {"fid": "A"})),
    ("replay", None, _s(), None),
    ("skip", "B", _s("A", "playing"), ("skip", {"fid": "B"})),
    ("skip", None, _s("A", "playing"), ("skip", {"fid": "A"})),
    ("skip", None, _s(), ("skip", {})),
    ("stop", None, _s("A", "playing"), ("stop", {})),
    ("forward", None, _s("A", "playing"), ("seek", {"sec": 10.0})),
    ("rewind", "A", _s("A", "paused"), ("seek", {"sec": -10.0})),
    ("forward", "B", _s("A", "playing"), None),                        # 卡片那段没在播：不动
    ("forward", None, _s("A", "idle"), None),
    # 2026-12-22：搁置的段点播放 ＝ 从原位置继续；ptt 停着时明确按暂停 ＝ 改成手动
    ("resume", "S", _s("A", "playing", shelved={"S": 23.0}), ("resume", {"fid": "S"})),
    ("resume", "S", _s("S", "idle", shelved={"S": 23.0}), ("resume", {"fid": "S"})),
    ("toggle", "S", _s("A", "idle", shelved={"S": 23.0}), ("resume", {"fid": "S"})),
    ("toggle", None, _s("S", "idle", shelved={"S": 23.0}), ("resume", {"fid": "S"})),
    ("resume", None, _s("S", "idle", shelved={"S": 23.0}), ("resume", {"fid": "S"})),
    ("replay", "S", _s("A", "playing", shelved={"S": 23.0}), ("replay", {"fid": "S"})),
    ("pause", None, _s("A", "paused", pause_by="ptt"), ("pause", {"fid": "A"})),
    ("pause", None, _s("A", "paused", pause_by="manual"), None),
]


@pytest.mark.parametrize("intent,fid,snap,want", APP_TABLE)
def test_intent_mapping_matches_app(intent, fid, snap, want):
    assert PS.command_for(intent, fid, snap) == want


def test_intent_mapping_unknown_raises():
    with pytest.raises(ValueError):
        PS.command_for("bogus", None, _s())


def test_card_view_follows_state():
    snap = {"fid": "A", "st": "playing", "pos": 3.0, "at": 1000, "now": 3000, "dur": 20.0, "q": ["B"]}
    v = PS.card_view("A", snap)
    assert v["role"] == "current" and v["playing"] and v["note"] == "5/20s", v
    assert PS.card_view("A", dict(snap, st="paused"))["note"] == "⏸ 3/20s"
    assert PS.card_view("A", dict(snap, st="paused"))["playing"] is False
    assert PS.card_view("A", dict(snap, dur=None))["note"] == "5s ⏳ 生成中", "总长未知不编分母"
    assert PS.card_view("B", snap) == {"role": "queued", "playing": False, "paused": False, "note": "排队中"}
    assert PS.card_view("OLD", snap)["note"] is None, "别的段在放：这张卡片保留最后的进度"


# ── ② 各入口都改服务端状态：版本号涨、广播、App 收到同一份 ─────────────────────

class CardFeishu:
    """真的 HostChannel 语音卡片那几个方法；网络出口换成记账。"""

    def __new__(cls):
        from closecrab.channels.host import HostChannel

        class _F(HostChannel):
            def __init__(self):
                self._loop = None
                self._voice_cards = {}
                self._voice_card_meta = {}
                self._voice_card_tasks = {}
                self._voice_card_wake = {}
                self._voice_card_shown = {}
                self._voice_card_cur = ""
                self.patches = []

            async def _async_update_card(self, card_id, card):
                acts = card["elements"][0]["actions"]
                notes = [e for e in card["elements"] if e.get("tag") == "note"]
                note = notes[0]["elements"][0]["content"] if notes else ""
                self.patches.append((time.monotonic(), card_id, acts[0]["text"]["content"], note,
                                     [a["value"]["a"] for a in acts]))
                return True
        return _F()


def _press(f, action, fid):
    return f._voice_card_press(action, fid)


def _app_rpc(name, payload, who="voice_assistant_user_12345678-1234-1234-1234-123456789abc"):
    """App 发一条 `cc.playback.<name>`（真的 RPC handler）。"""
    from closecrab.app import playback_rpc
    regs = {}

    class LP:
        def register_rpc_method(self, n, fn):
            regs[n] = fn
    playback_rpc._register_playback_rpc(types.SimpleNamespace(local_participant=LP()))
    d = types.SimpleNamespace(payload=json.dumps(payload), caller_identity=who)
    # handler 是 async 但不 await 任何东西：直接推一步拿结果（测试里常常已经在一个 loop 里）
    coro = regs["cc.playback." + name](d)
    try:
        coro.send(None)
    except StopIteration as e:
        return json.loads(e.value)
    raise AssertionError("RPC handler 不该挂起")


def test_feishu_pause_bumps_version_broadcasts_and_app_sees_same_state(rig, monkeypatch):
    """飞书卡片上点 ⏸：服务端状态停住、版本号涨、`cc.playback.state` 广播出去；App 拉到的跟广播的是同一份。"""
    from closecrab.app import playsync
    from closecrab.livekit import room as lk_room
    sent = []
    monkeypatch.setattr(lk_room, "_publish_reliable", lambda topic, payload: sent.append((topic, payload)) or True)
    monkeypatch.setattr(PS.STATE, "listener", playsync.publish_play_state)
    f = CardFeishu()
    rpcs = []
    from closecrab.bot.voice_client import BotVoiceClient
    orig = BotVoiceClient.rpc
    monkeypatch.setattr(BotVoiceClient, "rpc",
                        lambda self, m, p=None, who="": rpcs.append((m, dict(p or {}), who)) or orig(self, m, p, who))

    async def go():
        async with Run(rig) as R:
            await R.say("A", 5)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            await asyncio.sleep(0.2)
            v0 = PS.STATE.snapshot()["ver"]
            n0 = len(sent)
            ok, msg = _press(f, "voice_toggle", "A")
            assert ok and "暂停" in msg, msg
            s = PS.STATE.snapshot()
            assert s["st"] == "paused" and s["fid"] == "A" and s["ver"] > v0, s
            assert rig.player.is_paused, "直播段：服务端播放器一起停"
            new = sent[n0:]
            assert new and new[-1][0] == "cc.playback.state" and new[-1][1]["st"] == "paused"
            assert new[-1][1]["ver"] == s["ver"], "广播的就是这一版"
            pulled = _app_rpc("state", {})
            assert pulled["state"]["ver"] == s["ver"] and pulled["state"]["st"] == "paused", "App 拉到同一版"
            assert rpcs[-1][:2] == ("pause", {"fid": "A"}), f"飞书发的是 App 那条 RPC：{rpcs}"
            # 再点一下（▶️）：接着放
            ok, _ = _press(f, "voice_toggle", "A")
            assert ok and PS.STATE.is_playing("A") and not rig.player.is_paused
            assert rpcs[-1][:2] == ("resume", {"fid": "A"})
    asyncio.run(go())


def test_double_pause_from_two_devices_does_not_arm_hold_next(rig):
    """两台设备（或飞书 ＋ App）先后各按一次暂停：第二下不该记成「下一段先停住」（12-15 11:48:46 的日志）。"""
    async def go():
        async with Run(rig) as R:
            await R.say("A", 5)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            assert rig.P.pause() is True
            assert rig.P.pause() is True, "已经停着：就是用户要的样子"
            assert not rig.P.hold_next_pending() and PS.STATE.snapshot()["hold"] is False
    asyncio.run(go())


def test_feishu_old_cards_pause_resume_buttons_still_work(rig):
    """老卡片上的 ⏸ / ▶️（voice_pause / voice_resume，不带 fid）：照不点名处理，改的也是状态。"""
    f = CardFeishu()

    async def go():
        async with Run(rig) as R:
            await R.say("A", 5)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            assert _press(f, "voice_pause", "")[0] and PS.STATE.is_paused("A")
            assert _press(f, "voice_pause", "") == (False, "已经停着了")
            assert _press(f, "voice_resume", "")[0] and PS.STATE.is_playing("A")
    asyncio.run(go())


def test_feishu_seek_on_live_segment_with_unknown_length_same_as_app(rig):
    """还在合成的直播段（总长未知）：飞书 ⏩ 跟 App 的 `seek {sec}` 一样能挪（原来飞书这里直接回失败）。"""
    f = CardFeishu()
    gate = asyncio.Event()
    from closecrab.playback import speak_queue
    SEC = 48000 * 2 * 2

    async def slow_tts(text, backend=""):
        yield b"\x01" * (30 * SEC)      # 先落 30 秒
        await gate.wait()               # 剩下的一直合成不完 → 总长未知
        yield b"\x01" * SEC
    speak_queue._synth_job_stream = lambda job: slow_tts(job.text)
    speak_queue._tts_pcm_stream = slow_tts

    async def go():
        async with Run(rig) as R:
            await R.say("A", 31)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            await R.until(lambda: (rig.player.progress() or (0, 0, 0, ""))[3] == "A", what="播放器咬上 A")
            assert PS.STATE.snapshot()["dur"] is None
            ok, msg = _press(f, "voice_forward", "A")
            assert ok, msg
            assert PS.STATE.position() > 9, PS.STATE.snapshot()
            gate.set()
    try:
        asyncio.run(go())
    finally:
        pass


# ── ③ 飞书点重播旧段 ＝ App 点重播 ─────────────────────────────────────────

def _replay_scenario(rig, how):
    _old_segment(rig, "OLD", 1.0)
    _both_new_apps(rig)
    f = CardFeishu()

    async def go():
        async with Run(rig) as R:
            await R.say("A", 4)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            if how == "feishu":
                ok, _ = _press(f, "voice_replay", "OLD")
            else:
                ok = _app_rpc("replay", {"fid": "OLD"})["ok"]
            assert ok
            await R.until(lambda: PS.STATE.current()[:2] == ("OLD", "playing"), what="状态换成 OLD")
            s = PS.STATE.snapshot()
            await R.until(lambda: PS.STATE.current()[1] == "idle", timeout=6, what="OLD 放完")
            return {"fid": s["fid"], "mode": s["mode"], "pos0": s["pos"] < 0.3, "dur": s["dur"],
                    "ev": [e for e in rig.ev if e[0] == "turn"]}
    return asyncio.run(go())


def test_feishu_replay_old_segment_same_effect_as_app_replay(rig):
    feishu = _replay_scenario(rig, "feishu")
    assert feishu["fid"] == "OLD" and feishu["mode"] == "local" and feishu["pos0"], feishu
    assert ("turn", "A", "skip") in feishu["ev"], "当前段让路"
    rig.ev.clear()
    rig.states.clear()
    PS.STATE.reset()
    speak_queue._skip_fids.clear()
    app = _replay_scenario(rig, "app")
    assert feishu == app, f"飞书：{feishu}\nApp：{app}"


# ── ②' 语音 / 文字口令 ─────────────────────────────────────────────────────

def test_voice_commands_go_through_same_entry(rig, monkeypatch):
    """「暂停播放」「向后 10 秒」「重新播放」：跟 App 同一条 RPC、同一个入口，状态跟着变、版本号涨。"""
    from closecrab.bot import playback_commands as pc
    from closecrab.bot.voice_client import BotVoiceClient
    monkeypatch.setattr(pc, "_playback", lambda: rig.P)
    monkeypatch.setattr(pc, "_client", lambda: BotVoiceClient("t"))
    rpcs = []
    orig = BotVoiceClient.rpc
    monkeypatch.setattr(BotVoiceClient, "rpc",
                        lambda self, m, p=None, who="": rpcs.append((m, dict(p or {}))) or orig(self, m, p, who))

    async def go():
        async with Run(rig) as R:
            await R.say("A", 5)
            await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
            await asyncio.sleep(0.3)
            v0 = PS.STATE.snapshot()["ver"]
            r = pc.try_handle("暂停播放")
            assert r.ok and PS.STATE.is_paused("A") and PS.STATE.snapshot()["ver"] > v0
            assert rpcs[-1] == ("pause", {"fid": "A"})
            assert pc.try_handle("暂停").ok is False, "已经停着：不再发"
            r = pc.try_handle("向后10秒")
            assert r.ok and rpcs[-1] == ("seek", {"sec": -10.0}) and PS.STATE.position() < 0.1
            r = pc.try_handle("重新开始")
            assert r.ok and PS.STATE.is_playing("A") and rpcs[-1] == ("resume", {"fid": "A"})
            await asyncio.sleep(0.3)
            r = pc.try_handle("重新播放")
            assert r.ok and rpcs[-1] == ("replay", {"fid": "A"}) and PS.STATE.position() < 0.2
    asyncio.run(go())


# ── ④ 飞书卡片跟着状态走 ───────────────────────────────────────────────────

def test_feishu_card_follows_state_changes_from_app(rig, monkeypatch):
    """App 上暂停 / 继续 → 飞书卡片主键跟着变（⏸ ↔ ▶️）、进度带「⏸」；同一张卡片只有一个刷新任务。"""
    f = CardFeishu()
    monkeypatch.setattr(type(f), "_VOICE_CARD_TICK_S", 0.05)
    monkeypatch.setattr(type(f), "_VOICE_CARD_MIN_PATCH_S", 0.1)
    PS.STATE.add_listener(f._on_play_state)
    try:
        async def go():
            f._loop = asyncio.get_running_loop()
            async with Run(rig) as R:
                await f._register_voice_card("A", "card_A", "ou", "oc")
                await R.say("A", 5)
                await R.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")
                await R.until(lambda: f.patches and f.patches[-1][2] == "⏸", what="卡片主键变 ⏸")
                for _ in range(5):                       # 连着叫醒也只有一个任务
                    f._kick_voice_card("A")
                    f._ensure_voice_card_task("A")
                assert len([t for t in f._voice_card_tasks.values() if not t.done()]) == 1
                assert _app_rpc("pause", {"fid": "A"})["ok"]
                await R.until(lambda: f.patches[-1][2] == "▶️" and f.patches[-1][3].startswith("⏸"),
                              what="App 暂停 → 卡片 ▶️ ＋ ⏸ 进度")
                n = len(f.patches)
                await asyncio.sleep(0.4)
                assert len(f.patches) == n, "停着不刷（画面没变就不 patch）"
                assert _app_rpc("resume", {"fid": "A"})["ok"]
                await R.until(lambda: f.patches[-1][2] == "⏸", what="App 继续 → 卡片 ⏸")
                ts = [p[0] for p in f.patches]
                gaps = [b - a for a, b in zip(ts, ts[1:])]
                assert min(gaps) >= 0.09, f"patch 有节流：{gaps}"
                assert set(f.patches[-1][4]) == {"voice_toggle", "voice_rewind", "voice_forward",
                                                 "voice_replay", "voice_skip"}
                rig.P.stop()
                await asyncio.sleep(0.5)
                for t in list(f._voice_card_tasks.values()):
                    t.cancel()
        asyncio.run(go())
    finally:
        PS.STATE.remove_listener(f._on_play_state)


def test_real_card_builder_icon_and_buttons():
    from closecrab.channels.host import HostChannel
    f = HostChannel.__new__(HostChannel)
    c = f._build_voice_control_card("ou", "oc", fid="A", progress_note="3/9s", playing=True)
    acts = c["elements"][0]["actions"]
    assert [a["text"]["content"] for a in acts] == ["⏸", "⏪", "⏩", "🔁", "⏭"]
    assert all(a["value"]["m"] == {"fid": "A"} for a in acts), "每颗键都带卡片那段的 fid"
    c = f._build_voice_control_card("ou", "oc", fid="A")
    assert c["elements"][0]["actions"][0]["text"]["content"] == "▶️"


def test_no_entry_bypasses_the_single_rpc_entry():
    """grep 守门：飞书 / 口令 / RPC handler 里不再直接动播放器或语音线程的控制函数。"""
    import re
    bad = re.compile(r"\b(get_player\(\)\.(pause|resume|seek|replay)|playback\.(pause|resume|seek|replay|seek_seconds|stop)\(|"
                     r"request_replay\(|request_skip\(|\.control\()")
    for path in ("closecrab.channels.host", "closecrab.bot.playback_commands"):
        src = source_of(path)
        hits = [m.group(0) for m in bad.finditer(src)]
        assert not hits, f"{path} 绕开了 BotVoiceClient.rpc：{hits}"
    body = source_of("closecrab.app.playback_rpc")
    assert "def _register_playback_rpc" in body
    hits = [m.group(0) for m in bad.finditer(body)]
    assert not hits, f"RPC handler 绕开了 BotVoiceClient.rpc：{hits}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
