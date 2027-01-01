"""LiveKit 自己的房间名单 —— 独立的 Firestore 库 `livekit`，跟 bot 主库无关。

## 为什么单独一个库

签发服务（`infra/native-token/token_server.py`）要知道「有哪些房间」才能签票、
给 App 列房间。原来它直接读主库的 `bots/<名字>.channels.livekit.enabled` ——
于是跑签发服务的那台机器（也是对公网收 LiveKit UDP 的那台）手里拿着整个
主库的只读权限：各个 bot 的渠道令牌、`config/secrets` 部署密钥全在里面。

Firestore 的服务端 IAM 最细只能按**数据库**限定，做不到只放一个集合。所以
LiveKit 的东西单独放进 `livekit` 这个库，签发机器的服务账号只读这一个库
（IAM 条件锁 `resource.name`），主库它一个字都碰不到。2026-12-12 Chris 定的架构：
**谁用 LiveKit，谁往 LiveKit 的库里写**；bot 本体不知道这个库的存在。

## 写什么

`rooms/<房间名>`：

| 字段 | 含义 |
|---|---|
| `bot` | bot 名 |
| `room` | 房间名（默认等于 bot 名） |
| `enabled` | 用户意图：/lkon 后 true，/lkoff 后 false。签发服务只认这个 |
| `connected` | 这一刻本体那张嘴连没连在房间里 |
| `host` | 跑在哪台机器上 |
| `last_seen` | 心跳，每分钟写一次。将来要判「真在线」看它 |
| `display_name` | （可缺）App 上显示的名字，抄自主库 `bots/{bot}.display_name`（2026-12-20，见 `bot_profile`） |
| `avatar` | （可缺）头像，一个 emoji，抄自主库 `bots/{bot}.avatar`；App 改头像（RPC `cc.profile.set`）时重抄 |
| `voice` | （可缺）当前生效的 TTS 声音，抄自主库 `bots/{bot}.tts.voice`（没有就退回旧字段 `channels.discord.tts_voice`）；App 换声音（`cc.profile.set`）时重抄（2026-12-31） |
| `profile_rev` | （可缺）上面几项最后一次改的毫秒时间 |

名片这几项只有启动登记和 App 改名片时写，心跳不碰。主库里没有的字段这里**删掉**；
读主库失败时一个都不写（宁旧勿空）。签发服务在 `/api/rooms` 里把它们原样带给 App。

**不放任何密钥。** LiveKit 的 api_key 在 SFU 机器本地和 `config/livekit`（主库）里，api_secret 在 SFU 机器本地和 Secret Manager 里。

所有写操作失败只打 warning：名单写不进去不该影响 bot 出声。
"""

from __future__ import annotations

import logging
import socket
import threading
from typing import Callable

log = logging.getLogger("closecrab.voice.livekit_registry")

# 库名可用 `LIVEKIT_ROOMS_DATABASE` 覆盖（签票服务认同一个变量）。本地一键版设成 `(default)`：
# Firestore 模拟器的官方导出只导 (default) 库，命名库存不下来；`rooms` 跟主库集合名不冲突。
DEFAULT_DATABASE = "livekit"
COLLECTION = "rooms"
HEARTBEAT_SECONDS = 60

_lock = threading.Lock()
_hb_thread: threading.Thread | None = None
_hb_stop = threading.Event()
_client = None


def _db():
    global _client
    if _client is None:
        from google.cloud import firestore
        from ..constants import FIRESTORE_PROJECT
        _client = firestore.Client(project=FIRESTORE_PROJECT, database=database())
    return _client


def database() -> str:
    import os
    return os.environ.get("LIVEKIT_ROOMS_DATABASE", "").strip() or DEFAULT_DATABASE


def _write(room: str, fields: dict) -> None:
    """merge 写一份；值为 `None` 的字段删掉（名片字段清空时用）。"""
    try:
        from google.cloud import firestore
        doc = {k: (firestore.DELETE_FIELD if v is None else v) for k, v in fields.items()}
        _db().collection(COLLECTION).document(room).set(
            {**doc, "last_seen": firestore.SERVER_TIMESTAMP}, merge=True)
    except Exception as e:
        log.warning("写 LiveKit 名单失败 (room=%s, non-fatal): %s", room, e)


def register(bot: str, room: str, is_connected: Callable[[], bool], extra: dict | None = None) -> None:
    """语音客户端起来时调：登记 enabled=true，并起一条每分钟的心跳。

    `extra`：一起写的名片字段（`bot_profile.registry_fields()`，`None` 值 ＝ 删除该字段）。
    """
    global _hb_thread
    _write(room, {**(extra or {}), "bot": bot, "room": room, "enabled": True,
                  "connected": bool(is_connected()), "host": socket.gethostname()})
    with _lock:
        if _hb_thread is not None and _hb_thread.is_alive():
            return
        _hb_stop.clear()

        def _beat() -> None:
            while not _hb_stop.wait(HEARTBEAT_SECONDS):
                _write(room, {"connected": bool(is_connected())})

        _hb_thread = threading.Thread(target=_beat, daemon=True, name="livekit-registry-hb")
        _hb_thread.start()
    log.info("LiveKit 名单已登记 room=%s（库 %s）", room, database())


def update(room: str, fields: dict) -> None:
    """App 改了名片（`bot_profile`）：只写这几个字段（`None` ＝ 删除）。"""
    if room and fields:
        _write(room, fields)


def stop_heartbeat(room: str | None = None) -> None:
    """语音客户端停了（含 bot 正常退出）：停心跳，标 connected=false。**不改 enabled** ——
    进程重启不等于用户关掉了 LiveKit。"""
    _hb_stop.set()
    if room:
        _write(room, {"connected": False})


def set_disabled(room: str) -> None:
    """【/lkoff】用户主动关掉：enabled=false，签发服务下一轮刷新就把它从名单里拿掉。"""
    _write(room, {"enabled": False, "connected": False})
