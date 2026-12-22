"""自重启 marker：**每一种**轮次收尾都要消费，外加空闲兜底。

2026-12-14 23:20 HKT：jarvis 在一个后台子 agent 跑完（task-notification）触发的
轮次里跑了 `scripts/self-restart.py`。这一轮的回复走 `BotCore._deliver_bg_result`
直接送出，不经飞书 `_handle_message_async` / `_execute_task` 的收尾，于是没人读
`.self_restart`，它一直躺到 23:47 Chris 发来下一条消息、那一轮结束才执行，23:50 才重启。
12-15 12:2x 又来一次。服务端修复迟迟不上线，Chris 测到的是旧代码。

`test_self_restart_paths.py` 守的是飞书那两条收尾；这里守的是其余的路：
  - 后台汇报轮（`_deliver_bg_result`）
  - App 进来、没有通道肯接、BotCore 自己跑的轮（`submit_from_channel`）
  - 空闲兜底（`_self_restart_idle_tick`）：没有轮在跑、安静够了才动手；有轮在跑不许动
  - 续接目标回退：后台轮拿不到 chat_id 时用会话主人的私聊
  - Discord / 钉钉：原来一处都没挂，现在轮次收尾会消费
"""
from __future__ import annotations

import ast
import asyncio
import json
import pathlib
import tempfile
import time

import pytest

from closecrab.core import self_restart as SR
from closecrab.core.auth import Auth
from closecrab.core.bot import BotCore
from closecrab.core.session import SessionManager
from closecrab.core.types import UnifiedMessage

ROOT = pathlib.Path(__file__).parent


@pytest.fixture(autouse=True)
def _no_voice_wait(monkeypatch):
    """不碰真语音栈；记下「等语音」发生在请求重启之前。"""
    calls: list[str] = []

    async def _fake():
        calls.append("voice")
    monkeypatch.setattr(SR, "_wait_voice_idle", _fake)
    return calls


def _write_marker(d: pathlib.Path, note: str = "接着干") -> None:
    (d / ".self_restart").write_text(json.dumps({"note": note, "ts": time.time()}))


def _feishu(state: pathlib.Path, *, boot_ago: float, user_chats=None, allowed=()):
    """不起 lark / WebSocket 的真 FeishuChannel：只填自重启那几步用到的字段。"""
    from closecrab.channels.feishu import FeishuChannel
    ch = FeishuChannel.__new__(FeishuChannel)
    ch._state_path = state
    ch._boot_time = time.time() - boot_ago
    ch._restart_requested = False
    ch._loop = None
    ch._user_chats = dict(user_chats or {})
    ch._allowed_open_ids = set(allowed)
    ch.sent = []          # (chat_id, text)
    ch.user_sent = []     # (user_key, text)

    async def _send_text(chat_id, text):
        ch.sent.append((chat_id, text))

    async def _send_to_user(user_key, text):
        ch.user_sent.append((user_key, text))
    ch._async_send_text = _send_text
    ch.send_to_user = _send_to_user
    return ch


def _core(state: pathlib.Path, channel=None) -> BotCore:
    core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()),
                   state_dir=str(state))
    if channel is not None:
        core._channel = channel
        core._channels = [channel]
    return core


COOL = SR.COOLDOWN_S + 10


# ── 后台汇报轮 ────────────────────────────────────────────────────────────

def test_后台汇报轮写的marker会触发重启并续接到主人私聊(tmp_path, _no_voice_wait):
    _write_marker(tmp_path, "服务端修好了，去验证")
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"ou_chris": "oc_dm"})
    core = _core(tmp_path, ch)

    asyncio.run(core._deliver_bg_result("ou_chris", "后台子 agent 跑完了：结论是……"))

    assert ch.user_sent and "结论" in ch.user_sent[0][1], "后台汇报本身要先送出去"
    assert ch._restart_requested is True, "后台汇报轮写的 marker 没被消费 —— 12-14 那个 bug"
    assert not (tmp_path / ".self_restart").exists()
    greet = json.loads((tmp_path / ".restart_greet").read_text())
    assert greet == {**greet, "user_key": "ou_chris", "chat_id": "oc_dm",
                     "note": "服务端修好了，去验证"}
    assert any("准备重启" in t for c, t in ch.sent if c == "oc_dm")
    assert _no_voice_wait == ["voice"], "重启前要等语音播完"


def test_后台汇报轮送出失败也要查marker(tmp_path):
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})

    async def _boom(user_key, text):
        raise RuntimeError("飞书 500")
    ch.send_to_user = _boom
    core = _core(tmp_path, ch)
    with pytest.raises(RuntimeError):
        asyncio.run(core._deliver_bg_result("u", "x"))
    assert ch._restart_requested is True


