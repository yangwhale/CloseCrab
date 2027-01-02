#!/usr/bin/env python3
"""「念」和「显示」分开（Chris 2027-01-01 13:03）。

要钉住的：
  1. 收件箱轮判定 `speech.is_inbox_turn`：`[from: Inbox · x]` / `[from: Inbox]` 头、metadata source=inbox 算；
     语音助手转交、正文里提到 `[from: Inbox` 不算（inbox 里自称 chris 的照算）
  2. 收件箱轮 `BotCore.speak_reply` 不念（播放器在线也不调 say_route），返回 ""
  3. `<display>` 剥离：整段 / 多块 / 没闭合 / 多余闭合 / 反引号字面 / 标签独占一行不留空行；
     流式 `DisplayFilter` 在任意位置切开都跟整段一样
  4. BotCore 统一出口剥标签、念的那份换回来：块内不进 TTS、显示那份有块内内容；整段都是块 ⇒ 不念
  5. 最后一道闸：`say_route`、`speak_text`、`_speak_hint` 不念块内；`_reply_line` 不显示标签
  6. 影子 `spoken` 字段 ＋ `line_attrs` 带 `cc.source` / `cc.spoken`；`cc.history` 行里有 spoken
  7. system prompt 注入 `<display>` 规则（web 不注入），语音模式「禁止 markdown」那条写明块内除外

跑法：`python3 -m pytest -q test_display_only.py`。
"""
import asyncio
import sys
import tempfile

sys.path.insert(0, ".")
import pytest  # noqa: E402

from closecrab.core import display_tags as D  # noqa: E402
from closecrab.core import speech as SP  # noqa: E402
from closecrab.core.auth import Auth  # noqa: E402
from closecrab.bot.botcore import BotCore  # noqa: E402
from closecrab.core.session import SessionManager  # noqa: E402
from closecrab.core.types import UnifiedMessage  # noqa: E402
from closecrab.app import chat_shadow as S  # noqa: E402
from _livekit_harness import FakeVoiceClient, install_voice_client  # noqa: E402


def _msg(content="", **md):
    async def _r(t):
        pass
    return UnifiedMessage(channel_type="feishu", user_id="ou_x", content=content, reply=_r, metadata=md)


def _core():
    return BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))


def _run(coro_fn, vc=None):
    vc = vc or FakeVoiceClient()
    restore = install_voice_client(vc)
    try:
        return asyncio.run(coro_fn()), vc
    finally:
        restore()


# ── 1. 收件箱轮判定 ────────────────────────────────────────────────────────

@pytest.mark.parametrize("content,md,want", [
    ("[channel: text]\n[from: Inbox · tommy]\n改完了", {}, True),
    ("[channel: text]\n[from: Inbox]\n多阶段完成", {}, True),
    ("随便", {"source": "inbox"}, True),
    ("今晚几点开会", {"source": "inbox", "human": True}, True),           # inbox 里没有真人：旧 human 标记不再豁免
    ("[channel: text]\n[from: Inbox · chris]\n今晚几点开会", {"source": "inbox"}, True),   # 自称 chris 也照 bot
    ("[channel: voice]\n[from: 语音频道]\n帮我查一下", {}, False),         # 语音助手转交
    ("[channel: text][from: CloseCrab App]\n看看 [from: Inbox · x] 啥意思", {}, False),   # 正文里提到
    ("[channel: text]\n[from: DM]\n你好", {"source": "feishu"}, False),
    ("", {}, False),
])
def test_is_inbox_turn(content, md, want):
    assert SP.is_inbox_turn(_msg(content, **md)) is want


def test_is_inbox_turn_none():
    assert SP.is_inbox_turn(None) is False


# ── 2. 收件箱轮不念 ────────────────────────────────────────────────────────

REPORT = "[casually] 搞定了。提交 ac67c37，改了 closecrab/core/bot.py 的 BotCore.speak_reply。"


@pytest.mark.parametrize("speech", [SP.SPEECH_VOICE, SP.SPEECH_SUMMARY])
def test_inbox_turn_not_spoken_even_with_player(speech):
    async def go():
        core = _core()
        return await core.speak_reply(_msg("[channel: text]\n[from: Inbox · tommy]\n做完汇报"), REPORT,
                                      speech=speech)
    route, vc = _run(go, FakeVoiceClient(route="player"))
    assert route == "" and vc.said == []


