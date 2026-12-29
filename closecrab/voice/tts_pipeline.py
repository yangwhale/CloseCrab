"""回复语音的合成流水线：回复一入队就开始合成，不等前一段播完（2026-12-14）。

原来 `_speak_consumer` 是「合成一段 → 播完 → 再合成下一段」：第 N 段的合成要等第 N-1 段**播完**。
12-14 15:30 一段 TTS 卡了 258 秒（Gemini 连回 0 字节、Qwen3 兜底连不上），后面所有段的合成和
完整音频推送全被压住。设计见 `docs/voice-reply-pipeline.md`。

这里只管**合成**，不碰播放、不碰 LiveKit —— 纯 asyncio，能拿假的合成函数离线测透：

- `SynthJob`：一段回复的合成结果。块随到随存，`chunks()` 可以边合成边读（轮到它播而还没合成完时，
  播放那边就这样读 —— 首字延迟跟原来一样）。
- `SynthPipeline`：同时最多 `concurrency` 段在合成（按提交顺序拿名额，`asyncio.Semaphore` 是 FIFO 的），
  每段有**看门狗**（多久没有**进展**算卡住，见下）和**总时限**，超了只截这一段。
  `cancel_all()` 给打断用：所有没合成完的一起取消。

## 看门狗看的是「进展」，不是「新音频」（2026-12-15）

12-15 00:37 / 00:44 两次：某一批 Gemini 返回 `finish=OTHER`（截断），合成函数把它劈成两半串行重合成，
劈开那一批的音频要等两半都合成完才交出来 —— 其间 20 多秒没有新音频，旧看门狗（20 秒没新音频＝卡死）
把它判死，已经出来的前半截当成整段，后面的文字悄悄丢了。其实那 20 多秒里 Gemini 一直在回字节。

现在合成函数通过 `beat()` 报进展（每次调 API、每收到一块 API 数据、劈开、重试、并批、兜底 Cloud TTS），
看门狗只在**什么进展都没有**时才判卡住；阈值分两档：

- **前台**（`readers > 0`：轮到这段了，播放那边正 `chunks()` 等着它）：`stall_s`＝20 秒没进展。
  正常每批 TTFB 0.5–1 秒、最长约 7.8 秒，之后数据连续到；重试退避最多 2 秒。20 秒≈最坏 TTFB 的 2.5 倍。
- **后台**（预合成、还没轮到、没人等）：`stall_bg_s`＝3 倍（60 秒）。只为兜住 gRPC 流真挂死，宁宽勿误杀。
- 总时限：前台 `hard_s(text)`（60 秒＋每字 0.3 秒），后台再翻倍。正常合成约 0.05 秒/字＋每批 0.6 秒，
  713 字约 40 秒；前台 274 秒已是 7 倍余量，劈开＋重试都放得下。

## 不再悄悄丢字（2026-12-15）

合成函数用 `plan(pieces)` 报它把文本切成了哪几批、`piece_done(i)` 报第 i 批的音频已经全部交出。
截断（看门狗 / 总时限 / 异常 / 某批彻底合成不出来）时：已合成完的批照常用（不完整的半批丢掉，
续上时从这一批开头重念），没合成的文字记在 `job.missing_text`（从第 `job.missing_from` 字起）。
`job.complete` 为假 —— 不提前推给 App、不让 App 本地播；轮到它时播放那边（`discord_voice_sidecar._play_job`）
走直播流、用 `run_now()` 从断点接着合成，念到最后一个字，补完后再把完整音频推给 App。

合成完 / 失败都会调 `on_done(job)`（在合成任务里、同一个 loop 上）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import AsyncIterator, Awaitable, Callable

log = logging.getLogger("closecrab.voice.tts_pipeline")

#: 48 kHz / 立体声 / s16 —— 跟落盘 PCM 一个格式。
BYTES_PER_SEC = 48000 * 2 * 2

#: 同时合成几段。Gemini TTS 限流按并发算，2 段已经能让后面的段远远跑在播放前面
#: （实测合成约 3 倍实时：75 秒的音频 21.7 秒合成完）。
DEFAULT_CONCURRENCY = 2
#: 前台（轮到它、有人在等）多久没有**进展**算卡住。进展＝新音频、或合成函数 `beat()`
#: （调 API / 收到 API 数据 / 劈开 / 重试 / 回退）。正常进展间隔 ≤ 一次 TTFB（0.5–7.8 秒）＋退避（≤2 秒）。
DEFAULT_STALL_S = 20.0
#: 后台（预合成、没人等）相对前台放宽的倍数：20 → 60 秒。
BG_STALL_FACTOR = 3.0
#: 后台总时限相对前台放宽的倍数。
BG_HARD_FACTOR = 2.0

import contextvars  # noqa: E402

#: 当前在合成的那一段。`_produce` 在合成任务里设上，合成函数（以及它建的子任务，contextvars 会复制）
#: 用模块级的 `beat()` / `plan()` / `piece_done()` 报进展，不用改合成函数的签名。
_current_job: contextvars.ContextVar = contextvars.ContextVar("tts_pipeline_job", default=None)


def tracking() -> bool:
    """当前是不是在流水线的合成任务里（合成函数据此决定「某批合成不出来」时是跳过还是停下报断点）。"""
    return _current_job.get() is not None


def beat(note: str = "") -> None:
    """合成函数报进展：看门狗重新计时。不在流水线里调是空操作。"""
    j = _current_job.get()
    if j is not None:
        j.beat(note)


def plan(pieces) -> None:  # noqa: ANN001
    """合成函数报它把文本切成了哪几批（按顺序；拼起来就是要念的全部文字）。"""
    j = _current_job.get()
    if j is not None:
        j.set_plan(pieces)


def piece_done(i: int, pending: int = 0) -> None:
    """合成函数报第 i 批（0 起）的音频已经全部交出去了。`pending`：这批还有多少字节正要 yield
    （先报再 yield 时用，算断点时把它算进已完成的部分）。"""
    j = _current_job.get()
    if j is not None:
        j.piece_done(i, pending)


def default_hard_s(text: str) -> float:
    """一段的总时限：60 秒起，每个字再给 0.3 秒（438 字的回复实测 21.7 秒合成完，留足余量）。"""
    return 60.0 + 0.3 * len(text or "")


# 合成状态
PENDING = "pending"       # 还没拿到名额
RUNNING = "running"
DONE = "done"             # 合成完，有音频
FAILED = "failed"         # 失败 / 超时 / 0 字节 —— 「无语音」
CANCELLED = "cancelled"   # 被打断取消


class SynthJob:
    """一段回复的合成任务。只在一个 event loop 里用。"""

    def __init__(self, fid: str, text: str, seq: int, backend: str = "") -> None:
        self.fid = fid
        self.text = text
        self.seq = seq
        self.backend = backend
        self.state = PENDING
        self.reason = ""          # 失败原因（日志 / 测试用）
        self._chunks: list[bytes] = []
        self._nbytes = 0
        self._changed = asyncio.Event()
        self._finished = asyncio.Event()
        self.task: asyncio.Task | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        # 看门狗
        self.last_progress = time.monotonic()
        self.last_note = ""
        self.readers = 0          # 正在 chunks() 读它的人数 ＞0 ＝ 前台（轮到它、有人在等）
        # 断点
        self.pieces: list[str] | None = None
        self.done_pieces = 0
        self.done_nbytes = 0
        self.missing_text = ""    # 没合成出来、轮到时要接着合成的文字（空＝没缺或不知道缺哪）
        self.missing_from = 0     # missing_text 从（切批后的）第几个字开始
        self.incomplete = False   # 被截断了，但合成函数没报切批，不知道缺哪 —— 补不了，这段不推 App
        # 每批从第几个字节开始（卡片按播放时机推用，`closecrab/ui/card_timing.py`）
        self.plan_ver = 0         # 每 `set_plan` 一次 +1（断点续合成会重新切批）
        self.plan_base = 0        # 这次切批时已有的字节数（第 0 批的开头）
        self.piece_end_bytes: dict[int, int] = {}

    # ── 写（合成任务那边） ──
    def _add(self, pcm: bytes) -> None:
        if not pcm:
            return
        self._chunks.append(pcm)
        self._nbytes += len(pcm)
        self.beat()
        self._wake()

    def beat(self, note: str = "") -> None:
        self.last_progress = time.monotonic()
        if note:
            self.last_note = note

    def set_plan(self, pieces) -> None:  # noqa: ANN001
        self.pieces = [str(x) for x in pieces]
        self.done_pieces = 0
        self.done_nbytes = self._nbytes
        self.plan_ver += 1
        self.plan_base = self._nbytes
        self.piece_end_bytes = {}
        self.beat(f"切成 {len(self.pieces)} 批")

    def piece_done(self, i: int, pending: int = 0) -> None:
        if self.pieces is None:
            return
        self.done_pieces = max(self.done_pieces, min(i + 1, len(self.pieces)))
        self.done_nbytes = self._nbytes + max(0, pending)
        self.piece_end_bytes[i] = self.done_nbytes
        self.beat(f"批 #{i + 1}/{len(self.pieces)} 交完")

    def piece_start_s(self, i: int) -> float | None:
        """第 i 批（0 起）在这段音频里从第几秒开始；它前面的批还没合成完 ⇒ None。
        并进下一批的那批（太短、0 字节）没有自己的 `piece_done`，它的开头就是下一批的开头 —— 前面的批都交完
        （`done_pieces >= i`）就算得出来。"""
        if self.pieces is None or i < 0:
            return None
        if i > 0 and self.done_pieces < i:
            return None
        ends = [b for j, b in self.piece_end_bytes.items() if j < i]
        return max([self.plan_base] + ends) / BYTES_PER_SEC

    def _trim(self, n: int) -> None:
        """只留前 n 字节（截断时丢掉没念完的半批：续上时从这一批开头重念）。"""
        if n >= self._nbytes:
            return
        keep, acc = [], 0
        for c in self._chunks:
            if acc + len(c) <= n:
                keep.append(c)
                acc += len(c)
            else:
                if n - acc > 0:
                    keep.append(c[: n - acc])
                    acc = n
                break
        self._chunks = keep
        self._nbytes = acc

    def _finish(self, state: str, reason: str = "") -> None:
        if self._finished.is_set():
            return
        self.state = state
        self.reason = reason
        self.finished_at = time.monotonic()
        self._finished.set()
        self._wake()

    def _wake(self) -> None:
        self._changed.set()

    # ── 读 ──
    @property
    def finished(self) -> bool:
        return self._finished.is_set()

    @property
    def ok(self) -> bool:
        """合成完、而且有音频。"""
        return self.state == DONE and self._nbytes > 0

    @property
    def complete(self) -> bool:
        """合成完、有音频、而且一个字都没缺 —— 只有这种才提前推给 App、才让 App 本地播。"""
        return self.ok and not self.missing_text and not self.incomplete

    @property
    def nbytes(self) -> int:
        return self._nbytes

    @property
    def duration(self) -> float:
        return self._nbytes / BYTES_PER_SEC

    def pcm(self) -> bytes:
        return b"".join(self._chunks)

    async def wait(self) -> None:
        await self._finished.wait()

    async def chunks(self, stop: Callable[[], bool] | None = None) -> AsyncIterator[bytes]:
        """从头读所有块；还在合成就边等边读，合成结束（不管成败）就停。

        读着的时候这段算「前台」（有人在等它），看门狗用严格的那档。

        `stop` 变真就停（每 0.1 秒看一眼）：用户跳过 / 搁置这段时不等下一块 —— 一批重合成时两块之间能隔十几秒，
        2026-12-22 16:25 真机上新回复因此晚了 13 秒才出声。"""
        self.readers += 1
        try:
            async for c in self._iter_chunks(stop):
                yield c
        finally:
            self.readers -= 1

    async def _iter_chunks(self, stop: Callable[[], bool] | None = None) -> AsyncIterator[bytes]:
        i = 0
        while True:
            if stop is not None and stop():
                return
            while i < len(self._chunks):
                yield self._chunks[i]
                i += 1
            if self._finished.is_set():
                # 结束那一刻可能又进来了块（_add 后紧跟 _finish）
                while i < len(self._chunks):
                    yield self._chunks[i]
                    i += 1
                return
            self._changed.clear()
            # 清完再看一眼，防止 clear 之前刚到的那一下被吞掉
            if i < len(self._chunks) or self._finished.is_set():
                continue
            if stop is None:
                await self._changed.wait()
                continue
            try:
                await asyncio.wait_for(self._changed.wait(), 0.1)
            except asyncio.TimeoutError:
                pass


SynthFn = Callable[[SynthJob], AsyncIterator[bytes]]
DoneFn = Callable[[SynthJob], Awaitable[None] | None]


class SynthPipeline:
    """回复语音合成流水线。只在一个 event loop 里用（语音线程那个）。"""

    def __init__(self, synth: SynthFn, *, concurrency: int = DEFAULT_CONCURRENCY,
                 stall_s: float = DEFAULT_STALL_S,
                 stall_bg_s: float | None = None,
                 hard_s: Callable[[str], float] = default_hard_s,
                 on_done: DoneFn | None = None) -> None:
        self._synth = synth
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self.stall_s = stall_s
        self.stall_bg_s = stall_bg_s if stall_bg_s is not None else stall_s * BG_STALL_FACTOR
        #: 看门狗多久看一眼。不能用 `wait_for(__anext__)` 计时：超时会把合成函数取消掉，
        #: 而「前台 / 后台」「有没有 beat」都要随时重新判。
        self.poll_s = max(0.01, min(1.0, stall_s / 5))
        self._hard_s = hard_s
        self._on_done = on_done
        self._jobs: dict[str, SynthJob] = {}

    def submit(self, job: SynthJob) -> SynthJob:
        """登记并开始（拿到名额就合成）。同 fid 再提交：旧的取消、换新的。"""
        old = self._jobs.get(job.fid)
        if old is not None and not old.finished and old.task is not None:
            old.task.cancel()
        self._jobs[job.fid] = job
        job.task = asyncio.get_running_loop().create_task(self._run(job))
        return job

    def run_now(self, job: SynthJob) -> SynthJob:
        """立刻合成、不排名额、不登记、不调 on_done —— 给「轮到它播时从断点接着合成」用：
        它挡着播放队列，不能排在后台预合成的段后面。调用方负责（打断时）取消 `job.task`。"""
        job.task = asyncio.get_running_loop().create_task(self._run_unlisted(job))
        return job

    def get(self, fid: str) -> SynthJob | None:
        return self._jobs.get(fid)

    def busy(self) -> bool:
        return any(not j.finished for j in self._jobs.values())

    def cancel_all(self, reason: str = "打断") -> int:
        """打断：取消所有还没合成完的。返回取消了几段。"""
        n = 0
        for j in list(self._jobs.values()):
            if not j.finished:
                if j.task is not None:
                    j.task.cancel()
                j._finish(CANCELLED, reason)
                n += 1
        self._jobs.clear()
        return n

    def forget(self, fid: str) -> None:
        """播完了：不再记着（块留在 job 对象上，谁拿着谁还能读）。"""
        j = self._jobs.get(fid)
        if j is not None and j.finished:
            self._jobs.pop(fid, None)

    async def _run(self, job: SynthJob) -> None:
        try:
            async with self._sem:
                if job.finished:          # 排队期间被取消了
                    return
                job.state = RUNNING
                job.started_at = time.monotonic()
                await self._produce(job)
        except asyncio.CancelledError:
            job._finish(CANCELLED, "取消")
        except Exception as e:  # noqa: BLE001
            log.warning("合成失败 fid=%s: %s", job.fid, e)
            job._finish(FAILED, f"异常: {e}")
        finally:
            if job.state in (DONE, FAILED) and self._on_done is not None:
                try:
                    r = self._on_done(job)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception:  # noqa: BLE001
                    log.exception("合成完成回调出错 fid=%s", job.fid)

    async def _run_unlisted(self, job: SynthJob) -> None:
        try:
            job.state = RUNNING
            job.started_at = time.monotonic()
            await self._produce(job)
        except asyncio.CancelledError:
            job._finish(CANCELLED, "取消")
        except Exception as e:  # noqa: BLE001
            log.warning("合成失败 fid=%s: %s", job.fid, e)
            job._finish(FAILED, f"异常: {e}")

    def _watchdog(self, job: SynthJob) -> str:
        """该截了就返回原因，否则空串。"""
        now = time.monotonic()
        fg = job.readers > 0
        stall = self.stall_s if fg else self.stall_bg_s
        idle = now - job.last_progress
        where = "轮到它、有人在等" if fg else "后台预合成"
        if idle >= stall:
            last = f"，最后一次进展：{job.last_note}" if job.last_note else ""
            return f"{stall:g}s 没有新音频、也没有任何进展（{where}{last}）"
        hard = self._hard_s(job.text) * (1.0 if fg else BG_HARD_FACTOR)
        if now - (job.started_at or now) >= hard:
            return f"总时限 {hard:.0f}s 到了（{where}）"
        return ""

    async def _produce(self, job: SynthJob) -> None:
        """跑合成函数，套上看门狗和总时限；截断了就记下断点。"""
        token = _current_job.set(job)
        job.beat("开始合成")
        agen = None
        fut: asyncio.Future | None = None
        cut = ""
        try:
            agen = self._synth(job).__aiter__()
            while True:
                if fut is None:
                    # 合成函数（和它建的子任务）在这个 future 里跑，继承上面设的 _current_job。
                    fut = asyncio.ensure_future(agen.__anext__())
                done, _ = await asyncio.wait({fut}, timeout=self.poll_s)
                if fut in done:
                    f, fut = fut, None
                    try:
                        pcm = f.result()
                    except StopAsyncIteration:
                        break
                    except Exception as e:  # noqa: BLE001
                        log.warning("合成函数出错 fid=%s seq=%d: %s", job.fid, job.seq, e)
                        cut = f"异常: {e}"
                        break
                    job._add(pcm)
                # 有音频也要看总时限：一直在出声但慢得离谱的也得截。
                cut = self._watchdog(job)
                if cut:
                    break
        finally:
            _current_job.reset(token)
            if fut is not None and not fut.done():
                fut.cancel()
                try:
                    await fut
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            if agen is not None:
                try:
                    await agen.aclose()
                except Exception:  # noqa: BLE001
                    pass
        self._settle(job, cut)

    def _settle(self, job: SynthJob, cut: str) -> None:
        """合成函数结束（正常结束或被截断）：算清楚缺没缺字、缺哪些，再收尾。"""
        pieces = job.pieces
        if pieces is not None and job.done_pieces < len(pieces):
            # 有没合成完的批：被截断，或者合成函数自己在某批合成不出来时停下了。
            why = cut or f"批 #{job.done_pieces + 1}/{len(pieces)} 合成不出来"
            if job.nbytes > job.done_nbytes:
                log.info("合成截断 fid=%s：丢掉没念完的半批 %.1fs（续上时这一批从头念）", job.fid,
                         (job.nbytes - job.done_nbytes) / BYTES_PER_SEC)
                job._trim(job.done_nbytes)
            job.missing_text = "".join(pieces[job.done_pieces:])
            job.missing_from = sum(len(x) for x in pieces[:job.done_pieces])
            head = job.missing_text[:20].replace("\n", " ")
            log.warning("合成卡住 fid=%s seq=%d（%s）：已合成 %d/%d 批 %.1fs；从第 %d 字起没合成（%d 字，「%s…」），"
                        "轮到它播时走直播流从这里接着合成", job.fid, job.seq, why, job.done_pieces,
                        len(pieces), job.duration, job.missing_from, len(job.missing_text), head)
            if job.nbytes > 0:
                job._finish(DONE, f"不完整: {why}")
            else:
                job._finish(FAILED, why)
            return
        if cut:
            if pieces is None:
                # 合成函数没报切批：不知道缺哪。没出声就整段重来；出了一截只能标不完整。
                if job.nbytes > 0:
                    job.incomplete = True
                    log.warning("合成卡住 fid=%s seq=%d（%s），只有前 %.1fs，合成函数没报切批、断点不明 —— 标「不完整」",
                                job.fid, job.seq, cut, job.duration)
                    job._finish(DONE, f"不完整: {cut}")
                else:
                    job.missing_text = job.text
                    job.missing_from = 0
                    log.warning("合成卡住 fid=%s seq=%d（%s），一点音频都没有 —— 轮到它播时整段从第 0 字重新合成",
                                job.fid, job.seq, cut)
                    job._finish(FAILED, cut)
                return
            # 切批都交完了才截到（最后一批交完、生成器还没返回的那一瞬）：不缺字。
        if job.nbytes > 0:
            job._finish(DONE)
            log.info("合成完 fid=%s seq=%d: %.1fs 音频, 用时 %.1fs", job.fid, job.seq, job.duration,
                     (job.finished_at or 0) - (job.started_at or 0))
        else:
            job._finish(FAILED, "0 字节")
            log.warning("合成没出音频 fid=%s seq=%d —— 这段记「无语音」", job.fid, job.seq)
