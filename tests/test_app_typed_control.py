#!/usr/bin/env python3
"""App 打字 / 按住说话发急停词、`/命令` —— 带 `[channel: …][当前时间: …][from: …]` 头也要认得出。

老 bug：LiveKit 通道交给 bot 的那条开头带三行通道标记（`livekit._chat_content` /
`_post_content` / `_voice_content`），飞书 `_handle_message_async` 判急停（`_extract_stop_and_rest`）
和 `/命令`（第一个词）都直接看带头的原文，第一个词是 `[channel:`，于是「停」「/restart」
「/stop」全都当普通消息交给了模型。主通道不是飞书时（BotCore 自己跑 App 那一轮），
急停干脆没有任何地方拦，还排在 per-user lock 后面。

覆盖：
  1. `split_channel_header`：只剥开头那串标记，header + 正文能拼回去
  2. 飞书接 App 那一轮（`inject_synthetic_text`）：带头 / 不带头的「停」「/restart」「/stop」都认得；
     按住说话（`[channel: voice]`）的「停」也认得；普通句子里有「停」字不误判
  3. 「停，xxx」：中断后剩下的那句保留 App 的头交给后面
  4. BotCore 自己跑 App 那一轮（`_run_app_turn`）：「停」/「/stop」不进 handle_message；
     普通句子照常进
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.core.step_format import split_channel_header  # noqa: E402

APP_TEXT = "[channel: text]\n[当前时间: 2026-12-15 23:30 HKT]\n[from: CloseCrab App]\n"
APP_VOICE = "[channel: voice]\n[当前时间: 2026-12-15 23:30 HKT]\n[from: CloseCrab App · 按住说话]\n"
#: App 有新位置时 `livekit._inject_loc` 在时间下面插一行（2026-12-28 漏了它，App 里 /restart 不认）
APP_LOC = "[channel: text]\n[当前时间: 2026-12-28 10:58 HKT]\n[位置: 湾仔区 香港 · 时区 Asia/Hong_Kong]\n[from: CloseCrab App]\n"


# ── 1：剥头 ────────────────────────────────────────────────────────────

def test_split_channel_header():
    h, b = split_channel_header(APP_TEXT + "停")
    assert (h, b) == (APP_TEXT, "停")
    assert split_channel_header(APP_VOICE + " /restart ")[1] == "/restart"
    h, b = split_channel_header(APP_VOICE + "停，查日志")
    assert h + b == APP_VOICE + "停，查日志"
    assert split_channel_header("停") == ("", "停")
    assert split_channel_header("  /stop\n") == ("", "/stop")
    # 只剥开头：正文中间的标记不动
    assert split_channel_header("看下 [from: x] 这行")[1] == "看下 [from: x] 这行"
    # 别的方括号不是通道标记
    assert split_channel_header("[引用消息]\n> a\n\n停")[0] == ""
    assert split_channel_header("") == ("", "")
    assert split_channel_header(None) == ("", "")
    assert split_channel_header(APP_LOC + "/restart") == (APP_LOC, "/restart")


# ── 2/3：飞书接 App 那一轮 ──────────────────────────────────────────────

class _Core:
    def __init__(self, busy=True):
        self.interrupts = []
        self.busy = busy
        self.handled = []

    async def interrupt_worker(self, user_key):
        self.interrupts.append(user_key)
        return self.busy

    async def end_session(self, user_key):
        return "ended"


class _Reached(Exception):
    """过了急停 / 命令 / 退出那几道关，走到了交给模型那一段。"""


def _feishu(core):
    from closecrab.channels.host import HostChannel

    ch = HostChannel.__new__(HostChannel)
    ch._core = core
    ch._bot_name = "jarvis"
    ch._app_id = "app"
    ch._ready = True
    ch._bot_open_id = "ou_bot"
    ch._known_team_bots = set()
    ch._allowed_open_ids = {"ou_user"}
    ch._auto_respond_chats = set()
    ch._user_chats = {"ou_user": "oc_chat"}
    ch._pending_input = {}
    ch._voice_injected_ids = set()
    ch._text_voice_mode_users = set()
    ch.sent, ch.cmds, ch.reached = [], [], []
    ch._save_user_chats = lambda: None

    async def _send(chat_id, text):
        ch.sent.append(text)

    async def _cmd(cmd, user_key, chat_id, message_id, arg=""):
        ch.cmds.append((cmd, arg))

    async def _parse(message):
        import json
        return json.loads(message.content)["text"]

    ch._async_send_text = _send
    ch._handle_text_command = _cmd
    ch._parse_single_message_content = _parse

    # 走到「打日志 → 交给模型」那一段就记下并收手（后面的流程跟这个 bug 无关）。
    # 抛出来的异常由 _handle_message_async 自己的总 except 接住。
    class _LogTrap:
        def __get__(self, obj, objtype=None):
            if obj is None or obj._trap_fired:
                return None          # 总 except 里再读一次 _log_buffer：当没有
            obj._trap_fired = True
            obj.reached.append(obj._cur_text)
            raise _Reached()
    ch.__class__ = type("TrapFeishu", (HostChannel,), {"_log_buffer": _LogTrap()})
    return ch


def _inject(ch, text, voice=False):
    import logging
    ch._cur_text = text
    ch._trap_fired = False
    ch._build_error_card = lambda **kw: None
    ch._reply_card = lambda *a, **kw: None
    lg = logging.getLogger("closecrab.channels.host")
    old = lg.disabled
    lg.disabled = True   # 陷阱那一下会被总 except 记一条 error，别刷屏
    try:
        asyncio.run(ch.inject_synthetic_text("ou_user", "oc_chat", text,
                                             source="closecrab-app", voice=voice))
    finally:
        lg.disabled = old


def test_app_typed_stop_with_header():
    for body in ["停", "停止", "stop", "停停", "取消", "停止。"]:
        core = _Core()
        ch = _feishu(core)
        _inject(ch, APP_TEXT + body)
        assert core.interrupts == ["ou_user"], body
        assert ch.sent == ["⏹ 已中断。"], body
        assert ch.reached == [] and ch.cmds == [], body


def test_app_voice_stop_with_header():
    core = _Core()
    ch = _feishu(core)
    _inject(ch, APP_VOICE + "停", voice=True)
    assert core.interrupts == ["ou_user"] and ch.reached == []


def test_plain_stop_without_header_unchanged():
    core = _Core()
    ch = _feishu(core)
    _inject(ch, "停")
    assert core.interrupts == ["ou_user"] and ch.reached == []


def test_app_commands_with_and_without_header():
    for prefix in (APP_TEXT, APP_VOICE, APP_LOC, ""):
        for text, want in [("/end", ("/end", "")), ("/restart", ("/restart", "")), ("/stop", ("/stop", "")),
                           ("/model opus", ("/model", "opus"))]:
            core = _Core()
            ch = _feishu(core)
            _inject(ch, prefix + text, voice=prefix == APP_VOICE)
            assert ch.cmds == [want], (prefix, text, ch.cmds)
            assert core.interrupts == [] and ch.reached == [], (prefix, text)


def test_app_exit_word_with_header():
    core = _Core()
    ch = _feishu(core)
    _inject(ch, APP_TEXT + "退出")
    assert ch.sent == ["ended"] and ch.reached == []


def test_sentence_containing_stop_not_misjudged():
    for body in ["帮我看看为什么训练停了", "停一下", "停止训练任务这个怎么写", "/restart 的原理是什么？讲讲",
                 "停什么停", "不要了解"]:
        core = _Core()
        ch = _feishu(core)
        _inject(ch, APP_TEXT + body)
        assert core.interrupts == [], body
        if body.startswith("/restart"):
            # 第一个词是命令就按命令走（跟飞书原生打字一致）
            assert ch.cmds == [("/restart", "的原理是什么？讲讲")]
            continue
        assert ch.cmds == [], body
        assert ch.reached == [APP_TEXT + body], body


def test_stop_then_rest_keeps_app_header():
    """「停，xxx」：中断后剩下的那句带着 App 的头往下走（用交互式等待接住它来看原文）。"""
    core = _Core()
    ch = _feishu(core)
    got = {}

    async def _iw(user_key):
        core.interrupts.append(user_key)
        fut = asyncio.get_running_loop().create_future()
        ch._pending_input[user_key] = fut
        got["fut"] = fut
        return True
    core.interrupt_worker = _iw
    _inject(ch, APP_TEXT + "停，帮我查一下日志")
    assert core.interrupts == ["ou_user"]
    assert ch.sent == ["⏹ 已中断。"]
    assert got["fut"].result() == APP_TEXT + "帮我查一下日志"


def test_stop_then_command():
    core = _Core()
    ch = _feishu(core)
    _inject(ch, APP_TEXT + "停 /status")
    assert core.interrupts == ["ou_user"] and ch.cmds == [("/status", "")]


def test_team_msg_header_not_stripped():
    """bot 间 team 消息不剥头：带头的「停」照旧不触发（这条路原来就不该急停）。"""
    from closecrab.channels.host import rules as fs
    ok, _ = fs._extract_stop_and_rest(APP_TEXT + "停")
    assert ok is False


# ── 4：BotCore 自己跑 App 那一轮 ────────────────────────────────────────

def _core_for_app(busy):
    from closecrab.bot.botcore import BotCore

    core = BotCore.__new__(BotCore)
    core.handled = []
    core.interrupts = []

    async def _hm(msg):
        core.handled.append(msg.content)
        return ""

    async def _iw(user_key):
        core.interrupts.append(user_key)
        return busy
    core.handle_message = _hm
    core.interrupt_worker = _iw
    return core


def _app_msg(content):
    from closecrab.core.types import UnifiedMessage
    replies = []

    async def _r(text):
        replies.append(text)
    msg = UnifiedMessage(channel_type="livekit", user_id="ou_user", content=content,
                         reply=_r, metadata={"source": "closecrab-app", "voice": False})
    return msg, replies


def test_botcore_app_turn_stop_before_lock():
    for content in [APP_TEXT + "停", APP_VOICE + "停止", APP_TEXT + "/stop", "停"]:
        core = _core_for_app(busy=True)
        msg, replies = _app_msg(content)
        asyncio.run(core._run_app_turn(msg, None))
        assert core.interrupts == ["ou_user"], content
        assert core.handled == [], content
        assert replies == ["⏹ 已中断。"], content


def test_botcore_app_turn_idle():
    # 没在忙：「停」照常交给模型（跟飞书打字一致）；「/stop」回「没有正在执行的操作」
    core = _core_for_app(busy=False)
    msg, replies = _app_msg(APP_TEXT + "停")
    asyncio.run(core._run_app_turn(msg, None))
    assert core.handled == [APP_TEXT + "停"]

    core = _core_for_app(busy=False)
    msg, replies = _app_msg(APP_TEXT + "/stop")
    asyncio.run(core._run_app_turn(msg, None))
    assert core.handled == [] and replies == ["⏹ 当前没有正在执行的操作。"]


def test_botcore_app_turn_normal_sentence():
    for body in ["帮我看看为什么训练停了", "停一下下", "/restart"]:
        core = _core_for_app(busy=True)
        msg, _ = _app_msg(APP_TEXT + body)
        asyncio.run(core._run_app_turn(msg, None))
        assert core.interrupts == [] and core.handled == [APP_TEXT + body], body


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q"]))


def test_voice_command_with_trailing_punct_not_toggle():
    # 语音转写常带句号：「/voice。」也要走已停用提示那条命令，不能落到语音模式开关
    for text in ("/voice", "/voice。", "/voice.", "/voice！"):
        core = _Core()
        ch = _feishu(core)
        _inject(ch, APP_TEXT + text)
        assert ch.cmds and ch.cmds[0][0] == "/voice", (text, ch.cmds)
        assert ch._text_voice_mode_users == set(), text
