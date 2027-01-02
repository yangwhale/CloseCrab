#!/usr/bin/env python3
"""Gemini 3.8 TTS 的输入约定，以及「换模型后还在放旧模型缓存」的回归测试。

## 守的是哪几件事

0. **代码默认模型 3.8 Flash，TTS_MODEL / Firestore tts.model 可切（不再读 ~/.closecrab/tts_model）；方括号情绪标签留在正文、整段一次请求**
   （Chris 2026-12-04 拍板）。
1. **PCM 缓存键带模型和风格。** 2026-12-04 发现：键原来只有「音色＋文本」，
   默认模型从 3.1 preview 换到 3.8 后，≤30 字的短句（工具进度提示）一直命中
   3.1 时代的缓存，同一条回复里前一句旧声音、后一句新声音。
2. **tts-generate 在 3.8 上不再把单个开头标签改写成英文导演指令**
   （3.8 把正文当逐字稿，那句英文会被念出来）。
3. **风格是整段一条固定描述**（TTS_STYLE）。google-genai < 2.25 的 Part 没有
   speech_metadata 字段，借 HttpOptions.extra_body 覆盖 contents；没配 style 时
   请求必须跟以前一模一样（不挂 extra_body）。
4. 流式路径两处 generate_content_stream 都要走 config_for_text。

跑法：`python3 -m pytest tests/test_tts_38_usage.py`
"""
from _src import source_of  # noqa: E402
import importlib.util
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  ✅", name)
    else:
        fail += 1
        print("  ❌", name, f"— {detail}" if detail else "")
        _failed.append(f"{name} — {detail}" if detail else name)


_failed: list = []


def _done():
    """一个 test_ 里所有 check 跑完再判：失败的条目一起列出来。"""
    bad = list(_failed)
    _failed.clear()
    assert not bad, "失败：\n" + "\n".join(bad)


import pytest  # noqa: E402

from closecrab.speech import gemini_tts as gt  # noqa: E402

_MISSING = object()


@pytest.fixture(autouse=True)
def _isolate_env_and_firestore():
    """用例会改 HOME / TTS_* 环境变量，第 5 节还把 google.cloud.firestore 换成假库 ——
    全部在用例结束时放回去，别漏给同进程后面的测试。"""
    env = dict(os.environ)
    saved_mod = sys.modules.get("google.cloud.firestore", _MISSING)
    try:
        import google.cloud as _gc
    except ImportError:
        _gc = None
    saved_attr = getattr(_gc, "firestore", _MISSING) if _gc is not None else _MISSING
    yield
    os.environ.clear()
    os.environ.update(env)
    if saved_mod is _MISSING:
        sys.modules.pop("google.cloud.firestore", None)
    else:
        sys.modules["google.cloud.firestore"] = saved_mod
    if _gc is not None:
        if saved_attr is _MISSING:
            if hasattr(_gc, "firestore"):
                delattr(_gc, "firestore")
        else:
            _gc.firestore = saved_attr

M38, M38L, M31 = "gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts", "gemini-3.1-flash-tts-preview"



def test_default_model_resolution():
    _failed.clear()
    print("\n## 1. 默认模型 = 3.8 Flash；TTS_MODEL > Firestore（tts_config 实时持有）> 默认；不再读本机文件")
    import tempfile  # noqa: E402
    _home = tempfile.mkdtemp()
    os.makedirs(os.path.join(_home, ".closecrab"))
    pathlib.Path(_home, ".closecrab", "tts_model").write_text(M38L + "\n")
    _old_home = os.environ.get("HOME")
    os.environ["HOME"] = _home
    os.environ.pop("TTS_MODEL", None)
    check("默认 3.8 Flash", gt.tts_model() == M38, gt.tts_model())
    check("本机文件 ~/.closecrab/tts_model 不再生效", gt.tts_model() == M38)
    os.environ["TTS_MODEL"] = M31
    check("环境变量优先", gt.tts_model() == M31)
    os.environ["TTS_MODEL"] = "  "
    check("TTS_MODEL 空白 → 默认", gt.tts_model() == M38)
    os.environ.pop("TTS_MODEL", None)
    os.environ["HOME"] = _old_home
    check("gemini_tts.tts_model 走 tts_config", "_live_tts_model()" in source_of("closecrab.speech.gemini_tts"))
    src = "[focus] 好，结果出来了。[thinking] 见 [1]。"
    check("_clean_text_for_tts 不动方括号情绪标签", gt._clean_text_for_tts(src) == src)
    check("不再有剥标签的 prepare_tts_text（Chris 定：标签留在正文）", not hasattr(gt, "prepare_tts_text"))
    _done()


