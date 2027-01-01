"""讲课投屏（12-29）：`scripts/lecture-show.py` ＋ `show` 模板 ＋ `<send-file id=…>`。

- 工具在一份合成的书 HTML 上：--list、图（无头 Chromium 截图、不出网）、表（截断到 12×6 并注明）、动画（解内联 mp4）
- 输出里除了 `cc-file://` 没有任何 URL；产物只在私有目录
- show 模板三种 kind 的快照过官方 a2ui-core STRICT 校验；src 只收 cc-file，https 一律当不可用；没有回传动作
- `<send-file id=…>`：指定的 att id 一路传到附件仓库，跟卡片里的 cc-file 引用对得上（兜底：图作为普通附件进聊天）
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import sys

import pytest

pytest.importorskip("a2ui.core")
pytest.importorskip("bs4")

from closecrab.core import send_file as SF  # noqa: E402
from closecrab.ui import a2ui, cards  # noqa: E402
from test_a2ui_cards import _FakeApp, _core, store  # noqa: E402,F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _tool():
    spec = importlib.util.spec_from_file_location("lecture_show", os.path.join(ROOT, "scripts", "lecture-show.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# 一个最小的「书」：一张 SVG 图、一张 15 行 × 8 列的表、一段内联 mp4（内容随便，只验解码）
FAKE_MP4 = b"\x00\x00\x00\x20ftypisom" + b"x" * 200


def _book(tmp_path) -> str:
    rows = "".join("<tr>" + "".join(f"<td>r{i}c{j}</td>" for j in range(8)) + "</tr>" for i in range(15))
    html = f"""<!doctype html><html><head><meta charset="utf-8">
