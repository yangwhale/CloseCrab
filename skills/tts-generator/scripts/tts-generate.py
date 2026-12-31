#!/usr/bin/env python3
"""Generate speech audio using Gemini 3.8 TTS (primary) or Edge TTS (fallback).

Usage:
    tts-generate.py "你好世界"
    tts-generate.py "[excitedly] 太好了！" --voice aoede
    tts-generate.py "你好" --engine edge --voice xiaoxiao

Output: prints the path to the generated .ogg file on stdout.
"""

import argparse
import asyncio
import base64
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import wave

CACHE_DIR = os.path.expanduser("~/.closecrab/tts-cache")

# Default: 3.8 Flash TTS (2026-12-04: Flash-Lite was faster but dropped the emotion carried
# by square-bracket tags). Resolution order, read once per invocation, same as
# closecrab/voice/tts_config.py: env TTS_MODEL > Firestore bots/{BOT_NAME}.tts.model
# > config/global.tts.model > default. Change it in Firestore to switch without restarts.
# (The old per-machine file ~/.closecrab/tts_model is no longer read.)
_DEFAULT_TTS_MODEL = "gemini-3.8-flash-tts"


def _firestore_conn() -> tuple[str, str]:
    """(project, database): env first (bots export them from .env), else ~/CloseCrab/.env."""
    project = os.environ.get("FIRESTORE_PROJECT", "").strip()
    database = os.environ.get("FIRESTORE_DATABASE", "").strip()
    if project and database:
        return project, database
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", ".env")
    for path in (env_file, os.path.expanduser("~/CloseCrab/.env")):
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    k, _, v = line.strip().removeprefix("export ").partition("=")
                    v = v.strip().strip("'\"")
                    if k.strip() == "FIRESTORE_PROJECT" and not project:
                        project = v
                    elif k.strip() == "FIRESTORE_DATABASE" and not database:
                        database = v
        except OSError:
            continue
        if project and database:
            break
    return project, database


def _firestore_tts_model() -> tuple[str, str]:
    """(model, source) from Firestore; ("", "") if unset or unreachable."""
    project, database = _firestore_conn()
    if not project or not database:
        return "", ""
    try:
        from google.cloud import firestore
        db = firestore.Client(project=project, database=database)
        bot = os.environ.get("BOT_NAME", "").strip()
        refs = ([(db.collection("bots").document(bot), f"bots/{bot}.tts")] if bot else [])
        refs.append((db.collection("config").document("global"), "config/global.tts"))
        for ref, source in refs:
            snap = ref.get(timeout=5)
            tts = (snap.to_dict() or {}).get("tts") if snap.exists else None
            model = str((tts or {}).get("model") or "").strip() if isinstance(tts, dict) else ""
            if model:
                return model, source
    except Exception as e:
        print(f"[tts] reading TTS model from Firestore failed, using default: {e}", file=sys.stderr)
    return "", ""


def _resolve_tts_model() -> str:
    env = os.environ.get("TTS_MODEL", "").strip()
    if env:
        return env
    model, _ = _firestore_tts_model()
    return model or _DEFAULT_TTS_MODEL


TTS_MODEL = _resolve_tts_model()
# BCP-47 language code sent as speechConfig.languageCode. With zh-CN, square-bracket
# emotion tags were never read aloud in our tests (0/24); without it 3.8 Flash
# occasionally spoke a tag word. Set TTS_LANG=auto to let the model auto-detect.
TTS_LANG = os.environ.get("TTS_LANG", "").strip() or "zh-CN"
if TTS_LANG.lower() == "auto":
    TTS_LANG = ""
_LEGACY_TTS = TTS_MODEL.startswith(("gemini-2.5-", "gemini-3.1-flash-tts"))

# ── Gemini voices ──

