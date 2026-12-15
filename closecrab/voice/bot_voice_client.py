"""BotVoiceClient —— bot「说话」那一整段的唯一入口（门面层）。

设计文档：`pages/bot-voice-client-design-20261209-123458.html`（Chris 12-09 批了第 1、2 步）。

合成、出声、存档、重播、推 App、状态和步骤，外面只跟这一个对象打交道：

    说一段话        say / interrupt / wait_idle / hint_allowed / live_listeners
    播放控制        control / progress（飞书五个按钮、App、手表、语音口令共用）
    状态和步骤      publish_state / publish_step / publish_status
    起停 / 查询     start / stop / enable / disable / online

## 这一层**只转调，不改行为**（第 1 步）

每个方法内部原样调现有函数 —— `discord_voice_sidecar`、`playback`、`livekit_out`、
`zello_voice_sidecar` 里的那些。全局状态还在那几个模块里，这里一个都没搬
（那是第 3 步）。所以「一个进程一个实例」现在是**约定**不是隔离：
`init_client()` / `get_client()` 拿到的永远是同一个。

## 底下的模块一律懒加载

`closecrab.core.bot` 这类所有 bot 都会走的地方也要拿 client，而不是每个 bot 都装了
livekit / py-cord。所以本模块顶层不 import 任何语音模块，每个方法用到时现取 ——
测试里 monkeypatch `livekit_out.publish_state` 这种写法也照样生效。

## 不在这里的（这次不动）

反方向（App 文字 `lk.chat`、App 语音 `cc.voice` 进 bot）、Gemini Live 那条桥的内部、
飞书 / Discord 文字通道。
"""

from __future__ import annotations

import logging
import sys
import threading
from dataclasses import dataclass
from typing import NamedTuple

log = logging.getLogger("closecrab.voice.bot_voice_client")

#: 前进 / 后退不带 `seconds` / `frac` 时的步长：10 秒。
#: Chris 12-09 13:03：全部统一成 10 秒（「10% 也不太好算」）—— 飞书按钮、语音口令、App、手表一个口径。
#: 原来飞书按钮和语音口令是总长的 10%。
DEFAULT_SEEK_SECONDS = 10.0

CONTROL_ACTIONS = frozenset({"pause", "resume", "replay", "rewind", "forward", "stop"})

#: `interrupt(queue=...)` 的三档。三个调用点原来各停各的，门面层不替它们统一：
#:   all   —— 停播 + 丢掉队列里全部（`barge_in`：飞书用户开口）
#:   hints —— 停播 + 只丢没播的中间提示，正式回复留着（LiveKit 语音来新一句）
#:   keep  —— 只停播，队列不碰（`/stop` 急刹车）
INTERRUPT_QUEUE_MODES = frozenset({"all", "hints", "keep"})

_SIDECAR_MOD = "closecrab.voice.discord_voice_sidecar"


@dataclass
class VoiceConfig:
    """启动时要的那点配置。现在只有一项，第 3 步搬状态时再往里加。"""

    #: bot 的主 channel。主 channel 是 discord 时不另起 Discord 语音 sidecar
    #: （跟 main.py 原来的判断一致）。
    channel_type: str = ""


class Progress(NamedTuple):
    """播放进度。前四项跟 `playback.progress()` 的元组同序，按下标取的老代码照旧能用。

    total <= 0 表示还在生成、总长未知。
    active 是「播放器还咬着这段」（暂停时也为 True），paused 是另一位独立信息。
    """

    played: float
    total: float
    active: bool
    fid: str
    paused: bool = False


# ── 底层模块：懒加载 ─────────────────────────────────────────────────────

def _dvs():
    from . import discord_voice_sidecar as m
    return m


def _zsv():
    from . import zello_voice_sidecar as m
    return m


def _lko():
    from . import livekit_out as m
    return m


def _playback():
    from . import playback as m
    return m


def counts_as_user_return(text: str) -> bool:
    """这条用户消息算不算「人回来了」（解除暂停用）。播放口令、单独的急停词不算；空的不算。"""
    if not text or not str(text).strip():
        return False
    try:
        from closecrab.core import playback_commands, stop_commands
        if playback_commands.match(text) is not None:
            return False
        if stop_commands.match(text) is not None:
            return False
    except Exception:
        log.debug("判播放口令失败", exc_info=True)
    return True


