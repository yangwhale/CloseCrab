#!/usr/bin/env python3
"""急停词表，以及「inbox 不能急停」（2027-01-01 起）。

覆盖：
  1. 词表：Chris 2026-11-30 那版划分（「停」一律急停，「停一下 / 先停一下 / 别播了」
     一律暂停播放，两表无交集），整句、去句末语气词
  2. 旧的 inbox 急停入口（`is_trusted_source` / `try_handle`）已删：inbox 的 from 是写入方自填的，
     `<bot>-voice` 谁都能冒充
  3. 飞书 inbox 入口：任何发件人（含 `<本bot>-voice`、chris）发「停止」都照常派活，不 interrupt
  4. Discord inbox 入口：同上
  5. 三个 channel 的打字急停表都补了「停停」「停停停」「停止执行」「停止任务」，
     且都不含「停一下」
  6. 跟 lk-gemini-agent 的 `_STOP_WORDS` 对拍（本机有那个仓库时）

跑法：`python3 test_stop_commands.py` 或 `pytest test_stop_commands.py`
"""
import asyncio
import importlib.util
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from _src import source_of  # noqa: E402
from closecrab.core import playback_intent as pc  # noqa: E402
from closecrab.core import stop_commands as sc  # noqa: E402
from closecrab.core.playback_intent import is_control_reply  # noqa: E402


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


# ── 2：旧入口已删 ──────────────────────────────────────────────────────

def test_inbox_stop_entry_removed():
    for name in ("is_trusted_source", "try_handle", "VOICE_SENDER_SUFFIX"):
        assert not hasattr(sc, name), name
    from closecrab.channels import host
    assert not hasattr(host.HostChannel, "_try_inbox_stop")
    assert "_VOICE_SENDER_SUFFIX =" not in source_of("closecrab.channels.host")


class FakeCore:
    def __init__(self):
        self.calls = []

    async def interrupt_worker(self, user_key):
        self.calls.append(user_key)
        return True


# ── 3：飞书 inbox 入口 ────────────────────────────────────────────────

class FakeInbox:
    def __init__(self):
        self.done = []

    def mark_done(self, rid, result):
        self.done.append((rid, result))


def _feishu(core):
    from closecrab.channels.host import HostChannel

    ch = HostChannel.__new__(HostChannel)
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


def test_feishu_inbox_stop_is_a_normal_task_for_every_sender():
    for sender in ("jarvis-voice", "Jarvis-Voice", "hulk-voice", "hulk", "chris"):
        core = FakeCore()
        ch = _feishu(core)

        async def go():
            fut = asyncio.get_running_loop().create_future()
            ch._pending_input["ou_user"] = fut
            await ch._on_inbox_message_impl(from_bot=sender, instruction="停止", record_id="r1")
            return fut
        fut = asyncio.run(go())
        assert core.calls == [] and not fut.cancelled(), sender
        assert len(ch.executed) == 1 and ch.executed[0]["summary"] == "停止", sender
        assert ch.executed[0]["inbox_from"] == sender
        assert ch._inbox.done == [] and ch.sent == [], sender


# ── 4：Discord inbox 入口 ─────────────────────────────────────────────

def test_discord_inbox_stop_is_a_normal_task():
    from closecrab.channels import discord as D

    class Chan:
        id = 1

        async def send(self, text):
            pass

    handled = []

    async def go():
        core = FakeCore()

        async def _hm(msg):
            handled.append(msg)
            return "好的"
        core.handle_message = _hm
        core._db = None
        dc = D.DiscordChannel.__new__(D.DiscordChannel)
        dc._core, dc._inbox, dc._bot_name = core, None, "jarvis"
        dc._user_channels = {"123": Chan()}
        dc._pending_input = {}
        dc._log_channel_id = None
        dc._inbox_processing = None

        async def _long(ch, text):
            pass
        dc._send_long = _long
        dc._make_input_callback = lambda *a, **kw: None

        async def _noop(*a, **kw):
            pass
        dc._fanout = _noop
        dc.check_self_restart = _noop
        await dc._on_inbox_message("jarvis-voice", "停止", "doc1")
        return core
    core = asyncio.run(go())
    assert core.calls == [] and len(handled) == 1
    assert handled[0].content == "[channel: text]\n[from: Inbox · jarvis-voice]\n停止"


# ── 5：打字急停表 ─────────────────────────────────────────────────────

def test_typed_stop_keywords_aligned():
    from closecrab.channels import dingtalk, discord, feishu
    for mod in (feishu, discord, dingtalk):
        kws = mod._STOP_KEYWORDS
        for w in ("停停", "停停停", "停止执行", "停止任务", "停", "停止", "stop"):
            assert w in kws, (mod.__name__, w)
        assert "停一下" not in kws and "先停一下" not in kws, mod.__name__
        assert mod._extract_stop_and_rest("停止任务")[0]
        assert not mod._extract_stop_and_rest("停一下")[0]


# ── 6：跟 lk-gemini-agent 对拍 ─────────────────────────────────────────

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
