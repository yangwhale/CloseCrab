#!/usr/bin/env python3
"""App 的文字消息（LiveKit `lk.chat`）→ bot 自己的对话（`channels/app/` 的 `_deliver_chat`）。

2026-10-05 分工：文字交给 bot（bunny / jarvis），语音照旧走语音助手。
app 的 `session.send(text:)`（聊天框和锁屏快捷回复都走它）发的是 `lk.chat` 文本流；
bot 进程里以 `<bot>-speaker` 进房的那条连接收下（`livekit/room.py`），LiveKit 通道过滤后交给 BotCore。
2026-12-09 解耦第 2 步：不再经 main.py 的桥直接注入飞书；BotCore 先让飞书回显，再交给飞书
照它自己的私聊流程跑（`inject_synthetic_text`，参数跟原来一字不差）。

要钉住的：
  1. 只收 token 服务给人签的 identity（`voice_assistant_user_<uuid>`）；
     bot 的嘴 `*-speaker`、语音助手 `agent-*`、别的 bot、近似但不精确的都丢
  2. 去空白；空的丢；> 2000 字丢（不截断）；恰好 2000 收
  3. 按 stream id 去重（10 分钟），被拒的不占 id，投递失败把 id 还回去
  4. 注入参数：open_id / chat_id 原样、content 四行格式、source="closecrab-app"、voice=False
  5. 主通道没就绪 ⇒ 丢弃并 warning；飞书接不了（主人没私聊过）⇒ BotCore 自己跑、回复回 App
  6. 处理器注册在 `lk.chat` 上（挂在 `livekit/room.py` 那条连接上，跟播放 RPC 同一处）；main.py 挂了通道；
     inject_synthetic_text 带 source 参数，默认空串（Zello 2027-01-02 归档）

跑法：`python3 -m pytest -q test_app_chat.py` 或 `python3 test_app_chat.py`。
不起 LiveKit、不连飞书：见 `_livekit_harness.py`。
"""
from _src import source_of  # noqa: E402
import asyncio
import logging
import re
import sys
import time

sys.path.insert(0, ".")
from closecrab.channels.app import protocol as LP, publish as LPub  # noqa: E402
from closecrab.livekit import identity as lk_identity  # noqa: E402
from closecrab.livekit import room as lk_room  # noqa: E402
from _livekit_harness import GOOD, Env, FakeFeishu, TextReader  # noqa: E402


def deliver(env, text, sender=GOOD, sid=None):
    r = TextReader(text, sid)
    ok = asyncio.run(env.lk._deliver_chat(r, sender))
    return ok, r


# ── 1. 发送方 ──────────────────────────────────────────────────────────

def test_sender_identity_exact_match():
    assert lk_identity.is_app_identity(GOOD)
    assert LPub.is_app_identity is lk_identity.is_app_identity          # 同一条规则（回复音频挑接收方也用它）
    for bad in [
        "bunny-speaker", "jarvis-speaker",                     # bot 自己的嘴
        "agent-AJ_x8Kd2", "agent-" + GOOD,                     # 语音助手
        "jarvis", "tommy-voice",                               # 别的 bot
        "voice_assistant_user_1234",                           # 上游旧格式（随机 4 位数）
        GOOD.upper(), GOOD + "-speaker", " " + GOOD, GOOD + "\n",
        "voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950",  # 少一位
        "", None, 123,
    ]:
        assert not lk_identity.is_app_identity(bad), bad


def test_identity_rule_matches_token_service():
    """跟 token 服务那行对齐：前端改了 identity 规则，这条该先红。"""
    src = open("infra/livekit/frontend/app/api/token/route.ts", encoding="utf-8").read()
    assert "`voice_assistant_user_${crypto.randomUUID()}`" in src


def test_non_app_senders_dropped_but_stream_drained():
    env = Env()
    try:
        for s in ["bunny-speaker", "agent-AJ_abc", "jarvis", ""]:
            ok, r = deliver(env, "好", sender=s)
            assert ok is False and r.read, s       # 也要读完，别让 SDK 的 reader 挂着
        time.sleep(0.05)
        assert env.feishu.calls == [] and env.feishu.sent == []
    finally:
        env.close()


# ── 2. 文本 ────────────────────────────────────────────────────────────

def test_text_strip_and_length():
    env = Env()
    try:
        for t in ["", "   \n\t ", "x" * 2001, "  " + "x" * 2001 + "  "]:
            assert deliver(env, t)[0] is False, len(t)
        assert env.feishu.calls == []
        assert deliver(env, "x" * 2000)[0] is True                  # 边界：恰好 2000 收
        assert deliver(env, "  " + "y" * 2000 + "\n")[0] is True    # 去空白后算
        assert env.wait(lambda: len(env.feishu.calls) >= 2)
        assert env.feishu.calls[1][2].endswith("\n" + "y" * 2000)
    finally:
        env.close()


# ── 3. 去重 ────────────────────────────────────────────────────────────

