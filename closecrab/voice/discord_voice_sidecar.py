"""语音线程：TTS 分批与合成、回复合成流水线、说话队列、重播 / 暂停 / 跳过、播放进度和重播缓存。

**文件名是历史遗留**：它原来是「Discord 语音 sidecar」，前半是所有出口共用的播报链路，后半是
Discord 语音频道（py-cord 连接、DAVE/MLS、收音 STT……）。Discord 语音 2027-01-02 归档
（分支 `archive/discord-voice`，见 docs/ARCHIVED.md），后半整个删掉，留下的全是 LiveKit / App
出声要用的共用部分。拆文件、改名是 docs/architecture.md 第 8 批的事（3.3.5），这次只删不搬；
logger 名 `closecrab.discord_voice_sidecar` 也照旧（日志脚本按它 grep）。

对外入口：`stream_speak_text`（播一段）、`start_voice_loop`（开机起线程）、`interrupt_playback` /
`barge_in`（打断）、`request_replay` / `request_skip` / `user_returned`（播放控制）、
`wait_voice_idle` / `hint_allowed`（给 BotCore 问状态）、`set_feishu_bridge`（主通道登记飞书语音卡片用的入口）。
"""

import asyncio
import audioop  # 3.12 可用 (3.13 PEP 594 移除, 届时换 numpy/scipy 重采样)
from dataclasses import dataclass
import logging
import os
import re
import threading
import time

from ..playback import playstate  # noqa: E402  服务端播放状态（所有设备跟它走，2026-12-15）
from ..playback import tts_pipeline  # noqa: E402  合成函数往流水线报进展 / 切批 / 断点（beat / plan / piece_done）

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


def config_for_text(config, text: str, model: str):
    """转发到 gemini_tts.config_for_text（懒导入，跟本模块其它 gemini_tts 用法一致）。"""
    from ..speech.gemini_tts import config_for_text as _cft
    return _cft(config, text, model)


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

# 模块级状态：给飞书线程跨线程调用 speak_text() 用。
#
#   _sidecar_loop   **语音线程的事件循环**（说话队列、TTS、分批、喂播放器都跑在它上面）。
#                   由 start_voice_loop() 起。判「语音线程活着没」看它（或者调 is_voice_loop_running()）。
#                   名字里的 sidecar 是历史遗留，第 8 批改名 `_voice_loop`。
_sidecar_loop: "asyncio.AbstractEventLoop | None" = None
_sidecar_thread = None  # 语音线程（跑 _sidecar_loop）
# TTS 播报队列: hint/opener/最终回复 统一入队, 单 consumer 串行播放。
# reply 入队时清洗队列中所有 pending hint (结论到了中间过程不用再念)。
@dataclass
class _SpeakItem:
    text: str
    fid: str = ""
    is_reply: bool = False  # True = 最终回复 (fid 非空), False = hint/opener
    enqueue_time: float = 0.0  # monotonic 入队时间，测排队延迟
    backend: str = ""  # 指定 TTS 后端 (gemini/cloud_tts；老的 qwen3 当 gemini)，空=用默认
    # 2026-12-14：正式回复一入队就交给合成流水线（`tts_pipeline`），这里挂着它的合成任务。
    # 轮到它播时直接读任务里的块：还在合成就边读边播（首字延迟不变），合成完了就一口气喂。
    job: object = None
    # 2026-12-15：重播某一段（任何设备点的）＝ 服务端播放状态换成这段。排在队列最前面，轮到时 `_play_replay`。
    replay: bool = False
    # 2026-12-22：继续一段「搁置」的段 ＝ 重播，但从停的位置（秒）开始。
    start_pos: float = 0.0

_speak_queue: "asyncio.Queue[_SpeakItem] | None" = None
_speak_consumer_task: "asyncio.Task | None" = None
# ⭐⭐⭐ 2026-09-16 现场原话：「工具调用说的话是为了填补空白的，它是 low
#   priority 的。如果有正式的输出正在播放，那些工具调用的话就不用出声。」
#   ⛔ 老逻辑只在**新 reply 入队那一刻**清洗队列里的 hint；至于「reply 正在播、
#     这时候来了条新 hint」—— 它照样排在后面，reply 一播完就冒出来。
#   ⭐ 判据：**低优先级的填空话，只在真的没人说话时才有价值。**
#     正式输出在播 / 在排队，它就该**直接不生成**，而不是排队等着。
_reply_in_flight: bool = False


# ─── 主通道桥 ──────────────────────────────────────────────────────────────
# 主通道（host）启动时调 set_feishu_bridge() 把自己 + loop + 主人 open_id / chat_id 注册进来，
# 播正式回复时拿它发飞书语音进度卡（`_notify_feishu_voice_card`）。
# （2027-01-02 前它还给 Discord 语音的全双工 AgentSession 当「大脑」入口，随 Discord 语音归档。）
_feishu_ref = None          # HostChannel（主通道，原名 FeishuChannel）实例
_feishu_loop = None         # 飞书 event loop (CloseCrabLLM 跨 loop 调 worker 用)
_feishu_open_id = ""        # Chris 的飞书 open_id
_feishu_chat_id = ""        # Chris 的飞书 p2p chat_id (oc_ 开头, 发卡片/语音用)


def set_feishu_bridge(feishu_channel, feishu_loop, open_id: str, chat_id: str = "") -> None:
    """【飞书线程调用】注册主通道入口（发飞书语音进度卡用）。

    幂等: 飞书 start() / on_ready 后调一次即可。open_id 为空时不覆盖已有值。
    """
    global _feishu_ref, _feishu_loop, _feishu_open_id, _feishu_chat_id
    _feishu_ref = feishu_channel
    _feishu_loop = feishu_loop
    if open_id:
        _feishu_open_id = open_id
    if chat_id:
        _feishu_chat_id = chat_id
    log.info("飞书大脑桥已注册 (open_id=%s… chat_id=%s…)",
             open_id[:8] if open_id else "?", chat_id[:8] if chat_id else "?")
# ─── 流式直生路径 (替代文件式 speak_text, 低延迟) ──────────────────────────
# 不调 tts-generate.py skill / 不落盘 ogg / 不用 ffmpeg。直接学 livekit 那套
# 流式调 Gemini TTS (gemini_tts.py 同 model/voice/config), 边收 24kHz PCM 边
# resample 到 Discord 要的 48kHz stereo, 边推给一个流式 AudioSource。首帧延迟
# = Gemini 首个 chunk 到达 (~0.9s), 而非"等整段生成完"。


# —— 分批合成参数 (借鉴 livekit_io._batching_tts_loop, 因 jarvis 这台无
#    livekit/blingfire 依赖, 故移植算法而非字面 import) ——
#  实测 (probe): Gemini 流式 TTS 不是真 token 级流式, 它先啃完整段输入才出第一个
#  音, 首字时间 ∝ 输入长度: 9c→2.6s · 39c→3.8s · 77c→6s · ≥150c→7.8s(封顶)。
#  所以唯一压首字的杠杆 = 第一批只放少量字。又: 单次 ~500c 会吞结尾(568c 实测截断,
#  458c OK), 且单流偶发 server gRPC drop 会丢整段。分批同时解决三件事:
#    1) 第一批小 → 首字 ~3-4s (砍半);
#    2) 后续批 ≤ _MAX_BATCH_CHARS → 不触发吞尾;
#    3) 偶发 drop 只丢一批(≤200c≈36s)且断在句子边界 → 可廉价重合成(留后续)。
#  连续性: 生成速率 ~2.7x 实时, 第一批后 cushion 滚雪球, 批间 firstbyte 接缝被
#  前一批累积的 buffer 盖住; 欠载时播放器按出口策略补帧不会断流。
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？!?；;…])\s*|\n+")  # 句末标点切句(标点留句尾), 不切逗号保 prosody
_SOLO_UNTIL_CHARS = 30    # 开头逐句单播, 累计播够这么多字之前每句独立成批(首字最快)
_MAX_BATCH_CHARS = 300    # 硬上限: 再大只是徒增吞尾概率, 换不到连续性
_MIN_BATCH_CHARS = 40     # 硬下限: 每批都有 ~0.6s 固定开销, 切太碎总时间反而更长
# ⛔ 2026-12-16「音频已过期」那几次的根因：**一批里能念出来的字太少，Gemini TTS 回 0 字节**。
#   回复以「[thinking] 能起。」开头，逐句单播把它单独切成首批（14 字，能念的只有 3 个字），
#   Gemini 连回 0 字节 —— 而且**同一段文本重试永远是 0 字节**：11-20〜12-16 四份日志里
#   首次就回 0 字节的批 132 个，靠原样重试救回来的 **0 个**。实测（12-16，gemini-3.1-flash-tts-preview）：
#   「[thinking] 能起。」三次全空、去掉标签的「能起。」三次都有声、并上下一句也都有声；
#   「[thinking] 好，以后都按这个口径」（10 个字）空，12 个字起有声。按批长统计（含标签）：
#   ≤10 字 18% 回 0 字节、11–13 字 12.5%、14–15 字 3.7%，16 字以上 ≤2.4%、41 字以上 ≤0.2%。
#   ⇒ 单播的那几批「能念出来的字」不到 `_MIN_SOLO_SPEAKABLE` 就并上下一句（标签、标点、空白不算字）。
#   首字不会因此变慢：12-04 起（3.1 preview）首批 TTFB 跟字数无关，14–20 字中位 660ms、61–100 字也是 663ms。
_MIN_SOLO_SPEAKABLE = 12
_NON_SPEAKABLE_RE = re.compile(r"\[[A-Za-z][A-Za-z _-]*\]|[\W_]")


def _speakable_len(s: str) -> int:
    """一段文字里**能念出来的**字数：去掉情绪标签（`[thinking]`）、标点、空白之后还剩几个字符。"""
    return len(_NON_SPEAKABLE_RE.sub("", s or ""))
# ⚠️ 上限这里原来写「远低于 ~500c 吞尾阈值」—— 那条假设 2026-09-15 被证伪:
#   实测 **260c 的批照样被截断**(只出 37.4s 就 finish=OTHER)。所以吞尾不是一条
#   固定的字数线，压低 _MAX_BATCH_CHARS 只能降低概率、换来更多接缝，堵不死。
#   正解是**出事了再劈**: 见 _generate_batch_pcm 里的 depth / _split_batch_text。

# —— 生成耗时 / 音频时长的经验模型 ——
#
# 两条都是**一次线性拟合**，数据来自 2026-09-17 04:35 那条 827c 播报的日志
# （每批都打了 `TTS API 完成: 总耗时` 和 `→ Xs音频`）：
#
#   字数   生成耗时    产出音频
#    27     1780ms      3.5s
#    27     1945ms      3.6s
#    45     3108ms      8.8s
#   299    13689ms     53.6s
#   290    13527ms      —
#   119     6331ms      —
#
# 生成耗时：取 (27,1780) 和 (299,13689) 两点定直线 →
#   斜率 (13689-1780)/(299-27) = 43.8 ms/字，截距 1780-27×43.8 ≈ 600ms
#   回代校验：290 字 → 600+290×43.8 = 13302ms（实测 13527，差 1.7%）
#            119 字 → 600+119×43.8 = 5812ms（实测 6331，差 8%，偏保守）
#   ⇒ 取 **0.6s 固定开销 + 0.050 s/字**（斜率往上取整，宁可高估）
#
# 音频时长：299→53.6 得 0.179 s/字，45→8.8 得 0.196，27→3.5 得 0.130。
#   短批偏低是因为情绪标签占字数但不发音。
#   ⇒ 取 **0.15 s/字**（往低取，宁可低估 cushion）
#
# 两条合起来：稳态生成速度约 0.15/0.050 = **3 倍实时**。
_GEN_FIXED_S = 0.6        # 每批固定开销（TTFB ＋ 建流）
_GEN_PER_CHAR_S = 0.050   # 每字生成耗时
_AUDIO_PER_CHAR_S = 0.15  # 每字产出音频（保守低估）
_LEAD_SAFETY = 0.75       # 只敢用 cushion 的这个比例，留余量给抖动


def _plan_tts_batches(cleaned: str):
    """切句 → 按**播放余量**自适应打包。

    ## 为什么不是固定的 30 / 90 / 300 三档

    旧版是三档固定上限，2026-09-17 出事：827c 的播报被切成
    27 / 27 / 45 / **299** / 290 / 119，第四批一步从 45 跳到 299。

    对着日志算一遍就看出来了 —— 记 lead = 已生成但还没播的音频秒数：

        批1  27c  生成 1.78s  产出 3.5s   → lead 3.5
        批2  27c  生成 1.95s  产出 3.6s   → lead 3.5-1.95+3.6  = 5.2
        批3  45c  生成 3.11s  产出 8.8s   → lead 5.2-3.11+8.8  = 10.9
        批4 299c  生成 13.7s              → **13.7 > 10.9，欠载 ~3 秒**

    也就是说：**这一批能有多大，取决于上一批给你攒了多少余量**，
    跟它是第几批没关系。固定档位的问题是它假装知道余量，其实不知道 ——
    句子长短一变，同样的档位就可能踩空。

    所以改成每一批现算：

        这批预算 = lead × 安全系数 − 固定开销
        这批字数 = 预算 ÷ 每字生成耗时        （再夹在 [40, 300] 之间）

    lead 会滚雪球（生成 3 倍于实时），所以实际形态是
    27 → 45 → 100 → 245 → 300 → 300…，**平滑爬到上限而不是一步跳过去**。

    ## 第一批仍然单独处理

    lead 一开始是 0，算出来会撞下限。但首批要的是**首字最快**，
    不是「凑够 40 字」—— 所以开头照旧逐句单播，累计够 `_SOLO_UNTIL_CHARS`
    才进入自适应阶段。这条是 Chris 2026-06-01 定的，没变。

    ⚠️ **一批太大的代价不是「慢一点」，是播放直接卡住。** 播放器欠载时
    只能发静音帧干等，用户听到的是「说了两句就没声了」；如果他这时按了
    重播（进度条那会儿显示得像已播完），还会踩到 `player.replay()` 把
    直播段冻结成定长的坑 —— 那才是后面整段彻底丢掉的原因。
    """
    sents = [s for s in _SENT_SPLIT_RE.split(cleaned) if s and s.strip()]
    if not sents:
        return [cleaned] if cleaned.strip() else []

    batches: list[str] = []
    lead = 0.0          # 已生成但还没播出去的音频秒数
    i = 0

    def _account(n_chars: int) -> None:
        """记一批的账：生成它花掉 lead，产出的音频又补回 lead。"""
        nonlocal lead
        gen = _GEN_FIXED_S + n_chars * _GEN_PER_CHAR_S
        audio = n_chars * _AUDIO_PER_CHAR_S
        # 第一批之前还没开始播，不消耗 lead —— 播放是它到了才起步的。
        lead = max(0.0, lead - (gen if batches else 0.0)) + audio

    # 阶段1: 逐句单播, 直到累计字数够 cushion（首字最快）。
    # 能念的字不到 _MIN_SOLO_SPEAKABLE 的句子并上下一句再成批（太短 Gemini 回 0 字节，12-16）。
    acc = 0
    solo: list[str] = []
    while i < len(sents) and acc < _SOLO_UNTIL_CHARS:
        solo.append(sents[i])
        i += 1
        if i < len(sents) and _speakable_len("".join(solo)) < _MIN_SOLO_SPEAKABLE:
            continue
        piece = "".join(solo)
        solo = []
        batches.append(piece)
        acc += len(piece)
        _account(len(piece))

    # 阶段2: 按 lead 自适应
    cur: list[str] = []
    cur_n = 0
    cap = _batch_cap_for_lead(lead)
    for s in sents[i:]:
        # 空批永远接受当前句，哪怕它自己就超了 cap —— 不然长句会死循环。
        if cur and cur_n + len(s) > cap:
            batches.append("".join(cur))
            _account(cur_n)
            cap = _batch_cap_for_lead(lead)
            cur, cur_n = [s], len(s)
        else:
            cur.append(s)
            cur_n += len(s)
    if cur:
        batches.append("".join(cur))
    # 最后一批太短（「好的。」/ 一个落单的「）」）同样会回 0 字节：并进前一批。
    if len(batches) >= 2 and _speakable_len(batches[-1]) < _MIN_SOLO_SPEAKABLE:
        tail = batches.pop()
        batches[-1] += tail
    return batches