GEMINI_VOICES = {
    "aoede": "Aoede",          # Breezy (default)
    "achird": "Achird",        # Friendly
    "sulafat": "Sulafat",      # Warm
    "kore": "Kore",            # Firm
    "puck": "Puck",            # Upbeat
    "charon": "Charon",        # Informative
    "fenrir": "Fenrir",        # Excitable
    "leda": "Leda",            # Youthful
    "orus": "Orus",            # Firm
    "zephyr": "Zephyr",        # Bright
    "achernar": "Achernar",    # Soft
    "gacrux": "Gacrux",        # Mature
    "sadachbia": "Sadachbia",  # Lively
    "algieba": "Algieba",      # Smooth
    "vindemiatrix": "Vindemiatrix",  # Gentle
}

DEFAULT_GEMINI_VOICE = "aoede"

# ── Edge TTS voices (fallback) ──

EDGE_VOICES = {
    "xiaoxiao": "zh-CN-XiaoxiaoNeural",
    "xiaoyi": "zh-CN-XiaoyiNeural",
    "yunxi": "zh-CN-YunxiNeural",
    "yunjian": "zh-CN-YunjianNeural",
    "yunyang": "zh-CN-YunyangNeural",
    "yunxia": "zh-CN-YunxiaNeural",
}

DEFAULT_EDGE_VOICE = "xiaoxiao"


def _cache_key(text: str, voice: str, engine: str, style_mode: str = "inline",
               style: str = "") -> str:
    # gemini: "wav2" invalidates entries written before the RIFF double-wrap fix
    # (they start with a click). Model / language / style are part of the key —
    # otherwise switching any of them keeps serving audio made by the old setting.
    if engine == "gemini":
        engine = f"gemini-wav3-{TTS_MODEL}-{TTS_LANG}-{style_mode}-{style}"
    return hashlib.sha256(f"{engine}|{voice}|{text}".encode()).hexdigest()


def _cache_get(key: str) -> str | None:
    path = os.path.join(CACHE_DIR, f"{key}.ogg")
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    return None


def _cache_put(key: str, src_ogg: str) -> str:
    os.makedirs(CACHE_DIR, exist_ok=True)
    dst = os.path.join(CACHE_DIR, f"{key}.ogg")
    shutil.copy2(src_ogg, dst)
    return dst


def _wav_write(path: str, pcm: bytes, rate: int = 24000):
    """Write audio bytes to a WAV file.

    Gemini 3.8 TTS unary responses are already a complete WAV (mime audio/wav,
    44-byte RIFF header). Wrapping that again turns the inner header into
    22 bogus PCM samples at the very start of the audio — an audible click.
    Older models (3.1 preview) returned headerless PCM, so keep that path too."""
    if pcm[:4] == b"RIFF" and pcm[8:12] == b"WAVE":
        with open(path, "wb") as f:
            f.write(pcm)
        return
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm)


def _wav_to_ogg(wav_path: str) -> str:
    """Convert WAV to OGG Opus. Returns ogg path."""
    ogg_path = wav_path.replace(".wav", ".ogg")
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-i", wav_path,
            "-c:a", "libopus",
            "-b:a", "48k",
            "-ar", "48000",
            "-ac", "1",
            "-application", "voip",
            ogg_path,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    os.unlink(wav_path)
    return ogg_path


def _mp3_to_ogg(mp3_path: str) -> str:
    """Convert MP3 to OGG Opus. Returns ogg path."""
    ogg_path = mp3_path.replace(".mp3", ".ogg")
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-y", "-i", mp3_path,
            "-c:a", "libopus",
            "-b:a", "48k",
            "-ar", "48000",
            "-ac", "1",
            "-application", "voip",
            ogg_path,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    os.unlink(mp3_path)
    return ogg_path


