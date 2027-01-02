#!/usr/bin/env python3
"""回复语音的暂停 / 继续 / 跳过 / 用户回来了 —— Chris 2026-12-14 22:49 拍板的规则。

起因（22:45）：「如果前面的音频是暂停状态，这时候有新的直播流来了，那不得播吗？你咋不播呢？
你现在是等着收它推过来的音频文件，存起来……等着我自己去点。」—— 他暂停着又发了新消息，
新回复一直排在停着的那段后面不出声（5e0534c 让暂停「接着等」，但没给新消息开口子）。

22:49 定的规则（这份测试一条一条钉）：
  ① 暂停 ＝ 整个队列一起停：当前段、后面排着的、暂停期间新到的回复都不出声（合成和推 App 照常）。
     两段之间按的暂停：下一段装好先停在 0 秒。
  ② 继续 ＝ 从停住的位置接着放，队列按顺序往下（新到的排在后面）。
  ③ 跳过本段 ＝ 这段结束、下一段立刻开播；暂停着按 ＝ 跳过＋继续。
  ④ 用户发了新消息（打字 / 按住说话 / 点选项）而暂停着 ＝ 人回来了：停着的和之前排着的段不再播
     （App 上照样能重播），新回复立刻播。不暂停时什么都不做（打字不打断正在念的）。

用的是**真的** `UnifiedPlayer`（帧间隔调小，10 秒音频 2 秒播完）＋ 真的 consumer / `_play_job` /
`wait_playout`，只把合成、出口、发给 App 的数据包换成假的 —— 暂停 / 让路是这几层之间的配合，
单测哪一层都抓不到 22:45 那个毛病。
"""
from _src import source_of  # noqa: E402
import asyncio
import os
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402
from closecrab.playback import speak_queue  # noqa: E402

SEC = 48000 * 2 * 2          # 48 kHz 立体声 s16 每秒字节数
FRAME_S = 0.004              # 真实 20 ms 一帧 → 4 ms：音频 5 倍速播


@pytest.fixture
def rig(monkeypatch, tmp_path):
    from closecrab.playback import replay_buf
    from closecrab.playback import speak_queue
    from closecrab.app import playsync
    from closecrab.app import reply_audio
    from closecrab.livekit import identity as lk_identity
    from closecrab.livekit import room as lk_room
    from closecrab.playback import output as P
    from closecrab.playback.player import Sink, UnifiedPlayer

    ev = []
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

    secs = {}            # fid → 音频秒数（默认 3 秒）

    slow = {}            # fid → (块数, 每块间隔秒)：模拟还在合成

    async def fake_tts(text, backend=""):
        if text in slow:
            n, gap = slow[text]
            for _ in range(n):
                await asyncio.sleep(gap)
                yield b"\x01" * SEC
            return
        await asyncio.sleep(0.01)
        yield b"\x01" * int(secs.get(text, 3) * SEC)
    monkeypatch.setattr(speak_queue, "_tts_pcm_stream", fake_tts)
    monkeypatch.setattr(speak_queue, "_synth_job_stream", lambda job: fake_tts(job.text))

    monkeypatch.setattr(playsync, "publish_reply_turn",
                        lambda fid, seq, mode, paused=False: ev.append(
                            ("turn", fid, mode) + (("paused",) if paused else ())))
    monkeypatch.setattr(playsync, "publish_reply_stop", lambda seq: ev.append(("stop_app",)))
    monkeypatch.setattr(reply_audio, "publish_reply_audio_pcm",
                        lambda fid, pcm, seq, **kw: ev.append(("push", fid)) or True)
    monkeypatch.setattr(lk_room, "is_connected", lambda: True)
    ready = set()
    monkeypatch.setattr(playsync, "local_ready", lambda fid: fid in ready)
    monkeypatch.setattr(playsync, "mark_local_paused", lambda fid: ev.append(("mark_paused", fid)))

    yield types.SimpleNamespace(M=playsync, ID=lk_identity, P=P, player=player, ev=ev, secs=secs, ready=ready, slow=slow)
    player.close()


