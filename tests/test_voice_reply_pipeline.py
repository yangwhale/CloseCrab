#!/usr/bin/env python3
"""回复语音流水线合成 ＋ App 本地按序播放（2026-12-14，设计见 docs/voice-reply-pipeline.md）。

起因（Chris 12-14 17:22）：「你刚才排队的这些语音，为什么真的在排队？后面排着的那些，语音生成好了
就可以把离线音频推过来，这样往后播放就全是本地流量。」以及 17:26：「当前要播的这一段，用直播流以
最快速度发出去，这一点毫无疑问。」

12-14 15:30 的事故：一段 TTS 卡了 258 秒（Gemini 连回 0 字节、Qwen3 兜底连不上），因为合成和播放
串在同一个 consumer 里，后面所有段的合成和完整音频推送全被压住。

要钉住的：
  1. 流水线：并发上限、按提交顺序开始、单段卡死只废它自己（258 秒回归）、卡死前出了一截照样算有音频、
     打断全部取消、边合成边读
  2. 轮到一段时怎么播：合成完且每个 App 都回过 got → local（LiveKit 不推流、等 App done）；
     否则 live（边合成边推流）；合成失败 → none 跳过
  3. 入队即合成、合成完即推（不等前一段播完）；打断清空并通知 App
  4. livekit_out：local_ready 判据（老 App 在场就不本地）、等 done、RPC 只认 App、
     cc.reply-audio 的老字段原样保留（老 App 照样认）
"""
import asyncio
import json
import os
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.playback import tts_pipeline as T  # noqa: E402

SEC = T.BYTES_PER_SEC


def run(coro):
    return asyncio.run(coro)


# ── 1. 流水线本身 ─────────────────────────────────────────────────────────

