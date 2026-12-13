# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Custom TTS adapter: Gemini 3.x Flash TTS via Vertex / aistudio.

Supports both aistudio (api_key) and Vertex AI modes. Voice is configurable
(default Charon). Identifies emotion tags like [thoughtfully] / [excitedly].
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass

from google import genai
from google.genai import types as genai_types

# livekit 仅 LiveKit 语音路径 (飞书 --voice) 需要。Discord 语音 sidecar 只复用本模块的
# 纯 helper (_build_genai_client / _clean_text_for_tts)，不依赖 livekit。把 import 设为
# 可选，缺 livekit (text-only / Discord-only bot) 时仍能 import helper，不会整模块崩掉。
try:
    from livekit.agents import (
        DEFAULT_API_CONNECT_OPTIONS,
        APIConnectOptions,
        tts,
        utils,
    )

    _HAS_LIVEKIT = True
except ModuleNotFoundError:
    _HAS_LIVEKIT = False
    DEFAULT_API_CONNECT_OPTIONS = None
    APIConnectOptions = object  # type: ignore[assignment,misc]

    class _LiveKitStub:
        """占位基类/工具，仅让下方 LiveKit 专用类能完成定义。

        Discord 路径从不实例化 GeminiTTS，故 stub 永不在运行时被执行；
        若无 livekit 却尝试实例化 GeminiTTS，__init__ 会抛清晰错误。
        """

        class TTS:  # noqa: D106
            pass

        class ChunkedStream:  # noqa: D106
            pass

        class TTSCapabilities:  # noqa: D106
            def __init__(self, *a, **k):
                pass

        class AudioEmitter:  # noqa: D106
            pass

        @staticmethod
        def shortuuid() -> str:
            return ""

    tts = _LiveKitStub()  # type: ignore[assignment]
    utils = _LiveKitStub()  # type: ignore[assignment]

log = logging.getLogger("closecrab.voice.gemini_tts")

GEMINI_TTS_SAMPLE_RATE = 24000
GEMINI_TTS_NUM_CHANNELS = 1


# Strip markdown noise before TTS sees it. Voice mode rules tell the LLM not to
# emit markdown, but tool reminders (WebSearch "MUST include sources") and old
# habits leak through. Filtering here means the user never hears "open bracket
# wiki link close bracket open paren https colon slash slash...".
#
# Order matters: Sources block + code blocks first (drop whole region), then
# inline transforms. Emotion tags like [thinking] are safe because the link
# regex requires `](` immediately after `]`.
_RE_SOURCES_SECTION = re.compile(
    r"(?:^|\n)\s*Sources?\s*[:：][\s\S]*\Z", re.IGNORECASE
)
_RE_CODE_BLOCK = re.compile(r"```[\s\S]*?```")
_RE_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$", re.MULTILINE)
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_RE_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_RE_HEADING = re.compile(r"^#+\s+", re.MULTILINE)
_RE_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_RE_LIST_BULLET = re.compile(r"^\s*[-*+]\s+", re.MULTILINE)
_RE_BLANK_LINES = re.compile(r"\n{3,}")
_RE_BARE_URL = re.compile(r"https?://\S+")

# —— 会把音量压到听不见的标签，统一换掉 ——
#
# `[whispers]` 是 Gemini 官方标签，模型会**老老实实照做** —— 而照做的结果是
# 音量小到在手机外放、车里、地铁上根本听不见。
# Chris 2026-09-17 原话：「那个 Whisper 它经常就声特别小，听不见，
# 以后输出的时候就把 Whisper 去掉呗」。
#
# ## 为什么是确定性替换，不是只从 prompt 的标签清单里删掉
#
# 跟 `channels/web.py` 里 `sanitize_outbound()` 同一个道理：**prompt 压不住
# prompt**。这个标签同时出现在 Gemini 官方文档、模型的训练分布、以及本仓库
# 一堆历史台词里 —— 从清单里删掉只降低概率，堵不死。
# 而它失效的样子是**静默的**：没有报错，只是这一段用户没听见。
#
# ## 为什么换成 `[casually]` 而不是直接删掉
#
# 删掉标签这一段就没有情绪指示了，模型会自己挑一个，结果不可控。
# `[casually]` 语气最接近原意（悄悄话多半是随口补一句），而且音量正常。
_RE_INAUDIBLE_TAG = re.compile(r"\[whispers?\]", re.IGNORECASE)
_AUDIBLE_REPLACEMENT = "[casually]"


def normalize_tts_tags(text: str) -> str:
    """把「会让人听不见」的情绪标签换成音量正常的等价物。

    **所有通往 TTS 的路都要过这一道。** 目前有两个入口：
    `_clean_text_for_tts`（gemini / cloud_tts 两条路用）和 `_do_speak` 开头
    （qwen3 那条路直接拿原始 text 去 `_split_by_emotion`，不经过前者）。
    漏掉任何一条，那条后端就还会小声说话。
    """
    return _RE_INAUDIBLE_TAG.sub(_AUDIBLE_REPLACEMENT, text)


