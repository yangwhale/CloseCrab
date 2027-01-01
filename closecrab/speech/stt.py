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
import threading
from pathlib import Path

log = logging.getLogger("closecrab.utils.stt")

# ── 整段静音判定（STT 之前）：Silero VAD ────────────────────────────────
#
# 2026-12-07 实测：App 按住说话只开了麦没说话，Gemini 把这段静音「转写」成一大段
# 介绍 Claude Code 的解说词 —— 大模型做语音识别的典型幻觉：没有人声时它照样要输出点什么。
# 所以在调 STT 之前先判一次「这段里有没有人说话」，没有就直接判「没听到声音」，不让模型有机会编。
#
# 2026-12-20 起用 Silero VAD（LiveKit `livekit-plugins-silero` 自带的 `silero_vad.onnx`）判，
# 替掉原来的能量门（20 ms 帧 p95 ≥ -45 dBFS 且 p95−p10 ≥ 4 dB）。能量门拦不住手机录的静音：
# 自动增益把安静房间的底噪放大到 p95 过门槛，真正判无人声全靠转写模型返回空。
# 离线对照（12-07～12-20 的 App 语音：转写非空 492 段、能量门放过但转写为空 6 段、
# 短按却被转写成整段讲稿的幻觉 4 段）下，现在这套参数：
#   空 6/6、幻觉 4/4 全拦下，误拦真内容 2/492（「谢谢」1.3 s、「进度如何了」3.0 s）。
# 插件默认参数（不拉增益、进入门 0.5）误拦 19/492，其中有 24～55 s 的长段 —— 偏小声的录音
# Silero 概率上不去，所以**先把增益拉到统一电平、再用 0.35 的进入门**。
#
# 只用 onnxruntime 直接读模型文件，**不 import livekit.agents**（那一下 RSS 涨 100 MB 以上）；
# 判定状态机照抄插件 `vad.py` 的 `_main_task`（平滑 0.35、退出门 = 进入门 − 0.15、
# 连续 0.05 s 记开始、连续静音 0.55 s 记结束）。10 s 录音推理约 35 ms，单线程。
# Silero 用不了（别的机器没装 `deploy.sh --voice`、模型文件缺失）就**不拦**，当有声送转写，
# 打 warning —— 不退回能量门。真没人声时转写模型也会返回空，只是多一次调用。

#: 解码采样率。Silero 只收 8k / 16k；chirp3 / T1 也用它。
VAD_RATE = 16000
#: 送 Silero 前把 20 ms 帧 RMS 的 95 分位拉到这个电平（只放大不缩小）…
SILERO_TARGET_DBFS = -20.0
#: …最多放大这么多 dB。离线对照里那 6 段转写为空的录音放大后 Silero 仍检出 0 s，放大没把底噪变成人声。
SILERO_MAX_GAIN_DB = 30.0
#: 平滑后概率 ≥ 这个算进入「在说话」（插件默认 0.5）。
SILERO_ACTIVATION = 0.35
#: 检出的语音段加起来短于这个（秒）⇒ 无人声。
SILERO_MIN_SPEECH_SECONDS = 0.2
#: Silero 判「无人声」时的复核（2026-12-21 22:00，Chris：「明明是有声音的」）：
#: 外接麦录的两段（最高概率 0.35 / 0.61、检出 0.00 / 0.10 s）被拦，实际有话、转写也能出字。
#: 这类录音响度够（20 ms 帧 RMS 高于 -35 dBFS 的累计 0.76–0.80 s），只是 Silero 打分偏低。
#: 所以「Silero 说没人声，但响的帧累计够长、概率也不是零」就照样送转写 —— 真没人声时转写会返回空，
#: 代价只是多一次调用。tests/testdata/stt_silence 的四段反例这个量最多 0.34 s（敲击），留了余量。
SILERO_RESCUE_LOUD_DBFS = -35.0
SILERO_RESCUE_LOUD_SECONDS = 0.6
SILERO_RESCUE_MIN_PMAX = 0.25
#: 以下照插件默认。
_SILERO_DEACTIVATION = max(SILERO_ACTIVATION - 0.15, 0.01)
_SILERO_MIN_SPEECH_START = 0.05
_SILERO_MIN_SILENCE = 0.55
_SILERO_ALPHA = 0.35
_SILERO_WINDOW = 512          # 16 kHz 下 32 ms 一窗
_SILERO_CONTEXT = 64
_GAIN_FRAME_MS = 20

