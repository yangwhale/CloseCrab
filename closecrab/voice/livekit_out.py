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
import tempfile
import threading
import time

from . import avatar_link

log = logging.getLogger("closecrab.voice.livekit_out")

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

# 重连退避：连上就归零，连不上翻倍封顶。
_RETRY_MIN = 1.0
_RETRY_MAX = 30.0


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
    """读配置：开关在 `bots/{name}.channels.livekit`，凭据在 `config/livekit`。

    凭据放共享文档是因为同一台 SFU 全 fleet 共用一对 key —— 抄六份只会让它们
    慢慢长歪。开关则必须 per-bot：每个 bot 一个房间，各开各的。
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

    cfg = {
        "url": lk.get("url") or shared.get("url", ""),
        "api_key": lk.get("api_key") or shared.get("api_key", ""),
        "api_secret": lk.get("api_secret") or shared.get("api_secret", ""),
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


def _build_token(cfg: dict, identity: str) -> str:
    from livekit import api
    return (
        api.AccessToken(cfg["api_key"], cfg["api_secret"])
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
#: 属性最快多久发一次。**不是画面流畅度旋钮，是信令预算** ——
#: 属性走的是信令通道，跟音视频抢的不是同一条路，但房间里每个人都要收。
_STATE_MIN_INTERVAL = 0.5


def publish_state(payload: dict) -> None:
    """发一份「此刻的状态」。**没连上就静默丢弃**，这一路是旁路。

    同样的内容不重发（属性是覆盖语义，重发只是白花一趟信令）。
    """
    global _last_state_json, _last_state_at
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
    if payload.get("on") and now - _last_state_at < _STATE_MIN_INTERVAL:
        return
    _last_state_json, _last_state_at = key, now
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
        return
    try:
        _loop.call_soon_threadsafe(_spawn_publish_step, text)
    except RuntimeError:
        pass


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
        from . import playback
        p = playback.progress()
        return bool(p and p[2]) and not playback.is_paused()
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

    `LocalAudioTrack.mute()` 是真停。实测订阅端：6 秒 30 包 → mute 后 1 包 →
    unmute 立刻恢复。**不撤轨、不重新协商**，SFU 还会给客户端发「这条轨静音了」
    的信令，客户端可以据此停掉自己的音频引擎。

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

    ## 都走 `BotVoiceClient.control`

    飞书按钮、语音口令、这里，进的是同一个入口。**协议不改**：`seek` 收的仍是
    比例 delta（-1..1），App / 手表那边把「10 秒」换算成比例再发（长度未知时
    退回 15%，见 App 的 `CCLocalReplyPlayer.remoteRatio`），这里原样交给
    `control(..., frac=)`。client 每次现取，不在注册时捕获。
    """
    from .bot_voice_client import get_client

    def _reply(ok: bool, **extra) -> str:
        return _json.dumps({"ok": bool(ok), **extra})

    async def _pause(data) -> str:      # noqa: ANN001
        return _reply(get_client().control("pause"))

    async def _resume(data) -> str:     # noqa: ANN001
        return _reply(get_client().control("resume"))

    async def _stop(data) -> str:       # noqa: ANN001
        return _reply(get_client().control("stop"))

    async def _replay(data) -> str:     # noqa: ANN001
        # 不带 fid 就重播当前这段 —— app 那边通常不知道 fid，
        # 让它必须先查一次进度才能重播是没必要的往返。
        client = get_client()
        fid = ""
        try:
            fid = (_json.loads(data.payload or "{}") or {}).get("fid", "") or ""
        except Exception:
            pass
        if not fid:
            pr = client.progress()
            fid = pr.fid if pr else ""
        if not fid:
            return _reply(False, error="没有可重播的段")
        return _reply(client.control("replay", fid))

    async def _seek(data) -> str:       # noqa: ANN001
        try:
            frac = float((_json.loads(data.payload or "{}") or {}).get("delta", 0))
        except Exception:
            return _reply(False, error="delta 不是数字")
        if not -1.0 <= frac <= 1.0:
            return _reply(False, error="delta 要在 -1..1 之间")
        # delta 是带符号的比例：正 = 前进，负 = 后退。
        action = "forward" if frac >= 0 else "rewind"
        return _reply(get_client().control(action, frac=abs(frac)))

    async def _progress(data) -> str:   # noqa: ANN001
        # (played_s, total_s, active, fid, paused)；拿不到就是现在没在播。
        pr = get_client().progress()
        if not pr:
            return _reply(True, active=False)
        played, total, active, fid, paused = pr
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
                      total=(round(total, 2) if total > 0 else None), fid=fid)

    handlers = {
        "pause": _pause, "resume": _resume, "stop": _stop,
        "replay": _replay, "seek": _seek, "progress": _progress,
    }
    for name, fn in handlers.items():
        try:
            room.local_participant.register_rpc_method(_RPC_PREFIX + name, fn)
        except Exception:
            log.exception("注册 RPC 失败: %s%s", _RPC_PREFIX, name)
    log.info("播放控制 RPC 已注册: %s", ", ".join(_RPC_PREFIX + n for n in handlers))