def _fake_synth(plan, live_count=None, started=None):
    """plan[fid] = [(sleep_s, nbytes), ...]；nbytes=None 表示从此挂死不再出声。"""
    async def synth(job):
        if started is not None:
            started.append(job.fid)
        if live_count is not None:
            live_count["now"] += 1
            live_count["max"] = max(live_count["max"], live_count["now"])
        try:
            for sleep_s, n in plan.get(job.fid, [(0.01, SEC // 10)]):
                if n is None:
                    await asyncio.sleep(3600)
                await asyncio.sleep(sleep_s)
                yield b"\x01" * n
        finally:
            if live_count is not None:
                live_count["now"] -= 1
    return synth


def test_concurrency_limit_and_submit_order():
    async def go():
        cnt = {"now": 0, "max": 0}
        started = []
        plan = {f"f{i}": [(0.05, SEC // 10)] * 2 for i in range(6)}
        p = T.SynthPipeline(_fake_synth(plan, cnt, started), concurrency=2, stall_s=5)
        jobs = [p.submit(T.SynthJob(f"f{i}", "字" * 10, i)) for i in range(6)]
        await asyncio.gather(*(j.wait() for j in jobs))
        return cnt, started, jobs
    cnt, started, jobs = run(go())
    assert cnt["max"] == 2, "同时合成的段数必须封顶（防 Gemini 限流）"
    assert started == [f"f{i}" for i in range(6)], "按提交顺序拿名额"
    assert all(j.ok for j in jobs)
    assert all(abs(j.duration - 0.2) < 1e-9 for j in jobs)


def test_stuck_segment_does_not_block_later_ones_258s_regression():
    """15:30 那次：第一段卡死（0 字节、不返回）。改完之后后面的段照常合成、照常推送。"""
    async def go():
        pushed = []
        plan = {"stuck": [(0, None)], "f2": [(0.02, SEC)], "f3": [(0.02, SEC)], "f4": [(0.02, SEC)]}
        p = T.SynthPipeline(_fake_synth(plan), concurrency=2, stall_s=0.5,
                            on_done=lambda j: pushed.append((j.fid, j.state)))
        t0 = time.monotonic()
        jobs = [p.submit(T.SynthJob(f, "x", i)) for i, f in enumerate(["stuck", "f2", "f3", "f4"])]
        # 后面三段在卡死那段还没判死之前就合成完、推出去了
        await asyncio.gather(*(j.wait() for j in jobs[1:]))
        later_done = time.monotonic() - t0
        assert not jobs[0].finished, "卡死那段此刻还挂着 —— 后面的却已经好了"
        await jobs[0].wait()
        return pushed, later_done, jobs, time.monotonic() - t0
    pushed, later_done, jobs, total = run(go())
    assert later_done < 0.4
    assert [f for f, _ in pushed[:3]] == ["f2", "f3", "f4"]
    assert jobs[0].state == T.FAILED and "没有新音频" in jobs[0].reason
    assert ("stuck", T.FAILED) in pushed
    assert total < 2.0, "卡死判据是 0.5s，不能等满 258 秒"


def test_partial_audio_before_stall_still_counts():
    async def go():
        plan = {"a": [(0.01, SEC), (0, None)]}
        p = T.SynthPipeline(_fake_synth(plan), stall_s=0.3)
        j = p.submit(T.SynthJob("a", "x", 1))
        await j.wait()
        return j
    j = run(go())
    assert j.ok and j.duration == 1.0 and "不完整" in j.reason


def test_zero_bytes_is_no_voice():
    async def go():
        async def synth(job):
            return
            yield b""  # noqa: unreachable
        p = T.SynthPipeline(synth)
        j = p.submit(T.SynthJob("a", "x", 1))
        await j.wait()
        return j
    j = run(go())
    assert j.state == T.FAILED and not j.ok


def test_hard_deadline():
    async def go():
        plan = {"a": [(0.05, 100)] * 100}      # 一直有声，但太慢
        p = T.SynthPipeline(_fake_synth(plan), stall_s=5, hard_s=lambda t: 0.3)
        j = p.submit(T.SynthJob("a", "x", 1))
        await j.wait()
        return j
    j = run(go())
    assert j.finished and "总时限" in j.reason


def test_cancel_all_cancels_running_and_pending():
    async def go():
        done = []
        plan = {f"f{i}": [(0.5, 100)] * 4 for i in range(4)}
        p = T.SynthPipeline(_fake_synth(plan), concurrency=2, on_done=lambda j: done.append(j.fid))
        jobs = [p.submit(T.SynthJob(f"f{i}", "x", i)) for i in range(4)]
        await asyncio.sleep(0.05)
        n = p.cancel_all("打断")
        await asyncio.sleep(0.05)
        return n, jobs, done, p
    n, jobs, done, p = run(go())
    assert n == 4
    assert all(j.state == T.CANCELLED for j in jobs)
    assert done == [], "取消的段不推"
    assert not p.busy()


def test_chunks_stream_while_synthesizing():
    """轮到一段而它还在合成：边合成边读（直播流，首字延迟不变）。"""
    async def go():
        plan = {"a": [(0.1, 10), (0.1, 20), (0.1, 30)]}
        p = T.SynthPipeline(_fake_synth(plan))
        j = p.submit(T.SynthJob("a", "x", 1))
        got = []
        t0 = time.monotonic()
        first_at = None
        async for c in j.chunks():
            if first_at is None:
                first_at = time.monotonic() - t0
            got.append(len(c))
        return got, first_at, j
    got, first_at, j = run(go())
    assert got == [10, 20, 30]
    assert first_at < 0.2, "第一块一到就读到，不等整段合成完"


# ── 2. 轮到一段时怎么播（`_play_job`）──────────────────────────────────────

@pytest.fixture
def side(monkeypatch, tmp_path):
    from closecrab.voice import discord_voice_sidecar as D
    from closecrab.voice import livekit_out as M
    from closecrab.playback import output as P
    ev = []
    outs = {"discord": False, "zello": False, "livekit": True}

    def outlets():
        o = dict(outs)
        if P._livekit_suppressed:
            o["livekit"] = False
        return o

    monkeypatch.setattr(D, "_BUF_DIR", str(tmp_path))
    from closecrab.app import history_audio as _AA
    monkeypatch.setattr(_AA, "UNSYNTH_DIR", str(tmp_path / "unsynth"))   # 「没合成」的记录别写进真目录
    monkeypatch.setattr(D, "_get_persistent_source", lambda: None)
    monkeypatch.setattr(D, "_maybe_gc_buf_dir", lambda: None)
    monkeypatch.setattr(D, "_maybe_gc_tts_cache", lambda: None)
    monkeypatch.setattr(P, "outlets", outlets)
    monkeypatch.setattr(P, "begin", lambda fid: ev.append(("begin", fid)) or True)
    monkeypatch.setattr(P, "feed", lambda pcm: ev.append(("feed", len(pcm))))
    monkeypatch.setattr(P, "end", lambda: ev.append(("end",)))
    monkeypatch.setattr(P, "stop", lambda: ev.append(("stop",)))

    async def wait_playout(t, **kw):
        ev.append(("wait_playout", round(t, 2)))
        return "done"
    monkeypatch.setattr(P, "wait_playout", wait_playout)
    monkeypatch.setattr(M, "publish_reply_turn",
                        lambda fid, seq, mode, paused=False: ev.append(
                            ("turn", fid, mode) + (("paused",) if paused else ())))
    monkeypatch.setattr(M, "publish_reply_stop", lambda seq: ev.append(("stop_app", seq)))
    monkeypatch.setattr(M, "publish_reply_audio_pcm",
                        lambda fid, pcm, seq, **kw: ev.append(("push", fid, len(pcm))) or True)
    monkeypatch.setattr(M, "is_connected", lambda: True)
    ready = set()
    monkeypatch.setattr(M, "local_ready", lambda fid: fid in ready)

    async def wait_local_done(fid, timeout, **kw):
        ev.append(("wait_local", fid, round(timeout, 2)))
        return "done"
    monkeypatch.setattr(M, "wait_local_done", wait_local_done)
    monkeypatch.setattr(D, "_pipeline", None)
    monkeypatch.setattr(D, "_pipeline_loop", None)
    yield types.SimpleNamespace(D=D, M=M, P=P, ev=ev, outs=outs, ready=ready, tmp=tmp_path)
    P._livekit_suppressed = False


def _done_job(fid, n=SEC, seq=1):
    async def mk():
        j = T.SynthJob(fid, "好", seq)
        j._add(b"\x02" * n)
        j._finish(T.DONE)
        return j
    return mk


def test_play_job_local_when_every_app_has_the_file(side):
    side.ready.add("f1")
    lk_seen = []
    orig = side.P.outlets

    async def go():
        j = await _done_job("f1")()
        lk_seen.append(orig()["livekit"])          # 进来之前 LiveKit 是在线的
        await side.D._play_job(j)
    run(go())
    assert side.ev[0] == ("turn", "f1", "local")
    assert not any(e[0] == "begin" for e in side.ev), "只有 LiveKit 时本地播：服务端播放器不经手"
    assert ("wait_local", "f1", 16.0) in side.ev, "等 App 播完：上限＝时长 1s ＋ 15s"
    assert (side.tmp / "f1.pcm").read_bytes() == b"\x02" * SEC, "重播 / 历史取回要的落盘文件补上"
    assert side.P._livekit_suppressed is False, "播完把 LiveKit 这一路还回去"
    assert lk_seen == [True]


def test_play_job_local_still_plays_discord(side):
    """Discord 在线：照旧实时播 Discord，只有 LiveKit 让出来。"""
    side.ready.add("f1")
    side.outs["discord"] = True
    seen = []
    side.P.begin = lambda fid: seen.append(side.P.outlets()) or True

    async def go():
        await side.D._play_job(await _done_job("f1")())
    run(go())
    assert seen == [{"discord": True, "zello": False, "livekit": False}]
    assert ("wait_playout", 11.0) in side.ev and ("wait_local", "f1", 16.0) in side.ev


def test_play_job_live_when_not_all_apps_ready(side):
    async def go():
        await side.D._play_job(await _done_job("f2")())
    run(go())
    assert side.ev[0] == ("turn", "f2", "live")
    assert ("begin", "f2") in side.ev and ("feed", SEC) in side.ev and ("end",) in side.ev
    assert not any(e[0] == "wait_local" for e in side.ev)


def test_play_job_live_streams_while_still_synthesizing(side):
    """轮到它时还在合成 ＝ 首段：边合成边推流（Chris 17:26），不等整段合成完。"""
    async def go():
        j = T.SynthJob("f3", "好", 3)
        side.ready.add("f3")          # 就算 App 说有了也不信：没合成完不可能有完整文件
        task = asyncio.create_task(side.D._play_job(j))
        await asyncio.sleep(0.02)
        j._add(b"\x01" * 100)
        await asyncio.sleep(0.02)
        fed_before_done = [e for e in side.ev if e[0] == "feed"]
        j._add(b"\x01" * 200)
        j._finish(T.DONE)
        await task
        return fed_before_done
    fed = run(go())
    assert side.ev[0] == ("turn", "f3", "live")
    assert fed == [("feed", 100)], "第一块一到就推出去"
    assert [e for e in side.ev if e[0] == "feed"] == [("feed", 100), ("feed", 200)]


def test_play_job_failed_segment_is_skipped(side):
    async def go():
        j = T.SynthJob("f4", "好", 4)
        j._finish(T.FAILED, "0 字节")
        await side.D._play_job(j)
    run(go())
    assert side.ev == [("turn", "f4", "none")]


# ── 3. 入队即合成、合成完即推；打断清空 ────────────────────────────────────

def test_enqueue_starts_synthesis_without_waiting_for_playback(side, monkeypatch):
    """队列一条都不消费（前面那段在播 / 卡着）：后面的段照样合成、照样推给 App。"""
    D = side.D

    async def fake_tts(text, backend=""):
        await asyncio.sleep(0.01)
        yield b"\x03" * (SEC // 2)
    monkeypatch.setattr(D, "_tts_pcm_stream", fake_tts)

    async def go():
        monkeypatch.setattr(D, "_speak_queue", asyncio.Queue())
        monkeypatch.setattr(D, "_reply_in_flight", True)   # 假装第一段正在播
        for i in range(3):
            await D._enqueue_speak(f"[casually] 第{i}段", f"q{i}")
        items = list(D._speak_queue._queue)
        await asyncio.gather(*(it.job.wait() for it in items))
        await asyncio.sleep(0.01)
        return items
    items = run(go())
    assert [it.job.seq for it in items] == sorted(it.job.seq for it in items)
    assert len({it.job.seq for it in items}) == 3
    assert [e for e in side.ev if e[0] == "push"] == [("push", f"q{i}", SEC // 2) for i in range(3)]


def test_stuck_first_reply_regression_end_to_end(side, monkeypatch):
    """258 秒那次的端到端版：第一段合成挂死，consumer 判它无语音跳过，后面的段照常播出、照常推。"""
    D = side.D
    from closecrab.playback import tts_pipeline

    async def fake_tts(text, backend=""):
        if "卡" in text:
            await asyncio.sleep(3600)
        await asyncio.sleep(0.01)
        yield b"\x04" * SEC

    monkeypatch.setattr(D, "_tts_pcm_stream", fake_tts)
    monkeypatch.setattr(tts_pipeline, "DEFAULT_STALL_S", 0.3)
    orig_init = tts_pipeline.SynthPipeline.__init__

    def init(self, synth, **kw):
        kw["stall_s"] = 0.3
        orig_init(self, synth, **kw)
    monkeypatch.setattr(tts_pipeline.SynthPipeline, "__init__", init)

    async def go():
        monkeypatch.setattr(D, "_speak_queue", asyncio.Queue())
        await D._enqueue_speak("[casually] 卡住的那段", "s1")
        await D._enqueue_speak("[casually] 第二段", "s2")
        await D._enqueue_speak("[casually] 第三段", "s3")
        consumer = asyncio.create_task(D._speak_consumer())
        t0 = time.monotonic()
        while time.monotonic() - t0 < 5:
            if sum(1 for e in side.ev if e[0] == "end") >= 2:
                break
            await asyncio.sleep(0.02)
        consumer.cancel()
        return time.monotonic() - t0
    took = run(go())
    pushes = [e[1] for e in side.ev if e[0] == "push"]
    assert pushes[:2] == ["s2", "s3"], "后面两段在卡死那段判死之前就推给 App 了"
    turns = [(e[1], e[2]) for e in side.ev if e[0] == "turn"]
    assert turns[0][0] == "s1" and turns[0][1] == "live"
    assert ("s1", "none") in turns, "卡死那段判无语音"
    assert [t for t in turns if t[0] != "s1"] == [("s2", "live"), ("s3", "live")]
    assert took < 3.0


def test_barge_in_cancels_jobs_and_tells_app(side, monkeypatch):
    D = side.D

    async def slow_tts(text, backend=""):
        await asyncio.sleep(3600)
        yield b""
    monkeypatch.setattr(D, "_tts_pcm_stream", slow_tts)

    async def go():
        monkeypatch.setattr(D, "_speak_queue", asyncio.Queue())
        monkeypatch.setattr(D, "_current_speak_task", None)
        await D._enqueue_speak("[casually] 一", "b1")
        await D._enqueue_speak("[casually] 二", "b2")
        jobs = [it.job for it in D._speak_queue._queue]
        D._drain_speak_queue("用户打断")
        await asyncio.sleep(0.01)
        return jobs
    jobs = run(go())
    assert all(j.state == T.CANCELLED for j in jobs)
    assert side.D._speak_queue.qsize() == 0
    assert [e[0] for e in side.ev if e[0] == "stop_app"] == ["stop_app"]
    assert not [e for e in side.ev if e[0] == "push"]


# ── 4. livekit_out：判据、等 done、RPC、老字段 ─────────────────────────────

APP1 = "voice_assistant_user_11111111-1111-4111-8111-111111111111"
APP2 = "voice_assistant_user_22222222-2222-4222-8222-222222222222"


@pytest.fixture
def lk(monkeypatch):
    from closecrab.voice import livekit_out as M
    parts = {}
    room = types.SimpleNamespace(remote_participants=parts)
    monkeypatch.setattr(M, "_connected", True)
    monkeypatch.setattr(M, "_room", room)
    monkeypatch.setattr(M, "_sink", None)
    M.forget_reply_acks()
    yield types.SimpleNamespace(M=M, parts=parts, room=room)
    M.forget_reply_acks()


def _join(lk, ident):
    lk.parts[ident] = types.SimpleNamespace(identity=ident)


def test_local_ready_rules(lk):
    M = lk.M
    assert not M.local_ready("f"), "房间里没有 App：没人能本地播"
    _join(lk, APP1)
    assert not M.local_ready("f")
    M.note_reply_got("f", APP1)
    assert M.local_ready("f")
    _join(lk, APP2)                            # 第二台（老 App，不会回 got）
    assert not M.local_ready("f"), "有一台没回 got 就推流，谁都不落下"
    M.note_reply_got("f", APP2)
    # 2026-12-15：两台以上要每台都认服务端播放状态（`cc.playback.state`）才各自本地播，否则推流（两台照样同步）
    assert not M.local_ready("f"), "两台都有文件但不认服务端状态：推流"
    M.note_sync_app(APP1)
    M.note_sync_app(APP2)
    assert M.local_ready("f")
    _join(lk, "jarvis-speaker")                # 机器参与者不算 App
    _join(lk, "agent-AJ_x")
    assert M.local_ready("f")
    M._sink = object()                          # 挂着数字人：音频得走直播流给它对口型
    assert not M.local_ready("f")
    M._sink = None
    M._connected = False
    assert not M.local_ready("f")


def test_wait_local_done(lk):
    M = lk.M
    _join(lk, APP1)

    async def go():
        r1 = await M.wait_local_done("f", 0.2, poll=0.02)
        M.note_reply_done("f", APP1)
        r2 = await M.wait_local_done("f", 5, poll=0.02)
        lk.parts.clear()
        r3 = await M.wait_local_done("g", 5, poll=0.02)
        _join(lk, APP1)
        flag = {"c": False}
        t = asyncio.create_task(M.wait_local_done("h", 5, poll=0.02, cancelled=lambda: flag["c"]))
        await asyncio.sleep(0.05)
        flag["c"] = True
        r4 = await t
        return r1, r2, r3, r4
    assert run(go()) == ("timeout", "done", "no_app", "cancelled")


def test_wait_local_done_does_not_time_out_while_app_paused(lk):
    """Chris 12-14 21:51 之后：App 把轮到本地播的段停着，停着的时间不算超时 —— 原来停过「时长＋15 秒」
    服务端就当它播完了、往下轮，下一段直播直接响起来。"""
    M = lk.M
    _join(lk, APP1)

    async def go():
        M.note_local_pause("f", APP1, True)
        t = asyncio.create_task(M.wait_local_done("f", 0.2, poll=0.02))
        await asyncio.sleep(0.5)
        still = not t.done()                       # 停了 0.5 秒 > timeout 0.2 秒，还在等
        M.note_local_pause("f", APP1, False)       # 继续
        r = await asyncio.wait_for(t, 2)           # 接着放 0.2 秒没播完 → 才算超时
        M.note_local_pause("g", APP1, True)
        t2 = asyncio.create_task(M.wait_local_done("g", 5, poll=0.02))
        await asyncio.sleep(0.1)
        M.note_reply_done("g", APP1)               # 停着时直接回了 done（用户点了停止 / 换段）
        r2 = await asyncio.wait_for(t2, 1)
        return still, r, r2
    still, r, r2 = run(go())
    assert still, "停着的时间被算进了超时"
    assert r == "timeout" and r2 == "done"
    assert not M.local_paused("g"), "done 以后不该还记着停着"


def test_local_paused_only_counts_apps_in_room(lk):
    M = lk.M
    M.note_local_pause("f", APP1, True)
    assert not M.local_paused("f"), "停着的那台已经不在房间里：不算（不然它走了这段就永远等不完）"
    _join(lk, APP1)
    assert M.local_paused("f")
    M.note_local_pause("f", APP1, False)
    assert not M.local_paused("f")
    M.note_local_pause("../x", APP1, True)
    assert not M.local_paused("../x")


def test_reply_rpcs_only_accept_app_callers(lk):
    M = lk.M
    reg = {}
    room = types.SimpleNamespace(local_participant=types.SimpleNamespace(
        register_rpc_method=lambda name, fn: reg.__setitem__(name, fn)))
    M._register_reply_rpc(room)
    assert set(reg) == {"cc.reply.got", "cc.reply.done"}

    def call(name, who, payload):
        d = types.SimpleNamespace(caller_identity=who, payload=json.dumps(payload))
        return json.loads(run(reg[name](d)))

    assert call("cc.reply.got", APP1, {"fid": "f1"}) == {"ok": True}
    assert call("cc.reply.got", "jarvis-speaker", {"fid": "f2"})["ok"] is False
    assert call("cc.reply.got", APP1, {"fid": "../x"})["ok"] is False
    assert call("cc.reply.done", APP1, {"fid": "f1"}) == {"ok": True}
    _join(lk, APP1)
    assert M.local_ready("f1") and not M.local_ready("f2")


def test_reply_audio_attributes_keep_old_keys():
    from closecrab.voice import livekit_out as M
    assert M.reply_audio_attributes("f", 1.234) == {"fid": "f", "duration": "1.23"}, \
        "不带新参数时跟原来一字不差"
    assert M.reply_audio_attributes("f", 1.234, 7, pre=True) == {
        "fid": "f", "duration": "1.23", "seq": "7", "pre": "1"}
    assert M.reply_turn_payload("f", 7, "local") == {"v": 1, "fid": "f", "seq": 7, "mode": "local"}


def test_send_reply_audio_pcm_goes_to_all_apps_with_seq(lk, monkeypatch):
    """提前推：同一个 topic `cc.reply-audio`，老字段齐全（老 App 照样收、照样存），只发给 App。"""
    M = lk.M
    _join(lk, APP1)
    _join(lk, "agent-AJ_x")
    sent = []

    class W:
        async def write(self, d):
            sent.append(("write", len(d)))

        async def aclose(self):
            sent.append(("close",))

    async def stream_bytes(name, **kw):
        sent.append(("open", name, kw))
        return W()
    lk.room.local_participant = types.SimpleNamespace(stream_bytes=stream_bytes)
    monkeypatch.setattr(M, "_encode_reply_m4a_bytes", lambda pcm: b"m4a" * 400)
    ok = run(M._send_reply_audio_pcm("f9", b"\x00" * (SEC * 2), 42))
    assert ok
    name, kw = sent[0][1], sent[0][2]
    assert name == "f9.m4a" and kw["topic"] == "cc.reply-audio"
    assert kw["destination_identities"] == [APP1]
    assert kw["attributes"] == {"fid": "f9", "duration": "2.00", "seq": "42", "pre": "1"}
    assert sent[1:] == [("write", 1200), ("close",)]


def test_playback_suppress_only_hits_livekit(monkeypatch):
    from closecrab.playback import output as P
    from closecrab.voice import livekit_out as M
    monkeypatch.setattr(M, "is_connected", lambda: True)
    assert P._livekit_online()
    P.suppress_livekit(True)
    try:
        assert not P._livekit_online()
    finally:
        P.suppress_livekit(False)
    assert P._livekit_online()
