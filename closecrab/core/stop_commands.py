"""语音通道的「急停任务」：语音助手转来的「停止」等整句口令，跟飞书打字急停效果一样。

飞书 / Discord 用户**直接打字**发「停」时，channel 在消息处理层就拦下来：
cancel pending input → `BotCore.interrupt_worker()` → 回「⏹ 已中断。」。
但语音助手（`~/lk-gemini-agent` 传话员）是经 **Firestore inbox** 把原话发过来的，
inbox 路径原来没有这道检查 —— 「停止」被当成普通消息排进队，bot 正在干长活时
还会卡在 per-user lock 后面，根本停不下来。这个模块补的就是这条路。

## 词表（跟 lk-gemini-agent `agent.py` 的 `_STOP_WORDS` 对拍）

Chris 2026-11-30 定的划分：

- `STOP_WORDS`：「停」「停停」「停停停」「stop」「停止」「停止执行」「停止任务」
  「取消」「打住」「急刹车」「停下」「别做了」「不要了」「算了」—— **一律是急停任务**，
  不看播放器状态。「停」已从播放口令表里删掉。
- 「停一下」「先停一下」「别播了」「暂停」这类**一律是暂停播放**（playback_commands
  管），不在这里。两张表不许有交集（模块加载时 assert）。
- 只认整句，归一化跟播放口令同一套（`playback_commands.normalize`：去前缀、
  标点、空白、大小写、句末语气词「呀啊吧嘛哈啦」）。

## 只认谁发来的

只认本 bot 自己的语音助手（sender == `<bot>-voice`，lk-gemini-agent 和
gemini_live_bridge 都这么写）和真人（chris / chrisya）。**别的 bot 经 inbox
发来的「停止」不触发** —— 否则 bot 之间互相派活时一句「停止」就能把对方急停。
（真人走 inbox 的那条在飞书里本来就转进了普通聊天路径，那里已有急停检查；
这里认它只是为了 Discord 这种没有聊天路径转接的 channel。）

## 为什么在 channel 的 inbox 入口、而不是 BotCore.handle_message 里

两者都在拿 per-user lock 之前，但 cancel pending input 要用 channel 自己的
`_pending_input`，而且飞书 inbox 走 `_execute_task` 会先发进度卡片 —— 一句
「停止」不该先刷出一张「执行任务」卡片再删掉。所以 channel 在派给
`_execute_task` 之前调 `try_handle()`，命中就直接收口。

回执是 `ControlReply(action="stop")`：只发文字，不进 TTS / voice-summary。
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from closecrab.core import playback_commands as _pc
from closecrab.core.playback_commands import ControlReply, normalize

log = logging.getLogger("closecrab.core.stop_commands")

STOP = "stop"

# 一律算急停任务，不看播放器状态。
STOP_WORDS: tuple[str, ...] = (
    "停", "停停", "停停停", "stop",
    "停止", "停止执行", "停止任务", "取消", "打住", "急刹车", "停下", "别做了", "不要了", "算了",
)

# 语音助手发给本体的标准急停命令（所有急停词都归一成这一句再发）。
STANDARD = "停止"

HUMAN_SENDERS = frozenset({"chris", "chrisya"})
VOICE_SENDER_SUFFIX = "-voice"

REPLY_STOPPED = "⏹ 已中断。"
REPLY_IDLE = "⏹ 当前没有正在执行的操作。"

_LOOKUP: dict[str, str] = {}
for _w in STOP_WORDS:
    _k = normalize(_w)
    assert _k not in _LOOKUP, f"急停词重复: {_w}"
    assert _pc.match(_w) is None, f"急停词跟播放口令撞车: {_w}"
    _LOOKUP[_k] = _w


def match(text: str) -> Optional[str]:
    """整句匹配急停词，返回命中的原词或 None。"""
    key = normalize(text)
    return _LOOKUP.get(key) if key else None


def is_trusted_source(from_bot: str, bot_name: str) -> bool:
    """只有本 bot 的语音助手和真人能经 inbox 急停。别的 bot 不行。"""
    f = (from_bot or "").strip().lower()
    if not f:
        return False
    if f in HUMAN_SENDERS:
        return True
    b = (bot_name or "").strip().lower()
    return bool(b) and f == b + VOICE_SENDER_SUFFIX


async def try_handle(
    core,
    user_key: str,
    text: str,
    *,
    from_bot: str,
    bot_name: str,
    cancel_pending: Optional[Callable[[], None]] = None,
) -> Optional[ControlReply]:
    """inbox 消息是来自可信来源的急停口令 → 急停并返回回执；否则 None（照常处理）。

    急停本身失败（interrupt 抛异常）也返回回执而不是 None：一句「停止」
    要是因此被当成任务派给模型，用户会以为停了，其实活还在跑。
    """
    if not is_trusted_source(from_bot, bot_name):
        return None
    try:
        w = match(text)
    except Exception:
        log.warning("急停判定异常，照常处理", exc_info=True)
        return None
    if w is None:
        return None
    if cancel_pending is not None:
        try:
            cancel_pending()
        except Exception:
            log.warning("急停：cancel pending input 失败", exc_info=True)
    try:
        interrupted = bool(await core.interrupt_worker(user_key))
    except Exception as e:
        log.error("急停：interrupt_worker 失败: %s", e, exc_info=True)
        return ControlReply(f"⚠️ 急停失败：{e}", action=STOP, ok=False)
    log.info("急停任务「%s」 from=%s user=%s interrupted=%s",
             w, from_bot, (user_key or "")[:12], interrupted)
    return ControlReply(REPLY_STOPPED if interrupted else REPLY_IDLE,
                        action=STOP, ok=interrupted)
