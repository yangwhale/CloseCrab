#!/usr/bin/env python3
"""App 聊天页底部那行小灰字（参与者属性 `cc.status`）。

要钉住的：
  1. 内容跟飞书进度卡片底部那行同源：ctx＝usage_pct、轮次＝turns、模型优先 session_model、
     worker 简称同一张表（飞书那边也改成调它）
  2. 忙时带 started_at（epoch 秒），空闲时 null —— 耗时 App 自己算，服务端不每秒推
  3. app/status.py 去重 + 限频，但 busy 翻转（开始 / 结束）不限；没连上先记下，连上补发
  4. BotCore 一轮：开头发 busy=true、结尾**无论怎样**发 busy=false；发状态出错不影响回答
  5. LiveKit 通道挂上时先给一份空闲的

跑法：`python3 -m pytest -q test_app_status.py`。
"""
import asyncio
import json
import pathlib
import sys
import tempfile
import time
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.core.app_status import build_app_status  # noqa: E402
from closecrab.core.model_display import shorten_worker_name  # noqa: E402
from closecrab.app import status as app_status  # noqa: E402
from closecrab.livekit import room as lk_room  # noqa: E402
from closecrab.livekit import state as lk_state  # noqa: E402


# ── 1/2. 内容 ──────────────────────────────────────────────────────────

def test_fields_match_feishu_footer():
    u = {"usage_pct": 74.4, "turns": 40, "worker_type": "claude",
         "backbone_model": "claude-opus-4-8", "session_model": "claude-opus-5-5[1m]"}
    st = build_app_status(u, busy=True, started_at=1765600000.25)
    assert st == {"busy": True, "started_at": 1765600000.25, "ctx_pct": 74, "turns": 40,
                  "worker": "CC", "model": "Opus 5.5"}


def test_idle_has_no_started_at_and_falls_back_to_backbone():
    st = build_app_status({"worker_type": "openclaw", "backbone_model": "gemini-3.1-pro"},
                          busy=False, started_at=123.0)
    assert st["busy"] is False and st["started_at"] is None
    assert (st["worker"], st["model"], st["ctx_pct"], st["turns"]) == ("OC", "G31P", 0, 0)


def test_empty_usage_does_not_crash():
    st = build_app_status(None, busy=False)
    assert st == {"busy": False, "started_at": None, "ctx_pct": 0, "turns": 0,
                  "worker": "?", "model": ""}


def test_worker_short_names():
    assert [shorten_worker_name(w) for w in ("claude", "kilo", "gemini", "jetski", "agy", "dsh", "")] \
        == ["CC", "KL", "GM", "JS", "AG", "DS", "?"]


def test_unlisted_gemini_names_stay_short():
    from closecrab.core.model_display import shorten_model_name as s
    assert s("gemini-4-alpha-high") == "Alpha H"         # 变体名 + 思考档首字母
    assert s("gemini-4-neon-xhigh") == "Neon XH"
    assert s("gemini-4-alpha") == "Alpha"
    assert s("gemini-4-flash") == "G4F"                  # 标准档位按 G + 版本 + 后缀
    assert s("gemini-3.5-flash-lite") == "G35FL"
    assert s("gemini-4.1-pro-preview") == "G41P-prev"
    assert s("claude-opus-5-5[1m]@default") == "Opus 5.5"
    assert s("gpt-6.3-astra-medium") == "Astra M"
    assert s("gpt-6.3-astra-xhigh") == "Astra XH"
    assert s("gpt-6.2-sol-high") == "Sol H"
    assert s("gpt-5-mini") == "gpt-5-mini"
    assert s("gemini-helium-medium") == "Helium M"
    assert s("gemini-helium-xhigh") == "Helium XH"
    assert s("gemini-flash-next") == "gemini-flash-next"


def test_feishu_footer_uses_shared_worker_table():
    from closecrab.channels.host import HostChannel
    card = HostChannel._build_progress_card(
        None, "x", [], elapsed=5,
        usage={"usage_pct": 74, "turns": 40, "worker_type": "kilo", "backbone_model": "claude-opus-5-5"})
    note = card["elements"][-1]["elements"][0]["content"]
    assert note == "⏱ 5s · 📊 ctx 74% · 🔄 T40 · 👷 KL · 🧠 Opus 5.5"


# ── 3. app/status.py 去重 / 限频 / 补发 ───────────────────────────────────

class FakeLoop:
    def __init__(self):
        self.sent = []

    def is_closed(self):
        return False

    def call_soon_threadsafe(self, fn, *args):
        self.sent.append(json.loads(args[0]))


@pytest.fixture
def lk(monkeypatch):
    loop = FakeLoop()
    monkeypatch.setattr(lk_state, "_loop", loop)
    monkeypatch.setattr(lk_state, "_connected", True)
    monkeypatch.setattr(app_status, "_last_status_text", None)
    monkeypatch.setattr(app_status, "_last_status_at", 0.0)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    return types.SimpleNamespace(loop=loop, clock=clock)


def _st(busy, ctx=10, turns=1):
    return build_app_status({"usage_pct": ctx, "turns": turns, "worker_type": "claude"},
                            busy=busy, started_at=500.0 if busy else None)


