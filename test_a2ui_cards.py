"""A2UI 卡片第一批（② `<ask-form>` 升级版选项卡、③ `<confirm-action>` 操作确认卡）的服务端测试。

- 标签解析（唯一一份正则）、`<ask-form>` 规格解析和降级
- 模板产出的 A2UI 消息：用官方 `a2ui.core.MessageProcessor`（STRICT ＋ 官方 Basic v1.0 清单）处理一遍；
  设了 `A2UI_SPEC_DIR`（官方仓库 checkout 的根目录）时再按官方 JSON Schema 文件逐条校验
- 回传：用官方 a2ui-core 当渲染器，改数据模型、点按钮，拿到它产出的 action 消息，交给服务端还原成一句话
- 票据：过期、重放、伪造、串卡、手势、执行侧核对（单次有效）
- BotCore 统一出口：App 推卡、飞书拿文字版、TTS 不念标签
"""
from __future__ import annotations

import json
import os
import pathlib
import time

import pytest

a2ui_core = pytest.importorskip("a2ui.core")
pytest.importorskip("a2ui.builder")

from closecrab.ui import a2ui, ask_form, confirm  # noqa: E402
from closecrab.ui.store import SurfaceStore, reset_store_for_tests  # noqa: E402
from closecrab.ui.tags import extract_ui_tags, strip_ui_tags  # noqa: E402


# ── 夹具 ──────────────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path):
    s = SurfaceStore(tmp_path / "surfaces.json", confirm.TicketStore(tmp_path / "tickets.json"), bot_name="testbot")
    reset_store_for_tests(s)
    yield s
    reset_store_for_tests(None)


MULTI = {"q": "这周先做哪几个？", "type": "multi", "min": 1, "max": 2,
         "options": [{"label": "选项卡", "full": "先做升级版选项卡"}, {"label": "确认卡", "full": "先做操作确认卡"},
                     {"label": "看板", "full": "先做后台助手看板"}],
         "note": True, "skip": "都先不做", "default": ["选项卡"]}
SINGLE_NOTE = {"q": "先修哪个？", "type": "single", "options": ["麦克风", "锁屏", "通知"], "note": True}
SLIDER = {"q": "压到多高？", "type": "slider", "min": 0, "max": 100, "step": 5, "unit": "%", "default": 45}
DATETIME = {"q": "什么时候提醒你？", "type": "datetime", "mode": "both", "default": "2026-12-30T09:00"}
ALL_SPECS = [MULTI, SINGLE_NOTE, SLIDER, DATETIME]


def _render(msgs):
    """官方 a2ui-core 当渲染器：返回 (processor, 收到的 action 列表)。STRICT 不过会抛。"""
    from a2ui.core import MessageProcessor, MessageProcessorOptions, STRICT_VALIDATION
    from a2ui.core.basic_catalog import BasicCatalog
    got: list = []
    p = MessageProcessor(catalogs=[BasicCatalog("1.0")], action_handler=got.append,
                         options=MessageProcessorOptions(validation_config=STRICT_VALIDATION))
    p.process_messages(msgs)
    return p, got


def _click(p, got, sid, component_id, data: dict | None = None) -> dict:
    """在官方渲染器上改数据、点按钮，返回 `cc.ui.action` 入参（App 发来的那个样子）。"""
    from a2ui.core.resolution.component_context import ComponentContext
    s = p.model.get_surface(sid)
    for k, v in (data or {}).items():
        s.data_model.set(k, v)
    btn = s.components_model.get(component_id)
    ctx = ComponentContext.from_surface(s, component_id)
    got.clear()
    ctx.dispatch_action(ctx.data_context.resolve_action(btn.properties["action"]))
    assert len(got) == 1, got
    return {"message": {"version": "1.0", "action": got[0]}}


# ── 标签 ──────────────────────────────────────────────────────────────────

def test_tags_extract_and_strip():
    t = ("好的。\n<ask-form>{\"q\":\"x\",\"type\":\"multi\",\"options\":[\"a\",\"b\"]}</ask-form>\n"
         "<CONFIRM-ACTION>```json\n{\"kind\":\"restart_bot\"}\n```</confirm-action>")
    r = extract_ui_tags(t)
    assert r.text == "好的。"
    assert r.forms == [{"q": "x", "type": "multi", "options": ["a", "b"]}]
    assert r.confirms == [{"kind": "restart_bot"}]
    assert strip_ui_tags(t) == "好的。"


