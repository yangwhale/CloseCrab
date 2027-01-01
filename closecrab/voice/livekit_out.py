"""LiveKit 语音输出旁路 —— bot 在自己那个聊天室里的一张常驻的嘴。

跟 Discord sidecar / Zello sidecar 是同一类东西：**一条长连接，用斜杠命令开关**
（`/lkon` / `/lkoff`），开关状态持久化到 Firestore，重启后按上次的意图自动接上。

    /lkon  → 连进房间 <bot_name>，往后每一句 TTS 多复制一路进去
    /lkoff → 断开这一路，其它出口不受影响

## 为什么是常驻连接，不是「说一句连一次」

进房间要走完整的信令握手 + ICE + DTLS，是个重量级动作。每说一句话连一次，
第一个字必然被握手时间吃掉，而且房间参与者列表会一直在闪。
出口就该是个开着的口子，有音频就往里灌。

## 这一路跟 Discord / Zello 是并联，不是二选一

原来的分流是 `if Discord else Zello` —— 互斥，因为那两个都是「同一个人的耳朵
在哪」的问题。LiveKit 这一路不一样：**它是额外加的一路**。Discord 开着就两边
都出声，Discord 关了就只有这边出声。判断各自独立，谁也不压着谁。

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
import audioop
import json as _json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import timedelta

from ..app import attention as app_attention, history_audio as app_audio, chat_shadow as app_chat_shadow, profile as bot_profile
from . import avatar_link
from ..livekit import registry as livekit_registry
from ..playback import playstate

log = logging.getLogger("closecrab.voice.livekit_out")
#: 同一个 logger 的别名 —— `publish_reply_text` 的参数 `log`（日志 id）把模块名 `log` 遮住了。
_log = log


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

# 进来的是 Discord 那条链路的通用格式：48kHz 立体声 s16。
# LiveKit 这边发单声道 —— 房间里放的是 bot 的人声，立体声没有信息量，
# 白占一倍带宽。
_IN_RATE = 48000
_OUT_RATE = 48000
_OUT_CHANNELS = 1
_FRAME_MS = 20
_FRAME_BYTES = _OUT_RATE * _OUT_CHANNELS * 2 * _FRAME_MS // 1000  # 1920

# 房间名 == bot 名 == agent 那边的人格文件名。三处必须对齐，
# 所以这里不给改名的余地。

_thread: threading.Thread | None = None
_loop: asyncio.AbstractEventLoop | None = None
_room = None          # rtc.Room
_source = None        # rtc.AudioSource
_track = None         # rtc.LocalAudioTrack —— 没在说话时 mute 掉，见 `_gate`
_sink = None          # 非 None 时音频改道给它（数字人），否则直接发布

_connected = False
_stopping = False
_pending = bytearray()          # 只在 _loop 线程里碰
_has_data: asyncio.Event | None = None
_stop_evt: asyncio.Event | None = None   # 让重连退避能被 /lkoff 立刻叫醒
_room_name: str | None = None            # 当前登记在 LiveKit 名单库里的房间名

# 重连退避：连上就归零，连不上翻倍封顶。
_RETRY_MIN = 1.0
_RETRY_MAX = 30.0
# SDK 自己的断线重连只试十来次（约十几秒）就放弃，而且放弃后**不发 disconnected**。
# 连接不在 CONNECTED 超过这么久，就当它死了，交给 `_run` 从头重连。
_STUCK_S = 45.0


# ── 状态查询 ──────────────────────────────────────────────────────────

def is_connected() -> bool:
    return _connected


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
    room = _room
    if not _connected or room is None:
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
                # ⚠️ **不给这个权限，回报数字人状态会静默失效。**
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


# ── 写入（从别的线程调） ───────────────────────────────────────────────

def write_threadsafe(stereo_pcm48: bytes) -> None:
    """从 TTS 线程喂一段 48k 立体声 PCM 进来。跟 zello 那个同名函数一个用法。

    没连上就**静默丢弃** —— 这一路是旁路，它没开不该影响别的出口，更不该
    往上抛异常把整条 TTS 打断。
    """
    if not _connected or _loop is None or _loop.is_closed():
        return
    try:
        mono = audioop.tomono(stereo_pcm48, 2, 0.5, 0.5)
    except Exception:
        log.exception("立体声转单声道失败，丢弃这一段")
        return
    try:
        _loop.call_soon_threadsafe(_enqueue, mono)
    except RuntimeError:
        pass  # loop 正在关，丢掉就行


# ── Bot 状态：发给 iOS 那块大屏 ──────────────────────────────────────
#
# 两条出口，**故意不同**，因为这两类东西的性质不一样：
#
#   publish_state  当下的状态（在跑吗、几个子 agent、在等你吗）
#                  → 参与者属性。**有持久性**：客户端中途进来立刻看到现况。
#                    代价是每改一次走一趟信令，所以要去重、要限频。
#   publish_step   滚动的流水（刚读了哪个文件）
#                  → 数据包，**不可靠档**。过期就没用，丢了也无所谓，
#                    而且频率高，走属性会拿信令刷屏。
#
# 判据是「客户端晚来一秒还需要它吗」：需要 → 属性；不需要 → 数据包。

_STATE_ATTR = "cc.bot.state"
_STEP_TOPIC = "cc.bot.step"

_last_state_json: str | None = None
_last_state_at: float = 0.0
#: 上一份发出去的快照是哪一轮（`log`）。换轮的那一份不吃限频，见 `publish_state`。
_last_state_log: str | None = None
_last_state_title: str = ""
#: 属性最快多久发一次。**不是画面流畅度旋钮，是信令预算** ——
#: 属性走的是信令通道，跟音视频抢的不是同一条路，但房间里每个人都要收。
_STATE_MIN_INTERVAL = 0.5


def publish_state(payload: dict) -> None:
    """发一份「此刻的状态」。**没连上就静默丢弃**，这一路是旁路。

    同样的内容不重发（属性是覆盖语义，重发只是白花一趟信令）。
    """
    global _last_state_json, _last_state_at, _last_state_log, _last_state_title
    if not _connected or _loop is None or _loop.is_closed():
        return
    try:
        text = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        log.exception("状态序列化失败，丢弃")
        return
    now = time.monotonic()
    # ⚠️ 比的时候把 `sec` 剔掉。它就是「跑了多久」，每次快照都在变 ——
    #    拿整份去比，**这个去重永远不命中**，等于没写。
    #    客户端的计时本来就是本地外推的，`sec` 晚几秒到没有影响。
    key = _json.dumps({k: v for k, v in payload.items() if k != "sec"},
                      ensure_ascii=False, sort_keys=True)
    if key == _last_state_json:
        return
    # ⚠️ 限频这里**只拦「没结束」的中间态**。turn 结束那一下必须立刻发出去，
    #    否则屏幕会停在「还在跑」上直到下一次状态变化 —— 而那可能是几分钟后。
    # ⚠️ 换了一轮（`log` 变了）的第一份也不拦：被拦掉的中间态**没有补发**，要等下一次状态变化。
    #    上一轮刚收尾（那一下刚发过）、紧接着下一轮开始（Inbox 排队的消息就是这样），
    #    新一轮的 log / task 会被吞掉 —— App 步骤详情页就认不出新的一轮。（2026-12-14）
    # ⚠️ 短标题（`title`）刚到的那一份也不拦：它是一轮里只来一次的后台结果，被拦掉就要等下一次状态变化才补上。
    log_id = payload.get("log")
    title = payload.get("title") or ""
    if (payload.get("on") and now - _last_state_at < _STATE_MIN_INTERVAL and log_id == _last_state_log
            and title == _last_state_title):
        return
    _last_state_json, _last_state_at, _last_state_log, _last_state_title = key, now, log_id, title
    try:
        _loop.call_soon_threadsafe(_spawn_publish_state, text)
    except RuntimeError:
        pass


def publish_step(payload: dict) -> None:
    """发一条流水。丢了就丢了 —— 走不可靠档，别为它重传。"""
    if not _connected or _loop is None or _loop.is_closed():
        return
    try:
        text = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        log.warning("步骤数据包序列化失败，这一步不推 App", exc_info=True)
        return
    try:
        _loop.call_soon_threadsafe(_spawn_publish_step, text)
    except RuntimeError:
        pass


# ── 底部状态行（`cc.status`）：App 聊天页输入栏下面那行小灰字 ─────────────
#
# 内容跟飞书进度卡片底部那行一样（耗时 · ctx · 轮次 · worker · 模型），JSON 由
# `core/app_status.build_app_status` 产出。跟 `cc.bot.state` 分开一个键：那份是「这一轮在干什么」，
# 一轮结束就没有新内容了；这份空闲时也要在（ctx、轮次、模型），而且字段少、变得慢。
#
# 耗时不在里面 —— 给 `started_at`，App 自己每秒算，所以一轮里属性只在 ctx / 轮次变了时才动。

_STATUS_ATTR = "cc.status"

#: 上一次**发出去**（或没连上时记下）的原文。去重用；重连后补发也用它。
_last_status_text: str | None = None
_last_status_at: float = 0.0
#: 同一轮里 ctx / 轮次变化最快多久发一次。比 `cc.bot.state` 的 0.5 秒宽得多：
#: 这行字一秒变一次谁也不看，信令却是房间里每个人都要收的。
_STATUS_MIN_INTERVAL = 3.0


def publish_status(payload: dict) -> None:
    """发一份底部状态行。去重 + 限频；`busy` 翻转（开始 / 结束）那一下不限频。

    **没连上也记下来**（不发），连上房间时 `_session` 会补发最后一份 ——
    启动时那份空闲状态多半就是在连上之前算出来的，不记就丢了，App 要等到下一轮才有这行字。
    """
    global _last_status_text, _last_status_at
    try:
        text = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except Exception:
        log.exception("状态行序列化失败，丢弃")
        return
    if text == _last_status_text:
        return
    now = time.monotonic()
    prev_busy = None
    if _last_status_text:
        try:
            prev_busy = bool(_json.loads(_last_status_text).get("busy"))
        except Exception:       # noqa: BLE001
            log.debug("上一条状态包解析失败，忙闲变化按未知算", exc_info=True)
            prev_busy = None
    flipped = prev_busy is None or prev_busy != bool(payload.get("busy"))
    if not flipped and now - _last_status_at < _STATUS_MIN_INTERVAL:
        return
    _last_status_text, _last_status_at = text, now
    # ⚠️ 先记下、再看连没连上。`_session` 那边是先置 `_connected` 再读这份 ——
    #    两边顺序反过来的话，恰好夹在中间的那一份两边都看不见，就丢了。
    if not _connected or _loop is None or _loop.is_closed():
        return
    try:
        _loop.call_soon_threadsafe(_spawn_publish_status, text)
    except RuntimeError:
        pass


def _spawn_publish_status(text: str) -> None:
    if _room is None or _loop is None:
        return
    _loop.create_task(_do_publish_status(text))


async def _do_publish_status(text: str) -> None:
    room = _room
    if room is None:
        return
    try:
        await room.local_participant.set_attributes({_STATUS_ATTR: text})
    except Exception as e:      # noqa: BLE001
        log.warning("发底部状态行失败: %s", e)


def _spawn_publish_state(text: str) -> None:
    if _room is None or _loop is None:
        return
    _loop.create_task(_do_publish_state(text))


def _spawn_publish_step(text: str) -> None:
    if _room is None or _loop is None:
        return
    _loop.create_task(_do_publish_step(text))


async def _do_publish_state(text: str) -> None:
    try:
        await _room.local_participant.set_attributes({_STATE_ATTR: text})
    except Exception as e:      # noqa: BLE001
        # 发不出去不该把语音那一路带走，记一笔就算。
        log.warning("发状态失败: %s", e)


async def _do_publish_step(text: str) -> None:
    from livekit import rtc
    try:
        await _room.local_participant.publish_data(
            text.encode("utf-8"), reliable=False, topic=_STEP_TOPIC)
    except Exception as e:      # noqa: BLE001
        log.debug("发流水失败（不可靠档，忽略）: %s", e)


def _enqueue(mono: bytes) -> None:
    _pending.extend(mono)
    if _has_data is not None and not _has_data.is_set():
        _has_data.set()


def clear() -> None:
    """丢掉还没播出去的音频。

    三个地方会调：barge-in（用户开口了）、重播（从头讲，旧的那段作废）、
    拖动进度条。共同点是**队列里那些话已经不作数了**，再播出来就是自说自话。

    ⚠️ **挂了数字人的话，这里必须连它一起清。**
    只清本地缓冲的话，已经发给数字人的那几百毫秒还在它手里 ——
    它会接着对完口型再停。现象是「我已经在讲新的了，屏幕上那张脸还在念
    上一句」，而且嘴型跟声音完全对不上。这正是数字人最掉价的那种失效。

    ## ⭐⭐ 清完必须 `flush()` 换一条流，只 `clear_buffer()` 是不够的

    `DataStreamAudioOutput` 有两个方法，干的**不是一件事**：

        clear_buffer()  只发一条 `lk.clear_buffer` RPC 通知对端把缓冲丢掉，
                        **`_stream_writer` 一个字都不碰**
        flush()         关掉当前这条字节流、置空，下一次 `capture_frame`
                        才会 `stream_bytes()` 重开一条

    对端收到 clear_buffer 就把那条流当作作废了。我们这边流还开着，于是
    **之后写进去的每一帧都掉进黑洞** —— 不报错、不抛异常、不断线。

    Chris 2026-09-18 测出来的四条现象，全是这一个因：

        1. 第一次播放好使（流是新的）
        2. 开着 Avatar 点重播 → 卡住（走 clear()，流被判死还继续写）
        3. 把 Avatar 关掉 → 语音模式接着播（出口切回本地音轨，绕开那条死流）
        4. 再打开 Avatar → 又好了（重建会话 ＝ 新的 sink ＝ 新的流）

    所以顺序是**先通知对端丢、再把流关掉**：反过来的话 clear_buffer 发出去时
    流已经没了，`_started` 那道门会让它直接 return，对端手里那几百毫秒就留下了。
    """
    if _loop is None or _loop.is_closed():
        return
    def _do():
        _pending.clear()
        # 顺序无所谓，两个各清各的：本地音轨的队列、数字人那边的在途缓冲。
        if _sink is not None:
            try:
                # ⭐ 先通知对端丢缓冲、再换一条流。**两步的顺序和理由都在
                #    `AvatarAudioSink` 里**，这边只说「被打断了」。
                _sink.interrupt()
            except Exception:
                log.debug("打断数字人失败", exc_info=True)
        if _source is not None:
            try:
                _source.clear_queue()
            except Exception:
                log.debug("clear_queue 失败", exc_info=True)
    try:
        _loop.call_soon_threadsafe(_do)
    except RuntimeError:
        pass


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


def _set_sink(sink) -> None:  # noqa: ANN001
    """换音频出口。`None` = 改回直接发布自己的音轨。

    给 `avatar_link` 用。**只换出口、不动 `_pending`** —— 切换那一刻
    缓冲里可能还有半句话，丢掉的话听起来是「说到一半被掐了」。

    ⚠️ **摘掉旧出口前先把它那条字节流关上。** 不关的话流一直开着，对端
    （已经在收摊的 worker）那条 reader 也就一直等着结束标记。表现是
    「数字人走了，但网关那边的会话要等空闲回收才还槽位」——
    而槽位一共就一路。
    """
    global _sink
    if _sink is not None and _sink is not sink:
        _sink.aclose()
    _sink = sink
    log.info("音频出口切到 %s", "数字人" if sink is not None else "本地音轨")


# 打开之后先垫多少静音再放真声音。**给客户端的抖动缓冲一点时间攒起来** ——
# 不垫的话，刚恢复转发的头几个包可能落在对端还没准备好的窗口里，第一个字被削。
_WARMUP_MS = 200


def _still_playing() -> bool:
    """播放器是不是还在播当前这一段（在播 ＝ 有段在、没 IDLE、没暂停）。

    暂停算「不在播」—— 暂停时就该静音：不发包，客户端也才知道真停了。
    问不到就当不在播：宁可偶尔多关一次（下次开口会重新打开），
    也别因为一个异常让轨一直开着白发包。
    """
    try:
        from ..playback import output as playback
        # 只看播放器本身（2026-12-15）：`playback.progress()` / `is_paused()` 现在会把 App 本地播的段
        # （服务端状态里在放、播放器不经手）也算进去，拿它判会让这条音轨在没声音时一直开着白发包。
        p = playback.player_progress()
        return bool(p and p[2]) and not playback.get_player().is_paused
    except Exception:
        log.debug("问播放器状态失败，按不在播处理", exc_info=True)
        return False


def _gate(open_: bool, why: str) -> bool:
    """开 / 关这条本地音轨。返回这次是不是**刚从关变成开**（调用方据此垫预热）。

    ## 为什么要关（2026-09-24）

    `_pump` 注释里原来写着「不补静音，安静就该真安静」—— **这个前提不成立**。
    `rtc.AudioSource` 是原生源，契约是按采样率持续产出 10ms 帧，**队列空了就产零**。
    所以不喂数据也在发，而且这一路连 DTX 都没开 ⇒ 没人说话时满速约 50 包/秒发静音，
    整天不停。客户端于是永远觉得「有声音在放」：手机不能歇，iOS 也一直以为我们在播
    （耳机按键永远发 pause 就是这么来的）。

    `LocalAudioTrack.mute()` **对订阅端是真停，对上行不是**。实测订阅端：6 秒 30 包 → mute 后 1 包 →
    unmute 立刻恢复。**不撤轨、不重新协商**，SFU 还会给客户端发「这条轨静音了」
    的信令，客户端可以据此停掉自己的音频引擎。

    ⚠️ 更正（2026-12-19 lk-hk 抓包）：上面「6 秒 30 包」≈ 5 包/秒是 DTX 的速率，不是 50 包/秒 ——
    DTX 其实一直是开着的（SDK 默认，`ListParticipants` 显示 disable_dtx=false、mime audio/red）。
    `mute()` 在 Rust SDK 里只是 `set_enabled(false)` ＋ 通知 SFU：WebRTC 规则是禁用的音轨照样编码发送，
    所以 bot **上行一直在发**约 4.75 包/秒（每 420 ms 一大一小两个舒适噪声包，音频电平扩展 = -127 dBov），
    只是 SFU 不再转发给 App（App 下行 0 包）。真要停上行只能 unpublish；7 个 bot 合计只省约 47 包/秒、
    约 4 KB/s，且每次重新发布有重协商成本，12-19 评估后未做。

    数字人接管出口时（`_sink` 非 None）本地轨根本不用，一直关着。
    """
    trk = _track
    if trk is None:
        return False
    want_muted = not open_
    if trk.muted == want_muted:
        return False
    try:
        trk.unmute() if open_ else trk.mute()
    except Exception:
        log.warning("音轨%s失败（%s）", "打开" if open_ else "静音", why, exc_info=True)
        return False
    log.info("本地音轨%s（%s）", "打开" if open_ else "静音 —— 不发包了", why)
    return open_


async def _pump(dead: asyncio.Event) -> None:
    """把攒下的 PCM 按 20ms 一帧喂给 LiveKit。

    `capture_frame` 内部有队列、满了会 await —— 节奏就是靠它定的，
    这边不用自己 sleep 限速。喂不满一帧就等着，不补静音。

    ⚠️ 「不补静音」**不等于**「不发包」—— 原生 AudioSource 队列空了会自己产零帧。
    真正让它安静的是 `_gate` 把轨 mute 掉（2026-09-24 才发现这个前提不成立）。

    `dead` 是本次连接的墓碑。没有它的话房间塌了这个循环还在原地转 ——
    往一个已经断开的 source 里灌帧不报错，于是外面永远等不到「该重连了」。
    """
    from livekit import rtc
    assert _has_data is not None
    while not _stopping and not dead.is_set():
        if len(_pending) < _FRAME_BYTES:
            _has_data.clear()
            try:
                await asyncio.wait_for(_has_data.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                # ⭐ 一整秒没有新音频 ＝ 这句说完了。**把流关掉，下一句开新的。**
                #
                # 不关也能用：写进同一条开着的流里，对端接着读 —— 今天线上跑的
                # 就是这样，好几条回复会拼成一段一百多秒的音频。
                #
                # 但那让「隔一会儿再说下一句」和「第一次说话」走**不同的路**：
                # 前者依赖一条已经开了很久的流还活着。而今天刚查出来的那个 bug
                # 正是「以为流还活着，其实对端早判死了」—— 同一类，静默、不报错。
                #
                # 关掉之后两者结构上就一样了：**每一句都是一条新流**，
                # 而「第一句总是好使」是已经反复验证过的路径。
                #
                # 代价只有一次 `stream_bytes()`，比一次静默失效便宜太多。
                if _sink is not None:
                    _sink.end_utterance()
                # 说完了就不发包。见 `_gate`。
                #
                # ⚠️ 「一秒没新数据」**不等于**「说完了」。2026-09-24 实测：一段 36 秒的
                #    回复，TTS 是按句生成的，第 8 秒处停了 5 秒才吐下一句 —— 这里把轨
                #    关了，5 秒后再开、再垫 200ms 预热。Chris 听到的是「播报被打断」。
                #    所以关之前**问播放器**：它还在播这一段（哪怕缓冲暂时空着）就别关；
                #    真播完了、或者用户按了暂停，才关。
                if _still_playing():
                    log.debug("缓冲空了一秒但播放器还在播这一段（TTS 句间停顿），不关轨")
                else:
                    _gate(False, "这一段播完了")
                continue
            continue
        chunk = bytes(_pending[:_FRAME_BYTES])
        del _pending[:_FRAME_BYTES]
        # 挂了数字人就改道给它，由它对口型再发布；否则直接发自己的音轨。
        # **两者只能走一个** —— 同时走房间里会有两路声音，听着像回声。
        out = _sink if _sink is not None else _source
        if out is None:
            continue
        if out is _source and _gate(True, "有音频要播"):
            # 刚打开：先垫一小段静音，让对端缓冲攒起来再放真声音，不削第一个字。
            silence = bytes(_FRAME_BYTES)
            for _ in range(_WARMUP_MS // _FRAME_MS):
                await _source.capture_frame(
                    rtc.AudioFrame(silence, _OUT_RATE, _OUT_CHANNELS, _FRAME_BYTES // 2)
                )
        try:
            await out.capture_frame(
                rtc.AudioFrame(chunk, _OUT_RATE, _OUT_CHANNELS, _FRAME_BYTES // 2)
            )
        except Exception:
            log.exception("capture_frame 失败，停止本轮推流")
            return


# ── 客户端遥控播放器（RPC） ────────────────────────────────────────────

# 方法名统一前缀，别跟 LiveKit 自己的 `lk.*` 撞。
_RPC_PREFIX = "cc.playback."


def _sidecar():
    """语音线程那个模块（加载过才有；没加载过说明从没出过声，不为查状态去拉起它）。"""
    import sys as _sys
    return _sys.modules.get("closecrab.voice.discord_voice_sidecar")


def _register_playback_rpc(room) -> None:  # noqa: ANN001
    """把服务端播放器的那几个控制暴露成 RPC，让 app 能遥控。

    ## 为什么是 RPC 而不是数据消息

    这几个都是**动作**，而且调用方要知道成没成 —— 暂停在「已经播完了」
    之后按下去应该返回 false，不是静默无事发生。数据消息是单向的，
    给不了这个回执。

    ## 为什么挂在这条流上

    `playback` 管的就是**这条出口在播什么**，控制它的入口挂在同一个
    参与者身上最直白。飞书卡片上那五个按钮操作的也是同一个播放器 ——
    所以手机上按暂停、飞书卡片上的进度条会跟着停，两边本来就是一个东西。

    ⚠️ **不在这一层做鉴权。** 能进这个房间就说明已经拿到过房间 token，
    而房间 token 是 bot 自己签给指定用户的。在这儿再判一次 identity
    只会多一处会跟签发逻辑跑偏的地方。

    ## 都走 `BotVoiceClient.rpc`（唯一执行入口，2026-12-15）

    改状态的六个方法（pause / resume / stop / skip / replay / seek）这里只解包、校验入参，原样交给
    `BotVoiceClient.rpc(method, payload, who)`。飞书卡片按钮、语音 / 文字口令先按 App 的规则
    （`playstate.command_for` ＝ App 的 `CCPlaySync.command`）换算成**同一条** RPC，再进同一个 `rpc` ——
    Chris 12-15 11:50：「飞书那几个按钮做得跟 App 一样，用同样的 API 调同样的接口」。
    `seek` 收 `{sec}`（新 App）或比例 `{delta}`（老 App，-1..1）。client 每次现取，不在注册时捕获。
    """
    from ..bot.voice_client import get_client

    def _reply(ok: bool, **extra) -> str:
        return _json.dumps({"ok": bool(ok), **extra})

    def _body_who(data) -> tuple[dict, str]:  # noqa: ANN001
        try:
            body = _json.loads(data.payload or "{}")
        except Exception:
            log.debug("播放控制数据包 JSON 解析失败，按空包处理", exc_info=True)
            body = {}
        if not isinstance(body, dict):
            body = {}
        return body, str(getattr(data, "caller_identity", "") or "")

    def _handler(method: str):
        """pause / resume / stop / skip / replay / seek：入参原样交给 `BotVoiceClient.rpc`（唯一执行入口，2026-12-15）。
        飞书卡片按钮、语音 / 文字口令换算成同一条 RPC 后也进那里 —— 不再各有一套判断。"""
        async def _h(data) -> str:  # noqa: ANN001
            body, who = _body_who(data)
            # 播放控制是用户动作（任何一台 App 上按的）：记一笔「用户在关注」，手机闲置计时复位（`app_attention`）。
            app_attention.note(f"cc.playback.{method}", who)
            if method == "seek":
                # 入参校验在这里回清楚的错误文字（App 会打日志），执行仍在 rpc。
                if "sec" in body:
                    try:
                        sec = float(body.get("sec"))
                    except Exception:
                        log.debug("seek 参数 sec 解析失败", exc_info=True)
                        return _reply(False, error="sec 不是数字")
                    if not -3600 <= sec <= 3600:
                        return _reply(False, error="sec 超出范围")
                else:
                    try:
                        frac = float(body.get("delta", 0))
                    except Exception:
                        log.debug("seek 参数 delta 解析失败", exc_info=True)
                        return _reply(False, error="delta 不是数字")
                    if not -1.0 <= frac <= 1.0:
                        return _reply(False, error="delta 要在 -1..1 之间")
            if method == "skip":
                if _sidecar() is None:
                    return _reply(False, error="语音栈没起")
                scope = body.get("scope")
                if scope not in (None, "", "turn", "section"):
                    return _reply(False, error="scope 只能是 turn 或 section")
            if method == "replay":
                q = body.get("queue")
                if q is not None and (not isinstance(q, list) or len(q) > 16
                                      or not all(isinstance(x, str) and bool(x.strip()) for x in q)):
                    return _reply(False, error="queue 必须是最多 16 个非空 fid 的数组")
                if not body.get("fid"):
                    pr = get_client().progress()
                    if not pr or not pr.fid:
                        return _reply(False, error="没有可重播的段")
            return _reply(get_client().rpc(method, body, who=who))
        return _h

    async def _progress(data) -> str:   # noqa: ANN001
        # (played_s, total_s, active, fid, paused)；拿不到就是现在没在播。
        pr = get_client().progress()
        if not pr:
            m = _sidecar()
            return _reply(True, active=False,
                          queued=int(m.pending_reply_count()) if m is not None else 0)
        played, total, active, fid, paused = pr
        m = _sidecar()
        queued = int(m.pending_reply_count()) if m is not None else 0
        # total<=0 表示还在生成、总长未知 —— 如实传，**别编一个分母**，
        # 客户端才不会把「15/16s」显示成快播完了。
        # ⚠️ `active` 和 `paused` 是**两位独立的信息**，不要用一位去推另一位：
        #      active=True,  paused=False → 正在出声
        #      active=True,  paused=True  → 停住了，但随时能继续
        #      active=False               → 空了，没东西可继续
        #    只发 `active` 的话，客户端分不出前两种 —— 2026-09-22 的
        #    「暂停之后按钮不变成播放」就是这么来的。
        return _reply(True, active=bool(active), paused=paused,
                      played=round(played, 2),
                      total=(round(total, 2) if total > 0 else None), fid=fid,
                      queued=queued)

    async def _state(data) -> str:      # noqa: ANN001
        """拉一次服务端播放状态（2026-12-15）。新 App 连上 / 重连 / 发现版本号断了时调；也是校时样本：
        App 记下发出和收到的时刻，回包里的 `now` 落在两者中点附近（见 docs/voice-playback-state.md「校时」）。
        调过的 App 记为「认服务端状态」，`choose_mode` 才敢让多台设备各自本地播。"""
        who = str(getattr(data, "caller_identity", "") or "")
        if _app_sender_ok(who):
            note_sync_app(who)
        snap = playstate.STATE.snapshot()
        return _reply(True, state=snap, now=snap["now"])

    handlers = {name: _handler(name) for name in ("pause", "resume", "stop", "replay", "seek", "skip")}
    handlers.update({"progress": _progress, "state": _state})
    for name, fn in handlers.items():
        try:
            room.local_participant.register_rpc_method(_RPC_PREFIX + name, fn)
        except Exception:
            log.exception("注册 RPC 失败: %s%s", _RPC_PREFIX, name)
    log.info("播放控制 RPC 已注册: %s", ", ".join(_RPC_PREFIX + n for n in handlers))


# ── 挂在这条房间连接上的 handler（反方向：App → bot）──────────────────────
#
# 2026-12-09 App 解耦（设计文档第 2 步）：App 的文字（`lk.chat`）和按住说话（`cc.voice`）
# 原来就在这个文件里处理、经 main.py 那座桥直接注入飞书频道。现在那一半搬到了
# `closecrab/channels/livekit.py`（LiveKit 通道，交给 BotCore，不依赖飞书）。
#
# 但**房间连接仍然只有这一条**：LiveKit 通道不自己连房间，只往这里挂 handler ——
# 每次连上（含重连）`_session` 会把新的 room 交给每个 handler，由它们在 room 上注册
# 自己的流处理器。往 App 回东西也借这条连接（`run_in_room`）。

#: token 服务（livekit-frontend `app/api/token/route.ts`）给浏览器和原生 app 签的 identity：
#: `voice_assistant_user_${crypto.randomUUID()}` —— randomUUID 输出小写 v4 UUID。
#: ⚠️ 那边改了 identity 规则，这里必须跟着改，否则 app 发的字全被丢掉、回复音频也发不到。
_APP_IDENTITY_RE = re.compile(
    r"^voice_assistant_user_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

_room_handlers: list = []     # fn(room)，每次连上房间在 livekit 线程里调
_room_tasks: set = set()      # run_in_room 起的 task，留强引用防被 GC


def _app_sender_ok(identity) -> bool:  # noqa: ANN001
    """发送方是不是 app / 浏览器里的真人。bot 的嘴（`*-speaker`）、语音助手（`agent-*`）、
    别的 bot 都天然不匹配 —— 精确匹配比「排除这几种」更紧，以后多一种机器参与者也进不来。"""
    return isinstance(identity, str) and _APP_IDENTITY_RE.fullmatch(identity) is not None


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
    if not _connected or _loop is None or _loop.is_closed():
        return False

    def _spawn() -> None:
        room = _room
        if room is None or _loop is None:
            return
        task = _loop.create_task(fn(room))
        _room_tasks.add(task)
        task.add_done_callback(_room_tasks.discard)

    try:
        _loop.call_soon_threadsafe(_spawn)
        return True
    except RuntimeError:
        return False


#: 念给 TTS 的情感标签（`[casually]`、`[thinking]` …）。2026-12-21 起 App 收到的是完整回复
#: （含代码块 / 链接 / 任务列表），所以三样不当标签：后面紧跟 `(` 的（markdown 链接 `[文字](url)`）、
#: 空白开头的（`[ ]` 复选框、shell 的 `[ -f x ]`）、`[x]` 复选框。代码块 / 行内代码里一律不动（见 `_reply_line`）。
_TAG_RE = re.compile(r"\[(?![\s\]])(?![xX]\])[^\[\]\n]{1,24}\](?!\()[ \t]*")
#: 围栏代码块的开 / 关行（CommonMark 子集，跟 App 的 CCMarkdownBlocks 一致：``` / ~~~ ≥3、缩进 ≤3）。
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")


def _strip_tags_prose(line: str) -> str:
    """一行正文：剥情感标签（行内代码里的不动）、行内连续空白并成一个（行首缩进保留）。"""
    out, pos = [], 0
    for m in _INLINE_CODE_RE.finditer(line):
        out.append(_TAG_RE.sub("", line[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_TAG_RE.sub("", line[pos:]))
    s = "".join(out)
    indent = s[:len(s) - len(s.lstrip(" \t"))]
    return indent + re.sub(r"[ \t]+", " ", s[len(indent):]).rstrip()


def _reply_line(text: str) -> str:
    """App 聊天框左边显示的那条回复：把念给 TTS 的情感标签剥掉，并去掉正文里的「📎 已发到 App：…」
    成功提示行（App 直接看附件气泡或卡片；「⚠️ 没发 …」失败警告保留，2026-12-30）。

    2026-12-21 起推给 App 的是完整回复（`speech.pick_reply_display`），不再是给 TTS 滤过的那份，
    所以这里要认 markdown：围栏代码块原样（缩进、空行、方括号都不动），正文里只剥标签、并空白，
    连续空行并成一个。
    """
    if not text:
        return ""
    from ..core.send_file import is_sent_line
    # `<display>` 标签不显示、内容留着（2027-01-01）。BotCore 出口已经剥过，这里兜漏网的。
    from ..core.display_tags import strip_tags
    text = strip_tags(text)
    lines: list[str] = []
    fence = ""          # 当前所在代码块的开围栏（如 "```"）；空＝在正文里
    blank = False
    for raw in text.splitlines():
        if fence:
            lines.append(raw)
            m = _FENCE_RE.match(raw)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not raw.strip()[len(m.group(1)):].strip():
                fence = ""
            continue
        m = _FENCE_RE.match(raw)
        if m and not (m.group(1)[0] == "`" and "`" in raw.strip()[len(m.group(1)):]):
            fence = m.group(1)
            lines.append(raw.rstrip())
            blank = False
            continue
        s = _strip_tags_prose(raw)
        if is_sent_line(s):
            continue
        if not s.strip():
            if not blank and lines:
                lines.append("")
            blank = True
            continue
        lines.append(s)
        blank = False
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip("\n").lstrip()


#: 回复的附加信息（数据包，reliable）：`{"v":1, "fid", "log"?, "queued"}`。App 拿它
#: ① 把气泡挂到对应那一轮的「步骤」图标上（`log`，不再按到达先后猜）；
#: ② 知道这段声音还在排队（`queued`），播放控制先画成「待播」。
#: App 读不到 `lk.transcription` 的 attributes（SDK 的 `session.messages` 只给 id / 时间 / 文字），所以另发一包。
REPLY_META_TOPIC = "cc.reply.meta"


def reply_meta_payload(fid: str, log: str | None, queued: bool) -> dict:
    """`cc.reply.meta` 的内容。`log is None`（调用方不知道这段属于哪一轮）就不带 `log` 键 ——
    跟「明确不属于任何一轮」（空串）分开：App 对前者照老规矩按先后猜，对后者不猜。"""
    d: dict = {"v": 1, "fid": fid, "queued": bool(queued)}
    if log is not None:
        d["log"] = str(log)
    return d


def publish_reply_text(text: str, fid: str, source: str = "voice", *,
                       log: str | None = None, queued: bool = False, spoken: bool = False) -> None:
    """【任意线程】bot 一条完整回复，文字进 App 聊天框（左边、bot 一侧）。

    负责人 12-07 23:0x：聊天框里只有自己的语音条、看不到 bot 回了什么，像在自言自语。
    走 `lk.transcription` 文本流（App 的 session.messages 本来就收），发给房间里所有人。
    没连上就算了，这一路是旁路 —— 但**先记影子**（`app_chat_shadow`，段 id 同一个 `ccr-<fid>`）：
    App 不在场时 bot 说的话，回来后靠 `cc.history` 补出来（2026-12-10）。
    `source`：播放器念的回复是 ``voice``；BotCore 自己跑 App 打字那一轮时回 ``app``。

    **什么时候调**（2026-12-14 改）：播放器**收下**这一段的那一刻（`discord_voice_sidecar.stream_speak_text`），
    不是轮到它开播时 —— 声音排队不再压着文字。`queued=True` 表示声音还在排队，App 先画「待播」。
    `log`：这段属于哪一轮（日志 id；空串＝不属于任何一轮；None＝不知道），进影子、进 `cc.reply.meta`、
    也挂在 `lk.transcription` 的 attributes `cc.log` 上（App 目前读不到，留给以后）。
    `spoken`：这一行有没有真的进 TTS（播放器收下的 ⇒ True；BotCore 自己跑那一轮没念、只发文字的 ⇒ False），
    进影子 `spoken`、随 `lk.transcription` 下发 `cc.spoken`（2027-01-01）。
    """
    line = _reply_line(text)
    if not line:
        return
    row = app_chat_shadow.record(f"ccr-{fid}", "bot", source, line, log=log, spoken=spoken)
    if not _connected or _loop is None or _loop.is_closed():
        return
    attrs = {"lk.transcription_final": "true", "lk.segment_id": f"ccr-{fid}"}
    if log is not None:
        attrs["cc.log"] = str(log)
    attrs.update(app_chat_shadow.line_attrs(row))   # S7
    meta = _json.dumps(reply_meta_payload(fid, log, queued), ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")

    async def _do() -> None:
        # 附加信息先发：App 拿到文字那一刻就知道它属于哪一轮（两路先后到都行，App 按 fid 存）。
        try:
            await _room.local_participant.publish_data(meta, reliable=True, topic=REPLY_META_TOPIC)
        except Exception as e:  # noqa: BLE001
            _log.warning("回复附加信息发 App 失败: %s", e)
        try:
            await _room.local_participant.send_text(
                line, topic="lk.transcription", attributes=attrs)
        except Exception as e:  # noqa: BLE001
            _log.warning("回复文字发到 App 聊天框失败: %s", e)

    try:
        _loop.call_soon_threadsafe(lambda: _loop.create_task(_do()) if _room is not None else None)
    except RuntimeError:
        pass


# ── 每段回复的完整音频 → App 本地缓存（字节流 `cc.reply-audio`）─────────────
#
# 2026-12-09 加。Chris 12-09：每段语音回复的完整音频推到 App，App 本地存最近 20 段，
# 气泡上的重播 / ±10 秒 / 暂停**本地有文件就本地播，没有才照旧发 RPC 控制远程**。
# 正在直播的那段一旦收到完整文件，用户点它的按钮时 App 从当前位置切本地播、
# 把远程推来的声音在本端静音 —— **服务器这边什么都不用配合**（不 pause、不 stop）。
#
# 预期的调用方：`discord_voice_sidecar._do_speak` 在整段 PCM 落盘写完（`playback.end()`）
# 之后调 `publish_reply_audio(fid, path)`；接收方是 App 的 `CCReplyAudioStore`。
#
# 格式：**无损** ALAC（Apple Lossless）m4a，采样率 / 声道 / 位深照落盘 PCM 原样
# （48k / 立体声 / s16），`+faststart`（moov 放前面，AVAudioPlayer 直接 `init(data:)` 就能播）。
# App 解出来跟服务端推给 Discord / LiveKit 的 PCM 逐样本一致。
# Chris 12-09 09:37：原先的 AAC 单声道 24k/32 kbps 音质掉得厉害，要「和原来一模一样」，
# 不怕容量（App 只留 20 段）、不怕慢。落盘 PCM 左右声道完全相同（TTS 是单声道
# `tostereo` 出来的），ALAC 自带声道相关性去冗余，立体声跟单声道编出来几乎一样大，
# 所以不另做单声道。实测 30 秒 ≈ 1.3 MB（原始 PCM 5.7 MB），约 43 KB/s。

# 只发给 app 用户（`_app_sender_ok` 那条 identity 规则）：语音助手 agent、别的 bot
# 收了也没用，白占 SFU 带宽。房间里一个 app 都没有就不编码。
#
# 全程旁路：编码 / 发送失败只记 warning，不影响正在播的声音 —— App 拿不到文件
# 就退回远程 RPC 那条老路，用户最多感觉不到这功能。

_REPLY_AUDIO_TOPIC = "cc.reply-audio"
_REPLY_AUDIO_SRC_RATE = 48000      # 落盘 PCM 格式，跟 discord_voice_sidecar._PCM_BYTES_PER_SEC 一致
_REPLY_AUDIO_SRC_CHANNELS = 2
_REPLY_AUDIO_SRC_BPS = _REPLY_AUDIO_SRC_RATE * _REPLY_AUDIO_SRC_CHANNELS * 2   # s16 → 192000 B/s
#: 编码后超过这个就不发（ALAC 约 43 KB/s，64 MB ≈ 25 分钟）。正常回复几分钟、几 MB，
#: 真碰上就是哪里出了岔子（比如落盘文件被别的东西写坏），别往 SFU 灌。
_REPLY_AUDIO_MAX_BYTES = 64 * 1024 * 1024
_REPLY_AUDIO_FID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")   # 跟 sidecar `_FID_RE` 同一条
_reply_audio_tasks: set = set()    # 留强引用防被 GC


def _reply_audio_ffmpeg_cmd(src_pcm: str, dst_m4a: str) -> list[str]:
    """落盘 PCM（48k/stereo/s16le）→ ALAC m4a，采样率 / 声道 / 位深不变（无损），moov 前置。

    ffmpeg 用**绝对路径**：见 `_encode_reply_m4a` 里 posix_spawn 的说明。
    """
    return [
        shutil.which("ffmpeg") or "ffmpeg",
        "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "s16le", "-ar", str(_REPLY_AUDIO_SRC_RATE), "-ac", str(_REPLY_AUDIO_SRC_CHANNELS),
        "-i", src_pcm,
        "-c:a", "alac",
        "-movflags", "+faststart", "-f", "mp4", dst_m4a,
    ]


def _encode_reply_m4a(src_pcm: str) -> bytes | None:
    """【阻塞，放 executor 里跑】编码成 m4a 字节；失败返回 None 并记 warning。"""
    import subprocess

    fd, dst = tempfile.mkstemp(prefix="cc-reply-", suffix=".m4a")
    os.close(fd)
    try:
        # -nostdin ＋ stdin=DEVNULL：ffmpeg 碰终端会 SIGTTOU 挂起整个后台作业（见 18784a2）。
        # close_fds=False + 绝对路径：让 subprocess 走 posix_spawn 而不是 fork+exec。
        # macOS 上 fork 一个带 gRPC 线程的进程，子进程在 exec 前会撞上 libdispatch
        # 「crashed on child side of fork pre-exec」→ rc=-5（SIGTRAP），这条回复音频就丢了
        # （2026-12-11 / 12-13 / 12-16 日志与 DiagnosticReports 里的 Python-*.ips 一一对得上）。
        # 这台 Python 没有 POSIX_SPAWN_CLOSEFROM，close_fds=True 会强制退回 fork；
        # PEP 446 下 fd 默认不可继承，close_fds=False 不会把别的连接漏给 ffmpeg。
        r = subprocess.run(_reply_audio_ffmpeg_cmd(src_pcm, dst), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=120, close_fds=False)
        if r.returncode != 0:
            log.warning("回复音频编码失败 rc=%s: %s", r.returncode,
                        r.stderr.decode("utf-8", "replace")[-300:])
            return None
        with open(dst, "rb") as f:
            return f.read()
    except Exception as e:  # noqa: BLE001
        log.warning("回复音频编码异常: %s", e)
        return None
    finally:
        try:
            os.remove(dst)
        except OSError:
            pass


#: App 一行的状态变了（排队中 / 已交给 bot / 已取消，`core/app_queue`）。老 App 没有这个 topic 的处理器，直接丢。
LINE_STATE_TOPIC = "cc.line.state"


def publish_line_state(row: dict) -> None:
    """【任意线程】数据包 `cc.line.state {v, id, state, trev}` 发给房间里所有 App（reliable）。"""
    if not row or not row.get("id"):
        return
    payload = _json.dumps({"v": 1, "id": row["id"], "state": row.get("state"), "trev": row.get("trev")},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    async def _do(room) -> None:  # noqa: ANN001
        dest = _app_identities(room)
        if not dest:
            return
        try:
            await room.local_participant.publish_data(payload, reliable=True, topic=LINE_STATE_TOPIC,
                                                      destination_identities=dest)
        except Exception as e:  # noqa: BLE001
            _log.warning("cc.line.state 发送失败 %s: %s", row.get("id"), e)

    run_in_room(_do)


def _app_identities(room) -> list[str]:  # noqa: ANN001
    """房间里所有 app 用户的 identity（`_app_sender_ok` 那条规则）。"""
    try:
        parts = list((room.remote_participants or {}).values())
    except Exception:  # noqa: BLE001
        log.debug("读房间参与者失败，按没有 App 算", exc_info=True)
        return []
    return [p.identity for p in parts if _app_sender_ok(getattr(p, "identity", None))]


def _reply_audio_attributes(fid: str, duration: float) -> dict[str, str]:
    # attributes 只能是 str→str。fid 跟 `lk.segment_id = "ccr-{fid}"` 去掉前缀那个一致。
    return {"fid": fid, "duration": f"{duration:.2f}"}


async def _send_reply_audio(fid: str, pcm_path: str) -> bool:
    """【livekit loop 内】编码 + 用字节流发给房间里的 app。成功返回 True。"""
    room = _room
    if room is None or not _connected:
        return False
    dests = _app_identities(room)
    if not dests:
        log.debug("房间里没有 app，回复音频不发 fid=%s", fid)
        return False
    try:
        src_size = os.path.getsize(pcm_path)
    except OSError as e:
        log.warning("回复音频源文件不在 fid=%s: %s", fid, e)
        return False
    if src_size <= 0:
        return False
    duration = src_size / _REPLY_AUDIO_SRC_BPS

    data = await asyncio.get_running_loop().run_in_executor(None, _encode_reply_m4a, pcm_path)
    if not data:
        return False
    if len(data) > _REPLY_AUDIO_MAX_BYTES:
        log.warning("回复音频太大不发 fid=%s: %d 字节 (%.0fs)", fid, len(data), duration)
        return False
    room = _room                     # 编码期间可能重连过，取最新的
    if room is None or not _connected:
        return False
    try:
        writer = await room.local_participant.stream_bytes(
            f"{fid}.m4a",
            total_size=len(data),
            mime_type="audio/mp4",
            attributes=_reply_audio_attributes(fid, duration),
            destination_identities=dests,
            topic=_REPLY_AUDIO_TOPIC,
        )
        await writer.write(data)
        await writer.aclose()
    except Exception as e:  # noqa: BLE001
        log.warning("回复音频发 App 失败 fid=%s: %s", fid, e)
        return False
    log.info("回复音频已发 App fid=%s: %.1fs → %d KB, %d 个接收方",
             fid, duration, len(data) // 1024, len(dests))
    return True


def publish_reply_audio(fid: str, pcm_path: str) -> None:
    """【任意线程】一段完整回复的 PCM 落盘写完后调：编码成 m4a 推给 App。fire-and-forget。

    没连上 / fid 不合法就算了 —— 这一路是旁路，App 拿不到就走远程 RPC。
    """
    if not fid or not _REPLY_AUDIO_FID_RE.match(fid) or not pcm_path:
        return
    if not _connected or _loop is None or _loop.is_closed():
        return

    def _spawn() -> None:
        if _room is None or _loop is None:
            return
        task = _loop.create_task(_send_reply_audio(fid, pcm_path))
        _reply_audio_tasks.add(task)
        task.add_done_callback(_reply_audio_tasks.discard)

    try:
        _loop.call_soon_threadsafe(_spawn)
    except RuntimeError:
        log.debug("livekit loop 已关，回复音频不发 fid=%s", fid)


# ── 回复语音提前推 ＋ App 本地按序播放（2026-12-14，设计见 docs/voice-reply-pipeline.md）──────────
#
# 合成流水线（`tts_pipeline`）每合成完一段就调 `publish_reply_audio_pcm` 把完整音频推给 App
# （跟上面 `cc.reply-audio` 同一个 topic，多带 `seq` / `pre`）。新 App 写完盘回 RPC `cc.reply.got`。
# 轮到这段播时，服务端串行 consumer 问 `local_ready(fid)`：房间里每个 App 都回过 got → 发
# `cc.reply.turn {mode:"local"}`，这一路不推流，等 App 回 `cc.reply.done`；否则 `mode:"live"` 照旧推流。
# 老 App 不回 got ⇒ 永远 live，跟原来一样。

REPLY_TURN_TOPIC = "cc.reply.turn"
REPLY_STOP_TOPIC = "cc.reply.stop"
_REPLY_RPC_GOT = "cc.reply.got"
_REPLY_RPC_DONE = "cc.reply.done"
#: 记最近多少段的 got / done（按 fid）。
_REPLY_ACK_KEEP = 200

_ack_lock = threading.Lock()
_got: dict[str, set[str]] = {}      # fid → 回过 got 的 App identity
_done: dict[str, set[str]] = {}     # fid → 回过 done 的 App identity
_paused: dict[str, set[str]] = {}   # fid → 此刻把这段停着的 App identity（`cc.playback.pause {fid}`）


def _ack(book: dict, fid: str, who: str) -> None:
    with _ack_lock:
        book.setdefault(fid, set()).add(who)
        while len(book) > _REPLY_ACK_KEEP:
            book.pop(next(iter(book)))


def note_reply_got(fid: str, who: str) -> None:
    """App `who` 已把 `fid` 的完整音频写进本地（RPC `cc.reply.got`）。"""
    if fid and who:
        _ack(_got, fid, who)


def note_reply_done(fid: str, who: str) -> None:
    """App `who` 本地播完 / 放弃了 `fid`（RPC `cc.reply.done`）。"""
    if fid and who:
        _ack(_done, fid, who)
        note_local_pause(fid, who, False)


def note_local_pause(fid: str, who: str, paused: bool) -> None:
    """App `who` 把 `fid` 停了 / 放开了（`cc.playback.pause|resume {fid}`，2026-12-14 晚）。"""
    if not fid or not who or not _REPLY_AUDIO_FID_RE.match(fid):
        return
    if paused:
        _ack(_paused, fid, who)
        return
    with _ack_lock:
        s = _paused.get(fid)
        if s is not None:
            s.discard(who)
            if not s:
                _paused.pop(fid, None)


def clear_local_pause(fid: str) -> None:
    """`fid` 不再有谁停着（飞书 / 口令按了继续：服务端状态接着放，所有设备跟着放，旧账作废，2026-12-15）。"""
    if not fid:
        return
    with _ack_lock:
        _paused.pop(fid, None)


def mark_local_paused(fid: str) -> None:
    """这段轮到 App 本地播，但用户暂停着（两段之间按的暂停，`playback._hold_next`）：房间里每台 App 都记成停着，
    `wait_local_done` 停着的时间不算超时（App 收到 `cc.reply.turn paused` 也是装好先停住）。"""
    for who in _current_apps():
        note_local_pause(fid, who, True)


def local_paused(fid: str) -> bool:
    """房间里此刻有 App 把 `fid` 停着。"""
    apps = set(_current_apps())
    with _ack_lock:
        who = set(_paused.get(fid, ()))
    return bool(apps & who)


def forget_reply_acks() -> None:
    with _ack_lock:
        _got.clear()
        _done.clear()
        _paused.clear()
        _sync_apps.clear()


def _current_apps() -> list[str]:
    room = _room
    if room is None or not _connected:
        return []
    return _app_identities(room)


#: 认服务端播放状态的 App（调过 `cc.playback.state`，或 got 带 `sync`）。identity 每次连接都是新的，旧的留着无害。
_sync_apps: set[str] = set()
_SYNC_KEEP = 200


def note_sync_app(who: str) -> None:
    if not who:
        return
    with _ack_lock:
        _sync_apps.add(who)
        while len(_sync_apps) > _SYNC_KEEP:
            _sync_apps.pop()


def all_apps_sync() -> bool:
    """房间里的 App 全都认服务端状态（且至少有一台）。"""
    apps = _current_apps()
    with _ack_lock:
        return bool(apps) and all(a in _sync_apps for a in apps)


def local_ready(fid: str) -> bool:
    """这段能交给 App 本地播吗（规则在 `playstate.choose_mode`）：连着、没挂数字人、房间里有 App、
    **每个** App 都回过 got，而且（2026-12-15 起）每台都认服务端状态、或者房间里只有一台。

    有一个老 App（不会回 got）或者还没写完盘的，就是 False —— 照旧推流，谁都不落下。
    两台以上有一台不认服务端状态（老 App）也是 False：它本地播的段别的设备停不了、它也跟不上别人的暂停 / 重播。
    """
    if not fid or not _connected:
        return False
    apps = _current_apps()
    with _ack_lock:
        got = set(_got.get(fid, ()))
        sync = set(_sync_apps)
    return playstate.choose_mode(complete=True, apps=apps, got=got, sync=sync,
                                 avatar=_sink is not None) == playstate.LOCAL


async def wait_local_done(fid: str, timeout: float, *, poll: float = 0.1,
                          cancelled=lambda: False, follow_state: bool = False) -> str:  # noqa: ANN001
    """【任意 loop】等 App 把 `fid` 本地播完。返回结束原因：done / no_app / timeout / cancelled。

    房间里的 App 全回了 done、或者一个 App 都不在了（断线 / 走了，没人可等）就返回。

    ⭐ 有 App 把这段停着（`note_local_pause`）的时间**不算进 `timeout`**（2026-12-14 晚）：原来用户在 App 上
    暂停超过「时长 ＋ 15 秒」，这里就当它播完了、往下轮，下一段要是直播就直接响起来 —— 暂停不住。
    停着不放也不会把队列焊死：新一轮输入 barge-in 走 `cancelled`。
    """
    t0 = last = time.monotonic()
    paused_s = 0.0
    while True:
        if cancelled():
            return "cancelled"
        apps = _current_apps()
        if not apps:
            return "no_app"
        with _ack_lock:
            done = set(_done.get(fid, ()))
        if all(a in done for a in apps):
            return "done"
        # 2026-12-15：服务端播放状态是钟。别的段顶上来（重播 / 停止）就不等了；
        # 房间里全是认状态的新 App 时按服务端的钟判放完（新 App 不回 done，暂停时钟是停的）。
        # `follow_state`：调用方（`_play_job`）在服务端状态里开了这段。
        if follow_state:
            s_fid, s_st, _m = playstate.STATE.current()
            if s_fid != fid:
                return "replaced"
            if s_st == playstate.IDLE:
                return "stopped"
            if playstate.STATE.end_due(fid, _LOCAL_CLOCK_GRACE_S) and all_apps_sync():
                return "clock"
        now = time.monotonic()
        if local_paused(fid) or playstate.STATE.is_paused(fid):
            paused_s += now - last
        last = now
        if now - t0 - paused_s >= timeout:
            return "timeout"
        await asyncio.sleep(poll)


#: 按服务端的钟判「放完了」时多等的余量：设备起播比服务端晚一点点（读文件、补延迟），别把最后半个字切掉。
_LOCAL_CLOCK_GRACE_S = 0.5


# ── 服务端播放状态广播（2026-12-15，设计见 docs/voice-playback-state.md）────────────
PLAY_STATE_TOPIC = "cc.playback.state"


def publish_play_state(snap: dict) -> bool:
    """【任意线程】把服务端播放状态发给房间里所有人（reliable）。`playstate.STATE` 每变一次调一次。"""
    return _publish_reliable(PLAY_STATE_TOPIC, snap)


playstate.STATE.listener = publish_play_state


def reply_turn_payload(fid: str, seq: int, mode: str, paused: bool = False) -> dict:
    """`cc.reply.turn` 的内容。mode：local（App 播本地）/ live（听推流）/ none（这段没有语音，跳过）/
    skip（这段不播了：用户跳过、或者暂停着发了新消息，整段音频照样在 App 上可重播 —— 2026-12-14 22:49）。
    `paused`（只在为真时带）：用户暂停着，这段装好先停在 0 秒。老 App 不认 skip / paused，忽略即可。"""
    d = {"v": 1, "fid": fid, "seq": int(seq), "mode": mode}
    if paused:
        d["paused"] = True
    return d


def _publish_reliable(topic: str, payload: dict) -> bool:
    """【任意线程】发一包 reliable 数据给房间里的 App。没连上返回 False。"""
    if not _connected or _loop is None or _loop.is_closed():
        return False
    data = _json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    async def _do() -> None:
        room = _room
        if room is None:
            return
        try:
            await room.local_participant.publish_data(data, reliable=True, topic=topic)
        except Exception as e:  # noqa: BLE001
            log.warning("发 %s 失败: %s", topic, e)

    try:
        _loop.call_soon_threadsafe(lambda: _loop.create_task(_do()) if _room is not None else None)
        return True
    except RuntimeError:
        return False


def publish_reply_turn(fid: str, seq: int, mode: str, paused: bool = False) -> bool:
    """轮到这段了，告诉 App 怎么播。"""
    return _publish_reliable(REPLY_TURN_TOPIC, reply_turn_payload(fid, seq, mode, paused))


def publish_reply_stop(seq: int) -> bool:
    """打断：`seq` 及以前的段全部作废，App 停本地播放、丢掉排着的。"""
    return _publish_reliable(REPLY_STOP_TOPIC, {"v": 1, "seq": int(seq)})


def reply_audio_attributes(fid: str, duration: float, seq: int | None = None,
                           pre: bool = False) -> dict[str, str]:
    """`cc.reply-audio` 的 attributes：老的 fid / duration ＋ 新的 seq / pre（提前推）。
    推出去的一律是完整音频：缺后半截（截断、补也没补全）的根本不推（Chris 12-15 09:08），所以没有「不完整」标记。"""
    a = _reply_audio_attributes(fid, duration)
    if seq is not None:
        a["seq"] = str(int(seq))
    if pre:
        a["pre"] = "1"
    return a


def _encode_reply_m4a_bytes(pcm: bytes) -> bytes | None:
    """【阻塞，放 executor 里跑】内存里的 PCM 编成 m4a：先落临时文件，再复用 `_encode_reply_m4a`。

    不落到 `_buf_path(fid)`：那个文件是统一播放器轮到这段时用 `w+b` 重写的，编码读到一半会被截断。"""
    fd, src = tempfile.mkstemp(prefix="cc-reply-", suffix=".pcm")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(pcm)
        return _encode_reply_m4a(src)
    except Exception as e:  # noqa: BLE001
        log.warning("回复音频落临时文件失败: %s", e)
        return None
    finally:
        try:
            os.remove(src)
        except OSError:
            pass


async def _send_reply_audio_pcm(fid: str, pcm: bytes, seq: int, what: str = "提前推") -> bool:
    room = _room
    if room is None or not _connected:
        log.info("回复音频没推 App fid=%s（%s）：LiveKit 没连上", fid, what)
        return False
    if not _app_identities(room):
        # 12-15 00:44 那段（1a27727c598）就是在这类分支里没留痕迹，查不出为什么没推 —— 改成 INFO。
        log.info("回复音频没推 App fid=%s（%s）：房间里此刻没有 App", fid, what)
        return False
    duration = len(pcm) / _REPLY_AUDIO_SRC_BPS
    data = await asyncio.get_running_loop().run_in_executor(None, _encode_reply_m4a_bytes, pcm)
    if not data:
        return False
    if len(data) > _REPLY_AUDIO_MAX_BYTES:
        log.warning("回复音频太大不发 fid=%s: %d 字节 (%.0fs)", fid, len(data), duration)
        return False
    room = _room
    if room is None or not _connected:
        return False
    dests = _app_identities(room)          # 编码期间可能有人进出，取最新的
    if not dests:
        return False
    try:
        writer = await room.local_participant.stream_bytes(
            f"{fid}.m4a", total_size=len(data), mime_type="audio/mp4",
            attributes=reply_audio_attributes(fid, duration, seq, pre=True),
            destination_identities=dests, topic=_REPLY_AUDIO_TOPIC)
        await writer.write(data)
        await writer.aclose()
    except Exception as e:  # noqa: BLE001
        log.warning("推回复音频失败 fid=%s（%s）: %s", fid, what, e)
        return False
    log.info("回复音频已%s App fid=%s seq=%d: %.1fs → %d KB, %d 个接收方",
             what, fid, seq, duration, len(data) // 1024, len(dests))
    return True


def publish_reply_audio_pcm(fid: str, pcm: bytes, seq: int, what: str = "提前推") -> bool:
    """【任意线程】合成完的一段（内存里的 48k/立体声/s16 PCM）编成 m4a 推给 App。fire-and-forget。

    `what` 只进日志（「提前推」＝还没轮到播 /「直播段整段推」＝正在直播的那段合成完了 /「补完后推」）。
    只推完整的：缺后半截的（截断后补也没补全）调用方就不调这里。attributes 一律带 `pre=1`：
    App 收到就回 `cc.reply.got`、加框，跟原来一样。"""
    if not fid or not _REPLY_AUDIO_FID_RE.match(fid) or not pcm:
        return False
    if not _connected or _loop is None or _loop.is_closed():
        log.info("回复音频没推 App fid=%s（%s）：LiveKit 没连上", fid, what)
        return False

    def _spawn() -> None:
        if _room is None or _loop is None:
            return
        task = _loop.create_task(_send_reply_audio_pcm(fid, pcm, seq, what))
        _reply_audio_tasks.add(task)
        task.add_done_callback(_reply_audio_tasks.discard)

    try:
        _loop.call_soon_threadsafe(_spawn)
        return True
    except RuntimeError:
        return False


def _register_reply_rpc(room) -> None:  # noqa: ANN001
    """App → bot：`cc.reply.got {fid}`（完整音频写盘了）、`cc.reply.done {fid}`（本地播完 / 放弃）。"""

    def _fid_of(data) -> str:  # noqa: ANN001
        try:
            fid = str((_json.loads(data.payload or "{}") or {}).get("fid", "") or "")
        except Exception:  # noqa: BLE001
            log.debug("数据包 JSON 解析失败，取不到 fid", exc_info=True)
            return ""
        return fid if _REPLY_AUDIO_FID_RE.match(fid) else ""

    async def _got_rpc(data) -> str:  # noqa: ANN001
        """`{fid}`（老的）或 `{fids:[…], sync:true}`（新 App 连上时报一遍本地有哪些段，2026-12-15 ——
        identity 每次连接都换，不报的话重连后旧段永远判成「有设备没文件」、重播只能走直播流）。"""
        fid = _fid_of(data)
        who = str(getattr(data, "caller_identity", "") or "")
        try:
            body = _json.loads(data.payload or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("RPC 数据包 JSON 解析失败，按空包处理", exc_info=True)
            body = {}
        fids = [f for f in (body.get("fids") or []) if isinstance(f, str) and _REPLY_AUDIO_FID_RE.match(f)]
        if not _app_sender_ok(who) or not (fid or fids):
            return _json.dumps({"ok": False, "error": "bad_request"})
        if body.get("sync"):
            note_sync_app(who)
        for f in ([fid] if fid else []) + fids[:100]:
            note_reply_got(f, who)
        return _json.dumps({"ok": True})

    async def _done_rpc(data) -> str:  # noqa: ANN001
        fid = _fid_of(data)
        who = str(getattr(data, "caller_identity", "") or "")
        if not fid or not _app_sender_ok(who):
            return _json.dumps({"ok": False, "error": "bad_request"})
        note_reply_done(fid, who)
        return _json.dumps({"ok": True})

    for name, fn in ((_REPLY_RPC_GOT, _got_rpc), (_REPLY_RPC_DONE, _done_rpc)):
        try:
            room.local_participant.register_rpc_method(name, fn)
        except Exception:  # noqa: BLE001
            log.exception("注册 RPC 失败: %s", name)


async def _session(cfg: dict, identity: str) -> None:
    """连一次房间，推到断为止。断开就正常返回，由 `_run` 决定要不要再连。"""
    global _room, _source, _track, _connected
    from livekit import rtc

    room = rtc.Room()
    dead = asyncio.Event()

    @room.on("disconnected")
    def _on_disconnected(reason):  # noqa: ANN001
        global _connected
        _connected = False
        _set_sink(None)      # 连接没了，出口必须回到本地，否则重连后哑巴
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
        if _app_sender_ok(getattr(participant, "identity", None)):
            publish_play_state(playstate.STATE.touch())
    # App → bot 那一半（`lk.chat` / `cc.voice`）由 LiveKit 通道挂进来，见 `add_room_handler`。
    _run_room_handlers(room)
    # 数字人：读客户端开关 → 要开就派一个进来，并把 TTS 音频改道给它。
    #
    # 2026-09-18 定的归属：数字人挂**这一路**，不挂语音助手。理由是日常
    # 绝大多数声音是 bot 在念结果 —— 挂语音助手那版实测数字人一言不发，
    # worker 出块数停在预热不动。详见 `avatar_link` 里那段。
    avatar_link.attach(room, set_sink=_set_sink,
                       livekit_url=cfg.get("url", ""),
                       lk_key=cfg.get("api_key", ""),
                       lk_secret=cfg.get("api_secret", ""),
                       sink_rate=_OUT_RATE)
    # 下面这段留着是历史：
    #
    # `cc.avatar.state` 现在由房间里那个会说话的 agent（`lk-gemini-agent`）
    # 负责写 —— 判定和「把音频改道给数字人」必须同进程，只有它能改自己的
    # 音频出口。这张嘴改不了，报出来的状态只能是猜的。
    #
    # 更要紧的是**客户端收状态不认发送者**（`CCAvatarDelegate` 里没有
    # identity 过滤，谁写都收）。两个参与者各写各的，后到的那个赢 ——
    # 实测过：agent 报 `on`、这张嘴报 `unavailable`，手机上显示「服务不可用」，
    # 而数字人其实好好地在房间里。**一个属性只能有一个写入方。**
    #
    # 「谁写 cc.avatar.state」这个问题的答案就是这一路 —— 全房间只有一个
    # 写入方，客户端收状态不认发送者，两个人写后到的赢。

    _room, _source, _track, _connected = room, source, track, True
    # 底部状态行补发一次：参与者属性跟着参与者走，重连后是新的参与者，旧值没了；
    # 启动时那份空闲状态也多半是在连上之前记下的（见 `publish_status`）。
    if _last_status_text:
        _spawn_publish_status(_last_status_text)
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
        _connected = False
        # 重连后房间对象是新的，状态缓存必须跟着清 —— 否则 `_apply` 的
        # 「没变就不写」会认为还是上次那个值，永远不再回报。
        avatar_link.reset()
        try:
            await room.disconnect()
        except Exception:
            log.debug("disconnect 失败", exc_info=True)
        _room = _source = _track = None


async def _watch_stuck(room, dead: asyncio.Event) -> None:  # noqa: ANN001
    """SDK 重连放弃后不发 `disconnected`，`dead` 永远等不到 —— 这里补上。

    2026-12-12 实例：hk-jmp 停机三分钟，SDK 在十几秒里试满十次后打出
    `failed to reconnect to the livekit room` 就再无动静；房间状态卡在非
    CONNECTED，`_pump` 原地等，SFU 回来后所有 bot 都没回房，App 连上了却
    一个 bot 都看不见。
    """
    global _connected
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
            _connected = False
            _set_sink(None)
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
    global _has_data, _stop_evt
    _has_data = asyncio.Event()
    _stop_evt = asyncio.Event()
    delay = _RETRY_MIN

    while not _stopping:
        try:
            await _session(cfg, identity)
            delay = _RETRY_MIN      # 连上过就归零，别让偶发抖动把退避越推越长
        except Exception as e:
            log.warning("LiveKit 输出连接失败: %s", e)
        if _stopping:
            break
        log.info("LiveKit 输出 %.0fs 后重连房间 %s", delay, cfg["room"])
        try:
            # 用等 stop 事件来代替 sleep：/lkoff 不用干等这一轮退避走完。
            await asyncio.wait_for(_stop_evt.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        delay = min(delay * 2, _RETRY_MAX)
    log.info("LiveKit 输出已断开")


def start(bot_name: str, config: dict | None = None) -> bool:
    """拉起输出线程。config 不给就按 enabled 从 Firestore 读（开机自启走这条）。"""
    global _thread, _loop, _stopping
    if _thread is not None and _thread.is_alive():
        log.info("LiveKit 输出线程已在跑，跳过")
        return True
    cfg = config or _load_config(bot_name)
    if not cfg:
        return False

    _stopping = False
    ready = threading.Event()
    # App 聊天框的服务端影子记到这个房间（断线补拉用，见 `app_chat_shadow`）。失败不挡出声。
    try:
        app_chat_shadow.configure(bot_name, cfg["room"])
    except Exception:
        log.warning("App 聊天影子初始化失败（不影响出声）", exc_info=True)
    # App 按住说话的原件按 clip id 存到同一个房间名的目录（`cc.audio` 取，见 `app_audio`）。
    app_audio.configure(cfg["room"])

    def _thread_main() -> None:
        global _loop
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _loop = loop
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
                _loop = None
                log.info("LiveKit 输出线程退出")

    _thread = threading.Thread(target=_thread_main, daemon=True, name="livekit-out")
    _thread.start()
    ready.wait(timeout=5)
    log.info("LiveKit 输出线程已启动 (bot=%s, room=%s)", bot_name, cfg["room"])
    # 登记到 LiveKit 自己的名单库（签发服务只读它，见 `livekit_registry`）。
    global _room_name
    _room_name = cfg["room"]
    # 名片（显示名 ＋ 头像 emoji）：从主库读一次，登记时一起抄进 LiveKit 库，App 随房间名单拿到（见 `bot_profile`）。
    bot_profile.init(bot_name, cfg["room"])
    livekit_registry.register(bot_name, cfg["room"], is_connected, extra=bot_profile.registry_fields())
    return True


def stop() -> None:
    """停掉输出线程。靠 `_stopping` 让 `_pump` 自己返回，不从外面硬停 loop ——
    硬停的话 `room.disconnect()` 那段 finally 根本跑不到，房间里会留一个
    要等服务端心跳超时才消失的僵尸参与者。"""
    global _thread, _stopping, _connected
    _stopping = True
    _connected = False
    livekit_registry.stop_heartbeat(_room_name)
    # 两个等待点都要叫醒：_pump 那个「等音频」，和看门狗那个「等退避」。
    # 只叫醒前一个的话，/lkoff 会卡到本轮退避走完（最长 30 秒）。
    for ev in (_has_data, _stop_evt):
        if _loop is not None and ev is not None:
            try:
                _loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass
    th = _thread
    if th is not None:
        th.join(timeout=10)
        if th.is_alive():
            log.warning("LiveKit 输出线程 10s 没退，/lkon 会要求 /restart")
        else:
            _thread = None


# ── 飞书斜杠命令入口 ──────────────────────────────────────────────────

def start_sidecar(bot_name: str) -> tuple[bool, str]:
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


def stop_sidecar(bot_name: str) -> tuple[bool, str]:
    """【/lkoff】运行时断开这一路 + 持久化 enabled=false。"""
    _persist_enabled(bot_name, False)
    cfg = _load_config(bot_name, require_enabled=False)
    livekit_registry.set_disabled((cfg or {}).get("room") or bot_name)
    if not is_connected() and _thread is None:
        return True, "LiveKit 这一路本来就没开（已确保关闭态）。"
    stop()
    return True, "✅ LiveKit 这一路已关（重启后也不连）。其它出口不受影响。"
