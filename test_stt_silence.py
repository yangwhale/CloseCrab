#!/usr/bin/env python3
"""STT 之前的整段静音判定 + 「没人声就输出空」—— 2026-12-07 静音幻觉修复。

起因：App 按住说话只开麦没说话，Gemini 把静音「转写」成一大段介绍 Claude Code 的解说词。

要钉住的：
  1. 能量判据（纯函数 `pcm_has_voice`）：全零静音 / 安静底噪 / 稳态响噪声（白噪声）⇒ 无人声；
     有音节起伏的人声样信号 ⇒ 有人声；带背景底噪的人声 ⇒ 仍有人声（别错杀）
  2. `audio_has_voice` 真解码文件（wav、m4a）得出同样结论；坏文件 ⇒ None（判不了当有声）
  3. `transcribe_checked`：静音 ⇒ no_voice 且**根本不调 STT**；STT 返回空 / 「空字符串」⇒ no_voice；
     全部引擎抛异常 ⇒ failed；有字 ⇒ ok
  4. 主引擎正常返回空时**不走 fallback**（Whisper 在静音上最爱编）
  5. Gemini 提示词要求无人声输出空；response.text 为 None 不抛
  6. 飞书语音消息那条也走 transcribe_checked、没人声回「没听到声音」

跑法：`python3 -m pytest -q test_stt_silence.py`（要 ffmpeg；不调任何模型）。
"""
import array
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import wave

import pytest

sys.path.insert(0, ".")
from closecrab.utils import stt as S  # noqa: E402

RATE = 16000


def _clip(x):
    return max(-32768, min(32767, int(x)))


def silence(sec=2.0):
    return array.array("h", [0] * int(RATE * sec))


def noise(sec=2.0, dbfs=-20.0, seed=1):
    rnd = random.Random(seed)
    amp = 32768 * 10 ** (dbfs / 20) * math.sqrt(3)     # 均匀分布 RMS = amp/√3
    return array.array("h", [_clip(rnd.uniform(-amp, amp)) for _ in range(int(RATE * sec))])


def speechlike(sec=2.0, dbfs=-18.0, floor=None, seed=2):
    """人声样：120 Hz 基频 + 谐波，按 4 Hz 音节节奏开合，中间留停顿；可叠加底噪。"""
    rnd = random.Random(seed)
    peak = 32768 * 10 ** (dbfs / 20) * math.sqrt(2)
    out = []
    for i in range(int(RATE * sec)):
        t = i / RATE
        syl = max(0.0, math.sin(2 * math.pi * 4 * t)) ** 2        # 一半时间是停顿
        v = sum(math.sin(2 * math.pi * 120 * k * t) / k for k in (1, 2, 3, 4)) / 2.08
        x = peak * syl * v
        if floor is not None:
            a = 32768 * 10 ** (floor / 20) * math.sqrt(3)
            x += rnd.uniform(-a, a)
        out.append(_clip(x))
    return array.array("h", out)


# ── 1. 纯函数 ──────────────────────────────────────────────────────────

def test_silence_no_voice():
    assert S.pcm_has_voice(silence()) is False


def test_quiet_room_hiss_no_voice():
    assert S.pcm_has_voice(noise(dbfs=-55)) is False


def test_loud_stationary_noise_no_voice():
    """白噪声 -20 dBFS：够响，但没有起伏 ⇒ 不是人声。"""
    assert S.pcm_has_voice(noise(dbfs=-20)) is False


def test_speech_like_has_voice():
    assert S.pcm_has_voice(speechlike()) is True


def test_quiet_speech_still_voice():
    assert S.pcm_has_voice(speechlike(dbfs=-35)) is True


def test_speech_over_background_hiss_still_voice():
    assert S.pcm_has_voice(speechlike(dbfs=-20, floor=-45)) is True


def test_empty_and_too_short():
    assert S.pcm_has_voice(array.array("h")) is False
    assert S.pcm_has_voice(array.array("h", [1000] * 100)) is False   # 不到一帧