def test_tags_bad_json_and_stray():
    r = extract_ui_tags("A <ask-form>{不是 json}</ask-form> B </ask-form>")
    assert r.text == "A  B".replace("  ", "  ") or "<" not in r.text
    assert "<" not in r.text and isinstance(r.forms[0], str)
    assert extract_ui_tags("没有标签 <b>").found is False
    assert extract_ui_tags("没有标签 <b>").text == "没有标签 <b>"


def test_voice_strip_covers_ui_tags():
    from closecrab.voice.livekit_io import strip_voice_summary_and_file
    out = strip_voice_summary_and_file("结论是第二个。<ask-form>{\"q\":\"念我就错了\"}</ask-form>")
    assert out == "结论是第二个。"


# ── 规格 ──────────────────────────────────────────────────────────────────

def test_parse_errors():
    for bad in ["字符串", {"type": "multi"}, {"q": "x", "type": "table"}, {"q": "x", "type": "multi", "options": ["a"]},
                {"q": "x", "type": "slider"}, {"q": "x", "type": "slider", "min": 5, "max": 5},
                {"q": "x", "type": "datetime", "default": "明天"}, {"q": "x", "type": "datetime", "mode": "week"}]:
        with pytest.raises(ask_form.FormError):
            ask_form.parse(bad)


def test_degrade_simple_single_to_ask_user():
    f = ask_form.parse({"q": "先修哪个？", "type": "single", "options": ["A", {"label": "B", "full": "先修 B"}],
                        "default": "先修 B"})
    summary, opts, labels = ask_form.degrade_to_ask_user(f)
    assert summary == "先修哪个？" and opts == ["先修 B", "A"] and labels == ["B", "A"]
    for spec in ALL_SPECS:
        assert ask_form.degrade_to_ask_user(ask_form.parse(spec)) is None


# ── 消息结构（官方校验） ────────────────────────────────────────────────────

@pytest.mark.parametrize("spec", ALL_SPECS, ids=lambda s: s["type"] + ("+note" if s.get("note") else ""))
def test_ask_form_messages_valid(spec):
    f = ask_form.parse(spec)
    for state in ("open", "answered", "skipped"):
        msgs = ask_form.build_messages("ccui_t", f, state, "答案")
        assert [list(m)[1] for m in msgs] == ["deleteSurface", "createSurface"]
        assert all(m["version"] == "1.0" for m in msgs)
        cs = msgs[1]["createSurface"]
        assert cs["catalogId"] == a2ui.BASIC_CATALOG_ID
        assert any(c["id"] == "root" for c in cs["components"])
        assert a2ui.validate(msgs) is None
        _render(msgs)


def test_confirm_messages_valid(store):
    spec = confirm.parse({"kind": "restart_bot", "what": "加载新代码", "impact": "打断后台", "reversible": False}, "testbot")
    for state in ("pending", "confirmed", "cancelled", "expired"):
        msgs = confirm.build_messages("ccui_c", spec, "t_x", time.time() + 300, state)
        assert a2ui.validate(msgs) is None
        comps = {c["id"]: c for c in msgs[1]["createSurface"]["components"]}
        assert set(c["component"] for c in comps.values()) <= {"Card", "Column", "Row", "Icon", "Text", "Button"}
        assert ("approve" in comps) == (state == "pending")


def test_invalid_component_is_caught():
    msgs = ask_form.build_messages("ccui_t", ask_form.parse(MULTI))
    msgs[1]["createSurface"]["components"][0]["component"] = "Table"
    assert a2ui.validate(msgs) is not None


def _spec_validators(root: pathlib.Path):
    import regex
    from jsonschema import Draft202012Validator, ValidationError, validators
    from referencing import Registry, Resource

    def _pattern(v, patrn, inst, schema):  # 官方 schema 用了 \p{…}（UAX #31），标准库 re 不认
        if v.is_type(inst, "string") and not regex.search(patrn, inst):
            yield ValidationError(f"{inst!r} does not match {patrn!r}")
    V = validators.extend(Draft202012Validator, {"pattern": _pattern})
    spec = root / "specification/v1_0/json"
    cat = json.loads((root / "catalogs/basic/v1/catalog.json").read_text())
    reg = Registry()
    for p in spec.glob("*.json"):
        d = json.loads(p.read_text())
        r = Resource.from_contents(d)
        reg = reg.with_resource(d["$id"], r).with_resource(p.name, r)
    ct = json.loads((spec / "common_types.json").read_text())
    reg = reg.with_resource(cat["$id"].rsplit("/", 1)[0] + "/common_types.json", Resource.from_contents(ct))
    reg = reg.with_resource(cat["$id"], Resource.from_contents(cat))
    env = V(json.loads((spec / "agent_to_renderer.json").read_text()), registry=reg)
    comp = V({"$ref": cat["$id"] + "#/$defs/anyComponent"}, registry=reg)
    act = V(json.loads((spec / "renderer_to_agent.json").read_text()), registry=reg)
    return env, comp, act


