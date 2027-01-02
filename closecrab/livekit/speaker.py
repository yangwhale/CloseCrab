"""往房间里出声：TTS 线程写进来的 PCM 攒成 20ms 一帧喂给本地音轨，没在说话时把音轨静音。

`write_threadsafe` / `clear` 从任意线程调；`_pump` / `_gate` 跑在连接线程的事件循环里，由 `room._session` 驱动。
"""

from __future__ import annotations

import asyncio
import audioop
import logging
from typing import Callable

from . import state

log = logging.getLogger("closecrab.voice.livekit_out")

# 进来的是 Discord 那条链路的通用格式：48kHz 立体声 s16。
# LiveKit 这边发单声道 —— 房间里放的是 bot 的人声，立体声没有信息量，
# 白占一倍带宽。
_IN_RATE = 48000
_OUT_RATE = 48000
_OUT_CHANNELS = 1
_FRAME_MS = 20
_FRAME_BYTES = _OUT_RATE * _OUT_CHANNELS * 2 * _FRAME_MS // 1000  # 1920


# ── 写入（从别的线程调） ───────────────────────────────────────────────

def write_threadsafe(stereo_pcm48: bytes) -> None:
    """从 TTS 线程喂一段 48k 立体声 PCM 进来。

    没连上就**静默丢弃** —— 这一路是旁路，它没开不该影响别的出口，更不该
    往上抛异常把整条 TTS 打断。
    """
    if not state._connected or state._loop is None or state._loop.is_closed():
        return
    try:
        mono = audioop.tomono(stereo_pcm48, 2, 0.5, 0.5)
    except Exception:
        log.exception("立体声转单声道失败，丢弃这一段")
        return
    try:
        state._loop.call_soon_threadsafe(_enqueue, mono)
    except RuntimeError:
        pass  # loop 正在关，丢掉就行


def _enqueue(mono: bytes) -> None:
    state._pending.extend(mono)
    if state._has_data is not None and not state._has_data.is_set():
        state._has_data.set()


def clear() -> None:
    """丢掉还没播出去的音频。

    三个地方会调：barge-in（用户开口了）、重播（从头讲，旧的那段作废）、
    拖动进度条。共同点是**队列里那些话已经不作数了**，再播出来就是自说自话。

    （2027-01-02 前这里还要连数字人那条字节流一起清、并换一条新流 —— 一整段踩坑记录随数字人归档，
    在 tag `archive/avatar-20270102` 的这个函数里。）
    """
    if state._loop is None or state._loop.is_closed():
        return
    def _do():
        state._pending.clear()
        if state._source is not None:
            try:
                state._source.clear_queue()
            except Exception:
                log.debug("clear_queue 失败", exc_info=True)
    try:
        state._loop.call_soon_threadsafe(_do)
    except RuntimeError:
        pass


# 打开之后先垫多少静音再放真声音。**给客户端的抖动缓冲一点时间攒起来** ——
# 不垫的话，刚恢复转发的头几个包可能落在对端还没准备好的窗口里，第一个字被削。
_WARMUP_MS = 200


#: 「播放器还在播吗」的探针（第 9 批 9c）。由播放器的主人 `playback.output.get_player()` 建播放器时挂上：
#: 音频只能经播放器的 sink 写进这里，所以这里一旦有数据，探针必然已经挂上。没挂就按不在播处理。
_playing_probe: Callable[[], bool] | None = None


def set_playing_probe(fn: Callable[[], bool] | None) -> None:
    """【任意线程，启动时调一次】挂上 / 摘掉「播放器还在播吗」的探针。None ＝ 摘掉。"""
    global _playing_probe
    _playing_probe = fn


def _still_playing() -> bool:
    """播放器是不是还在播当前这一段（在播 ＝ 有段在、没 IDLE、没暂停）。

    暂停算「不在播」—— 暂停时就该静音：不发包，客户端也才知道真停了。
    问不到就当不在播：宁可偶尔多关一次（下次开口会重新打开），
    也别因为一个异常让轨一直开着白发包。探针没挂（播放器还没建）也按不在播。

    判什么由探针决定（`playback.output.player_sounding`）；这里不认识播放器（第 9 批 9c，
    以前 lazy import `playback.output`，livekit 反向依赖了 playback，docs/architecture.md R10）。
    """
    probe = _playing_probe
    if probe is None:
        return False
    try:
        return bool(probe())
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
    """
    trk = state._track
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
    assert state._has_data is not None
    while not state._stopping and not dead.is_set():
        if len(state._pending) < _FRAME_BYTES:
            state._has_data.clear()
            try:
                await asyncio.wait_for(state._has_data.wait(), timeout=1.0)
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
                # （上面说的「流」是数字人那条字节流，2027-01-02 随数字人归档；本地音轨没有流要关。）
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
        chunk = bytes(state._pending[:_FRAME_BYTES])
        del state._pending[:_FRAME_BYTES]
        # 直接发自己的音轨（2027-01-02 前挂了数字人会改道给它）。
        out = state._source
        if out is None:
            continue
        if _gate(True, "有音频要播"):
            # 刚打开：先垫一小段静音，让对端缓冲攒起来再放真声音，不削第一个字。
            silence = bytes(_FRAME_BYTES)
            for _ in range(_WARMUP_MS // _FRAME_MS):
                await state._source.capture_frame(
                    rtc.AudioFrame(silence, _OUT_RATE, _OUT_CHANNELS, _FRAME_BYTES // 2)
                )
        try:
            await out.capture_frame(
                rtc.AudioFrame(chunk, _OUT_RATE, _OUT_CHANNELS, _FRAME_BYTES // 2)
            )
        except Exception:
            log.exception("capture_frame 失败，停止本轮推流")
            return
