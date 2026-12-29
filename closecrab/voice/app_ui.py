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

"""A2UI 卡片在 LiveKit 上的薄绑定（A2UI 官方没有 LiveKit 绑定，协议只要求「按序可靠、能分帧、能带元数据」）。

**一张卡 ＝ 聊天影子里的一行**（`cck-<id 主体>`，side=bot，字段 `ui`，见 `app_chat_shadow`）：
跟普通消息同一套 `seq` / `oseq` / `trev` / `ts`，App 按同一个键排序；`cc.history` 补拉时原样带回（Chris 12-29 11:36：
卡片重启就没了、在列表里一直沉底 —— 都是因为没进影子）。所以不另设补拉接口。

| 名字 | 类型 | 方向 | 内容 |
|---|---|---|---|
| `cc.ui` | 文本流 | bot → 所有 App | 正文 ＝ 这张卡当前的 A2UI v1.0 消息数组（`[deleteSurface, createSurface]`），跟影子行 `ui.msgs` 一样；attributes ＝ 这一行的 `cc.oseq` / `cc.trev` / `cc.ts`（同 `lk.transcription`）＋ `lk.segment_id`（行 id）＋ `cc.sid` / `cc.kind` / `cc.state` / `cc.place`（场景卡另有 `cc.template`） |
| `cc.ui.action` | RPC | App → bot | `{"message": <A2UI renderer→agent 消息>, "gesture"?: "wobble"}` → `{ok, result, sid?, line?, reason?, detail?}` |

**排在这一轮回复后面**：BotCore 建卡时这一轮的回复文字往往还没进影子（语音回复要等播放器收下才记），
直接记会让卡片排在问题上面。所以建卡后先挂着：下一行 bot 的话记进影子、安静 `QUIET_S` 秒后再记卡片行并推送；
`MAX_WAIT_S` 秒还没等到（这一轮只有卡片没有字）就直接记。用户答完 / 确认 / 过期这类状态变化立刻改那一行。

**按播放时机推**（2026-12-29，语音模式下的 `<ui-card>`，开关 `bots/{name}.ui_card_sync`）：建卡时 `held=True`，
照上面的时机记进影子（`oseq` 跟着正文顺序），但先不推；语音念到它所在的那一批时 `release(sid)` —— 换个新 `seq`
（`oseq` / `trev` 不变，App 按 `oseq` 仍排在原处）再经 `cc.ui` 推。到点在记影子之前（卡在第一批）就记的时候直接推。

完整约定见 `docs/livekit-cross-end-contract.md` §5g，App 对接见 `docs/a2ui-app-handoff.md`。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from . import app_chat_shadow, livekit_out
from .livekit_out import _app_identities

log = logging.getLogger("closecrab.voice.app_ui")

TOPIC = "cc.ui"
ACTION_RPC = "cc.ui.action"
#: `cc.ui.action` 入参上限（字节）：一张卡的回传很小，超了就是不对
ACTION_MAX_BYTES = 8 * 1024
QUIET_S = 0.8
MAX_WAIT_S = 20.0


def row_ui(msgs: list, meta: dict) -> dict:
    """影子行里的 `ui` 字段。"""
    out = {"v": 1, "sid": meta["sid"], "kind": meta["kind"], "state": meta["state"], "place": meta["place"],
           "msgs": msgs}
    if meta.get("template"):
        out["template"] = meta["template"]
    return out


def publish_card(store, sid: str, *, send: bool = True, bump: bool = False) -> dict | None:  # noqa: ANN001
    """【任意线程】按这张卡的当前状态改（或新记）它在影子里那一行，再经 `cc.ui` 推给房间里所有 App。返回影子行（没开影子时 None）。

    确认卡还没处理时顺手排一次「到期再推」：到点没人点，App 上的卡自己变成「已过期」。
    `send=False`：只记影子不推（按播放时机推的卡先占好位置）；`bump=True`：内容没变也换个新 seq 再推（那张卡到点了）。
    """
    snap = store.snapshot(sid)
    if snap is None:
        return None
    msgs, meta = snap
    row = app_chat_shadow.record(meta["line"], "bot", "app", meta["text"], ui=row_ui(msgs, meta))
    if bump:
        row = app_chat_shadow.touch(meta["line"]) or row
    if not send:
        log.info("cc.ui %s %s 先记影子，等语音念到它再推", sid, meta["line"])
        return row
    attrs = {"lk.segment_id": meta["line"], "cc.sid": sid, "cc.kind": meta["kind"], "cc.state": meta["state"],
             "cc.place": meta["place"], **({"cc.template": meta["template"]} if meta.get("template") else {}),
             **app_chat_shadow.line_attrs(row)}
    body = json.dumps(msgs, ensure_ascii=False, separators=(",", ":"))

    async def _do(room) -> None:  # noqa: ANN001
        to = _app_identities(room)
        if not to:
            log.info("cc.ui %s trev=%s：房间里没有 App（已进影子，cc.history 补得回来）", sid, attrs.get("cc.trev"))
            return
        try:
            await room.local_participant.send_text(body, topic=TOPIC, attributes=attrs, destination_identities=to)
            log.info("cc.ui %s %s trev=%s state=%s → %d 个 App（%d 字节）", sid, meta["line"], attrs.get("cc.trev"),
                     meta["state"], len(to), len(body))
        except Exception as e:  # noqa: BLE001
            log.warning("cc.ui 推送失败 %s: %s", sid, e)

    livekit_out.run_in_room(_do)
    if meta["kind"] == "confirm" and meta["state"] == "pending":
        e = store.get(sid)
        if e is not None:
            _schedule_expiry_push(store, sid, e.expires)
    return row


def _schedule_expiry_push(store, sid: str, expires: float) -> None:  # noqa: ANN001
    def _fire() -> None:
        e = store.get(sid)
        if e is not None and e.state == "pending":
            publish_card(store, sid)

    t = threading.Timer(max(0.0, expires - time.time()) + 1.0, _fire)
    t.daemon = True
    t.start()


# ── 新卡排在这一轮回复之后 ─────────────────────────────────────────────────

class _Sequencer:
    """新卡等这一轮回复进了影子再记。按播放时机推的卡（`held`）记进影子但先不推，等 `release`。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: dict[str, Any] = {}          # sid → store
        self._held: set[str] = set()                # 还没到点的卡（在 _pending 里 ＝ 还没记影子）
        self._parked: dict[str, Any] = {}           # 已记影子、等到点再推：sid → store
        self._quiet: threading.Timer | None = None
        self._hooked = False

    def enqueue(self, store, sid: str, held: bool = False) -> None:  # noqa: ANN001
        with self._lock:
            if not self._hooked:
                app_chat_shadow.add_bot_line_listener(self._on_bot_line)
                self._hooked = True
            self._pending[sid] = store
            if held:
                self._held.add(sid)
        t = threading.Timer(MAX_WAIT_S, self._flush, args=([sid],))
        t.daemon = True
        t.start()

    def _on_bot_line(self, line_id: str) -> None:  # noqa: ARG002
        with self._lock:
            if not self._pending:
                return
            if self._quiet is not None:
                self._quiet.cancel()
            self._quiet = threading.Timer(QUIET_S, self._flush)
            self._quiet.daemon = True
            self._quiet.start()

    def _flush(self, only: list | None = None) -> None:
        with self._lock:
            sids = [s for s in self._pending if only is None or s in only]
            todo = []
            for s in sids:
                held = s in self._held
                self._held.discard(s)
                st = self._pending.pop(s)
                if held:
                    self._parked[s] = st
                todo.append((s, st, held))
        for sid, store, held in todo:
            try:
                publish_card(store, sid, send=not held)
            except Exception:  # noqa: BLE001
                log.warning("推卡片 %s 失败", sid, exc_info=True)

    def release(self, sid: str) -> None:
        """到点了：已记影子的换新 seq 再推；还没记影子的去掉「先不推」，记的时候直接推。"""
        with self._lock:
            store = self._parked.pop(sid, None)
            if store is None:
                self._held.discard(sid)
                return
        try:
            publish_card(store, sid, bump=True)
        except Exception:  # noqa: BLE001
            log.warning("推卡片 %s 失败", sid, exc_info=True)

    def flush_all(self) -> None:
        self._flush()


_SEQ = _Sequencer()


def enqueue_new_card(store, sid: str, held: bool = False) -> None:  # noqa: ANN001
    """【任意线程】新建的卡：等这一轮回复进了影子再记、再推（见模块文档）。
    `held=True`：记进影子（位置跟着正文）但先不推，等 `release(sid)`（语音念到它，`closecrab/ui/card_timing.py`）。"""
    _SEQ.enqueue(store, sid, held)


def release(sid: str) -> None:
    """【任意线程】按播放时机推的卡到点了。"""
    _SEQ.release(sid)


def flush_pending_for_tests() -> None:
    _SEQ.flush_all()


def parse_json(data) -> Any:  # noqa: ANN001
    raw = getattr(data, "payload", "") or ""
    if len(raw.encode("utf-8", "ignore")) > ACTION_MAX_BYTES:
        return None
    try:
        return json.loads(raw or "{}")
    except ValueError:
        return None


__all__ = ["TOPIC", "ACTION_RPC", "publish_card", "enqueue_new_card", "parse_json", "row_ui"]
