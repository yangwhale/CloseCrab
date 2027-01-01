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

"""Host channel（主通道）—— 所有 bot 共用的主处理流程。

原名 feishu（`channels/feishu.py` / `FeishuChannel`），2027-01-01 改名；
`closecrab.channels.feishu` 留了兼容壳，`active_channel: feishu` 仍兼容（见 infra/config_store.py）。
收消息、防抖、语音模式名单、主人会话 user_chats、收件箱、斜杠命令、看门狗、
接 App 消息的 host_turn 都在这里。真正连飞书（lark WebSocket ＋ 飞书出站）那部分
由 `feishu_link=off` 关掉（channels/feishu_link.py）；把飞书拆成插件是下一步的事，
所以文件里跟飞书平台本身相关的函数 / 卡片 / lark 调用暂时仍叫 feishu。

Handles:
- Message receiving via WebSocket long connection (lark-oapi SDK)
- Message sending (text + interactive cards)
- Text commands (/status, /end, /restart, /stop, /docs, /context, /sessions)
- Voice message STT
- Emergency stop keywords
- Interactive tool prompts (ExitPlanMode / AskUserQuestion)
- Progress reporting
- Log channel (日志群)
- Team bot collaboration
"""

import asyncio
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import lark_oapi as lark
from lark_oapi import ws as lark_ws

from ..base import Channel
from ...speech.stt import STTEngine

if TYPE_CHECKING:
    from ...bot.botcore import BotCore
    from ...voice.livekit_io import LiveKitVoiceIO

from .tasks import (
    _LogBuffer, _TaskState,
)
from .feishu_io import FeishuIOMixin
from .inbound import InboundMixin
from .turn import TurnMixin
from .interactive import InteractiveMixin
from .progress import ProgressCardsMixin
from .inbox import InboxMixin
from .watchdog import WatchdogMixin
from .commands import CommandsMixin
from .restart import RestartMixin
from .voice import VoiceMixin
from .app_hooks import AppHooksMixin

log = logging.getLogger("closecrab.channels.host")


