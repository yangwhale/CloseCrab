"""理解复述（closecrab/voice/understand_ack.py）：收拾输出、太短不发、没 key 不发、超时不念。"""
import asyncio

import pytest

from closecrab.voice import understand_ack as ua


def test_clean():
    assert ua.clean("「行，我去查查。」") == "行，我去查查。"
    assert ua.clean("**好嘞**，这就办\n第二行") == "好嘞，这就办"
    assert ua.clean("") == ""
    assert ua.clean("长" * (ua.MAX_CHARS + 1)) == ""


def test_short_text_skipped(monkeypatch):
    monkeypatch.setenv("LITELLM_KEY", "x")
    assert asyncio.run(ua.understand("好的")) == ""


def test_no_key_skipped(monkeypatch):
    monkeypatch.delenv("LITELLM_KEY", raising=False)
    monkeypatch.delenv("LITELLM_MASTER_KEY", raising=False)
    assert asyncio.run(ua.understand("帮我把那个配置改一下吧")) == ""


def test_timeout_returns_empty(monkeypatch):
    """端点不回 → 超时返回空串，不抛。"""
    async def run():
        async def handler(reader, writer):
            await asyncio.sleep(5)
        srv = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        monkeypatch.setattr(ua, "ENDPOINT", f"http://127.0.0.1:{port}/v1/chat/completions")
        monkeypatch.setenv("LITELLM_KEY", "x")
        try:
            return await ua.understand("帮我把那个配置改一下吧", timeout=0.3)
        finally:
            srv.close()
    assert asyncio.run(run()) == ""
