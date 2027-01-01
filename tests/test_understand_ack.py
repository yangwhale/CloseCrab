"""理解复述（closecrab/voice/understand_ack.py）：收拾输出、太短不发、主选三秒内用主选、超时换备选、两边都记。"""
import asyncio
import json

from closecrab.voice import understand_ack as ua


def test_clean():
    assert ua.clean("「行，我去查查。」") == "行，我去查查。"
    assert ua.clean("**好嘞**，这就办\n第二行") == "好嘞，这就办"
    assert ua.clean("") == ""
    assert ua.clean("长" * (ua.MAX_CHARS + 1)) == ""


def test_short_text_skipped(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("太短的不该调模型")
    monkeypatch.setattr(ua, "_ask", boom)
    assert asyncio.run(ua.understand("好的")) == ""


def _fake(monkeypatch, tmp_path, delays, texts=None):
    texts = texts or {"primary": "行，Sonnet 听懂了。", "backup": "好嘞，Gemini 听懂了。"}
    monkeypatch.setattr(ua, "LOG_PATH", str(tmp_path / "ack.jsonl"))
    which = {ua.PRIMARY: "primary", ua.BACKUP: "backup"}

    async def ask(model, text, timeout):
        name = which[model]
        await asyncio.sleep(delays[name])
        return {"model": model, "secs": delays[name], "raw": texts[name], "text": texts[name], "status": "ok"}
    monkeypatch.setattr(ua, "_ask", ask)


def _run_and_drain(coro):
    async def go():
        r = await coro
        await asyncio.sleep(0.5)      # 等记录那个后台任务写完
        return r
    return asyncio.run(go())


def _rec(tmp_path):
    lines = (tmp_path / "ack.jsonl").read_text().splitlines()
    assert len(lines) == 1
    return json.loads(lines[0])


def test_primary_in_time_wins(monkeypatch, tmp_path):
    _fake(monkeypatch, tmp_path, {"primary": 0.1, "backup": 0.05})
    assert _run_and_drain(ua.understand("帮我把那个配置改一下吧", timeout=0.3)) == "行，Sonnet 听懂了。"
    r = _rec(tmp_path)
    assert r["used"] == "primary" and r["primary"]["status"] == "ok" and r["backup"]["status"] == "ok"


def test_primary_late_uses_backup_and_records_real_time(monkeypatch, tmp_path):
    _fake(monkeypatch, tmp_path, {"primary": 0.4, "backup": 0.05})
    assert _run_and_drain(ua.understand("帮我把那个配置改一下吧", timeout=0.2)) == "好嘞，Gemini 听懂了。"
    r = _rec(tmp_path)
    assert r["used"] == "backup" and r["primary"]["secs"] == 0.4


def test_both_late_says_nothing(monkeypatch, tmp_path):
    _fake(monkeypatch, tmp_path, {"primary": 0.4, "backup": 0.4})
    assert _run_and_drain(ua.understand("帮我把那个配置改一下吧", timeout=0.1)) == ""
    assert _rec(tmp_path)["used"] is None


def test_model_hang_returns_empty(monkeypatch, tmp_path):
    """两边 SDK 调用都不回 → 到点返回空串，不抛；超时也记进日志。"""
    async def hang(model, text):
        await asyncio.sleep(5)
    monkeypatch.setattr(ua, "_call_claude", hang)
    monkeypatch.setattr(ua, "_call_gemini", hang)
    monkeypatch.setattr(ua, "RECORD_S", 0.4)
    monkeypatch.setattr(ua, "LOG_PATH", str(tmp_path / "ack.jsonl"))
    assert _run_and_drain(ua.understand("帮我把那个配置改一下吧", timeout=0.2)) == ""
    r = _rec(tmp_path)
    assert r["used"] is None and r["primary"]["status"] == "timeout" and r["backup"]["status"] == "timeout"


def test_ask_routes_by_model_and_reports_errors(monkeypatch):
    """claude-* 走 Anthropic，其余走 Gemini；SDK 抛带状态码的异常记成 http_N。"""
    seen = []

    async def claude(model, text):
        seen.append(("claude", model))
        return "「好嘞，这就查。」"

    async def gemini(model, text):
        seen.append(("gemini", model))
        err = RuntimeError("quota")
        err.code = 429
        raise err
    monkeypatch.setattr(ua, "_call_claude", claude)
    monkeypatch.setattr(ua, "_call_gemini", gemini)
    a = asyncio.run(ua._ask("claude-sonnet-5-6", "帮我查一下明天香港天气", 1))
    b = asyncio.run(ua._ask("gemini-3-flash-preview", "帮我查一下明天香港天气", 1))
    assert a["status"] == "ok" and a["text"] == "好嘞，这就查。"
    assert b["status"] == "http_429" and b["text"] == ""
    assert seen == [("claude", "claude-sonnet-5-6"), ("gemini", "gemini-3-flash-preview")]
