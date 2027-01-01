"""A2UI 卡片在 LiveKit 通道 ＋ 聊天影子上的那一段（Chris 12-29 11:36 的两个要求）：

1. **历史**：每张卡是聊天影子里的一行（`cck-`，side=bot，`ui` 字段带当前快照）；答完 / 确认 / 过期改同一行；
   `cc.history` 补拉原样带回；写进 Firestore 再读回来还在。
2. **排序**：卡片行跟普通消息同一套 `seq` / `oseq` / `ts`，而且排在这一轮回复**后面**。

另外：`cc.ui` 推送、`cc.ui.action` 回传（回执 → 改行 → 用户行 → 交给 bot）、`cc.caps` 带 a2ui。
不起 LiveKit、不起 worker（`_livekit_harness`）。
"""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

sys.path.insert(0, ".")
pytest.importorskip("a2ui.builder")

from closecrab.ui import confirm  # noqa: E402
from closecrab.ui.store import SurfaceStore, reset_store_for_tests  # noqa: E402
from closecrab.app import chat_shadow as S, quote as app_quote, card_push as app_ui  # noqa: E402
from _livekit_harness import GOOD, Env  # noqa: E402
from test_app_files import OTHER_APP, room, shadow  # noqa: E402,F401
from test_app_chat_shadow import FakeDB  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def ui_store(tmp_path, monkeypatch):
    s = SurfaceStore(tmp_path / "s.json", confirm.TicketStore(tmp_path / "t.json"), bot_name="jarvis")
    reset_store_for_tests(s)
    monkeypatch.setattr(app_ui, "_schedule_expiry_push", lambda *a, **k: None)   # 不起 5 分钟的定时器
    monkeypatch.setattr(app_ui, "QUIET_S", 0.05)
    yield s
    reset_store_for_tests(None)


@pytest.fixture
def env(room, shadow):  # noqa: F811
    e = Env(feishu=None)
    yield e
    e.close()


def _ui_texts(room):  # noqa: F811
    return [t for t in room.local_participant.texts if t[0] == app_ui.TOPIC]


def _rpc(env, payload, caller=GOOD):
    data = types.SimpleNamespace(payload=json.dumps(payload, ensure_ascii=False), caller_identity=caller)
    return json.loads(_run(env.lk._rpc_ui_action(data)))


FORM = {"q": "这周先做哪几个？", "type": "multi", "min": 1,
        "options": [{"label": "选项卡", "full": "先做升级版选项卡"}, "看板", "确认卡"], "note": True}


def _ask(env, room):  # noqa: F811
    """bot 回一句话 ＋ 一张卡：卡片要等那句话进了影子才记、才推。"""
    out, ask = env.core.dispatch_ui("先问一下。<ask-form>" + json.dumps(FORM, ensure_ascii=False) + "</ask-form>", "u")
    assert out == "先问一下。" and ask[0] == "这周先做哪几个？"
    assert _ui_texts(room) == []                       # 回复还没进影子：先挂着
    S.record("ccr-reply1", "bot", "app", out)          # 这一轮的回复被播放器收下、记进影子
    assert env.wait(lambda: len(_ui_texts(room)) == 1)
    return _ui_texts(room)[0]


def test_caps_has_a2ui():
    assert "a2ui" in json.loads(app_quote.caps_value())


def test_card_is_a_shadow_line_after_the_reply(env, room, shadow, ui_store):  # noqa: F811
    topic, body, dest, attrs = _ask(env, room)
    line = attrs["lk.segment_id"]
    assert line.startswith("cck-") and sorted(dest) == sorted([GOOD, OTHER_APP])
    assert attrs["cc.kind"] == "ask_form" and attrs["cc.state"] == "open" and attrs["cc.place"] == "inline"
    row = shadow.get_line(line)
    reply = shadow.get_line("ccr-reply1")
    # 同一套编号，排在回复后面
    assert row["side"] == "bot" and row["oseq"] > reply["oseq"] and row["seq"] > reply["seq"]
    assert attrs["cc.oseq"] == str(row["oseq"]) and attrs["cc.trev"] == str(row["trev"]) and "cc.ts" in attrs
    # 行里带着能原样重建卡片的东西：跟 cc.ui 正文一模一样
    assert row["ui"]["msgs"] == json.loads(body) and row["ui"]["state"] == "open"
    assert row["ui"]["sid"] == attrs["cc.sid"] and row["text"].startswith("❓ 这周先做哪几个？")
    # cc.history（since / latest 两种）都带回来
    got = {r["id"]: r for r in shadow.since(0)["lines"]}
    assert got[line]["ui"] == row["ui"]
    assert [r["id"] for r in shadow.latest()["lines"]][-2:] == ["ccr-reply1", line]


