#!/usr/bin/env python3
"""客户端遥控播放器的 RPC —— 把飞书卡片上那五个按钮搬到 app 里。

Chris 2026-09-17：「你就想办法把那个控制开关搬过来就行」。
背景是飞书卡片上有一整套播放控制（暂停/继续/重播/快进退），
而 iOS app 里一个都没有 —— 人在手机上听，却要切到飞书去按暂停。

⚠️ 这份测试不导入 `app/playback_rpc.py` 整个模块（它拖 livekit SDK 和一条 asyncio 循环），
   直接把 `_register_playback_rpc` 的源码抠出来 exec，喂一个假 room 和假 playback。
   被测的是 handler 里的判断，那部分没有外部依赖。
"""
from _src import source_of  # noqa: E402
import asyncio
import io
import json
import re
import sys
import types

import pytest

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  ✅", name)
    else:
        fail += 1
        print("  ❌", name, f"— {detail}" if detail else "")
        _failed.append(f"{name} — {detail}" if detail else name)


_failed: list = []


def _done():
    """一个 test_ 里所有 check 跑完再判：失败的条目一起列出来。"""
    bad = list(_failed)
    _failed.clear()
    assert not bad, "失败：\n" + "\n".join(bad)


SRC = "closecrab.app.playback_rpc"
src = RPC_PREFIX = _m = None


@pytest.fixture(scope="module", autouse=True)
def _load_source():
    """把 `_RPC_PREFIX` 和 `_register_playback_rpc` 从源码里抠出来（导入时不做，找不到算用例失败）。"""
    global src, RPC_PREFIX, _m
    src = source_of(SRC)
    m = re.search(r"^_RPC_PREFIX = (.+)$", src, re.M)
    assert m, "_RPC_PREFIX 不见了"
    RPC_PREFIX = eval(m.group(1).strip())
    _m = re.search(r"^def _register_playback_rpc\(room\).*?\n(?=\S|\Z)", src, re.M | re.S)
    assert _m, "_register_playback_rpc 不见了"


class FakeParticipant:
    def __init__(self):
        self.methods = {}

    def register_rpc_method(self, name, fn):
        self.methods[name] = fn


class FakeRoom:
    def __init__(self):
        self.local_participant = FakeParticipant()


class FakePlayback:
    """假播放器。每个控制记一次调用，返回值可控。"""

    def __init__(self):
        self.calls = []
        self.ret = True
        self.prog = None
        self.replayed = []

    def pause(self):
        self.calls.append("pause"); return self.ret

    def resume(self):
        self.calls.append("resume"); return self.ret

    def stop(self):
        self.calls.append("stop"); return self.ret

    def replay(self, fid):
        self.calls.append("replay"); self.replayed.append(fid); return self.ret

    def seek(self, frac):
        self.calls.append(("seek", frac)); return self.ret

    def seek_seconds(self, sec):
        self.calls.append(("seek_seconds", sec)); return self.ret

    def clear_hold_next(self):
        self.holds_cleared += 1

    def state_only(self, action):
        self.calls.append(("state_only", action)); return True

    def progress(self):
        self.calls.append("progress"); return self.prog

    # 2026-09-22 progress 回包加了 `paused`（客户端靠它画暂停/播放图标），
    # 真 playback 早就有 is_paused()，这个假货当时没跟着补 —— 这个文件从那天起
    # 一直是红的，没人跑。**改接口时顺手 grep 一遍谁 mock 了它。**
    def is_paused(self):
        return False


