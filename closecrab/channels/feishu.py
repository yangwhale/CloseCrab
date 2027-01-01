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

"""兼容旧名，新代码用 host（`closecrab.channels.host` / `HostChannel`）。

所有 bot 共用的主处理流程原来住在这个文件、叫 `FeishuChannel`，2027-01-01 改名为
host（主通道）。这里只转发，不放任何逻辑：

- `from closecrab.channels.feishu import FeishuChannel` 照旧能用，拿到的就是 `HostChannel`；
- 下划线开头的名字（`_TaskState`、`_TEXT_COMMANDS`、`_SELF_RESTART_COOLDOWN` …）经
  模块级 `__getattr__` 转到 host，读得到；
- ⚠️ **monkeypatch 要打在 `closecrab.channels.host` 上**。给这个壳模块赋值只改壳，
  host 里的代码看不到。
"""

from . import host as _host
from .host import *  # noqa: F401,F403
from .host import HostChannel

#: 旧类名。新代码用 HostChannel。
FeishuChannel = HostChannel

# 测试 / 脚本里直接 import 过的下划线名字，显式列出来（`import *` 不带下划线名字）。
from .host import (  # noqa: E402,F401
    _SELF_RESTART_COOLDOWN,
    _TEXT_COMMANDS,
    _TaskState,
)


def __getattr__(name: str):
    """其余名字（含下划线开头的）一律转到 host 模块。"""
    return getattr(_host, name)
