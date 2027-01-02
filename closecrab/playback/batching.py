"""TTS 分批：把一段回复切成一批一批去合成（首批要短、后面攒大），以及合成失败时拆批、剥情感标签这些纯函数和常量。
"""

import re

from ..speech.cloud_tts import _EMOTION_TAG_RE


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
