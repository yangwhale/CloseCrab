#!/usr/bin/env python3
"""BotVoiceClient 门面层：每个入口都转调到对的底层函数，步长换算对。

底层模块（discord_voice_sidecar / zello_voice_sidecar / livekit_out / playback）全换成
只记调用的假货，不起任何线程、不连任何东西。

跑法：`pytest test_bot_voice_client.py` 或 `python3 test_bot_voice_client.py`
"""
from _src import source_of  # noqa: E402
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.voice import bot_voice_client as bvc  # noqa: E402
from closecrab.voice.bot_voice_client import BotVoiceClient, Progress, VoiceConfig  # noqa: E402


class Rec:
    """假模块：属性访问返回一个记调用的函数，返回值查 rets。"""

    def __init__(self, name, **rets):
        self._name = name
        self._rets = rets
        self.calls = []

    def __getattr__(self, attr):
        if attr.startswith("__"):
            raise AttributeError(attr)

        def fn(*a, **k):
            self.calls.append((attr, a, k))
            r = self._rets.get(attr)
            if isinstance(r, BaseException):
                raise r
            return r(*a, **k) if callable(r) else r
        return fn

    def names(self):
        return [c[0] for c in self.calls]


class FakePlayback:
    def __init__(self, prog=None, paused=False, ret=True):
        self.prog = prog
        self.paused = paused
        self.ret = ret
        self.calls = []

    def pause(self):
        self.calls.append(("pause",)); return self.ret

    def resume(self):
        self.calls.append(("resume",)); return self.ret

    def stop(self):
        self.calls.append(("stop",)); return self.ret

    def replay(self, fid):
        self.calls.append(("replay", fid)); return self.ret

    def seek(self, frac):
        self.calls.append(("seek", frac)); return self.ret

    def seek_seconds(self, sec):
        # 真的 `playback.seek_seconds`：有段在放 / 停着才挪（总长未知时按已落盘长度算）
        self.calls.append(("seek_seconds", sec))
        return self.ret and bool(self.prog and self.prog[2])

    def clear_hold_next(self):
        self.calls.append(("clear_hold_next",))

    def state_only(self, action):
        self.calls.append(("state_only", action)); return True

    def progress(self):
        return self.prog

    def is_paused(self):
        return self.paused

    def outlets(self):
        return {"discord": False, "zello": True, "livekit": True}


@pytest.fixture
def mods(monkeypatch):
    m = types.SimpleNamespace(
        dvs=Rec("dvs", stream_speak_text=True, hint_allowed=(False, "正式输出正在播"),
                start_sidecar=(True, "d-on"), stop_sidecar=(True, "d-off")),
        zsv=Rec("zsv", is_connected=True, speak_text=True,
                start_sidecar=(True, "z-on"), stop_sidecar=(True, "z-off"),
                start_hls="hls-on", stop_hls="hls-off"),
        lko=Rec("lko", start_sidecar=(True, "lk-on"), stop_sidecar=(True, "lk-off")),
    )
    monkeypatch.setattr(bvc, "_dvs", lambda: m.dvs)
    monkeypatch.setattr(bvc, "_zsv", lambda: m.zsv)
    monkeypatch.setattr(bvc, "_lko", lambda: m.lko)
    return m


def client_with(pb, name="jarvis", channel_type="feishu"):
    c = BotVoiceClient(name, VoiceConfig(channel_type=channel_type))
    c._pb = lambda: pb
    return c


# ── 起停 ───────────────────────────────────────────────────────────────

def test_start_order_and_bot_name(mods, monkeypatch):
    applied = []
    import closecrab.speech.tts_config as tc
    monkeypatch.setattr(tc, "apply_tts_voice", lambda b: applied.append(b))
    client_with(FakePlayback()).start()
    assert applied == ["jarvis"]
    # 语音线程先起、不看 Discord 开关；Discord 出口在它之后按开关起（12-09 拆开）。
    assert mods.dvs.calls == [("start_voice_loop", ("jarvis",), {}),
                              ("maybe_start_discord_voice_sidecar", ("jarvis",), {})]
    assert mods.zsv.calls == [("start", ("jarvis",), {})]
    assert mods.lko.calls == [("start", ("jarvis",), {})]


