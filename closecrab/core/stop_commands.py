"""急停任务的词表：「停」「停止」等整句口令，跟飞书 / Discord 打字急停、App 按住说话急停共用一套。

飞书 / Discord 用户**直接打字**发「停」时，channel 在消息处理层就拦下来：
cancel pending input → `BotCore.interrupt_worker()` → 回「⏹ 已中断。」。
BotCore（`bot.py`）、App 的按住说话（`voice/bot_voice_client.py`）、引用回复（`voice/app_quote.py`）
都用这里的 `match()` 判整句急停词。

## 词表（跟 lk-gemini-agent `agent.py` 的 `_STOP_WORDS` 对拍）

Chris 2026-11-30 定的划分：

- `STOP_WORDS`：「停」「停停」「停停停」「stop」「停止」「停止执行」「停止任务」
  「取消」「打住」「急刹车」「停下」「别做了」「不要了」「算了」—— **一律是急停任务**，
  不看播放器状态。「停」已从播放口令表里删掉。
- 「停一下」「先停一下」「别播了」「暂停」这类**一律是暂停播放**（playback_commands
  管），不在这里。两张表不许有交集（模块加载时 assert）。
- 只认整句，归一化跟播放口令同一套（`playback_commands.normalize`：去前缀、
  标点、空白、大小写、句末语气词「呀啊吧嘛哈啦」）。

## inbox 不能急停（2027-01-01 起）

以前本 bot 的语音助手（发件人 `<bot>-voice`）经 Firestore inbox 转来的「停止」也能急停
（`is_trusted_source` / `try_handle`）。但 inbox 的 `from` 是写入方自填的，任何能写
Firestore 的 agent 都能冒充 `<bot>-voice`；发送方（Gemini Live 语音助手）12-09 已归档，
messages 集合里也已没有这类消息，所以这条路整个删了：inbox 里任何发件人的「停止」都按普通
bot 派活处理。真人急停直接在飞书 / Discord / App 里说。
"""

from __future__ import annotations

import logging
from typing import Optional

from closecrab.core import playback_commands as _pc
from closecrab.core.playback_commands import normalize

log = logging.getLogger("closecrab.core.stop_commands")

STOP = "stop"

# 一律算急停任务，不看播放器状态。
STOP_WORDS: tuple[str, ...] = (
    "停", "停停", "停停停", "stop",
    "停止", "停止执行", "停止任务", "取消", "打住", "急刹车", "停下", "别做了", "不要了", "算了",
)

# 标准急停命令（lk-gemini-agent 把所有急停词归一成这一句；留着跟它对拍）。
STANDARD = "停止"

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