class Run:
    """在一个 loop 里起 consumer，提供「说一段」「等到某个状态」。"""

    def __init__(self, rig, start=True):
        self.r = rig
        self.autostart = start
        self.task = None

    async def __aenter__(self):
        speak_queue._speak_queue = asyncio.Queue()
        if self.autostart:
            self.start()
        return self

    def start(self):
        """App 本地播要「轮到时已合成完」：先 say、等推完再 start。"""
        self.task = asyncio.create_task(speak_queue._speak_consumer())

    async def __aexit__(self, *exc):
        # consumer 自己会吞掉 `_do_speak` 里的一次 CancelledError（barge-in 语义）接着转 —— 多取消几次
        for _ in range(100):
            if self.task is None or self.task.done():
                break
            self.task.cancel()
            await asyncio.sleep(0.01)
        speak_queue._speak_queue = None

    async def say(self, fid, secs=3):
        self.r.secs[fid] = secs
        await speak_queue._enqueue_speak(fid, fid)      # 文字就用 fid，假合成按它查时长

    def now(self):
        """(播放器里的 fid, 在不在放, 是不是暂停)。"""
        p = self.r.player
        pr = p.progress()
        return (pr[3] if pr else "", bool(pr and pr[2]), p.is_paused)

    async def until(self, cond, timeout=5.0, what=""):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if cond():
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"等不到：{what}；此刻 {self.now()}，事件 {self.r.ev}")

    def begun(self):
        return [e[1] for e in self.r.ev if e[0] == "turn" and e[2] in ("live", "local")]


def run(coro):
    return asyncio.run(coro)


# ── ① 暂停 ＝ 整个队列一起停 ─────────────────────────────────────────────

def test_pause_freezes_whole_queue_including_new_replies(rig):
    """暂停着：停着的不动，暂停前排着的、暂停期间新到的都不出声；新到的照样合成、推给 App。"""
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=10)
            await R.say("B")                       # 暂停前就排着
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.2)
            assert rig.P.pause() is True
            await R.say("C")                       # 暂停期间新到的回复
            await R.until(lambda: ("push", "C") in rig.ev, what="C 合成完推给 App")
            pos0 = rig.player.progress()[0]
            await asyncio.sleep(1.0)
            return pos0, rig.player.progress()[0], R.now(), R.begun()
    pos0, pos1, now, begun = run(go())
    assert now == ("A", True, True), "A 一直停着"
    assert pos1 == pos0, "位置不动"
    assert begun == ["A"], "B（暂停前排着）、C（暂停中新到）都没开播 —— 暂停 ＝ 整个队列停"


def test_pause_between_segments_holds_next_at_zero(rig):
    """两段之间按的暂停（播放器里没在放）：下一段装好先停在 0 秒，App 那边收到 paused。"""
    from closecrab.playback import playstate

    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=1)
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            # 播放器放完到服务端状态翻成空闲之间有 ≤0.1 秒（`wait_playout` 的轮询间隔），要等状态也空闲才算「两段之间」
            await R.until(lambda: not R.now()[1] and playstate.STATE.current()[1] == playstate.IDLE, what="A 播完")
            assert rig.P.pause() is False          # 播放器里没东西可停 → 记「下一段先停住」
            assert speak_queue.hint_allowed()[0] is False, "暂停着：中间提示也不出声"
            await R.say("B")
            await R.until(lambda: R.now()[0] == "B", what="B 轮到")
            await asyncio.sleep(0.3)
            return R.now(), rig.player.progress()[0], list(rig.ev)
    now, pos, ev = run(go())
    assert now == ("B", True, True), "B 装好停着"
    assert pos == 0.0, "停在开头"
    assert ("turn", "B", "live", "paused") in ev


def test_pause_between_segments_local_turn_marks_apps_paused(rig):
    rig.ready.add("B")

    async def go():
        async with Run(rig, start=False) as R:
            rig.P.pause()
            await R.say("B")
            await R.until(lambda: ("push", "B") in rig.ev, what="B 合成完推给 App")
            R.start()
            await R.until(lambda: ("turn", "B", "local", "paused") in rig.ev, what="B 本地轮到、先停住")
            await asyncio.sleep(0.05)
            return list(rig.ev)
    ev = run(go())
    assert ("mark_paused", "B") in ev, "App 本地播的段停着：服务端那边也记成停着，不算超时"


# ── ② 继续 ＝ 从停住的位置接着放，队列按顺序往下 ─────────────────────────────

def test_resume_continues_from_position_then_queue_in_order(rig):
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=4)
            await R.say("B", secs=1)
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.2)
            rig.P.pause()
            await R.say("C", secs=1)
            await asyncio.sleep(0.3)
            pos_paused = rig.player.progress()[0]
            rig.P.resume()
            await R.until(lambda: R.now()[0] == "A" and rig.player.progress()[0] > pos_paused,
                          what="A 接着放")
            resumed_from = pos_paused
            await R.until(lambda: R.begun() == ["A", "B", "C"], timeout=8, what="B、C 依次播")
            return resumed_from, R.begun()
    resumed_from, begun = run(go())
    assert resumed_from > 0.5, "从停住的地方接着放，不是从头"
    assert begun == ["A", "B", "C"], "暂停前排着的 B 先、暂停中新到的 C 后"