def _batch_cap_for_lead(lead_s: float) -> int:
    """当前有 `lead_s` 秒余量时，下一批最多放多少字。

    预算 = 余量 × 安全系数 − 固定开销，再换算成字数并夹进 [下限, 上限]。
    夹下限是因为每批都有 ~0.6s 固定开销：切得太碎，总生成时间反而更长，
    接缝也更多。宁可在最开头欠载一点点（那时 buffer 本来就薄），
    也不要切出一串 10 字的碎批。
    """
    budget = lead_s * _LEAD_SAFETY - _GEN_FIXED_S
    cap = int(budget / _GEN_PER_CHAR_S) if budget > 0 else 0
    return max(_MIN_BATCH_CHARS, min(_MAX_BATCH_CHARS, cap))


_MAX_SPLIT_DEPTH = 3   # 劈开重合成的最大层数: 300c → 150 → 75 → 38, 再劈没意义

#: 一批 Gemini 回 0 字节、而且能念的字不超过这么多：不原样重试（原样重试从来没救回来过，见
#: `_MIN_SOLO_SPEAKABLE` 那段），`_generate_batch_pcm` 回 `_EMPTY_MERGE`，由 `_gemini_tts_stream`
#: 并到下一批重合成。长批回 0 字节极少（41 字以上 ≤0.2%），并进去会撑大下一批，不并。
_MERGE_ON_EMPTY_MAX_SPEAKABLE = 40
#: `_generate_batch_pcm` 的 finish 标记：这批 0 字节、要并到下一批（调用方没给下一批时不会回这个）。
_EMPTY_MERGE = "empty-merge"
#: `_generate_batch_pcm` 的 finish 标记：Gemini 合成不出来，用 Cloud TTS 兜底念的。
_FALLBACK_FINISH = "cloud-tts-fallback"


def _strip_emotion_tags(text: str) -> str:
    """去掉情绪标签（`[thinking]` 等）。0 字节时换一种输入再试用：实测「[thinking] 能起。」回 0 字节、
    「能起。」有声（12-16）。"""
    return _EMOTION_TAG_RE.sub("", text or "").strip()


def _is_truncated_finish(fin) -> bool:
    """finish_reason 表示「模型中途放弃」而不是「正常说完」。"""
    s = str(fin or "")
    if not s or s in (_FALLBACK_FINISH, "cache", "STOP", _EMPTY_MERGE):
        return False
    return not s.upper().endswith("STOP")


def _split_batch_text(batch: str):
    """把一批文本在**句子边界**上劈成字数尽量均等的两半; 劈不动返回 None。

    只在检测到截断时才调。劈开的动机见 _generate_batch_pcm 里那段注释:
    同一段文本重试 N 次会在**同一个地方**放弃(实测 37.4→31.8→22.3s 越试越短),
    重试是错的药; 把它变成两段更短的文本才真正改变了输入。"""
    sents = [s for s in _SENT_SPLIT_RE.split(batch) if s and s.strip()]
    if len(sents) < 2:
        return None
    total = sum(len(s) for s in sents)
    # 取**离一半最近**的那个句子边界，不是「越过一半就切」——
    # 后者遇到长句会切出 220c + 40c 这种，等于没劈。
    acc, cut, best = 0, 1, None
    for i, s in enumerate(sents[:-1]):     # 至少给右半留一句
        acc += len(s)
        gap = abs(acc - total / 2)
        if best is None or gap < best:
            best, cut = gap, i + 1
    left, right = "".join(sents[:cut]), "".join(sents[cut:])
    if not left.strip() or not right.strip():
        return None
    return left, right


_tts_client_per_loop: dict = {}  # per-event-loop genai client (aiohttp session 绑定 loop)

async def _generate_batch_pcm(client, model, config, batch: str, voice: str,
                              idx: int, total: int, depth: int = 0,
                              merge_ok: bool = False) -> tuple[bytes, str]:
    """生成单个 batch 的完整 48kHz stereo PCM (含缓存检查 + retry + Cloud TTS 兜底)。

    Gemini 回 0 字节时**不原样重试**（同一段文本重试从来没救回来过，见 `_MIN_SOLO_SPEAKABLE`）：
    - `merge_ok`（后面还有下一批）而且这批短 → 立刻回 `(b"", _EMPTY_MERGE)`，调用方并到下一批重合成；
    - 否则去掉情绪标签再试一次（换了输入才有意义），还不行走 Cloud TTS 兜底。
    出异常（网络 / 限流）照旧原样重试。"""
    cached = _cache_get_pcm(batch, voice)
    if cached is not None:
        log.info("TTS 批 #%d/%d: cache hit (%dc → %.1fs)",
                 idx, total, len(batch), len(cached) / 4 / 48000)
        return cached, "cache"

    import time as _t_mod
    chunks_24k = []
    last_finish = None
    max_retries = 2
    req_text = batch          # 0 字节后换成去掉标签的版本再试
    for attempt in range(max_retries + 1):
        try:
            _t_api = _t_mod.monotonic()
            log.info("TTS API 调用 (prefetch): 批 #%d/%d, %dc, attempt %d",
                     idx, total, len(req_text), attempt + 1)
            tts_pipeline.beat(f"批 #{idx}/{total} {len(req_text)}c 调 API（第 {attempt + 1} 次, depth {depth}）")
            stream = await client.aio.models.generate_content_stream(
                model=model, contents=req_text,
                config=config_for_text(config, req_text, model),
            )
            _t_first_chunk = None
            async for chunk in stream:
                for cand in getattr(chunk, "candidates", None) or []:
                    fr = getattr(cand, "finish_reason", None)
                    if fr is not None:
                        last_finish = fr
                    content = getattr(cand, "content", None)
                    for part in getattr(content, "parts", None) or []:
                        inline = getattr(part, "inline_data", None)
                        if inline and inline.data:
                            if _t_first_chunk is None:
                                _t_first_chunk = _t_mod.monotonic()
                                log.info("TTS API 首帧 (prefetch): 批 #%d/%d, TTFB=%.0fms, %dc",
                                         idx, total, (_t_first_chunk - _t_api) * 1000, len(batch))
                            chunks_24k.append(bytes(inline.data))
                            # 预取批的音频要整批合成完才交出去（劈开时两半都完才交），这期间
                            # 「收到 API 数据」就是进展 —— 12-15 两次误判卡死都是因为看门狗只认交出去的音频。
                            tts_pipeline.beat()
            # ⛔⛔ 2026-09-15 定位到的老 bug：这里原来只判「有没有拿到字节」，
            #   拿到一点就 break。可 Gemini TTS 会**中途放弃**：
            #   返回 finish_reason=OTHER ＋ 一段**残缺**的音频，而不是报错。
            #   实测那条被截断的回复：批 #5 是 163c，正常该出 ~25s，
            #   实际只有 7.8s（三成一），finish=OTHER；批 #4 270c 出 28.3s（六成八）。
            #   ⭐ 而 finish=STOP 的批，长度全都对得上。
            #   → 判据改成「**拿到音频 且 finish 是 STOP**」才算成功。
            #   （只看字节数的那版，症状就是「最后一节没了」——&nbsp;而且不报错。）
            _fin = str(last_finish or "")
            _ok_finish = (not _fin) or _fin.upper().endswith("STOP")
            if chunks_24k and _ok_finish:
                log.info("TTS API 完成 (prefetch): 批 #%d/%d, 总耗时=%.0fms, %dc",
                         idx, total, (_t_mod.monotonic() - _t_api) * 1000, len(batch))
                break
            if chunks_24k and not _ok_finish:
                _got = sum(len(c) for c in chunks_24k) / 2 / 24000
                log.warning(
                    "TTS 批 #%d/%d **截断** (%dc → 只有 %.1fs, finish=%s, depth=%d)",
                    idx, total, len(batch), _got, last_finish, depth)
                # ⛔⛔ 2026-09-15 第二版：**重试是错的药**。
                #   第一版加了重试，实测 260c 那批三次全截断，而且一次比一次短：
                #   37.4s → 31.8s → 22.3s。同样的文本喂回去，它还是会在同一个
                #   地方放弃 —— 重试没有改变任何输入。
                #   真正有效的是**把这一批劈开**：在句子边界切成两段更短的文本，
                #   各自合成再首尾相接。切点在句末标点上，接缝听不出来。
                halves = (_split_batch_text(batch)
                          if depth < _MAX_SPLIT_DEPTH else None)
                if halves:
                    log.warning("TTS 批 #%d/%d 劈开重合成: %dc → %dc + %dc (depth %d→%d)",
                                idx, total, len(batch), len(halves[0]), len(halves[1]),
                                depth, depth + 1)
                    tts_pipeline.beat(f"批 #{idx}/{total} 截断后劈开重合成 {len(halves[0])}c + {len(halves[1])}c")
                    out, all_ok = b"", True
                    for half in halves:
                        pcm_h, fin_h = await _generate_batch_pcm(
                            client, model, config, half, voice, idx, total, depth + 1)
                        if not pcm_h or _is_truncated_finish(fin_h):
                            all_ok = False
                        out += pcm_h
                    if out:
                        if all_ok:
                            # 两半都完整 → 把拼好的整批也存一份，下次一发命中不用再劈
                            _cache_save_pcm(batch, voice, out)
                        log.info("TTS 批 #%d/%d 劈开后: %dc → %.1fs 音频 (%s)",
                                 idx, total, len(batch), len(out) / 4 / 48000,
                                 "完整" if all_ok else "仍有缺")
                        return out, ("STOP" if all_ok else "split-partial")
                    log.error("TTS 批 #%d/%d 劈开后两半都是空的", idx, total)
                # 劈不动了（单句 / 到达深度上限）→ 这时候才值得重试一次
                if attempt < max_retries:
                    chunks_24k = []          # ⛔ 残缺的整段丢掉，不要拼在下一次前面
                    last_finish = None
                    await asyncio.sleep(1 + attempt)
                    continue
                # 重试用尽：残缺的还是播出去（有总比没有强），但下面**不写缓存**
                log.error("TTS 批 #%d/%d 重试用尽仍截断，本批将缺一截", idx, total)
                break
            log.warning("TTS 批 #%d/%d Gemini 返回 0 字节 (%.0fms, finish=%s, %dc, 能念 %d 字)",
                        idx, total, (_t_mod.monotonic() - _t_api) * 1000,
                        last_finish, len(req_text), _speakable_len(req_text))
            if merge_ok and _speakable_len(batch) <= _MERGE_ON_EMPTY_MAX_SPEAKABLE:
                log.warning("TTS 批 #%d/%d 太短合成不出来，并到下一批重合成（不原样重试）", idx, total)
                tts_pipeline.beat(f"批 #{idx}/{total} 0 字节，并到下一批")
                return b"", _EMPTY_MERGE
            alt = _strip_emotion_tags(req_text)
            if alt and alt != req_text and attempt < max_retries:
                log.warning("TTS 批 #%d/%d 去掉情绪标签再试: %dc → %dc", idx, total, len(req_text), len(alt))
                req_text = alt
                last_finish = None
                continue
            break                     # 同一段文本原样重试没用：直接兜底
        except Exception as exc:
            if attempt < max_retries:
                log.warning("TTS 批 #%d/%d 失败(%.0fms, retry %d/%d): %s",
                            idx, total, (_t_mod.monotonic() - _t_api) * 1000,
                            attempt + 1, max_retries, exc)
                tts_pipeline.beat(f"批 #{idx}/{total} 出错重试")
                await asyncio.sleep(1 + attempt)
            else:
                log.error("TTS 批 #%d/%d Gemini 最终失败 (%.0fms), 兜底 Cloud TTS (%dc)",
                          idx, total, (_t_mod.monotonic() - _t_api) * 1000, len(batch))
    if not chunks_24k:
        fb = await _fallback_tts_pcm(batch, f"批 #{idx}/{total}")
        if fb:
            # 兜底的声音跟 Gemini 不一样：**不写缓存**，下次同一句还让 Gemini 先试。
            log.info("TTS 批 #%d/%d: %dc → %.1fs 音频 finish=%s",
                     idx, total, len(batch), len(fb) / 4 / 48000, _FALLBACK_FINISH)
            return fb, _FALLBACK_FINISH

    pcm_24k = b"".join(chunks_24k)
    if pcm_24k:
        pcm48, _ = audioop.ratecv(pcm_24k, 2, 1, 24000, 48000, None)
        stereo = audioop.tostereo(pcm48, 2, 1, 1)
        # ⛔⛔ 截断的音频**绝对不能进缓存** ——&nbsp;缓存键是 sha(文本+音色)，
        #   一旦把残缺版写进去，同一句话以后**每次都放那个残缺版**，
        #   而且永远不会再调 API 去纠正。这正是「这问题不是一天两天了」的原因：
        #   它不是偶发，是**偶发一次之后就被固化了**。
        _fin2 = str(last_finish or "")
        _truncated = _is_truncated_finish(_fin2)
        if _truncated:
            log.warning("TTS 批 #%d/%d 残缺 (finish=%s)，**不写缓存**", idx, total, last_finish)
        else:
            _cache_save_pcm(batch, voice, stereo)
        log.info("TTS 批 #%d/%d: %dc → %.1fs 音频 finish=%s",
                 idx, total, len(batch), len(stereo) / 4 / 48000, last_finish)
        return stereo, str(last_finish)
    log.info("TTS 批 #%d/%d: %dc → 0s 音频 finish=%s", idx, total, len(batch), last_finish)
    return b"", str(last_finish)


