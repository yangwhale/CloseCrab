# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Phrase boost vocabulary for Chirp 3 speech adaptation.

Two layers, merged per request:

1. **Built-in** (this file) — terms that actually come up in voice chats with
   this user. Reviewed 2026-12-16 against 60 days of logs: anything not said
   in that window and not a long-term core term of the user's work was dropped
   (old model versions, consumer AI apps, founders, web/dev tooling, AWS/Azure,
   places). Additions come from Chirp 3 mis-transcriptions found in the same
   corpus.
2. **Learned** — `~/.closecrab/stt_learned_phrases.json` (override with
   `CLOSECRAB_STT_LEARNED`), written by `scripts/stt-learn.py`. Re-read when its
   mtime changes, so new phrases apply to the next voice message without a
   restart. See `load_learned()` for the format.

Cloud Speech v2 adaptation caps (enforced in `merged_phrases()`):
  - 1,200 phrases per inline PhraseSet
  - 100 characters per phrase
  - 100,000 total characters per request
  - Boost in (0, 20]

Boost policy (PhraseSet default is 10, set in `utils/stt.py`/`chirp_stt.py`):
  - 16–18: proper nouns that were actually misheard, or that have a common
    homophone ([REDACTED] → "Tylox", 视觉塔 → "世界塔", [REDACTED] → "习老师").
  - unset (= 10): everything else, **including all common Chinese words**.
    Going above ~16 on common words makes unrelated audio snap to them.
  - Learned phrases are capped at 16 (see `_LEARNED_MAX_BOOST`).
