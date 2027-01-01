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

"""「只通知、不触发 turn」的消息：交给在跑的 bot 对等显示，bot 不在才直发飞书（2026-12-10）。

Chris 12-10：后台 agent 用 `scripts/feishu-notify.py` 发的进度只进飞书，CC App 里没有 ——
那个脚本直接调飞书 API，绕过了 bot，App（LiveKit）那一路根本不知道有这条。

## 做法：零 turn 的交接

    feishu-notify.py ──写一条 messages 文档（notify_only=True，status=pending）──► bot 的 inbox listener
                     ◄──────────── 6 秒内被认领（status 变了）＝ bot 接手 ─────────┘
                     └─ 没人认领 ──事务把 pending 改成 done（"fallback"）──► 自己直发飞书（老行为）

bot 那边（`FirestoreInbox._process_changes`）看到 `notify_only` 就**不交给普通 inbox handler**
（那条会跑一轮 LLM、占 per-user lock），而是交给 notify handler：飞书通道照脚本原样发同一条
（同一个收件人、同样的文字 / 卡片，`send_text`），再 `BotCore.broadcast_external("notice", …)`
扇给会话挂着的其他通道（App 里是 `ccn-` 左侧收件箱气泡）。全程**没有 turn**。

## 为什么不会发两遍 / 丢

认领和兜底都是**同一个字段上的比较交换**（`cas_status`，Firestore 事务）：bot 认领要求
`pending → processing`，脚本兜底要求 `pending → done`，谁先成功谁发、另一方看到不是 pending 就放手。
bot 没设 notify handler（Discord 主通道、Bitable inbox）时**不认领**，留给脚本兜底。
**老版本 bot 根本不认 `notify_only`**（会当普通 inbox 跑一轮 LLM），所以脚本先看 `registry/{bot}.notify_handoff`
（新版 inbox 起来时标的），没有就直接走老路，不写这条消息。

## 消息字段（在 inbox 原有字段之外）

    notify_only     True
    notify_to       收件人（open_id / chat_id）—— 脚本已经按 bot 配置解析好，bot 照用，两边收件人一定一致
    notify_id_type  open_id / chat_id
    notify_card     bool：渲染成卡片（含 markdown 表格时脚本已自动置真）
    notify_plain    bool：强制纯文本
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Callable, Optional

log = logging.getLogger("closecrab.utils.feishu_notify")

NOTIFY_FLAG = "notify_only"
#: 新版 bot 的 inbox 起来时在 `registry/{bot}` 上标这个（`FirestoreInbox._advertise_notify`）。
#: 脚本**只在看到它时**才交给 bot —— 老版本 bot 不认 notify_only，会把它当普通 inbox 跑一轮 LLM。
NOTIFY_REGISTRY_KEY = "notify_handoff"
#: 脚本等 bot 认领最多等这么久。bot 的 snapshot listener 正常亚秒级就到；等不到就当 bot 不在。
HANDOFF_WAIT = 6.0
HANDOFF_POLL = 0.3

_TABLE_RE = re.compile(r"^\s*\|.*\|\s*$\n^\s*\|[\s:|-]+\|\s*$", re.M)


def has_table(text: str) -> bool:
    return _TABLE_RE.search(text or "") is not None


def build_message(text: str, *, card: bool = False, plain: bool = False) -> tuple[str, str]:
    """→ `(msg_type, content)`。纯文本消息里飞书不渲染 markdown，含表格就走 bot 回复同款卡片。"""
    if (card or has_table(text)) and not plain:
        from ..channels.host import HostChannel
        return "interactive", json.dumps(HostChannel._build_reply_card(text), ensure_ascii=False)
    return "text", json.dumps({"text": text}, ensure_ascii=False)


def default_target(cfg: dict) -> str:
    """没给 --to 时发给谁：主通道配置段的 `voice_mode_users[0]`（跟脚本原来一样）。没有返回空串。

    `cfg` 是主通道那一段（`channels.host`，没有就是旧的 `channels.feishu`，见 utils/host_config.py）。
    """
    users = (cfg or {}).get("voice_mode_users") or []
    return users[0] if users else ""


def id_type_of(target: str) -> str:
    return "open_id" if (target or "").startswith("ou_") else "chat_id"


def send_text(client, target: str, id_type: str, text: str, *, card: bool = False,
              plain: bool = False) -> Optional[str]:
    """【阻塞】用 lark client 发一条。成功返回 None，失败返回原因。脚本和 bot 共用，飞书上看到的完全一样。"""
    from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
    msg_type, content = build_message(text, card=card, plain=plain)
    req = CreateMessageRequest.builder() \
        .receive_id_type(id_type) \
        .request_body(
            CreateMessageRequestBody.builder()
            .receive_id(target).msg_type(msg_type)
            .content(content).build()
        ).build()
    resp = client.im.v1.message.create(req)
    if not resp.success():
        return f"{resp.code} {resp.msg}"
    return None


# ── 比较交换（Firestore 事务）─────────────────────────────────────────────

def cas_status(db, ref, expect: str, new: dict) -> bool:  # noqa: ANN001
    """`ref.status == expect` 时原子地写入 `new`，返回是否写成。文档不在 / 状态不对返回 False。"""
    from google.cloud import firestore

    @firestore.transactional
    def _txn(txn) -> bool:  # noqa: ANN001
        snap = ref.get(transaction=txn)
        if not snap.exists or (snap.to_dict() or {}).get("status") != expect:
            return False
        txn.update(ref, new)
        return True

    return _txn(db.transaction())


# ── 脚本那一半：交给 bot，等认领，等不到就收回 ──────────────────────────────

def bot_accepts_notify(db, bot: str) -> bool:  # noqa: ANN001
    """这个 bot 跑的是认 notify_only 的新版本吗（registry 标记）。读不到按「不认」—— 走老路直发。"""
    try:
        snap = db.collection("registry").document(bot).get()
        return bool(snap.exists and (snap.to_dict() or {}).get(NOTIFY_REGISTRY_KEY))
    except Exception:  # noqa: BLE001
        log.debug("读 registry 的 notify 标记失败，按不认处理（走直发）", exc_info=True)
        return False


def notify_doc(bot: str, sender: str, text: str, target: str, id_type: str, *,
               card: bool = False, plain: bool = False) -> dict:
    return {
        "from": sender or bot,
        "to": bot,
        "instruction": text,
        "status": "pending",
        "result": "",
        "created_at": datetime.now(timezone.utc),
        NOTIFY_FLAG: True,
        "notify_to": target,
        "notify_id_type": id_type,
        "notify_card": bool(card),
        "notify_plain": bool(plain),
    }


def handoff_to_bot(db, bot: str, sender: str, text: str, target: str, id_type: str, *,  # noqa: ANN001
                   card: bool = False, plain: bool = False,
                   wait: float = HANDOFF_WAIT, poll: float = HANDOFF_POLL,
                   cas: Callable = cas_status, sleep: Callable = time.sleep,
                   clock: Callable = time.monotonic) -> bool:
    """写一条 notify_only 消息给 bot，等它认领。返回 True ＝ bot 接手了（脚本什么都不用再做）；
    False ＝ 没人接（文档已收回，调用方自己直发飞书）。任何异常都按「没人接」算，交给调用方直发 ——
    通知宁可走老路，也不能丢。"""
    try:
        _, ref = db.collection("messages").add(
            notify_doc(bot, sender, text, target, id_type, card=card, plain=plain))
    except Exception as e:  # noqa: BLE001
        log.warning("notify 交给 bot 失败（直发飞书）: %s", e)
        return False
    deadline = clock() + wait
    while True:
        try:
            snap = ref.get()
            status = (snap.to_dict() or {}).get("status") if snap.exists else None
        except Exception:  # noqa: BLE001
            log.debug("读 notify 文档状态失败，按还在排队", exc_info=True)
            status = "pending"
        if status != "pending":
            return True
        if clock() >= deadline:
            break
        sleep(poll)
    # 收回：只有还是 pending 才算收回成功；这一刻 bot 刚好认领了就交给 bot
    try:
        if cas(db, ref, "pending", {"status": "done", "result": "fallback: bot 没接，脚本直发飞书"}):
            return False
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("notify 收回失败（按 bot 没接算，直发飞书）: %s", e)
        return False
