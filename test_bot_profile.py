#!/usr/bin/env python3
"""bot 名片（显示名 ＋ 头像 emoji，2026-12-20 Chris 20:26 / 20:30）：主库 → LiveKit 库 → 签发服务 → App。

要钉住的：
  1. RPC 载荷校验：键不出现＝不改，""/null＝清掉；超长、控制字符、非字符串、两项都没有 → bad_request
  2. `if_unset`（迁移）：服务端已有头像就不改，先到先得；没有就写
  3. 存库字段：空值给 None（写的那层换成删除）；没读过主库一个字不写（宁旧勿空）
  4. RPC：只认 App；主库读不出 → not_ready；改了才写库；回包带名片
  5. 登记 rooms 时带上名片字段；None → DELETE_FIELD；心跳不碰名片
  6. 签发服务：Firestore REST 页解析出名片；`/api/rooms` 每项 avatar 键总在、display_name 有才在
  7. 契约表登记

跑法：`python3 -m pytest -q test_bot_profile.py`。不起 LiveKit、不连 Firestore。
"""
import asyncio
import importlib.util
import json
import os
import pathlib
import sys
import types

sys.path.insert(0, ".")

from closecrab.voice import bot_profile as P  # noqa: E402
from closecrab.voice import livekit_registry as R  # noqa: E402
from closecrab.voice import livekit_out  # noqa: E402


# ── 1. 载荷校验 ──────────────────────────────────────────────────────────────

def test_parse_request_fields():
    assert P.parse_request('{"v":1,"avatar":"🐰"}') == ({"if_unset": False, "avatar": "🐰"}, None)
    assert P.parse_request('{"avatar":"  🐰 "}')[0]["avatar"] == "🐰"
    assert P.parse_request('{"avatar":""}')[0]["avatar"] == ""
    assert P.parse_request('{"avatar":null}')[0]["avatar"] == ""
    r, _ = P.parse_request('{"display_name":"铁木","if_unset":true}')
    assert r == {"if_unset": True, "display_name": "铁木"}
    # if_unset 只认 true
    assert P.parse_request('{"avatar":"🐰","if_unset":"yes"}')[0]["if_unset"] is False


def test_parse_request_rejects():
    for bad in ('', '[]', 'not json', '{}', '{"v":1}', '{"avatar":5}', '{"avatar":"' + "a" * 17 + '"}',
                '{"avatar":"a\\nb"}', '{"display_name":"' + "名" * 33 + '"}', '{"display_name":["x"]}'):
        req, err = P.parse_request(bad)
        assert req is None and err == "bad_request", bad
    # 一个 emoji 可以是多个码位（家庭 = 7 个码位）
    fam = "👨‍👩‍👧‍👦"
    assert P.parse_request(json.dumps({"avatar": fam}))[0]["avatar"] == fam


# ── 2. if_unset / apply ─────────────────────────────────────────────────────

def _loaded(**doc):
    s = P.Profile()
    s.load_from(doc)
    return s


def test_apply_sets_and_bumps_rev():
    s = _loaded(display_name="铁木")
    assert s.apply({"avatar": "🐰", "if_unset": False}, 1000) == (True, True)
    assert s.avatar == "🐰" and s.rev == 1000
    # 同值不算改，rev 不动
    assert s.apply({"avatar": "🐰", "if_unset": False}, 2000) == (True, False)
    assert s.rev == 1000
    # 钟往回拨：rev 仍只增
    assert s.apply({"avatar": "🐶", "if_unset": False}, 10) == (True, True)
    assert s.rev == 1001
    assert s.snapshot() == {"rev": 1001, "display_name": "铁木", "avatar": "🐶"}


def test_if_unset_first_push_wins():
    s = _loaded()
    assert s.apply({"avatar": "🐰", "if_unset": True}, 1000) == (True, True)
    # 第二台设备也来迁移：已经有了，不改
    assert s.apply({"avatar": "🐶", "if_unset": True}, 2000) == (False, False)
    assert s.avatar == "🐰"
    # 用户主动改（不带 if_unset）照改
    assert s.apply({"avatar": "🐶", "if_unset": False}, 3000) == (True, True)
    assert s.avatar == "🐶"