async def _gemini_tts_stream(text: str):
    """分批流式调 Gemini TTS, 逐 chunk yield 48kHz stereo s16 PCM bytes。

    内部完成 24kHz mono → 48kHz stereo 转换, caller 直接 write 不需转换。
    优化: PCM 缓存 (命中跳过 API) + 批次预取 (后台并行生成下一批)。
    """
    import time as _t_mod
    from google.genai import types as gt
    from ..speech.gemini_tts import _build_genai_client, _clean_text_for_tts, tts_model

    cleaned = _clean_text_for_tts(text)
    if not cleaned.strip():
        return
    model = tts_model()
    voice = tts_voice()
    loop_id = id(asyncio.get_running_loop())
    client = _tts_client_per_loop.get(loop_id)
    if client is None:
        client = _build_genai_client(None)
        _tts_client_per_loop[loop_id] = client
        log.info("TTS genai client 创建: loop=%x", loop_id)
        try:
            _warmup_config = gt.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=gt.SpeechConfig(
                    voice_config=gt.VoiceConfig(
                        prebuilt_voice_config=gt.PrebuiltVoiceConfig(voice_name=voice)
                    ),
                    language_code="zh-CN",
                ),
            )
            _warmup_stream = await client.aio.models.generate_content_stream(
                model=model, contents="。", config=_warmup_config
            )
            async for _wc in _warmup_stream:
                break
            log.info("TTS warmup 完成")
        except Exception as _we:
            log.warning("TTS warmup 失败 (non-fatal): %s", _we)
    config = gt.GenerateContentConfig(
        response_modalities=["AUDIO"],
        speech_config=gt.SpeechConfig(
            voice_config=gt.VoiceConfig(
                prebuilt_voice_config=gt.PrebuiltVoiceConfig(voice_name=voice)
            ),
            language_code="zh-CN",
        ),
    )
    batches = _plan_tts_batches(cleaned)
    n = len(batches)
    log.info("TTS 分批: %dc → %d 批 (首批 %dc)", len(cleaned), n,
             len(batches[0]) if batches else 0)
    # 告诉合成流水线切成了哪几批：截断时它据此知道「从第几个字起没合成」，轮到播时接着合成（12-15）。
    tts_pipeline.plan(batches)
    # 在流水线里时，某批彻底合成不出来（Gemini 并批 / 换输入都不行、Cloud TTS 兜底也空）就停下、把断点交给流水线，
    # 不再像原来那样跳过它接着念后面的 —— 那等于悄悄丢掉中间一段。不在流水线里（工具提示音）照旧跳过。
    stop_on_hole = tts_pipeline.tracking()

    current_prefetch = None  # asyncio.Task for the batch we're about to yield

    # —— 欠载观测 ——
    #
    # `lead` = 已经交出去的音频秒数 − 从起播到现在过去的秒数，
    # 也就是「播放器手上还剩多少余量」。**它转负就是用户听到的卡顿。**
    #
    # 为什么非要直接打出来：2026-09-17 那次排查，这个数是我从
    # 「TTS API 完成 总耗时」和「→ Xs音频」两行分别抄出来、手工累加算的 ——
    # 慢，而且只有出事之后才会有人去算。它是这条链路**唯一**的健康指标，
    # 就该每批直接打在日志里，让「有没有欠载」变成搜一个词的事。
    _t_play_start = None      # 第一批交出去的时刻 ＝ 播放起步
    _audio_out_s = 0.0        # 累计交出去的音频秒数

    def _acc(pcm_len: int) -> None:
        """每次交出音频都记一笔。第一次交出的时刻就是播放起步时刻。"""
        nonlocal _t_play_start, _audio_out_s
        if _t_play_start is None:
            _t_play_start = _t_mod.monotonic()
        _audio_out_s += pcm_len / 4 / 48000

    def _log_lead(idx0: int, batch_len: int) -> None:
        """一批交完了，报一次余量。**负数就是用户听到的卡顿。**"""
        if _t_play_start is None:
            return
        lead = _audio_out_s - (_t_mod.monotonic() - _t_play_start)
        tag = f"批 #{idx0 + 1}/{n} ({batch_len}c)"
        if lead < 0:
            # 用 WARNING：这是用户真的听到「说着说着没声了」的那一刻，
            # 不是调试信息。要能被 grep 出来、被告警规则抓到。
            log.warning("TTS 欠载: %s 交完时余量 %.1fs —— 播放已断档 %.1fs",
                        tag, lead, -lead)
        else:
            log.info("TTS 余量: %s 交完时 lead=%.1fs", tag, lead)

    for idx in range(n):
        batch = batches[idx]

        if current_prefetch is not None:
            # This batch was prefetched — await result and yield
            pcm, fin = await current_prefetch
            current_prefetch = None
            if not pcm and fin == _EMPTY_MERGE and idx + 1 < n:
                # 太短、Gemini 回 0 字节：并到下一批，下一轮直接流式合成并好的那批（12-16）。
                # 断点账不用改：并好的批交完时报 piece_done(idx + 1)，正好把这两批一起记成念完。
                batches[idx + 1] = batch + batches[idx + 1]
                log.warning("TTS 批 #%d/%d 并进下一批：%dc → 下一批 %dc", idx + 1, n, len(batch),
                            len(batches[idx + 1]))
                continue
            if pcm:
                # 先报再交：交出去这一块就是这一批的全部（流水线收下它时就算这批完了，
                # 不用等生成器下次被唤醒 —— 截断恰好落在这两步之间也不会把这批算成没念完）。
                # _acc 必须紧挨着 yield（test_tts_batching 的欠载记账检查按 AST 认）。
                tts_pipeline.piece_done(idx, pending=len(pcm))
                _acc(len(pcm))
                yield pcm
                _log_lead(idx, len(batch))
            elif stop_on_hole:
                log.error("TTS 批 #%d/%d 合成不出来，停在这里（从这一批起交给流水线兜底）", idx + 1, n)
                return
            # Prefetch NEXT batch AFTER current finishes (avoids concurrent API calls)
            if idx + 1 < n:
                await asyncio.sleep(0.05)
                current_prefetch = asyncio.create_task(
                    _generate_batch_pcm(client, model, config, batches[idx + 1],
                                        voice, idx + 2, n, merge_ok=idx + 2 < n)
                )
        else:
            # First batch (or no prefetch): check cache, then stream for low latency
            cached = _cache_get_pcm(batch, voice)
            if cached is not None:
                log.info("TTS 批 #%d/%d: cache hit (%dc → %.1fs)",
                         idx + 1, n, len(batch), len(cached) / 4 / 48000)
                tts_pipeline.piece_done(idx, pending=len(cached))
                _acc(len(cached))
                yield cached
            else:
                pcm_accum = []
                last_finish = None
                _cv_state = None
                max_retries = 2
                req_text = batch          # 0 字节后换成去掉标签的版本再试
                merge_next = False        # 0 字节且短：并到下一批（见 _MIN_SOLO_SPEAKABLE）
                used_fallback = False
                for attempt in range(max_retries + 1):
                    try:
                        _t_api = _t_mod.monotonic()
                        log.info("TTS API 调用: 批 #%d/%d, %dc, attempt %d",
                                 idx + 1, n, len(req_text), attempt + 1)
                        tts_pipeline.beat(f"批 #{idx + 1}/{n} {len(req_text)}c 调 API（第 {attempt + 1} 次）")
                        stream = await client.aio.models.generate_content_stream(
                            model=model, contents=req_text,
                            config=config_for_text(config, req_text, model),
                        )
                        _t_first_chunk = None
                        async for chunk in stream:
                            for cand in getattr(chunk, "candidates", None) or []:
                                fr = getattr(cand, "finish_reason", None)
                                if fr is not None:
                                    last_finish = fr
                                content = getattr(cand, "content", None)
                                for part in getattr(content, "parts", None) or []:
                                    inline = getattr(part, "inline_data", None)
                                    if inline and inline.data:
                                        if _t_first_chunk is None:
                                            _t_first_chunk = _t_mod.monotonic()
                                            log.info("TTS API 首帧: 批 #%d/%d, TTFB=%.0fms, %dc",
                                                     idx + 1, n, (_t_first_chunk - _t_api) * 1000, len(batch))
                                        d = bytes(inline.data)
                                        pcm48, _cv_state = audioop.ratecv(d, 2, 1, 24000, 48000, _cv_state)
                                        stereo = audioop.tostereo(pcm48, 2, 1, 1)
                                        pcm_accum.append(stereo)
                                        _acc(len(stereo))
                                        yield stereo
                        if pcm_accum:
                            log.info("TTS API 完成: 批 #%d/%d, 总耗时=%.0fms, %dc → %.1fs音频",
                                     idx + 1, n, (_t_mod.monotonic() - _t_api) * 1000,
                                     len(batch), sum(len(c) for c in pcm_accum) / 4 / 48000)
                            break
                        log.warning("TTS 批 #%d/%d 返回 0 字节 (%.0fms, %dc, 能念 %d 字)",
                                    idx + 1, n, (_t_mod.monotonic() - _t_api) * 1000,
                                    len(req_text), _speakable_len(req_text))
                        # 同一段文本原样重试从来没救回来过（12-16 统计 0/132）：要么并批，要么换输入。
                        if idx + 1 < n and _speakable_len(batch) <= _MERGE_ON_EMPTY_MAX_SPEAKABLE:
                            merge_next = True
                            break
                        alt = _strip_emotion_tags(req_text)
                        if alt and alt != req_text and attempt < max_retries:
                            log.warning("TTS 批 #%d/%d 去掉情绪标签再试: %dc → %dc",
                                        idx + 1, n, len(req_text), len(alt))
                            req_text = alt
                            last_finish = None
                            continue
                        break
                    except Exception as exc:
                        if attempt < max_retries:
                            log.warning("TTS 批 #%d/%d 失败(%.0fms, retry %d): %s",
                                        idx + 1, n, (_t_mod.monotonic() - _t_api) * 1000,
                                        attempt + 1, exc)
                            tts_pipeline.beat(f"批 #{idx + 1}/{n} 出错重试")
                            await asyncio.sleep(1 + attempt)
                        else:
                            log.error("TTS 批 #%d/%d Gemini 最终失败 (%.0fms)",
                                      idx + 1, n, (_t_mod.monotonic() - _t_api) * 1000)
                if merge_next:
                    # 并到下一批：下一轮（没有预取）直接流式合成并好的那批。断点账见预取那边的注释。
                    batches[idx + 1] = batch + batches[idx + 1]
                    log.warning("TTS 批 #%d/%d 太短合成不出来，并进下一批重合成（不原样重试）：%dc → 下一批 %dc",
                                idx + 1, n, len(batch), len(batches[idx + 1]))
                    tts_pipeline.beat(f"批 #{idx + 1}/{n} 0 字节，并到下一批")
                    continue
                if not pcm_accum:
                    tts_pipeline.beat(f"批 #{idx + 1}/{n} 兜底 Cloud TTS")
                    used_fallback = True
                    try:
                        async for stereo in _cloud_tts_stream(batch):
                            pcm_accum.append(stereo)
                            tts_pipeline.beat()
                            _acc(len(stereo))
                            yield stereo
                    except Exception as e:  # noqa: BLE001
                        log.error("TTS 批 #%d/%d Cloud TTS 兜底出错: %s", idx + 1, n, e)
                full_stereo = b"".join(pcm_accum)
                if full_stereo and not used_fallback:
                    # 兜底的声音跟 Gemini 不一样：不写缓存，下次同一句还让 Gemini 先试。
                    _cache_save_pcm(batch, voice, full_stereo)
                log.info("TTS 批 #%d/%d: %dc → %.1fs finish=%s",
                         idx + 1, n, len(batch),
                         len(full_stereo) / 4 / 48000 if full_stereo else 0, last_finish)
                if full_stereo:
                    tts_pipeline.piece_done(idx)
                elif stop_on_hole:
                    log.error("TTS 批 #%d/%d 合成不出来，停在这里（从这一批起交给流水线兜底）", idx + 1, n)
                    return
            _log_lead(idx, len(batch))
            # First batch done, start prefetch for next (sequential, no concurrent API)
            if idx + 1 < n:
                await asyncio.sleep(0.05)
                current_prefetch = asyncio.create_task(
                    _generate_batch_pcm(client, model, config, batches[idx + 1],
                                        voice, idx + 2, n, merge_ok=idx + 2 < n)
                )


_EMOTION_TAG_RE = re.compile(r'\[(?:casually|friendly|warmly|amused|cheerfully|playful|'
                             r'thinking|realization|curiosity|confusion|contemplative|'
                             r'excitement|happy|seriously|suggestion|whispers|'
                             r'focus|neutral)\]\s*', re.IGNORECASE)


#: TTS 后端的**运行时覆盖**。⛔ 2026-09-21 加的，起因很具体：
#:   `DISCORD_TTS_BACKEND` 由 run.sh export，而 **run.sh 那个 wrapper 一跑就是好几天**
#:   —— exit-42 只是在同一个 shell 里重跑 python，**不会重新读 run.sh**。
#:   于是「改了 run.sh ＋ 自重启」看起来做完了，实际环境一点没变（实测中招）。
#:   ⭐ 判据：**配置的生效周期不能长于它的修改周期。**
#:     env var 的生效周期 ＝ wrapper 的寿命；而我们想按分钟切后端。两者对不上。
#:   ⚠️ 优先级：显式传参 > 覆盖文件 > 环境变量 > 默认。
_TTS_OVERRIDE_FILE = os.path.expanduser("~/.closecrab/tts-backend")


def _tts_backend_override() -> str:
    """读一次覆盖文件。**每次调用都读** —— 这样切后端不用重启任何东西。"""
    try:
        with open(_TTS_OVERRIDE_FILE, encoding="utf-8") as fh:
            v = fh.read().strip()
        return v if v in ("gemini", "qwen3", "cloud_tts") else ""
    except OSError:
        return ""


def _resolve_tts_backend(backend: str = "") -> str:
    """定下这一段用哪个后端：显式传参 > 覆盖文件 > 环境变量 > 默认 gemini。只会是 `gemini` / `cloud_tts`。

    ⛔ 2026-12-16 去掉了 `qwen3`：Qwen3 兜底服务那台机器 12-09 已整台删除，之后每次 Gemini 回 0 字节
    都要白等 3 秒连接超时、再判失败（12-16 05:55 那段回复就是这样两轮都没念出来）。
    老调用方 / 老覆盖文件写的 `qwen3` 一律当 gemini；Gemini 合成不出来的兜底改成 Cloud TTS
    （`_cloud_tts_stream`，同一个 Vertex 项目，实测 3 个字 0.5 秒出声）。"""
    b = (backend or _tts_backend_override()
         or os.environ.get("DISCORD_TTS_BACKEND", "gemini")).strip()
    return "cloud_tts" if b == "cloud_tts" else "gemini"


_cloud_tts_client = None  # Cloud TTS gRPC client singleton
_CLOUD_TTS_TIMEOUT_S = 30.0