def build():
    """装出一套 handler。handler 走 `BotVoiceClient.control`，client 的播放器口子换成假货。

    用真的 BotVoiceClient（而不是假 client）：这样测到的是「RPC → control → 播放器」整条，
    步长换算、replay 找当前段这些判断都在 control 里。
    """
    from closecrab.bot.voice_client import BotVoiceClient
    pb = FakePlayback()
    client = BotVoiceClient("test")
    client._pb = lambda: pb
    ns = {"_json": json, "log": types.SimpleNamespace(
        info=lambda *a, **k: None, debug=lambda *a, **k: None,
        warning=lambda *a, **k: None, exception=lambda *a, **k: None)}
    body = _m.group(0).replace("from ..bot.voice_client import get_client",
                               "get_client = _GET_CLIENT")
    assert body != _m.group(0), "RPC handler 不再从 bot_voice_client 取 client 了"
    ns["_GET_CLIENT"] = lambda: client
    ns["_RPC_PREFIX"] = RPC_PREFIX
    # `app/playback_rpc.py` 模块级 import 的 `app_attention`（12 月起播放控制记一笔「用户在关注」）：
    # 抠出来 exec 的 handler 拿不到模块全局，这里给个记账的替身。
    pb.attention = []
    ns["app_attention"] = types.SimpleNamespace(note=lambda what, who: pb.attention.append((what, who)))
    pb.notes = []
    ns["note_local_pause"] = lambda fid, who, paused: pb.notes.append((fid, who, paused))
    # 语音线程那个模块（`playback/speak_queue.py`）：当前轮到哪段、跳过、排着几段。
    sc = types.SimpleNamespace(_current_reply_fid="", skips=[], queued=0, skip_ret=True)
    sc.request_skip = lambda fid: sc.skips.append(fid) or sc.skip_ret
    sc.pending_reply_count = lambda: sc.queued
    pb.sc = sc
    pb.holds_cleared = 0
    # 12-15 起判断都在 `BotVoiceClient.rpc`（唯一执行入口）里：语音线程模块和「App 停着」的账从 client 的口子换
    client._sidecar = lambda: sc
    client._note_pause = lambda fid, who, paused: pb.notes.append((fid, who, paused))
    client._clear_pause = lambda fid: None
    ns["_playback_engine"] = lambda: sc
    ns["_sidecar_attr"] = lambda name, default=None: getattr(sc, name, default)

    def _clear_hold():
        pb.holds_cleared += 1
    ns["_playback_mod"] = lambda: types.SimpleNamespace(clear_hold_next=_clear_hold)
    exec(body, ns)
    room = FakeRoom()
    ns["_register_playback_rpc"](room)
    return room.local_participant.methods, pb


def call(methods, name, payload=None, who="voice_assistant_user_x"):
    data = types.SimpleNamespace(payload=(json.dumps(payload) if payload is not None else None),
                                 caller_identity=who)
    return json.loads(asyncio.run(methods[RPC_PREFIX + name](data)))




def test_methods_registered():
    _failed.clear()
    print("\n── 七个方法都注册上了 ──")
    methods, pb = build()
    want = {"pause", "resume", "stop", "replay", "seek", "progress", "skip", "state"}
    got = {n[len(RPC_PREFIX):] for n in methods}
    check("八个方法齐全（12-14 22:49 加了 skip，12-15 加了 state）", got == want, f"缺 {want - got}，多 {got - want}")
    check("⭐ 方法名带 cc. 前缀（别跟 LiveKit 自己的 lk.* 撞）",
          all(n.startswith("cc.") for n in methods), sorted(methods))
    _done()


def test_passthrough_controls():
    _failed.clear()
    print("\n── 三个直通的控制 ──")
    for name in ("pause", "resume", "stop"):
        methods, pb = build()
        pb.ret = True
        r = call(methods, name)
        check(f"{name} 转发到播放器并回 ok=true", r == {"ok": True} and pb.calls == [name], f"{r} {pb.calls}")
        methods, pb = build()
        pb.ret = False
        r = call(methods, name)
        # ⭐ 播放器说没做成就要如实回 false。静默回 true 的话，app 上按钮会
        #    变成「按了像是生效了」，而声音照旧 —— 那是最难查的一类 UI 撒谎。
        check(f"⭐ {name} 播放器返回 false 时不粉饰", r == {"ok": False}, str(r))
    _done()


