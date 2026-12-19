#!/usr/bin/env python3
"""App 表情回应第二期（Chris 12-16 16:02）：bot 对表情有响应，也能给用户的消息点表情。

要钉住的：
  1. 语义表：👍 ✅ 认可、❌ 否决、❓ 解释、❤️ 🎉 😂 情绪；网格里的不触发；飞书 reaction 用同一张表，
     原来不在飞书官方表情列表里的 X / QUESTION / AGREE / NO_GOOD 换掉了
  2. App 点表情 → 合并窗口到了开一轮：系统通知格式、回复片段、「上一条 / 之前的一条」；撤回不触发；
     连点合并成一条；窗口里撤光了不开；网格表情只记录
  3. `<react emoji="…"/>`：解析、只认第一个合法的、白名单外只剥不挂、剥干净的空白、所有出口都剥
  4. 挂到正确的用户消息：App 打字 `cca-<流 id>`、按住说话 `ccv-<clip>`、cc.post `cca-<cid>`、
     飞书接这一轮时经 host_turn 带过去、飞书同步来的 `ccu-`；飞书原消息只认真 om_ id；影子 user 行 + cc.line.react(by=bot, hint)
  5. system prompt 三个 IM 通道都有、web 没有；契约表登记

跑法：`python3 -m pytest -q test_app_react2.py`。不起 LiveKit、不起 worker。
"""
import asyncio
import json
import sys
import types

import pytest

sys.path.insert(0, ".")

from closecrab.core import reactions as RX  # noqa: E402
from closecrab.core.types import UnifiedMessage  # noqa: E402
from closecrab.voice import app_react as R  # noqa: E402
from _livekit_harness import GOOD, Env, TextReader  # noqa: E402
from test_app_files import OTHER_APP, room, shadow  # noqa: E402,F401


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _rpc(env, payload, caller=GOOD):
    data = types.SimpleNamespace(payload=json.dumps(payload, ensure_ascii=False), caller_identity=caller)
    return json.loads(_run(env.lk._rpc_react(data)))


@pytest.fixture
def env(room, shadow):  # noqa: F811
    e = Env(feishu=None)

    async def _no_timer(delay):   # 合并窗口由测试自己 `_react_flush(now)` 推，不起真定时器
        return None
    e.lk._react_later = _no_timer
    yield e
    e.close()


def _flush(env, later=10.0):
    import time
    out = env.lk._react_flush(time.monotonic() + later)
    env.wait(lambda: len(env.handled) >= len(out))
    return out


# ── 1. 语义表 ──────────────────────────────────────────────────────────────

def test_app_trigger_table():
    assert RX.APP_TRIGGER == {"👍": "approve", "✅": "approve", "❌": "reject", "❓": "explain",
                              "❤️": "emotion", "🎉": "emotion", "😂": "emotion"}
    # 会开一轮的正好是常用排那 7 个；网格里的都不触发
    assert set(RX.APP_TRIGGER) == set(R.COMMON)
    assert not set(RX.APP_TRIGGER) & set(R.MORE)
    assert len(R.ALLOWED) == len(set(R.ALLOWED)) == 103


def test_notice_wording():
    t = RX.notice([("👍", "approve")], "方案 B 的显存估算")
    assert t.startswith("[系统通知] 用户给你上一条回复（「方案 B 的显存估算」）加了 👍 反应。语义：认可 / 做得对 / 照办。")
    assert "不要回单字答案" in t
    assert "否决" in RX.notice([("❌", "reject")])
    assert "解释" in RX.notice([("❓", "explain")])
    assert "简短回应" in RX.notice([("❤️", "emotion")])
    assert "之前的一条回复" in RX.notice([("👍", "approve")], latest=False)
    both = RX.notice([("👍", "approve"), ("❤️", "emotion")], "x")
    assert "加了 👍 ❤️ 反应" in both and "👍 认可" in both and "❤️ 情绪" in both


def test_snippet():
    assert RX.snippet("a\n\n b  c") == "a b c"
    long = "字" * 100
    assert RX.snippet(long) == "字" * 60 + "…"


