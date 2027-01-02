#!/usr/bin/env python3
"""App 与飞书解耦（设计文档 app-feishu-decouple-20261209，第 2、3 步）：LiveKit 通道 + BotCore 同步。

要钉住的：
  1. App 文字 / 语音进来，走**真的**飞书整条处理路径（inject → _handle_message_async），
     BotCore.handle_message 收到的 content、user、channel 跟改动前**逐字一样**
     （下面的期望值是用改动前那版代码 da98646 跑同一套假环境抓出来的）；飞书收到回显
  2. 一个会话挂多个通道：用户消息同步给其他通道显示；有通道接这一轮就交给它，否则 BotCore 自己跑、
     回复回到来源通道
  3. 主通道不是飞书（Discord / 钉钉 / 网页）时 App 消息照样进 BotCore，会话用 App 自己的 key，不崩
  4. session_key：主通道答得上主人就用主人，答不上用 APP_SESSION_KEY

跑法：`python3 -m pytest -q test_livekit_channel.py` 或 `python3 test_livekit_channel.py`。
"""
import asyncio
import os
import re
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, ".")
os.environ.pop("STT_AB_DEBUG", None)

from closecrab.channels import host as F  # noqa: E402
from closecrab.channels.app import channel as LC, publish as LPub, voice_in as LV  # noqa: E402
from closecrab.channels.base import Channel  # noqa: E402
from closecrab.core.auth import Auth  # noqa: E402
from closecrab.bot.botcore import BotCore  # noqa: E402
from closecrab.core.session import SessionManager  # noqa: E402
from closecrab.core.types import UnifiedMessage  # noqa: E402
from _livekit_harness import (GOOD, ByteReader, Env, FakeSTT, FakeVoiceClient, TextReader,  # noqa: E402
                              install_voice_client)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_archive(monkeypatch):
    """别往真语料目录里写（用 monkeypatch，别在 import 时改模块，会漏到同一进程里的别的测试文件）。"""
    monkeypatch.setattr(LV, "_archive_app_voice", lambda p, root=None, keep=None: None)
    monkeypatch.setattr(LV, "archive_voice_corpus", lambda p: None)

OWNER, CHAT = "ou_owner", "oc_dm"
REPLY = "[casually] 好的。\n\n<voice-summary>[happily] 搞定</voice-summary>"
_T = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} HKT"


def _norm(s: str) -> str:
    return re.sub(_T, "<T>", s)


# ── 真的飞书处理路径（网络出口换成记账） ─────────────────────────────────

class PipelineFeishu(F.HostChannel):
    """真 __init__（不读 Firestore）＋ 真 inject_synthetic_text / _handle_message_async。"""

    def __init__(self, core, loop, voice_mode=False):
        self.out_sent, self.out_spoken = [], []
        orig = F.HostChannel._load_voice_mode_users
        F.HostChannel._load_voice_mode_users = lambda self: ({OWNER} if voice_mode else set())
        try:
            super().__init__(app_id="a", app_secret="b", core=core, allowed_open_ids={OWNER},
                             state_dir=tempfile.mkdtemp(), stt_engine=FakeSTT())
        finally:
            F.HostChannel._load_voice_mode_users = orig
        self._user_chats = {OWNER: CHAT}
        self._ready, self._bot_open_id, self._loop = True, "ou_bot", loop

    async def send_message(self, target, text): self.out_sent.append((target, text))
    async def _async_send_text(self, chat_id, text): self.out_sent.append((chat_id, text))
    async def _async_send_card_with_id(self, chat_id, card, id_type=""): return "card_1"
    async def _async_update_card(self, mid, card): return True
    async def _async_add_reaction(self, mid, e): return None
    def _save_user_chats(self): pass
    async def _close_ask_card(self, uk, c): pass
    async def _send_ask_options_card(self, c, u): pass
    async def _check_self_restart(self, u, c): pass
    async def _send_voice_summary(self, chat_id, text): self.out_spoken.append(text)


