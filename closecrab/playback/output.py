"""把 `UnifiedPlayer` 接到真的三个出口上 —— 这里是「接线」，播放逻辑在 player.py。

分两个文件是因为它们会坏在完全不同的地方：`player.py` 是纯逻辑（一个时钟、一个
位置、若干哑出口），能拿假出口离线测透；这个文件全是**跟外部打交道的脏活** ——
py-cord 的 source 会 idle 自停、Zello 不发包会掉线、LiveKit 随时可能在重连。

## 三个出口的规则各不一样，不要照着 Discord 想当然

| 出口 | 什么时候算在线 | 欠载/暂停时 |
|---|---|---|
| Discord | 语音连着且持久 source 建起来了 | 补静音（见下） |
| Zello | 连着 **且 Discord 没连** —— 它俩是「人的耳朵在哪」的互斥关系 | 补静音（不发包会掉线） |
| LiveKit | 连着就算，**独立一路**（`/lkon`），不跟前两个抢 | 真安静 |

## 为什么 Discord 也补静音

py-cord 的持久 source 有个 idle 自停：连续 100 帧（2s）拿不到真音频就返回 `b""`，
让 `vc.play()` 结束、释放 speaking 状态。这在旧架构下是对的 —— 那时候「暂停」是
`vc.pause()`，播放器自己知道在暂停。

现在暂停是**播放器不往下发帧**，Discord 那边看起来就跟「饿死了」一模一样，2 秒后
自停，用户按继续时 source 已经不在播了，写进去的音频没人来取。补静音把这个歧义
消掉：只要播放器还咬着一段音频，Discord 就一直收到帧，不会误判成 idle。
代价是暂停期间绿圈还亮着 —— 比「按继续没反应」这个坏法轻得多。

## 追帧垫（`_LEAD_FRAMES`）

**这是接线带来的、离线测不出来的新问题：现在有两个 20ms 时钟。**
播放器每 20ms 推一帧，py-cord 的 AudioPlayer 每 20ms 拉一帧。两边都对着
`time.monotonic()` 走，长期不漂，但每一帧都有抖动 —— buffer 空着的时候，
只要我们晚到 1ms，py-cord 就已经拿不到帧、插了一帧自己的静音进去。
一次插入把整段音频拉长 20ms，抖动频繁时就是持续的细碎卡顿。

解法是让 source 的 buffer **常年维持一个非零水位**：发现它空了就先垫几帧静音再写
真音频。只在「空了」这一刻垫 —— 本来就要断，垫它不多损失什么；不空的时候一帧都
不加，免得往正在说的话中间塞静音。

代价诚实说：Discord 那一路比播放器报的位置晚约 100ms。听不出来，但进度条严格讲
是超前的。
"""

from __future__ import annotations

import asyncio
import logging
import threading

from .player import Sink, UnifiedPlayer
from .playstate import IDLE as _ST_IDLE, LIVE as _MODE_LIVE, PAUSED as _ST_PAUSED, PLAYING as _ST_PLAYING, STATE

log = logging.getLogger("closecrab.voice.playback")

_FRAME_BYTES = 3840
_BYTES_PER_SEC = 48000 * 2 * 2
_SILENCE_FRAME = b"\x00" * _FRAME_BYTES

# 5 帧 = 100ms。够吸收进程调度抖动，又不至于让口型对不上。
_LEAD_FRAMES = 5

_player: UnifiedPlayer | None = None
_player_lock = threading.Lock()

# 播放结束的边沿检测：Zello 要在**播完**的时候收尾，不是在 TTS 生成完的时候。
# 旧代码在 `_do_speak` 的 finally 里发 done，那时候音频才刚落盘、远没播完。
_last_active = False


# ── 三个外部模块都懒加载：任何一个装不上/没配，其余两路照常工作 ────────────

def _dvs():
    from ..voice import discord_voice_sidecar as m
    return m


def _zsv():
    try:
        from ..voice import zello_voice_sidecar as m
        return m
    except Exception:
        log.debug("导入 zello_voice_sidecar 失败，Zello 出口不可用", exc_info=True)
        return None


def _lko():
    try:
        from ..voice import livekit_out as m
        return m
    except Exception:
        log.debug("导入 livekit_out 失败，LiveKit 出口不可用", exc_info=True)
        return None


# ── Discord ────────────────────────────────────────────────────────────