def test_feishu_uses_same_table_and_valid_types():
    # 跟 App 同一句语义
    assert RX.feishu_notice("THUMBSUP") == RX.notice([("👍", "approve")])
    assert RX.feishu_notice("CrossMark") == RX.notice([("❌", "reject")])
    assert "确认收到" in RX.feishu_notice("OK") and "展开分析" in RX.feishu_notice("THINKING")
    # 不认识的走通用模板
    assert "SMILE emoji 反应" in RX.feishu_notice("SMILE")
    # 飞书官方表情列表（emojis-introduce）里没有这几个代号，表里不该再有
    for bad in ("X", "QUESTION", "AGREE", "NO_GOOD"):
        assert bad not in RX.FEISHU_TRIGGER
    assert "_REACTION_TO_TEXT = {" not in open("closecrab/channels/feishu.py", encoding="utf-8").read()


# ── 2. App 点表情 → 开一轮 ──────────────────────────────────────────────────

def test_debouncer_merge_withdraw_and_grid():
    d = R.Debouncer(window=2.0)
    assert d.click("ccr-a", "👍", True, 0.0) is True
    assert d.click("ccr-a", "❤️", True, 1.0) is True
    assert d.due(2.5) == []                       # 窗口从最后一下算
    assert d.due(3.0) == [("ccr-a", ["👍", "❤️"])]
    assert d.due(9.0) == []                       # 取走即删
    d.click("ccr-b", "❌", True, 0.0)
    d.click("ccr-b", "❌", False, 0.5)            # 撤回 ⇒ 整条作废
    assert d.pending() == {}
    assert d.click("ccr-c", "🤔", True, 0.0) is False   # 网格里的不排队
    assert d.click("ccr-c", "👍", False, 0.0) is False  # 撤回不排队
    assert d.pending() == {}


def test_react_triggers_turn_with_notice(env, shadow):  # noqa: F811
    shadow.record("ccr-a", "bot", "voice", "方案 B 的显存估算是 92 GB，\n其中 KV cache 占 31 GB")
    assert _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "👍"})["ok"] is True
    assert env.handled == []                      # 窗口没到
    out = _flush(env)
    assert [i for i, _ in out] == ["ccr-a"]
    assert len(env.handled) == 1
    msg = env.handled[0]
    assert msg.content.splitlines()[0] == "[channel: text]"
    assert "[from: CloseCrab App · 表情回应]" in msg.content
    assert "[系统通知] 用户给你上一条回复（「方案 B 的显存估算是 92 GB， 其中 KV cache 占 31 GB」）加了 👍 反应" in msg.content
    assert msg.metadata["display_text"] == "👍（表情回应）"
    assert "app_line" not in msg.metadata         # 表情回应这一轮没有「用户消息」可回点


def test_withdraw_does_not_trigger(env, shadow):  # noqa: F811
    shadow.record("ccr-a", "bot", "voice", "回复")
    _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "❌"})
    _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "❌", "on": False})
    assert _flush(env) == [] and env.handled == []


def test_rapid_clicks_merge_into_one(env, shadow):  # noqa: F811
    shadow.record("ccr-a", "bot", "voice", "回复")
    for e in ("👍", "❤️", "🎉"):
        _rpc(env, {"v": 1, "id": "ccr-a", "emoji": e})
    _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "🎉", "on": False})
    _flush(env)
    assert len(env.handled) == 1
    assert "加了 👍 ❤️ 反应" in env.handled[0].content


def test_grid_emoji_only_recorded(env, shadow, room):  # noqa: F811
    shadow.record("ccr-a", "bot", "voice", "回复")
    assert _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "🔥"})["ok"] is True
    assert room.local_participant.data[-1][0] == "cc.line.react"   # 照样记、照样广播
    assert _flush(env) == [] and env.handled == []