def test_clear_avatar():
    s = _loaded(avatar="🐰", profile_rev=5)
    assert s.apply({"avatar": "", "if_unset": False}, 1000) == (True, True)
    assert s.snapshot() == {"rev": 1000}
    assert s.stored_fields() == {"display_name": None, "avatar": None, "profile_rev": 1000}


# ── 3. 存库字段 ───────────────────────────────────────────────────────────────

def test_stored_fields_unloaded_writes_nothing():
    assert P.Profile().stored_fields() == {}


def test_stored_fields_loaded():
    s = _loaded(display_name=" 小爱同学 ", avatar="🎀", profile_rev="123")
    assert s.stored_fields() == {"display_name": "小爱同学", "avatar": "🎀", "profile_rev": 123}
    assert _loaded().stored_fields() == {"display_name": None, "avatar": None, "profile_rev": None}


# ── 4. RPC ───────────────────────────────────────────────────────────────────

class _Data:
    def __init__(self, payload, who="app"):
        self.payload = payload
        self.caller_identity = who


def _rpc(monkeypatch, state, payload, who="app", load_ok=True):
    monkeypatch.setattr(P, "STATE", state)
    monkeypatch.setattr(livekit_out, "_app_sender_ok", lambda i: i == "app")
    persisted = []
    monkeypatch.setattr(P, "_persist", lambda f: persisted.append(f))

    def _load():
        if load_ok:
            state.load_from({})
        return load_ok
    monkeypatch.setattr(P, "_load", _load)
    out = json.loads(asyncio.run(P.handle_rpc(_Data(payload, who))))
    return out, persisted


def test_rpc_only_app(monkeypatch):
    out, persisted = _rpc(monkeypatch, _loaded(), '{"avatar":"🐰"}', who="jarvis-speaker")
    assert out == {"ok": False, "error": "not_app"} and persisted == []


def test_rpc_bad_request(monkeypatch):
    out, persisted = _rpc(monkeypatch, _loaded(), '{"avatar":7}')
    assert out == {"ok": False, "error": "bad_request"} and persisted == []


def test_rpc_not_ready_when_main_db_unreadable(monkeypatch):
    out, persisted = _rpc(monkeypatch, P.Profile(), '{"avatar":"🐰","if_unset":true}', load_ok=False)
    assert out == {"ok": False, "error": "not_ready"} and persisted == []


def test_rpc_lazy_load_then_apply(monkeypatch):
    out, persisted = _rpc(monkeypatch, P.Profile(), '{"avatar":"🐰","if_unset":true}')
    assert out["ok"] and out["applied"] and out["profile"]["avatar"] == "🐰"
    assert persisted and persisted[0]["avatar"] == "🐰"


def test_rpc_writes_only_on_change(monkeypatch):
    out, persisted = _rpc(monkeypatch, _loaded(avatar="🐰"), '{"avatar":"🐶","if_unset":true}')
    assert out["ok"] and out["applied"] is False and out["profile"]["avatar"] == "🐰"
    assert persisted == []


def test_register_rpc_method():
    got = {}

    class LP:
        def register_rpc_method(self, name, fn):
            got[name] = fn
    P.register(types.SimpleNamespace(local_participant=LP()))
    assert got == {"cc.profile.set": P.handle_rpc}


# ── 5. LiveKit 库登记 ─────────────────────────────────────────────────────────

class _FakeDoc:
    def __init__(self, sink, room):
        self.sink, self.room = sink, room

    def set(self, doc, merge=False):
        self.sink.append((self.room, doc, merge))


def _fake_registry(monkeypatch):
    sink = []
    coll = types.SimpleNamespace(document=lambda room: _FakeDoc(sink, room))
    monkeypatch.setattr(R, "_db", lambda: types.SimpleNamespace(collection=lambda name: coll))
    return sink