@pytest.mark.skipif(not os.environ.get("A2UI_SPEC_DIR"), reason="设 A2UI_SPEC_DIR=<官方 a2ui 仓库根目录> 才跑")
def test_against_official_json_schema_files(store):
    env, comp, act = _spec_validators(pathlib.Path(os.environ["A2UI_SPEC_DIR"]))
    batches = [ask_form.build_messages("ccui_t", ask_form.parse(s), st, "x")
               for s in ALL_SPECS for st in ("open", "answered")]
    spec = confirm.parse({"kind": "install_app", "target": "Mac"}, "testbot")
    batches.append(confirm.build_messages("ccui_c", spec, "t_x", time.time() + 300))
    for msgs in batches:
        for m in msgs:
            assert not list(env.iter_errors(m)), m
        for c in msgs[1]["createSurface"]["components"]:
            assert not list(comp.iter_errors(c)), c
    # 官方渲染器产出的 action 也合 renderer_to_agent.json
    sid = store.create_ask_form(ask_form.parse(SLIDER))
    p, got = _render(store.snapshot(sid)[0])
    req = _click(p, got, sid, "submit", {"/value": 60})
    assert not list(act.iter_errors(req["message"]))


# ── 回传还原成一句话 ────────────────────────────────────────────────────────

def test_multi_submit_roundtrip(store):
    sid = store.create_ask_form(ask_form.parse(MULTI))
    msgs, meta = store.snapshot(sid)
    assert meta["kind"] == "ask_form" and meta["state"] == "open" and meta["place"] == "inline"
    assert meta["line"].startswith("cck-") and meta["text"].startswith("❓ 这周先做哪几个？")
    p, got = _render(msgs)
    assert p.model.get_surface(sid).data_model.get("/choice") == ["o1"]      # 推荐项预先勾上
    req = _click(p, got, sid, "submit", {"/choice": ["o3", "o1"], "/note": "先别动锁屏那块"})
    r = store.handle_action(req)
    assert r.ok and r.result == "sent_to_model" and r.changed and r.line == meta["line"]
    assert r.reply() == {"ok": True, "result": "sent_to_model", "sid": sid, "line": meta["line"]}
    assert r.shown == "先做升级版选项卡；先做后台助手看板；补充：先别动锁屏那块"
    assert r.model_text.startswith(r.shown + "\n[卡片回答")
    assert "不是确认票据" in r.model_text
    msgs2, meta2 = store.snapshot(sid)
    assert meta2["state"] == "answered" and meta2["line"] == meta["line"] and "✅ 已选：" in meta2["text"]
    texts = [c.get("text") for c in msgs2[1]["createSurface"]["components"]]
    assert "✅ 已选：" + r.shown in texts
    # 5 秒内同样的再来一遍：防重，回 ok 但不交给模型、不改卡
    dup = store.handle_action(req)
    assert dup.ok and dup.result == "ignored" and dup.reason == "duplicate" and not dup.changed and not dup.model_text
    # 过了防重窗口，另一台设备再提交：已经回答过
    again = store.handle_action(req, now=time.time() + 10)
    assert not again.ok and again.reason == "already_answered"


def test_single_note_slider_datetime_skip(store):
    sid = store.create_ask_form(ask_form.parse(SINGLE_NOTE))
    p, got = _render(store.snapshot(sid)[0])
    r = store.handle_action(_click(p, got, sid, "submit", {"/choice": ["o2"], "/note": "顺便看下通知"}))
    assert r.ok and r.shown == "锁屏；补充：顺便看下通知"

    sid = store.create_ask_form(ask_form.parse(SLIDER))
    p, got = _render(store.snapshot(sid)[0])
    r = store.handle_action(_click(p, got, sid, "submit", {"/value": 62}))
    assert r.ok and r.shown == "压到多高：60%"          # 吸附到 step=5

    sid = store.create_ask_form(ask_form.parse(dict(SLIDER, answer="压到 {value}")))
    p, got = _render(store.snapshot(sid)[0])
    assert store.handle_action(_click(p, got, sid, "submit")).shown == "压到 45%"   # 默认值

    sid = store.create_ask_form(ask_form.parse(DATETIME))
    p, got = _render(store.snapshot(sid)[0])
    r = store.handle_action(_click(p, got, sid, "submit", {"/value": "2026-12-31T01:30:00Z"}))
    assert r.ok and r.shown == "什么时候提醒你：2026-12-31 09:30"     # 带时区的折成香港时间

    sid = store.create_ask_form(ask_form.parse(MULTI))
    p, got = _render(store.snapshot(sid)[0])
    r = store.handle_action(_click(p, got, sid, "skip"))
    assert r.ok and r.shown == "都先不做" and store.snapshot(sid)[1]["state"] == "skipped"