def _clean_text_for_tts(text: str) -> str:
    """Strip markdown / Sources / code blocks / URLs before TTS, keep emotion tags."""
    text = normalize_tts_tags(text)
    text = _RE_SOURCES_SECTION.sub("", text)
    text = _RE_CODE_BLOCK.sub("", text)
    text = _RE_TABLE_ROW.sub("", text)
    text = _RE_MD_LINK.sub(r"\1", text)
    text = _RE_BARE_URL.sub("", text)
    text = _RE_INLINE_CODE.sub(r"\1", text)
    text = _RE_HEADING.sub("", text)
    text = _RE_BOLD.sub(r"\1", text)
    text = _RE_LIST_BULLET.sub("", text)
    text = _RE_BLANK_LINES.sub("\n\n", text)
    return text.strip()


# —— 模型与整段风格（2026-12-04）——
#
# 默认模型 gemini-3.8-flash-tts（2026-12-04 15:0x Chris 定）：上午试过 3.8 Flash-Lite，
# 快约 1/3、Orus 音色也更接近 3.1（说话人嵌入相似度 Lite↔3.1 0.933、Flash↔3.1 0.898，
# 同模型两次生成之间 0.94–0.97），但实听方括号标签里的情绪基本丢了，Flash 能带出来。
#
# 运行时切换不用重启：模型名按 环境变量 TTS_MODEL > 文件 ~/.closecrab/tts_model（第一行）
# > 默认值 的顺序每次调用现读。改那个文件，下一句话就生效；环境变量会把它钉死，别在
# 进程环境里设。文件路径可用 TTS_MODEL_FILE 覆盖（测试用）。
#
# 方括号情绪标签照旧留在正文里、整段一次请求（Chris 拍板）。官方文档说 3.8 只认
# 尖括号的瞬时音效标签；实测带 zh-CN 语言码时方括号不会被念出来，语气照样受影响。
# 这属于文档之外的行为，以后模型更新可能变 —— 出问题先查这里。
#
# TTS_STYLE（可选，默认空）：整段共用的一条短风格描述，走 speech_metadata.style。
# 3.8 不接受 systemInstruction（实测 400），风格只能放这里。

DEFAULT_TTS_MODEL = "gemini-3.8-flash-tts"
_LEGACY_TTS_PREFIXES = ("gemini-2.5-", "gemini-3.1-flash-tts")


def _tts_model_file() -> str:
    return os.path.expanduser(os.environ.get("TTS_MODEL_FILE", "~/.closecrab/tts_model"))


def tts_model() -> str:
    """当前 TTS 模型。所有 Gemini TTS 路径（流式 / LiveKit / 缓存键）都从这里取，每次现读。"""
    env = os.environ.get("TTS_MODEL", "").strip()
    if env:
        return env
    try:
        with open(_tts_model_file(), encoding="utf-8") as f:
            name = f.readline().strip()
        if name:
            return name
    except OSError:
        pass
    return DEFAULT_TTS_MODEL


def is_legacy_tts_model(model: str) -> bool:
    """2.5 / 3.1 preview：不认 speech_metadata 的老一代。"""
    return model.startswith(_LEGACY_TTS_PREFIXES)


def tts_style() -> str:
    """整段共用的一条风格描述（speech_metadata.style）。空 = 不给 style。"""
    return os.environ.get("TTS_STYLE", "").strip()


def speech_http_options(text: str, model: str, style: str | None = None):
    """要带 style 时，返回把 contents 换成带 speechMetadata 的 HttpOptions。

    google-genai < 2.25 的 Part 没有 speech_metadata 字段，所以借 SDK 自带的
    `extra_body` 覆盖请求体里的 contents（列表整体替换，不是合并）。
    不需要 style（空串 / 旧模型）时返回 None，请求跟以前完全一样。
    """
    style = tts_style() if style is None else style
    if not style or is_legacy_tts_model(model):
        return None
    # 请求级 http_options 要把超时再带上一遍，别让它把客户端的硬上限冲掉
    # （没有超时的调用不会失败、只会一直等，见下方 09-20 事故）。
    return genai_types.HttpOptions(timeout=_TTS_TIMEOUT_MS, extra_body={"contents": [{
        "role": "user",
        "parts": [{"text": text, "speechMetadata": {"style": style}}],
    }]})


def config_for_text(config, text: str, model: str):
    """给某一段文本配好请求 config（需要 style 时挂上 extra_body）。"""
    ho = speech_http_options(text, model)
    if ho is None:
        return config
    return config.model_copy(update={"http_options": ho})


