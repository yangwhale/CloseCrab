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

"""从 Secret Manager 读密钥（进程内缓存）。

LiveKit 的两把密钥（`api_secret` 签 JWT、`native_secret` App 取票的 HMAC 共享密钥）
不放 Firestore：主库的读者远比「需要这两把的人」多，而 Secret Manager 可以按
secret 单独授权。`config/livekit` 里只留 url / api_key / allowed_rooms 这些不敏感项。

**读不到就抛 `SecretUnavailable`，不回退 Firestore。** 回退等于把「权限没配好」
藏成一条照常能用的连接，旧值也就永远删不掉。调用方记错误日志、让那一路起不来。

项目和 secret 名都能用环境变量覆盖，默认值见 `closecrab.constants`：
  CLOSECRAB_SECRETS_PROJECT             默认 = FIRESTORE_PROJECT
  CLOSECRAB_LIVEKIT_API_SECRET_NAME     默认 livekit-api-secret
  CLOSECRAB_LIVEKIT_NATIVE_SECRET_NAME  默认 livekit-native-secret

**本地一键版**（`CLOSECRAB_LOCAL_MODE=1`，`scripts/local-stack.sh` 设）：两把密钥直接取环境变量
`LIVEKIT_API_SECRET` / `CC_NATIVE_SECRET`（跟签票服务同名），设了就不碰 Secret Manager。
只在本地模式下认 —— 线上机器的环境里哪天多出一个同名变量，也不会悄悄顶掉 Secret Manager。
"""

from __future__ import annotations

import logging
import os
import threading

log = logging.getLogger("closecrab.utils.secrets")


class SecretUnavailable(RuntimeError):
    """Secret Manager 里取不到（没权限 / 不存在 / 库没装 / 值为空）。消息里不含密钥值。"""


_cache: dict[tuple[str, str, str], str] = {}
_lock = threading.Lock()
_client = None


def _get_client():
    global _client
    if _client is None:
        from google.cloud import secretmanager
        _client = secretmanager.SecretManagerServiceClient()
    return _client


def secrets_project() -> str:
    from ..constants import SECRETS_PROJECT_DEFAULT
    return os.environ.get("CLOSECRAB_SECRETS_PROJECT") or SECRETS_PROJECT_DEFAULT


def get_secret(name: str, *, project: str | None = None, version: str = "latest") -> str:
    """读一个 secret 的文本值（去首尾空白）。同一进程里只真正读一次；失败不缓存。"""
    project = project or secrets_project()
    key = (project, name, version)
    with _lock:
        if key in _cache:
            return _cache[key]
        path = f"projects/{project}/secrets/{name}/versions/{version}"
        try:
            resp = _get_client().access_secret_version(request={"name": path})
            value = resp.payload.data.decode("utf-8").strip()
        except Exception as e:
            # 异常文本里只有资源路径和错误码，不会带出值。
            raise SecretUnavailable(f"读 Secret Manager {path} 失败: {type(e).__name__}: {e}") from e
        if not value:
            raise SecretUnavailable(f"Secret Manager {path} 的值为空")
        _cache[key] = value
        return value


def clear_cache() -> None:
    """清缓存（测试用；轮换后不重启进程时也可以调）。"""
    with _lock:
        _cache.clear()


def _local_override(env_name: str) -> str:
    """本地模式下的环境变量覆盖；非本地模式或没设返回 ''。"""
    if os.environ.get("CLOSECRAB_LOCAL_MODE", "").strip() != "1":
        return ""
    return os.environ.get(env_name, "").strip()


def livekit_api_secret() -> str:
    val = _local_override("LIVEKIT_API_SECRET")
    if val:
        return val
    from ..constants import LIVEKIT_API_SECRET_NAME_DEFAULT
    return get_secret(os.environ.get("CLOSECRAB_LIVEKIT_API_SECRET_NAME") or LIVEKIT_API_SECRET_NAME_DEFAULT)


def livekit_native_secret() -> str:
    val = _local_override("CC_NATIVE_SECRET")
    if val:
        return val
    from ..constants import LIVEKIT_NATIVE_SECRET_NAME_DEFAULT
    return get_secret(os.environ.get("CLOSECRAB_LIVEKIT_NATIVE_SECRET_NAME") or LIVEKIT_NATIVE_SECRET_NAME_DEFAULT)
