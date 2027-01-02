"""bot 在自己房间里那条唯一连接的可变状态（线程、事件循环、房间、音源、音轨、待发音频、连接标志）。

只放数据，不放逻辑。`room` 写、`speaker` 和 `app/` 下几个发送模块读；跨文件一律写 `state.X`，
不要 `from .state import X` —— 这些名字会被重新赋值，`from import` 拿到的是导入那一刻的旧值
（docs/architecture.md 3.2 规则 2）。测试补丁也打在这里。
"""

from __future__ import annotations

import asyncio
import threading

# 房间名 == bot 名 == agent 那边的人格文件名。三处必须对齐，
# 所以这里不给改名的余地。

_thread: threading.Thread | None = None
_loop: asyncio.AbstractEventLoop | None = None
_room = None          # rtc.Room
_source = None        # rtc.AudioSource
_track = None         # rtc.LocalAudioTrack —— 没在说话时 mute 掉，见 `_gate`

_connected = False
_stopping = False
_pending = bytearray()          # 只在 _loop 线程里碰
_has_data: asyncio.Event | None = None
_stop_evt: asyncio.Event | None = None   # 让重连退避能被 /lkoff 立刻叫醒
_room_name: str | None = None            # 当前登记在 LiveKit 名单库里的房间名