def test_pause_resume_by_fid():
    _failed.clear()
    print("\n── pause / resume 点名 fid（2026-12-14 晚，Chris 21:51：切到本地以后暂停不住）──")
    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "F")
    r = call(methods, "pause", {"fid": "F"})
    check("⭐ 点名的就是播放器正放着的那段：停播放器、记下这台 App 停着",
          r == {"ok": True} and pb.calls.count("pause") == 1 and pb.notes == [("F", "voice_assistant_user_x", True)],
          f"{r} {pb.calls} {pb.notes}")
    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "G")
    pb.sc._current_reply_fid = "OLD"
    r = call(methods, "pause", {"fid": "OLD"})
    check("⭐ 点名的是轮到 App 本地播的那段（服务端在推别的）：**不动**服务端那段，只记下",
          r == {"ok": True} and "pause" not in pb.calls and pb.notes == [("OLD", "voice_assistant_user_x", True)],
          f"{r} {pb.calls} {pb.notes}")
    methods, pb = build()
    pb.prog = None
    pb.sc._current_reply_fid = "Y"
    r = call(methods, "pause", {"fid": "Y"})
    check("服务端播放器空着（轮到 App 本地播、只有 LiveKit 一路）：只记下、回 ok",
          r == {"ok": True} and "pause" not in pb.calls and pb.notes == [("Y", "voice_assistant_user_x", True)],
          f"{r} {pb.calls}")
    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "NEW")
    pb.sc._current_reply_fid = "NEW"
    r = call(methods, "pause", {"fid": "STALE"})
    check("⭐ 12-14 22:49：点名的段服务端已不在管（App 晚了一拍、刚换段）：照不点名处理，停正在放的",
          r == {"ok": True} and pb.calls.count("pause") == 1, f"{r} {pb.calls}")
    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "F")
    r = call(methods, "resume", {"fid": "F"})
    check("继续点名：放开播放器、记下放开了",
          r == {"ok": True} and pb.calls.count("resume") == 1 and pb.notes == [("F", "voice_assistant_user_x", False)],
          f"{r} {pb.calls} {pb.notes}")
    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "G")
    pb.sc._current_reply_fid = "OLD"
    r = call(methods, "resume", {"fid": "OLD"})
    check("继续点名 App 本地播的那段：不动服务端", "resume" not in pb.calls and pb.notes[-1][2] is False, f"{pb.calls}")
    check("⭐ 继续一律取消「下一段先停住」（两段之间按的暂停）", pb.holds_cleared == 1, str(pb.holds_cleared))
    _done()


def test_skip():
    _failed.clear()
    print("\n── skip：跳过本段（2026-12-14 22:49）──")
    methods, pb = build()
    r = call(methods, "skip", {"fid": "F"})
    check("⭐ 带 fid 交给语音线程跳那段", r == {"ok": True} and pb.sc.skips == ["F"], f"{r} {pb.sc.skips}")
    methods, pb = build()
    r = call(methods, "skip")
    check("不带 fid ＝ 当前段（空串交下去）", pb.sc.skips == [""], str(pb.sc.skips))
    methods, pb = build()
    pb.sc.skip_ret = False
    r = call(methods, "skip", {"fid": "nope"})
    check("没有可跳的如实回 false", r == {"ok": False}, str(r))
    methods, pb = build()
    r = call(methods, "pause", "坏掉的 payload")
    check("payload 坏了退回老行为（停当前段）", pb.calls.count("pause") == 1 and not pb.notes, f"{pb.calls}")
    _done()


