# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""App 聊天框的服务端影子 —— 每一行「要显示到 App」的东西在服务端也记一份，App 断线回来能补拉。

2026-12-10 Chris 要的：App 断开（锁屏、切后台、没网）的那段时间里 bot 回的话、别的 bot 发来的
inbox，App 回来以后看不到 —— 那些行是 LiveKit 文本流（`lk.transcription`）推的，**不在场就收不到**，
也没有人替它存着。这里就是那个替它存着的人。

## 记什么

    id         段 id，跟发给 App 的 `lk.segment_id` 完全一样（`ccr-` / `ccm-` / `ccu-` / `ccn-` / `cca-` / `ccv-`），
               App 按 id 覆盖合并（`CCChatHistory.record`），同一行收两遍也不会重
    ts         unix 秒（float）
    side       user（右边）/ bot（左边）/ notice（居中灰字）/ tally（「用时 · 步数」，预留，服务端目前不写）
    source     这一行从哪条路来：app（App 打字）/ voice（App 按住说话的转写、播放器念的回复）/
               feishu（飞书私聊同步过来的）/ inbox（bot 间收件箱）
    text       截 10K 字符
    voice_ref  语音只记编号（App 的 clip id），音频不进 Firestore
    log        （可缺）bot 回复行 `ccr-<fid>` 属于哪一轮（日志 id）；空串＝明确不属于任何一轮
               （后台子 agent 的回报等）。App 按它给回复挂「步骤」图标，不再按先后猜（2026-12-14）
    atts       （可缺）这一行带的附件，每项 `{id, kind, name, mime, size, w?, h?, cap?}` ——
               **只有元数据和引用，不存二进制、不存服务器路径**；内容按 id 用 `cc.file.get` 取（`app_files`，2026-12-14）
    quote      （可缺）这一行引用了哪条（App「引用」第一期，2026-12-15）：`{id, from, name, kind, part?, text?, att?}`，
               **只存预览**（text ≤ 200 字）、不存服务器路径；`text` 本身只有正文，不拼引用（`app_quote.preview`）
    reactions  （可缺）bot 回复上点的表情 `{emoji: ts}`（App 表情回应第一期，2026-12-16，`app_react`）；
               user 行上的是 bot 回点的（第二期 `<react/>`，同日）。改表情时这行拿新 seq（ts 不变）→ App 增量补拉拿得到；没有这个键 ＝ 没有表情
    ui         （可缺）A2UI 卡片行（`cck-` 前缀，side=bot，2026-12-29）：`{v, sid, kind, state, place, msgs, template?}`（`template` 只有场景卡 `ui_card` 有），
               `msgs` 是这张卡**当前**的完整快照（A2UI v1.0 消息数组，跟 `cc.ui` 文本流正文一模一样），App 补拉时原样重建；
               卡片状态变了（答了 / 确认 / 取消 / 过期）就整份换掉、拿新 seq ＋ trev。`text` 是卡片的文字版（预览 / 引用用）
    spoken     这一行有没有真的进 TTS（bool，2027-01-01）：只有播放器收下的 bot 回复（`ccr-`）是 true；
               收件箱轮的回复、`<display>` 整块、静默 / 无 TTS 回合、提示、用户行都是 false。
               一段回复里只有部分是 `<display>` 块时，那一行照样是 true（块内不念，块外念了）。
               这个字段之前记下的老行没有这个键（＝不知道）
    seq        单调递增（毫秒时间戳起步，同一毫秒或时钟回拨就 +1）—— **跨重启也单调**，
               App 记住见过的最大 seq，下次只要比它大的

## 存在哪

内存里留最近 `KEEP_MAX` 行（`cc.history` RPC 只读内存，不碰 Firestore）；同时攒批写
Firestore `bots/{bot}/app_chat/{room}/lines/{id}`，进程起来时从那里读回最近 `KEEP_MAX` 行。

- 写 Firestore 在**自己的后台线程**里攒批（`FLUSH_INTERVAL` 秒一批），失败只 log、下一批重试，
  **永远不挡显示**：`record()` 只是往内存里加一行。
- 保留：最近 `KEEP_DAYS` 天且最多 `KEEP_MAX` 条。**写时裁剪**：每写满 `PRUNE_EVERY` 行（或启动后第一批）
  顺手删一次超出的（按 seq 倒序 offset KEEP_MAX、以及 ts 早于 30 天的，各最多 `PRUNE_BATCH` 条）。
  内存那份每次 `record` 都裁。
- Firestore client 照项目惯例显式带 project（`constants.FIRESTORE_PROJECT / FIRESTORE_DATABASE`），
  不传 project 会写进同名的另一个库。

## 为什么不靠 Firestore 回答 RPC

