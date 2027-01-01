#!/usr/bin/env python3
"""主通道改名 feishu → host（2027-01-01）：兼容壳、active_channel 两种写法、配置段优先级、回写落点。

    python3 -m pytest -q test_host_rename.py
"""
from _src import source_of  # noqa: E402
import importlib.util
import sys
import types
from pathlib import Path

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.infra.host_config import HOST_CHANNEL_TYPE, host_channel_config, host_config_section, is_host_channel


# ── 兼容壳 closecrab.channels.feishu ───────────────────────────────────────

def test_compat_shell_exports_old_names():
    from closecrab.channels import host as H
    from closecrab.channels.host import feishu_io, rules, tasks
    from closecrab.channels.feishu import (
        FeishuChannel, HostChannel, _SELF_RESTART_COOLDOWN, _TaskState, _TEXT_COMMANDS, load_feishu_style,
    )
    assert FeishuChannel is HostChannel is H.HostChannel
    assert _TaskState is tasks._TaskState
    assert _TEXT_COMMANDS is rules._TEXT_COMMANDS
    assert _SELF_RESTART_COOLDOWN == rules._SELF_RESTART_COOLDOWN
    assert load_feishu_style is feishu_io.load_feishu_style


def test_compat_shell_forwards_any_private_name():
    from closecrab.channels import feishu as F
    from closecrab.channels.host import feishu_cards, rules, voice
    # 没显式列出的名字经模块级 __getattr__ 转到 host 包里定义它的子模块（host 2027-01-02 拆成了包）
    assert F._create_feishu_card_envelope is feishu_cards._create_feishu_card_envelope
    assert F.should_barge_in is rules.should_barge_in
    assert F.VoiceMixin is voice.VoiceMixin
    assert F.log is rules.log
    with pytest.raises(AttributeError):
        F.no_such_name_xyz


def test_logger_renamed():
    # host 包里每个文件都用同一个 logger 名（docs/architecture.md 2.3）
    import logging
    from closecrab.channels.host import channel, feishu_io, inbox, rules, turn
    for m in (channel, feishu_io, inbox, rules, turn):
        assert m.log.name == "closecrab.channels.host"
    assert rules.log is logging.getLogger("closecrab.channels.host")


# ── host_config 纯函数 ─────────────────────────────────────────────────────

def test_is_host_channel():
    assert is_host_channel("host") and is_host_channel("feishu")
    for other in ("lark", "discord", "dingtalk", "web", "livekit", None, ""):
        assert not is_host_channel(other)


@pytest.mark.parametrize("channels,want", [
    ({"host": {"app_id": "h"}, "feishu": {"app_id": "f"}}, "host"),
    ({"feishu": {"app_id": "f"}}, "feishu"),
    ({"host": {}, "feishu": {"app_id": "f"}}, "feishu"),     # 空 host 段不算
    ({"host": "junk", "feishu": {"app_id": "f"}}, "feishu"),
    ({"host": {"app_id": "h"}}, "host"),
    ({}, "feishu"),
    (None, "feishu"),
])
def test_host_config_section(channels, want):
    assert host_config_section(channels) == want


def test_host_channel_config():
    assert host_channel_config({"channels": {"host": {"a": 1}, "feishu": {"a": 2}}}) == ("host", {"a": 1})
    assert host_channel_config({"channels": {"feishu": {"a": 2}}}) == ("feishu", {"a": 2})
    assert host_channel_config({}) == ("feishu", {})
    assert host_channel_config(None) == ("feishu", {})


# ── config_store：两种 active_channel 走同一条路，host 段优先 ───────────────

class _Doc:
    def __init__(self, data):
        self._d = data
        self.exists = True

    def to_dict(self):
        return self._d