def _discord_online() -> bool:
    d = _dvs()
    return bool(d.is_voice_connected() and d._persistent_source is not None)


def _discord_write(pcm: bytes) -> None:
    src = _dvs()._persistent_source
    if src is None:
        return
    if src.buffered() == 0:
        # 见模块头「追帧垫」。只在真空了的时候垫。
        src.write(_SILENCE_FRAME * _LEAD_FRAMES)
    src.write(pcm)


def _discord_clear() -> None:
    src = _dvs()._persistent_source
    if src is not None:
        src.clear()


def ensure_discord_playing(blocking: bool = True) -> None:
    """确保 py-cord 那边 `vc.play()` 还在跑（idle 自停之后要重新拉起来）。

    `vc.play()` 不是协程，但它动的是 voice client 的内部状态，仍旧放回 sidecar
    的 loop 里做 —— 播放线程和 loop 同时改那份状态是自找麻烦。
    """
    d = _dvs()
    loop = getattr(d, "_sidecar_loop", None)
    if loop is None or getattr(d, "_sidecar_bot", None) is None:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        d._get_persistent_source()      # 已经在 sidecar loop 里，直接调
        return
    try:
        fut = asyncio.run_coroutine_threadsafe(_async_get_source(), loop)
        if blocking:
            fut.result(timeout=1.0)
    except Exception:
        log.debug("唤醒 Discord 持久 source 失败", exc_info=True)


async def _async_get_source():
    _dvs()._get_persistent_source()


# ── Zello ──────────────────────────────────────────────────────────────

def _zello_online() -> bool:
    z = _zsv()
    if z is None:
        return False
    if _discord_online():
        return False        # 互斥：Discord 在就不占 Zello 频道
    try:
        return bool(z.is_connected())
    except Exception:
        log.debug("读 Zello 连接状态失败，按离线算", exc_info=True)
        return False


def _zello_write(pcm: bytes) -> None:
    z = _zsv()
    if z is not None:
        z.zello_buf_write_threadsafe(pcm)


# ── LiveKit ────────────────────────────────────────────────────────────

#: 这一段交给 App 本地播（`cc.reply.turn mode=local`）：LiveKit 这一路不推流，否则 App 会听到两遍。
#: 由 `discord_voice_sidecar._play_job` 在这一段开始时置上、结束时放下。Discord / Zello 不受影响。
_livekit_suppressed = False


def suppress_livekit(on: bool) -> None:
    global _livekit_suppressed
    _livekit_suppressed = bool(on)


def _livekit_online() -> bool:
    if _livekit_suppressed:
        return False
    k = _lko()
    if k is None:
        return False
    try:
        return bool(k.is_connected())
    except Exception:
        log.debug("读 LiveKit 连接状态失败，按离线算", exc_info=True)
        return False


def _livekit_write(pcm: bytes) -> None:
    k = _lko()
    if k is not None:
        k.write_threadsafe(pcm)


def _livekit_clear() -> None:
    k = _lko()
    if k is not None:
        try:
            k.clear()
        except Exception:
            log.debug("清 LiveKit 队列失败", exc_info=True)


# ── 进度回调 ───────────────────────────────────────────────────────────

def _on_progress(fid: str, pos: int, total: int, active: bool) -> None:
    """播放器每次状态变化都会调这个（在播放线程上，必须快）。

    两件事：把位置写进 sidecar 那份 `_progress`（飞书进度条读它，接口不变），
    以及在「播完」这一刻给 Zello 收尾。
    """
    global _last_active
    try:
        _dvs()._set_progress(fid, played=pos, total=total, active=active)
    except Exception:
        log.debug("写进度失败", exc_info=True)
    # 服务端播放状态（`playstate.STATE`）：直播段的钟按真实出声的位置对表。合成跟不上、播放器欠载等了一下，
    # 设备上进度条照钟走就会超前；差出 0.5 秒才重发一包，平时一包都不多发。
    try:
        s_fid, s_st, s_mode = STATE.current()
        if active and fid and fid == s_fid and s_st == _ST_PLAYING and s_mode == _MODE_LIVE:
            STATE.reanchor(pos / _BYTES_PER_SEC)
    except Exception:
        log.debug("对表失败", exc_info=True)
    if _last_active and not active:
        z = _zsv()
        if z is not None:
            try:
                z.zello_signal_done_threadsafe()
            except Exception:
                log.debug("Zello 收尾失败", exc_info=True)
    _last_active = active


