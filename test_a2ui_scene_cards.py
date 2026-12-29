"""A2UI 场景卡 `<ui-card>`（bg_board / lesson / checklist，12-29 第二批）的服务端测试。

- 三个模板的每个状态：官方 a2ui-core STRICT ＋ Basic v1.0 清单校验，且用到了要展示的 8 个组件
- 媒体 URL 白名单（https ＋ 域名 ＋ 扩展名），不合格的显示「（媒体不可用）」
- 回传：用官方 a2ui-core 当渲染器点按钮；checklist 提交、lesson 追问还原成一句话；Modal 弹出按钮不回传
- 不认识的模板整张丢掉；动作白名单；BotCore 出口（App 推卡、飞书文字版、TTS 不念）
- LiveKit：卡片是影子行、`cc.history` 带回、回传改同一行
"""
from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("a2ui.core")
pytest.importorskip("a2ui.builder")

from closecrab.ui import a2ui, cards  # noqa: E402
from closecrab.ui.tags import extract_ui_tags, strip_ui_tags  # noqa: E402
from test_a2ui_cards import _FakeApp, _core, _render, store  # noqa: E402,F401

IMG = "https://upload.wikimedia.org/wikipedia/commons/a/a8/NASA-Apollo8-Dec24-Earthrise.jpg"
VID = ("https://upload.wikimedia.org/wikipedia/commons/transcoded/e/e8/Animation_Of_Webb%27s_Orbit.webm/"
       "Animation_Of_Webb%27s_Orbit.webm.360p.mpeg4.mov")
AUD = ("https://upload.wikimedia.org/wikipedia/commons/transcoded/2/2e/Apollo_8_genesis_reading.ogg/"
       "Apollo_8_genesis_reading.ogg.mp3")

BG = {"template": "bg_board", "data": {"updated": "12-29 16:10", "agents": [
    {"name": "写书·第三棒", "area": "第二章", "round": 12, "version": "v23", "private": True, "status": "running",
     "last": "在写第二章的实验部分", "pending": ["图 2-3 要重画", "第 4 节数字待核"]},
    {"name": "调研助手", "area": "竞品对比", "round": 4, "version": "v5", "private": True, "status": "running",
     "last": "核对三个来源的数字"},
    {"name": "评审助手", "area": "全书通读", "round": 23, "version": "v25", "private": False, "status": "done",
     "last": "23 轮收官"},
]}}
LESSON = {"template": "lesson", "data": {"no": 3, "total": 9, "title": "注意力怎么省显存",
                                         "thread": "KV 缓存为什么会爆 → 分组共享 → 再压一维",
                                         "image": IMG, "video": VID, "audio": AUD}}
CHECK = {"template": "checklist", "data": {"title": "购物清单", "done_word": "已买",
                                           "items": ["牛奶", "鸡蛋", {"label": "洗衣液", "checked": True}]}}
TABLE = {"template": "table", "data": {
    "title": "三个方案对比", "columns": ["方案", "延迟", "成本", "风险", "推荐"],
    "rows": [["A 全量重写", "120 ms", "高", "中", "—"], ["B 增量改造", "80 ms", "中", "低", "推荐"],
             ["C 外包", 200, "低", "高", "—"]],
    "highlight_row": "B 增量改造", "note": "B 改动最小、延迟最低。",
    "actions": [{"label": "按 B 往下做", "reply": "按 B 往下做"}, "再比一下"]}}
STATES = {"bg_board": ["open"], "lesson": ["open", "advanced"], "checklist": ["open", "submitted"],
          "table": ["open", "picked"]}


@pytest.fixture(autouse=True)
def _hosts(monkeypatch):
    monkeypatch.setattr(cards, "_cc_pages_host", lambda: "pages.example.com")


def _comps(msgs) -> dict:
    return {c["id"]: c for c in msgs[1]["createSurface"]["components"]}


def _kinds(msgs) -> set:
    return {c["component"] for c in msgs[1]["createSurface"]["components"]}


def _click(p, got, sid, cid, data=None):
    from a2ui.core.resolution.component_context import ComponentContext
    s = p.model.get_surface(sid)
    for k, v in (data or {}).items():
        s.data_model.set(k, v)
    ctx = ComponentContext.from_surface(s, cid)
    got.clear()
    ctx.dispatch_action(ctx.data_context.resolve_action(s.components_model.get(cid).properties["action"]))
    return [{"message": {"version": "1.0", "action": a}} for a in got]