def test_stream_id_dedup():
    env = Env()
    try:
        assert deliver(env, "没问题，请继续", sid="S1")[0] is True
        assert deliver(env, "没问题，请继续", sid="S1")[0] is False
        assert deliver(env, "没问题，请继续", sid="S2")[0] is True   # 同一句话、不同的流 ⇒ 照收
        assert env.wait(lambda: len(env.feishu.calls) >= 2)
        time.sleep(0.05)
        assert len(env.feishu.calls) == 2
    finally:
        env.close()


def test_seen_ids_ttl_boundaries():
    g = LP._SeenIds(ttl=600)
    assert g.admit("a", 1000.0)
    assert not g.admit("a", 1599.9)
    assert g.admit("a", 1600.0)        # 到点 ⇒ 过期，可再用
    assert g.admit("b", 5000.0)
    assert g.admit("b", 10.0)          # 时钟往回 ⇒ 旧记录作废
    assert LP._CHAT_DEDUP_TTL == 600.0


def test_rejected_does_not_burn_stream_id():
    env = Env()
    try:
        assert deliver(env, "", sid="K")[0] is False
        assert deliver(env, "好", sender="bunny-speaker", sid="K")[0] is False
        assert deliver(env, "好", sid="K")[0] is True
        assert env.wait(lambda: env.feishu.calls)
    finally:
        env.close()


def test_delivery_failure_returns_stream_id():
    env = Env()
    env.close()                                   # BotCore 的 loop 已关 ⇒ 投递失败
    assert deliver(env, "好", sid="F")[0] is False
    assert env.lk._chat_seen is None or "F" not in env.lk._chat_seen._seen
    env2 = Env()
    try:
        env2.lk._chat_seen = env.lk._chat_seen
        assert deliver(env2, "好", sid="F")[0] is True
        assert env2.wait(lambda: env2.feishu.calls)
    finally:
        env2.close()


# ── 4. 注入参数（飞书接这一轮：跟原来 voice/livekit_out.py 注入的一字不差） ───────────

def test_inject_arguments_and_content():
    env = Env(feishu=FakeFeishu(open_id="ou_owner_1", chat_id="oc_dm_2"))
    try:
        assert deliver(env, "  按照你的想法来 \n")[0] is True
        assert env.wait(lambda: env.feishu.calls)
        open_id, chat_id, content, source, voice = env.feishu.calls[0]
        assert (open_id, chat_id, source, voice) == ("ou_owner_1", "oc_dm_2", "closecrab-app", False)
        lines = content.split("\n")
        assert lines[0] == "[channel: text]"
        assert re.fullmatch(r"\[当前时间: \d{4}-\d{2}-\d{2} \d{2}:\d{2} HKT\]", lines[1]), lines[1]
        assert lines[2] == "[from: CloseCrab App]"
        assert lines[3:] == ["按照你的想法来"]
        assert env.handled == []                  # 飞书接了，BotCore 不另跑一遍
    finally:
        env.close()


def test_multiline_text_kept():
    env = Env()
    try:
        assert deliver(env, "第一行\n第二行")[0] is True
        assert env.wait(lambda: env.feishu.calls)
        assert env.feishu.calls[0][2].endswith("[from: CloseCrab App]\n第一行\n第二行")
    finally:
        env.close()


def test_content_pure():
    assert LP._chat_content("先别", "2026-10-05 21:30 HKT") == (
        "[channel: text]\n[当前时间: 2026-10-05 21:30 HKT]\n[from: CloseCrab App]\n先别")


# ── 5. 主通道没就绪 / 飞书接不了 ─────────────────────────────────────────

def test_core_not_ready_dropped_with_warning(caplog):
    env = Env()
    real_loop = env.core._loop
    env.core._loop = None
    try:
        with caplog.at_level(logging.WARNING, logger="closecrab.channels.livekit"):
            assert deliver(env, "好", sid="Q")[0] is False
        assert any("还没就绪" in r.getMessage() for r in caplog.records)
        # 没占 id：就绪之后同一条流能进来
        env.core._loop = real_loop
        assert deliver(env, "好", sid="Q")[0] is True
    finally:
        env.close()


def test_feishu_without_owner_chat_falls_back_to_botcore():
    """主人还没跟 bot 私聊过：原来整条丢掉；现在 BotCore 自己跑、回复回到 App，会话仍是主人那个。"""
    env = Env(feishu=FakeFeishu(open_id="ou_owner", chat_id=""))
    try:
        assert deliver(env, "在吗")[0] is True
        assert env.wait(lambda: env.replies)
        assert env.feishu.calls == [] and env.feishu.sent == []
        assert env.handled[0].user_id == "ou_owner"
        assert env.replies == [env.reply_text]
    finally:
        env.close()


# ── 6. 接线 ────────────────────────────────────────────────────────────

class _FakeRoom:
    def __init__(self):
        self.text, self.byte = {}, {}

    def register_text_stream_handler(self, topic, fn):
        if topic in self.text:
            raise ValueError("already set")
        self.text[topic] = fn

    def register_byte_stream_handler(self, topic, fn):
        if topic in self.byte:
            raise ValueError("already set")
        self.byte[topic] = fn


