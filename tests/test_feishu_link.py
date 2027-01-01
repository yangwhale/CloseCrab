#!/usr/bin/env python3
"""`feishu_link` 开关（Chris 12-30）：off 只切「真正连飞书」那一小块。

要钉住的：
  1. 配置解析：字段缺省 / "on" / 不认识的值 → on（老 bot 行为不变）；"off" → off
  2. 替身客户端：写操作「成功但跳过」（带占位 message_id / file_key），读操作返回失败，GET 的 request 算读；
     异步版返回协程；全程不出网
  3. HostChannel：off 时 `_client` 是替身、不建 lark.Client；`_send_text` / `_send_card` / `_reply_text` /
     reaction / notify 的 `send_text` 都不报错；on 时 `_client` 仍是真 lark.Client
  4. run()：off 时不建 ws client、不起 `feishu-ws` 线程、不问 bot info，主循环照常跑、能正常收尾；
     on 时照旧起 `feishu-ws`
  5. feishu-notify.py：off 且没 bot 接手 → 不直发，打印「feishu_link=off，未发送」
  6. 接线：config_store / main.py 白名单都带 feishu_link，main.py 把它传给 HostChannel

跑法：`python3 -m pytest -q test_feishu_link.py`。不连 Firestore、不调飞书。
"""
from _src import source_of  # noqa: E402
import asyncio
import importlib.util
import sys
import threading
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.channels import feishu_link as FL  # noqa: E402
from closecrab.channels import host as F  # noqa: E402
from closecrab.channels.host import channel as HC, feishu_io as FIO  # noqa: E402


# ── 1. 配置解析 ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,want", [
    (None, True), ("on", True), ("ON", True), ("", True), (True, True),
    ("off", False), ("OFF", False), (" off ", False), (False, False), ("false", False),
    ("weird", True),
])
def test_parse(raw, want):
    assert FL.parse(raw) is want


# ── 2. 替身客户端 ────────────────────────────────────────────────────────

def test_off_client_writes_succeed_skipped():
    c = FL.make_client("bunny")
    for call in (c.im.v1.message.create, c.im.v1.message.reply, c.im.v1.message.patch,
                 c.im.v1.message.update, c.im.v1.message.delete, c.im.v1.message_reaction.create,
                 c.im.v1.message_reaction.delete, c.im.v1.file.create, c.im.v1.image.create):
        r = call(object())
        assert r.success() and r.skipped and r.code == 0
        assert r.data.message_id == FL.PLACEHOLDER_ID
        assert r.data.file_key == FL.PLACEHOLDER_ID
        assert r.data.reaction_id == FL.PLACEHOLDER_ID
        assert r.data.whatever is None


def test_off_client_reads_fail_cleanly():
    c = FL.make_client("bunny")
    for call in (c.im.v1.message.get, c.im.v1.chat.get, c.im.v1.message_resource.get,
                 c.im.v1.message.list):
        r = call(object())
        assert not r.success() and r.skipped
        assert r.data is None and r.file is None


def test_off_client_raw_request_by_http_method():
    c = FL.make_client("bunny")
    get = types.SimpleNamespace(http_method=types.SimpleNamespace(name="GET"))
    post = types.SimpleNamespace(http_method=types.SimpleNamespace(name="POST"))
    assert not c.request(get).success()
    assert c.request(post).success()


def test_off_client_async_variants():
    c = FL.make_client("bunny")
    assert asyncio.run(c.im.v1.message.acreate(object())).success()
    assert not asyncio.run(c.im.v1.message.aget(object())).success()


def test_off_client_never_touches_network(monkeypatch):
    import requests
    import httpx

    def boom(*a, **k):
        raise AssertionError("network touched")
    monkeypatch.setattr(requests, "request", boom)
    monkeypatch.setattr(httpx.AsyncClient, "request", boom)
    from lark_oapi.core.http import Transport
    monkeypatch.setattr(Transport, "execute", staticmethod(boom))
    c = FL.make_client("bunny")
    c.im.v1.message.create(object())
    c.request(types.SimpleNamespace(http_method=types.SimpleNamespace(name="POST")))


