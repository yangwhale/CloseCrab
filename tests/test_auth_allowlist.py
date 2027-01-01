#!/usr/bin/env python3
"""白名单：空名单一律拒绝，显式 allow_all: true 才开放；钉钉白名单要读进来（2027-01-01）。

    python3 -m pytest -q test_auth_allowlist.py
"""
from _src import source_of  # noqa: E402
import sys
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.core.auth import Auth, allowlist_permits  # noqa: E402


# ── core/auth ────────────────────────────────────────────────────────────

def test_empty_allowlist_rejects_everyone():
    a = Auth()
    assert not a.is_allowed(123)
    assert not Auth(set()).is_allowed(0)
    assert not allowlist_permits(set(), "ou_x")
    assert not allowlist_permits(None, "ou_x")


def test_allow_all_opens_it():
    assert Auth(allow_all=True).is_allowed(123)
    assert Auth({1}, allow_all=True).is_allowed(999)
    assert allowlist_permits(set(), "ou_x", allow_all=True)


@pytest.mark.parametrize("val", ["true", 1, "yes", None, False])
def test_allow_all_must_be_literal_true(val):
    assert not Auth(allow_all=val).is_allowed(123)
    assert not allowlist_permits(set(), "x", allow_all=val)


def test_non_empty_allowlist_checks_membership():
    a = Auth({1, 2})
    assert a.is_allowed(1) and not a.is_allowed(3)


# ── config_store：钉钉白名单 ＋ allow_all ──────────────────────────────────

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


def test_dingtalk_allowlist_is_read(monkeypatch):
    cfg = _load(monkeypatch, {"active_channel": "dingtalk", "channels": {"dingtalk": {
        "client_id": "cid", "client_secret": "cs", "allowed_staff_ids": ["s1", "s2"]}}})
    assert cfg["allowed_open_ids"] == ["s1", "s2"]
    assert cfg["allow_all"] is False


def test_dingtalk_allowlist_accepts_allowed_open_ids_alias(monkeypatch):
    cfg = _load(monkeypatch, {"active_channel": "dingtalk", "channels": {"dingtalk": {
        "client_id": "cid", "allowed_open_ids": ["s9"]}}})
    assert cfg["allowed_open_ids"] == ["s9"]


def test_dingtalk_allowlist_missing_is_empty(monkeypatch):
    cfg = _load(monkeypatch, {"active_channel": "dingtalk", "channels": {"dingtalk": {"client_id": "c"}}})
    assert cfg["allowed_open_ids"] == []


@pytest.mark.parametrize("data,want", [
    ({"allow_all": True}, True),
    ({"channels": {"feishu": {"allow_all": True}}}, True),
    ({"allow_all": "true"}, False),
    ({}, False),
])
def test_allow_all_read_from_top_or_channel(monkeypatch, data, want):
    base = {"active_channel": "feishu", "channels": {"feishu": {"app_id": "a"}}}
    merged = {**base, **{k: v for k, v in data.items() if k != "channels"}}
    if "channels" in data:
        merged["channels"] = {"feishu": {**base["channels"]["feishu"], **data["channels"]["feishu"]}}
    cfg = _load(monkeypatch, merged)
    assert cfg["allow_all"] is want


# ── 钉钉 / 飞书通道的判定 ──────────────────────────────────────────────────

class _Msg:
    def __init__(self, sender):
        self.sender_staff_id = sender
        self.sender_id = sender
        self.conversation_type = "1"
        self.message_type = "text"
        self.conversation_id = "conv"
        self.text = types.SimpleNamespace(content="你好")


def _dingtalk(allowed, allow_all=False):
    from closecrab.channels.dingtalk import DingTalkChannel
    ch = DingTalkChannel(client_id="c", client_secret="s", core=types.SimpleNamespace(),
                         allowed_staff_ids=allowed, allow_all=allow_all)
    ch._ready = True
    ch.replies = []
    ch._reply_text_sync = lambda msg, text: ch.replies.append(text)
    return ch


def _dingtalk_rejects(ch, sender) -> bool:
    """真跑 `_handle_message_async`：被拒会回一句 not authorized 并返回；放行后往下走
    （下游用的假 core 没方法，抛的异常被通道自己接住，不影响判定）。"""
    import asyncio
    asyncio.run(ch._handle_message_async(_Msg(sender)))
    return any("not authorized" in r for r in ch.replies)


def test_dingtalk_empty_allowlist_rejects():
    assert _dingtalk_rejects(_dingtalk(set()), "anyone")


def test_dingtalk_allowlist_and_allow_all():
    assert not _dingtalk_rejects(_dingtalk({"s1"}), "s1")
    assert _dingtalk_rejects(_dingtalk({"s1"}), "s2")
    assert not _dingtalk_rejects(_dingtalk(set(), allow_all=True), "anyone")


def _feishu(allowed, allow_all=False):
    from closecrab.channels.host import HostChannel
    ch = HostChannel.__new__(HostChannel)
    ch._allowed_open_ids = allowed
    ch._allow_all = allow_all
    return ch


def test_feishu_empty_allowlist_rejects():
    assert not _feishu(set())._open_id_allowed("ou_x")
    assert not _feishu(set())._open_id_allowed("")


def test_feishu_allowlist_and_allow_all():
    assert _feishu({"ou_a"})._open_id_allowed("ou_a")
    assert not _feishu({"ou_a"})._open_id_allowed("ou_b")
    assert _feishu(set(), allow_all=True)._open_id_allowed("ou_x")


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))


# ── 空名单警告只对 Discord 通道打（2027-01-02）──────────────────────────────

def test_empty_allowlist_warns_by_default(caplog):
    with caplog.at_level("WARNING", logger="closecrab.core.auth"):
        Auth(set())
    assert "allowlist is empty" in caplog.text


def test_empty_allowlist_silent_when_channel_does_not_use_it(caplog):
    with caplog.at_level("WARNING", logger="closecrab.core.auth"):
        a = Auth(set(), warn_if_empty=False)
    assert "allowlist is empty" not in caplog.text
    assert not a.is_allowed(1)  # 只是不打警告，照样拒绝


def test_main_only_warns_for_discord_channel():
    src = source_of("closecrab.main")
    assert 'warn_if_empty=(channel_type == "discord")' in src
