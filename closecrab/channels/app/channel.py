# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""LiveKit 通道 —— CloseCrab App 跟 bot 说话的那一路（App → bot）。

设计文档：`pages/app-feishu-decouple-20261209-193753.html`（Chris 12-09 19:58 批，第 2 步）。

收两样东西，都来自 bot 自己那个房间里的 App 用户：

    lk.chat   文字（聊天框、锁屏实时活动的快捷回复，都是 `session.send(text:)`）
    cc.voice  按住说话录的一段（字节流）→ 共用的 STT（`speech/stt.py`）转文字

收下之后交给 **BotCore**（`submit_from_channel`），不再借飞书频道。BotCore 负责把
这条用户消息同步给会话挂着的其他通道显示（飞书画那行「📱 CloseCrab：…」），再决定
谁来跑这一轮。所以主通道不是飞书的 bot 也能用 App —— 那时 BotCore 自己跑，回复回到 App。

## 房间连接只有一条

这里**不连房间**。房间连接是 `livekit/room.py` 那张常驻的嘴（`<bot>-speaker`），
本通道只是往它上面挂 handler（`livekit.room.add_room_handler`）：每次连上（含重连）
它会回调 `_register(room)`，这边再在 room 上注册 `lk.chat` / `cc.voice` 两个流处理器。
回给 App 的东西（转写结果、老版 App 的回显、回复文字）也借它的 room 发（`run_in_room`）。

## 图片和文件（2026-12-14，App 附件第一期）

    cc.file.up  字节流：一个附件（图 / 文件），落进附件仓库（`app/files.py`），数据包 `cc.file.ack` 回执
    cc.post     RPC：「这几样 ＋ 这段字是一条消息」，等附件到齐（≤ 30 秒）后合成**一条**交给 BotCore

bot 回复里的 `<send-file>` 由 BotCore 剥出来、调 `send_files` 推回 App（`ccf-` 一行 ＋ `cc.line.atts` ＋ 缩略图）。
飞书同步过来的图（`[Attached …(saved at /tmp/…)]`）在 `show_user_message` 里登记进仓库，
**路径不出服务器**：影子和 `lk.transcription` 里只有「[图片]」和附件元数据。协议见设计文档 §2。

## 引用（2026-12-15，App「引用」第一期，设计稿 App 仓库 `docs/quote-design.md`）

`cc.post` 多一个可缺字段 `quote`、`cc.voice` 的 attributes 多一个 `cc.quote`。交给 bot 的内容在 `[from: …]`
后面、正文前面插一块 `[引用消息 · 你的回复]` ＋ `> ` 引用（跟飞书引用回复同一个格式）；引用文件 / 图片时插
`[Attached …(saved at 绝对路径)]`，bot 能直接 Read。影子行带 `quote` 预览，别的 App 先收 `cc.line.quote`
再收那行字。正文是急停词 / 口令 / 命令时整条不带引用（R11）。连上房间时写属性 `cc.caps = ["quote"]`，
新 App 据此决定走结构化引用还是把引用折进正文（老服务端会悄悄丢掉不认识的字段）。纯逻辑在 `app/quote.py`。

## 表情回应（2026-12-16，App 表情回应第一期，设计稿 App 仓库 `docs/quote-design.md` §13）

RPC `cc.react {v, id, emoji, on}`：只给影子里 side=bot 的行点，一人多个不同表情、再点撤回。改的是影子行的
`reactions`（新 seq、ts 不变），然后数据包 `cc.line.react`（整份状态）发给房间里所有 App。飞书原消息不同步。
纯逻辑在 `app/react.py`。

第二期（12-16 16:02）：常用排的 7 个（`core/reactions.APP_TRIGGER`）点了以后开一轮 —— 同一条回复
`app_react.DEBOUNCE_SEC` 秒内连点合并成一条 `[系统通知]`（语义文字跟飞书 reaction 同一张表），撤回不触发、
窗口里撤光了也不触发，网格里的只记录。反方向：bot 回复里的 `<react emoji="…"/>` 由 BotCore 剥掉后调
`react_to_user`，挂到这一轮那条用户消息（`msg.metadata["app_line"]`：`cca-` / `ccv-` / 飞书同步来的 `ccu-`）上，
影子 user 行 `reactions` ＋ `cc.line.react {by:"bot", hint}`。