def test_feishu_notify_send_text_ok_with_off_client():
    from closecrab.infra import feishu_notify as FN
    assert FN.send_text(FL.make_client("bunny"), "ou_x", "open_id", "hi") is None
    assert FN.send_text(FL.make_client("bunny"), "ou_x", "open_id", "| a |\n|---|\n| 1 |") is None


# ── 3. HostChannel 构造与出站 ─────────────────────────────────────────

class _Core:
    def __init__(self):
        self.ready = 0
        self.shut = 0
        self.on_ready_hook = None

    async def on_channel_ready(self, ch):
        self.ready += 1
        if self.on_ready_hook:
            self.on_ready_hook()

    async def shutdown(self):
        self.shut += 1


@pytest.fixture
def no_firestore(monkeypatch):
    monkeypatch.setattr(F.HostChannel, "_load_voice_mode_users", lambda self: set())


def _make(feishu_link, tmp_path, core=None):
    return F.HostChannel(app_id="cli_x", app_secret="s", core=core or _Core(), bot_name="t",
                           state_dir=str(tmp_path), feishu_link=feishu_link)


def test_channel_off_uses_stub_client(no_firestore, tmp_path, monkeypatch):
    def no_lark(*a, **k):
        raise AssertionError("lark.Client built while feishu_link=off")
    monkeypatch.setattr(HC.lark.Client, "builder", staticmethod(no_lark))
    ch = _make(False, tmp_path)
    assert isinstance(ch._client, FL.FeishuLinkOffClient)
    assert ch._send_text("oc_x", "hi") == FL.PLACEHOLDER_ID
    assert ch._send_card("oc_x", {"elements": []}) == FL.PLACEHOLDER_ID
    assert ch._reply_text("om_x", "hi") is not False
    assert ch._delete_message("om_x") is True


def test_channel_default_is_on(no_firestore, tmp_path):
    ch = F.HostChannel(app_id="cli_x", app_secret="s", core=_Core(), bot_name="t",
                         state_dir=str(tmp_path))
    assert ch._feishu_link is True
    assert isinstance(ch._client, HC.lark.Client)


# ── 4. run()：off 不起 feishu-ws，主循环照常 ───────────────────────────

def _patch_run_side_effects(monkeypatch, ch):
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(ch, "_post_restart_notice", _noop)
    monkeypatch.setattr(ch, "_post_restart_greet", _noop)
    monkeypatch.setattr(ch, "_global_watchdog_ticker", _noop)
    from closecrab.infra import registry
    monkeypatch.setattr(registry, "heartbeat_loop", _noop)


def _run_briefly(ch, core, hold=0.3):
    """跑 run()，主循环转起来 hold 秒后记下线程名并 stop。返回 (线程名, 是否卡住)。"""
    seen = {}

    def hook():
        loop = asyncio.get_running_loop()

        def snap_and_stop():
            seen["threads"] = [t.name for t in threading.enumerate()]
            loop.stop()
        loop.call_later(hold, snap_and_stop)
    core.on_ready_hook = hook
    t = threading.Thread(target=ch.run, daemon=True)
    t.start()
    t.join(timeout=10)
    return seen.get("threads", []), t.is_alive()


def test_run_off_no_ws_thread(no_firestore, tmp_path, monkeypatch):
    core = _Core()
    ch = _make(False, tmp_path, core)
    _patch_run_side_effects(monkeypatch, ch)

    def no_ws(*a, **k):
        raise AssertionError("ws client built while feishu_link=off")
    monkeypatch.setattr(ch, "_build_ws_client", no_ws)
    monkeypatch.setattr(ch, "_fetch_bot_info", no_ws)
    monkeypatch.setattr(FIO.lark_ws, "Client", no_ws)

    threads, stuck = _run_briefly(ch, core)
    assert not stuck, "run() 没收尾"
    assert threads, "主循环没转起来"
    assert "feishu-ws" not in threads
    assert core.ready == 1 and core.shut == 1
    assert ch._ws_client is None
    assert ch._bot_open_id == "_UNKNOWN_BOT_"