# ── 标签 ──────────────────────────────────────────────────────────────────

def test_tag_extract_and_strip():
    t = "看一下。\n<ui-card>" + json.dumps(CHECK, ensure_ascii=False) + "</ui-card>\n<UI-CARD>```json\n{}\n```</ui-card>"
    r = extract_ui_tags(t)
    assert r.text == "看一下。" and r.found and r.cards[0] == CHECK and r.cards[1] == {}
    assert strip_ui_tags("A <ui-card>{坏的}</ui-card> B </ui-card>").count("<") == 0


def test_voice_strip_covers_ui_card():
    from closecrab.voice.livekit_io import strip_voice_summary_and_file
    assert strip_voice_summary_and_file("讲完了。<ui-card>{\"template\":\"lesson\"}</ui-card>") == "讲完了。"


# ── 解析 ──────────────────────────────────────────────────────────────────

def test_unknown_template_and_bad_data_rejected():
    for bad in ["字符串", {"template": "gallery", "data": {}}, {"template": "bg_board"},
                {"template": "bg_board", "data": {"agents": [{"area": "无名"}]}},
                {"template": "lesson", "data": {"title": "缺节号"}},
                {"template": "checklist", "data": {"items": []}}]:
        with pytest.raises(cards.CardError):
            cards.parse(bad)


def test_fields_clipped_and_untrusted_structure_ignored():
    c = cards.parse({"template": "checklist", "data": {
        "title": "长" * 50, "items": ["x" * 100, "x" * 100, {"label": {"evil": 1}}, None] + [f"i{n}" for n in range(40)],
        "component": "Button", "action": {"event": {"name": "rm"}}}})
    assert len(c.data["title"]) == 16 and len(c.data["items"][0]["label"]) == 24
    assert len(c.data["items"]) <= cards.LIST_ITEMS_MAX and set(c.data) == {"title", "done_word", "submit", "items"}


# ── 快照（官方校验） ────────────────────────────────────────────────────────

@pytest.mark.parametrize("spec", [BG, LESSON, CHECK, TABLE], ids=lambda s: s["template"])
def test_snapshots_pass_strict_validation(spec):
    c = cards.parse(spec)
    for state in STATES[c.template]:
        msgs = cards.build_messages("ccui_s", c, state, {"checked": ["牛奶"], "asked": ["为什么"], "asked_n": 1})
        assert a2ui.validate(msgs) is None
        _render(msgs)
        assert cards.text_version(c, state, {"checked": ["牛奶"]})


def test_the_eight_components_are_used():
    used = set()
    for spec in (BG, LESSON, CHECK):
        used |= _kinds(cards.build_messages("ccui_s", cards.parse(spec)))
    assert {"Image", "Video", "AudioPlayer", "CheckBox", "Divider", "Tabs", "Modal"} <= used
    assert "List" not in used                       # Swift 的竖向 List 自带 ScrollView，会吞滚轮（12-29 第三轮）


def test_bg_board_layout():
    msgs = cards.build_messages("ccui_b", cards.parse(BG))
    c = _comps(msgs)
    tabs = c["tabs"]["tabs"]
    assert [t["title"] for t in tabs] == ["在跑（2）", "已收官（1）"]
    assert c["run_list"]["component"] == "Column" and c["run_list"]["children"] == ["a0_row", "run_div1", "a1_row"]
    assert "List" not in _kinds(msgs)
    assert c["run_div1"]["component"] == "Divider"
    assert "Private" in c["a0_name"]["text"] and "第 12 轮" in c["a0_meta"]["text"] and "v23" in c["a0_meta"]["text"]
    assert c["rep_0"]["action"]["event"] == {"name": "bg_report", "context": {"agent": 0}}
    m = c["a0_detail"]
    assert m["component"] == "Modal" and m["trigger"] == "a0_detail_btn"
    assert "functionCall" in c["a0_detail_btn"]["action"]                # 本地弹出，不发事件
    assert c["a0_pi1"]["text"] == "2. 第 4 节数字待核"


# ── 媒体白名单 ─────────────────────────────────────────────────────────────