def test_expanded_catalog_roundtrip(env, shadow, room):  # noqa: F811
    text = "开头" + "".join(R.ALLOWED) + "结尾"
    shadow.record("ccr-mixed", "bot", "voice", text)
    for e in R.MORE:
        assert RX.parse(f'<react emoji="{e}"/>').emoji == e
        req = {"id": "ccr-mixed", "emoji": e}
        assert _rpc(env, req)["ok"]
        assert e in shadow.get_line("ccr-mixed")["reactions"]
        assert _rpc(env, {**req, "on": False})["ok"]
        assert not shadow.get_line("ccr-mixed").get("reactions")
    assert shadow.since(0)["lines"][0]["text"] == text
    assert _flush(env) == [] and env.handled == []


def test_withdrawn_elsewhere_in_window(env, shadow):  # noqa: F811
    # 另一台设备在窗口里撤了（影子里已经没有）：发之前按影子再过一遍
    shadow.record("ccr-a", "bot", "voice", "回复")
    _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "👍"})
    shadow.set_reaction("ccr-a", "👍", False)
    assert _flush(env) == []


def test_older_reply_says_earlier(env, shadow):  # noqa: F811
    import itertools
    import time
    ticks = itertools.count(int(time.time()))
    shadow._clock = lambda: float(next(ticks))    # 两行别落在同一毫秒
    shadow.record("ccr-a", "bot", "voice", "老回复")
    shadow.record("ccr-b", "bot", "voice", "新回复")
    _rpc(env, {"v": 1, "id": "ccr-a", "emoji": "❓"})
    _flush(env)
    assert "用户给你之前的一条回复（「老回复」）加了 ❓ 反应" in env.handled[0].content
    assert shadow.is_latest_bot("ccr-b") and not shadow.is_latest_bot("ccr-a")


# ── 3. `<react/>` 标签 ─────────────────────────────────────────────────────

def test_tag_parse_and_strip():
    t = RX.parse('你真棒，谢谢！<react emoji="❤️"/>')
    assert t.text == "你真棒，谢谢！" and t.emoji == "❤️"
    t = RX.parse("<react emoji='❤'></react>好\n\n\n\n<react emoji=\"👍\"/>的")
    assert t.emoji == "❤️" and t.raw == ["❤", "👍"]           # 只认第一个合法的
    assert t.text == "好\n\n的"
    t = RX.parse('<react emoji="💩"/><react emoji="👍">ok')       # 第一个不合法 ⇒ 取下一个
    assert t.emoji == "👍" and t.text == "ok"
    t = RX.parse('收到 <react emoji="💩"/>')
    assert t.emoji is None and t.text == "收到"
    assert RX.parse("<react>x</react>").text == "x"
    plain = "react 这个词不算标签\n\n\n照原样"
    assert RX.parse(plain).text == plain and RX.parse(plain).emoji is None
    assert RX.strip('a<react emoji="👍"/>') == "a"


def test_botcore_dispatch_react_strips_and_calls_channels():
    from closecrab.core.bot import BotCore
    got = []

    class Ch:
        def __init__(self, name):
            self.name = name

        async def react_to_user(self, msg, emoji):
            got.append((self.name, emoji, msg.metadata.get("app_line")))
            return True

    core = BotCore.__new__(BotCore)
    core._channels = [Ch("feishu"), Ch("livekit"), object()]
    msg = UnifiedMessage(channel_type="feishu", user_id="u", content="x", reply=None, metadata={"app_line": "cca-1"})

    async def go():
        out = core.dispatch_react('好的 <react emoji="👍"/>', msg)
        await asyncio.sleep(0)
        return out
    assert _run(go()) == "好的"
    assert got == [("feishu", "👍", "cca-1"), ("livekit", "👍", "cca-1")]
    got.clear()
    assert core.dispatch_react("没有标签", msg) == "没有标签" and got == []
    assert core.dispatch_react('x<react emoji="💩"/>', msg) == "x" and got == []


def test_all_exits_strip_tag():
    from closecrab.voice.livekit_io import strip_voice_summary_and_file
    assert strip_voice_summary_and_file('念这句<react emoji="❤️"/>') == "念这句"
    src = open("closecrab/core/bot.py", encoding="utf-8").read()
    assert "result = self.dispatch_react(result, msg)" in src           # 主出口
    assert "text = _strip_react(text)" in src                           # 后台回复
    assert src.count("_strip_react(_strip_send_file(") == 2             # 语音开场白两处


