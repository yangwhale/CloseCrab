#!/usr/bin/env python3
"""App 与飞书解耦第 3 步：说话挪到 BotCore（飞书通道不再直接调 Voice Client）。

要钉住的：
  1. 念不念、念哪段看消息上的「语音模式」标记 `metadata["speech"]`：
       voice   → 整段念（只念带情绪标签的段落，漏标签补 [casually]）
       summary → 念 <voice-summary>，没有就念去格式的正文（飞书文字回复 12-06 起的现行为）
       不带    → 不调 say
  2. 念了之后告诉每个通道「这段 fid 在播」，有没有真人在听（heard_live）由 BotCore 判；
     飞书据此发播放控制卡片（没人听不发）
  3. 中间播报（开场白、工具提示）：语音模式这一轮由 BotCore 装回调、问闸门、say(zello_fallback=False)；
     非语音模式不装；同一工具连发 ≥2 次跳过；超长开场白不念
  4. 主通道接不了（BotCore 自己跑）：语音模式先念，播放器收下就不再把文字发回 App（防同一句两个气泡）
  5. 飞书通道代码里不再调 Voice Client 的说话入口（say / say_route / hint_allowed）
  6. 原来飞书里那几个文本过滤函数逐字搬到 core/speech.py

跑法：`python3 -m pytest -q test_botcore_speech.py` 或 `python3 test_botcore_speech.py`。
"""
from _src import source_of  # noqa: E402
import asyncio
import re
import sys
import tempfile

sys.path.insert(0, ".")
from closecrab.channels.base import Channel  # noqa: E402
from closecrab.core import speech as S  # noqa: E402
from closecrab.core.auth import Auth  # noqa: E402
from closecrab.bot.botcore import BotCore  # noqa: E402
from closecrab.core.session import SessionManager  # noqa: E402
from closecrab.core.types import UnifiedMessage  # noqa: E402
from _livekit_harness import FakeFeishu, FakeVoiceClient, install_voice_client  # noqa: E402

REPLY = "[casually] 好的。\n\n<voice-summary>[happily] 搞定</voice-summary>"


class Rec(Channel):
    def __init__(self):
        self.speech = []

    async def start(self): pass
    async def stop(self): pass
    async def send_message(self, target, text): pass
    async def send_to_user(self, user_key, text): pass

    async def on_bot_speech(self, user_key, text, *, fid="", heard_live=False, msg=None):
        self.speech.append((user_key, text, fid, heard_live))


def _core():
    return BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))


def _msg(speech=None, user="ou_x", channel="feishu", chat_id="oc_x"):
    async def _r(t):
        pass
    md = {"chat_id": chat_id}
    if speech is not None:
        md["speech"] = speech
    return UnifiedMessage(channel_type=channel, user_id=user, content="", reply=_r, metadata=md)


def _run(coro_fn, vc=None):
    vc = vc or FakeVoiceClient()
    restore = install_voice_client(vc)
    try:
        return asyncio.run(coro_fn()), vc
    finally:
        restore()


# ── 1. 语音模式标记决定念不念、念哪段 ────────────────────────────────────

def test_voice_mode_speaks_whole_reply():
    async def go():
        core = _core()
        ch = Rec()
        await core.on_channel_ready(ch)
        return await core.speak_reply(_msg("voice"), REPLY), ch
    (route, ch), vc = _run(go)
    assert route == "player"
    assert [t for t, _ in vc.said] == ["[casually] 好的。\n\n[casually] > 🔊 搞定"]
    assert re.fullmatch(r"[0-9a-f]+-[0-9a-f]{8}", vc.said[0][1])               # 正式回复：带 fid
    assert ch.speech == [("ou_x", vc.said[0][0], vc.said[0][1], False)]


def test_summary_mode_speaks_voice_summary_or_stripped_markdown():
    async def go():
        core = _core()
        await core.on_channel_ready(Rec())
        await core.speak_reply(_msg("summary"), REPLY)
        await core.speak_reply(_msg("summary"), "## 标题\n- **一**\n[链接](https://x.y)\n```\ncode\n```")
    _, vc = _run(go)
    assert [t for t, _ in vc.said] == ["[happily] 搞定", "[casually] 标题\n一\n链接"]