def test_registered_on_lk_chat_via_livekit_room():
    env = Env()
    try:
        saved = list(lk_room._room_handlers)
        lk_room._room_handlers.clear()
        env.lk.attach()
        env.lk.attach()                                  # 挂两次也只算一个
        assert lk_room._room_handlers == [env.lk._register]
        room = _FakeRoom()
        lk_room._run_room_handlers(room)
        assert room.text == {"lk.chat": env.lk._on_chat_stream}
        lk_room._run_room_handlers(room)                       # 重连到同一个 room：重复注册不抛出来
        asyncio.run(env.lk.stop())
        assert lk_room._room_handlers == []
        lk_room._room_handlers[:] = saved
    finally:
        env.close()
    # App 的 RPC（第 9 批 9d 起经房间插件注册）在通道的 handler 之前：插件 attach 先跑，再跑 `_room_handlers`。
    src = source_of("closecrab.livekit.room")
    assert '    _run_plugins("attach", room)\n' in src and "    _run_room_handlers(room)\n" in src
    assert src.index('    _run_plugins("attach", room)\n') < src.index("    _run_room_handlers(room)\n")
    assert "playback_rpc._register_playback_rpc(room)" in source_of("closecrab.app.wiring")
    # 房间连接只有 livekit.room 一条：通道里不许自己 connect
    lsrc = source_of("closecrab.channels.app")
    assert "rtc.Room(" not in lsrc and ".connect(" not in lsrc


def test_on_chat_stream_spawns_reader_task():
    env = Env()

    async def run():
        r = TextReader("好")
        env.lk._on_chat_stream(r, GOOD)
        assert len(env.lk._tasks) == 1
        await asyncio.gather(*list(env.lk._tasks))
        return r

    try:
        r = asyncio.run(run())
        assert r.read and env.wait(lambda: env.feishu.calls)
    finally:
        env.close()


def test_main_wires_livekit_channel():
    src = source_of("closecrab.main")
    assert "set_chat_bridge" not in src and "_feishu_chat_target" not in src
    assert "from .channels.app import AppChannel" in src
    assert "core.attach_channel(_lk_channel)" in src and "_lk_channel.attach()" in src
    # 要在语音 client 连房间之前挂好
    assert src.index("_lk_channel.attach()") < src.index("init_client(bot_name")
    # 不再借飞书：通道代码里不 import 飞书
    lsrc = source_of("closecrab.channels.app")
    assert "feishu" not in re.sub(r'""".*?"""|#[^\n]*', "", lsrc, flags=re.S).lower()


def test_session_owner_logic():
    """主人取 allowed 第一个、否则最近活跃；chat_id 现取（跟原来 main.py 那个 resolver 一样）。"""
    f = FakeFeishu(open_id="ou_owner", chat_id="")
    assert f.session_owner() == "ou_owner" and f._owner_chat("ou_owner") == ""
    f._user_chats["ou_owner"] = "oc_dm"
    assert f._owner_chat("ou_owner") == "oc_dm"          # 之后出现了 ⇒ 现取得到
    f2 = FakeFeishu(open_id="", chat_id="")
    f2._user_chats.update({"ou_a": "oc_a", "ou_b": "oc_b"})
    assert f2.session_owner() == "ou_b"                  # 没 allowed ⇒ 最近活跃


def test_inject_synthetic_text_has_source_param():
    src = source_of("closecrab.channels.host")
    m = re.search(r"async def inject_synthetic_text\(self, open_id: str, chat_id: str, text: str,\s*"
                  r"source: str = \"\", voice: bool = False(?:, app_line: str = \"\")?\):", src)
    assert m, "inject_synthetic_text 要带 source 参数，默认空串"
    body = src[m.end():m.end() + 2500]
    assert 'synthetic_id = f"{source or \'injected\'}-' in body
    assert "Zello inject" not in body


def test_contract_doc():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`lk.chat`" in doc


# ── 回显（Chris 2026-10-06：飞书里看不见自己在 App 里回了啥）──────────────

def test_echo_to_feishu_before_inject():
    env = Env()
    try:
        ok, _ = deliver(env, "没问题，请继续")
        assert ok and env.wait(lambda: env.feishu.calls)
        assert env.feishu.sent == [("oc_p2p", "📱 CloseCrab：没问题，请继续")]
        assert env.feishu.order == ["send", "inject"]       # 先回显再处理，聊天记录里顺序对
    finally:
        env.close()


def test_echo_failure_does_not_block_inject():
    env = Env(feishu=FakeFeishu(echo_fails=True))
    try:
        ok, _ = deliver(env, "按照你的想法来")
        assert ok and env.wait(lambda: env.feishu.calls)
        assert env.feishu.calls[0][3] == "closecrab-app"
    finally:
        env.close()


def test_rejected_message_not_echoed():
    env = Env()
    try:
        ok, _ = deliver(env, "冒充", sender="bunny-speaker")
        assert not ok
        time.sleep(0.1)
        assert env.feishu.sent == [] and env.feishu.calls == []
    finally:
        env.close()


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main(["-q", __file__]))
