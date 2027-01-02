"""App 位置（cc.loc，12-23 10:21）：解析、位置行、插到下一条消息、插完就清。"""
import asyncio
import json
import sys
import types

sys.path.insert(0, ".")

from closecrab.channels.app import channel as LC, protocol as LP, publish as LPub  # noqa: E402


def test_parse_loc():
    assert LP._parse_loc(json.dumps({"name": "西贡 桥咀洲", "tz": "Asia/Hong_Kong"})) == {"name": "西贡 桥咀洲", "tz": "Asia/Hong_Kong"}
    assert LP._parse_loc(json.dumps({"name": "深圳", "tz": "Not/AZone"})) == {"name": "深圳", "tz": ""}
    assert LP._parse_loc("{}") is None
    assert LP._parse_loc("not json") is None
    assert LP._parse_loc(json.dumps({"name": "长" * 100}))["name"] == "长" * LP._LOC_NAME_MAX


def test_loc_line_and_inject():
    assert LP._loc_line({"name": "西贡 桥咀洲", "tz": "Asia/Hong_Kong"}) == "[位置: 西贡 桥咀洲 · 时区 Asia/Hong_Kong]"
    assert "当地" in LP._loc_line({"name": "东京", "tz": "Asia/Tokyo"})
    c = "[channel: text]\n[当前时间: 2026-12-23 10:30 HKT]\n[from: CloseCrab App]\n你好"
    out = LP._inject_loc(c, {"name": "西贡", "tz": "Asia/Hong_Kong"}).split("\n")
    assert out[2] == "[位置: 西贡 · 时区 Asia/Hong_Kong]" and out[-1] == "你好"
    assert LP._inject_loc(c, None) == c


def test_rpc_then_next_message_only(monkeypatch):
    lk = LC.AppChannel.__new__(LC.AppChannel)
    lk._core = types.SimpleNamespace(session_key=lambda: "u")
    monkeypatch.setattr(LPub, "is_app_identity", lambda who: who == "app-user")
    data = types.SimpleNamespace(caller_identity="app-user", payload=json.dumps({"name": "西贡 桥咀洲", "tz": "Asia/Hong_Kong"}))
    assert json.loads(asyncio.run(lk._rpc_loc(data))) == {"ok": True}
    c = "[channel: text]\n[当前时间: x]\n[from: CloseCrab App]\nhi"
    m1 = lk._make_msg(c, "hi", voice=False, source="closecrab-app")
    m2 = lk._make_msg(c, "hi", voice=False, source="closecrab-app")
    assert "[位置: 西贡 桥咀洲" in m1.content and "[位置:" not in m2.content
    bad = types.SimpleNamespace(caller_identity="someone", payload="{}")
    assert json.loads(asyncio.run(lk._rpc_loc(bad)))["ok"] is False


def test_same_place_not_reinjected(monkeypatch):
    """地名没变时 App 重连 / 定时 / 别的设备再调 cc.loc：不再插（Chris 12-28 11:18「何必每次都发」）；变了才插。"""
    lk = LC.AppChannel.__new__(LC.AppChannel)
    lk._core = types.SimpleNamespace(session_key=lambda: "u")
    monkeypatch.setattr(LPub, "is_app_identity", lambda who: True)

    def loc(name):
        asyncio.run(lk._rpc_loc(types.SimpleNamespace(
            caller_identity="a", payload=json.dumps({"name": name, "tz": "Asia/Hong_Kong"}))))

    def msg():
        return lk._make_msg("[channel: text]\n[当前时间: x]\n[from: CloseCrab App]\nhi", "hi",
                            voice=False, source="closecrab-app").content

    loc("湾仔区 香港")
    assert "[位置: 湾仔区" in msg()
    for _ in range(3):
        loc("湾仔区 香港")
        assert "[位置:" not in msg()
    loc("中西区 香港")
    assert "[位置: 中西区" in msg()
    loc("湾仔区 香港")  # 回到原地也算变了
    assert "[位置: 湾仔区" in msg()
