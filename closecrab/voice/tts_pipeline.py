"""回复语音的合成流水线：回复一入队就开始合成，不等前一段播完（2026-12-14）。

原来 `_speak_consumer` 是「合成一段 → 播完 → 再合成下一段」：第 N 段的合成要等第 N-1 段**播完**。
12-14 15:30 一段 TTS 卡了 258 秒（Gemini 连回 0 字节、Qwen3 兜底连不上），后面所有段的合成和
完整音频推送全被压住。设计见 `docs/voice-reply-pipeline.md`。

这里只管**合成**，不碰播放、不碰 LiveKit —— 纯 asyncio，能拿假的合成函数离线测透：

- `SynthJob`：一段回复的合成结果。块随到随存，`chunks()` 可以边合成边读（轮到它播而还没合成完时，
  播放那边就这样读 —— 首字延迟跟原来一样）。
- `SynthPipeline`：同时最多 `concurrency` 段在合成（按提交顺序拿名额，`asyncio.Semaphore` 是 FIFO 的），
  每段有**卡死超时**（`stall_s` 秒没有新音频）和**总时限**（`hard_s(text)`），超了只废这一段。
  `cancel_all()` 给打断用：所有没合成完的一起取消。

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
#: 多久没有新音频算卡死。正常批与批之间（含首包）是 1–3 秒；Gemini 重试最多 1+2 秒退避。
DEFAULT_STALL_S = 20.0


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

    # ── 写（合成任务那边） ──
    def _add(self, pcm: bytes) -> None:
        if not pcm:
            return
        self._chunks.append(pcm)
        self._nbytes += len(pcm)
        self._wake()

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
    def nbytes(self) -> int:
        return self._nbytes

    @property
    def duration(self) -> float:
        return self._nbytes / BYTES_PER_SEC

    def pcm(self) -> bytes:
        return b"".join(self._chunks)

    async def wait(self) -> None:
        await self._finished.wait()

    async def chunks(self) -> AsyncIterator[bytes]:
        """从头读所有块；还在合成就边等边读，合成结束（不管成败）就停。"""
        i = 0
        while True:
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
            await self._changed.wait()


SynthFn = Callable[[SynthJob], AsyncIterator[bytes]]
DoneFn = Callable[[SynthJob], Awaitable[None] | None]


class SynthPipeline:
    """回复语音合成流水线。只在一个 event loop 里用（语音线程那个）。"""

    def __init__(self, synth: SynthFn, *, concurrency: int = DEFAULT_CONCURRENCY,
                 stall_s: float = DEFAULT_STALL_S,
                 hard_s: Callable[[str], float] = default_hard_s,
                 on_done: DoneFn | None = None) -> None:
        self._synth = synth
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self.stall_s = stall_s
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

    async def _produce(self, job: SynthJob) -> None:
        """跑合成函数，套上卡死超时和总时限。"""
        deadline = time.monotonic() + self._hard_s(job.text)
        agen = self._synth(job).__aiter__()
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    self._give_up(job, f"总时限 {self._hard_s(job.text):.0f}s 到了")
                    return
                try:
                    pcm = await asyncio.wait_for(agen.__anext__(), timeout=min(self.stall_s, left))
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    why = (f"{self.stall_s:.0f}s 没有新音频" if left > self.stall_s
                           else f"总时限 {self._hard_s(job.text):.0f}s 到了")
                    self._give_up(job, why)
                    return
                job._add(pcm)
        finally:
            try:
                await agen.aclose()
            except Exception:  # noqa: BLE001
                pass
        if job.nbytes > 0:
            job._finish(DONE)
            log.info("合成完 fid=%s seq=%d: %.1fs 音频, 用时 %.1fs", job.fid, job.seq, job.duration,
                     (job.finished_at or 0) - (job.started_at or 0))
        else:
            job._finish(FAILED, "0 字节")
            log.warning("合成没出音频 fid=%s seq=%d —— 这段记「无语音」", job.fid, job.seq)

    @staticmethod
    def _give_up(job: SynthJob, why: str) -> None:
        # 卡住之前已经出了一截：那一截照样算有音频（有总比没有强），只是不完整。
        if job.nbytes > 0:
            log.warning("合成卡住 fid=%s seq=%d（%s），只有前 %.1fs", job.fid, job.seq, why, job.duration)
            job._finish(DONE, f"不完整: {why}")
        else:
            log.warning("合成卡住 fid=%s seq=%d（%s），这段记「无语音」，后面照常", job.fid, job.seq, why)
            job._finish(FAILED, why)