def test_frame_dbfs_scale():
    full = array.array("h", [32767, -32767] * (RATE // 50 // 2))      # 一帧满幅方波
    assert abs(S.frame_dbfs(full)[0]) < 0.01
    assert S.frame_dbfs(array.array("h", [0] * 320))[0] == -120.0


def test_thresholds_documented():
    assert S.VOICE_MIN_DBFS == -45.0 and S.VOICE_MIN_DYNAMIC_DB == 4.0 and S.VAD_FRAME_MS == 20


# ── 2. 真解码 ─────────────────────────────────────────────────────────

def _wav(samples, path):
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(samples.tobytes())


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")


@needs_ffmpeg
def test_audio_has_voice_wav_three_kinds(tmp_path):
    for name, sig, want in [("silence", silence(), False), ("noise", noise(), False),
                            ("speech", speechlike(), True)]:
        p = str(tmp_path / f"{name}.wav")
        _wav(sig, p)
        assert S.audio_has_voice(p) is want, name


@needs_ffmpeg
def test_audio_has_voice_m4a(tmp_path):
    """App 发的是 m4a（AAC）—— 有损编码之后结论不能变。"""
    for name, sig, want in [("silence", silence(), False), ("speech", speechlike(), True)]:
        w = str(tmp_path / f"{name}.wav")
        m = str(tmp_path / f"{name}.m4a")
        _wav(sig, w)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", w, "-c:a", "aac", "-b:a", "32k", m],
                       check=True)
        assert S.audio_has_voice(m) is want, name


def test_audio_has_voice_bad_file_is_none(tmp_path):
    p = tmp_path / "bad.m4a"
    p.write_bytes(b"not audio")
    assert S.audio_has_voice(str(p)) is None


# ── 3/4. transcribe_checked ──────────────────────────────────────────

class Probe(S.STTEngine):
    def __init__(self, text="帮我看下天气", raises=False):
        super().__init__(engine="gemini")
        self.text, self.raises, self.called = text, raises, 0

    def _transcribe_gemini(self, path):
        self.called += 1
        if self.raises:
            raise RuntimeError("vertex down")
        return self.text

    def _transcribe_chirp2(self, path):
        raise RuntimeError("chirp down")

    def _transcribe_whisper(self, path):
        raise RuntimeError("whisper down")


def test_silence_skips_stt(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p: False)
    e = Probe()
    assert e.transcribe_checked("x.m4a") == ("", "no_voice")
    assert e.called == 0                              # ⭐ 根本不给模型编的机会


def test_voiced_ok_and_undecidable_goes_to_stt(monkeypatch):
    for verdict in (True, None):
        monkeypatch.setattr(S, "audio_has_voice", lambda p, v=verdict: v)
        e = Probe()
        assert e.transcribe_checked("x.m4a") == ("帮我看下天气", "ok")
        assert e.called == 1


def test_empty_stt_is_no_voice(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p: True)
    for t in ["", "  ", '""', "空字符串", "(empty)"]:
        assert Probe(text=t).transcribe_checked("x") == ("", "no_voice"), t


def test_all_engines_fail_is_failed(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p: True)
    assert Probe(raises=True).transcribe_checked("x") == ("", "failed")


def test_empty_primary_does_not_fall_back():
    class P2(Probe):
        def _transcribe_whisper(self, path):
            raise AssertionError("主引擎正常返回空时不该去问 Whisper")
    assert P2(text="")._transcribe_with_fallback("x") == ("", False)


def test_old_transcribe_api_kept():
    assert Probe().transcribe("x") == "帮我看下天气"
    assert Probe(raises=True).transcribe("x") == ""


def test_normalize():
    assert S.normalize_transcript(None) == ""
    assert S.normalize_transcript("  你好 ") == "你好"
    assert S.normalize_transcript("空字符串") == ""


# ── 5/6. 源码钉子 ─────────────────────────────────────────────────────

def test_gemini_prompt_and_none_text():
    src = open("closecrab/utils/stt.py", encoding="utf-8").read()
    assert "如果音频里没有清晰的人声" in src and "只输出空字符串，不要编造任何内容" in src
    seg = src[src.index("def _transcribe_gemini"):src.index("def _transcribe_funasr")]
    assert "normalize_transcript(response.text)" in seg
    assert "response.text.strip()" not in seg


def test_feishu_voice_message_uses_checked():
    src = open("closecrab/channels/feishu.py", encoding="utf-8").read()
    seg = src[src.index("async def _process_audio"):src.index("def _archive_voice_corpus")]
    assert "self._stt.transcribe_checked" in seg and 'if status == "no_voice":' in seg
    assert "if voice_text is None:" in src and "没听到声音" in src
    # App 按住说话：2026-12-09 起 LiveKit 通道直接调共用 STT（不再借飞书的 transcribe_audio_file）
    lsrc = open("closecrab/channels/livekit.py", encoding="utf-8").read()
    seg2 = lsrc[lsrc.index("async def _transcribe"):lsrc.index("async def _voice_to_bot")]
    assert "self._stt.transcribe_checked" in seg2


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))


