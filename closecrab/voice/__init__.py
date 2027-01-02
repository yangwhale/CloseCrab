# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""旧的语音包（搬家过渡中）。

现在还在这里的：`discord_voice_sidecar`（语音线程，文件名是历史遗留）、`livekit_out`（房间连接）、
`tts_config`（兼容壳）、`avatar_*`（数字人，待归档）。其余按 docs/architecture.md 第二节
搬去了 `speech/`、`playback/`、`livekit/`、`app/`；浏览器 /voice 通话（`livekit_io`、`instant_ack`、
`web/index.html`）2027-01-02 归档，见 docs/ARCHIVED.md。

本包不在顶层 import 任何子模块（子模块依赖 livekit / google-genai，非语音 bot 不该被迫装）。
"""