def _load(monkeypatch, data):
    from closecrab.infra import config_store as C

    class _Client:
        def __init__(self, **kw):
            pass

        def collection(self, _):
            return types.SimpleNamespace(
                document=lambda _n: types.SimpleNamespace(get=lambda: _Doc(data)))

    monkeypatch.setattr(C.firestore, "Client", _Client)
    return C.load_bot_config_from_firestore("b")


_SECTION = {"app_id": "cli_a", "app_secret": "s", "allowed_open_ids": ["ou_1"],
            "auto_respond_chats": ["oc_1"], "log_chat_id": "oc_log"}


@pytest.mark.parametrize("active", ["host", "feishu"])
@pytest.mark.parametrize("section", ["host", "feishu"])
def test_both_active_channel_names_same_path(monkeypatch, active, section):
    cfg = _load(monkeypatch, {"active_channel": active, "channels": {section: dict(_SECTION)}})
    assert cfg["channel"] == HOST_CHANNEL_TYPE == "feishu"   # 内部标记不变 ⇒ main.py 进同一个分支
    assert cfg["active_channel"] == active
    assert cfg["host_section"] == section
    assert cfg["app_id"] == "cli_a" and cfg["app_secret"] == "s"
    assert cfg["allowed_open_ids"] == ["ou_1"]
    assert cfg["auto_respond_chats"] == ["oc_1"]
    assert cfg["log_chat_id"] == "oc_log"


def test_host_section_wins_over_feishu(monkeypatch):
    cfg = _load(monkeypatch, {"active_channel": "feishu", "channels": {
        "feishu": {"app_id": "old", "app_secret": "old_s", "allowed_open_ids": ["ou_old"], "allow_all": True},
        "host": {"app_id": "new", "app_secret": "new_s", "allowed_open_ids": ["ou_new"]},
    }})
    assert cfg["host_section"] == "host"
    assert cfg["app_id"] == "new" and cfg["allowed_open_ids"] == ["ou_new"]
    # 整段选一处：旧段的 allow_all 不会漏进来
    assert cfg["allow_all"] is False


def test_empty_host_section_falls_back(monkeypatch):
    cfg = _load(monkeypatch, {"active_channel": "host", "channels": {
        "host": {}, "feishu": {"app_id": "old", "app_secret": "x"}}})
    assert cfg["host_section"] == "feishu" and cfg["app_id"] == "old"


def test_non_host_channels_unchanged(monkeypatch):
    cfg = _load(monkeypatch, {"active_channel": "lark", "channels": {
        "lark": {"app_id": "L", "app_secret": "LS"}, "host": {"app_id": "H"}}})
    assert cfg["channel"] == "lark" and cfg["host_section"] is None
    assert cfg["_lark_app_id"] == "L"
    cfg = _load(monkeypatch, {"active_channel": "web", "channels": {"web": {"port": 9}}})
    assert cfg["channel"] == "web" and cfg["web_port"] == 9 and cfg["host_section"] is None


def test_resolve_config_passes_host_section(monkeypatch):
    import closecrab.main as M
    for active, section in (("host", "host"), ("feishu", "feishu"), ("feishu", "host")):
        monkeypatch.setattr(M, "_load_bot_config", lambda _n, a=active, s=section: _load(
            monkeypatch, {"active_channel": a, "channels": {s: dict(_SECTION)}}))
        r = M._resolve_config("b")
        assert r["channel"] == "feishu"
        assert r["host_section"] == section
        assert r["app_id"] == "cli_a"


def test_main_builds_host_channel_with_section():
    src = source_of("closecrab.main")
    assert "from .channels.host import HostChannel" in src
    assert 'config_section=cfg.get("host_section") or "feishu"' in src


def test_system_prompt_same_for_host_and_feishu():
    from closecrab.system_prompt import build_system_prompt
    a = build_system_prompt("b", channel_type="host", inbox_enabled=False)
    b = build_system_prompt("b", channel_type="feishu", inbox_enabled=False)
    assert a == b


# ── HostChannel 回写落在读到的那一段 ───────────────────────────────────────

