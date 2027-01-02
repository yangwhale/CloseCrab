#!/usr/bin/env python3
"""「用户最后活跃时刻」（`app/attention.py`）：App 闲置休眠的全局联动（Chris 2026-12-19 14:41）。

要钉住的：
  1. 时刻只往前走；属性值 `{"t":ms}`
  2. 限频：第一次立刻写；窗口内只排一次、到点写最后那份；没新值不写；写失败退回能重排
  3. 重连（新参与者）补写；没连上时不卡住
  4. RPC：只认 App 用户；回包带 t
  5. 用户动作入口都记了（lk.chat / cc.voice / cc.post / cc.react / cc.turn.stop / cc.playback.*）
  6. 契约表登记

跑法：`python3 -m pytest -q test_app_attention.py`。不起 LiveKit。
"""
from _src import source_of  # noqa: E402
import asyncio
import json
import pathlib
import sys
import types

sys.path.insert(0, ".")

from closecrab.app import attention as A  # noqa: E402
from closecrab.livekit import identity as lk_identity  # noqa: E402
from closecrab.livekit import room as lk_room  # noqa: E402

GOOD = "app-chris"   # 下面 monkeypatch `is_app_identity`，不依赖真实 identity 规则


class Clock:
    def __init__(self):
        self.wall = 1_800_000_000.0
        self.mono = 100.0


def _state(clock):
    return A.Attention(wall=lambda: clock.wall, mono=lambda: clock.mono)


# ── 1. 记账 ────────────────────────────────────────────────────────────────

def test_note_only_moves_forward():
    c = Clock()
    s = _state(c)
    assert s.note("a") and s.last_ms == 1_800_000_000_000
    assert not s.note("b")                       # 同一毫秒不算新
    assert not s.note("c", now_ms=1)              # 更早的不倒退
    assert s.last_ms == 1_800_000_000_000 and s.last_src == "a"
    c.wall += 1.5
    assert s.note("d") and s.last_ms == 1_800_000_001_500
    assert json.loads(s.attr_value()) == {"t": 1_800_000_001_500}


# ── 2. 限频 ────────────────────────────────────────────────────────────────

def test_first_publish_immediate_then_throttled():
    c = Clock()
    s = _state(c)
    assert s.plan() is None                      # 没值不写
    s.note("a")
    assert s.plan() == 0.0                       # 第一次立刻
    assert s.plan() is None                      # 已经排着，不重复排
    v, ms, prev = s.take()
    assert json.loads(v) == {"t": ms} and prev == 0
    assert s.plan() is None                      # 没新值
    c.wall += 5
    c.mono += 5
    s.note("b")
    assert s.plan() == A.PUBLISH_MIN_INTERVAL - 5   # 窗口里：等到点
    c.wall += 3
    s.note("c")                                  # 窗口里又来一次：不另排
    assert s.plan() is None
    c.mono += A.PUBLISH_MIN_INTERVAL - 5
    v, ms, _ = s.take()
    assert ms == s.last_ms                       # 到点写的是最后那份
    c.mono += A.PUBLISH_MIN_INTERVAL + 1
    c.wall += 30
    s.note("d")
    assert s.plan() == 0.0                       # 过了窗口：立刻


def test_take_without_new_value_returns_none_and_clears_pending():
    c = Clock()
    s = _state(c)
    s.note("a")
    s.plan()
    s.take()
    assert s.take() is None
    c.wall += 1
    s.note("b")
    assert s.plan() is not None                  # pending 已清，能再排


def test_failed_publish_rolls_back():
    c = Clock()
    s = _state(c)
    s.note("a")
    s.plan()
    _v, ms, prev = s.take()
    s.failed(ms, prev)
    assert s.plan() is not None                  # 退回后有「新值」可写


def test_reset_published_republishes():
    c = Clock()
    s = _state(c)
    s.note("a")
    s.plan()
    s.take()
    assert s.plan() is None
    s.reset_published()                          # 重连：新参与者，旧属性没了
    assert s.plan() == 0.0


# ── 3. 写属性 / 注册 ───────────────────────────────────────────────────────

