#!/usr/bin/env python3
"""inbox 回合对所有通道「对等显示」（2026-12-10）。

Chris 的口径：inbox 消息本身触发一个新 turn；往哪个通道显示只是显示流的岔路，谁开着就给谁推，
飞书和 LiveKit（App）对等。扇出写在 BotCore 一处（`broadcast_external`），通道只管画
（`Channel.show_external`）。

要钉住的：
  1. BotCore.broadcast_external：跳过来源通道、一个通道失败不挡别的、默认实现转给老的三个 show_*
  2. LiveKit 的画法：别的 bot 来的指令 / 回执 / 进度 → ccn- 灰字；真人 → ccu- 右边；回复 → ccm- 左边；
     影子 source 带 inbox / voice
  3. 飞书 inbox 每条路：无 phase 任务（指令 + 回复；进了播放器不重复发文字）、老回执、
     多阶段 kickoff / progress / done（done 不把组装 prompt 当指令显示）、自称 chris 的 sender（照 bot 处理）、
     `[system:restart]` 一律拒绝、
     语音助手转交、急停
  4. Discord inbox 派活 / 回执也接同一个扇出
  5. 扇出出错不影响 inbox 处理

跑法：`python3 -m pytest -q test_inbox_fanout.py` 或 `python3 test_inbox_fanout.py`。
"""
import asyncio
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, ".")
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.channels import host as F  # noqa: E402
from closecrab.channels.app import channel as LC, publish as LPub  # noqa: E402
from closecrab.channels.base import Channel  # noqa: E402
from closecrab.core.auth import Auth  # noqa: E402
from closecrab.bot.botcore import BotCore  # noqa: E402
from closecrab.core.session import SessionManager  # noqa: E402
from closecrab.app import chat_shadow as S  # noqa: E402
from _livekit_harness import FakeSTT, FakeVoiceClient, install_voice_client  # noqa: E402

OWNER, CHAT = "ou_owner", "oc_dm"
REPLY = "[casually] 查好了，明天晴。"


# ── 1. BotCore.broadcast_external ─────────────────────────────────────────

class Rec(Channel):
    def __init__(self, fail=False):
        self.fail = fail
        self.users, self.replies, self.notices = [], [], []

    async def start(self): pass
    async def stop(self): pass
    async def send_message(self, target, text): pass
    async def send_to_user(self, user_key, text): pass

    async def show_user_message(self, user_key, msg):
        if self.fail:
            raise RuntimeError("挂了")
        self.users.append((msg.metadata.get("source"), msg.metadata.get("sender"),
                           msg.metadata.get("human"), msg.metadata.get("display_text")))

    async def show_bot_reply(self, user_key, text):
        if self.fail:
            raise RuntimeError("挂了")
        self.replies.append(text)

    async def show_notice(self, user_key, text):
        if self.fail:
            raise RuntimeError("挂了")
        self.notices.append(text)


def _core():
    return BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))


def test_broadcast_skips_source_and_survives_failures():
    async def go():
        core = _core()
        src, broken, ok = Rec(), Rec(fail=True), Rec()
        await core.on_channel_ready(src)
        core.attach_channel(broken)
        core.attach_channel(ok)
        await core.broadcast_external("incoming", "帮我查天气", src, sender="tommy")
        await core.broadcast_external("reply", "晴", src)
        await core.broadcast_external("notice", "📬 tommy 回报", src)
        await core.broadcast_external("notice", "   ", src)       # 空的不发
        return src, ok
    src, ok = asyncio.run(go())
    assert src.users == src.replies == src.notices == []
    assert ok.users == [("inbox", "tommy", False, "帮我查天气")]
    assert ok.replies == ["晴"] and ok.notices == ["📬 tommy 回报"]


def test_broadcast_without_other_channels_is_noop():
    async def go():
        core = _core()
        src = Rec()
        await core.on_channel_ready(src)
        await core.broadcast_external("reply", "x", src)
    asyncio.run(go())


# ── 2. LiveKit 的画法 ─────────────────────────────────────────────────────

@pytest.fixture
def lk_lines(monkeypatch):
    got = []
    monkeypatch.setattr(LPub, "_publish_line", lambda line, sid, **kw: got.append((line, sid, kw.get("source"))))
    return got