def _action(sid, name="ask_submit", src="submit", context=None, **extra):
    return {"message": {"version": "1.0", "action": {"name": name, "surfaceId": sid, "sourceComponentId": src,
                                                       "timestamp": "2026-12-29T00:00:00Z", "context": context or {}}},
            **extra}


def test_ask_form_rejections(store):
    sid = store.create_ask_form(ask_form.parse(MULTI))
    cases = [
        (_action(sid, context={"choice": ["o9"]}), "bad_value"),             # 不在卡上的选项
        (_action(sid, context={"choice": ["o1", "o2", "o3"]}), "bad_value"),  # 超过 max
        (_action(sid, context={"choice": []}), "bad_value"),                  # 少于 min
        (_action(sid, context={"choice": ["o1", "o1"]}), "bad_value"),        # 重复
        (_action(sid, context={"choice": "o1", "note": 5}), "bad_value"),     # 补充不是字
        (_action(sid, name="delete_all"), "bad_action"),
        (_action(sid, src="skip"), "bad_action"),                             # 名字和按钮对不上
        (_action("ccui_nope"), "unknown_surface"),
        ({"message": {"version": "0.9", "action": {}}}, "bad_version"),
        ({"nothing": 1}, "bad_request"),
        (_action(sid, context={"choice": ["o1"]}, gesture="nod"), "bad_request"),
    ]
    for req, reason in cases:
        r = store.handle_action(req)
        assert not r.ok and r.reason == reason, (req, r)
    sid2 = store.create_ask_form(ask_form.parse(SLIDER))
    for v in (101, -1, "abc", None, True):
        r = store.handle_action(_action(sid2, context={"value": v}))
        assert not r.ok and r.reason == "bad_value", v
    sid3 = store.create_ask_form(ask_form.parse(SINGLE_NOTE))
    assert store.handle_action(_action(sid3, context={"choice": ["o1"]}, gesture="wobble")).reason == "gesture_not_allowed"
    assert store.handle_action(_action(sid3, context={"choice": ["o1", "o2"]})).reason == "bad_value"
    # 有推荐项的卡可以摆头提交
    r = store.handle_action(_action(sid, context={"choice": ["o1"]}, gesture="wobble"))
    assert r.ok and r.gesture == "wobble" and r.gesture_label == "选项卡"
    # App 报渲染错误：只记日志
    assert store.handle_action({"message": {"version": "1.0", "error": {"code": "X", "surfaceId": sid,
                                                                        "message": "m"}}}).result == "logged"


def test_store_persists_and_reloads(store, tmp_path):
    sid = store.create_ask_form(ask_form.parse(SLIDER))
    again = SurfaceStore(tmp_path / "surfaces.json", store.tickets)
    assert again.snapshot(sid) == store.snapshot(sid)


# ── 确认卡与票据 ──────────────────────────────────────────────────────────

def _confirm(store, now=None):
    spec = confirm.parse({"kind": "restart_bot", "what": "加载新代码", "impact": "打断后台", "target": "别的bot"}, "testbot")
    assert spec.target == "testbot"          # restart_bot 的目标由服务端定
    sid = store.create_confirm(spec, now=now)
    return sid, store.get(sid).ticket


def test_confirm_approve_then_replay(store):
    sid, ticket = _confirm(store)
    p, got = _render(store.snapshot(sid)[0])
    r = store.handle_action(_click(p, got, sid, "approve"))
    assert r.ok and r.result == "sent_to_model" and r.shown == "确认：重启 bot（testbot）"
    assert ticket in r.model_text and "kind=restart_bot" in r.model_text and "ui-ticket-check.py" in r.model_text
    assert store.snapshot(sid)[1]["state"] == "confirmed"
    # 重放：同一张卡再点确认 / 取消都不行
    r2 = store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket}), now=time.time() + 10)
    assert not r2.ok and r2.reason == "already_used"
    r3 = store.handle_action(_action(sid, "confirm_cancel", "cancel", {"ticket": ticket}))
    assert not r3.ok and r3.reason == "already_used"