def test_media_whitelist():
    ok = [(IMG, "image"), (VID, "video"), (AUD, "audio"),
          ("https://commons.wikimedia.org/wiki/Special:FilePath/X.mp3", "audio"),
          ("https://pages.example.com/a/b.png", "image")]
    for u, k in ok:
        assert cards.media_url(u, k) == u, u
    bad = [("http://upload.wikimedia.org/a.png", "image"), ("https://evil.com/a.png", "image"),
           ("https://upload.wikimedia.org.evil.com/a.png", "image"), ("https://u@upload.wikimedia.org/a.png", "image"),
           ("https://upload.wikimedia.org:8443/a.png", "image"), ("https://upload.wikimedia.org/a.webm", "video"),
           ("https://upload.wikimedia.org/a.ogg", "audio"), ("javascript:alert(1)", "image"), (123, "image"),
           ("https://upload.wikimedia.org/a b.png", "image"), ("https://thumb.wikimedia.org/a.jpg", "image")]
    for u, k in bad:
        assert cards.media_url(u, k) == "", u


def test_bad_media_shows_unavailable():
    spec = {"template": "lesson", "data": dict(LESSON["data"], image="https://evil.com/x.png",
                                               video="https://upload.wikimedia.org/x.webm")}
    c = cards.parse(spec)
    msgs = cards.build_messages("ccui_m", c)
    comps = _comps(msgs)
    assert comps["img"] == {"component": "Text", "id": "img", "text": cards.MEDIA_UNAVAILABLE, "variant": "caption"}
    assert comps["vid"]["component"] == "Text" and comps["aud"]["component"] == "AudioPlayer"
    assert "evil.com" not in json.dumps(msgs) and a2ui.validate(msgs) is None
    assert "配图：（媒体不可用）" in cards.text_version(c)
    # 没写的媒体整块不出
    c2 = cards.parse({"template": "lesson", "data": {"no": 1, "title": "引子"}})
    assert not {"img", "vid", "aud"} & set(_comps(cards.build_messages("ccui_m", c2)))


# ── 回传（官方渲染器点按钮） ────────────────────────────────────────────────

def test_checklist_submit_sentence(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(CHECK))
    msgs, meta = store.snapshot(sid)
    assert meta["kind"] == "ui_card" and meta["template"] == "checklist" and meta["place"] == "inline"
    assert msgs[1]["createSurface"]["dataModel"] == {"i1": False, "i2": False, "i3": True}
    p, got = _render(msgs)
    (req,) = _click(p, got, sid, "submit", {"/i1": True, "/i2": True, "/i3": False})
    r = store.handle_action(req)
    assert r.ok and r.changed and r.shown == "购物清单已买：牛奶、鸡蛋"
    assert '"unchecked": ["洗衣液"]' in r.model_text and "<ui-card> checklist" in r.model_text
    msgs2, meta2 = store.snapshot(sid)
    assert meta2["state"] == "submitted" and "CheckBox" not in _kinds(msgs2) and a2ui.validate(msgs2) is None
    assert "1. ☑ 牛奶" in meta2["text"] and "3. ☐ 洗衣液" in meta2["text"]
    assert store.handle_action(req).reason == "duplicate"                         # 5 秒内连点
    assert store.handle_action(req, now=time.time() + 10).reason == "already_answered"


def test_checklist_rejects_bad_values(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(CHECK))

    def act(ctx, name="list_submit", src="submit"):
        return {"message": {"version": "1.0", "action": {"name": name, "surfaceId": sid, "sourceComponentId": src,
                                                         "timestamp": "2026-12-29T00:00:00Z", "context": ctx}}}
    assert store.handle_action(act({"i9": True})).reason == "bad_value"
    assert store.handle_action(act({"i1": "yes"})).reason == "bad_value"
    assert store.handle_action(act({}, name="lesson_next", src="next")).reason == "bad_action"   # 别的模板的动作
    assert store.handle_action(act({}, src="other")).reason == "bad_action"
    assert store.handle_action(dict(act({}), gesture="wobble")).reason == "gesture_not_allowed"
    r = store.handle_action(act({}))
    assert r.ok and r.shown == "购物清单：一项都没勾"