# ── 播放器单例 ─────────────────────────────────────────────────────────

def get_player() -> UnifiedPlayer:
    global _player
    with _player_lock:
        if _player is None:
            _player = UnifiedPlayer(
                [
                    Sink(name="discord", write=_discord_write,
                         online=_discord_online, fill_silence=True,
                         clear=_discord_clear),
                    Sink(name="zello", write=_zello_write,
                         online=_zello_online, fill_silence=True),
                    Sink(name="livekit", write=_livekit_write,
                         online=_livekit_online, fill_silence=False,
                         clear=_livekit_clear),
                ],
                on_progress=_on_progress,
            )
            _player.start()
            log.info("统一播放器已启动 (discord / zello / livekit)")
        return _player


def outlets() -> dict:
    """当前各出口在不在线。只用来打日志和判「一个出口都没有就别生成了」。"""
    return {"discord": _discord_online(), "zello": _zello_online(),
            "livekit": _livekit_online()}


def any_online() -> bool:
    return any(outlets().values())


# ── 对外：直播 ─────────────────────────────────────────────────────────

def begin(fid: str) -> bool:
    """开一段。**fid 为空 = 中间过程提示音**，只出声，不落盘不上进度条。

    路由放在播放器里而不是这儿，是为了别再多一个「当前是哪种模式」的模块级
    状态 —— 那种状态一旦跟真实轨道对不上，坏法是无声的（见 player.begin_live）。
    """
    ensure_discord_playing()
    return get_player().begin_live(fid)


def feed(pcm: bytes) -> None:
    get_player().feed(pcm)


def end() -> None:
    get_player().end_live()




# ⭐ 连续 STALL_LIMIT 秒位置一点没动 = 真卡住了，不是在慢慢播。
#   比 8s 大一截：网络抖动、sink 重连都可能让位置短暂不更新。
_STALL_LIMIT = 15.0


async def wait_playout(timeout: float, *, skip=None) -> str:  # noqa: ANN001
    """等当前这段真的播完再返回。上层靠它把多条语音串起来，不让后一条盖住前一条。

    ⭐⭐ 2026-09-16 重写。老版本只有一个总时限（音频长度 + 10s），而实测
    抓到过 `等播完超时 (191.1s)` ——&nbsp;181 秒的回复播到 191 秒还没播完，
    时限到了就放行下一条，**于是正播着的正式回复被下一条顶掉**。
    这正是现场那句「上一个还没说完呢，新的输出来了就把人家给打断」。

    所以把「一个时限」拆成判据，各管各的：
      · **卡死** ——&nbsp;位置连着 15 秒没动（而且不是暂停着），判定这段废了，放行
      · **暂停** ——&nbsp;**接着等，暂停的时间不算**（见下）
    只要还在往前播，就一直等下去。`timeout` 退化成一个兜底上限，
    给得很宽（音频长度的两倍 ＋ 60s），正常永远走不到。

    ⭐⭐ 2026-12-14 晚改：暂停**不再放行下一条**。原来（09-16 起）暂停是「立刻放行，用户自己按的」——
    放行之后下一段 `begin_live` 立刻开播、把停着的这段顶掉，**暂停等于跳到下一段**。
    合成流水线（12-14）上线后后面几乎总排着段，这就成了 Chris 21:51「没法暂停，非得一直播到结束」
    的服务端那一半（App 那一半见 agent-starter-swift `CCPlaybackRules`）。
    「暂停了就走开、队列卡住」不用担心：新一轮用户输入走 `barge_in` → `interrupt_playback`
    → 播放器 IDLE，这里 `is_busy()` 为假立刻返回；停止按钮同理。

    ⚠️ 提示音（transient）没有位置可报，`progress()` 对它返回 None ——
    这种拿不到位置的情况**退回老行为**（只看 is_busy ＋ 兜底上限），
    否则一条提示音会被误判成「15 秒没动」。

    ⭐ 2026-12-14 22:49 Chris 拍板的暂停规则（见 docs/voice-reply-pipeline.md「暂停 / 跳过」）：
    暂停 ＝ 整个队列一起停（这里接着等）；能让停着的这段让路的只有三件事 ——
    继续（播完自然返回）、**跳过本段**（`skip()` 为真，`cc.playback.skip`）、
    **用户发了新消息**（`discord_voice_sidecar.user_returned` 停掉播放器 → `is_busy()` 假）。

    返回结束原因：done / skipped / stalled / hard（调用方只拿来打日志）。
    """
    p = get_player()
    hard = max(timeout * 2, timeout + 60.0)
    waited = 0.0
    stalled = 0.0
    last_pos = None
    said_paused = False
    while waited < hard:
        # 用 is_busy 而不是 progress —— 提示音没有位置可报，progress 对它返回
        # None，拿它判就会立刻放行，下一条把还没播完的提示音顶掉。
        if not p.is_busy():
            return "done"
        if skip is not None and skip():
            log.info("等播完：用户跳过本段")
            return "skipped"
        # ⛔⛔ 2026-09-22：这里原来写的是 `p.is_paused()`。
        #   `UnifiedPlayer.is_paused` 是 **@property**，不是方法 ——
        #   于是每一次 wait_playout 都抛 TypeError，`_do_speak` 半路崩掉，
        #   `_speak_consumer` 记一条 ERROR 就**接着放下一条**。
        if p.is_paused:
            if not said_paused:
                log.info("等播完：用户暂停中，接着等（不放下一条）")
                said_paused = True
            stalled = 0.0            # 停着位置当然不动，不算卡死
            await asyncio.sleep(0.1)
            continue                 # 也不算进兜底上限
        if said_paused:
            log.info("等播完：用户继续了")
            said_paused = False
        pr = p.progress()
        pos = pr[0] if pr else None
        if pos is None:
            stalled = 0.0            # 提示音：拿不到位置就不做卡死判定
        elif pos != last_pos:
            last_pos = pos
            stalled = 0.0
        else:
            stalled += 0.1
            if stalled >= _STALL_LIMIT:
                log.info("等播完：位置 %.0fs 没动，判定卡住，继续下一条", stalled)
                return "stalled"
        await asyncio.sleep(0.1)
        waited += 0.1
    log.warning("等播完触到兜底上限 (%.1fs) —— 这不该发生，去看播放器", hard)
    return "hard"


