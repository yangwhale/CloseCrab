"""理解复述（understand ack）—— 转写一出来，并行让一个快模型用一句口语回应「我听懂了你要我干什么」。

Chris 2026-12-22 20:37 定：转写结果并行丢给 Sonnet 5.6（思考关掉），回一句熟人随口应一声的话，念完再接
主任务的正式回复；主任务不等它。三秒没回来就不念。

选型依据（同日实测，本机 LiteLLM，八段 Chris 原话、三个模型并排）：Gemini 3.6 Flash 约 1 秒但常听岔
（「挨个调下来不用等」理解反了、「uint8」听成 UEO）；Sonnet 5.6 约 1–2.7 秒，八段都听对、口吻最像随口应。
保温（复用连接）实测无收益，所以每次直接发请求。

念的时候走中间提示那一档（`livekit._say_extmic_hint`）：正式回复在播 / 在排队就丢，排着没念的会被正式回复清掉，
所以晚到不会跟正式回复撞上。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re

import aiohttp

log = logging.getLogger("closecrab.voice.understand_ack")

MODEL = os.environ.get("CLOSECRAB_ACK_MODEL", "claude-sonnet-5-6")
ENDPOINT = os.environ.get("CLOSECRAB_ACK_ENDPOINT", "http://127.0.0.1:18000/v1/chat/completions")
TIMEOUT_S = 3.0
MIN_CHARS = 6        # 「好」「停」「继续」这种太短的不复述
MAX_CHARS = 40       # 模型偶尔超长，超了就不念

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


async def understand(text: str, *, timeout: float = TIMEOUT_S) -> str:
    """让快模型复述一句。超时 / 出错 / 不合格返回空串（调用方就不念）。"""
    text = (text or "").strip()
    if len(text) < MIN_CHARS:
        return ""
    key = os.environ.get("LITELLM_KEY") or os.environ.get("LITELLM_MASTER_KEY", "")
    if not key:
        log.info("理解复述跳过：没有 LITELLM_KEY")
        return ""
    body = {
        "model": MODEL,
        "max_tokens": 120,
        "reasoning_effort": "none",
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": text}],
    }
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as s:
            async with s.post(ENDPOINT, json=body, headers={"Authorization": f"Bearer {key}"}) as r:
                if r.status != 200:
                    log.info("理解复述 HTTP %s，不念", r.status)
                    return ""
                data = await r.json()
        reply = clean(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    except asyncio.TimeoutError:
        log.info("理解复述超过 %.1f 秒，不念", timeout)
        return ""
    except Exception as e:  # noqa: BLE001
        log.warning("理解复述失败: %s", e)
        return ""
    log.info("理解复述 %.2fs: %s", loop.time() - t0, reply or "（空/超长，不念）")
    return reply
