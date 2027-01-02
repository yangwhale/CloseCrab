"""Bot 状态发给 App：参与者属性 `cc.bot.state`（`publish_agent_state`）、`cc.status`（`publish_status_line`），
以及不可靠数据包 `cc.bot.step`（`publish_step`）。全是旁路：没连上就丢（`cc.status` 先记下，连上时补发）。
"""

from __future__ import annotations

import json as _json
import logging
import time

from ..livekit import state

log = logging.getLogger("closecrab.voice.livekit_out")


# ── Bot 状态：发给 iOS 那块大屏 ──────────────────────────────────────
#
# 两条出口，**故意不同**，因为这两类东西的性质不一样：
#
#   publish_agent_state  当下的状态（在跑吗、几个子 agent、在等你吗）
#                        → 参与者属性。**有持久性**：客户端中途进来立刻看到现况。
#                          代价是每改一次走一趟信令，所以要去重、要限频。
#   publish_step         滚动的流水（刚读了哪个文件）
#                        → 数据包，**不可靠档**。过期就没用，丢了也无所谓，
#                          而且频率高，走属性会拿信令刷屏。
#
# 判据是「客户端晚来一秒还需要它吗」：需要 → 属性；不需要 → 数据包。

_STATE_ATTR = "cc.bot.state"
_STEP_TOPIC = "cc.bot.step"

_last_state_json: str | None = None
_last_state_at: float = 0.0
#: 上一份发出去的快照是哪一轮（`log`）。换轮的那一份不吃限频，见 `publish_agent_state`。
_last_state_log: str | None = None
_last_state_title: str = ""
#: 属性最快多久发一次。**不是画面流畅度旋钮，是信令预算** ——
#: 属性走的是信令通道，跟音视频抢的不是同一条路，但房间里每个人都要收。
_STATE_MIN_INTERVAL = 0.5


def publish_agent_state(payload: dict) -> None:
    """发一份「此刻的状态」。**没连上就静默丢弃**，这一路是旁路。

    同样的内容不重发（属性是覆盖语义，重发只是白花一趟信令）。
    """
    global _last_state_json, _last_state_at, _last_state_log, _last_state_title
    if not state._connected or state._loop is None or state._loop.is_closed():
        return
    try:
        text = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        log.exception("状态序列化失败，丢弃")
        return
    now = time.monotonic()
    # ⚠️ 比的时候把 `sec` 剔掉。它就是「跑了多久」，每次快照都在变 ——
    #    拿整份去比，**这个去重永远不命中**，等于没写。
    #    客户端的计时本来就是本地外推的，`sec` 晚几秒到没有影响。
    key = _json.dumps({k: v for k, v in payload.items() if k != "sec"},
                      ensure_ascii=False, sort_keys=True)
    if key == _last_state_json:
        return
    # ⚠️ 限频这里**只拦「没结束」的中间态**。turn 结束那一下必须立刻发出去，
    #    否则屏幕会停在「还在跑」上直到下一次状态变化 —— 而那可能是几分钟后。
    # ⚠️ 换了一轮（`log` 变了）的第一份也不拦：被拦掉的中间态**没有补发**，要等下一次状态变化。
    #    上一轮刚收尾（那一下刚发过）、紧接着下一轮开始（Inbox 排队的消息就是这样），
    #    新一轮的 log / task 会被吞掉 —— App 步骤详情页就认不出新的一轮。（2026-12-14）
    # ⚠️ 短标题（`title`）刚到的那一份也不拦：它是一轮里只来一次的后台结果，被拦掉就要等下一次状态变化才补上。
    log_id = payload.get("log")
    title = payload.get("title") or ""
    if (payload.get("on") and now - _last_state_at < _STATE_MIN_INTERVAL and log_id == _last_state_log
            and title == _last_state_title):
        return
    _last_state_json, _last_state_at, _last_state_log, _last_state_title = key, now, log_id, title
    try:
        state._loop.call_soon_threadsafe(_spawn_publish_state, text)
    except RuntimeError:
        pass