def test_start_skips_discord_sidecar_when_main_channel_is_discord(mods, monkeypatch):
    import closecrab.speech.tts_config as tc
    monkeypatch.setattr(tc, "apply_tts_voice", lambda b: None)
    client_with(FakePlayback(), channel_type="discord").start()
    # 主 channel 是 discord 时不另起 Discord sidecar，但语音线程照起（LiveKit 也要用它）。
    assert mods.dvs.calls == [("start_voice_loop", ("jarvis",), {})]
    assert mods.zsv.names() == ["start"] and mods.lko.names() == ["start"]


def test_start_one_outlet_failing_does_not_stop_others(mods, monkeypatch):
    import closecrab.speech.tts_config as tc
    monkeypatch.setattr(tc, "apply_tts_voice", lambda b: (_ for _ in ()).throw(RuntimeError("x")))
    mods.dvs._rets["maybe_start_discord_voice_sidecar"] = RuntimeError("boom")
    mods.zsv._rets["start"] = RuntimeError("boom")
    client_with(FakePlayback()).start()
    assert mods.lko.names() == ["start"]


def test_stop_does_not_touch_discord_persistence(mods):
    client_with(FakePlayback()).stop()
    assert mods.lko.names() == ["stop"] and mods.zsv.names() == ["stop"]
    assert mods.dvs.calls == []


@pytest.mark.parametrize("outlet,mod,fn,ret", [
    ("discord", "dvs", "start_sidecar", (True, "d-on")),
    ("zello", "zsv", "start_sidecar", (True, "z-on")),
    ("livekit", "lko", "start_sidecar", (True, "lk-on")),
])
def test_enable_per_outlet(mods, outlet, mod, fn, ret):
    assert client_with(FakePlayback()).enable(outlet) == ret
    assert getattr(mods, mod).calls == [(fn, ("jarvis",), {})]


@pytest.mark.parametrize("outlet,mod,fn,ret", [
    ("discord", "dvs", "stop_sidecar", (True, "d-off")),
    ("zello", "zsv", "stop_sidecar", (True, "z-off")),
    ("livekit", "lko", "stop_sidecar", (True, "lk-off")),
])
def test_disable_per_outlet(mods, outlet, mod, fn, ret):
    assert client_with(FakePlayback()).disable(outlet) == ret
    assert getattr(mods, mod).calls == [(fn, ("jarvis",), {})]


def test_hls_on_off(mods):
    c = client_with(FakePlayback())
    assert c.enable("hls") == (True, "hls-on")
    assert c.disable("hls") == (True, "hls-off")
    assert mods.zsv.names() == ["start_hls", "stop_hls"]


def test_unknown_outlet_raises(mods):
    with pytest.raises(ValueError):
        client_with(FakePlayback()).enable("telegram")


# ── 说话 ───────────────────────────────────────────────────────────────

def test_say_goes_to_unified_player(mods):
    c = client_with(FakePlayback())
    assert c.say("[happy] 你好", fid="f1", backend="qwen3") is True
    assert mods.dvs.calls == [("stream_speak_text", ("[happy] 你好",),
                               {"fid": "f1", "backend": "qwen3", "turn_log": None,
                                "display": None})]
    assert mods.zsv.calls == []        # 播放器收下了就不碰 Zello


def test_say_route_passes_display_text_to_player(mods):
    """显示和念分两份（2026-12-21）：念的给 TTS，`display` 原样交给播放器去推 App。"""
    c = client_with(FakePlayback())
    full = "[casually] 跑这行：\n\n```bash\nls\n```"
    assert c.say_route("[casually] 跑这行：", fid="f2", display=full) == "player"
    assert mods.dvs.calls[-1] == ("stream_speak_text", ("[casually] 跑这行：",),
                                  {"fid": "f2", "backend": "", "turn_log": None, "display": full})


def test_say_falls_back_to_zello_when_player_declines(mods):
    mods.dvs._rets["stream_speak_text"] = False
    c = client_with(FakePlayback())
    assert c.say_route("念", fid="f2") == "zello"
    assert mods.zsv.calls == [("is_connected", (), {}), ("speak_text", ("念",), {"fid": "f2"})]


def test_say_returns_false_when_nothing_online(mods):
    mods.dvs._rets["stream_speak_text"] = False
    mods.zsv._rets["is_connected"] = False
    c = client_with(FakePlayback())
    assert c.say("念") is False and c.say_route("念") == ""
    assert "speak_text" not in mods.zsv.names()


def test_say_without_zello_fallback(mods):
    """飞书中间播报原来只走统一播放器，不退 Zello。"""
    mods.dvs._rets["stream_speak_text"] = False
    assert client_with(FakePlayback()).say("我看看", zello_fallback=False) is False
    assert mods.zsv.calls == []


