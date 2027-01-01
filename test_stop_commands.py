#!/usr/bin/env python3
"""语音通道急停任务 —— 词表、来源判定、inbox 入口抢在 lock 之前 interrupt。

覆盖：
  1. 词表：Chris 2026-11-30 那版划分（「停」一律急停，「停一下 / 先停一下 / 别播了」
     一律暂停播放，两表无交集），整句、去句末语气词
  2. 只认本 bot 的 `<bot>-voice` 和真人；别的 bot 发「停止」不触发
  3. try_handle：cancel pending → interrupt_worker → ControlReply(action="stop")
  4. 飞书 inbox 入口：语音助手发「停止」不进 _execute_task；别的 bot 发照常派活
  5. **bot 正忙（per-user lock 被长活占着）时，语音说「停止」能 interrupt**，
     长活随之收口、lock 释放
  6. 三个 channel 的打字急停表都补了「停停」「停停停」「停止执行」「停止任务」，
     且都不含「停一下」
  7. 跟 lk-gemini-agent 的 `_STOP_WORDS` 对拍（本机有那个仓库时）

跑法：`python3 test_stop_commands.py` 或 `pytest test_stop_commands.py`
"""
import asyncio
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from closecrab.core import playback_commands as pc  # noqa: E402
from closecrab.core import stop_commands as sc  # noqa: E402
from closecrab.core.playback_commands import is_control_reply  # noqa: E402


# ── 1：词表 ────────────────────────────────────────────────────────────

def test_stop_words_match():
    for w in ["停", "停停", "停停停", "stop", "停止", "停止执行", "停止任务", "取消",
              "打住", "急刹车", "停下", "别做了", "不要了", "算了"]:
        assert sc.match(w) == w, w
    assert sc.match("Stop!") == "stop"
    assert sc.match("停止。") == "停止"
    assert sc.match("停停停啊") == "停停停"
    assert sc.match("算了吧") == "算了"
    assert sc.match("别做了呀！") == "别做了"
    assert sc.match("[channel: voice]\n[from: 语音频道]\n停下") == "停下"


def test_not_stop():
    for s in ["停一下", "先停一下", "别播了", "暂停", "停止训练任务", "取消那个会议",
              "stop the job", "不要了解", "停什么停", "", "。", "继续"]:
        assert sc.match(s) is None, s


def test_tables_disjoint():
    for w in sc.STOP_WORDS:
        assert pc.match(w) is None, w
    for words in pc._COMMANDS.values():
        for w in words:
            assert sc.match(w) is None, w
    assert "停" not in pc._NEED_ACTIVE and pc._NEED_ACTIVE == frozenset({"继续"})


# ── 2：来源 ────────────────────────────────────────────────────────────

def test_trusted_source():
    assert sc.is_trusted_source("jarvis-voice", "jarvis")
    assert sc.is_trusted_source("Jarvis-Voice", "jarvis")
    # inbox 的 from 是写入方自填的：自称 chris / chrisya 不再当真人（2027-01-01）
    for f in ["chris", "chrisya", "Chris", "hulk", "jarvis", "hulk-voice", "", "voice", "jarvis-voice2"]:
        assert not sc.is_trusted_source(f, "jarvis"), f
    assert not sc.is_trusted_source("-voice", "")


# ── 3：try_handle ─────────────────────────────────────────────────────

class FakeCore:
    def __init__(self, ret=True, boom=False):
        self.calls = []
        self.ret = ret
        self.boom = boom

    async def interrupt_worker(self, user_key):
        self.calls.append(user_key)
        if self.boom:
            raise RuntimeError("kaboom")
        return self.ret


def test_try_handle_stops_and_cancels_pending():
    core = FakeCore()
    cancelled = []
    r = asyncio.run(sc.try_handle(core, "u1", "停止", from_bot="jarvis-voice",
                                  bot_name="jarvis", cancel_pending=lambda: cancelled.append(1)))
    assert is_control_reply(r) and r.action == "stop" and r.ok
    assert str(r) == "⏹ 已中断。" and core.calls == ["u1"] and cancelled == [1]


