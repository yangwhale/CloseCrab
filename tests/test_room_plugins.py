#!/usr/bin/env python3
"""房间连接的插件接口（`livekit.room.RoomPlugin`，第 9 批 9d，docs/architecture.md 3.5）。

要钉住的：
  1. `start()`：starting → 起连接线程 → started（返回的字段并进同一次登记）→ 登记；一个插件出错不影响别的
  2. 没挂任何插件时 `start()` 记 WARNING（漏接装配时唯一的信号）
  3. `_session()`：发布音轨 → 插件 attach → `_room_handlers` → 置 `_connected` → 插件 connected → 关门
     （假 SDK 真跑一遍 ＋ 源码顺序双保险；`connected` 必须在置位之后，见 3.5.5）
  4. `add_plugin` 幂等、`remove_plugin`
  5. 房间连接不认识 App：单独 import 不带进 `closecrab.app.*` / `closecrab.bot.*` / `closecrab.playback.*`

全部用假实现，不装 livekit SDK 也能跑。
"""
import asyncio
import inspect
import logging
import subprocess
import sys
import types

import pytest

from closecrab.livekit import registry as livekit_registry
from closecrab.livekit import room as lk_room
from closecrab.livekit import state as lk_state


class Recorder(lk_room.RoomPlugin):
    def __init__(self, name, log, *, fields=None, fail=()):
        self.name, self.log, self.fields, self.fail = name, log, fields, set(fail)

    def _hit(self, stage, *args):
        self.log.append((self.name, stage, *args))
        if stage in self.fail:
            raise RuntimeError(f"{self.name} {stage} 炸了")

    def starting(self, bot_name, room_name):
        self._hit("starting", bot_name, room_name)

    def started(self, bot_name, room_name):
        self._hit("started", bot_name, room_name)
        return self.fields

    def attach(self, room):
        self._hit("attach", lk_state._connected)

    def connected(self, room):
        self._hit("connected", lk_state._connected)


@pytest.fixture
def fake_start(monkeypatch):
    """把 `start()` 里的线程和登记换成假的，返回事件日志。"""
    log = []

    class FakeThread:
        def __init__(self, target=None, daemon=None, name=None):
            self.name = name

        def start(self):
            log.append(("thread", "start", self.name))

        def is_alive(self):
            return False

    class FakeEvent:
        def set(self):
            pass

        def wait(self, timeout=None):
            return True

    monkeypatch.setattr(lk_room, "threading", types.SimpleNamespace(Thread=FakeThread, Event=FakeEvent))
    monkeypatch.setattr(livekit_registry, "register",
                        lambda bot, room, is_conn, extra=None: log.append(("registry", "register", bot, room, extra)))
    monkeypatch.setattr(lk_room, "_plugins", [])
    monkeypatch.setattr(lk_state, "_thread", None)
    monkeypatch.setattr(lk_state, "_stopping", False)
    monkeypatch.setattr(lk_state, "_room_name", None)
    return log


CFG = {"url": "wss://x", "api_key": "k", "api_secret": "s", "room": "rm"}


def test_start_runs_stages_in_order_and_merges_fields(fake_start):
    log = fake_start
    lk_room.add_plugin(Recorder("A", log, fields={"display_name": "铁木", "avatar": "🪵"}))
    lk_room.add_plugin(Recorder("B", log, fields={"voice": "Orus"}))
    assert lk_room.start("bot1", config=CFG) is True
    assert log == [
        ("A", "starting", "bot1", "rm"),
        ("B", "starting", "bot1", "rm"),
        ("thread", "start", "livekit-out"),
        ("A", "started", "bot1", "rm"),
        ("B", "started", "bot1", "rm"),
        ("registry", "register", "bot1", "rm", {"display_name": "铁木", "avatar": "🪵", "voice": "Orus"}),
    ]


def test_plugin_error_is_isolated(fake_start, caplog):
    log = fake_start
    lk_room.add_plugin(Recorder("bad", log, fields={"x": 1}, fail={"starting", "started"}))
    lk_room.add_plugin(Recorder("good", log, fields={"y": 2}))
    with caplog.at_level(logging.ERROR, logger="closecrab.voice.livekit_out"):
        assert lk_room.start("bot1", config=CFG) is True
    stages = [(e[0], e[1]) for e in log]
    assert ("good", "starting") in stages and ("good", "started") in stages
    # 出错的插件不贡献字段，别的照常并进登记
    assert log[-1] == ("registry", "register", "bot1", "rm", {"y": 2})
    assert sum("starting 阶段出错" in r.getMessage() for r in caplog.records) == 1
    assert sum("started 阶段出错" in r.getMessage() for r in caplog.records) == 1


def test_start_without_plugins_warns(fake_start, caplog):
    with caplog.at_level(logging.WARNING, logger="closecrab.voice.livekit_out"):
        assert lk_room.start("bot1", config=CFG) is True
    warns = [r for r in caplog.records if r.levelno == logging.WARNING and "没有插件" in r.getMessage()]
    assert len(warns) == 1
    assert "closecrab.app" not in warns[0].getMessage()
    assert fake_start[-1] == ("registry", "register", "bot1", "rm", {})