def test_lesson_ask_sentence_and_modal_is_local(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(LESSON))
    msgs, _ = store.snapshot(sid)
    p, got = _render(msgs)
    assert _click(p, got, sid, "ask_open") == []                       # 弹出 Modal：渲染器不回传
    (req,) = _click(p, got, sid, "ask_send", {"/ask": "为什么分组数取 8 不取 4？"})
    r = store.handle_action(req)
    assert r.ok and r.shown == "[讲课追问] 第 3 节《注意力怎么省显存》：为什么分组数取 8 不取 4？"
    assert "主线：KV 缓存为什么会爆" in r.model_text and r.changed
    msgs2, meta2 = store.snapshot(sid)
    assert meta2["state"] == "open" and "已追问 1 次" in _comps(msgs2)["asked"]["text"]
    assert msgs2[1]["createSurface"]["dataModel"] == {"ask": ""}        # 重推清空输入框
    empty = {"message": {"version": "1.0", "action": dict(req["message"]["action"], context={"q": "  "})}}
    assert store.handle_action(empty).reason == "bad_value"


def test_lesson_next_and_replay(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(LESSON))
    p, got = _render(store.snapshot(sid)[0])
    (rep,) = _click(p, got, sid, "replay")
    r = store.handle_action(rep)
    assert r.ok and r.shown == "[卡片] 重听第 3 节《注意力怎么省显存》" and not r.changed
    (nxt,) = _click(p, got, sid, "next")
    r = store.handle_action(nxt)
    assert r.ok and r.shown == "[卡片] 下一节" and r.changed and "刚讲完第 3 节" in r.model_text
    msgs, meta = store.snapshot(sid)
    assert meta["state"] == "advanced" and "next" not in _comps(msgs) and "aud" in _comps(msgs)
    assert store.handle_action(rep, now=time.time() + 10).reason == "already_answered"


def test_bg_report(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(BG))
    p, got = _render(store.snapshot(sid)[0])
    assert _click(p, got, sid, "a0_detail_btn") == []                  # 详情：本地 Modal
    (req,) = _click(p, got, sid, "rep_2")
    r = store.handle_action(req)
    assert r.ok and r.shown == "[卡片] 看日报：评审助手" and not r.changed
    forged = {"message": {"version": "1.0", "action": dict(req["message"]["action"], sourceComponentId="rep_7",
                                                           context={"agent": 7})}}
    assert store.handle_action(forged).reason == "bad_value"
    mism = {"message": {"version": "1.0", "action": dict(req["message"]["action"], context={"agent": 0})}}
    assert store.handle_action(mism).reason == "bad_value"


def test_store_survives_restart(store, tmp_path):  # noqa: F811
    from closecrab.ui import confirm
    from closecrab.ui.store import SurfaceStore
    sid = store.create_ui_card(cards.parse(CHECK))
    again = SurfaceStore(tmp_path / "surfaces.json", confirm.TicketStore(tmp_path / "tickets.json"))
    assert again.snapshot(sid)[0] == store.snapshot(sid)[0]


# ── BotCore 出口 ──────────────────────────────────────────────────────────

def test_dispatch_three_cards_and_drop_unknown(store, caplog):  # noqa: F811
    app = _FakeApp()
    core = _core([object(), app])
    text = ("三张卡。\n" + "".join("<ui-card>" + json.dumps(s, ensure_ascii=False) + "</ui-card>" for s in (BG, LESSON, CHECK))
            + '<ui-card>{"template":"gallery","data":{}}</ui-card>')
    with caplog.at_level("WARNING", logger="closecrab.core.bot"):
        out, ask = core.dispatch_ui(text, "u")
    assert out == "三张卡。" and ask is None                            # 卡片内容不进正文（TTS 不念）
    assert [store.get(s).spec["template"] for s in app.pushed] == ["bg_board", "lesson", "checklist"]
    assert any("gallery" in r.getMessage() for r in caplog.records)
    texts = core.pop_pending_forms("u")                                 # 飞书拿文字版
    assert len(texts) == 3 and texts[0].startswith("🤖 后台助手") and texts[1].startswith("📖 第 3 节")
    assert texts[2].startswith("📝 购物清单")


def test_dispatch_without_sdk_falls_back_to_text(store, monkeypatch):  # noqa: F811
    app = _FakeApp()
    core = _core([app])
    monkeypatch.setattr(a2ui, "available", lambda: False)
    out, _ = core.dispatch_ui("清单 <ui-card>" + json.dumps(CHECK, ensure_ascii=False) + "</ui-card>", "u")
    assert app.pushed == [] and "1. ☐ 牛奶" in out


def test_validation_failure_falls_back_to_text(store, monkeypatch):  # noqa: F811
    app = _FakeApp()
    core = _core([app])
    monkeypatch.setattr(a2ui, "validate", lambda msgs: "boom")
    out, _ = core.dispatch_ui("清单 <ui-card>" + json.dumps(CHECK, ensure_ascii=False) + "</ui-card>", "u")
    assert app.pushed == [] and "1. ☐ 牛奶" in out