def test_replay_finds_current():
    _failed.clear()
    print("\n── replay：不带 fid 要能自己找到当前段 ──")
    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "abc123")
    r = call(methods, "replay")
    check("⭐ 不带 fid 时自动取当前在播的段", r["ok"] and pb.replayed == ["abc123"],
          f"{r} {pb.replayed}")

    methods, pb = build()
    pb.prog = (10.0, 70.0, True, "abc123")
    r = call(methods, "replay", {"fid": "other"})
    check("显式给 fid 时用给的那个", pb.replayed == ["other"], str(pb.replayed))

    methods, pb = build()
    pb.prog = None
    r = call(methods, "replay")
    check("⭐ 没有可重播的段时报错，不去调 replay(空)",
          r["ok"] is False and "replay" not in pb.calls, f"{r} {pb.calls}")

    methods, pb = build()
    pb.prog = (1.0, 2.0, True, "x")
    r = call(methods, "replay", "这不是 json")   # payload 是坏的
    check("payload 坏掉也不炸，回落到当前段", r["ok"] and pb.replayed == ["x"], str(r))
    _done()


def test_seek_clamped():
    _failed.clear()
    print("\n── seek：范围必须夹住 ──")
    for d, should in ((0.1, True), (-0.1, True), (1.0, True), (-1.0, True),
                      (1.5, False), (-1.5, False), (99, False)):
        methods, pb = build()
        r = call(methods, "seek", {"delta": d})
        passed = (r["ok"] is True) if should else (r["ok"] is False and "seek" not in str(pb.calls))
        check(f"delta={d} → {'放行' if should else '拒绝且不调播放器'}", passed, str(r))

    methods, pb = build()
    r = call(methods, "seek", {"delta": "abc"})
    check("⭐ delta 不是数字时拒绝而不是当 0", r["ok"] is False and not pb.calls, f"{r} {pb.calls}")
    _done()


def test_progress_never_fakes_total():
    _failed.clear()
    print("\n── progress：绝不编造总长 ──")
    methods, pb = build()
    pb.prog = None
    r = call(methods, "progress")
    check("没在播时 active=false", r == {"ok": True, "active": False, "queued": 0}, str(r))

    methods, pb = build()
    pb.prog = (15.0, 141.0, True, "fid1")
    pb.sc.queued = 3
    r = call(methods, "progress")
    check("⭐ 带上后面排着几段（App 的「跳过本段」据此置灰）", r["queued"] == 3, str(r))

    methods, pb = build()
    pb.prog = (15.0, 0.0, True, "fid1")      # 还在生成，总长未知
    r = call(methods, "progress")
    # ⭐ 这一条直接对应 2026-09-17 那次事故：卡片显示 "15/16s" 看着像播完了，
    #    用户按了重播，连锁触发 replay 冻结直播段，整条回复只剩前 16 秒。
    #    分母是假的就必须传 null，让客户端显示「生成中」。
    check("⭐ 总长未知时 total 传 null，不编分母",
          r["total"] is None and r["played"] == 15.0, str(r))

    methods, pb = build()
    pb.prog = (15.0, 141.0, True, "fid1")
    r = call(methods, "progress")
    check("总长已知时如实传", r["total"] == 141.0 and r["fid"] == "fid1", str(r))

    methods, pb = build()
    pb.prog = (141.0, 141.0, False, "fid1")
    r = call(methods, "progress")
    check("播完了 active=false 但仍给得出 fid（供重播）",
          r["active"] is False and r["fid"] == "fid1", str(r))
    _done()


def test_token_allows_data():
    _failed.clear()
    print("\n── token 必须放开 data，否则 RPC 回不去 ──")
    # RPC 架在数据通道上，响应也是一次 data publish。can_publish_data=False 的话
    # 现象是「客户端一直等到超时」而服务端毫无动静 —— 看着像没注册上。
    room_src = source_of("closecrab.livekit.room")      # 签票在房间连接那个文件里
    check("⭐ can_publish_data=True", re.search(r"can_publish_data=True", room_src) is not None)
    check("can_subscribe 仍然是 False（「只说不听」没破）",
          re.search(r"can_subscribe=False", room_src) is not None)
    _done()


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-q", "-s"]))
