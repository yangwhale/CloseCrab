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

这个文件只有组合类、`__init__`（全部共享状态都在这里初始化）和生命周期；各职责在同目录的 mixin 里
（worker_pool / routing / turn / commands / outlet / lecture / speaking / app_state / background / turn_meta），
拆法见 docs/architecture.md 3.3.2。日志一律用 logger `closecrab.core.bot`（搬家前的名字）。
"""

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Optional, TYPE_CHECKING

from ..core.auth import Auth
from ..core.session import SessionManager
from ..workers.base import Worker

if TYPE_CHECKING:
    from ..channels.base import Channel
    from google.cloud.firestore import Client as FirestoreClient

from .worker_pool import WorkerPoolMixin
from .routing import RoutingMixin
from .turn import TurnMixin
from .commands import CommandsMixin
from .outlet import OutletMixin
from .lecture import LectureMixin
from .speaking import SpeakingMixin
from .app_state import AppStateMixin
from .background import BackgroundMixin
from .turn_meta import TurnMetaMixin

log = logging.getLogger("closecrab.core.bot")


class BotCore(
    WorkerPoolMixin, RoutingMixin, TurnMixin, CommandsMixin, OutletMixin, LectureMixin,
    SpeakingMixin, AppStateMixin, BackgroundMixin, TurnMetaMixin,
):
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
        #: 落盘（`open_ask.<bot>.json`），自重启后读回来，App 上没点的选项卡不会丢（2027-01-02）。
        from .open_ask import OpenAskStore
        self._open_ask: dict[str, tuple[str, list[str], list[str]]] = OpenAskStore(
            self._state_dir / f"open_ask.{bot_name}.json")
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