async def _fallback_tts_pcm(text: str, tag: str = "") -> bytes:
    """Gemini 合成不出来时的兜底：Cloud TTS 整段念完，返回 48k/立体声/s16 PCM；也失败返回 b""。
    `_cloud_tts_stream` 自己吞异常（只记日志），这里再兜一层，保证兜底本身不会把合成函数弄崩。"""
    out: list[bytes] = []
    tts_pipeline.beat(f"{tag} 兜底 Cloud TTS".strip())
    try:
        async for stereo in _cloud_tts_stream(text):
            out.append(stereo)
            tts_pipeline.beat()
    except Exception as e:  # noqa: BLE001
        log.error("TTS %s Cloud TTS 兜底出错: %s", tag, e)
    pcm = b"".join(out)
    if not pcm:
        log.error("TTS %s Cloud TTS 兜底也没出声（%dc）", tag, len(text))
    return pcm

async def _cloud_tts_stream(text: str):
    """gRPC 双向流调 Cloud TTS (Chirp3-HD-Orus), 逐 chunk yield 48kHz stereo s16 PCM."""
    global _cloud_tts_client
    from ..speech.gemini_tts import _clean_text_for_tts

    cleaned = _clean_text_for_tts(text)
    cleaned = _EMOTION_TAG_RE.sub('', cleaned).strip()
    if not cleaned:
        return

    if _cloud_tts_client is None:
        from google.cloud import texttospeech
        _cloud_tts_client = texttospeech.TextToSpeechClient()

    from google.cloud import texttospeech
    voice = texttospeech.VoiceSelectionParams(
        language_code="cmn-CN",
        name=os.environ.get("CLOUD_TTS_VOICE", "cmn-CN-Chirp3-HD-Orus"),
    )

    log.info("Cloud TTS streaming: %dc voice=%s", len(cleaned), voice.name)

    def _blocking_stream():
        def gen():
            yield texttospeech.StreamingSynthesizeRequest(
                streaming_config=texttospeech.StreamingSynthesizeConfig(voice=voice)
            )
            yield texttospeech.StreamingSynthesizeRequest(
                input=texttospeech.StreamingSynthesisInput(text=cleaned)
            )
        # 给个硬上限：没有超时的调用不会失败、只会一直等（见 gemini_tts 里 09-20 那条）
        for resp in _cloud_tts_client.streaming_synthesize(gen(), timeout=_CLOUD_TTS_TIMEOUT_S):
            if resp.audio_content:
                yield bytes(resp.audio_content)

    import queue
    pcm_q: queue.Queue = queue.Queue(maxsize=100)
    _sentinel = object()

    def _producer():
        try:
            for chunk in _blocking_stream():
                pcm_q.put(chunk)
        except Exception as exc:
            log.error("Cloud TTS 流失败: %s", exc)
        finally:
            pcm_q.put(_sentinel)

    t = threading.Thread(target=_producer, daemon=True, name="cloud-tts-stream")
    t.start()

    _cv_state = None
    while True:
        try:
            item = pcm_q.get_nowait()
        except queue.Empty:
            await asyncio.sleep(0.01)
            continue
        if item is _sentinel:
            break
        pcm48, _cv_state = audioop.ratecv(item, 2, 1, 24000, 48000, _cv_state)
        yield audioop.tostereo(pcm48, 2, 1, 1)


_tts_interrupted = False  # barge-in: LiveKit 打断时设 True，_do_speak 检查后停止生成
_tts_active = False       # _do_speak / _play_job 运行中（wait_voice_idle 看它）

def _has_pending_reply() -> bool:
    """队列里还压着没播的正式回复吗。

    直接看 `_speak_queue._queue`（deque）而不是自己维护计数器 ——&nbsp;
    `_flush_hints_from_queue` / `_drain_speak_queue` / barge-in 三处都会
    从队列里拿走东西，计数器迟早对不上，而现场对不上是静默的。
    """
    if _speak_queue is None:
        return False
    try:
        return any(it.is_reply for it in _speak_queue._queue)  # noqa: SLF001
    except Exception:
        log.debug("读说话队列失败，按没有排着的正式回复算", exc_info=True)
        return False


def _flush_hints_from_queue():
    """从 _speak_queue 中移除所有 pending hint，保留 reply。

    reply 入队时调用：结论已到，中间过程不用再念。
    """
    if _speak_queue is None:
        return 0
    kept: list[_SpeakItem] = []
    flushed = 0
    while not _speak_queue.empty():
        try:
            item = _speak_queue.get_nowait()
            if item.is_reply:
                kept.append(item)
            else:
                flushed += 1
        except asyncio.QueueEmpty:
            break
    for item in kept:
        _speak_queue.put_nowait(item)
    if flushed:
        log.info("TTS 队列清洗: 丢弃 %d 条过期 hint", flushed)
    return flushed


async def _do_speak(text: str, fid: str = "", backend: str = ""):
    """单条 TTS 生成 + 播放。**只管生成，不管分发** —— 分发是播放器的事。

    2026-09-13 改：原来这里有个 `_fanout()`，边生成边往三个出口塞，同时另存一份
    到磁盘给「重播」用。那等于**有几个出口就有几套播放器**，位置各算各的，于是
    飞书那五个按钮只有 Discord 跟得上（Zello 靠另抄一份平行实现勉强跟，LiveKit
    一个都跟不上）。

    现在生成出来的 PCM 先落盘，由 `playback` 那个统一播放器按 20ms 一帧顺读、
    同时发给所有在线出口。**直播和重播因此是同一条路**，「正在播的这一秒」只有
    一个定义，暂停/快进在首播途中就能用。代价是多一次落盘往返。

    **`fid` 有没有决定走哪一档**（2026-09-14 定）：

    - 有 fid = 一条完整回复。落盘、可回放、卡片上那五个按钮和进度条都认它。
    - 没有 fid = 工具调用时「滋」的那一声。只出声：内存里过一遍，不落盘、
      不上报位置。一句话几秒长，给它配一条跟完整回复一样的状态栏只会把卡片
      搞乱；不上报位置之后，按钮和进度条自然抓不到它，不用另加开关。

    两档共用同一个播放器、同一条队列，所以提示音和回复永远不会同时出声。
    """
    import time as _time
    global _tts_interrupted
    from ..playback import output as playback
    from ..speech.gemini_tts import normalize_tts_tags

    # 正式回复入队时已经交给合成流水线了（`_submit_reply_job`）：轮到它就按合成进度播（见 `_play_job`）。
    job = _pipeline.get(fid) if (fid and _pipeline is not None) else None
    if job is not None:
        await _play_job(job)
        return

    # 把「会让人听不见」的标签换掉。gemini / cloud_tts 两条路在 `_clean_text_for_tts` 里本来就做，
    # 这里再做一次是保险（原来的 qwen3 后端不走 cleaner，12-16 已去掉）。
    text = normalize_tts_tags(text)

    t_start = _time.monotonic()

    outs = playback.outlets()
    # 一个出口都没有才提前返回。这个判断必须在下面那些副作用
    # （_tts_active、开播）之前，否则提前 return 会留下一个永远为 True 的
    # _tts_active。
    if not any(outs.values()):
        return

    global _tts_active
    _tts_interrupted = False  # 新一轮生成，重置中断标志
    _tts_active = True        # 抑制 source idle 停播

    tts_backend = _resolve_tts_backend(backend)

    try:
        os.makedirs(_BUF_DIR, exist_ok=True)
        _maybe_gc_buf_dir()      # 顺带回收过期缓存, 自带每小时节流
        _maybe_gc_tts_cache()    # 合成缓存那一份, 30 天没命中才删
    except Exception:
        log.exception("准备 buffer 目录失败: %s", _BUF_DIR)

    log.info("TTS 出口: livekit=%s", outs["livekit"])

    live = playback.begin(fid)
    if not live:
        # 走到这儿只剩一种情况：**fid 非空但不合法**（含路径分隔符之类）。
        # 空 fid 是合法的，那是中间过程提示音那一档，`begin` 会开一条
        # 不落盘、不上进度条的轨 —— 09-13 到 09-14 之间它被当成「开播失败」
        # 一路丢掉，工具提示因此在三个出口上全哑了。
        #
        # 仍然不绕过播放器偷偷播：那样位置又会分叉，正是统一播放器要治的病。
        log.warning("开播失败 fid=%r，跳过这条", fid)
        _tts_active = False
        return

    # 回复文字**不在这里**发：2026-12-14 起挪到 `stream_speak_text` 收下这一段的那一刻
    # （`_publish_reply_text_now`）。这里是串行队列轮到它才进来的，前面一段 TTS 卡住
    # （12-14 15:30 Gemini 连回 0 字节、Qwen3 兜底连不上，一段卡了 258 秒），后面几轮的回复文字
    # 全被压着出不来。声音归声音、文字归文字。

    def _fanout(stereo: bytes) -> None:
        playback.feed(stereo)

    try:
        wrote = 0
        t_first_pcm = None

        if tts_backend == "cloud_tts":
            tts_stream = _cloud_tts_stream(text)
        else:
            tts_stream = _gemini_tts_stream(text)
        async for stereo in tts_stream:
            if _tts_interrupted:
                log.info("TTS 被打断(barge-in), 停止生成: %dc已写, %s", wrote, text[:30])
                break
            if not fid and _yield_transient:
                break
            if t_first_pcm is None:
                t_first_pcm = _time.monotonic()
                log.info("TTS 延迟: TTFB=%.0fms (text→首帧PCM), %dc, %s",
                         (t_first_pcm - t_start) * 1000, len(text), text[:30])
            _fanout(stereo)
            wrote += len(stereo)
        t_done = _time.monotonic()
        log.info("TTS 延迟: total=%.0fms, audio=%.1fs, %dc, %s",
                 (t_done - t_start) * 1000, wrote / 4 / 48000,
                 len(text), text[:30])

    except Exception:
        log.exception("流式 TTS 生成失败")
    finally:
        # 生成结束 ≠ 播放结束。总长交给播放器（它以磁盘为准）。
        playback.end()
        if _tts_interrupted:
            # 被打断了就把排着的音频全丢掉。生成停了不等于播放停了 ——
            # 后面还压着几秒，不清的话用户打断完还得再听它说完。
            playback.stop()

    _tts_active = False  # TTS 生成结束，允许 source idle 停播

    # 2026-12-09 Chris 12-09：整段落盘写完了（`playback.end()` 已关写句柄），
    # 编码成 m4a 推给 App 本地缓存，气泡上的重播 / ±10 秒改走本地文件。
    # 被打断的那段只写了半截，不发 —— App 会退回远程 RPC。旁路，失败不影响播放。
    if fid and wrote > 0 and not _tts_interrupted:
        _card_audio(fid, lambda: _read_buf(fid))
        try:
            from . import livekit_out
            if livekit_out.is_connected():
                livekit_out.publish_reply_audio(fid, _buf_path(fid))
        except Exception:
            log.warning("回复音频推 App 调度失败 fid=%s", fid, exc_info=True)

    # 等这一段真的播完再返回，后一条语音才不会盖住它。
    # 上限比音频本身多 10s：暂停期间位置不动，不给上限的话整条 TTS 队列会一直卡着。
    yielding = lambda: not fid and _yield_transient      # noqa: E731
    if wrote > 0 and not _tts_interrupted:
        await playback.wait_playout(wrote / 4 / 48000 + 10.0, skip=yielding)
    if yielding():
        log.info("提示音让路（用户点了重播 / 继续）: %s", text[:30])
        playback.stop()


# ─── 回复语音合成流水线（2026-12-14，设计见 docs/voice-reply-pipeline.md）──────────────────
#
# 原来 `_speak_consumer` 是「合成一段 → 播完 → 再合成下一段」：第 N 段的合成要等第 N-1 段播完，
# 12-14 15:30 一段 TTS 卡了 258 秒，后面所有段的合成和完整音频推送全被压住。
# 现在正式回复一入队（`_enqueue_speak`）就交给流水线合成（同时最多 2 段，单段卡死只废它自己），
# 合成完立刻把完整音频推给 App；consumer 仍然串行，只决定**轮到谁播、怎么播**（`_play_job`）。

_pipeline = None            # tts_pipeline.SynthPipeline，只在语音线程的 loop 里建 / 用
_pipeline_loop = None
#: 回复的序号。从启动时的毫秒时间起跳，重启后也比之前的大（App 按它排先后、打日志）。
_reply_seq = int(time.time() * 1000)


async def _tts_pcm_stream(text: str, backend: str = ""):
    """按后端合成，逐块 yield 48k/立体声/s16 PCM。`_do_speak` 和合成流水线共用这一份分派。"""
    tts_backend = _resolve_tts_backend(backend)
    if tts_backend == "cloud_tts":
        tts_pipeline.plan([text])                     # 一整段：断了就整段重来
        async for stereo in _cloud_tts_stream(text):
            yield stereo
        tts_pipeline.piece_done(0)
    else:
        async for stereo in _gemini_tts_stream(text):
            yield stereo


def _synth_job_stream(job):  # noqa: ANN001
    from ..speech.gemini_tts import normalize_tts_tags
    return _tts_pcm_stream(normalize_tts_tags(job.text), job.backend)


async def _on_synth_done(job) -> None:  # noqa: ANN001
    """一段合成完（或失败）：完整的就马上推给 App 本地存着，不等轮到它播。

    直播段（正在播、边合成边推流的那段）也走这里：合成完立刻推整段，App 收到就给按钮加框，之后重播 / ±10 秒
    走本地。**缺字的（被截断、`job.complete` 为假）不推**：推了 App 就会回 got、加框，下次还可能本地播这半截 ——
    等轮到它播、从断点补完以后由 `_play_job` 推完整版；补也补不全就不推（App 上没框，12-15）。"""
    if not job.ok:
        return
    if not job.complete:
        log.info("回复音频先不推 App fid=%s：合成缺了后半截（从第 %d 字起），等轮到它播时补完再推",
                 job.fid, job.missing_from)
        return
    _card_audio(job.fid, job.pcm)
    what = "直播段整段推" if (job.readers > 0 or _current_reply_fid == job.fid) else "提前推"
    try:
        from . import livekit_out
        if livekit_out.is_connected():
            livekit_out.publish_reply_audio_pcm(job.fid, job.pcm(), job.seq, what=what)
        else:
            log.info("回复音频没推 App fid=%s（%s）：LiveKit 没连上", job.fid, what)
    except Exception:
        log.warning("推回复音频调度失败 fid=%s", job.fid, exc_info=True)


def _get_pipeline():
    """【语音线程 loop 内】流水线单例。loop 换了（语音线程重启）就重建。"""
    global _pipeline, _pipeline_loop
    from ..playback import tts_pipeline
    loop = asyncio.get_running_loop()
    if _pipeline is None or _pipeline_loop is not loop:
        _pipeline = tts_pipeline.SynthPipeline(_synth_job_stream, on_done=_on_synth_done)
        _pipeline_loop = loop
    return _pipeline


def _submit_reply_job(text: str, fid: str, backend: str = ""):
    """【语音线程 loop 内】正式回复入队的那一刻开始合成。"""
    global _reply_seq
    from ..playback import tts_pipeline
    _reply_seq += 1
    job = tts_pipeline.SynthJob(fid, text, _reply_seq, backend)
    _get_pipeline().submit(job)
    log.info("TTS 流水线收下 fid=%s seq=%d (%dc)", fid, job.seq, len(text))
    return job