class FakeLP:
    def __init__(self, fail=False):
        self.attrs = []
        self.rpcs = {}
        self.fail = fail

    async def set_attributes(self, d):
        if self.fail:
            raise RuntimeError("boom")
        self.attrs.append(dict(d))

    def register_rpc_method(self, name, fn):
        self.rpcs[name] = fn


def _room(fail=False):
    return types.SimpleNamespace(local_participant=FakeLP(fail))


def test_publish_writes_attribute_and_failure_rolls_back(monkeypatch):
    c = Clock()
    s = _state(c)
    monkeypatch.setattr(A, "STATE", s)
    s.note("a")
    s.plan()
    room = _room()
    asyncio.new_event_loop().run_until_complete(A._publish(room))
    assert room.local_participant.attrs == [{"cc.attention": json.dumps({"t": s.last_ms}, separators=(",", ":"))}]
    c.wall += 1
    s.note("b")
    s.plan()
    bad = _room(fail=True)
    asyncio.new_event_loop().run_until_complete(A._publish(bad))
    assert s.plan() is not None                  # 失败退回，能重排


def test_register_rpc_and_republish_on_connect(monkeypatch):
    c = Clock()
    s = _state(c)
    monkeypatch.setattr(A, "STATE", s)
    monkeypatch.setattr(lk_identity, "is_app_identity", lambda who: who == GOOD)
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: False)
    s.note("before")
    s.plan()
    s.take()                                     # 上一条连接上写过了
    room = _room()

    async def go():
        A.register(room)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        fn = room.local_participant.rpcs[A.RPC]
        bad = json.loads(await fn(types.SimpleNamespace(payload="{}", caller_identity="bunny-speaker")))
        c.wall += 2
        ok = json.loads(await fn(types.SimpleNamespace(payload="{}", caller_identity=GOOD)))
        return bad, ok

    bad, ok = asyncio.new_event_loop().run_until_complete(go())
    assert room.local_participant.attrs, "重连后要补写属性"
    assert bad == {"ok": False, "error": "not_app"}
    assert ok["ok"] is True and ok["t"] == s.last_ms == 1_800_000_002_000


def test_note_ignores_machine_participants(monkeypatch):
    c = Clock()
    s = _state(c)
    monkeypatch.setattr(A, "STATE", s)
    monkeypatch.setattr(lk_identity, "is_app_identity", lambda who: who == GOOD)
    calls = []
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: calls.append(fn) or True)
    A.note("cc.playback.pause", "agent-AJ_1")
    assert s.last_ms == 0 and not calls
    A.note("cc.playback.pause", GOOD)
    assert s.last_ms > 0 and len(calls) == 1
    c.wall += 1
    A.note("lk.chat")                             # 没给 who（调用方已经验过发送方）
    assert len(calls) == 1                        # 已经排着一次，不重复排


def test_not_connected_does_not_wedge(monkeypatch):
    c = Clock()
    s = _state(c)
    monkeypatch.setattr(A, "STATE", s)
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: False)
    A.note("lk.chat")
    assert s.plan() == 0.0                        # 没连上没卡在 pending 上，连上时 register 能补


# ── 5. 入口都接上了 ────────────────────────────────────────────────────────

def test_user_action_entry_points_note_attention():
    lk = source_of("closecrab.channels.app")
    for src in ("lk.chat", "cc.voice", "cc.post", "cc.react", "cc.turn.stop"):
        assert f'app_attention.note("{src}"' in lk, src
    assert 'app_attention.note(f"cc.playback.{method}", who)' in source_of("closecrab.app.playback_rpc")
    # 第 9 批 9d 起由 App 的房间插件注册（`app/wiring.py::AppRoomPlugin.attach`），房间连接本身不认识 App。
    assert "app_attention.register(room)" in source_of("closecrab.app.wiring")


# ── 6. 契约表 ──────────────────────────────────────────────────────────────

def test_contract_doc_lists_attention():
    doc = pathlib.Path("docs/livekit-cross-end-contract.md").read_text()
    assert "cc.attention" in doc
