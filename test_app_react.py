#!/usr/bin/env python3
"""App「表情回应」第一期（`voice/app_react.py` ＋ 影子 `reactions` ＋ `channels/livekit.py` 的 `cc.react`）。

设计稿：App 仓库 `docs/quote-design.md` §13（Chris 12-16 14:42 / 14:46「最小可用」）。要钉住的：
  1. 白名单（❤ 带不带 U+FE0F 都认）、入参校验
  2. 影子：只给 bot 行点；点 / 撤回拿新 seq、ts 不动；重复点不动 seq；增量补拉拿得到；撤光了没有这个键；
     同 id 重记时表情不丢；Firestore 读回只留白名单
  3. RPC：非 App 调用拒、整份状态发给所有 App、回包带 reactions
  4. `cc.caps` 有 react、契约表登记

跑法：`python3 -m pytest -q test_app_react.py`。不起 LiveKit。
"""
import asyncio
import json
import sys
import time
import types

sys.path.insert(0, ".")

from closecrab.voice import app_chat_shadow as S  # noqa: E402
from closecrab.voice import app_quote as Q  # noqa: E402
from closecrab.voice import app_react as R  # noqa: E402
from _livekit_harness import GOOD, Env  # noqa: E402
from test_app_files import OTHER_APP, room, shadow  # noqa: E402,F401


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _rpc(env, payload, caller=GOOD):
    data = types.SimpleNamespace(payload=json.dumps(payload, ensure_ascii=False), caller_identity=caller)
    return json.loads(_run(env.lk._rpc_react(data)))


# ── 1. 纯逻辑 ──────────────────────────────────────────────────────────────

def test_whitelist_and_variation_selector():
    assert R.COMMON == ("👍", "✅", "❤️", "😂", "🎉", "❓", "❌")    # 第二期 ✅ 挪进常用
    assert R.canonical("❤") == "❤️" and R.canonical("❤️") == "❤️"
    assert R.canonical("💩") is None and R.canonical(None) is None and R.canonical("") is None
    assert len(set(R.ALLOWED)) == len(R.ALLOWED) == 19


def test_parse_request():
    ok, err = R.parse_request(json.dumps({"v": 1, "id": "ccr-1a2b", "emoji": "👍", "on": True}))
    assert err == "" and ok == {"id": "ccr-1a2b", "emoji": "👍", "on": True}
    assert R.parse_request(json.dumps({"id": "ccr-1", "emoji": "👍"}))[0]["on"] is True   # on 缺省 ＝ 点
    for bad in ({"id": "ccr-1", "emoji": "💩"}, {"id": "a/b", "emoji": "👍"}, {"id": "ccr-1", "emoji": "👍", "on": 1},
                {"v": 2, "id": "ccr-1", "emoji": "👍"}, [1]):
        assert R.parse_request(json.dumps(bad)) == (None, "bad_request"), bad
    assert R.parse_request("not json") == (None, "bad_request")


def test_apply_and_clean():
    r = R.apply({}, "👍", True, 100.0)
    assert r == {"👍": 100.0}
    assert R.apply(r, "👍", True, 200.0) == {"👍": 100.0}          # 重复点不改时间
    assert R.apply(r, "👍", False, 200.0) == {}
    assert R.clean({"❤": 1, "💩": 2, "👍": "x", "🎉": True}) == {"❤️": 1.0}


# ── 2. 影子 ───────────────────────────────────────────────────────────────

def test_shadow_reaction_bumps_seq_keeps_ts(shadow):
    row = shadow.record("ccr-a", "bot", "voice", "回复 A")
    shadow.record("ccr-b", "bot", "voice", "回复 B")
    head = shadow.since(0)["head_seq"]
    got, err = shadow.set_reaction("ccr-a", "👍", True)
    assert err == "" and got["reactions"].keys() == {"👍"}
    assert got["ts"] == row["ts"] and got["seq"] > head
    # 别的设备增量补拉拿得到这行
    page = shadow.since(head)
    assert [r["id"] for r in page["lines"]] == ["ccr-a"] and "👍" in page["lines"][0]["reactions"]
    # 重复点：不动 seq
    again, _ = shadow.set_reaction("ccr-a", "👍", True)
    assert again["seq"] == got["seq"]
    # 撤光：没有这个键，但 seq 又前进了（别的设备补拉时知道撤了）
    gone, _ = shadow.set_reaction("ccr-a", "👍", False)
    assert "reactions" not in gone and gone["seq"] > got["seq"]
    assert "ccr-a" in shadow._pending