def _cancel_reply_jobs(reason: str = "") -> int:
    """【语音线程 loop 内】打断：取消所有没合成完的段，并告诉 App 停掉本地播放、丢掉排着的段。"""
    n = 0
    p = _pipeline
    if p is not None:
        try:
            n = p.cancel_all(reason)
        except Exception:
            log.exception("取消合成任务失败")
    try:
        from . import livekit_out
        livekit_out.publish_reply_stop(_reply_seq)
    except Exception:
        log.debug("通知 App 停本地播放失败", exc_info=True)
    return n


#: App 本地播一段时，服务端最多等它多久（音频时长之外）。等不到就接着轮下一段（App 那边会排着）。
_LOCAL_DONE_GRACE_S = 15.0


async def _play_job(job, start_pos: float = 0.0) -> None:  # noqa: ANN001
    """轮到一段正式回复了。顺序由这个串行 consumer 定，怎么播看这段合成到哪了：

    - 合成失败（无语音）→ 告诉 App `none`，跳过，后面照常。
    - 合成完、而且房间里每个 App 都已经把完整音频存进本地（`livekit_out.local_ready`）→ `local`：
      LiveKit 这一路不推流，App 播本地文件；等 App 回 `cc.reply.done`（上限＝时长＋15 秒）。
    - 否则（还在合成 / 有老 App / App 还没回 got）→ `live`：照旧边合成边推流（Chris 12-14 17:26：
      「当前要播的这一段，用直播流以最快速度发出去」）。

    `local` 时 LiveKit 这一路让出来（`playback.suppress_livekit`）。

    `start_pos` > 0：这段还没合成完就被搁置，现在从停的位置接着放（`_play_replay` 转过来，2026-12-22）。
    """
    import time as _time
    global _tts_active, _tts_interrupted
    from . import livekit_out
    from ..playback import output as playback

    global _current_reply_fid
    fid = job.fid
    t_start = _time.monotonic()
    _tts_interrupted = False
    if job.finished and not job.ok and not job.missing_text:
        log.warning("TTS 跳过 fid=%s seq=%d：合成失败（%s），这段无语音", fid, job.seq, job.reason)
        _note_unsynthesized(fid, job.text, f"合成失败：{job.reason}")
        livekit_out.publish_reply_turn(fid, job.seq, "none")
        _forget_job(job)
        _finish_cards(fid, "合成失败")
        return
    # 缺字的段（被截断）不本地播：App 手上就算有文件也只是半截，要走直播流从断点接着合成（12-15）。
    local = bool(job.finished and job.complete and livekit_out.local_ready(fid))
    mode = "local" if local else "live"
    # 暂停按在两段之间（`playback.pause` 时没在放）：这一段装好先停在 0 秒，等继续 / 跳过 / 新消息。
    held = playback.take_hold_next()
    _current_reply_fid = fid
    # 服务端播放状态（2026-12-15，所有设备跟它走）：当前段换成这段。总长：合成完了就知道，还在合成 ＝ 未知。
    _refresh_state_queue()
    playstate.STATE.start(fid, job.seq, mode, job.duration if (job.finished and job.complete) else None,
                          paused=held, pos=start_pos)
    if held:
        livekit_out.publish_reply_turn(fid, job.seq, mode, paused=True)
        if local:
            livekit_out.mark_local_paused(fid)      # 停着的时间不算 App 本地播的超时
    else:
        livekit_out.publish_reply_turn(fid, job.seq, mode)
    log.info("TTS 轮到 fid=%s seq=%d → %s（合成%s）%s", fid, job.seq, mode,
             "完了" if job.finished else "中", "，用户暂停着：先停住" if held else "")

    playback.suppress_livekit(local)
    stopped = False
    try:
        outs = playback.outlets()
        wrote = 0
        if any(outs.values()):
            log.info("TTS 出口: livekit=%s", outs["livekit"])
            try:
                os.makedirs(_BUF_DIR, exist_ok=True)
                _maybe_gc_buf_dir()
                _maybe_gc_tts_cache()
            except Exception:
                log.exception("准备 buffer 目录失败: %s", _BUF_DIR)
            if not playback.begin(fid):
                log.warning("开播失败 fid=%r，跳过这条", fid)
                return
            if held:
                playback.pause()
            _tts_active = True
            t_first = None
            filled = False
            try:
                head = b""         # 接着放：先攒够停的位置再喂，喂完立刻跳过去，不从头漏音
                async for pcm in job.chunks(stop=lambda: _tts_interrupted or _skipping(fid)):
                    if _tts_interrupted or _skipping(fid):
                        break
                    if t_first is None:
                        t_first = _time.monotonic()
                        log.info("TTS 延迟: 首帧=%.0fms (轮到→首帧PCM), %dc, %s",
                                 (t_first - t_start) * 1000, len(job.text), job.text[:30])
                    if start_pos > 0:
                        head += pcm
                        if len(head) <= start_pos * _PCM_BYTES_PER_SEC:
                            continue
                        playback.feed(head)
                        playback.seek_seconds(start_pos)
                        wrote += len(head)
                        head, start_pos = b"", 0.0
                        continue
                    playback.feed(pcm)
                    wrote += len(pcm)
                if head:
                    playback.feed(head)
                    wrote += len(head)
                # 合成被截断、缺了后半截：接着直播，从断点合成到最后一个字（12-15）。
                if job.finished and not _tts_interrupted and not _skipping(fid) \
                        and (job.missing_text or job.incomplete):
                    added, filled = await _finish_missing(job)
                    wrote += added
            finally:
                playback.end()
                if _tts_interrupted:
                    playback.stop()
                _tts_active = False
                # 直播段合成完：总长定下来（播放器落盘了多少就是多少），设备上的进度条有了分母。
                pr = playback.player_progress()
                if pr and pr[3] == fid and pr[1] > 0:
                    playstate.STATE.set_dur(fid, pr[1])
            if job.finished and not job.ok and wrote == 0:
                livekit_out.publish_reply_turn(fid, job.seq, "none")
            if wrote > 0 and not _tts_interrupted and not _skipping(fid):
                await playback.wait_playout(wrote / 4 / 48000 + 10.0, skip=lambda: _skipping(fid))
            if job.finished and (job.missing_text or job.incomplete) and not filled and not _skipping(fid):
                # 缺字的段没补完（补不全 / 补的时候被打断）：播放器边播边落的那份重播缓存只有半截，
                # 播完删掉（见 `_drop_partial_buf_file`）。跳过的由下面 `_complete_buf_later` 管。
                _drop_partial_buf_file(fid, "被打断" if _tts_interrupted else "补不全", job.text)
        elif local:
            # 没有实时出口：播放器不经手，重播 / 历史取回要的落盘文件这里补写一份。
            _write_buf_file(fid, job.pcm())
        if local and not _tts_interrupted and not _skipping(fid):
            why = await livekit_out.wait_local_done(
                fid, job.duration + _LOCAL_DONE_GRACE_S,
                cancelled=lambda: _tts_interrupted or _skipping(fid), follow_state=True)
            if why == "cancelled" and _skipping(fid):
                why = "skipped"
            log.info("TTS App 本地播 fid=%s seq=%d 结束: %s (%.1fs 音频, 等了 %.1fs)",
                     fid, job.seq, why, job.duration, _time.monotonic() - t_start)
        if _skipping(fid):
            # 跳过本段 / 用户发了新消息：这段到此为止。停掉播放器里这段（停着的也算），
            # 落盘文件等合成完补齐，之后照样能重播（App 那边本来就有整段音频）。
            # 讲课分段：用户整轮跳过 / 搁置这段 ⇒ 同一条回复后面的段也不再出声；
            # 「重播别的段」让路与「下一节」（scope="section"）不算停 —— 下一张卡与下一节照常放出并开播
            skip_why = _skip_fids.get(fid, "")
            stopped = skip_why not in ("重播别的段", "下一节")
            log.info("TTS 跳过 fid=%s seq=%d（%s）", fid, job.seq, skip_why)
            # 告诉 App 这段不播了：它本地放着 / 停着这段（App 本地播、或者暂停时装到本地的那份）就停掉，
            # 按钮回到「播放」。按跳过的那台自己已经停了，别的设备靠这一包。
            livekit_out.publish_reply_turn(fid, job.seq, "skip")
            pr = playback.progress()
            if pr and pr[3] == fid:
                playback.stop()
            _complete_buf_later(job)
    finally:
        playback.suppress_livekit(False)
        _skip_fids.pop(fid, None)
        if _current_reply_fid == fid:
            _current_reply_fid = ""
        playstate.STATE.end(fid)
        _forget_job(job)
        _finish_cards(fid, "打断" if _tts_interrupted else ("跳过" if stopped else "这段结束"),
                      stop=bool(_tts_interrupted or stopped))


# ── 讲课投屏分段（`closecrab/ui/card_timing.py`，2026-12-29）────────────────────────────────
#
# 一条回复按 show 卡切成几段、每段一个 fid。每段不管怎么结束（播完 / 跳过 / 打断 / 搁置 / 合成失败 / 被丢），
# 都告诉 card_timing：它按顺序放出下一张卡和下一段的文字。用户跳过 / 停了这段：同一条回复后面还排着的段
# 一并标成跳过（不再出声；轮到时照样 finish，文字和卡片落影子，音频合成完照样推 App、可重播）。


def _finish_cards(fid: str, why: str, stop: bool = False) -> None:
    if not fid:
        return
    try:
        from closecrab.ui import card_timing
        rest = card_timing.finish(fid, why, stop=stop)
    except Exception:  # noqa: BLE001
        log.debug("讲课分段收尾失败 fid=%s", fid, exc_info=True)
        return
    if not rest:
        return
    try:
        queued = {it.fid for it in list(_speak_queue._queue)} if _speak_queue is not None else set()  # noqa: SLF001
    except Exception:  # noqa: BLE001
        log.debug("读说话队列失败，按队列为空收尾卡片", exc_info=True)
        queued = set()
    for f in rest:
        if f in queued:          # 只标还在队列里的：标了不在队列里的 fid 会挡住以后重播它
            _skip_fids[f] = f"同一条回复的前一段{why}"
    log.info("讲课分段：%s（%s），后面 %d 段不再出声", fid, why, len([f for f in rest if f in queued]))


def _card_audio(fid: str, get_pcm) -> None:  # noqa: ANN001
    """这一段的完整音频合成好了：讲课投屏里有 show 卡在等这一节的录音就交给它（`card_timing.audio_ready`）。
    `get_pcm()` 只在真有卡在等时才调（取 PCM 可能要拼字节 / 读盘）。旁路，出错只记日志。"""
    if not fid:
        return
    try:
        from closecrab.ui import card_timing
        if not card_timing.wants_audio(fid):
            return
        pcm = get_pcm()
        if pcm:
            card_timing.audio_ready(fid, pcm)
    except Exception:  # noqa: BLE001
        log.warning("讲课分段：段 %s 的录音交给卡片失败", fid, exc_info=True)


def _read_buf(fid: str) -> bytes:
    p = _buf_path(fid)
    if not p:
        return b""
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return b""


async def _play_replay(fid: str, start_pos: float = 0.0) -> None:  # noqa: C901
    """【consumer】重播某一段（2026-12-15，Chris 11:07：「MacBook 上点个重播，手机上就能听见声音」）。

    任何设备点重播 → `request_replay` 把它排到队列最前面、当前段让路 → 轮到这里：服务端播放状态换成这段，
    房间里每台设备跟着放。怎么出声跟正常轮到一段一样（`livekit_out.local_ready` → `playstate.choose_mode`）：
    每台 App 都有这段的文件、都认服务端状态 → local（各自本地放，LiveKit 这一路不推）；否则 → live（服务端从
    重播缓存推直播流，所有设备听流 —— 手机没文件也听得到）。Discord / Zello 照旧由播放器实时放。
    放完 / 跳过 / 停止 / 新消息：同正常段。

    `start_pos` > 0：继续一段「搁置」的段（2026-12-22）—— 从停的位置接着放，别的跟重播一样。
    """
    import time as _time
    global _current_reply_fid, _tts_interrupted, _reply_seq
    from . import livekit_out
    from ..playback import output as playback

    job = _shelved_jobs.get(fid)
    if job is not None and not job.finished:
        # 还没合成完：重播缓存只有半截，按它放会在半截处当成放完。改走直播那条路，边合成边放。
        _reply_seq += 1
        job.seq = _reply_seq
        playback.clear_hold_next()
        log.info("重播 fid=%s：还没合成完，边合成边放（从 %.1fs）", fid, start_pos)
        await _play_job(job, start_pos)
        return
    path = _buf_path(fid)
    try:
        dur = os.path.getsize(path) / _PCM_BYTES_PER_SEC if path else 0.0
    except OSError:
        dur = 0.0
    if dur <= 0:
        # 总长要靠服务端这份缓存：没有总长，local 段按钟判不了放完。
        log.info("重播 fid=%s：服务端重播缓存没了，放不了", fid)
        return
    start_pos = min(max(0.0, float(start_pos or 0.0)), max(0.0, dur - 0.5))
    local = bool(livekit_out.local_ready(fid))
    _reply_seq += 1
    seq = _reply_seq
    mode = "local" if local else "live"
    playback.clear_hold_next()
    _tts_interrupted = False
    _current_reply_fid = fid
    t0 = _time.monotonic()
    # 老 App（单台、会本地播的那版）靠 turn 知道要本地放；新 App 看状态。
    livekit_out.publish_reply_turn(fid, seq, mode)
    _refresh_state_queue()
    playstate.STATE.start(fid, seq, mode, dur, pos=start_pos)
    log.info("TTS 重播 fid=%s seq=%d → %s（%.1fs）%s", fid, seq, mode, dur,
             f"，从搁置的 {start_pos:.1f}s 接着放" if start_pos > 0 else "")
    playback.suppress_livekit(local)
    try:
        outs = playback.outlets()
        if any(outs.values()) and playback.replay(fid):
            if start_pos > 0:
                playback.seek_seconds(start_pos)        # 刚从 0 起播：相对跳 ＝ 跳到停的位置
            _tts_active_set(True)
            try:
                await playback.wait_playout(dur - start_pos + 10.0, skip=lambda: _skipping(fid))
            finally:
                _tts_active_set(False)
        if local and not _tts_interrupted and not _skipping(fid):
            why = await livekit_out.wait_local_done(
                fid, dur + _LOCAL_DONE_GRACE_S,
                cancelled=lambda: _tts_interrupted or _skipping(fid), follow_state=True)
            log.info("TTS 重播 fid=%s App 本地放结束: %s（等了 %.1fs）", fid, why, _time.monotonic() - t0)
        if _skipping(fid):
            log.info("TTS 重播 fid=%s 让路（%s）", fid, _skip_fids.get(fid, ""))
            livekit_out.publish_reply_turn(fid, seq, "skip")
            pr = playback.player_progress()
            if pr and pr[3] == fid:
                playback.stop()
    finally:
        playback.suppress_livekit(False)
        _skip_fids.pop(fid, None)
        if _current_reply_fid == fid:
            _current_reply_fid = ""
        playstate.STATE.end(fid)