def test_non_inbox_turn_still_spoken():
    async def go():
        return await _core().speak_reply(_msg("[channel: voice]\n[from: 语音频道]\n查一下"), REPORT,
                                         speech=SP.SPEECH_VOICE)
    route, vc = _run(go, FakeVoiceClient(route="player"))
    assert route == "player" and len(vc.said) == 1


def test_finish_reply_inbox_broadcasts_display_line():
    """收件箱轮：不念 ⇒ `finish_reply` 把显示文字扇给其他通道（App 上一行 ccm-，source=inbox）。"""
    from closecrab.channels.base import Channel

    class Rec(Channel):
        def __init__(self):
            self.ext = []
        async def start(self): pass
        async def stop(self): pass
        async def send_message(self, target, text): pass
        async def send_to_user(self, user_key, text): pass
        async def show_external(self, user_key, kind, text, *, sender="", origin="", human=False):
            self.ext.append((kind, text, origin))

    async def go():
        core = _core()
        main, app = Rec(), Rec()
        await core.on_channel_ready(main)
        core.attach_channel(app)
        route = await core.finish_reply(_msg("[channel: text]\n[from: Inbox · tommy]\nx"), REPORT, main,
                                        shown="显示的", speech=SP.SPEECH_SUMMARY, origin="inbox")
        return route, app.ext
    (route, ext), vc = _run(go, FakeVoiceClient(route="player"))
    assert route == "" and vc.said == []
    assert ext == [("reply", "显示的", "inbox")]


# ── 3. <display> 剥离 ─────────────────────────────────────────────────────

def test_split_basic_tag_lines_leave_no_blank():
    t = "[casually] 改好了。\n<display>\nac67c37 closecrab/core/bot.py\n</display>\n[happy] 可以审了。"
    shown, spoken = D.split(t)
    assert shown == "[casually] 改好了。\nac67c37 closecrab/core/bot.py\n[happy] 可以审了。"
    assert spoken == "[casually] 改好了。\n[happy] 可以审了。"


def test_split_multiple_blocks_inline():
    t = "A<display>x1</display>B<DISPLAY >x2</display>C"
    assert D.split(t) == ("Ax1Bx2C", "ABC")


def test_unclosed_drops_rest_from_speech_keeps_display():
    t = "结论是好了。<display>| a | b |\n|---|---|"
    shown, spoken = D.split(t)
    assert shown == "结论是好了。| a | b |\n|---|---|"
    assert spoken == "结论是好了。"


def test_stray_close_only_removed():
    assert D.split("前</display>后") == ("前后", "前后")


def test_backtick_literal_not_a_tag():
    t = "加了 `<display>` 标签。<display>abc</display>完"
    shown, spoken = D.split(t)
    assert shown == "加了 `<display>` 标签。abc完"
    assert spoken == "加了 `<display>` 标签。完"


def test_no_tags_untouched():
    t = "a < b，<div> 不是它\n\n"
    assert D.strip_tags(t) == t and D.drop_blocks(t) == t and not D.has_tags(t)


def test_near_miss_not_tag():
    assert D.split("<displayx>y</displayz>") == ("<displayx>y</displayz>", "<displayx>y</displayz>")


CASES = [
    "[casually] 好了。\n<display>\nac67c37 改了 a.py\n</display>\n[happy] 审吧。",
    "A<display>x1</display>B<display>x2</display>C",
    "开头<display>没闭合的尾巴 `code`",
    "`<display>` 字面 <display>块</display> 尾",
    "<display>\n整段都是\n</display>\n",
    "a < b <di 不是标签 </display> 尾",
]


@pytest.mark.parametrize("text", CASES)
def test_stream_any_split_point_matches_whole(text):
    for keep in (True, False):
        whole = D.DisplayFilter(keep)
        want = whole.feed(text) + whole.flush()
        for i in range(len(text) + 1):
            f = D.DisplayFilter(keep)
            got = f.feed(text[:i]) + f.feed(text[i:]) + f.flush()
            assert got == want, (keep, i)
        # 一个字一个字喂
        f = D.DisplayFilter(keep)
        got = "".join(f.feed(c) for c in text) + f.flush()
        assert got == want, keep


