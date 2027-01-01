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

"""Firestore-based bot-to-bot inbox with real-time on_snapshot listener.

Replaces BitableInbox (Lark Bitable polling) with Firestore push model.
Zero polling, zero Lark API consumption.

Firestore database: configured via FIRESTORE_PROJECT / FIRESTORE_DATABASE
Collection: messages/{auto-id}
"""

import asyncio
import collections
import inspect
import logging
from datetime import datetime, timezone

from google.cloud import firestore

from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
from .feishu_notify import NOTIFY_FLAG, NOTIFY_REGISTRY_KEY, cas_status

log = logging.getLogger("closecrab.utils.firestore_inbox")  # logger 名沿用搬家前的，见 docs/architecture.md 2.3

RESUBSCRIBE_INTERVAL = 3600  # re-subscribe every 1 hour to prevent silent gRPC disconnect
HEALTH_CHECK_INTERVAL = 60   # 看 listener.is_active 是否活, 死了主动 re-subscribe
# 根因: Firestore SDK watch.py:572 race - `_snapshot_callback` 可能在 push 时被
# 异步设为 None, BackgroundConsumer thread 抛 TypeError 后静默 die, 我们的
# callback 再也不被触发. RESUBSCRIBE_INTERVAL 兜底太慢 (1h), health check 缩到 60s.