def test_livekit_show_external_rendering(lk_lines):
    ch = LC.AppChannel(types.SimpleNamespace(loop=None))

    async def go():
        await ch.show_external("k", "incoming", "帮我查天气", sender="tommy", origin="inbox")
        await ch.show_external("k", "incoming", "今晚几点开会", sender="chris", origin="inbox", human=True)
        await ch.show_external("k", "incoming", "暂停一下", sender="jarvis-voice", origin="inbox")
        await ch.show_external("k", "reply", "[casually] 晴", origin="inbox")
        await ch.show_external("k", "notice", "⏳ tommy 进度 1", origin="inbox")
        await ch.show_external("k", "incoming", "长" * 2000, sender="tommy", origin="inbox")
    asyncio.run(go())
    (l1, s1, o1), (l2, s2, o2), (l3, s3, o3), (l4, s4, o4), (l5, s5, o5), (l6, _, _) = lk_lines
    assert l1 == "📨 tommy：帮我查天气" and s1.startswith("ccn-") and o1 == "inbox"
    # inbox 来的一律灰字：就算调用方带了 human=True 也不画成主人说的（2027-01-01 起）
    assert l2 == "📨 chris：今晚几点开会" and s2.startswith("ccn-") and o2 == "inbox"
    assert l3 == "📨 jarvis-voice：暂停一下" and s3.startswith("ccn-") and o3 == "inbox"
    assert l4 == "晴" and s4.startswith("ccm-") and o4 == "inbox"
    assert l5 == "⏳ tommy 进度 1" and s5.startswith("ccn-") and o5 == "inbox"
    assert len(l6) < 600 and l6.endswith("…")
    assert len({s for _, s, _ in lk_lines}) == len(lk_lines)       # 段 id 不撞


def test_livekit_lines_land_in_shadow_with_inbox_source(monkeypatch):
    from closecrab.livekit import room as lk_room
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: None, start_thread=False)
    monkeypatch.setattr(S, "_shadow", sh)
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: False)
    ch = LC.AppChannel(types.SimpleNamespace(loop=None))

    async def go():
        await ch.show_external("k", "incoming", "帮我查天气", sender="tommy", origin="inbox")
        await ch.show_external("k", "reply", "晴", origin="inbox")
    asyncio.run(go())
    rows = sh.since(0)["lines"]
    assert [(r["side"], r["source"]) for r in rows] == [("notice", "inbox"), ("bot", "inbox")]


# ── 3. 飞书 inbox 每条路（真的 _on_inbox_message_impl / _execute_task，网络出口记账） ──

class FakeInbox:
    def __init__(self):
        self.done, self.sent = [], []

    def mark_done(self, rid, result):
        self.done.append((rid, result))

    def send_to(self, to, text, task_id=""):
        self.sent.append((to, text))


class InboxFeishu(F.HostChannel):
    def __init__(self, core, loop):
        self.out = []
        orig = F.HostChannel._load_voice_mode_users
        F.HostChannel._load_voice_mode_users = lambda self: set()
        try:
            super().__init__(app_id="a", app_secret="b", core=core, allowed_open_ids={OWNER},
                             state_dir=tempfile.mkdtemp(), stt_engine=FakeSTT(), bot_name="jarvis")
        finally:
            F.HostChannel._load_voice_mode_users = orig
        self._user_chats = {OWNER: CHAT}
        self._ready, self._bot_open_id, self._loop = True, "ou_bot", loop
        self._inbox = FakeInbox()

    async def send_message(self, target, text): self.out.append(("send", text))
    async def _async_send_text(self, chat_id, text): self.out.append(("text", text))
    def _send_text(self, chat_id, text, id_type="chat_id"): self.out.append(("text", text)); return "om_x"
    async def _send_long(self, chat_id, text): self.out.append(("long", text))
    async def _async_send_card_with_id(self, chat_id, card, id_type=""): return "card_1"
    async def _async_update_card(self, mid, card): return True
    async def _async_delete_message(self, mid): return True
    async def _finalize_progress_card(self, card_id, log_context=""): return None
    async def _async_add_reaction(self, mid, e): return None
    def _save_user_chats(self): pass
    async def _close_ask_card(self, uk, c): pass
    async def _send_ask_options_card(self, c, u): pass
    async def _check_self_restart(self, u, c): pass