# ── LiveKit ＋ 影子（cc.history 补拉） ──────────────────────────────────────

def test_history_firestore_roundtrip(tmp_path):
    from closecrab.ui import confirm
    from closecrab.ui.store import SurfaceStore
    from closecrab.voice import app_chat_shadow as S, app_ui
    from test_app_chat_shadow import FakeDB

    # 1) Firestore 往返：ui（含 template）原样回来
    s = SurfaceStore(tmp_path / "s.json", confirm.TicketStore(tmp_path / "t.json"), bot_name="jarvis")
    db = FakeDB()
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
    sid = s.create_ui_card(cards.parse(BG))
    msgs, meta = s.snapshot(sid)
    sh.record(meta["line"], "bot", "app", meta["text"], ui=app_ui.row_ui(msgs, meta))
    sh.flush()
    again = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
    assert again.load() == 1
    row = again.get_line(meta["line"])
    assert row["ui"]["msgs"] == msgs and row["ui"]["template"] == "bg_board" and row["ui"]["kind"] == "ui_card"
    assert [r for r in again.since(0)["lines"] if r["id"] == meta["line"]][0]["ui"]["msgs"] == msgs


@pytest.fixture
def lk_env(tmp_path, monkeypatch, room, shadow):  # noqa: F811
    from closecrab.ui import confirm
    from closecrab.ui.store import SurfaceStore, reset_store_for_tests
    from closecrab.voice import app_ui
    from _livekit_harness import Env
    s = SurfaceStore(tmp_path / "s.json", confirm.TicketStore(tmp_path / "t.json"), bot_name="jarvis")
    reset_store_for_tests(s)
    monkeypatch.setattr(app_ui, "QUIET_S", 0.05)
    e = Env(feishu=None)
    yield e, s
    e.close()
    reset_store_for_tests(None)


from test_app_files import room, shadow  # noqa: E402,F401


def test_checklist_over_livekit(lk_env, room, shadow):  # noqa: F811
    from test_a2ui_livekit import _rpc, _ui_texts
    from closecrab.voice import app_ui
    env, s = lk_env
    env.core.dispatch_ui("<ui-card>" + json.dumps(CHECK, ensure_ascii=False) + "</ui-card>", "u")
    app_ui.flush_pending_for_tests()
    (_, body, _, attrs), = _ui_texts(room)
    assert attrs["cc.kind"] == "ui_card" and attrs["cc.template"] == "checklist" and attrs["cc.place"] == "inline"
    sid, line = attrs["cc.sid"], attrs["lk.segment_id"]
    assert shadow.get_line(line)["ui"]["msgs"] == json.loads(body)
    act = {"message": {"version": "1.0", "action": {"name": "list_submit", "surfaceId": sid, "sourceComponentId": "submit",
                                                    "timestamp": "2026-12-29T00:00:00Z",
                                                    "context": {"i1": True, "i2": False, "i3": True}}}}
    assert _rpc(env, act) == {"ok": True, "result": "sent_to_model", "sid": sid, "line": line}
    assert env.wait(lambda: len(env.handled) == 1)
    m = env.handled[0]
    assert "[from: CloseCrab App · 场景卡]" in m.content and m.metadata["display_text"] == "购物清单已买：牛奶、洗衣液"
    after = shadow.get_line(line)
    assert after["ui"]["state"] == "submitted" and _ui_texts(room)[-1][3]["cc.state"] == "submitted"
    assert line in [r["id"] for r in shadow.since(0)["lines"]]


# ── 第三轮（12-29 13:34 Chris 在 Mac 上看过）：table、不用 List、按钮统一、防重 ─────────────────

def _buttons(msgs) -> list[dict]:
    return [c for c in msgs[1]["createSurface"]["components"] if c["component"] == "Button"]