def test_dedupe_and_throttle_mid_turn(lk):
    app_status.publish_status_line(_st(True))
    app_status.publish_status_line(_st(True))                      # 一模一样 → 不发
    lk.clock[0] += 1
    app_status.publish_status_line(_st(True, ctx=11))              # 同一轮、1 秒内 → 限掉
    lk.clock[0] += 3
    app_status.publish_status_line(_st(True, ctx=12))              # 过了限频窗口 → 发
    assert [s["ctx_pct"] for s in lk.loop.sent] == [10, 12]


def test_busy_flip_is_never_throttled(lk):
    app_status.publish_status_line(_st(True))
    app_status.publish_status_line(_st(False))                     # 同一时刻结束 → 必须立刻发
    lk.clock[0] += 0.1
    app_status.publish_status_line(_st(True, turns=2))             # 紧接着下一轮开始 → 也立刻发
    assert [s["busy"] for s in lk.loop.sent] == [True, False, True]


def test_not_connected_is_remembered_for_reconnect(lk, monkeypatch):
    monkeypatch.setattr(lk_state, "_connected", False)
    app_status.publish_status_line(_st(False, ctx=33))
    assert lk.loop.sent == []
    assert json.loads(app_status._last_status_text)["ctx_pct"] == 33   # `_session` 连上后补发的就是它


def test_session_resends_last_status_after_connect():
    """`_session` 连上之后补发 —— 读源码钉住顺序：先置 `_connected` 再补发（理由见 publish_status_line）。
    第 9 批 9d 起补发在 App 房间插件的 `connected` 阶段，`_session` 在置位之后才跑这个阶段。"""
    import inspect
    from closecrab.app import wiring
    src = inspect.getsource(lk_room._session)
    i_conn = src.index("state._room, state._source, state._track, state._connected = room, source, track, True")
    i_resend = src.index('_run_plugins("connected", room)')
    assert i_conn < i_resend
    assert "status._spawn_publish_status(status._last_status_text)" in inspect.getsource(wiring.AppRoomPlugin.connected)


# ── 4. BotCore 一轮 ────────────────────────────────────────────────────

class FakeWorker:
    session_id = "s1"

    def __init__(self):
        self.usage = {"usage_pct": 12.0, "turns": 3, "session_model": "claude-opus-5-5"}

    def is_alive(self):
        return True

    def get_context_usage(self):
        return dict(self.usage)

    async def send(self, content, on_step=None, **_kw):
        self.usage = {"usage_pct": 13.0, "turns": 4, "session_model": "claude-opus-5-5"}
        await on_step({"type": "assistant", "message": {"content": [{"type": "text", "text": "好"}]}})
        await on_step({"type": "result", "subtype": "success"})
        return "好"


def make_core(monkeypatch, worker, published):
    from closecrab.bot import botcore as B
    monkeypatch.setattr(app_status, "publish_agent_state", lambda p: None)
    monkeypatch.setattr(app_status, "publish_status_line", lambda p: published.append(dict(p)))
    core = B.BotCore.__new__(B.BotCore)
    core._db = None
    core.bot_name = "testbot"
    core._recall_seen = {}
    core._user_task_locks = {}
    core._workers = {"u1": worker}
    core._pending_ask = {}
    # 跟上 52b3549 / 5ed751e：BotCore.__init__ 新增的两个属性，__new__ 造的假核心要自己补
    core._open_ask = {}
    core._interrupted_turns = set()
    core._worker_type = "claude"
    core._backbone_model = "claude-opus-4-8"
    core._save_active_sessions = lambda: None
    core._state_dir = pathlib.Path(tempfile.mkdtemp())

    async def _get(uk):
        return worker
    core._get_or_create_worker = _get
    return core


def _run(core):
    msg = types.SimpleNamespace(content="短问题", metadata={}, user_id="u1", channel_type="feishu")
    return asyncio.run(core._handle_message_locked(msg, "u1", None, None))


def test_turn_publishes_busy_then_idle(monkeypatch):
    pub = []
    core = make_core(monkeypatch, FakeWorker(), pub)
    assert _run(core) == "好"
    assert pub[0]["busy"] is True and isinstance(pub[0]["started_at"], float)
    assert (pub[0]["ctx_pct"], pub[0]["turns"], pub[0]["worker"], pub[0]["model"]) == (12, 3, "CC", "Opus 5.5")
    assert pub[-1] == {"busy": False, "started_at": None, "ctx_pct": 13, "turns": 4,
                       "worker": "CC", "model": "Opus 5.5"}


def test_worker_crash_still_ends_idle(monkeypatch):
    class Boom(FakeWorker):
        async def send(self, content, on_step=None, **_kw):
            raise RuntimeError("worker 挂了")
    pub = []
    core = make_core(monkeypatch, Boom(), pub)
    with pytest.raises(RuntimeError):
        _run(core)
    assert pub[0]["busy"] is True and pub[-1]["busy"] is False


def test_status_failure_does_not_break_the_turn(monkeypatch):
    def boom(_p):
        raise RuntimeError("信令挂了")
    core = make_core(monkeypatch, FakeWorker(), [])
    monkeypatch.setattr(app_status, "publish_status_line", boom)
    assert _run(core) == "好"


# ── 5. LiveKit 通道挂上时先给一份空闲的 ─────────────────────────────────

def test_channel_attach_publishes_idle(monkeypatch):
    from closecrab.channels.app import channel as LC
    calls = []
    core = types.SimpleNamespace(publish_app_status=lambda **kw: calls.append(kw))
    monkeypatch.setattr(lk_room, "_room_handlers", [])
    LC.AppChannel(core).attach()
    assert calls == [{"busy": False}]