# ⛔⛔ 2026-09-20 事故：当时的 `gemini-3.1-flash-tts-preview` 被 Vertex 下架后（12-04 起默认见 DEFAULT_TTS_MODEL）
#   **不返回 404，而是挂住**。3 个字的请求实测跑了 81 秒才回来。
#   后果不是「慢」，是**下游的 qwen3 / cloud_tts 兜底链永远走不到** ——
#   ⭐ 没有超时的调用不会失败，它只会一直等；而「一直等」不触发任何 fallback。
#   所以这里给客户端钉一个硬上限。判据：实测一段 15 秒音频要 7-10 秒，
#   90 秒是 10 倍余量，够慢不够挂。
_TTS_TIMEOUT_MS = int(os.environ.get("TTS_TIMEOUT_MS", "90000"))


def _build_genai_client(api_key: str | None) -> genai.Client:
    http_options = genai_types.HttpOptions(timeout=_TTS_TIMEOUT_MS)
    # GOOGLE_GEMINI_BASE_URL 设了 → Gemini-API 兼容网关（api key 模式），优先于 Vertex
    from ..utils.genai_gateway import gateway_client, gateway_enabled
    if gateway_enabled():
        return gateway_client(http_options=http_options)
    # Vertex AI 优先 — 从 asia-east1 到 global endpoint 比 aistudio 快 2x
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    if project:
        return genai.Client(
            vertexai=True,
            project=project,
            location=os.environ.get("GOOGLE_CLOUD_LOCATION", "global"),
            http_options=http_options,
        )
    api_key = api_key or os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError(
            "Set GOOGLE_CLOUD_PROJECT for Vertex AI, or GEMINI_API_KEY for aistudio."
        )
    return genai.Client(api_key=api_key, http_options=http_options)


@dataclass
class _TTSOptions:
    model: str
    voice: str


class GeminiTTS(tts.TTS):
    def __init__(
        self,
        *,
        model: str | None = None,
        voice: str = "Charon",
        api_key: str | None = None,
    ) -> None:
        if not _HAS_LIVEKIT:
            raise RuntimeError(
                "GeminiTTS (LiveKit plugin) 需要 livekit-agents，但未安装。"
                "请用 deploy.sh --voice 安装 voice 依赖，或改用 Discord sidecar 路径。"
            )
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=GEMINI_TTS_SAMPLE_RATE,
            num_channels=GEMINI_TTS_NUM_CHANNELS,
        )
        self._opts = _TTSOptions(model=model or tts_model(), voice=voice)  # LiveKit 插件按会话定型，换模型对新会话生效
        self._client = _build_genai_client(api_key)

    @property
    def model(self) -> str:
        return self._opts.model

    @property
    def provider(self) -> str:
        return "gemini"

    def synthesize(
        self,
        text: str,
        *,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> tts.ChunkedStream:
        cleaned = _clean_text_for_tts(text)
        return _GeminiChunkedStream(
            tts=self, input_text=cleaned, conn_options=conn_options
        )


class _GeminiChunkedStream(tts.ChunkedStream):
    def __init__(
        self,
        *,
        tts: GeminiTTS,
        input_text: str,
        conn_options: APIConnectOptions,
    ) -> None:
        super().__init__(tts=tts, input_text=input_text, conn_options=conn_options)
        self._gemini_tts: GeminiTTS = tts

    async def _run(self, output_emitter: tts.AudioEmitter) -> None:
        opts = self._gemini_tts._opts
        client = self._gemini_tts._client

        output_emitter.initialize(
            request_id=utils.shortuuid(),
            sample_rate=GEMINI_TTS_SAMPLE_RATE,
            num_channels=GEMINI_TTS_NUM_CHANNELS,
            mime_type="audio/pcm",
        )

        # 清理空文本: 推一帧静音让 pipeline finalize, 别让 livekit 当成"no frames"
        # 触发 retry (PROHIBITED_CONTENT 重试也救不回来).
        if not self._input_text.strip():
            silent_frame_samples = int(GEMINI_TTS_SAMPLE_RATE * 0.1)
            output_emitter.push(bytes(silent_frame_samples * 2 * GEMINI_TTS_NUM_CHANNELS))
            output_emitter.flush()
            return

        config = genai_types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=genai_types.SpeechConfig(
                voice_config=genai_types.VoiceConfig(
                    prebuilt_voice_config=genai_types.PrebuiltVoiceConfig(
                        voice_name=opts.voice
                    )
                ),
                language_code="zh-CN",
            ),
        )

        # Streaming 改造: 用 generate_content_stream 边收边推, 首字延迟从 ~2s 掉到 ~0.9s.
        # 每帧 1920 字节 (40ms @ 24kHz mono s16) 一来就 push 给 livekit emitter,
        # 不再攒完整段才返回. capabilities.streaming 保持 False 让 livekit 仍套
        # StreamAdapter 做 sentence splitting, 但每句内部已是真流式.
        total_bytes = 0
        finish_reason = None
        stream = await client.aio.models.generate_content_stream(
            model=opts.model,
            contents=self._input_text,
            config=config_for_text(config, self._input_text, opts.model),
        )
        async for chunk in stream:
            for cand in getattr(chunk, "candidates", None) or []:
                finish_reason = getattr(cand, "finish_reason", None) or finish_reason
                content = getattr(cand, "content", None)
                for part in getattr(content, "parts", None) or []:
                    inline = getattr(part, "inline_data", None)
                    if inline and inline.data:
                        output_emitter.push(bytes(inline.data))
                        total_bytes += len(inline.data)

        # 整段都没拿到音频 (safety filter / empty candidates): 兜底 100ms 静音,
        # 跳过这句, 不让 livekit 因 "no audio frames" retry.
        if total_bytes == 0:
            log.warning(
                "Gemini TTS: no audio in stream (text=%r, finish_reason=%s)",
                self._input_text[:80],
                finish_reason,
            )
            silent_frame_samples = int(GEMINI_TTS_SAMPLE_RATE * 0.1)
            output_emitter.push(bytes(silent_frame_samples * 2 * GEMINI_TTS_NUM_CHANNELS))

        output_emitter.flush()