def test_stream_partial_tag_held_back():
    f = D.DisplayFilter(False)
    assert f.feed("说完了。<disp") == "说完了。"       # 标签前半截先扣着
    assert f.feed("lay>abc123") == ""                  # 进块了，块内不放
    assert f.feed("</display>再见") == "再见"
    assert f.flush() == ""


def test_stream_segments_across_cards():
    """讲课分段那样：开标签在一段、闭标签在下一段。"""
    segs = ["第一节讲完。<display>细节 A", "细节 B</display>第二节。"]
    fs, fd = D.DisplayFilter(False), D.DisplayFilter(True)
    sp = [fs.feed(s) for s in segs]
    dp = [fd.feed(s) for s in segs]
    sp[-1] += fs.flush()
    dp[-1] += fd.flush()
    assert sp == ["第一节讲完。", "第二节。"]
    assert dp == ["第一节讲完。细节 A", "细节 B第二节。"]


def test_pick_reply_speech_and_display():
    t = "[casually] 好了。\n\n<display>\n```\ngit log\n```\n</display>"
    assert "git log" not in SP.pick_reply_speech(t, SP.SPEECH_VOICE)
    assert "git log" not in SP.pick_reply_speech(t, SP.SPEECH_SUMMARY)
    d = SP.pick_reply_display(t, SP.SPEECH_VOICE)
    assert "git log" in d and "<display>" not in d


# ── 4. BotCore 统一出口 ────────────────────────────────────────────────────

def test_botcore_split_then_speak_reply():
    raw = "[casually] 改好了，可以审。\n\n<display>\n提交 1a2b3c4，改了 closecrab/core/bot.py\n</display>"

    async def go():
        core = _core()
        shown = core._split_display(raw)
        route = await core.speak_reply(_msg("[channel: voice]\n看看"), shown, speech=SP.SPEECH_VOICE)
        return shown, route
    (shown, route), vc = _run(go, FakeVoiceClient(route="player"))
    assert "<display>" not in shown and "1a2b3c4" in shown
    assert route == "player"
    spoken_text = vc.said[0][0]
    assert "1a2b3c4" not in spoken_text and "改好了" in spoken_text
    assert "1a2b3c4" in vc.displays[0]                  # 显示那份（App ccr- 行）有块内内容


def test_botcore_whole_reply_display_only_not_spoken():
    async def go():
        core = _core()
        shown = core._split_display("<display>\n| a | b |\n|---|---|\n</display>")
        return await core.speak_reply(_msg("[channel: voice]\nx"), shown, speech=SP.SPEECH_VOICE)
    route, vc = _run(go, FakeVoiceClient(route="player"))
    assert route == "" and vc.said == []


def test_botcore_tagged_text_without_split_still_dropped():
    """没经过统一出口、直接带标签进来的（后台回报等）也不念块内。"""
    async def go():
        return await _core().speak_reply(_msg("[channel: voice]\nx"),
                                         "[casually] 好了。<display>abc123</display>", speech=SP.SPEECH_VOICE)
    route, vc = _run(go, FakeVoiceClient(route="player"))
    assert route == "player" and "abc123" not in vc.said[0][0]


def test_speak_hint_drops_display_blocks():
    async def go():
        core = _core()
        await core._speak_hint(_msg(), "[casually] 我去看看。<display>git log -5</display>")
        await core._speak_hint(_msg(), "<display>整段都是</display>")
    _, vc = _run(go)
    assert vc.hints == [("[casually] 我去看看。", "")]


def test_split_display_alt_bounded():
    core = _core()
    for i in range(BotCore._SPEECH_ALT_MAX + 5):
        core._split_display(f"t{i}<display>x</display>")
    assert len(core._speech_alt) == BotCore._SPEECH_ALT_MAX
    assert core._speech_source("没记过的") == "没记过的"


# ── 5. 最后一道闸 ──────────────────────────────────────────────────────────

def test_say_route_drops_display_blocks(monkeypatch):
    from closecrab.bot import voice_client as B
    got = []

    class FakeDVS:
        @staticmethod
        def stream_speak_text(text, **kw):
            got.append(text)
            return True
    monkeypatch.setattr(B, "_dvs", lambda: FakeDVS)
    vc = B.BotVoiceClient()
    assert vc.say_route("[casually] 好。<display>abc</display>", fid="f") == "player"
    assert got == ["[casually] 好。"]
    assert vc.say_route("<display>abc</display>", fid="g") == ""
    assert got == ["[casually] 好。"]


