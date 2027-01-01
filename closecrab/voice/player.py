"""统一播放器 —— 一个时钟，一个位置，三个哑出口。

**已于 2026-09-13 整体切换，是现在唯一的播放路径。** 它是 `/lkon` 上线后暴露出来
的那个问题的解法。当初写成独立一份、跟旧代码并存，是为了能单独测透再切 ——
切换已经做完（`discord_voice_sidecar.py` 里的播报与那五个按钮全部走 `playback.*`），
旧的 `_FilePCMSource` / `pause_zello_stream` 那套平行实现**已经没有调用方**，
留在树上等清理，别拿它当现役参考。

## 它要解决什么

飞书卡片上那五个按钮（⏸ ▶️ ⏪ 🔁 ⏩）今天只对 Discord 管用。原因不是漏配了
什么，是**实时播报和播放控制走的根本是两条路**：

    实时播报   TTS ──► _do_speak 里的 _fanout ──► Discord / Zello / LiveKit
    播放控制   按钮 ──► py-cord 的 voice client ──► 只有 Discord

按下重播，`_FilePCMSource` 从落盘的 .pcm 顺读，直接交给 `vc.play()` —— 这条路
压根不经过分流点，另外两个出口根本不知道发生过什么。暂停同理，暂停的是 Discord
播放器自己的时钟。Zello 能勉强跟上，是因为当初**另外抄了一份平行实现**
（`pause_zello_stream` / `replay_buffer`）；LiveKit 这一路是纯管道，只有「往里
灌」一个动作，没有位置也没有暂停，所以一个按钮都跟不上。

⇒ 病根是**有几个出口就有几套播放器**。每加一路，控制功能就得再抄一遍，
   而且抄漏了不会报错，只会像今晚这样：按钮按下去没反应，日志里一切正常。

## 这版的结构

    buffer 文件 (48k/stereo/s16)
          │
          ▼
    ┌───────────────┐   每 20ms 一帧，按单调时钟对表
    │  UnifiedPlayer│──► sink: discord   ─┐
    │  位置 / 状态  │──► sink: zello      ├─ 出口只会写，不懂时间
    │  暂停 / seek  │──► sink: livekit   ─┘
    └───────────────┘

出口是**哑的**：给一帧就写一帧，不知道自己在播第几秒，也无权决定停不停。
位置只有一个，所以 seek 一次三路同时跳 —— 新增出口不用再抄控制逻辑，
这正是当前架构给不了的。

## 直播和重播是同一条路

TTS 边生成边播时，音频先落盘再由播放器顺读，**不是「一边喂出口一边顺手存一份」**。
两者合一之后「正在播的这一秒」永远只有一个定义，暂停/快进在首播途中就能用，
不用等整段生成完。代价是多一次落盘往返，实测在 20ms 的帧预算里毫无压力。

欠载（生成比播放慢）时**不前进位置**，只按出口各自的策略补帧：Zello 不发包会
掉线所以要补静音，LiveKit 安静就该真安静。这个差异用 `Sink.fill_silence` 表达，
不写死在播放器里。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger("closecrab.voice.player")

# 跟 discord_voice_sidecar 的落盘格式严格一致：48kHz / 立体声 / s16。
# 对不齐的话重播会变速或者噼啪响，而且是那种「听得出不对但说不清哪不对」的坏法。
_RATE = 48000
_CHANNELS = 2
_SAMPLE_BYTES = 2
_BYTES_PER_SEC = _RATE * _CHANNELS * _SAMPLE_BYTES      # 192000
_FRAME_MS = 20
_FRAME_BYTES = _BYTES_PER_SEC * _FRAME_MS // 1000       # 3840
_SILENCE = b"\x00" * _FRAME_BYTES

_BUF_DIR = "/tmp/jarvis-tts-buf"

# 播放中每 5 帧（100ms）汇报一次位置。飞书进度条自己就是几秒刷一次，
# 再密没意义；而回调是在播放线程上持锁跑的，密了要占帧预算。
_REPORT_EVERY_FRAMES = 5

# 状态机。播放器只有这三种状态，所有按钮都是在它们之间搬家。
IDLE = "idle"
PLAYING = "playing"
PAUSED = "paused"


@dataclass
class Sink:
    """一个出口。**只会写，不懂时间** —— 时间是播放器的事。

    `online` 每帧都问一次，而不是开播时问一次定终身：Discord 可能播到一半掉线，
    LiveKit 可能播到一半刚重连上，两种都得当场生效。
    """

    name: str
    write: Callable[[bytes], None]
    online: Callable[[], bool]
    # 欠载/暂停时要不要补静音。Zello 不发包就掉线，必须补；LiveKit 没这毛病，
    # 补了反而是往房间里灌无意义的流量。
    fill_silence: bool = False
    # 打断时丢掉排队中的音频。没有就不丢 —— 缺这个只是打断后多听几秒，不是错。
    clear: Callable[[], None] | None = None


@dataclass
class _Track:
    """当前在播的这段音频。

    `transient=True` 是**中间过程提示音**那一档（工具调用时「滋」的那一声）：
    只出声，不落盘、不进度、不受按钮控制。判据就是**有没有 fid** —— 见
    `begin_live` 的注释。
    """

    fid: str = ""
    path: str = ""
    pos: int = 0            # 已播字节数 == 读取位置
    live: bool = False      # True = 还在生成，总长未知
    total: int = 0          # 已知总长（live 时是「目前落盘了多少」）
    fh: object = None       # 读句柄，seek 复用
    _w: object = None       # 写句柄（只有 live 用）
    transient: bool = False
    buf: bytearray = field(default_factory=bytearray)   # 只有 transient 用
    lock: threading.Lock = field(default_factory=threading.Lock)


class UnifiedPlayer:
    """一个播放器，多个出口。线程安全：控制方法可以从任意线程调。

    自己起一条线程当时钟。用单调时钟**对表**而不是 `sleep(0.02)` 累加 ——
    后者每帧都会把处理耗时叠进去，一分钟能漂出去好几百毫秒，听感上就是越播越慢。
    """

    def __init__(
        self,
        sinks: list[Sink],
        *,
        buf_dir: str = _BUF_DIR,
        frame_interval_s: float | None = None,
        on_progress: Callable[[str, int, int, bool], None] | None = None,
    ) -> None:
        self.sinks = sinks
        self.buf_dir = buf_dir
        # 只有测试会改它 —— 调小了能把 10 秒音频在 1 秒内跑完，相对行为不变。
        self.frame_interval_s = frame_interval_s or (_FRAME_MS / 1000.0)
        self.on_progress = on_progress

        self._state = IDLE
        self._track = _Track()
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stopping = False
        # 播放中每隔几帧汇报一次位置。状态变化（暂停/seek/播完）一律立刻汇报，
        # 这个只管「正常往下播」那段 —— 不汇报的话进度条会一路停在 0，
        # 到播完才跳到 100%。
        self._since_report = 0
        # 统计：给测试和排障看的，不参与任何判断。
        self.frames_emitted = 0
        self.frames_silence = 0

    # ── 生命周期 ──────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stopping = False
        self._thread = threading.Thread(target=self._clock, daemon=True,
                                        name="voice-player")
        self._thread.start()

    def close(self) -> None:
        self._stopping = True
        th = self._thread
        if th is not None:
            th.join(timeout=5)
            self._thread = None
        self._close_handles()

    # ── 直播：TTS 边生成边播 ──────────────────────────────────────────

    def begin_live(self, fid: str) -> bool:
        """开一段新的直播。落盘文件建好，位置归零，立刻进入播放态。

        **fid 为空 = 中间过程提示音，走「只出声」那一档。** 工具调用时那一声
        「滋」只有一句话长，给它配一条跟完整回复一样的进度条和五个按钮，卡片上
        会乱成一团；而且它一旦占住播放器的位置，飞书那边的进度条就会跳到它身上
        再跳回来。所以这一档：内存里过一遍，不落盘、不上报位置。

        不上报位置这一件事就够了 —— `progress()` 本来就靠 fid 判空，
        `seek()` 同理，于是按钮和状态栏自然抓不到它，不用另加开关。

        2026-09-13 换统一播放器之前，空 fid 的含义是「照播，只是不存盘」；换完
        变成了「建不了文件 → 整条跳过」，于是**提示音在三个出口上全哑了**，
        Discord 也没有 —— 日志里 09-13 17:09 起每条都是「开播失败 fid=''」，
        09-14 单日 jarvis 丢了 623 条。这里把那个语义补回来。
        """
        if not fid:
            with self._lock:
                self._warn_if_preempting(fid)
                self._close_handles()
                self._track = _Track(live=True, transient=True)
                self._state = PLAYING
            return True

        path = self._buf_path(fid)
        if not path:
            log.warning("fid 不合法，拒绝开播: %r", fid)
            return False
        os.makedirs(self.buf_dir, exist_ok=True)
        with self._lock:
            self._warn_if_preempting(fid)
            self._close_handles()
            # "w+b" 而不是 "ab"：同 fid 重开就该是新的一段，追加会把上一段的
            # 尾巴接进来，听起来像 bot 把上句话又说了半截。
            w = open(path, "w+b")
            r = open(path, "rb")
            self._track = _Track(fid=fid, path=path, live=True, fh=r, _w=w)
            self._state = PLAYING
        self._report()
        return True

    def feed(self, pcm: bytes) -> None:
        """喂一段刚生成出来的 PCM。**不直接给出口**，落盘后由时钟顺读。

        提示音那一档不落盘，攒在内存里 —— 一句话几十 KB，不值得为它产生一个
        磁盘文件再回收（何况它永远不会被回放，存了也没人读）。
        """
        with self._lock:
            t = self._track
            if not t.live:
                return
            if t.transient:
                t.buf.extend(pcm)
                return          # 不上报：它没有位置可报
            if t._w is None:
                return
            t._w.write(pcm)
            t._w.flush()        # 读句柄是另一个 fd，不 flush 它看不到
            t.total += len(pcm)
        self._report()

    def end_live(self) -> None:
        """生成结束。总长就此定死，播完自然回 idle。"""
        with self._lock:
            t = self._track
            if not t.live:
                return
            t.live = False
            if t.transient:
                return          # 缓冲里还剩多少就播多少，播完自然回 idle
            if t._w is not None:
                try:
                    t._w.close()
                finally:
                    t._w = None
            # 以磁盘为准，不信自己累加的数 —— 中途出错少写过的话，
            # 按累加值会一直等一段永远不会到来的尾巴。
            try:
                t.total = os.path.getsize(t.path)
            except OSError:
                pass

    # ── 控制：这五个就是卡片上那五个按钮 ──────────────────────────────

    def pause(self) -> bool:
        with self._lock:
            # 提示音不受按钮管。不挡的话会出现这种事：用户对着上一条回复按暂停，
            # 按下去那一刻正好在放「让我查查」，于是暂停的是那一声，而卡片上
            # 那条回复纹丝不动 —— 看起来就是按钮坏了。
            if self._state != PLAYING or self._track.transient:
                return False
            self._state = PAUSED
        self._report()
        return True

    def resume(self) -> bool:
        with self._lock:
            if self._state != PAUSED or self._track.transient:
                return False
            self._state = PLAYING
        self._report()
        return True

    def replay(self, fid: str) -> bool:
        """从头重播某一段。这段可以不是当前这段 —— 卡片上翻旧消息就是这种。

        ## ⚠️ 还在生成的那一段，只能倒回去，不能重建

        2026-09-17 的事故就出在这儿。原来这个方法**无条件**把目标段重建成一条
        `live=False` 的定长轨，于是重播一段**正在生成**的直播时：

        1. `_close_handles()` 把**写句柄**一起关掉了；
        2. 新轨 `live=False`，于是后续 `feed()` 第一行 `if not t.live: return`
           直接丢弃 —— **后面生成出来的音频连磁盘都没写进去**；
        3. 播放读到当时的文件末尾就判定播完收工。

        那天一条 141 秒的播报，用户在第 16 秒按了重播（进度条显示 15/16s，
        看着就是播完了），**剩下的 125 秒凭空消失**，日志里连一行错误都没有。

        所以这里要分两种：目标就是当前这条直播 → **只把读句柄倒回开头**，
        live、写句柄、total 一概不动；目标是别的（已经生成完的旧段）→
        照旧重建定长轨。

        判据是 `t.live` 而不是「文件还在不在长」—— 后者要轮询文件大小，
        而且有竞态；`live` 本来就是「还在生成」的单一真相。
        """
        path = self._buf_path(fid)
        if not path or not os.path.exists(path):
            return False

        with self._lock:
            t = self._track
            if t.fid == fid and t.live and not t.transient and t.fh is not None:
                # 正在生成的这一段：倒回开头接着放，生成侧完全不受影响。
                try:
                    t.fh.seek(0)
                except OSError:
                    log.warning("重播直播段 seek 失败 fid=%s", fid)
                    return False
                t.pos = 0
                self._state = PLAYING
                live_replay = True
            else:
                try:
                    total = os.path.getsize(path)
                except OSError:
                    return False
                if total <= 0:
                    return False
                self._close_handles()
                self._track = _Track(fid=fid, path=path, total=total,
                                     live=False, fh=open(path, "rb"))
                self._state = PLAYING
                live_replay = False
        log.info("重播 fid=%s (%s)", fid, "直播段倒带" if live_replay else "定长段")
        self._report()
        return True

    def seek(self, delta_frac: float) -> bool:
        """按总长的比例前后跳。正=快进，负=倒退。

        **一次跳，三路同时跳** —— 位置只有一个。今天那套「每个出口各自重建一个
        播放源」的做法，新增出口就得再抄一遍 seek，这里不用。
        """
        with self._lock:
            t = self._track
            if not t.fid or self._state == IDLE:
                return False
            total = t.total if t.total > 0 else self._disk_size(t.path)
            if total <= 0:
                return False
            pos = t.pos + int(total * delta_frac)
            pos = max(0, min(total, pos))
            pos -= pos % _FRAME_BYTES       # 对齐帧边界，否则左右声道会错位
            t.pos = pos
            if t.fh is not None:
                t.fh.seek(pos)
        self._report()
        return True

    def stop_playback(self) -> bool:
        """打断。队列里压着的也一并丢掉 —— 用户已经开口了，再播完就是自说自话。"""
        with self._lock:
            if self._state == IDLE:
                return False
            self._state = IDLE
            self._close_handles()
            self._track = _Track()
        for s in self.sinks:
            if s.clear is not None:
                try:
                    s.clear()
                except Exception:
                    log.debug("%s clear 失败", s.name, exc_info=True)
        self._report()
        return True

    # ── 进度 ──────────────────────────────────────────────────────────

    def is_busy(self) -> bool:
        """还有音频没播完（含提示音）。

        跟 `progress()` 分开是必须的：`progress()` 对提示音返回 None（它没有
        位置可报），上层拿它判「播完没」的话，提示音会被判成「早就播完了」，
        下一条立刻开播把它顶掉 —— 听感就是每句提示只响半个字。
        """
        with self._lock:
            return self._state != IDLE

    # ⛔⛔ 2026-09-22：这里原来**同名定义了两次** —— 先一个 `def is_paused()`，
    #   紧接着一个 `@property is_paused`。Python 只留后定义的那个，
    #   于是 `is_paused` 是**属性**，而所有写成 `p.is_paused()` 的调用点
    #   全都 `TypeError: 'bool' object is not callable`。
    #   ⭐ 而 Python **不会为重复定义报任何警告**。已删掉方法版，只留属性版。
    #   （方法版的那段文档说明已经并进下面这条属性的注释里。）

    @property
    def is_paused(self) -> bool:
        """**暂停 ≠ 空闲。** 单独给一个属性，别让调用方去猜。

        `progress()` 第三项那个「是否在播」是 `_state != IDLE` ——
        **暂停时它也是 True**（播放器还咬着这段音频，随时能继续）。
        那个语义对「要不要显示控制条」是对的，
        对「按钮该画暂停还是播放」就是错的。

        2026-09-22 就栽在这上面：app 的按钮读了那一位，
        于是**暂停之后图标不变**，用户找不到继续的入口
        —— 功能全在，就是回不去。
        """
        with self._lock:
            return self._state == PAUSED

    def progress(self):
        """(已播秒, 总秒, 是否在播, fid)；没在播返回 None。

        总秒 <= 0 表示还在生成、总长未知 —— 跟现有 `get_playback_progress()`
        同一套约定，切换的时候飞书那边不用改。
        """
        with self._lock:
            t = self._track
            if not t.fid:
                return None
            return (t.pos / _BYTES_PER_SEC,
                    t.total / _BYTES_PER_SEC,
                    self._state != IDLE,
                    t.fid)

    # ── 内部 ──────────────────────────────────────────────────────────

    def _buf_path(self, fid: str) -> str:
        # 防路径穿越：跟 discord_voice_sidecar._buf_path 同一套规则。
        if not fid or not all(c.isalnum() or c in "_-" for c in fid) or len(fid) > 64:
            return ""
        return os.path.join(self.buf_dir, f"{fid}.pcm")

    @staticmethod
    def _disk_size(path: str) -> int:
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    # 低于这个秒数不报警：一句话刚起头就被换掉，多半是队列里正常的先后顺序，
    # 不是「话说到一半被打断」。太敏感会把正常调度刷成一屏告警。
    _PREEMPT_WARN_MIN_LEFT_S = 1.5

    def _warn_if_preempting(self, new_fid: str) -> None:
        """要顶掉一段**还在播**的音频时，喊一声。调用时已持锁。

        ## 为什么值得单开一个函数

        「上一条还没念完就被下一条顶掉」是 Chris 反复报的那个问题，而它在
        代码里是**静默的**：`begin_live` 直接换掉 `self._track`，旧的那段
        连一行日志都不留。2026-09-17 复盘时，我是靠事后写脚本扫 4936 段播放
        才把 60 次打断找出来的 —— 这种事不该每次都要考古。

        所以在**唯一那个会替换轨道的地方**留一条 WARNING：真复发时
        `grep 播放被顶掉` 一下就有，不用再写分析脚本。

        ⚠️ 这里**只报警不拦截**。要不要顶掉是上层的决策
        （`_enqueue_speak` 的 hint 门控、`should_barge_in` 的开口判据），
        播放器只负责把事实说出来。在这一层偷偷拦下来，会让真正需要打断的
        场景（用户开口抢麦）也失灵，而且故障点更难找。
        """
        t = self._track
        if self._state == IDLE or not t.fid or t.transient:
            return
        total = t.total if t.total > 0 else self._disk_size(t.path)
        left = (total - t.pos) / _BYTES_PER_SEC
        if left < self._PREEMPT_WARN_MIN_LEFT_S:
            return
        # ⛔⛔ 2026-09-22：这条警告原来只点了「闸门」一个嫌疑人，
        #   而 2026-09-22 那次真凶根本不在闸门 —— 是 `wait_playout` 里
        #   `p.is_paused()` 抛 TypeError，`_do_speak` 半路崩掉，
        #   消费者记一条 ERROR 就接着放下一条。闸门从头到尾是好的。
        # ⭐ 判据：**一条诊断信息如果只点一个嫌疑人，它就会把人锁死在那儿。**
        #   前后两轮都在改闸门，就是被这句话带偏的。所以现在两条都列，
        #   而且把「先 grep 什么」写进去。
        log.warning(
            "播放被顶掉: fid=%s 还剩 %.1fs 没播（已播 %.1fs/%.1fs），换成 %s\n"
            "    先查这两条，顺序别反：\n"
            "    ① 上一条是不是**崩了**而不是播完了 —— grep '_do_speak 异常'。"
            "崩掉的话消费者会直接放下一条，看起来就像被抢占。\n"
            "    ② 真是抢占的话，再查 _enqueue_speak 的 hint 门控和 should_barge_in。",
            t.fid, left, t.pos / _BYTES_PER_SEC, total / _BYTES_PER_SEC,
            new_fid or "提示音(无 fid)",
        )

    def _close_handles(self) -> None:
        t = self._track
        for h in (t.fh, t._w):
            if h is not None:
                try:
                    h.close()
                except Exception:
                    log.debug("关闭落盘文件句柄失败（忽略）", exc_info=True)
        t.fh = t._w = None

    def _report(self) -> None:
        """把位置捅给外面（飞书进度条 + Zello 收尾都挂在这个回调上）。

        **提示音一声不吭。** 这是「不给它进度条」落地的地方：不上报，卡片上那条
        回复的 fid 和位置就纹丝不动，不会被一句「让我查查」冲掉再冲回来。

        代价说清楚：Zello 的「本条播完」信号也是从这个回调的 active 边沿推出来的
        （见 `playback._on_progress`），所以提示音播完不会给 Zello 收尾，PTT 会
        一直押到后面那条回复播完为止。**Zello 跟 Discord 是互斥的**（Discord 在
        线时 Zello 出口直接判离线），当前部署走 Discord，够不着这条路；而且
        「提示音和紧跟其后的回复算同一次发话」本身也说得通，所以不为它单开一套
        收尾机制 —— 真要修，该做的是给 `Sink` 加一个收尾回调，把 Zello 从进度
        回调上摘下来，那是另一件事。
        """
        if self.on_progress is None:
            return
        with self._lock:
            t = self._track
            if t.transient:
                return
            # ⚠️ **还在生成时不报总长。**
            #
            # `t.total` 在 live 阶段的含义是「目前落盘了多少」，不是最终长度。
            # 把它当总长报出去，卡片上就会显示 `15/16s` —— 看着**就是播完了**，
            # 而真相是后面还有两分钟没生成出来。
            #
            # 2026-09-17 用户正是被这个数字骗去按了重播，连锁触发了
            # `replay()` 冻结直播段那个 bug，整条回复只剩前 16 秒。
            #
            # 报 0 是双方早就约好的「总长未知」（见 `get_playback_progress`
            # 的 docstring 和 `_fmt_progress_note` 的 `total <= 0` 分支），
            # 不需要改回调签名。
            total = 0 if t.live else t.total
            args = (t.fid, t.pos, total, self._state != IDLE)
        try:
            self.on_progress(*args)
        except Exception:
            log.debug("进度回调失败", exc_info=True)

    # 允许追帧的最大滞后窗口（秒）。
    # macOS LaunchAgent（spawn type=daemon）会对进程树启用 75–95ms 级别的内核定时器合并，
    # 导致 time.sleep(0.02) 实际每次睡 ~80ms。旧代码只要 delay <= 0 就把 next_t 重置为 now，
    # 彻底放弃追帧，结果每 ~80ms 只发 1 帧 20ms 音频（0.27x 慢放）：LiveKit 直播流饿死断续，
    # App 本地 1.0x 播放也会每秒被 CCPlaySync 往回 seekLocal 拉半秒（听感卡顿+叠音）。
    # 小幅滞后（≤ 0.5s，落在 LiveKit AudioSource 1000ms 缓冲内）允许连续补齐欠帧以维持 1.0x 速率；
    # 只有真卡死/机器休眠唤醒（> 0.5s）或空闲态才重新对表，避免一口气冲出几十秒积压。
    _MAX_CATCHUP_S = 0.5

    def _clock(self) -> None:
        next_t = time.monotonic()
        while not self._stopping:
            next_t += self.frame_interval_s
            now = time.monotonic()
            delay = next_t - now
            if delay > 0:
                time.sleep(delay)
            elif not self.is_busy() or (-delay) > self._MAX_CATCHUP_S:
                # 空闲或真卡顿太久（> 0.5s，如机器休眠唤醒）才重新对表，不把积压一口气冲出去。
                next_t = now
            try:
                self._tick()
            except Exception:
                log.exception("播放器 tick 异常，跳过这一帧")

    def _tick(self) -> None:
        with self._lock:
            state = self._state
            t = self._track
            if state == IDLE or not (t.fid or t.transient):
                return
            if state == PAUSED:
                self._emit(None)        # 只喂需要保活的出口，位置不动
                return

            if t.transient:
                # 内存缓冲。**攒够一整帧才取**，不够就原样留着 —— 跟下面落盘
                # 那一路「退回去等」是同一个道理，半帧发出去立体声就左右错位了。
                chunk = bytes(t.buf[:_FRAME_BYTES]) if len(t.buf) >= _FRAME_BYTES else b""
                if chunk:
                    del t.buf[:_FRAME_BYTES]
            else:
                chunk = t.fh.read(_FRAME_BYTES) if t.fh is not None else b""
            if len(chunk) < _FRAME_BYTES:
                # 读不满一帧：要么生成还没跟上（等），要么真播完了（收工）。
                # **不能把半帧发出去** —— 半帧会让立体声左右错位，后面全是噪音。
                if chunk and t.fh is not None:
                    t.fh.seek(t.pos)    # 退回去，下一帧连着这半帧一起读
                if t.live:
                    self._emit(None)
                    return
                self._state = IDLE
                self._close_handles()
                log.debug("播放完成 fid=%s", t.fid)
                # 播完保留 fid 和位置，只把 active 翻成 False —— 卡片要靠这个
                # 显示「已播完」并且让重播按钮还知道播的是哪一段。
                self._report()
                return
            t.pos += _FRAME_BYTES
            if t.pos > t.total:
                t.total = t.pos         # live 时 total 跟着位置走
            self._emit(chunk)
            self._since_report += 1
            if self._since_report >= _REPORT_EVERY_FRAMES:
                self._since_report = 0
                self._report()

    def _emit(self, chunk: bytes | None) -> None:
        """把一帧发给所有在线的出口。`chunk=None` 表示这一帧没内容。

        调用时**已持锁**。出口的 write 都是往队列里塞，不会阻塞到下一帧。
        """
        emitted = False
        for s in self.sinks:
            try:
                if not s.online():
                    continue
            except Exception:
                log.debug("%s online() 失败，当它离线", s.name, exc_info=True)
                continue
            data = chunk if chunk is not None else (_SILENCE if s.fill_silence else None)
            if data is None:
                continue
            try:
                s.write(data)
                emitted = True
            except Exception:
                log.debug("%s write 失败，丢这一帧", s.name, exc_info=True)
        if emitted:
            self.frames_emitted += 1
            if chunk is None:
                self.frames_silence += 1


# ══════════════════════════════════════════════════════════════════════
# ⛔⛔ 2026-09-22：本文件里 `is_paused` 被**定义了两次**（一个方法、一个
#   property）。Python 只留后定义的那个，**不报错、不警告、不留痕迹**，
#   于是所有 `p.is_paused()` 的调用点在运行时才炸，而且炸在别人家里。
#
# ⭐ 判据：**一个语言不替你检查的东西，就得自己检查。**
#   下面这段在 import 时扫一遍本文件的类定义，发现同名就当场失败 ——
#   比在运行时收一条 TypeError 早得多，也不会伪装成别的故障。
def _lint_no_dup_defs() -> None:
    import ast as _ast
    import inspect as _inspect
    try:
        src = _inspect.getsource(_inspect.getmodule(_lint_no_dup_defs))
    except Exception:
        return                      # 打包/压缩场景拿不到源码，跳过就好
    for node in _ast.walk(_ast.parse(src)):
        if not isinstance(node, _ast.ClassDef):
            continue
        seen, dup = set(), []
        for b in node.body:
            if isinstance(b, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                if b.name in seen:
                    dup.append(b.name)
                seen.add(b.name)
        assert not dup, (
            "%s 里这些名字定义了不止一次：%s —— Python 只留最后一个，"
            "而调用方按先定义的那个写就会在运行时炸。" % (node.name, dup))


_lint_no_dup_defs()
