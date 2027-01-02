"""旧路径兼容壳（docs/architecture.md 5.2）：只给各机器上还没重新 deploy 的 skill 副本用。

壳用 `sys.modules` 指过去，新旧两个名字拿到的必须是**同一个模块对象**（补丁和全局状态不分叉），
而且副本实际用到的名字要在。删壳时连这个测试一起删。
"""
import importlib

import pytest

SHIMS = [
    # 旧路径, 新模块, 已部署的 skill 副本用到的名字
    ("closecrab.utils.gcp_env", "closecrab.infra.gcp_env", ()),
    ("closecrab.utils.stt", "closecrab.speech.stt", ()),
    ("closecrab.voice.tts_config", "closecrab.speech.tts_config", ("apply_tts_voice", "tts_voice")),
    # lecture-voice 的 offline_tts.py：`S._gemini_tts_stream`；同一个 import 路径上原来还能拿到 apply_tts_voice / tts_voice
    ("closecrab.voice.discord_voice_sidecar", "closecrab.playback.synth",
     ("_gemini_tts_stream", "apply_tts_voice", "tts_voice")),
]


@pytest.mark.parametrize("old,new,names", SHIMS, ids=[s[0] for s in SHIMS])
def test_shim_is_the_same_module(old, new, names):
    assert importlib.import_module(old) is importlib.import_module(new)
    for n in names:
        assert hasattr(importlib.import_module(old), n), f"{old}.{n}"