def test_say_player_exception_still_tries_zello(mods):
    mods.dvs._rets["stream_speak_text"] = RuntimeError("x")
    assert client_with(FakePlayback()).say_route("念") == "zello"


@pytest.fixture
def fake_sidecar_loaded(monkeypatch):
    m = Rec("sidecar")
    m._speak_queue = object()
    monkeypatch.setitem(sys.modules, bvc._SIDECAR_MOD, m)
    return m


def test_interrupt_all_is_barge_in(fake_sidecar_loaded):
    client_with(FakePlayback()).interrupt("feishu:audio")
    assert fake_sidecar_loaded.calls == [("barge_in", ("feishu:audio",), {})]


def test_interrupt_hints_keeps_replies(fake_sidecar_loaded):
    client_with(FakePlayback()).interrupt("x", queue="hints")
    assert fake_sidecar_loaded.names() == ["interrupt_playback", "_flush_hints_from_queue"]


def test_interrupt_hints_without_queue(fake_sidecar_loaded):
    fake_sidecar_loaded._speak_queue = None
    client_with(FakePlayback()).interrupt("x", queue="hints")
    assert fake_sidecar_loaded.names() == ["interrupt_playback"]


def test_interrupt_keep_only_stops(fake_sidecar_loaded):
    client_with(FakePlayback()).interrupt("stop", queue="keep")
    assert fake_sidecar_loaded.names() == ["interrupt_playback"]


def test_interrupt_noop_when_sidecar_never_loaded(monkeypatch):
    monkeypatch.delitem(sys.modules, bvc._SIDECAR_MOD, raising=False)
    client_with(FakePlayback()).interrupt("stop", queue="keep")
    assert bvc._SIDECAR_MOD not in sys.modules      # 不为了打断去加载语音栈


def test_interrupt_bad_mode_raises(fake_sidecar_loaded):
    with pytest.raises(ValueError):
        client_with(FakePlayback()).interrupt("x", queue="some")


def test_wait_idle_and_hint_allowed(mods):
    async def fake_wait(timeout):
        return timeout / 2
    mods.dvs.wait_voice_idle = fake_wait          # 实例属性优先于 __getattr__
    c = client_with(FakePlayback())
    assert asyncio.run(c.wait_idle(timeout=180.0)) == 90.0
    assert c.hint_allowed() == (False, "正式输出正在播")


# ── 播放控制 ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("action", ["pause", "resume", "stop"])
def test_control_passthrough(action):
    pb = FakePlayback()
    assert client_with(pb).control(action) is True
    assert pb.calls == [(action,)]
    pb2 = FakePlayback(ret=False)
    assert client_with(pb2).control(action) is False      # 没做成如实回


def test_control_replay_with_fid():
    pb = FakePlayback(prog=(1.0, 10.0, True, "cur"))
    assert client_with(pb).control("replay", "old") is True
    assert pb.calls == [("replay", "old")]


def test_control_replay_without_fid_uses_current():
    pb = FakePlayback(prog=(10.0, 10.0, False, "cur"))     # 播完了也记着是哪段
    assert client_with(pb).control("replay") is True
    assert pb.calls == [("replay", "cur")]


def test_control_replay_nothing_to_replay():
    pb = FakePlayback(prog=None)
    assert client_with(pb).control("replay") is False
    assert pb.calls == []


def test_control_default_step_is_10_seconds():
    pb = FakePlayback(prog=(5.0, 50.0, True, "f"))
    c = client_with(pb)
    assert c.control("forward", "f") and c.control("rewind", "f")
    # 12-15 起按秒交给 `seek_seconds`（跟新 App 的 `cc.playback.seek {sec}` 同一条），不再自己换比例
    assert pb.calls == [("seek_seconds", 10.0), ("seek_seconds", -10.0)]


def test_control_fid_mismatch_does_not_seek():
    pb = FakePlayback(prog=(5.0, 50.0, True, "other"))
    assert client_with(pb).control("rewind", "f") is False
    assert pb.calls == []


def test_control_seek_needs_something_playing_when_fid_given():
    pb = FakePlayback(prog=None)
    assert client_with(pb).control("forward", "f") is False
    assert pb.calls == []


