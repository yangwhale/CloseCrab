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

"""主通道 host（`HostChannel`）。类按职责拆在本包的 mixin 文件里，拆法见 docs/architecture.md 3.3.1。

这里只导出 `HostChannel`；其余名字从定义它的子模块取（`rules` / `feishu_cards` / `tasks` / `feishu_io` …）。
⚠️ monkeypatch 要打在**用到那个名字的子模块**上，打在包上子模块看不到。
"""

from .channel import HostChannel

__all__ = ["HostChannel"]