def test_confirm_cancel(store):
    sid, ticket = _confirm(store)
    r = store.handle_action(_action(sid, "confirm_cancel", "cancel", {"ticket": ticket}))
    assert r.ok and r.shown.startswith("取消：") and "不要执行" in r.model_text
    assert store.tickets.consume(ticket, "restart_bot") == (False, "not_confirmed")


def test_confirm_expired(store):
    sid, ticket = _confirm(store, now=time.time() - confirm.TTL_S - 5)
    r = store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket}))
    assert not r.ok and r.reason == "expired" and r.changed
    assert store.snapshot(sid)[1]["state"] == "expired"
    assert store.tickets.consume(ticket, "restart_bot") == (False, "not_confirmed")


def test_confirm_forged_and_cross_card(store):
    sid, ticket = _confirm(store)
    sid2, ticket2 = _confirm(store)
    forged = "t_" + "A" * 22
    assert store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": forged})).reason == "bad_ticket"
    assert store.handle_action(_action(sid, "confirm_approve", "approve", {})).reason == "bad_ticket"
    # 拿另一张卡的票据来点这张
    assert store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket2})).reason == "bad_ticket"
    # 直接打票据表：表里没有 / 不属于这张卡
    assert store.tickets.decide(forged, sid, True)[1] == "unknown_ticket"
    assert store.tickets.decide("garbage", sid, True)[1] == "unknown_ticket"
    assert store.tickets.decide(ticket2, sid, True)[1] == "wrong_surface"
    # 手势、乱按钮都不能确认
    assert store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket},
                                       gesture="wobble")).reason == "gesture_not_allowed"
    assert store.handle_action(_action(sid, "confirm_approve", "cancel", {"ticket": ticket})).reason == "bad_action"
    assert store.handle_action(_action(sid, "ask_submit", "submit", {"ticket": ticket})).reason == "bad_action"
    # 以上都没把票据用掉
    assert store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket})).ok


def test_ticket_consume_rules(store):
    sid, ticket = _confirm(store)
    assert store.tickets.consume(ticket, "restart_bot") == (False, "not_confirmed")
    assert store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket})).ok
    assert store.tickets.consume(ticket, "install_app") == (False, "wrong_kind")
    assert store.tickets.consume(ticket, "restart_bot", target="other") == (False, "wrong_target")
    later = time.time() + confirm.CONFIRMED_TTL_S + 5
    assert store.tickets.consume(ticket, "restart_bot", now=later) == (False, "expired")
    assert store.tickets.consume(ticket, "restart_bot", target="testbot") == (True, "ok")
    assert store.tickets.consume(ticket, "restart_bot") == (False, "already_used")
    assert store.tickets.consume("t_forged", "restart_bot") == (False, "unknown_ticket")