def test_control_seconds_go_to_seek_seconds():
    pb = FakePlayback(prog=(30.0, 200.0, True, "f"))
    c = client_with(pb)
    assert c.control("forward", "f", seconds=10)
    assert c.control("rewind", seconds=10)                 # 不点名 fid：当前段
    assert c.control("rewind", seconds=-10)                # 符号看 action，不看 seconds
    assert pb.calls == [("seek_seconds", 10.0), ("seek_seconds", -10.0), ("seek_seconds", -10.0)]


def test_control_seconds_total_unknown_left_to_seek_seconds():
    """总长未知（还在生成）：12-15 起交给 `seek_seconds` 按已落盘的长度算（跟 App 的 {sec} 一样），
    原来这里直接回 False —— 飞书 ⏩ 不灵、App ⏩ 却灵，两边不一致。"""
    pb = FakePlayback(prog=(0.0, 0.0, True, "f"))
    assert client_with(pb).control("forward", seconds=10) is True
    assert pb.calls == [("seek_seconds", 10.0)]


def test_control_seconds_nothing_playing():
    pb = FakePlayback(prog=None)
    assert client_with(pb).control("forward", seconds=10) is False
    assert pb.calls == [("seek_seconds", 10.0)]               # seek_seconds 自己回「没在放」


def test_control_seconds_larger_than_total_is_left_to_seek_clamp():
    pb = FakePlayback(prog=(1.0, 5.0, True, "f"))
    assert client_with(pb).control("forward", seconds=10)
    assert pb.calls == [("seek_seconds", 10.0)]             # 夹到末尾是 seek_seconds / 状态的事


def test_control_frac_from_rpc():
    pb = FakePlayback(prog=None)                            # RPC 不点名 fid，不先查进度
    c = client_with(pb)
    assert c.control("forward", frac=0.15) and c.control("rewind", frac=0.15)
    assert c.control("forward", frac=0.0)
    assert pb.calls == [("seek", 0.15), ("seek", -0.15), ("seek", 0.0)]


def test_control_seconds_wins_over_frac():
    pb = FakePlayback(prog=(1.0, 100.0, True, "f"))
    assert client_with(pb).control("forward", seconds=10, frac=0.5)
    assert pb.calls == [("seek_seconds", 10.0)]


def test_control_unknown_action_raises():
    with pytest.raises(ValueError):
        client_with(FakePlayback()).control("bogus")


def test_progress_has_paused_and_tuple_order():
    pb = FakePlayback(prog=(3.0, 0.0, True, "f"), paused=True)
    pr = client_with(pb).progress()
    assert pr == Progress(3.0, 0.0, True, "f", True)
    assert pr[3] == "f" and pr.paused is True               # 老代码按下标取照旧能用
    assert client_with(FakePlayback(prog=None)).progress() is None


# ── 状态 / 步骤 / 查询 ─────────────────────────────────────────────────

def test_publish_state_and_step(mods):
    c = client_with(FakePlayback())
    c.publish_state({"on": True})
    c.publish_step({"v": 1, "lines": ["a"]})
    assert mods.lko.calls == [("publish_state", ({"on": True},), {}),
                              ("publish_step", ({"v": 1, "lines": ["a"]},), {})]


def test_publish_state_respects_monkeypatched_livekit_out(monkeypatch):
    """client 每次现取 livekit_out —— 别处 monkeypatch 它的写法照样生效。"""
    from closecrab.voice import livekit_out
    got = []
    monkeypatch.setattr(livekit_out, "publish_state", lambda p: got.append(p))
    BotVoiceClient().publish_state({"x": 1})
    assert got == [{"x": 1}]


def test_online():
    assert client_with(FakePlayback()).online() == {"discord": False, "zello": True, "livekit": True}


# ── 单例 ───────────────────────────────────────────────────────────────

def test_singleton_shared(monkeypatch):
    monkeypatch.setattr(bvc, "_client", None)
    early = bvc.get_client()                     # 早于 init 拿的（比如 RPC 先到）
    c = bvc.init_client("jarvis", VoiceConfig(channel_type="feishu"))
    assert c is early is bvc.get_client()
    assert c.bot_name == "jarvis" and c.cfg.channel_type == "feishu"
    c2 = bvc.init_client("jarvis")               # 不给 cfg 不覆盖
    assert c2 is c and c.cfg.channel_type == "feishu"


def test_module_import_is_light():
    """顶层不 import 任何语音模块 —— core/bot.py 所有 bot 都会走它。"""
    import ast
    src = source_of("closecrab.voice.bot_voice_client")
    top = [n for n in ast.parse(src).body if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert all(not (isinstance(n, ast.ImportFrom) and n.level) for n in top)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