def test_有别的轮在跑时后台收尾不动marker(tmp_path):
    """marker 可能是正在跑的那一轮写的：这时重启会切掉它的回复，要留给它自己收尾。"""
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})
    core = _core(tmp_path, ch)

    async def go():
        lock = core._user_task_locks.setdefault("u", asyncio.Lock())
        await lock.acquire()
        await core._deliver_bg_result("u", "后台汇报")
    asyncio.run(go())
    assert ch._restart_requested is False
    assert (tmp_path / ".self_restart").exists()


# ── 冷却 ──────────────────────────────────────────────────────────────────

def test_后台轮冷却期内拒绝且说出来(tmp_path):
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=1, user_chats={"u": "c"})
    core = _core(tmp_path, ch)
    asyncio.run(core._deliver_bg_result("u", "后台汇报"))
    assert ch._restart_requested is False
    assert any("冷却" in t for _, t in ch.sent), ch.sent
    assert not (tmp_path / ".self_restart").exists(), "拒绝了也要删，否则冷却一过就诈尸"
    assert not (tmp_path / ".restart_greet").exists()


# ── 空闲兜底 ──────────────────────────────────────────────────────────────

def test_空闲兜底能发现marker(tmp_path):
    _write_marker(tmp_path, "接着看账单")
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"ou_x": "oc_x"})
    core = _core(tmp_path, ch)
    core._last_turn_activity = time.monotonic() - SR.IDLE_GRACE_S - 1

    assert asyncio.run(core._self_restart_idle_tick()) is True
    assert ch._restart_requested is True
    greet = json.loads((tmp_path / ".restart_greet").read_text())
    assert greet["chat_id"] == "oc_x" and greet["user_key"] == "ou_x"


def test_空闲兜底安静期内不动(tmp_path):
    """锁刚放、通道还在发回复：这几秒让给正常收尾，不能抢在回复前停进程。"""
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})
    core = _core(tmp_path, ch)
    core._last_turn_activity = time.monotonic()
    assert asyncio.run(core._self_restart_idle_tick()) is False
    assert ch._restart_requested is False
    assert (tmp_path / ".self_restart").exists()


class _BusyWorker:
    def __init__(self, busy=False, bg_open=False):
        self._busy, self._bg = busy, bg_open

    @property
    def is_busy(self):
        return self._busy

    def _bg_turn_open(self):
        return self._bg


@pytest.mark.parametrize("worker", [_BusyWorker(busy=True), _BusyWorker(bg_open=True)],
                         ids=["worker在send", "CLI两轮之间的那一轮没出result"])
def test_空闲兜底有轮在跑不动(tmp_path, worker):
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})
    core = _core(tmp_path, ch)
    core._workers["u"] = worker
    core._last_turn_activity = time.monotonic() - 999
    assert asyncio.run(core._self_restart_idle_tick()) is False
    assert ch._restart_requested is False
    assert (tmp_path / ".self_restart").exists()
    # 看到忙要刷新安静期起点：轮一结束不会立刻被兜底抢
    assert time.monotonic() - core._last_turn_activity < 5


def test_空闲兜底没有marker什么都不做(tmp_path):
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})
    core = _core(tmp_path, ch)
    core._last_turn_activity = time.monotonic() - 999
    assert asyncio.run(core._self_restart_idle_tick()) is False
    assert ch.sent == [] and ch._restart_requested is False


def test_空闲兜底随主通道就绪起来且只起一个(tmp_path, monkeypatch):
    monkeypatch.setattr(SR, "IDLE_POLL_S", 0.01)
    monkeypatch.setattr(SR, "IDLE_GRACE_S", 0.0)
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})
    core = _core(tmp_path)

    async def go():
        await core.on_channel_ready(ch)
        t1 = core._self_restart_task
        await core.on_channel_ready(ch)          # Discord 重连会再调一次
        assert core._self_restart_task is t1
        for _ in range(100):
            if ch._restart_requested:
                break
            await asyncio.sleep(0.01)
        t1.cancel()
    asyncio.run(go())
    assert ch._restart_requested is True


# ── 续接目标回退 ─────────────────────────────────────────────────────────

def test_续接目标回退顺序(tmp_path):
    ch = _feishu(tmp_path, boot_ago=COOL,
                 user_chats={"ou_old": "oc_old", "ou_owner": "oc_owner", "ou_new": "oc_new"},
                 allowed=["ou_owner"])
    assert ch._self_restart_target("ou_new", "oc_given") == ("ou_new", "oc_given")
    assert ch._self_restart_target("ou_old", "") == ("ou_old", "oc_old")
    assert ch._self_restart_target("", "") == ("ou_owner", "oc_owner"), "先认会话主人"
    ch._allowed_open_ids = set()
    assert ch._self_restart_target("", "") == ("ou_new", "oc_new"), "没主人就最近活跃"
    ch._user_chats = {}
    assert ch._self_restart_target("", "") == ("", "")


