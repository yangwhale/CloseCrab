#!/usr/bin/env python3
"""STT 之前的整段静音判定 + 「没人声就输出空」—— 2026-12-07 静音幻觉修复，2026-12-20 判定换成 Silero VAD。

起因：App 按住说话只开麦没说话，Gemini 把静音「转写」成一大段介绍 Claude Code 的解说词。
12-20 起静音判定从能量门（p95 / 起伏）换成 Silero VAD（Chris 拍板直接替换，不留两套）。

要钉住的：
  1. Silero 判定（`silero_speech` / `pcm_voice_verdict`）：全零静音 / 安静底噪 / 稳态白噪声 ⇒ 无人声；
     `testdata/stt_silence/` 里 7 段真实 App 录音（原样 m4a）：
       neg_*：能量门放过但 Transcribe 1 返回空的 3 段（小声 2.0 s、短按 0.7 s、p95 -13.6 dBFS 的响短按），
              以及 1 段短按被旧引擎转写成「零零点零零」的幻觉 ⇒ 全部无人声
       pos_*：小声说「123」（p95 -38 dBFS，插件默认参数会误拦）、「哈喽哈喽哈喽」、正常音量一句 ⇒ 全部有声
  2. Silero 用不了（没装 onnxruntime / 模型文件缺失）⇒ 判不了（None）、打 warning、照常送转写；**不退回能量门**
  3. 不 import livekit.agents（RSS 涨 100 MB 以上）
  4. `transcribe_checked`：静音 ⇒ no_voice 且**根本不调 STT**；STT 返回空 / 「空字符串」⇒ no_voice；
     全部引擎抛异常 ⇒ failed；有字 ⇒ ok
  5. 主引擎正常返回空时**不走 fallback**（Whisper 在静音上最爱编）
  6. Gemini 提示词要求无人声输出空；response.text 为 None 不抛
  7. 飞书语音消息那条也走 transcribe_checked、没人声回「没听到声音」

跑法：`python3 -m pytest -q test_stt_silence.py`（要 ffmpeg、onnxruntime ＋ livekit-plugins-silero 的模型文件；
不调任何转写模型）。缺 Silero 的机器上第 1 组跳过。
"""
import array
import glob
import math
import os
import random
import shutil
import subprocess
import sys
import wave

import pytest

sys.path.insert(0, ".")
from closecrab.utils import stt as S  # noqa: E402

RATE = 16000
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "stt_silence")


def _clip(x):
    return max(-32768, min(32767, int(x)))


def silence(sec=2.0):
    return array.array("h", [0] * int(RATE * sec))


def noise(sec=2.0, dbfs=-20.0, seed=1):
    rnd = random.Random(seed)
    amp = 32768 * 10 ** (dbfs / 20) * math.sqrt(3)     # 均匀分布 RMS = amp/√3
    return array.array("h", [_clip(rnd.uniform(-amp, amp)) for _ in range(int(RATE * sec))])


def _silero_ok():
    try:
        return S._silero_session() is not None
    except Exception:  # noqa: BLE001
        return False


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="需要 ffmpeg")
needs_silero = pytest.mark.skipif(not _silero_ok(), reason="需要 onnxruntime ＋ silero_vad.onnx")


# ── 1. Silero 判定 ─────────────────────────────────────────────────────

@needs_silero
@pytest.mark.parametrize("name,sig", [("全零静音", silence()), ("安静底噪 -55 dBFS", noise(dbfs=-55)),
                                      ("白噪声 -20 dBFS", noise(dbfs=-20))])
def test_synthetic_non_speech(name, sig):
    r = S.silero_speech(sig.tobytes())
    assert r["speech"] < S.SILERO_MIN_SPEECH_SECONDS, (name, r)
    assert S.pcm_voice_verdict(sig.tobytes()) is False, name


@needs_silero
def test_empty_and_too_short():
    assert S.pcm_voice_verdict(b"") is False
    assert S.pcm_voice_verdict(array.array("h", [1000] * 100).tobytes()) is False   # 不到一窗（512 采样）