def test_style_only_when_configured():
    _failed.clear()
    print("\n## 2. style 只在配置时才挂到请求上")
    from google.genai import types as genai_types  # noqa: E402

    cfg = genai_types.GenerateContentConfig(response_modalities=["AUDIO"])
    os.environ.pop("TTS_STYLE", None)
    check("没配 TTS_STYLE：config 原样返回（请求不变）", gt.config_for_text(cfg, "你好", M38) is cfg)
    os.environ["TTS_STYLE"] = "casual, friendly"
    c2 = gt.config_for_text(cfg, "你好", M38)
    body = (c2.http_options.extra_body or {}) if c2.http_options else {}
    parts = (body.get("contents") or [{}])[0].get("parts") or [{}]
    check("请求级 http_options 带着超时（不冲掉 90s 硬上限）",
          c2.http_options is not None and c2.http_options.timeout == gt._TTS_TIMEOUT_MS)
    check("配了 TTS_STYLE：extra_body 带 speechMetadata.style",
          parts[0].get("speechMetadata", {}).get("style") == "casual, friendly", body)
    check("extra_body 里的文本就是这一段", parts[0].get("text") == "你好", body)
    check("原 config 不被改动", cfg.http_options is None)
    check("旧模型不挂 style（3.1 不认 speechMetadata）", gt.config_for_text(cfg, "你好", M31) is cfg)
    os.environ.pop("TTS_STYLE", None)
    _done()


def test_cache_key_and_stream_path():
    _failed.clear()
    print("\n## 3. 缓存键带模型和风格")
    # 原来的 voice/discord_voice_sidecar.py（第 8 批拆开）：缓存键在 replay_buf，合成在 synth
    sidecar_src = source_of("closecrab.playback.replay_buf", "closecrab.playback.synth", "closecrab.playback.speak_queue")
    try:
        from closecrab.playback.replay_buf import _cache_key_for_batch
        os.environ["TTS_MODEL"] = M38L
        kdef = _cache_key_for_batch("跑条命令", "Orus")
        os.environ["TTS_MODEL"] = M38
        k38 = _cache_key_for_batch("跑条命令", "Orus")
        check("Lite 和 Flash 的缓存键不同", kdef != k38)
        os.environ["TTS_MODEL"] = M31
        k31 = _cache_key_for_batch("跑条命令", "Orus")
        os.environ["TTS_MODEL"] = M38
        os.environ["TTS_STYLE"] = "casual, friendly"
        k38s = _cache_key_for_batch("跑条命令", "Orus")
        os.environ.pop("TTS_STYLE", None)
        check("⭐ 换模型 → 键不同（不再放旧模型缓存）", k38 != k31)
        check("换 style → 键不同", k38 != k38s)
        check("同设置 → 键稳定", k38 == _cache_key_for_batch("跑条命令", "Orus"))
        import hashlib
        legacy = hashlib.sha256("48s|orus|跑条命令".encode()).hexdigest()
        check("⭐ 新键不等于旧格式的键（旧缓存自然失效）", k38 != legacy)
        os.environ.pop("TTS_MODEL", None)
    except ImportError as e:
        # 没装 discord 依赖的机器上退回静态检查
        print("  (sidecar 导入失败，改做源码检查:", e, ")")
        m = re.search(r"def _cache_key_for_batch.*?hexdigest\(\)", sidecar_src, re.S)
        check("缓存键源码里包含 model 和 tts_style()",
              m and "model" in m.group(0) and "tts_style()" in m.group(0))

    print("\n## 4. 流式路径：模型从 tts_model() 取，两处请求都挂 config_for_text")
    fn = re.search(r"async def _gemini_tts_stream\(.*?\n(?=async def |def )", sidecar_src, re.S).group(0)
    check("_gemini_tts_stream 用 tts_model()", "model = tts_model()" in fn)
    check("sidecar 里不再写死模型名", '"gemini-3.8-flash-tts"' not in sidecar_src and '"gemini-3.1-flash-tts-preview"' not in sidecar_src)
    # 12-16 起请求文本叫 req_text（0 字节后会换成去掉情绪标签的版本再试），config 也要跟着它算
    calls = re.findall(r"generate_content_stream\(\s*model=model, contents=req_text,\s*config=([^\n]+)", sidecar_src)
    check("两处正式请求都用 config_for_text", len(calls) == 2 and all("config_for_text(config, req_text" in c for c in calls), calls)
    check("LiveKit GeminiTTS 默认也走 tts_model()", "model or tts_model()" in source_of("closecrab.speech.gemini_tts"))
    _done()