def _tts_active_set(on: bool) -> None:
    global _tts_active
    _tts_active = on


def _queued_reply_fids() -> list[str]:
    """排着还没轮到的正式回复（按顺序；不含要跳过的、用户发新消息之前的）。"""
    q = _speak_queue
    if q is None:
        return []
    try:
        items = list(q._queue)  # noqa: SLF001
    except Exception:
        log.debug("读说话队列失败，按没有排着的回复算", exc_info=True)
        return []
    db = _drop_before
    return [it.fid for it in items if it.is_reply and it.fid and it.fid not in _skip_fids
            and not (db is not None and it.enqueue_time <= db)]


def _refresh_state_queue() -> None:
    try:
        playstate.STATE.set_queue(_queued_reply_fids())
    except Exception:
        log.debug("更新播放状态的队列失败", exc_info=True)


def replay_supported() -> bool:
    """重播能不能走「排进播放队列」这条路（语音线程的 loop 和队列都在）。"""
    loop = _sidecar_loop
    return _speak_queue is not None and loop is not None and not loop.is_closed()


#: `cc.playback.replay {fid, queue:[...]}` 历史回合连播后续段上限。
_REPLAY_QUEUE_MAX = 16


def _replay_fid_available(fid: str, queued_fids: set[str]) -> bool:
    if fid in queued_fids or fid in _shelved_jobs:
        return True
    path = _buf_path(fid)
    return bool(path and os.path.exists(path))


def request_replay(fid: str, pos: float = 0.0, *, queue: list[str] | None = None) -> bool:
    """【任意线程】重播 `fid`（2026-12-15）：服务端播放状态换成这段，房间里每台设备一起放。

    - 就是当前段（放着 / 停着）：倒回 0 秒接着放（直播段只倒读句柄，合成不受影响）。
    - 排着还没轮到的段：挪到最前面，当前段让路。
    - 旧段：服务端有重播缓存（7 天）→ 排到最前面，当前段让路；没有回 False（App 退回本机自己放 /
      `cc.audio` 取回来放）。总长靠这份缓存：没有总长，各自本地放的段按钟判不了放完。
    暂停着点也一样：重播 ＝ 要听，「下一段先停住」一并取消。当前段让路后**不回来**（跟原来服务端重播一样），
    它的整段音频照样在 App 上可重播。

    `pos` > 0：继续一段「搁置」的段（2026-12-22）：同上，但从 `pos` 秒开始（`BotVoiceClient._resume_shelved`）。
    `queue`（2027-01-01，Live Lecture Stage 历史回合连播）：可选的后续段 fid 列表（最多 16 个），
    按顺序紧跟在 `fid` 之后入队，播完当前节自动顺播下一节，全端与锁屏耳机同步无竞态；
    若 `fid`（首项）或 `queue` 中某项缓存已过期/缺失，自动跳过坏项并继续播下一个有效段，全部不可用才返回 False。
    """
    from ..playback import output as playback
    if not fid or not _FID_RE.match(fid):
        return False
    pos = max(0.0, float(pos or 0.0))
    cur = _current_reply_fid
    queued_fids: set[str] = set()
    if _speak_queue is not None:
        try:
            queued_fids = {it.fid for it in list(_speak_queue._queue) if getattr(it, "fid", "")}  # noqa: SLF001
        except Exception:
            log.debug("读说话队列失败，重播按没排着处理", exc_info=True)
            queued_fids = set()

    # 汇总候选序列：[fid, *queue] 去重校验，并过滤出可播（队列中 / 搁置未合成完 / 7 天磁盘缓存仍在）的项
    candidates: list[str] = [fid]
    if queue:
        seen = {fid}
        for raw in queue[:_REPLAY_QUEUE_MAX]:
            if not isinstance(raw, str):
                continue
            f = raw.strip()
            if not f or f in seen or not _FID_RE.match(f):
                continue
            seen.add(f)
            candidates.append(f)

    valid: list[str] = [f for f in candidates if f == cur or _replay_fid_available(f, queued_fids)]
    if not valid:
        return False
    head = valid[0]
    head_pos = pos if head == fid else 0.0
    extra = valid[1:]
    if head != fid:
        log.info("重播首项 fid=%s 缓存已过期/缺失，跳过并从下一有效段 %s 起播（剩余 %d 段）",
                 fid, head, len(extra))

    def _prepend_fids(fids_with_pos: list[tuple[str, float]]) -> None:
        import time as _time
        q = _speak_queue
        if q is None or not fids_with_pos:
            return
        dq = q._queue  # noqa: SLF001
        was_empty = not dq
        picked: list = []
        for f, p in fids_with_pos:
            item = next((it for it in dq if it.fid == f), None)
            if item is not None:
                dq.remove(item)
                item.start_pos = p
                picked.append(item)
            else:
                picked.append(_SpeakItem(text="", fid=f, is_reply=True, enqueue_time=_time.monotonic(),
                                         replay=True, start_pos=p))
            _skip_fids.pop(f, None)
        if was_empty:
            # 队列原本为空：第一条走 put_nowait 唤醒可能挂在 await q.get() 上的 consumer，其余紧随其后。
            q.put_nowait(picked[0])
            for item in picked[1:]:
                dq.append(item)
        else:
            for item in reversed(picked):
                dq.appendleft(item)

    if head == cur:
        _skip_fids.pop(head, None)
        playback.clear_hold_next()
        if playback._player is not None and playback.player_progress() and \
                playback.player_progress()[3] == head:  # noqa: SLF001
            playback.replay(head)
            if head_pos > 0:
                playback.seek_seconds(head_pos)
        playstate.STATE.seek_to(head_pos)
        playstate.STATE.resume(head_pos)
        playstate.STATE.unshelve(head)
        if extra and replay_supported():
            def _queue_extra() -> None:
                _prepend_fids([(f, 0.0) for f in extra])
                _refresh_state_queue()
            try:
                _sidecar_loop.call_soon_threadsafe(_queue_extra)
            except RuntimeError:
                pass
        log.info("重播当前段 fid=%s：倒回 %.1f 秒%s", head, head_pos, f"，后续连播 {len(extra)} 段" if extra else "")
        return True
    loop = _sidecar_loop
    if not replay_supported():
        return False

    def _go() -> None:
        playback.clear_hold_next()
        _prepend_fids([(head, head_pos)] + [(f, 0.0) for f in extra])
        c = _current_reply_fid
        if c and c != head:
            _skip_fids[c] = "重播别的段"
        elif not c and _current_speak_task is not None and not _reply_in_flight:
            global _yield_transient
            _yield_transient = True   # 正念着提示音 / 开场白：让路，点了马上放
        _refresh_state_queue()
        log.info("重播 fid=%s：排到最前面%s%s", head, f"（含后续 {len(extra)} 段连播）" if extra else "",
                 f"，当前段 {c} 让路" if c and c != head else "")
    try:
        loop.call_soon_threadsafe(_go)
    except RuntimeError:
        return False
    return True


#: 轮到一段而它缺字时，最多从断点重来几轮（每轮都是新的合成，前台看门狗）。第二轮只在第一轮有进展时才跑。
_RESUME_ROUNDS = 2


async def _finish_missing(job) -> tuple[int, bool]:  # noqa: ANN001
    """【`_play_job` 内，播放器开着】这段合成被截断了：从断点接着合成、直接喂播放器，念到最后一个字。

    补完了把**完整音频**（原来那截 ＋ 补的）推给 App（加框，之后重播 / seek 走本地）。
    **补不全就不推**（Chris 12-15 09:08「音频不完整，你推它干啥，不用推」）：App 上这段没有框，
    一眼就看得出这段有问题；只打一条 WARNING 写清断点、补了几轮、为什么补不全。
    返回 (补上的字节数, 补完没有)；被打断 / 跳过时「补完没有」为 False，调用方另外看那两个状态。"""
    from . import livekit_out
    from ..playback import output as playback
    fid = job.fid
    extra: list[bytes] = []
    text, start = job.missing_text, job.missing_from
    complete = False
    rounds = 0
    why = "合成截断但断点不明（合成函数没报切批），没法从断点续" if not text else ""
    for rnd in range(1, _RESUME_ROUNDS + 1):
        if not text:
            break
        rounds = rnd
        log.warning("TTS 兜底 fid=%s seq=%d 第 %d 轮：从第 %d 字开始走直播流接着合成（%d 字，「%s…」）",
                    fid, job.seq, rnd, start, len(text), text[:20].replace("\n", " "))
        cont = tts_pipeline.SynthJob(f"{fid}-c{rnd}", text, job.seq, job.backend)
        _get_pipeline().run_now(cont)
        try:
            async for pcm in cont.chunks(stop=lambda: _tts_interrupted or _skipping(fid)):
                if _tts_interrupted or _skipping(fid):
                    break
                playback.feed(pcm)
                extra.append(pcm)
        finally:
            if not cont.finished and cont.task is not None:
                cont.task.cancel()          # 打断 / 跳过：补的那段也别再合成了
        if _tts_interrupted or _skipping(fid):
            return sum(len(x) for x in extra), False
        await cont.wait()
        if cont.complete:
            complete = True
            log.info("TTS 兜底 fid=%s：从第 %d 字起补完了（%.1fs 音频）", fid, start, cont.duration)
            break
        progressed = cont.done_pieces > 0
        why = f"第 {rnd} 轮{'有进展但' if progressed else '一批都没合成出来，'}" \
              f"没补完（{cont.reason or cont.state}）"
        if cont.missing_text:
            start, text = start + cont.missing_from, cont.missing_text
        else:
            text = ""                       # 补的那段断点不明：没法再续
            why += "，且这轮断点不明，没法再续"
        if not progressed:
            break
    else:
        if not complete and text:
            why += f"，{_RESUME_ROUNDS} 轮用完"
    added = sum(len(x) for x in extra)
    if not complete:
        log.warning("TTS 兜底失败 fid=%s seq=%d：从第 %d 字起仍没念出来（「%s…」），补了 %d 轮，原因：%s"
                    " —— 不推 App（App 上不出框），重播缓存删掉",
                    fid, job.seq, start, (text or "?")[:20].replace("\n", " "), rounds, why)
        return added, False
    full = job.pcm() + b"".join(extra)
    _card_audio(fid, lambda: full)
    try:
        if livekit_out.is_connected():
            livekit_out.publish_reply_audio_pcm(fid, full, job.seq, what="补完后推")
    except Exception:
        log.warning("推补完的回复音频失败 fid=%s", fid, exc_info=True)
    return added, True


def _note_unsynthesized(fid: str, text: str, why: str) -> None:
    """记下「这段回复没合成出来」，`cc.audio` 据此回 `not_synthesized` 而不是 `expired`（App 上写
    「语音没生成」、可以点「重新生成」，不再误导成「音频已过期」，12-16）。"""
    if not fid or not text:
        return
    try:
        from ..app import history_audio as app_audio
        app_audio.note_unsynthesized(fid, text, why)
    except Exception:
        log.warning("记没合成的回复失败 fid=%s", fid, exc_info=True)


def _drop_partial_buf_file(fid: str, why: str, text: str = "") -> None:
    """删掉这段只有半截的重播缓存 `_buf_path(fid)`（12-15）。

    播放器直播时边播边把喂进去的 PCM 落到这里；补不全 / 截断后被跳过的段，这个文件只有前半截。
    留着它，`cc.audio`（新设备取历史回复音频，`app_audio.py`）会把半截当整段发给 App，App 写盘、加框 ——
    正好绕过「补不全不推」。删掉后服务端重播 / `cc.audio` 都如实回「没有」。
    在播完之后删（Linux 上删了也不影响已打开的读句柄，但播放中按重播要按路径找文件）。
    给了 `text` 就同时记一笔「没合成出来」（`_note_unsynthesized`）。"""
    if text:
        _note_unsynthesized(fid, text, why)
    path = _buf_path(fid)
    if not path:
        return
    try:
        os.unlink(path)
        log.info("回复音频重播缓存删掉 fid=%s（%s，只有半截）", fid, why)
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("删半截重播缓存失败 fid=%s", fid, exc_info=True)


def _forget_job(job) -> None:  # noqa: ANN001
    p = _pipeline
    if p is not None:
        p.forget(job.fid)


# ─── 暂停 / 跳过 / 用户回来了（2026-12-14 22:49 Chris 拍板，设计见 docs/voice-reply-pipeline.md）────────
#
# - 暂停 ＝ 整个队列一起停：当前段停住（`wait_playout` / `wait_local_done` 接着等），后面排着的、暂停期间
#   新到的回复都排在后面不出声（合成和推 App 照常）。两段之间按的暂停见 `playback._hold_next`。
# - 继续 ＝ 从停住的位置接着放，队列按顺序往下。
# - 跳过本段（`cc.playback.skip` / 耳机「下一曲」）＝ 这段结束（可重播），下一段立刻开播；暂停着按 ＝ 跳过＋继续。
#   后面没段（最后一段）也一样能跳 ＝ 直接播完、状态回空闲，不重播、不跳到别处（Chris 12-21 13:49）。
# - 用户发了新消息（打字 / 按住说话 / 点选项）：2026-12-22 起看暂停来源（`user_returned`）——
#   手动暂停着 ＝ 停着的那段「搁置」（让路、位置留着、可从原位置继续），新回复正常播；
#   按住说话自动暂停着 ＝ 不动。（12-14 是「停着的和之前排着的全作废」，12-20 ~ 12-22 是一律不动。）

#: 要结束的段 → 原因（「跳过本段」/「用户发了新消息」）。在跑的 `_play_job` 每 0.1 秒看一眼；
#: 排着的段轮到时 consumer 直接跳过。任意线程写（RPC 在 LiveKit 线程），dict 单键读写在 GIL 下是原子的。
_skip_fids: dict[str, str] = {}
#: 此刻在 `_play_job` 里的正式回复（含停着的）。
_current_reply_fid = ""
#: 用户暂停着时发了新消息：这个时刻（monotonic）之前入队的段一律不播。
_drop_before: float | None = None


def _skipping(fid: str) -> bool:
    return bool(fid) and fid in _skip_fids


