#!/usr/bin/env python3
"""web channel 鉴权（2027-01-01，安全审计第 23/24 条）。

要钉住的：
  1. 监听非回环地址又没令牌 ⇒ 拒绝启动（WebChannel 构造 / check_listen_config 抛 ValueError）
  2. 令牌来源：`channels.web.auth_token_env` 指的环境变量 > `CLOSECRAB_WEB_TOKEN`；配了变量名却是空的 ⇒ 报错
  3. 配了令牌 ⇒ 每个请求要 `Authorization: Bearer <令牌>`，错 / 缺 ⇒ 401
  4. 回环监听查 Host 头（挡 DNS rebinding）：只认 127.0.0.1 / localhost / [::1]（可带端口）
  5. 没令牌 + 回环：照旧放行（兼容现有 bot）

跑法：`python3 -m pytest -q test_web_auth.py`
"""
import asyncio
import sys

sys.path.insert(0, ".")

import pytest  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from closecrab.channels import web as W  # noqa: E402


# ── 1/2：启动检查与令牌来源 ───────────────────────────────────────────────

@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "::1", "[::1]", "LOCALHOST"])
def test_loopback_hosts(host):
    assert W.is_loopback_host(host)
    W.check_listen_config(host, "")          # 回环 + 没令牌：照旧能起


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "203.0.113.5", "198.51.100.7", "example.com"])
def test_non_loopback_without_token_refuses(host):
    assert not W.is_loopback_host(host)
    with pytest.raises(ValueError):
        W.check_listen_config(host, "")
    with pytest.raises(ValueError):
        W.WebChannel(core=None, host=host, port=8800)
    W.check_listen_config(host, "s3cret")    # 配了令牌就能起


def test_token_resolution(monkeypatch):
    monkeypatch.delenv(W.WEB_TOKEN_ENV, raising=False)
    monkeypatch.delenv("MY_WEB_TOK", raising=False)
    assert W.resolve_auth_token("") == ""
    monkeypatch.setenv(W.WEB_TOKEN_ENV, "  fallback  ")
    assert W.resolve_auth_token("") == "fallback"
    monkeypatch.setenv("MY_WEB_TOK", "per-bot")
    assert W.resolve_auth_token("MY_WEB_TOK") == "per-bot"      # 配的变量优先
    monkeypatch.delenv("MY_WEB_TOK")
    with pytest.raises(ValueError):                              # 配了名字却是空的：不许悄悄退成不鉴权
        W.resolve_auth_token("MY_WEB_TOK")


def test_bearer_and_host_helpers():
    assert W.bearer_ok("Bearer abc", "abc")
    assert W.bearer_ok("bearer  abc ", "abc")
    for bad in ["", "abc", "Bearer abd", "Basic abc", "Bearer", "Bearer abcd"]:
        assert not W.bearer_ok(bad, "abc"), bad
    assert not W.bearer_ok("Bearer ", "")                        # 没令牌时不会「空对空」放行
    for ok in ["127.0.0.1", "127.0.0.1:8810", "localhost:8800", "LOCALHOST", "[::1]:8800", "[::1]"]:
        assert W.host_header_ok(ok), ok
    for bad in ["", "evil.com", "evil.com:8810", "127.0.0.1.evil.com", "localhost.evil.com:80",
                "[::2]:80", "203.0.113.9:8810"]:
        assert not W.host_header_ok(bad), bad


# ── 3/4/5：中间件 ─────────────────────────────────────────────────────────

def _run(ch, fn):
    async def go():
        async with TestClient(TestServer(ch.build_app())) as c:
            return await fn(c)
    return asyncio.run(go())


def test_loopback_no_token_checks_host_header_only():
    ch = W.WebChannel(core=None, bot_name="t", host="127.0.0.1", port=8800)

    async def fn(c):
        ok = await c.get("/api/health", headers={"Host": "127.0.0.1:8800"})
        lh = await c.get("/api/health", headers={"Host": "localhost"})
        evil = await c.get("/api/health", headers={"Host": "evil.example:8800"})
        evil_post = await c.post("/api/chat", json={"text": "hi"}, headers={"Host": "attacker.test"})
        return ok.status, (await ok.json())["bot"], lh.status, evil.status, evil_post.status
    assert _run(ch, fn) == (200, "t", 200, 403, 403)


def test_token_required_when_configured():
    ch = W.WebChannel(core=None, bot_name="t", host="127.0.0.1", port=8800, auth_token="s3cret")
    H = {"Host": "127.0.0.1:8800"}

    async def fn(c):
        none = await c.get("/api/health", headers=H)
        wrong = await c.get("/api/health", headers={**H, "Authorization": "Bearer nope"})
        good = await c.get("/api/health", headers={**H, "Authorization": "Bearer s3cret"})
        index = await c.get("/", headers=H)
        chat = await c.post("/api/chat", json={"text": "hi"}, headers=H)
        # 令牌对了、Host 不对：回环监听照样挡
        rebind = await c.get("/api/health", headers={"Host": "evil.test", "Authorization": "Bearer s3cret"})
        return (none.status, none.headers.get("WWW-Authenticate"), wrong.status, good.status,
                index.status, chat.status, rebind.status)
    assert _run(ch, fn) == (401, "Bearer", 401, 200, 401, 401, 403)


def test_non_loopback_with_token_skips_host_check():
    ch = W.WebChannel(core=None, bot_name="t", host="0.0.0.0", port=8800, auth_token="s3cret")

    async def fn(c):
        good = await c.get("/api/health", headers={"Host": "tpuguru.example", "Authorization": "Bearer s3cret"})
        bad = await c.get("/api/health", headers={"Host": "tpuguru.example"})
        return good.status, bad.status
    assert _run(ch, fn) == (200, 401)


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