"""

from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("closecrab.voice.chirp_phrases")

MAX_PHRASES = 1200
MAX_PHRASE_CHARS = 100
MAX_TOTAL_CHARS = 100_000
_LEARNED_MAX_BOOST = 16.0

# Phrases grouped by category for maintainability. Order doesn't matter to
# the API — Cloud Speech treats them as a flat set. Duplicates are deduped
# in default_phrases() so it's OK if a word appears in two groups.

# --- AI models & labs -------------------------------------------------------
_AI_MODELS = [
    # Google
    "Gemini", "Gemini Pro", "Gemini Flash", "Gemini 3", "Gemini 3 Pro",
    "Gemini 3 Flash", "Vertex AI", "Vertex", "DeepMind",
    # Anthropic
    "Claude", "Claude Code", "Anthropic", "Opus", "Sonnet", "Haiku", "Artifacts",
    # Others the user still talks about
    "OpenAI", "ChatGPT", "Llama", "Kimi", "Kimi K2", "MiniMax",
    "DeepSeek", "DeepSeek V3", "DeepSeek V3.2", "DeepSeek V4",
    "Qwen", "Qwen3", "Qwen3.5", "Qwen3.8", "千问", "千问3.8", "通义千问",
    "Hunyuan", "[REDACTED]", "[REDACTED]4", "[REDACTED] 4 Flash", "[REDACTED]", "[REDACTED]", "[REDACTED] Flash",
    "[REDACTED]", "[REDACTED]", "[REDACTED]",
    "[REDACTED]", "[REDACTED]", "文心",
]

# --- Companies --------------------------------------------------------------
_COMPANIES = [
    "Google", "Google Cloud", "GCP", "NVIDIA", "Nvidia", "AMD", "Intel",
    "Apple", "Meta", "Hugging Face",
    "[REDACTED]", "Tencent", "阿里", "阿里巴巴", "字节", "百度", "Baidu", "美团",
    "蚂蚁",
]

# --- People the user mentions by name ----------------------------------------
_PEOPLE = [
    "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]",
    "[REDACTED]", "David", "[REDACTED]", "Shirley",
]

# --- Projects / repos / clusters ---------------------------------------------
_PROJECTS = [
    "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "MaxText",
    "Engram", "Splash Attention", "splash", "XProf", "xpk", "NAP", "DWS",
    "exos", "Exos", "[REDACTED]", "libtpu", "AOT",
]

# --- Dev tools / Apple platform ---------------------------------------------
_DEV_TOOLS = [
    "git", "GitHub", "PR", "commit", "rebase", "merge", "branch", "fork",
    "issue", "case", "仓库",
    "VS Code", "npm", "pnpm", "Kubernetes", "Ray",
    "Linux", "gLinux", "macOS", "Mac", "MacBook", "Windows",
    "iOS", "iPhone", "iPad", "Apple Watch", "Swift", "Xcode",
    "Python", "Go", "C++", "ssh",
]

# --- Protocols / network ----------------------------------------------------
_PROTOCOLS = [
    "HTTP", "HTTPS", "WebSocket", "gRPC", "OAuth", "TCP", "UDP", "IP", "DNS",
    "RTC", "NLB", "NAT", "JSON", "YAML", "S3", "GCS", "MCP", "ACP",
]

# --- Cloud / infra ----------------------------------------------------------
_CLOUD_INFRA = [
    "Cloud Storage", "Firestore", "GKE", "GCE", "Workload Identity",
    "Lustre", "Managed Lustre", "pod", "常驻 pod", "编译机",
    "Grafana", "Redis",
]

# --- Chat platforms ---------------------------------------------------------
_PLATFORMS = [
    "飞书", "微信", "WeChat", "QQ", "Telegram", "Discord", "X", "Zoom",
    "公众号", "小程序", "Google Chat", "YouTube",
]

# --- Frameworks / systems ---------------------------------------------------
_FRAMEWORKS = [
    # Speech / voice
    "Chirp", "Chirp 3", "TTS", "STT", "LiveKit",
    # Training / compiler
    "JAX", "PyTorch", "Megatron", "Pathways", "Pallas", "XLA", "HLO",
    "Orbax", "Grain",
    # Inference / serving
    "vLLM", "SGLang", "Triton", "EAGLE", "continuous batching",
]

# --- CloseCrab itself (bots, workers, hosts) ---------------------------------
_CLOSECRAB = [
    "CloseCrab", "Higcp", "OpenClaw", "Kilo", "dsh", "BotCore", "worker",
    "AGY", "Jetski", "subagent", "sub agent",
    "jarvis", "Jarvis", "hulk", "Hulk", "tommy", "Tommy",
    "bunny", "Bunny", "天猫精灵", "小爱同学", "tianmaojingling",
    "CCTW", "cc-tw", "HKJMP", "hk-jmp",
]

# --- Hardware ---------------------------------------------------------------
_HARDWARE = [
    "TPU", "GPU", "TPU v5p", "TPU v6e", "TPU v7", "v5p", "v6e", "v7x",
    "Ironwood", "SparseCore", "TensorCore", "MXU", "VMEM",
    "H100", "H200", "B200", "B300", "GB200", "GB300", "NVL72",
    "HBM", "HBM3e", "NCCL", "NVLink", "ICI", "DCN",
]

# --- ML jargon --------------------------------------------------------------
_ML_JARGON = [
    # Parallelism
    "MoE", "FSDP", "ZeRO", "SPMD", "Pipeline Parallelism",
    "all-reduce", "all-gather", "reduce-scatter",
    "TP", "PP", "EP", "CP", "DP", "GA", "GBS",
    "CP4", "EP8", "FSDP32", "DP32",
    # Architecture
    "Attention", "Flash Attention", "Sparse Attention", "Ring Attention",
    "SWA", "RoPE", "MLA", "GQA", "DSA", "GDN", "MTP", "Indexer",
    "KV Cache", "KV cache", "Transformer", "ViT", "VLM",
    "SwiGLU", "GELU", "Softmax", "LayerNorm", "RMSNorm",
    "GMM", "TGMM", "top-k", "patch",
    # Precision / training
    "bf16", "fp16", "fp32", "fp8", "fp4", "NVFP4", "GPTQ", "FP8 量化",
    "Quantization", "REMAT", "AdamW", "Adam", "Muon",
    "SFT", "DPO", "PPO", "Student", "Alignment",
    # Performance
    "MFU", "TFLOPS", "prefill", "decode", "prompt cache", "JIT",
    # Agent / retrieval
    "agent", "function call", "RAG", "embedding", "tokenizer", "token",
    "RULER",
]

# --- 中文：用户的工作用语 -------------------------------------------------
# 不加 boost（走 PhraseSet 默认值）。很多条是从 Chirp 3 的错写里反推出来的：
# 视觉塔 ← 世界塔／视觉打，主模型 ← 组模型／柱模型，巨图 ← 巨兔／剧组，
# 中图 ← 中途，消融测试 ← 效容测试，精度对齐 ← 进度对齐，语音 ← 语言。
_WORK_CN = [
    "视觉塔", "主模型", "主注意力", "全注意力", "巨图", "中图", "大图", "小图",
    "精度对齐", "性能优化", "消融测试", "消融", "周会", "外传", "专题", "讲义", "课件",
    "语音", "语音识别", "语音合成", "语音文件", "语音按钮", "语音消息", "语音输入",
    "语音质量", "按住说话", "子任务", "订卡", "抢占队列",
    "部署", "上线", "回滚", "压测", "烟测", "排查", "回话", "卧槽",
    "定时任务", "Cron", "调度", "白名单",
    "大模型", "小模型", "推理", "训练", "微调", "对齐",
    "上下文", "提示词", "系统提示", "幻觉", "工具调用",
    "cc.higcp.com", "higcp.com",
]

# Phrase → boost override. Every key must also appear in one of the groups
# above (test_chirp_phrases.py checks this — keys that aren't in a group are
# silently ignored by default_phrases()).
_PER_PHRASE_BOOST: dict[str, float] = {
    # CloseCrab — has been heard as "Cloudscribe" / "Close-y-Scribe"
    "CloseCrab": 18.0,
    "Higcp": 17.0,
    "cc.higcp.com": 17.0,
    "higcp.com": 17.0,
    # Projects / repos — [REDACTED] was heard as "Tylox" / "泰勒斯" / "Taylor's"
    "[REDACTED]": 18.0,
    "[REDACTED]": 17.0,
    "[REDACTED]": 18.0,          # "泡沫 top" / "Tomato"
    "MaxText": 18.0,           # "MaxTax"
    "[REDACTED]": 16.0,
    "[REDACTED]": 16.0,
    "Engram": 16.0,            # "Ngram"
    "Exos": 17.0,              # "Exodus"
    "exos": 17.0,
    "XProf": 16.0,
    "v7x": 16.0,
    "Pallas": 17.0,            # "帕拉斯" / "Palace"
    "TGMM": 16.0,              # "TGM" / "提继母"
    "GMM": 15.0,
    # People — every one of these was misheard at least once
    "[REDACTED]": 17.0,            # 习／希／西／席／齐老师
    "[REDACTED]": 17.0,              # 郭然／郭染／果然
    "[REDACTED]": 17.0,              # 魏波／卫波／卫霍
    "[REDACTED]": 17.0,            # 崔盼／翠凡／崔范
    "[REDACTED]": 16.0,              # 雷雷／累累／蕾蕾
    "[REDACTED]": 16.0,             # 奶茶／奶酒
    "[REDACTED]": 16.0,              # 诺蓝
    # Models
    "[REDACTED]": 16.0,              # "会员"
    "[REDACTED]4": 16.0,
    "千问": 16.0,              # 前文／钱文／千万
    "Qwen3.8": 16.0,
    "Opus": 17.0,
    "Sonnet": 16.0,
    "Haiku": 16.0,
    "Gemini": 16.0,
    "Claude": 16.0,
    "Anthropic": 16.0,
    "DeepSeek": 17.0,          # was "第四个" in fast speech (pre-Chirp 3)
    "Kimi": 16.0,
    "Hunyuan": 15.0,
    # Agents / bot infra
    "subagent": 16.0,          # 萨摩耶／资金场／字 agent
    "Jetski": 16.0,            # "Z ski"
    "AGY": 16.0,
    "BotCore": 16.0,           # "bot call"
    "LiveKit": 16.0,           # "我 kit" / "live key"
    "Firestore": 16.0,         # "fire star"
    "Chirp": 15.0,
    # Infra
    "NLB": 15.0,               # "NLP"
    "Lustre": 15.0,            # "last chance"
    "GKE": 16.0,
    # Hardware / ML terms
    "TPU": 16.0,               # "TPO"
    "MFU": 17.0,               # "MPU"
    "TFLOPS": 16.0,
    "TPU v7": 16.0,
    "HBM": 16.0,
    "B200": 16.0,
    "vLLM": 16.0,
    "SGLang": 16.0,
    "Qwen": 16.0,
    "issue": 14.0,             # 医秀／医守／一休／ISO
    "patch": 14.0,             # "派驰"
}


def default_phrases() -> list[tuple[str, float | None]]:
    """Return the built-in phrase list as (value, boost_override) tuples.

    boost_override is None for phrases that use the PhraseSet-level default.
    Duplicates across categories are deduped (first-occurrence wins).
    """
    seen: set[str] = set()
    out: list[tuple[str, float | None]] = []
    for group in (
        _AI_MODELS,
        _COMPANIES,
        _PEOPLE,
        _PROJECTS,
        _DEV_TOOLS,
        _PROTOCOLS,
        _CLOUD_INFRA,
        _PLATFORMS,
        _FRAMEWORKS,
        _CLOSECRAB,
        _HARDWARE,
        _ML_JARGON,
        _WORK_CN,
    ):
        for p in group:
            if p in seen:
                continue
            seen.add(p)
            out.append((p, _PER_PHRASE_BOOST.get(p)))
    return out


# --- Learned phrases ---------------------------------------------------------

def learned_path() -> str:
    """Where `scripts/stt-learn.py` writes and `utils/stt.py` reads learned phrases."""
    return os.path.expanduser(
        os.environ.get("CLOSECRAB_STT_LEARNED", "~/.closecrab/stt_learned_phrases.json"))


def load_learned(path: str | None = None) -> list[tuple[str, float | None]]:
    """Read the learned phrase file. Missing / broken file → [] (never raises).

    Format (only `phrases` is read here; the rest belongs to stt-learn.py)::

        {"version": 1,
         "phrases":    [{"value": "视觉塔", "boost": 16, "wrong": ["世界塔"],
                         "count": 3, "added": "2026-12-17", "example": "..."}],
         "candidates": [...]}   # 疑似，不生效

    Entries with an empty / over-long value are skipped; boost is clamped to
    (0, _LEARNED_MAX_BOOST] — a learned word must not outrank hand-tuned ones.
    """
    path = path or learned_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception as e:
        log.warning("learned phrase file %s unreadable, ignored: %s", path, e)
        return []
    out: list[tuple[str, float | None]] = []
    for item in (data.get("phrases") or []) if isinstance(data, dict) else []:
        if isinstance(item, str):
            item = {"value": item}
        if not isinstance(item, dict):
            continue
        value = str(item.get("value") or "").strip()
        if not value or len(value) > MAX_PHRASE_CHARS:
            continue
        boost = item.get("boost")
        try:
            boost = None if boost is None else min(max(float(boost), 1.0), _LEARNED_MAX_BOOST)
        except (TypeError, ValueError):
            boost = None
        out.append((value, boost))
    return out


def merged_phrases(learned: list[tuple[str, float | None]] | None = None
                   ) -> list[tuple[str, float | None]]:
    """Built-in + learned, deduped (built-in wins), within the API caps.

    `learned=None` reads the learned file. Learned entries beyond the 1,200
    phrase / 100,000 char budget are dropped (logged) rather than failing the
    whole request.
    """
    if learned is None:
        learned = load_learned()
    out = list(default_phrases())
    seen = {v for v, _ in out}
    total = sum(len(v) for v, _ in out)
    dropped = 0
    for value, boost in learned:
        if value in seen:
            continue
        if len(out) >= MAX_PHRASES or total + len(value) > MAX_TOTAL_CHARS:
            dropped += 1
            continue
        seen.add(value)
        total += len(value)
        out.append((value, boost))
    if dropped:
        log.warning("learned phrases over budget, %d dropped (cap %d phrases)", dropped, MAX_PHRASES)
    return out