# ── 4. 挂到正确的用户消息 ──────────────────────────────────────────────────

def _mk(meta):
    return UnifiedMessage(channel_type="livekit", user_id="u", content="x", reply=None, metadata=meta)


def test_livekit_react_to_user_marks_shadow_and_publishes(env, shadow, room):  # noqa: F811
    shadow.record("cca-S1", "user", "app", "你真棒，这个方案很好")
    ok = _run(env.lk.react_to_user(_mk({"app_line": "cca-S1"}), "❤️"))
    assert ok is True
    assert set(shadow.get_line("cca-S1")["reactions"]) == {"❤️"}
    topic, body, dest = room.local_participant.data[-1]
    assert topic == "cc.line.react" and body["id"] == "cca-S1" and body["by"] == "bot"
    assert body["hint"] == "你真棒，这个方案很好" and set(body["reactions"]) == {"❤️"}
    assert sorted(dest) == sorted([GOOD, OTHER_APP])
    # 没有 app_line、或那行是 bot 行 ⇒ 不挂
    assert _run(env.lk.react_to_user(_mk({}), "❤️")) is False
    shadow.record("ccr-x", "bot", "voice", "回复")
    assert _run(env.lk.react_to_user(_mk({"app_line": "ccr-x"}), "❤️")) is False
    assert "reactions" not in shadow.get_line("ccr-x")


def test_hint_is_capped():
    body = json.loads(R.line_payload("cca-1", {"👍": 1.0}, by_bot=True, hint="字" * 100))
    assert body["hint"] == "字" * R.HINT_CHARS
    assert "by" not in json.loads(R.line_payload("ccr-1", {"👍": 1.0}))   # App 点的那条不变


def test_app_line_on_typed_message(env, shadow):  # noqa: F811
    assert _run(env.lk._deliver_chat(TextReader("你真棒", sid="TS_abc"), GOOD)) is True
    env.wait(lambda: env.handled)
    assert env.handled[0].metadata["app_line"] == "cca-TS_abc"
    assert shadow.get_line("cca-TS_abc")["side"] == "user"


def test_app_line_on_voice(env, shadow, tmp_path):  # noqa: F811
    p = tmp_path / "v.m4a"
    p.write_bytes(b"\0" * 2000)
    fut = asyncio.run_coroutine_threadsafe(env.lk._voice_to_bot(str(p), clip_id="CLIP1"), env.loop)
    assert fut.result(10) is True
    assert env.handled[0].metadata["app_line"] == "ccv-CLIP1"


def test_app_line_through_feishu_host_turn(room, shadow):  # noqa: F811
    env = Env()     # 飞书是主通道：App 那条由飞书接
    try:
        assert _run(env.lk._deliver_chat(TextReader("这样做很好", sid="TS_f"), GOOD)) is True
        env.wait(lambda: env.feishu.calls)
        assert env.feishu.app_lines == ["cca-TS_f"]
    finally:
        env.close()


def test_feishu_injected_app_line_lands_in_metadata():
    src = open("closecrab/channels/feishu.py", encoding="utf-8").read()
    assert 'self._injected_app_lines[synthetic_id] = app_line' in src
    assert 'metadata["message_id"] = str(message_id or "")' in src
    assert 'app_line=str(msg.metadata.get("app_line") or "")' in src


