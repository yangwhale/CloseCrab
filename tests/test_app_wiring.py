#!/usr/bin/env python3
"""App 的装配层（`app/wiring.py`，第 9 批 9d，docs/architecture.md 3.5）。

要钉住的（防「漏接装配、功能静默失效」）：
  1. `AppRoomPlugin.attach` 在 room 上注册的 RPC 名**写死在这里**，不多不少，并且每个都在契约
     `contracts/app-livekit.v1.json` 的 `rpcs` 里；注册顺序照搬原来的 `_session`
  2. 进房事件：App 进房重发播放状态，非 App 不发
  3. `connected` 补发底部状态行和播放状态；`starting` / `started` 配影子、历史音频、读名片
  4. `install()` 幂等；装完 `STATE.listener is playsync.publish_play_state`；import playsync 本身不再挂监听
  5. 装配顺序：所有建 `AppChannel(` 的启动路径都先 `wiring.install()`；main.py 里在 `AppChannel(` 和 `init_client(` 之前
  6. 同一线程先 `cc.reply.turn` 再 `STATE.start`，两包到房间的先后不变
"""
import json
import pathlib
import subprocess
import sys
import types

import pytest

from closecrab.app import wiring
from closecrab.app import playsync, status as app_status
from closecrab.app import chat_shadow as app_chat_shadow, history_audio as app_audio, profile as bot_profile
from closecrab.livekit import room as lk_room
from closecrab.playback import playstate

# 原来 `_session` 注册的 17 个，顺序也照原样：playback（8）→ history → turn_steps（2）→ audio（2）→ reply（2）→ attention → profile。
EXPECTED_RPCS = [
    "cc.playback.pause", "cc.playback.resume", "cc.playback.stop", "cc.playback.replay",
    "cc.playback.seek", "cc.playback.skip", "cc.playback.progress", "cc.playback.state",
    "cc.history",
    "cc.turn.steps", "cc.turn.step.detail",
    "cc.audio", "cc.audio.regen",
    "cc.reply.got", "cc.reply.done",
    "cc.attention",
    "cc.profile.set",
]
APP_ID = "voice_assistant_user_12345678-1234-1234-1234-123456789abc"


class FakeLP:
    def __init__(self):
        self.rpcs = []

    def register_rpc_method(self, name, fn):
        self.rpcs.append(name)


class FakeRoom:
    def __init__(self):
        self.local_participant = FakeLP()
        self.events = {}
        self.remote_participants = {}

    def on(self, ev):
        def deco(fn):
            self.events.setdefault(ev, []).append(fn)
            return fn
        return deco


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(lk_room, "_publish_reliable", lambda topic, payload: out.append((topic, payload)) or True)
    return out


@pytest.fixture
def clean_install(monkeypatch):
    monkeypatch.setattr(lk_room, "_plugins", [])
    monkeypatch.setattr(wiring, "_plugin", None)
    monkeypatch.setattr(playstate.STATE, "listener", None)


def test_attach_registers_exactly_the_contract_rpcs():
    room = FakeRoom()
    wiring.AppRoomPlugin().attach(room)
    assert room.local_participant.rpcs == EXPECTED_RPCS, "注册的 RPC 名或顺序变了"
    assert len(set(EXPECTED_RPCS)) == 17
    contract = json.loads(pathlib.Path("contracts/app-livekit.v1.json").read_text(encoding="utf-8"))
    names = {r["name"] for r in contract["rpcs"]}
    missing = [n for n in EXPECTED_RPCS if n not in names]
    assert not missing, f"契约里没有: {missing}"
    assert list(room.events) == ["participant_connected"]


def test_join_republishes_play_state_only_for_app(sent):
    room = FakeRoom()
    wiring.AppRoomPlugin().attach(room)
    on_join = room.events["participant_connected"][0]
    on_join(types.SimpleNamespace(identity="tiemu-speaker"))
    on_join(types.SimpleNamespace(identity="agent-xyz"))
    assert sent == []
    on_join(types.SimpleNamespace(identity=APP_ID))
    assert [t for t, _ in sent] == ["cc.playback.state"]


def test_connected_resends_status_and_play_state(monkeypatch, sent):
    resent = []
    monkeypatch.setattr(app_status, "_spawn_publish_status", resent.append)
    monkeypatch.setattr(app_status, "_last_status_text", '{"busy":false}')
    wiring.AppRoomPlugin().connected(FakeRoom())
    assert resent == ['{"busy":false}']
    assert [t for t, _ in sent] == ["cc.playback.state"]

    resent.clear(), sent.clear()
    monkeypatch.setattr(app_status, "_last_status_text", "")
    wiring.AppRoomPlugin().connected(FakeRoom())
    assert resent == [] and [t for t, _ in sent] == ["cc.playback.state"]