def test_params_documented():
    assert (S.SILERO_TARGET_DBFS, S.SILERO_MAX_GAIN_DB, S.SILERO_ACTIVATION, S.SILERO_MIN_SPEECH_SECONDS) == \
        (-20.0, 30.0, 0.35, 0.2)
    assert S.VAD_RATE == 16000


def test_energy_gate_removed():
    """不留两套：能量门的判定函数和门槛常量都删了。"""
    for name in ("pcm_has_voice", "frame_dbfs", "VOICE_MIN_DBFS", "VOICE_MIN_DYNAMIC_DB"):
        assert not hasattr(S, name), name


def _samples(prefix):
    fs = sorted(glob.glob(os.path.join(DATA, prefix + "_*.m4a")))
    assert fs, f"缺测试样本 {DATA}/{prefix}_*.m4a"
    return fs


@needs_ffmpeg
@needs_silero
@pytest.mark.parametrize("path", _samples("neg"), ids=os.path.basename)
def test_real_no_voice_samples(path):
    assert S.audio_has_voice(path) is False


@needs_ffmpeg
@needs_silero
@pytest.mark.parametrize("path", _samples("pos"), ids=os.path.basename)
def test_real_voice_samples(path):
    assert S.audio_has_voice(path) is True


@needs_ffmpeg
@needs_silero
def test_gain_lifts_quiet_speech():
    """小声的「123」：不拉增益时插件默认参数检出 0 s；拉到 -20 dBFS 后检出。"""
    r = S.silero_speech(S.decode_pcm16k(os.path.join(DATA, "pos_quiet_123_2.5s.m4a")))
    assert r["gain_db"] > 10 and r["speech"] >= S.SILERO_MIN_SPEECH_SECONDS, r


def test_audio_has_voice_bad_file_is_none(tmp_path):
    p = tmp_path / "bad.m4a"
    p.write_bytes(b"not audio")
    assert S.audio_has_voice(str(p)) is None


# ── 2. Silero 用不了 ⇒ 不拦 ─────────────────────────────────────────────

def test_silero_unavailable_is_undecided_and_warns(monkeypatch, caplog):
    import logging as _l
    monkeypatch.setattr(S, "_silero_sess", None)
    monkeypatch.setattr(S, "_silero_err", "ModuleNotFoundError: No module named 'onnxruntime'")
    with caplog.at_level(_l.INFO, logger="closecrab.utils.stt"):
        assert S.pcm_voice_verdict(silence().tobytes()) is None
    w = [r for r in caplog.records if r.levelno == _l.WARNING and "Silero 不可用" in r.getMessage()]
    assert len(w) == 1 and "onnxruntime" in w[0].getMessage()


def test_missing_model_file_disables_silero(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "_silero_sess", None)
    monkeypatch.setattr(S, "_silero_err", None)
    monkeypatch.setenv("SILERO_VAD_ONNX", str(tmp_path / "nope.onnx"))
    assert S._silero_session() is None and "nope.onnx" in S._silero_err
    assert S.pcm_voice_verdict(silence().tobytes()) is None


def test_silero_unavailable_still_transcribes(monkeypatch):
    monkeypatch.setattr(S, "_silero_sess", None)
    monkeypatch.setattr(S, "_silero_err", "FileNotFoundError: 模型文件不存在")
    monkeypatch.setattr(S, "decode_pcm16k", lambda p: silence().tobytes())
    e = Probe()
    assert e.transcribe_checked("x.m4a") == ("帮我看下天气", "ok") and e.called == 1


# ── 3. 不拉起 livekit.agents ─────────────────────────────────────────