def test_找不到chat照样重启只是不发提示(tmp_path):
    _write_marker(tmp_path, "留言")
    ch = _feishu(tmp_path, boot_ago=COOL)
    asyncio.run(ch.check_self_restart("", ""))
    assert ch._restart_requested is True
    assert ch.sent == []


# ── App 轮（BotCore 自己跑的那种） ────────────────────────────────────────

def test_App轮BotCore自己跑完也消费marker(tmp_path):
    _write_marker(tmp_path)
    ch = _feishu(tmp_path, boot_ago=COOL, user_chats={"u": "c"})
    core = _core(tmp_path, ch)
    replies = []

    async def fake_handle(msg):
        return "好的"
    core.handle_message = fake_handle

    async def fake_speak(msg, result, **kw):
        return ""
    core.speak_reply = fake_speak

    async def _reply(t):
        replies.append(t)

    class _Src:
        async def show_user_message(self, *a, **k):
            return None

        async def host_turn(self, msg):
            return False
    src = _Src()
    core._channels.append(src)

    async def no_host(msg):
        return False
    ch.host_turn = no_host

    async def no_show(*a, **k):
        return None
    ch.show_user_message = no_show
    msg = UnifiedMessage(channel_type="livekit", user_id="u", content="hi", reply=_reply,
                         metadata={"is_team_task": True})
    asyncio.run(core.submit_from_channel(msg, src))
    assert replies == ["好的"]
    assert ch._restart_requested is True


# ── Discord / 钉钉 ────────────────────────────────────────────────────────

def test_Discord消费marker并且关bot(tmp_path):
    from closecrab.channels import discord as D
    _write_marker(tmp_path, "Discord 这边的留言")
    dc = D.DiscordChannel.__new__(D.DiscordChannel)
    dc._core = _core(tmp_path)
    dc._restart_requested = False
    dc._boot_time = time.time() - COOL
    sent, closed = [], []

    class _Chan:
        id = 42

        async def send(self, t):
            sent.append(t)
    dc._user_channels = {"7": _Chan()}

    class _Bot:
        def get_channel(self, _id):
            return None

        async def close(self):
            closed.append(True)
    dc._bot = _Bot()
    asyncio.run(dc.check_self_restart("7", ""))
    assert dc._restart_requested is True and closed == [True]
    assert sent and "Discord 这边的留言" in sent[-1], "没有续接轮的通道要把留言当场交给用户"
    assert not (tmp_path / ".restart_greet").exists()


def test_钉钉消费marker并停loop(tmp_path):
    from closecrab.channels import dingtalk as T
    _write_marker(tmp_path)
    dt = T.DingTalkChannel.__new__(T.DingTalkChannel)
    dt._core = _core(tmp_path)
    dt._state_dir = tmp_path
    dt._restart_requested = False
    dt._boot_time = time.time() - COOL
    dt._loop = None
    dt._user_last_msg = {"staff1": object()}
    sent = []

    async def _send(target, text):
        sent.append((target, text))
    dt.send_message = _send
    asyncio.run(dt.check_self_restart("", ""))
    assert dt._restart_requested is True
    assert sent and sent[0][0] == "staff1"


# ── 结构层：通道收尾一个都不能少 ──────────────────────────────────────────

def _awaited_attrs(fn: ast.AST) -> set[str]:
    out = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            f = node.value.func
            if isinstance(f, ast.Attribute):
                out.add(f.attr)
    return out


def _fn(path: pathlib.Path, name: str):
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{path.name}:{name} 不见了 —— 改名了就把这份测试一起改")


@pytest.mark.parametrize("path,fname,callee", [
    ("closecrab/channels/discord.py", "_handle_message", "check_self_restart"),
    ("closecrab/channels/discord.py", "_on_inbox_message", "check_self_restart"),
    ("closecrab/channels/dingtalk.py", "_handle_message_async", "check_self_restart"),
    ("closecrab/core/bot.py", "_deliver_bg_result", "after_turn"),
    ("closecrab/core/bot.py", "submit_from_channel", "after_turn"),
])
def test_每条轮次收尾都挂了自重启检查(path, fname, callee):
    assert callee in _awaited_attrs(_fn(ROOT / path, fname)), (
        f"{path}:{fname} 没有调 {callee}：这条路上写的 .self_restart 会一直躺到下一条人类消息")