class FirestoreInbox:
    """Bot-to-bot inbox backed by Firestore with real-time snapshot listener.

    Each message is a document in the 'messages' collection:
        {
            from: str,          # sender bot name
            to: str,            # recipient bot name
            instruction: str,   # task instruction
            status: str,        # pending -> processing -> done
            result: str,
            created_at: timestamp,

            # 多阶段任务协议字段 V1 (详见 docs/inbox-task-protocol.md)
            task_id: str,         # 同一任务多条消息共享 (8 字符 hex)
            task_name: str,       # 仅 kickoff 阶段 set, <= 80 字符
            phase: str,           # "" | "kickoff" | "progress" | "done"
            phase_seq: int,       # progress 1, 2, 3..., done 用最大序号
            phase_label: str,     # 短标签 (<= 30 字符), UI 显示用
            parent_task_id: str,  # V2 嵌套子任务用 (V1 保留)
        }
    """

    def __init__(self, bot_name: str, project: str = None, database: str = None):
        self._bot_name = bot_name
        self._project = project or FIRESTORE_PROJECT
        self._database = database or FIRESTORE_DATABASE
        self._db = firestore.Client(
            project=self._project,
            database=self._database,
        )
        self._messages = self._db.collection("messages")
        # async callback(from_bot, instruction, doc_id, task_id="",
        #                task_name="", phase="", phase_seq=0,
        #                phase_label="", parent_task_id="")
        # _dispatch 会通过 inspect 过滤掉 handler 不接受的 kwargs (向后兼容).
        self._on_message = None
        # async callback(from_bot, text, doc_id, *, to, id_type, card, plain) —— notify_only 消息走这里，
        # **不进 _on_message（那条会跑一轮 LLM）**。没设就不认领 notify 消息，留给发送脚本兜底直发。
        self._on_notify = None
        self._handler_sig_cache = None  # cache inspect.signature(handler)
        self._listener = None  # snapshot listener unsubscribe handle
        self._loop: asyncio.AbstractEventLoop | None = None
        self._processed_docs: collections.deque[str] = collections.deque(maxlen=1000)
        self._resubscribe_task: asyncio.Task | None = None
        self._health_check_task: asyncio.Task | None = None

    def set_handler(self, handler):
        """Set callback: async fn(from_bot, instruction, doc_id, **task_fields).

        task_fields = task_id, task_name, phase, phase_seq, phase_label,
        parent_task_id. 老 handler (无新字段) 仍兼容 — _dispatch 会过滤.
        """
        self._on_message = handler
        self._handler_sig_cache = inspect.signature(handler) if handler else None

    def set_notify_handler(self, handler):
        """「只通知、不触发 turn」的消息（`notify_only`，`scripts/feishu-notify.py` 交过来的）由谁显示。

        见 `closecrab/infra/feishu_notify.py`：设了才认领（pending → processing 的比较交换），
        认领成功就只调这个 handler，不调普通 inbox handler —— 零 turn、不占 per-user lock。
        """
        self._on_notify = handler

    def _advertise_notify(self) -> None:
        """在 `registry/{bot}` 上标 `notify_handoff: true`：告诉 feishu-notify.py「我认 notify_only」。

        **脚本只在看到这个标记时才交给 bot**。老版本 bot 的 listener 不认 `notify_only`，会把它当普通
        inbox 消息跑一轮 LLM —— 没有这道闸，脚本先上线、bot 还没重启的那段时间每条通知都会烧一个 turn。
        bot 挂了标记还在也不要紧：没人认领，脚本 6 秒后收回直发。
        """
        try:
            self._db.collection("registry").document(self._bot_name).set(
                {NOTIFY_REGISTRY_KEY: True}, merge=True)
        except Exception as e:  # noqa: BLE001
            log.warning(f"registry 标 {NOTIFY_REGISTRY_KEY} 失败（通知会走脚本直发）: {e}")

    def start(self, loop: asyncio.AbstractEventLoop):
        """Start real-time listener for pending messages addressed to this bot."""
        if self._listener:
            return
        self._loop = loop
        if self._on_notify:
            self._advertise_notify()
        self._subscribe()
        self._resubscribe_task = asyncio.run_coroutine_threadsafe(
            self._periodic_resubscribe(), loop
        )
        self._health_check_task = asyncio.run_coroutine_threadsafe(
            self._periodic_health_check(), loop
        )
        log.info(f"FirestoreInbox started: bot={self._bot_name}, db={self._database}")

    def _subscribe(self):
        """Subscribe to Firestore on_snapshot for pending messages."""
        query = (
            self._messages
            .where("to", "==", self._bot_name)
            .where("status", "==", "pending")
        )
        self._listener = query.on_snapshot(self._on_snapshot)

    async def _periodic_resubscribe(self):
        """Periodically re-subscribe to guard against silent gRPC stream disconnect."""
        while True:
            await asyncio.sleep(RESUBSCRIBE_INTERVAL)
            try:
                if self._listener:
                    self._listener.unsubscribe()
                self._subscribe()
                log.info("FirestoreInbox re-subscribed (periodic)")
            except Exception as e:
                log.error(f"FirestoreInbox re-subscribe failed: {e}")

    async def _periodic_health_check(self):
        """Check listener.is_active every HEALTH_CHECK_INTERVAL. Re-subscribe if dead.

        根因: Firestore SDK watch.py race - `_snapshot_callback` 异步 set None 后
        BackgroundConsumer thread 抛 TypeError 静默 die. `is_active` 是 SDK 公开
        property, 返回 `_consumer is not None and _consumer.is_active`.
        """
        while True:
            await asyncio.sleep(HEALTH_CHECK_INTERVAL)
            try:
                if self._listener is None:
                    continue  # stop() 已运行
                if self._listener.is_active:
                    continue  # 健康
                # listener 已 die (BackgroundConsumer thread 没在跑)
                log.warning(
                    "FirestoreInbox listener detected DEAD "
                    "(likely SDK race in watch.py), re-subscribing..."
                )
                old_listener = self._listener
                self._listener = None
                try:
                    old_listener.unsubscribe()
                except Exception as e:
                    log.debug(f"unsubscribe dead listener failed (expected): {e}")
                self._subscribe()
                log.info(
                    "FirestoreInbox re-subscribed after health-check "
                    "detected listener death"
                )
            except Exception as e:
                log.error(
                    f"FirestoreInbox health check failed: {e}", exc_info=True
                )

    def stop(self):
        """Unsubscribe the snapshot listener and cancel periodic tasks."""
        if self._resubscribe_task and not self._resubscribe_task.done():
            self._resubscribe_task.cancel()
            self._resubscribe_task = None
        if self._health_check_task and not self._health_check_task.done():
            self._health_check_task.cancel()
            self._health_check_task = None
        if self._listener:
            self._listener.unsubscribe()
            self._listener = None
            log.info("FirestoreInbox stopped")

    def _on_snapshot(self, doc_snapshots, changes, read_time):
        """Called by Firestore on_snapshot in a background thread.

        Only process ADDED documents (new pending messages).

        ⚠️ 顶层 try/except: 这个 callback 在 SDK BackgroundConsumer thread 跑,
        任何未捕获 exception 都会让 thread die (SDK 不会替我们 recover). die 后
        listener 静默不工作, 1h 后 RESUBSCRIBE 或 60s 后 health-check 才自愈.
        """
        try:
            self._process_changes(changes)
        except Exception as e:
            log.error(
                f"FirestoreInbox _on_snapshot exception (suppressed to keep "
                f"listener alive): {e}", exc_info=True
            )

    def _process_changes(self, changes):
        """实际处理 changes 的内层逻辑. 由 _on_snapshot 包 try/except 调用."""
        for change in changes:
            if change.type.name != "ADDED":
                continue
            doc = change.document
            doc_id = doc.id
            if doc_id in self._processed_docs:
                continue
            # Check status is still pending (not already processing/done)
            data = doc.to_dict()
            if data.get("status") != "pending":
                continue
            if data.get(NOTIFY_FLAG):
                self._take_notify(doc_id, data)
                continue
            self._processed_docs.append(doc_id)

            fields = doc.to_dict()
            from_bot = fields.get("from", "")
            instruction = fields.get("instruction", "")
            task_id = fields.get("task_id", "")

            # 多阶段任务协议字段 (V1). 老消息没有这些字段, get(..., default) 兜底.
            task_fields = {
                "task_name": fields.get("task_name", ""),
                "phase": fields.get("phase", ""),
                "phase_seq": int(fields.get("phase_seq", 0) or 0),
                "phase_label": fields.get("phase_label", ""),
                "parent_task_id": fields.get("parent_task_id", ""),
            }

            phase = task_fields["phase"] or "none"
            log.info(
                f"INBOX: got message from={from_bot} task_id={task_id} "
                f"phase={phase} seq={task_fields['phase_seq']} "
                f"instruction={instruction[:60]}"
            )

            # Mark processing
            self._messages.document(doc_id).update({"status": "processing"})

            if self._on_message and self._loop:
                asyncio.run_coroutine_threadsafe(
                    self._dispatch(
                        from_bot, instruction, doc_id, task_id, **task_fields
                    ),
                    self._loop,
                )

    def _take_notify(self, doc_id: str, data: dict) -> None:
        """notify_only：认领（跟发送脚本的兜底抢同一个字段）→ 交给 notify handler。认领不到就放手。"""
        if not self._on_notify or not self._loop:
            return                      # 没人显示：不认领，发送脚本等不到会收回去直发飞书
        self._processed_docs.append(doc_id)
        try:
            ok = cas_status(self._db, self._messages.document(doc_id), "pending", {"status": "processing"})
        except Exception as e:  # noqa: BLE001
            log.warning(f"INBOX notify 认领失败（交给发送方直发）: {e}")
            return
        if not ok:
            log.info(f"INBOX notify {doc_id} 已被发送方收回，跳过")
            return
        text = data.get("instruction", "") or ""
        log.info(f"INBOX: notify from={data.get('from', '')} (零 turn): {text[:60]}")
        asyncio.run_coroutine_threadsafe(self._dispatch_notify(doc_id, data), self._loop)

    async def _dispatch_notify(self, doc_id: str, data: dict) -> None:
        try:
            await self._on_notify(
                data.get("from", ""), data.get("instruction", "") or "", doc_id,
                to=data.get("notify_to", "") or "", id_type=data.get("notify_id_type", "") or "",
                card=bool(data.get("notify_card")), plain=bool(data.get("notify_plain")))
        except Exception as e:  # noqa: BLE001
            log.error(f"Inbox notify handler error: {e}", exc_info=True)
            self.mark_done(doc_id, f"error: {e}")

    async def _dispatch(
        self,
        from_bot: str,
        instruction: str,
        doc_id: str,
        task_id: str,
        **task_fields,
    ):
        """Dispatch inbox message to handler in the event loop.

        Backward compat: 通过 inspect.signature 过滤掉 handler 不接受的 kwargs,
        让老 handler (只有 task_id, 无 task_name/phase/...) 也能工作.
        """
        try:
            kwargs = {"task_id": task_id, **task_fields}
            sig = self._handler_sig_cache
            if sig is not None:
                params = sig.parameters
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in params.values()
                )
                if not accepts_var_kw:
                    # 只传 handler 命名的 kwargs, 其余丢弃 (老 handler 兼容)
                    kwargs = {k: v for k, v in kwargs.items() if k in params}
            await self._on_message(from_bot, instruction, doc_id, **kwargs)
        except Exception as e:
            log.error(f"Inbox handler error: {e}", exc_info=True)
            self.mark_done(doc_id, f"error: {e}")

    def send_to(
        self,
        target_bot: str,
        instruction: str,
        task_id: str = "",
        task_name: str = "",
        phase: str = "",
        phase_seq: int = 0,
        phase_label: str = "",
        parent_task_id: str = "",
    ):
        """Write a message to target bot's inbox (synchronous).

        多阶段任务协议字段全部可选, 不传走 fallback (老行为).
        详见 docs/inbox-task-protocol.md.
        """
        doc_data = {
            "from": self._bot_name,
            "to": target_bot,
            "instruction": instruction,
            "status": "pending",
            "result": "",
            "created_at": datetime.now(timezone.utc),
            # 多阶段任务协议字段 (V1)
            "task_id": task_id,
            "task_name": task_name,
            "phase": phase,
            "phase_seq": phase_seq,
            "phase_label": phase_label,
            "parent_task_id": parent_task_id,
        }
        try:
            _, doc_ref = self._messages.add(doc_data)
            log.info(
                f"INBOX: sent to {target_bot} phase={phase or 'none'} "
                f"task_id={task_id}: {instruction[:60]}"
            )
        except Exception as e:
            log.error(f"Inbox send failed: {e}")

    def mark_done(self, doc_id: str, result: str):
        """Mark a message as done with result (synchronous)."""
        try:
            self._messages.document(doc_id).update({
                "status": "done",
                "result": result[:10000],  # cap result size
            })
        except Exception as e:
            log.error(f"Inbox mark_done failed: {e}")