_silero_lock = threading.Lock()
_silero_sess = None
_silero_err: str | None = None


def _silero_model_path() -> str:
    """模型文件：`SILERO_VAD_ONNX` 环境变量优先，否则用 livekit-plugins-silero 包里那份。
    用 `find_spec` 找包目录 —— 不执行插件的 `__init__`（它会拉起整个 livekit.agents）。"""
    import os
    env = os.environ.get("SILERO_VAD_ONNX")
    if env:
        return env
    import importlib.util
    spec = importlib.util.find_spec("livekit.plugins.silero")
    if spec is None or not spec.submodule_search_locations:
        raise FileNotFoundError("没装 livekit-plugins-silero")
    return os.path.join(list(spec.submodule_search_locations)[0], "resources", "silero_vad.onnx")


def _silero_session():
    """懒加载 ONNX session（全进程一份，线程安全）。加载失败返回 None，原因记在 `_silero_err`，之后不再重试。"""
    global _silero_sess, _silero_err
    if _silero_sess is not None or _silero_err is not None:
        return _silero_sess
    with _silero_lock:
        if _silero_sess is not None or _silero_err is not None:
            return _silero_sess
        try:
            import os
            import onnxruntime as ort
            path = _silero_model_path()
            if not os.path.isfile(path):
                raise FileNotFoundError(f"模型文件不存在: {path}")
            opts = ort.SessionOptions()
            opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
            opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            _silero_sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"], sess_options=opts)
            log.info("Silero VAD 已加载: %s", path)
        except Exception as e:  # noqa: BLE001
            _silero_err = f"{type(e).__name__}: {e}"
            log.warning("Silero VAD 加载失败（静音判定停用，所有语音直接送转写）: %s", _silero_err)
    return _silero_sess


def _p95_frame_dbfs(x) -> float:
    """int16 numpy 数组 → 20 ms 帧 RMS dBFS 的 95 分位（不到一帧返回 -120）。"""
    import numpy as np
    n = VAD_RATE * _GAIN_FRAME_MS // 1000
    k = len(x) // n
    if k == 0:
        return -120.0
    rms = np.sqrt((x[: k * n].astype(np.float64).reshape(k, n) ** 2).mean(axis=1))
    db = np.where(rms > 0, 20 * np.log10(np.maximum(rms, 1e-12) / 32768.0), -120.0)
    db.sort()
    return float(db[min(k - 1, max(0, int(round(0.95 * (k - 1)))))])


#: 第一遍判无人声时再跑一遍，增益拉得更狠（2026-12-21 22:37，Chris：「他是轻声说话的」）：
#: 117 那段轻声「那个 Tommy 活得好好的呢，你去派他干活」第一遍（拉到 -20 dBFS、+11 dB）检出 0 s，
#: 拉到 -10 dBFS（+21 dB）检出 1.34 s。tests/testdata 四段反例两遍都是 0 s。
SILERO_LOUD_TARGET_DBFS = -10.0
SILERO_LOUD_MAX_GAIN_DB = 40.0