def test_no_speech_mark_does_not_call_say():
    async def go():
        core = _core()
        ch = Rec()
        await core.on_channel_ready(ch)
        r1 = await core.speak_reply(_msg(None), REPLY)            # 没标记（Discord / 钉钉 / 网页、App 打字）
        r2 = await core.speak_reply(_msg("voice"), "")            # 空回复
        return (r1, r2), ch
    ((r1, r2), ch), vc = _run(go)
    assert (r1, r2) == ("", "") and vc.said == [] and ch.speech == []


def test_speech_override_argument():
    async def go():
        core = _core()
        await core.on_channel_ready(Rec())
        await core.speak_reply(_msg(None), REPLY, speech="voice")
    _, vc = _run(go)
    assert len(vc.said) == 1


def test_pick_reply_speech_matches_old_three_branches():
    # 原来飞书回复收尾那三支：语音模式整段 / 有 summary 念 summary / 否则去格式正文
    assert S.pick_reply_speech(REPLY, "voice") == "[casually] 好的。\n\n> 🔊 搞定"
    assert S.pick_reply_speech(REPLY, "summary") == "[happily] 搞定"
    assert S.pick_reply_speech("**粗**", "summary") == "粗"
    assert S.pick_reply_speech(REPLY, None) == "" and S.pick_reply_speech("", "voice") == ""
    assert S.pick_reply_speech("前\n<voice-file>/tmp/a.ogg</voice-file>", "voice") == "前"


# ── 2. heard_live 由 BotCore 判，通道据此画控制卡片 ──────────────────────

def test_heard_live_from_listeners_and_route():
    cases = [("player", {"discord": False, "livekit": True}, True),
             ("player", {"discord": True, "livekit": False}, True),
             ("player", {"discord": False, "livekit": False}, False),
             ("zello", {"discord": False, "livekit": False}, True),
             ("", {"discord": True, "livekit": True}, False)]
    for route, ls, want in cases:
        async def go():
            core = _core()
            ch = Rec()
            await core.on_channel_ready(ch)
            await core.speak_text("[casually] 你好", user_key="u")
            return ch
        ch, _ = _run(go, FakeVoiceClient(route=route, listeners=ls))
        assert ch.speech[0][3] is want, (route, ls)


def test_feishu_control_card_only_when_heard_live(monkeypatch):
    f = FakeFeishu(open_id="ou_o", chat_id="oc_o")
    cards = []

    async def _send_card(chat_id, card, id_type=""):
        cards.append(chat_id)
        return "card_9"
    f._async_send_card_with_id = _send_card
    f._build_voice_control_card = lambda open_id, chat_id, fid: {"fid": fid}

    async def _upd(*a):
        return None
    f._voice_progress_updater = _upd

    async def go():
        msg = _msg("voice", user="ou_o", chat_id="oc_group")      # 群里那一轮：卡片回群里
        await f.on_bot_speech("ou_o", "x", fid="f1", heard_live=False, msg=msg)
        await f.on_bot_speech("ou_o", "x", fid="f2", heard_live=True, msg=msg)
        await f.on_bot_speech("ou_o", "x", fid="f2", heard_live=True, msg=msg)   # 同一段不重复发
        await f.on_bot_speech("ou_o", "x", fid="f3", heard_live=True, msg=None)  # 没有消息 ⇒ 主人私聊
        await asyncio.sleep(0)
    asyncio.run(go())
    assert cards == ["oc_group", "oc_o"]
    assert f._voice_cards == {"f2": "card_9", "f3": "card_9"}


def test_feishu_hint_goes_to_broadcast_page_only():
    f = FakeFeishu()
    said = []

    class IO:
        def has_active_session(self, uk):
            return uk == "ou_chris"

        async def say_to_user(self, uk, text, wait_for_playout=False):
            said.append((uk, text, wait_for_playout))
    f._voice_io = IO()

    async def go():
        await f.on_bot_speech("ou_chris", "我看看", fid="", msg=None)
        await asyncio.sleep(0.01)
    asyncio.run(go())
    assert said == [("ou_chris", "我看看", False)]


# ── 3. 中间播报 ────────────────────────────────────────────────────────