def test_answer_updates_the_same_line(env, room, shadow, ui_store):  # noqa: F811
    _, _, _, attrs = _ask(env, room)
    sid, line = attrs["cc.sid"], attrs["lk.segment_id"]
    before = shadow.get_line(line)
    act = {"message": {"version": "1.0", "action": {
        "name": "ask_submit", "surfaceId": sid, "sourceComponentId": "submit",
        "timestamp": "2026-12-29T00:00:00Z", "context": {"choice": ["o1", "o2"], "note": "先别动锁屏"}}}}
    assert _rpc(env, act, caller="some-bot")["ok"] is False          # 不是 App 用户
    r = _rpc(env, act)
    assert r == {"ok": True, "result": "sent_to_model", "sid": sid, "line": line}
    assert env.wait(lambda: len(env.handled) == 1)
    m = env.handled[0]
    assert "[from: CloseCrab App · 卡片回答]" in m.content
    assert m.metadata["display_text"] == "先做升级版选项卡；看板；补充：先别动锁屏"
    # 同一行改了状态：oseq 不变（位置不动）、trev / seq 变新；推给所有 App
    after = shadow.get_line(line)
    assert after["oseq"] == before["oseq"] and after["trev"] > before["trev"] and after["seq"] > before["seq"]
    assert after["ui"]["state"] == "answered" and "✅ 已选：先做升级版选项卡；看板" in after["text"]
    ui = _ui_texts(room)
    assert len(ui) == 2 and ui[1][3]["cc.state"] == "answered" and ui[1][3]["cc.trev"] == str(after["trev"])
    assert sorted(ui[1][2]) == sorted([GOOD, OTHER_APP])
    # 那句人话：用户的一行，所有 App
    user = shadow.get_line(m.metadata["app_line"])
    assert user["side"] == "user" and user["text"] == m.metadata["display_text"] and user["oseq"] > after["oseq"] - 10**9
    lines = [t for t in room.local_participant.texts if t[0] == "lk.transcription"]
    assert any(t[3]["lk.segment_id"] == m.metadata["app_line"] for t in lines)
    # 增量补拉（App 记着答之前的 seq）拿得到改过的卡片行
    assert line in [x["id"] for x in shadow.since(before["seq"])["lines"]]
    # 5 秒内同样的再来一遍（连点 / 另一台设备）：防重，ok 但不交给 bot
    assert _rpc(env, act, caller=OTHER_APP) == {"ok": True, "result": "ignored", "sid": sid, "line": line,
                                                 "reason": "duplicate"}
    ui_store._recent.clear()                                         # 过了防重窗口
    assert _rpc(env, act, caller=OTHER_APP)["reason"] == "already_answered"
    assert len(env.handled) == 1


def test_confirm_card_lifecycle(env, room, shadow, ui_store):  # noqa: F811
    env.core.dispatch_ui('<confirm-action>{"kind":"restart_bot","what":"加载新代码"}</confirm-action>', "u")
    app_ui.flush_pending_for_tests()                   # 这一轮只有卡片没有字：不等 20 秒，直接放
    (_, body, _, attrs), = _ui_texts(room)
    assert attrs["cc.kind"] == "confirm" and attrs["cc.place"] == "sheet" and attrs["cc.state"] == "pending"
    sid, line = attrs["cc.sid"], attrs["lk.segment_id"]
    ticket = ui_store.get(sid).ticket
    btn = next(c for c in json.loads(body)[1]["createSurface"]["components"] if c["id"] == "approve")
    assert btn["action"]["event"]["context"] == {"ticket": ticket}

    def act(t):
        return {"message": {"version": "1.0", "action": {
            "name": "confirm_approve", "surfaceId": sid, "sourceComponentId": "approve",
            "timestamp": "2026-12-29T00:00:00Z", "context": {"ticket": t}}}}
    assert _rpc(env, act("t_forged"))["reason"] == "bad_ticket"
    assert _rpc(env, dict(act(ticket), gesture="wobble"))["reason"] == "gesture_not_allowed"
    assert env.handled == []
    assert _rpc(env, act(ticket))["ok"]
    assert env.wait(lambda: len(env.handled) == 1)
    assert "[from: CloseCrab App · 确认卡]" in env.handled[0].content and ticket in env.handled[0].content
    assert shadow.get_line(line)["ui"]["state"] == "confirmed"
    assert _rpc(env, act(ticket))["reason"] == "duplicate"
    ui_store._recent.clear()
    assert _rpc(env, act(ticket))["reason"] == "already_used"
    assert len(env.handled) == 1


def test_expiry_updates_line(env, room, shadow, ui_store):  # noqa: F811
    import time
    env.core.dispatch_ui('<confirm-action>{"kind":"install_app"}</confirm-action>', "u")
    app_ui.flush_pending_for_tests()
    sid = _ui_texts(room)[0][3]["cc.sid"]
    ui_store.get(sid).expires = time.time() - 1        # 到点没人点
    row = app_ui.publish_card(ui_store, sid)
    assert row["ui"]["state"] == "expired" and "已过期" in row["text"]
    assert _ui_texts(room)[-1][3]["cc.state"] == "expired"


def test_ui_field_survives_firestore_roundtrip(ui_store):
    from closecrab.ui import ask_form
    db = FakeDB()
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
    sid = ui_store.create_ask_form(ask_form.parse(FORM))
    msgs, meta = ui_store.snapshot(sid)
    sh.record(meta["line"], "bot", "app", meta["text"], ui=app_ui.row_ui(msgs, meta))
    sh.flush()
    again = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
    assert again.load() == 1
    row = again.get_line(meta["line"])
    assert row["ui"]["msgs"] == msgs and row["ui"]["kind"] == "ask_form"
    # 太大的、不像卡片的不存
    assert S._clean_ui({"sid": "x", "msgs": ["y" * (S.UI_MAX_BYTES + 1)]}) is None
    assert S._clean_ui({"msgs": []}) is None
    assert S._clean_ui({"sid": "x", "msgs": [], "evil": 1}) == {"sid": "x", "msgs": []}
