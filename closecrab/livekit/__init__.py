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

"""LiveKit 传输：连房间、出声、App 身份、房间登记。不放任何业务 RPC 和 App 协议（docs/architecture.md 第二节）。

⚠️ 包名跟 LiveKit SDK 的顶层包 `livekit` 同名：本仓库里一律写 `closecrab.livekit` / 相对导入，
SDK 照旧 `from livekit import rtc`（绝对导入，不会串）。"""