def silero_speech(pcm: bytes, target_dbfs: float = None, max_gain_db: float = None) -> dict | None:
    """16 kHz 单声道 s16le → Silero 检出结果；Silero 用不了返回 None。

    返回 `{"dur", "speech", "segments", "pmax", "gain_db"}`：总时长、语音段加起来的秒数、段数、
    平滑前的最高概率、送模型前加的增益。
    """
    sess = _silero_session()
    if sess is None:
        return None
    import numpy as np
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16)
    target_dbfs = SILERO_TARGET_DBFS if target_dbfs is None else target_dbfs
    max_gain_db = SILERO_MAX_GAIN_DB if max_gain_db is None else max_gain_db
    gain_db = min(max(target_dbfs - _p95_frame_dbfs(x), 0.0), max_gain_db)
    f = x.astype(np.float32) * np.float32(10 ** (gain_db / 20))
    f = np.clip(f, -32768, 32767).astype(np.int16).astype(np.float32) / 32767.0   # 插件按 int16 max 归一
    state = np.zeros((2, 1, 128), dtype=np.float32)
    ctx = np.zeros((1, _SILERO_CONTEXT), dtype=np.float32)
    sr = np.array(VAD_RATE, dtype=np.int64)
    win_s = _SILERO_WINDOW / VAD_RATE
    smooth = None
    speaking, sp_acc, sil_acc, start, t = False, 0.0, 0.0, 0.0, 0.0
    pmax, segs = 0.0, []
    for i in range(0, len(f) - _SILERO_WINDOW + 1, _SILERO_WINDOW):
        inp = np.concatenate([ctx, f[None, i:i + _SILERO_WINDOW]], axis=1)
        out, state = sess.run(None, {"input": inp, "state": state, "sr": sr})
        ctx = inp[:, -_SILERO_CONTEXT:]
        p = float(out.item())
        pmax = max(pmax, p)
        smooth = p if smooth is None else _SILERO_ALPHA * smooth + (1 - _SILERO_ALPHA) * p
        t += win_s
        if smooth >= SILERO_ACTIVATION or (speaking and smooth > _SILERO_DEACTIVATION):
            sp_acc += win_s
            sil_acc = 0.0
            if not speaking and sp_acc >= _SILERO_MIN_SPEECH_START:
                speaking, start = True, t - sp_acc
        else:
            sil_acc += win_s
            sp_acc = 0.0
            if speaking and sil_acc >= _SILERO_MIN_SILENCE:
                speaking = False
                segs.append((start, t - sil_acc))
    if speaking:
        segs.append((start, t))
    return {"dur": len(x) / VAD_RATE, "speech": sum(b - a for a, b in segs), "segments": len(segs),
            "pmax": pmax, "gain_db": gain_db, "loud": _loud_seconds(x)}


def _loud_seconds(x, dbfs: float = None) -> float:
    """int16 numpy 数组里 20 ms 帧 RMS 高于 `dbfs` 的帧累计秒数（原始电平，不加增益）。"""
    import numpy as np
    dbfs = SILERO_RESCUE_LOUD_DBFS if dbfs is None else dbfs
    n = VAD_RATE * _GAIN_FRAME_MS // 1000
    k = len(x) // n
    if k == 0:
        return 0.0
    rms = np.sqrt((x[: k * n].astype(np.float64).reshape(k, n) ** 2).mean(axis=1))
    thr = 32768.0 * 10 ** (dbfs / 20)
    return float((rms > thr).sum()) * _GAIN_FRAME_MS / 1000


def silero_rescue(r: dict) -> bool:
    """Silero 判无人声时要不要照样送转写：响的帧累计够长、最高概率不是零。"""
    return (r.get("speech", 0.0) < SILERO_MIN_SPEECH_SECONDS
            and r.get("loud", 0.0) >= SILERO_RESCUE_LOUD_SECONDS
            and r.get("pmax", 0.0) >= SILERO_RESCUE_MIN_PMAX)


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