def test_register_writes_profile_and_deletes_none(monkeypatch):
    from google.cloud import firestore
    sink = _fake_registry(monkeypatch)
    monkeypatch.setattr(R, "_hb_thread", types.SimpleNamespace(is_alive=lambda: True))  # 不起真心跳
    R.register("tiemu", "tiemu", lambda: True,
               extra={"display_name": "铁木", "avatar": None, "profile_rev": 9})
    room, doc, merge = sink[0]
    assert room == "tiemu" and merge
    assert doc["display_name"] == "铁木" and doc["profile_rev"] == 9
    assert doc["avatar"] is firestore.DELETE_FIELD
    assert doc["enabled"] is True and doc["bot"] == "tiemu"


def test_register_without_extra_and_update(monkeypatch):
    sink = _fake_registry(monkeypatch)
    monkeypatch.setattr(R, "_hb_thread", types.SimpleNamespace(is_alive=lambda: True))
    R.register("hulk", "hulk", lambda: False)
    assert "display_name" not in sink[0][1] and "avatar" not in sink[0][1]
    R.update("hulk", {"avatar": "🟢", "profile_rev": 3})
    assert sink[1][1]["avatar"] == "🟢" and "enabled" not in sink[1][1]
    R.update("hulk", {})            # 空的不写
    assert len(sink) == 2


def test_livekit_out_start_passes_profile():
    src = pathlib.Path("closecrab/voice/livekit_out.py").read_text()
    assert "bot_profile.init(bot_name, cfg[\"room\"])" in src
    assert "extra=bot_profile.registry_fields()" in src
    assert "bot_profile.register(room)" in src


# ── 6. 签发服务 ───────────────────────────────────────────────────────────────

def _token_server():
    os.environ.setdefault("LIVEKIT_API_KEY", "k")
    os.environ.setdefault("LIVEKIT_API_SECRET", "s")
    spec = importlib.util.spec_from_file_location("token_server_t", "infra/native-token/token_server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_parse_rooms_page():
    T = _token_server()
    page = {"documents": [
        {"name": "projects/p/databases/livekit/documents/rooms/tiemu",
         "fields": {"enabled": {"booleanValue": True}, "display_name": {"stringValue": "铁木"},
                    "avatar": {"stringValue": "🪵"}, "profile_rev": {"integerValue": "1766234000000"}}},
        {"name": "projects/p/databases/livekit/documents/rooms/hulk",
         "fields": {"enabled": {"booleanValue": True}, "display_name": {"stringValue": "  "}}},
        {"name": "projects/p/databases/livekit/documents/rooms/off",
         "fields": {"enabled": {"booleanValue": False}, "display_name": {"stringValue": "关了"}}},
    ]}
    names, meta = T.parse_rooms_page(page)
    assert names == ["tiemu", "hulk"]
    assert meta == {"tiemu": {"display_name": "铁木", "avatar": "🪵", "profile_rev": 1766234000000}, "hulk": {}}


def test_room_entry_shape():
    T = _token_server()
    live = {"tiemu": {"participants": 2, "agents": 0, "speaker": True}}
    e = T.room_entry("tiemu", live, {"display_name": "铁木", "avatar": "🪵", "profile_rev": 5})
    assert e == {"name": "tiemu", "online": True, "ready": True, "participants": 2,
                 "avatar": "🪵", "display_name": "铁木", "profile_rev": 5}
    e = T.room_entry("hulk", live, {})
    # avatar 键总在（null），display_name / profile_rev 没有就不出现
    assert e == {"name": "hulk", "online": False, "ready": False, "participants": None, "avatar": None}
    e = T.room_entry("hulk", None, {})
    assert e["online"] is None and e["ready"] is None


# ── 7. 契约表 ────────────────────────────────────────────────────────────────

def test_contract_registered():
    doc = pathlib.Path("docs/livekit-cross-end-contract.md").read_text()
    assert "cc.profile.set" in doc and "display_name" in doc and "/api/rooms" in doc