def test_table_grid_layout():
    msgs = cards.build_messages("ccui_t", cards.parse(TABLE))
    c = _comps(msgs)
    assert a2ui.validate(msgs) is None and "List" not in _kinds(msgs)
    assert c["grid"]["component"] == "Column" and c["grid"]["children"][:2] == ["hrow", "hdiv"]
    assert c["hrow"]["children"] == ["h0", "h1", "h2", "h3", "h4"] and c["h0"]["text"] == "**方案**"
    assert all(c[f"r0c{j}"]["weight"] == 1 for j in range(5))              # 等宽列
    assert c["r1c0"]["text"] == "⭐ **B 增量改造**" and c["r1c1"]["text"] == "**80 ms**"   # 推荐行
    assert c["r0c0"]["text"] == "A 全量重写" and c["r2c1"]["text"] == "200"
    assert c["rdiv1"]["component"] == "Divider" and c["note"]["text"] == "B 改动最小、延迟最低。"
    assert "cut" not in c
    assert c["btns"]["children"] == ["act_0", "act_1"]
    assert c["act_0"]["action"]["event"] == {"name": "table_pick", "context": {"i": 0}}
    t = cards.text_version(cards.parse(TABLE))
    assert "| 方案 | 延迟 | 成本 | 风险 | 推荐 |" in t and "|---|---|---|---|---|" in t
    assert "| ⭐ **B 增量改造** | **80 ms** |" in t and "回复「按 B 往下做」或「再比一下」" in t


def test_table_truncation():
    big = {"template": "table", "data": {"title": "大表", "columns": [f"列{j}" for j in range(9)],
                                         "rows": [[f"r{i}c{j}" for j in range(9)] for i in range(30)],
                                         "highlight_row": 2, "actions": ["a", "b", "c", "d"]}}
    card = cards.parse(big)
    msgs = cards.build_messages("ccui_big", card)
    c = _comps(msgs)
    assert a2ui.validate(msgs) is None
    assert len(c["hrow"]["children"]) == cards.TABLE_COLS_MAX
    assert sum(1 for k in c if k.startswith("row")) == cards.TABLE_ROWS_MAX and "row12" not in c
    assert c["cut"]["text"] == "共 30 行 × 9 列，卡上只显示前 12 行 × 6 列，完整表见文字版"
    assert len(c["btns"]["children"]) == cards.TABLE_ACTIONS_MAX
    t = cards.text_version(card)
    assert "r29c8" in t and sum(1 for ln in t.splitlines() if ln.startswith("| ")) == 31   # 文字版是完整表（表头＋30 行）
    huge = {"template": "table", "data": {"columns": ["x"] * 20, "rows": [["v"] * 20] * 100}}
    hc = cards.parse(huge)
    assert len(hc.data["rows"]) == cards.TABLE_ROWS_KEEP and len(hc.data["columns"]) == cards.TABLE_COLS_KEEP
    assert "原表 100 行 × 20 列" in cards.text_version(hc)
    for bad in [{"template": "table", "data": {"columns": [], "rows": [["a"]]}},
                {"template": "table", "data": {"columns": ["a"], "rows": []}},
                {"template": "table", "data": {"columns": ["a"], "rows": "x"}}]:
        with pytest.raises(cards.CardError):
            cards.parse(bad)


def test_table_pick_roundtrip(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(TABLE))
    msgs, meta = store.snapshot(sid)
    assert meta["template"] == "table"
    p, got = _render(msgs)
    (req,) = _click(p, got, sid, "act_0")
    r = store.handle_action(req)
    assert r.ok and r.shown == "[卡片] 按 B 往下做" and r.changed
    assert '"highlight": "B 增量改造"' in r.model_text and "<ui-card> table" in r.model_text
    msgs2, meta2 = store.snapshot(sid)
    assert meta2["state"] == "picked" and not _buttons(msgs2) and a2ui.validate(msgs2) is None
    assert _comps(msgs2)["done"]["text"] == "已选：按 B 往下做" and "✅ 已选：按 B 往下做" in meta2["text"]
    forged = {"message": {"version": "1.0", "action": dict(req["message"]["action"], sourceComponentId="act_1",
                                                           context={"i": 0})}}
    sid2 = store.create_ui_card(cards.parse(TABLE))
    forged["message"]["action"]["surfaceId"] = sid2
    assert store.handle_action(forged).reason == "bad_value"