# ── 集合 GC ────────────────────────────────────────────────────────────────
# 2026-08-08：实查发现 messages 从来没有清理逻辑，累积到 3857 条，其中
#   pending    212 条 —— **全部发给已不存在的 bot**（g35f-tester / benchmark /
#              fake-* 等测试残留，以及 controlboard vs control-board 这种拼写
#              不一致），最老 132 天。收件人不存在就永远没人消费。
#   processing  30 条 —— bot 在 handler 跑到一半时挂掉留下的孤儿。派发前已置
#              processing，而重订阅只查 pending，所以它们既不会被重投递也不会
#              被处理，永久滞留。
# scheduled_jobs 早有 7 天 sweep，messages 这边一直是空白。

SWEEP_DONE_DAYS = 14        # done 是历史记录，留两周够回溯了
# error 留久一点 —— 它代表一次真实的失败，排查价值比 done 高。但**必须有上限**：
# 这个 sweep 自己会把孤儿 processing 标成 error，不清理的话就是自我喂养的泄漏。
# R4 审计时实测到 30 条 error 躺了 70-92 天，全是历次 sweep 自己造出来的。
SWEEP_ERROR_DAYS = 30
SWEEP_STUCK_HOURS = 24      # 卡这么久的 pending/processing 视为死信
_SWEEP_MIN_INTERVAL = 3600  # 集合有几千条，别每次 tick 都全扫


