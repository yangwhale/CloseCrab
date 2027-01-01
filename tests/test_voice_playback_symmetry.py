#!/usr/bin/env python3
"""播放控制对称：不管哪台设备发的同一条 `cc.playback.*`，服务端状态和广播都一样（Chris 2026-12-15 13:27）。

「飞书控制手机可以。MacBook 那个 App 控制手机这个方向也 OK，但手机点了以后，MacBook 那边的 App 上体现不出来。
现在既然都做成了服务端统一状态、所有应用跟它同步，那就应该是对称的，不要再搞成单向的、只有 MacBook 能影响手机。」

13:27 那次的根因在 App 端（推送委托签名被同名类型遮住、手机被锁在老路上，见 agent-starter-swift `CCPlaySyncDriver`）。
服务端这边钉三件事：
  ① 同一串操作，全由 Mac 发 / 全由 iPhone 发 / 两台交替发：每一步的状态（段、在放 / 停着 / 空闲、出声方式）、
     版本号涨没涨、广播出去的那一版，逐步一样；
  ② 一台停、另一台接着放：跟同一台停 / 放效果一样 —— 原来只有不带身份的入口（飞书）按继续才清掉「这段有 App 停着」的账，
     Mac 停、iPhone 继续以后服务端还以为 Mac 停着（`local_paused` 为真），等本地播完时停着的时间不算、迟迟不往下轮；
  ③ 每一下 RPC 都留一行日志：谁发的、发了什么、版本号从几到几（13:27 那次日志里分不出 Mac 和 iPhone）。
"""
import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.voice import playstate as PS  # noqa: E402
from test_voice_playback_entrypoints import _app_rpc  # noqa: E402
from test_voice_playback_state import (  # noqa: E402,F401
    Run, _both_new_apps, _last, _old_segment, rig,
)

MAC = "voice_assistant_user_8c21ac47-57e9-408c-84fc-83fb56df837d"
PHONE = "voice_assistant_user_12e56bdf-4ef7-48a2-be1e-dddc20f64189"

# (方法, 入参)。跟 App 的 `CCPlaySync.rpc` 发出来的一样。
SCRIPT = [
    ("replay", {"fid": "OLD"}),
    ("pause", {"fid": "OLD"}),
    ("seek", {"sec": 1.0}),
    ("resume", {"fid": "OLD"}),
    ("pause", {"fid": "OLD"}),
    ("resume", {"fid": "OLD"}),
    ("seek", {"sec": -1.0}),
    ("skip", {"fid": "OLD"}),
]


def _drive(rig, who_for_step):
    """按 SCRIPT 一步步发 RPC（`who_for_step(i)` 定第 i 步是谁发的），记下每一步之后的状态和广播。"""
    _old_segment(rig, "OLD", 6)
    rig.apps[:] = [MAC, PHONE]
    for a in rig.apps:
        rig.M.note_sync_app(a)
        rig.M.note_reply_got("OLD", a)
    trail = []

    async def go():
        async with Run(rig) as R:
            for i, (method, payload) in enumerate(SCRIPT):
                v0 = PS.STATE.snapshot()["ver"]
                n0 = len(rig.states)
                r = _app_rpc(method, payload, who=who_for_step(i))
                if method == "replay":
                    await R.until(lambda: PS.STATE.current()[:2] == ("OLD", "playing"), what="OLD 开播")
                await asyncio.sleep(0.3)
                s = PS.STATE.snapshot()
                bumped = s["ver"] > v0
                sent = rig.states[n0:]
                trail.append({
                    "step": f"{method} {payload}",
                    "ok": r.get("ok"),
                    "fid": s["fid"], "st": s["st"], "mode": s["mode"],
                    "bumped": bumped,
                    # 广播的最后一版就是此刻的状态（变了才广播）
                    "broadcast": bool(sent) and sent[-1]["ver"] == s["ver"] and sent[-1]["st"] == s["st"],
                    "local_paused": rig.M.local_paused("OLD"),
                    "pos": s["pos"],
                })
    asyncio.run(go())
    return trail


def _shape(trail):
    """去掉跟时间有关的位置，只比结构；位置另外按容差比。"""
    return [{k: v for k, v in t.items() if k != "pos"} for t in trail]


@pytest.mark.parametrize("pattern", ["phone", "alternate", "alternate_phone_first"])
def test_same_script_from_any_device_gives_same_states_and_broadcasts(rig, pattern):
    """① 同一串操作：全 Mac 发 vs 全 iPhone 发 vs 交替发 —— 每一步的状态、版本号、广播一样。"""
    who = {
        "phone": lambda i: PHONE,
        "alternate": lambda i: (MAC, PHONE)[i % 2],
        "alternate_phone_first": lambda i: (PHONE, MAC)[i % 2],
    }[pattern]
    got = _drive(rig, who)
    # 基准：全由 Mac 发（重新搭一遍状态）
    rig.M.forget_reply_acks()
    PS.STATE.reset()
    rig.P._hold_next = False
    rig.states.clear()
    base = _drive(rig, lambda i: MAC)
    assert _shape(got) == _shape(base), "\n".join(
        f"{a['step']}: {_shape([a])[0]} vs {_shape([b])[0]}" for a, b in zip(got, base) if _shape([a]) != _shape([b]))
    for a, b in zip(got, base):
        assert abs(a["pos"] - b["pos"]) < 0.4, (a["step"], a["pos"], b["pos"])