@pytest.mark.parametrize("spec", [BG, LESSON, CHECK, TABLE], ids=lambda s: s["template"])
def test_buttons_unified(spec):
    """同一张卡的按钮：都是 Button，variant 只有 primary 或不写（default），没有 borderless；一行最多一个 primary。"""
    msgs = cards.build_messages("ccui_v", cards.parse(spec))
    comps = msgs[1]["createSurface"]["components"]
    byid = {c["id"]: c for c in comps}
    assert all(b.get("variant") in (None, "primary") for b in _buttons(msgs))
    for row in (c for c in comps if c["component"] == "Row"):
        kids = [byid[k] for k in row["children"]]
        btnish = [k for k in kids if k["component"] in ("Button", "Modal")]
        if not btnish:
            continue
        # Modal 的入口也必须是 Button（不是文字链接），这样跟旁边的按钮同一种外观
        assert all(byid[m["trigger"]]["component"] == "Button" for m in btnish if m["component"] == "Modal")
        prim = [b for b in btnish if (byid[b["trigger"]] if b["component"] == "Modal" else b).get("variant") == "primary"]
        assert len(prim) <= 1


def test_ask_form_skip_is_not_borderless():
    from closecrab.ui import ask_form
    f = ask_form.parse({"q": "先做哪个？", "type": "multi", "options": ["a", "b", "c", "d", "e"], "skip": "都不做"})
    btns = {c["id"]: c for c in ask_form.build_messages("ccui_f", f)[1]["createSurface"]["components"]
            if c["component"] == "Button"}
    assert btns[ask_form.SUBMIT_ID]["variant"] == "primary" and "variant" not in btns[ask_form.SKIP_ID]


def test_bg_report_dedupe(store):  # noqa: F811
    """Chris 连点三次「看日报」：5 秒内同卡同动作同 context 只认第一次；过了窗口又能点。"""
    sid = store.create_ui_card(cards.parse(BG))
    p, got = _render(store.snapshot(sid)[0])
    (req,) = _click(p, got, sid, "rep_0")
    t0 = time.time()
    r1 = store.handle_action(req, now=t0)
    r2 = store.handle_action(req, now=t0 + 1)
    r3 = store.handle_action(req, now=t0 + 4.9)
    assert r1.result == "sent_to_model"
    for r in (r2, r3):
        assert r.ok and r.result == "ignored" and r.reason == "duplicate" and not r.model_text and not r.changed
        assert r.reply() == {"ok": True, "result": "ignored", "sid": sid, "line": r1.line, "reason": "duplicate"}
    (other,) = _click(p, got, sid, "rep_1")                                   # 别的助手：不算重复
    assert store.handle_action(other, now=t0 + 2).result == "sent_to_model"
    assert store.handle_action(req, now=t0 + 6).result == "sent_to_model"    # 窗口过了
    # 被拒的不进防重表
    bad = {"message": {"version": "1.0", "action": dict(req["message"]["action"], context={"agent": 5})}}
    assert store.handle_action(bad, now=t0 + 7).reason == "bad_value"
    assert store.handle_action(bad, now=t0 + 7.1).reason == "bad_value"


def test_lesson_ask_different_questions_not_deduped(store):  # noqa: F811
    sid = store.create_ui_card(cards.parse(LESSON))
    t0 = time.time()
    for q in ("为什么是 8？", "那 4 呢？"):
        p, got = _render(store.snapshot(sid)[0])
        (req,) = _click(p, got, sid, "ask_send", {"/ask": q})
        assert store.handle_action(req, now=t0).result == "sent_to_model"
    assert store.handle_action(req, now=t0 + 1).reason == "duplicate"         # 同一句连点两次才算重复


def test_bg_report_dedupe_over_livekit(lk_env, room, shadow):  # noqa: F811
    from test_a2ui_livekit import _rpc, _ui_texts
    from closecrab.voice import app_ui
    env, s = lk_env
    env.core.dispatch_ui("<ui-card>" + json.dumps(BG, ensure_ascii=False) + "</ui-card>", "u")
    app_ui.flush_pending_for_tests()
    attrs = _ui_texts(room)[-1][3]
    sid, line = attrs["cc.sid"], attrs["lk.segment_id"]
    act = {"message": {"version": "1.0", "action": {"name": "bg_report", "surfaceId": sid, "sourceComponentId": "rep_0",
                                                    "timestamp": "2026-12-29T00:00:00Z", "context": {"agent": 0}}}}
    assert _rpc(env, act)["result"] == "sent_to_model"
    for _ in range(2):
        assert _rpc(env, act) == {"ok": True, "result": "ignored", "sid": sid, "line": line, "reason": "duplicate"}
    assert env.wait(lambda: len(env.handled) == 1)
    time.sleep(0.3)
    assert len(env.handled) == 1 and env.handled[0].metadata["display_text"] == "[卡片] 看日报：写书·第三棒"