class Env:
    def __init__(self, route=""):
        self.loop = asyncio.new_event_loop()
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()
        self.core = _core()
        self.handled = []

        async def _h(msg):
            self.handled.append(msg)
            return REPLY
        self.core.handle_message = _h
        self.feishu = InboxFeishu(self.core, self.loop)
        asyncio.run_coroutine_threadsafe(self.core.on_channel_ready(self.feishu), self.loop).result(2)
        self.lk = LC.AppChannel(self.core)
        self.core.attach_channel(self.lk)
        self.vc = FakeVoiceClient(route=route)
        self._restore = install_voice_client(self.vc)

    def run(self, coro, timeout=10):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def inbox(self, from_bot, instruction, **kw):
        return self.run(self.feishu._on_inbox_message_impl(from_bot, instruction, "rec_1", **kw))

    def wait(self, pred, timeout=3.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def settle(self):
        time.sleep(0.15)

    def close(self):
        self._restore()
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(timeout=2)
        self.loop.close()


@pytest.fixture
def env():
    e = Env()
    yield e
    e.close()


def _kinds(lines):
    return [sid.split("-", 1)[0] for _, sid, _ in lines]


def test_bot_inbox_task_shows_instruction_and_reply(env, lk_lines):
    env.inbox("tommy", "帮我查一下明天天气")
    assert env.wait(lambda: len(lk_lines) >= 2)
    env.settle()
    assert _kinds(lk_lines) == ["ccn", "ccm"]
    assert lk_lines[0][0] == "📨 tommy：帮我查一下明天天气" and lk_lines[0][2] == "inbox"
    assert lk_lines[1][0] == "查好了，明天晴。" and lk_lines[1][2] == "inbox"
    # 飞书那边照旧：回复发出、inbox 回执写回
    assert ("long", REPLY) in env.feishu.out or any("查好了" in t for _, t in env.feishu.out)
    assert env.feishu._inbox.sent and env.feishu._inbox.sent[0][0] == "tommy"
    assert env.handled[0].content.startswith("[channel: text]\n[from: Inbox · tommy]")


def test_bot_inbox_reply_display_only_even_with_player(lk_lines):
    """别的 bot 经收件箱派来的这一轮：播放器在线也不念，回复只显示一行 `ccm-`（source=inbox）（2027-01-01）。"""
    e = Env(route="player")
    try:
        e.inbox("tommy", "帮我查一下明天天气")
        assert e.wait(lambda: len(lk_lines) >= 2)
        e.settle()
        assert _kinds(lk_lines) == ["ccn", "ccm"], lk_lines
        assert lk_lines[1][2] == "inbox"
        assert e.vc.said == []                      # 一个字都没进 TTS
    finally:
        e.close()


@pytest.mark.parametrize("sender", ["chris", "chrisya", "Chris"])
def test_self_declared_human_inbox_is_a_bot_turn(sender, lk_lines):
    """inbox 里没有真人（2027-01-01）：发件人自称 chris / chrisya 也照 bot 派来的活处理 ——
    不合成主人私聊、带 `[from: Inbox · …]` 头、播放器在线也不念、App 上是灰字 `ccn-`。"""
    e = Env(route="player")
    try:
        e.inbox(sender, "今晚的会改到几点了")
        assert e.wait(lambda: len(lk_lines) >= 2)
        e.settle()
        assert _kinds(lk_lines) == ["ccn", "ccm"], lk_lines
        assert lk_lines[0][0] == f"📨 {sender}：今晚的会改到几点了"
        assert len(e.handled) == 1
        msg = e.handled[0]
        assert msg.content.startswith(f"[channel: text]\n[from: Inbox · {sender}]")
        assert not msg.metadata.get("human")
        assert e.vc.said == []                      # 一个字都没进 TTS
        assert not any("human-sender" in r for _, r in e.feishu._inbox.done)
    finally:
        e.close()


def test_self_declared_human_cannot_run_text_commands(env, lk_lines):
    """原来自称 chris 的 inbox 会走主人私聊路径，`/restart` 等文字命令按主人执行。现在只是交给模型的一条工单。"""
    env.inbox("chris", "/restart")
    assert env.wait(lambda: env.handled)
    env.settle()
    assert env.feishu._restart_requested is False
    assert env.handled[0].content.endswith("\n/restart")


@pytest.mark.parametrize("sender", ["control-board", "chris", "jarvis-voice", "tommy"])
def test_inbox_system_restart_is_rejected(sender, env, lk_lines):
    """`[system:restart]` 经 inbox 一律拒绝（不看发件人）：不重启、不交给模型、记录写成 rejected。"""
    env.inbox(sender, "[system:restart] channel switched to feishu")
    env.settle()
    assert env.feishu._restart_requested is False
    assert env.handled == []
    assert env.feishu._inbox.done and "rejected" in env.feishu._inbox.done[-1][1]
    assert env.loop.is_running()


def test_old_receipt_shown_as_notice(env, lk_lines):
    env.inbox("tommy", "✅ 任务完成: 查天气\n结果: 明天晴")
    env.settle()
    assert len(lk_lines) == 1 and lk_lines[0][1].startswith("ccn-")
    assert lk_lines[0][0].startswith("📬 tommy 回报：✅ 任务完成: 查天气")
    assert env.handled == []                        # 回执不触发 turn


def test_multi_phase_notices_and_done_turn(env, lk_lines):
    env.inbox("tommy", "开始跑 benchmark", task_id="T1", task_name="跑分", phase="kickoff")
    env.inbox("tommy", "编译完了", task_id="T1", phase="progress", phase_seq=1, phase_label="编译")
    env.inbox("tommy", "MFU 25.9%", task_id="T1", phase="done", phase_seq=2, phase_label="完成")
    assert env.wait(lambda: len(lk_lines) >= 4)
    env.settle()
    lines = [l for l, _, _ in lk_lines]
    assert _kinds(lk_lines) == ["ccn", "ccn", "ccn", "ccm"], lines
    assert lines[0] == "📨 tommy 开始任务「跑分」：开始跑 benchmark"
    assert lines[1] == "⏳ tommy「跑分」进度 1 编译：编译完了"
    assert lines[2] == "✅ tommy「跑分」完成 — 完成：MFU 25.9%"
    assert "多阶段任务完成" not in "".join(lines)     # 组装 prompt 不当指令显示
    assert len(env.handled) == 1                     # 只有 done 触发一轮


@pytest.mark.parametrize("sender", ["jarvis-voice", "Jarvis-Voice", "hulk-voice"])
def test_voice_suffix_sender_is_a_plain_bot_turn(sender, lk_lines):
    """`<bot>-voice` 不再当「语音助手替真人转交」（2027-01-01，from 可冒充）：
    贴 Inbox 来源头、只显示不念、灰字，回执照常写回。"""
    e = Env(route="player")
    try:
        e.inbox(sender, "帮我看下明天天气")
        assert e.wait(lambda: len(lk_lines) >= 2)
        e.settle()
        assert e.handled[0].content.startswith(f"[channel: text]\n[from: Inbox · {sender}]")
        assert e.vc.said == []                                   # 进了播放器也不念
        assert _kinds(lk_lines)[:2] == ["ccn", "ccm"]
        assert lk_lines[0][0] == f"📨 {sender}：帮我看下明天天气" and lk_lines[0][2] == "inbox"
        assert e.feishu._inbox.sent                              # 回执照常发（以前 -voice 不发）
    finally:
        e.close()


def test_voice_suffix_stop_does_not_interrupt(env, lk_lines):
    """inbox 里的「停止」（哪怕发件人是 `<本bot>-voice`）不急停，照常交给模型。"""
    calls = []

    async def _interrupt(uk):
        calls.append(uk)
        return True
    env.core.interrupt_worker = _interrupt
    env.inbox("jarvis-voice", "停止")
    assert env.wait(lambda: env.handled)
    env.settle()
    assert calls == []
    assert env.handled[0].content.endswith("[from: Inbox · jarvis-voice]\n停止")


def test_fanout_failure_does_not_break_inbox(env, lk_lines):
    async def boom(*a, **kw):
        raise RuntimeError("扇出挂了")
    env.core.broadcast_external = boom
    env.inbox("tommy", "帮我查一下明天天气")
    assert env.wait(lambda: env.feishu._inbox.sent)
    assert env.handled and lk_lines == []


# ── 4. Discord 也接同一个扇出 ─────────────────────────────────────────────

def test_discord_inbox_task_fans_out(lk_lines):
    from closecrab.channels import discord as D

    class FakeWorker:
        session_id = "s1"

        async def send(self, text, on_input_needed=None):
            return "好的，明天晴"

    class DMChan:
        def __init__(self):
            self.sent = []

        async def send(self, text):
            self.sent.append(text)

    handled = []

    async def go():
        core = _core()
        core._db = None

        async def _w(uk):
            return FakeWorker()
        core._get_or_create_worker = _w

        async def _hm(msg):           # inbox 派活走 BotCore.handle_message（跟 host 一样）
            handled.append(msg)
            return "好的，明天晴"
        core.handle_message = _hm
        dc = D.DiscordChannel.__new__(D.DiscordChannel)
        dc._core, dc._inbox, dc._bot_name = core, None, "jarvis"
        dc._user_channels = {"123": DMChan()}
        dc._pending_input = {}
        dc._log_channel_id = None
        dc._inbox_processing = None
        sent = []

        async def _long(ch, text):
            sent.append(text)
        dc._send_long = _long
        dc._make_input_callback = lambda *a, **kw: None
        await core.on_channel_ready(dc)
        core.attach_channel(LC.AppChannel(core))
        await dc._on_inbox_message("tommy", "帮我查天气", "doc1")
        await dc._on_inbox_message("tommy", "✅ 任务完成: 查天气\n结果: 晴", "doc2")
        return sent
    sent = asyncio.run(go())
    assert any("派活" in t for t in sent)
    # 来源头跟 host `_execute_task` 一致 ⇒ is_inbox_turn 认得（只显示不念）
    from closecrab.core.speech import is_inbox_turn
    assert len(handled) == 1
    assert handled[0].content == "[channel: text]\n[from: Inbox · tommy]\n帮我查天气"
    assert handled[0].channel_type == "discord" and is_inbox_turn(handled[0])
    assert "好的，明天晴" in sent
    kinds = _kinds(lk_lines)
    assert kinds[:2] == ["ccn", "ccm"] and lk_lines[0][0] == "📨 tommy：帮我查天气"
    assert lk_lines[1][0] == "好的，明天晴"
    assert kinds[2] == "ccn" and lk_lines[2][0].startswith("📬 tommy 回报")



def test_discord_inbox_restart_rejected_and_chris_is_a_bot(lk_lines):
    """Discord inbox：`[system:restart]` 拒绝（不 close bot），自称 chris 的照 bot 显示（灰字 `ccn-`）。"""
    from closecrab.channels import discord as D

    class FakeWorker:
        session_id = "s1"

        async def send(self, text, on_input_needed=None):
            return "收到"

    class DMChan:
        async def send(self, text):
            pass

    closed = []
    handled = []

    class FakeBot:
        async def close(self):
            closed.append(True)

    async def go():
        core = _core()
        core._db = None

        async def _w(uk):
            return FakeWorker()
        core._get_or_create_worker = _w

        async def _hm(msg):
            handled.append(msg)
            return "收到"
        core.handle_message = _hm
        dc = D.DiscordChannel.__new__(D.DiscordChannel)
        inbox = FakeInbox()
        dc._core, dc._inbox, dc._bot_name, dc._bot = core, inbox, "jarvis", FakeBot()
        dc._user_channels = {"123": DMChan()}
        dc._pending_input = {}
        dc._log_channel_id = None
        dc._inbox_processing = None
        dc._restart_requested = False

        async def _long(ch, text):
            pass
        dc._send_long = _long
        dc._make_input_callback = lambda *a, **kw: None
        await core.on_channel_ready(dc)
        core.attach_channel(LC.AppChannel(core))
        await dc._on_inbox_message("control-board", "[system:restart] channel switched", "doc1")
        await dc._on_inbox_message("chris", "今晚几点开会", "doc2")
        return dc, inbox
    dc, inbox = asyncio.run(go())
    assert closed == [] and dc._restart_requested is False
    assert inbox.done[0][0] == "doc1" and "rejected" in inbox.done[0][1]
    # 重启那条没交给模型；自称 chris 的贴 Inbox 来源头，不当主人
    assert [m.content for m in handled] == ["[channel: text]\n[from: Inbox · chris]\n今晚几点开会"]
    assert "doc1" not in dc._inbox_processing
    assert _kinds(lk_lines)[0] == "ccn" and lk_lines[0][0] == "📨 chris：今晚几点开会"


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