def test_try_handle_untrusted_or_not_stop():
    core = FakeCore()
    assert asyncio.run(sc.try_handle(core, "u1", "停止", from_bot="hulk", bot_name="jarvis")) is None
    # 自称 chris 的 inbox 不能急停（from 是写入方自填的）
    assert asyncio.run(sc.try_handle(core, "u1", "停止", from_bot="chris", bot_name="jarvis")) is None
    assert asyncio.run(sc.try_handle(core, "u1", "讲讲这个", from_bot="jarvis-voice",
                                     bot_name="jarvis")) is None
    assert asyncio.run(sc.try_handle(core, "u1", "停一下", from_bot="jarvis-voice",
                                     bot_name="jarvis")) is None
    assert core.calls == []


def test_try_handle_nothing_running_and_failure():
    r = asyncio.run(sc.try_handle(FakeCore(ret=False), "u1", "停", from_bot="jarvis-voice",
                                  bot_name="jarvis"))
    assert r.action == "stop" and not r.ok and "没有" in str(r)
    r = asyncio.run(sc.try_handle(FakeCore(boom=True), "u1", "停", from_bot="jarvis-voice",
                                  bot_name="jarvis"))
    assert is_control_reply(r) and not r.ok and "失败" in str(r)


# ── 4 / 5：飞书 inbox 入口 ────────────────────────────────────────────

class FakeInbox:
    def __init__(self):
        self.done = []

    def mark_done(self, rid, result):
        self.done.append((rid, result))


def _feishu(core):
    from closecrab.channels.feishu import FeishuChannel

    ch = FeishuChannel.__new__(FeishuChannel)
    ch._core = core
    ch._bot_name = "jarvis"
    ch._inbox = FakeInbox()
    ch._user_chats = {"ou_user": "oc_chat"}
    ch._pending_input = {}
    ch.sent = []
    ch.executed = []

    async def _send(chat_id, text):
        ch.sent.append((chat_id, text))

    async def _exec(**kw):
        ch.executed.append(kw)

    ch._async_send_text = _send
    ch._execute_task = _exec
    return ch


def test_feishu_voice_stop_short_circuits():
    core = FakeCore()
    ch = _feishu(core)

    async def go():
        fut = asyncio.get_running_loop().create_future()
        ch._pending_input["ou_user"] = fut
        await ch._on_inbox_message_impl(from_bot="jarvis-voice", instruction="停止",
                                        record_id="r1")
        return fut
    fut = asyncio.run(go())
    assert core.calls == ["ou_user"] and fut.cancelled()
    assert ch.executed == []
    assert ch._inbox.done == [("r1", "stop: ⏹ 已中断。")]
    assert ch.sent == [("oc_chat", "🎙️ 停止\n⏹ 已中断。")]


def test_feishu_other_bot_stop_is_a_normal_task():
    core = FakeCore()
    ch = _feishu(core)
    asyncio.run(ch._on_inbox_message_impl(from_bot="hulk", instruction="停止", record_id="r2"))
    assert core.calls == [] and len(ch.executed) == 1
    assert ch.executed[0]["summary"] == "停止"
    # 别的 bot 的语音助手也不行
    ch2 = _feishu(core)
    asyncio.run(ch2._on_inbox_message_impl(from_bot="hulk-voice", instruction="停止",
                                           record_id="r3"))
    assert core.calls == [] and len(ch2.executed) == 1


def test_feishu_voice_normal_text_goes_to_task():
    core = FakeCore()
    ch = _feishu(core)
    for text in ("讲讲 MoE", "停一下"):
        asyncio.run(ch._on_inbox_message_impl(from_bot="jarvis-voice", instruction=text,
                                              record_id="r"))
    assert core.calls == [] and [e["summary"] for e in ch.executed] == ["讲讲 MoE", "停一下"]


