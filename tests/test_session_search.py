"""SessionIndex.search：FTS5 双分词 ＋ 短中文 LIKE 兜底。

回归：2026-06-10 改常驻连接时 `search()` 里两处 `with conn:` 缩进跑出了内部函数 /
if 块，之后每次调用都 NameError（会话召回整条坏掉）。
"""
from closecrab.utils.session_search import SessionIndex


def _idx(tmp_path):
    idx = SessionIndex("unit", db_dir=tmp_path)
    idx.index_turn(
        "u1", "host",
        "vLLM 的 prefix caching 怎么开？要改哪个参数",
        "vLLM 里 prefix caching 用 --enable-prefix-caching 打开，" + "解释" * 40,
        log_id="L1", ts=1000,
    )
    idx.index_turn(
        "u2", "host",
        "帮我查一下香港明天的天气怎么样",
        "", log_id="L2", ts=2000,
    )
    return idx


def test_search_latin_query_hits(tmp_path):
    rows = _idx(tmp_path).search("prefix caching")
    assert {r["log_id"] for r in rows} == {"L1"}
    assert {r["role"] for r in rows} == {"user", "assistant"}


def test_search_cjk_substring_via_trigram(tmp_path):
    rows = _idx(tmp_path).search("明天的天气")
    assert [r["log_id"] for r in rows] == ["L2"]


def test_search_short_cjk_falls_back_to_like(tmp_path):
    # 两个字：trigram 出不来，unicode61 也不匹配中文子串 → LIKE 兜底
    rows = _idx(tmp_path).search("香港")
    assert [r["log_id"] for r in rows] == ["L2"]


def test_search_filters_and_dedupe(tmp_path):
    idx = _idx(tmp_path)
    assert idx.search("prefix caching", user_id="u2") == []
    rows = idx.search("prefix caching", role="user")
    assert len(rows) == 1 and rows[0]["role"] == "user"
    assert idx.search("   ") == []
    assert idx.search("完全不存在的词语组合") == []
