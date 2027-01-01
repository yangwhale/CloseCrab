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

"""主通道（host）配置的新旧兼容。纯函数、不依赖 Firestore，脚本也能 import。

主通道原名 feishu，2027-01-01 改名为 host（`channels/host.py`）。Firestore 里两套写法并存：

- `active_channel`：`"host"`（新）和 `"feishu"`（旧）**走同一条路**；
- 配置段：`channels.host`（新）优先，没有再用 `channels.feishu`（旧）。**整段选一处**，
  不逐字段拼 —— 这样「读到哪一段、回写就写哪一段」是唯一确定的，不会读一处写另一处。

迁移脚本 `scripts/migrate-feishu-to-host.py` 把旧段整段复制到 `channels.host`（旧段保留作回滚），
复制完两段内容一样，按上面的规则读的是 host 段。
"""

#: active_channel 里表示主通道的写法：新名 host、旧名 feishu。
HOST_CHANNEL_NAMES = ("host", "feishu")

#: 主通道的配置段：新 → 旧，按顺序取第一个存在的。
HOST_CONFIG_SECTIONS = ("host", "feishu")

#: 主通道在进程内的 channel 类型标记（`cfg["channel"]`、build_system_prompt、registry、
#: 会话目录里的 `.channel` 文件）。**暂沿用 "feishu"**：它会写进 registry 和日志，
#: 改它就是改行为；这次只改名不改行为，第二步拆插件时再议。
HOST_CHANNEL_TYPE = "feishu"


def is_host_channel(active_channel) -> bool:
    """active_channel 是否指主通道（"host" 或旧名 "feishu"）。"""
    return active_channel in HOST_CHANNEL_NAMES


def host_config_section(channels) -> str:
    """主通道配置在哪一段：`channels.host` 存在且是非空 dict 就用 "host"，否则 "feishu"。

    没有任何一段时也返回 "feishu"（老 bot 的缺省位置，回写落在老地方）。
    """
    channels = channels if isinstance(channels, dict) else {}
    host = channels.get("host")
    if isinstance(host, dict) and host:
        return "host"
    return "feishu"


def host_channel_config(bot_doc) -> tuple[str, dict]:
    """从 `bots/{name}` 文档取主通道配置：返回 (段名, 那一段的 dict)。段不存在给空 dict。"""
    channels = (bot_doc or {}).get("channels") or {}
    section = host_config_section(channels)
    cfg = channels.get(section)
    return section, (cfg if isinstance(cfg, dict) else {})
