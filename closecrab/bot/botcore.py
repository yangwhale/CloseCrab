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

"""BotCore: Central coordinator between Channels and Workers.

Routes messages from Channel → Worker, manages user sessions,
and holds shared dependencies (Auth, SessionManager).
"""

import asyncio
import logging
import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

from .auth import Auth
from .session import SessionManager
from .types import UnifiedMessage
from ..workers.claude_code import ClaudeCodeWorker
from ..workers.gemini_acp import GeminiACPWorker
from ..workers.dsh_worker import DSHWorker
from ..workers.jetski_acp import JetskiACPWorker
from ..workers.agy_acp import AgyACPWorker
from ..workers.kilo import KiloWorker
from ..workers.openclaw_acp import OpenClawWorker
from ..workers.base import Worker

if TYPE_CHECKING:
    from ..channels.base import Channel
    from google.cloud.firestore import Client as FirestoreClient

MAX_CARDS_PER_REPLY = 8   # 一条回复里每种卡片最多几张

log = logging.getLogger("closecrab.core.bot")


class _HeldCard:
    """讲课分段里的一张 show 卡（`dispatch_ui` 建好、校验过、还没推）。`att`：配套 `<send-file id=…>` 的 att id。

    一张卡 ＝ 一节的开头；这一节的 TTS 合成完以后 `attach_audio` 把录音挂进卡里（原地更新同一个 surface）。"""

    def __init__(self, sid: str, att: str, target, store=None) -> None:  # noqa: ANN001
        self.sid, self.att, self.target, self.store = sid, att, target, store
        self.done = False
        self.pushed = False          # 已经分段推出去了（之后补录音要重推一份快照）
        self._lock = threading.Lock()

    def push(self, now: bool) -> None:
        """先发配套附件那一行，再推卡。`now=True`（这一节要开始了）：卡片现在就记影子并推；
        `False`（退回老路）：卡片等这一轮回复进了影子再排在它后面（`push_ui`）。"""
        t = self.target
        if self.att and callable(getattr(t, "release_files", None)):
            try:
                t.release_files([self.att])
            except Exception:  # noqa: BLE001
                log.warning("发卡片配套附件 %s 失败", self.att, exc_info=True)
        with self._lock:
            if now:
                t.push_ui_now(self.sid)
                self.pushed = True
            else:
                t.push_ui(self.sid)

    def attach_audio(self, fid: str, pcm: bytes) -> bool:
        """【阻塞，后台线程】这一节（段 `fid`）的 TTS 合成完了：编成 m4a（跟气泡重播同一份编码）→ 存进 App 附件仓库
        （att id 由 fid 派生，私有通道 `cc.file.get` 取）→ 卡片 `data` 补上 `audio` / `audio_desc` → 过 STRICT 校验 →
        已经推出去的卡原地重推一份快照（还没推的等推的时候自然带上）。哪一步不成就算了，卡里只有图。"""
        from closecrab.ui import a2ui
        from closecrab.ui.store import get_store
        from ..app import files as app_files
        from ..voice import livekit_out
        aid = card_audio_id(fid)
        if not aid or app_files.room_name() is None:
            return False
        store = self.store or get_store()
        e = store.get(self.sid)
        if e is None:
            return False
        title = str((e.spec.get("data") or {}).get("title") or "讲解")
        data = livekit_out._encode_reply_m4a_bytes(pcm)  # noqa: SLF001
        if not data:
            log.info("卡片 %s 的录音没编出来（段 %s），卡里只有图", self.sid, fid)
            return False
        import tempfile
        tmp = tempfile.mkdtemp(prefix="cc-card-audio-")
        try:
            path = os.path.join(tmp, f"{title}-讲解.m4a")
            with open(path, "wb") as f:
                f.write(data)
            meta = app_files.import_file(path, src="bot", cap=title, att_id=aid)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if meta is None:
            log.info("卡片 %s 的录音没存进附件仓库（段 %s），卡里只有图", self.sid, fid)
            return False
        with self._lock:
            old = store.update_card_data(self.sid, {"audio": f"cc-file://{aid}", "audio_desc": title})
            if old is None:
                return False
            snap = store.snapshot(self.sid)
            err = a2ui.validate(snap[0]) if snap is not None else "没有快照"
            if err:
                log.error("卡片 %s 加录音后没通过 A2UI 校验，退回只有图: %s", self.sid, err)
                store.restore_card_data(self.sid, old)
                return False
            log.info("卡片 %s 挂上这一节的录音 %s（段 %s，%d KB）%s", self.sid, aid, fid, len(data) // 1024,
                     "，原地更新" if self.pushed else "，还没推，推的时候带上")
            if self.pushed:
                self.target.push_ui_now(self.sid)
        return True


def card_audio_id(fid: str) -> str:
    """段 fid → 卡里那份录音在 App 附件仓库里的 att id（`app_files.valid_id`）。"""
    aid = f"au-{fid}"[:64]
    from ..app import files as app_files
    return aid if app_files.valid_id(aid) else ""


class _SegPlan:
    """一条回复按 show 卡切出来的计划：`items` ＝ 段原文（str，可能是空串）和 `_HeldCard` 交替，按正文顺序。
    `card_atts`：这一轮所有 `show` 卡片引用的 `cc-file://<id>` 附件 id，分段剥 `<send-file>` 时省略成功提示行。"""

    def __init__(self, items: list, card_atts=()) -> None:  # noqa: ANN001
        self.items = list(items)
        self.card_atts: frozenset[str] = frozenset(card_atts) | frozenset(
            x.att for x in self.items if isinstance(x, _HeldCard) and x.att
        )

    @property
    def cards(self) -> list:
        return [x for x in self.items if isinstance(x, _HeldCard)]



def _app_queue_state(line_id: str, state: str) -> None:
    """App 那一行的状态改了（排队中 / 已交给 bot / 已取消）：改影子、推给所有 App（数据包 `cc.line.state`）。旁路，出错只记日志。"""
    try:
        from closecrab.app import chat_shadow as app_chat_shadow
        from closecrab.voice import livekit_out
        row = app_chat_shadow.set_state(line_id, state)
        if row:
            livekit_out.publish_line_state(row)
    except Exception:  # noqa: BLE001
        log.debug("App 行状态推送失败 %s", line_id, exc_info=True)