class HostChannel(
    FeishuIOMixin, InboundMixin, TurnMixin,
    InteractiveMixin, ProgressCardsMixin, InboxMixin, WatchdogMixin,
    CommandsMixin, RestartMixin, VoiceMixin, AppHooksMixin,
    Channel,
):
    """主通道（host，原名 FeishuChannel）：所有 bot 共用的主处理流程。

    飞书那一端：WebSocket 长连接接收消息，lark.Client 发送消息（feishu_link=off 时都不连）。

    Args:
        app_id: 飞书应用 App ID
        app_secret: 飞书应用 App Secret
        core: BotCore 实例
        auto_respond_chats: 自动响应的群聊 chat_id 集合
        stt_engine: STT 引擎实例
        bot_name: Bot 名称
        known_team_bots: 已知 team bot 的 open_id 集合
        team_config: Team 配置
        log_chat_id: 日志群 chat_id
        inbox_config: Bitable inbox 配置
        config_section: 本通道配置在 Firestore 的哪一段 —— "host"（新）或 "feishu"（旧）。
            由 utils/config_store.host_config_section() 决定；运行中回写（voice_mode_users）
            写回同一段，不会读一处写另一处。
    """

    # 类级缺省：测试里常用 __new__ 跳过 __init__ 造实例，回写时也要有一段可写（旧配置段）
    _config_section: str = "feishu"

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        core: "BotCore",
        auto_respond_chats: set[str] | None = None,
        stt_engine: STTEngine | None = None,
        bot_name: str = "default",
        known_team_bots: set[str] | None = None,
        team_config: dict | None = None,
        log_chat_id: str | None = None,
        allowed_open_ids: set[str] | None = None,
        inbox_config: dict | None = None,
        state_dir: str | None = None,
        domain=None,
        allow_all: bool = False,
        livekit_config: dict | None = None,
        feishu_link: bool = True,
        config_section: str = "feishu",
    ):
        self._app_id = app_id
        # bots/{name}.channels.<config_section>：读和回写都用这一段（"host" 或旧的 "feishu"）
        self._config_section = config_section
        # Firestore bots/{name}.feishu_link（缺省 on）。off：不连飞书 WebSocket、出站全部跳过，
        # 其余（主循环、BotCore、LiveKit / App、inbox）照常。见 channels/feishu_link.py。
        self._feishu_link = feishu_link
        self._app_secret = app_secret
        self._core = core
        self._bot_name = bot_name
        self._domain = domain or lark.FEISHU_DOMAIN
        self._auto_respond_chats = auto_respond_chats or set()
        self._stt = stt_engine or STTEngine()
        self._restart_requested = False
        # boot 时刻 (run() 里设真值)；self-restart 冷却锁用，防无限重启循环
        self._boot_time = 0.0
        self._known_team_bots: set[str] = known_team_bots or set()
        self._team_config = team_config
        self._log_chat_id = log_chat_id
        self._log_buffer: _LogBuffer | None = None
        self._allowed_open_ids = allowed_open_ids or set()
        # 白名单为空＝拒绝所有人；显式 allow_all: true 才开放（core/auth.allowlist_permits）
        self._allow_all = allow_all is True
        if self._allow_all:
            log.warning("host: allow_all=true — accepting messages from ANY open_id")
        elif not self._allowed_open_ids:
            log.warning("host: allowlist is empty — all users will be rejected")

        # voice IO 实例引用 (run() 时如果 livekit_config 启用, 实例化并 await start)
        # 注: voice 不做异步双推 — bg callback 只发飞书,
        # voice 同步对话内闭环走 LLM stream,简化为单一推送路径
        self._voice_io: "LiveKitVoiceIO | None" = None
        self._livekit_config = livekit_config or {}

        # user_key -> 最后活跃的 chat_id
        # 从磁盘加载持久化的 user_chats
        self._user_chats_file = None
        self._state_path: Path | None = None
        if state_dir:
            state_path = Path(state_dir)
            state_path.mkdir(parents=True, exist_ok=True)
            self._state_path = state_path
            self._user_chats_file = state_path / "user_chats.json"
        self._user_chats: dict[str, str] = self._load_user_chats()
        # 文字 voice mode: 用户在飞书私聊里说"开启语音模式"后, 后续每条回复
        # (a) 注入 voice-mode-rules 让模型用口语+情绪标签作答
        # (b) 整段 reply 文本走 TTS 合成一条 ogg 语音消息发飞书
        # 跟 /voice livekit 通话是两套独立流程, 这套不需要 webrtc / 浏览器.
        self._text_voice_mode_users: set[str] = self._load_voice_mode_users()
        # 外部注入时声明「这条是用嘴说的」的合成消息 id（CloseCrab App 按住说话）。
        # 处理时按语音模式走（[channel: voice] + 整段 TTS），不管主人有没有开文字语音模式；
        # 处理到就移除。见 inject_synthetic_text(voice=True)。
        self._voice_injected_ids: set[str] = set()
        # user_key -> asyncio.Future（交互式工具回复等待）
        self._pending_input: dict[str, asyncio.Future] = {}
        # 缓存最近的审批/问题卡片（按钮点击后用于保留内容）
        self._last_interactive_card: dict[str, dict] = {}
        #: user_key -> (message_id, card)：还挂着按钮的推荐答案卡（`_send_ask_options_card`）。
        self._open_ask_cards: dict = {}
        # 语音控制卡片: fid -> card message_id（重播进度条 patch 用）
        self._voice_cards: dict[str, str] = {}
        # 跟着服务端播放状态刷新的卡片（2026-12-15）：fid -> (card_id, open_id, chat_id)；每张卡片一个刷新任务
        self._voice_card_meta: dict[str, tuple] = {}
        self._voice_card_tasks: dict[str, asyncio.Task] = {}
        self._voice_card_wake: dict[str, asyncio.Event] = {}
        self._voice_card_shown: dict[str, tuple] = {}
        self._voice_card_cur = ""
        try:
            from ...playback.playstate import STATE as _PLAY_STATE
            _PLAY_STATE.add_listener(self._on_play_state)
        except Exception:
            log.warning("语音卡片挂不上播放状态监听（卡片不会跟着 App 的操作刷新）", exc_info=True)
        # bot 自身的 open_id（on_ready 时获取）
        self._bot_open_id: str = ""
        self._ready = False  # on_channel_ready 之前为 False

        # asyncio event loop 引用（WebSocket 回调在别的线程）
        self._loop: asyncio.AbstractEventLoop | None = None

        # lark API client（发送消息用）。feishu_link=off 时换成替身：所有飞书 API 调用在这一处结束，
        # 写操作返回「成功但跳过」、读操作返回失败，不出网（channels/feishu_link.py）。
        if feishu_link:
            self._client = lark.Client.builder() \
                .app_id(app_id) \
                .app_secret(app_secret) \
                .domain(self._domain) \
                .build()
        else:
            from ..feishu_link import make_client as _feishu_link_off_client
            self._client = _feishu_link_off_client(bot_name)
            log.info("feishu_link=off (bot=%s)：飞书收发全部关闭，其余功能照常", bot_name)

        # WebSocket client（接收消息用）
        self._ws_client: lark_ws.Client | None = None

        # Bot 间通信 Inbox (Firestore)
        self._inbox = None
        if inbox_config:
            from closecrab.infra.firestore_inbox import FirestoreInbox
            self._inbox = FirestoreInbox(
                bot_name=bot_name,
                project=inbox_config.get("project"),
                database=inbox_config.get("database"),
            )

        # 多阶段任务协议 V1 (详见 docs/inbox-task-protocol.md):
        # task_id -> _TaskState. 进程内存, jarvis 重启即丢 (V1 接受).
        self._task_registry: dict[str, _TaskState] = {}
        # CloseCrab App 经 host_turn → inject_synthetic_text 注入的合成 message_id → 原始 source
        # （供 is_control_reply 这种不走播放器的文字回执按原路扇回 App，绝不进 TTS）。
        self._app_synth_sources: dict[str, str] = {}

        # V22: 全局 last inbox activity 时间. 任何 inbox 消息 (kickoff/progress/
        # done/老 fallback receipt) 来都更新. _global_watchdog_ticker 看这个.
        self._last_inbox_activity_at: Optional[datetime] = None

        # P3-3: 入站防抖（合并 1 秒内连续短消息为 1 次 worker turn）
        # 镜像 OpenClaw extensions/feishu/src/auto-reply/inbound-debounce.ts
        # 仅对真人用户文本消息生效；语音/文件/team-bot 直通
        from closecrab.channels.host.debouncer import InboundDebouncer
        self._inbound_debouncer = InboundDebouncer(
            debounce_s=0.8,
            build_key=self._build_debounce_key,
            should_debounce=self._should_debounce_msg,
            on_flush=self._on_debounced_flush,
        )

        # 同一次 cron tick 里到期的多条任务会在几十毫秒内连续落进 inbox。
        # 不合并就是 N 个完整 turn，还被 per-user lock 串成一列挨个跑。
        # 窗口比用户消息那条长：Firestore on_snapshot 的投递可能批到一起也
        # 可能拆开，0.8s 抓不全。
        self._inbox_debouncer = InboundDebouncer(
            debounce_s=1.5,
            build_key=self._inbox_debounce_key,
            on_flush=self._on_inbox_debounced_flush,
        )

    def _load_user_chats(self) -> dict[str, str]:
        """从磁盘加载 user_chats。"""
        if self._user_chats_file and self._user_chats_file.exists():
            try:
                data = json.loads(self._user_chats_file.read_text())
                log.info(f"Loaded {len(data)} user_chats from {self._user_chats_file}")
                return data
            except Exception as e:
                log.warning(f"Failed to load user_chats: {e}")
        return {}

    def _save_user_chats(self):
        """持久化 user_chats 到磁盘（原子写入）。"""
        if self._user_chats_file:
            try:
                tmp = self._user_chats_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._user_chats))
                tmp.replace(self._user_chats_file)
            except Exception as e:
                log.warning(f"Failed to save user_chats: {e}")

    # ── Channel interface ──

    async def start(self):
        """启动飞书 bot（ABC 接口，实际入口是 run()）。"""
        log.info("Starting host channel...")
        # 实际启动逻辑在 run() 中（阻塞式），此方法仅满足 ABC 接口

    async def stop(self):
        """停止飞书 bot。"""
        log.info("Stopping host channel...")
        for _name, _d in (
            ("inbound_debouncer", self._inbound_debouncer),
            ("inbox_debouncer", self._inbox_debouncer),
        ):
            try:
                await _d.close()
            except Exception as e:
                log.debug(f"{_name}.close error (ignored): {e}")

    def run(self, core=None):
        """启动飞书 channel（阻塞式，类似 Discord 的 bot.run()）。"""
        if self._feishu_link:
            self._build_ws_client()

        # 创建 event loop
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._boot_time = time.time()  # self-restart 冷却基准

        # 初始化日志
        if self._log_chat_id:
            async def log_send(text):
                await self._async_send_text(self._log_chat_id, text)
            self._log_buffer = _LogBuffer(log_send)

        # 获取 bot 自身 open_id（feishu_link=off 不问飞书，用占位符 —— 跟取失败时同一个兜底）
        if self._feishu_link:
            self._fetch_bot_info()
        else:
            self._bot_open_id = "_UNKNOWN_BOT_"

        # 通知 Core
        loop.run_until_complete(self._core.on_channel_ready(self))
        self._ready = True

        # 注册飞书大脑桥 → Discord 语音 sidecar 可全双工复用 CloseCrabLLM
        # (Discord 麦克风进 → STT → CloseCrabLLM 飞书 worker → GeminiTTS → Discord 喇叭)
        try:
            from ...voice.discord_voice_sidecar import set_feishu_bridge
            # open_id 优先 allowed_open_ids; 为空时回落最近活跃的 user_chats (持久化加载)
            _voice_open_id = next(iter(self._allowed_open_ids), "")
            if not _voice_open_id and self._user_chats:
                _voice_open_id = list(self._user_chats.keys())[-1]
            _voice_chat_id = self._user_chats.get(_voice_open_id, "") if _voice_open_id else ""
            set_feishu_bridge(self, loop, _voice_open_id, chat_id=_voice_chat_id)
        except Exception as e:
            log.debug(f"注册 Discord 语音大脑桥失败 (不影响飞书/Discord TTS): {e}")

        # 注册飞书桥 → Zello PTT sidecar (接收方向: Zello → STT → BotCore)
        try:
            from ...voice.zello_voice_sidecar import set_feishu_bridge as zello_set_bridge
            zello_set_bridge(self, loop, _voice_open_id, chat_id=_voice_chat_id)
        except Exception:
            log.debug("Zello 桥没挂上（Zello 没装或没开）", exc_info=True)

        # 上线通知
        if self._log_chat_id:
            self._send_text(self._log_chat_id, f"🟢 **{self._bot_name}** 上线")

        log.info(f"Host channel ready: bot_open_id={self._bot_open_id}")
        log.info(f"Auto-respond chats: {self._auto_respond_chats}")

        # 启动 Inbox（Firestore listener 或 Bitable 轮询）
        if self._inbox:
            self._inbox.set_handler(self._on_inbox_message)
            # 「只通知」的消息（feishu-notify.py 交过来的）：零 turn，照原样发飞书 ＋ 扇给 App（12-10）
            if hasattr(self._inbox, "set_notify_handler"):
                self._inbox.set_notify_handler(self._on_inbox_notify)
            self._inbox.start(loop)
            log.info("Inbox started")

        # 有意重启：聊天里补一行「重启完成」（飞书 ＋ App）
        self._restart_notice_task = asyncio.ensure_future(self._post_restart_notice(), loop=loop)

        # /restart 后主动报到 + 暖 worker（读 .restart_greet marker）
        self._restart_greet_task = asyncio.ensure_future(
            self._post_restart_greet(), loop=loop,
        )

        # V22: 启动 V1 任务全局看门狗 ticker (fleet-level, 60s tick / 20min silence)
        self._watchdog_ticker_task = asyncio.ensure_future(
            self._global_watchdog_ticker(), loop=loop,
        )

        # 启动 Registry 心跳
        from ...infra.registry import heartbeat_loop
        inbox_cfg = {"project": self._inbox._project, "database": self._inbox._database} if self._inbox else {}
        self._heartbeat_task = asyncio.ensure_future(heartbeat_loop(self._bot_name, inbox_cfg.get("project"), inbox_cfg.get("database")), loop=loop)

        # 启动 Voice IO (LiveKit Worker, 如果配置启用)
        if self._livekit_config.get("enabled"):
            try:
                from ...voice.livekit_io import LiveKitVoiceIO
                # api_secret 只在 Secret Manager；读不到抛 SecretUnavailable，落到下面的 except。
                from ...infra.secrets import livekit_api_secret
                self._voice_io = LiveKitVoiceIO(
                    feishu_channel=self,
                    bot_name=self._bot_name,
                    lk_url=self._livekit_config["url"],
                    lk_api_key=self._livekit_config["api_key"],
                    lk_api_secret=livekit_api_secret(),
                    frontend_url=self._livekit_config["frontend_url"],
                    hmac_secret=self._livekit_config.get("hmac_secret"),
                    vertex_project=self._livekit_config.get("vertex_project"),
                    vertex_location=self._livekit_config.get("vertex_location", "global"),
                    stt_provider=self._livekit_config.get("stt_provider"),
                    stt_phrase_boost=bool(self._livekit_config.get("stt_phrase_boost", False)),
                )
                loop.run_until_complete(self._voice_io.start())
                # 如果 secret 是新生成的, 回写 Firestore 持久化, 重启后复用
                if self._voice_io.hmac_secret_was_generated:
                    try:
                        from google.cloud import firestore as _fs
                        from ...constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
                        db = _fs.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
                        db.collection("bots").document(self._bot_name).set(
                            {"livekit": {"hmac_secret": self._voice_io.hmac_secret}},
                            merge=True,
                        )
                        log.info("Generated new HMAC secret and persisted to Firestore")
                    except Exception as e:
                        log.warning(f"Failed to persist HMAC secret to Firestore: {e}")
                log.info("LiveKit Voice IO started")
            except Exception as e:
                log.error(f"Failed to start Voice IO (continuing without): {e}", exc_info=True)
                self._voice_io = None

        # 启动 WebSocket（在后台线程中运行，因为 start() 会阻塞）
        # event loop 必须在主线程跑，否则 run_coroutine_threadsafe 的任务无法执行
        try:
            if self._feishu_link:
                ws_thread = threading.Thread(
                    target=self._ws_client.start, daemon=True, name="feishu-ws"
                )
                ws_thread.start()
            else:
                log.info("feishu_link=off：不连飞书 WebSocket（不起 feishu-ws 线程）")
            loop.run_forever()
        except KeyboardInterrupt:
            log.info("Host channel stopped by KeyboardInterrupt")
            # 必须重新抛出。吞掉它 → run() 正常返回 → main.py 的 exit_code 停在 0
            # → run.sh 把 0 判成「异常退出」，于是每次 `launcher.sh stop`（它发的是
            # SIGINT）都会：打一个假的 .dirty_restart 崩溃标记、把 FAIL_COUNT +1、
            # 而且**不退出反而 5 秒后重启**。那个假标记会给下一条用户消息前面插一句
            # 「本 bot 因崩溃重启，忽略之前的 teammate 消息」—— 一句不实的指令。
            # FAIL_COUNT 攒到 10 还会让 run.sh 彻底罢工。
            # 抛出去 main.py 就能判成 130，run.sh 认「信号停止，不重启」。
            # finally 里的清理在异常传播前照常执行。
            raise
        except SystemExit as e:
            if e.code == 42:
                log.info("Restart requested")
                self._restart_requested = True
        finally:
            # Voice IO 先收: 它的 server_task 跑在这个 loop 上,
            # loop 关之前必须把它 await 干净, 不然 livekit-server 那边
            # worker 状态会残留, 正在通话的用户也会突然没回应。
            if self._voice_io is not None:
                try:
                    loop.run_until_complete(
                        asyncio.wait_for(self._voice_io.stop(), timeout=5.0)
                    )
                except asyncio.TimeoutError:
                    log.warning("Voice IO stop timeout, forcing shutdown")
                except Exception as e:
                    log.warning(f"Voice IO stop failed: {e}")
            if hasattr(self, "_heartbeat_task") and not self._heartbeat_task.done():
                self._heartbeat_task.cancel()
            loop.run_until_complete(self._core.shutdown())
            loop.close()