def test_start_with_plugin_does_not_warn(fake_start, caplog):
    lk_room.add_plugin(lk_room.RoomPlugin())      # 基类四个阶段都是空实现
    with caplog.at_level(logging.WARNING, logger="closecrab.voice.livekit_out"):
        assert lk_room.start("bot1", config=CFG) is True
    assert not any("没有插件" in r.getMessage() for r in caplog.records)
    assert fake_start[-1] == ("registry", "register", "bot1", "rm", {})


def test_add_plugin_idempotent_and_remove(monkeypatch):
    monkeypatch.setattr(lk_room, "_plugins", [])
    p = lk_room.RoomPlugin()
    lk_room.add_plugin(p)
    lk_room.add_plugin(p)
    assert lk_room._plugins == [p]
    lk_room.remove_plugin(p)
    lk_room.remove_plugin(p)               # 没挂也不抛
    assert lk_room._plugins == []


# ── _session：假 SDK 真跑一遍 ──────────────────────────────────────────────

def _fake_rtc():
    class _LP:
        async def publish_track(self, track, opts):
            order.append("publish_track")

    class Room:
        name = "rm"
        remote_participants: dict = {}

        def __init__(self):
            self.local_participant = _LP()

        def on(self, ev):
            return lambda fn: fn

        async def connect(self, url, token, options=None):
            order.append("connect")

        async def disconnect(self):
            order.append("disconnect")

    order: list = []
    rtc = types.SimpleNamespace(
        Room=Room,
        RoomOptions=lambda **k: None,
        AudioSource=lambda *a: object(),
        LocalAudioTrack=types.SimpleNamespace(create_audio_track=lambda *a: object()),
        TrackPublishOptions=lambda **k: None,
        TrackSource=types.SimpleNamespace(SOURCE_MICROPHONE=2),
    )
    return rtc, order


def test_session_stage_order_with_fake_sdk(monkeypatch):
    rtc, order = _fake_rtc()
    fake_pkg = types.ModuleType("livekit")
    fake_pkg.rtc = rtc
    monkeypatch.setitem(sys.modules, "livekit", fake_pkg)
    monkeypatch.setitem(sys.modules, "livekit.rtc", rtc)
    monkeypatch.setattr(lk_room, "_build_token", lambda cfg, ident: "tok")
    monkeypatch.setattr(lk_room, "_gate", lambda on, why: order.append(("gate", on, lk_state._connected)))

    async def _pump(dead):
        order.append("pump")

    async def _watch(room, dead):
        await asyncio.sleep(3600)
    monkeypatch.setattr(lk_room, "_pump", _pump)
    monkeypatch.setattr(lk_room, "_watch_stuck", _watch)
    for k in ("_room", "_source", "_track"):
        monkeypatch.setattr(lk_state, k, None)
    monkeypatch.setattr(lk_state, "_connected", False)

    monkeypatch.setattr(lk_room, "_plugins", [])
    monkeypatch.setattr(lk_room, "_room_handlers", [])
    lk_room.add_plugin(Recorder("A", order, fail={"attach"}))      # attach 出错不挡 B，也不挡连接
    lk_room.add_plugin(Recorder("B", order))
    lk_room.add_room_handler(lambda room: order.append(("handlers", lk_state._connected)))

    asyncio.run(lk_room._session(CFG, "bot1-speaker"))
    assert order[:order.index("pump")] == [
        "connect", "publish_track",
        ("A", "attach", False), ("B", "attach", False),
        ("handlers", False),
        ("A", "connected", True), ("B", "connected", True),
        ("gate", False, True),
    ]
    assert lk_state._connected is False and lk_state._room is None     # 断开后收拾干净


def test_session_source_order():
    """源码也钉一遍：attach → `_run_room_handlers` → 置 `_connected` → connected → 关门。"""
    src = inspect.getsource(lk_room._session)
    marks = [
        "await room.local_participant.publish_track(",
        '_run_plugins("attach", room)',
        "_run_room_handlers(room)",
        "state._room, state._source, state._track, state._connected = room, source, track, True",
        '_run_plugins("connected", room)',
        '_gate(False, "刚连上，还没有要说的")',
    ]
    idx = [src.index(m) for m in marks]
    assert idx == sorted(idx), list(zip(marks, idx))


def test_start_source_order():
    src = inspect.getsource(lk_room.start)
    marks = ['_run_plugins("starting", bot_name, cfg["room"])', "state._thread.start()",
             '_run_plugins("started", bot_name, cfg["room"])', "livekit_registry.register("]
    idx = [src.index(m) for m in marks]
    assert idx == sorted(idx), list(zip(marks, idx))


def test_room_imports_no_upper_layers():
    code = ("import sys, closecrab.livekit.room\n"
            "bad = [m for m in sys.modules if m.startswith(('closecrab.app', 'closecrab.bot', 'closecrab.playback'))]\n"
            "assert not bad, bad\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    src = open("closecrab/livekit/room.py", encoding="utf-8").read()
    assert "closecrab.app" not in src and "closecrab.bot" not in src and "from ..app" not in src