@needs_silero
def test_does_not_import_livekit_agents():
    code = ("import sys; sys.path.insert(0, '.'); from closecrab.utils import stt as S; "
            "S.pcm_voice_verdict(b'\\0\\0' * 16000); "
            "print([m for m in sys.modules if m.startswith('livekit.agents') or m == 'livekit.plugins.silero'])")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip().splitlines()[-1] == "[]", out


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
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: False)
    e = Probe()
    assert e.transcribe_checked("x.m4a") == ("", "no_voice")
    assert e.called == 0                              # ⭐ 根本不给模型编的机会


def test_voiced_ok_and_undecidable_goes_to_stt(monkeypatch):
    for verdict in (True, None):
        monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None, v=verdict: v)
        e = Probe()
        assert e.transcribe_checked("x.m4a") == ("帮我看下天气", "ok")
        assert e.called == 1


def test_empty_stt_is_no_voice(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: True)
    for t in ["", "  ", '""', "空字符串", "(empty)"]:
        assert Probe(text=t).transcribe_checked("x") == ("", "no_voice"), t


def test_all_engines_fail_is_failed(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: True)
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
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: True)
    e = C3()
    assert e.transcribe_checked("x") == ("你好", "ok") and e.calls == ["chirp3"]


def test_chirp3_empty_is_no_voice_and_never_asks_gemini(monkeypatch):
    """⭐ 空 = 没人声。绝不兜底给 Gemini —— 兜底就又给了大模型编的机会。"""
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: True)
    e = C3(chirp="")
    assert e.transcribe_checked("x") == ("", "no_voice")
    assert e.calls == ["chirp3"]


def test_chirp3_error_falls_back_to_gemini_only(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: True)
    e = C3(chirp_raises=True, gemini="兜底结果")
    assert e.transcribe_checked("x") == ("兜底结果", "ok")
    assert e.calls == ["chirp3", "gemini"]


def test_chirp3_error_and_gemini_error_is_failed(monkeypatch):
    monkeypatch.setattr(S, "audio_has_voice", lambda p, info=None: True)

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


@needs_ffmpeg
@needs_silero
def test_every_clip_logged(caplog):
    import logging as _l
    with caplog.at_level(_l.INFO, logger="closecrab.utils.stt"):
        S.pcm_voice_verdict(S.decode_pcm16k(os.path.join(DATA, "pos_normal_4.2s.m4a")))
        S.pcm_voice_verdict(silence().tobytes())
    msgs = [r.getMessage() for r in caplog.records if "静音判定" in r.getMessage()]
    assert len(msgs) == 2 and "有声" in msgs[0] and "无人声" in msgs[1]
    for m in msgs:
        assert "语音" in m and "段" in m and "最高概率" in m, m


def test_silero_rescue_loud_but_low_score_1221():
    """12-21 22:00：外接麦两段 Silero 最高概率 0.35 / 0.61、检出 0.00 / 0.10 s，响的帧 0.80 / 0.76 s —— 要送转写。"""
    from closecrab.utils.stt import silero_rescue
    assert silero_rescue({"speech": 0.0, "pmax": 0.35, "loud": 0.80})
    assert silero_rescue({"speech": 0.10, "pmax": 0.61, "loud": 0.76})
    # 敲击：响的帧只有 0.34 s → 不救
    assert not silero_rescue({"speech": 0.0, "pmax": 0.6, "loud": 0.34})
    # 响但模型完全不认（概率近零，比如持续噪声）→ 不救
    assert not silero_rescue({"speech": 0.0, "pmax": 0.05, "loud": 3.0})
    # 本来就判有声的不走复核
    assert not silero_rescue({"speech": 1.0, "pmax": 0.9, "loud": 2.0})


def test_second_pass_louder_gain_constants_1221():
    """12-21 22:37 轻声那段：第二遍增益目标比第一遍高、上限更大。"""
    from closecrab.utils import stt
    assert stt.SILERO_LOUD_TARGET_DBFS > stt.SILERO_TARGET_DBFS
    assert stt.SILERO_LOUD_MAX_GAIN_DB >= stt.SILERO_MAX_GAIN_DB