# ── ③ 跳过本段 ──────────────────────────────────────────────────────────

def test_skip_playing_segment_starts_next(rig):
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=10)
            await R.say("B")
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.2)
            assert speak_queue.request_skip("") is True
            t0 = time.monotonic()
            await R.until(lambda: R.now()[:2] == ("B", True), what="B 开播")
            return time.monotonic() - t0, R.now()
    dt, now = run(go())
    assert dt < 1.0, "跳过以后下一段立刻开播"
    assert now == ("B", True, False)
    assert ("turn", "A", "skip") in rig.ev, "告诉 App 这段不播了（别的设备上停着的那份也停掉）"


def test_skip_while_paused_means_skip_and_continue(rig):
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=10)
            await R.say("B")
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.2)
            rig.P.pause()
            await asyncio.sleep(0.2)
            speak_queue.request_skip("A")
            await R.until(lambda: R.now()[0] == "B", what="B 轮到")
            await asyncio.sleep(0.2)
            return R.now()
    assert run(go()) == ("B", True, False), "暂停着按跳过 ＝ 跳到下一段并开始播（不是停在下一段）"


def test_skip_while_held_between_segments_lets_next_play(rig):
    async def go():
        async with Run(rig) as R:
            rig.P.pause()                              # 两段之间暂停
            assert speak_queue.request_skip("") is False     # 没有当前段可跳……
            await R.say("B")                           # ……但「先停住」已经取消
            await R.until(lambda: R.now()[0] == "B", what="B 轮到")
            await asyncio.sleep(0.2)
            return R.now()
    assert run(go()) == ("B", True, False)


def test_skip_while_still_synthesizing_does_not_wait_for_synthesis(rig):
    """跳过一段还在合成的直播段：下一段立刻开播，不等这段合成完。"""
    rig.slow["A"] = (40, 0.1)                      # 4 秒才合成完

    async def go():
        async with Run(rig) as R:
            await R.say("A")
            await R.say("B")
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.3)
            t0 = time.monotonic()
            speak_queue.request_skip("A")
            await R.until(lambda: R.now()[:2] == ("B", True), what="B 开播")
            return time.monotonic() - t0
    assert run(go()) < 1.0


def test_resume_cancels_hold_between_segments(rig):
    async def go():
        async with Run(rig) as R:
            rig.P.pause()
            rig.P.resume()                             # 改主意了
            await R.say("B")
            await R.until(lambda: R.now()[0] == "B", what="B 轮到")
            await asyncio.sleep(0.2)
            return R.now(), list(rig.ev)
    now, ev = run(go())
    assert now == ("B", True, False)
    assert ("turn", "B", "live") in ev


def test_user_message_stops_paused_replay_of_old_segment(rig):
    """播放器停着的是重播的旧段（不是队列里的当前段）：用户发新消息也算回来了，停掉它，新回复不被它挡。"""
    p = rig.player
    assert p.begin_live("OLD")
    p.feed(b"\x01" * (5 * SEC))
    p.end_live()
    p.pause()
    assert speak_queue.user_returned("test") is True
    assert not p.is_busy(), "停着的旧段停掉"


def test_skipped_segment_is_replayable_from_buffer(rig, tmp_path):
    """跳过的段：落盘文件等合成完补齐（服务端重播用；App 那边本来就有整段）。"""
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=10)
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            speak_queue.request_skip("A")
            await R.until(lambda: not R.now()[1], what="A 停掉")
            await asyncio.sleep(0.2)
    run(go())
    assert (tmp_path / "A.pcm").stat().st_size == 10 * SEC


# ── ③′ 最后一段也能跳（Chris 12-21 13:49）────────────────────────────────
# 「下一个的那个按钮，如果是最后一个，现在是灰掉的。你应该哪一条都可以点，最后一条就等于直接播完，
#  直接让它结束播放。」—— 后面没段时跳过 ＝ 这段结束、状态回空闲，不重播、不跳到别处、不报错。