def test_run_on_starts_ws_thread(no_firestore, tmp_path, monkeypatch):
    core = _Core()
    ch = _make(True, tmp_path, core)
    _patch_run_side_effects(monkeypatch, ch)
    release = threading.Event()
    calls = {"info": 0}

    class _FakeWS:
        def __init__(self, **kw):
            pass

        def start(self):
            release.wait(5)

    def fake_info():
        calls["info"] += 1
        ch._bot_open_id = "ou_bot"
    monkeypatch.setattr(FIO.lark_ws, "Client", _FakeWS)
    monkeypatch.setattr(ch, "_fetch_bot_info", fake_info)

    threads, stuck = _run_briefly(ch, core)
    release.set()
    assert not stuck
    assert "feishu-ws" in threads
    assert calls["info"] == 1
    assert isinstance(ch._ws_client, _FakeWS)


# ── 5. feishu-notify.py ─────────────────────────────────────────────────

def _load_script():
    spec = importlib.util.spec_from_file_location("feishu_notify_script", "scripts/feishu-notify.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("argv", [
    ["feishu-notify.py", "--bot", "bunny", "hello"],
    ["feishu-notify.py", "--bot", "bunny", "--direct", "hello"],
    ["feishu-notify.py", "--bot", "bunny", "--to", "ou_y", "hello"],
])
def test_notify_script_off_does_not_send(monkeypatch, capsys, argv):
    mod = _load_script()
    monkeypatch.setattr(mod, "_load_bot", lambda bot: {
        "feishu_link": "off", "channels": {"feishu": {"voice_mode_users": ["ou_x"], "app_id": "a", "app_secret": "s"}}})
    monkeypatch.setattr(mod, "_db", lambda: object())
    from closecrab.infra import feishu_notify as FN
    monkeypatch.setattr(FN, "bot_accepts_notify", lambda db, bot: False)
    import lark_oapi

    def no_lark(*a, **k):
        raise AssertionError("lark client built while feishu_link=off")
    monkeypatch.setattr(lark_oapi.Client, "builder", staticmethod(no_lark))
    monkeypatch.setattr(sys, "argv", argv)
    mod.main()
    out = capsys.readouterr()
    assert "feishu_link=off，未发送" in out.err
    assert "skipped (feishu_link=off)" in out.out


def test_notify_script_off_still_hands_off_to_running_bot(monkeypatch, capsys):
    mod = _load_script()
    monkeypatch.setattr(mod, "_load_bot", lambda bot: {
        "feishu_link": "off", "channels": {"feishu": {"voice_mode_users": ["ou_x"]}}})
    monkeypatch.setattr(mod, "_db", lambda: object())
    from closecrab.infra import feishu_notify as FN
    monkeypatch.setattr(FN, "bot_accepts_notify", lambda db, bot: True)
    monkeypatch.setattr(FN, "handoff_to_bot", lambda *a, **k: True)
    monkeypatch.setattr(sys, "argv", ["feishu-notify.py", "--bot", "bunny", "hello"])
    mod.main()
    assert "ok (via bot)" in capsys.readouterr().out


# ── 6. 接线 ──────────────────────────────────────────────────────────────

def test_wiring():
    cs = source_of("closecrab.infra.config_store")
    assert '"feishu_link": data.get("feishu_link")' in cs
    mn = source_of("closecrab.main")
    assert '"feishu_link": cfg.get("feishu_link")' in mn
    assert 'feishu_link=_parse_feishu_link(cfg.get("feishu_link"))' in mn
    cm = open("scripts/config-manage.py", encoding="utf-8").read()
    assert '"set-feishu-link": cmd_set_feishu_link' in cm
