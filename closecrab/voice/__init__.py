# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""旧的语音包（搬家过渡中）。

现在只剩两个兼容壳：`tts_config`（→ `speech.tts_config`）、`discord_voice_sidecar`（→ `playback.synth`），
给还没重新 deploy 的 skill 副本用，删除条件见 docs/architecture.md 5.2。其余按第二节搬去了
`speech/`、`playback/`、`livekit/`、`app/`；浏览器 /voice 通话、Zello、Discord 语音、数字人 2027-01-02 归档，见 docs/ARCHIVED.md。

本包不在顶层 import 任何子模块（子模块依赖 livekit / google-genai，非语音 bot 不该被迫装）。
"""