class Pipeline:
    def __init__(self, voice_mode=False):
        self.loop = asyncio.new_event_loop()
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()
        self.core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
        self.handled = []

        async def _capture(msg):
            self.handled.append(msg)
            return REPLY
        self.core.handle_message = _capture
        self.feishu = PipelineFeishu(self.core, self.loop, voice_mode=voice_mode)
        asyncio.run_coroutine_threadsafe(self.core.on_channel_ready(self.feishu), self.loop).result(2)
        self.lk = LC.AppChannel(self.core, stt=FakeSTT(text="帮我看下天气"))
        self.core.attach_channel(self.lk)
        self.vc = FakeVoiceClient()
        self._restore_vc = install_voice_client(self.vc)

    def wait(self, pred, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def close(self):
        self._restore_vc()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(timeout=2)
        self.loop.close()


def test_app_text_through_real_feishu_pipeline_is_byte_identical():
    p = Pipeline()
    try:
        assert asyncio.run(p.lk._deliver_chat(TextReader("  按照你的想法来 ", "S1"), GOOD)) is True
        assert p.wait(lambda: p.handled and p.vc.said)
        m = p.handled[0]
        assert (m.user_id, m.channel_type) == (OWNER, "feishu")
        # 改动前（da98646）抓到的原样 —— 头叠两层是原来就这样（飞书外层 + App 那几行），worker 依赖它
        assert _norm(m.content) == ("[channel: text]\n[当前时间: <T>]\n[from: 飞书私聊]\n"
                                    "[channel: text]\n[当前时间: <T>]\n[from: CloseCrab App]\n按照你的想法来")
        assert p.feishu.out_sent[0] == (CHAT, "📱 CloseCrab：按照你的想法来")       # 回显在最前
        assert (CHAT, "[casually] 好的。\n\n> 🔊 搞定") in p.feishu.out_sent         # 回复卡片那段
        # 念的那段跟改动前一样：文字模式念 <voice-summary>（第 3 步起由 BotCore 调 Voice Client）
        assert [t for t, _ in p.vc.said] == ["[happily] 搞定"] and p.feishu.out_spoken == []
    finally:
        p.close()


def test_app_text_in_owner_voice_mode_is_byte_identical():
    p = Pipeline(voice_mode=True)
    try:
        assert asyncio.run(p.lk._deliver_chat(TextReader("按照你的想法来", "S1"), GOOD)) is True
        assert p.wait(lambda: p.handled)
        assert _norm(p.handled[0].content) == (
            "[channel: voice]\n[当前时间: <T>]\n[from: 飞书私聊]\n"
            "[channel: text]\n[当前时间: <T>]\n[from: CloseCrab App]\n按照你的想法来")
    finally:
        p.close()


def test_app_voice_through_real_feishu_pipeline_is_byte_identical():
    p = Pipeline()
    try:
        assert asyncio.run(p.lk._deliver_voice(ByteReader(b"\x00" * 2000, sid="V1"), GOOD)) is True
        assert p.wait(lambda: p.handled and (CHAT, "📱🎤 CloseCrab 语音：帮我看下天气") in p.feishu.out_sent)
        m = p.handled[0]
        assert (m.user_id, m.channel_type) == (OWNER, "feishu")
        assert _norm(m.content) == ("[from: 飞书私聊]\n[channel: voice]\n[当前时间: <T>]\n"
                                    "[from: CloseCrab App · 按住说话]\n帮我看下天气")
        # 语音模式整段念（含卡片上那段 `> 🔊 …`，漏标签的段落补 [casually]）—— 跟改动前一样
        assert p.wait(lambda: p.vc.said)
        assert [t for t, _ in p.vc.said] == ["[casually] 好的。\n\n[casually] > 🔊 搞定"]
        assert m.metadata["speech"] == "voice"
    finally:
        p.close()


# ── 会话挂多个通道 ─────────────────────────────────────────────────────

class RecChannel(Channel):
    """记账用的通道：能显示、能提示，可以选择接不接这一轮。"""

    def __init__(self, owner="", hosts=False):
        self.owner, self.hosts = owner, hosts
        self.shown, self.notices, self.hosted = [], [], []

    async def start(self): pass
    async def stop(self): pass
    async def send_message(self, target, text): pass
    async def send_to_user(self, user_key, text): pass

    def session_owner(self):
        return self.owner

    async def show_user_message(self, user_key, msg):
        self.shown.append((user_key, msg.metadata.get("display_text")))

    async def show_notice(self, user_key, text):
        self.notices.append((user_key, text))

    async def host_turn(self, msg):
        if self.hosts:
            self.hosted.append(msg)
        return self.hosts


def _core():
    core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
    core.handled = []

    async def _h(msg):
        core.handled.append(msg)
        return "回复"
    core.handle_message = _h
    return core


def _msg(core, replies, text="你好", voice=False):
    async def _reply(t):
        replies.append(t)
    return UnifiedMessage(channel_type="livekit", user_id=core.session_key(), content=f"[x]\n{text}",
                          reply=_reply, metadata={"display_text": text, "voice": voice, "source": "closecrab-app"})


def test_user_message_shown_on_other_channels_not_source():
    async def run():
        core = _core()
        a, b, src = RecChannel(owner="ou_x"), RecChannel(), RecChannel()
        await core.on_channel_ready(a)
        core.attach_channel(b)
        core.attach_channel(src)
        replies = []
        await core.submit_from_channel(_msg(core, replies), src)
        return a, b, src, core, replies
    a, b, src, core, replies = asyncio.run(run())
    assert a.shown == [("ou_x", "你好")] and b.shown == [("ou_x", "你好")] and src.shown == []
    # 没人接 ⇒ BotCore 自己跑，回复回到来源通道
    assert [m.content for m in core.handled] == ["[x]\n你好"] and replies == ["回复"]


def test_host_takes_the_turn_and_botcore_does_not_rerun():
    async def run():
        core = _core()
        host, src = RecChannel(owner="ou_x", hosts=True), RecChannel()
        await core.on_channel_ready(host)
        core.attach_channel(src)
        replies = []
        await core.submit_from_channel(_msg(core, replies), src)
        return host, core, replies
    host, core, replies = asyncio.run(run())
    assert len(host.hosted) == 1 and core.handled == [] and replies == []


def test_show_failure_does_not_block_turn():
    class Broken(RecChannel):
        async def show_user_message(self, user_key, msg):
            raise RuntimeError("飞书挂了")

    async def run():
        core = _core()
        a, src = Broken(), RecChannel()
        await core.on_channel_ready(a)
        core.attach_channel(src)
        replies = []
        await core.submit_from_channel(_msg(core, replies), src)
        return core, replies
    core, replies = asyncio.run(run())
    assert len(core.handled) == 1 and replies == ["回复"]


def test_voice_echo_does_not_block_turn():
    """按住说话：回显放后台，不挡处理（飞书发消息 ~0.85 s）。"""
    order = []

    class Slow(RecChannel):
        async def show_user_message(self, user_key, msg):
            await asyncio.sleep(0.05)
            order.append("shown")

        async def host_turn(self, msg):
            order.append("turn")
            return True

    async def run():
        core = _core()
        a, src = Slow(), RecChannel()
        await core.on_channel_ready(a)
        core.attach_channel(src)
        await core.submit_from_channel(_msg(core, [], voice=True), src)
        await asyncio.sleep(0.1)
    asyncio.run(run())
    assert order == ["turn", "shown"]


def test_notice_goes_to_other_channels():
    async def run():
        core = _core()
        a, src = RecChannel(), RecChannel()
        await core.on_channel_ready(a)
        core.attach_channel(src)
        await core.notify_session("k", "⚠️ 出事了", src)
        return a, src
    a, src = asyncio.run(run())
    assert a.notices == [("k", "⚠️ 出事了")] and src.notices == []


def test_session_key_owner_else_app_key():
    async def run():
        core = _core()
        await core.on_channel_ready(RecChannel(owner=""))
        k1 = core.session_key()
        core.attach_channel(RecChannel(owner="ou_owner"))
        return k1, core.session_key()
    k1, k2 = asyncio.run(run())
    assert k1 == BotCore.APP_SESSION_KEY == "closecrab-app"
    assert k2 == "ou_owner"


def test_on_channel_ready_records_loop_and_primary_first():
    async def run():
        core = _core()
        side = RecChannel()
        core.attach_channel(side)              # 副通道可能先挂（main.py 里在 channel.run 之前）
        prim = RecChannel()
        await core.on_channel_ready(prim)
        return core, prim, side, asyncio.get_running_loop()
    core, prim, side, loop = asyncio.run(run())
    assert core._channels == [prim, side] and core.loop is loop


# ── 主通道不是飞书：App 照样能用 ───────────────────────────────────────

def test_non_feishu_primary_app_text_reaches_botcore_and_reply_back_to_app():
    env = Env(feishu=None, primary=RecChannel(owner=""))     # 例如 Discord / 钉钉：答不上主人
    try:
        assert asyncio.run(env.lk._deliver_chat(TextReader("今天几号", "S1"), GOOD)) is True
        assert env.wait(lambda: env.replies)
        m = env.handled[0]
        assert m.user_id == "closecrab-app" and m.channel_type == "livekit"
        assert re.fullmatch(r"\[channel: text\]\n\[当前时间: " + _T + r"\]\n\[from: CloseCrab App\]\n今天几号",
                            m.content), m.content
        assert m.metadata["source"] == "closecrab-app" and m.metadata["voice"] is False
        assert env.replies == [env.reply_text]
        # 回复带上这一轮的日志 id，App 按它挂「步骤」图标（2026-12-14）
        assert env.reply_logs == ["log-T1"]
    finally:
        env.close()


def test_non_feishu_primary_app_voice_reaches_botcore():
    env = Env(feishu=None, primary=RecChannel(owner=""), stt=FakeSTT(text="打开灯"))
    try:
        assert asyncio.run(env.lk._deliver_voice(ByteReader(b"\x00" * 2000, sid="V1"), GOOD)) is True
        assert env.wait(lambda: env.handled)
        m = env.handled[0]
        assert m.user_id == "closecrab-app" and m.metadata["voice"] is True
        assert m.metadata["source"] == "closecrab-app-voice"
        assert _norm(m.content) == "[channel: voice]\n[当前时间: <T>]\n[from: CloseCrab App · 按住说话]\n打开灯"
    finally:
        env.close()


def test_non_feishu_primary_voice_failure_does_not_crash():
    env = Env(feishu=None, primary=RecChannel(owner=""), stt=FakeSTT(text="", status="failed"))
    try:
        assert asyncio.run(env.lk._deliver_voice(ByteReader(b"\x00" * 2000), GOOD)) is True
        assert env.wait(lambda: env.core._channels[0].notices)
        assert env.handled == []
        assert "没识别出来" in env.core._channels[0].notices[0][1]
    finally:
        env.close()


def _feishu_event(text, message_id="om_real1"):
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
    import json as _j
    return P2ImMessageReceiveV1({
        "schema": "2.0", "header": {"event_type": "im.message.receive_v1", "token": "", "app_id": "a",
                                    "tenant_key": ""},
        "event": {"sender": {"sender_id": {"open_id": OWNER}, "sender_type": "user", "tenant_key": ""},
                  "message": {"message_id": message_id, "chat_id": CHAT, "chat_type": "p2p",
                              "message_type": "text", "content": _j.dumps({"text": text}),
                              "mentions": []}}})


def test_feishu_owner_message_and_reply_mirrored_to_app(monkeypatch):
    """Chris 12-09 20:55：飞书私聊里说的话和没念出来的回复，App 聊天框里也要有（ccu- 右边，ccm- 左边）。"""
    got = []
    monkeypatch.setattr(LPub, "_publish_line", lambda line, sid, **kw: got.append((line, sid)))
    p = Pipeline()
    p.vc.route = ""      # 一个出口都不在线 ⇒ 播放器没推文字，由同步补上
    try:
        asyncio.run_coroutine_threadsafe(
            p.feishu._handle_message_async(_feishu_event("喂喂喂")), p.loop).result(5)
        assert p.wait(lambda: len(got) >= 2)
        assert got[0][0] == "💬 飞书：喂喂喂" and got[0][1].startswith("ccu-")
        assert got[1][1].startswith("ccm-") and "好的" in got[1][0] and "[casually]" not in got[1][0]
    finally:
        p.close()


def test_app_message_not_mirrored_back_to_app(monkeypatch):
    got = []
    monkeypatch.setattr(LPub, "_publish_line", lambda line, sid, **kw: got.append((line, sid)))
    p = Pipeline()
    p.vc.route = ""
    try:
        assert asyncio.run(p.lk._deliver_chat(TextReader("按照你的想法来", "S1"), GOOD)) is True
        assert p.wait(lambda: p.handled and p.feishu.out_sent)
        time.sleep(0.2)
        assert got == []
    finally:
        p.close()


def test_livekit_reply_publishes_to_app(monkeypatch):
    """BotCore 自己跑时回复交回 LiveKit 通道 → 发进 App 聊天框（lk.transcription，ccr-<fid>）。"""
    from closecrab.app import reply_text
    got = []
    monkeypatch.setattr(reply_text, "publish_reply_text", lambda text, fid, **kw: got.append((text, fid)))
    ch = LC.AppChannel(types.SimpleNamespace(loop=None))
    asyncio.run(ch._reply("[casually] 好"))
    assert got and got[0][0] == "[casually] 好" and re.fullmatch(r"[0-9a-f]+-[0-9a-f]{8}", got[0][1])


def test_livekit_reply_carries_turn_log(monkeypatch):
    """`_make_msg` 的回复闭包把 metadata["turn_log"] 交给 publish_reply_text(log=)（2026-12-14）。"""
    from closecrab.app import reply_text
    got = []
    monkeypatch.setattr(reply_text, "publish_reply_text", lambda text, fid, **kw: got.append(kw))
    ch = LC.AppChannel(types.SimpleNamespace(loop=None, session_key=lambda: "closecrab-app"))
    m = ch._make_msg("x", "x", voice=False, source="closecrab-app")
    m.metadata["turn_log"] = "LOGa"
    asyncio.run(m.reply("好"))
    m2 = ch._make_msg("y", "y", voice=False, source="closecrab-app")
    asyncio.run(m2.reply("好"))                 # 没跑过一轮（没有 turn_log）→ 空串
    assert got == [{"source": "app", "log": "LOGa"}, {"source": "app", "log": ""}]


def test_publish_to_other_devices_skips_sender_and_bots(monkeypatch):
    """手机上打的字同步给 Mac：只发给除发送方以外的 App 用户，bot 的嘴 / 语音助手不收。"""
    from closecrab.livekit import room as lk_room
    sent = []

    class _LP:
        async def send_text(self, line, **kw):
            sent.append((line, kw))

    phone, mac = "voice_assistant_user_aaaa", "voice_assistant_user_bbbb"
    room = types.SimpleNamespace(local_participant=_LP(),
                                 remote_participants={phone: 1, mac: 2, "jarvis-speaker": 3, "agent-x": 4})
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: asyncio.run(fn(room)))
    monkeypatch.setattr(LPub, "is_app_identity", lambda ident: ident.startswith("voice_assistant_user_"))
    LPub._publish_to_other_devices("hi", "cca-1", phone)
    assert len(sent) == 1
    line, kw = sent[0]
    assert line == "hi" and kw["destination_identities"] == [mac]
    assert kw["attributes"]["lk.segment_id"] == "cca-1"
    sent.clear()
    room.remote_participants = {phone: 1, "jarvis-speaker": 3}
    LPub._publish_to_other_devices("hi", "cca-2", phone)
    assert sent == []


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