class BotVoiceClient:
    """每个 bot 进程一个。拿实例用模块级的 `get_client()` / `init_client()`。"""

    def __init__(self, bot_name: str = "", cfg: VoiceConfig | None = None):
        self.bot_name = bot_name
        self.cfg = cfg or VoiceConfig()

    # 播放器模块从这里取 —— 测试替换成假播放器只要换这一个口子。
    def _pb(self):
        return _playback()

    # ── 起停 ────────────────────────────────────────────────────────────

    def start(self) -> None:
        """开机自启：TTS 音色 → 语音线程 → Discord 语音 sidecar → Zello → LiveKit 输出。

        跟 main.py 原来那几段一模一样：顺序不变，每一路各自 try，一路失败不影响别的，
        各路照旧按 Firestore 里持久化的开关决定起不起。

        ⚠️ 同步方法（设计稿写的是 async）。底下几个函数都是「拉一条线程就返回」的
        同步调用，而唯一的调用方 main() 不在事件循环里。在事件循环里调请包一层
        `asyncio.to_thread`。
        """
        bot = self.bot_name

        # TTS 音色: bot 级设置, Discord 和 Zello 共用。必须在两个 sidecar 之前、
        # 且不受 voice_sidecar 开关影响 —— 挂在 Discord 启动流程里的话,
        # /discordoff 之后重启就没人读它了。
        try:
            from .tts_config import apply_tts_voice
            apply_tts_voice(bot)
        except Exception as e:
            log.warning(f"读取 TTS 音色失败 (non-fatal): {e}")

        # 语音线程（说话队列 / TTS / 分批 / 喂播放器）: 所有出口共用, 总是起,
        # 不看 Discord 开关。12-09 之前它挂在 Discord sidecar 里, Discord 一关
        # LiveKit 也没声。/discordoff 只撤 Discord 那一路, 不停它。
        try:
            _dvs().start_voice_loop(bot)
        except Exception as e:
            log.warning(f"语音线程启动失败 (non-fatal): {e}")

        # Discord 语音 sidecar (旁路): active channel 非 discord 时, 如配置
        # channels.discord.voice_sidecar=true, 额外拉起一个只做语音输出的 Discord
        # 连接 (后台 daemon 线程, 不收消息)。
        if self.cfg.channel_type != "discord":
            try:
                _dvs().maybe_start_discord_voice_sidecar(bot)
            except Exception as e:
                log.warning(f"Discord 语音 sidecar 启动失败 (non-fatal): {e}")

        # Zello PTT 语音 sidecar
        try:
            _zsv().start(bot)
        except Exception as e:
            log.warning(f"Zello sidecar 启动失败 (non-fatal): {e}")

        # LiveKit 输出旁路 (发送方向: TTS → LiveKit 房间)。跟 Discord / Zello 并联,
        # 由 /lkon /lkoff 控制, 开关状态在 channels.livekit.enabled, 这里按它自启。
        try:
            _lko().start(bot)
        except Exception as e:
            log.warning(f"LiveKit 输出启动失败 (non-fatal): {e}")

    def stop(self) -> None:
        """停掉本进程里的出口，**不改持久化开关**（下次启动照旧按开关来）。

        ⚠️ 只停 LiveKit 和 Zello。Discord sidecar 现在只有一个会把
        `voice_sidecar=false` 写回 Firestore 的停法（`stop_sidecar`），
        拿它当「进程退出时收尾」会让下次重启不再连 Discord —— 所以这里不碰它，
        第 3 步把状态收进实例时再补一个不落盘的停法。要关 Discord 用 `disable("discord")`。
        """
        try:
            _lko().stop()
        except Exception:
            log.warning("停 LiveKit 输出失败", exc_info=True)
        try:
            _zsv().stop()
        except Exception:
            log.warning("停 Zello sidecar 失败", exc_info=True)

    def enable(self, outlet: str) -> tuple[bool, str]:
        """按出口打开（飞书 /discordon /zelloon /lkon /hlson），并持久化。返回 (ok, 给用户看的话)。

        discord / zello / livekit 会阻塞几秒等连上 —— 在事件循环里请包 `asyncio.to_thread`。
        """
        if outlet == "discord":
            return _dvs().start_sidecar(self.bot_name)
        if outlet == "zello":
            return _zsv().start_sidecar(self.bot_name)
        if outlet == "livekit":
            return _lko().start_sidecar(self.bot_name)
        if outlet == "hls":
            return True, _zsv().start_hls()
        raise ValueError(f"未知出口: {outlet}")

    def disable(self, outlet: str) -> tuple[bool, str]:
        """按出口关闭（飞书 /discordoff /zellooff /lkoff /hlsoff），并持久化。

        discord 只断 Discord 连接，语音线程照跑，别的出口不受影响。
        """
        if outlet == "discord":
            return _dvs().stop_sidecar(self.bot_name)
        if outlet == "zello":
            return _zsv().stop_sidecar(self.bot_name)
        if outlet == "livekit":
            return _lko().stop_sidecar(self.bot_name)
        if outlet == "hls":
            return True, _zsv().stop_hls()
        raise ValueError(f"未知出口: {outlet}")

    # ── 说话 ────────────────────────────────────────────────────────────

    def say(self, text: str, fid: str = "", backend: str = "", *,
            zello_fallback: bool = True) -> bool:
        """带情绪标签的文字 → 合成 → 出声 → 存档 → 推 App。立即返回，不阻塞。

        fid 非空 = 正式回复（落盘可重播、上进度条）；空 = 中间提示音。
        一个出口都不在线返回 False。

        zello_fallback：统一播放器没收下、而 Zello 连着时，走 Zello 那条独立 TTS
        （原来散在飞书 / livekit_io 三处的写法）。飞书中间播报原来不走这条，传 False。
        """
        return bool(self.say_route(text, fid, backend, zello_fallback=zello_fallback))

    def say_route(self, text: str, fid: str = "", backend: str = "", *,
                  zello_fallback: bool = True, turn_log: str | None = None) -> str:
        """同 `say`，但告诉你是哪条路收下的：``"player"`` / ``"zello"`` / ``""``。

        飞书判「有没有真人在流式听」要分这两条路（`_heard_live`）：
        Zello 独立路径自己认账，统一播放器那条还得再问出口上有没有人。

        `turn_log`：这段回复属于哪一轮（日志 id，空串＝不属于任何一轮，None＝调用方不知道）。
        播放器收下时连同回复文字一起推给 App，见 `livekit_out.publish_reply_text`。
        """
        took = False
        try:
            took = bool(_dvs().stream_speak_text(text, fid=fid, backend=backend, turn_log=turn_log))
        except Exception:
            log.debug("统一播放器 say 失败", exc_info=True)
        if took:
            return "player"
        if not zello_fallback:
            return ""
        try:
            z = _zsv()
            if z.is_connected():
                z.speak_text(text, fid=fid)
                return "zello"
        except Exception:
            log.debug("Zello say 失败", exc_info=True)
        return ""

    def interrupt(self, reason: str = "", queue: str = "all") -> None:
        """打断：三路一起停。`queue` 决定还没播的那些怎么办，见 `INTERRUPT_QUEUE_MODES`。

        sidecar 模块没加载过就什么都不做 —— 没加载过说明这个进程从没出过声
        （所有出声路径都会先加载它），也就没东西可停；而去 import 它会顺带把
        播放器线程拉起来，没语音的 bot 不该有它。原来 `/stop` 那条就是这么判的。
        """
        if queue not in INTERRUPT_QUEUE_MODES:
            raise ValueError(f"未知 queue 档: {queue}")
        m = sys.modules.get(_SIDECAR_MOD)
        if m is None:
            return
        if queue == "all":
            m.barge_in(reason)
            return
        m.interrupt_playback()
        if queue == "hints" and m._speak_queue is not None:   # noqa: SLF001
            m._flush_hints_from_queue()                        # noqa: SLF001

    def user_message(self, text: str, source: str = "") -> bool:
        """用户发来一条新消息（打字 / 按住说话 / 点选项）。此刻暂停着 ⇒ 解除暂停、丢掉旧的排队段，
        新回复照常立刻播（Chris 2026-12-14 22:49，见 `discord_voice_sidecar.user_returned`）。返回动没动。

        播放口令（「继续」「暂停」…）和单独一个「停」不算「人回来了」—— 前者本身就是在控制播放，
        后者是急停任务。sidecar 没加载过（从没出过声）就什么都不做。
        """
        if not counts_as_user_return(text):
            return False
        m = sys.modules.get(_SIDECAR_MOD)
        if m is None:
            return False
        try:
            return bool(m.user_returned(source))
        except Exception:
            log.debug("user_returned 失败", exc_info=True)
            return False

    async def wait_idle(self, timeout: float = 180.0) -> float:
        """等当前这段念完（队列空、没在合成、播放器不在放）。返回实际等了几秒，超时也返回。"""
        return await _dvs().wait_voice_idle(timeout=timeout)

    def hint_allowed(self) -> tuple[bool, str]:
        """现在能不能插播一句中间提示。返回 (允许吗, 不允许的原因)。"""
        return _dvs().hint_allowed()

    # ── 播放控制 ────────────────────────────────────────────────────────

    def control(self, action: str, fid: str = "", seconds: float | None = None, *,
                frac: float | None = None) -> bool:
        """飞书五个按钮、App、手表、语音口令共用的播放控制。成没成如实返回。

        action ∈ pause | resume | replay | rewind | forward | stop

        - replay：fid 为空时重播「当前这段」（播完了播放器也还记着是哪段）。
        - rewind / forward 的步长（只看一个，优先级从上到下）：
            · ``seconds``：按秒跳。用 `progress()` 的总长换算成比例再 `seek`。
              总长未知（<= 0）就不跳、返回 False —— 跟 `seek` 自己「总长 <= 0 不跳」
              同一个约定。生成中的段，总长是「目前落盘了多少」，跳的仍是实打实的秒数。
            · ``frac``：直接给比例。只给协议层用 —— App / 手表那条 RPC 收的就是比例。
            · 都不给：10 秒（`DEFAULT_SEEK_SECONDS`；12-09 起全部统一成 10 秒）。
          fid 非空时先核对播的是不是这一段，不是就不动（跟原来 `rewind_file` 一样）。
        """
        if action not in CONTROL_ACTIONS:
            raise ValueError(f"未知播放动作: {action}")
        pb = self._pb()
        if action == "pause":
            return bool(pb.pause())
        if action == "resume":
            return bool(pb.resume())
        if action == "stop":
            return bool(pb.stop())
        if action == "replay":
            if not fid:
                pr = pb.progress()
                fid = pr[3] if pr else ""
                if not fid:
                    return False
            # 2026-12-15：重播改服务端播放状态（排进队列最前面，房间里每台设备一起放），语音栈没起才退回老路。
            try:
                m = _dvs()
                if m.replay_supported():
                    return bool(m.request_replay(fid))
            except Exception:
                log.debug("走播放队列重播失败，退回直接重播", exc_info=True)
            return bool(pb.replay(fid))

        # rewind / forward
        if seconds is None and frac is None:
            seconds = DEFAULT_SEEK_SECONDS
        pr = None
        if fid or seconds is not None:
            pr = pb.progress()
            if pr is None or (fid and pr[3] != fid):
                return False
        if seconds is not None:
            total = pr[1]
            if total <= 0:
                return False
            step = abs(float(seconds)) / total
        else:
            step = abs(float(frac))
        return bool(pb.seek(step if action == "forward" else -step))

    def progress(self) -> Progress | None:
        """(played, total, active, fid, paused)；没在播（播放器里没有段）返回 None。"""
        pb = self._pb()
        pr = pb.progress()
        if not pr:
            return None
        played, total, active, fid = pr[:4]
        return Progress(played, total, active, fid, bool(pb.is_paused()))

    # ── 状态和步骤（推给 App 大屏）───────────────────────────────────────

    def publish_state(self, snapshot: dict) -> None:
        """发「此刻的 bot 状态」（cc.bot.state）。没连上静默丢弃 —— 这一路是旁路。"""
        _lko().publish_state(snapshot)

    def publish_step(self, step: dict) -> None:
        """发一条过程步骤（cc.bot.step）。不可靠档，丢了就丢了。"""
        _lko().publish_step(step)

    def publish_status(self, status: dict) -> None:
        """发 App 底部那行状态（cc.status：ctx · 轮次 · worker · 模型，忙时带开始时刻）。去重限频在底下。"""
        _lko().publish_status(status)

    # ── 查询 ────────────────────────────────────────────────────────────

    def live_listeners(self) -> dict[str, bool]:
        """有没有**真人**在流式听：{"discord", "livekit"}。

        Discord 连着语音频道就算（人先在频道里，bot 才进去）；LiveKit 要真去数房间里
        有没有非 agent 的参与者（`livekit_out.has_listener()`）。BotCore 判「要不要让通道发
        播放控制卡片」用（`core/speech.heard_live`）。
        """
        return {"discord": bool(_dvs().is_voice_connected()),
                "livekit": bool(_lko().has_listener())}

    def online(self) -> dict[str, bool]:
        """各出口此刻在不在线：{"discord", "zello", "livekit"}。"""
        return self._pb().outlets()


# ── 进程级单例 ───────────────────────────────────────────────────────────

_client: BotVoiceClient | None = None
_client_lock = threading.Lock()


def init_client(bot_name: str, cfg: VoiceConfig | None = None) -> BotVoiceClient:
    """main.py 启动时调一次，填上 bot 名和配置。返回进程里那唯一一个实例。

    在它之前已经有人 `get_client()` 过的话，拿到的是同一个对象，这里只是补上名字和配置。
    """
    global _client
    with _client_lock:
        if _client is None:
            _client = BotVoiceClient(bot_name, cfg)
        else:
            _client.bot_name = bot_name
            if cfg is not None:
                _client.cfg = cfg
        return _client


def get_client() -> BotVoiceClient:
    """拿进程里那唯一一个实例。还没 `init_client` 就先建一个空名字的（转调本身不需要名字）。"""
    global _client
    with _client_lock:
        if _client is None:
            _client = BotVoiceClient()
        return _client
