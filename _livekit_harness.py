"""App（LiveKit 通道）测试共用的假环境。不是测试文件（不以 test_ 开头）。

真东西：`LiveKitChannel`、`BotCore.submit_from_channel / notify_session / session_key`、
`FeishuChannel` 的 `session_owner / show_user_message / show_notice / host_turn`。
假东西：读流的 reader、STT、飞书的网络出口（send_message / inject_synthetic_text 只记账）、
BotCore 的 handle_message（不起 worker）。

BotCore 的 loop 是真 asyncio loop，跑在后台线程里 —— 跟线上一样：LiveKit 在自己的 loop 里
收流，处理投递到主通道的 loop。
"""
import asyncio
import tempfile
import threading
import time
import types

from closecrab.channels import livekit as L
from closecrab.channels.feishu import FeishuChannel
from closecrab.core.auth import Auth
from closecrab.core.bot import BotCore
from closecrab.core.session import SessionManager

GOOD = "voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950e"


class FakeFeishu(FeishuChannel):
    """真的 FeishuChannel 方法（会话挂多通道那几个），网络出口全换成记账。"""

    def __init__(self, open_id="ou_chris", chat_id="oc_p2p", echo_fails=False):  # noqa: D401
        self._allowed_open_ids = {open_id} if open_id else set()
        self._user_chats = {open_id: chat_id} if (open_id and chat_id) else {}
        self.echo_fails = echo_fails
        self.calls = []       # inject_synthetic_text 的参数
        self.app_lines = []   # inject_synthetic_text 的 app_line（App 表情回应第二期）
        self.sent = []        # send_message 的 (target, text)
        self.spoken = []      # _send_voice_summary 的 (chat_id, text)（第 3 步起飞书不再念，应一直为空）
        self.speech = []      # on_bot_speech 收到的 (user_key, text, fid, heard_live)
        self.order = []
        self._voice_io = None
        self._voice_cards = {}

    async def send_message(self, target, text):
        self.order.append("send")
        if self.echo_fails:
            raise RuntimeError("飞书发消息失败")
        self.sent.append((target, text))

    async def inject_synthetic_text(self, open_id, chat_id, text, source="zello-stt", voice=False, app_line=""):
        self.order.append("inject")
        self.calls.append((open_id, chat_id, text, source, voice))
        self.app_lines.append(app_line)

    async def _send_voice_summary(self, chat_id, text):
        self.order.append("speak")
        self.spoken.append((chat_id, text))

    async def on_bot_speech(self, user_key, text, *, fid="", heard_live=False, msg=None):
        self.speech.append((user_key, text, fid, heard_live))
        await super().on_bot_speech(user_key, text, fid=fid, heard_live=heard_live, msg=msg)

    @property
    def echoes(self):
        return list(self.sent)


class FakeVoiceClient:
    """假的 Voice Client（`bot_voice_client.get_client()` 换成它）：只记账。"""

    def __init__(self, route="player", hint_ok=True, listeners=None):
        self.route, self.hint_ok = route, hint_ok
        self.listeners = listeners or {"discord": False, "livekit": False}
        self.said = []        # say_route 的 (text, fid)
        self.turn_logs = []   # say_route 的 turn_log（跟 said 一一对应）
        self.displays = []    # say_route 的 display（推 App 显示的那份；跟 said 一一对应）
        self.hints = []       # say 的 (text, zello_fallback)

    def say_route(self, text, fid="", backend="", *, zello_fallback=True, turn_log=None,
                  display=None):
        self.said.append((text, fid))
        self.displays.append(display)
        self.turn_logs.append(turn_log)
        return self.route

    def say(self, text, fid="", backend="", *, zello_fallback=True):
        self.hints.append((text, zello_fallback))
        return bool(self.route)

    def hint_allowed(self):
        return (True, "") if self.hint_ok else (False, "正式输出正在播")

    def live_listeners(self):
        return dict(self.listeners)


def install_voice_client(vc):
    """把 get_client 换成 vc；返回还原函数。"""
    from closecrab.voice import bot_voice_client as B
    orig = B.get_client
    B.get_client = lambda: vc

    def restore():
        B.get_client = orig
    return restore


class FakeSTT:
    def __init__(self, text="帮我看下明天天气", status=None, raises=False, voiced=None, during=None):
        self.text, self.status, self.raises = text, status, raises
        self.voiced, self.during = voiced, during      # voiced：确定有人声的秒数；during：「转写中」时调一次
        self.paths = []       # (path, 当时文件内容)

    def transcribe_checked(self, path, on_voiced=None):
        with open(path, "rb") as f:
            self.paths.append((path, f.read()))
        if on_voiced is not None and self.voiced is not None:
            on_voiced(self.voiced)
        if self.during is not None:
            self.during()
        if self.raises:
            raise RuntimeError("Vertex 挂了")
        if self.status is not None:
            return self.text or "", self.status
        return self.text, ("ok" if (self.text or "").strip() else "no_voice")


class Env:
    """一个 bot：BotCore（loop 在后台线程）＋ 可选的飞书主通道 ＋ LiveKit 通道。"""

    def __init__(self, feishu="default", stt=None, primary=None):
        self.loop = asyncio.new_event_loop()
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()
        self.core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
        self.handled = []         # BotCore.handle_message 收到的 msg
        self.replies = []         # LiveKit 通道 _reply 收到的文字
        self.reply_text = "好的，马上看。"
        self.turn_log = "log-T1"  # 真 BotCore 跑一轮时记在 msg.metadata["turn_log"] 的日志 id

        async def _handle(msg):
            self.handled.append(msg)
            msg.metadata["turn_log"] = self.turn_log
            return self.reply_text
        self.core.handle_message = _handle

        self.feishu = FakeFeishu() if feishu == "default" else feishu
        main = self.feishu if self.feishu is not None else primary
        if main is not None:
            asyncio.run_coroutine_threadsafe(self.core.on_channel_ready(main), self.loop).result(2)
        else:
            self.core._loop = self.loop     # 主通道没就绪也要有 loop 的场景由各测试自己改
        self.vc = FakeVoiceClient()
        self._restore_vc = install_voice_client(self.vc)
        self.stt = stt or FakeSTT()
        self.lk = L.LiveKitChannel(self.core, stt=self.stt, bot_name="jarvis")

        self.reply_logs = []      # _reply 收到的 log（这一轮的日志 id）
        async def _reply(text, log=None):
            self.replies.append(text)
            self.reply_logs.append(log)
        self.lk._reply = _reply
        self.core.attach_channel(self.lk)

    def wait(self, pred, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def close(self):
        self._restore_vc()
        if not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.th.join(timeout=2)
            self.loop.close()


class TextReader:
    _n = 0

    def __init__(self, text, sid=None):
        TextReader._n += 1
        self._text = text
        self.info = types.SimpleNamespace(stream_id=sid or f"TS_{TextReader._n}")
        self.read = False

    async def read_all(self):
        self.read = True
        return self._text


class ByteReader:
    _n = 0

    def __init__(self, data, sid=None, mime="audio/mp4", name="ptt.m4a", chunk=1000):
        ByteReader._n += 1
        self._chunks = [data[i:i + chunk] for i in range(0, len(data), chunk)] or []
        self.info = types.SimpleNamespace(stream_id=sid or f"BS_{ByteReader._n}", mime_type=mime, name=name)
        self.drained = False

    def __aiter__(self):
        self._it = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            self.drained = True
            raise StopAsyncIteration