# ── 对外：五个按钮 ─────────────────────────────────────────────────────

# ── 暂停按在「两段之间」：下一段开播时先停住（2026-12-14 22:49 Chris 拍板）──────────
#
# 暂停 ＝ 整个队列一起停。正在放着一段时，停住播放器就够了（`wait_playout` 接着等，后面的段不动）；
# 但按下去那一刻播放器里**没有在放的段**（上一段刚播完、下一段还没开始，或者播完了在等下一条回复）
# 的话，播放器那头没东西可停 —— 这时记一笔 `_hold_next`，下一段正式回复轮到时**装好先停在 0 秒**
# （直播：开播后立刻暂停；App 本地播：`cc.reply.turn` 带 `paused`），等用户按继续 / 跳过 / 发新消息。
# 这样「暂停着」永远落在一段具体的回复上，继续 / 跳过 / 锁屏那颗键都有东西可作用。
_hold_next = False


def _player_pos(fid: str) -> float | None:
    """播放器此刻正咬着 `fid`（在放 / 停着）就返回它的真实位置（秒），否则 None。"""
    if _player is None or not fid:
        return None
    pr = _player.progress()
    if pr and pr[2] and pr[3] == fid:
        return pr[0]
    return None


def pause() -> bool:
    """暂停。正在放 → 停播放器 ＋ 服务端状态记成停着；没在放 → 记下「下一段先停住」（见上）。

    2026-12-15 起服务端状态（`playstate.STATE`）是所有设备的唯一来源：App 本地播的段（local，服务端播放器
    不经手 LiveKit）也在这里停 —— 状态一变就广播，每台设备一起停在同一个位置。返回停没停。"""
    global _hold_next
    ok = get_player().pause()
    fid, st, _mode = STATE.current()
    if st == _ST_PLAYING and STATE.pause(pos=_player_pos(fid)):
        ok = True
    if not ok and (st == _ST_PAUSED or get_player().is_paused):
        # 已经停着（两台设备 / 飞书和 App 先后各按了一下暂停）：就是用户要的样子，回 True。
        # 原来这一下会落进下面那支，把「下一段先停住」也记上 —— 12-15 11:48:46 的日志「暂停按在两段之间」就是这么来的
        # （那段其实停着）。继续时会一并清掉，所以没有卡住，但状态里平白多了一位 hold、广播给每台设备。
        return True
    if not ok and not _hold_next:
        _hold_next = True
        STATE.set_hold(True)
        log.info("暂停按在两段之间：下一段回复开播时先停住")
    return ok