def test_shadow_only_bot_lines(shadow):
    shadow.record("cca-1", "user", "app", "我说的")
    shadow.record("ccn-1", "notice", "inbox", "提示")
    assert shadow.set_reaction("cca-1", "👍", True) == (None, "not_bot")
    assert shadow.set_reaction("ccn-1", "👍", True) == (None, "not_bot")
    assert shadow.set_reaction("ccr-nope", "👍", True) == (None, "not_found")


def test_shadow_rerecord_keeps_reactions(shadow):
    shadow.record("ccr-a", "bot", "voice", "回复 A")
    shadow.set_reaction("ccr-a", "❤️", True)
    row = shadow.record("ccr-a", "bot", "voice", "回复 A（改过）")
    assert row["reactions"].keys() == {"❤️"}


def test_shadow_load_whitelists_reactions():
    class Doc:
        def __init__(self, d):
            self._d = d

        def to_dict(self):
            return self._d

    class Coll:
        def order_by(self, *a, **k):
            return self

        def limit(self, n):
            return self

        def stream(self):
            return [Doc({"id": "ccr-old", "seq": 5, "ts": time.time(), "side": "bot", "source": "voice",
                         "text": "老", "reactions": {"👍": 1.5, "💩": 2, "evil": "x"}})]

    sh = S.AppChatShadow("jarvis", "r3", db_factory=lambda: None, start_thread=False)
    sh._coll = lambda: Coll()
    sh.load()
    assert sh.get_line("ccr-old")["reactions"] == {"👍": 1.5}


def test_module_level_not_configured():
    S.reset()
    assert S.set_reaction("ccr-a", "👍", True) == (None, "not_ready")


# ── 3. RPC ────────────────────────────────────────────────────────────────

def test_rpc_react_broadcasts_full_state(room, shadow):
    env = Env(feishu=None)
    try:
        shadow.record("ccr-a", "bot", "voice", "回复 A")
        resp = _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "❤", "on": True})
        assert resp["ok"] is True and list(resp["reactions"]) == ["❤️"]
        resp = _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "👍", "on": True})
        assert set(resp["reactions"]) == {"❤️", "👍"}
        topic, body, dest = room.local_participant.data[-1]
        assert topic == "cc.line.react" and body["id"] == "ccr-a" and body["v"] == 1
        assert set(body["reactions"]) == {"❤️", "👍"}
        assert sorted(dest) == sorted([GOOD, OTHER_APP])          # 包括点的那台
        resp = _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "❤️", "on": False})
        assert list(resp["reactions"]) == ["👍"]
        assert room.local_participant.data[-1][1]["reactions"].keys() == {"👍"}
        assert env.handled == []                                    # 合并窗口还没到，没开一轮（第二期见 test_app_react2）
    finally:
        env.close()


def test_rpc_react_rejects(room, shadow):
    env = Env(feishu=None)
    try:
        shadow.record("ccr-a", "bot", "voice", "回复 A")
        shadow.record("cca-1", "user", "app", "我说的")
        n = len(room.local_participant.data)
        assert _rpc(env, {"id": "ccr-a", "emoji": "👍"}, caller="jarvis-voice")["error"] == "bad_request"
        assert _rpc(env, {"id": "ccr-a", "emoji": "💩"})["error"] == "bad_request"
        assert _rpc(env, {"id": "cca-1", "emoji": "👍"})["error"] == "not_bot"
        assert _rpc(env, {"id": "ccr-zz", "emoji": "👍"})["error"] == "not_found"
        assert len(room.local_participant.data) == n                # 失败不广播
    finally:
        env.close()


def test_rpc_registered_on_connect():
    from test_app_files import FakeRoom
    env = Env(feishu=None)
    try:
        r = FakeRoom()
        env.lk._register(r)
        assert "cc.react" in r.local_participant.rpcs
    finally:
        env.close()


# ── 4. 能力 ＋ 契约表 ──────────────────────────────────────────────────────

def test_caps_and_contract_doc():
    assert json.loads(Q.caps_value()) == [
        "quote", "react", "pipeline2", "stop", "cancel", "voiceack",
        "resubmit", "voiceatts", "a2ui", "voice", "lecture_mode", "live_stage",
    ]
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    for name in (
        "`cc.react`", "`cc.line.react`", "`reactions`",
        '["quote","react","pipeline2","stop","cancel","voiceack","resubmit","voiceatts","a2ui","voice","lecture_mode","live_stage"]',
    ):
        assert name in doc, name