def publish_step(payload: dict) -> None:
    """发一条流水。丢了就丢了 —— 走不可靠档，别为它重传。"""
    if not state._connected or state._loop is None or state._loop.is_closed():
        return
    try:
        text = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        log.warning("步骤数据包序列化失败，这一步不推 App", exc_info=True)
        return
    try:
        state._loop.call_soon_threadsafe(_spawn_publish_step, text)
    except RuntimeError:
        pass


# ── 底部状态行（`cc.status`）：App 聊天页输入栏下面那行小灰字 ─────────────
#
# 内容跟飞书进度卡片底部那行一样（耗时 · ctx · 轮次 · worker · 模型），JSON 由
# `core/app_status.build_app_status` 产出。跟 `cc.bot.state` 分开一个键：那份是「这一轮在干什么」，
# 一轮结束就没有新内容了；这份空闲时也要在（ctx、轮次、模型），而且字段少、变得慢。
#
# 耗时不在里面 —— 给 `started_at`，App 自己每秒算，所以一轮里属性只在 ctx / 轮次变了时才动。

_STATUS_ATTR = "cc.status"

#: 上一次**发出去**（或没连上时记下）的原文。去重用；重连后补发也用它。
_last_status_text: str | None = None
_last_status_at: float = 0.0
#: 同一轮里 ctx / 轮次变化最快多久发一次。比 `cc.bot.state` 的 0.5 秒宽得多：
#: 这行字一秒变一次谁也不看，信令却是房间里每个人都要收的。
_STATUS_MIN_INTERVAL = 3.0


def publish_status_line(payload: dict) -> None:
    """发一份底部状态行。去重 + 限频；`busy` 翻转（开始 / 结束）那一下不限频。

    **没连上也记下来**（不发），连上房间时 `_session` 会补发最后一份 ——
    启动时那份空闲状态多半就是在连上之前算出来的，不记就丢了，App 要等到下一轮才有这行字。
    """
    global _last_status_text, _last_status_at
    try:
        text = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    except Exception:
        log.exception("状态行序列化失败，丢弃")
        return
    if text == _last_status_text:
        return
    now = time.monotonic()
    prev_busy = None
    if _last_status_text:
        try:
            prev_busy = bool(_json.loads(_last_status_text).get("busy"))
        except Exception:       # noqa: BLE001
            log.debug("上一条状态包解析失败，忙闲变化按未知算", exc_info=True)
            prev_busy = None
    flipped = prev_busy is None or prev_busy != bool(payload.get("busy"))
    if not flipped and now - _last_status_at < _STATUS_MIN_INTERVAL:
        return
    _last_status_text, _last_status_at = text, now
    # ⚠️ 先记下、再看连没连上。`_session` 那边是先置 `_connected` 再读这份 ——
    #    两边顺序反过来的话，恰好夹在中间的那一份两边都看不见，就丢了。
    if not state._connected or state._loop is None or state._loop.is_closed():
        return
    try:
        state._loop.call_soon_threadsafe(_spawn_publish_status, text)
    except RuntimeError:
        pass


def _spawn_publish_status(text: str) -> None:
    if state._room is None or state._loop is None:
        return
    state._loop.create_task(_do_publish_status(text))


async def _do_publish_status(text: str) -> None:
    room = state._room
    if room is None:
        return
    try:
        await room.local_participant.set_attributes({_STATUS_ATTR: text})
    except Exception as e:      # noqa: BLE001
        log.warning("发底部状态行失败: %s", e)


def _spawn_publish_state(text: str) -> None:
    if state._room is None or state._loop is None:
        return
    state._loop.create_task(_do_publish_state(text))


def _spawn_publish_step(text: str) -> None:
    if state._room is None or state._loop is None:
        return
    state._loop.create_task(_do_publish_step(text))


async def _do_publish_state(text: str) -> None:
    try:
        await state._room.local_participant.set_attributes({_STATE_ATTR: text})
    except Exception as e:      # noqa: BLE001
        # 发不出去不该把语音那一路带走，记一笔就算。
        log.warning("发状态失败: %s", e)


async def _do_publish_step(text: str) -> None:
    from livekit import rtc
    try:
        await state._room.local_participant.publish_data(
            text.encode("utf-8"), reliable=False, topic=_STEP_TOPIC)
    except Exception as e:      # noqa: BLE001
        log.debug("发流水失败（不可靠档，忽略）: %s", e)
