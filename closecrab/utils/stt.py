# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Speech-to-Text engine abstraction.

Extracted from bot.py, supports Gemini / Chirp2 / Whisper with automatic fallback.
No Discord or Channel dependencies.
"""

import logging
import re
from pathlib import Path

log = logging.getLogger("closecrab.utils.stt")

# ── 整段静音判定（STT 之前） ─────────────────────────────────────────────
#
# 2026-12-07 实测：App 按住说话只开了麦没说话，Gemini 把这段静音「转写」成一大段
# 介绍 Claude Code 的解说词 —— 大模型做语音识别的典型幻觉：没有人声时它照样要输出点什么。
# 所以在调 STT 之前先看一眼能量，整段没有人声就直接判「没听到声音」，不让模型有机会编。
#
# 判据只用能量（不引新依赖、不做真正的 VAD），两条都满足才算「有人声」：
#   1. 最响的那些帧（95 分位）不低于 VOICE_MIN_DBFS —— 排除静音和底噪；
#   2. 最响帧比最安静帧（10 分位）高出 VOICE_MIN_DYNAMIC_DB —— 排除「一直很响但没起伏」的
#      稳态噪声（风扇、白噪声）。人说话有音节起伏、句间停顿，帧能量的起伏远大于这个数。
# 宁可放过（交给 STT，提示词那层还会兜），不可错杀：判不了（解码失败）时一律当有声。

#: 帧长。20 ms 是语音处理的惯用帧长，一个音节 100–300 ms，能分辨出起伏。
VAD_FRAME_MS = 20
#: 95 分位帧 RMS 低于这个当没有人声。正常对着手机说话帧 RMS 在 -30 ~ -10 dBFS；
#: 安静房间的底噪在 -60 ~ -50 dBFS。-45 留在两者中间，偏向放过。
VOICE_MIN_DBFS = -45.0
#: 95 分位比 10 分位至少高这么多 dB 才算有起伏。稳态噪声的帧能量起伏只有 1–3 dB。
#: 2026-12-09 08:17 / 08:19 实测：Chris 在嘈杂环境里说话，底噪很响（p10 约 -22 dBFS），
#: 两段正常说话的起伏只有 7.4 / 7.6 dB，被 8 dB 门槛误判成「无人声」直接丢掉。
#: 降到 4 dB：仍高于稳态噪声的 1–3 dB；真没人声时 chirp_3 会返回空，这道门只是省一次调用。
VOICE_MIN_DYNAMIC_DB = 4.0
#: 解码采样率。只看能量，16 kHz 足够。
VAD_RATE = 16000


def _percentile(sorted_vals: list, q: float) -> float:
    if not sorted_vals:
        return float("-inf")
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def frame_dbfs(samples, rate: int = VAD_RATE, frame_ms: int = VAD_FRAME_MS) -> list:
    """s16 采样序列 → 每帧 RMS 的 dBFS（满幅 32768 = 0 dBFS；全零帧记 -120）。"""
    import math
    n = max(1, rate * frame_ms // 1000)
    out = []
    for i in range(0, len(samples) - n + 1, n):
        acc = 0
        for v in samples[i:i + n]:
            acc += v * v
        rms = math.sqrt(acc / n)
        out.append(20 * math.log10(rms / 32768.0) if rms > 0 else -120.0)
    return out


def pcm_has_voice(samples, rate: int = VAD_RATE) -> bool:
    """纯函数：这段 s16 单声道采样里有没有人声（按上面两条能量判据）。"""
    db = sorted(frame_dbfs(samples, rate))
    if not db:
        return False
    loud, quiet = _percentile(db, 0.95), _percentile(db, 0.10)
    return loud >= VOICE_MIN_DBFS and (loud - quiet) >= VOICE_MIN_DYNAMIC_DB


def decode_pcm16k(file_path: str):
    """任意音频 → 16 kHz 单声道 s16le 字节。失败返回 None。"""
    import shutil
    import subprocess
    try:
        # 绝对路径 + close_fds=False → 走 posix_spawn，避开 macOS fork 带 gRPC 线程的崩溃
        # （详见 voice/livekit_out.py `_encode_reply_m4a`）。
        r = subprocess.run(
            [shutil.which("ffmpeg") or "ffmpeg", "-nostdin", "-loglevel", "error", "-i", file_path,
             "-ac", "1", "-ar", str(VAD_RATE), "-f", "s16le", "-"],
            capture_output=True, timeout=30, check=True, close_fds=False,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("解码失败: %s", e)
        return None
    pcm = r.stdout
    return pcm[: len(pcm) // 2 * 2]


def pcm_voice_verdict(pcm: bytes) -> bool:
    """s16le 字节判有没有人声，**每段都打一行日志**（时长、p95、p10、结论）—— 判错时复盘靠它。"""
    import array
    samples = array.array("h")
    samples.frombytes(pcm)
    db = sorted(frame_dbfs(samples))
    voiced = pcm_has_voice(samples)
    log.info("静音判定：%s (%.1fs, p95=%.1f dBFS, p10=%.1f dBFS, 门槛 p95>=%.0f 且起伏>=%.0f dB)",
             "有声" if voiced else "无人声", len(samples) / VAD_RATE,
             _percentile(db, 0.95), _percentile(db, 0.10), VOICE_MIN_DBFS, VOICE_MIN_DYNAMIC_DB)
    return voiced


def audio_has_voice(file_path: str):
    """解码音频文件判有没有人声。返回 True / False；判不了（ffmpeg 失败等）返回 None，调用方当有声处理。

    ⚠️ 2026-12-07 实测这道能量门**拦不住手机录的静音**：手机麦克风的自动增益把安静房间的底噪
    放大到 p95 过 -45、起伏也过 8 dB。所以它只是「省一次调用」的前置，真正判无人声靠
    chirp_3（静音、白噪声都返回空，见 `_transcribe_chirp3`）。
    """
    pcm = decode_pcm16k(file_path)
    if pcm is None:
        return None
    return pcm_voice_verdict(pcm)


#: 模型被要求「没有人声就输出空字符串」时，偶尔会把这句话字面输出。这些都当空。
_EMPTY_ECHOES = {'""', "''", "“”", "空字符串", "空", "（空）", "(空)", "(empty)", "empty", "[]", "无"}


def normalize_transcript(text) -> str:
    t = (text or "").strip()
    return "" if t in _EMPTY_ECHOES else t


_chirp_adaptation_cache = None
_chirp_adaptation_key = None
_chirp_phrases_mod = None
_chirp_clients: dict = {}


def _load_chirp_phrases_mod():
    global _chirp_phrases_mod
    if _chirp_phrases_mod is None:
        import importlib.util
        import os
        # 直接按文件加载，不 import closecrab.voice 包（那个包的模块会拉 livekit 依赖）。
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "voice", "chirp_phrases.py")
        spec = importlib.util.spec_from_file_location("_cc_chirp_phrases", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _chirp_phrases_mod = mod
    return _chirp_phrases_mod


def _chirp_adaptation():
    """内置术语表 ＋ 学习词表 → SpeechAdaptation。

    内置那份在 `closecrab/voice/chirp_phrases.py`（跟实时语音那条同一份）；学习词表是
    `scripts/stt-learn.py` 写的 `~/.closecrab/stt_learned_phrases.json`。**按学习词表的
    mtime 热加载**：文件一变，下一条语音就用新词表，不用重启 bot。每次只多一次 stat。
    """
    global _chirp_adaptation_cache, _chirp_adaptation_key
    import os
    from google.cloud.speech_v2.types import cloud_speech
    mod = _load_chirp_phrases_mod()
    lpath = mod.learned_path()
    try:
        st = os.stat(lpath)
        key = (lpath, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (lpath, None, None)
    if _chirp_adaptation_cache is None or key != _chirp_adaptation_key:
        merged = mod.merged_phrases()
        phrases = []
        for value, boost in merged:
            kw = {"value": value}
            if boost is not None:
                kw["boost"] = float(boost)
            phrases.append(cloud_speech.PhraseSet.Phrase(**kw))
        _chirp_adaptation_cache = cloud_speech.SpeechAdaptation(phrase_sets=[
            cloud_speech.SpeechAdaptation.AdaptationPhraseSet(
                inline_phrase_set=cloud_speech.PhraseSet(phrases=phrases, boost=10.0))])
        if _chirp_adaptation_key is not None:
            log.info("Chirp 热词已重载：%d 条（学习词表 %s）", len(phrases), lpath)
        _chirp_adaptation_key = key
    return _chirp_adaptation_cache


_t1_vocab_cache = None
_t1_vocab_key = None


def _t1_vocabulary() -> list[str]:
    """Transcribe 1 的 custom_vocabulary：跟 Chirp 3 同一份词表（内置优先 ＋ 学习词表），截到 1000 条。

    按学习词表 mtime 热加载，跟 `_chirp_adaptation()` 一样改了文件下一条语音就生效。
    Transcribe 1 不吃 boost，只要词本身。
    """
    global _t1_vocab_cache, _t1_vocab_key
    import os
    mod = _load_chirp_phrases_mod()
    lpath = mod.learned_path()
    try:
        st = os.stat(lpath)
        key = (lpath, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (lpath, None, None)
    if _t1_vocab_cache is None or key != _t1_vocab_key:
        _t1_vocab_cache = [v for v, _ in mod.merged_phrases()][:1000]
        if _t1_vocab_key is not None:
            log.info("Transcribe 1 词表已重载：%d 条", len(_t1_vocab_cache))
        _t1_vocab_key = key
    return _t1_vocab_cache


# Lazy-loaded model singletons
_whisper_model = None
_funasr_model = None


class STTEngine:
    """语音转文字引擎，支持 Gemini / Chirp2 / Whisper 三种后端 + fallback chain。

    Args:
        engine: 引擎选择 - "gemini" (默认) / "chirp2" / "whisper" / "whisper:large" 等
        project: GCP project ID (Chirp2 / Gemini 需要)
        location: GCP location (Chirp2 需要，Gemini 固定用 global)
        whisper_model: Whisper 模型大小，默认 "medium"
    """

    def __init__(
        self,
        engine: str = "gemini",
        project: str = None,
        location: str = "us-central1",
        whisper_model: str = "medium",
    ):
        self._engine = engine
        if project is None:
            from ..constants import G
            project = G.GCP_PROJECT
        self._project = project
        self._location = location
        # whisper:large 格式支持
        if engine.startswith("whisper:") and ":" in engine:
            self._whisper_model_name = engine.split(":", 1)[1]
        else:
            self._whisper_model_name = whisper_model

    def transcribe(self, file_path: str) -> str:
        """根据配置选择引擎转写，含 fallback chain。失败和无人声都返回空串（老接口）。"""
        return self._transcribe_with_fallback(file_path)[0]

    def transcribe_checked(self, file_path: str) -> tuple[str, str]:
        """先判有没有人声，再转写。返回 `(文字, 状态)`，状态是：

        - `"ok"`：转出了文字
        - `"no_voice"`：没人声 —— 能量判据判出整段静音（**不调 STT**），或者 STT 按提示词返回了空
        - `"failed"`：主引擎和 fallback 全都抛了异常

        飞书语音消息和 App 按住说话（`cc.voice`）都走这个。调用方对 `no_voice` 回一句
        「没听到声音」、**不注入对话** —— 让 bot 去回答一段幻觉出来的话比不回答糟得多。
        """
        if audio_has_voice(file_path) is False:
            return "", "no_voice"
        text, failed = self._transcribe_with_fallback(file_path)
        if failed:
            return "", "failed"
        text = normalize_transcript(text)
        return (text, "ok") if text else ("", "no_voice")

    def _transcribe_with_fallback(self, file_path: str) -> tuple[str, bool]:
        """返回 `(文字, 是否全部失败)`。

        Fallback 顺序: 主引擎 -> Chirp2 -> Whisper (gemini 主引擎时)
                       主引擎 -> Whisper (chirp2 主引擎时)
        **只在异常时 fallback**：主引擎正常返回空（没人声）就是结果，不去问下一个 ——
        Whisper 在静音上最爱编。
        """
        try:
            if self._engine.startswith("whisper"):
                return self._transcribe_whisper(file_path), False
            elif self._engine == "gemini":
                return self._transcribe_gemini(file_path), False
            elif self._engine == "chirp3":
                return self._transcribe_chirp3(file_path), False
            elif self._engine == "transcribe1":
                return self._transcribe_t1(file_path), False
            elif self._engine == "funasr":
                return self._transcribe_funasr(file_path), False
            else:
                return self._transcribe_chirp2(file_path), False
        except Exception as e:
            log.warning(f"Transcription failed ({self._engine}): {e}")
            # fallback chain
            if self._engine == "transcribe1":
                # 主引擎抛异常才兜底到 Chirp 3（返回空 = 没人声，不兜底）。不再往大模型兜：会编。
                log.info("Falling back to Chirp 3...")
                try:
                    return self._transcribe_chirp3(file_path), False
                except Exception as e2:
                    log.warning(f"Chirp 3 fallback also failed: {e2}")
                return "", True
            if self._engine == "chirp3":
                # chirp3 出错（不是返回空）才兜底到 Gemini。返回空 = 没人声，不兜底 ——
                # 兜底给大模型就又给了它编的机会。
                log.info("Falling back to Gemini...")
                try:
                    return self._transcribe_gemini(file_path), False
                except Exception as e2:
                    log.warning(f"Gemini fallback also failed: {e2}")
                return "", True
            if self._engine == "gemini":
                log.info("Falling back to Chirp 2...")
                try:
                    return self._transcribe_chirp2(file_path), False
                except Exception as e2:
                    log.warning(f"Chirp 2 fallback also failed: {e2}")
            if not self._engine.startswith("whisper"):
                log.info("Falling back to Whisper...")
                try:
                    return self._transcribe_whisper(file_path), False
                except Exception as e2:
                    log.warning(f"Whisper fallback also failed: {e2}")
            return "", True

    def _transcribe_whisper(self, file_path: str) -> str:
        """用本地 Whisper 模型转写音频文件。"""
        global _whisper_model
        import whisper

        if _whisper_model is None:
            log.info(f"Loading Whisper {self._whisper_model_name} model (first time)...")
            _whisper_model = whisper.load_model(self._whisper_model_name)
            log.info("Whisper model loaded.")

        result = _whisper_model.transcribe(file_path, language=None)
        text = result.get("text", "").strip()
        lang = result.get("language", "unknown")
        log.info(f"Whisper transcribed ({lang}): {text[:100]}...")
        return text

    def _transcribe_chirp2(self, file_path: str) -> str:
        """用 Google Cloud Speech-to-Text v2 (Chirp 2) 转写音频文件。"""
        from google.cloud.speech_v2 import SpeechClient
        from google.cloud.speech_v2.types import cloud_speech

        client = SpeechClient(
            client_options={"api_endpoint": f"{self._location}-speech.googleapis.com"}
        )

        with open(file_path, "rb") as f:
            audio_content = f.read()

        config = cloud_speech.RecognitionConfig(
            auto_decoding_config=cloud_speech.AutoDetectDecodingConfig(),
            language_codes=["cmn-Hans-CN"],
            model="chirp_2",
            denoiser_config=cloud_speech.DenoiserConfig(
                denoise_audio=True,
                snr_threshold=10.0,
            ),
            adaptation=cloud_speech.SpeechAdaptation(
                phrase_sets=[
                    cloud_speech.SpeechAdaptation.AdaptationPhraseSet(
                        inline_phrase_set=cloud_speech.PhraseSet(phrases=[
                            {"value": "Claude Code"},
                            {"value": "Chirp"},
                            {"value": "Whisper"},
                            {"value": "TPU"},
                            {"value": "GPU"},
                            {"value": "B200"},
                            {"value": "H100"},
                            {"value": "A100"},
                            {"value": "SGLang"},
                            {"value": "vLLM"},
                            {"value": "GCP"},
                            {"value": "Discord"},
                            {"value": "Gemini"},
                            {"value": "sglang"},
                            {"value": "MIG"},
                            {"value": "GKE"},
                            {"value": "Spot"},
                            {"value": "HBM"},
                        ])
                    )
                ]
            ),
        )
        request = cloud_speech.RecognizeRequest(
            recognizer=f"projects/{self._project}/locations/{self._location}/recognizers/_",
            config=config,
            content=audio_content,
        )

        response = client.recognize(request=request)
        texts = []
        for result in response.results:
            if result.alternatives:
                texts.append(result.alternatives[0].transcript)
        text = " ".join(texts).strip()
        log.info(f"Chirp 2 transcribed: {text[:100]}...")
        return text

    def _transcribe_chirp3(self, file_path: str) -> str:
        """Speech-to-Text v2 的 chirp_3（同步 recognize），带 `chirp_phrases` 术语提示。

        2026-12-07 换上它的理由：Gemini 是大模型，没人声时会编（静音、底噪都被编成过一大段
        Claude Code 的「教程」）；chirp_3 是正经 ASR，纯静音、-35 / -25 dB 白噪声都返回空串，
        真实语音反而转得更准（「CCTW」都对）。**返回空 = 没人声**，调用方不兜底。

        - location 默认 `us`（`CHIRP3_LOCATION` 可改）：chirp_3 中文在 asia-southeast1 已返回 403
          「no longer generally available」
        - 先用 ffmpeg 解成 16 kHz LINEAR16 再送，不依赖服务端认不认 m4a
        - 同步 recognize 上限 60 秒音频；超了抛异常走 Gemini 兜底（App 最长录 120 秒）
        """
        import os
        from google.api_core.client_options import ClientOptions
        from google.cloud import speech_v2
        from google.cloud.speech_v2.types import cloud_speech

        pcm = decode_pcm16k(file_path)
        if pcm is None:
            raise RuntimeError("chirp3: 解码失败")
        if len(pcm) == 0:
            return ""
        if len(pcm) > 60 * VAD_RATE * 2:
            raise RuntimeError(f"chirp3: 音频 {len(pcm) / VAD_RATE / 2:.0f}s 超过同步识别 60s 上限")

        loc = os.environ.get("CHIRP3_LOCATION", "us")
        # 客户端复用：每次新建要重做 gRPC 握手，实测多 0.5 s 上下。
        key = (loc, self._project)
        client = _chirp_clients.get(key)
        if client is None:
            client = speech_v2.SpeechClient(client_options=ClientOptions(
                api_endpoint=f"{loc}-speech.googleapis.com", quota_project_id=self._project))
            _chirp_clients[key] = client
        config = cloud_speech.RecognitionConfig(
            explicit_decoding_config=cloud_speech.ExplicitDecodingConfig(
                encoding=cloud_speech.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=VAD_RATE, audio_channel_count=1),
            language_codes=["cmn-Hans-CN"],
            model="chirp_3",
            features=cloud_speech.RecognitionFeatures(enable_automatic_punctuation=True),
            adaptation=_chirp_adaptation(),
        )
        resp = client.recognize(request=cloud_speech.RecognizeRequest(
            recognizer=f"projects/{self._project}/locations/{loc}/recognizers/_",
            config=config, content=pcm))
        text = "".join(r.alternatives[0].transcript for r in resp.results if r.alternatives).strip()
        log.info(f"Chirp 3 transcribed: {text[:100]}..." if text else "Chirp 3 transcribed: <无人声>")
        return text

    def _transcribe_t1(self, file_path: str) -> str:
        """Gemini Transcribe 1（`gemini-transcribe-1`，verbatim 模式）＋ 热词表。

        2026-12-16 换上它（Chris 拍板）：同一批 65 条真实录音，术语错 13/110，Chirp 3 错 29/98；
        中位延迟约 1.1 s（Chirp 3 约 3.5 s），且没有同步识别的 60 s 上限。纯静音 / 噪声返回空串，
        跟 Chirp 3 一样「返回空 = 没人声」。**只用 verbatim**：smart 模式会改写原话，实测 65 条里
        10 条改了意思（尤其句中改口），bot 要的是原话。

        - Vertex 上只有 `location="us"` 能调（global 404），`TRANSCRIBE1_LOCATION` 可改
        - 热词跟 Chirp 3 同一份（内置 ＋ 学习词表，按学习词表 mtime 热加载），上限 1000 条
        - 先解成 16 kHz 单声道 WAV 再送，不依赖服务端认不认 m4a / ogg
        """
        import io
        import os
        import wave
        from google import genai
        from google.genai import types

        pcm = decode_pcm16k(file_path)
        if pcm is None:
            raise RuntimeError("transcribe1: 解码失败")
        if len(pcm) == 0:
            return ""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(VAD_RATE)
            w.writeframes(pcm)

        loc = os.environ.get("TRANSCRIBE1_LOCATION", "us")
        key = ("t1", loc, self._project)
        client = _chirp_clients.get(key)
        if client is None:
            client = genai.Client(vertexai=True, project=self._project, location=loc)
            _chirp_clients[key] = client
        resp = client.models.generate_content(
            model=os.environ.get("TRANSCRIBE1_MODEL", "gemini-transcribe-1"),
            contents=[types.Part.from_bytes(data=buf.getvalue(), mime_type="audio/wav")],
            config=types.GenerateContentConfig(
                audio_transcription_config=types.AudioTranscriptionConfig(
                    language_codes=["cmn-Hans-CN"], custom_vocabulary=_t1_vocabulary())))
        text = (resp.text or "").strip()
        log.info(f"Transcribe 1 transcribed: {text[:100]}..." if text else "Transcribe 1 transcribed: <无人声>")
        return text

    def _transcribe_gemini(self, file_path: str) -> str:
        """用 Gemini 3 Flash 多模态模型转写音频文件（理解语义，自动纠正同音字）。"""
        from google import genai
        from google.genai import types

        from .genai_gateway import gateway_client, gateway_enabled

        if gateway_enabled():
            # GOOGLE_GEMINI_BASE_URL 设了 → 走 Gemini-API 兼容网关（api key 模式），不碰 Vertex
            client = gateway_client()
        else:
            client = genai.Client(
                vertexai=True,
                project=self._project,
                location="global",
            )

        with open(file_path, "rb") as f:
            audio_bytes = f.read()

        # 检测 mime type
        suffix = Path(file_path).suffix.lower()
        mime_map = {
            ".ogg": "audio/ogg",
            ".wav": "audio/wav",
            ".mp3": "audio/mp3",
            ".m4a": "audio/mp4",
            ".webm": "audio/webm",
            ".flac": "audio/flac",
        }
        mime_type = mime_map.get(suffix, "audio/ogg")

        prompt = (
            "请将这段语音精确转录为简体中文文字。"
            "只输出转录文字，不要加任何解释、标点符号说明或额外内容。"
            # ⚠️ 别在这里举具体术语当例子（原来写了「GPU、TPU、Claude Code 等」）：
            # 2026-12-07 静音 / 底噪被编成的几段话全围着「Claude Code」转 —— 模型没东西可转时
            # 会顺着提示词里的词往下编。
            "英文技术术语保留英文原文。"
            # 2026-12-07：静音被「转写」成一大段无关解说词。没人声时必须明确允许它什么都不说。
            "如果音频里没有清晰的人声（只有静音、噪声、音乐），只输出空字符串，不要编造任何内容。"
        )
        audio_part = types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)
        text_part = types.Part.from_text(text=prompt)
        response = client.models.generate_content(
            model="gemini-3-flash-preview",
            contents=[
                types.Content(
                    parts=[audio_part, text_part],
                    role="user",
                )
            ],
            config=types.GenerateContentConfig(
                thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
            ),
        )

        # 没人声时模型按提示词输出空 —— response.text 可能是 None。这是正常结果不是故障，
        # 不能抛异常：一抛就走 fallback 链，而 Whisper 恰恰是静音上最爱编的那个。
        text = normalize_transcript(response.text)
        log.info(f"Gemini transcribed: {text[:100]}..." if text else "Gemini transcribed: <无人声>")
        return text

    def _transcribe_funasr(self, file_path: str) -> str:
        """用 FunASR SenseVoiceSmall 转写音频文件（中文优化，CPU 可跑）。"""
        from funasr import AutoModel
        global _funasr_model
        if _funasr_model is None:
            local_path = "/tmp/SenseVoiceSmall"
            import os
            model_id = local_path if os.path.exists(local_path) else "iic/SenseVoiceSmall"
            log.info("Loading FunASR SenseVoiceSmall model from %s...", model_id)
            _funasr_model = AutoModel(
                model=model_id,
                device="cpu",
            )
            log.info("FunASR model loaded.")

        _hotwords = (
            "Claude Code Gemini TPU GPU B200 H100 A100 vLLM SGLang "
            "GCP GKE Discord VS Code Whisper Chirp FunASR "
            "MaxText Qwen MoE HBM MFU Firestore LiveKit "
            "Docker Kubernetes PyTorch JAX TensorFlow "
            "Anthropic OpenAI DeepSeek 通义千问 飞书 蚂蚁"
        )
        result = _funasr_model.generate(input=file_path, hotword=_hotwords)
        if result and len(result) > 0 and "text" in result[0]:
            raw = result[0]["text"].strip()
            import re
            text = re.sub(r"<\|[^|]*\|>", "", raw).strip()
        else:
            text = ""
        log.info(f"FunASR transcribed: {text[:100]}...")
        return text


# ── 收到的语音存一份进语料目录（STT_AB_DEBUG=1 才开） ────────────────────────

def archive_voice_corpus(ogg_path: str) -> None:
    """把收到的一段语音存一份进语料目录，供离线三路 ASR 对比。

    原来是 `FeishuChannel._archive_voice_corpus`（飞书语音消息、App 按住说话共用）。
    2026-12-09 App 解耦：App 那条改由 LiveKit 通道直接调这里，不再借飞书；
    飞书那边的同名方法转调这里。**落点、文件名、json 字段一个没变**（含 `source: "feishu"`
    和 `feishu-<日期>` 目录 —— App 语音原来就是借飞书这条存的，落点照旧）。

    为什么需要这个：飞书语音走的是「手机本地录一段再上传」，Discord 语音走的是
    「实时双向通话」。2026-09-12 实测同一个人同一分钟里说同样的话，前者
    转写全对、后者退化成 8kHz 窄带 —— 因为双向通话会把蓝牙耳机踢进 HFP 免提模式。
    要把这个对比做实，就得两条路的原始音频都留得下来。

    落点跟 sidecar 的语料目录同构（NNN.wav + NNN.json，**先 wav 后 json**），
    voice-corpus-push.py 那个轮询进程就能原样接管，不用再写一套推送。
    """
    import os
    if os.environ.get("STT_AB_DEBUG") != "1":
        return
    try:
        import json
        import shutil as _shutil
        import subprocess
        import wave as _wave
        from datetime import datetime

        day = datetime.now().strftime("%Y%m%d")
        out_dir = os.path.expanduser(f"~/voice-regression/audio/feishu-{day}")
        os.makedirs(out_dir, exist_ok=True)
        seq = len([f for f in os.listdir(out_dir) if f.endswith(".wav")]) + 1
        wav_path = os.path.join(out_dir, f"{seq:03d}.wav")

        # 统一成 48k 单声道，跟 Discord 那条路的语料同规格，频谱才可比。
        subprocess.run(
            [_shutil.which("ffmpeg") or "ffmpeg", "-y", "-loglevel", "error", "-i", ogg_path,
             "-ac", "1", "-ar", "48000", wav_path],
            check=True, timeout=30, close_fds=False,   # posix_spawn，见上方解码处注释
        )
        with _wave.open(wav_path) as w:
            dur = w.getnframes() / w.getframerate()
        # json 最后写：轮询进程拿它当「wav 已经 close 完」的判据。
        with open(os.path.join(out_dir, f"{seq:03d}.json"), "w") as f:
            json.dump({"seq": seq, "dur_sec": round(dur, 1), "source": "feishu",
                       "wall": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, f)
        log.info("[voice-corpus] 飞书语音已存档: %s (%.1fs)", wav_path, dur)
    except Exception:
        # 存档失败绝不能影响转写本身 —— 它只是个旁路。
        log.warning("[voice-corpus] 飞书语音存档失败", exc_info=True)