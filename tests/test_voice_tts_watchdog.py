#!/usr/bin/env python3
"""回复语音合成的看门狗 ＋ 断点兜底（2026-12-15，设计见 docs/voice-reply-pipeline.md）。

起因（Chris 12-15 08:42）：「最后这一段音频为什么只到『一模一样』就停了？后边那段哪去了？」
jarvis bot.log 00:37（UTC）：fid=1a27721e741 713 字，第 4/5 批 Gemini 返回 finish=OTHER（截断）→ 劈成
119c + 116c 串行重合成；劈开那批要两半都合成完才交音频，20 多秒没有新音频，旧看门狗（20 秒没新音频＝卡死）
把它判死，已出来的 35.2s 当成整段，后面 500 多字悄悄丢了。00:44 直播段 1a27727c598 同样被截（52.5s）。
其实那 20 多秒里 Gemini 一直在回字节：第 4 批后一半 00:37:48.8 已出首帧，看门狗 00:37:51.5 把它打断。

要钉住的：
  1. 进展（API 数据 / 劈开 / 重试）期间不算卡住：用**真的** `_gemini_tts_stream`（假 genai client）
     重放那次时间线（劈开重合成 25 秒没有新音频），前台、后台两种都得合成完整。
  2. 阈值分前台 / 后台：没人等时放宽到 3 倍。
  3. 真卡住：已合成的批照用，没念完的半批丢掉，断点记成「第几个字起」；轮到播时走直播流从断点补到最后一个字，
     补完把完整音频推 App；补不全**不推**（Chris 12-15 09:08），重播缓存里的半截也删掉。
  4. 缺字的段不提前推 App、不本地播；某批彻底合成不出来不再跳过它往下念。
"""
import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.playback import tts_pipeline as T  # noqa: E402
from test_voice_reply_pipeline import side  # noqa: E402,F401  （fixture）
from closecrab.playback import batching  # noqa: E402
from closecrab.playback import replay_buf  # noqa: E402
from closecrab.playback import speak_queue  # noqa: E402
from closecrab.playback import synth  # noqa: E402

SEC = T.BYTES_PER_SEC
#: 时间缩放：真实的 1 秒 ＝ 测试里的 0.01 秒。看门狗 20 秒 → 0.2 秒。
S = 0.01


def run(coro):
    return asyncio.run(coro)


# ── 假的 Gemini：按字数出音频，可以指定某批第一次截断 / 挂死 / 什么都不回 ─────────────────

#: 每个字出多少 24k 单声道字节（真实约 0.18 秒/字；这里取 240 字节＝5ms，够小）。
BPC = 240


