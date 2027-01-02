"""重播缓存和播放进度：每段回复整段落盘（`_BUF_DIR`，48k / 立体声 / s16 裸 PCM），按文字缓存的合成结果
（`_TTS_CACHE_DIR`），两个目录的定时清理，以及飞书进度条读的 `_progress`。

`_BUF_DIR` 会被测试改到临时目录，别的文件一律读 `replay_buf._BUF_DIR`，不要 `from import`。
"""

import logging
import os
import re
import threading
import time

log = logging.getLogger("closecrab.discord_voice_sidecar")

# ─── 语音 buffer 落盘 + 重播 ──────────────────────────────────────────────
# Chris 2026-06-01: 好不容易生成的音频别播完就丢, 整段存成一个文件; 点重播由统一播放器
# 从这个文件顺读 (48kHz/stereo/s16 raw PCM), 不重新调 Gemini, 也不丢音。fid 编码进飞书重播按钮。
_BUF_DIR = "/tmp/jarvis-tts-buf"
_TTS_CACHE_DIR = os.path.expanduser("~/.closecrab/tts-cache")
_FID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")  # 防路径穿越: 只许字母数字下划线连字符
_PCM_BYTES_PER_SEC = 48000 * 2 * 2  # 48kHz * stereo * s16

# 当前播放进度 (供飞书进度条 patch 卡片读)。played/total 单位 = 字节(48k/stereo/s16)。
# total<=0 表示还在生成(直播首播时总长未知); active=False 表示已播完/没在播。
_progress_lock = threading.Lock()
_progress = {"fid": "", "played": 0, "total": 0, "active": False}


def _set_progress(fid=None, *, played=None, total=None, active=None):
    with _progress_lock:
        if fid is not None:
            _progress["fid"] = fid
        if played is not None:
            _progress["played"] = played
        if total is not None:
            _progress["total"] = total
        if active is not None:
            _progress["active"] = active


def get_playback_progress():
    """返回 (elapsed_s, total_s, active, fid) 或 None。

    total_s<=0 表示总长未知(直播首播还在生成)。供飞书 _register_voice_card 读。
    """
    with _progress_lock:
        if not _progress["fid"]:
            return None
        return (
            _progress["played"] / _PCM_BYTES_PER_SEC,
            _progress["total"] / _PCM_BYTES_PER_SEC,
            _progress["active"],
            _progress["fid"],
        )


def _cache_key_for_batch(text: str, voice: str) -> str:
    """缓存键必须带上**模型和风格**。

    ⛔ 2026-12-04：原来的键只有「音色＋文本」。默认模型从 3.1 preview 换成 3.8 之后，
    ≤30 字的短句（工具进度提示、开场白）照旧命中 3.1 时代的缓存 —— 同一条回复里
    开头一句是旧模型的声音、后面是新模型的声音，听起来像换了个人。切换后 jarvis
    几小时内命中旧缓存上百次。换模型 / 换 TTS_STYLE 都必须让旧缓存自然失效。
    """
    import hashlib
    from ..speech.gemini_tts import tts_model, tts_style
    model = tts_model()
    return hashlib.sha256(
        f"48s2|{model}|{tts_style()}|{voice.lower()}|{text}".encode()).hexdigest()


_CACHE_MAX_CHARS = 30


def _cache_get_pcm(text: str, voice: str) -> bytes | None:
    """读缓存: 48kHz stereo s16le PCM raw 文件。超过 30 字跳过 (长文本不会重复)。

    命中时**把 mtime 打到当下**，让它变成「最后一次被用到」的时间戳，
    给下面的 GC 当判据。

    为什么不用现成的 atime: 这台机器是 `relatime`, 理论上够用, 但 2026-09-14
    实测 **7180 个文件的 atime 全都落在 7 天内**（mtime 却横跨三个月）——
    有东西整目录扫读过一遍, atime 被污染成一片, 完全分不出谁常用。
    ⇒ **自己写的时间戳才可信**, 别依赖文件系统顺带维护的那个。
    """
    if len(text) > _CACHE_MAX_CHARS:
        return None
    key = _cache_key_for_batch(text, voice)
    path = os.path.join(_TTS_CACHE_DIR, f"{key}.pcm")
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception:
        log.debug("读 TTS 缓存失败，当未命中重新合成", exc_info=True)
        return None
    try:
        os.utime(path)          # 续命。失败不影响播放, 最多下轮 GC 早删一次
    except OSError:
        pass
    return data


def _cache_save_pcm(text: str, voice: str, pcm: bytes):
    """存缓存: 48kHz stereo s16le PCM raw 文件。超过 30 字跳过。"""
    if not pcm or len(text) > _CACHE_MAX_CHARS:
        return
    key = _cache_key_for_batch(text, voice)
    path = os.path.join(_TTS_CACHE_DIR, f"{key}.pcm")
    os.makedirs(_TTS_CACHE_DIR, exist_ok=True)
    try:
        with open(path, "wb") as f:
            f.write(pcm)
    except Exception:
        log.debug("写 TTS 缓存失败，下次重新合成", exc_info=True)