# ── chirp3（2026-12-07 改用正经 ASR：静音 / 白噪声返回空，不编） ─────────

class C3(S.STTEngine):
    def __init__(self, chirp="你好", chirp_raises=False, gemini="大模型编的"):
        super().__init__(engine="chirp3", project="p")
        self.chirp, self.chirp_raises, self.gemini = chirp, chirp_raises, gemini
        self.calls = []

    def _transcribe_chirp3(self, path):
        self.calls.append("chirp3")
        if self.chirp_raises:
            raise RuntimeError("403")
        return self.chirp

    def _transcribe_gemini(self, path):
        self.calls.append("gemini")
        return self.gemini

    def _transcribe_chirp2(self, path):
        raise AssertionError("chirp3 不该落到 chirp2")

    def _transcribe_whisper(self, path):
        raise AssertionError("chirp3 不该落到 whisper")


def test_chirp3_ok(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p: True)
    e = C3()
    assert e.transcribe_checked("x") == ("你好", "ok") and e.calls == ["chirp3"]


def test_chirp3_empty_is_no_voice_and_never_asks_gemini(monkeypatch):
    """⭐ 空 = 没人声。绝不兜底给 Gemini —— 兜底就又给了大模型编的机会。"""
    monkeypatch.setattr(S, "audio_has_voice", lambda p: True)
    e = C3(chirp="")
    assert e.transcribe_checked("x") == ("", "no_voice")
    assert e.calls == ["chirp3"]


def test_chirp3_error_falls_back_to_gemini_only(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p: True)
    e = C3(chirp_raises=True, gemini="兜底结果")
    assert e.transcribe_checked("x") == ("兜底结果", "ok")
    assert e.calls == ["chirp3", "gemini"]


def test_chirp3_error_and_gemini_error_is_failed(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p: True)

    class C3b(C3):
        def _transcribe_gemini(self, path):
            raise RuntimeError("vertex down")
    assert C3b(chirp_raises=True).transcribe_checked("x") == ("", "failed")


def test_chirp3_long_audio_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "decode_pcm16k", lambda p: b"\0\0" * (61 * 16000))
    with pytest.raises(RuntimeError, match="60s"):
        S.STTEngine(engine="chirp3", project="p")._transcribe_chirp3("x")


def test_chirp3_source_pins():
    src = open("closecrab/utils/stt.py", encoding="utf-8").read()
    seg = src[src.index("def _transcribe_chirp3"):src.index("def _transcribe_gemini")]
    assert 'model="chirp_3"' in seg and '"cmn-Hans-CN"' in seg
    assert 'os.environ.get("CHIRP3_LOCATION", "us")' in seg      # asia-southeast1 已 403
    assert "adaptation=_chirp_adaptation()" in seg
    assert "LINEAR16" in seg


def test_chirp_adaptation_loads_builtin_phrases():
    a = S._chirp_adaptation()
    phrases = [p.value for p in a.phrase_sets[0].inline_phrase_set.phrases]
    assert len(phrases) > 100 and "CloseCrab" in phrases


def test_gemini_prompt_has_no_concrete_term_examples():
    """静音被编成的几段话全围着「Claude Code」转 —— 提示词里不许再举具体术语。"""
    src = open("closecrab/utils/stt.py", encoding="utf-8").read()
    seg = src[src.index("prompt = ("):src.index("audio_part = ")]
    prompt_lines = [ln for ln in seg.splitlines() if ln.strip().startswith('"')]
    joined = "".join(prompt_lines)
    for w in ("Claude Code", "GPU", "TPU"):
        assert w not in joined, w
    assert "英文技术术语保留英文原文" in joined


def test_every_clip_logged(caplog):
    import logging as _l
    with caplog.at_level(_l.INFO, logger="closecrab.utils.stt"):
        S.pcm_voice_verdict(speechlike().tobytes())
        S.pcm_voice_verdict(silence().tobytes())
    msgs = [r.getMessage() for r in caplog.records if "静音判定" in r.getMessage()]
    assert len(msgs) == 2 and "有声" in msgs[0] and "无人声" in msgs[1] and "p95=" in msgs[0]