def test_starting_configures_shadow_and_audio(monkeypatch):
    calls = []
    monkeypatch.setattr(app_chat_shadow, "configure", lambda bot, rm: calls.append(("shadow", bot, rm)))
    monkeypatch.setattr(app_audio, "configure", lambda rm: calls.append(("audio", rm)))
    wiring.AppRoomPlugin().starting("tiemu", "rm1")
    assert calls == [("shadow", "tiemu", "rm1"), ("audio", "rm1")]


def test_starting_shadow_failure_does_not_block_audio(monkeypatch, caplog):
    calls = []

    def _boom(bot, rm):
        raise RuntimeError("firestore down")
    monkeypatch.setattr(app_chat_shadow, "configure", _boom)
    monkeypatch.setattr(app_audio, "configure", lambda rm: calls.append(rm))
    wiring.AppRoomPlugin().starting("tiemu", "rm1")
    assert calls == ["rm1"]
    assert any("App 聊天影子初始化失败" in r.getMessage() for r in caplog.records)


def test_started_reads_profile_and_returns_fields(monkeypatch):
    calls = []
    monkeypatch.setattr(bot_profile, "init", lambda bot, rm: calls.append((bot, rm)))
    monkeypatch.setattr(bot_profile, "registry_fields", lambda: {"display_name": "铁木"})
    assert wiring.AppRoomPlugin().started("tiemu", "rm1") == {"display_name": "铁木"}
    assert calls == [("tiemu", "rm1")]


def test_install_is_idempotent_and_sets_listener(clean_install):
    wiring.install()
    wiring.install()
    assert len(lk_room._plugins) == 1 and isinstance(lk_room._plugins[0], wiring.AppRoomPlugin)
    assert playstate.STATE.listener is playsync.publish_play_state


def test_reply_turn_then_play_state_order(clean_install, sent):
    """规矩 1（3.5.5）：同一线程先发的先到。`_play_job` 先 `publish_reply_turn` 再 `STATE.start`，后者经监听器发状态。"""
    wiring.install()
    playsync.publish_reply_turn("f1", 3, "local")
    playstate.STATE.start("f1", 3, playstate.LOCAL, 10.0)
    assert [t for t, _ in sent][:2] == ["cc.reply.turn", "cc.playback.state"]


def test_importing_playsync_has_no_listener_side_effect():
    code = ("import closecrab.app.playsync\n"
            "from closecrab.playback import playstate\n"
            "assert playstate.STATE.listener is None, playstate.STATE.listener\n"
            "from closecrab.app import wiring; wiring.install()\n"
            "assert playstate.STATE.listener is closecrab.app.playsync.publish_play_state\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr


# ── 装配顺序：漏接就静默失效，所以每条启动路径都钉住 ─────────────────────────────

def test_main_installs_wiring_before_app_channel_and_voice_client():
    src = pathlib.Path("closecrab/main.py").read_text(encoding="utf-8")
    i_install = src.index("app_wiring.install()")
    assert src.count("app_wiring.install()") == 1
    assert i_install < src.index("AppChannel(core") < src.index("init_client(bot_name")


def test_every_entry_that_builds_app_channel_installs_wiring_first():
    """建 `AppChannel(` 的启动路径（main.py、e2e 脚本，以后新加的也算）都要先 `wiring.install()`。
    web 通道和本机一键版都经 main.py 走到同一段，不另起房间连接。"""
    roots = [pathlib.Path("closecrab"), pathlib.Path("scripts")]
    hits = []
    for root in roots:
        for f in sorted(root.rglob("*.py")):
            if f.parts[:3] == ("closecrab", "channels", "app"):
                continue          # 通道自己的定义
            s = f.read_text(encoding="utf-8")
            if "AppChannel(" not in s:
                continue
            hits.append(f.as_posix())
            assert "wiring.install()" in s, f"{f} 建了 AppChannel 但没装 App 的装配"
            assert s.index("wiring.install()") < s.index("AppChannel("), f"{f}: wiring.install() 要在 AppChannel( 之前"
    assert set(hits) >= {"closecrab/main.py", "scripts/app-livekit-e2e.py"}, hits
    e2e = pathlib.Path("scripts/app-livekit-e2e.py").read_text(encoding="utf-8")
    assert e2e.index("app_wiring.install()") < e2e.index("lk_room.start(")
