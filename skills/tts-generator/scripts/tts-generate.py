#!/usr/bin/env python3
"""Generate speech audio using Gemini 3.8 Flash TTS (primary) or Edge TTS (fallback).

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


def _cache_key(text: str, voice: str, engine: str) -> str:
    # gemini: "wav2" invalidates entries written before the RIFF double-wrap fix
    # (they start with a click).
    if engine == "gemini":
        engine = "gemini-wav2-inline"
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
            "ffmpeg", "-y", "-i", wav_path,
            "-c:a", "libopus",
            "-b:a", "48k",
            "-ar", "48000",
            "-ac", "1",
            "-application", "voip",
            ogg_path,
        ],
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
            "ffmpeg", "-y", "-i", mp3_path,
            "-c:a", "libopus",
            "-b:a", "48k",
            "-ar", "48000",
            "-ac", "1",
            "-application", "voip",
            ogg_path,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
    )
    os.unlink(mp3_path)
    return ogg_path


def _build_prompt(text: str) -> str:
    """Build a prompt for Gemini TTS.

    Single leading tag:  "[excitedly] 太好了！" → director instruction + clean transcript
    Multiple inline tags or no tags: passed through as-is (Gemini natively handles inline audio tags)
    """
    tags = re.findall(r"\[[^\]]+\]", text)
    if len(tags) == 1:
        m = re.match(r"^\[([^\]]+)\]\s*", text)
        if m:
            emotion = m.group(1)
            transcript = text[m.end():]
            return f"Say the following in Chinese, {emotion}:\n{transcript}"
    return text


def _ensure_gemini_api_key():
    """Ensure GEMINI_API_KEY is in env; load from ~/.zshenv or ~/.claude/settings.json if missing."""
    INVALID_VALUES = {"proxy", "", "your-api-key-here"}
    for var in ("GEMINI_API_KEY", "GOOGLE_GENAI_API_KEY", "GOOGLE_API_KEY"):
        val = os.environ.get(var, "")
        if val and val.lower() not in INVALID_VALUES and val.startswith("AIza"):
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
            )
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
        client = genai.Client(api_key=api_key)
        r = client.models.generate_content(
            model="gemini-3.8-flash-tts",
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
            model="gemini-3.8-flash-tts",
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
    payload = json.dumps({
        "contents": [{"parts": [{"text": text}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {
                "voiceConfig": {
                    "prebuiltVoiceConfig": {"voiceName": voice_name}
                }
            }
        }
    })
    try:
        result = subprocess.run(
            ["curl", "-s",
             "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-tts:generateContent",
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


# 内网 cloudtop 上的 Google 内部生成 CLI（Jetski 体系自带的能力）。用本人公司身份
# 调 Beyond 网关，不要 API key、不要 Vertex 项目 —— 那两条在 cloudtop 上常年不通
# （key 无效、ADC 没权限），以前只能一路退到 Edge，而 Edge 也会被 403。
BEYOND_GENERATE_BIN = os.environ.get(
    "BEYOND_GENERATE_BIN", "/google/bin/releases/gemini-agents-generate/generate")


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


def generate_gemini(text: str, voice: str) -> str:
    """Generate OGG Opus audio via Gemini 3.8 Flash TTS.
    Order: internal `generate` CLI (cloudtop only) → Vertex AI (ADC) →
    Developer API (api key) → curl REST.
    Vertex is preferred because generativelanguage.googleapis.com is region-restricted
    in Hong Kong / mainland China (returns 400 FAILED_PRECONDITION)."""
    voice_name = GEMINI_VOICES.get(voice, voice.capitalize())
    prompt = _build_prompt(text)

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
        "--list-voices", action="store_true",
        help="List available voices for selected engine",
    )
    args = parser.parse_args()

    if args.list_voices:
        if args.engine == "gemini":
            print("Gemini 3.8 Flash TTS voices:")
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

    key = _cache_key(args.text, voice, engine)
    cached = _cache_get(key)
    if cached:
        print(cached)
        return

    if engine == "gemini":
        try:
            ogg_path = generate_gemini(args.text, voice)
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