class FakeGemini:
    """`client.aio.models.generate_content_stream` 的替身。

    - 每次调用：TTFB `ttfb` 秒后开始出块，每 `gap` 秒一块，总共按字数出音频（每块 `chunk_chars` 字）。
    - `truncate_once(marker)`：第一次遇到含 marker 的**多句**批，只出 1/3 就 finish=OTHER（12-15 那次的截断）。
    - `hang_once(marker)`：第一次遇到含 marker 的批，调 API 后一直不回（真卡住）。
    - `dead(marker)`：含 marker 的批永远 0 字节（Gemini 并批 / 换输入都不行，Cloud TTS 兜底也不行）。
    """

    def __init__(self, ttfb=0.6 * S, gap=0.5 * S, chunk_chars=10):
        self.ttfb, self.gap, self.chunk_chars = ttfb, gap, chunk_chars
        self.calls: list[str] = []
        self._trunc: set[str] = set()
        self._hang: set[str] = set()
        self._dead: set[str] = set()
        self.aio = types.SimpleNamespace(models=types.SimpleNamespace(
            generate_content_stream=self.generate_content_stream))

    def truncate_once(self, m):
        self._trunc.add(m)

    def hang_once(self, m):
        self._hang.add(m)

    def dead(self, m):
        self._dead.add(m)

    async def generate_content_stream(self, model, contents, config):  # noqa: ARG002
        text = contents
        self.calls.append(text)
        if text == "。":                                   # warmup
            return self._stream(text, 1, "STOP")
        for m in list(self._hang):
            if m in text:
                self._hang.discard(m)
                return self._hang_stream()
        if any(m in text for m in self._dead):
            return self._stream(text, 0, "STOP")
        for m in list(self._trunc):
            if m in text and text.count("。") >= 2:
                self._trunc.discard(m)
                return self._stream(text, len(text) // 3, "FinishReason.OTHER")
        return self._stream(text, len(text), "FinishReason.STOP")

    async def _hang_stream(self):
        await asyncio.sleep(3600)
        yield None

    async def _stream(self, text, n_chars, finish):
        await asyncio.sleep(self.ttfb)
        sent = 0
        while sent < n_chars:
            k = min(self.chunk_chars, n_chars - sent)
            sent += k
            last = sent >= n_chars
            yield _chunk(b"\x05" * (k * BPC), finish if last else None)
            if not last:
                await asyncio.sleep(self.gap)
        if n_chars == 0:
            yield _chunk(None, finish)


def _chunk(data, finish):
    part = types.SimpleNamespace(inline_data=types.SimpleNamespace(data=data) if data else None)
    cand = types.SimpleNamespace(finish_reason=finish,
                                 content=types.SimpleNamespace(parts=[part]))
    return types.SimpleNamespace(candidates=[cand])


def _sentences(n, mark_at=None, mark="甲"):
    """n 句，每句 25 字左右（含句号）。第 mark_at 句带标记字。"""
    out = []
    for i in range(n):
        body = f"第{i:02d}句" + ("这是一段用来测试合成看门狗的普通文字内容" if i != mark_at
                                else f"这句带{mark}标记用来触发截断或者挂死的内容")
        out.append(body + "。")
    return "".join(out)


@pytest.fixture
def gem(monkeypatch):
    """把 `_gemini_tts_stream` 接到假 Gemini 上（真的分批、预取、截断劈开逻辑一行不改）。"""
    import asyncio
    from closecrab.playback import replay_buf
    from closecrab.playback import synth
    from closecrab.speech import cloud_tts
    from closecrab.speech import gemini_tts as G
    fake = FakeGemini()
    monkeypatch.setattr(G, "_build_genai_client", lambda _x: fake)
    monkeypatch.setattr(G, "tts_model", lambda: "fake-tts")
    monkeypatch.setattr(synth, "tts_voice", lambda: "Orus")
    monkeypatch.setattr(synth, "config_for_text", lambda c, t, m: c)
    monkeypatch.setattr(replay_buf, "_cache_get_pcm", lambda t, v: None)
    monkeypatch.setattr(replay_buf, "_cache_save_pcm", lambda t, v, p: None)
    monkeypatch.setattr(synth, "_tts_client_per_loop", {})
    monkeypatch.setattr(cloud_tts, "_tts_backend_override", lambda: "")
    monkeypatch.setenv("DISCORD_TTS_BACKEND", "gemini")

    async def no_fallback(text):
        raise RuntimeError("Cloud TTS 兜底也不行")
        yield b""  # noqa: unreachable
    monkeypatch.setattr(cloud_tts, "_cloud_tts_stream", no_fallback)
    # 重试退避 1–3 秒也按比例缩
    real_sleep = asyncio.sleep

    async def scaled_sleep(t, *a, **kw):
        return await real_sleep(t * S if t >= 0.5 else t, *a, **kw)
    monkeypatch.setattr(asyncio, "sleep", scaled_sleep, raising=False)
    return types.SimpleNamespace(fake=fake, real_sleep=real_sleep)


def _expected_bytes(text):
    """整段文字全部念出来应有的 48k 立体声字节数（每批按字数出音频，24k 单声道 → ×4）。"""
    from closecrab.speech.gemini_tts import _clean_text_for_tts
    from closecrab.speech.gemini_tts import normalize_tts_tags
    batches = batching._plan_tts_batches(_clean_text_for_tts(normalize_tts_tags(text)))
    return sum(len(b) for b in batches) * BPC * 4, batches


def _close(got, want):
    """24k→48k 重采样每批会差几个样本（ratecv 每批新起状态）；一块音频（10 字）是 9600 字节，
    容差 200 字节远小于它，少念一块就会被抓到。"""
    return abs(got - want) <= 200


def _pipeline(**kw):
    kw.setdefault("stall_s", 20 * S)
    return T.SynthPipeline(speak_queue._synth_job_stream, **kw)


# ── 1. 12-15 那次的时间线：劈开重合成 25 秒没有新音频，必须合成完整 ───────────────────────

def _incident_text():
    # 30 句 ≈ 750 字，跟那条 713 字的回复同量级；标记放在会落进第 4 批左右的位置
    return _sentences(30, mark_at=12)


def _make_slow_split(gem):
    """截断那次调用出 1/3 花 ~10 秒、两半各 ~7 秒 → 劈开那批 ≈ 25 秒没有新音频交出（真实时间线）。"""
    fake = gem.fake
    fake.truncate_once("甲")
    orig = fake._stream

    async def stream(text, n_chars, finish):
        if "甲" in text or finish != "FinishReason.STOP":
            # 这一批（及它劈出来的两半）放慢：每块 1 秒（真实），总时长约 10 / 7 / 7 秒
            per = max(1, n_chars // fake.chunk_chars)
            g = (10 if finish != "FinishReason.STOP" else 7) * S / per
            saved = fake.gap
            fake.gap = g
            try:
                async for c in orig(text, n_chars, finish):
                    yield c
            finally:
                fake.gap = saved
        else:
            async for c in orig(text, n_chars, finish):
                yield c
    fake._stream = stream


@pytest.mark.parametrize("foreground", [False, True], ids=["后台预合成", "正在直播"])
def test_split_resynth_25s_without_new_audio_is_not_a_stall(gem, foreground):
    """回归：截断 → 劈开重合成，25 秒（缩放后）没有新音频交出，但一直有 API 数据 → 不算卡住，整段完整。"""
    text = _incident_text()
    want, batches = _expected_bytes(text)
    assert len(batches) >= 4
    _make_slow_split(gem)

    async def go():
        p = _pipeline()
        j = p.submit(T.SynthJob("inc1", text, 1))
        gaps, last, t0 = [], None, asyncio.get_running_loop().time()
        if foreground:
            async for c in j.chunks():          # 轮到它了、在直播：前台阈值（20 秒）
                now = asyncio.get_running_loop().time()
                gaps.append(now - (last if last is not None else t0))
                last = now
        await j.wait()
        return j, max(gaps) if gaps else None
    j, max_gap = run(go())
    assert any(c.count("。") >= 2 and "甲" in c for c in gem.fake.calls), "截断那一批确实被劈开重合成了"
    assert j.state == T.DONE and j.complete, f"不该判卡住：{j.reason}"
    assert _close(j.nbytes, want), f"整段每个字都念了：{j.nbytes} vs {want}"
    assert not j.missing_text
    if foreground:
        assert max_gap > 20 * S, "这次确实有超过 20 秒没有新音频交出（否则测不到旧 bug）"


def test_old_rule_would_have_cut_it(gem):
    """对照：同样的时间线，如果看门狗只认新音频（合成函数不报进展），会在劈开期间判死 —— 证明上面那条测得到。"""
    text = _incident_text()
    _make_slow_split(gem)
    from closecrab.playback import tts_pipeline
    beat = tts_pipeline.beat

    async def go():
        tts_pipeline.beat = lambda note="": None
        try:
            p = _pipeline()
            j = p.submit(T.SynthJob("inc0", text, 1))
            async for _ in j.chunks():
                pass
            await j.wait()
            return j
        finally:
            tts_pipeline.beat = beat
    j = run(go())
    assert not j.complete and j.missing_text, "不报进展 → 劈开期间被判卡住（12-15 的 bug）"


# ── 2. 前台 / 后台阈值 ───────────────────────────────────────────────────────────────

def _silent_synth(hang_after=1):
    async def synth(job):
        T.plan(["一。", "二。"])
        yield b"\x01" * 100
        T.piece_done(0)
        await asyncio.sleep(3600)
        yield b""
    return synth


def test_background_gets_3x_stall_before_cut():
    async def go():
        p = T.SynthPipeline(_silent_synth(), stall_s=0.2)
        j = p.submit(T.SynthJob("bg", "一。二。", 1))
        await asyncio.sleep(0.4)
        alive_at_2x = not j.finished
        await j.wait()
        return j, alive_at_2x, (j.finished_at - j.started_at)
    j, alive, took = run(go())
    assert alive, "没人等的预合成段：2 倍前台阈值时还不判卡住"
    assert 0.55 <= took < 1.0, f"后台阈值 ＝ 3 × 0.2s（实际 {took:.2f}s）"
    assert j.missing_text == "二。" and j.missing_from == 2


def test_foreground_cut_at_stall_s():
    async def go():
        p = T.SynthPipeline(_silent_synth(), stall_s=0.2)
        j = p.submit(T.SynthJob("fg", "一。二。", 1))
        async for _ in j.chunks():
            pass
        return j, (j.finished_at - j.started_at)
    j, took = run(go())
    assert took < 0.45, f"轮到它、有人在等：前台阈值 0.2s（实际 {took:.2f}s）"
    assert "没有新音频" in j.reason and "轮到它" in j.reason


def test_beats_keep_it_alive_but_hard_limit_still_applies():
    async def go():
        async def synth(job):
            T.plan(["一。"])
            while True:                       # 一直报进展、一直不出声
                await asyncio.sleep(0.02)
                T.beat("重试")
            yield b""
        p = T.SynthPipeline(synth, stall_s=0.1, hard_s=lambda t: 0.5)
        j = p.submit(T.SynthJob("hb", "一。", 1))
        async for _ in j.chunks():
            pass
        return j, j.finished_at - j.started_at
    j, took = run(go())
    assert 0.45 <= took < 0.8 and "总时限" in j.reason, "有进展就不按卡住截，但总时限照样管"
    assert j.missing_text == "一。", "截了也记下没念的字"


def test_partial_batch_trimmed_to_last_complete_batch():
    """第 2 批念到一半卡住：前一批完整保留，半批丢掉，断点从第 2 批开头（续上时这批从头念）。"""
    async def go():
        async def synth(job):
            T.plan(["一二三。", "四五六。", "七八。"])
            yield b"\x01" * 300
            T.piece_done(0)
            yield b"\x02" * 50                # 第 2 批的半截
            await asyncio.sleep(3600)
            yield b""
        p = T.SynthPipeline(synth, stall_s=0.1)
        j = p.submit(T.SynthJob("tr", "一二三。四五六。七八。", 1))
        async for _ in j.chunks():
            pass
        return j
    j = run(go())
    assert j.pcm() == b"\x01" * 300
    assert j.missing_text == "四五六。七八。" and j.missing_from == 4
    assert j.state == T.DONE and j.ok and not j.complete


# ── 3. 真卡住：轮到播时从断点补完，推完整音频 ──────────────────────────────────────────

def _capture_push(side, monkeypatch):
    from closecrab.app import reply_audio
    pushes = []
    monkeypatch.setattr(reply_audio, "publish_reply_audio_pcm",
                        lambda fid, pcm, seq, what="提前推":
                        pushes.append((fid, len(pcm), what)) or True)
    return pushes


def test_real_stall_is_completed_live_from_the_breakpoint(gem, side, monkeypatch, caplog):
    """第 4 批左右的 API 调用挂死：后台看门狗截断（已合成的批保留），轮到它播时走直播流从断点补到最后一个字，
    补完把完整音频推 App（不标不完整）。"""
    text = _incident_text()
    want, batches = _expected_bytes(text)
    gem.fake.hang_once("甲")
    pushes = _capture_push(side, monkeypatch)
    feeds = []
    monkeypatch.setattr(side.P, "feed", lambda pcm: feeds.append(len(pcm)))
    import logging
    caplog.set_level(logging.INFO)

    async def go():
        p = _pipeline(on_done=speak_queue._on_synth_done)
        monkeypatch.setattr(speak_queue, "_pipeline", p)
        monkeypatch.setattr(speak_queue, "_pipeline_loop", asyncio.get_running_loop())
        j = p.submit(T.SynthJob("st1", text, 7))
        await j.wait()                         # 后台：60 秒（缩放后 0.6s）没进展判卡住
        snap = (j.state, j.missing_from, len(j.missing_text), j.complete)
        await speak_queue._play_job(j)
        return j, snap
    j, snap = run(go())
    state, miss_from, miss_len, complete = snap
    assert state == T.DONE and not complete and miss_len > 0
    k = next(i for i, b in enumerate(batches) if "甲" in b)
    assert miss_from == sum(len(b) for b in batches[:k]), "断点＝挂死那一批的开头"
    assert ("turn", "st1", "live") in side.ev, "缺字的段不本地播，走直播"
    assert _close(sum(feeds), want), "直播流念到最后一个字"
    assert len(pushes) == 1 and pushes[0][0] == "st1" and _close(pushes[0][1], want) \
        and pushes[0][2] == "补完后推", f"缺字时不提前推；补完推完整版（App 加框）：{pushes}"
    assert f"从第 {miss_from} 字开始走直播流接着合成" in caplog.text


def test_stall_while_live_is_completed_in_the_same_turn(gem, side, monkeypatch):
    """00:44 那次：正在直播的段被截（这里是真挂死）—— 同一个 turn 里接着补完，不是播到一半就没了。"""
    text = _sentences(24, mark_at=14)
    want, _ = _expected_bytes(text)
    gem.fake.hang_once("甲")
    pushes = _capture_push(side, monkeypatch)
    feeds = []
    monkeypatch.setattr(side.P, "feed", lambda pcm: feeds.append(len(pcm)))

    async def go():
        p = _pipeline(on_done=speak_queue._on_synth_done)
        monkeypatch.setattr(speak_queue, "_pipeline", p)
        monkeypatch.setattr(speak_queue, "_pipeline_loop", asyncio.get_running_loop())
        j = p.submit(T.SynthJob("lv1", text, 8))
        await speak_queue._play_job(j)                   # 一提交就轮到它（直播段）
        return j
    run(go())
    assert ("turn", "lv1", "live") in side.ev
    assert _close(sum(feeds), want)
    assert len(pushes) == 1 and _close(pushes[0][1], want) and pushes[0][2] == "补完后推", pushes


def _fake_buf(side, fid):
    """播放器直播时会把喂进去的 PCM 落到 `_buf_path(fid)`；测试里播放器是假的，先放一个文件代替。"""
    path = replay_buf._buf_path(fid)
    with open(path, "wb") as f:
        f.write(b"\x01" * 100)
    return path


def test_completion_fails_too_is_not_pushed(gem, side, monkeypatch, caplog):
    """补也补不出来（那一批永远 0 字节、Cloud TTS 兜底也不行）：已合成的照常播，**不推 App**（App 上不出框，
    Chris 12-15 09:08「音频不完整，你推它干啥」），重播缓存里的半截删掉，WARNING 写清断点、轮数、原因。"""
    text = _sentences(20, mark_at=12)
    gem.fake.dead("甲")
    pushes = _capture_push(side, monkeypatch)
    feeds = []
    monkeypatch.setattr(side.P, "feed", lambda pcm: feeds.append(len(pcm)))
    buf = _fake_buf(side, "dd1")
    import logging
    caplog.set_level(logging.INFO)

    async def go():
        p = _pipeline(on_done=speak_queue._on_synth_done)
        monkeypatch.setattr(speak_queue, "_pipeline", p)
        monkeypatch.setattr(speak_queue, "_pipeline_loop", asyncio.get_running_loop())
        j = p.submit(T.SynthJob("dd1", text, 9))
        await j.wait()
        snap = (j.missing_from, j.nbytes)
        await speak_queue._play_job(j)
        return j, snap
    j, (miss_from, nb) = run(go())
    assert miss_from > 0 and nb > 0, "合成不出来的那批之前的照常保留"
    assert sum(feeds) >= nb, "前面合成好的照常播（补的那轮会把坏批前面能念的再念出来）"
    assert pushes == [], f"补不全不推 App：{pushes}"
    assert not os.path.exists(buf), "半截的重播缓存删掉，cc.audio 取不走"
    assert f"从第 {miss_from} 字开始走直播流接着合成" in caplog.text
    fail = [r for r in caplog.records if "TTS 兜底失败" in r.getMessage()]
    assert len(fail) == 1 and fail[0].levelname == "WARNING", "补不全打一条 WARNING"
    msg = fail[0].getMessage()
    import re
    assert "fid=dd1" in msg and "字起仍没念出来" in msg and re.search(r"补了 [12] 轮", msg) \
        and re.search(r"原因：第 \d 轮.+没补完（.+）", msg) and "不推 App" in msg, msg


def test_breakpoint_unknown_is_not_pushed(side, monkeypatch, caplog):
    """断点不明（合成函数没报切批）：补不了，不推、删半截缓存，WARNING 说「断点不明」、补了 0 轮。"""
    pushes = _capture_push(side, monkeypatch)
    buf = _fake_buf(side, "nb1")
    import logging
    caplog.set_level(logging.INFO)

    async def go():
        j = T.SynthJob("nb1", "好。坏。", 2)
        j._add(b"\x01" * 100)
        j.incomplete = True
        j._finish(T.DONE, "不完整")
        await speak_queue._play_job(j)
    run(go())
    assert pushes == [] and not os.path.exists(buf)
    msg = next(r.getMessage() for r in caplog.records if "TTS 兜底失败" in r.getMessage())
    assert "补了 0 轮" in msg and "断点不明" in msg, msg


def test_completed_live_keeps_buf_file(gem, side, monkeypatch):
    """补完了的段：重播缓存（播放器落的整段）留着。"""
    text = _sentences(24, mark_at=14)
    gem.fake.hang_once("甲")
    _capture_push(side, monkeypatch)
    buf = _fake_buf(side, "lv2")

    async def go():
        p = _pipeline(on_done=speak_queue._on_synth_done)
        monkeypatch.setattr(speak_queue, "_pipeline", p)
        monkeypatch.setattr(speak_queue, "_pipeline_loop", asyncio.get_running_loop())
        j = p.submit(T.SynthJob("lv2", text, 8))
        await speak_queue._play_job(j)
    run(go())
    assert os.path.exists(buf)


def test_skipped_cut_job_does_not_write_half_buf(side, monkeypatch):
    """截断了还没补就被跳过：不把半截写进重播缓存（原来 `_complete_buf_later` 照写 job.pcm()），已有的也删。"""
    buf = _fake_buf(side, "sk1")

    async def go():
        j = T.SynthJob("sk1", "好。坏。", 2)
        j.set_plan(["好。", "坏。"])
        j._add(b"\x01" * 100)
        j.piece_done(0)
        j.missing_text, j.missing_from = "坏。", 2
        j._finish(T.DONE, "不完整")
        speak_queue._complete_buf_later(j)
        await asyncio.sleep(0.05)
        ok = T.SynthJob("sk2", "好。", 3)
        ok._add(b"\x02" * 80)
        ok._finish(T.DONE)
        speak_queue._complete_buf_later(ok)
        await asyncio.sleep(0.05)
    run(go())
    assert not os.path.exists(buf)
    assert os.path.getsize(replay_buf._buf_path("sk2")) == 80, "完整的照写"


def test_dead_batch_in_middle_stops_instead_of_skipping(gem):
    """某批彻底合成不出来：原来会跳过它接着念后面的（中间悄悄少一段）；现在停在那里、记下断点。"""
    text = _sentences(20, mark_at=12)
    want, batches = _expected_bytes(text)
    gem.fake.dead("甲")

    async def go():
        p = _pipeline()
        j = p.submit(T.SynthJob("hole", text, 1))
        await j.wait()
        return j
    j = run(go())
    k = next(i for i, b in enumerate(batches) if "甲" in b)
    assert j.missing_text == "".join(batches[k:])
    assert _close(j.nbytes, sum(len(b) for b in batches[:k]) * BPC * 4)
    later = [c for c in gem.fake.calls if c in batches[k + 1:]]
    assert not later, "坏批后面的批不再越过它先合成"


def test_hint_path_without_pipeline_still_skips_dead_batch(gem):
    """不在流水线里（工具提示音 `_do_speak` 那条路）：行为不变，坏批跳过接着念。"""
    text = _sentences(20, mark_at=12)
    want, batches = _expected_bytes(text)
    gem.fake.dead("甲")

    async def go():
        n = 0
        async for c in synth._gemini_tts_stream(text):
            n += len(c)
        return n
    n = run(go())
    k = next(i for i, b in enumerate(batches) if "甲" in b)
    assert _close(n, want - len(batches[k]) * BPC * 4)


# ── 4. 推 App 的规矩 ──────────────────────────────────────────────────────────────

def test_on_synth_done_pushes_complete_only_and_names_live(side, monkeypatch):
    pushes = _capture_push(side, monkeypatch)

    async def go():
        a = T.SynthJob("ok1", "好。", 1)
        a._add(b"\x01" * 100)
        a._finish(T.DONE)
        b = T.SynthJob("cut1", "好。坏。", 2)
        b.set_plan(["好。", "坏。"])
        b._add(b"\x01" * 100)
        b.piece_done(0)
        b.missing_text, b.missing_from = "坏。", 2
        b._finish(T.DONE, "不完整")
        c = T.SynthJob("live1", "好。", 3)
        c._add(b"\x01" * 100)
        c._finish(T.DONE)
        monkeypatch.setattr(speak_queue, "_current_reply_fid", "live1")
        for j in (a, b, c):
            await speak_queue._on_synth_done(j)
    run(go())
    assert pushes == [("ok1", 100, "提前推"), ("live1", 100, "直播段整段推")]


def test_incomplete_job_never_plays_local(side, monkeypatch):
    """App 回过 got 也不本地播缺字的段（文件只是半截）。"""
    side.ready.add("cut2")
    _capture_push(side, monkeypatch)

    async def go():
        j = T.SynthJob("cut2", "好。坏。", 2)
        j._add(b"\x01" * 100)
        j.incomplete = True
        j._finish(T.DONE, "不完整")
        await speak_queue._play_job(j)
    run(go())
    assert side.ev[0] == ("turn", "cut2", "live")


def test_reply_audio_attributes_have_no_incomplete_flag():
    """推出去的一律是完整音频，没有 incomplete 键（12-15 09:08 撤掉）；也不接受这个参数。"""
    import inspect
    from closecrab.app import reply_audio
    a = reply_audio.reply_audio_attributes("f1", 3.0, 5, pre=True)
    assert a["pre"] == "1" and a["fid"] == "f1" and "incomplete" not in a
    for fn in (reply_audio.reply_audio_attributes, reply_audio.publish_reply_audio_pcm, reply_audio._send_reply_audio_pcm):
        assert "incomplete" not in inspect.signature(fn).parameters