def request_skip(fid: str = "", *, scope: str = "turn") -> bool:
    """【任意线程】跳过本段：`fid` 为空 ＝ 当前段。暂停着按也一样（跳过＋继续）。

    `scope`（2027-01-01，Live Lecture Stage）：
    - `"turn"`（默认）：老行为 —— 讲课分段里跳过这一段后，同一条回复后面还排着的段也不再出声（`_finish_cards(..., stop=True)`）；
    - `"section"`：仅跳过当前这一节，不静音后续节（`_finish_cards(..., stop=False)`），下一节卡片与语音立刻接上。

    后面没有排着的段（最后一段）也照跳：这段结束、播放器停掉、状态 `end` → `idle`（照常广播），
    不重播、不跳到别处（Chris 12-21 13:49「最后一条就等于直接播完，直接让它结束播放」；App 的 ⏭ 不再置灰）。

    当前没有段在放（两段之间暂停着）：取消「下一段先停住」，下一段照常开播。
    `fid` 是排着还没轮到的段：轮到时跳过。都不是返回 False。
    """
    from ..playback import output as playback
    playback.clear_hold_next()
    cur = _current_reply_fid
    fid = fid or cur
    if not fid:
        return False
    queued = False
    if fid != cur and _speak_queue is not None:
        try:
            queued = any(it.fid == fid for it in list(_speak_queue._queue))  # noqa: SLF001
        except Exception:
            log.debug("读说话队列失败，跳过按没排着处理", exc_info=True)
            queued = False
    if fid != cur and not queued:
        return False
    marker = "下一节" if scope == "section" else "跳过本段"
    _skip_fids[fid] = marker
    _refresh_state_queue()
    log.info("跳过本段 fid=%s（%s，scope=%s）", fid, "当前段" if fid == cur else "排着的",
             "section" if scope == "section" else "turn")
    return True


def is_paused_for_user() -> bool:
    """【任意线程】此刻是不是「用户暂停着」：播放器停着、两段之间按过暂停、或 App 把当前段停着。"""
    from ..playback import output as playback
    try:
        if playback.hold_next_pending() or (playback._player is not None and playback.is_paused()):  # noqa: SLF001
            return True
    except Exception:
        log.debug("读播放器暂停状态失败，按没暂停算", exc_info=True)
    cur = _current_reply_fid
    if cur:
        try:
            from . import livekit_out
            return livekit_out.local_paused(cur)
        except Exception:
            log.debug("读 App 本地播暂停状态失败，按没暂停算", exc_info=True)
            return False
    return False


def user_returned(reason: str = "") -> bool:
    """【任意线程】用户发了一条新消息（`BotVoiceClient.user_message` 判过不是播放口令 / 急停词）。返回动没动。

    2026-12-22（Chris 14:08–14:12）起看这次暂停是谁造成的（`playstate.STATE.pause_kind()`）：

    - **按住说话自动暂停**（ptt）：什么都不动。松手那下「继续」照常把停着的放完，再放新回复 ——
      12-20 那个毛病（连着按时上一条的转写落在下一次按住造成的暂停里、停着的段被扔掉、松手无段可放）不会回来。
    - **手动暂停**（其余一切入口；没记过来源的也算）：停着的那段「搁置」—— 记下停在第几秒（`STATE.shelve`），
      这段让路（同跳过：`_play_job` 收尾、App 收到 skip），暂停解除、队列接着往下，新回复正常播。
      **搁置 ≠ 丢弃**：音频和位置都留着，App 气泡显示「停在 0:23」，点继续从原位置接着放
      （`BotVoiceClient._resume_shelved` → `request_replay(fid, pos)`）；新回复放完不自动回去接着放。
      两段之间的手动 hold 一并取消。排在后面还没放的段**不动**，照常按顺序放（新消息永远不丢旧回复，12-20）。
    - 没暂停：什么都不动（打字不打断正在念的，09-17 的规矩，`feishu.should_barge_in`）。

    历史：12-14 22:49 是「解除暂停、停着的和之前排着的全丢」；12-20 改成新消息什么都不动（这个函数不再被调）。
    """
    if not is_paused_for_user():
        return False
    from ..playback import output as playback
    kind = playstate.STATE.pause_kind()
    if kind == playstate.PTT:
        log.info("用户发了新消息（%s）：暂停是按住说话自动的，不动（松手照常继续）", reason or "?")
        return False
    cur = _current_reply_fid
    pos = None
    if cur:
        s_fid, s_st, _m = playstate.STATE.current()
        if s_fid == cur and s_st != playstate.IDLE:
            pos = playstate.STATE.position()
        else:
            try:
                pr = playback.player_progress() if playback._player is not None else None  # noqa: SLF001
                if pr and pr[3] == cur:
                    pos = pr[0]
            except Exception:
                log.debug("读播放器位置失败", exc_info=True)
        playstate.STATE.shelve(cur, pos or 0.0)
        _skip_fids[cur] = "用户发了新消息（搁置）"
        try:
            from . import livekit_out
            livekit_out.clear_local_pause(cur)        # App 记的「这段我停着」作废，`wait_local_done` 立刻放行
        except Exception:
            log.debug("清 App 暂停账失败", exc_info=True)
    else:
        # 播放器停着的不是队列里的段（老路直接重播的旧段）：停掉，别挡新回复。
        try:
            if playback._player is not None and playback.get_player().is_paused:  # noqa: SLF001
                playback.stop()
        except Exception:
            log.debug("停播放器失败", exc_info=True)
    playback.clear_hold_next()
    _refresh_state_queue()
    log.info("用户发了新消息（%s）：手动暂停着 → %s，队列接着往下", reason or "?",
             f"搁置 {cur}（停在 {pos or 0.0:.1f}s，可从原位置继续）" if cur else "取消「下一段先停住」")
    return True


def pending_reply_count() -> int:
    """【任意线程】排着还没轮到的正式回复有几段（不含当前段、不含要跳过的）。`cc.playback.progress` 的 `queued`。
    12-14 ~ 12-21 App 的「跳过本段」据此置灰；12-21 13:49 起最后一段也能跳，App 不再拿它置灰。"""
    q = _speak_queue
    if q is None:
        return 0
    try:
        items = list(q._queue)  # noqa: SLF001
    except Exception:
        log.debug("读说话队列失败，排队数按 0 报", exc_info=True)
        return 0
    db = _drop_before
    return sum(1 for it in items if it.is_reply and it.fid not in _skip_fids
               and not (db is not None and it.enqueue_time <= db))


#: 没合成完就被跳过 / 搁置的段（fid → 还在合成的 job）。合成完就去掉，之后重播走落盘缓存。
_shelved_jobs: dict = {}


def _complete_buf_later(job) -> None:  # noqa: ANN001
    """跳过 / 作废的段：等合成完把整段写进落盘文件（服务端重播用），推 App 由合成完成回调照常做。
    缺字的段（截断、没补）不写，见 `_drop_partial_buf_file`。"""
    async def _go() -> None:
        try:
            await job.wait()
        except Exception:
            log.debug("等合成任务失败，这段不推 App", exc_info=True)
            return
        finally:
            if _shelved_jobs.get(job.fid) is job:
                _shelved_jobs.pop(job.fid, None)
        if _current_reply_fid == job.fid:
            return          # 又放起来了（边合成边放）：播放器正在写这个文件，别抢
        if job.complete:
            _write_buf_file(job.fid, job.pcm())
        elif job.missing_text or job.incomplete:
            # 缺后半截（截断了还没补）：不写半截，播放器直播时落的那份也删掉，防 `cc.audio` 当整段取走（12-15）
            _drop_partial_buf_file(job.fid, "截断后被跳过", job.text)
        _forget_job(job)
    if not job.finished:
        _shelved_jobs[job.fid] = job
    try:
        asyncio.get_running_loop().create_task(_go())
    except RuntimeError:
        pass


def _drop_item(item) -> bool:  # noqa: ANN001
    """【consumer】这一条要不要不播直接丢：用户暂停时发新消息之前入队的，或者被点名跳过的。"""
    global _drop_before
    db = _drop_before
    old = db is not None and item.enqueue_time <= db
    if db is not None and not old:
        _drop_before = None          # 队列是先进先出的：碰到第一条新的，旧的就都过去了
    if not item.is_reply:
        return old
    why = "用户发了新消息之前排着的" if old else _skip_fids.get(item.fid, "")
    if not why:
        return False
    _skip_fids.pop(item.fid, None)
    log.info("TTS 不播 fid=%s：%s（整段音频照样在 App 上，可重播）", item.fid, why)
    if why == "下一节":
        _finish_cards(item.fid, "下一节", stop=False)
    else:
        _finish_cards(item.fid, "这段不播了", stop=True)
    job = item.job
    try:
        from . import livekit_out
        livekit_out.publish_reply_turn(item.fid, getattr(job, "seq", 0), "skip")
    except Exception:
        log.debug("通知 App 失败", exc_info=True)
    if job is not None:
        _complete_buf_later(job)
    _refresh_state_queue()
    return True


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


async def regenerate_reply_pcm(text: str) -> bytes:
    """【任意 loop】把一段回复现合成一遍（App 点「重新生成」，`app_audio.cc.audio.regen`），
    完整合成出来才返回 48k/立体声/s16 PCM，缺字返回 b""（缺字的不给，同 12-15「不完整不推」）。
    走跟正式回复一样的分批、并批、兜底；用一个不登记的流水线实例，不占正式回复的合成名额。"""
    from ..playback import tts_pipeline as _tp
    job = _tp.SynthJob("regen", text, 0, "")
    _tp.SynthPipeline(_synth_job_stream).run_now(job)
    await job.wait()
    if job.complete:
        return job.pcm()
    log.warning("重新生成没合成全（%s）：%d 字", job.reason or job.state, len(text))
    return b""


_current_speak_task: "asyncio.Task | None" = None

#: 正在念的提示音 / 开场白（没有 fid，`_skip_fids` 认不到它）要给用户点的重播 / 继续让路。每条开念前清零。
#: 2026-12-22 16:08 真机：开场白念着时点搁置的气泡，等它念完 6 秒才出声，Chris 以为没点上、又连点两下重播。
_yield_transient: bool = False


async def _speak_consumer():
    """单 consumer loop: 从队列取 item，串行生成+播放。

    reply 入队时已清洗过期 hint (生产者侧)，consumer 这边再做一次兜底：
    取到 reply 时把队列里剩余 hint 也清掉（防 put 和 flush 之间的竞态窗口）。
    """
    global _current_speak_task
    import time as _time
    while True:
        item = await _speak_queue.get()
        if _drop_item(item):
            continue
        if item.is_reply:
            _flush_hints_from_queue()
        queue_wait = (_time.monotonic() - item.enqueue_time) * 1000 if item.enqueue_time else 0
        # 丢弃过期的 hint（工具提示），但 reply（正文内容）永不丢弃。
        # 用户暂停播放时，当前 _do_speak 会阻塞，reply 在队列中等待可能超过 8s。
        # 如果丢弃 reply，用户恢复后就听不到正文了。
        if queue_wait > 8000 and not item.is_reply:
            log.info("TTS 丢弃过期 hint (%.0fms): %s", queue_wait, item.text[:30])
            continue
        if queue_wait > 50:
            log.info("TTS 排队等待: %.0fms, %s", queue_wait, item.text[:30])
        global _reply_in_flight, _yield_transient
        try:
            _current_speak_task = asyncio.current_task()
            _reply_in_flight = item.is_reply
            _yield_transient = False
            if item.replay:
                await _play_replay(item.fid, item.start_pos)
            else:
                await _do_speak(item.text, item.fid, backend=item.backend)
        except asyncio.CancelledError:
            # 故意吞：barge-in（clear_buffer）cancel 的就是本 consumer 任务自己（_current_speak_task
            # ＝ current_task()），吞掉后接着取下一条。进程退出时 loop 直接收掉，不靠这里传播。
            log.info("TTS _do_speak 被 cancel (barge-in): %s", item.text[:30])
        except Exception:
            log.exception("_speak_consumer: _do_speak 异常")
        finally:
            _current_speak_task = None
            _reply_in_flight = False


# 路径 B（LiveKit `AgentSession.say`）此刻在不在播正式回复。
#
# ⚠️ **必须单独记一位。** `_reply_in_flight` 只反映路径 A（统一播放器）——
# 而飞书文字 voice mode 的最终回复**只走路径 B**。
# 不记这一位的话，`hint_allowed()` 在正式回复播着的时候仍然返回 True，
# 闸门形同虚设 —— 这正是 2026-09-22 那个「长回复被步骤提示打断」的真因。
_broadcast_reply_in_flight: bool = False


def set_broadcast_reply(active: bool) -> None:
    """路径 B 开始/结束播正式回复。**必须配 try/finally 用**，
    漏掉 False 的话中间播报会被永久静音，而那是个静默故障。"""
    global _broadcast_reply_in_flight
    _broadcast_reply_in_flight = active


def hint_allowed() -> tuple[bool, str]:
    """现在放一句「中间步骤」的低优先级语音，合适吗。

    返回 `(允许吗, 不允许的原因)` —— 原因是给日志用的，别丢掉。

    ## 为什么要把这个判断**暴露出来**

    这条规则本来只活在 `_enqueue_speak` 里面，而它只管得住**一条**语音通路
    （统一播放器那条）。飞书 voice mode 的中间播报其实是**双发**：

        路径 A  `stream_speak_text(text)`        → 统一播放器（本模块，有闸门）
        路径 B  `voice_io.say_to_user(...)`      → LiveKit AgentSession.say
                                                   **完全没有这道闸门**

    两条队列互相不知道对方在播什么。所以「长回复正在播的时候蹦出一句
    『我看看啊』」这种事，路径 A 挡得住，**路径 B 挡不住** ——
    而它们最终进的是同一双耳朵。

    ⇒ Chris 2026-09-22 08:25：「不要让这个 step 中间步骤的语音输出
       打断那个长的最终结果的输出。」

    ⇒ 判断逻辑只此一份，**两条路径都来问它**。
       复制一份到飞书那边迟早会分叉，而分叉的表现是
       「有时候挡得住有时候挡不住」，最难查。
    """
    # 暂停先判：暂停着时 `_reply_in_flight` 也是真的（那段卡在 wait_playout 里等继续），
    # 先判它日志会说「正在播」，其实没出声。两种都不放行，只是原因写对。
    if is_paused_for_user():
        return False, "用户暂停着"
    if _reply_in_flight:
        return False, "正式输出正在播（播放器）"
    if _broadcast_reply_in_flight:
        return False, "正式输出正在播（LiveKit broadcast）"
    if _has_pending_reply():
        return False, "正式输出在队列里排着"
    return True, ""


async def _enqueue_speak(text: str, fid: str = "", backend: str = ""):
    """sidecar loop 内: 把 TTS 请求入队。

    两条优先级规则（2026-09-16 现场定的）：

    · **hint 是填空用的，低优先级** ——&nbsp;正式回复正在播、或者还在队列里排着，
      hint 就**直接丢掉，不入队**。它存在的意义是「别冷场」，而这会儿根本没冷场。
    · **reply 之间严格排队** ——&nbsp;单 consumer ＋ `wait_playout` 已经保证了，
      这里只负责在 reply 入队时把过期 hint 清掉。
    """
    is_reply = bool(fid)
    if not is_reply:
        ok, why = hint_allowed()
        if not ok:
            log.info("TTS 丢弃 hint（%s）: %s", why, text[:30])
            return
    job = None
    if is_reply:
        _flush_hints_from_queue()
        job = _submit_reply_job(text, fid, backend)
    import time as _time
    _speak_queue.put_nowait(_SpeakItem(text=text, fid=fid, is_reply=is_reply,
                                       enqueue_time=_time.monotonic(), backend=backend,
                                       job=job))
    if is_reply:
        _refresh_state_queue()
    tag = "reply" if is_reply else "hint"
    log.debug("TTS 入队 (%s, qsize=%d): %s", tag, _speak_queue.qsize(), text[:30])


