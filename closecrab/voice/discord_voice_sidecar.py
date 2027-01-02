"""兼容壳：旧路径，只给各机器上还没重新 deploy 的 skill 副本用（`lecture-voice` 的 `offline_tts.py` 用
`_gemini_tts_stream`）。新代码按用途 import：合成 `closecrab.playback.synth`，说话队列 / 语音线程
`closecrab.playback.speak_queue`，重播缓存 `closecrab.playback.replay_buf`。删除条件见 docs/architecture.md 5.2。"""
import sys

from closecrab.playback import synth as _m

sys.modules[__name__] = _m
