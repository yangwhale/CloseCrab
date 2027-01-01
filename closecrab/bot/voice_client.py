"""BotVoiceClient —— bot「说话」那一整段的唯一入口（门面层）。

设计文档：`pages/bot-voice-client-design-20261209-123458.html`（Chris 12-09 批了第 1、2 步）。

合成、出声、存档、重播、推 App、状态和步骤，外面只跟这一个对象打交道：

    说一段话        say / interrupt / wait_idle / hint_allowed / live_listeners
    播放控制        rpc（唯一执行入口）/ intent（飞书卡片、口令）/ control（老接口）/ progress
    状态和步骤      publish_state / publish_step / publish_status
    起停 / 查询     start / stop / enable / disable / online

## 这一层**只转调，不改行为**（第 1 步）

每个方法内部原样调现有函数 —— `discord_voice_sidecar`、`playback`、`livekit_out`、
`zello_voice_sidecar` 里的那些。全局状态还在那几个模块里，这里一个都没搬
（那是第 3 步）。所以「一个进程一个实例」现在是**约定**不是隔离：
`init_client()` / `get_client()` 拿到的永远是同一个。

## 底下的模块一律懒加载

`closecrab.bot`（BotCore） 这类所有 bot 都会走的地方也要拿 client，而不是每个 bot 都装了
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

CONTROL_ACTIONS = frozenset({"pause", "resume", "replay", "rewind", "forward", "stop", "skip"})

#: `cc.playback.<method>` 里会改播放状态的那几个（`progress` / `state` 只读，不在这里）。
RPC_METHODS = frozenset({"pause", "resume", "stop", "skip", "replay", "seek"})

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
    from ..voice import discord_voice_sidecar as m
    return m


def _zsv():
    from ..voice import zello_voice_sidecar as m
    return m


def _lko():
    from ..voice import livekit_out as m
    return m


def _playback():
    from ..playback import output as m
    return m


def counts_as_user_return(text: str) -> bool:
    """这条用户消息算不算「人回来了」（解除暂停用）。播放口令、单独的急停词不算；空的不算。"""
    if not text or not str(text).strip():
        return False
    try:
        from closecrab.core import playback_intent, stop_commands
        if playback_intent.match(text) is not None:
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

    # 语音线程模块（加载过才有；没加载过说明从没出过声，不为一次控制去拉起它）。测试换这个口子。
    def _sidecar(self):
        return sys.modules.get(_SIDECAR_MOD)

    # 服务端播放状态此刻的样子（`intent` 换算用）。测试换这个口子。
    def _snap(self) -> dict:
        from ..playback.playstate import STATE
        return STATE.snapshot()

    # 「这台 App 把这段停了 / 放开了」的账（`livekit_out._paused`）。LiveKit 那一路没加载过就没有账可记。
    def _note_pause(self, fid: str, who: str, paused: bool) -> None:
        m = sys.modules.get("closecrab.voice.livekit_out")
        if m is None:
            return
        try:
            m.note_local_pause(fid, who, paused)
        except Exception:
            log.debug("记 App 暂停失败", exc_info=True)

    def _clear_pause(self, fid: str) -> None:
        m = sys.modules.get("closecrab.voice.livekit_out")
        if m is None:
            return
        try:
            m.clear_local_pause(fid)
        except Exception:
            log.debug("清 App 暂停失败", exc_info=True)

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
            from ..speech.tts_config import apply_tts_voice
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
                  zello_fallback: bool = True, turn_log: str | None = None,
                  display: str | None = None, publish_text: bool = True,
                  feishu_card: bool = True) -> str:
        """同 `say`，但告诉你是哪条路收下的：``"player"`` / ``"zello"`` / ``""``。

        飞书判「有没有真人在流式听」要分这两条路（`_heard_live`）：
        Zello 独立路径自己认账，统一播放器那条还得再问出口上有没有人。

        `turn_log`：这段回复属于哪一轮（日志 id，空串＝不属于任何一轮，None＝调用方不知道）。
        播放器收下时连同回复文字一起推给 App，见 `livekit_out.publish_reply_text`。

        `display`：推给 App 显示的那份（完整回复，含代码块 / 表格）；None ＝ 跟念的同一份。
        只念 `text`。Zello 那条不推 App，用不到它。

        `publish_text` / `feishu_card`：见 `discord_voice_sidecar.stream_speak_text`（讲课投屏分段用）。
        """
        # `<display>` 块只显示不念（2027-01-01）：所有出声都经这里，最后兜一道。
        from ..core.display_tags import drop_blocks
        text = drop_blocks(text or "")
        if not text.strip():
            return ""
        took = False
        try:
            kw = {} if publish_text and feishu_card else {"publish_text": publish_text, "feishu_card": feishu_card}
            took = bool(_dvs().stream_speak_text(text, fid=fid, backend=backend, turn_log=turn_log,
                                                 display=display, **kw))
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
        """用户发来一条新消息（打字 / 按住说话 / 点选项）。返回动没动播放。

        2026-12-22（Chris 14:08–14:12）起两种暂停分开：
        - **手动暂停**着（App 按钮 / 耳机 / 锁屏 / 飞书卡片 / 口令）：停着的那段「搁置」—— 退出暂停、不再挡队列，
          新回复正常播；那段的音频和停的位置都留着（`playstate.STATE.shelved`），App 气泡显示「停在 0:23」，
          点它的继续从原位置接着放。新回复放完**不**自动回去接着放。两段之间的手动 hold 一并取消。
        - **按住说话自动暂停**着（App 发 `cc.playback.pause {reason:"ptt"}`）：什么都不动，松手照常继续、放完再放新回复。
        - 没暂停：什么都不动（打字不打断正在念的）。

        12-20 ~ 12-22 这里恒返回 False（「新消息永远不丢旧回复」）：那时分不出两种暂停，按住说话造成的暂停里落进
        上一条的转写，旧规则（12-14）把停着的段整段扔掉、松手的「继续」无段可放。现在 ptt 暂停不动，手动暂停只搁置不丢。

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

    def rpc(self, method: str, payload: dict | None = None, who: str = "") -> bool:
        """**播放控制的唯一执行入口**（2026-12-15，Chris 11:50「飞书那几个按钮做得跟 App 一样，用同样的 API 调同样的接口」）。

        `method` / `payload` 就是 App 发的 `cc.playback.<method>` RPC 的方法名和入参，原样进来：

            pause / resume  {fid?}   停 / 接着放。暂停 ＝ 整个队列停；没在放时按暂停 ＝ 下一段先停住
            stop            {}       打断（三路一起闭嘴，状态回空闲）
            skip            {fid?}   跳过这段，下一段立刻开播
            replay          {fid?}   重播：服务端状态换成这段，房间里每台设备一起放（不带 fid ＝ 当前段）
            seek            {sec, fid?} 按秒挪；{delta} 是老 App 的比例（-1..1）

        谁在调：App 的 RPC（`livekit_out._register_playback_rpc`，`who` ＝ App 的 identity）、飞书卡片按钮和
        语音 / 文字口令（经 `intent` 换算成同一条 RPC 再进这里，`who` 为空）、老接口 `control`。
        所有路径最后都落到 `playback.*` / 语音线程的 `request_*`，它们改的是服务端播放状态（`playstate.STATE`），
        状态一变就广播 `cc.playback.state`，每台 App 和飞书卡片都跟着对齐。成没成如实返回。
        """
        if method not in RPC_METHODS:
            raise ValueError(f"未知播放控制: {method}")
        body = payload if isinstance(payload, dict) else {}
        # 每一次都留一行：谁发的、发了什么、状态版本号从几到几（2026-12-15 13:27：Chris 说手机上点了 Mac 不跟，
        # 当时日志里分不出哪下是 Mac、哪下是 iPhone，也看不出版本号涨没涨 —— 只能去设备上捞 App 日志）。
        # 「谁」只用来记账（`_note_pause`），**不参与任何判断**：同一条 RPC 不管谁发，改出来的状态一样。
        before = self._ver()
        try:
            ok = self._rpc(method, body, who)
        except Exception:
            log.exception("播放控制 cc.playback.%s %s from=%s 出错", method, body, who or "-")
            raise
        after = self._ver()
        log.info("播放控制 cc.playback.%s %s from=%s → ok=%s 状态 v%s→v%s%s", method, body, who or "-", ok,
                 before, after, "" if after != before else "（没变，不广播）")
        return ok

    def _ver(self):
        try:
            return self._snap().get("ver")
        except Exception:  # noqa: BLE001  只为记日志
            log.debug("读播放状态版本号失败（只影响日志）", exc_info=True)
            return None

    def _rpc(self, method: str, body: dict, who: str) -> bool:
        fid = str(body.get("fid", "") or "")
        pb = self._pb()

        if method in ("pause", "resume"):
            return self._pause_resume(pb, method, fid, who, ptt=body.get("reason") == "ptt")
        if method == "stop":
            return bool(pb.stop())
        if method == "skip":
            m = self._sidecar()
            if m is None:
                return False
            scope = str(body.get("scope") or "").strip().lower()
            if scope not in ("", "turn", "section"):
                return False
            if scope == "section":
                return bool(m.request_skip(fid, scope="section"))
            return bool(m.request_skip(fid))
        if method == "replay":
            if not fid:
                pr = pb.progress()
                fid = pr[3] if pr else ""
                if not fid:
                    return False
            raw_q = body.get("queue")
            queue: list[str] | None = None
            if raw_q is not None:
                if not isinstance(raw_q, list) or len(raw_q) > 16:
                    return False
                if not all(isinstance(x, str) and bool(x.strip()) for x in raw_q):
                    return False
                queue = [x.strip() for x in raw_q]
            # 重播改服务端播放状态（排进队列最前面、当前段让路，房间里每台设备一起放），语音栈没起才退回只动播放器的老路。
            m = self._sidecar()
            try:
                if m is not None and m.replay_supported():
                    if queue:
                        return bool(m.request_replay(fid, queue=queue))
                    return bool(m.request_replay(fid))
            except Exception:
                log.debug("走播放队列重播失败，退回直接重播", exc_info=True)
            return bool(pb.replay(fid))
        # seek
        if "sec" in body:
            try:
                sec = float(body.get("sec"))
            except (TypeError, ValueError):
                return False
            if not -3600 <= sec <= 3600:
                return False
            if fid:
                pr = pb.progress()
                if pr is None or pr[3] != fid:
                    return False
            return bool(pb.seek_seconds(sec))
        try:
            frac = float(body.get("delta", 0))
        except (TypeError, ValueError):
            return False
        if not -1.0 <= frac <= 1.0:
            return False
        return bool(pb.seek(frac))

    def _pause_resume(self, pb, action: str, fid: str, who: str, ptt: bool = False) -> bool:  # noqa: ANN001
        """暂停 / 继续，并记下暂停的来源（2026-12-22，见 `_pause_resume_inner` 前后）。

        - `ptt` ＝ App 按住说话自动发的（入参 `reason:"ptt"`，`CCPTTPause`）。只有这一下真的把播放停下来（之前在放 /
          新记了 hold）才记成 ptt；已经停着时来的 ptt 暂停不改来源（不把手动降成 ptt）。
        - 其余暂停一律手动：停着时再按也改记成手动 —— iPhone 按住说话停着、Mac 按了暂停 ⇒ 以最后一次为准，算手动。
        - ptt 的继续（松手）只在此刻还是 ptt 停着时才生效；被改成手动了（别的设备按了暂停）就不动、回 False ——
          用户明确要停，松手不该把它放起来。
        """
        from ..playback.playstate import STATE, PTT, MANUAL
        if action == "resume" and ptt:
            kind = STATE.pause_kind()
            if kind != PTT:
                log.info("按住说话松手的继续不生效：%s", "这次暂停是手动的（以最后一次暂停为准）" if kind else "没在停着")
                return False
        if action == "resume" and fid and not ptt:
            pos = STATE.shelved_pos(fid)
            cur, st, _mode = STATE.current()
            if pos is not None and (fid != cur or st == "idle"):
                return self._resume_shelved(pb, fid, pos)
        was = STATE.pause_kind()
        ok = self._pause_resume_inner(pb, action, fid, who)
        if action == "pause":
            # ptt 只在这一下之前没停着（＝ 是它停下来的）时才记；之前已经手动停着就保持手动
            STATE.note_pause(PTT if (ptt and was != MANUAL) else MANUAL)
        return ok

    def _resume_shelved(self, pb, fid: str, pos: float) -> bool:  # noqa: ANN001
        """点了搁置段的继续：从停的位置接着放（服务端状态换成它，跟重播同一条路，只是起点不是 0）。"""
        m = self._sidecar()
        try:
            if m is not None and m.replay_supported():
                ok = bool(m.request_replay(fid, pos=pos))
                log.info("继续搁置的段 fid=%s 从 %.1fs → ok=%s", fid, pos, ok)
                return ok
        except Exception:
            log.debug("继续搁置的段失败", exc_info=True)
        return False

    def _pause_resume_inner(self, pb, action: str, fid: str, who: str) -> bool:  # noqa: ANN001
        """暂停 / 继续。不带 fid ＝ 停 / 放当前段（或两段之间按 ＝ 下一段先停住 / 取消）。

        带 fid（新 App 点名，2026-12-14 晚）：**只在播放器正放着这一段时才动播放器** —— App 本地在放一段旧的、
        服务端在推别的段时，点名停的是那段旧的，不能把服务端这边停了；另外记下「这台 App 把这段停了 / 放开了」，
        这段要是轮到 App 本地播，`wait_local_done` 停着的时间不算超时、不往下轮（Chris 12-14 21:51）。回 True：
        App 那边的状态已经是用户要的了。
        """
        if not fid:
            ok = bool(pb.pause() if action == "pause" else pb.resume())
            if action == "resume":
                # 谁按的继续都算「大家接着放」：App 记在账上的「这段我停着」一并作废，
                # 否则飞书 / 口令按的继续之后，那笔旧账让 `wait_local_done` 以为还停着（12-15）。
                from ..playback.playstate import STATE
                cur = STATE.current()[0]
                if cur:
                    self._clear_pause(cur)
            return ok
        if who:
            self._note_pause(fid, who, action == "pause")
        # 2026-12-15 起改的是**服务端播放状态**：`progress()` 对每台 App 本地播的段（local，播放器不经手）也报这段，
        # 所以 local / live 都走第一支，`playback.pause/resume` 同时动播放器和状态，状态一变就广播。
        pr = pb.progress()
        m = self._sidecar()
        cur_reply = getattr(m, "_current_reply_fid", "") if m is not None else ""
        if pr and pr[3] == fid:
            pb.pause() if action == "pause" else pb.resume()
        elif fid != cur_reply:
            # 点名的这段服务端已经不在管了（App 那边状态旧了一拍：刚播完、刚换段）：
            # 用户要的是「停 / 接着放」，照不点名处理 —— 正放着别的段就停它，没在放就让下一段先停住
            # （2026-12-14 22:49：暂停 ＝ 整个队列一起停）。
            pb.pause() if action == "pause" else pb.resume()
        else:
            # 当前段是它、播放器却在放别的（不该出现）：不碰播放器，只改状态。
            pb.state_only(action)
        if action == "resume":
            pb.clear_hold_next()
            # 谁按的继续都清整段的「停着」账（2026-12-15 13:27）：原来只有不带身份的入口（飞书）才清，
            # App 按继续只撤掉自己那一笔 —— Mac 停、iPhone 继续以后服务端还以为 Mac 停着（`local_paused` 为真），
            # 等本地播完时停着的时间不算、迟迟不往下轮。播放状态只有一份，停 / 放对所有设备一样，不分是谁按的。
            self._clear_pause(fid)
        return True

    def intent(self, intent: str, fid: str | None = None,
               seconds: float = DEFAULT_SEEK_SECONDS) -> tuple[bool, str]:
        """不会读状态的入口（飞书卡片按钮、语音 / 文字口令）用的：意图 → 跟 App 同一套换算 → `rpc`。

        换算规则在 `playstate.command_for`（逐条照抄 App 的 `CCPlaySync.command`），所以飞书上点 ⏸ 跟 App 上点 ⏸
        发出来的是同一条 `cc.playback.pause {fid}`，进的是同一个 `rpc`。返回 (成没成, 发的方法名；没事可做为 "")。
        """
        from ..playback.playstate import command_for
        cmd = command_for(intent, fid, self._snap(), seconds=seconds)
        if cmd is None:
            return False, ""
        method, payload = cmd
        ok = self.rpc(method, payload)
        log.info("播放控制（意图 %s %s）→ cc.playback.%s %s ok=%s", intent, fid or "当前段", method, payload, ok)
        return ok, method

    def control(self, action: str, fid: str = "", seconds: float | None = None, *,
                frac: float | None = None) -> bool:
        """老接口（按动作名直接调），转成 `rpc` 那一条。新代码用 `intent`（哑终端）或 `rpc`（RPC 原样转发）。

        action ∈ pause | resume | replay | rewind | forward | stop | skip

        - replay：fid 为空时重播「当前这段」（播完了也还记着是哪段）。
        - rewind / forward 的步长（只看一个，优先级从上到下）：
            · ``seconds``：按秒跳（`cc.playback.seek {sec}`，跟新 App 一样；总长未知时按已落盘的长度算）。
            · ``frac``：直接给比例（老 App 的 `{delta}`）。
            · 都不给：10 秒（`DEFAULT_SEEK_SECONDS`；12-09 起全部统一成 10 秒）。
          fid 非空时先核对播的是不是这一段，不是就不动。
        """
        if action not in CONTROL_ACTIONS:
            raise ValueError(f"未知播放动作: {action}")
        if action in ("pause", "resume", "stop"):
            return self.rpc(action, {})
        if action in ("replay", "skip"):
            return self.rpc(action, {"fid": fid} if fid else {})
        # rewind / forward
        sign = 1.0 if action == "forward" else -1.0
        if seconds is None and frac is not None:
            if fid:
                pr = self._pb().progress()
                if pr is None or pr[3] != fid:
                    return False
            return self.rpc("seek", {"delta": sign * abs(float(frac))})
        if seconds is None:
            seconds = DEFAULT_SEEK_SECONDS
        body = {"sec": sign * abs(float(seconds))}
        if fid:
            body["fid"] = fid
        return self.rpc("seek", body)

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
