"""App 取票按设备签发（2027-01-01）：签票服务 / 设备表管理脚本 / lk-render-secrets 的设备表校验。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.machinery
import importlib.util
import json
import os
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

TS_PATH = "infra/native-token/token_server.py"
LEGACY = "legacy-shared-secret"
K_IPHONE = "a" * 64
K_MAC_NEW = "b" * 64
K_MAC_OLD = "c" * 64


def _load_ts(monkeypatch, **env):
    base = {
        "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s", "CC_NATIVE_SECRET": LEGACY,
        "LIVEKIT_NATIVE_URL": "wss://example.invalid/native/lk", "ALLOWED_ROOMS": "jarvis,hulk",
        "FIRESTORE_PROJECT": "", "CLOSECRAB_LOCAL_MODE": "", "CC_NATIVE_DEVICES_FILE": "",
        "CC_NATIVE_LEGACY": "on",
    }
    base.update(env)
    for k, v in base.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location(f"token_server_nd_{time.monotonic_ns()}", TS_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m._refresh_rooms_now = lambda: False     # 不去找 Firestore
    return m


def _devices_file(tmp_path, devices: dict) -> str:
    p = tmp_path / "devices.json"
    p.write_text(json.dumps({"version": 1, "devices": devices}))
    return str(p)


DEVICES = {
    "d_iphone": {"secrets": [K_IPHONE], "enabled": True, "note": "iPhone"},
    "d_mac": {"secrets": [K_MAC_NEW, K_MAC_OLD], "enabled": True, "rooms": ["jarvis"]},
    "d_off": {"secrets": ["d" * 64], "enabled": False},
}


@pytest.fixture
def server(monkeypatch, tmp_path):
    """起一个真的签票服务（随机端口），返回 (模块, 发请求的函数, 设备表路径)。"""
    holder = {}

    def start(**env):
        path = _devices_file(tmp_path, DEVICES)
        env.setdefault("CC_NATIVE_DEVICES_FILE", path)
        m = _load_ts(monkeypatch, **env)
        if m.DEVICES_FILE:
            m.reload_devices("测试")
        srv = ThreadingHTTPServer(("127.0.0.1", 0), m.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        holder["srv"] = srv
        port = srv.server_address[1]

        def call(path_q, headers, method="POST"):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path_q}", method=method,
                                         data=b"{}" if method == "POST" else None,
                                         headers={"X-CC-Entry": "native", **headers})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
        return m, call, env["CC_NATIVE_DEVICES_FILE"]

    yield start
    if "srv" in holder:
        holder["srv"].shutdown()


def sig(secret: str, msg: str) -> str:
    return hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()


def dev_headers(device, secret, scope, ts=None):
    ts = str(int(ts if ts is not None else time.time()))
    return {"X-CC-Device": device, "X-CC-Ts": ts, "X-CC-Sig": sig(secret, f"{scope}:{ts}:{device}")}


def legacy_headers(scope, secret=LEGACY):
    ts = str(int(time.time()))
    return {"X-CC-Ts": ts, "X-CC-Sig": sig(secret, f"{scope}:{ts}")}


def jwt_claims(token: str) -> dict:
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


# ── 签票服务 ─────────────────────────────────────────────────────────────────

def test_device_token_ok_carries_device_attr(server, caplog):
    m, call, _ = server()
    caplog.set_level("INFO", logger="closecrab.native_token")
    st, body = call("/api/token?room=jarvis", dev_headers("d_iphone", K_IPHONE, "jarvis"))
    assert st == 200, body
    claims = jwt_claims(body["participantToken"])
    assert claims["attributes"] == {"cc.device_id": "d_iphone"}
    assert claims["sub"].startswith("voice_assistant_user_")      # identity 格式不变
    assert "device=d_iphone key=0" in caplog.text
    assert "legacy native auth" not in caplog.text


def test_device_bad_signature(server):
    _, call, _ = server()
    h = dev_headers("d_iphone", "e" * 64, "jarvis")
    assert call("/api/token?room=jarvis", h)[0] == 403
    # 签名串里不带设备 id（旧签法）配新头也不行
    ts = str(int(time.time()))
    h = {"X-CC-Device": "d_iphone", "X-CC-Ts": ts, "X-CC-Sig": sig(K_IPHONE, f"jarvis:{ts}")}
    assert call("/api/token?room=jarvis", h)[0] == 403
    # 拿 iPhone 的签名冒充 Mac
    h = dev_headers("d_iphone", K_IPHONE, "jarvis")
    h["X-CC-Device"] = "d_mac"
    assert call("/api/token?room=jarvis", h)[0] == 403


def test_device_expired_timestamp(server):
    _, call, _ = server()
    st, body = call("/api/token?room=jarvis", dev_headers("d_iphone", K_IPHONE, "jarvis", time.time() - 301))
    assert st == 401 and "300" in body


def test_device_disabled_and_unknown(server):
    _, call, _ = server()
    st, body = call("/api/token?room=jarvis", dev_headers("d_off", "d" * 64, "jarvis"))
    assert st == 403 and "已停用" in body
    # 停用设备签名不对 ⇒ 只说签名不匹配，不透露停用状态
    st, body = call("/api/token?room=jarvis", dev_headers("d_off", "f" * 64, "jarvis"))
    assert st == 403 and "签名不匹配" in body
    st, body = call("/api/token?room=jarvis", dev_headers("d_nope", K_IPHONE, "jarvis"))
    assert st == 403 and "未登记" in body
    st, _ = call("/api/token?room=jarvis", dev_headers("bad id!", K_IPHONE, "jarvis"))
    assert st == 400


def test_device_room_allowlist(server):
    _, call, _ = server()
    st, body = call("/api/token?room=hulk", dev_headers("d_mac", K_MAC_NEW, "hulk"))
    assert st == 403 and "无权" in body
    assert call("/api/token?room=jarvis", dev_headers("d_mac", K_MAC_NEW, "jarvis"))[0] == 200
    # /api/rooms 只列白名单里的
    st, body = call("/api/rooms", dev_headers("d_mac", K_MAC_NEW, "rooms"), method="GET")
    assert st == 200 and [r["name"] for r in body["rooms"]] == ["jarvis"]
    st, body = call("/api/rooms", dev_headers("d_iphone", K_IPHONE, "rooms"), method="GET")
    assert [r["name"] for r in body["rooms"]] == ["jarvis", "hulk"]


def test_device_rotation_both_keys(server, caplog):
    _, call, _ = server()
    caplog.set_level("INFO", logger="closecrab.native_token")
    assert call("/api/token?room=jarvis", dev_headers("d_mac", K_MAC_OLD, "jarvis"))[0] == 200
    assert "device=d_mac key=1" in caplog.text


def test_legacy_path_unchanged(server, caplog):
    _, call, _ = server()
    caplog.set_level("INFO", logger="closecrab.native_token")
    st, body = call("/api/token?room=hulk", legacy_headers("hulk"))
    assert st == 200
    claims = jwt_claims(body["participantToken"])
    assert "attributes" not in claims                          # 旧票跟以前逐字段一样
    assert set(claims) == {"name", "video", "roomConfig", "iss", "exp", "nbf", "sub"}
    assert claims["exp"] - int(time.time()) <= 15 * 60
    assert "legacy native auth" in caplog.text
    assert any(r.levelname == "WARNING" and "legacy native auth" in r.getMessage() for r in caplog.records)
    assert "device=legacy" in caplog.text
    assert call("/api/rooms", legacy_headers("rooms"), method="GET")[0] == 200
    assert call("/api/token?room=hulk", legacy_headers("hulk", "wrong"))[0] == 403


def test_legacy_off_rejects(server):
    _, call, _ = server(CC_NATIVE_LEGACY="off")
    st, body = call("/api/token?room=hulk", legacy_headers("hulk"))
    assert st == 403 and "配对设备" in body
    assert call("/api/rooms", legacy_headers("rooms"), method="GET")[0] == 403
    assert call("/api/token?room=jarvis", dev_headers("d_iphone", K_IPHONE, "jarvis"))[0] == 200


def test_no_devices_file_device_503_legacy_ok(server):
    _, call, _ = server(CC_NATIVE_DEVICES_FILE="")
    assert call("/api/token?room=jarvis", dev_headers("d_iphone", K_IPHONE, "jarvis"))[0] == 503
    assert call("/api/token?room=jarvis", legacy_headers("jarvis"))[0] == 200


def test_reload_takes_effect(server, tmp_path):
    m, call, path = server()
    h = lambda: dev_headers("d_iphone", K_IPHONE, "jarvis")  # noqa: E731
    assert call("/api/token?room=jarvis", h())[0] == 200
    d = json.loads(open(path).read())
    d["devices"]["d_iphone"]["enabled"] = False
    d["devices"]["d_new"] = {"secrets": ["9" * 64], "enabled": True}
    with open(path, "w") as f:
        json.dump(d, f)
    assert m.reload_devices("SIGHUP") is True
    st, body = call("/api/token?room=jarvis", h())
    assert st == 403 and "已停用" in body
    assert call("/api/token?room=jarvis", dev_headers("d_new", "9" * 64, "jarvis"))[0] == 200
    # 文件坏了 / 没了：沿用上一份
    with open(path, "w") as f:
        f.write("{broken")
    assert m.reload_devices("SIGHUP") is False
    assert call("/api/token?room=jarvis", dev_headers("d_new", "9" * 64, "jarvis"))[0] == 200
    os.unlink(path)
    assert m.reload_devices("SIGHUP") is False
    assert call("/api/token?room=jarvis", dev_headers("d_new", "9" * 64, "jarvis"))[0] == 200


def test_sighup_watcher_reloads(server):
    m, call, path = server()
    threading.Thread(target=m._devices_watcher, daemon=True).start()
    d = json.loads(open(path).read())
    d["devices"]["d_iphone"]["enabled"] = False
    with open(path, "w") as f:
        json.dump(d, f)
    m._devices_reload.set()          # SIGHUP handler 做的就是这一句
    for _ in range(50):
        if not m.current_devices()["d_iphone"]["enabled"]:
            break
        time.sleep(0.05)
    assert call("/api/token?room=jarvis", dev_headers("d_iphone", K_IPHONE, "jarvis"))[0] == 403


def test_parse_devices_rules(monkeypatch):
    m = _load_ts(monkeypatch)
    t = m.parse_devices({"devices": {"a": {"secrets": ["x"], "rooms": ["*"]},
                                     "b": {"secrets": ["y"], "enabled": True, "rooms": ["r1"]}}})
    assert t["a"]["enabled"] is False           # enabled 缺省 = 停用
    assert t["a"]["rooms"] is None and t["b"]["rooms"] == ["r1"]
    for bad in ({}, {"devices": []}, {"devices": {"a b": {"secrets": ["x"]}}},
                {"devices": {"a": {"secrets": "x"}}},
                {"devices": {"a": {"secrets": ["x"], "rooms": "r1"}}}):
        with pytest.raises(ValueError):
            m.parse_devices(bad)


def test_kick_device(monkeypatch):
    m = _load_ts(monkeypatch)
    calls = []

    def fake(method, payload, video, service="RoomService"):
        calls.append((method, payload))
        if method == "ListRooms":
            return {"rooms": [{"name": "jarvis"}, {"name": "hulk"}]}
        if method == "ListParticipants":
            room = payload["room"]
            return {"participants": [
                {"identity": f"{room}-speaker"},
                {"identity": f"voice_assistant_user_{room}", "attributes": {"cc.device_id": "d_mac"}},
            ] if room == "jarvis" else [{"identity": "x", "attributes": {"cc.device_id": "d_iphone"}}]}
        return {}
    monkeypatch.setattr(m, "_twirp", fake)
    assert m.kick_device("d_mac", dry_run=True) == [("jarvis", "voice_assistant_user_jarvis")]
    assert not any(c[0] == "RemoveParticipant" for c in calls)
    m.kick_device("d_mac")
    assert ("RemoveParticipant", {"room": "jarvis", "identity": "voice_assistant_user_jarvis"}) in calls


def test_local_mode_unaffected(server):
    # 本地一键版：不设设备表、不要 X-CC-Entry，共享密钥照旧
    _, call, _ = server(CLOSECRAB_LOCAL_MODE="1", CC_NATIVE_DEVICES_FILE="")
    st, _ = call("/api/token?room=jarvis", legacy_headers("jarvis"))
    assert st == 200


# ── 管理脚本 ─────────────────────────────────────────────────────────────────

def _nd():
    spec = importlib.util.spec_from_file_location("native_devices_t", "scripts/native-devices.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_script_file_roundtrip(tmp_path, capsys, monkeypatch):
    nd = _nd()
    f = str(tmp_path / "dev.json")
    assert nd.main(["--file", f, "add", "d_phone", "--note", "iPhone", "--rooms", "jarvis,hulk"]) == 0
    assert nd.main(["--file", f, "add", "--note", "随机 id"]) == 0
    t = json.load(open(f))
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"
    assert len(t["devices"]) == 2
    d = t["devices"]["d_phone"]
    assert len(d["secrets"][0]) == 64 and d["enabled"] is True and d["rooms"] == ["jarvis", "hulk"]
    assert d["created"].endswith("Z")
    other = next(k for k in t["devices"] if k != "d_phone")
    assert other.startswith("d_")
    # add 不打印密钥
    out = capsys.readouterr().out
    assert d["secrets"][0] not in out

    old = d["secrets"][0]
    nd.main(["--file", f, "rotate", "d_phone"])
    d = json.load(open(f))["devices"]["d_phone"]
    assert len(d["secrets"]) == 2 and d["secrets"][1] == old and d["secrets"][0] != old
    nd.main(["--file", f, "rotate", "d_phone", "--finish"])
    d = json.load(open(f))["devices"]["d_phone"]
    assert len(d["secrets"]) == 1 and d["secrets"][0] != old

    nd.main(["--file", f, "disable", "d_phone"])
    assert json.load(open(f))["devices"]["d_phone"]["enabled"] is False
    nd.main(["--file", f, "enable", "d_phone"])
    assert json.load(open(f))["devices"]["d_phone"]["enabled"] is True
    nd.main(["--file", f, "set-rooms", "d_phone", "*"])
    assert "rooms" not in json.load(open(f))["devices"]["d_phone"]

    capsys.readouterr()
    nd.main(["--file", f, "show-secret", "d_phone"])
    out = capsys.readouterr().out
    assert d["secrets"][0] in out and "closecrab://pair?device=d_phone&secret=" in out

    capsys.readouterr()
    nd.main(["--file", f, "list"])
    out = capsys.readouterr().out
    assert "d_phone" in out and d["secrets"][0] not in out

    with pytest.raises(SystemExit):
        nd.main(["--file", f, "add", "d_phone"])          # 重复
    with pytest.raises(SystemExit):
        nd.main(["--file", f, "disable", "d_missing"])

    # 脚本写出的文件签票服务能直接用
    m = _load_ts(monkeypatch, CC_NATIVE_DEVICES_FILE=f)
    assert m.reload_devices("测试") is True
    assert m.current_devices()["d_phone"]["enabled"] is True


def test_script_rotate_keeps_at_most_two():
    nd = _nd()
    t = nd.empty_table()
    nd.op_add(t, "d1")
    nd.op_rotate(t, "d1")
    nd.op_rotate(t, "d1")
    assert len(t["devices"]["d1"]["secrets"]) == 2


# ── lk-render-secrets 的设备表校验 ──────────────────────────────────────────

def _render_mod():
    loader = importlib.machinery.SourceFileLoader("lk_render_secrets_t", "infra/lk-hk/lk-render-secrets")
    spec = importlib.util.spec_from_loader(loader.name, loader)
    m = importlib.util.module_from_spec(spec)
    loader.exec_module(m)
    return m


def test_render_check_devices():
    r = _render_mod()
    assert r.check_devices(json.dumps({"version": 1, "devices": DEVICES})) == 3
    for bad in ("not json", "[]", '{"devices": {"a b": {"secrets": ["x"]}}}',
                '{"devices": {"a": {"secrets": [""]}}}', '{"devices": {"a": {"secrets": ["x"], "rooms": "r"}}}'):
        with pytest.raises(ValueError):
            r.check_devices(bad)


def test_render_devices_absent_is_none():
    r = _render_mod()

    def absent(*a, **k):
        raise r.Absent("HTTP 404")
    r.access = absent
    assert r.fetch_devices("tok", {"CC_NATIVE_DEVICES_NAME": "x", "SECRETS_PROJECT": "p"}) is None


def test_unit_has_reload_and_devices_env():
    unit = open("infra/native-token/cc-native-token.service").read()
    assert "ExecReload=+/usr/local/sbin/lk-render-secrets devices" in unit
    assert "ExecReload=/bin/kill -HUP $MAINPID" in unit
    assert "CC_NATIVE_DEVICES_FILE=/run/cc-native-token/devices.json" in unit
