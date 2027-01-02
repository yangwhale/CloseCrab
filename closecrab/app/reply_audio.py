"""每段回复的完整音频推给 App 本地缓存（字节流 `cc.reply-audio`，无损 ALAC m4a）。

两条入口：落盘 PCM 写完后的 `publish_reply_audio`，和合成流水线每合成完一段就提前推的 `publish_reply_audio_pcm`。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import tempfile

from ..livekit import state
from ..livekit.identity import app_identities

log = logging.getLogger("closecrab.voice.livekit_out")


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

# 只发给 app 用户（`is_app_identity` 那条 identity 规则）：语音助手 agent、别的 bot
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


def _reply_audio_attributes(fid: str, duration: float) -> dict[str, str]:
    # attributes 只能是 str→str。fid 跟 `lk.segment_id = "ccr-{fid}"` 去掉前缀那个一致。
    return {"fid": fid, "duration": f"{duration:.2f}"}


async def _send_reply_audio(fid: str, pcm_path: str) -> bool:
    """【livekit loop 内】编码 + 用字节流发给房间里的 app。成功返回 True。"""
    room = state._room
    if room is None or not state._connected:
        return False
    dests = app_identities(room)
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
    room = state._room                     # 编码期间可能重连过，取最新的
    if room is None or not state._connected:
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
    if not state._connected or state._loop is None or state._loop.is_closed():
        return

    def _spawn() -> None:
        if state._room is None or state._loop is None:
            return
        task = state._loop.create_task(_send_reply_audio(fid, pcm_path))
        _reply_audio_tasks.add(task)
        task.add_done_callback(_reply_audio_tasks.discard)

    try:
        state._loop.call_soon_threadsafe(_spawn)
    except RuntimeError:
        log.debug("livekit loop 已关，回复音频不发 fid=%s", fid)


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
    room = state._room
    if room is None or not state._connected:
        log.info("回复音频没推 App fid=%s（%s）：LiveKit 没连上", fid, what)
        return False
    if not app_identities(room):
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
    room = state._room
    if room is None or not state._connected:
        return False
    dests = app_identities(room)          # 编码期间可能有人进出，取最新的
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
    if not state._connected or state._loop is None or state._loop.is_closed():
        log.info("回复音频没推 App fid=%s（%s）：LiveKit 没连上", fid, what)
        return False

    def _spawn() -> None:
        if state._room is None or state._loop is None:
            return
        task = state._loop.create_task(_send_reply_audio_pcm(fid, pcm, seq, what))
        _reply_audio_tasks.add(task)
        task.add_done_callback(_reply_audio_tasks.discard)

    try:
        state._loop.call_soon_threadsafe(_spawn)
        return True
    except RuntimeError:
        return False