class _FakeFS:
    """够 _load_voice_mode_users / _persist_voice_mode_users 用的 Firestore 替身。"""

    def __init__(self, data):
        self.data = data
        self.updates = []

    def client(self, **kw):
        fs = self

        class _Ref:
            def get(self):
                return _Doc(fs.data)

            def update(self, u):
                fs.updates.append(u)

        return types.SimpleNamespace(
            collection=lambda _c: types.SimpleNamespace(document=lambda _n: _Ref()))


def _host_channel(section=None):
    from closecrab.channels.host import HostChannel
    ch = HostChannel.__new__(HostChannel)
    ch._bot_name = "b"
    if section is not None:
        ch._config_section = section
    return ch


@pytest.mark.parametrize("section", ["host", "feishu"])
def test_voice_mode_users_read_and_write_same_section(monkeypatch, section):
    from google.cloud import firestore
    other = "feishu" if section == "host" else "host"
    fs = _FakeFS({"channels": {section: {"voice_mode_users": ["ou_me"]},
                               other: {"voice_mode_users": ["ou_wrong"]}}})
    monkeypatch.setattr(firestore, "Client", fs.client)
    ch = _host_channel(section)
    assert ch._load_voice_mode_users() == {"ou_me"}
    ch._text_voice_mode_users = {"ou_me", "ou_2"}
    ch._persist_voice_mode_users()
    assert fs.updates == [{f"channels.{section}.voice_mode_users": ["ou_2", "ou_me"]}]


def test_voice_mode_default_section_is_legacy(monkeypatch):
    """跳过 __init__ 造的实例（测试常这么干）、以及 lark：仍写旧段 channels.feishu。"""
    from google.cloud import firestore
    fs = _FakeFS({"channels": {}})
    monkeypatch.setattr(firestore, "Client", fs.client)
    ch = _host_channel()
    ch._text_voice_mode_users = {"ou_x"}
    ch._persist_voice_mode_users()
    assert fs.updates == [{"channels.feishu.voice_mode_users": ["ou_x"]}]


# ── 迁移脚本的纯函数 ───────────────────────────────────────────────────────

def _migrate_mod():
    spec = importlib.util.spec_from_file_location("migrate_f2h", "scripts/migrate-feishu-to-host.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_migrate_plan():
    m = _migrate_mod()
    up, _ = m.plan_bot({"active_channel": "feishu", "channels": {"feishu": {"app_id": "a"}}})
    assert up == {"active_channel": "host", "channels.host": {"app_id": "a"}}
    # 已迁过：不改
    up, _ = m.plan_bot({"active_channel": "host", "channels": {"feishu": {"a": 1}, "host": {"a": 1}}})
    assert up == {}
    # host 段不同：不覆盖
    up, notes = m.plan_bot({"active_channel": "feishu", "channels": {"feishu": {"a": 1}, "host": {"a": 2}}})
    assert up == {"active_channel": "host"} and any(n.startswith("!!") for n in notes)
    # 非主通道 bot
    up, _ = m.plan_bot({"active_channel": "web", "channels": {"web": {}}})
    assert up == {}


def test_migrate_redact():
    m = _migrate_mod()
    out = m.redact({"channels": {"feishu": {"app_id": "cli_a", "app_secret": "sssss",
                                            "voice_mode_users": ["ou_1"]},
                                 "discord": {"token": "tttt"}},
                    "email": {"user": "u", "pass": "p"}, "livekit": {"api_key": "k", "hmac_secret": ""}})
    assert out["channels"]["feishu"] == {"app_id": "cli_a", "app_secret": "<redacted:5>",
                                         "voice_mode_users": ["ou_1"]}
    assert out["channels"]["discord"]["token"] == "<redacted:4>"
    assert out["email"] == {"user": "u", "pass": "<redacted:1>"}
    assert out["livekit"] == {"api_key": "<redacted:1>", "hmac_secret": ""}


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