def test_ticket_check_script(store, tmp_path, monkeypatch, capsys):
    import importlib.util
    sid, ticket = _confirm(store)
    store.handle_action(_action(sid, "confirm_approve", "approve", {"ticket": ticket}))
    spec = importlib.util.spec_from_file_location("uitc", pathlib.Path(__file__).parent / "scripts/ui-ticket-check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "default_ticket_path", lambda bot: store.tickets.path)
    assert mod.main([ticket, "--kind", "restart_bot", "--bot", "testbot"]) == 0
    assert mod.main([ticket, "--kind", "restart_bot", "--bot", "testbot"]) == 1
    assert "already_used" in capsys.readouterr().out
    monkeypatch.delenv("BOT_NAME", raising=False)
    assert mod.main([ticket, "--kind", "restart_bot", "--bot", ""]) == 2


def test_confirm_unknown_kind():
    with pytest.raises(confirm.ConfirmError):
        confirm.parse({"kind": "delete_everything"}, "b")
    s = confirm.parse({"kind": "install_app", "target": "iPhone 和 Mac"}, "b")
    assert s.title == "安装 CloseCrab App（iPhone 和 Mac）"
    t = confirm.text_version(s)
    assert "1. 确认" in t and "2. 取消" in t


# ── BotCore 统一出口 ──────────────────────────────────────────────────────

class _FakeApp:
    def __init__(self):
        self.pushed: list[str] = []

    def push_ui(self, sid):
        self.pushed.append(sid)
        return True


def _core(channels):
    from closecrab.core.bot import BotCore
    c = BotCore.__new__(BotCore)
    c.bot_name = "testbot"
    c._channels = list(channels)
    return c


def test_dispatch_ui_pushes_card_and_keeps_text_for_feishu(store):
    app = _FakeApp()
    core = _core([object(), app])
    text = "两个都行，我推荐先做选项卡。\n<ask-form>" + json.dumps(MULTI, ensure_ascii=False) + "</ask-form>"
    out, ask = core.dispatch_ui(text, "u1")
    assert out == "两个都行，我推荐先做选项卡。"                 # 正文（也是 TTS 念的）不带卡片
    assert ask == ("这周先做哪几个？", [], [])                   # 等你回话，但不出快捷按钮
    assert len(app.pushed) == 1 and store.get(app.pushed[0]).kind == "ask_form"
    forms = core.pop_pending_forms("u1")
    assert len(forms) == 1 and forms[0].startswith("❓ 这周先做哪几个？") and "1. 选项卡 — 先做升级版选项卡（推荐）" in forms[0]
    assert core.pop_pending_forms("u1") == []


def test_dispatch_ui_degrade_confirm_and_no_app(store):
    core = _core([object()])                                     # 没有 App 通道（纯飞书）
    simple = {"q": "要不要压？", "type": "single", "options": ["压", "不压"]}
    out, ask = core.dispatch_ui("嗯 <ask-form>" + json.dumps(simple, ensure_ascii=False) + "</ask-form>", "u")
    assert out == "嗯" and ask == ("要不要压？", ["压", "不压"], ["压", "不压"])
    assert core.pop_pending_forms("u") == []                    # 降级的走 <ask-user> 按钮卡，不发文字版

    out, ask = core.dispatch_ui('好 <confirm-action>{"kind":"restart_bot","what":"加载新代码"}</confirm-action>', "u")
    assert out == "好" and ask is None
    assert core.pop_pending_forms("u")[0].startswith("🔒 需要你确认：重启 bot（testbot）")
    assert store._entries == {}                                  # 没有 App 就不建卡

    app = _FakeApp()
    core = _core([app])
    core.dispatch_ui('<confirm-action>{"kind":"install_app"}</confirm-action>', "u")
    e = store.get(app.pushed[0])
    assert e.kind == "confirm" and store.tickets.get(e.ticket)["status"] == "pending"

    out, ask = core.dispatch_ui('x <confirm-action>{"kind":"rm_rf"}</confirm-action> <ask-form>坏</ask-form>', "u")
    assert out == "x" and ask is None and len(app.pushed) == 1   # 写错的只剥不推


def test_dispatch_ui_falls_back_to_text_without_sdk(store, monkeypatch):
    app = _FakeApp()
    core = _core([app])
    monkeypatch.setattr(a2ui, "available", lambda: False)
    out, ask = core.dispatch_ui("问你 <ask-form>" + json.dumps(SLIDER, ensure_ascii=False) + "</ask-form>", "u")
    assert app.pushed == [] and out.startswith("问你\n\n❓ 压到多高？") and "范围 0–100%" in out
    assert core.pop_pending_forms("u") == []                    # 已经在正文里了，不再补一遍
    assert ask == ("压到多高？", [], [])


def test_dispatch_ui_no_tags_is_noop(store):
    core = _core([_FakeApp()])
    assert core.dispatch_ui("普通回复 <ask-user>要吗？</ask-user>", "u") == ("普通回复 <ask-user>要吗？</ask-user>", None)


def test_dispatch_ui_multiple_cards_in_one_reply(store):
    """12-29：一条回复里写多张卡，每张都要出（之前只认第一个，演示一排只出来两张）。"""
    app = _FakeApp()
    core = _core([app])
    text = ("一排演示\n<ask-form>" + json.dumps(MULTI, ensure_ascii=False) + "</ask-form>"
            "<ask-form>" + json.dumps(SLIDER, ensure_ascii=False) + "</ask-form>"
            '<confirm-action>{"kind":"restart_bot","what":"演示"}</confirm-action>'
            '<confirm-action>{"kind":"install_app","what":"演示"}</confirm-action>')
    out, ask = core.dispatch_ui(text, "u")
    assert out == "一排演示"
    assert ask == ("这周先做哪几个？", [], [])
    kinds = [store.get(s).kind for s in app.pushed]
    assert kinds.count("ask_form") == 2 and len(app.pushed) == 4