<style>body{{font-family:sans-serif}} .fbox{{border:1px solid #ccc}}</style>
<link rel="stylesheet" href="https://example.invalid/should-be-blocked.css"></head><body>
<h3 id="s1">一、先算账：贵在哪</h3>
<figure class="fbox" id="fig-a"><svg viewBox="0 0 200 100" width="100%"><rect x="10" y="10" width="80" height="50" fill="#1a73e8"/>
<text x="100" y="40">标题字</text></svg>
<figcaption><b>图 1　先看蓝块。后面还有一句。</b><span class="capmore">补充说明</span><sup class="ref">[<a href="http://x/y">I1</a>]</sup></figcaption></figure>
<p>这张表是拿来对照的。第二句。</p>
<table><tr>{"".join(f"<th>h{j}</th>" for j in range(8))}</tr>{rows}</table>
<h3 id="s2">二、动起来</h3>
<figure class="animcell" id="anim-b"><video autoplay loop muted src="data:video/mp4;base64,{base64.b64encode(FAKE_MP4).decode()}"></video>
<figcaption><b>窗口往前滑</b>：长度不变<span class="sub">（14 秒循环）</span></figcaption></figure>
</body></html>"""
    p = tmp_path / "book.html"
    p.write_text(html, encoding="utf-8")
    return str(p)


@pytest.fixture
def tool(tmp_path, monkeypatch):
    m = _tool()
    monkeypatch.setattr(m, "OUT_DIR", str(tmp_path / "out"))
    return m


def _card(out: str) -> dict:
    return json.loads(re.search(r"<ui-card>(.*?)</ui-card>", out, re.S).group(1))


def _urls(out: str) -> list[str]:
    return re.findall(r"[a-z][a-z0-9+.-]*://[^\s\"<>]+", out)


def test_list(tool, tmp_path):
    lines = tool.list_elements(_book(tmp_path)).splitlines()
    got = [ln.split("\t")[:2] for ln in lines]
    assert got == [["fig-a", "image"], ["tbl-1", "table"], ["anim-b", "video"]]
    assert lines[0].split("\t")[2] == "一、先算账" and lines[0].split("\t")[3] == "图 1 · 一、先算账"


def test_table(tool, tmp_path):
    out, hint = tool.show(_book(tmp_path), "tbl-1")
    assert "<send-file" not in out and "表" in hint
    d = _card(out)["data"]
    assert d["kind"] == "table" and len(d["columns"]) == 6 and len(d["rows"]) == 12
    assert "15 行 × 8 列" in d["note"] and d["caption"] == "第二句。"   # 表格前紧挨着的那一句
    c = cards.parse(_card(out))
    assert a2ui.validate(cards.build_messages("s", c)) is None
    assert _urls(out) == []


def test_video(tool, tmp_path):
    out, _ = tool.show(_book(tmp_path), "anim-b")
    m = re.search(r'<send-file id="([^"]+)" caption="([^"]*)">([^<]+)</send-file>', out)
    assert m, out
    aid, path = m.group(1), m.group(3)
    assert open(path, "rb").read() == FAKE_MP4
    assert path.startswith(str(tmp_path / "out")) and oct(os.stat(os.path.dirname(path)).st_mode)[-3:] == "700"
    d = _card(out)["data"]
    assert d["src"] == f"cc-file://{aid}" and d["kind"] == "video"
    assert d["caption"].startswith("窗口往前滑") and "14 秒" not in d["caption"]
    assert _urls(out) == [f"cc-file://{aid}"]                 # 私有通道之外没有任何 URL
    parsed = SF.parse(out)                                    # BotCore 剥出来的 id 跟卡片引用一致
    assert parsed.files[0].att_id == aid and parsed.files[0].ok


def _has_screenshot_backend() -> bool:
    if importlib.util.find_spec("playwright") is not None:
        return True
    try:
        _tool()._find_chrome()
        return True
    except SystemExit:
        return False


@pytest.mark.skipif(not _has_screenshot_backend(), reason="没装 playwright 且找不到本机 Chrome")
def test_figure_screenshot_offline(tool, tmp_path):
    out, _ = tool.show(_book(tmp_path), "fig-a")
    path = re.search(r">([^<]+\.png)</send-file>", out).group(1)
    data = open(path, "rb").read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    from PIL import Image
    w, h = Image.open(path).size
    assert w >= 1800                                           # 2× 清晰度（容器 960 CSS px）
    d = _card(out)["data"]
    assert d["title"] == "图 1 · 一、先算账" and d["caption"] == "先看蓝块。"
    assert _urls(out) == [d["src"]]


def test_soup_falls_back_to_html_parser(tool, tmp_path, monkeypatch):
    import bs4
    real_bs = bs4.BeautifulSoup
    seen = []

    class FakeBS(real_bs):
        def __new__(cls, markup, parser, *a, **kw):
            seen.append(parser)
            if parser == "lxml":
                raise bs4.FeatureNotFound("lxml unavailable")
            return real_bs(markup, parser, *a, **kw)

    monkeypatch.setattr(bs4, "BeautifulSoup", FakeBS)
    els = tool._elements(tool._soup(_book(tmp_path)))
    assert seen == ["lxml", "html.parser"]
    assert [e["id"] for e in els] == ["fig-a", "tbl-1", "anim-b"]


def test_shot_figure_falls_back_to_cdp_when_playwright_missing(tool, tmp_path, monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_pw(name, *a, **kw):
        if name == "playwright" or name.startswith("playwright."):
            raise ImportError("no playwright")
        return real_import(name, *a, **kw)

    called = []
    monkeypatch.setattr(builtins, "__import__", no_pw)
    monkeypatch.setattr(tool, "_shot_figure_cdp", lambda p, f, i: (called.append((p, f, i)) or b"\x89PNGfake"))
    assert tool._shot_figure(_book(tmp_path), "fig-a", 0) == b"\x89PNGfake"
    assert len(called) == 1 and called[0][1:] == ("fig-a", 0)


def _book2(tmp_path) -> str:
    """表格前一大段带引用角标的正文（分词器 tbl-1 那种）、带 caption 的表、h2 里有徽章 span（投机解码那种）。"""
    long_p = ("<p><b>为什么敢用大词表：一笔嵌入账</b> <span class=\"tag d\">推导</span> 训练时输入嵌入和输出层是同一张矩阵"
              "<sup class=\"ref\">[<a class=\"ri\" href=\"http://x\" title=\"I462\">I462</a>]</sup>；"
              "服务时才拆成两份 [P12]。下表按一张算：</p>")
    html = f"""<!doctype html><html><head><meta charset="utf-8"></head><body>
<h2><span class="badge">为什么</span>为什么要投机解码</h2>
{long_p}
<table><tr><th>a</th></tr><tr><td>1</td></tr></table>
<p>{"很长" * 50}的一句话没有句号</p>
<table><tr><th>b</th></tr><tr><td>2</td></tr></table>
<table><caption>表 9　上下文对比 [I7]。第二句不要</caption><tr><th>c</th></tr><tr><td>3</td></tr></table>
</body></html>"""
    p = tmp_path / "book2.html"
    p.write_text(html, encoding="utf-8")
    return str(p)


def test_table_caption_one_short_sentence_no_refs(tool, tmp_path):
    els = {e["id"]: e for e in tool._elements(tool._soup(_book2(tmp_path)))}
    assert els["tbl-1"]["caption"] == "下表按一张算"             # 只取紧挨表格的那一句，不抓整段、不带 [I462]
    assert len(els["tbl-2"]["caption"]) <= tool.TABLE_CAP_MAX     # 没有短句也压到 60 字以内
    assert els["tbl-3"]["caption"] == "表 9 上下文对比。"           # 有 caption 用 caption 的第一句，去掉 [I7]
    assert all(not re.search(r"\[[IP]\d+", e["caption"]) for e in els.values())


def test_section_title_skips_badge_span(tool, tmp_path):
    els = tool._elements(tool._soup(_book2(tmp_path)))
    assert els[0]["section"] == "为什么要投机解码"                # 不再是「为什么为什么要投机解码」
    assert tool._title(els[0]) == "表 1 · 为什么要投机解码"


def test_unknown_id(tool, tmp_path):
    with pytest.raises(SystemExit):
        tool.show(_book(tmp_path), "nope")


# ── show 模板 ───────────────────────────────────────────────────────────

IMG_SHOW = {"template": "show", "data": {"kind": "image", "title": "图 3 · 先算账", "caption": "先看灰线。",
                                         "section": "一、先算账", "src": "cc-file://ls0123abcd"}}
VID_SHOW = {"template": "show", "data": {"kind": "video", "title": "动画", "src": "cc-file://lsv"}}
TBL_SHOW = {"template": "show", "data": {"kind": "table", "title": "表 1", "columns": ["a", "b"],
                                         "rows": [["1", "2"], ["3", "4"]], "note": "原表更大"}}


def _comps(msgs) -> dict:
    return {c["id"]: c for c in msgs[1]["createSurface"]["components"]}


@pytest.mark.parametrize("spec", [IMG_SHOW, VID_SHOW, TBL_SHOW], ids=lambda s: s["data"]["kind"])
def test_show_strict_and_zoom(spec):
    card = cards.parse(spec)
    msgs = cards.build_messages("s1", card)
    assert a2ui.validate(msgs) is None
    comps = _comps(msgs)
    assert comps["zoom"]["component"] == "Modal"
    assert comps["zoom_btn"]["action"].get("functionCall")   # 放大看是本地 Modal，不回传
    kind = spec["data"]["kind"]
    if kind == "image":
        assert comps["v_img"]["url"] == comps["z_img"]["url"] == "cc-file://ls0123abcd"
        assert comps["z_img"]["variant"] == "largeFeature"
    elif kind == "video":
        assert comps["v_vid"]["url"] == "cc-file://lsv"
    else:
        assert comps["v_hrow"]["component"] == "Row" and comps["cut"]["text"] == "原表更大"
    assert cards.ACTIONS["show"] == {}


def test_show_rejects_https_and_bad_refs():
    for src in ("https://upload.wikimedia.org/a.png", "cc-file://../etc", "cc-file://", "file:///etc/passwd", 3):
        c = cards.parse({"template": "show", "data": {"kind": "image", "title": "x", "src": src}})
        assert c.data["src"] == ""
        comps = _comps(cards.build_messages("s", c))
        assert comps["v_na"]["text"] == cards.MEDIA_UNAVAILABLE and "zoom" not in comps
    with pytest.raises(cards.CardError):
        cards.parse({"template": "show", "data": {"kind": "audio", "title": "x"}})
    with pytest.raises(cards.CardError):
        cards.parse({"template": "show", "data": {"kind": "image"}})


def test_show_text_version_has_no_ref():
    t = cards.text_version(cards.parse(IMG_SHOW))
    assert t.startswith("🖼 图 3 · 先算账") and "cc-file" not in t and "先看灰线。" in t
    t = cards.text_version(cards.parse(TBL_SHOW))
    assert "| a | b |" in t and "原表更大" in t


def test_show_dispatch_pushes_card_and_tts_clean(store):  # noqa: F811
    app = _FakeApp()
    core = _core([app])
    out, ask = core.dispatch_ui("我给你弹了张图。<ui-card>" + json.dumps(IMG_SHOW, ensure_ascii=False) + "</ui-card>", "u")
    assert out == "我给你弹了张图。" and ask is None
    assert [store.get(s).spec["template"] for s in app.pushed] == ["show"]


# ── <send-file id=…> ────────────────────────────────────────────────────

def test_send_file_id_attr(tmp_path):
    f = tmp_path / "a.png"
    f.write_bytes(b"\x89PNG" + b"0" * 50)
    p = SF.parse(f'<send-file id="ls_ok-1" caption="图 1">{f}</send-file>'
                 f'<send-file caption="x" id="bad id!">{f}</send-file>'
                 f'<send-file caption="说 id=&quot;y&quot;">{f}</send-file>')
    assert [x.att_id for x in p.files] == ["ls_ok-1", "", ""]
    assert p.files[0].caption == "图 1" and all(x.ok for x in p.files)
    assert "send-file" not in p.text