def test_script_from_mac_baseline_is_sane(rig):
    """基准本身对：每一步都改了状态、都广播了、停着时服务端记着有人停、继续以后不再记着。"""
    t = _drive(rig, lambda i: MAC)
    by = {x["step"]: x for x in t}
    assert [x["st"] for x in t] == ["playing", "paused", "paused", "playing", "paused", "playing", "playing", "idle"], t
    assert all(x["ok"] for x in t), t
    assert all(x["bumped"] and x["broadcast"] for x in t), [(x["step"], x["bumped"], x["broadcast"]) for x in t]
    assert t[0]["mode"] == "local", "两台都认状态、都有文件 ⇒ 各自本地放"
    assert t[1]["local_paused"] is True
    assert by["resume {'fid': 'OLD'}"]["local_paused"] is False


def test_pause_on_one_device_resume_on_other_clears_pause_book(rig):
    """② Mac 停、iPhone 接着放：跟 Mac 自己停 / 放一样，服务端不再以为「有 App 停着这段」。"""
    t = _drive(rig, lambda i: (MAC, PHONE)[i % 2])
    # 第 2 步 pause 是 PHONE（i=1），第 4 步 resume 是 MAC（i=3）；第 5 步 pause 是 MAC（i=4），第 6 步 resume 是 PHONE（i=5）
    assert t[1]["st"] == "paused" and t[1]["local_paused"] is True
    assert t[3]["st"] == "playing" and t[3]["local_paused"] is False, "iPhone 停、Mac 继续：账要清掉"
    assert t[4]["st"] == "paused" and t[4]["local_paused"] is True
    assert t[5]["st"] == "playing" and t[5]["local_paused"] is False, "Mac 停、iPhone 继续：账要清掉"


def test_every_rpc_logs_caller_and_version(rig, caplog):
    """③ 每一下 RPC 留一行：谁发的、方法、入参、版本号从几到几。"""
    _old_segment(rig, "OLD", 6)
    _both_new_apps(rig, have=("mac", "phone"))

    async def go():
        async with Run(rig) as R:
            with caplog.at_level(logging.INFO, logger="closecrab.voice.bot_voice_client"):
                _app_rpc("replay", {"fid": "OLD"}, who=PHONE)
                await R.until(lambda: PS.STATE.current()[:2] == ("OLD", "playing"), what="OLD 开播")
                v1 = PS.STATE.snapshot()["ver"]
                _app_rpc("pause", {"fid": "OLD"}, who=MAC)
                v2 = PS.STATE.snapshot()["ver"]
                _app_rpc("pause", {"fid": "OLD"}, who=PHONE)     # 已经停着：没变
            return v1, v2
    v1, v2 = asyncio.run(go())
    lines = [r.getMessage() for r in caplog.records if "播放控制 cc.playback." in r.getMessage()]
    assert any("cc.playback.replay" in m and f"from={PHONE}" in m for m in lines), lines
    assert any("cc.playback.pause" in m and f"from={MAC}" in m and f"v{v1}→v{v2}" in m for m in lines), lines
    assert any("cc.playback.pause" in m and f"from={PHONE}" in m and "没变" in m for m in lines), lines


def test_feishu_and_app_resume_clear_the_same_way(rig):
    """飞书（不带身份）按继续 和 App 按继续，清账的效果一样。"""
    from closecrab.voice.bot_voice_client import get_client
    for resumer in ("", PHONE):
        rig.M.forget_reply_acks()
        PS.STATE.reset()
        rig.states.clear()
        _old_segment(rig, "OLD", 6)
        rig.apps[:] = [MAC, PHONE]
        for a in rig.apps:
            rig.M.note_sync_app(a)
            rig.M.note_reply_got("OLD", a)

        async def go():
            async with Run(rig) as R:
                _app_rpc("replay", {"fid": "OLD"}, who=MAC)
                await R.until(lambda: PS.STATE.current()[:2] == ("OLD", "playing"), what="OLD 开播")
                _app_rpc("pause", {"fid": "OLD"}, who=MAC)
                assert rig.M.local_paused("OLD")
                assert get_client().rpc("resume", {"fid": "OLD"}, who=resumer)
                assert PS.STATE.is_playing("OLD")
                assert not rig.M.local_paused("OLD"), f"继续以后不该还记着有人停（resumer={resumer or '飞书'}）"
        asyncio.run(go())