def test_busy_bot_voice_stop_interrupts():
    """bot 在干长活（per-user lock 被占着）时，语音说「停止」要立刻 interrupt。

    用真的 BotCore.handle_message + 真的 per-user lock + 真的 interrupt_worker，
    只把 worker 换成一个「send 一直挂着，interrupt 才返回」的假 worker。
    """
    from closecrab.core.bot import BotCore
    from closecrab.core.types import UnifiedMessage

    class SlowWorker:
        def __init__(self):
            self.is_busy = False
            self.session_id = "s1"
            self._release = asyncio.Event()
            self.interrupts = 0

        def is_alive(self):
            return True

        async def send(self, _content):
            self.is_busy = True
            try:
                await self._release.wait()
                return "（被打断）"
            finally:
                self.is_busy = False

        async def interrupt(self):
            self.interrupts += 1
            self._release.set()

    async def go():
        core = BotCore.__new__(BotCore)
        core._user_task_locks = {}
        core._user_task_timeout = 3600
        core._interrupted_turns = set()
        worker = SlowWorker()
        core._workers = {"ou_user": worker}

        async def _locked(msg, user_key, *_a):
            return await worker.send(msg.content)
        core._handle_message_locked = _locked

        async def _r(_):
            pass
        long_job = asyncio.create_task(core.handle_message(UnifiedMessage(
            channel_type="feishu", user_id="ou_user", content="跑一个很长的活",
            reply=_r, metadata={})))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if worker.is_busy:
                break
        assert worker.is_busy and core._user_task_locks["ou_user"].locked()

        ch = _feishu(core)
        # 语音助手发来的急停：不能排在 lock 后面等
        await asyncio.wait_for(
            ch._on_inbox_message_impl(from_bot="jarvis-voice", instruction="停止",
                                      record_id="r9"),
            timeout=2,
        )
        assert worker.interrupts == 1
        res = await asyncio.wait_for(long_job, timeout=2)
        assert res == "（被打断）"
        assert not core._user_task_locks["ou_user"].locked()
        assert ch.executed == [] and ch.sent[-1][1].endswith("⏹ 已中断。")
    asyncio.run(go())


# ── 6：打字急停表 ─────────────────────────────────────────────────────

def test_typed_stop_keywords_aligned():
    from closecrab.channels import dingtalk, discord, feishu
    for mod in (feishu, discord, dingtalk):
        kws = mod._STOP_KEYWORDS
        for w in ("停停", "停停停", "停止执行", "停止任务", "停", "停止", "stop"):
            assert w in kws, (mod.__name__, w)
        assert "停一下" not in kws and "先停一下" not in kws, mod.__name__
        assert mod._extract_stop_and_rest("停止任务")[0]
        assert not mod._extract_stop_and_rest("停一下")[0]


# ── 7：跟 lk-gemini-agent 对拍 ─────────────────────────────────────────

def test_table_matches_lk_gemini_agent():
    path = os.path.expanduser("~/lk-gemini-agent/agent.py")
    if not os.path.exists(path):
        print("   （本机没有 lk-gemini-agent，跳过对拍）")
        return
    # agent.py 顶层 import 了 livekit 等重依赖，这里只抠出词表常量来比，不 import 整个模块。
    import ast
    tree = ast.parse(open(path, encoding="utf-8").read())
    consts = {}
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id in ("_STOP_WORDS", "_STOP_STANDARD",
                                                        "_PB_SYNONYMS", "_PB_NEED_ACTIVE",
                                                        "_TRAIL_PARTICLES"):
                    try:
                        consts[t.id] = ast.literal_eval(node.value)
                    except ValueError:
                        # frozenset({...}) 不是字面量
                        consts[t.id] = frozenset(ast.literal_eval(node.value.args[0]))
    assert tuple(consts["_STOP_WORDS"]) == sc.STOP_WORDS, "急停词表跟 lk-gemini-agent 分叉了"
    assert consts["_STOP_STANDARD"] == sc.STANDARD
    assert consts["_PB_SYNONYMS"] == pc._COMMANDS, "播放口令表跟 lk-gemini-agent 分叉了"
    assert set(consts["_PB_NEED_ACTIVE"]) == set(pc._NEED_ACTIVE)
    assert consts["_TRAIL_PARTICLES"] == "呀啊吧嘛哈啦"
    assert pc._TRAIL_PARTICLES_RE.pattern == "[" + consts["_TRAIL_PARTICLES"] + "]+$"


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("  ✅", name)
            except Exception as e:  # noqa: BLE001
                fails += 1
                import traceback
                traceback.print_exc()
                print("  ❌", name, "—", repr(e))
    print("FAIL" if fails else "ALL PASS")
    sys.exit(1 if fails else 0)
