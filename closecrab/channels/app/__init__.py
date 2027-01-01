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

"""App 通道（`AppChannel`，原名 `LiveKitChannel` / `channels/app/`）：CloseCrab App 跟 bot 说话的那一路。

对端是 App，LiveKit 只是传输，而且这个通道自己不负责连接（挂在 `voice/livekit_out` 那条房间连接上）。
类按职责拆在本包的 mixin 文件里，拆法见 docs/architecture.md 3.3.3。这里只导出 `AppChannel`；
其余名字从定义它的子模块取（`protocol` / `publish` / `voice_in` / `files_in` / `rpcs` / `diag`）。
"""

from .channel import AppChannel

__all__ = ["AppChannel"]
