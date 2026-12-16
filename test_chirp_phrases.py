"""chirp_phrases 词表 ＋ 学习词表热加载 ＋ stt-learn 分流规则 ＋ 确定性替换。"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from closecrab.utils import stt as S  # noqa: E402


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


P = _load(ROOT / "closecrab" / "voice" / "chirp_phrases.py", "_t_chirp_phrases")
L = _load(ROOT / "scripts" / "stt-learn.py", "_t_stt_learn")


# --- 内置词表 ----------------------------------------------------------------

def test_builtin_within_api_caps():
    ph = P.default_phrases()
    values = [v for v, _ in ph]
    assert len(values) == len(set(values))
    assert len(values) <= P.MAX_PHRASES
    assert all(0 < len(v) <= P.MAX_PHRASE_CHARS for v in values)
    assert sum(map(len, values)) <= P.MAX_TOTAL_CHARS
    assert all(b is None or 0 < b <= 20 for _, b in ph)


def test_every_boost_key_is_in_a_group():
    # 不在任何分组里的 key 会被 default_phrases() 静默忽略（旧表里有 FP8/FLOPS 等 7 个死条目）
    values = {v for v, _ in P.default_phrases()}
    assert set(P._PER_PHRASE_BOOST) <= values


def test_common_chinese_words_not_boosted():
    for w in ("语音", "推理", "训练", "对齐", "部署", "上下文"):
        assert dict(P.default_phrases())[w] is None


def test_misheard_terms_present():
    values = {v for v, _ in P.default_phrases()}
    for w in ("视觉塔", "[REDACTED]", "Exos", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]", "[REDACTED]",
              "[REDACTED]", "[REDACTED]", "MaxText", "[REDACTED]", "千问", "Pallas", "subagent"):
        assert w in values, w


# --- 学习词表 ----------------------------------------------------------------

def test_load_learned_missing_and_broken(tmp_path):
    assert P.load_learned(str(tmp_path / "none.json")) == []
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert P.load_learned(str(bad)) == []


def test_load_learned_validates(tmp_path):
    f = tmp_path / "l.json"
    f.write_text(json.dumps({"phrases": [
        {"value": "新词", "boost": 30}, {"value": ""}, {"value": "x" * 101},
        "裸字符串", {"value": "无boost"}, {"value": "坏boost", "boost": "abc"}]}))
    got = P.load_learned(str(f))
    assert got == [("新词", P._LEARNED_MAX_BOOST), ("裸字符串", None),
                   ("无boost", None), ("坏boost", None)]


def test_merged_dedup_builtin_wins_and_cap():
    builtin = P.default_phrases()
    merged = P.merged_phrases([("视觉塔", 16.0), ("全新词", None)])
    assert dict(merged)["视觉塔"] is None          # 内置那份的 boost 不被学习词表改
    assert merged[-1] == ("全新词", None)
    many = [(f"词{i}", None) for i in range(2000)]
    merged = P.merged_phrases(many)
    assert len(merged) == P.MAX_PHRASES
    assert merged[:len(builtin)] == builtin


def test_adaptation_hot_reload(tmp_path, monkeypatch):
    pytest.importorskip("google.cloud.speech_v2")
    f = tmp_path / "learned.json"
    monkeypatch.setenv("CLOSECRAB_STT_LEARNED", str(f))
    monkeypatch.setattr(S, "_chirp_adaptation_cache", None)
    monkeypatch.setattr(S, "_chirp_adaptation_key", None)
    n0 = len(S._chirp_adaptation().phrase_sets[0].inline_phrase_set.phrases)
    assert S._chirp_adaptation() is S._chirp_adaptation()      # 没变就复用
    f.write_text(json.dumps({"phrases": [{"value": "热加载测试词"}]}))
    ad = S._chirp_adaptation()
    vals = [p.value for p in ad.phrase_sets[0].inline_phrase_set.phrases]
    assert len(vals) == n0 + 1 and vals[-1] == "热加载测试词"


# --- 确定性替换 ----------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [
    ("你来一句我看看, cụ thể怎么实现的。", "你来一句我看看, 具体怎么实现的。"),
    ("这个跟世界塔真的是一点关系都没有", "这个跟视觉塔真的是一点关系都没有"),
    ("然后你再建一个新的仓库叫 Tylox 。", "然后你再建一个新的仓库叫 [REDACTED] 。"),
    ("一个是会员4a12b 的", "一个是[REDACTED]4a12b 的"),
    ("会员4 flash 里面", "[REDACTED]4 flash 里面"),
    ("会员优先", "会员优先"),          # 单独的「会员」不动
    ("会员4折", "会员4折"),
])
def test_transcript_fixes(raw, want):
    assert S.normalize_transcript(raw) == want


# --- stt-learn 分流 -------------------------------------------------------------

def _items(*texts):
    return [{"text": t, "assistant": ""} for t in texts]


def test_learn_merge_rules():
    items = _items("去看 Tylor 仓库", "Tylor 那边", "给小王发消息", "XYZ 框架")
    errors = [
        {"idx": 0, "wrong": "Tylor", "right": "泰罗", "kind": "term", "confidence": 0.6},
        {"idx": 1, "wrong": "Tylor", "right": "泰罗", "kind": "term", "confidence": 0.6},
        {"idx": 2, "wrong": "小王", "right": "小汪", "kind": "common", "confidence": 0.5},
        {"idx": 3, "wrong": "XYZ", "right": "Xyzzy", "kind": "proper_noun", "confidence": 0.9},
        {"idx": 0, "wrong": "仓库", "right": "视觉塔", "kind": "term", "confidence": 0.9},
    ]
    state = {}
    ch = L.merge(state, errors, items, {"视觉塔"}, min_count=2, today="2026-12-17", budget=10)
    added = {p["value"]: p for p in ch["added"]}
    assert set(added) == {"泰罗", "Xyzzy"}              # ≥2 次；高置信专有名词
    assert added["Xyzzy"]["boost"] == L.PROPER_NOUN_BOOST
    assert "boost" not in added["泰罗"]                 # 非专有名词不加 boost
    assert [c["right"] for c in state["candidates"]] == ["小汪"]
    assert ch["builtin_misses"][0]["right"] == "视觉塔"
    # 候选跨天累计，够数就转正
    ch2 = L.merge(state, errors[2:3], items, set(), 2, "2026-12-18", 10)
    assert [p["value"] for p in ch2["added"]] == ["小汪"]
    assert state["candidates"] == []


def test_learn_budget_and_output_loadable(tmp_path):
    items = _items("a b")
    errors = [{"idx": 0, "wrong": "a", "right": "AAA", "kind": "proper_noun", "confidence": 1.0}]
    state = {}
    ch = L.merge(state, errors, items, set(), 2, "2026-12-17", budget=0)
    assert ch["added"] == [] and state["candidates"][0]["right"] == "AAA"
    ch = L.merge(state, errors, items, set(), 2, "2026-12-17", budget=5)
    f = tmp_path / "l.json"
    L.atomic_write(str(f), state)
    assert P.load_learned(str(f)) == [("AAA", L.PROPER_NOUN_BOOST)]


def test_learn_rollback(tmp_path):
    f = tmp_path / "l.json"
    L.atomic_write(str(f), {"phrases": [{"value": "新"}]})
    log = tmp_path / "c.json"
    log.write_text(json.dumps({"time": "t", "before": {"phrases": []}}))
    L.rollback(str(log), str(f))
    assert json.loads(f.read_text()) == {"phrases": []}


def test_learn_rejects_composite_rights():
    items = _items("看那个 Tylox 厂库", "摸清卫壳奶酒")
    errors = [
        {"idx": 0, "wrong": "Tylox 厂库", "right": "[REDACTED] 仓库", "kind": "proper_noun", "confidence": 1.0},
        {"idx": 1, "wrong": "卫壳奶酒", "right": "[REDACTED]、[REDACTED]", "kind": "proper_noun", "confidence": 1.0},
    ]
    state = {}
    ch = L.merge(state, errors, items, {"[REDACTED]", "仓库"}, 2, "2026-12-17", 10)
    assert ch["added"] == [] and state["candidates"] == []
    assert [m["right"] for m in ch["builtin_misses"]] in (["[REDACTED]"], ["仓库"])