def _build_prompt(text: str) -> str:
    """Build a prompt for Gemini TTS.

    3.8+: text is passed through verbatim, [tags] stay inline. 3.8 treats the text as a
    transcript, so the old single-tag rewrite ("Say the following in Chinese, …") gets
    read aloud (11/11 in our 2026-12-04 test) — only legacy models get that rewrite.

    Legacy single leading tag: "[excitedly] 太好了！" → director instruction + transcript.
    """
    if not _LEGACY_TTS:
        return text
    tags = re.findall(r"\[[^\]]+\]", text)
    if len(tags) == 1:
        m = re.match(r"^\[([^\]]+)\]\s*", text)
        if m:
            emotion = m.group(1)
            transcript = text[m.end():]
            return f"Say the following in Chinese, {emotion}:\n{transcript}"
    return text


# ── Style mode "metadata" (opt-in, A/B only): speech_metadata.style per segment ──
#
# Official 3.8 usage: text is a verbatim transcript; sustained emotion goes into
# speech_metadata.style; when emotion changes mid-way, split into separate content
# items each with its own style; only angle-bracket tags (<laugh>, <short pause>)
# belong inline. "inline" mode (default) keeps the old [tag]-in-text behaviour,
# which Chris confirmed also works on 3.8 and is the default again (2026-12-04:
# one request per paragraph, tags inline). This mode only exists for A/B.

STYLE_MODES = ("inline", "metadata")
DEFAULT_STYLE = "natural, friendly, conversational"

STYLE_MAP = {
    "casually": "casual and relaxed, conversational",
    "casual": "casual and relaxed, conversational",
    "thinking": "thoughtful, slightly slower, as if thinking it through",
    "realization": "a sudden realization, 'oh I see' moment",
    "curiosity": "curious and inquisitive",
    "curious": "curious and inquisitive",
    "contemplative": "contemplative and reflective, unhurried",
    "confusion": "puzzled and a little confused",
    "confused": "puzzled and a little confused",
    "friendly": "friendly and approachable",
    "warmly": "warm and caring",
    "warm": "warm and caring",
    "amused": "amused, with a light smile in the voice",
    "cheerfully": "cheerful and bright",
    "cheerful": "cheerful and bright",
    "playful": "playful and teasing",
    "excitement": "excited and energetic",
    "excited": "excited and energetic",
    "excitedly": "excited and energetic",
    "happy": "happy and upbeat",
    "suggestion": "gently suggesting, helpful advisory tone",
    "focus": "focused and precise, clear articulation",
    "focused": "focused and precise, clear articulation",
    "seriously": "serious and measured",
    "serious": "serious and measured",
    # whispering is too quiet on phone speakers (Chris 2026-09-17) — same rule as
    # closecrab/voice/gemini_tts.py normalize_tts_tags(): treat it as casual.
    "whispers": "casual and relaxed, conversational",
    "whisper": "casual and relaxed, conversational",
    "whispering": "casual and relaxed, conversational",
    "calmly": "calm and steady",
    "sadly": "sad and subdued",
    "proudly": "proud and confident",
    "surprised": "surprised",
    "encouraging": "encouraging and supportive",
}

# Square-bracket tags that are really point-in-time vocal events → 3.8 inline tags.
INLINE_EVENT_MAP = {
    "laugh": "<laugh>", "laughs": "<laugh>", "laughing": "<laugh>",
    "chuckle": "<chuckle>", "chuckles": "<chuckle>",
    "giggle": "<giggle>", "giggles": "<giggle>",
    "sigh": "<sigh>", "sighs": "<sigh>",
    "gasp": "<gasp>", "gasps": "<gasp>",
    "breath": "<breath>", "pause": "<short pause>",
    "short pause": "<short pause>", "long pause": "<long pause>",
}

# Only English-word tags count; "[1]" or "[见上]" stay as text.
_TAG_RE = re.compile(r"\[([A-Za-z][A-Za-z _-]{0,40})\]\s*")