def _buf_path(fid: str) -> str:
    """fid → buffer 文件绝对路径。fid 不合法返回空串 (防路径穿越)。"""
    if not fid or not _FID_RE.match(fid):
        return ""
    return os.path.join(_BUF_DIR, f"{fid}.pcm")


_BUF_RETENTION_SEC = 7 * 86400   # 重播缓存保留 7 天
_BUF_GC_MIN_INTERVAL = 3600      # 最多每小时扫一次目录
_last_buf_gc = [0.0]


def _maybe_gc_buf_dir() -> None:
    """按需清掉过期的重播缓存 (每小时最多扫一次, 落盘时顺带触发)。

    这个目录**原先完全没有清理**: 2026-08-10 查的时候攒了 2359 个文件 / 46GB,
    最老的是一个月前的 —— 未压缩 48k/stereo/s16 PCM, 一分钟音频约 11MB,
    按当时的用量每天涨 1.5GB 左右。

    保留 7 天的依据: 重播按钮只在语音卡片上, 实际会被点的是刚发出的那条;
    缓存不在时重播会返回 False, 不会崩。
    """
    now = time.time()
    if now - _last_buf_gc[0] < _BUF_GC_MIN_INTERVAL:
        return
    _last_buf_gc[0] = now

    cutoff = now - _BUF_RETENTION_SEC
    removed = freed = 0
    try:
        with os.scandir(_BUF_DIR) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_mtime >= cutoff:
                        continue
                    os.unlink(entry.path)
                    removed += 1
                    freed += st.st_size
                except OSError:
                    continue          # 正在被别的进程写/已消失, 跳过就好
    except OSError:
        return                        # 目录还不存在: 下次落盘会建
    if removed:
        log.info("TTS 重播缓存 GC: 删除 %d 个文件, 释放 %.2f GB",
                 removed, freed / 1024 ** 3)


_TTS_CACHE_RETENTION_SEC = 30 * 86400   # 合成缓存保留 30 天（按最后一次命中算）
_last_tts_cache_gc = [0.0]


def _maybe_gc_tts_cache() -> None:
    """清掉长期没被命中的 TTS 合成缓存（每小时最多扫一次）。

    跟上面那个重播缓存是**两个目录、两套语义**，别看混：
    重播缓存存的是「某条回复的完整音频」，一次性的，7 天就够；
    这里存的是「某句 ≤30 字短语的合成结果」，**存一次能用一辈子**
    （工具提示那一套就全靠它，实测一天命中 32 次、零 API 调用）。
    所以保留期长得多，30 天没被用到才算真的没人要了。

    ⚠️ **判据是 mtime，而 mtime 由 `_cache_get_pcm` 命中时刷新**，
    不是文件创建时间也不是 atime（atime 为什么不能用见那边的注释）。
    第一次跑 GC 时老条目的 mtime 还是创建时间，会误删一批仍在用的 ——
    可以接受：缓存是可再生的，被删的下次命中时重新合成一遍，
    之后就带上正确的时间戳了。

    这个目录**原先完全没有清理**：2026-09-14 查的时候 7180 个文件 / 3.82 GB，
    最老的到 6 月 12 日。只涨不退，因为每换一句新短语就多一个永久文件。
    """
    now = time.time()
    if now - _last_tts_cache_gc[0] < _BUF_GC_MIN_INTERVAL:
        return
    _last_tts_cache_gc[0] = now

    cutoff = now - _TTS_CACHE_RETENTION_SEC
    removed = freed = 0
    try:
        with os.scandir(_TTS_CACHE_DIR) as it:
            for entry in it:
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_mtime >= cutoff:
                        continue
                    os.unlink(entry.path)
                    removed += 1
                    freed += st.st_size
                except OSError:
                    continue
    except OSError:
        return
    if removed:
        log.info("TTS 合成缓存 GC: 删除 %d 个文件, 释放 %.2f GB",
                 removed, freed / 1024 ** 3)


def _read_buf(fid: str) -> bytes:
    p = _buf_path(fid)
    if not p:
        return b""
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _write_buf_file(fid: str, pcm: bytes) -> None:
    """把一段完整 PCM 写成 `_buf_path(fid)`（跟播放器落盘的同一个格式），失败只记一笔。"""
    if not fid or not pcm or not _FID_RE.match(fid):
        return
    try:
        os.makedirs(_BUF_DIR, exist_ok=True)
        tmp = _buf_path(fid) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(pcm)
        os.replace(tmp, _buf_path(fid))
    except Exception:
        log.warning("回复音频落盘失败 fid=%s", fid, exc_info=True)
        return
    try:
        from ..app import history_audio as app_audio
        app_audio.clear_unsynthesized(fid)      # 有完整音频了：不再是「没合成出来」
    except Exception:
        log.debug("清没合成的记录失败 fid=%s", fid, exc_info=True)
