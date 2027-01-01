#!/usr/bin/env python3
"""`local-stack.sh --check` 的第 6、7 项：朗读、听写各**真调一次**。

不查 IAM 角色 —— 权限、API 开没开、区域、模型名、配额、组织策略，一次真调全能暴露。

  1. 朗读：Vertex 上的 TTS 模型（默认同 bot：`closecrab.speech.tts_config.DEFAULT_TTS_MODEL`，
     `TTS_MODEL` 可覆盖）念一句短话，拿到 PCM，存成 WAV
  2. 听写：拿上一步那段 WAV 去识别 —— Chirp 3（bot 的主听写）和 Gemini（兜底）各一次，
     走 bot 同一份代码（`closecrab.speech.stt.STTEngine`）

输出一行一项 JSON：{"item": "tts"|"chirp3"|"gemini_stt", "ok": bool, "detail": "..."}。
退出码：全过 0，有失败 1。朗读失败时听写两项用不了音频，标失败并说明原因。

项目取 `--project`，没给就 `GOOGLE_CLOUD_PROJECT`。不碰 Firestore。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PHRASE = "你好，测试一下。"
TTS_RATE = 24000


def emit(item: str, ok: bool, detail: str) -> None:
    print(json.dumps({"item": item, "ok": ok, "detail": detail}, ensure_ascii=False), flush=True)


def do_tts(project: str, voice: str) -> tuple[bytes, str]:
    from google import genai
    from google.genai import types
    from closecrab.speech.tts_config import DEFAULT_TTS_MODEL
    model = os.environ.get("TTS_MODEL") or DEFAULT_TTS_MODEL
    client = genai.Client(vertexai=True, project=project,
                          location=os.environ.get("GOOGLE_CLOUD_LOCATION", "global"),
                          http_options=types.HttpOptions(timeout=60000))
    resp = client.models.generate_content(
        model=model, contents=PHRASE,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)),
                language_code="zh-CN")))
    pcm = b""
    for cand in resp.candidates or []:
        for part in (cand.content.parts if cand.content else []) or []:
            if part.inline_data and part.inline_data.data:
                pcm += part.inline_data.data
    if not pcm:
        raise RuntimeError(f"{model} 没返回音频")
    return pcm, model


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""))
    ap.add_argument("--voice", default="Orus")
    ap.add_argument("--keep", default="", help="把合成的 WAV 存到这里（调试用）")
    args = ap.parse_args()
    if not args.project:
        emit("tts", False, "没有 Vertex 项目（GOOGLE_CLOUD_PROJECT / gcloud config project）")
        emit("chirp3", False, "跳过：没有项目")
        emit("gemini_stt", False, "跳过：没有项目")
        return 1

    fails = 0
    wav_path = None
    t0 = time.time()
    try:
        pcm, model = do_tts(args.project, args.voice)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(TTS_RATE)
            w.writeframes(pcm)
        fd, wav_path = tempfile.mkstemp(suffix=".wav", prefix="cc-voicecheck-")
        with os.fdopen(fd, "wb") as f:
            f.write(buf.getvalue())
        if args.keep:
            Path(args.keep).write_bytes(buf.getvalue())
        emit("tts", True, f"{model} 念「{PHRASE}」→ {len(pcm) / 2 / TTS_RATE:.1f}s 音频，{time.time() - t0:.1f}s")
    except Exception as e:  # noqa: BLE001 — 检查脚本，报错原文就是诊断信息
        fails += 1
        emit("tts", False, f"{type(e).__name__}: {str(e)[:400]}")

    from closecrab.speech.stt import STTEngine
    eng = STTEngine(engine="chirp3", project=args.project)
    for item, fn in (("chirp3", eng._transcribe_chirp3), ("gemini_stt", eng._transcribe_gemini)):
        if not wav_path:
            fails += 1
            emit(item, False, "跳过：朗读没拿到测试音频")
            continue
        t0 = time.time()
        try:
            text = fn(wav_path)
            ok = bool(text) and ("测试" in text or "你好" in text)
            if not ok:
                fails += 1
            emit(item, ok, f"识别为「{text}」，{time.time() - t0:.1f}s"
                 + ("" if ok else "（没认出测试句）"))
        except Exception as e:  # noqa: BLE001
            fails += 1
            emit(item, False, f"{type(e).__name__}: {str(e)[:400]}")
    if wav_path:
        os.unlink(wav_path)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