def _split_segments(text: str) -> list[tuple[str, str]]:
    """Split "[a] s1 [b] s2" into [(style_a, s1), (style_b, s2)].

    Untagged leading text gets DEFAULT_STYLE. Vocal-event tags become inline
    angle tags inside the current segment. Unknown tags use the word itself."""
    segments: list[list[str]] = []  # [style, text]
    style = DEFAULT_STYLE
    buf = ""
    pos = 0
    for m in _TAG_RE.finditer(text):
        buf += text[pos:m.start()]
        pos = m.end()
        tag = m.group(1).strip().lower()
        if tag in INLINE_EVENT_MAP:
            buf += INLINE_EVENT_MAP[tag] + " "
            continue
        if buf.strip():
            segments.append([style, buf.strip()])
        buf = ""
        style = STYLE_MAP.get(tag, tag)
    buf += text[pos:]
    if buf.strip():
        segments.append([style, buf.strip()])
    # merge adjacent segments sharing a style
    merged: list[list[str]] = []
    for st, tx in segments:
        if merged and merged[-1][0] == st:
            merged[-1][1] += " " + tx
        else:
            merged.append([st, tx])
    return [(st, tx) for st, tx in merged]


def _gateway_base() -> str:
    """Gemini-API-compatible gateway (e.g. a LiteLLM proxy). When GOOGLE_GEMINI_BASE_URL is
    set, every Gemini call goes there in api-key mode (GEMINI_API_KEY, any key format) and
    Vertex / ADC / the internal CLI are skipped. Unset = original behaviour."""
    return os.environ.get("GOOGLE_GEMINI_BASE_URL", "").strip().rstrip("/")


def _speech_body(parts: list, voice_name: str) -> dict:
    speech_config = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}}
    if TTS_LANG:
        speech_config["languageCode"] = TTS_LANG
    return {"contents": [{"role": "user", "parts": parts}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech_config}}


def _http_post_json(url: str, body: dict, headers: dict, timeout: int = 90) -> dict:
    import json
    import urllib.request
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _http_error_text(e: Exception) -> str:
    body = ""
    if hasattr(e, "read"):
        try:
            body = " ".join(e.read().decode().split())[:200]
        except Exception:
            pass
    return f"{type(e).__name__}: {str(e)[:120]} {body}".strip()


