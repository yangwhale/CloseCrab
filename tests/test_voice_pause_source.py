#!/usr/bin/env python3
"""两种暂停分开（Chris 2026-12-22 14:08–14:12）。

问题：用户手动按了暂停（App 按钮 / 耳机 / 锁屏 / 飞书卡片 / 口令），之后再发语音或文字，bot 的新回复排在停着的那段
后面一直不播（12-20 起「新消息什么都不动」）。

规则（这份测试一条一条钉）：
  ① 按住说话造成的自动暂停（App `CCPTTPause` 发 `cc.playback.pause {reason:"ptt"}`）：来新消息什么都不动，
     松手照常继续，放完再放新回复 —— 12-20 那个场景（连着按，上一条的转写落在下一次按住的暂停里）不能回来。
  ② 手动暂停（其余一切入口，老 App 也算）：来新用户消息 → 停着的那段「搁置」：退出暂停、不挡队列，新回复正常播；
     音频和位置都留着，点它的继续（`resume {fid}`）从原位置接着放，也能重播从头；新回复放完不自动回去。
  ③ 播放口令、单独一个「停」不算新消息。
  ④ 两段之间的 hold：手动的遇到新消息取消，ptt 的不动。
  ⑤ 多端：以最后一次暂停的来源为准（ptt 停着时别的设备按了暂停 → 手动；松手的 ptt 继续不再生效）。

用的是 `test_voice_pause_queue` 那套真的播放器 ＋ consumer ＋ `_play_job`，入口走真的 `BotVoiceClient.rpc` /
`user_message`（跟 App RPC、飞书、口令同一个执行入口）。
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from test_voice_pause_queue import Run, rig, run  # noqa: E402,F401  rig 是 fixture
from closecrab.playback import replay_buf  # noqa: E402
from closecrab.playback import speak_queue  # noqa: E402
from closecrab.playback import synth  # noqa: E402
from closecrab.speech import cloud_tts  # noqa: E402

PTT = {"reason": "ptt"}
MSG = "[channel: voice]\n[from: CloseCrab App · 按住说话]\n那换个话题，帮我看看日历"


@pytest.fixture
def S(rig, monkeypatch):  # noqa: N802
    from closecrab.bot import voice_client as bvc
    from closecrab.playback import playstate
    playstate.STATE.reset()
    monkeypatch.setattr(speak_queue, "_voice_loop", None)
    rig.vc = bvc.BotVoiceClient("test")
    rig.st = playstate.STATE
    rig.ps = playstate
    yield rig
    playstate.STATE.reset()


async def _start(R, S, fid="A", secs=10):
    speak_queue._voice_loop = asyncio.get_running_loop()        # 重播 / 继续搁置段走队列要它
    await R.say(fid, secs=secs)
    await R.until(lambda: R.now()[:2] == (fid, True), what=f"{fid} 开播")
    await asyncio.sleep(0.25)


# ── ② 手动暂停 ＋ 新消息 → 搁置，新回复开播；搁置段能从原位置继续 ─────────────────────

def test_manual_pause_then_message_shelves_and_new_reply_plays(S):
    async def go():
        async with Run(S) as R:
            await _start(R, S)
            assert S.vc.rpc("pause", {"fid": "A"}, who="mac") is True
            assert S.st.pause_kind() == "manual"
            pos_paused = S.st.position()
            assert S.vc.user_message(MSG, "livekit:test") is True
            await R.say("D", secs=3)
            await R.until(lambda: R.now()[:2] == ("D", True), what="D（新回复）开播，不停着")
            snap = S.st.snapshot()
            return pos_paused, snap, list(S.ev)
    pos_paused, snap, ev = run(go())
    assert snap["fid"] == "D" and snap["st"] == "playing" and not snap["hold"]
    assert abs(snap["shelved"]["A"] - pos_paused) < 0.2, "A 搁置在停的位置"
    assert pos_paused > 0.5
    assert ("turn", "A", "skip") in ev, "A 让路"
    assert ("stop_app",) not in ev, "不让 App 丢排着的段"


def test_shelved_segment_resumes_from_position_and_is_not_auto_resumed(S):
    async def go():
        async with Run(S) as R:
            await _start(R, S)
            S.vc.rpc("pause", {})
            pos_paused = S.st.position()
            S.vc.user_message(MSG, "livekit:test")
            await R.say("D", secs=1)
            await R.until(lambda: R.begun()[-1:] == ["D"], what="D 开播")
            await R.until(lambda: S.st.snapshot()["st"] == "idle", timeout=6, what="D 放完")
            await asyncio.sleep(0.3)
            auto = R.now()[1]                                 # 放完不自动回去接着放 A
            # 气泡上点 A 的播放 ＝ App 发 resume {fid:A}（同飞书卡片 / 口令的换算）
            cmd = S.ps.command_for("resume", "A", S.st.snapshot())
            assert cmd == ("resume", {"fid": "A"})
            assert S.vc.rpc(*cmd, who="iphone") is True
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 接着放")
            await asyncio.sleep(0.05)
            ppos = S.player.progress()[0]
            snap = S.st.snapshot()
            return pos_paused, auto, ppos, snap
    pos_paused, auto, ppos, snap = run(go())
    assert not auto, "新回复放完不自动回去接着放搁置的段"
    assert snap["fid"] == "A" and snap["st"] == "playing"
    assert snap["pos"] >= pos_paused - 0.05, "状态从停的位置起"
    assert pos_paused - 0.1 <= ppos <= pos_paused + 1.0, "播放器也从停的位置放，不是从头"
    assert "A" not in snap["shelved"], "又放起来了：不再是搁置"


def test_shelved_segment_replay_starts_from_zero(S):
    async def go():
        async with Run(S) as R:
            await _start(R, S)
            S.vc.rpc("pause", {})
            S.vc.user_message(MSG, "livekit:test")
            await R.until(lambda: S.st.snapshot()["st"] == "idle" and speak_queue._current_reply_fid == "",
                          what="A 让路")
            assert S.vc.rpc("replay", {"fid": "A"}) is True
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 重播")
            await asyncio.sleep(0.02)
            return S.player.progress()[0], S.st.snapshot()
    ppos, snap = run(go())
    assert ppos < 0.6, "重播 ＝ 从头"
    assert "A" not in snap["shelved"]


# ── ① 按住说话自动暂停 ＋ 新消息 → 不动；松手继续旧段，放完再放新回复 ───────────────────

def test_ptt_pause_then_message_changes_nothing(S):
    async def go():
        async with Run(S) as R:
            await _start(R, S, secs=4)
            assert S.vc.rpc("pause", PTT) is True
            assert S.st.pause_kind() == "ptt"
            ver = S.st.snapshot()["ver"]
            assert S.vc.user_message(MSG, "livekit:test") is False
            await R.say("D", secs=1)
            await asyncio.sleep(0.4)
            snap = S.st.snapshot()
            silent = R.begun() == ["A"]
            assert S.vc.rpc("resume", PTT) is True                 # 松手
            await R.until(lambda: R.begun() == ["A", "D"], timeout=6, what="A 放完再放 D")
            return ver, snap, silent, list(S.ev)
    ver, snap, silent, ev = run(go())
    assert snap["fid"] == "A" and snap["st"] == "paused", "A 还停着"
    assert not snap["shelved"]
    assert silent, "新回复排在后面"
    assert ("turn", "A", "skip") not in ev


def test_ptt_back_to_back_presses_regression_1220(S):
    """12-20 那个场景：连着按两次按住说话，第一条的转写正好落在第二次按住造成的暂停里 —— 停着的段不能被扔掉，
    松手的「继续」要有段可放。"""
    async def go():
        async with Run(S) as R:
            await _start(R, S, secs=4)
            S.vc.rpc("pause", PTT)                          # 第一次按下
            await asyncio.sleep(0.1)
            S.vc.rpc("resume", PTT)                         # 松手
            await asyncio.sleep(0.1)
            S.vc.rpc("pause", PTT)                          # 第二次按下
            pos = S.st.position()
            changed = S.vc.user_message(MSG, "livekit:test")  # 第一条的转写到了
            await R.say("D", secs=1)                        # 对第一条的回答
            await asyncio.sleep(0.2)
            assert S.vc.rpc("resume", PTT) is True          # 第二次松手：有段可放
            await R.until(lambda: R.now()[0] == "A" and R.now()[1] and not R.now()[2], what="A 接着放")
            after = S.player.progress()[0]
            await R.until(lambda: R.begun() == ["A", "D"], timeout=6, what="A 放完再放 D")
            return changed, pos, after, list(S.ev)
    changed, pos, after, ev = run(go())
    assert changed is False
    assert after >= pos - 0.05, "从停的位置接着放"
    assert ("turn", "A", "skip") not in ev


# ── ③ 口令 / 「停」不算 ─────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["继续", "暂停", "停", "[channel: voice]\n[from: CloseCrab App · 按住说话]\n继续播放"])
def test_playback_commands_and_stop_word_do_not_shelve(S, text):
    async def go():
        async with Run(S) as R:
            await _start(R, S, secs=4)
            S.vc.rpc("pause", {})
            changed = S.vc.user_message(text, "livekit:test")
            await asyncio.sleep(0.2)
            return changed, S.st.snapshot()
    changed, snap = run(go())
    assert changed is False
    assert snap["fid"] == "A" and snap["st"] == "paused" and not snap["shelved"]


# ── ④ 两段之间的 hold ────────────────────────────────────────────────────

def test_manual_hold_cancelled_by_message(S):
    async def go():
        async with Run(S) as R:
            S.vc.rpc("pause", {})                           # 两段之间：下一段先停住
            assert S.st.snapshot()["hold"] and S.st.pause_kind() == "manual"
            assert S.vc.user_message(MSG, "livekit:test") is True
            await R.say("D", secs=2)
            await R.until(lambda: R.now()[0] == "D", what="D 轮到")
            await asyncio.sleep(0.2)
            return R.now()
    assert run(go()) == ("D", True, False), "手动 hold 取消，新回复正常播"


def test_ptt_hold_not_touched_by_message(S):
    async def go():
        async with Run(S) as R:
            S.vc.rpc("pause", PTT)
            assert S.st.pause_kind() == "ptt"
            assert S.vc.user_message(MSG, "livekit:test") is False
            await R.say("D", secs=2)
            await R.until(lambda: R.now()[0] == "D", what="D 轮到")
            await asyncio.sleep(0.2)
            held = R.now()
            kind = S.st.pause_kind()
            S.vc.rpc("resume", PTT)                         # 松手
            await asyncio.sleep(0.2)
            return held, kind, R.now()
    held, kind, after = run(go())
    assert held == ("D", True, True), "ptt hold 不动：D 装好先停住"
    assert kind == "ptt", "hold 落到 D 上以后来源还是 ptt"
    assert after == ("D", True, False), "松手接着放"


# ── ⑤ 多端：以最后一次暂停的来源为准 ─────────────────────────────────────────

def test_other_device_manual_pause_overrides_ptt(S):
    async def go():
        async with Run(S) as R:
            await _start(R, S, secs=4)
            S.vc.rpc("pause", PTT, who="iphone")            # iPhone 按住说话
            S.vc.rpc("pause", {"fid": "A"}, who="mac")      # Mac 按了暂停
            kind = S.st.pause_kind()
            refused = S.vc.rpc("resume", PTT, who="iphone")  # iPhone 松手：不该把 Mac 的暂停顶掉
            await asyncio.sleep(0.2)
            still = S.st.snapshot()["st"]
            shelved = S.vc.user_message(MSG, "livekit:test")
            return kind, refused, still, shelved, S.st.snapshot()
    kind, refused, still, shelved, snap = run(go())
    assert kind == "manual"
    assert refused is False and still == "paused", "松手的 ptt 继续不生效"
    assert shelved is True and "A" in snap["shelved"], "手动暂停 ＋ 新消息 → 搁置"


def test_ptt_pause_does_not_downgrade_manual(S):
    async def go():
        async with Run(S) as R:
            await _start(R, S, secs=4)
            S.vc.rpc("pause", {})                           # 手动停着
            S.vc.rpc("pause", PTT)                          # 再按住说话（已经停着）
            return S.st.pause_kind()
    assert run(go()) == "manual"


# ── ⑥ 真机 12-22 16:08：开场白念着时点搁置的气泡 ─────────────────────────────────

def _hint(S, monkeypatch, secs):
    async def tts(text):
        for _ in range(secs):
            await asyncio.sleep(0.01)
            yield b"\x01" * 48000 * 4
    monkeypatch.setattr(synth, "_gemini_tts_stream", tts)
    monkeypatch.setattr(cloud_tts, "_resolve_tts_backend", lambda b="": "gemini")


async def _shelve_then_opener(R, S):
    await _start(R, S)
    S.vc.rpc("pause", {})
    pos = S.st.position()
    S.vc.user_message(MSG, "livekit:test")
    await R.until(lambda: speak_queue._current_reply_fid == "", what="A 让路")
    await speak_queue._enqueue_speak("[thinking] 我先看看", "")          # 开场白：没有 fid
    await R.until(lambda: speak_queue._current_speak_task is not None and S.player.is_busy(), what="开场白在念")
    await asyncio.sleep(0.1)
    return pos


def test_opener_yields_to_shelved_resume(S, monkeypatch):
    """开场白念着时点继续：马上放，不等它念完（真机等了 6 秒）。"""
    _hint(S, monkeypatch, 60)

    async def go():
        async with Run(S) as R:
            pos = await _shelve_then_opener(R, S)
            t0 = asyncio.get_running_loop().time()
            assert S.vc.rpc("resume", {"fid": "A"}) is True
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 接着放")
            took = asyncio.get_running_loop().time() - t0
            return pos, took, S.st.snapshot()
    pos, took, snap = run(go())
    assert took < 0.6, f"等了 {took:.1f}s"
    assert snap["fid"] == "A" and snap["pos"] >= pos - 0.05


def test_replay_after_resume_while_queued_starts_from_zero(S, monkeypatch):
    """点了继续还没轮到，又点重播：以最后一次为准，从头放。"""
    _hint(S, monkeypatch, 60)

    async def go():
        async with Run(S) as R:
            await _shelve_then_opener(R, S)
            S.vc.rpc("resume", {"fid": "A"})
            await asyncio.sleep(0)                          # 只让它排进队列，还没轮到
            S.vc.rpc("replay", {"fid": "A"})
            await R.until(lambda: S.st.snapshot()["fid"] == "A" and S.st.snapshot()["st"] == "playing", what="A 开播")
            return S.st.snapshot()["pos"]
    assert run(go()) == 0


def test_next_opener_not_affected_by_old_yield(S, monkeypatch):
    """让过一次路以后，后面的开场白照常念完。"""
    _hint(S, monkeypatch, 60)

    async def go():
        async with Run(S) as R:
            await _shelve_then_opener(R, S)
            S.vc.rpc("resume", {"fid": "A"})
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 接着放")
            S.vc.rpc("skip", {})
            await R.until(lambda: S.st.snapshot()["st"] == "idle" and speak_queue._current_speak_task is None, what="A 跳过")
            await speak_queue._enqueue_speak("再来一句", "")
            await R.until(lambda: S.player.is_busy(), what="开场白在念")
            await asyncio.sleep(0.4)
            return S.player.is_busy()
    assert run(go()) is True


# ── ⑦ 真机 12-22 16:25：旧段还在合成（下一块迟迟不来）时搁置 ─────────────────────────

def test_shelve_while_waiting_for_next_chunk_does_not_block_new_reply(S):
    """旧段两块之间隔 3 秒：搁置后新回复马上开播，不等旧段的下一块（真机等了 13 秒）。"""
    async def go():
        async with Run(S) as R:
            speak_queue._voice_loop = asyncio.get_running_loop()
            S.slow["A"] = (3, 1.5)
            await R.say("A")
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await asyncio.sleep(0.1)
            S.vc.rpc("pause", {})
            S.vc.user_message(MSG, "livekit:test")
            t0 = asyncio.get_running_loop().time()
            await R.say("D", secs=1)
            await R.until(lambda: R.now()[:2] == ("D", True), what="D 开播")
            return asyncio.get_running_loop().time() - t0
    took = run(go())
    assert took < 0.6, f"等了 {took:.1f}s"


@pytest.mark.parametrize("how", ["resume", "replay"])
def test_shelved_before_synthesis_done_plays_to_the_end(S, how):
    """没合成完就搁置，再点继续 / 重播：边合成边放，放到最后，不在半截处当成放完。"""
    async def go():
        async with Run(S) as R:
            speak_queue._voice_loop = asyncio.get_running_loop()
            S.slow["A"] = (6, 0.25)                        # 共 6 秒音频
            await R.say("A")
            await R.until(lambda: R.now()[:2] == ("A", True), what="A 开播")
            await R.until(lambda: S.st.position() > 0.5, what="放了一会儿")
            S.vc.rpc("pause", {})
            pos = S.st.position()
            S.vc.user_message(MSG, "livekit:test")
            await R.until(lambda: speak_queue._current_reply_fid == "", what="A 让路")
            assert "A" in speak_queue._shelved_jobs, "这时还没合成完"
            S.vc.rpc(how, {"fid": "A"})
            await R.until(lambda: R.now()[:2] == ("A", True) and S.player.progress()[0] > 0, what="A 又放")
            first = S.player.progress()[0]
            far = 0.0                                      # 播放器读到过的最远处（测试里播放器比真实时间快，不看状态的钟）
            t0 = asyncio.get_running_loop().time()
            while S.st.snapshot()["st"] != "idle" and asyncio.get_running_loop().time() - t0 < 8:
                far = max(far, (S.player.progress() or (0,))[0])
                await asyncio.sleep(0.005)
            await asyncio.sleep(0.1)
            size = os.path.getsize(replay_buf._buf_path("A")) / 48000 / 4
            return pos, first, far, size, dict(speak_queue._shelved_jobs)
    pos, first, far, size, left = run(go())
    if how == "resume":
        assert pos - 0.1 <= first <= pos + 1.0, f"从停处接着放：停 {pos:.2f} 起 {first:.2f}"
    else:
        assert first < 0.7
    assert far > 5.7, f"放到最后才算完，实际 {far:.1f}/6s"
    assert abs(size - 6) < 0.01, f"重播缓存是整段：{size:.2f}s"
    assert not left


# ── 纯逻辑：意图换算 / 卡片 ────────────────────────────────────────────────

def test_command_for_shelved_and_ptt():
    from closecrab.playback.playstate import command_for, card_view
    snap = {"fid": "D", "st": "playing", "hold": False, "shelved": {"A": 23.4}, "pause_by": ""}
    assert command_for("resume", "A", snap) == ("resume", {"fid": "A"}), "搁置段的播放 ＝ 从原位置继续"
    assert command_for("replay", "A", snap) == ("replay", {"fid": "A"}), "重播照旧从头"
    assert command_for("resume", "B", snap) == ("replay", {"fid": "B"}), "别的旧段照旧从头"
    idle = dict(snap, st="idle", fid="A")
    assert command_for("toggle", None, idle) == ("resume", {"fid": "A"})
    ptt = {"fid": "A", "st": "paused", "hold": False, "shelved": {}, "pause_by": "ptt"}
    assert command_for("pause", None, ptt) == ("pause", {"fid": "A"}), "ptt 停着时明确按暂停 → 改成手动"
    assert command_for("pause", None, dict(ptt, pause_by="manual")) is None
    v = card_view("A", snap)
    assert v["note"] == "⏸ 停在 0:23" and not v["playing"]


def test_state_snapshot_fields():
    from closecrab.playback.playstate import PlayState
    t = [1000]
    s = PlayState(clock=lambda: t[0])
    s.start("A", 1, "live", 30.0)
    t[0] += 5000
    assert s.pause() and s.pause_kind() == "manual"
    assert s.note_pause("ptt") and s.snapshot()["pause_by"] == "ptt"
    assert s.shelve("A", s.position())
    snap = s.snapshot()
    assert snap["shelved"] == {"A": 5.0}
    s.start("D", 2, "live", 3.0)
    assert s.snapshot()["pause_by"] == "", "换段开播：来源清掉"
    assert s.snapshot()["shelved"] == {"A": 5.0}
    s.start("A", 3, "live", 30.0, pos=5.0)
    assert s.snapshot()["shelved"] == {}, "又轮到它：不再搁置"