def _last_skip(rig, monkeypatch, *, paused: bool, local: bool):
    from closecrab.playback import playstate
    if local:
        rig.ready.add("A")
        monkeypatch.setattr(rig.ID, "_current_apps", lambda: ["app1"])
        rig.M.forget_reply_acks()

    async def go():
        async with Run(rig, start=not local) as R:
            await R.say("A", secs=10)
            if local:
                await R.until(lambda: ("push", "A") in rig.ev, what="A 合成完推给 App")
                R.start()
                await R.until(lambda: ("turn", "A", "local") in rig.ev, what="A 轮到、App 本地播")
            else:
                await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await R.until(lambda: playstate.STATE.snapshot().get("fid") == "A", what="状态换成 A")
            await asyncio.sleep(0.2)
            if paused:
                if local:
                    rig.M.note_local_pause("A", "app1", True)
                    playstate.STATE.pause()
                else:
                    rig.P.pause()
                await asyncio.sleep(0.2)
            ver0 = playstate.STATE.snapshot()["ver"]
            assert speak_queue.pending_reply_count() == 0, "后面没段"
            assert speak_queue.request_skip("A") is True, "最后一段也能跳，不报错"
            t0 = time.monotonic()
            await R.until(lambda: playstate.STATE.snapshot()["st"] == playstate.IDLE
                          and speak_queue._current_reply_fid == "", what="状态回空闲")
            dt = time.monotonic() - t0
            await asyncio.sleep(0.3)
            snap = playstate.STATE.snapshot()
            return dt, R.now(), snap, ver0, R.begun()
    try:
        dt, now, snap, ver0, begun = run(go())
    finally:
        rig.M.forget_reply_acks()
    assert dt < 1.0, "立刻结束，不等这段播完"
    assert not now[1], "播放器不再放（停着的也停掉）"
    assert snap["st"] == "idle" and snap["ver"] > ver0, "状态回空闲、版本号涨了（照常推给各端）"
    assert begun == ["A"], "不重播、不跳到别处"
    assert ("turn", "A", "skip") in rig.ev, "告诉 App 这段不播了（别的设备上那份也停）"
    assert "A" not in speak_queue._skip_fids, "跳过标记收干净，以后能重播"


def test_skip_last_segment_while_playing_ends_playback(rig, monkeypatch):
    _last_skip(rig, monkeypatch, paused=False, local=False)


def test_skip_last_segment_while_paused_ends_playback(rig, monkeypatch):
    _last_skip(rig, monkeypatch, paused=True, local=False)


def test_skip_last_local_segment_while_playing_ends_playback(rig, monkeypatch):
    _last_skip(rig, monkeypatch, paused=False, local=True)


def test_skip_last_local_segment_while_paused_ends_playback(rig, monkeypatch):
    _last_skip(rig, monkeypatch, paused=True, local=True)


def test_skip_last_segment_then_new_reply_plays_normally(rig):
    """最后一段跳掉以后，之后来的回复照常开播（不留「先停住」之类的残留）。"""
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=10)
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            rig.P.pause()
            await asyncio.sleep(0.1)
            assert speak_queue.request_skip("") is True
            await R.until(lambda: not R.now()[1], what="A 停掉")
            await R.say("B")
            await R.until(lambda: R.now()[0] == "B", what="B 轮到")
            await asyncio.sleep(0.2)
            return R.now()
    assert run(go()) == ("B", True, False)


# ── ④ 用户发了新消息 ─────────────────────────────────────────────────────

def test_new_reply_during_pause_silent_then_user_message_unpauses(rig):
    """22:45 那条投诉，按 12-22 的规则：手动暂停 → 新回复到了（不出声）→ 用户又发了一条 → 停着的 A 搁置
    （让路、位置留着），队列接着往下：之前排着的 B 照常放（不丢），对新消息的回答 D 接着放。不再给 App 发「全停」。"""
    from closecrab.playback import playstate
    playstate.STATE.reset()

    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=10)
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.2)
            rig.P.pause()
            pos_paused = rig.player.progress()[0]
            await R.say("B", secs=1)                       # 暂停中新到：不出声
            await R.until(lambda: ("push", "B") in rig.ev, what="B 推给 App")
            await asyncio.sleep(0.3)
            silent = R.begun() == ["A"]
            assert speak_queue.user_returned("test") is True     # 用户发了新消息
            await R.say("D", secs=2)                       # 对新消息的回答
            await R.until(lambda: R.begun() == ["A", "B", "D"], timeout=6, what="B、D 依次开播")
            await asyncio.sleep(0.1)
            return silent, pos_paused, list(rig.ev), playstate.STATE.snapshot()
    silent, pos_paused, ev, snap = run(go())
    assert silent, "暂停期间新到的回复不出声"
    assert ("turn", "A", "skip") in ev, "A 让路：App 那边停掉它"
    assert ("turn", "B", "skip") not in ev, "排着的旧段不丢"
    assert ("stop_app",) not in ev, "不再让 App 丢掉排着的"
    assert abs(snap["shelved"]["A"] - pos_paused) < 0.2, "A 搁置在停的位置"