## 线程

流处理器在 livekit 线程的 loop 里被调；BotCore 和 worker 都在主通道的 loop 里
（`core.loop`）。读流在 livekit loop 里读完，处理投递到 `core.loop` 去跑 ——
跟原来投递到飞书 loop 是一回事，只是不再需要知道飞书。

## 为什么要验发送方

App 进来的消息是**主人的身份**，等于替他给 bot 下指令。房间里除了 app 用户，还有 bot
自己这张嘴（`<bot>-speaker`）和语音助手 agent（它会往 `lk.transcription` 写字，
将来也可能往 `lk.chat` 写）—— 这些都不该能替主人说话。判据精确匹配 token 服务
给人签的 identity，见 `livekit.identity._APP_IDENTITY_RE`（回复音频那边也用它挑接收方）。
"""

from __future__ import annotations
import asyncio
import collections
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..base import Channel
from ...core.speech import SPEECH_VOICE
from ...core.types import UnifiedMessage
from ...app import attention as app_attention, chat_shadow as app_chat_shadow, files as app_files, quote as app_quote, react as app_react, card_push as app_ui
from ...app import reply_text
from ...livekit import room as lk_room
from ...core import line_ids

if TYPE_CHECKING:
    from ...bot.botcore import BotCore
    from ...speech.stt import STTEngine

from . import publish
from .protocol import (
    LINE_CANCEL_RPC, LINE_GET_RPC, LINE_RESUBMIT_RPC, LOC_RPC, TURN_STOP_RPC, _CHAT_MAX_CHARS, _CHAT_TOPIC, _INBOX_LINE_MAX_CHARS, _NOTICE_MAX_CHARS, _SeenIds, _VOICE_TOPIC, _chat_content, _hkt_now, _inject_loc, _loc_line, _say_gesture_confirm,
)
from .publish import (
    _clip, _mark_queued, _publish_to_other_devices, _seg_id,
)
from .diag import (
    DIAG_TOPIC,
)
from .voice_in import VoiceInMixin
from .files_in import FilesInMixin
from .rpcs import RpcMixin
from .diag import DiagMixin

log = logging.getLogger("closecrab.channels.livekit")


class AppChannel(VoiceInMixin, FilesInMixin, RpcMixin, DiagMixin, Channel):
    """App 那一路。每个 bot 进程一个，main.py 建好后 `core.attach_channel()` + `attach()`。"""

    def __init__(self, core: "BotCore", stt: "STTEngine | None" = None, bot_name: str = ""):
        self._core = core
        self._stt = stt
        self._bot_name = bot_name
        self._chat_seen: _SeenIds | None = None     # 懒建
        self._voice_seen: _SeenIds | None = None    # 跟文字分开记，两种流的 id 不该互相挡
        # 正在收 / 正在转写、影子里还没有那一行的 `cc.voice` 流 id：`cc.line.get ccv-<id>` 回 pending，
        # App 据此分清「服务端在处理」和「根本没收到」（Chris 12-17 13:54：语音显示发出、服务端没收到）。
        # 读流在 livekit loop、转写在 BotCore loop，两边只做 add / discard / in，靠 GIL 足够。
        self._voice_inflight: set[str] = set()
        # 交给 BotCore 的每条 App 消息怎么再交一遍（行 id → 造协程的函数）：取消后「重发」用同一个编号原样再交
        # （Chris 12-17 14:55）。只留最近 _RESUBMIT_KEEP 条，进程重启就没了（App 提示重新发）。
        self._resubmit: "collections.OrderedDict[str, Callable[[], Any]]" = collections.OrderedDict()
        self._tasks: set = set()                    # 读流的 task，留强引用防被 GC
        self._file_seen: _SeenIds | None = None     # cc.file.up 的流 id（10 分钟）
        self._upload_status: dict[str, tuple[str, float]] = {}   # att id → (ack 状态, 时刻)，cc.post 快速失败用
        self._posts: dict[str, tuple[asyncio.Future, float]] = {}  # cid → (结果, 时刻)：重试幂等
        self._react_debounce: Optional[app_react.Debouncer] = None   # 表情 → 开一轮的合并窗口（livekit loop 里用）

    # ── Channel 基类 ──────────────────────────────────────────────────────

    async def start(self):
        self.attach()

    async def stop(self):
        lk_room.remove_room_handler(self._register)

    async def send_message(self, target: str, text: str):
        await self._reply(text)

    # ── 别的通道里发生的事，显示到 App 聊天框 ───────────────────────────────
    #
    # Chris 12-09 20:55 要两边一致。走 `lk.transcription`（App 的 session.messages 本来就收），
    # 段 id 的前缀告诉 App 画在哪边：`ccu-` 是主人说的（右边），`ccm-` 是 bot 的回复（左边，
    # 不用 `ccr-` —— 那个前缀 App 会当成播放器里的一段、挂上重播按钮），`ccn-` 是提示（居中灰字，
    # 12-10 加：inbox 回执 / 多阶段进度 / 别的 bot 发来的指令）。

    async def show_user_message(self, user_key: str, msg: UnifiedMessage) -> None:
        text = (msg.metadata.get("display_text") or "").strip()
        if not text:
            return
        source = str(msg.metadata.get("source") or "")
        atts: list = []
        if app_files.has_marker(text):
            # 飞书发来的图 / 文件：登记进附件仓库（硬链接 /tmp 那份），文字里换成「[图片]」，
            # **路径不出服务器**（设计 §2.3、§0.3 的隐私口子）。bot 自己看到的正文不受影响。
            try:
                text, atts = await asyncio.get_running_loop().run_in_executor(
                    None, app_files.register_markers, text)
            except Exception:  # noqa: BLE001
                log.warning("登记飞书附件失败，只抹路径", exc_info=True)
                text, atts = app_files.scrub_markers(text)[0], []
        if source == "inbox":
            sender = str(msg.metadata.get("sender") or "inbox")
            line = f"📨 {sender}：{_clip(text, _INBOX_LINE_MAX_CHARS)}"
            # inbox 来的一律是 bot 派来的指令 → 灰字提示（2027-01-01 起发件人叫 chris、
            # 以 -voice 结尾的都不当真人：from 是写入方自填的）
            publish._publish_line(line, _seg_id("ccn"), source="inbox", atts=atts)
        else:
            line = f"🎤 飞书语音：{text}" if msg.metadata.get("voice") else f"💬 飞书：{text}"
            seg = _seg_id("ccu")
            # 飞书私聊里主人说的话：bot 回点表情时 App 上这一行也挂上（飞书原消息由飞书通道挂）
            msg.metadata.setdefault("app_line", seg)
            publish._publish_line(line, seg, source=source, atts=atts)

    async def show_bot_reply(self, user_key: str, text: str, *, origin: str = "") -> None:
        line = reply_text._reply_line(text or "")
        if line:
            publish._publish_line(line, _seg_id("ccm"), source=origin)

    async def show_notice(self, user_key: str, text: str, *, origin: str = "") -> None:
        line = _clip(reply_text._reply_line(text or ""), _NOTICE_MAX_CHARS)
        if line:
            publish._publish_line(line, _seg_id("ccn"), source=origin)

    async def show_external(self, user_key: str, kind: str, text: str, *,
                            sender: str = "", origin: str = "", human: bool = False) -> None:
        """BotCore 扇出过来的（inbox 回合等）。跟基类一样转给上面三个，只是把 `origin` 带进影子。"""
        if kind == "reply":
            await self.show_bot_reply(user_key, text, origin=origin or "inbox")
        elif kind == "notice":
            await self.show_notice(user_key, text, origin=origin or "inbox")
        else:
            await super().show_external(user_key, kind, text, sender=sender, origin=origin, human=human)

    async def send_to_user(self, user_key: str, text: str):
        await self._reply(text)

    # ── 接到房间上 ────────────────────────────────────────────────────────

    def attach(self) -> None:
        """挂到 `livekit/room.py` 那条唯一的房间连接上。要在它连房间之前调（main.py 里在语音 client 启动前）。"""
        lk_room.add_room_handler(self._register)
        # App 底部那行小灰字（`cc.status`）先给一份空闲的：ctx · 轮次 · worker · 模型。
        # 这时候多半还没连上房间 —— `app/status.py` 会记下来，连上时补发（见 `publish_status_line`）。
        # 之后每一轮的开始 / 过程 / 结束由 BotCore 发（`_handle_message_locked`）。
        publish = getattr(self._core, "publish_app_status", None)
        if callable(publish):
            publish(busy=False)

    def _register(self, room) -> None:  # noqa: ANN001
        """【livekit 线程】每次连上房间（含重连）回调一次：在新 room 上注册两个流处理器。"""
        try:
            room.register_text_stream_handler(_CHAT_TOPIC, self._on_chat_stream)
            log.info("App 文字消息处理器已注册: topic=%s", _CHAT_TOPIC)
        except Exception:
            log.exception("注册文本流处理器失败: %s", _CHAT_TOPIC)
        try:
            room.register_byte_stream_handler(_VOICE_TOPIC, self._on_voice_stream)
            log.info("App 语音处理器已注册: topic=%s", _VOICE_TOPIC)
        except Exception:
            log.exception("注册字节流处理器失败: %s", _VOICE_TOPIC)
        # 图片和文件：附件仓库跟这个房间走；上行字节流 ＋ 提交 RPC ＋ 取回 RPC。
        try:
            app_files.configure(app_files.room_name() or str(getattr(room, "name", "") or ""))
        except Exception:
            log.exception("附件仓库初始化失败")
        try:
            room.register_byte_stream_handler(app_files.UP_TOPIC, self._on_file_stream)
            room.local_participant.register_rpc_method(app_files.POST_RPC, self._rpc_post)
            app_files.register_get_rpc(room)
            log.info("App 附件处理器已注册: %s / %s / %s", app_files.UP_TOPIC, app_files.POST_RPC,
                     app_files.GET_RPC)
        except Exception:
            log.exception("注册附件处理器失败")
        try:
            room.register_byte_stream_handler(DIAG_TOPIC, self._on_diag_stream)
            self._diag_room = room
            if not getattr(self, "_diag_watch_started", False):
                self._diag_watch_started = True
                self._spawn(self._diag_request_watch())
            log.info("App 诊断日志处理器已注册: topic=%s", DIAG_TOPIC)
        except Exception:
            log.exception("注册诊断日志处理器失败: %s", DIAG_TOPIC)
        try:
            room.local_participant.register_rpc_method(LINE_CANCEL_RPC, self._rpc_line_cancel)
            log.info("取消排队消息 RPC 已注册: %s", LINE_CANCEL_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LINE_CANCEL_RPC)
        try:
            room.local_participant.register_rpc_method(LINE_RESUBMIT_RPC, self._rpc_line_resubmit)
            log.info("已取消的重发 RPC 已注册: %s", LINE_RESUBMIT_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LINE_RESUBMIT_RPC)
        try:
            room.local_participant.register_rpc_method(TURN_STOP_RPC, self._rpc_turn_stop)
            log.info("停止这一轮 RPC 已注册: %s", TURN_STOP_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", TURN_STOP_RPC)
        try:
            room.local_participant.register_rpc_method(LINE_GET_RPC, self._rpc_line_get)
            log.info("按 id 取一行 RPC 已注册: %s", LINE_GET_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LINE_GET_RPC)
        try:
            room.local_participant.register_rpc_method(LOC_RPC, self._rpc_loc)
            log.info("位置 RPC 已注册: %s", LOC_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LOC_RPC)
        try:
            room.local_participant.register_rpc_method(app_react.RPC, self._rpc_react)
            log.info("App 表情回应 RPC 已注册: %s", app_react.RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", app_react.RPC)
        # A2UI 卡片（`closecrab/ui/`）：App 点卡片 → `cc.ui.action`。卡片是聊天影子里的一行，补拉走 `cc.history`。
        try:
            room.local_participant.register_rpc_method(app_ui.ACTION_RPC, self._rpc_ui_action)
            log.info("A2UI 卡片 RPC 已注册: %s", app_ui.ACTION_RPC)
        except Exception:
            log.exception("注册 A2UI 卡片 RPC 失败")
        # 能力声明（`cc.caps`）：新 App 看到 quote 才走结构化引用。每次连上（含重连）写一次，跟 cc.status 补发同一时机。
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            log.debug("不在事件循环里（测试直接调），cc.caps 不写")
        else:
            self._spawn(self._publish_caps(room))

    def _spawn(self, coro) -> None:  # noqa: ANN001
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_chat_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        """`register_text_stream_handler` 的回调：同步的，在 livekit loop 里被调。读流要另起 task。"""
        self._spawn(self._deliver_chat(reader, participant_identity))

    def _core_loop(self):
        loop = getattr(self._core, "loop", None)
        if loop is None or loop.is_closed():
            return None
        return loop

    def _post(self, coro, what: str):  # noqa: ANN001
        """把协程投递到 BotCore 的 loop。投递不出去返回 None（协程已关掉）。"""
        loop = self._core_loop()
        if loop is None:
            coro.close()
            return None
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception as e:      # noqa: BLE001  —— loop 已关等
            coro.close()            # 没投递出去的协程要关掉，否则 "never awaited"
            log.warning("%s投递到 bot 失败: %s", what, e)
            return None

        def _done(f) -> None:  # noqa: ANN001
            # 不等它跑完（一个回合可能几分钟）；只在异常时留一笔，别让异常静默消失。
            if f.cancelled():
                return
            exc = f.exception()
            if exc is not None:
                log.warning("%s交给 bot 后处理异常: %s", what, exc, exc_info=exc)

        fut.add_done_callback(_done)
        return fut

    # ── 交给 BotCore ──────────────────────────────────────────────────────

    def _make_msg(self, content: str, display_text: str, *, voice: bool, source: str,
                  app_line: str = "") -> UnifiedMessage:
        loc, self._loc_pending = getattr(self, "_loc_pending", None), None
        if loc:
            self._loc_last_line = _loc_line(loc)
        msg = UnifiedMessage(
            channel_type="livekit",
            user_id=self._core.session_key(),
            content=_inject_loc(content, loc),
            reply=self._reply,
            # speech：语音模式标记（按住说话 → 念；打字 → 不念）。只在 BotCore 自己跑这一轮时用得上 ——
            # 飞书接的话它按自己的规则重新判（跟原来逐字一样）。
            metadata={"source": source, "voice": voice, "display_text": display_text,
                      "speech": SPEECH_VOICE if voice else None},
        )
        # 这条用户消息在 App 上那一行的段 id：bot 回点表情（`<react/>`）挂到它上面（第二期）。飞书接这一轮时
        # `host_turn` 把它带过去。
        if app_line:
            msg.metadata["app_line"] = app_line
        # 回复带上这一轮的日志 id（BotCore 跑这一轮时记在 metadata["turn_log"]），App 按它挂「步骤」图标。
        msg.reply = lambda text: self._reply(text, log=str(msg.metadata.get("turn_log") or ""))
        return msg

    def _native_av(self) -> bool:
        sna = getattr(self._core, "supports_native_audio", None)
        if callable(sna):
            try:
                return bool(sna())
            except Exception:  # noqa: BLE001
                log.debug("supports_native_audio 出错，按支持算", exc_info=True)
                return True
        return True

    def _quote_parts(self, quote: Optional[dict], body: str) -> tuple[str, Optional[dict]]:
        """引用 → `(交给 bot 的引用块, 影子 / 别的设备用的预览)`。没引用、或正文是口令（R11）→ `("", None)`。

        文字：整条引用且影子里有那一行就用影子原文（服务端为准），否则用 App 给的；超 2000 字截头尾。
        文件 / 图片：附件仓库里还在 ⇒ 带 `[Attached …(saved at 绝对路径)]`；清理掉了 ⇒ 标题行明说拿不到。
        """
        if not quote:
            return "", None
        if app_quote.is_control_body(body):
            log.info("正文是急停词 / 口令 / 命令，这条不带引用: %s", body[:20])
            return "", None
        try:
            if quote.get("kind") in ("image", "file"):
                att = quote.get("att") or {}
                meta = app_files.find_meta(att.get("id", "")) if app_files.valid_id(att.get("id")) else None
                line = app_files.attached_line(meta, native_av=self._native_av()) if meta else None
                if meta is None:
                    log.info("引用的附件 %s 已不在仓库（过期 / 清理）", att.get("id"))
                block = app_quote.block(quote, attached_line=line)
            else:
                row = app_chat_shadow.get_line(quote["id"])
                block = app_quote.block(quote, full_text=app_quote.source_text(quote, row))
        except Exception:  # noqa: BLE001
            log.warning("拼引用块失败，用 App 给的文字兜底", exc_info=True)
            block = app_quote.block(quote) if quote.get("kind") in ("text", "voice") else ""
        return block, app_quote.preview(quote)

    async def _submit_text(self, text: str, seg: str = "") -> None:
        """【BotCore 的 loop】一条 App 文字 → BotCore。`seg`：这条在影子里的段 id（`cca-<流 id>`）。"""
        msg = self._make_msg(_chat_content(text, _hkt_now()), text, voice=False, source="closecrab-app",
                             app_line=seg)
        await self._core.submit_from_channel(msg, self)

    async def _reply(self, text: str, log: Optional[str] = None) -> None:
        """BotCore 自己跑这一轮时（没有通道接），回复回到 App 聊天框（bot 一侧）。
        `log`：这一轮的日志 id（`_make_msg` 那个闭包给）。"""
        reply_text.publish_reply_text(text, line_ids.new_line_body(), source="app", log=log)

    # ── 文字 ──────────────────────────────────────────────────────────────

    async def _deliver_chat(self, reader, sender: str) -> bool:  # noqa: ANN001
        """读完一条 `lk.chat` 文本流，过滤后交给 BotCore。返回是否交出去了。

        **先读完再判**：不读的话 SDK 那边这条流的 reader 一直挂着收块。
        nonce 式的去重（stream id）放在最后，被拒的不占 id。
        """
        try:
            text = await reader.read_all()
        except Exception as e:      # noqa: BLE001
            log.warning("读 App 文字流失败 (from=%s): %s", sender, e)
            return False
        if not publish.is_app_identity(sender):
            # 语音助手 / 别的 bot 也可能往这个 topic 写，不是错误，只留 debug。
            log.debug("lk.chat 丢弃：发送方 %r 不是 app 用户", sender)
            return False
        app_attention.note("lk.chat")          # 用户在关注（`app_attention`）
        text = (text or "").strip()
        if not text:
            return False
        if len(text) > _CHAT_MAX_CHARS:
            log.warning("App 文字消息 %d 字超过上限 %d，丢弃", len(text), _CHAT_MAX_CHARS)
            return False
        if self._core_loop() is None:
            log.warning("收到 App 文字消息但 bot 主通道还没就绪，丢弃: %s", text[:60])
            return False

        sid = str(getattr(getattr(reader, "info", None), "stream_id", "") or "")
        if self._chat_seen is None:
            self._chat_seen = _SeenIds()
        if sid and not self._chat_seen.admit(sid, time.monotonic()):
            log.info("App 文字消息 stream id 重复，忽略: %s", sid[:16])
            return False

        # 影子：App 自己打的字也记一份（另一台设备 / 重装后补拉得到）。段 id 用字节流 id —— App 本地那条
        # 是 SDK 起的 UUID，对不上，App 补拉时按 source=app ＋ 文字去重（CCChatSync）。段 id 先定好交给这一轮：
        # bot 回点表情（`<react/>`）按它找到这一行（这一轮跑完才挂，影子早记上了）。
        seg = f"cca-{sid or _seg_id('x')}"
        _mark_queued(seg, self._core)
        if self._post(self._submit_text(text, seg), "App 文字消息") is None:
            if sid:
                self._chat_seen.forget(sid)
            return False
        app_chat_shadow.record(seg, "user", "app", text)
        _publish_to_other_devices(text, seg, sender)
        log.info("App 文字 → bot (from=…%s): %s", sender[-8:], text[:60])
        _say_gesture_confirm(getattr(getattr(reader, "info", None), "attributes", None))
        return True

    # ── 按住说话 ──────────────────────────────────────────────────────────

    async def _notice(self, text: str) -> None:
        """【BotCore 的 loop】一行提示同步到别的通道（字节流没有回执，被拒的也要让人知道）。"""
        await self._core.notify_session(self._core.session_key(), text, self)

    def _spawn_core(self, coro) -> None:  # noqa: ANN001
        """【BotCore 的 loop】起一个不等结果的任务（提示类，失败只记一笔）。"""
        try:
            t = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        t.add_done_callback(lambda f: f.cancelled() or (f.exception() and log.warning("提示任务异常: %s", f.exception())))