RPC 在 livekit 线程的 loop 里回，Firestore 查询是阻塞的网络调用；而且内存那份启动时就从
Firestore 灌满了，是同一批数据。RPC 来得比启动加载早时最多等 `LOAD_WAIT` 秒 —— 不等的话
App 会先拿到「重启后的新行」、把见过的 seq 推到最新，之后加载回来的老行 seq 比它小，永远补不出来。
"""

from __future__ import annotations

import json as _json
import logging
import secrets
import threading
import time
from typing import Callable, Optional

log = logging.getLogger("closecrab.voice.app_chat_shadow")
_log = log   # `record(..., log=)` 的参数（日志 id）遮住了模块名 `log`

TEXT_MAX = 10_000
KEEP_MAX = 2000
KEEP_DAYS = 30
FLUSH_INTERVAL = 2.0
PRUNE_EVERY = 200
PRUNE_BATCH = 500
#: Firestore 批写一次最多 500 条。
_BATCH_MAX = 400
#: 写失败的行最多攒这么多（Firestore 长时间不可用时别把内存撑爆）；超了丢最老的。
_PENDING_MAX = KEEP_MAX
LOAD_WAIT = 5.0

SIDES = ("user", "bot", "notice", "tally")
SOURCES = ("app", "voice", "feishu", "inbox")

# ── `cc.history` RPC ─────────────────────────────────────────────────────
HISTORY_RPC = "cc.history"
HISTORY_DEFAULT_LIMIT = 200
HISTORY_MAX_LIMIT = 500
#: LiveKit RPC 回包上限 15 KiB（15360 字节）。留 1.3 KB 余量给 JSON 外壳。
HISTORY_BYTES_BUDGET = 14_000


def new_line_body() -> str:
    """一行的 id 主体（设计稿 app-chat-pipeline §0.1 / S1）：`<毫秒 hex>-<8 位随机 hex>`。

    服务端起 id 的地方（`ccr-` / `ccm-` / `ccn-` / `ccu-` / `ccf-` 的主体、回复的 fid、飞书接手那一轮的合成消息 id）
    一律用它：只有毫秒的写法同一毫秒两行会撞，撞了影子按同 id 覆盖、两条消息并成一条。
    字符集 `[0-9a-f-]`、长 20 左右，满足 `app_files.valid_id`。"""
    return f"{int(time.time() * 1000):x}-{secrets.token_hex(4)}"


#: 用户行的状态（S8，设计稿 §4.7）。这一版只写 received（影子记下）和 submitted（交给 bot）。
STATES = ("received", "queued", "submitted", "abandoned", "failed", "rejected", "deleted", "cancelled")


def line_attrs(row: Optional[dict]) -> dict:
    """影子行 → `lk.transcription` 的属性（S7）：`cc.oseq` / `cc.trev` / `cc.rrev` / `cc.ts` / `cc.log` / `cc.state`
    ＋ `cc.source`（app / voice / feishu / inbox）、`cc.spoken`（`"1"` 进了 TTS / `"0"` 没有；老行没这个键就不带），
    值都是字符串（2027-01-01 加后两个）。新 App 自写的接收器读它们；老 App 的 SDK 接收器忽略未知属性。没有行 ⇒ 空。"""
    if not row:
        return {}
    out = {}
    for k in ("oseq", "trev", "rrev"):
        v = row.get(k)
        if isinstance(v, int):
            out[f"cc.{k}"] = str(v)
    if row.get("ts") is not None:
        out["cc.ts"] = f"{float(row['ts']):.3f}"
    if isinstance(row.get("log"), str):
        out["cc.log"] = row["log"]
    if isinstance(row.get("state"), str):
        out["cc.state"] = row["state"]
    if isinstance(row.get("source"), str) and row["source"]:
        out["cc.source"] = row["source"]
    if isinstance(row.get("spoken"), bool):
        out["cc.spoken"] = "1" if row["spoken"] else "0"
    return out


def source_of(origin: str) -> str:
    """调用方手里的来源名 → 影子里的 source（app / voice / feishu / inbox）。

    认得：四个正式名本身；`closecrab-app-voice`（App 按住说话）→ voice；`closecrab-app` / `livekit` → app。
    其余（空、`feishu`、主通道的 channel_type）→ feishu —— 现在除了 App 自己，同步进 App 的人话
    都是从主通道（飞书私聊）来的。
    """
    o = (origin or "").strip().lower()
    if o in SOURCES:
        return o
    if o.startswith("closecrab-app-voice"):
        return "voice"
    if o.startswith("closecrab-app") or o == "livekit":
        return "app"
    return "feishu"


def _default_db_factory():
    from google.cloud import firestore
    from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
    return firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)


class AppChatShadow:
    """一个房间的影子。线程安全：`record` 可以从任何线程调（BotCore loop、livekit loop、TTS 线程）。"""

    def __init__(self, bot_name: str, room: str, *,
                 db_factory: Optional[Callable] = None,
                 clock: Callable[[], float] = time.time,
                 start_thread: bool = True):
        self.bot_name = bot_name
        self.room = room
        self._db_factory = db_factory or _default_db_factory
        self._db = None
        self._clock = clock
        self._lock = threading.Lock()
        self._lines: list[dict] = []          # 按 seq 升序
        self._pending: dict[str, dict] = {}   # id → 行（同一 id 后写的覆盖先写的）
        self._last_seq = 0
        self._written_since_prune = 0
        self._pruned_once = False
        self._loaded = threading.Event()
        self._wake = threading.Event()
        self._stopping = False
        self._thread: Optional[threading.Thread] = None
        if start_thread:
            self._thread = threading.Thread(target=self._run, daemon=True,
                                            name=f"app-chat-shadow-{room}")
            self._thread.start()

    # ── 记一行 ────────────────────────────────────────────────────────────

    def _next_seq(self, now: float) -> int:
        seq = max(int(now * 1000), self._last_seq + 1)
        self._last_seq = seq
        return seq

    def record(self, line_id: str, side: str, source: str, text: str, *,
               voice_ref: str = "", log: Optional[str] = None,
               atts: Optional[list] = None, quote: Optional[dict] = None,
               state: Optional[str] = None, ui: Optional[dict] = None,
               spoken: Optional[bool] = None) -> Optional[dict]:
        """记一行。空文字 / 没 id 不记。返回记下的行（副本）。永远不抛。

        `spoken`：这一行有没有真的进 TTS（见模块文档）。新行不给 ⇒ False；同一个 id 再记时不给 ⇒ 不动，
        给了且跟原来不同 ⇒ 改（跟正文同一组，拿新 trev）。

        `ui`：A2UI 卡片行的卡片数据（见模块文档 `ui`）。跟正文同一组：变了就拿新 trev，整份替换。

        `atts`：附件元数据（`app_files.public_att` 的输出）。这里再过一遍白名单键，
        防止哪个调用方把带路径的内部 meta 直接塞进来。

        版本号（设计稿 §4.7 / S3）：
          - `oseq` 第一次记这个 id 时的 seq，之后不变 —— App 按它排序；
          - `trev` 最后一次改正文 / 状态时的 seq；`rrev` 最后一次改表情时的 seq（没点过表情为 0）；
          - 同一个 id 再记：**合并**而不是整行重建 —— 附件、引用、`log`、首次时间 `ts` 只写一次（已有就保留），
            表情保留；正文和状态没变就什么都不动（不拿新 seq，App 不用重拉）。
          - `seq` 仍是同步游标：任何一组变了都拿新 seq、挪到最后，`since_seq` 增量补拉照旧拿得到。"""
        try:
            text = (text or "").strip()
            if not line_id or not text:
                return None
            # 最后一道闸：附件标记里的服务器路径（飞书 `[Attached …(saved at /tmp/…)]`）不进影子。
            # 正常路径上调用方已经换成「[图片]」并带了 atts，这里只兜漏网的。
            if "(saved at /" in text or "[Failed to download image:" in text:
                from .app_files import scrub_markers
                text = scrub_markers(text)[0]
            if side not in SIDES:
                _log.debug("影子：未知 side %r，按 bot 记", side)
                side = "bot"
            if state is not None and state not in STATES:
                state = None
            source = source_of(source)
            now = self._clock()
            with self._lock:
                old = next((r for r in reversed(self._lines) if r["id"] == str(line_id)), None)
                if old is not None:
                    new_text = text[:TEXT_MAX]
                    clean_ui = _clean_ui(ui)
                    ui_changed = clean_ui is not None and clean_ui != old.get("ui")
                    spoken_changed = spoken is not None and old.get("spoken") is not bool(spoken)
                    changed = (new_text != old.get("text") or (state is not None and state != old.get("state"))
                               or ui_changed or spoken_changed)
                    row = dict(old)
                    # 只写一次的组：已有就不动
                    if log is not None and "log" not in row:
                        row["log"] = str(log)
                        changed = True
                    if "atts" not in row:
                        clean_atts = _clean_atts(atts)
                        if clean_atts:
                            row["atts"] = clean_atts
                            changed = True
                    if "quote" not in row:
                        clean_quote = _clean_quote(quote)
                        if clean_quote:
                            row["quote"] = clean_quote
                            changed = True
                    if voice_ref and not row.get("voice_ref"):
                        row["voice_ref"] = str(voice_ref)
                        changed = True
                    if not changed:
                        return dict(old)
                    seq = self._next_seq(now)
                    if (new_text != old.get("text") or (state is not None and state != old.get("state"))
                            or ui_changed or spoken_changed):
                        row["trev"] = seq
                    if ui_changed:
                        row["ui"] = clean_ui
                    if spoken_changed:
                        row["spoken"] = bool(spoken)
                    row["text"] = new_text
                    if state is not None:
                        row["state"] = state
                    row["seq"] = seq
                else:
                    seq = self._next_seq(now)
                    row = {"id": str(line_id), "ts": round(now, 3), "side": side, "source": source,
                           "text": text[:TEXT_MAX], "voice_ref": str(voice_ref or ""),
                           "seq": seq, "oseq": seq, "trev": seq, "rrev": 0, "spoken": bool(spoken)}
                    if log is not None:
                        row["log"] = str(log)
                    clean_atts = _clean_atts(atts)
                    if clean_atts:
                        row["atts"] = clean_atts
                    clean_quote = _clean_quote(quote)
                    if clean_quote:
                        row["quote"] = clean_quote
                    if state is not None:
                        row["state"] = state
                    clean_ui = _clean_ui(ui)
                    if clean_ui is not None:
                        row["ui"] = clean_ui
                # 拿了新 seq：挪到最后（`_lines` 按 seq 升序，`since_seq` 增量补拉靠它）
                self._lines = [r for r in self._lines if r["id"] != row["id"]]
                self._lines.append(row)
                self._trim_locked(now)
                self._pending[row["id"]] = row
                if len(self._pending) > _PENDING_MAX:
                    for k in list(self._pending)[: len(self._pending) - _PENDING_MAX]:
                        del self._pending[k]
            self._wake.set()
            if old is None and side == "bot" and not row["id"].startswith(UI_PREFIX + "-"):
                _notify_bot_line(row["id"])
            return dict(row)
        except Exception:   # noqa: BLE001 —— 影子是旁路，任何异常都不许冒到显示那边
            _log.warning("影子记一行失败", exc_info=True)
            return None

    def set_state(self, line_id: str, state: str) -> Optional[dict]:
        """改一行的状态（S8：received → submitted 等）。状态属于正文那一组（`trev` 跟着变）。没这行 / 状态没变 ⇒ 原样。"""
        if state not in STATES:
            return None
        now = self._clock()
        with self._lock:
            row = next((r for r in reversed(self._lines) if r["id"] == line_id), None)
            if row is None:
                return None
            if row.get("state") == state:
                return dict(row)
            seq = self._next_seq(now)
            row = dict(row, state=state, trev=seq, seq=seq)
            self._lines = [r for r in self._lines if r["id"] != line_id]
            self._lines.append(row)
            self._pending[line_id] = row
        self._wake.set()
        return dict(row)

    def _trim_locked(self, now: float) -> None:
        cutoff = now - KEEP_DAYS * 86400
        if self._lines and self._lines[0]["ts"] < cutoff:
            self._lines = [r for r in self._lines if r["ts"] >= cutoff]
        if len(self._lines) > KEEP_MAX:
            del self._lines[: len(self._lines) - KEEP_MAX]

    # ── 补拉 ──────────────────────────────────────────────────────────────

    def since(self, since_seq: int = 0, limit: int = HISTORY_DEFAULT_LIMIT,
              budget: int = HISTORY_BYTES_BUDGET) -> dict:
        """`cc.history` 的回包（dict）。

        - `since_seq` > 0：seq 比它大的，升序，最多 `limit` 条；
        - `since_seq` ≤ 0（App 本地空 / 新装）：最近 `limit` 条，升序。
        - 再按 `budget` 字节截（RPC 回包 15 KiB 上限）：`more` 为真就拿 `last_seq` 再调一次。
          单独一行就超预算的，文字截短到放得下并标 `cut: true`（App 照样显示，末尾加省略号）。
        """
        try:
            since_seq = int(since_seq or 0)
        except (TypeError, ValueError):
            since_seq = 0
        try:
            limit = int(limit or HISTORY_DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = HISTORY_DEFAULT_LIMIT
        limit = max(1, min(limit, HISTORY_MAX_LIMIT))
        now = self._clock()
        with self._lock:
            self._trim_locked(now)
            lines = list(self._lines)
            head = self._last_seq
        if since_seq > 0:
            window = [r for r in lines if r["seq"] > since_seq][:limit]
        else:
            window = lines[-limit:]
        out: list[dict] = []
        size = len(_dumps({"ok": True, "lines": [], "more": True,
                           "last_seq": head, "head_seq": head}))
        for r in window:
            item = dict(r)
            n = len(_dumps(item).encode("utf-8")) + 1
            if size + n > budget:
                if out:
                    break
                item = _cut_to_fit(item, budget - size - 1)
                n = len(_dumps(item).encode("utf-8")) + 1
            out.append(item)
            size += n
        last = out[-1]["seq"] if out else max(since_seq, 0)
        more = any(r["seq"] > last for r in lines)
        return {"ok": True, "lines": out, "more": more, "last_seq": last, "head_seq": head}

    def latest(self, limit: int = HISTORY_DEFAULT_LIMIT, before_oseq: Optional[int] = None,
               budget: int = HISTORY_BYTES_BUDGET) -> dict:
        """`cc.history {mode: "latest"}` 的回包（S9）：按 (`oseq`, id) 从新往旧翻页，页内升序。

        - 第一页不带 `before_oseq`；回包 `head_seq` ＝ 此刻最大 seq（快照），App 翻完后从它开始 `since_seq` 增量；
        - `more` 为真 ⇒ 还有更老的，下一页带 `before_oseq` ＝ 这页最老一行的 `oseq`（回包 `oldest_oseq`）；
        - 同号（老行补的 oseq 只到毫秒）按 id 排，翻页边界用 (`oseq`, id) 比较，不丢不重：
          `before_oseq` 可以带上 `before_id`。
        - 按 `budget` 字节截，单行超预算截短标 `cut`（同 `since`）。"""
        try:
            limit = int(limit or HISTORY_DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = HISTORY_DEFAULT_LIMIT
        limit = max(1, min(limit, HISTORY_MAX_LIMIT))
        now = self._clock()
        with self._lock:
            self._trim_locked(now)
            lines = list(self._lines)
            head = self._last_seq

        def key(r: dict) -> tuple:
            return (int(r.get("oseq") or r["seq"]), r["id"])

        ordered = sorted(lines, key=key, reverse=True)
        if before_oseq is not None:
            try:
                b = (int(before_oseq[0]), str(before_oseq[1])) if isinstance(before_oseq, tuple) else (int(before_oseq), "\uffff")
            except (TypeError, ValueError):
                b = None
            if b is not None:
                ordered = [r for r in ordered if key(r) < b]
        size = len(_dumps({"ok": True, "lines": [], "more": True, "head_seq": head,
                           "oldest_oseq": head, "oldest_id": "x" * 40}))
        page: list[dict] = []
        for r in ordered[:limit]:
            item = dict(r)
            n = len(_dumps(item).encode("utf-8")) + 1
            if size + n > budget:
                if page:
                    break
                item = _cut_to_fit(item, budget - size - 1)
                n = len(_dumps(item).encode("utf-8")) + 1
            page.append(item)
            size += n
        more = len(ordered) > len(page)
        page.reverse()
        out = {"ok": True, "lines": page, "more": more, "head_seq": head}
        if page:
            out["oldest_oseq"] = key(page[0])[0]
            out["oldest_id"] = page[0]["id"]
        return out

    def line_status(self, line_id: str) -> dict:
        """`cc.line.get` 的影子那一半（S5）：有这行 ⇒ `{status: "line", line}`；没加载完 ⇒ `unknown`；都没有 ⇒ `gone`。
        「正在处理的 cc.post」（`pending`）由通道那边先判。单行超 14 KB 时按 `_cut_to_fit` 降级，保住 15 KiB RPC 上限。"""
        row = self.get_line(line_id)
        if row is not None:
            if len(_dumps(row).encode("utf-8")) > HISTORY_BYTES_BUDGET:
                row = _cut_to_fit(row, HISTORY_BYTES_BUDGET)
            return {"ok": True, "status": "line", "line": row}
        if not self._loaded.is_set():
            return {"ok": True, "status": "unknown"}
        return {"ok": True, "status": "gone"}

    def get_line(self, line_id: str) -> Optional[dict]:
        """按段 id 取内存里的一行（副本）；没有返回 None。引用时按 id 取原文用（`app_quote.source_text`）。"""
        if not line_id:
            return None
        with self._lock:
            for r in reversed(self._lines):
                if r["id"] == line_id:
                    return dict(r)
        return None

    def is_latest_bot(self, line_id: str) -> bool:
        """这一行是不是最新的那条 bot 行（按 ts，不按 seq —— 点表情会把老行挪到最后）。没这行 ⇒ True。"""
        with self._lock:
            row = next((r for r in reversed(self._lines) if r["id"] == line_id), None)
            if row is None:
                return True
            return not any(r.get("side") == "bot" and r["ts"] > row["ts"] for r in self._lines)

    def set_reaction(self, line_id: str, emoji: str, on: bool, side: str = "bot") -> tuple[Optional[dict], str]:
        """给一行点 / 撤回一个表情（`emoji` 已过 `app_react.canonical`）。返回 `(这行的副本, "")`，
        或 `(None, "not_found" / "not_bot" / "not_user")`。`side`：只许点哪一侧的行 —— App 点的是 bot 行（默认），
        bot 回点的是 user 行（`side="user"`，第二期 `<react/>`）。状态变了：这行挪到最后、拿新 seq（**ts 不变**，App 里位置不动），
        进待写批；没变（重复点）原样返回、不动 seq。"""
        from .app_react import apply
        now = self._clock()
        with self._lock:
            row = next((r for r in reversed(self._lines) if r["id"] == line_id), None)
            if row is None:
                return None, "not_found"
            if row.get("side") != side:
                return None, "not_bot" if side == "bot" else "not_user"
            new = apply(row.get("reactions"), emoji, on, now)
            if new == (row.get("reactions") or {}):
                return dict(row), ""
            seq = self._next_seq(now)
            row = dict(row, seq=seq, rrev=seq)
            if new:
                row["reactions"] = new
            else:
                row.pop("reactions", None)
            self._lines = [r for r in self._lines if r["id"] != line_id]
            self._lines.append(row)
            self._pending[line_id] = row
        self._wake.set()
        return dict(row), ""

    def wait_loaded(self, timeout: float = LOAD_WAIT) -> bool:
        return self._loaded.wait(timeout)

    # ── 后台：启动加载、攒批写、裁剪 ──────────────────────────────────────

    def _client(self):
        if self._db is None:
            self._db = self._db_factory()
        return self._db

    def _coll(self):
        return (self._client().collection("bots").document(self.bot_name)
                .collection("app_chat").document(self.room).collection("lines"))

    def load(self) -> int:
        """从 Firestore 读回最近 KEEP_MAX 行并进内存（内存里已有的同 id 行优先）。返回读回几行。"""
        try:
            from google.cloud import firestore as _fs
            desc = _fs.Query.DESCENDING
        except Exception:   # noqa: BLE001 —— 测试里没有 google-cloud 也能跑
            log.debug("导入 google.cloud.firestore 失败，排序用字符串常量", exc_info=True)
            desc = "DESCENDING"
        try:
            docs = self._coll().order_by("seq", direction=desc).limit(KEEP_MAX).stream()
            got = []
            for d in docs:
                r = d.to_dict() or {}
                if r.get("id") and isinstance(r.get("seq"), int):
                    got.append({"id": str(r["id"]), "ts": float(r.get("ts") or 0),
                                "side": r.get("side") or "bot", "source": r.get("source") or "feishu",
                                "text": str(r.get("text") or "")[:TEXT_MAX],
                                "voice_ref": str(r.get("voice_ref") or ""), "seq": r["seq"]})
                    # 版本号（S3）：老行没有 ⇒ oseq 一次性补成 int(ts × 1000)，trev 补成 seq，rrev 补 0
                    g = got[-1]
                    g["oseq"] = r["oseq"] if isinstance(r.get("oseq"), int) else int(g["ts"] * 1000)
                    g["trev"] = r["trev"] if isinstance(r.get("trev"), int) else r["seq"]
                    g["rrev"] = r["rrev"] if isinstance(r.get("rrev"), int) else 0
                    if r.get("state") in STATES:
                        g["state"] = r["state"]
                    if isinstance(r.get("spoken"), bool):
                        g["spoken"] = r["spoken"]
                    if isinstance(r.get("log"), str):
                        got[-1]["log"] = r["log"]
                    clean_atts = _clean_atts(r.get("atts"))
                    if clean_atts:
                        got[-1]["atts"] = clean_atts
                    clean_quote = _clean_quote(r.get("quote"))
                    if clean_quote:
                        got[-1]["quote"] = clean_quote
                    clean_ui = _clean_ui(r.get("ui"))
                    if clean_ui is not None:
                        got[-1]["ui"] = clean_ui
                    if r.get("reactions"):
                        from .app_react import clean as _clean_reactions
                        reactions = _clean_reactions(r.get("reactions"))
                        if reactions:
                            got[-1]["reactions"] = reactions
            with self._lock:
                mine = {r["id"] for r in self._lines}
                merged = [r for r in got if r["id"] not in mine] + self._lines
                merged.sort(key=lambda r: r["seq"])
                self._lines = merged
                if got:
                    self._last_seq = max(self._last_seq, max(r["seq"] for r in got))
                self._trim_locked(self._clock())
            log.info("App 聊天影子已从 Firestore 读回 %d 行 (bot=%s room=%s)", len(got), self.bot_name, self.room)
            return len(got)
        except Exception as e:  # noqa: BLE001
            log.warning("App 聊天影子读回失败（只用内存）: %s", e)
            return 0
        finally:
            self._loaded.set()

    def flush(self) -> int:
        """把攒着的行写进 Firestore。返回写了几行；失败返回 0、行留着下次再写。"""
        with self._lock:
            batch_rows = list(self._pending.values())[:_BATCH_MAX]
        if not batch_rows:
            return 0
        try:
            db = self._client()
            coll = self._coll()
            batch = db.batch()
            for r in batch_rows:
                batch.set(coll.document(r["id"]), r)
            batch.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("App 聊天影子写 Firestore 失败（%d 行留着下次再写）: %s", len(batch_rows), e)
            return 0
        with self._lock:
            for r in batch_rows:
                # 写的途中同一 id 又被覆盖了就留着新版
                if self._pending.get(r["id"]) is r:
                    del self._pending[r["id"]]
            self._written_since_prune += len(batch_rows)
            due = (not self._pruned_once) or self._written_since_prune >= PRUNE_EVERY
        if due:
            self.prune()
        return len(batch_rows)

    def prune(self) -> int:
        """写时裁剪：删掉超出最近 KEEP_MAX 条的、以及早于 KEEP_DAYS 天的。失败只 log。"""
        try:
            from google.cloud import firestore as _fs
            desc = _fs.Query.DESCENDING
        except Exception:   # noqa: BLE001
            log.debug("导入 google.cloud.firestore 失败，排序用字符串常量", exc_info=True)
            desc = "DESCENDING"
        n = 0
        try:
            db = self._client()
            coll = self._coll()
            cutoff = self._clock() - KEEP_DAYS * 86400
            stale = list(coll.order_by("seq", direction=desc).offset(KEEP_MAX).limit(PRUNE_BATCH).stream())
            stale += list(coll.where("ts", "<", cutoff).limit(PRUNE_BATCH).stream())
            seen = set()
            batch = db.batch()
            k = 0
            for d in stale:
                if d.id in seen:
                    continue
                seen.add(d.id)
                batch.delete(d.reference)
                k += 1
                if k >= _BATCH_MAX:
                    batch.commit()
                    n += k
                    batch, k = db.batch(), 0
            if k:
                batch.commit()
                n += k
            if n:
                log.info("App 聊天影子裁掉 %d 行 (room=%s)", n, self.room)
        except Exception as e:  # noqa: BLE001
            log.warning("App 聊天影子裁剪失败（下次再裁）: %s", e)
        finally:
            with self._lock:
                self._pruned_once = True
                self._written_since_prune = 0
        return n

    def _run(self) -> None:
        self.load()
        while not self._stopping:
            self._wake.wait(FLUSH_INTERVAL)
            self._wake.clear()
            # 攒一下：刚 record 完立刻写会一行一批
            time.sleep(0.2)
            try:
                while self.flush() >= _BATCH_MAX:
                    pass
            except Exception:   # noqa: BLE001
                log.warning("App 聊天影子后台写异常", exc_info=True)

    def stop(self, flush: bool = True) -> None:
        self._stopping = True
        self._wake.set()
        if flush:
            try:
                self.flush()
            except Exception:   # noqa: BLE001
                log.warning("聊天影子停止前最后一次刷盘失败，未写的行会丢", exc_info=True)


def _dumps(obj) -> str:  # noqa: ANN001
    return _json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


#: 影子行 `atts` 每项允许的键（设计 §3.3）。别的键（尤其是服务器路径）一律不进 Firestore、不进回包。
ATT_KEYS = ("id", "kind", "name", "mime", "size", "w", "h", "cap")
ATTS_MAX = 9


def _clean_atts(atts) -> list:  # noqa: ANN001
    if not isinstance(atts, list):
        return []
    out = []
    for a in atts[:ATTS_MAX]:
        if not isinstance(a, dict) or not isinstance(a.get("id"), str) or not a.get("id"):
            continue
        item = {}
        for k in ATT_KEYS:
            v = a.get(k)
            if v is None:
                continue
            if k in ("size", "w", "h"):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    item[k] = int(v)
            elif isinstance(v, str):
                item[k] = v[:200]
        out.append(item)
    return out


def _clean_quote(q) -> Optional[dict]:  # noqa: ANN001
    """影子行 `quote` 的白名单（同 `_clean_atts` 的用意）：只留 `id from name kind part text att{id,kind,name}`，
    text 截 200 字。服务器路径一律不进。"""
    if not isinstance(q, dict):
        return None
    from .app_quote import preview
    return preview(q)


#: A2UI 卡片行的段 id 前缀（`cck-<id 主体>`）
UI_PREFIX = "cck"
UI_KEYS = ("v", "sid", "kind", "state", "place", "msgs", "template", "stage")
#: 一张卡的 `ui` 序列化后上限（字节）。选项卡 / 确认卡 1–3 KB；场景卡 `bg_board` 满额（12 个助手、各 8 条未决）约 36 KB。
#: 超了说明哪里不对，不记（App 只看到文字版）。Firestore 单文档上限 1 MiB，离得远。
UI_MAX_BYTES = 64_000


def _clean_ui(ui) -> Optional[dict]:  # noqa: ANN001
    """卡片数据只留白名单键、限大小（64 KB）。大表格超预算时先去掉 `stage.table` 并置 `table_cut=True`，
    优先保住 `fid`/`idx`/`total` 与卡片本体；仍超才返回 None。"""
    if not isinstance(ui, dict) or not isinstance(ui.get("msgs"), list) or not isinstance(ui.get("sid"), str):
        return None
    out = {k: ui[k] for k in UI_KEYS if k in ui}
    if "stage" in out and not isinstance(out["stage"], dict):
        out.pop("stage", None)
    try:
        if len(_dumps(out).encode("utf-8")) > UI_MAX_BYTES:
            stage = out.get("stage")
            if isinstance(stage, dict) and "table" in stage:
                st2 = {k: v for k, v in stage.items() if k != "table"}
                st2["table_cut"] = True
                out["stage"] = st2
                _log.info("卡片 %s 带 stage.table 超 %d 字节，已裁掉 stage.table 并标 table_cut=True",
                          ui.get("sid"), UI_MAX_BYTES)
        if len(_dumps(out).encode("utf-8")) > UI_MAX_BYTES:
            _log.warning("卡片 %s 太大（>%d 字节），影子里不存卡片本体", ui.get("sid"), UI_MAX_BYTES)
            return None
    except (TypeError, ValueError):
        return None
    return out


#: 「新的一行 bot 话记下了」的监听者（A2UI 卡片排在这一轮回复之后用，`voice/app_ui`）。在记行的线程里同步调，要快、不能抛。
_bot_line_listeners: list = []


def add_bot_line_listener(fn) -> None:  # noqa: ANN001
    if fn not in _bot_line_listeners:
        _bot_line_listeners.append(fn)


def _notify_bot_line(line_id: str) -> None:
    for fn in list(_bot_line_listeners):
        try:
            fn(line_id)
        except Exception:  # noqa: BLE001
            _log.debug("bot 行监听者出错", exc_info=True)


def _fit_text(item: dict, orig_text: str, room_bytes: int) -> tuple[dict, bool]:
    """保持 item 其余字段不变，二分裁剪 `text` 使整行 JSON <= room_bytes。返回 (item, 是否装得下)。"""
    cand = dict(item, text=orig_text)
    if len(_dumps(cand).encode("utf-8")) <= room_bytes:
        return cand, True
    cand = dict(cand, cut=True, text="")
    if len(_dumps(cand).encode("utf-8")) > room_bytes:
        return cand, False
    lo, hi = 0, len(orig_text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        cand["text"] = orig_text[:mid]
        if len(_dumps(cand).encode("utf-8")) <= room_bytes:
            lo = mid
        else:
            hi = mid - 1
    cand["text"] = orig_text[:lo]
    return cand, True


def _cut_to_fit(item: dict, room_bytes: int) -> dict:
    """单独一行就超预算（15 KiB RPC 回包保护）：按优先级优雅降级，保住卡片历史与 `stage` 同步元数据：
      1) 先只截 `text`（标 `cut: true`）；
      2) 仍超且含 `ui.stage.table` ⇒ 裁掉 `stage.table` 并标 `stage.table_cut = True`（保住 `fid`/`idx`/`total` 与 `msgs`）；
      3) 仍超（`msgs` 本体就超预算）⇒ 裁掉 `ui.msgs` 并标 `ui.ui_trimmed = True`：先尝试保留原 `stage`（若 `stage.table`
         本身很小则仍可直达全屏画板）；仍超再裁 `stage.table` 并标 `table_cut = True`；
      4) 极端兜底 ⇒ 仅留 `stage` 最小索引字段（含 `src`），再截 `text`。
    """
    orig_text = str(item.get("text") or "")
    fitted, ok = _fit_text(item, orig_text, room_bytes)
    if ok:
        return fitted
    ui = item.get("ui")
    if isinstance(ui, dict):
        ui2 = dict(ui)
        stage = ui2.get("stage")
        ui_no_table = ui2
        if isinstance(stage, dict) and "table" in stage:
            st2 = {k: v for k, v in stage.items() if k != "table"}
            st2["table_cut"] = True
            ui_no_table = dict(ui2, stage=st2)
            fitted, ok = _fit_text(dict(item, ui=ui_no_table), orig_text, room_bytes)
            if ok:
                return fitted
        if "msgs" in ui2:
            # `msgs` 本体已超预算：先裁 `msgs`，如果原 `stage`（含 `stage.table`）放得下就一并保住
            ui3_full = {k: v for k, v in ui2.items() if k != "msgs"}
            ui3_full["ui_trimmed"] = True
            fitted, ok = _fit_text(dict(item, ui=ui3_full), orig_text, room_bytes)
            if ok:
                return fitted
            ui3 = {k: v for k, v in ui_no_table.items() if k != "msgs"}
            ui3["ui_trimmed"] = True
            if ui3 != ui3_full:
                fitted, ok = _fit_text(dict(item, ui=ui3), orig_text, room_bytes)
                if ok:
                    return fitted
            st3 = ui3.get("stage")
            if isinstance(st3, dict):
                keep = {k: st3[k] for k in ("deck", "fid", "idx", "total", "kind", "title", "src", "table_cut")
                        if k in st3}
                ui4 = dict(ui3, stage=keep)
                fitted, ok = _fit_text(dict(item, ui=ui4), orig_text, room_bytes)
                if ok:
                    return fitted
    return fitted


# ── 进程里唯一的那一份 ────────────────────────────────────────────────────

_shadow: Optional[AppChatShadow] = None
_shadow_lock = threading.Lock()


def configure(bot_name: str, room: str, **kw) -> AppChatShadow:
    """`livekit_out.start` 调：这个进程的 App 聊天影子记到哪个房间。同一房间重复调不重建。"""
    global _shadow
    with _shadow_lock:
        if _shadow is not None and _shadow.bot_name == bot_name and _shadow.room == room:
            return _shadow
        if _shadow is not None:
            _shadow.stop()
        _shadow = AppChatShadow(bot_name, room, **kw)
        log.info("App 聊天影子: bots/%s/app_chat/%s/lines", bot_name, room)
        return _shadow


def get() -> Optional[AppChatShadow]:
    return _shadow


def reset() -> None:
    """测试用：去掉进程里的那一份（不写盘）。"""
    global _shadow
    with _shadow_lock:
        if _shadow is not None:
            _shadow.stop(flush=False)
        _shadow = None


def record(line_id: str, side: str, source: str, text: str, *, voice_ref: str = "",
           log: Optional[str] = None, atts: Optional[list] = None,
           quote: Optional[dict] = None, state: Optional[str] = None,
           ui: Optional[dict] = None, spoken: Optional[bool] = None) -> Optional[dict]:
    """【任意线程】记一行。没配置（这个 bot 没开 LiveKit）就什么都不做。"""
    s = _shadow
    if s is None:
        return None
    return s.record(line_id, side, source, text, voice_ref=voice_ref, log=log, atts=atts, quote=quote,
                    state=state, ui=ui, spoken=spoken)


def set_state(line_id: str, state: str) -> Optional[dict]:
    """【任意线程】见 `AppChatShadow.set_state`。没配置 → None。"""
    s = _shadow
    if s is None:
        return None
    try:
        return s.set_state(line_id, state)
    except Exception:  # noqa: BLE001
        log.warning("影子改状态失败", exc_info=True)
        return None


def attrs_for(line_id: str) -> dict:
    """【任意线程】这一行此刻的 `lk.transcription` 属性（`line_attrs`）。没配置 / 没这行 → 空。"""
    return line_attrs(get_line(line_id))


def get_line(line_id: str) -> Optional[dict]:
    """【任意线程】按段 id 取影子里的一行；没配置 / 没有返回 None。"""
    s = _shadow
    if s is None:
        return None
    try:
        return s.get_line(line_id)
    except Exception:  # noqa: BLE001
        log.warning("影子按 id 取行失败", exc_info=True)
        return None


def is_latest_bot(line_id: str) -> bool:
    """【任意线程】见 `AppChatShadow.is_latest_bot`。没配置 → True。"""
    s = _shadow
    return True if s is None else s.is_latest_bot(line_id)


def set_reaction(line_id: str, emoji: str, on: bool, side: str = "bot") -> tuple[Optional[dict], str]:
    """【任意线程】见 `AppChatShadow.set_reaction`。没配置 → `(None, "not_ready")`。"""
    s = _shadow
    if s is None:
        return None, "not_ready"
    return s.set_reaction(line_id, emoji, on, side)


def register_history_rpc(room) -> None:  # noqa: ANN001
    """在房间连接上注册 `cc.history`。`livekit_out._session` 每次连上调一次。

    入参 JSON `{"since_seq": int?, "limit": int?}`；回包见 `AppChatShadow.since`。
    预期调用方：App 的 `CCChatSync`（连上房间 / 回到前台时）。手机和 Mac 同一套。
    """
    import asyncio

    async def _history(data) -> str:  # noqa: ANN001
        s = _shadow
        if s is None:
            return _dumps({"ok": False, "error": "没有聊天影子", "lines": [], "more": False,
                           "last_seq": 0, "head_seq": 0})
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:   # noqa: BLE001
            log.debug("cc.history 请求 JSON 解析失败，按空请求处理", exc_info=True)
            req = {}
        if not isinstance(req, dict):
            req = {}
        if not s._loaded.is_set():
            await asyncio.get_running_loop().run_in_executor(None, s.wait_loaded, LOAD_WAIT)
        if req.get("mode") == "latest":
            bo = req.get("before_oseq")
            before = None
            if isinstance(bo, int) and not isinstance(bo, bool):
                before = (bo, str(req["before_id"])) if isinstance(req.get("before_id"), str) else bo
            resp = s.latest(req.get("limit", HISTORY_DEFAULT_LIMIT), before)
            log.info("cc.history latest: before=%s → %d 行 more=%s (from=%s)", bo, len(resp["lines"]),
                     resp["more"], getattr(data, "caller_identity", "?"))
            return _dumps(resp)
        resp = s.since(req.get("since_seq", 0), req.get("limit", HISTORY_DEFAULT_LIMIT))
        log.info("cc.history: since=%s → %d 行 more=%s (from=%s)", req.get("since_seq", 0),
                 len(resp["lines"]), resp["more"], getattr(data, "caller_identity", "?"))
        return _dumps(resp)

    try:
        room.local_participant.register_rpc_method(HISTORY_RPC, _history)
        log.info("聊天补拉 RPC 已注册: %s", HISTORY_RPC)
    except Exception:
        log.exception("注册 RPC 失败: %s", HISTORY_RPC)