class BotCore:
    """消息路由 + session 管理的中心协调器。

    Args:
        auth: Auth 实例
        session_mgr: SessionManager 实例
        claude_bin: Claude CLI 路径
        work_dir: Claude 工作目录
        timeout: Claude 无输出超时秒数
        system_prompt: 追加的 system prompt
        stt_engine_name: STT 引擎名（用于 /status 显示）
        db: Firestore client（可选，用于对话日志）
    """

    def __init__(
        self,
        auth: Auth,
        session_mgr: SessionManager,
        claude_bin: str | None = None,
        work_dir: str | None = None,
        timeout: int = 600,
        system_prompt: str = "",
        stt_engine_name: str = "gemini",
        backbone_model: str = "",
        effort_level: str = "",
        bot_name: str = "default",
        state_dir: str | None = None,
        db: Optional["FirestoreClient"] = None,
        worker_type: str = "claude",
        claude_proxy_url: Optional[str] = None,
    ):
        self.auth = auth
        self.session_mgr = session_mgr
        self.bot_name = bot_name
        self._state_dir = Path(state_dir) if state_dir else Path.home() / ".claude/closecrab"
        self._claude_bin = claude_bin or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
        self._work_dir = work_dir or str(Path.home())
        self._timeout = timeout
        self._system_prompt = system_prompt
        self._stt_engine_name = stt_engine_name
        self._backbone_model = backbone_model
        # per-bot thinking 档覆盖（Firestore bots/{name}.effort_level）。
        self._effort_level = effort_level
        self._db = db
        self._worker_type = worker_type
        self._claude_proxy_url = claude_proxy_url

        # user_key -> Worker (any of: ClaudeCodeWorker, GeminiACPWorker,
        # JetskiACPWorker, AgyACPWorker, KiloWorker, DSHWorker, OpenClawWorker
        # — see _create_worker for the dispatch).
        self._workers: dict[str, Worker] = {}
        #: user_key -> (摘要, 推荐答案, 按钮字)。这一轮 bot 举手且带了推荐答案时记下，
        #: 让 channel 在发完正文之后补一张带按钮的卡（飞书，`pop_pending_ask`）。每轮结尾覆盖。
        self._pending_ask: dict[str, tuple[str, list[str], list[str]]] = {}
        #: Chris 还没回答的那个举手（App 上的按钮）。别的 bot 的 inbox 轮、后台汇报轮不算 Chris 回话，
        #: 它们结束时把这份按钮恢复回去；只有 Chris 自己的下一条消息才清（2026-12-19 22:22：
        #: tommy 的 inbox 回执一来，Chris 那边的选择按钮就被新一轮的空状态冲掉了）。
        self._open_ask: dict[str, tuple[str, list[str], list[str]]] = {}
        #: user_key -> 这一轮的讲课分段计划（`_SegPlan`：段原文 ＋ 还没推的 show 卡）。
        #: `speak_reply` 取走分段念；没人取（这一轮没念）就在 `_CARD_CLAIM_S` 秒后卡片一次推完。
        self._held_cards: dict = {}
        #: user_key -> 紧接着的 `dispatch_send_files` 要省略成功提示行的 `show` 卡片附件 id（`cc-file://<id>`），
        #: 无论 `timed` 真假都在 `dispatch_ui` 记录、由 `dispatch_send_files` 一次性取走。
        self._show_card_atts: dict[str, set[str]] = {}
        #: user_key -> 多媒体讲课模式关闭时由 `dispatch_ui` 硬闸拦截的 `show` 卡配套附件 id（`dispatch_send_files` 一并丢弃）。
        self._suppressed_show_atts: dict[str, set[str]] = {}
        #: `bots/{name}.ui_card_sync`（讲课投屏分段，默认开）的缓存和上次读的时刻（monotonic）
        self._card_sync: bool = True
        self._card_sync_at: float = 0.0
        #: `bots/{name}.lecture_media`（多媒体讲课模式开关，默认开；与 `ui_card_sync` 正交）
        self._lecture_media: bool = True
        self._lecture_media_gen: int = 0
        try:
            import weakref as _weakref
            from ..app import profile as _bp

            _self_ref = _weakref.ref(self)

            def _on_lecture_media_change(bot: str, on: bool) -> None:
                inst = _self_ref()
                if inst is None:
                    _bp.remove_lecture_media_listener(_on_lecture_media_change)
                    return
                if not bot or bot == inst.bot_name:
                    inst._lecture_media = bool(on)
                    inst._lecture_media_gen = int(inst.__dict__.get("_lecture_media_gen", 0)) + 1

            _bp.add_lecture_media_listener(_on_lecture_media_change)
        except Exception:  # noqa: BLE001
            log.warning("挂讲课媒体开关监听失败：开关变化要等重启才生效", exc_info=True)
        # user_key -> asyncio.Lock (防并发 get_or_create)
        self._locks: dict[str, asyncio.Lock] = {}
        # user_key -> asyncio.Lock (整个 handle_message turn 串行化)
        # 镜像 OpenClaw 的 createSequentialQueue：避免同一用户的连续消息触发
        # 并发 worker.send (worker 内部虽然有 self._lock 保护进程，但没有超时
        # 兜底，老任务卡死会让后续消息永久等待)。
        self._user_task_locks: dict[str, asyncio.Lock] = {}
        # 单条用户消息的处理超时（秒）。超时后强制 interrupt 老任务释放 lock。
        # 默认 30 min（OpenClaw 用 ~60 min；30 min 对绝大多数 turn 足够）。
        self._user_task_timeout: float = 30 * 60.0
        # user_key -> 本次对话中已注入过的 S1 召回 row id 集合。跨轮去重：
        # 同一条历史只召回一次，越往后聊召回的都是没进过上下文的新内容。
        # session 结束/切换时清空（见 end_session / switch_session），新对话
        # 重新召回。进程重启会丢（in-memory），等价于一次新对话，可接受。
        self._recall_seen: dict[str, set[int]] = {}
        # Channel 实例引用（on_channel_ready 时设置）
        self._channel: Optional["Channel"] = None
        # 挂在这个 bot 上的所有通道：主通道（on_channel_ready）＋ 副通道（attach_channel，
        # 目前只有 LiveKit / App）。一个 bot 只有一个会话主人，所以「会话挂了哪些通道」
        # 就是这张表，不按 user_key 分。
        self._channels: list["Channel"] = []
        # 主通道的事件循环（on_channel_ready 里记下）。副通道在别的线程收消息
        # （LiveKit 在自己的 loop 里），要把处理投递到这里来跑 —— worker 只在这个 loop 上用。
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        #: 这一轮被打断了的 user_key（`interrupt_worker` / 锁超时驱逐时记，收尾时取走）。
        #: worker 自己的 `_interrupted` 标志在 send() 返回前就清了，BotCore 只能自己记。
        self._interrupted_turns: set[str] = set()
        #: 最近一次「有轮次在动」的时刻（monotonic）：handle_message 收尾、后台回复送达、
        #: 空闲轮询看到忙都会刷新。空闲兜底要安静够 `IDLE_GRACE_S` 才动 `.self_restart`。
        self._last_turn_activity: float = time.monotonic()
        self._self_restart_task: Optional[asyncio.Task] = None

    async def on_channel_ready(self, channel: "Channel"):
        """Channel 就绪时的回调。"""
        self._channel = channel
        if channel not in self._channels:
            self._channels.insert(0, channel)
        self._loop = asyncio.get_running_loop()
        # 空闲兜底：没有轮在跑时定期看一眼 `.self_restart`。Discord 断线重连会再调一次
        # on_channel_ready，已经在跑就不再起第二个。
        if self._self_restart_task is None or self._self_restart_task.done():
            self._self_restart_task = asyncio.ensure_future(self._self_restart_idle_loop())
        log.info("BotCore: channel ready")

    # ── 自重启 marker：所有轮次收尾 + 空闲兜底（逻辑本体 bot/self_restart.py） ──
    #
    # 通道自己的收尾（飞书人类消息 / inbox、Discord、钉钉）各自调主通道的
    # `check_self_restart`；不经通道收尾的轮次由这里补：
    #   - 后台汇报轮（task-notification 触发、`_deliver_bg_result` 送出）
    #   - App（LiveKit）进来、没有通道肯接、BotCore 自己跑的轮（`submit_from_channel`）
    # 再加 `_self_restart_idle_loop` 兜底：以后再有新的轮次类型漏检，最多晚几十秒。
    # 2026-12-14 23:20 / 12-15 12:2x 两次：marker 写在后台汇报轮里，一直躺到下一条人类消息。

    def _turn_running(self) -> bool:
        """有没有轮次在跑：任何 per-user 锁被占着、任何 worker 在 send、或 CLI 两轮之间自己开的那一轮还没出 result。"""
        if any(lk.locked() for lk in (getattr(self, "_user_task_locks", None) or {}).values()):
            return True
        for w in list((getattr(self, "_workers", None) or {}).values()):
            try:
                busy = w.is_busy
                if callable(busy):
                    busy = busy()
                if busy:
                    return True
                bg_open = getattr(w, "_bg_turn_open", None)
                if callable(bg_open) and bg_open():
                    return True
            except Exception:  # noqa: BLE001
                log.debug("查 worker 是否忙失败，按不忙算", exc_info=True)
                continue
        return False

    async def after_turn(self, user_key: str = "", chat_id: str = "") -> None:
        """一轮跑完（回复已发出）后调：主通道消费 `.self_restart`。永远不抛。

        还有别的轮在跑就不动 —— marker 可能是那一轮写的，它自己收尾时会读；
        这时候重启会把它的回复切掉。空闲兜底会再兜一次。
        """
        self._last_turn_activity = time.monotonic()
        ch = getattr(self, "_channel", None)
        if ch is None or self._turn_running():
            return
        try:
            await ch.check_self_restart(user_key, chat_id)
        except Exception:  # noqa: BLE001
            log.warning("轮次收尾检查自重启 marker 失败", exc_info=True)

    async def _self_restart_idle_loop(self) -> None:
        """空闲兜底：每 `IDLE_POLL_S` 秒看一次，没有轮在跑且安静够 `IDLE_GRACE_S` 才让主通道消费 marker。

        安静期是让给正常收尾的：锁一放，通道还要发回复、再自己读 marker，这几秒不能抢。
        续接目标拿不到（没有本轮 chat）由通道回退（飞书：会话主人 / 最近活跃的私聊）。
        """
        from ..bot import self_restart as _sr
        while True:
            try:
                await asyncio.sleep(_sr.IDLE_POLL_S)
                await self._self_restart_idle_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.warning("空闲检查自重启 marker 失败", exc_info=True)

    async def _self_restart_idle_tick(self) -> bool:
        """空闲兜底的一拍。返回这一拍有没有交给通道去消费。"""
        from ..bot import self_restart as _sr
        ch = getattr(self, "_channel", None)
        if ch is None or not _sr.pending(getattr(self, "_state_dir", None)):
            return False
        if self._turn_running():
            self._last_turn_activity = time.monotonic()
            return False
        if time.monotonic() - self._last_turn_activity < _sr.IDLE_GRACE_S:
            return False
        log.info("空闲兜底发现未消费的 .self_restart，交给主通道")
        await ch.check_self_restart("", "")
        return True

    # ── 一个会话（人 × bot）挂多个通道（2026-12-09 App 解耦，设计文档第 2 步） ──
    #
    # 主通道（飞书 / Discord / 钉钉 / 网页）照旧自己收消息、自己调 handle_message。
    # 副通道（LiveKit，App 的文字和按住说话）进来的用户消息走 `submit_from_channel`：
    #   ① 同步给这个会话挂着的其他通道显示（飞书画那行「📱 CloseCrab：…」）
    #   ② 有通道肯「接这一轮」（飞书：跟它自己收到的私聊走同一条处理路径 —— 命令、急停、
    #      语音模式、进度卡、回复卡、念）就交给它；没有就 BotCore 自己跑，回复交回来源通道。
    # 会话 key 由 `session_key()` 定：问主通道主人是谁（飞书：allowed_open_ids 第一个，
    # 否则最近活跃的那位），答不上来（Discord / 钉钉 / 网页）就用 App 自己的会话。

    #: 主通道认不出主人时，App 消息落到的会话 key。
    APP_SESSION_KEY = "closecrab-app"

    def attach_channel(self, channel: "Channel") -> None:
        """挂一个副通道（main.py 调）。主通道不走这里，走 on_channel_ready。"""
        if channel not in self._channels:
            self._channels.append(channel)
        log.info("BotCore: 副通道已挂上: %s", type(channel).__name__)

    @property
    def loop(self) -> Optional[asyncio.AbstractEventLoop]:
        """主通道的事件循环；主通道还没就绪时是 None。"""
        return self._loop

    def session_key(self) -> str:
        """「人 × bot」那一个会话的 user_key —— App 进来的消息认它。

        每条消息到的时候现取：飞书主人的私聊可能是启动之后才第一次出现。
        """
        for ch in self._channels:
            try:
                key = ch.session_owner()
            except Exception:
                log.debug("问通道主人失败: %s", type(ch).__name__, exc_info=True)
                key = ""
            if key:
                return key
        return self.APP_SESSION_KEY

    async def submit_from_channel(self, msg: UnifiedMessage, source: "Channel") -> None:
        """副通道进来的一条用户消息：先同步显示到其他通道，再跑这一轮。

        必须在主通道的 loop 里调（副通道用 `run_coroutine_threadsafe(..., core.loop)` 投递）。
        """
        others = [ch for ch in self._channels if ch is not source]

        # ⓪ 用户暂停着又发来新消息 ⇒ 解除暂停（同飞书那一处；飞书接这一轮时那边再调一次是空操作）。
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            try:
                from closecrab.bot.voice_client import get_client as _vc
                _vc().user_message(msg.content, f"{msg.channel_type}:{msg.metadata.get('source', '')}")
            except Exception:
                log.debug("解除暂停失败（语音栈可能没起）", exc_info=True)

        # ① 显示。打字的那条先等回显发出去再处理（聊天记录里先看到自己说的话）；
        #    按住说话的回显不挡处理 —— 实测飞书发消息约 0.85 s，串行等它会让 bot 晚 0.85 s 才开始想。
        for ch in others:
            show = self._show_user_message(ch, msg)
            if msg.metadata.get("voice"):
                asyncio.ensure_future(show)
            else:
                await show

        # ② 跑这一轮。
        for ch in others:
            try:
                if await ch.host_turn(msg):
                    return
            except Exception:
                log.warning("通道接这一轮失败，换下一个: %s", type(ch).__name__, exc_info=True)
        try:
            await self._run_app_turn(msg, source)
        finally:
            # 没有通道接、BotCore 自己跑的这一轮也要消费 `.self_restart`（通道收尾碰不到它）
            await self.after_turn(msg.user_id)

    async def _try_app_stop(self, msg: UnifiedMessage):
        """没有通道接、BotCore 自己跑的 App 那一轮（主通道是 Discord / 钉钉，或飞书还没私聊过）：
        急停词和 `/stop` 在这里拦，**拿 per-user lock 之前** —— 不然 bot 干长活时它排在 lock 后面，
        活干完才轮到它，停了等于没停。

        跟飞书 `_handle_message_async` 同一套语义：先剥 `[channel: …][当前时间: …][from: …]` 头，
        整句急停词 → 中断，没在忙就照常交给模型（飞书打字「停」也是这样）；`/stop` → 中断，
        没在忙回「当前没有正在执行的操作」。别的 `/命令` 是各通道自己的，这里不管。
        """
        from .playback_intent import ControlReply
        from .step_format import split_channel_header
        from . import stop_commands
        _, body = split_channel_header(msg.content)
        is_cmd = body.lower() == "/stop"
        if not is_cmd and stop_commands.match(body) is None:
            return None
        try:
            interrupted = bool(await self.interrupt_worker(msg.user_id))
        except Exception as e:  # noqa: BLE001
            log.error("App 急停：interrupt_worker 失败: %s", e, exc_info=True)
            return ControlReply(f"⚠️ 急停失败：{e}", action=stop_commands.STOP, ok=False)
        log.info("App 急停「%s」 interrupted=%s", body[:10], interrupted)
        if interrupted:
            return ControlReply(stop_commands.REPLY_STOPPED, action=stop_commands.STOP, ok=True)
        if is_cmd:
            return ControlReply(stop_commands.REPLY_IDLE, action=stop_commands.STOP, ok=False)
        return None

    async def _run_app_turn(self, msg: UnifiedMessage, source: "Channel") -> None:
        result = None
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            result = await self._try_app_stop(msg)
        if result is None:
            result = await self.handle_message(msg)
        if not result:
            return
        from .playback_intent import is_control_reply
        route = ""
        if not is_control_reply(result):
            # 语音模式（App 按住说话）先念：统一播放器收下的话，回复文字在它收下那一刻就推进
            # App 聊天框（ccr-<fid>），这里再发一遍就是同一句两个气泡。没收下才发文字。
            route = await self.speak_reply(msg, str(result))
        if route != "player":
            try:
                await msg.reply(str(result))
            except Exception:
                log.warning("回复交回来源通道失败: %s", type(source).__name__, exc_info=True)

    @staticmethod
    async def _show_user_message(ch: "Channel", msg: UnifiedMessage) -> None:
        try:
            await ch.show_user_message(msg.user_id, msg)
        except Exception as e:  # noqa: BLE001
            # 回显失败不挡处理（原来就是这样）。
            log.warning("同步用户消息到 %s 失败（不影响处理）: %s", type(ch).__name__, e)

    async def mirror_user_message(self, msg: UnifiedMessage, source: "Channel") -> None:
        """主通道里主人自己发的一条（飞书私聊），同步显示到副通道（App）。不挡处理。

        Chris 12-09 20:55：App 说的话飞书看得见，飞书说的话 App 里什么都没有 —— 补上反方向。
        """
        for ch in self._channels:
            if ch is not source:
                asyncio.ensure_future(self._show_user_message(ch, msg))

    async def finish_reply(self, msg: UnifiedMessage, result: str, source: "Channel",
                           shown: Optional[str] = None, *, speech: Optional[str] = None,
                           origin: str = "") -> str:
        """主通道显示完一轮回复之后调：先按语音模式念（`speak_reply`），
        `shown` 给了（这一轮是主人在主通道私聊里发的，或 inbox 触发的）就再同步到其他通道。

        念了且统一播放器收下的，回复文字在播放器收下那一刻就推进 App（`publish_reply_text`，不等轮到它念），
        这里再发一遍就是同一句两个气泡，所以只在没进播放器时发。
        `speech` 透传给 `speak_reply`（inbox 那条路用）；`origin` 是这一轮从哪条路来的，
        不给就取 `msg.metadata["source"]`，再不行用 `msg.channel_type`。
        """
        route = await self.speak_reply(msg, result, speech=speech)
        if shown and route != "player":
            origin = origin or str(msg.metadata.get("source") or "") or msg.channel_type
            await self.broadcast_external("reply", shown, source, origin=origin,
                                          user_key=msg.user_id)
        return route

    async def broadcast_external(self, kind: str, text: str, source: Optional["Channel"], *,
                                 sender: str = "", origin: str = "inbox", human: bool = False,
                                 user_key: str = "") -> None:
        """一件在 `source` 通道里发生的事，显示到会话挂着的**其他**通道（2026-12-10）。

        Chris 的口径：inbox 消息本身触发一个新 turn；往哪个通道显示只是显示流的岔路，
        谁开着就给谁推，飞书和 LiveKit 对等。所以扇出写在这一处，通道只管画
        （`Channel.show_external`）：

            incoming  收到的指令 / 消息（`sender` 谁发的，`human` 是不是真人）
            reply     bot 的回复
            notice    进度 / 回执

        现在 inbox 还是由主通道（飞书 / Discord）收、在那条路上「开岔」调这里；
        长期结构是 inbox 由 BotCore 持有、通道只管显示，到时调用点挪进来、这个函数不用变。
        单个通道显示失败只记一笔，不挡别的通道、不挡这一轮。
        """
        if not text or not text.strip():
            return
        channels = list(getattr(self, "_channels", None) or [])
        if not any(ch is not source for ch in channels):
            return
        uk = user_key or self.session_key()
        for ch in channels:
            if ch is source:
                continue
            try:
                await ch.show_external(uk, kind, text, sender=sender, origin=origin, human=human)
            except Exception as e:  # noqa: BLE001
                log.warning("%s 同步到 %s 失败: %s", kind, type(ch).__name__, e)

    async def notify_session(self, user_key: str, text: str, source: "Channel",
                             spoken: str = "") -> None:
        """副通道里发生了一件要让人知道的事（例如「App 的语音没识别出来」），同步到其他通道显示。

        `spoken` 非空：再念一句（要带情绪标签，见 `speak_text`）。
        """
        for ch in self._channels:
            if ch is source:
                continue
            try:
                await ch.show_notice(user_key, text)
            except Exception as e:  # noqa: BLE001
                log.warning("提示同步到 %s 失败: %s", type(ch).__name__, e)
        if spoken:
            try:
                await self.speak_text(spoken, user_key=user_key)
            except Exception as e:  # noqa: BLE001
                log.warning("提示念不出来: %s", e)

    # ── 说话（2026-12-09 App 解耦第 3 步：从飞书通道挪到 BotCore）────────────
    #
    # 念不念、念哪段，看消息上的「语音模式」标记 `metadata["speech"]`（见 core/speech.py）。
    # 念就调 Voice Client（`get_client().say_route / say`）。通道不再直接调 Voice Client：
    # 念了之后 BotCore 告诉每个通道「这段 fid 在播」（`Channel.on_bot_speech`），
    # 通道自己决定要不要画点什么（飞书：播放控制卡片 + 进度卡片）。

    _SPEECH_ALT_MAX = 32

    def _split_display(self, text: str) -> str:
        """`<display>` 块：返回给各通道显示的那份（去标签留内容），念的那份（块整个删掉）按显示文字记下，
        `speak_reply` → `_speech_source` 换回来。没有标签原样返回。"""
        from .display_tags import has_tags, split
        if not has_tags(text or ""):
            return text
        shown, spoken = split(text)
        from collections import OrderedDict
        alt = getattr(self, "_speech_alt", None)
        if alt is None:
            alt = self._speech_alt = OrderedDict()
        alt[shown] = spoken
        alt.move_to_end(shown)
        while len(alt) > self._SPEECH_ALT_MAX:
            alt.popitem(last=False)
        return shown

    def _speech_source(self, result: str) -> str:
        """显示文字 → 念的原文（去掉 `<display>` 块的那份）；没记过就是它自己。"""
        alt = getattr(self, "_speech_alt", None) or {}
        return alt.get(result, result)

    async def speak_reply(self, msg: UnifiedMessage, result: str, *,
                          speech: Optional[str] = None) -> str:
        """一轮回复显示完之后调：按 `msg.metadata["speech"]` 决定念不念、念哪段。

        `speech` 给了就用它、不看 metadata —— 给那些「回复要念、但这一轮原来没有中间播报」
        的路（飞书 inbox 派活、卡片按钮答案、后台回报）：标记挂到 metadata 上会顺带装上中间播报。
        返回哪条路收下了（``"player"`` / ``"zello"`` / ``""``），见 `speak_text`。
        通道显示完回复再调它（飞书：回复卡片 patch 完之后），声音和画面的先后照旧。

        这一轮有讲课分段计划（`dispatch_ui` 按 show 卡切的）且整段念：每段各自交给播放器（`_speak_segments`）。
        """
        from .speech import SPEECH_VOICE, is_inbox_turn, pick_reply_display, pick_reply_speech
        plan = self._take_held_cards(msg.user_id)
        mode = speech if speech is not None else msg.metadata.get("speech")
        # 别的 bot 经收件箱派来的这一轮：最终回复只显示、不念（Chris 2027-01-01 13:03 —— 满屏提交号、
        # 文件名、类名念出来没法听）。返回 "" ⇒ 调用方照「没进播放器」把文字发出去（`finish_reply` 扇给 App 一行
        # `ccm-`，影子 source=inbox、spoken=false）。发件人叫 chris、以 -voice 结尾的也照 bot 算，见 `is_inbox_turn`。
        if is_inbox_turn(msg):
            log.info("收件箱触发的这一轮：回复只显示不念（%d 字）", len(result or ""))
            if plan is not None:
                self._release_cards(plan.cards, "收件箱轮不念")
            return ""
        if plan is not None:
            if mode == SPEECH_VOICE:
                try:
                    route = await self._speak_segments(msg, plan, mode)
                except Exception:  # noqa: BLE001
                    log.warning("讲课分段失败，退回整段念", exc_info=True)
                    route = None
                if route is not None:
                    return route
            self._release_cards(plan.cards, "这一轮不分段")
        # `<display>` 块（2027-01-01）：统一出口已经把标签剥掉、念的那份另记着（`_split_display`），这里换回来。
        text = pick_reply_speech(self._speech_source(result or ""), mode)
        if not text:
            return ""
        # 显示和念分两份（Chris 12-21 22:34：语音模式回复里的代码块 App 里一行都没有）：
        # 念的照旧过滤，推 App 的是跟飞书卡片同一份的完整回复，见 `pick_reply_display`。
        display = pick_reply_display(result or "", mode) or None
        return await self.speak_text(text, user_key=msg.user_id, msg=msg, display=display)

    @staticmethod
    def _clean_segment(raw: str, hide_ids=()) -> str:  # noqa: ANN001
        """一段原文过一遍 `_handle_message_locked` 在 `dispatch_ui` 之后对整条回复做的剥离（`<send-file>` → 提示行、
        `<react>`）。这里只取文字，不再发文件、不再挂表情（整条回复那一遍已经做过）。
        `hide_ids`：`show` 卡片引用的 att id，成功时不印「📎 已发到 App：…」，校验失败仍保留「⚠️ 没发 …」。"""
        from . import reactions
        from .send_file import parse
        try:
            t = parse(raw or "", hide_ids=hide_ids).text
        except Exception:  # noqa: BLE001
            log.debug("解析 <send-file> 失败，只剥标签", exc_info=True)
            from .send_file import strip
            t = strip(raw or "")
        return reactions.strip(t)

    async def _speak_segments(self, msg: UnifiedMessage, plan: "_SegPlan", mode: str) -> Optional[str]:
        """讲课投屏分段（`closecrab/ui/card_timing.py`）：每段一个 fid，各自交给播放器（马上开始合成，后面的段在前面播的
        时候就合成好），文字先不推；登记一条 `Chain`，播放器每段结束时按顺序放出「下一节的卡 ＋ 这一节的文字」。
        一张卡 ＝ 一节的开头（第一张卡之前是前言段，不带卡）；每节的 TTS 合成完，录音挂进这一节的卡（`_HeldCard.attach_audio`）。

        返回 ``"player"``；播放器没收下第一段（没有语音出口）返回 None —— 调用方退回整段念、卡片走老路。"""
        from .speech import keep_tagged_paragraphs_for_tts, pick_reply_display, pick_reply_speech
        from .display_tags import DisplayFilter
        from .line_ids import new_line_body
        from closecrab.ui import card_timing
        # 1) 段 → (念的, 显示的)；没字可念的段（例如整段是代码块）文字并进前一段（没有前一段就并进后一段）
        #    段是 `dispatch_ui` 按卡切的原文，`<display>` 标签还在，而且开闭可能落在两段里 —— 用流式过滤器按顺序过。
        steps: list = []                     # ("seg", 念, 显示, fid) / ("card", _HeldCard)
        carry = ""
        f_speak, f_show = DisplayFilter(False), DisplayFilter(True)
        last_text = max((k for k, it in enumerate(plan.items) if not isinstance(it, _HeldCard)), default=-1)
        for k, it in enumerate(plan.items):
            if isinstance(it, _HeldCard):
                steps.append(("card", it))
                continue
            raw_sp, raw_dp = f_speak.feed(it or ""), f_show.feed(it or "")
            if k == last_text:
                raw_sp, raw_dp = raw_sp + f_speak.flush(), raw_dp + f_show.flush()
            t = self._clean_segment(raw_dp, hide_ids=plan.card_atts)
            if not t.strip():
                continue
            t_sp = self._clean_segment(raw_sp, hide_ids=plan.card_atts)
            sp = keep_tagged_paragraphs_for_tts(pick_reply_speech(t_sp, mode) or "") if t_sp.strip() else ""
            dp = pick_reply_display(t, mode) or sp
            if not sp.strip():
                prev = next((i for i in range(len(steps) - 1, -1, -1) if steps[i][0] == "seg"), None)
                if prev is not None:
                    k, s0, d0, f0 = steps[prev]
                    steps[prev] = (k, s0, (d0 + "\n\n" + dp).strip(), f0)
                else:
                    carry = (carry + "\n\n" + dp).strip()
                continue
            if carry:
                dp, carry = (carry + "\n\n" + dp).strip(), ""
            steps.append(("seg", sp, dp, new_line_body()))
        segs = [x for x in steps if x[0] == "seg"]
        if not segs:
            return None
        turn_log = str((msg.metadata.get("turn_log") if msg is not None else "") or "")
        from ..bot.voice_client import get_client
        vc = get_client()

        unspoken: set = set()                # 没进播放器的段（文字照样按顺序出，影子 spoken=false）

        def _text_emit(fid: str, dp: str):  # noqa: ANN202
            def go() -> None:
                from ..voice import livekit_out
                livekit_out.publish_reply_text(dp, fid, log=turn_log, queued=True, spoken=fid not in unspoken)
            return go

        chain = card_timing.bind([
            card_timing.Step(emit=_text_emit(x[3], x[2]), fid=x[3], label=f"段 {x[3]}") if x[0] == "seg"
            else card_timing.Step(emit=(lambda c=x[1]: (setattr(c, "done", True), c.push(now=True))),
                                  label=f"卡 {x[1].sid}")
            for x in steps])
        # 卡 ＝ 这一节的开头：紧跟在卡后面的那一段就是这一节的讲解；建卡阶段即把 `stage{deck,fid,idx,total,...}`
        # 绑定到每张 show 卡（不等 TTS 合成完），并登记音频回调。交给播放器之前登记，合成再快也接得住。
        audio_fids = []
        total_cards = sum(1 for x in steps if x[0] == "card")
        card_idx = 0
        for i, x in enumerate(steps):
            if x[0] != "card":
                continue
            card_idx += 1
            c = x[1]
            fid_k = steps[i + 1][3] if (i + 1 < len(steps) and steps[i + 1][0] == "seg") else ""
            if c.store is not None:
                try:
                    e = c.store.get(c.sid)
                    if e is not None:
                        from closecrab.ui import cards as ui_cards
                        stage = ui_cards.show_stage_payload(
                            ui_cards.UICard.from_dict(e.spec),
                            deck=turn_log, fid=fid_k, idx=card_idx, total=total_cards,
                        )
                        if stage:
                            c.store.set_stage(c.sid, stage)
                except Exception:  # noqa: BLE001
                    log.debug("绑定 show 卡 stage 元数据失败 %s", c.sid, exc_info=True)
            if fid_k:
                card_timing.want_audio(fid_k, lambda pcm, c=c, f=fid_k: c.attach_audio(f, pcm))
                audio_fids.append(fid_k)
        # 前言段是空的（第一节就是卡）：卡先推出去，再开始讲
        card_timing.lead(chain)
        # 2) 交给播放器：第一段不进播放器 ⇒ 整个退回老路
        for n, (_k, sp, dp, fid) in enumerate(segs):
            try:
                route = vc.say_route(sp, fid=fid, zello_fallback=False, turn_log=turn_log, display=dp,
                                     publish_text=False, feishu_card=(n == 0))
            except Exception:  # noqa: BLE001
                log.debug("say_route 失败", exc_info=True)
                route = ""
            if route != "player":
                if n == 0:
                    card_timing.cancel(chain)
                    card_timing.drop_audio(audio_fids)
                    return None
                unspoken.add(fid)
                card_timing.finish(fid, "没进播放器")      # 文字照样按顺序出，只是没声音
        log.info("讲课分段：%d 段、%d 张卡，fid=%s", len(segs), len(plan.cards), [x[3] for x in segs])
        card_timing.start(chain)
        # 3) 告诉各通道「这段在播」：同一条回复只报一次（飞书只挂一张播放控制卡）
        live = False
        try:
            from .speech import heard_live
            ls = vc.live_listeners()
            live = heard_live(streaming=True, zello_took=False, discord_connected=bool(ls.get("discord")),
                              livekit_listener=bool(ls.get("livekit")))
        except Exception:  # noqa: BLE001
            log.debug("判断语音听众失败，按没人听处理", exc_info=True)
        spoken = "\n\n".join(x[1] for x in segs)
        for ch in list(self._channels):
            try:
                await ch.on_bot_speech(msg.user_id, spoken, fid=segs[0][3], heard_live=live, msg=msg)
            except Exception:  # noqa: BLE001
                log.exception("通知通道「这段在播」失败: %s", type(ch).__name__)
        return "player"

    async def speak_text(self, text: str, *, user_key: str = "",
                         msg: Optional[UnifiedMessage] = None,
                         display: Optional[str] = None) -> str:
        """念一段（正式回复那一档：带 fid，落盘可重播、上进度条、推 App）。

        原来是飞书的 `_send_voice_summary` 前半段，一个字没改：先滤（只念带情绪标签的段落，
        漏标签的补 [casually]）→ 新 fid → `say_route` → 判有没有真人在流式听 →
        告诉各通道「这段在播」。返回哪条路收下了：``"player"``（统一播放器，App 的回复
        文字和整段音频也由它推）/ ``"zello"`` / ``""``（一个出口都不在线）。

        `display`：推 App 聊天框 / 影子行的那份文字（完整回复，含代码块 / 表格）。
        不给就跟原来一样用念的那份（过滤后的）—— 提示、后台回报这些本来就只有一份。
        """
        from .speech import heard_live, keep_tagged_paragraphs_for_tts
        from .display_tags import drop_blocks
        text = keep_tagged_paragraphs_for_tts(drop_blocks(text or ""))
        if not text or not text.strip():
            return ""
        from .line_ids import new_line_body
        fid = new_line_body()  # 这次播报的 buffer 标识 (落盘 + 重播)；毫秒 ＋ 随机，同一毫秒两段不撞（S1）
        # 这段回复属于哪一轮（`_handle_message_locked` 记在消息上）。不是某一轮的回复
        # （后台子 agent 跑完的回报、提示）就是空串 —— App 认作「不属于任何一轮」，不拿它去猜。
        turn_log = str((msg.metadata.get("turn_log") if msg is not None else "") or "")
        route = ""
        vc = None
        try:
            from ..bot.voice_client import get_client
            vc = get_client()
            route = vc.say_route(text, fid=fid, turn_log=turn_log, display=display)
        except Exception:
            log.debug("say_route 失败", exc_info=True)
        streaming = route == "player"
        zello_took = route == "zello"
        if zello_took:
            log.info("Voice summary via Zello (Discord offline, fid=%s)", fid)
        # 「播放器收下了」≠「有人听见了」—— 判据在 `speech.heard_live()` 里。
        discord_on = livekit_listener = False
        if streaming and vc is not None:
            try:
                ls = vc.live_listeners()
                discord_on, livekit_listener = bool(ls.get("discord")), bool(ls.get("livekit"))
            except Exception:
                log.debug("判断语音听众失败，按没人听处理", exc_info=True)
        live = heard_live(streaming=streaming, zello_took=zello_took,
                          discord_connected=discord_on, livekit_listener=livekit_listener)
        for ch in list(self._channels):
            try:
                await ch.on_bot_speech(user_key, text, fid=fid, heard_live=live, msg=msg)
            except Exception:
                log.exception("通知通道「这段在播」失败: %s", type(ch).__name__)
        if not live:
            log.info("Voice summary: 没人在流式听，不再补发飞书语音（user=%s）", user_key[:12])
        return route

    async def _speak_hint(self, msg: UnifiedMessage, text: str) -> None:
        """中间步骤的低优先级播报（开场白、工具提示）。**正式回复在播的时候整条丢掉。**

        Chris 2026-09-22 08:25：
        「长的播报代表他正在忙着；中间那个步骤的语音是为了在闲着的时候
         告诉我他正在干活。所以有语音播报的时候，不需要中间步骤的输出。」

        闸门只此一份，问过了再分给各路（统一播放器 ＋ 通道自己的路，例如飞书那条
        LiveKit broadcast page）—— 复制一份迟早分叉，表现是「有时候挡得住有时候挡不住」。
        无 fid ＝ 只出声那一档：不落盘、不可回放、不占进度条。中间播报原来就不走 Zello 独立路径。
        开场白里的 `<display>` 块不念（`drop_blocks`）。
        """
        from .display_tags import drop_blocks
        text = drop_blocks(text or "")
        if not text or not text.strip():
            return
        try:
            from ..bot.voice_client import get_client
            ok, why = get_client().hint_allowed()
        except Exception:
            # 问不到就照原样放行 —— 闸门坏掉不该让中间播报整个哑掉。
            log.debug("问 hint_allowed 失败，中间播报照常放行", exc_info=True)
            ok, why = True, ""
        if not ok:
            log.info("中间播报丢弃（%s）: %s", why, text[:30])
            return
        try:
            from ..bot.voice_client import get_client
            get_client().say(text, zello_fallback=False)
        except Exception:
            log.debug("中间播报交给 Voice Client 失败", exc_info=True)
        for ch in list(self._channels):
            try:
                await ch.on_bot_speech(msg.user_id, text, fid="", heard_live=False, msg=msg)
            except Exception:
                log.debug("中间播报通知通道失败: %s", type(ch).__name__, exc_info=True)

    def _voice_hint_callbacks(self, msg: UnifiedMessage):
        """语音模式这一轮的两个中间播报回调：工具提示（同 tool 连发 ≥2 次跳过）、开场白。"""
        last_tool = [None]
        repeat = [0]

        async def on_tool_use(tool_name: str, _tool_input: dict):
            if tool_name == last_tool[0]:
                repeat[0] += 1
                if repeat[0] >= 2:
                    return
            else:
                last_tool[0] = tool_name
                repeat[0] = 0
            try:
                from ..bot.tool_voice_phrases import pick_tool_voice_phrase
                phrase = pick_tool_voice_phrase(tool_name)
            except Exception as e:
                log.debug(f"pick_tool_voice_phrase failed: {e}")
                return
            if not phrase:
                return
            log.info(f"text-voice broadcast hint: tool={tool_name} → {phrase!r}")
            await self._speak_hint(msg, phrase)

        async def on_voice_opening_text(text: str):
            # 兜底：中途开场白是「先说一句我在干嘛」，不会有几千字。超长的多半
            # 是混进流里的非回复文本（后台 agent 的报告），念出来就是十几分钟
            # 噪音（2026-11-06：5504 字念了 16 分半）。不念，留给最终回复。
            if len(text) > 2000:
                log.warning(f"text-voice broadcast opening skipped: {len(text)}c "
                            f"too long for an opener: {text[:60]!r}")
                return
            log.info(f"text-voice broadcast opening: {text[:60]!r}")
            await self._speak_hint(msg, text)

        return on_tool_use, on_voice_opening_text

    async def _acquire_user_task_lock(self, user_key: str) -> asyncio.Lock:
        """获取 per-user 任务串行化 lock，老任务卡死则强制 evict。

        语义对齐 OpenClaw createSequentialQueue：
        - 同一用户的多条消息按 FIFO 顺序处理
        - 任一任务持有 lock 超过 _user_task_timeout 秒 → log + interrupt worker
        - interrupt 让 worker.send() 返回，老任务自然释放 lock，新任务能拿到
        - 强制 evict 后再用 10s 兜底拿 lock；仍拿不到说明出大问题，直接抛
        """
        lock = self._user_task_locks.setdefault(user_key, asyncio.Lock())
        try:
            await asyncio.wait_for(
                lock.acquire(), timeout=self._user_task_timeout,
            )
            return lock
        except asyncio.TimeoutError:
            log.warning(
                f"User task lock timeout ({self._user_task_timeout}s) for "
                f"{user_key}, evicting stale task by interrupting worker"
            )
            worker = self._workers.get(user_key)
            if worker and worker.is_alive():
                self._interrupted_turns.add(user_key)
                try:
                    await worker.interrupt()
                except Exception as e:
                    log.warning(f"Worker interrupt during eviction failed: {e}")
            await asyncio.wait_for(lock.acquire(), timeout=10.0)
            log.info(f"Lock acquired after evicting stale task for {user_key}")
            return lock

    async def handle_message(self, msg: UnifiedMessage) -> str:
        """处理来自 Channel 的消息，路由到对应 Worker。

        Returns:
            Worker 的回复文本
        """
        import time as _t
        _hm_t0 = _t.monotonic()
        user_key = msg.user_id
        on_progress = msg.metadata.get("on_progress")
        on_tui_step = msg.metadata.get("on_tui_step")

        def _finish_fast_app_line() -> None:
            _al = str(msg.metadata.get("app_line") or "")
            if not _al:
                return
            try:
                from closecrab.core import app_queue as _aq
                if _aq.state(_al) == _aq.QUEUED and _aq.start(_al):
                    _aq.finish(_al)
            except Exception:  # noqa: BLE001
                log.debug("App 排队状态收尾失败", exc_info=True)

        # 播放控制口令（暂停/继续/重播/前进/后退）直通播放器，不进模型。
        # 必须在拿 per-user lock **之前**：bot 干长活时 lock 被占着，口令要立刻生效。
        # web 是对外 channel（没有语音），bot 间派活（team）也不是人在发口令，都不拦。
        # 回执是 ControlReply，channel 见到它只发文字、不进 TTS，见 playback_commands。
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            from closecrab.bot.playback_commands import try_handle as _try_playback_cmd
            _pb_reply = _try_playback_cmd(msg.content)
            if _pb_reply is not None:
                _finish_fast_app_line()
                log.info("[handle_message] 播放口令直通: %s (%.0fms)",
                         _pb_reply.action, (_t.monotonic() - _hm_t0) * 1000)
                return _pb_reply

        # `/cardsync on|off|status` 与 `/lecture`（及 `/lon` `/loff` `/lstatus`）：飞书 / App 都从这里进来，不进模型、不出声。
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            try:
                _cs = await self._try_card_sync_command(msg.content)
            except Exception:  # noqa: BLE001
                log.warning("/cardsync 处理失败", exc_info=True)
                _cs = None
            if _cs is not None:
                _finish_fast_app_line()
                from closecrab.core.playback_intent import ControlReply
                return ControlReply(_cs, action="cardsync", ok=True)
            try:
                _lm = await self._try_lecture_command(msg.content)
            except Exception:  # noqa: BLE001
                log.warning("/lecture 处理失败", exc_info=True)
                _lm = None
            if _lm is not None:
                _finish_fast_app_line()
                from closecrab.core.playback_intent import ControlReply
                return ControlReply(_lm, action="lecture", ok=True)
        try:
            await self.refresh_card_sync()
        except Exception:  # noqa: BLE001
            log.debug("刷新 ui_card_sync / lecture_media 失败", exc_info=True)

        log.info("[handle_message] 等 lock: user=%s channel=%s", user_key[:12], msg.channel_type)
        lock = await self._acquire_user_task_lock(user_key)
        log.info("[handle_message] lock 拿到: %.0fms", (_t.monotonic() - _hm_t0) * 1000)
        # App 发来、在锁上排过队的那条：排队期间被主人取消了就不交给 bot（`app_queue`，按行 id）。
        app_line = str(msg.metadata.get("app_line") or "")
        from closecrab.core import app_queue as _app_queue
        if app_line and not _app_queue.start(app_line):
            lock.release()
            log.info("[handle_message] 排队中被取消，不交给 bot: %s", app_line)
            # 完全静默（jarvis 12-17 01:3x 定）：空串 ⇒ App 那条路不回复、飞书那条路删掉进度卡不发消息；
            # App 气泡上已经写着「已取消」。
            return ""
        if app_line:
            _app_queue_state(app_line, "submitted")
        try:
            return await self._handle_message_locked(
                msg, user_key, on_progress, on_tui_step,
            )
        finally:
            if app_line:
                _app_queue.finish(app_line)
            self._last_turn_activity = time.monotonic()
            try:
                lock.release()
            except RuntimeError:
                pass

    async def _handle_message_locked(
        self,
        msg: UnifiedMessage,
        user_key: str,
        on_progress,
        on_tui_step,
    ) -> str:
        worker = await self._get_or_create_worker(user_key)
        # Track turn duration for finalize-time persistence to firestore.
        _turn_start = asyncio.get_event_loop().time()
        # 上一轮（或不经 BotCore 的后台轮）留下的「被打断」标记不算这一轮的。
        self._interrupted_turns.discard(user_key)

        # 异常重启后第一条消息：加前缀让 CC 跳过旧 teammate 上下文
        # `original_user_text` 是用户的原话（永不变），用于 firestore log doc
        # 和 SessionIndex 持久化；`content` 是可能被 dirty restart / S1 recall
        # 修改后的版本，仅传给 worker.send()。分离两者防止递归污染：如果把
        # 拼了 recall block 的 content 写回 db，下次 backfill 会把 recall
        # block 再灌进 SessionIndex，下次 recall 又命中自己 → 雪球。
        original_user_text = msg.content
        content = msg.content
        dirty_flag = self._state_dir / ".dirty_restart"
        if dirty_flag.exists():
            content = (
                "[System: Bot was restarted due to a crash. "
                "Any previous undelivered teammate messages in context are stale. "
                "Ignore them and focus only on the user's message below.]\n\n"
                + content
            )
            dirty_flag.unlink()
            log.info("Dirty restart detected, prefixed user message with stale context warning")

        # S1 Background Review: auto-recall relevant history from FTS5
        # index and prepend as a context block. Silent-skip on any failure
        # so this can never block the worker.send() path.
        # 短消息 (<30 字纯文本) 跳过 S1 — 语音模式简单问题不需要跨 session 记忆
        from closecrab.core.step_format import pure_user_text as _pure_user_text
        _pure_text = _pure_user_text(original_user_text)
        _skip_s1 = len(_pure_text) < 30
        if _skip_s1:
            log.info("S1 recall skipped: short message (%d chars < 30)", len(_pure_text))
        else:
            try:
                from closecrab.infra.session_recall import recall_history
                loop = asyncio.get_event_loop()
                seen_ids = self._recall_seen.setdefault(msg.user_id, set())
                recall_block = await loop.run_in_executor(
                    None,
                    lambda: recall_history(
                        self.bot_name,
                        msg.user_id,
                        original_user_text,
                        limit=5,
                        days=60,
                        exclude_ids=seen_ids,
                    ),
                )
                if recall_block:
                    content = recall_block + "\n\n---\n\n" + content
                    log.info(
                        "S1 recall: injected %d chars (%d history lines)",
                        len(recall_block),
                        recall_block.count("\n"),
                    )
            except Exception as e:
                log.debug("S1 recall skipped: %s", e)

        # 多媒体讲课模式关闭时：仅在送给 worker 的 `content` 前注入轮次级纯语音指令，
        # 不污染 `original_user_text` / Firestore 日志 / S1 召回，免重启即时生效。
        content = self._apply_lecture_media_directive(content, msg)

        on_input_needed = msg.metadata.get("on_input_needed")

        on_log = msg.metadata.get("on_log")

        # 流式回复：每次 LLM turn 输出 text 时 fire（delta, accumulated_full）。
        # 用于 channel 在原地刷新卡片，让用户看到回复"打字机式"逐段填充，而
        # 不是等 30 秒后突然 pop 一大段。仅 Claude Code worker 支持（其他 worker
        # 没接 on_text_chunk 也无害——参数会被 **_kwargs 吃掉）。
        on_text_chunk = msg.metadata.get("on_text_chunk")

        # voice 路径专用: 每次 Claude 触发一个 tool_use 时调一句, 让 voice
        # 模式可以"边跑边话痨" (例如调 Bash → 念"命令跑起来啦"给用户)。
        # callback 签名: async (tool_name: str, tool_input: dict) -> None
        # Channel 自己负责选模板 + 跨 loop 推 ChatChunk + 去重, BotCore 只
        # 负责精准在 tool_use 时刻 fire。
        on_tool_use = msg.metadata.get("on_tool_use")

        # voice 路径专用: Claude 在第一个 tool_use 之前输出的第一段 text
        # (开场白如"好我去查")立刻 fire callback, voice 让 TTS 抢先念。
        # 这是物理上比 tool hint 更早的信号 (Claude 总是先文字后 tool),
        # 用户体验上接近"立刻应答"。
        # callback 签名: async (text: str) -> None
        #
        # 触发条件: 缓存第一段 text, *仅* 在后续真的见到 tool_use 时才 fire。
        # 关键: 没 tool_use 的简单问答场景 (例如"现在几点"), 整段回复就是 final,
        # 不该 fire opening — 否则 voice 会先念 opening 再念 final 一次, 重复。
        # 由 final chunk (step 5) 唯一负责推 TTS。
        on_voice_opening_text = msg.metadata.get("on_voice_opening_text")
        # 语音模式（`metadata["speech"] == "voice"`）的中间播报由 BotCore 自己念
        # （2026-12-09 从飞书通道挪过来）。通道显式给了回调就用通道的。
        from .speech import SPEECH_VOICE
        if msg.metadata.get("speech") == SPEECH_VOICE and not (on_tool_use or on_voice_opening_text):
            on_tool_use, on_voice_opening_text = self._voice_hint_callbacks(msg)
        _voice_open_state = {
            "text_pushed": False,        # opening 已 fire (避免重复 fire)
            "tool_use_seen": False,      # 标记已经见到 tool_use
            "pending_opening": "",       # 缓存的第一段 text, 等 tool_use 来才 fire
            "pending_raw": "",           # 流式碎片攒的开场白原文（见到 tool_use 时才成 pending_opening）
        }

        # 收集中间步骤用于 Firestore 日志
        steps: list[str] = []

        # 实时日志：对话开始时创建 log doc，每个 step 实时追加
        # fire-and-forget: 不阻塞 worker.send()，后台写 Firestore
        log_ref = None
        _log_create_fut = None
        if self._db:
            try:
                from google.cloud.firestore import SERVER_TIMESTAMP
                log_ref = self._db.collection("bots").document(self.bot_name).collection("logs").document()
                loop = asyncio.get_event_loop()
                _log_data = {
                    "timestamp": SERVER_TIMESTAMP,
                    "session_id": worker.session_id or "",
                    "user": original_user_text[:5000],
                    "assistant": "",
                    "source": msg.channel_type,
                    "status": "running",
                    "steps": [],
                }
                _log_ref = log_ref
                _log_create_fut = asyncio.ensure_future(
                    loop.run_in_executor(None, lambda: _log_ref.set(_log_data)))
                log.info(f"Live log doc created: {log_ref.id}")
            except Exception as e:
                log.warning(f"Failed to create live log doc: {e}")
                log_ref = None

        # 这一轮的日志 id：App 步骤详情页靠它认「这一轮」、调 `cc.turn.steps` 拉完整步骤。
        # 没开 Firestore 时也给一个（只在内存里，`mem-` 开头），App 照样能看正在跑的这一轮。
        import uuid as _uuid
        turn_log_id = log_ref.id if log_ref is not None else f"mem-{_uuid.uuid4().hex[:20]}"
        # 记到消息上：这一轮的回复交给播放器 / App 时（`speak_text` → `publish_reply_text`）带上它，
        # App 按它把回复气泡挂到这一轮的「步骤」图标上，不再按到达先后猜（2026-12-14）。
        if isinstance(msg.metadata, dict):
            msg.metadata["turn_log"] = turn_log_id
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        _turn_store = _get_turn_store()
        self._ensure_turn_store_loader(_turn_store)

        # App 底部那行小灰字（cc.status）：开始时刻给出去，耗时由 App 自己算。
        # 过程中只在 ctx / 轮次变了时再发（`_on_step` 里，这里先限一道 1 秒、livekit_out 再限 3 秒）。
        import time as _time
        _status_started = _time.time()
        _status_last = [0.0]
        try:
            from closecrab.core.app_status import build_app_status as _bas
            _st0 = _bas(self.get_context_usage(user_key), busy=True, started_at=_status_started)
        except Exception:
            log.debug("构造 App 状态快照失败，用空快照", exc_info=True)
            _st0 = {}
        _turn_store.begin(turn_log_id, task=_pure_text, started=_status_started,
                          worker=_st0.get("worker", ""), model=_st0.get("model", ""))

        # 这一轮 bot 在忙什么 —— 发给 iOS 那块大屏。
        # **纯逻辑对象，不碰 IO**，发送在下面 `_publish_bot_state` 里，
        # 而且发不出去不影响这一轮（那一路是旁路）。
        # （2026-12-14 挪到建日志之后：第一份快照就要带上 `log`。）
        from closecrab.core.agent_state import AgentState
        agent_state = AgentState()
        # 这一轮的「任务」就是用户那句话（去掉 channel / 时间那些前缀）。
        agent_state.begin_turn(task=_pure_text)
        agent_state.log = turn_log_id
        # 别的 bot 派来的（inbox）不算 Chris 回话：他没回答的那个举手留着，这一轮结束时恢复。
        _from_bot = "[from: Inbox" in (msg.content or "")[:300]
        if not _from_bot:
            self._open_ask.pop(user_key, None)
        # 上一轮还在跑的后台子 agent 接过来（它在这一轮里跑完时，通知要对得上它），
        # 并且记下这一轮的状态 —— 这一轮结束后，两轮之间的子 agent 事件由它收（`_on_idle_sub_event`）。
        agent_state.adopt_background(getattr(self, "_last_agent_state", None))
        self._last_agent_state = agent_state

        def _publish_bot_state() -> None:
            try:
                from closecrab.bot.voice_client import get_client
                get_client().publish_state(self._state_snapshot(agent_state))
            except Exception:
                # ⚠️ 状态显示坏了**绝不能**影响回答。这里吞掉是故意的，
                #    但要留一行 debug —— 悄悄不发和「发了没人收」得分得开。
                log.debug("发 bot 状态失败", exc_info=True)

        _publish_bot_state()
        self.publish_app_status(user_key, busy=True, started_at=_status_started)
        # 这一轮的短标题：后台调小模型，**不等它**，回来再补推一份状态（见 `_spawn_turn_title_task`）。
        self._spawn_turn_title_task(original_user_text, turn_log_id, agent_state, log_ref, _log_create_fut)

        async def _on_step(d: dict):
            # ⭐ 先喂状态机再做别的。它是纯逻辑、不会抛，放最前面是为了
            #    **哪怕后面的格式化出问题，状态也已经更新过了**。
            try:
                if agent_state.on_event(d):
                    _publish_bot_state()
                    if d.get("_polled"):
                        self._publish_state_later(agent_state)
            except Exception:
                log.debug("状态机吃事件出错", exc_info=True)
            # 子 agent 归哪一轮：新派的记下 agentId；SendMessage 恢复的对回原来的 Agent 调用
            # （重启过、派它的那一轮不在内存里了，就归这一轮），状态机里的钥匙也改回去（2026-12-14 16:11）。
            if d.get("type") == "system" and d.get("subtype") == "task_started":
                try:
                    from closecrab.core import turn_steps as _ts
                    _orig = _ts.note_task_started(_ts.get_store(), d, turn_log_id,
                                                  lookup=self._transcript_agent_lookup(worker))
                    if _orig:
                        log.info("子 agent %s 被恢复（SendMessage）→ 对回原来的 Agent 调用 %s",
                                 str(d.get("task_id"))[:12], _orig[-12:])
                        if agent_state.rebind_task(str(d.get("task_id") or ""), _orig):
                            _publish_bot_state()
                except Exception:
                    log.debug("记子 agent 归属失败", exc_info=True)
                # Jetski 重新点名的子 agent / swarm 成员挂到点名它的这一轮，跟新派的一样记一行派活（见 `_claim_resumed_sub`）
                if d.get("_resumed"):
                    try:
                        _claim = self._claim_resumed_sub(d, turn_log_id)
                        if _claim:
                            await _emit_steps(*_claim)
                    except Exception:
                        log.debug("重新点名的子 agent 改挂这一轮失败", exc_info=True)
            _now = _time.monotonic()
            if _now - _status_last[0] >= 1.0:
                _status_last[0] = _now
                self.publish_app_status(user_key, busy=True, started_at=_status_started)

            # voice hook: 在 d 还是 raw 的时候, 同时处理两个 voice 信号:
            #   (1) 第一个 tool_use 之前的第一段 text → opening 立即推 TTS
            #   (2) 每个 tool_use → tool hint 立即推 TTS
            # 都在 format_step 之前 fire, 这样即使 step 因为某些原因没生成
            # (如格式化时被过滤), voice 提示也不会丢。
            # 同一 d 可能同时含 text + tool_use (Claude 一次输出多个 block),
            # 必须按 block 顺序处理才能正确判定 "tool_use 之前"。
            # ⚠️ 只播主 agent 的（Chris 2026-12-14 拍板第 11 条）：子 agent 的工具调用 / 文字
            #    也走这条路（带 parent_tool_use_id），6 路并行时会连着播一串「在执行命令」。
            #    子 agent 的过程只在 App / 飞书卡片里看。
            _is_sub = bool(d.get("parent_tool_use_id"))
            if d.get("type") == "assistant" and not _is_sub:
                for block in d.get("message", {}).get("content", []):
                    bt = block.get("type", "")
                    if bt == "text" and _sf.is_text_chunk(d):
                        # 流式 worker（ACP）的碎片：开场白要攒到第一个 tool_use 为止的整段，
                        # 原来只缓存第一个碎片，念出来是半句（「两件任务合并结果（2026-」）。
                        if (on_voice_opening_text
                                and not _voice_open_state["text_pushed"]
                                and not _voice_open_state["tool_use_seen"]):
                            _voice_open_state["pending_raw"] += block.get("text", "") or ""
                    elif bt == "text":
                        # 缓存第一段 text (不 fire), 等真的见到 tool_use 再 fire。
                        # 没 tool_use 时 pending_opening 永远不会被消费, final
                        # chunk 单独推, 不重复。
                        if (on_voice_opening_text
                                and not _voice_open_state["text_pushed"]
                                and not _voice_open_state["tool_use_seen"]
                                and not _voice_open_state["pending_opening"]):
                            # 举手标记一般在回复末尾，但开场白也剥一遍 —— 这段会直接进 TTS。
                            from closecrab.core.ask_user import strip_ask_user
                            from closecrab.core.send_file import strip as _strip_send_file
                            from closecrab.core.reactions import strip as _strip_react
                            from closecrab.ui.tags import strip_ui_tags
                            text = _strip_react(_strip_send_file(strip_ask_user(strip_ui_tags(
                                block.get("text", "") or "")))).strip()
                            if text:
                                _voice_open_state["pending_opening"] = text
                    elif bt == "tool_use":
                        if _voice_open_state["pending_raw"] and not _voice_open_state["pending_opening"]:
                            from closecrab.core.ask_user import strip_ask_user
                            from closecrab.core.send_file import strip as _strip_send_file
                            from closecrab.core.reactions import strip as _strip_react
                            from closecrab.ui.tags import strip_ui_tags
                            _voice_open_state["pending_opening"] = _strip_react(_strip_send_file(
                                strip_ask_user(strip_ui_tags(_voice_open_state["pending_raw"])))).strip()
                        # 见到 tool_use, 把缓存的 opening 推出去 (一次性)。
                        if (on_voice_opening_text
                                and not _voice_open_state["text_pushed"]
                                and _voice_open_state["pending_opening"]):
                            _voice_open_state["text_pushed"] = True
                            opening = _voice_open_state["pending_opening"]
                            try:
                                await on_voice_opening_text(opening)
                            except Exception as e:
                                log.debug(f"on_voice_opening_text callback failed: {e}")
                        _voice_open_state["tool_use_seen"] = True
                        if on_tool_use:
                            tname = block.get("name", "")
                            tinput = block.get("input", {}) or {}
                            if tname:
                                try:
                                    await on_tool_use(tname, tinput)
                                except Exception as e:
                                    log.debug(f"on_tool_use callback failed for {tname}: {e}")

            # 流式 worker 的文字碎片：先攒成一段，遇到下一个别的步骤 / 一轮结束再记一行（见 `TextRun`）。
            # 原来一个碎片记一行，步骤页上一段汇报被切成几十个 ●（2026-12-14 20:38 tommy 那一轮 61 行）。
            if _sf.is_text_chunk(d):
                if not self._sub_step_owned(d):
                    return
                for _ev, _lines in _text_run.feed(d):
                    await _emit_steps(_ev, _lines)
                return
            # 轮询来的子 agent 事件会插在主 agent 的流式文字中间，别把那段话切开。
            if not d.get("_polled"):
                for _ev, _lines in _text_run.close():
                    await _emit_steps(_ev, _lines)

            new_steps = _sf.format_step(d)
            if not new_steps:
                return
            # 子 agent 的行、但谁也认领不了（重启前派的，还没被 SendMessage 恢复过）：不记进这一轮 ——
            # 原来退回记到正在跑的这一轮，App 就在这一轮多出一个它（2026-12-14 16:11 截图）。宁可不显示。
            if not self._sub_step_owned(d):
                return
            await _emit_steps(d, new_steps)

        _text_run = _sf.TextRun()

        async def _emit_steps(d: dict, new_steps: list[str]):
            """记几行：这一轮的 steps（Firestore / 卡片）＋ 内存那份 ＋ 发给 App。"""
            _n0 = len(steps)
            for s in new_steps:
                steps.append(_sf.clip_line(s))
            # 内存记一份（带每行是谁的，`cc.turn.steps` 先读这里）＋ 发给 App。
            # 子 agent 的行记到**派它的那一轮**（上一轮派出的后台子 agent 在这一轮冒出来时也是）。
            self._record_sub_step(d, new_steps, turn_log_id, fallback_n=_n0)

            # TUI 进度推送到 channel（跟 Firestore 日志同一份：头 50 ＋ 尾 150，飞书卡片只画最后 20 行）。
            # 💬 行在卡片里仍按 500 截（卡片的版是按 500 一行排的）。
            if on_tui_step:
                try:
                    await on_tui_step(_sf.cap_steps(steps, text_width=_sf.LINE_WIDTH))
                except Exception as e:
                    log.debug(f"on_tui_step callback failed: {e}")

            # 实时 flush 到 Firestore（参数绑定避免闭包竞态）
            if log_ref:
                snapshot = _sf.cap_steps(steps)
                try:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, lambda ss=snapshot: log_ref.update({
                        "steps": ss,
                    }))
                except Exception as e:
                    log.debug(f"Live step update failed: {e}")

        result = ""
        #: bot 在回复里举手了（`<ask-user/>`）⇒ 摘要；没举手 ⇒ None。见 `core/ask_user.py`。
        _ask: str | None = None
        _ask_opts: list[str] = []
        _ask_labels: list[str] = []
        try:
            result = await worker.send(content, on_event=on_progress,
                                       on_input_needed=on_input_needed,
                                       on_log=on_log,
                                       on_step=_on_step,
                                       on_text_chunk=on_text_chunk)

            # API Error 静默重试：瞬时的 API Error（529 / 超时 / 断流）先自己重发
            # 同一 prompt，最多 3 次、等待递增；三次都失败才把错误原样交给用户。
            # Usage Policy 拒答不重试 —— 重发大概率还是拒，交给下面的 fallback。
            try:
                from closecrab.bot.usage_policy_fallback import is_usage_policy_refusal as _is_upr
            except Exception:
                log.debug("导入 usage_policy_fallback 失败，不识别拒答", exc_info=True)
                _is_upr = lambda _r: False  # noqa: E731
            for _attempt in range(1, 4):
                if not (result or "").lstrip().startswith("API Error") or _is_upr(result):
                    break
                _wait = 5 * _attempt
                log.warning(
                    f"API Error on user={user_key} (retry {_attempt}/3 in {_wait}s): "
                    f"{(result or '')[:200]}"
                )
                await asyncio.sleep(_wait)
                result = await worker.send(content, on_event=on_progress,
                                           on_input_needed=on_input_needed,
                                           on_log=on_log,
                                           on_step=_on_step,
                                           on_text_chunk=on_text_chunk)

            # Usage Policy fallback. Vertex's RLHF guardrail can flip the
            # final `result` event into an "API Error...Usage Policy" text
            # *after* the model already streamed a real answer. We recover
            # either (a) free, from the worker's accumulated stream text
            # (strip the refusal tail, use the real partial), or (b) ~5s,
            # SDK re-issue against the fallback model. Replaces ``result``
            # so finalize/session_index/reply paths see the recovered
            # reply, not the API Error. Failures leave ``result`` untouched
            # so the user sees the original error and can retry.
            try:
                from closecrab.bot.usage_policy_fallback import is_usage_policy_refusal, try_fallback
                if is_usage_policy_refusal(result):
                    partial = getattr(worker, "_last_accumulated_reply", "") or ""
                    log.warning(
                        f"Usage Policy refusal detected on user={user_key} "
                        f"len={len(result)} partial_len={len(partial)} "
                        f"— invoking fallback"
                    )
                    fb_reply = await try_fallback(
                        user_text=original_user_text,
                        system_prompt=self._system_prompt,
                        partial_reply=partial,
                        primary_model=getattr(worker, "_model", None),
                    )
                    if fb_reply:
                        result = fb_reply
                        log.info(
                            f"Usage Policy fallback succeeded: "
                            f"new_len={len(result)}"
                        )
            except Exception as e:
                # Never let fallback machinery break the main path.
                log.debug(f"Usage Policy fallback hook failed: {e}")

            # ⭐ 举手标记的统一剥离点。**所有 channel 的最终回复都从这里返回**，
            #    所以飞书 / Discord / 钉钉 / web / voice 都拿到干净的文本，
            #    Firestore 日志、session 索引、摘要也都是干净的。置位在下面 finally 里
            #    （要排在 end_turn 之后，end_turn 会清 waiting_for）。
            from closecrab.core.ask_user import parse_ask_user
            _parsed = parse_ask_user(result or "")
            result, _ask, _ask_opts, _ask_labels = (
                _parsed.text, _parsed.summary, _parsed.options, _parsed.labels)
            # A2UI 卡片标签（`<ask-form>` / `<confirm-action>`）同一个出口剥：App 上推卡片，飞书拿文字版。
            # 写了 `<ask-form>` ⇒ 以它为准（`<ask-user>` 只留摘要不留按钮）；能降级的单选直接当 `<ask-user>`。
            # 语音模式（整段念）下按 show 卡切段、一段一段发（开关 `ui_card_sync`，见 `closecrab/ui/card_timing.py`）。
            result, _ui_ask = self.dispatch_ui(result, user_key, timed=self.cards_timed(msg),
                                               turn_log=turn_log_id)
            if _ui_ask is not None:
                _ask, _ask_opts, _ask_labels = _ui_ask
            if _ask:
                log.info("bot 举手等用户: %s %s", _ask, _ask_opts or "")
            # `<send-file>` 同一个统一出口剥（App 附件第一期）：标签原地换成「📎 已发到 App：名」/
            # 「⚠️ 没发 名：原因」，发得出去的交给接了 App 的通道推过去。
            result = self.dispatch_send_files(result, user_key)
            # `<react emoji="…"/>`（App 表情回应第二期）同一个出口剥：表情挂到这一轮那条用户消息上。
            result = self.dispatch_react(result, msg)
            # `<display>` 块（2027-01-01）同一个出口剥：各通道显示的、日志、inbox 回执都是去掉标签的那份；
            # 念的那份（块整个删掉）记在 `_speech_alt`，`speak_reply` 按显示文字换回来。
            result = self._split_display(result)
        finally:
            # 还没交出去的那段话（流式 worker 的最后一段通常就是结论）先记下来，再收尾。
            try:
                for _ev, _lines in _text_run.close():
                    await _emit_steps(_ev, _lines)
            except Exception:
                log.debug("收尾记最后一段话失败", exc_info=True)
            # ⚠️ **无论怎么结束，都要把「跑完了」发出去。**
            #    正常路径上 `result` 事件会让状态机自己收尾，但被打断、
            #    抛异常、或者哪个 worker 压根不发 result 的时候就到不了 ——
            #    那时候屏幕会永远停在「还在跑」，而那比不显示更糟。
            try:
                if agent_state.turn_active:
                    # 「摘要」取回复的第一句 —— 不做二次总结（那要再调一次
                    # 模型，为一行状态不值），第一句通常就是结论。
                    _first = (result or "").strip().split("\n")[0].strip()
                    agent_state.end_turn(summary=_first)
                # 举手 ⇒ 「等你回话」。用户下一条消息进来时 `begin_turn` 会清掉
                # （每个 turn 一个新的 AgentState，开头就发一份 wait 为空的快照）。
                if _ask:
                    agent_state.waiting_for = _ask
                    agent_state.wait_options = list(_ask_opts)
                    agent_state.wait_labels = list(_ask_labels)
                    self._open_ask[user_key] = (_ask, list(_ask_opts), list(_ask_labels))
                elif _from_bot and user_key in self._open_ask:
                    # inbox 轮自己没举手：把 Chris 还没回答的按钮放回去（只放 App 状态，
                    # 飞书那张按钮卡当时已经发过，不重发）。
                    _oa, _oo, _ol = self._open_ask[user_key]
                    agent_state.waiting_for = _oa
                    agent_state.wait_options = list(_oo)
                    agent_state.wait_labels = list(_ol)
                # ⚠️ 不在下一轮**开头**清：channel 发完正文才来取，而这期间同一个 user_key 的下一轮
                #    （例如别的 bot 的 inbox 回执）可能已经拿到锁开跑 —— 开头一清，按钮卡就被吞了
                #    （2026-10-06 实测：卡片没出来）。改成每轮**结尾**覆盖：有就记、没有就清。
                if _ask and _ask_opts:
                    self._pending_ask[user_key] = (_ask, list(_ask_opts), list(_ask_labels))
                else:
                    self._pending_ask.pop(user_key, None)
                _publish_bot_state()
            except Exception:
                log.debug("收尾发 bot 状态失败", exc_info=True)
            # 底部状态行回到空闲（去掉耗时，ctx / 轮次是这一轮跑完后的值）。
            # 跟上面一样：无论怎么结束都发，停在「⏱ 还在计时」比不显示更糟。
            self.publish_app_status(user_key, busy=False)

            # 这一轮怎么结束的：被「停」打断的单独记 interrupted（原来跟出错混在 error 里）。
            _was_interrupted = user_key in self._interrupted_turns
            self._interrupted_turns.discard(user_key)
            _final_status = ("interrupted" if _was_interrupted
                             else ("done" if result else "error"))
            _final_extra: dict = {}
            try:
                from closecrab.core.app_status import build_app_status as _bas2
                _u = self.get_context_usage(user_key) or {}
                _st = _bas2(_u, busy=False)
                if "usage_pct" in _u:
                    _final_extra["ctx_pct"] = _st["ctx_pct"]
                if _st.get("turns"):
                    _final_extra["turn_no"] = _st["turns"]
                if _st.get("model"):
                    _final_extra["model"] = _st["model"]
                if _st.get("worker") and _st["worker"] != "?":
                    _final_extra["worker"] = _st["worker"]
            except Exception:
                log.debug("收尾取 ctx / 轮次失败", exc_info=True)
            try:
                _turn_store.finish(
                    turn_log_id, status=_final_status,
                    duration=round(asyncio.get_event_loop().time() - _turn_start, 2),
                    ctx_pct=_final_extra.get("ctx_pct"), turn_no=_final_extra.get("turn_no"),
                    worker=_final_extra.get("worker", ""), model=_final_extra.get("model", ""))
            except Exception:
                log.debug("内存步骤收尾失败", exc_info=True)

            # 无论成功/异常/中断，都 finalize log doc
            if log_ref:
                try:
                    final_steps = _sf.cap_steps(steps)
                    final_status = _final_status
                    duration_s = round(
                        asyncio.get_event_loop().time() - _turn_start, 2
                    )
                    # Pull worker usage snapshot. Each worker exposes _usage
                    # differently; normalize to a flat dict of int/float for
                    # firestore. Empty dict if worker hasn't tracked yet.
                    worker_usage: dict = {}
                    raw_usage = getattr(worker, "_usage", None) or {}
                    if isinstance(raw_usage, dict):
                        for k, v in raw_usage.items():
                            if isinstance(v, (int, float)) and not k.startswith("_"):
                                worker_usage[k] = v
                    loop = asyncio.get_event_loop()
                    update_payload = {
                        "assistant": (result or "")[:10000],
                        "status": final_status,
                        "steps": final_steps,
                        "duration_seconds": duration_s,
                        "usage": worker_usage,
                        "worker_type": type(worker).__name__,
                    }
                    # 步骤详情页信息条那几格（2026-12-14，设计稿 ④）：跟 App 底部状态行同一份口径
                    # （`build_app_status`），缺的不写 —— 老读者不受影响，App 那一格不画。
                    update_payload.update(_final_extra)
                    await loop.run_in_executor(
                        None, lambda: log_ref.update(update_payload)
                    )
                    log.info(
                        f"Live log finalized: {log_ref.id} status={final_status} "
                        f"steps={len(final_steps)} dur={duration_s}s "
                        f"usage_keys={list(worker_usage.keys())}"
                    )
                except Exception as e:
                    log.warning(f"Failed to finalize live log: {e}")

                # Mirror turn to local FTS5 session index (fire-and-forget,
                # never block firestore path). Lets `session-grep.py` answer
                # "what did we discuss about X last month" without RPC.
                try:
                    from closecrab.infra.session_search import SessionIndex
                    idx = SessionIndex(self.bot_name)
                    await loop.run_in_executor(
                        None,
                        lambda: idx.index_turn(
                            user_id=msg.user_id,
                            channel=msg.channel_type,
                            # Use original_user_text, not the padded content.
                            # See comment at log_ref.set() above — same
                            # anti-pollution requirement.
                            user_text=original_user_text,
                            assistant_text=(result or ""),
                            log_id=log_ref.id,
                        ),
                    )
                    # S1.2: kick off a background haiku call to score the
                    # turn's info density. Detached task — never awaited,
                    # so a slow LLM never blocks the next turn. The scorer
                    # writes back to the same log_id row when it returns.
                    self._spawn_density_scoring_task(
                        log_id=log_ref.id,
                        user_text=original_user_text,
                        assistant_text=(result or ""),
                    )
                except Exception as e:
                    log.debug(f"Session index write skipped: {e}")
            elif self._db and result:
                # fallback: 如果创建 live doc 失败，走老逻辑
                try:
                    await self._log_conversation(
                        # Same anti-pollution rule: persist user's actual
                        # words, not the S1-recall-padded content.
                        user_message=original_user_text,
                        assistant_response=result,
                        session_id=worker.session_id,
                        source=msg.channel_type,
                        steps=steps,
                    )
                except Exception as e:
                    log.warning(f"Conversation log failed: {e}")

            # 保存 session 映射（无论成功失败都要保存）
            self._save_active_sessions()

            # 更新 context usage 到 registry（供 Control Board 显示）
            try:
                ctx = worker.get_context_usage()
                if ctx and self._db:
                    loop = asyncio.get_event_loop()
                    await loop.run_in_executor(None, lambda: self._db.collection("registry").document(self.bot_name).set({
                        "context_usage": ctx,
                    }, merge=True))
            except Exception as e:
                log.debug(f"Context usage registry update failed: {e}")

        log.info(
            f"Message handled: user={user_key} "
            f"session={worker.session_id} "
            f"reply_len={len(result)} steps={len(steps)}"
        )

        return result

    async def interrupt_worker(self, user_key: str) -> bool:
        """急刹车：中断本 bot 所有忙碌的 worker。

        @谁谁停 → 谁就停。每个 bot 只管自己的 worker。
        """
        # 立即切断语音输出与 TTS 排队
        # 只停播、不清队列（跟原来一样）；语音模块没加载过就什么都不做，见 interrupt。
        try:
            from closecrab.bot.voice_client import get_client
            get_client().interrupt("stop", queue="keep")   # 三路一起停，不只是 Discord
        except Exception as e:
            log.debug(f"Sidecar interrupt failed: {e}")

        interrupted = False
        for wk, worker in list(self._workers.items()):
            if worker.is_busy or wk == user_key:
                if worker.is_busy:
                    # 这一轮的日志收尾时记 `interrupted`，跟出错分开（步骤详情页信息条）。
                    self._interrupted_turns.add(wk)
                sid_before = worker.session_id
                log.info(f"interrupt_worker: stopping worker {wk}, "
                         f"session_id={sid_before}, alive={worker.is_alive()}")
                await worker.interrupt()
                log.info(f"interrupt_worker: done, session_id={worker.session_id} "
                         f"(preserved={worker.session_id == sid_before})")
                interrupted = True
        return interrupted

    async def end_session(self, user_key: str) -> str:
        """结束用户的当前 session 并归档。"""
        if user_key in self._workers:
            worker = self._workers[user_key]
            session_id = worker.session_id
            await worker.stop()
            del self._workers[user_key]
            self._recall_seen.pop(user_key, None)  # 新对话重新召回
            if session_id:
                self.session_mgr.archive(user_key, session_id)
            return "Session ended. Use /sessions to view history."
        return "No active session."

    async def compact_user_session(self, user_key: str) -> str:
        """触发 user 当前 session 的 manual /compact。

        直接调 worker.send("/compact")，**绕过** handle_message 的 S1 recall
        和 dirty-restart wrapper —— 必须发裸 "/compact"，CC binary 才会 intercept
        为 slash command 而不是当文本传给 LLM。
        """
        if user_key not in self._workers:
            return "No active session to compact."
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "send"):
            return f"Worker {type(worker).__name__} does not support /compact."
        try:
            result = await worker.send("/compact")
        except Exception as e:
            log.error(f"compact_user_session failed: {e}")
            return f"Compact failed: {e}"
        return result or "Compacted (no result text)"

    async def set_effort(self, user_key: str, level: str) -> str:
        """设置 user 当前 session 的 effort level (low/medium/high/xhigh)。

        走 worker.set_effort_level()，发 apply_flag_settings control_request
        （交互式 client 改 effort 的同款机制）。**不能用 /effort slash**：headless
        stream-json 模式下 /effort 命中 local-jsx 变体被 gate，返回 "isn't
        available in this environment"。control_request 对**下一条消息**生效。
        仅 claude worker 支持；其他 worker 返回不支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再设。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_effort_level"):
            return f"Worker {type(worker).__name__} 不支持 effort（仅 claude worker）。"
        try:
            await worker.set_effort_level(level)
        except Exception as e:
            log.error(f"set_effort failed: {e}")
            return f"设置失败: {e}"
        return f"✅ effort → {level}（对下一条消息生效）"

    async def set_model(self, user_key: str, model: str) -> str:
        """运行时热切当前 session 的模型，**不重启、不丢 session**。

        走 worker.set_model_live()，发 set_model control_request（binary 直接改
        mainLoopModelForSession）。换 model 一直是重启第一大理由，这条让它零重启。
        model 传 alias（剥掉 @ 后缀）或 "default"。对**下一条消息**生效。
        仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再切。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_model_live"):
            return f"Worker {type(worker).__name__} 不支持热切 model（仅 claude worker）。"
        alias = model.split("@", 1)[0].strip()
        if not alias:
            return "model 不能为空。用法 `/model <alias>` 或 `/model default`。"
        try:
            await worker.set_model_live(alias)
        except Exception as e:
            log.error(f"set_model failed: {e}")
            return f"切换失败: {e}"
        return f"✅ model → {alias}（对下一条消息生效，无需重启）"

    async def set_thinking(self, user_key: str, n: int) -> str:
        """设当前 session 思考预算上限，对下一条消息生效，不重启不丢 session。

        走 worker.set_thinking_live()，发 set_max_thinking_tokens control_request。
        比 effort 更细：语音模式调低秒回，文字恢复高值。仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再设。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_thinking_live"):
            return f"Worker {type(worker).__name__} 不支持 thinking 预算（仅 claude worker）。"
        try:
            await worker.set_thinking_live(n)
        except Exception as e:
            log.error(f"set_thinking failed: {e}")
            return f"设置失败: {e}"
        return f"✅ thinking 上限 → {n} tokens（对下一条消息生效）"

    async def set_permission_mode_cmd(self, user_key: str, mode: str) -> str:
        """切当前 session 权限模式，对下一条消息生效，不重启不丢 session。

        走 worker.set_permission_mode_live()，发 set_permission_mode control_request。
        mode: default / plan / acceptEdits / bypassPermissions。仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再切。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "set_permission_mode_live"):
            return f"Worker {type(worker).__name__} 不支持权限模式切换（仅 claude worker）。"
        try:
            await worker.set_permission_mode_live(mode)
        except Exception as e:
            log.error(f"set_permission_mode failed: {e}")
            return f"切换失败: {e}"
        return f"✅ 权限模式 → {mode}（对下一条消息生效）"

    async def mcp_status_cmd(self, user_key: str) -> str:
        """查当前 session 的 MCP server 连接状态（带外查询，不重启不丢 session）。

        走 worker.mcp_status()，发 mcp_status control_request 等 control_response。
        仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再查。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "mcp_status"):
            return f"Worker {type(worker).__name__} 不支持 MCP 状态查询（仅 claude worker）。"
        try:
            servers = await worker.mcp_status()
        except Exception as e:
            log.error(f"mcp_status failed: {e}")
            return f"查询失败: {e}"
        if not servers:
            return "当前没有挂载任何 MCP server。"
        lines = [f"MCP servers（{len(servers)}）："]
        for s in servers:
            if isinstance(s, dict):
                name = s.get("name", "?")
                status = s.get("status", "?")
                icon = "🟢" if status == "connected" else "🔴"
                ntools = len(s.get("tools", []) or [])
                lines.append(f"{icon} {name} — {status}（{ntools} tools）")
            else:
                lines.append(f"• {s}")
        return "\n".join(lines)

    async def mcp_reconnect_cmd(self, user_key: str, name: str) -> str:
        """重连指定 MCP server（带外，不重启进程不丢 session）。

        走 worker.mcp_reconnect(name)，发 mcp_reconnect control_request。
        仅 claude worker 支持。
        """
        if user_key not in self._workers:
            return "当前没有活跃 session，先发条消息起 session 再重连。"
        worker = self._workers[user_key]
        if not worker.is_alive():
            return "Worker not alive."
        if not hasattr(worker, "mcp_reconnect"):
            return f"Worker {type(worker).__name__} 不支持 MCP 重连（仅 claude worker）。"
        try:
            await worker.mcp_reconnect(name)
        except Exception as e:
            log.error(f"mcp_reconnect failed: {e}")
            return f"重连失败: {e}"
        return f"✅ 已发起重连 MCP server `{name}`，用 /mcp 查最新状态。"

    async def _deliver_bg_result(self, user_key: str, text: str) -> None:
        """后台回复的出口：送出去，再消费这一轮可能写下的 `.self_restart`。

        后台汇报轮不经任何通道的收尾，原来这里不查 marker —— 写在这种轮里的自重启
        要等下一条人类消息才执行（2026-12-14 23:20 → 23:50）。
        """
        try:
            await self._send_bg_result(user_key, text)
        finally:
            await self.after_turn(user_key)

    async def _send_bg_result(self, user_key: str, text: str) -> None:
        """后台回复（task-notification 触发、不经 handle_message）的出口。

        跟主路径一样剥掉举手标记；举了手就发一份「等你回话」的状态。
        ⚠️ 这时候如果这个用户正有一轮在跑（lock 被占着），**不发状态** ——
        那一轮自己的快照才是对的，这里新建的空状态会把「在跑」盖成「没在跑」。
        """
        from closecrab.core.ask_user import parse_ask_user
        _parsed = parse_ask_user(text or "")
        text, ask = _parsed.text, _parsed.summary
        text, _ui_ask = self.dispatch_ui(text, user_key)
        if _ui_ask is not None:
            ask = _ui_ask[0]
            _parsed.summary, _parsed.options, _parsed.labels = _ui_ask[0], list(_ui_ask[1]), list(_ui_ask[2])
        text = self.dispatch_send_files(text, user_key)
        # 后台回复没有「触发这一轮的用户消息」，`<react/>` 只剥不挂
        from .reactions import strip as _strip_react
        text = _strip_react(text)
        text = self._split_display(text)   # `<display>`：显示去标签，念的那份另记（同主出口）
        if ask and _parsed.options:
            # 先记下推荐答案，channel 发完正文立刻 pop 出来补按钮卡（飞书）。
            # 早先后台回复只把按钮推给 app，飞书上看不到按钮（2026-11-09）。
            self._pending_ask[user_key] = (ask, list(_parsed.options), list(_parsed.labels))
            self._open_ask[user_key] = (ask, list(_parsed.options), list(_parsed.labels))
        if self._channel and text.strip():
            await self._channel.send_to_user(user_key, text)
        if not ask:
            return
        lock = self._user_task_locks.get(user_key)
        if lock is not None and lock.locked():
            log.info("后台回复举手了但这一轮还在跑，不覆盖状态: %s", ask)
            return
        try:
            from closecrab.core.agent_state import AgentState
            from closecrab.bot.voice_client import get_client
            # 在上一轮那份上举手（不新建空的）：新建的那份没有 `log` / `tasks`，
            # 一发出去 App 上那一轮后台子助手的状态就没了（2026-12-14 晚）。
            st = getattr(self, "_last_agent_state", None)
            if st is None or st.turn_active:
                st = AgentState()
            st.waiting_for = ask
            st.wait_options = list(_parsed.options)
            st.wait_labels = list(_parsed.labels)
            get_client().publish_state(self._state_snapshot(st))
            log.info("后台回复举手等用户: %s", ask)
        except Exception:
            log.debug("后台回复发「等你」状态失败", exc_info=True)

    def dispatch_send_files(self, text: str, user_key: str = "") -> str:
        """剥 `<send-file>`，发得出去的交给接了 App 的通道（`send_files`），返回剥干净的文字。永远不抛。

        挑通道：第一个有 `send_files` 且 `can_send_files()` 为真的（现在只有 LiveKit 通道）。
        一个都没有 ⇒ 提示行改成「没发：这个 bot 没接 App」。拷文件、出缩略图在通道那边异步做，不挡回复。
        """
        try:
            from .send_file import mark_undeliverable, parse
            show_atts = set(self.__dict__.setdefault("_show_card_atts", {}).pop(user_key, None) or ())
            suppressed = set(self.__dict__.setdefault("_suppressed_show_atts", {}).pop(user_key, None) or ())
            parsed = parse(text or "", hide_ids=show_atts, drop_ids=suppressed)
            if not parsed.files:
                return parsed.text if parsed.dropped else text
            ok = parsed.ok_files
            target = None
            for ch in list(getattr(self, "_channels", None) or []):
                can = getattr(ch, "can_send_files", None)
                if callable(can) and getattr(ch, "send_files", None) is not None:
                    try:
                        if can():
                            target = ch
                            break
                    except Exception:  # noqa: BLE001
                        log.debug("问通道 can_send_files 失败，跳过这个通道", exc_info=True)
                        continue
            if ok and target is None:
                parsed = mark_undeliverable(parsed, "这个 bot 没接 App")
            elif ok:
                # 讲课分段里配套的 show 卡（`dispatch_ui` 挂着的 `cc-file://<id>`）：附件先拷进仓库，附件行跟着卡片发
                _plan = self.__dict__.get("_held_cards", {}).get(user_key)
                later = {c.att for c in (_plan.cards if _plan is not None else []) if c.att}
                files = [(f.path, f.caption, f.att_id) for f in ok if not (f.att_id and f.att_id in later)]
                deferred = [(f.path, f.caption, f.att_id) for f in ok if f.att_id and f.att_id in later]
                calls = []
                if files:
                    calls.append(target.send_files(user_key, files))
                if deferred:
                    calls.append(target.send_files(user_key, deferred, defer_line=True))
                for coro in calls:
                    fut = asyncio.ensure_future(coro)
                    fut.add_done_callback(lambda f: f.cancelled() or (f.exception() and log.warning(
                        "<send-file> 推给 App 失败: %s", f.exception())))
            log.info("<send-file>: %d 个，发 %d 个，拒 %s", len(parsed.files), len(parsed.ok_files),
                     [(f.name, f.reason) for f in parsed.files if not f.ok])
            return parsed.text
        except Exception:  # noqa: BLE001
            log.warning("<send-file> 处理失败，只剥标签", exc_info=True)
            from .send_file import strip
            return strip(text or "")

    def dispatch_ui(self, text: str, user_key: str = "", *,
                    timed: bool = False,
                    turn_log: str = "") -> tuple[str, Optional[tuple[str, list[str], list[str]]]]:
        """剥 `<ask-form>` / `<confirm-action>` / `<ui-card>`（`closecrab/ui/`），返回 `(剥干净的文字, 举手覆盖)`。永远不抛。

        - App（有 `push_ui` 的通道，现在只有 LiveKit）：建卡、推 `cc.ui`。卡片内容**不进**正文，所以 TTS 不念。
        - 飞书等没有卡片的端：**只收正文**，卡片标签照旧剥掉，不再补发文字版（Chris 12-29 18:31：飞书渲染不了这些卡）。
          `<ask-user>` 的飞书原生按钮卡不受影响（能降级的单选照旧走它）。
        - 举手覆盖 `(摘要, 完整答案, 按钮字)`：有 `<ask-form>` 就是它的问题（锁屏 / 通知照常提醒「等你回话」）；
          能降级成 `<ask-user>` 的单选带上按钮，不能降级的不带按钮（选项在卡上）。没有表单 ⇒ None。
        - 接了 App 但官方 SDK 没装 / 卡片校验不过 ⇒ 文字版接在正文后面（降级，App 上不丢问题）。
        - `timed=True`（这一轮整段念、开关 `ui_card_sync` 开着）：讲课投屏分段 —— `template: show` 的 `<ui-card>`
          先建卡不推，正文在这些卡的位置切开，连同卡片按顺序挂到 `_held_cards`（`_SegPlan`）；`speak_reply` 把每段
          各自交给播放器（各自一个 fid、一行、一段音频），卡片是它后面那一节的开头：前一段播完、这一节开讲之前推，
          这一节合成完录音挂进卡里（`closecrab/ui/card_timing.py`）。别的 `<ui-card>` 和 `<ask-form>` / `<confirm-action>` 照旧立刻推，不参与切段。
        一条回复里每个 `<ask-form>` / `<confirm-action>` / `<ui-card>` 各出一张卡（每种最多 MAX_CARDS_PER_REPLY 张；
        `<ui-card>` 模板不在白名单的整张丢掉、写日志，不举手）；
        能降级成 `<ask-user>` 的只有第一个简单单选，其余一律出卡片。
        """
        self.__dict__.setdefault("_show_card_atts", {}).pop(user_key, None)
        self.__dict__.setdefault("_suppressed_show_atts", {}).pop(user_key, None)
        try:
            from closecrab.ui.tags import extract_ui_tags
            tags = extract_ui_tags(text or "")
        except Exception:  # noqa: BLE001
            log.warning("卡片标签解析失败，原文照发", exc_info=True)
            return text, None
        if not tags.found:
            return tags.text, None
        out = tags.text
        ask: Optional[tuple[str, list[str], list[str]]] = None
        held: list = []
        show_atts: set[str] = set()
        suppressed_show_atts: set[str] = set()
        try:
            from closecrab.ui import a2ui, ask_form, confirm
            from closecrab.ui.store import get_store
            target = None
            for ch in list(getattr(self, "_channels", None) or []):
                if callable(getattr(ch, "push_ui", None)):
                    target = ch
                    break
            can_card = target is not None and a2ui.available()
            if target is not None and not a2ui.available():
                log.warning("A2UI SDK 不可用（%s），卡片退回文字版", a2ui.import_error())
            for raw in tags.forms[:MAX_CARDS_PER_REPLY]:
                try:
                    form = ask_form.parse(raw)
                except ask_form.FormError as e:
                    log.warning("<ask-form> 写得不对，丢弃: %s", e)
                    continue
                deg = ask_form.degrade_to_ask_user(form) if ask is None else None
                if deg is not None:
                    log.info("<ask-form> 是简单单选，降级成 <ask-user>: %s", form.q)
                    ask = deg
                    continue
                if ask is None:
                    ask = (form.q[:40], [], [])
                if can_card:
                    store = get_store(self.bot_name)
                    sid = store.create_ask_form(form)
                    if not self._push_ui_checked(target, sid, store):
                        out = (out + "\n\n" + ask_form.text_version(form)).strip()
                    log.info("<ask-form> → 卡片 %s（%s）: %s", sid, form.type, form.q)
                elif target is not None:      # 接了 App 但 SDK 不可用：文字版进正文，App 上也看得到
                    out = (out + "\n\n" + ask_form.text_version(form)).strip()
            for raw in tags.confirms[:MAX_CARDS_PER_REPLY]:
                try:
                    spec = confirm.parse(raw, self.bot_name)
                except confirm.ConfirmError as e:
                    log.warning("<confirm-action> 写得不对，丢弃: %s", e)
                    continue
                if can_card:
                    store = get_store(self.bot_name)
                    sid = store.create_confirm(spec)
                    if not self._push_ui_checked(target, sid, store):
                        out = (out + "\n\n" + confirm.text_version(spec)).strip()
                    log.info("<confirm-action> → 确认卡 %s（%s）", sid, spec.kind)
                elif target is not None:
                    out = (out + "\n\n" + confirm.text_version(spec)).strip()
            from closecrab.ui import cards as ui_cards
            hold_ok = timed and callable(getattr(target, "push_ui_now", None))
            media_on = self.lecture_media_enabled()
            parsed_cards: list[tuple[int, Any]] = []
            for i, raw in enumerate(tags.cards):
                try:
                    card = ui_cards.parse(raw)
                except ui_cards.CardError as e:
                    if i < MAX_CARDS_PER_REPLY:
                        log.warning("<ui-card> 不认识或写得不对，整张丢弃: %s", e)
                    continue
                if card.template == "show" and not media_on:
                    for key in ("src", "audio"):
                        ref = str((card.data or {}).get(key) or "")
                        if ref.startswith(ui_cards.CC_FILE_PREFIX):
                            suppressed_show_atts.add(ref[len(ui_cards.CC_FILE_PREFIX):])
                    log.info("多媒体讲课模式已关闭，硬闸拦截 show 卡: %s", (card.data or {}).get("title") or "")
                    continue
                if i < MAX_CARDS_PER_REPLY:
                    parsed_cards.append((i, card))
            show_total = sum(1 for _, c in parsed_cards if c.template == "show")
            show_idx = 0
            for i, card in parsed_cards:
                if card.template == "show":
                    show_idx += 1
                    for key in ("src", "audio"):
                        ref = str((card.data or {}).get(key) or "")
                        if ref.startswith(ui_cards.CC_FILE_PREFIX):
                            show_atts.add(ref[len(ui_cards.CC_FILE_PREFIX):])
                if can_card:
                    store = get_store(self.bot_name)
                    sid = store.create_ui_card(card)
                    if card.template == "show":
                        stage = ui_cards.show_stage_payload(card, deck=turn_log, fid="",
                                                            idx=show_idx, total=show_total)
                        if stage:
                            store.set_stage(sid, stage)
                    hold = hold_ok and card.template == "show" and i < len(tags.card_spans)
                    if not self._push_ui_checked(target, sid, store, hold=hold):
                        out = (out + "\n\n" + ui_cards.text_version(card)).strip()
                        hold = False
                    if hold:
                        src = str((card.data or {}).get("src") or "")
                        att = src[len("cc-file://"):] if src.startswith("cc-file://") else ""
                        held.append((tags.card_spans[i], _HeldCard(sid=sid, att=att, target=target, store=store)))
                    log.info("<ui-card> → 场景卡 %s（%s）%s", sid, card.template, "，讲课分段：等前一段播完再推" if hold else "")
                elif target is not None:
                    out = (out + "\n\n" + ui_cards.text_version(card)).strip()
        except Exception:  # noqa: BLE001
            log.warning("卡片处理失败，只剥标签", exc_info=True)
        if show_atts:
            self.__dict__.setdefault("_show_card_atts", {})[user_key] = show_atts
        if suppressed_show_atts:
            self.__dict__.setdefault("_suppressed_show_atts", {})[user_key] = suppressed_show_atts
        if held:
            try:
                from closecrab.ui.tags import split_at
                segs = split_at(text or "", [sp for sp, _ in held])
                items: list = [segs[0]]
                for (_sp, c), seg in zip(held, segs[1:]):
                    items += [c, seg]
                self._hold_cards(user_key, _SegPlan(items, card_atts=show_atts))
            except Exception:  # noqa: BLE001
                log.warning("讲课分段切段失败，卡片一次推完", exc_info=True)
                self._release_cards([c for _, c in held], "切段失败")
        return out, ask

    #: 讲课分段的计划最多等多久被 `speak_reply` 取走（秒）；这一轮没念（没进语音那条路）就到点一次推完
    _CARD_CLAIM_S = 60.0

    def _hold_cards(self, user_key: str, plan: "_SegPlan") -> None:
        """这一轮的分段计划先挂着，等 `speak_reply` 取。上一轮没被取走的卡先一次推完（不丢）。"""
        held = self.__dict__.setdefault("_held_cards", {})
        old = held.pop(user_key, None)
        if old is not None:
            self._release_cards(old.cards, "下一轮的卡来了")
        held[user_key] = plan

        def _expire(uk=user_key, mine=plan) -> None:
            if held.get(uk) is mine:
                held.pop(uk, None)
                self._release_cards(mine.cards, "这一轮没念")
        try:
            asyncio.get_running_loop().call_later(self._CARD_CLAIM_S, _expire)
        except RuntimeError:
            pass

    def _take_held_cards(self, user_key: str) -> Optional["_SegPlan"]:
        return self.__dict__.setdefault("_held_cards", {}).pop(user_key, None)

    @staticmethod
    def _release_cards(cards: list, why: str) -> None:
        """不分段了（不念 / 没进播放器 / 没人取）：卡片照老路推 —— 附件行先发，卡片等这一轮回复进影子后排在它后面。"""
        for c in cards or []:
            if c.done:
                continue
            c.done = True
            try:
                c.push(now=False)
                log.info("卡片 %s 一次推出（%s）", c.sid, why)
            except Exception:  # noqa: BLE001
                log.warning("推卡片 %s 失败", c.sid, exc_info=True)

    # ── 讲课投屏分段的开关（`bots/{name}.ui_card_sync`，默认开；`/cardsync on|off|status`）──────

    _CARD_SYNC_TTL = 60.0

    _CARD_SYNC_READ_TIMEOUT = 3.0

    def card_sync_enabled(self) -> bool:
        return bool(self.__dict__.get("_card_sync", True))

    def lecture_media_enabled(self) -> bool:
        """多媒体讲课模式开关（`bots/{name}.lecture_media`，默认 True；与 `ui_card_sync` 正交）。"""
        return bool(self.__dict__.get("_lecture_media", True))

    _LECTURE_VOICE_ONLY_DIRECTIVE = (
        "[讲课模式: 普通纯语音（多媒体讲课投屏已关闭）。本轮禁止调用 lecture-show.py，"
        "禁止输出 template:\"show\" 的 <ui-card> 与讲课投屏配图 <send-file>，"
        "也不要口头说「给你弹了张图」「看屏幕」之类引向投屏的话；讲课内容请用纯口语讲清楚。"
        "若用户主动要求发送文件或图片，仍照常发送普通 <send-file>。]"
    )

    _LECTURE_TEXT_NO_SHOW_DIRECTIVE = (
        "[讲课模式: 多媒体讲课投屏已关闭。如本轮涉及讲课，禁止调用 lecture-show.py 或输出 template:\"show\" 的 <ui-card>；"
        "普通文字问答、代码、表格、以及用户明确要图或要文件（<send-file>）均照常输出，不要求纯口语。]"
    )

    def _apply_lecture_media_directive(self, content: str, msg: Optional[UnifiedMessage] = None) -> str:
        """关闭多媒体讲课模式时，按语音轮 vs 文字轮区分注入本轮约束（仅送 worker，不改 original_user_text）。"""
        if self.lecture_media_enabled():
            return content
        if msg is not None and (msg.channel_type == "web" or msg.metadata.get("is_team_task")):
            return content
        from .speech import SPEECH_VOICE
        is_voice = msg is not None and msg.metadata.get("speech") == SPEECH_VOICE
        directive = self._LECTURE_VOICE_ONLY_DIRECTIVE if is_voice else self._LECTURE_TEXT_NO_SHOW_DIRECTIVE
        return f"{directive}\n\n{content}" if content else directive

    def cards_timed(self, msg: UnifiedMessage) -> bool:
        """这一轮要不要按 show 卡分段发：只看整段念语音模式（`speech == voice`）与底层开关 `ui_card_sync`（与 `lecture_media` 正交）。
        `ui_card_sync` 关 ⇒ 根本不切段；`lecture_media` 关 ⇒ 切段开关照旧，只是硬闸不发 `show` 媒体卡。"""
        from .speech import SPEECH_VOICE
        return bool(msg is not None and msg.metadata.get("speech") == SPEECH_VOICE and self.card_sync_enabled())

    async def refresh_card_sync(self, force: bool = False) -> bool:
        """隔 `_CARD_SYNC_TTL` 秒从 Firestore 读一次 `ui_card_sync` 与 `lecture_media`（运行时直接改 Firestore 也生效）。"""
        now = time.monotonic()
        if not force and now - float(self.__dict__.get("_card_sync_at", 0.0)) < self._CARD_SYNC_TTL \
                and self.__dict__.get("_card_sync_at"):
            return self.card_sync_enabled()
        self._card_sync_at = now
        db = getattr(self, "_db", None)
        if db is None:
            return self.card_sync_enabled()
        lm_gen = int(self.__dict__.get("_lecture_media_gen", 0))
        try:
            # 消息主路径上等这一读，Firestore 首读偶尔挂一分钟（tommy 12-30 实测 64 s），超时就沿用旧值
            doc = await asyncio.wait_for(
                asyncio.to_thread(lambda: db.collection("bots").document(self.bot_name).get()),
                timeout=self._CARD_SYNC_READ_TIMEOUT)
            data = (doc.to_dict() or {}) if doc is not None and doc.exists else {}
            v = data.get("ui_card_sync")
            if isinstance(v, bool):
                self._card_sync = v
            lm = data.get("lecture_media")
            if isinstance(lm, bool):
                if int(self.__dict__.get("_lecture_media_gen", 0)) != lm_gen:
                    log.debug("refresh_card_sync 期间 lecture_media 已被切换，丢弃旧读数 %s", lm)
                else:
                    prev_lm = self.lecture_media_enabled()
                    self._lecture_media = lm
                    if lm != prev_lm:
                        self._lecture_media_gen = lm_gen + 1
                        try:
                            from ..app import profile as bot_profile
                            await asyncio.wait_for(
                                asyncio.to_thread(bot_profile.sync_lecture_media, self.bot_name, lm, update_rooms=True),
                                timeout=self._CARD_SYNC_READ_TIMEOUT,
                            )
                        except Exception:  # noqa: BLE001
                            log.debug("刷新同步 lecture_media 到 bot_profile 失败", exc_info=True)
        except Exception as e:  # noqa: BLE001
            log.debug("读 ui_card_sync / lecture_media 失败，保持 %s / %s: %s",
                      self.card_sync_enabled(), self.lecture_media_enabled(), e)
        return self.card_sync_enabled()

    async def set_lecture_media(self, on: bool) -> bool:
        """切换多媒体讲课模式并写回 Firestore（同时异步同步 `bot_profile` / LiveKit 属性 `cc.lecture_media`）。"""
        on = bool(on)
        self._lecture_media = on
        self._lecture_media_gen = int(self.__dict__.get("_lecture_media_gen", 0)) + 1
        self._card_sync_at = time.monotonic()
        saved = False
        db = getattr(self, "_db", None)
        if db is not None:
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(lambda: db.collection("bots").document(self.bot_name)
                                      .set({"lecture_media": on}, merge=True)),
                    timeout=self._CARD_SYNC_READ_TIMEOUT,
                )
                saved = True
            except Exception as e:  # noqa: BLE001
                log.warning("写 lecture_media 失败: %s", e)
        try:
            from ..app import profile as bot_profile
            await asyncio.wait_for(
                asyncio.to_thread(bot_profile.sync_lecture_media, self.bot_name, on, update_rooms=saved),
                timeout=self._CARD_SYNC_READ_TIMEOUT,
            )
        except Exception:  # noqa: BLE001
            log.debug("同步 lecture_media 到 bot_profile 失败", exc_info=True)
        return saved

    _LECTURE_SHORT_ALIASES = {
        "/lstatus": "status",
        "/lon": "on",
        "/loff": "off",
    }

    async def _try_lecture_command(self, content: str) -> Optional[str]:
        """`/lecture media|voice|on|off|status` 及短别名 `/lon` `/loff` `/lstatus`（飞书 / App 都从 `handle_message` 进来）。不是这条命令返回 None。"""
        from .step_format import split_channel_header
        _, body = split_channel_header(content or "")
        parts = body.strip().split()
        if not parts:
            return None
        cmd = parts[0].lower()
        usage = "用法：/lecture media | voice | status（快捷：/lon | /loff | /lstatus）"
        if cmd in self._LECTURE_SHORT_ALIASES:
            if len(parts) > 1:
                return usage
            arg = self._LECTURE_SHORT_ALIASES[cmd]
        elif cmd == "/lecture":
            arg = parts[1].lower() if len(parts) > 1 else "status"
        else:
            return None
        saved = True
        if arg in ("media", "on", "多媒体", "开", "1", "true"):
            saved = await self.set_lecture_media(True)
        elif arg in ("voice", "plain", "off", "普通", "纯语音", "关", "0", "false"):
            saved = await self.set_lecture_media(False)
        elif arg not in ("status", "状态"):
            return usage
        else:
            await self.refresh_card_sync(force=True)
        lm_flag = "on" if self.lecture_media_enabled() else "off"
        cs_flag = "on" if self.card_sync_enabled() else "off"
        state = (f"多媒体讲课模式（lecture_media={lm_flag}，ui_card_sync={cs_flag}）："
                 f"讲课时按节弹出图/动图/表格，支持全屏动态画板与多端同步"
                 if self.lecture_media_enabled()
                 else f"普通讲课模式（纯语音，lecture_media={lm_flag}，ui_card_sync={cs_flag}）："
                      f"切段开关照旧但关闭讲课投屏，仅口头讲解（交互确认/表单卡不受影响）")
        tail = "" if saved else "（没写进 Firestore，重启后会回到 Firestore 里的值）"
        return f"讲课模式：{state}{tail}"

    async def set_card_sync(self, on: bool) -> bool:
        """切开关并写回 Firestore（重启后保持）。返回写没写成功（内存里的值总是先改）。"""
        self._card_sync = bool(on)
        self._card_sync_at = time.monotonic()
        db = getattr(self, "_db", None)
        if db is None:
            return False
        try:
            await asyncio.to_thread(lambda: db.collection("bots").document(self.bot_name)
                                    .set({"ui_card_sync": bool(on)}, merge=True))
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("写 ui_card_sync 失败: %s", e)
            return False

    async def _try_card_sync_command(self, content: str) -> Optional[str]:
        """`/cardsync on|off|status`（飞书 / App 都从 `handle_message` 进来）。不是这条命令返回 None。"""
        from .step_format import split_channel_header
        _, body = split_channel_header(content or "")
        parts = body.strip().split()
        if not parts or parts[0].lower() != "/cardsync":
            return None
        arg = parts[1].lower() if len(parts) > 1 else "status"
        saved = True
        if arg in ("on", "开", "1", "true"):
            saved = await self.set_card_sync(True)
        elif arg in ("off", "关", "0", "false"):
            saved = await self.set_card_sync(False)
        elif arg != "status":
            return "用法：/cardsync on | off | status"
        else:
            await self.refresh_card_sync(force=True)
        lm_flag = "on" if self.lecture_media_enabled() else "off"
        cs_flag = "on" if self.card_sync_enabled() else "off"
        state = (f"开：语音回复按 show 卡分段，每张卡是一节的开头，先出卡再念这一节，卡里挂这一节的录音"
                 f"（ui_card_sync={cs_flag}，lecture_media={lm_flag}）"
                 if self.card_sync_enabled()
                 else f"关：不切段，卡片在回复一出来时一次推完（ui_card_sync={cs_flag}，lecture_media={lm_flag}）")
        tail = "" if saved else "（没写进 Firestore，重启后会回到 Firestore 里的值）"
        return f"卡片同步 {state}{tail}"

    def _push_ui_checked(self, target, sid: str, store, *, hold: bool = False) -> bool:  # noqa: ANN001
        """校验快照（官方 a2ui-core，STRICT）后交给通道推。校验不过返回 False（调用方退回文字版）。
        `hold=True`：只校验不推（讲课分段的 show 卡，等前一段播完 `push_ui_now`）。"""
        from closecrab.ui import a2ui
        snap = store.snapshot(sid)
        if snap is None:
            return False
        err = a2ui.validate(snap[0])
        if err:
            log.error("卡片 %s 没通过 A2UI 校验，不推: %s", sid, err)
            return False
        if hold:
            return True
        try:
            target.push_ui(sid)
        except Exception:  # noqa: BLE001
            log.warning("推卡片 %s 失败", sid, exc_info=True)
            return False
        return True

    def dispatch_react(self, text: str, msg: UnifiedMessage) -> str:
        """剥 `<react emoji="…"/>`，第一个白名单里的表情交给每个通道的 `react_to_user`（各自认这条用户消息：
        飞书原消息 / Discord 原消息 / App 那一行），返回剥干净的文字。永远不抛；挂表情异步做，不挡回复。"""
        try:
            from .reactions import parse
            tag = parse(text or "")
            if not tag.raw:
                return tag.text
            if tag.emoji is None:
                log.info("<react> 表情不在白名单，只剥不挂: %s", tag.raw)
                return tag.text
            log.info("<react> %s（这一轮写了 %d 个，只认第一个）", tag.emoji, len(tag.raw))
            for ch in list(getattr(self, "_channels", None) or []):
                fn = getattr(ch, "react_to_user", None)
                if not callable(fn):
                    continue
                fut = asyncio.ensure_future(fn(msg, tag.emoji))
                fut.add_done_callback(lambda f: f.cancelled() or (f.exception() and log.warning(
                    "<react> 挂表情失败: %s", f.exception())))
            return tag.text
        except Exception:  # noqa: BLE001
            log.warning("<react> 处理失败，只剥标签", exc_info=True)
            from .reactions import strip
            try:
                return strip(text or "")
            except Exception:  # noqa: BLE001
                log.debug("剥 <react> 标签也失败，原样返回", exc_info=True)
                return text

    def pop_pending_ask(self, user_key: str) -> tuple[str, list[str], list[str]] | None:
        """取走这一轮的推荐答案（摘要, 完整答案, 按钮字），没有就 None。取一次就没了。

        给 channel 在发完正文之后补一张按钮卡用（飞书，Chris 2026-10-06：「app 上那个选标签回复，
        飞书上也加一个」）。正文里的 `<ask-user>` 标记已经被剥掉，channel 拿不到选项，只能从这里取。
        """
        return self._pending_ask.pop(user_key, None)

    async def switch_session(self, user_key: str, target_session_id: str) -> str:
        """切换用户到指定 session。"""
        # 归档当前 session
        if user_key in self._workers:
            old_worker = self._workers[user_key]
            old_sid = old_worker.session_id
            await old_worker.stop()
            del self._workers[user_key]
            if old_sid:
                self.session_mgr.archive(user_key, old_sid)
        self._recall_seen.pop(user_key, None)  # 切 session = 新对话，重新召回

        # 启动目标 session
        worker = self._create_worker(session_id=target_session_id)
        if self._channel:
            async def _bg_cb(text, uk=user_key):
                await self._deliver_bg_result(uk, text)
            worker.set_bg_result_callback(_bg_cb)
        worker = await self._start_worker(worker, user_key)
        self._workers[user_key] = worker
        self._save_active_sessions()

        summary = self.session_mgr.get_summary(target_session_id)
        return f"Switched to session `{target_session_id[:8]}...`\n> {summary}"

    def get_status(self) -> dict:
        """返回 bot 状态信息。"""
        alive = sum(1 for w in self._workers.values() if w.is_alive())
        return {
            "bot_name": self.bot_name,
            "active_workers": alive,
            "total_workers": len(self._workers),
            "backbone_model": self._backbone_model,
            "stt_engine": self._stt_engine_name,
            "claude_bin": self._claude_bin,
            "work_dir": self._work_dir,
            "worker_type": self._worker_type,
        }

    def supports_native_audio(self) -> bool:
        """后端模型能否直接吃音频/视频附件。

        worker_type 只说明了外壳（dsh 能透传附件），说明不了后端模型。
        dsh 挂 Claude 时透传 ogg 会让 read_multimodal 直接失败，
        所以音视频要看模型族：目前只有 Gemini 原生支持。
        """
        if self._worker_type not in ("dsh", "gemini"):
            return False
        model = (self._backbone_model or "").lower()
        return "gemini" in model

    def get_context_usage(self, user_key: str) -> Optional[dict]:
        """返回指定用户 worker 的 context 使用情况。"""
        worker = self._workers.get(user_key)
        if worker and worker.is_alive():
            usage = dict(worker.get_context_usage() or {})
        else:
            usage = {}
        usage["worker_type"] = self._worker_type
        usage["backbone_model"] = self._backbone_model
        return usage

    def publish_app_status(self, user_key: str = "", *, busy: bool = False,
                           started_at: Optional[float] = None) -> None:
        """发 App 底部那行状态（`cc.status`，见 `core/app_status.py`）。

        `user_key` 空 ＝ 会话主人（`session_key()`）—— LiveKit 通道启动时发空闲那份用。
        ⚠️ 这一路是旁路：任何异常都吞掉留 debug，**绝不能**影响回答。
        """
        try:
            from closecrab.core.app_status import build_app_status
            from closecrab.bot.voice_client import get_client
            uk = user_key or self.session_key()
            usage = self.get_context_usage(uk) or {}
            get_client().publish_status(build_app_status(usage, busy=busy, started_at=started_at))
        except Exception:
            log.debug("发底部状态行失败", exc_info=True)

    def _ensure_turn_store_loader(self, store) -> None:  # noqa: ANN001
        """给 `cc.turn.steps` 装「内存里没有就读 Firestore」的读库函数（有库才装，装一次）。"""
        if self._db is None or store.loader is not None:
            return
        db, name = self._db, self.bot_name

        def _load(log_id: str):
            snap = db.collection("bots").document(name).collection("logs").document(log_id).get()
            return snap.to_dict() if getattr(snap, "exists", False) else None
        store.loader = _load

    def _record_sub_step(self, d: dict, lines: list[str], turn_log_id: Optional[str],
                         fallback_n: int = 0) -> Optional[str]:
        """一包步骤记进内存那份（`cc.turn.steps`）并发给 App（`cc.bot.step`），返回记到了哪一轮。

        - 主 agent 的行记到 `turn_log_id`（正在跑的这一轮）；
        - **子 agent 的行记到派它的那一轮**（`TurnStepStore.owner_of`）。后台子 agent 在派它的那一轮
          结束后还会接着跑，原来那之后的步骤一行都不记（worker 在两轮之间收到的事件直接丢掉），
          App 里那个子 agent 的页面就停在头几步 —— Chris 2026-12-14 13:53：「都不再显示每一个 Agent
          的详细步骤了」（12:11 派出的后台助手跑了 12 分钟，那一轮只记下它头 6 行）。
          在下一轮里冒出来的也记回原来那一轮，不再在新一轮补一张「不知道谁派的」卡片。
          找不到是谁派的（重启后内存没了）才退回 `turn_log_id`；两样都没有就不记。
        - 序号 `n` 用内存那份的（记到别的轮次时跟这一轮的 Firestore 行数无关）；
          内存里没有这一轮时用 `fallback_n`。
        """
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        store = _get_turn_store()
        parent = d.get("parent_tool_use_id") or ""
        sub = _sf.short_tu(parent) if parent else ""
        # 子 agent 的行只记到认领它的那一轮（派它的 / SendMessage 恢复它的），**不退回正在跑的这一轮**：
        # 重启后内存没了，原来退回 `turn_log_id`，那个子 agent 就挂到了一轮跟它无关的回复下面
        # （2026-12-14 16:11：只派了一个子助手，步骤页却是「2 个子助手」）。认领不了就不记。
        target = store.owner_of(sub) if sub else turn_log_id
        if not target:
            return None
        n0 = fallback_n
        # 每行的完整版（完整命令 / 结果头尾，已脱敏）只进内存，App 点开那一行时用 `cc.turn.step.detail` 取。
        # 条数跟 lines 对不上（`TextRun` 交出来的合成事件）就不记 —— 那几行都是说的话，本来也没有详情。
        details = None
        try:
            from closecrab.core.step_detail import step_details
            details = step_details(d)
            if len(details) != len(lines):
                details = None
        except Exception:
            log.debug("算步骤详情失败", exc_info=True)
        try:
            got = store.append(target, lines, sub, details=details)
            if got >= 0:
                n0 = got
        except Exception:
            log.debug("记内存步骤失败", exc_info=True)
        spawn = [{"sub": sp["sub"], "desc": sp["desc"], "bg": sp["bg"], "kind": sp["kind"],
                  "par": sub, "n": n0 + sp["i"]} for sp in _sf.spawns_in(d)]
        if spawn:
            try:
                store.spawn(target, spawn)
            except Exception:
                log.debug("记子 agent 失败", exc_info=True)
        # 流水也发一份给大屏。**走不可靠档** —— 这类东西过期就没用，
        # 丢了也无所谓，而且频率高，走属性等于拿信令刷屏。
        # `sub`：是哪个子 agent 干的（派它的 Agent 调用 id 后 12 位，空＝主 agent）；
        # `log` ＋ `n`（本包第一行是那一轮第几行）：App 靠序号发现丢行、一轮结束拉完整版补齐；
        # `spawn`：这一包里派出的子 agent，App 先把卡片立起来（2026-12-14）。
        try:
            from closecrab.bot.voice_client import get_client
            pkt = {"v": 1, "log": target, "n": n0, "sub": sub, "lines": [x[:180] for x in lines]}
            if spawn:
                pkt["spawn"] = spawn
            get_client().publish_step(pkt)
        except Exception:
            log.debug("发流水失败", exc_info=True)
        return target

    @staticmethod
    def _state_snapshot(st) -> dict:  # noqa: ANN001
        """`cc.bot.state` 那一份，`tasks[].log` 填每个子 agent 的步骤记在哪一轮（`TurnStepStore.owner_of`）。"""
        from closecrab.core.turn_steps import get_store as _get_turn_store
        return st.snapshot(owner_of=_get_turn_store().owner_of)

    @staticmethod
    def _claim_resumed_sub(d: dict, log_id: Optional[str]) -> Optional[tuple[dict, list[str]]]:
        """Jetski 重新点名的子 agent / swarm 成员（`task_started` 带 `_resumed`，见 `jetski_subagents._reopen`）
        改挂到点名它的那一轮 `log_id`。要改挂就返回一条合成的派活事件和它那一行，调用方照新派的子 agent 记
        （`_record_sub_step` 把它记成这一轮的 spawn、发 `cc.bot.step.spawn`）；不用改挂返回 None。

        原来它的步骤一直记回最早派它的那一轮：swarm 成员一晚上被点名几十次，每次干的活都堆在第一次那一轮里，
        App 只有本机见过那一轮才点得开（`CCSidebarTasks.spawnLog`）。2026-12-30 17:58 hulk 重启前建的
        gpu / infer / train / checker 在 17:33 被点名、记在 17:32 那一轮；App 17:54 重装后没见过那一轮，
        四个都点不开，17:56 新加的 reader 正常。改挂以后 `owner_of` 新的轮次优先，它之后的步骤也记到这一轮。
        同一轮里反复点名（成员停下又被叫醒）不再记 —— 已经挂在这一轮了。
        """
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        if not log_id or d.get("type") != "system" or d.get("subtype") != "task_started":
            return None
        tu = str(d.get("tool_use_id") or d.get("task_id") or "")
        kind = str(d.get("subagent_type") or "")
        if not tu or not kind:
            return None
        store = _get_turn_store()
        par = str(d.get("_parent_tu") or "")
        # 孙 agent 跟着父亲走（`_record_sub_step` 也是按父亲认领的那一轮记）
        target = store.owner_of(_sf.short_tu(par)) if par else log_id
        if not target or store.owner_of(_sf.short_tu(tu)) == target:
            return None
        ev = {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": tu, "name": "Agent",
            "input": {"description": str(d.get("description") or "")[:80], "subagent_type": kind,
                      "run_in_background": bool(d.get("is_backgrounded"))}}]}}
        if par:
            ev["parent_tool_use_id"] = par
        lines = _sf.format_step(ev)
        return (ev, lines) if lines else None

    @staticmethod
    def _sub_step_owned(d: dict) -> bool:
        """主 agent 的事件，或者有一轮认领了它的子 agent 的事件。"""
        parent = d.get("parent_tool_use_id") or ""
        if not parent:
            return True
        from closecrab.core import step_format as _sf
        from closecrab.core.turn_steps import get_store as _get_turn_store
        return _get_turn_store().owner_of(_sf.short_tu(parent)) is not None

    def _transcript_agent_lookup(self, worker):  # noqa: ANN001
        """给 `turn_steps.note_task_started` 的兜底：在这个 worker 的 CLI 会话记录里查 agentId 是谁派的。
        只有 Claude worker 有会话记录（`~/.claude/projects/<cwd 把 / 换成 ->/<session>.jsonl`）。"""
        sid = getattr(worker, "session_id", None)
        cwd = getattr(worker, "_work_dir", None) or self._work_dir
        if not sid or not cwd:
            return None
        import re as _re
        path = Path.home() / ".claude" / "projects" / _re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{sid}.jsonl"

        def _lookup(agent_id: str):
            from closecrab.core.turn_steps import agent_tool_use_from_transcript
            return agent_tool_use_from_transcript(str(path), agent_id)
        return _lookup

    def _on_idle_sub_event(self, d: dict) -> None:
        """worker 两轮之间收到的子 agent 事件（后台子 agent 还在跑）：照样记步骤、发给 App。

        也喂给上一轮的状态机（`AgentState.on_idle_event`）并重发快照 —— 后台子 agent 跑完时 CLI 发
        `system/task_notification`，原来两轮之间没人收，App 卡片永远停在「后台继续中 · 1 步」
        （2026-12-14 晚 Chris 截图）。
        """
        self._feed_idle_state(d)
        if d.get("_resumed"):
            # 两轮之间被点名的（主 agent 收工后在公告板上点了它的名）：挂到上一轮，也就是点名它的那一轮。
            try:
                last = getattr(getattr(self, "_last_agent_state", None), "log", None)
                claim = self._claim_resumed_sub(d, last)
                if claim:
                    self._record_sub_step(claim[0], claim[1], last)
            except Exception:
                log.debug("重新点名的子 agent 改挂上一轮失败", exc_info=True)
            return
        if d.get("type") not in ("assistant", "user"):
            return
        try:
            from closecrab.core import step_format as _sf
            lines = _sf.format_step(d)
            if not lines:
                return
            own = None
            if d.get("_polled") and not d.get("parent_tool_use_id"):
                own = getattr(getattr(self, "_last_agent_state", None), "log", None)
            target = self._record_sub_step(d, lines, own)
            # 每个子 agent 第一次在两轮之间出声时留一行 info，好在日志里确认这条路真的在走
            sub = _sf.short_tu(d.get("parent_tool_use_id") or "")
            seen = self.__dict__.setdefault("_idle_sub_seen", set())
            if sub not in seen:
                seen.add(sub)
                log.info(f"后台子 agent {sub} 两轮之间的步骤 → 记到 {target or '（找不到派它的那一轮，不记）'}")
        except Exception:
            log.debug("记后台子 agent 步骤失败", exc_info=True)

    def _feed_idle_state(self, d: dict) -> None:
        """两轮之间的子 agent 事件喂给上一轮的状态机，变了就重发快照（`_publish_idle_state`）。"""
        st = getattr(self, "_last_agent_state", None)
        # Jetski 的子 agent 事件是轮询来的，会落在 send() 返回到这一轮收尾之间；丢了就没有第二次。
        if st is None or (st.turn_active and not d.get("_polled")):
            return
        try:
            if not st.on_idle_event(d):
                return
        except Exception:
            log.debug("两轮之间喂状态机出错", exc_info=True)
            return
        if st.turn_active:
            self._publish_state_later(st)
            return
        self._publish_idle_state(urgent=d.get("type") == "system")

    def _publish_state_later(self, st) -> None:  # noqa: ANN001
        """这一轮还在跑时，过 0.6 秒补发一份快照。轮询一次会冒出一串事件，`publish_state` 的
        0.5 秒限频只放第一份过去、被拦的不补发 —— 几个子 agent 同时跑完时屏幕会停在旧状态。"""
        if getattr(self, "_state_later_pending", False):
            return

        def _later():
            self._state_later_pending = False
            if st is not getattr(self, "_last_agent_state", None) or not st.turn_active:
                return
            try:
                from closecrab.bot.voice_client import get_client
                get_client().publish_state(self._state_snapshot(st))
            except Exception:
                log.debug("补发 bot 状态失败", exc_info=True)
        try:
            asyncio.get_running_loop().call_later(0.6, _later)
        except RuntimeError:
            return
        self._state_later_pending = True

    def _publish_idle_state(self, urgent: bool = False, _retry: int = 0) -> None:
        """发上一轮的快照（两轮之间后台子 agent 有变化时）。

        - 有一轮正在跑（任何用户的锁被占着）⇒ 先不发：那一轮自己的快照才是对的（同 `_deliver_bg_result`）。
          一轮的 `result` 到了之后锁还要占一会儿（发回复、TTS），子 agent 偏偏在这时跑完的话不能就此丢掉 ——
          过 1.5 秒再看一次（最多 40 次），锁放了就补发；那时已经开始了新一轮就不用补了（`turn_active` 换人了）。
        - 子 agent 每调一次工具都会变（步数、最新一步），限 1 秒一次、补发最后一份；
          任务状态变了（跑完 / 出错，`urgent`）立刻发。
        """
        import asyncio as _asyncio
        import time as _time
        st = getattr(self, "_last_agent_state", None)
        if st is None or st.turn_active:
            return
        now = _time.monotonic()
        locked = any(lk.locked() for lk in self._user_task_locks.values())
        early = not urgent and now - getattr(self, "_idle_state_at", 0.0) < 1.0
        if locked or early:
            if getattr(self, "_idle_state_pending", False) or _retry >= 40:
                return
            try:
                loop = _asyncio.get_running_loop()
            except RuntimeError:
                return
            self._idle_state_pending = True

            def _later():
                self._idle_state_pending = False
                self._publish_idle_state(urgent=True, _retry=_retry + 1)
            loop.call_later(1.5, _later)
            return
        self._idle_state_at = now
        try:
            from closecrab.bot.voice_client import get_client
            get_client().publish_state(self._state_snapshot(st))
        except Exception:
            log.debug("两轮之间发 bot 状态失败", exc_info=True)

    def _spawn_turn_title_task(self, user_text: str, log_id: str, state, log_ref=None,  # noqa: ANN001
                               log_create_fut=None) -> Optional[asyncio.Task]:
        """一轮开始时起一个后台任务生成这一轮的短标题（`core/turn_title.py`），**不阻塞这一轮**。

        回来以后：写进这一轮的状态（`cc.bot.state.title`）并立刻推一次（这一轮已经被下一轮顶掉了就不推 ——
        推旧快照会把 App 上「在跑」盖掉）、写进内存步骤（`cc.turn.steps` 回包的 `title`）、写进 Firestore
        `logs/{id}.title`（等建日志那次 `set` 落地之后再 `update`，免得被它整份覆盖）。
        生成失败 / 超时什么都不写，App 用截断规则兜底。所有 worker、所有 channel 都走这里。
        """
        if not log_id:
            return None

        async def _run() -> None:
            from closecrab.core import turn_title
            from closecrab.infra import info_scorer
            title = await turn_title.generate(user_text, get_client=info_scorer.get_client)
            if not title:
                return
            log.info("这一轮的标题: %s → %s", log_id, title)
            try:
                from closecrab.core.turn_steps import get_store as _gs
                _gs().set_title(log_id, title)
            except Exception:  # noqa: BLE001
                log.debug("标题写内存步骤失败", exc_info=True)
            try:
                if state is not None and getattr(state, "log", "") == log_id:
                    state.title = title
                    if getattr(self, "_last_agent_state", None) is state:
                        from closecrab.bot.voice_client import get_client
                        get_client().publish_state(self._state_snapshot(state))
            except Exception:  # noqa: BLE001
                log.debug("标题推状态失败", exc_info=True)
            if log_ref is not None:
                try:
                    if log_create_fut is not None:
                        await asyncio.wait_for(asyncio.shield(log_create_fut), timeout=30)
                    await asyncio.get_event_loop().run_in_executor(
                        None, lambda: log_ref.update({"title": title}))
                except Exception as e:  # noqa: BLE001
                    log.warning("标题写 Firestore 失败 %s: %s", log_id, e)

        try:
            task = asyncio.ensure_future(_run())
        except Exception:  # noqa: BLE001
            log.debug("起标题任务失败", exc_info=True)
            return None
        self._title_tasks = getattr(self, "_title_tasks", set())
        self._title_tasks.add(task)
        task.add_done_callback(self._title_tasks.discard)
        return task

    def _spawn_density_scoring_task(
        self, log_id: str, user_text: str, assistant_text: str
    ) -> None:
        """Detached background task: haiku scores info density, writes back.

        Never awaited — runs after the turn's finalize block returns, so
        even a 20s timeout in the scorer can't delay the next user message.
        Silent on every failure (scoring is optional; recall has a neutral
        0.5 fallback for NULL densities).
        """
        if not log_id or not (user_text or assistant_text):
            return

        async def _score_and_update():
            try:
                from closecrab.infra.info_scorer import score_turn
                from closecrab.infra.session_search import SessionIndex
                user_s, asst_s = await score_turn(user_text, assistant_text)
                if user_s is None and asst_s is None:
                    return
                idx = SessionIndex(self.bot_name)
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    lambda: idx.update_density_by_log_id(
                        log_id, info_density_user=user_s,
                        info_density_assistant=asst_s,
                    ),
                )
                log.debug(
                    "info_density scored log=%s user=%s asst=%s",
                    log_id, user_s, asst_s,
                )
            except Exception as e:
                log.debug("density scoring task failed: %s", e)

        try:
            asyncio.create_task(_score_and_update())
        except RuntimeError:
            # Event loop closed (shutting down) — drop silently
            pass

    async def shutdown(self):
        """停止所有 worker，清理资源。"""
        log.info(f"BotCore shutting down, stopping {len(self._workers)} worker(s)...")
        for user_key, worker in list(self._workers.items()):
            try:
                await worker.stop()
            except Exception as e:
                log.error(f"Error stopping worker for {user_key}: {e}")
        self._workers.clear()
        log.info("BotCore shutdown complete")

    async def _log_conversation(
        self,
        user_message: str,
        assistant_response: str,
        session_id: Optional[str],
        source: str = "",
        steps: Optional[list[str]] = None,
    ):
        """异步写一条对话日志到 Firestore bots/{bot_name}/logs subcollection。

        每轮对话（一次 user + assistant）= 一个独立 document。
        steps 包含中间工具调用过程（读文件、跑命令等）。
        """
        try:
            from google.cloud.firestore import SERVER_TIMESTAMP
            doc = {
                "timestamp": SERVER_TIMESTAMP,
                "session_id": session_id or "",
                "user": user_message[:5000],
                "assistant": assistant_response[:10000],
                "source": source,
            }
            if steps:
                # 每条 step 截断防超大，头 50 ＋ 尾 150（中间一行「省略 N 行」）
                from closecrab.core.step_format import cap_steps
                doc["steps"] = cap_steps(steps)
            loop = asyncio.get_event_loop()
            await loop.run_in_executor(None, lambda: (
                self._db.collection("bots").document(self.bot_name)
                .collection("logs").add(doc)
            ))
            log.info(f"Conversation log written: session={session_id[:8] if session_id else '?'} "
                     f"steps={len(steps) if steps else 0}")
        except Exception as e:
            log.warning(f"Failed to write conversation log: {e}", exc_info=True)

    # -- 内部方法 --

    async def _get_or_create_worker(self, user_key: str) -> Worker:
        """获取或创建用户的 Worker（线程安全）。"""
        if user_key not in self._locks:
            self._locks[user_key] = asyncio.Lock()

        async with self._locks[user_key]:
            existing = self._workers.get(user_key)
            if existing and existing.is_alive():
                return existing

            # Worker 不存在或进程已死（interrupt 后）→ 需要创建/重建
            # 优先复用 existing worker 的 session_id（interrupt 保留了它）
            if existing and existing.session_id:
                session_id = existing.session_id
                log.info(f"Reusing interrupted worker's session_id={session_id}")
            else:
                session_id = self.session_mgr.get_active(
                    user_key, worker_type=self._worker_type)
                log.info(f"Loaded session_id from session_mgr: {session_id}")

            if existing:
                try:
                    await existing.stop()
                except Exception:
                    log.debug("停旧 worker 失败，照样换新的", exc_info=True)

            worker = self._create_worker(session_id=session_id)
            if self._channel and hasattr(worker, "set_bg_result_callback"):
                async def _bg_cb(text, uk=user_key):
                    await self._deliver_bg_result(uk, text)
                worker.set_bg_result_callback(_bg_cb)
            worker = await self._start_worker(worker, user_key)
            self._workers[user_key] = worker
            self._save_active_sessions()
            log.info(f"Worker created: type={self._worker_type}, "
                     f"session_id={worker.session_id}, "
                     f"alive={worker.is_alive()}, resume={'yes' if session_id else 'no'}")

            return worker

    async def _sync_model_to_firestore(self, model: str) -> None:
        """把 OpenClaw 实际 default 模型写回 Firestore bots/{name}.model。"""
        if not self._db:
            return
        try:
            await asyncio.to_thread(
                lambda: self._db.collection("bots")
                .document(self.bot_name)
                .update({"model": model})
            )
            log.info(f"Synced model to Firestore: {model}")
        except Exception as e:
            log.warning(f"Failed to sync model to Firestore: {e}")

    def _create_dsh_worker(self, session_id: Optional[str], model: str) -> DSHWorker:
        dsh_bin = os.environ.get("DSH_BIN") or shutil.which("dsh")
        if not dsh_bin:
            npm_global = Path.home() / ".npm-global" / "bin" / "dsh"
            if npm_global.exists():
                dsh_bin = str(npm_global)
        # dsh reaches models through the LiteLLM gateway declared in the
        # profile, so the Firestore model is a plain LiteLLM alias
        # (claude-opus-5, gemini-3.7-flash) — not provider/model.
        return DSHWorker(
            dsh_bin=dsh_bin or "dsh",
            profile=os.environ.get("DSH_PROFILE", "closecrab"),
            dsh_home=os.environ.get(
                "DSH_HOME", str(Path.home() / ".closecrab" / "dsh-home")),
            work_dir=self._work_dir,
            timeout=self._timeout,
            system_prompt=self._system_prompt,
            session_id=session_id,
            model=model,
            bot_name=self.bot_name,
        )

    async def _start_worker(self, worker: Worker, user_key: str) -> Worker:
        """start() 一个刚建好的 worker。jetski / agy 起不来时不再退回 dsh（12-30 起），
        证书问题照旧交给证书监视，其余直接报错让用户知道原因。"""
        if hasattr(worker, "set_bg_step_callback"):
            worker.set_bg_step_callback(self._on_idle_sub_event)
        try:
            await worker.start()
            return worker
        except Exception as e:
            if not isinstance(worker, JetskiACPWorker):
                raise
            from ..workers.jetski_cert_watch import ensure_watch, is_enokey, refresh_hint
            jetski_bin = getattr(worker, "_jetski_bin", "")
            enokey = bool(jetski_bin) and ensure_watch(self.bot_name, jetski_bin)
            if enokey or is_enokey(e):
                try:
                    await worker.stop()
                except Exception as stop_err:
                    log.warning(f"Stopping failed Jetski worker: {stop_err}")
                raise RuntimeError(
                    "Jetski 暂时打不开：这台机器的本机凭据没刷新（多半刚重启过）。"
                    f"请在机器上{refresh_hint()}，刷完自动恢复，会再发飞书通知。") from e
            log.error(f"Jetski/agy worker failed to start: {e}", exc_info=True)
            try:
                await worker.stop()
            except Exception as stop_err:
                log.warning(f"Stopping failed Jetski worker: {stop_err}")
            # 12-30 起不再退回 dsh（dsh 已从部署里移除）：直接把原因告诉用户。
            raise RuntimeError(
                f"{'agy' if isinstance(worker, AgyACPWorker) else 'Jetski'} 打不开：{e}。"
                "多半是没登录或登录过期，登录后再发一条就会重试。") from e

    def _create_worker(self, session_id: Optional[str] = None) -> Worker:
        """创建 Worker 实例（不启动），根据 worker_type 选择实现。"""
        if self._worker_type == "gemini":
            # Claude model names (claude-*) are invalid for Gemini API;
            # pass empty string to let Gemini CLI use its default model.
            gemini_model = self._backbone_model
            if gemini_model and gemini_model.startswith("claude-"):
                gemini_model = ""
            return GeminiACPWorker(
                gemini_bin=shutil.which("gemini") or "gemini",
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                claude_proxy_url=self._claude_proxy_url,
                model=gemini_model,
                bot_name=self.bot_name,
            )
        if self._worker_type == "jetski":
            return JetskiACPWorker(
                jetski_bin=os.environ.get("JETSKI_BIN"),
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=self._backbone_model,
                bot_name=self.bot_name,
            )
        if self._worker_type == "agy":
            return AgyACPWorker(
                agy_bin=os.environ.get("AGY_BIN"),
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=self._backbone_model,
                bot_name=self.bot_name,
            )
        if self._worker_type == "kilo":
            return KiloWorker(
                kilo_bin=shutil.which("kilo") or "kilo",
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=self._backbone_model,
                state_dir=str(self._state_dir),
            )
        if self._worker_type == "dsh":
            return self._create_dsh_worker(session_id, self._backbone_model or "claude-opus-5")
        if self._worker_type == "openclaw":
            oc_bin = shutil.which("openclaw")
            if not oc_bin:
                npm_global = Path.home() / ".npm-global" / "bin" / "openclaw"
                if npm_global.exists():
                    oc_bin = str(npm_global)
            # Model override: 如果 Firestore 的 model 字段是 provider/model 格式
            # （如 google/gemini-3.1-pro-preview），传给 OpenClawWorker
            # 让它在 session 创建后自动切换。否则用 Gateway 默认。
            gateway_default = OpenClawWorker.get_default_model()
            firestore_model = self._backbone_model
            use_model = ""
            if firestore_model and "/" in firestore_model:
                # Firestore model is in provider/model format — use it as override
                use_model = firestore_model
                log.info(
                    f"OpenClaw model override from Firestore: {firestore_model} "
                    f"(gateway default: {gateway_default})"
                )
            elif gateway_default and gateway_default != self._backbone_model:
                # No explicit override, sync gateway default to display
                log.info(
                    f"OpenClaw default model: {gateway_default} "
                    f"(was Firestore: {self._backbone_model})"
                )
                self._backbone_model = gateway_default
                if self._db:
                    asyncio.create_task(self._sync_model_to_firestore(gateway_default))
            return OpenClawWorker(
                openclaw_bin=oc_bin or "openclaw",
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=use_model,  # 非空时触发 per-session model override
                bot_name=self.bot_name,
                gcp_project=os.environ.get(
                    "GOOGLE_CLOUD_PROJECT",
                    os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", ""),
                ),
                gcp_location=os.environ.get(
                    "GOOGLE_CLOUD_LOCATION",
                    os.environ.get("ANTHROPIC_VERTEX_REGION", ""),
                ),
            )
        return ClaudeCodeWorker(
            claude_bin=self._claude_bin,
            work_dir=self._work_dir,
            timeout=self._timeout,
            system_prompt=self._system_prompt,
            session_id=session_id,
            model=self._backbone_model or None,
            effort_level=self._effort_level or None,
        )

    def _save_active_sessions(self):
        """将所有活跃 worker 的 session_id 持久化。"""
        active = {
            user_key: worker.session_id
            for user_key, worker in self._workers.items()
            if worker.session_id
        }
        if active:
            self.session_mgr.save(active, worker_type=self._worker_type)