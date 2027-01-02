"""LiveKit 房间连接 —— bot 在自己那个聊天室里的一张常驻的嘴。

**一条长连接，用斜杠命令开关**
（`/lkon` / `/lkoff`，入口 `enable` / `disable`），开关状态持久化到 Firestore，重启后按上次的意图自动接上。

    /lkon  → 连进房间 <bot_name>，往后每一句 TTS 多复制一路进去
    /lkoff → 断开这一路，其它出口不受影响

这个文件管连接本身：读配置、签票、连房间、断线重连、卡死看门狗、房间 handler、`run_in_room`。
出声在 `speaker`，连接状态在 `state`，App 身份在 `identity`；
状态属性、回复文字 / 音频、本地播放握手、播放控制 RPC 这些 App 协议在 `closecrab/app/` 下
（`status`、`reply_text`、`reply_audio`、`playsync`、`playback_rpc`），连上房间时由 `_session` 注册。
原来整个是一个文件 `livekit/room.py`（docs/architecture.md 3.3.4）。

## 为什么是常驻连接，不是「说一句连一次」

进房间要走完整的信令握手 + ICE + DTLS，是个重量级动作。每说一句话连一次，
第一个字必然被握手时间吃掉，而且房间参与者列表会一直在闪。
出口就该是个开着的口子，有音频就往里灌。

## 现在是唯一的出口

原来是跟 Discord / Zello 并联的额外一路；这两个出口 2027-01-02 归档后，统一播放器只剩这一路。

## bot 之间完全不说话

这张嘴只说不听，而且是**服务端保证**的只说不听：

- `can_subscribe=False` —— SFU 根本不把别人的音轨转发给它，想听也听不到。
- `with_kind("agent")` —— 房间里那个语音助手的混音池按参与者类型挑轨，
  agent 类型不进池子（`lk-gemini-agent/agent.py` 的 `_wanted()`）。

两条管的是相反方向，缺一个漏一头。为什么非要让助手听不见本体：Gemini Live 的
「这句说完该我接了」是模型自己判断的，prompt 劝不住 —— 本体一停嘴它就要接话，
用户听见两个 bot 互相捧哏。

代价说清楚：助手**不知道**本体说过什么。用户接着问「刚才那第二条再讲讲」，
助手是真不知道。要补这个得另外把要点喂给它，不能靠耳朵。
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import threading
import time
from datetime import timedelta

from ..app import attention as app_attention, history_audio as app_audio, chat_shadow as app_chat_shadow, profile as bot_profile
from ..app import status
from ..app.status import _spawn_publish_status
from ..playback import playstate
from . import registry as livekit_registry, state
from .identity import is_app_identity
from .speaker import _OUT_CHANNELS, _OUT_RATE, _gate, _pump

log = logging.getLogger("closecrab.voice.livekit_out")


class _QuietLibwebrtc(logging.Filter):
    """rtc SDK 1.3 起把 libwebrtc 内核的 WARNING / ERROR 也转发到 `livekit` logger：每连一次房间
    几十行（没有 GPU 编码器、单 PC 下 Opus 参数的 BUNDLE 提示、`DataChannelObserver - adapter needed`），
    实测音轨和数据流都正常（`scripts/app-livekit-e2e.py track`）。1.1.8 时 bot.log 里一行都没有，
    这里压回 DEBUG，免得真出事的那一行被淹掉。只动 target 是 libwebrtc 的，SDK 自己（livekit::*）的照常。"""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        if args and args[0] == "libwebrtc" and record.levelno < logging.CRITICAL:
            record.levelno, record.levelname = logging.DEBUG, "DEBUG"
            return logging.getLogger("livekit").isEnabledFor(logging.DEBUG)
        return True


# 按类名判重（模块被 reload 时类对象是新的，isinstance 认不出旧的那个）
if not any(type(f).__name__ == "_QuietLibwebrtc" for f in logging.getLogger("livekit").filters):
    logging.getLogger("livekit").addFilter(_QuietLibwebrtc())


# 重连退避：连上就归零，连不上翻倍封顶。
_RETRY_MIN = 1.0
_RETRY_MAX = 30.0
# SDK 自己的断线重连只试十来次（约十几秒）就放弃，而且放弃后**不发 disconnected**。
# 连接不在 CONNECTED 超过这么久，就当它死了，交给 `_run` 从头重连。
_STUCK_S = 45.0


# ── 状态查询 ──────────────────────────────────────────────────────────

def is_connected() -> bool:
    return state._connected


def has_listener() -> bool:
    """房间里有没有**真人**在听。跟 `is_connected()` 是两件事。

    `is_connected()` 只说明我们这条常驻音轨还连着，**跟房间里有没有人完全无关**
    —— 看门狗会在空房被 SFU 关掉之后一直重连回来（见 `_run`）。所以拿它当
    「有人听见了」用会出事：`/lkon` 一开，飞书那条 ogg 兜底就被永久静音了，
    而用户多数时候根本没打开那个 app，于是语音回复凭空消失。

    判据是**远端参与者里有没有非 agent 的**。房间里常驻的两位都是 agent：
    我们自己（`<bot>-speaker`，token 里 `with_kind("agent")`）和那个语音助手
    worker。真人从 iOS / 浏览器进来是 STANDARD，SIP 打进来是 SIP ——
    所以这里排除 agent 而不是只认 STANDARD，免得以后多一种接入方式就漏判。

    跨线程读 `remote_participants`：取一次快照、只读 kind。读到的是「刚才某一刻」
    的房间，差一拍无所谓 —— 这个判断的后果只是多发或少发一条 ogg，
    不值得为它跟事件循环做一次同步往返。
    """
    room = state._room
    if not state._connected or room is None:
        return False
    try:
        from livekit import rtc
        agent = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
        return any(p.kind != agent for p in list(room.remote_participants.values()))
    except Exception:
        log.debug("数房间里的人失败", exc_info=True)
        return False


# ── 配置 ──────────────────────────────────────────────────────────────

def _load_config(bot_name: str, *, require_enabled: bool = True) -> dict | None:
    """读配置：开关在 `bots/{name}.channels.livekit`，url / api_key 在 `config/livekit`，
    api_secret 在 Secret Manager（`utils.secrets.livekit_api_secret`）。

    凭据放共享位置是因为同一台 SFU 全 fleet 共用一对 key —— 抄六份只会让它们
    慢慢长歪。开关则必须 per-bot：每个 bot 一个房间，各开各的。

    api_secret **只认 Secret Manager**：读不到就记错误、返回 None，这一路不起来；
    不回退 Firestore，也不再认 bot 文档里的 per-bot 覆盖。
    """
    try:
        from google.cloud import firestore
        from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        doc = db.collection("bots").document(bot_name).get()
        if not doc.exists:
            return None
        lk = ((doc.to_dict() or {}).get("channels") or {}).get("livekit") or {}
        if require_enabled and not lk.get("enabled"):
            return None
        shared = db.collection("config").document("livekit").get().to_dict() or {}
    except Exception as e:
        log.warning("读 LiveKit 配置失败: %s", e)
        return None

    from ..infra.secrets import SecretUnavailable, livekit_api_secret
    try:
        api_secret = livekit_api_secret()
    except SecretUnavailable as e:
        log.error("LiveKit api_secret 读不到，LiveKit 输出不启动: %s", e)
        return None

    cfg = {
        "url": lk.get("url") or shared.get("url", ""),
        "api_key": lk.get("api_key") or shared.get("api_key", ""),
        "api_secret": api_secret,
        # 房间名默认就是 bot 名。允许覆盖只是为了排障时能开个测试房间。
        "room": lk.get("room") or bot_name,
    }
    # **缺了就返回 None，不兜底成「连本地」。** 配置单一来源：凭据没配好
    # 应该是一句能看见的报错，不是一条连到不知道哪儿去的连接。
    if not all((cfg["url"], cfg["api_key"], cfg["api_secret"])):
        return None
    return cfg


def _persist_enabled(bot_name: str, enabled: bool) -> None:
    """把长期开关写回 Firestore，跨重启保持。失败只警告，不阻断连/断。"""
    try:
        from google.cloud import firestore
        from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        db.collection("bots").document(bot_name).set(
            {"channels": {"livekit": {"enabled": enabled}}}, merge=True
        )
        log.info("livekit.enabled 持久化为 %s (bot=%s)", enabled, bot_name)
    except Exception as e:
        log.warning("持久化 livekit.enabled 失败 (non-fatal): %s", e)


# 进房票有效期。库默认 6 小时，显式缩到 1 小时：票只在「建连那一刻」被校验，
# 连上之后 SFU 每 5 分钟下发一张续期票（livekit-server roommanager.go
# `tokenRefreshInterval`），SDK 断线续连用的是那张；整条重连（`_run` 看门狗）
# 每次都调这里现签。所以缩短只收窄泄露窗口，不会把长连接踢下线。
_TOKEN_TTL = timedelta(hours=1)


def _build_token(cfg: dict, identity: str) -> str:
    from livekit import api
    return (
        api.AccessToken(cfg["api_key"], cfg["api_secret"])
        .with_ttl(_TOKEN_TTL)
        .with_identity(identity)
        .with_name(identity)
        .with_kind("agent")
        # 必须带这个属性，否则前端会把**本体这条流**当成语音助手本人。
        #
        # `@livekit/components-react` 的 useAgent / useVoiceAssistant 是这么找
        # 助手的（useAgent.ts:528-536）：在远端参与者里取**第一个** kind=AGENT
        # 且属性里**没有** `lk.publish_on_behalf` 的。本体这条流恰好两条都满足，
        # 而且它比 agent job 早进房 —— 于是前端一直盯着一个永远不会写
        # `lk.agent.state` 的参与者看，20 秒握手死线一到就判
        # "Agent joined the room but did not complete initializing"。
        # 真正的助手就在隔壁好好地 listening，前端根本没在看它。
        #
        # 带上这个 key 就被那条 find 跳过了。值填房间名（= bot 名），它不等于
        # 任何 agent 的 identity，所以也不会被当成谁的 worker —— 就是「我不是
        # 助手本人」这一个意思。音频照常播：房间音频走 RoomAudioRenderer，
        # 它渲染所有已订阅音轨，跟挑不挑得中助手无关。
        .with_attributes({"lk.publish_on_behalf": cfg["room"]})
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=cfg["room"],
                can_publish=True,
                can_subscribe=False,      # 服务端强制的「只说不听」
                # ⚠️ **data 必须放开，否则客户端遥控播放器这件事根本不成立。**
                #
                # LiveKit 的 RPC 是架在数据通道上的：客户端 performRpc 过来，
                # 我们**必须回一个响应**，而回响应就是一次 data publish。
                # 关着的话现象是「客户端一直等到超时」，而服务端这边毫无动静 ——
                # 看起来像 RPC 没注册上，其实是回不去。
                #
                # 「只说不听」那条原则没破：`can_subscribe=False` 还在，
                # 我们仍然订阅不到房间里任何音视频轨。放开的只是**控制字**这一格。
                can_publish_data=True,
                # ⚠️ **不给这个权限，运行时写参与者属性（`cc.bot.state`、`cc.status` 等）会静默失效。**
                # （最早是给数字人状态 `cc.avatar.state` 开的，数字人 2027-01-02 归档，权限还得留着。）
                #
                # `set_attributes()` 需要 `canUpdateOwnMetadata`，而它在
                # `VideoGrants` 里默认是 `None` —— 序列化时整个键都不进 JWT，
                # 服务端按 false 处理。跟上面 `can_publish_data` 那次是同一个坑：
                # 客户端永远收不到 `cc.avatar.state`，现象是「开关拨了没反应」，
                # 而服务端日志里状态明明在变。
                #
                # 注意 token 里那句 `with_attributes(...)` 是**入场时**带的初始值，
                # 不需要这个权限 —— 所以「初始属性写得进去」不能证明运行时也行。
                can_update_own_metadata=True,
            )
        )
        .to_jwt()
    )


# ── 连接主体 ──────────────────────────────────────────────────────────

def _reason_name(reason) -> str:  # noqa: ANN001
    """把断开原因的数字翻成名字。日志里只有个 `10` 的话，排障第一步得先去
    查枚举表才知道那是 ROOM_CLOSED —— 那次查表就是这个函数存在的理由。"""
    try:
        from livekit.protocol.models import DisconnectReason
        return f"{DisconnectReason.Name(int(reason))}({int(reason)})"
    except Exception:
        log.debug("DisconnectReason 解析失败，按原值打印", exc_info=True)
        return str(reason)


# ── 挂在这条房间连接上的 handler（反方向：App → bot）──────────────────────
#
# 2026-12-09 App 解耦（设计文档第 2 步）：App 的文字（`lk.chat`）和按住说话（`cc.voice`）
# 原来就在这个文件里处理、经 main.py 那座桥直接注入飞书频道。现在那一半搬到了
# `closecrab/channels/app/`（LiveKit 通道，交给 BotCore，不依赖飞书）。
#
# 但**房间连接仍然只有这一条**：LiveKit 通道不自己连房间，只往这里挂 handler ——
# 每次连上（含重连）`_session` 会把新的 room 交给每个 handler，由它们在 room 上注册
# 自己的流处理器。往 App 回东西也借这条连接（`run_in_room`）。

_room_handlers: list = []     # fn(room)，每次连上房间在 livekit 线程里调
_room_tasks: set = set()      # run_in_room 起的 task，留强引用防被 GC


def add_room_handler(fn) -> None:  # noqa: ANN001
    """挂一个「连上房间就调 `fn(room)`」的 handler（LiveKit 通道用）。要在连房间之前挂。

    已经连着的话，下一次重连才会调到 —— 所以 main.py 在语音 client 启动前就挂好。
    """
    if fn not in _room_handlers:
        _room_handlers.append(fn)


def remove_room_handler(fn) -> None:  # noqa: ANN001
    try:
        _room_handlers.remove(fn)
    except ValueError:
        pass


def _run_room_handlers(room) -> None:  # noqa: ANN001
    for fn in list(_room_handlers):
        try:
            fn(room)
        except Exception:
            log.exception("房间 handler 出错: %r", fn)


def run_in_room(fn) -> bool:  # noqa: ANN001
    """【任意线程】连着房间就在 livekit 线程的 loop 里跑 `fn(room)`（协程函数）。

    没连上返回 False —— 往 App 回的东西都是旁路，丢了就丢了。
    """
    if not state._connected or state._loop is None or state._loop.is_closed():
        return False

    def _spawn() -> None:
        room = state._room
        if room is None or state._loop is None:
            return
        task = state._loop.create_task(fn(room))
        _room_tasks.add(task)
        task.add_done_callback(_room_tasks.discard)

    try:
        state._loop.call_soon_threadsafe(_spawn)
        return True
    except RuntimeError:
        return False


def _publish_reliable(topic: str, payload: dict) -> bool:
    """【任意线程】发一包 reliable 数据给房间里的 App。没连上返回 False。"""
    if not state._connected or state._loop is None or state._loop.is_closed():
        return False
    data = _json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    async def _do() -> None:
        room = state._room
        if room is None:
            return
        try:
            await room.local_participant.publish_data(data, reliable=True, topic=topic)
        except Exception as e:  # noqa: BLE001
            log.warning("发 %s 失败: %s", topic, e)

    try:
        state._loop.call_soon_threadsafe(lambda: state._loop.create_task(_do()) if state._room is not None else None)
        return True
    except RuntimeError:
        return False


async def _session(cfg: dict, identity: str) -> None:
    """连一次房间，推到断为止。断开就正常返回，由 `_run` 决定要不要再连。"""
    from livekit import rtc
    # 这两个模块顶层 import 了本模块（`_publish_reliable`），只能在这里取（第 9 批改由装配层注册）。
    from ..app.playback_rpc import _register_playback_rpc
    from ..app.playsync import _register_reply_rpc, publish_play_state

    room = rtc.Room()
    dead = asyncio.Event()

    @room.on("disconnected")
    def _on_disconnected(reason):  # noqa: ANN001
        state._connected = False
        dead.set()
        log.warning("LiveKit 输出连接断开: %s", _reason_name(reason))

    # auto_subscribe 也关。token 里已经禁了订阅，这是第二层 ——
    # 两层都留着是因为它们失效的方式不一样：一个改配置会破，一个改代码会破。
    await room.connect(cfg["url"], _build_token(cfg, identity),
                       options=rtc.RoomOptions(auto_subscribe=False))
    source = rtc.AudioSource(_OUT_RATE, _OUT_CHANNELS)
    track = rtc.LocalAudioTrack.create_audio_track("bot-speech", source)
    await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE)
    )

    _register_playback_rpc(room)
    # App 断线回来补拉聊天记录（服务端影子，见 `app_chat_shadow`）。
    app_chat_shadow.register_history_rpc(room)
    # App 步骤详情页按日志 id 拉一轮的全部步骤（先内存后 Firestore，见 `core/turn_steps`）。
    from closecrab.core.turn_steps import register_turn_steps_rpc
    register_turn_steps_rpc(room)
    # 历史行的音频按需取回（补拉出来的语音 / 回复行点播放时，见 `app_audio`）。
    app_audio.register_audio_rpc(room)
    # 回复语音本地按序播放：App 回 got / done（见 `_register_reply_rpc`）。
    _register_reply_rpc(room)
    # 用户最后活跃时刻（`cc.attention` RPC ＋ 同名属性，App 闲置休眠的全局联动，见 `app_attention`）。
    app_attention.register(room)
    # App 改头像（以后也可能改显示名）：RPC `cc.profile.set`，写回主库和 LiveKit 库（见 `bot_profile`）。
    bot_profile.register(room)

    # 有人进房间：把服务端播放状态重发一遍（新设备 / 断线重连的立刻对齐，不用等下一次变化）。
    @room.on("participant_connected")
    def _on_join(participant):  # noqa: ANN001
        if is_app_identity(getattr(participant, "identity", None)):
            publish_play_state(playstate.STATE.touch())
    # App → bot 那一半（`lk.chat` / `cc.voice`）由 LiveKit 通道挂进来，见 `add_room_handler`。
    _run_room_handlers(room)
    # 数字人（`avatar_link.attach`，读客户端开关派数字人进来、把 TTS 改道给它）2027-01-02 归档，
    # 见 docs/ARCHIVED.md。`cc.avatar.state` 由房间里的语音助手（`lk-gemini-agent`）写，这张嘴不写。

    state._room, state._source, state._track, state._connected = room, source, track, True
    # 底部状态行补发一次：参与者属性跟着参与者走，重连后是新的参与者，旧值没了；
    # 启动时那份空闲状态也多半是在连上之前记下的（见 `app.status.publish_status_line`）。
    if status._last_status_text:
        _spawn_publish_status(status._last_status_text)
    # 服务端播放状态也补发一次：bot 重连 / 重启时 App 早在房间里，收不到「有人进房间」那一包。
    publish_play_state(playstate.STATE.touch())
    # 一连上先静音 —— 这时候没东西可说，不该往外发包。见 `_gate`。
    _gate(False, "刚连上，还没有要说的")
    log.info("LiveKit 输出已连上房间 %s (identity=%s)", room.name, identity)

    watchdog = asyncio.create_task(_watch_stuck(room, dead))
    try:
        await _pump(dead)
    finally:
        watchdog.cancel()
        state._connected = False
        try:
            await room.disconnect()
        except Exception:
            log.debug("disconnect 失败", exc_info=True)
        state._room = state._source = state._track = None


async def _watch_stuck(room, dead: asyncio.Event) -> None:  # noqa: ANN001
    """SDK 重连放弃后不发 `disconnected`，`dead` 永远等不到 —— 这里补上。

    2026-12-12 实例：hk-jmp 停机三分钟，SDK 在十几秒里试满十次后打出
    `failed to reconnect to the livekit room` 就再无动静；房间状态卡在非
    CONNECTED，`_pump` 原地等，SFU 回来后所有 bot 都没回房，App 连上了却
    一个 bot 都看不见。
    """
    from livekit import rtc
    down_since: float | None = None
    while not dead.is_set():
        await asyncio.sleep(5)
        if room.connection_state == rtc.ConnectionState.CONN_CONNECTED:
            down_since = None
            continue
        now = time.monotonic()
        down_since = down_since or now
        if now - down_since >= _STUCK_S:
            log.warning("LiveKit 输出连接已 %.0fs 不在 CONNECTED（SDK 重连已放弃），强制重连",
                        now - down_since)
            state._connected = False
            dead.set()
            return


async def _run(cfg: dict, identity: str) -> None:
    """看门狗：断了就退避重连，直到 `/lkoff`。

    **为什么非有这一层不可**：这一路只有 bot 自己一个参与者的时候，SFU 会把房间
    当空房关掉（实测连上 120 秒后收到 `ROOM_CLOSED`），而房间一关我们就被踢出来。
    没有重连的话，从那一刻起 `is_connected()` 一直是 False —— 分流那边老老实实
    打着 `livekit=False`，用户在房间里等到天亮也听不到一个字，而且**日志里一切
    正常**，因为确实没人报错。

    人进房间之前 bot 是孤零零的，所以「被关掉」是常态不是异常，退避封顶 30 秒。
    """
    state._has_data = asyncio.Event()
    state._stop_evt = asyncio.Event()
    delay = _RETRY_MIN

    while not state._stopping:
        try:
            await _session(cfg, identity)
            delay = _RETRY_MIN      # 连上过就归零，别让偶发抖动把退避越推越长
        except Exception as e:
            log.warning("LiveKit 输出连接失败: %s", e)
        if state._stopping:
            break
        log.info("LiveKit 输出 %.0fs 后重连房间 %s", delay, cfg["room"])
        try:
            # 用等 stop 事件来代替 sleep：/lkoff 不用干等这一轮退避走完。
            await asyncio.wait_for(state._stop_evt.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        delay = min(delay * 2, _RETRY_MAX)
    log.info("LiveKit 输出已断开")


def start(bot_name: str, config: dict | None = None) -> bool:
    """拉起输出线程。config 不给就按 enabled 从 Firestore 读（开机自启走这条）。"""
    # import 它会把 `publish_play_state` 挂成 `playstate.STATE` 的监听器，要在连房间之前挂上。
    # 原来靠本文件被 import 时顺带执行；拆文件以后是临时的反向依赖，第 9 批改由装配层负责（docs/architecture.md 3.3.4）。
    from ..app import playsync  # noqa: F401
    if state._thread is not None and state._thread.is_alive():
        log.info("LiveKit 输出线程已在跑，跳过")
        return True
    cfg = config or _load_config(bot_name)
    if not cfg:
        return False

    state._stopping = False
    ready = threading.Event()
    # App 聊天框的服务端影子记到这个房间（断线补拉用，见 `app_chat_shadow`）。失败不挡出声。
    try:
        app_chat_shadow.configure(bot_name, cfg["room"])
    except Exception:
        log.warning("App 聊天影子初始化失败（不影响出声）", exc_info=True)
    # App 按住说话的原件按 clip id 存到同一个房间名的目录（`cc.audio` 取，见 `app_audio`）。
    app_audio.configure(cfg["room"])

    def _thread_main() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        state._loop = loop
        ready.set()
        try:
            loop.run_until_complete(_run(cfg, f"{bot_name}-speaker"))
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("LiveKit 输出线程异常退出")
        finally:
            try:
                loop.close()
            finally:
                state._loop = None
                log.info("LiveKit 输出线程退出")

    state._thread = threading.Thread(target=_thread_main, daemon=True, name="livekit-out")
    state._thread.start()
    ready.wait(timeout=5)
    log.info("LiveKit 输出线程已启动 (bot=%s, room=%s)", bot_name, cfg["room"])
    # 登记到 LiveKit 自己的名单库（签发服务只读它，见 `livekit_registry`）。
    state._room_name = cfg["room"]
    # 名片（显示名 ＋ 头像 emoji）：从主库读一次，登记时一起抄进 LiveKit 库，App 随房间名单拿到（见 `bot_profile`）。
    bot_profile.init(bot_name, cfg["room"])
    livekit_registry.register(bot_name, cfg["room"], is_connected, extra=bot_profile.registry_fields())
    return True


def stop() -> None:
    """停掉输出线程。靠 `_stopping` 让 `_pump` 自己返回，不从外面硬停 loop ——
    硬停的话 `room.disconnect()` 那段 finally 根本跑不到，房间里会留一个
    要等服务端心跳超时才消失的僵尸参与者。"""
    state._stopping = True
    state._connected = False
    livekit_registry.stop_heartbeat(state._room_name)
    # 两个等待点都要叫醒：_pump 那个「等音频」，和看门狗那个「等退避」。
    # 只叫醒前一个的话，/lkoff 会卡到本轮退避走完（最长 30 秒）。
    for ev in (state._has_data, state._stop_evt):
        if state._loop is not None and ev is not None:
            try:
                state._loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass
    th = state._thread
    if th is not None:
        th.join(timeout=10)
        if th.is_alive():
            log.warning("LiveKit 输出线程 10s 没退，/lkon 会要求 /restart")
        else:
            state._thread = None


# ── 飞书斜杠命令入口 ──────────────────────────────────────────────────

def enable(bot_name: str) -> tuple[bool, str]:
    """【/lkon】运行时接上这一路 + 持久化 enabled=true。"""
    if is_connected():
        _persist_enabled(bot_name, True)
        return True, "LiveKit 这一路本来就开着。"
    cfg = _load_config(bot_name, require_enabled=False)
    if not cfg:
        return False, "LiveKit 凭据没配全（config/livekit 缺 url / api_key，或 Secret Manager 读不到 api_secret，见 bot.log）。"
    # 先落盘再启动，且启动失败不回滚 —— 用户的意图就是「开」。上一个线程没退
    # 干净只是时序问题，重启一次就会按这个意图连上；回滚成 false 反而把意图丢了。
    _persist_enabled(bot_name, True)
    if not start(bot_name, config=cfg):
        return False, "上一个 LiveKit 输出线程还没退干净。已记为「开」，发 /restart 就会连上。"
    import time as _t
    for _ in range(30):
        if is_connected():
            return True, f"✅ 已接进 LiveKit 房间 `{cfg['room']}`，往后每句话多播一路（重启后保持）。"
        _t.sleep(0.3)
    return True, "⚠️ 线程起来了但还没连上房间，稍等看 bot.log（已设为开）。"


def disable(bot_name: str) -> tuple[bool, str]:
    """【/lkoff】运行时断开这一路 + 持久化 enabled=false。"""
    _persist_enabled(bot_name, False)
    cfg = _load_config(bot_name, require_enabled=False)
    livekit_registry.set_disabled((cfg or {}).get("room") or bot_name)
    if not is_connected() and state._thread is None:
        return True, "LiveKit 这一路本来就没开（已确保关闭态）。"
    stop()
    return True, "✅ LiveKit 这一路已关（重启后也不连）。其它出口不受影响。"