# ── Cloud TTS streaming (Chirp3-HD) ─────────────────────────────────────

_cloud_tts_client_singleton = None

class CloudStreamingTTS(tts.TTS):
    """LiveKit TTS plugin using Cloud TTS streaming_synthesize (Chirp3-HD).
    TTFB ~120-200ms vs Gemini API ~2s. No emotion tag support."""

    def __init__(self, *, voice: str = "cmn-CN-Chirp3-HD-Orus") -> None:
        if not _HAS_LIVEKIT:
            raise RuntimeError("CloudStreamingTTS requires livekit-agents.")
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=False),
            sample_rate=24000, num_channels=1,
        )
        self._voice_name = voice

    @property
    def model(self) -> str:
        return "chirp3-hd"

    @property
    def provider(self) -> str:
        return "cloud-tts"

    def synthesize(self, text: str, *,
                   conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
                   ) -> tts.ChunkedStream:
        cleaned = _clean_text_for_tts(text)
        return _CloudChunkedStream(tts=self, input_text=cleaned,
                                   conn_options=conn_options, voice_name=self._voice_name)


class _CloudChunkedStream(tts.ChunkedStream):
    def __init__(self, *, tts: CloudStreamingTTS, input_text: str,
                 conn_options: APIConnectOptions, voice_name: str) -> None:
        super().__init__(tts=tts, input_text=input_text, conn_options=conn_options)
        self._voice_name = voice_name

    async def _run(self, output_emitter: tts.AudioEmitter) -> None:
        global _cloud_tts_client_singleton
        import asyncio
        from google.cloud import texttospeech

        output_emitter.initialize(request_id=utils.shortuuid(),
                                  sample_rate=24000, num_channels=1, mime_type="audio/pcm")

        if not self._input_text.strip():
            output_emitter.push(bytes(2400))
            output_emitter.flush()
            return

        if _cloud_tts_client_singleton is None:
            _cloud_tts_client_singleton = texttospeech.TextToSpeechClient()

        voice = texttospeech.VoiceSelectionParams(
            language_code="cmn-CN", name=self._voice_name)

        import queue, threading
        pcm_q: queue.Queue = queue.Queue(maxsize=200)
        _sentinel = object()

        def _producer():
            try:
                def gen():
                    yield texttospeech.StreamingSynthesizeRequest(
                        streaming_config=texttospeech.StreamingSynthesizeConfig(voice=voice))
                    yield texttospeech.StreamingSynthesizeRequest(
                        input=texttospeech.StreamingSynthesisInput(text=self._input_text))
                for resp in _cloud_tts_client_singleton.streaming_synthesize(gen()):
                    if resp.audio_content:
                        pcm_q.put(bytes(resp.audio_content))
            except Exception as e:
                log.error("Cloud TTS streaming failed: %s", e)
            finally:
                pcm_q.put(_sentinel)

        t = threading.Thread(target=_producer, daemon=True, name="cloud-tts-lk")
        t.start()

        total = 0
        while True:
            try:
                item = pcm_q.get_nowait()
            except queue.Empty:
                await asyncio.sleep(0.005)
                continue
            if item is _sentinel:
                break
            output_emitter.push(item)
            total += len(item)

        if total == 0:
            output_emitter.push(bytes(2400))
        output_emitter.flush()
