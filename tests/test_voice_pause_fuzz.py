#!/usr/bin/env python3
"""两种暂停的随机操作测试（Chris 2026-12-22 16:07：「这个逻辑比较复杂，我怕你给改坏了，咱们多测测」）。

随机穿插：手动暂停 / 继续、按住说话按下 / 松手、发新消息（带新回复）、点搁置的气泡、重播、跳过、±秒、开场白。每一串做完放开暂停，查：
  ① 不卡死：队列放空、状态回空闲；② 不丢段：每段回复都轮到过，除非用户点了跳过；
  ③ 按住说话停着来新消息，停着的段不变；④ 手动停着来新消息，停着的段进搁置、位置对。
种子固定，失败时打印整串操作。跑更多：FUZZ_SEEDS=300 python3 -m pytest -q test_voice_pause_fuzz.py
"""
import asyncio
import os
import random

import pytest

from test_voice_pause_queue import Run, rig, run  # noqa: F401
from test_voice_pause_source import MSG, PTT, S, _hint  # noqa: F401
from closecrab.playback import speak_queue  # noqa: E402

SEEDS = int(os.environ.get("FUZZ_SEEDS", "12"))
BASE = int(os.environ.get("FUZZ_BASE", "0"))


@pytest.mark.parametrize("seed", range(BASE, BASE + SEEDS))
def test_random_ops_never_stuck_never_lose(S, seed, monkeypatch):  # noqa: F811
    _hint(S, monkeypatch, 3)
    rnd = random.Random(seed)
    ops, said, skipped = [], [], set()

    async def go():
        async with Run(S) as R:
            speak_queue._voice_loop = asyncio.get_running_loop()
            n = 0

            async def say():
                nonlocal n
                n += 1
                f = f"F{n}"
                said.append(f)
                ops.append(f"say {f}")
                if rnd.random() < 0.35:
                    S.slow[f] = (rnd.choice([2, 4]), rnd.choice([0.1, 0.4]))      # 边合成边放
                await R.say(f, secs=rnd.choice([1, 2, 4]))
            await say()
            held = False
            for _ in range(rnd.randint(8, 18)):
                await asyncio.sleep(rnd.choice([0, 0.02, 0.12, 0.3]))
                snap = S.st.snapshot()
                op = rnd.choice(["pause", "resume", "press", "release", "msg", "msg", "shelf", "replay", "skip", "seek", "opener"])
                ops.append(f"{op} [{snap['fid']} {snap['st']} {snap['pause_by']} hold={snap['hold']} 搁置={list(snap['shelved'])}]")
                if op in ("pause", "resume"):
                    cmd = S.ps.command_for(op, None, snap)
                    if cmd:
                        S.vc.rpc(*cmd)
                elif op == "press" and not held:
                    if snap["st"] == "playing":
                        held = True
                        S.vc.rpc("pause", dict(PTT, fid=snap["fid"]))
                elif op == "release" and held:
                    held = False
                    if snap["st"] == "paused":
                        S.vc.rpc("resume", dict(PTT, fid=snap["fid"]))
                    elif snap["hold"]:
                        S.vc.rpc("resume", dict(PTT))
                elif op == "msg":
                    pos = S.st.position()
                    S.vc.user_message(MSG, "livekit:test")
                    after = S.st.snapshot()
                    if snap["st"] == "paused" and snap["pause_by"] == "ptt":
                        assert after["fid"] == snap["fid"] and after["st"] == "paused", "③ 按住说话停着的段被动了"
                        assert snap["fid"] not in after["shelved"]
                    elif snap["st"] == "paused" and speak_queue._current_reply_fid == snap["fid"]:
                        assert abs(after["shelved"][snap["fid"]] - pos) < 0.3, "④ 搁置位置不对"
                    await say()
                elif op == "shelf" and snap["shelved"]:
                    f = rnd.choice(list(snap["shelved"]))
                    cmd = S.ps.command_for("resume", f, snap)
                    if cmd:
                        S.vc.rpc(*cmd)
                elif op == "replay":
                    S.vc.rpc("replay", {"fid": rnd.choice(said)})
                elif op == "skip" and snap["fid"] and snap["st"] != "idle":
                    skipped.add(snap["fid"])
                    S.vc.rpc("skip", {"fid": snap["fid"]})
                elif op == "opener":
                    await speak_queue._enqueue_speak("我先看看", "")
                elif op == "seek" and snap["st"] != "idle":
                    S.vc.rpc("seek", {"sec": rnd.choice([-1, 1])})
            ops.append("收尾：放开")
            t0 = asyncio.get_running_loop().time()
            idle = 0
            while asyncio.get_running_loop().time() - t0 < 25:
                s = S.st.snapshot()
                if s["st"] == "paused" or s["hold"]:
                    S.vc.rpc("resume", {})
                busy = s["st"] != "idle" or speak_queue._speak_queue.qsize() or speak_queue._current_reply_fid
                idle = 0 if busy else idle + 1
                if idle > 15:
                    break
                await asyncio.sleep(0.02)
            assert idle > 15, f"① 卡住了：{S.st.snapshot()} 当前={speak_queue._current_reply_fid!r} 队列={speak_queue._speak_queue.qsize()}"
            lost = [f for f in said if f not in R.begun() and f not in skipped]
            assert not lost, f"② 丢段：{lost}"
    try:
        run(go())
    except AssertionError as e:
        raise AssertionError(f"seed={seed} {e}\n  " + "\n  ".join(ops) + f"\n  事件 {S.ev}") from None