# ── App 的文字消息（LiveKit `lk.chat`）→ bot 自己的对话 ─────────────────
#
# 2026-10-05 Chris 定的分工：**文字直接交给 bot（bunny / jarvis），语音照旧走语音助手。**
#
# app 的文字聊天（`ChatInputView` 里 `session.send(text:)`）走的是 LiveKit 文本流，
# topic `lk.chat`，不指定收件人 ⇒ 房间里每个参与者都收得到。原来是语音助手 agent
# （livekit-agents 的 RoomIO 默认 `text_input` 开着）接走了；现在那边关掉，这边接。
# 锁屏实时活动上的「好，继续」「先别」也走这同一条（app 端复用 `session.send`）。
#
# 进来之后不在这里另起一套对话，而是用飞书频道的通用注入接口
# `inject_synthetic_text()` 合成一条主人身份的私聊消息 —— 路由、worker、回复发回飞书
# 私聊（含语音双推）全部原样复用。桥由 `main.py` 接（`set_chat_bridge`）。
#
# ## 为什么要验发送方
#
# 注入的是**主人的身份**，等于替他给 bot 下指令。房间里除了 app 用户，还有 bot
# 自己这张嘴（`<bot>-speaker`）和语音助手 agent（它会往 `lk.transcription` 写字，
# 将来也可能往 `lk.chat` 写）—— 这些都不该能替主人说话。判据精确匹配 token 服务
# 给人签的 identity，见 `_APP_IDENTITY_RE`。

_CHAT_TOPIC = "lk.chat"
#: 去空白后的字数上限（Python 字符数）。超了整条丢掉并记 warning，不截断 ——
#: 截半句话交给 bot 比不交更糟。
_CHAT_MAX_CHARS = 2000
#: 按 stream id 去重的窗口。SDK 重连可能把同一条流再送一遍。
_CHAT_DEDUP_TTL = 600.0