def sweep_messages(db_client, now=None, force: bool = False) -> dict:
    """清理 messages 集合里的历史与死信。返回统计。

    只由调度心跳调用（cron-tool tick），bot 进程不碰——多个 bot 同时扫同一张
    表纯属浪费，而心跳本来就是全局唯一的housekeeping 时机。
    """
    from datetime import datetime, timedelta, timezone

    now = now or datetime.now(timezone.utc)
    meta = db_client.collection("config").document("inbox_sweep")
    if not force:
        snap = meta.get()
        last = (snap.to_dict() or {}).get("last_swept_at") if snap.exists else None
        if last and (now - last).total_seconds() < _SWEEP_MIN_INTERVAL:
            return {"skipped": "too soon"}

    live_bots = {d.id for d in db_client.collection("bots").stream()}
    done_before = now - timedelta(days=SWEEP_DONE_DAYS)
    stuck_before = now - timedelta(hours=SWEEP_STUCK_HOURS)
    error_before = now - timedelta(days=SWEEP_ERROR_DAYS)
    stats = {"done": 0, "error": 0, "undated": 0, "dead_letter": 0,
             "orphan_processing": 0, "kept": 0}

    # 先把全量读完再动手。边 stream 边 delete 同一个 query，Firestore 的分页
    # 游标会因为文档消失而错位，每轮漏扫一批 —— 第一次跑就撞上了：统计说删了
    # 2527 条，集合实际少了 3726 条，两个数都不可信。
    plan_delete, plan_orphan = [], []
    for snap in list(db_client.collection("messages").stream()):
        x = snap.to_dict() or {}
        status, to = x.get("status"), x.get("to")
        created = x.get("created_at")
        if not created:
            # 没有时间戳就永远算不出年龄，也就永远扫不掉。终态的直接删 ——
            # 它已经不会再变了，留着只是垃圾；非终态的保守留下（可能正在写）。
            if status in ("done", "error"):
                plan_delete.append(snap.reference); stats["undated"] += 1
            else:
                stats["kept"] += 1
            continue

        if status == "done" and created < done_before:
            plan_delete.append(snap.reference); stats["done"] += 1
        elif status == "error" and created < error_before:
            plan_delete.append(snap.reference); stats["error"] += 1
        elif status == "pending" and to not in live_bots and created < stuck_before:
            # 收件人不存在 → 不可能有人消费，删了不会丢真实工作
            plan_delete.append(snap.reference); stats["dead_letter"] += 1
        elif status == "processing" and created < stuck_before:
            # 派发出去但没人结掉的孤儿。**标 error 而不是删** —— 它代表一次
            # 真实的、可能只做了一半的工作，删掉就查不出来了。
            plan_orphan.append(snap.reference); stats["orphan_processing"] += 1
        else:
            stats["kept"] += 1

    for ref in plan_delete:
        try:
            ref.delete()
        except Exception as e:
            log.warning(f"sweep delete failed {ref.id}: {e}")
    for ref in plan_orphan:
        try:
            ref.update({
                "status": "error",
                "result": f"orphaned in processing >{SWEEP_STUCK_HOURS}h (bot died mid-turn?)",
            })
        except Exception as e:
            log.warning(f"sweep orphan-mark failed {ref.id}: {e}")

    meta.set({"last_swept_at": now, "stats": stats}, merge=True)
    return stats