def _publish_reply_text_now(text: str, fid: str, turn_log: str | None) -> None:
    """播放器收下一条完整回复（有 fid）的那一刻，文字立刻进 App 聊天框（`ccr-<fid>`）。

    **不等轮到它念**（2026-12-14，Chris：「声音归声音，文字归文字，不能因为还没轮到它发声，
    就连文字也不推。」）。原来在 `_do_speak` 开播时才发，而 `_do_speak` 是单 consumer 串行的：
    12-14 15:30:31 那段回复的第 2 批 Gemini 连回 0 字节、Qwen3 兜底 120 秒连不上，
    一段卡了 258 秒，后面五条回复（15:30:35 / 39、15:31:33 / 35、15:32:10）的文字跟着在队里压了 4 分多钟。

    声音照旧排队按顺序念；App 先画气泡，等这段开播（`cc.playback.progress` 的 fid 对上）
    或整段音频到了（`cc.reply-audio`）再亮播放控制。LiveKit 不在线也调（先记聊天影子）。
    """
    if not fid:
        return
    try:
        from . import livekit_out
        # 播放器收下了 ⇒ 这一行进了 TTS（影子 spoken=true）
        livekit_out.publish_reply_text(text, fid, log=turn_log, queued=True, spoken=True)
    except Exception:
        log.debug("回复文字发 App 失败", exc_info=True)


def stream_speak_text(text: str, fid: str = "", backend: str = "",
                      turn_log: str | None = None, display: str | None = None,
                      publish_text: bool = True, feishu_card: bool = True) -> bool:
    """【飞书/LiveKit 线程调用】流式直生 TTS 推给**所有在线出口**念。线程安全。

    一个出口都不在线 / sidecar 未启动 → 静默返回 False (不主动建连, 不费劲)。
    fire-and-forget: 立即返回, 不阻塞调用方。
    backend: 指定 TTS 后端 (gemini/cloud_tts；老的 qwen3 当 gemini)，空=用默认。
    fid 非空时把整段音频落盘到 _buf_path(fid), 供后续重播。

    **闸门看 LiveKit 连没连。** 2026-09-14 之前只认 Discord 语音频道，「Discord 没连」
    会把 LiveKit 房间里的听众一起挡在外面；Discord 语音 2027-01-02 归档后只剩 LiveKit 这一路。
    真正的权威判断在 `_do_speak` / `_play_job` 开头（数 `playback.outlets()`），
    一个出口都没有仍然会提前返回。

    `publish_text=False`（讲课投屏分段，`closecrab/ui/card_timing.py`）：照样入队、马上开始合成，但文字先不推，
    由调用方在前一段播完时推；`feishu_card=False`：不挂飞书语音进度卡（同一条回复只挂第一段那张）。
    """
    if not text or not text.strip():
        return False
    # 看的是语音线程的循环。2026-12-09 之前这里还要求 Discord 客户端在，Discord 一关，
    # LiveKit 也跟着收不到。
    loop = _sidecar_loop
    if loop is None or loop.is_closed():
        return False
    from . import livekit_out
    if not livekit_out.is_connected():
        return False
    if _speak_queue is None:
        return False
    try:
        asyncio.run_coroutine_threadsafe(_enqueue_speak(text, fid, backend=backend), loop)
    except Exception:
        log.exception("stream_speak_text 跨线程调度失败")
        return False
    # 收下了：文字现在就发，不等排到它念（见 `_publish_reply_text_now`）。
    # `turn_log`：这段属于哪一轮（空串＝不属于任何一轮，None＝调用方不知道），随文字一起给 App。
    # `display`：给 App 看的完整回复（含代码块 / 表格，2026-12-21）；没给就用念的这份。
    if publish_text:
        _publish_reply_text_now(display if display and display.strip() else text, fid, turn_log)
    try:
        if fid and feishu_card and _feishu_ref is not None and _feishu_loop is not None and _feishu_chat_id:
            _notify_feishu_voice_card(fid)
    except Exception:
        # 已经入队、文字也发了：飞书那张进度卡片挂不上不改「收下了」—— 否则调用方会再补发一遍文字。
        log.exception("飞书语音进度卡片挂不上 fid=%s", fid)
    return True


async def wait_voice_idle(timeout: float = 180.0, *, poll: float = 0.25) -> float:
    """【飞书线程调用】等当前播报真的播完。返回实际等了多少秒。

    ## 为什么需要它：`stream_speak_text` 是 fire-and-forget

    发语音那条路是故意不阻塞的 —— 调用方发完文字就走，让声音自己慢慢念。
    平时没问题，**但进程要退出的时候就致命了**：一条两分钟的播报刚生成完
    第一批，进程没了，用户听到一句半就断。

    2026-09-17 实测：自重启在 `TTS 分批: 561c → 5 批` 之后 **4 毫秒**
    就 `loop.stop()`，那条播报连第一批都没生成完。而「重启前那条回复」
    恰恰是最长的一类（要交代改了什么、为什么重启），**最需要被听完的
    那一条，是最必然被切掉的那一条。**

    ## 判据

    三个都满足才算闲下来：队列空、没有 `_do_speak` 在跑、播放器不在放。
    并且要**连续两次采样都满足** —— 队列 `get()` 出来到 `_current_speak_task`
    赋值之间有一个窗口，只看一次会正好从那个缝里穿过去。

    **用户暂停着也算闲**（2027-01-01）：暂停 ＝ 整个队列停住，`_play_job` 卡在
    `wait_playout` 里等用户按继续 / 跳过 / 发新消息，`_current_speak_task` 一直非空。
    那一刻没有声音，等多久都不会自己播完 —— 小爱同学 03:20 被 App 打断暂停后没人按继续，
    06:01 自重启就白等满了上限。

    超时就返回，**不会永远挡着退出** —— 宁可切掉尾巴也不能让进程卡死。
    上限 180s 只在真的在出声时才会碰到（暂停已经不算），够一条长回复念完。
    """
    import time as _t

    started = _t.monotonic()
    clean = 0
    while _t.monotonic() - started < timeout:
        if is_paused_for_user():
            log.info("等语音播完：用户暂停着，没有在出声，不等了")
            break
        q = _speak_queue
        queued = q.qsize() if q is not None else 0
        speaking = _current_speak_task is not None
        try:
            prog = get_playback_progress()
        except Exception:
            log.debug("读播放进度失败，按没在播算", exc_info=True)
            prog = None
        playing = bool(prog and prog[2])       # prog = (played, total, active, fid)

        if not queued and not speaking and not playing and not _tts_active:
            clean += 1
            if clean >= 2:
                break
        else:
            clean = 0
        await asyncio.sleep(poll)

    waited = _t.monotonic() - started
    if waited >= timeout:
        log.warning("等语音播完超时 (%.0fs)，仍继续 —— 尾巴会被切掉", waited)
    elif waited > 1.0:
        log.info("等语音播完: %.1fs", waited)
    return waited


_ipc_server = None


def _ipc_sock_path(bot_name: str) -> str:
    return f"/tmp/closecrab-voice-{bot_name}.sock"


async def _start_ipc_listener(bot_name: str):
    """Unix socket 入口：本机外部进程把一行 JSON 推进直播流。

    watch-task 探针是独立进程，拿不到 sidecar 的 in-process 队列，只能走这里。
    协议: 请求 {"text": "...", "fid": "", "backend": ""} 一行；响应 {"ok": bool} 一行。
    fid 非空 → 按 reply 入队（不会因排队超时被丢、也不会被后来的 reply 冲掉），
    结论类播报该带上；状态类播报留空当 hint，过期被丢是对的。
    """
    global _ipc_server
    import json as _json

    path = _ipc_sock_path(bot_name)
    try:
        os.unlink(path)
    except OSError:
        pass

    async def _handle(reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=5)
            payload = _json.loads(raw.decode("utf-8"))
            text = (payload.get("text") or "").strip()
            ok = False
            # 闸门跟 stream_speak_text 一致：LiveKit 在线（Discord 语音 2027-01-02 归档）。
            from . import livekit_out
            if text and _speak_queue is not None and livekit_out.is_connected():
                await _enqueue_speak(text, str(payload.get("fid") or ""),
                                     backend=payload.get("backend", ""))
                ok = True
            writer.write((_json.dumps({"ok": ok}) + "\n").encode())
            await writer.drain()
        except Exception:
            log.exception("voice IPC 处理失败")
        finally:
            try:
                writer.close()
            except Exception:
                log.debug("关 IPC 连接失败（忽略）", exc_info=True)

    try:
        _ipc_server = await asyncio.start_unix_server(_handle, path=path)
        os.chmod(path, 0o600)
        log.info("voice IPC listener 已启动: %s", path)
    except Exception:
        log.exception("voice IPC listener 启动失败 (不影响 TTS 主路径)")


def _notify_feishu_voice_card(fid: str):
    """通知飞书发语音控制卡片 (复用已有的 _build_voice_control_card)。"""
    feishu = _feishu_ref
    feishu_loop = _feishu_loop
    open_id = _feishu_open_id
    chat_id = _feishu_chat_id
    if not feishu or not feishu_loop or not chat_id:
        return
    feishu._voice_cards[fid] = "pending"  # 占位防飞书 on_bot_speech 再发一张（BotCore 念完会通知它）
    import asyncio
    async def _send_card():
        try:
            card = feishu._build_voice_control_card(open_id, chat_id, fid=fid)
            card_id = await feishu._async_send_card_with_id(chat_id, card)
            if card_id:
                feishu._voice_cards[fid] = card_id
                asyncio.create_task(
                    feishu._register_voice_card(fid, card_id, open_id, chat_id)
                )
        except Exception:
            log.exception("Discord→飞书 语音控制卡片发送失败")
    feishu_loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_send_card()))


# ─── 播放控制：五个按钮统一走 playback，三路一起动 ──────────────────────────
#
# 这五个函数的名字和签名一个没改 —— 飞书那边照旧调，只是背后从「只对 Discord
# 管用的 vc.pause / vc.play」换成了统一播放器。跨线程调度也不用了：播放器自己
# 是线程安全的，控制方法可以从任意线程直接调。


def interrupt_playback() -> None:
    """barge-in：用户开口了，三路一起闭嘴。

    原来各处 barge-in 是清 Discord 持久 source 的队列（Discord 语音 2027-01-02 归档）。现在位置在播放器手里，光清出口队列它下一帧又会把后面的音频读出来接着
    播，所以必须停播放器本身。
    """
    global _tts_interrupted
    _tts_interrupted = True
    try:
        from ..playback import output as playback
        playback.stop()
    except Exception:
        log.debug("停播放器失败", exc_info=True)


def barge_in(reason: str = "") -> None:
    """新一轮用户输入到了 —— 停播 **并且** 清空还没播的队列。线程安全。

    `interrupt_playback()` 只停「正在播的那一段」。停完队列里排着的下一条立刻顶
    上来，听感上还是上一轮的声音，所以必须连队列一起清，这一轮才算真的翻篇。

    为什么要单独有这个函数：清队列那套逻辑原本只长在
    `_DiscordAudioOutput.clear_buffer()` 里 —— 那是 LiveKit AgentSession 的出口
    对象，**只有开着语音通话才存在**。飞书语音消息走的是另一条路
    （STT → BotCore → `stream_speak_text`），一路上没有任何地方碰得到这个队列，
    于是上一轮的回复会一直排着队，等用户说完下一句才轮到它播。

    出口那一半（`playback.stop`）线程安全，直接调；队列那一半属于 sidecar 自己的
    loop，跨线程只能 `call_soon_threadsafe` 送进去。
    """
    interrupt_playback()
    loop = _sidecar_loop
    if loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(_drain_speak_queue, reason)
    except RuntimeError:
        log.debug("sidecar loop 已关，跳过清队列", exc_info=True)


def _drain_speak_queue(reason: str = "") -> None:
    """【sidecar loop 内】cancel 正在念的那条 + 丢掉队列里剩下的全部。"""
    task = _current_speak_task
    if task is not None and not task.done():
        task.cancel()
    dropped = 0
    if _speak_queue is not None:
        while not _speak_queue.empty():
            try:
                _it = _speak_queue.get_nowait()
                dropped += 1
                if getattr(_it, "fid", "") and getattr(_it, "is_reply", False):
                    _finish_cards(_it.fid, "打断，队列清空")
            except asyncio.QueueEmpty:
                break
    cancelled = _cancel_reply_jobs(reason or "barge-in")
    _refresh_state_queue()
    log.info("barge-in(%s): 停播 + 丢弃队列 %d 条 + 取消合成 %d 段", reason or "?", dropped, cancelled)


def is_voice_loop_running() -> bool:
    """语音线程（说话队列 / TTS / 喂播放器跑的那个循环）活着没。"""
    loop = _sidecar_loop
    th = _sidecar_thread
    return bool(loop is not None and not loop.is_closed()
                and th is not None and th.is_alive())


from ..speech.tts_config import apply_tts_voice, tts_voice  # noqa: F401  (对外保持原有导入路径)


_voice_loop_lock = threading.Lock()


def start_voice_loop(bot_name: str = "") -> threading.Thread | None:
    """起语音线程：事件循环 + 说话队列 + consumer + 本机 IPC 入口。幂等。

    2026-12-09 之前这条线程跟 Discord 绑在一起起，Discord 一关它就不存在，LiveKit 也跟着没声；
    Discord 语音 2027-01-02 归档后它是唯一的语音线程。

    `BotVoiceClient.start()` 开机就调。返回线程对象；循环起不来返回 None。
    """
    global _sidecar_thread
    with _voice_loop_lock:
        if is_voice_loop_running():
            return _sidecar_thread

        ready = threading.Event()

        def _run():
            global _sidecar_loop, _speak_queue, _speak_consumer_task
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            _speak_queue = asyncio.Queue()
            _speak_consumer_task = loop.create_task(_speak_consumer())
            if bot_name:
                loop.create_task(_start_ipc_listener(bot_name))
            _sidecar_loop = loop
            loop.call_soon(ready.set)
            log.info("语音线程已启动（说话队列 + TTS consumer）")
            try:
                loop.run_forever()
            except Exception:
                log.exception("语音线程事件循环崩溃")
            finally:
                _sidecar_loop = None
                try:
                    loop.close()
                except Exception:
                    log.debug("关闭语音线程事件循环失败（忽略）", exc_info=True)
                log.warning("语音线程已退出")

        thread = threading.Thread(target=_run, daemon=True, name="voice-sidecar-loop")
        _sidecar_thread = thread
        thread.start()
        if not ready.wait(timeout=5.0):
            log.error("语音线程 5s 内没就绪")
            return None
        return thread

