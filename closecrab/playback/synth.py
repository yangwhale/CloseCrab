"""TTS 合成：把一段文字按 `batching` 的计划分批交给 Gemini TTS，流式吐出 48k / 立体声 / s16 PCM；
失败按批拆小重试、最后退到 Cloud TTS（`speech.cloud_tts`）。合成结果按文字缓存在 `replay_buf`。

旧路径 `closecrab.voice.discord_voice_sidecar` 是指到这里的兼容壳（已部署的 `lecture-voice` skill 副本用 `_gemini_tts_stream`）。
"""

import asyncio
import audioop
import logging

from ..speech import cloud_tts
# apply_tts_voice 本文件不用：旧路径 voice.discord_voice_sidecar 的壳指到这里，照旧能从那里导入它。
from ..speech.tts_config import apply_tts_voice, tts_voice  # noqa: F401
from . import replay_buf, tts_pipeline
from .batching import (_EMPTY_MERGE, _FALLBACK_FINISH, _MAX_SPLIT_DEPTH, _MERGE_ON_EMPTY_MAX_SPEAKABLE,
                       _is_truncated_finish, _plan_tts_batches, _speakable_len, _split_batch_text,
                       _strip_emotion_tags)

log = logging.getLogger("closecrab.discord_voice_sidecar")


# ─── 流式直生路径 (替代文件式 speak_text, 低延迟) ──────────────────────────
# 不调 tts-generate.py skill / 不落盘 ogg / 不用 ffmpeg。直接学 livekit 那套
# 流式调 Gemini TTS (gemini_tts.py 同 model/voice/config), 边收 24kHz PCM 边
# resample 到 Discord 要的 48kHz stereo, 边推给一个流式 AudioSource。首帧延迟
# = Gemini 首个 chunk 到达 (~0.9s), 而非"等整段生成完"。


def config_for_text(config, text: str, model: str):
    """转发到 gemini_tts.config_for_text（懒导入，跟本模块其它 gemini_tts 用法一致）。"""
    from ..speech.gemini_tts import config_for_text as _cft
    return _cft(config, text, model)


_tts_client_per_loop: dict = {}  # per-event-loop genai client (aiohttp session 绑定 loop)

async def _generate_batch_pcm(client, model, config, batch: str, voice: str,
                              idx: int, total: int, depth: int = 0,
                              merge_ok: bool = False) -> tuple[bytes, str]:
    """生成单个 batch 的完整 48kHz stereo PCM (含缓存检查 + retry + Cloud TTS 兜底)。

    Gemini 回 0 字节时**不原样重试**（同一段文本重试从来没救回来过，见 `_MIN_SOLO_SPEAKABLE`）：
    - `merge_ok`（后面还有下一批）而且这批短 → 立刻回 `(b"", _EMPTY_MERGE)`，调用方并到下一批重合成；
    - 否则去掉情绪标签再试一次（换了输入才有意义），还不行走 Cloud TTS 兜底。
    出异常（网络 / 限流）照旧原样重试。"""
    cached = replay_buf._cache_get_pcm(batch, voice)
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
                            replay_buf._cache_save_pcm(batch, voice, out)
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
            replay_buf._cache_save_pcm(batch, voice, stereo)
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
            cached = replay_buf._cache_get_pcm(batch, voice)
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
                        async for stereo in cloud_tts._cloud_tts_stream(batch):
                            pcm_accum.append(stereo)
                            tts_pipeline.beat()
                            _acc(len(stereo))
                            yield stereo
                    except Exception as e:  # noqa: BLE001
                        log.error("TTS 批 #%d/%d Cloud TTS 兜底出错: %s", idx + 1, n, e)
                full_stereo = b"".join(pcm_accum)
                if full_stereo and not used_fallback:
                    # 兜底的声音跟 Gemini 不一样：不写缓存，下次同一句还让 Gemini 先试。
                    replay_buf._cache_save_pcm(batch, voice, full_stereo)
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


async def _fallback_tts_pcm(text: str, tag: str = "") -> bytes:
    """Gemini 合成不出来时的兜底：Cloud TTS 整段念完，返回 48k/立体声/s16 PCM；也失败返回 b""。
    `_cloud_tts_stream` 自己吞异常（只记日志），这里再兜一层，保证兜底本身不会把合成函数弄崩。"""
    out: list[bytes] = []
    tts_pipeline.beat(f"{tag} 兜底 Cloud TTS".strip())
    try:
        async for stereo in cloud_tts._cloud_tts_stream(text):
            out.append(stereo)
            tts_pipeline.beat()
    except Exception as e:  # noqa: BLE001
        log.error("TTS %s Cloud TTS 兜底出错: %s", tag, e)
    pcm = b"".join(out)
    if not pcm:
        log.error("TTS %s Cloud TTS 兜底也没出声（%dc）", tag, len(text))
    return pcm

