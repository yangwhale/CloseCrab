"""Cloud Text-to-Speech 流式合成（Gemini 合成不出来时的兜底，默认音色 `cmn-CN-Chirp3-HD-Orus`），
以及这一段用哪个 TTS 后端：显式传参 > 覆盖文件 `~/.closecrab/tts-backend` > 环境变量 `DISCORD_TTS_BACKEND` > gemini。
"""

import asyncio
import audioop
import logging
import os
import re
import threading

log = logging.getLogger("closecrab.discord_voice_sidecar")


_EMOTION_TAG_RE = re.compile(r'\[(?:casually|friendly|warmly|amused|cheerfully|playful|'
                             r'thinking|realization|curiosity|confusion|contemplative|'
                             r'excitement|happy|seriously|suggestion|whispers|'
                             r'focus|neutral)\]\s*', re.IGNORECASE)


#: TTS 后端的**运行时覆盖**。⛔ 2026-09-21 加的，起因很具体：
#:   `DISCORD_TTS_BACKEND` 由 run.sh export，而 **run.sh 那个 wrapper 一跑就是好几天**
#:   —— exit-42 只是在同一个 shell 里重跑 python，**不会重新读 run.sh**。
#:   于是「改了 run.sh ＋ 自重启」看起来做完了，实际环境一点没变（实测中招）。
#:   ⭐ 判据：**配置的生效周期不能长于它的修改周期。**
#:     env var 的生效周期 ＝ wrapper 的寿命；而我们想按分钟切后端。两者对不上。
#:   ⚠️ 优先级：显式传参 > 覆盖文件 > 环境变量 > 默认。
_TTS_OVERRIDE_FILE = os.path.expanduser("~/.closecrab/tts-backend")


def _tts_backend_override() -> str:
    """读一次覆盖文件。**每次调用都读** —— 这样切后端不用重启任何东西。"""
    try:
        with open(_TTS_OVERRIDE_FILE, encoding="utf-8") as fh:
            v = fh.read().strip()
        return v if v in ("gemini", "qwen3", "cloud_tts") else ""
    except OSError:
        return ""


def _resolve_tts_backend(backend: str = "") -> str:
    """定下这一段用哪个后端：显式传参 > 覆盖文件 > 环境变量 > 默认 gemini。只会是 `gemini` / `cloud_tts`。

    ⛔ 2026-12-16 去掉了 `qwen3`：Qwen3 兜底服务那台机器 12-09 已整台删除，之后每次 Gemini 回 0 字节
    都要白等 3 秒连接超时、再判失败（12-16 05:55 那段回复就是这样两轮都没念出来）。
    老调用方 / 老覆盖文件写的 `qwen3` 一律当 gemini；Gemini 合成不出来的兜底改成 Cloud TTS
    （`_cloud_tts_stream`，同一个 Vertex 项目，实测 3 个字 0.5 秒出声）。"""
    b = (backend or _tts_backend_override()
         or os.environ.get("DISCORD_TTS_BACKEND", "gemini")).strip()
    return "cloud_tts" if b == "cloud_tts" else "gemini"


_cloud_tts_client = None  # Cloud TTS gRPC client singleton
_CLOUD_TTS_TIMEOUT_S = 30.0

async def _cloud_tts_stream(text: str):
    """gRPC 双向流调 Cloud TTS (Chirp3-HD-Orus), 逐 chunk yield 48kHz stereo s16 PCM."""
    global _cloud_tts_client
    from ..speech.gemini_tts import _clean_text_for_tts

    cleaned = _clean_text_for_tts(text)
    cleaned = _EMOTION_TAG_RE.sub('', cleaned).strip()
    if not cleaned:
        return

    if _cloud_tts_client is None:
        from google.cloud import texttospeech
        _cloud_tts_client = texttospeech.TextToSpeechClient()

    from google.cloud import texttospeech
    voice = texttospeech.VoiceSelectionParams(
        language_code="cmn-CN",
        name=os.environ.get("CLOUD_TTS_VOICE", "cmn-CN-Chirp3-HD-Orus"),
    )

    log.info("Cloud TTS streaming: %dc voice=%s", len(cleaned), voice.name)

    def _blocking_stream():
        def gen():
            yield texttospeech.StreamingSynthesizeRequest(
                streaming_config=texttospeech.StreamingSynthesizeConfig(voice=voice)
            )
            yield texttospeech.StreamingSynthesizeRequest(
                input=texttospeech.StreamingSynthesisInput(text=cleaned)
            )
        # 给个硬上限：没有超时的调用不会失败、只会一直等（见 gemini_tts 里 09-20 那条）
        for resp in _cloud_tts_client.streaming_synthesize(gen(), timeout=_CLOUD_TTS_TIMEOUT_S):
            if resp.audio_content:
                yield bytes(resp.audio_content)

    import queue
    pcm_q: queue.Queue = queue.Queue(maxsize=100)
    _sentinel = object()

    def _producer():
        try:
            for chunk in _blocking_stream():
                pcm_q.put(chunk)
        except Exception as exc:
            log.error("Cloud TTS 流失败: %s", exc)
        finally:
            pcm_q.put(_sentinel)

    t = threading.Thread(target=_producer, daemon=True, name="cloud-tts-stream")
    t.start()

    _cv_state = None
    while True:
        try:
            item = pcm_q.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.01)
            continue
        if item is _sentinel:
            break
        pcm48, _cv_state = audioop.ratecv(item, 2, 1, 24000, 48000, _cv_state)
        yield audioop.tostereo(pcm48, 2, 1, 1)