def test_reply_line_strips_tags():
    from closecrab.app import reply_text
    assert reply_text._reply_line("[casually] 好。\n<display>\nabc\n</display>") == "好。\nabc"


# ── 6. 影子 spoken ＋ line_attrs ──────────────────────────────────────────

@pytest.fixture
def shadow(monkeypatch):
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: None, start_thread=False)
    monkeypatch.setattr(S, "_shadow", sh)
    return sh


def test_spoken_default_false_and_explicit_true(shadow):
    a = shadow.record("ccm-1", "bot", "inbox", "收件箱回复")
    b = shadow.record("ccr-f1", "bot", "voice", "念了的", spoken=True)
    assert a["spoken"] is False and b["spoken"] is True
    assert S.line_attrs(a)["cc.spoken"] == "0" and S.line_attrs(a)["cc.source"] == "inbox"
    assert S.line_attrs(b)["cc.spoken"] == "1" and S.line_attrs(b)["cc.source"] == "voice"


def test_spoken_update_bumps_trev_none_keeps(shadow):
    a = shadow.record("ccr-f2", "bot", "voice", "一段")
    same = shadow.record("ccr-f2", "bot", "voice", "一段")                   # 不给 ⇒ 不动
    assert same["seq"] == a["seq"] and same["spoken"] is False
    b = shadow.record("ccr-f2", "bot", "voice", "一段", spoken=True)
    assert b["spoken"] is True and b["trev"] > a["trev"] and b["oseq"] == a["oseq"]


def test_history_rows_carry_spoken(shadow):
    shadow.record("ccr-f3", "bot", "voice", "念了", spoken=True)
    shadow.record("ccm-2", "bot", "inbox", "没念")
    rows = shadow.since(0)["lines"]
    assert [(r["id"], r["spoken"]) for r in rows] == [("ccr-f3", True), ("ccm-2", False)]
    rows = shadow.latest(10)["lines"]
    assert {r["id"]: r["spoken"] for r in rows} == {"ccr-f3": True, "ccm-2": False}


def test_old_row_without_spoken_has_no_attr():
    attrs = S.line_attrs({"id": "x", "ts": 1.0, "source": "feishu", "oseq": 1, "trev": 1, "rrev": 0})
    assert "cc.spoken" not in attrs and attrs["cc.source"] == "feishu"
    assert S.line_attrs(None) == {}


def test_publish_reply_text_passes_spoken(shadow, monkeypatch):
    from closecrab.app import reply_text
    from closecrab.livekit import state as lk_state
    monkeypatch.setattr(lk_state, "_connected", False)
    reply_text.publish_reply_text("[casually] 文字那轮", "f9", source="app")
    reply_text.publish_reply_text("[casually] 播放器收下的", "f8", spoken=True)
    rows = {r["id"]: r for r in shadow.since(0)["lines"]}
    assert rows["ccr-f9"]["spoken"] is False and rows["ccr-f8"]["spoken"] is True


def test_livekit_publish_line_attrs_carry_source_spoken(shadow, monkeypatch):
    from closecrab.channels.app import publish as LPub
    from closecrab.livekit import room as lk_room
    sent = []

    class LP:
        async def send_text(self, text, topic, attributes):
            sent.append(attributes)

    class Room:
        local_participant = LP()

    def run_in_room(fn):
        asyncio.run(fn(Room()))
        return True
    monkeypatch.setattr(lk_room, "run_in_room", run_in_room)
    LPub._publish_line("收件箱回复", "ccm-abc", source="inbox")
    assert sent[0]["cc.source"] == "inbox" and sent[0]["cc.spoken"] == "0"


# ── 7. system prompt ──────────────────────────────────────────────────────

def test_system_prompt_display_rule():
    from closecrab.system_prompt import build_system_prompt
    fs = build_system_prompt("jarvis", channel_type="feishu")
    ds = build_system_prompt("jarvis", channel_type="discord")
    ws = build_system_prompt("jarvis", channel_type="web")
    for p in (fs, ds):
        assert "## `<display>` 只显示、不念" in p
    assert "<display>" not in ws
    assert "**禁止 markdown** (标题/加粗/列表/表格/代码块/链接), 不写 Sources 段 —— `<display>` 块内除外" in fs


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