def test_tts_generate_script():
    _failed.clear()
    print("\n## 5. tts-generate.py：默认 inline、3.8 Flash、zh-CN，3.8 上不再做单标签英文改写")
    for k in ("TTS_MODEL", "TTS_LANG", "TTS_STYLE", "TTS_STYLE_MODE"):
        os.environ.pop(k, None)
    p = ROOT / "skills/tts-generator/scripts/tts-generate.py"
    def load_tg():
        spec2 = importlib.util.spec_from_file_location("tts_generate", p)
        m = importlib.util.module_from_spec(spec2)
        spec2.loader.exec_module(m)
        return m
    # Firestore 换成空的假库：这里只测「什么都没配 → 代码默认值」，不读真库
    import types  # noqa: E402
    _fake_fs = types.ModuleType("google.cloud.firestore")
    class _EmptySnap:
        exists = False
        def to_dict(self): return None
    class _EmptyRef:
        def document(self, _): return self
        def collection(self, _): return self
        def get(self, timeout=None): return _EmptySnap()
    _fake_fs.Client = lambda project=None, database=None: _EmptyRef()
    sys.modules["google.cloud.firestore"] = _fake_fs
    import google.cloud  # noqa: E402
    google.cloud.firestore = _fake_fs
    tg = load_tg()
    check("默认模型 3.8 Flash", tg.TTS_MODEL == M38, tg.TTS_MODEL)
    check("默认语言码 zh-CN", tg.TTS_LANG == "zh-CN", tg.TTS_LANG)
    check("⭐ 3.8：单标签原样透传（不改写成会被念出来的英文指令）",
          tg._build_prompt("[seriously] 显存不够了") == "[seriously] 显存不够了")
    check("多标签原样透传", tg._build_prompt("[a] 一。[b] 二。") == "[a] 一。[b] 二。")
    src_tg = p.read_text()
    check("命令行默认 style-mode 是 inline", 'os.environ.get("TTS_STYLE_MODE", "inline")' in src_tg)
    check("脚本里不再写死模型名（只在注释和默认常量里）",
          all("gemini-3.8-flash-tts" not in line or line.lstrip().startswith(("#", "_DEFAULT_TTS_MODEL")) or "rejects" in line
              for line in src_tg.splitlines()))
    ka = tg._cache_key("你好", "orus", "gemini", "inline", "")
    kb = tg._cache_key("你好", "orus", "gemini", "inline", "casual, friendly")
    os.environ["TTS_MODEL"] = M38L
    tg2 = load_tg()
    kc = tg2._cache_key("你好", "orus", "gemini", "inline", "")
    check("缓存键区分 style", ka != kb)
    check("⭐ 缓存键区分模型", ka != kc)
    os.environ["TTS_MODEL"] = M31
    tg3 = load_tg()
    check("旧模型仍保留单标签改写", tg3._build_prompt("[seriously] 显存不够了").startswith("Say the following"))
    os.environ["TTS_LANG"] = "auto"
    check("TTS_LANG=auto → 不传语言码", load_tg().TTS_LANG == "")
    for k in ("TTS_MODEL", "TTS_LANG"):
        os.environ.pop(k, None)
    _done()


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-q", "-s"]))