def test_feishu_react_to_user_only_real_messages():
    from closecrab.channels.feishu import FeishuChannel
    ch = FeishuChannel.__new__(FeishuChannel)
    added = []

    async def _add(mid, etype):
        added.append((mid, etype))
        return "rid"
    ch._async_add_reaction = _add

    def m(mid):
        return UnifiedMessage(channel_type="feishu", user_id="u", content="", reply=None, metadata={"message_id": mid})
    assert _run(ch.react_to_user(m("om_abc123"), "❤️")) is True
    assert added == [("om_abc123", "HEART")]
    for mid in ("closecrab-app-1734", "om_abc:reaction:THUMBSUP:1", ""):    # 注入的 / reaction 合成的 / 没有
        assert _run(ch.react_to_user(m(mid), "❤️")) is False
    assert _run(ch.react_to_user(m("om_abc"), "unknown")) is False
    assert len(added) == 1
    # https://open.feishu.cn/document/server-docs/im-v1/message-reaction/emojis-introduce
    official = set("""
        ANGRY APPLAUSE BEER BLUSH BOMB Basketball BeamingFace BubbleTea CAKE CHUCKLE
        CRY CheckMark ClownFace Coffee ColdSweat CrossMark DIZZY DROOL DROWSY DULL
        EMBARRASSED EatingFood FACEPALM FINGERHEART FIREWORKS FISTBUMP FROWN Fire GIFT GLANCE
        GeneralMoonRest GeneralSun HAUGHTY HEART HEARTBROKEN HIGHFIVE HUG HUSKY Hundred INNOCENTSMILE
        JOYFUL KISS LAUGH LGTM LIPS LOL LOOKDOWN LOVE Lemon MONEY
        MUSCLE MeMeMe Music No OBSESSED OK OneSecond PARTY PETRIFIED PRAISE
        PROUD PUKE Partying REDPACKET ROSE SCOWL SHAKE SHHH SHOCKED SICK
        SILENT SKULL SLEEP SMART SMILE SMOOCH SOB SPEECHLESS SWEAT SaluteFace
        Shrug Soccer TERROR THANKS THINKING THUMBSUP TONGUE TRICK ThumbsDown Trophy
        WAVE WHAT WINK WITTY WOW WRONGED XBLUSH YAWN YEAH Yes
    """.split())
    assert set(RX.FEISHU_TYPE) == set(R.ALLOWED)
    assert set(RX.FEISHU_TYPE.values()) <= official
    for e, name in zip("😏😎🤦🤭🍉🐶", ("WITTY", "PROUD", "FACEPALM", "CHUCKLE", "EatingFood", "HUSKY")):
        assert RX.parse(f'<react emoji="{e}"/>').emoji == e
        assert _run(ch.react_to_user(m("om_abc"), e)) is True
        assert added[-1] == ("om_abc", name)
    assert {t for t in RX.FEISHU_TRIGGER} <= official


def test_feishu_mirror_line_gets_app_line(env, shadow):  # noqa: F811
    msg = UnifiedMessage(channel_type="feishu", user_id="u", content="x", reply=None,
                         metadata={"display_text": "干得漂亮", "source": "feishu"})
    _run(env.lk.show_user_message("u", msg))
    seg = msg.metadata["app_line"]
    assert seg.startswith("ccu-") and shadow.get_line(seg)["side"] == "user"


def test_discord_react_to_user():
    from closecrab.channels.discord import DiscordChannel
    ch = DiscordChannel.__new__(DiscordChannel)
    got = []

    class M:
        async def add_reaction(self, e):
            got.append(e)
    msg = UnifiedMessage(channel_type="discord", user_id="u", content="", reply=None,
                         metadata={"discord_message": M()})
    assert _run(ch.react_to_user(msg, "👍")) is True and got == ["👍"]
    assert _run(ch.react_to_user(UnifiedMessage(channel_type="discord", user_id="u", content="", reply=None,
                                                metadata={}), "👍")) is False


# ── 5. prompt ＋ 契约表 ────────────────────────────────────────────────────

def test_system_prompt_section():
    import inspect
    from closecrab import main as M
    src = inspect.getsource(M.build_system_prompt)
    assert "## `<react/>` 给用户的消息点表情" in src and 'if channel_type != "web":' in src
    # prompt 里列的表情都在白名单里
    line = next(seg for seg in src.split("可用: ")[1:2])
    listed = line.split("。")[0].split()
    assert listed and all(R.canonical(e) for e in listed), listed


def test_contract_doc():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    for s in ('"by":"bot"', '"hint"', "<react emoji=", "DEBOUNCE_SEC", "`core/reactions.py`", "👍 ✅ ❤️ 😂 🎉 ❓ ❌"):
        assert s in doc, s