#: token 服务（livekit-frontend `app/api/token/route.ts`）给浏览器和原生 app 签的 identity：
#: `voice_assistant_user_${crypto.randomUUID()}` —— randomUUID 输出小写 v4 UUID。
#: ⚠️ 那边改了 identity 规则，这里必须跟着改，否则 app 发的字全被丢掉（会打 warning）。
_APP_IDENTITY_RE = re.compile(
    r"^voice_assistant_user_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

#: `main.py` 注入：调用时返回 `(feishu_channel, feishu_loop, open_id, chat_id)`，
#: 不是飞书频道时为 None。**是个函数不是四个值**：飞书的 loop 在 `channel.run()` 里才建，
#: 主人的私聊 chat_id 也可能是 bot 启动之后才第一次出现 —— 每条消息到的时候现取。
_chat_bridge = None
_chat_seen = None           # _SeenIds，懒建
_chat_tasks: set = set()    # 读流的 task，留强引用防被 GC


def set_chat_bridge(resolve) -> None:  # noqa: ANN001
    """【main.py 调】接上「App 文字 → bot 对话」的桥。传 None 拆掉。"""
    global _chat_bridge
    _chat_bridge = resolve
    log.info("App 文字消息桥%s", "已接上（lk.chat → bot 对话）" if resolve else "已拆除")


def _app_sender_ok(identity) -> bool:  # noqa: ANN001
    """发送方是不是 app / 浏览器里的真人。bot 的嘴（`*-speaker`）、语音助手（`agent-*`）、
    别的 bot 都天然不匹配 —— 精确匹配比「排除这几种」更紧，以后多一种机器参与者也进不来。"""
    return isinstance(identity, str) and _APP_IDENTITY_RE.fullmatch(identity) is not None


class _SeenIds:
    """TTL 内同一个 id 只放行一次。只在 livekit 线程的 loop 里用，不加锁。"""

    def __init__(self, ttl: float = _CHAT_DEDUP_TTL):
        self.ttl = ttl
        self._seen: dict[str, float] = {}

    def admit(self, key: str, now: float) -> bool:
        # 顺手清过期的（时钟往回拨的也清掉，别让一个「未来」时刻永久挡住）。
        for k in [k for k, t in self._seen.items() if now - t >= self.ttl or now < t]:
            del self._seen[k]
        if key in self._seen:
            return False
        self._seen[key] = now
        return True

    def forget(self, key: str) -> None:
        self._seen.pop(key, None)


def _hkt_now() -> str:
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M HKT")


def _chat_content(text: str, now_hkt: str) -> str:
    """注入给 bot 的那条消息。头三行跟 Zello 那条同一种格式，bot 的 prompt 认得。"""
    return f"[channel: text]\n[当前时间: {now_hkt}]\n[from: CloseCrab App]\n{text}"


async def _deliver_chat(reader, sender: str) -> bool:  # noqa: ANN001
    """读完一条 `lk.chat` 文本流，过滤后注入 bot 的对话。返回是否注入了。

    **先读完再判**：不读的话 SDK 那边这条流的 reader 一直挂着收块。
    nonce 式的去重（stream id）放在最后，被拒的不占 id。
    """
    global _chat_seen
    try:
        text = await reader.read_all()
    except Exception as e:      # noqa: BLE001
        log.warning("读 App 文字流失败 (from=%s): %s", sender, e)
        return False
    if not _app_sender_ok(sender):
        # 语音助手 / 别的 bot 也可能往这个 topic 写，不是错误，只留 debug。
        log.debug("lk.chat 丢弃：发送方 %r 不是 app 用户", sender)
        return False
    text = (text or "").strip()
    if not text:
        return False
    if len(text) > _CHAT_MAX_CHARS:
        log.warning("App 文字消息 %d 字超过上限 %d，丢弃", len(text), _CHAT_MAX_CHARS)
        return False

    target = None
    if _chat_bridge is not None:
        try:
            target = _chat_bridge()
        except Exception as e:  # noqa: BLE001
            log.warning("取飞书桥失败: %s", e)
    feishu, f_loop, open_id, chat_id = target or (None, None, "", "")
    if feishu is None or f_loop is None or not open_id or not chat_id:
        log.warning("收到 App 文字消息但这个 bot 不是飞书频道（或飞书还没就绪 / 没有主人的私聊），丢弃: %s",
                    text[:60])
        return False

    sid = str(getattr(getattr(reader, "info", None), "stream_id", "") or "")
    if _chat_seen is None:
        _chat_seen = _SeenIds()
    if sid and not _chat_seen.admit(sid, time.monotonic()):
        log.info("App 文字消息 stream id 重复，忽略: %s", sid[:16])
        return False

    async def _echo_then_inject() -> None:
        # 先在飞书私聊里回显一行「你在 App 里说了什么」，再注入。
        # Chris 2026-10-06：点 app / 通知上的快捷回复，bot 收到也处理了，但飞书里只看得见 bot 的回复，
        # 看不见自己回了啥 —— 合成消息不会出现在聊天记录里（它不是真的从飞书发出来的）。
        # 回显只走文字（send_message → _send_long），不进语音；失败不挡注入。
        try:
            await feishu.send_message(chat_id, f"📱 CloseCrab：{text}")
        except Exception as e:  # noqa: BLE001
            log.warning("App 文字回显到飞书失败（不影响注入）: %s", e)
        await feishu.inject_synthetic_text(open_id, chat_id, _chat_content(text, _hkt_now()),
                                           source="closecrab-app")

    coro = _echo_then_inject()
    try:
        fut = asyncio.run_coroutine_threadsafe(coro, f_loop)
    except Exception as e:      # noqa: BLE001  —— 飞书 loop 已关等
        coro.close()            # 没投递出去的协程要关掉，否则 "never awaited"
        if sid:
            _chat_seen.forget(sid)
        log.warning("App 文字消息投递到 bot 失败: %s", e)
        return False

    def _done(f) -> None:  # noqa: ANN001
        # 不等它跑完（一个回合可能几分钟）；只在异常时留一笔，别让异常静默消失。
        try:
            exc = f.exception()
        except Exception:       # noqa: BLE001  —— cancelled
            return
        if exc is not None:
            log.warning("App 文字消息注入后处理异常: %s", exc)

    fut.add_done_callback(_done)
    log.info("App 文字 → bot 对话 (from=…%s): %s", sender[-8:], text[:60])
    return True


def _on_chat_stream(reader, participant_identity: str) -> None:  # noqa: ANN001
    """`register_text_stream_handler` 的回调：同步的，在本模块的 loop 里被调。读流要另起 task。"""
    task = asyncio.ensure_future(_deliver_chat(reader, participant_identity))
    _chat_tasks.add(task)
    task.add_done_callback(_chat_tasks.discard)


def _register_chat_stream(room) -> None:  # noqa: ANN001
    try:
        room.register_text_stream_handler(_CHAT_TOPIC, _on_chat_stream)
        log.info("App 文字消息处理器已注册: topic=%s", _CHAT_TOPIC)
    except Exception:
        log.exception("注册文本流处理器失败: %s", _CHAT_TOPIC)


# ── App 的按住说话（LiveKit 字节流 `cc.voice`）→ STT → bot 自己的对话 ────────────
#
# 2026-12-07 Chris 定的：App 上「按住说话」不再开麦给语音助手（Gemini Live），改成
# **按住录音、松手把这一段发给 bot** —— 跟飞书里直接推一条语音消息走同一条路：
# 同一个 STT 引擎（飞书频道的 `_stt`，按 bot 配置的 stt_engine）转文字，
# 以 `[channel: voice]` 注入 bot 对话，回复照常（飞书文字 + TTS，TTS 也从这张嘴播回 App）。
#
# 为什么是字节流不是 RPC：RPC 的 payload 上限 15 KiB，装不下一段录音。代价是**单向**，
# App 拿不到「转写失败」的回执 —— 所以失败时这边要**主动说出来**：飞书里一行文字，
# 再从这张嘴念一句（App 里听得见），不能静默吞掉。
#
# topic 不用 `lk.` 前缀：那是 LiveKit 自家的命名空间（`lk.chat` / `lk.transcription`），
# 自定义的照 `cc.bot.step` / `cc.playback.*` 的习惯走 `cc.`。
# 发送方校验、去重跟 `lk.chat` 同一套（`_app_sender_ok` / `_SeenIds`），理由见上面那节。

_VOICE_TOPIC = "cc.voice"
#: 一段录音的字节上限。App 端 16 kHz 单声道 AAC 约 3–4 KB/s，最长录 120 秒 ≈ 0.5 MB；
#: 留 10 倍余量。超了整段丢、说出来（不截断 —— 截半句话交给 bot 比不交更糟）。
_VOICE_MAX_BYTES = 5 * 1024 * 1024
#: 太小的当空录音（m4a 光文件头就几百字节；App 端已经丢掉 < 0.5 秒的）。
_VOICE_MIN_BYTES = 512
#: mime → 落盘后缀。STTEngine 按后缀定 mime（`stt.py` 的 mime_map），所以后缀要对。
_VOICE_SUFFIX_BY_MIME = {
    "audio/mp4": ".m4a", "audio/m4a": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".m4a",
    "audio/ogg": ".ogg", "audio/opus": ".ogg", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/webm": ".webm", "audio/mpeg": ".mp3", "audio/flac": ".flac",
}
_VOICE_SUFFIXES = {".m4a", ".ogg", ".wav", ".webm", ".mp3", ".flac"}

_voice_seen = None          # _SeenIds，懒建；跟文字分开记，两种流的 id 不该互相挡


def _voice_suffix(mime: str, name: str) -> str:
    """按 mime（优先）或文件名定后缀；都认不出就当 m4a（App 发的就是它）。"""
    suf = _VOICE_SUFFIX_BY_MIME.get((mime or "").split(";")[0].strip().lower())
    if suf:
        return suf
    ext = os.path.splitext(name or "")[1].lower()
    return ext if ext in _VOICE_SUFFIXES else ".m4a"


def _voice_content(text: str, now_hkt: str) -> str:
    """注入给 bot 的那条消息。跟 Zello PTT 那条同一种格式；第一行 `[channel: voice]`
    让 bot 按语音模式作答（飞书频道认 `voice=True`，不会再在前面套一层头）。"""
    return f"[channel: voice]\n[当前时间: {now_hkt}]\n[from: CloseCrab App · 按住说话]\n{text}"


#: 转写失败时念给 App 听的那句（要带情绪标签，`_send_voice_summary` 只念带标签的段落）。
_VOICE_FAIL_SPOKEN = "[seriously] 刚才那段语音没识别出来，麻烦再说一遍，或者打字发我。"
#: 整段没人声时念的那句。
_VOICE_NO_VOICE_SPOKEN = "[casually] 没听到声音，你再按住说一遍。"


#: App 语音原件留最近多少段（复盘「静音被编成一段话」这类误判用）。
_VOICE_ARCHIVE_KEEP = 20
_VOICE_ARCHIVE_ROOT = os.path.expanduser("~/voice-regression/audio")


def _archive_app_voice(path: str, root: str | None = None, keep: int | None = None) -> str | None:
    """把 App 发来的一段原样存一份，**总共只留最近 `keep` 段**。返回存下的 wav 路径，失败 None。

    规格跟飞书语音语料（`FeishuChannel._archive_voice_corpus`）一样：`app-<日期>/NNN.wav` ＋
    `NNN.json`，48 kHz 单声道，**先 wav 后 json**（推送进程拿 json 当 wav 写完的判据）；
    另外留一份原始 m4a（`NNN.m4a`），重放到 STT 时跟线上收到的字节完全一样。
    2026-12-07 静音被转写成解说词那几段没留下来，没法复盘 —— 这个就是补那个洞。不受 STT_AB_DEBUG 控制。
    """
    import glob
    import json as _j
    import shutil
    import subprocess
    import wave
    from datetime import datetime
    root = root or _VOICE_ARCHIVE_ROOT
    keep = _VOICE_ARCHIVE_KEEP if keep is None else keep
    try:
        day = datetime.now().strftime("%Y%m%d")
        out = os.path.join(root, f"app-{day}")
        os.makedirs(out, exist_ok=True)
        # 序号取已有最大值 + 1，不能数文件个数 —— 删旧的之后个数会变小，新的就覆盖了别人
        nums = [int(os.path.basename(f)[:3]) for f in glob.glob(os.path.join(out, "[0-9][0-9][0-9].json"))]
        seq = max(nums, default=0) + 1
        wav = os.path.join(out, f"{seq:03d}.wav")
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path,
                        "-ac", "1", "-ar", "48000", wav], check=True, timeout=30)
        shutil.copyfile(path, os.path.join(out, f"{seq:03d}{os.path.splitext(path)[1] or '.m4a'}"))
        with wave.open(wav) as w:
            dur = w.getnframes() / w.getframerate()
        with open(os.path.join(out, f"{seq:03d}.json"), "w") as f:
            _j.dump({"seq": seq, "dur_sec": round(dur, 2), "source": "closecrab-app",
                     "bytes": os.path.getsize(path),
                     "wall": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, f)
        # 只留最近 keep 段：按 json 的修改时间排（跨日期目录）
        metas = sorted(glob.glob(os.path.join(root, "app-*", "*.json")), key=os.path.getmtime)
        for m in metas[:-keep] if keep > 0 else metas:
            base = m[:-5]
            for f in glob.glob(base + ".*"):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        log.info("App 语音已存档: %s (%.1fs)", wav, dur)
        return wav
    except Exception as e:  # noqa: BLE001
        log.warning("App 语音存档失败（不影响转写）: %s", e)
        return None


#: 转写结果回给发送方 App 的数据消息 topic（2026-12-07：App 聊天框里把文字挂到对应的语音气泡下面）。
#: 载荷 JSON `{"id": <App 发来时的字节流 id>, "status": "ok"|"no_voice"|"failed", "text": "..."}`，
#: reliable，只发给那位发送方。
_TRANSCRIPT_TOPIC = "cc.voice.transcript"


def _transcript_payload(clip_id: str, status: str, text: str) -> str:
    return _json.dumps({"id": clip_id, "status": status, "text": text if status == "ok" else ""},
                       ensure_ascii=False, separators=(",", ":"))


def _publish_transcript(sender: str, clip_id: str, status: str, text: str) -> None:
    """【任意线程】把转写结果发回给发送方 App。没连上 / 没有 id 就算了（这一路是旁路）。"""
    if not _connected or _loop is None or _loop.is_closed():
        return
    payload = _transcript_payload(clip_id, status, text) if clip_id else None

    async def _do() -> None:
        try:
            if payload is not None:   # 老版 App 不带 id：只发下面那行聊天框回显
                await _room.local_participant.publish_data(
                    payload.encode("utf-8"), reliable=True, topic=_TRANSCRIPT_TOPIC,
                    destination_identities=[sender])
        except Exception as e:  # noqa: BLE001
            log.warning("转写结果回传 App 失败: %s", e)
        # 新版 App（带 clip id）把转写直接写进自己那个语音气泡里，再回显一行就是同一句话两遍
        # （负责人 12-07 22:51 要去重）。只给老版 App（不带 id、收不到上面那条）补聊天框回显。
        if payload is not None:
            return
        # 走 LiveKit 的 lk.transcription 文本流 —— 老版 App 的聊天框（session.messages）本来就收它。
        line = _echo_line(status, text)
        try:
            await _room.local_participant.send_text(
                line, topic="lk.transcription", destination_identities=[sender],
                attributes={"lk.transcription_final": "true", "lk.segment_id": f"ccv-{clip_id or id(line)}"})
        except Exception as e:  # noqa: BLE001
            log.warning("回显到 App 聊天框失败: %s", e)

    try:
        _loop.call_soon_threadsafe(lambda: _loop.create_task(_do()) if _room is not None else None)
    except RuntimeError:
        pass


_TAG_RE = re.compile(r"\[[^\[\]\n]{1,24}\]\s*")


def _reply_line(text: str) -> str:
    """App 聊天框左边显示的那条回复：把念给 TTS 的情感标签剥掉。"""
    s = re.sub(r"[ \t]+", " ", _TAG_RE.sub("", text))
    return re.sub(r"\n\s*\n\s*", "\n\n", s).strip()


def publish_reply_text(text: str, fid: str) -> None:
    """【任意线程】bot 一条完整回复开播时，把文字也发进 App 聊天框（左边、bot 一侧）。

    负责人 12-07 23:0x：聊天框里只有自己的语音条、看不到 bot 回了什么，像在自言自语。
    走 `lk.transcription` 文本流（App 的 session.messages 本来就收），发给房间里所有人。
    没连上就算了，这一路是旁路。
    """
    line = _reply_line(text)
    if not line or not _connected or _loop is None or _loop.is_closed():
        return

    async def _do() -> None:
        try:
            await _room.local_participant.send_text(
                line, topic="lk.transcription",
                attributes={"lk.transcription_final": "true", "lk.segment_id": f"ccr-{fid}"})
        except Exception as e:  # noqa: BLE001
            log.warning("回复文字发到 App 聊天框失败: %s", e)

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
    """落盘 PCM（48k/stereo/s16le）→ ALAC m4a，采样率 / 声道 / 位深不变（无损），moov 前置。"""
    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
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
        r = subprocess.run(_reply_audio_ffmpeg_cmd(src_pcm, dst), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=120)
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


def _app_identities(room) -> list[str]:  # noqa: ANN001
    """房间里所有 app 用户的 identity（`_app_sender_ok` 那条规则）。"""
    try:
        parts = list((room.remote_participants or {}).values())
    except Exception:  # noqa: BLE001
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


def _echo_line(status: str, text: str) -> str:
    """App 聊天框里那行回显，跟飞书里的写法一致。"""
    if status == "ok" and text:
        return f"📱🎤 CloseCrab 语音：{text}"
    if status == "no_voice":
        return "🎤 CloseCrab App 这段语音里没听到声音"
    return "⚠️ CloseCrab App 的语音没识别出来，请再说一遍或改打字"


async def _voice_to_bot(feishu, open_id: str, chat_id: str, path: str, notify=None) -> bool:  # noqa: ANN001
    """【在飞书的 loop 里跑】存档 → 转写 → 回显 → 注入。失败要说出来。返回是否注入了。临时文件最后删。

    `notify(status, text)`：转写一出结果就调（回传给 App 聊天框，见 `_publish_transcript`），
    ok / no_voice / failed 都调；它自己负责线程切换，异常不影响主流程。
    """
    def _tell_app(status: str, text: str) -> None:
        if notify is None:
            return
        try:
            notify(status, text)
        except Exception as e:  # noqa: BLE001
            log.warning("转写结果回传回调异常: %s", e)

    try:
        try:
            await asyncio.get_running_loop().run_in_executor(None, _archive_app_voice, path)
        except Exception as e:  # noqa: BLE001
            log.warning("App 语音存档异常: %s", e)
        try:
            text, status = await feishu.transcribe_audio_file(path)
            text = (text or "").strip()
        except Exception as e:  # noqa: BLE001
            log.warning("App 语音转写异常: %s", e)
            text, status = "", "failed"
        if status == "ok" and not text:
            status = "no_voice"
        _tell_app(status, text)
        if status != "ok":
            # 没人声（静音判据或 STT 返回空）和转写失败分开说；两种都**不注入** ——
            # 2026-12-07 一段静音被转写成一大段无关解说词，注入进去 bot 就认真回答了一段幻觉。
            no_voice = status == "no_voice"
            log.warning("App 语音%s: %s", "没人声" if no_voice else "转写失败", path)
            written = ("🎤 CloseCrab App 这段语音里没听到声音" if no_voice
                       else "⚠️ CloseCrab App 的语音没识别出来，请再说一遍或改打字")
            try:
                await feishu.send_message(chat_id, written)
            except Exception as e:  # noqa: BLE001
                log.warning("App 语音失败提示发飞书失败: %s", e)
            speak = getattr(feishu, "_send_voice_summary", None)
            # 12-07 负责人定：没人声只在飞书写一行，不念（不往 App 推语音）；转写失败才念。
            if speak is not None and not no_voice:
                try:
                    await speak(chat_id, _VOICE_NO_VOICE_SPOKEN if no_voice else _VOICE_FAIL_SPOKEN)
                except Exception as e:  # noqa: BLE001
                    log.warning("App 语音失败提示念不出来: %s", e)
            return False
        # 回显跟飞书语音消息那行「🎤 语音识别: …」同一个用意：合成消息不进聊天记录，
        # 不回显的话飞书里只看得见 bot 的回复，看不见自己说了什么、识别得对不对。
        # 回显不挡注入：实测飞书发消息约 0.85 s，串行等它会让 bot 晚 0.85 s 才开始想。
        async def _echo():
            try:
                await feishu.send_message(chat_id, f"📱🎤 CloseCrab 语音：{text}")
            except Exception as e:  # noqa: BLE001
                log.warning("App 语音回显到飞书失败（不影响注入）: %s", e)
        asyncio.create_task(_echo())
        await feishu.inject_synthetic_text(open_id, chat_id, _voice_content(text, _hkt_now()),
                                           source="closecrab-app-voice", voice=True)
        return True
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


async def _deliver_voice(reader, sender: str) -> bool:  # noqa: ANN001
    """读完一段 `cc.voice` 字节流，过滤后落临时文件，交给飞书的 loop 转写并注入。返回是否投递了。

    跟 `_deliver_chat` 同一个顺序：**先读完再判**（超上限也读完、只是不再攒），
    stream id 去重放在最后，被拒的不占 id，投递失败把 id 还回去。
    """
    global _voice_seen
    buf = bytearray()
    over = False
    try:
        async for chunk in reader:
            if over:
                continue
            buf.extend(chunk)
            if len(buf) > _VOICE_MAX_BYTES:
                over = True
                buf = bytearray()
    except Exception as e:      # noqa: BLE001
        log.warning("读 App 语音流失败 (from=%s): %s", sender, e)
        return False
    if not _app_sender_ok(sender):
        log.debug("cc.voice 丢弃：发送方 %r 不是 app 用户", sender)
        return False

    target = None
    if _chat_bridge is not None:
        try:
            target = _chat_bridge()
        except Exception as e:  # noqa: BLE001
            log.warning("取飞书桥失败: %s", e)
    feishu, f_loop, open_id, chat_id = target or (None, None, "", "")
    if feishu is None or f_loop is None or not open_id or not chat_id:
        log.warning("收到 App 语音但这个 bot 不是飞书频道（或飞书还没就绪 / 没有主人的私聊），丢弃")
        return False

    def _tell(msg: str) -> None:
        # 被拒的也要让人知道 —— 字节流没有回执，App 那边只会觉得「说了没人理」。
        try:
            asyncio.run_coroutine_threadsafe(feishu.send_message(chat_id, msg), f_loop)
        except Exception as e:  # noqa: BLE001
            log.warning("App 语音提示发飞书失败: %s", e)

    if over:
        log.warning("App 语音超过 %d 字节上限，丢弃", _VOICE_MAX_BYTES)
        _tell("⚠️ CloseCrab App 的这段语音太长了，没处理，请分段说")
        return False
    if len(buf) < _VOICE_MIN_BYTES:
        log.info("App 语音只有 %d 字节，当空录音丢弃", len(buf))
        return False

    info = getattr(reader, "info", None)
    sid = str(getattr(info, "stream_id", "") or "")
    if _voice_seen is None:
        _voice_seen = _SeenIds()
    if sid and not _voice_seen.admit(sid, time.monotonic()):
        log.info("App 语音 stream id 重复，忽略: %s", sid[:16])
        return False

    suffix = _voice_suffix(str(getattr(info, "mime_type", "") or ""), str(getattr(info, "name", "") or ""))
    try:
        fd, path = tempfile.mkstemp(suffix=suffix, prefix="closecrab_app_voice_", dir="/tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(buf)
    except OSError as e:
        if sid:
            _voice_seen.forget(sid)
        log.warning("App 语音落盘失败: %s", e)
        return False

    coro = _voice_to_bot(feishu, open_id, chat_id, path,
                         notify=lambda st, tx: _publish_transcript(sender, sid, st, tx))
    try:
        fut = asyncio.run_coroutine_threadsafe(coro, f_loop)
    except Exception as e:      # noqa: BLE001  —— 飞书 loop 已关等
        coro.close()
        if sid:
            _voice_seen.forget(sid)
        try:
            os.unlink(path)
        except OSError:
            pass
        log.warning("App 语音投递到 bot 失败: %s", e)
        return False

    def _done(f) -> None:  # noqa: ANN001
        try:
            exc = f.exception()
        except Exception:       # noqa: BLE001  —— cancelled
            return
        if exc is not None:
            log.warning("App 语音注入后处理异常: %s", exc)

    fut.add_done_callback(_done)
    log.info("App 语音 → bot (from=…%s): %d 字节 %s", sender[-8:], len(buf), suffix)
    return True


def _on_voice_stream(reader, participant_identity: str) -> None:  # noqa: ANN001
    """`register_byte_stream_handler` 的回调：同步的，读流另起 task（跟文字那条共用强引用集合）。"""
    task = asyncio.ensure_future(_deliver_voice(reader, participant_identity))
    _chat_tasks.add(task)
    task.add_done_callback(_chat_tasks.discard)


def _register_voice_stream(room) -> None:  # noqa: ANN001
    try:
        room.register_byte_stream_handler(_VOICE_TOPIC, _on_voice_stream)
        log.info("App 语音处理器已注册: topic=%s", _VOICE_TOPIC)
    except Exception:
        log.exception("注册字节流处理器失败: %s", _VOICE_TOPIC)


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
    _register_chat_stream(room)
    _register_voice_stream(room)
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
    # 一连上先静音 —— 这时候没东西可说，不该往外发包。见 `_gate`。
    _gate(False, "刚连上，还没有要说的")
    log.info("LiveKit 输出已连上房间 %s (identity=%s)", room.name, identity)

    try:
        await _pump(dead)
    finally:
        _connected = False
        # 重连后房间对象是新的，状态缓存必须跟着清 —— 否则 `_apply` 的
        # 「没变就不写」会认为还是上次那个值，永远不再回报。
        avatar_link.reset()
        try:
            await room.disconnect()
        except Exception:
            log.debug("disconnect 失败", exc_info=True)
        _room = _source = _track = None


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
    return True


def stop() -> None:
    """停掉输出线程。靠 `_stopping` 让 `_pump` 自己返回，不从外面硬停 loop ——
    硬停的话 `room.disconnect()` 那段 finally 根本跑不到，房间里会留一个
    要等服务端心跳超时才消失的僵尸参与者。"""
    global _thread, _stopping, _connected
    _stopping = True
    _connected = False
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
        return False, "LiveKit 凭据没配全（config/livekit 缺 url / api_key / api_secret）。"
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
    if not is_connected() and _thread is None:
        return True, "LiveKit 这一路本来就没开（已确保关闭态）。"
    stop()
    return True, "✅ LiveKit 这一路已关（重启后也不连）。其它出口不受影响。"
