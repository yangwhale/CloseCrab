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

"""`feishu_link` 开关：只切掉「真正连飞书」的那一小块（Chris 12-30）。

主通道对象（`HostChannel`，原名 `FeishuChannel`，见 channels/host/）同时扛着主事件循环、BotCore 会话、LiveKit / App 语音、
卡片、通知分发。关掉飞书时这些都要照常跑，只切两样：

1. **收**：不建 `lark_ws.Client`、不起 `feishu-ws` 线程（`HostChannel.run`）。
2. **发**：`HostChannel._client` 换成本模块的 `FeishuLinkOffClient`。它不持有真 lark client，
   **根本没有网络能力**；任何 `client.im.v1.<资源>.<方法>(req)` / `client.request(req)` 都在这里结束：
   - 写（create / reply / patch / update / delete / 上传 file・image / reaction …）→
     「成功但跳过」：`success()` 为真，`data.message_id` 等是占位串，调用方当发成功了往下走。
   - 读（get / list / message_resource.get / GET 的 `request`）→ 返回失败响应（`code=-1`），
     调用方走各自已有的「没取到」分支。读成功但没数据反而会在 `resp.data.items[0]` 这类地方炸。

App 那一路（`livekit/` 房间连接、app_chat 影子行、cc.ui 卡片）不经过 lark client，不受影响。

Firestore `bots/{name}.feishu_link`：`"on"` / `"off"`，**字段缺省 ＝ on**（老 bot 行为不变）。
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("closecrab.channels.feishu_link")

FIELD = "feishu_link"
ON, OFF = "on", "off"

_OFF_VALUES = {"off", "false", "0", "no", "disabled"}
_ON_VALUES = {"on", "true", "1", "yes", "enabled", ""}

#: 写操作成功后调用方会读的那几个字段，给个一眼能认出来的占位值。
PLACEHOLDER_ID = "feishu_link_off"

#: 按方法名判读写。不在读表里的一律按写处理（跳过 ＋ 报成功）。
_READ_METHODS = {"get", "list", "read_users", "search", "query", "batch_get", "mget"}
_ASYNC_BASES = _READ_METHODS | {"request", "create", "reply", "patch", "update", "delete",
                                "forward", "merge_forward", "upload"}


def parse(value: Any) -> bool:
    """Firestore 里的原始值 → 是否连飞书。缺省 / 不认识的值都按 on（宁可照旧连，也不误切）。"""
    if value is None:
        return True
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in _OFF_VALUES:
        return False
    if s not in _ON_VALUES:
        log.warning("feishu_link=%r 不认识，按 on 处理（只认 on / off）", value)
    return True


def _is_read(method: str, request: Any) -> bool:
    if method in ("request", "arequest"):
        hm = getattr(request, "http_method", None)
        return getattr(hm, "name", str(hm or "")).upper() == "GET"
    return method in _READ_METHODS or method.startswith(("get_", "list_"))


class _SkippedData:
    """写操作「成功」后的 data：调用方会取的 id 字段给占位串，其余属性一律 None。"""

    message_id = PLACEHOLDER_ID
    file_key = PLACEHOLDER_ID
    image_key = PLACEHOLDER_ID
    reaction_id = PLACEHOLDER_ID

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


class _SkippedRaw:
    def __init__(self, ok: bool):
        self.status_code = 200 if ok else 0
        self.headers: dict = {}
        self.content = (b'{"code":0,"msg":"skipped: feishu_link=off","data":{}}' if ok
                        else b'{"code":-1,"msg":"skipped: feishu_link=off"}')


class SkippedResponse:
    """长得像 lark `BaseResponse` 的结果。`skipped` 恒为真，方便测试和排查。"""

    skipped = True

    def __init__(self, op: str, ok: bool):
        self.op = op
        self.code = 0 if ok else -1
        self.msg = "skipped: feishu_link=off"
        self.data = _SkippedData() if ok else None
        self.file = None
        self.file_name = None
        self.raw = _SkippedRaw(ok)
        self.error = None

    def success(self) -> bool:
        return self.code == 0

    def get_log_id(self) -> str:
        return ""

    def get_troubleshooter(self) -> str:
        return ""


class FeishuLinkOffClient:
    """替身 lark client：同一套点号路径，调到哪里都不出网。

    `client.im.v1.message.create(req)` → 属性链每一级返回带路径的子替身，最后一级被调用时
    按方法名判读写并返回 `SkippedResponse`。`a` 开头的异步方法（`acreate` / `arequest`）返回协程。
    """

    #: 每个 op 第一次跳过打 info，之后打 debug —— 流式卡片每秒 patch 一次，别刷屏。
    _seen_ops: set = set()

    def __init__(self, bot_name: str = "", _path: tuple = ()):
        object.__setattr__(self, "_bot_name", bot_name)
        object.__setattr__(self, "_path", _path)

    def __getattr__(self, name: str) -> "FeishuLinkOffClient":
        if name.startswith("__"):
            raise AttributeError(name)
        return FeishuLinkOffClient(self._bot_name, self._path + (name,))

    def __repr__(self) -> str:
        return f"<FeishuLinkOffClient bot={self._bot_name} path={'.'.join(self._path) or '-'}>"

    def _method(self) -> tuple[str, bool]:
        """→ (同步方法名, 是否异步调用)。lark 的异步版一律是 `a` ＋ 同步名（acreate / arequest）。"""
        m = self._path[-1] if self._path else ""
        if m.startswith("a") and m[1:] in _ASYNC_BASES:
            return m[1:], True
        return m, False

    def __call__(self, request: Any = None, *args, **kwargs):
        method, is_async = self._method()
        op = ".".join(self._path) or "<client>"
        is_read = _is_read(method, request)
        level = logging.DEBUG if op in self._seen_ops else logging.INFO
        self._seen_ops.add(op)
        log.log(level, "feishu_link=off: 跳过飞书%s %s (bot=%s)",
                "读取" if is_read else "出站", op, self._bot_name)
        resp = SkippedResponse(op, ok=not is_read)
        if is_async:
            async def _coro():
                return resp
            return _coro()
        return resp


def make_client(bot_name: str) -> FeishuLinkOffClient:
    return FeishuLinkOffClient(bot_name)