def pcm_voice_verdict(pcm: bytes, info: dict | None = None):
    """s16le 字节判有没有人声。True / False；Silero 用不了返回 None（调用方当有声）。
    给了 `info` 就填 `sure`（Silero 自己判出有人声，不是「响度够、先放过去」那种）和 `speech`（人声秒数）。
    **每段都打一行日志**（时长、语音秒数、段数、最高概率、结论）—— 判错时复盘靠它。"""
    try:
        r = silero_speech(pcm)
    except Exception as e:  # noqa: BLE001
        log.warning("静音判定：Silero 推理出错，不拦、直接送转写 (%.1fs): %s", len(pcm) / 2 / VAD_RATE, e)
        return None
    if r is None:
        log.warning("静音判定：Silero 不可用，不拦、直接送转写 (%.1fs): %s", len(pcm) / 2 / VAD_RATE, _silero_err)
        return None
    voiced = r["speech"] >= SILERO_MIN_SPEECH_SECONDS
    if info is not None:
        info.update(sure=voiced, speech=r["speech"])
    if not voiced:
        try:
            r2 = silero_speech(pcm, SILERO_LOUD_TARGET_DBFS, SILERO_LOUD_MAX_GAIN_DB)
        except Exception as e:  # noqa: BLE001
            log.warning("静音判定：第二遍（拉大增益）推理出错，按第一遍: %s", e)
            r2 = None
        if r2 is not None and r2["speech"] >= SILERO_MIN_SPEECH_SECONDS:
            log.info("静音判定：第一遍无人声（语音 %.2fs、最高概率 %.2f、增益 +%.0f dB），拉大增益后有声"
                     "（语音 %.2fs / %d 段、最高概率 %.2f、增益 +%.0f dB）—— 轻声说话",
                     r["speech"], r["pmax"], r["gain_db"], r2["speech"], r2["segments"], r2["pmax"], r2["gain_db"])
            if info is not None:
                info.update(sure=True, speech=r2["speech"])
            return True
    rescued = not voiced and silero_rescue(r)
    log.info("静音判定：%s (%.1fs, 语音 %.2fs / %d 段, 最高概率 %.2f, 增益 +%.0f dB, 响 %.2fs, 门槛 语音>=%.1fs)",
             "有声" if voiced else ("无人声但响度够，照样送转写" if rescued else "无人声"),
             r["dur"], r["speech"], r["segments"], r["pmax"], r["gain_db"], r.get("loud", 0.0),
             SILERO_MIN_SPEECH_SECONDS)
    return voiced or rescued


def audio_has_voice(file_path: str, info: dict | None = None):
    """解码音频文件判有没有人声。返回 True / False；判不了（ffmpeg 失败、Silero 用不了）返回 None，
    调用方当有声处理。"""
    pcm = decode_pcm16k(file_path)
    if pcm is None:
        return None
    return pcm_voice_verdict(pcm, info)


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

    def transcribe_checked(self, file_path: str, on_voiced=None) -> tuple[str, str]:  # noqa: ANN001
        """先判有没有人声，再转写。返回 `(文字, 状态)`，状态是：

        - `"ok"`：转出了文字
        - `"no_voice"`：没人声 —— Silero 判出整段没人说话（**不调 STT**），或者 STT 按提示词返回了空
        - `"failed"`：主引擎和 fallback 全都抛了异常

        飞书语音消息和 App 按住说话（`cc.voice`）都走这个。调用方对 `no_voice` 回一句
        「没听到声音」、**不注入对话** —— 让 bot 去回答一段幻觉出来的话比不回答糟得多。

        `on_voiced(人声秒数)`：确定有人声、还没开始转写时调一次（本线程）。拿不准的（响度够先放过去、Silero 用不了）不调。
        """
        info: dict = {}
        if audio_has_voice(file_path, info) is False:
            return "", "no_voice"
        if on_voiced is not None and info.get("sure"):
            try:
                on_voiced(float(info.get("speech") or 0.0))
            except Exception as e:  # noqa: BLE001
                log.warning("on_voiced 回调异常: %s", e)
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
            "Anthropic OpenAI DeepSeek 通义千问 飞书"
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

    原来是 `FeishuChannel._archive_voice_corpus`（现名 `HostChannel`）（飞书语音消息、App 按住说话共用）。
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