def _turn_with_events(speech, events, vc):
    """跑一轮假的 worker：按给的事件序列调 on_step。返回各通道收到的 on_bot_speech。"""
    class W:
        session_id = "s"
        _usage = {}

        def is_alive(self):
            return True

        def get_context_usage(self):
            return None

        async def send(self, content, on_step=None, **kw):
            for d in events:
                await on_step(d)
            return "[casually] 完事"

    async def go():
        core = _core()
        ch = Rec()
        await core.on_channel_ready(ch)

        async def _w(uk):
            return W()
        core._get_or_create_worker = _w
        core._save_active_sessions = lambda: None
        md = {} if speech is None else {"speech": speech}

        async def _r(t):
            pass
        msg = UnifiedMessage(channel_type="feishu", user_id="u" * 30, content="[channel: voice]\n帮我查一下这个很长很长很长很长很长很长的东西",
                             reply=_r, metadata=md)
        await core.handle_message(msg)
        return ch
    restore = install_voice_client(vc)
    try:
        return asyncio.run(go())
    finally:
        restore()


def _ev(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def test_hints_only_in_voice_mode_and_gated():
    events = [_ev({"type": "text", "text": "[casually] 好我去查"}, {"type": "tool_use", "name": "Bash", "input": {}}),
              _ev({"type": "tool_use", "name": "Bash", "input": {}}),
              _ev({"type": "tool_use", "name": "Bash", "input": {}}),      # 第三次同工具：跳过
              _ev({"type": "tool_use", "name": "Read", "input": {}})]
    vc = FakeVoiceClient()
    ch = _turn_with_events("voice", events, vc)
    texts = [t for t, _ in vc.hints]
    assert texts[0] == "[casually] 好我去查"                       # 开场白
    assert all(zf is False for _, zf in vc.hints)                   # 中间播报不走 Zello 独立路径
    assert len(texts) == 4, texts                                  # 开场白 + Bash×2 + Read
    assert all(fid == "" for _, _, fid, _ in ch.speech)            # 通道收到的都是无 fid 那一档
    assert vc.said == []                                           # 中间播报不进正式那一档

    vc2 = FakeVoiceClient()
    _turn_with_events("summary", events, vc2)
    assert vc2.hints == []                                         # 非语音模式不播

    vc3 = FakeVoiceClient(hint_ok=False)                           # 正式回复在播 ⇒ 整条丢
    ch3 = _turn_with_events("voice", events, vc3)
    assert vc3.hints == [] and ch3.speech == []


def test_long_opener_not_spoken():
    events = [_ev({"type": "text", "text": "[casually] " + "长" * 2100}, {"type": "tool_use", "name": "Zzz", "input": {}})]
    vc = FakeVoiceClient()
    _turn_with_events("voice", events, vc)
    assert all(not t.startswith("[casually] 长") for t, _ in vc.hints)


# ── 4. BotCore 自己跑（主通道接不了）──────────────────────────────────

def test_nohost_voice_spoken_and_text_not_duplicated():
    async def go(speech, route):
        core = _core()
        src = Rec()
        await core.on_channel_ready(Rec())
        core.attach_channel(src)

        async def _h(m):
            return "[casually] 好"
        core.handle_message = _h
        replies = []

        async def _r(t):
            replies.append(t)
        msg = UnifiedMessage(channel_type="livekit", user_id="closecrab-app", content="x", reply=_r,
                             metadata={"speech": speech, "voice": speech == "voice", "display_text": "x"})
        await core.submit_from_channel(msg, src)
        return replies

    vc = FakeVoiceClient(route="player")
    restore = install_voice_client(vc)
    try:
        assert asyncio.run(go("voice", "player")) == []           # 念了：文字由播放器开播时推 App
        assert [t for t, _ in vc.said] == ["[casually] 好"]
        assert asyncio.run(go(None, "player")) == ["[casually] 好"]   # 打字：不念，文字回 App
    finally:
        restore()
    vc2 = FakeVoiceClient(route="")                                # 一个出口都不在线 ⇒ 文字照发
    restore = install_voice_client(vc2)
    try:
        assert asyncio.run(go("voice", "")) == ["[casually] 好"]
    finally:
        restore()


def test_notify_session_spoken_goes_through_botcore():
    async def go():
        core = _core()
        ch, src = Rec(), Rec()
        await core.on_channel_ready(ch)
        core.attach_channel(src)
        await core.notify_session("u", "写的", src, spoken="[seriously] 念的")
        return ch
    ch, vc = _run(go)
    assert [t for t, _ in vc.said] == ["[seriously] 念的"] and ch.speech[0][1] == "[seriously] 念的"


# ── 4b. 飞书私聊 → App 反向同步（Chris 12-09 20:55） ────────────────────

class Mirror(Rec):
    def __init__(self):
        super().__init__()
        self.users, self.replies = [], []

    async def show_user_message(self, user_key, msg):
        self.users.append(msg.metadata.get("display_text"))

    async def show_bot_reply(self, user_key, text):
        self.replies.append(text)


def test_mirror_user_message_skips_source():
    async def go():
        core = _core()
        feishu, app = Mirror(), Mirror()
        await core.on_channel_ready(feishu)
        core.attach_channel(app)
        m = _msg()
        m.metadata["display_text"] = "喂喂喂"
        await core.mirror_user_message(m, feishu)
        await asyncio.sleep(0)
        return feishu, app
    (feishu, app), _ = _run(go)
    assert app.users == ["喂喂喂"] and feishu.users == []


def test_finish_reply_mirrors_only_when_not_on_player():
    async def go(route, shown):
        core = _core()
        feishu, app = Mirror(), Mirror()
        await core.on_channel_ready(feishu)
        core.attach_channel(app)
        restore = install_voice_client(FakeVoiceClient(route=route))
        try:
            r = await core.finish_reply(_msg(speech="voice"), REPLY, feishu, shown=shown)
        finally:
            restore()
        return r, feishu.replies, app.replies
    assert asyncio.run(go("player", "好的")) == ("player", [], [])     # 播放器推过了，不重复
    assert asyncio.run(go("", "好的")) == ("", [], ["好的"])            # 没出口在线 ⇒ 补文字
    assert asyncio.run(go("", None)) == ("", [], [])                   # 不是主人私聊 ⇒ 不同步


# ── 5. 飞书不再调 Voice Client 的说话入口 ──────────────────────────────

def test_feishu_does_not_call_voice_client_speak():
    src = source_of("closecrab.channels.host")
    code = re.sub(r'"""(?:.|\n)*?"""', "", src)
    code = "\n".join(line.split("#", 1)[0] for line in code.splitlines())
    for bad in (".say(", ".say_route(", "hint_allowed(", "stream_speak_text", "has_listener("):
        assert bad not in code, bad
    assert "_send_voice_summary" not in code
    # 显示用的东西留在飞书
    assert "def _build_voice_control_card" in src and "async def on_bot_speech" in src
    # 回复显示完交给 BotCore 念
    # 5 ＝ 原来 4 处 ＋ inbox 那条拆成 if/else（inbox 触发的走 finish_reply 同步到 App，2026-12-10）
    assert code.count("self._core.speak_reply(") + code.count("self._core.finish_reply(") == 5


def test_botcore_is_the_one_calling_say():
    src = source_of("closecrab.bot")  # BotCore 拆成 mixin，整个包一起查
    assert "vc.say_route(text, fid=fid, turn_log=turn_log, display=display)" in src and "get_client().say(text, zello_fallback=False)" in src


# ── 6. 文本过滤逐字搬家 ────────────────────────────────────────────────

def test_keep_tagged_paragraphs():
    t = "[casually] 一\n\n二\n\n---\n\n```\nx\n```\n\n| a | b |\n|---|---|"
    assert S.keep_tagged_paragraphs_for_tts(t) == "[casually] 一\n\n[casually] 二"
    assert S.keep_tagged_paragraphs_for_tts("") == ""
    assert S.keep_tagged_paragraphs_for_tts("[thinking] 嗯 [链接](http://x)") == "[thinking] 嗯 [链接](http://x)"


def test_feishu_display_helpers_are_the_same_functions():
    from closecrab.channels.host import HostChannel
    assert HostChannel._extract_voice_summary is S.extract_voice_summary
    assert HostChannel._extract_voice_file is S.extract_voice_file


def test_voice_client_live_listeners(monkeypatch):
    from closecrab.bot import voice_client as B
    monkeypatch.setattr(B, "_dvs", lambda: type("D", (), {"is_voice_connected": staticmethod(lambda: True)}))
    monkeypatch.setattr(B, "_lko", lambda: type("K", (), {"has_listener": staticmethod(lambda: False)}))
    assert B.BotVoiceClient().live_listeners() == {"discord": True, "livekit": False}


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main(["-q", __file__]))