def test_user_message_while_not_paused_changes_nothing(rig):
    """反例：没暂停时打字 —— 不打断正在念的，后面的照常排着播（09-17 的规矩）。"""
    async def go():
        async with Run(rig) as R:
            await R.say("A", secs=2)
            await R.say("B", secs=1)
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            changed = speak_queue.user_returned("test")
            await R.until(lambda: R.begun() == ["A", "B"], timeout=6, what="A、B 依次播完")
            return changed, list(rig.ev)
    changed, ev = run(go())
    assert changed is False
    assert not any(e[0] == "turn" and e[2] == "skip" for e in ev)
    assert ("stop_app",) not in ev


def test_user_message_while_held_between_segments(rig):
    async def go():
        async with Run(rig) as R:
            rig.P.pause()                                   # 两段之间暂停
            assert speak_queue.is_paused_for_user()
            assert speak_queue.user_returned("test") is True
            await R.say("D")
            await R.until(lambda: R.now()[0] == "D", what="D 轮到")
            await asyncio.sleep(0.2)
            return R.now()
    assert run(go()) == ("D", True, False), "人回来了：下一段不再先停住"


def test_user_message_while_app_paused_local_segment(rig, monkeypatch):
    """App 本地播的段被 App 停着（服务端播放器不经手，没记来源 ＝ 手动）：用户发新消息 → 这段搁置，后面的照常播。"""
    from closecrab.playback import playstate
    playstate.STATE.reset()
    rig.ready.add("A")
    M = rig.M
    monkeypatch.setattr(rig.ID, "_current_apps", lambda: ["app1"])
    monkeypatch.setattr(M, "forget_reply_acks", M.forget_reply_acks)
    M.forget_reply_acks()

    async def go():
        async with Run(rig, start=False) as R:
            await R.say("A", secs=3)
            await R.until(lambda: ("push", "A") in rig.ev, what="A 合成完推给 App")
            R.start()
            await R.until(lambda: ("turn", "A", "local") in rig.ev, what="A 交给 App 本地播")
            M.note_local_pause("A", "app1", True)
            await asyncio.sleep(0.3)
            await R.say("B")
            await asyncio.sleep(0.3)
            silent = R.begun() == ["A"]
            assert speak_queue.user_returned("test") is True
            await R.say("D")
            await R.until(lambda: R.now()[:2] == ("B", True), what="B 开播")
            return silent, list(rig.ev), playstate.STATE.snapshot()
    try:
        silent, ev, snap = run(go())
    finally:
        M.forget_reply_acks()
    assert silent, "App 停着本地段：后面的不出声"
    assert ("turn", "A", "skip") in ev and ("turn", "B", "live") in ev
    assert "A" in snap["shelved"]


def test_counts_as_user_return():
    from closecrab.bot.voice_client import counts_as_user_return as f
    assert f("帮我看看这个文件")
    assert f("[channel: voice]\n[当前时间: 2026-12-14 22:45]\n[from: CloseCrab App · 按住说话]\n这个播放坏了")
    # 播放口令本身就是在控制播放；单独的急停词是急停任务 —— 都不算「人回来了」
    assert not f("继续")
    assert not f("[channel: voice]\n[当前时间: x]\n[from: CloseCrab App · 按住说话]\n继续播放")
    assert not f("暂停")
    assert not f("停")
    assert not f("   ")


def test_user_message_hooks_are_wired():
    """两个入口都要调：飞书（含 App 注入、inbox 真人、点选项）在交互回复拦截之前；副通道在 BotCore。"""
    src = source_of("closecrab.channels.host")
    i_hook = src.find("get_client().user_message(raw_content")
    i_pending = src.find("# 交互式工具回复拦截")
    assert 0 < i_hook < i_pending, "点选项（交互式回复）也算人回来了：钩子要在拦截之前"
    core = source_of("closecrab.bot")  # BotCore 拆成 mixin，整个包一起查
    assert "user_message(msg.content" in core


def test_user_message_calls_user_returned_since_1222(monkeypatch):
    """12-22：user_message 又接回 user_returned（由它按暂停来源决定搁置 / 不动）；口令和「停」不算。"""
    import sys, types
    from closecrab.bot import voice_client as bvc
    called = []
    fake = types.SimpleNamespace(user_returned=lambda src="": called.append(src) or True)
    monkeypatch.setitem(sys.modules, bvc._SPEAK_QUEUE_MOD, fake)
    assert bvc.get_client().user_message("你好，接着说", "livekit:test") is True
    assert called == ["livekit:test"]
    assert bvc.get_client().user_message("继续", "livekit:test") is False
    assert bvc.get_client().user_message("停", "livekit:test") is False
    assert called == ["livekit:test"]