def _generate_metadata_vertex(segments, voice_name: str) -> bytes | None:
    """Vertex generateContent with parts[].speechMetadata.style (REST, no SDK
    version requirement). Vertex Interactions API rejects gemini-3.8-flash-tts
    (400 "not supported by the Interactions API", tested 2026-12-04)."""
    project = (os.environ.get("GOOGLE_CLOUD_PROJECT")
               or os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID") or "")
    if not project:
        return None
    try:
        import google.auth
        import google.auth.transport.requests
        cred, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"])
        cred.refresh(google.auth.transport.requests.Request())
        body = {
            "contents": [{"role": "user", "parts": [
                ({"text": tx, "speechMetadata": {"style": st}} if st else {"text": tx})
                for st, tx in segments]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": voice_name}}},
            },
        }
        if TTS_LANG:
            body["generationConfig"]["speechConfig"]["languageCode"] = TTS_LANG
        url = (f"https://aiplatform.googleapis.com/v1/projects/{project}/locations/"
               f"global/publishers/google/models/{TTS_MODEL}:generateContent")
        resp = _http_post_json(url, body, {"Authorization": f"Bearer {cred.token}"})
        b64 = resp["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        return base64.b64decode(b64)
    except Exception as e:
        print(f"[tts] metadata Vertex (project={project}) failed: {_http_error_text(e)}",
              file=sys.stderr)
        return None


def _generate_metadata_gateway(segments, voice_name: str) -> bytes | None:
    """Gateway generateContent with parts[].speechMetadata.style — same body as the Vertex
    variant (the gateway forwards Gemini-native requests to Vertex as-is)."""
    base, api_key = _gateway_base(), os.environ.get("GEMINI_API_KEY", "")
    if not base or not api_key:
        return None
    try:
        body = _speech_body([({"text": tx, "speechMetadata": {"style": st}} if st else {"text": tx})
                             for st, tx in segments], voice_name)
        resp = _http_post_json(f"{base}/v1beta/models/{TTS_MODEL}:generateContent",
                               body, {"x-goog-api-key": api_key})
        b64 = resp["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        return base64.b64decode(b64)
    except Exception as e:
        print(f"[tts] metadata gateway failed: {_http_error_text(e)}", file=sys.stderr)
        return None


def _generate_metadata(segments, voice_name: str) -> bytes | None:
    """speech_metadata.style request: gateway only when GOOGLE_GEMINI_BASE_URL is set,
    otherwise Vertex → Developer API interactions."""
    if _gateway_base():
        _ensure_gemini_api_key()
        return _generate_metadata_gateway(segments, voice_name)
    data = _generate_metadata_vertex(segments, voice_name)
    if data is None:
        _ensure_gemini_api_key()
        data = _generate_metadata_dev(segments, voice_name, os.environ.get("GEMINI_API_KEY", ""))
    return data


def _generate_metadata_dev(segments, voice_name: str, api_key: str) -> bytes | None:
    """Developer API Interactions endpoint, the documented 3.8 interface (REST).
    Its generateContent rejects speechMetadata (400 Unknown name), so only this."""
    if not api_key:
        return None
    try:
        body = {
            "model": TTS_MODEL,
            "input": [{"type": "user_input", "content": [
                ({"type": "text", "text": tx,
                  "annotations": [{"type": "speech_metadata", "style": st}]}
                 if st else {"type": "text", "text": tx})
                for st, tx in segments]}],
            "response_format": {"type": "audio"},
            "generation_config": {"speech_config": [{"voice": voice_name}]},
        }
        resp = _http_post_json(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            body, {"x-goog-api-key": api_key})
        audio = None
        for step in resp.get("steps", []):
            for c in step.get("content", []):
                if c.get("type") == "audio" and c.get("data"):
                    audio = c["data"]  # last audio block, like SDK output_audio
        return base64.b64decode(audio) if audio else None
    except Exception as e:
        print(f"[tts] metadata Dev API interactions failed: {_http_error_text(e)}",
              file=sys.stderr)
        return None


def _ensure_gemini_api_key():
    """Ensure GEMINI_API_KEY is in env; load from ~/.zshenv or ~/.claude/settings.json if missing."""
    INVALID_VALUES = {"proxy", "", "your-api-key-here"}
    # Gateway keys are not Google API keys, so the AIza prefix check only applies without one.
    gateway = bool(_gateway_base())
    for var in ("GEMINI_API_KEY", "GOOGLE_GENAI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(var, "")
        if val and val.lower() not in INVALID_VALUES and (gateway or val.startswith("AIza")):
            if gateway and var != "GEMINI_API_KEY" and not os.environ.get("GEMINI_API_KEY"):
                os.environ["GEMINI_API_KEY"] = val
            return
    # Try ~/.zshenv
    zshenv = os.path.expanduser("~/.zshenv")
    if os.path.exists(zshenv):
        with open(zshenv) as f:
            for line in f:
                line = line.strip()
                if line.startswith("export GEMINI_API_KEY="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        os.environ["GEMINI_API_KEY"] = val
                        return
    # Try ~/.claude/settings.json (bot process may not inherit Claude Code env)
    import json
    settings_path = os.path.expanduser("~/.claude/settings.json")
    if os.path.exists(settings_path):
        try:
            with open(settings_path) as f:
                settings = json.load(f)
            env = settings.get("env", {})
            for var in ("GEMINI_API_KEY", "GOOGLE_GENAI_API_KEY", "GOOGLE_API_KEY"):
                if env.get(var):
                    os.environ[var] = env[var]
                    return
        except Exception:
            pass


def _tts_config(voice_name: str):
    from google.genai import types
    return types.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
            ),
            language_code=TTS_LANG or None,
        ),
    )


def _extract_audio_bytes(response) -> bytes | None:
    part = response.candidates[0].content.parts[0]
    if part.inline_data and part.inline_data.data:
        d = part.inline_data.data
        return base64.b64decode(d) if isinstance(d, str) else d
    return None


def _generate_gemini_sdk(text: str, voice_name: str, api_key: str) -> bytes | None:
    """Generate via Gemini Developer API (generativelanguage.googleapis.com).
    Fails with 400 FAILED_PRECONDITION in restricted regions (e.g. Hong Kong)."""
    try:
        from google import genai
        # Gateway mode: the SDK reads GOOGLE_GEMINI_BASE_URL itself; vertexai=False so a
        # stray GOOGLE_GENAI_USE_VERTEXAI=true cannot turn this into a Vertex call.
        client = genai.Client(api_key=api_key, **({"vertexai": False} if _gateway_base() else {}))
        r = client.models.generate_content(
            model=TTS_MODEL,
            contents=text,
            config=_tts_config(voice_name),
        )
        return _extract_audio_bytes(r)
    except Exception as e:
        print(f"[tts] gemini SDK (api-key) failed: {type(e).__name__}: {str(e)[:120]}",
              file=sys.stderr)
        return None


def _generate_gemini_vertex(text: str, voice_name: str) -> bytes | None:
    """Generate via Vertex AI (no region restriction, uses ADC + project)."""
    project = (os.environ.get("GOOGLE_CLOUD_PROJECT")
               or os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID")
               or "")
    if not project:
        return None
    try:
        from google import genai
        client = genai.Client(vertexai=True, project=project, location="global")
        r = client.models.generate_content(
            model=TTS_MODEL,
            contents=text,
            config=_tts_config(voice_name),
        )
        return _extract_audio_bytes(r)
    except Exception as e:
        print(f"[tts] gemini Vertex (project={project}) failed: "
              f"{type(e).__name__}: {str(e)[:120]}", file=sys.stderr)
        return None


def _generate_gemini_curl(text: str, voice_name: str, api_key: str) -> bytes | None:
    """Last-resort fallback: curl REST API (bypasses gLinux ECP proxy)."""
    import json
    payload = json.dumps(_speech_body([{"text": text}], voice_name))
    base = _gateway_base() or "https://generativelanguage.googleapis.com"
    try:
        result = subprocess.run(
            ["curl", "-s",
             f"{base}/v1beta/models/{TTS_MODEL}:generateContent",
             "-H", f"x-goog-api-key: {api_key}",
             "-H", "Content-Type: application/json",
             "-d", payload],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            print(f"[tts] gemini curl failed: rc={result.returncode}", file=sys.stderr)
            return None
        import json as _j
        resp = _j.loads(result.stdout)
        if "error" in resp:
            print(f"[tts] gemini curl API error: {str(resp['error'])[:120]}", file=sys.stderr)
            return None
        b64_data = resp["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
        return base64.b64decode(b64_data)
    except Exception as e:
        print(f"[tts] gemini curl exception: {type(e).__name__}: {str(e)[:120]}",
              file=sys.stderr)
        return None


# 内网 [REDACTED] 上的 Google 内部生成 CLI（Jetski 体系自带的能力）。用本人公司身份
# 调 Beyond 网关，不要 API key、不要 Vertex 项目 —— 那两条在 [REDACTED] 上常年不通
# （key 无效、ADC 没权限），以前只能一路退到 Edge，而 Edge 也会被 403。
BEYOND_GENERATE_BIN = os.environ.get(
    "BEYOND_GENERATE_BIN", "[REDACTED]releases/[REDACTED]/generate")


def _generate_beyond(text: str, voice_name: str) -> str | None:
    """内部 `generate tts`，成功返回 WAV 路径。不在内网机器上就直接跳过。"""
    if not os.access(BEYOND_GENERATE_BIN, os.X_OK):
        return None
    wav_path = tempfile.mktemp(suffix=".wav", prefix="tts-")
    try:
        r = subprocess.run(
            [BEYOND_GENERATE_BIN, f"-output={wav_path}", "tts",
             f"-voice={voice_name}", text],
            capture_output=True, text=True, timeout=120,
        )
    except Exception as e:
        print(f"[tts] beyond generate exception: {type(e).__name__}: {str(e)[:120]}",
              file=sys.stderr)
        return None
    if r.returncode != 0 or not os.path.exists(wav_path) or os.path.getsize(wav_path) == 0:
        print(f"[tts] beyond generate failed: rc={r.returncode} "
              f"{(r.stderr or r.stdout).strip()[-200:]}", file=sys.stderr)
        return None
    return wav_path


def generate_gemini(text: str, voice: str, style_mode: str = "inline", style: str = "") -> str:
    """Generate OGG Opus audio via Gemini 3.8 Flash TTS.
    Order: internal `generate` CLI ([REDACTED] only) → Vertex AI (ADC) →
    Developer API (api key) → curl REST.
    With GOOGLE_GEMINI_BASE_URL set (gateway mode): SDK → curl against the gateway only.
    Vertex is preferred because generativelanguage.googleapis.com is region-restricted
    in Hong Kong / mainland China (returns 400 FAILED_PRECONDITION).

    style_mode="metadata" first tries per-segment speech_metadata.style
    (Vertex → Dev API interactions); on failure falls through to inline."""
    voice_name = GEMINI_VOICES.get(voice, voice.capitalize())

    if style_mode == "inline" and style and not _LEGACY_TTS:
        # Whole paragraph in ONE part, [tags] kept inline, plus one global style.
        data = _generate_metadata([(style, text)], voice_name)
        if data is not None:
            wav_path = tempfile.mktemp(suffix=".wav", prefix="tts-")
            _wav_write(wav_path, data)
            return _wav_to_ogg(wav_path)
        print("[tts] inline+style failed, retrying without style", file=sys.stderr)

    if style_mode == "metadata":
        segments = _split_segments(text)
        if segments:
            data = _generate_metadata(segments, voice_name)
            if data is not None:
                wav_path = tempfile.mktemp(suffix=".wav", prefix="tts-")
                _wav_write(wav_path, data)
                return _wav_to_ogg(wav_path)
            print("[tts] metadata mode failed, falling back to inline", file=sys.stderr)

    prompt = _build_prompt(text)

    if _gateway_base():
        # Gateway mode: api key → SDK → curl, both against GOOGLE_GEMINI_BASE_URL. No Vertex.
        _ensure_gemini_api_key()
        api_key = os.environ.get("GEMINI_API_KEY", "")
        data = _generate_gemini_sdk(prompt, voice_name, api_key)
        if data is None:
            data = _generate_gemini_curl(prompt, voice_name, api_key)
        if data is None:
            raise RuntimeError("Gemini TTS failed via gateway SDK and curl (see stderr above)")
        wav_path = tempfile.mktemp(suffix=".wav", prefix="tts-")
        _wav_write(wav_path, data)
        return _wav_to_ogg(wav_path)

    wav_path = _generate_beyond(prompt, voice_name)
    if wav_path:
        return _wav_to_ogg(wav_path)

    data = _generate_gemini_vertex(prompt, voice_name)
    if data is None:
        _ensure_gemini_api_key()
        api_key = os.environ.get("GEMINI_API_KEY", "")
        data = _generate_gemini_sdk(prompt, voice_name, api_key)
        if data is None:
            data = _generate_gemini_curl(prompt, voice_name, api_key)

    if data is None:
        raise RuntimeError("Gemini TTS failed via Vertex, SDK, and curl (see stderr above)")

    wav_path = tempfile.mktemp(suffix=".wav", prefix="tts-")
    _wav_write(wav_path, data)
    return _wav_to_ogg(wav_path)


async def generate_edge(text: str, voice: str, rate: str) -> str:
    """Generate OGG Opus audio via Edge TTS (fallback)."""
    import edge_tts

    voice_full = EDGE_VOICES.get(voice, voice)
    mp3_path = tempfile.mktemp(suffix=".mp3", prefix="tts-")
    communicate = edge_tts.Communicate(text, voice_full, rate=rate)
    await communicate.save(mp3_path)
    return _mp3_to_ogg(mp3_path)


def main():
    parser = argparse.ArgumentParser(description="Generate speech audio (Gemini TTS / Edge TTS)")
    parser.add_argument("text", help="Text to convert to speech (supports Gemini audio tags like [excitedly])")
    parser.add_argument(
        "--voice", default=None,
        help="Voice name (default: aoede for Gemini, xiaoxiao for Edge)",
    )
    parser.add_argument(
        "--engine", default="gemini", choices=["gemini", "edge"],
        help="TTS engine: gemini (default) or edge (fallback)",
    )
    parser.add_argument(
        "--rate", default="+0%",
        help="Speech rate (Edge TTS only), e.g. '+20%%' or '-10%%'",
    )
    parser.add_argument(
        "--style-mode", default=os.environ.get("TTS_STYLE_MODE", "inline"),
        choices=STYLE_MODES,
        help="Gemini only. inline (default): whole text in one request, [tags] kept inline. "
             "metadata: split on [tags], one speech_metadata.style per segment (env TTS_STYLE_MODE)",
    )
    parser.add_argument(
        "--style", default=os.environ.get("TTS_STYLE", ""),
        help="inline mode: optional ONE short delivery description for the whole text "
             "(speech_metadata.style), e.g. 'casual, friendly'. Env TTS_STYLE; empty = none",
    )
    parser.add_argument(
        "--list-voices", action="store_true",
        help="List available voices for selected engine",
    )
    args = parser.parse_args()

    if args.list_voices:
        if args.engine == "gemini":
            print(f"Gemini TTS voices ({TTS_MODEL}):")
            for short, full in GEMINI_VOICES.items():
                print(f"  {short:16s} → {full}")
        else:
            print("Edge TTS voices:")
            for short, full in EDGE_VOICES.items():
                print(f"  {short:12s} → {full}")
        return

    engine = args.engine
    voice = args.voice
    if voice is None:
        voice = DEFAULT_GEMINI_VOICE if engine == "gemini" else DEFAULT_EDGE_VOICE

    style_mode = args.style_mode if engine == "gemini" else "inline"
    style = args.style.strip() if style_mode == "inline" else ""
    key = _cache_key(args.text, voice, engine, style_mode, style)
    cached = _cache_get(key)
    if cached:
        print(cached)
        return

    if engine == "gemini":
        try:
            ogg_path = generate_gemini(args.text, voice, style_mode, style)
        except Exception as e:
            import traceback
            print(f"Gemini TTS failed: {e}", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            try:
                with open("/tmp/tts-gemini-debug.log", "a") as dbg:
                    from datetime import datetime
                    dbg.write(f"\n{'='*60}\n{datetime.now()}\n")
                    dbg.write(f"Error: {e}\n")
                    traceback.print_exc(file=dbg)
                    dbg.write(f"GEMINI_API_KEY set: {'GEMINI_API_KEY' in os.environ}\n")
                    dbg.write(f"GOOGLE_API_KEY set: {'GOOGLE_API_KEY' in os.environ}\n")
            except Exception:
                pass
            voice = DEFAULT_EDGE_VOICE
            ogg_path = asyncio.run(generate_edge(args.text, voice, args.rate))
            key = _cache_key(args.text, voice, "edge")
    else:
        ogg_path = asyncio.run(generate_edge(args.text, voice, args.rate))

    cache_path = _cache_put(key, ogg_path)
    os.unlink(ogg_path)
    print(cache_path)


if __name__ == "__main__":
    main()
