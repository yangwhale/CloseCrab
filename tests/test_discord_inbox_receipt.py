"""Discord inbox 老式回执（「✅ 任务完成:」）跟 host 一样只显示、不碰 worker。

回归：以前这一支直接 `worker.send`，不走 BotCore 的每用户排队锁，会跟主人正在跑的
那一轮抢同一个 worker。
"""
import asyncio
import tempfile

from closecrab.channels import discord as D
from closecrab.core.auth import Auth
from closecrab.bot.botcore import BotCore
from closecrab.core.session import SessionManager


class _Inbox:
    def __init__(self):
        self.done, self.sent = [], []

    def mark_done(self, doc_id, result):
        self.done.append((doc_id, result))

    def send_to(self, *a):
        self.sent.append(a)


def _channel(core, inbox, user_channels):
    dc = D.DiscordChannel.__new__(D.DiscordChannel)
    dc._core, dc._inbox, dc._bot_name = core, inbox, "jarvis"
    dc._user_channels = user_channels
    dc._inbox_processing = None
    dc.shown = []

    async def _long(ch, text):
        dc.shown.append((ch, text))
    dc._send_long = _long
    return dc


def _run(user_channels):
    core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
    touched, fanned = [], []

    async def _no_worker(uk):
        touched.append(uk)
        raise AssertionError("回执不该去拿 worker")
    core._get_or_create_worker = _no_worker

    async def _no_turn(msg):
        touched.append(msg)
        raise AssertionError("回执不该开一轮")
    core.handle_message = _no_turn

    async def _bcast(kind, text, src, **kw):
        fanned.append((kind, text, kw.get("sender")))
    core.broadcast_external = _bcast

    inbox = _Inbox()
    dc = _channel(core, inbox, user_channels)
    asyncio.run(dc._on_inbox_message("tommy", "✅ 任务完成: 查天气\n结果: 晴", "doc9"))
    return dc, inbox, touched, fanned


def test_receipt_displays_and_fans_out_without_worker():
    dm = object()
    dc, inbox, touched, fanned = _run({"123": dm})
    assert touched == []
    assert dc.shown == [(dm, "📬 **tommy** 回报：\n✅ 任务完成: 查天气\n结果: 晴")]
    assert fanned == [("notice", "📬 tommy 回报：✅ 任务完成: 查天气\n结果: 晴", "tommy")]
    assert inbox.done == [("doc9", "receipt acknowledged")]
    assert inbox.sent == []              # 回执不再回执，防乒乓
    assert dc._inbox_processing == set()


def test_receipt_without_dm_still_fans_out():
    dc, inbox, touched, fanned = _run({})
    assert touched == [] and dc.shown == []
    assert [k for k, *_ in fanned] == ["notice"]
    assert inbox.done == [("doc9", "receipt acknowledged")]
