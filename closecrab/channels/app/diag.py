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

"""App 通道：App 上传诊断包。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.AppChannel.__init__` 里初始化（docs/architecture.md 3.3.3）。
"""

from __future__ import annotations
import asyncio
import json as _json
import logging
import os
from datetime import datetime


from . import publish
log = logging.getLogger("closecrab.channels.livekit")

# ── 位置（Chris 12-23 10:21）：App 位置变了（移动几百米 / 隔半小时 / 换时区）才调一次 RPC `cc.loc {name, tz}`，
#    手机自己把坐标翻成粗略地名。服务端记下，**下一条**交给 bot 的消息在 `[当前时间: …]` 下面插一行
#    `[位置: <地名> · 时区 <tz>]`（时区不是香港时再带当地时间），插完就清 —— 不是每句都带。
#    只收粗略地名和时区，不收坐标（精确位置走加号里的「发送位置」，App 直接发成一条文字）。

# ── App 诊断日志远程上传（Chris 12-24 19:20）：App 把 diag 日志用字节流 `cc.diag` 传上来，服务端落盘到
#    `~/.closecrab/app-diag/<设备>/`，不用再靠同一 Wi-Fi 的 devicectl 拉。按需拉：往
#    `~/.closecrab/app-diag/REQUEST` 写分钟数（`scripts/app-diag-pull.sh`），频道每 5 秒查一次，
#    查到就对房间里的 App 调 RPC `cc.diag.upload {minutes}`，App 收到后上传最近 N 分钟。
DIAG_TOPIC = "cc.diag"
DIAG_UPLOAD_RPC = "cc.diag.upload"
DIAG_DIR = os.path.expanduser("~/.closecrab/app-diag")
DIAG_REQUEST = os.path.join(DIAG_DIR, "REQUEST")
DIAG_MAX_BYTES = 30 * 1024 * 1024


def _diag_path(sender: str, name: str) -> str:
    """落盘路径：<DIAG_DIR>/<设备名或 identity>/<HKT 时间>-<文件名>；名字只留安全字符。"""
    import re
    from datetime import timezone, timedelta
    dev = re.sub(r"[^A-Za-z0-9._-]", "_", sender or "unknown")[:64] or "unknown"
    base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "diag.log"))[:80] or "diag.log"
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    return os.path.join(DIAG_DIR, dev, f"{ts}-{base}")


def _take_diag_request() -> int:
    """有 REQUEST 文件就读出分钟数（默认 30，限 1..1440）并删掉；没有返回 0。"""
    try:
        with open(DIAG_REQUEST, encoding="utf-8") as f:
            raw = f.read().strip()
        os.remove(DIAG_REQUEST)
    except FileNotFoundError:
        return 0
    except Exception as e:  # noqa: BLE001
        log.warning("读诊断日志请求失败: %s", e)
        return 0
    try:
        n = int(raw or 30)
    except ValueError:
        n = 30
    return max(1, min(n, 1440))


class DiagMixin:

    def _on_diag_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        self._spawn(self._deliver_diag(reader, participant_identity))

    async def _deliver_diag(self, reader, sender: str) -> str:  # noqa: ANN001
        """读完一个 `cc.diag` 字节流并落盘。先读完再判；只收 App 用户、上限 30 MiB。返回落盘路径（不收返回空串）。"""
        info = getattr(reader, "info", None)
        ok = publish.is_app_identity(sender)
        buf, size, too_big = bytearray(), 0, False
        try:
            async for chunk in reader:
                size += len(chunk)
                if ok and not too_big:
                    if size > DIAG_MAX_BYTES:
                        too_big = True
                        buf.clear()
                    else:
                        buf.extend(chunk)
        except Exception as e:  # noqa: BLE001
            log.warning("读 App 诊断日志流失败 (from=%s): %s", sender, e)
            return ""
        if not ok or too_big:
            log.warning("App 诊断日志不收 (from=%s, %d 字节, 超限=%s)", sender, size, too_big)
            return ""
        attrs = dict(getattr(info, "attributes", None) or {})
        path = _diag_path(attrs.get("cc.device") or sender, str(getattr(info, "name", "") or "diag.log"))
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(bytes(buf))
        except Exception as e:  # noqa: BLE001
            log.warning("App 诊断日志落盘失败: %s", e)
            return ""
        log.info("App 诊断日志已收 (from=…%s): %s（%d 字节）", sender[-8:], path, size)
        return path

    async def _diag_request_watch(self) -> None:
        """【livekit loop】每 5 秒看一眼 REQUEST；有就对房间里每个 App 参与者调 `cc.diag.upload`。"""
        while True:
            await asyncio.sleep(5)
            minutes = _take_diag_request()
            if not minutes:
                continue
            room = getattr(self, "_diag_room", None)
            targets = [i for i in list(getattr(room, "remote_participants", {}) or {}) if publish.is_app_identity(i)] if room else []
            if not targets:
                log.warning("诊断日志请求 %d 分钟：房间里没有 App 在线", minutes)
                continue
            for ident in targets:
                try:
                    resp = await room.local_participant.perform_rpc(
                        destination_identity=ident, method=DIAG_UPLOAD_RPC,
                        payload=_json.dumps({"minutes": minutes}), response_timeout=15.0)
                    log.info("诊断日志请求已发给 …%s（%d 分钟）: %s", ident[-8:], minutes, str(resp)[:120])
                except Exception as e:  # noqa: BLE001
                    log.warning("诊断日志请求发给 …%s 失败: %s", ident[-8:], e)