def resume() -> bool:
    global _hold_next
    if _hold_next:
        _hold_next = False
        log.info("继续：取消「下一段先停住」")
    STATE.set_hold(False)
    ensure_discord_playing()
    ok = get_player().resume()
    fid, st, _mode = STATE.current()
    if st == _ST_PAUSED and STATE.resume(pos=_player_pos(fid)):
        ok = True
    return ok


def state_only(action: str) -> bool:
    """只改服务端播放状态、不碰播放器（RPC 点名的是当前段、播放器却咬着别的段时用）。"""
    return STATE.pause() if action == "pause" else STATE.resume()


def hold_next_pending() -> bool:
    """暂停按在两段之间、还没落到哪一段上。"""
    return _hold_next


def take_hold_next() -> bool:
    """下一段轮到了：取走「先停住」这一笔（取一次就清）。"""
    global _hold_next
    h, _hold_next = _hold_next, False
    if h:
        STATE.set_hold(False)
    return h


def clear_hold_next() -> None:
    global _hold_next
    _hold_next = False
    STATE.set_hold(False)


def replay(fid: str) -> bool:
    ensure_discord_playing()
    _discord_clear()        # 丢掉上一段残留的追帧垫，别让它先响 100ms
    _livekit_clear()
    return get_player().replay(fid)


def seek(delta_frac: float) -> bool:
    ok = get_player().seek(delta_frac)
    if ok:
        _discord_clear()
        _livekit_clear()
    fid, st, _mode = STATE.current()
    if st != _ST_IDLE:
        pos = _player_pos(fid)
        if pos is not None:
            STATE.seek_to(pos)
        elif STATE.dur:
            # App 本地播的段、播放器不经手：按服务端状态的总长换算
            ok = STATE.seek_by(delta_frac * STATE.dur) or ok
    return ok


def seek_seconds(seconds: float) -> bool:
    """按秒前后跳（新 App 的 `cc.playback.seek {sec}`，2026-12-15）。播放器咬着当前段就让它跳（三路一起），
    否则（App 本地播的段）只动服务端状态。"""
    fid, st, _mode = STATE.current()
    pr = get_player().progress()
    if pr and pr[2] and pr[1] > 0 and (not fid or pr[3] == fid):
        return seek(seconds / pr[1])
    if pr and pr[2] and (not fid or pr[3] == fid):
        # 还在合成、总长未知：按「目前落盘了多少」算（同 `UnifiedPlayer.seek`）
        p = get_player()
        total = p._disk_size(p._track.path) / _BYTES_PER_SEC if p._track.path else 0  # noqa: SLF001
        if total > 0:
            return seek(seconds / total)
        return False
    if st != _ST_IDLE:
        return STATE.seek_by(seconds)
    return False


def stop() -> bool:
    """barge-in：用户开口了，三路一起闭嘴。「下一段先停住」也一并作废（人回来了）。
    服务端状态回到空闲（App 本地播的段由状态广播停掉）。"""
    clear_hold_next()
    ok = get_player().stop_playback()
    if STATE.end():
        ok = True
    return ok


def player_progress():
    """只看播放器（LiveKit 音轨开关用：播放器里有没有声音要出去）。"""
    return get_player().progress()


def progress():
    """(已播秒, 总秒, 是否在播, fid)。播放器咬着当前段（或服务端状态没有段）就是播放器的；
    App 本地播、播放器不经手的段按服务端状态的钟算（2026-12-15）。"""
    pr = get_player().progress()
    fid, st, _mode = STATE.current()
    if pr and (pr[2] or not fid or pr[3] == fid):
        return pr
    if fid:
        return (STATE.position(), STATE.dur or 0.0, st != _ST_IDLE, fid)
    return pr


def is_paused() -> bool:
    """跟 `progress()` 第三项**不是一回事**，见 `UnifiedPlayer.is_paused`。
    App 本地播的段停着（服务端状态 paused）也算。"""
    return get_player().is_paused or STATE.is_paused()
