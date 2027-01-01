"""理解复述（understand ack）—— 转写一出来，并行让快模型用一句口语回应「我听懂了你要我干什么」。

Chris 2026-12-22：
- 20:37 转写结果并行丢给 Sonnet 5.6（思考关掉），回一句熟人随口应一声的话，主任务不等它；三秒没回来就不念。
- 20:50 改成**同时调两个**：主选 Sonnet 5.6，备选 Gemini 3 Flash。Sonnet 三秒内回来用 Sonnet；到三秒还没回来，
  用 Gemini 的（它约 1 秒）。每一次两边的耗时和原文都记下来（`LOG_PATH`），过一阵统计 Sonnet 超三秒的次数、
  超了实际用多久、两边回复质量差多少。三秒的上限先不动（20:47）。

12-30 起直连 Vertex（本机 LiteLLM 下线）：Claude 走 `AsyncAnthropicVertex`（复用 `utils.info_scorer` 那个客户端，
ADC），Gemini 走 google-genai 的 Vertex 模式（async 客户端，进程内复用）。Sonnet 5.6 在 Vertex 上**关不掉思考**
（`thinking.type=disabled` 报 400，effort 也没有 none），只能 `effort=low`，偶尔仍带一小段思考块，只取文字块；
Gemini 3 Flash 用 `thinking_level=MINIMAL`。

选型依据（12-22 实测，当时走本机 LiteLLM，八段 Chris 原话并排）：Sonnet 5.6 约 1.4–2.7 秒、八段都听对、能复述细节；
Gemini 3 Flash 约 1 秒、方向对但细节少；Haiku 4.5 会把自己当主任务（「我没看到你之前的问题」）；
Gemini 3.6 Flash 几处听岔；2.5 Flash Lite 一半是「哦，知道了」。保温（复用连接）实测无收益。

念的时候走中间提示那一档（`livekit._say_extmic_hint`）：正式回复在播 / 在排队就丢，排着没念的会被正式回复清掉，
所以晚到不会跟正式回复撞上。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("closecrab.voice.understand_ack")

PRIMARY = os.environ.get("CLOSECRAB_ACK_MODEL", "claude-sonnet-5-6")
BACKUP = os.environ.get("CLOSECRAB_ACK_BACKUP_MODEL", "gemini-3-flash-preview")
LOCATION = "global"
LOG_PATH = os.path.expanduser(os.environ.get("CLOSECRAB_ACK_LOG", "~/.closecrab/understand_ack.jsonl"))
TIMEOUT_S = 3.0      # 念不念的上限
RECORD_S = 15.0      # 超时后还接着等多久，只为记下真实耗时
MIN_CHARS = 6        # 「好」「停」「继续」这种太短的不复述
MAX_CHARS = 40       # 模型偶尔超长，超了就不念
MAX_TOKENS = 200     # Sonnet 偶尔带一小段思考块，留点余量免得文字被截

SYSTEM_PROMPT = (
    "你是语音助手 Jarvis。用户刚说了一段话（语音转写，可能有同音错字）。用一句口语化的中文简短回应，"
    "让用户知道你听懂了他要你做什么。不超过30字，像熟人之间随口应一声；不要回答问题本身，不要编结果，"
    "不要用「明白，你是要」这类套话。"
)


def clean(reply: str) -> str:
    """模型回的那句收拾成能念的：去掉引号 / markdown / 换行；空或超长返回空串。"""
    s = (reply or "").strip()
    s = re.sub(r"[*`#>]", "", s)
    s = s.splitlines()[0].strip() if s else ""
    s = s.strip("\"'“”‘’「」 ")
    if not s or len(s) > MAX_CHARS:
        return ""
    return s


_gemini = None


def _gemini_client():
    """google-genai 的 Vertex 客户端，进程内复用（ADC；显式 vertexai=True，环境里的 GEMINI_API_KEY 不影响）。"""
    global _gemini
    if _gemini is None:
        from google import genai
        from ..utils.gcp_env import vertex_project
        _gemini = genai.Client(vertexai=True, project=vertex_project(), location=LOCATION)
    return _gemini


async def _call_claude(model: str, text: str) -> str:
    from closecrab.utils.info_scorer import _get_client
    client = await _get_client()
    if client is None:
        raise RuntimeError("AsyncAnthropicVertex 不可用")
    resp = await client.messages.create(
        model=model, max_tokens=MAX_TOKENS, system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": text}],
        extra_body={"output_config": {"effort": "low"}},
    )
    return "".join(getattr(b, "text", "") or "" for b in (resp.content or []) if getattr(b, "type", None) == "text")


async def _call_gemini(model: str, text: str) -> str:
    from google.genai import types
    resp = await _gemini_client().aio.models.generate_content(
        model=model, contents=text,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_PROMPT, max_output_tokens=MAX_TOKENS,
            thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        ),
    )
    return resp.text or ""


async def _ask(model: str, text: str, timeout: float) -> dict:
    """调一个模型（claude-* 走 Anthropic Vertex，其余走 Gemini Vertex）。
    返回 {model, secs, raw, text, status}；status ∈ ok / empty / http_N / timeout / error。"""
    t0 = time.monotonic()
    out = {"model": model, "secs": None, "raw": "", "text": "", "status": "error"}
    call = _call_claude if model.startswith("claude") else _call_gemini
    try:
        raw = (await asyncio.wait_for(call(model, text), timeout)).strip()
        out.update(raw=raw, text=clean(raw), status="ok" if clean(raw) else "empty")
    except asyncio.TimeoutError:
        out["status"] = "timeout"
    except Exception as e:  # noqa: BLE001
        log.debug("理解复述模型调用失败（状态已记进结果）", exc_info=True)
        code = getattr(e, "status_code", None) or getattr(e, "code", None)
        out["status"] = f"http_{code}" if isinstance(code, int) else "error"
        out["raw"] = str(e)[:200]
    finally:
        out["secs"] = round(time.monotonic() - t0, 3)
    return out


def _append_log(rec: dict) -> None:
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("理解复述记录写不进去: %s", e)


async def _record_when_done(rec: dict, tasks: dict) -> None:
    """两边都跑完（或到 RECORD_S）再写一行，Sonnet 超时的真实耗时也记得到。"""
    done = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for name, res in zip(tasks, done):
        rec[name] = res if isinstance(res, dict) else {"status": "error", "raw": str(res)[:200]}
    _append_log(rec)


async def understand(text: str, *, timeout: float = TIMEOUT_S) -> str:
    """同时问主选和备选；主选 `timeout` 内回来用主选，否则用备选（到 `timeout` 时已回来的话）。
    都没有返回空串（调用方就不念）。每次两边的结果都异步记进 `LOG_PATH`。"""
    text = (text or "").strip()
    if len(text) < MIN_CHARS:
        return ""
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    tasks = {
        "primary": asyncio.ensure_future(_ask(PRIMARY, text, RECORD_S)),
        "backup": asyncio.ensure_future(_ask(BACKUP, text, RECORD_S)),
    }
    rec = {"ts": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+08:00"), "input": text, "limit_s": timeout, "used": None}

    reply, used = "", None
    try:
        p = await asyncio.wait_for(asyncio.shield(tasks["primary"]), timeout)
        if p["status"] == "ok":
            reply, used = p["text"], "primary"
    except asyncio.TimeoutError:
        pass
    if not reply:
        b = tasks["backup"]
        left = timeout - (loop.time() - t0)
        if not b.done() and left > 0:
            try:
                await asyncio.wait_for(asyncio.shield(b), left)
            except asyncio.TimeoutError:
                pass
        if b.done() and not b.cancelled() and b.result()["status"] == "ok":
            reply, used = b.result()["text"], "backup"
    rec["used"] = used
    rec["decided_s"] = round(loop.time() - t0, 3)
    asyncio.ensure_future(_record_when_done(rec, tasks))
    log.info("理解复述 %.2fs 用 %s: %s", rec["decided_s"], used or "无", reply or "（不念）")
    return reply
