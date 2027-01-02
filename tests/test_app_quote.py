#!/usr/bin/env python3
"""App「引用」第一期（`app/quote.py` ＋ `channels/app/` ＋ 影子 `quote` 字段）。

设计稿以 App 仓库 `docs/quote-design.md` 为准（R1–R16，Chris 12-15 23:25 拍板全按推荐）。要钉住的：
  1. 纯逻辑：`quote` 白名单、标题行（谁的什么）、截断 2000 → 前 1500 ＋ 后 400、`> ` 块、预览无路径、飞书回显行
  2. R11：正文是急停词 / 播放口令 / 命令 ⇒ 整条不带引用
  3. `cc.post` 带 quote：交给 bot 的格式（`[from: …]` → 引用块 → 空行 → 正文）、整条引用用影子原文、
     选中一段用 App 的、文件引用带 `[Attached …(saved at …)]`、过期明说、不合法的引用不拒正文
  4. 影子行 `quote`（预览、无路径、`cc.history` 带出来）、别的设备先 `cc.line.quote` 后 `lk.transcription`
  5. 按住说话带 `cc.quote` attribute
  6. `cc.caps` 属性、契约表登记

跑法：`python3 -m pytest -q test_app_quote.py`。不起 LiveKit。
"""
import asyncio
import json
import sys
import time
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.channels.app import channel as LC, voice_in as LV  # noqa: E402
from closecrab.app import history_audio as app_audio  # noqa: E402
from closecrab.app import chat_shadow as S  # noqa: E402
from closecrab.app import files as AF  # noqa: E402
from closecrab.app import quote as Q  # noqa: E402
from _livekit_harness import GOOD, ByteReader, Env, FakeSTT  # noqa: E402
from test_app_files import (OTHER_APP, ATT1, Reader, _jpeg, _no_path,  # noqa: E402,F401
                            room, shadow, store)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _post(env, payload, caller=GOOD):
    data = types.SimpleNamespace(payload=json.dumps(payload, ensure_ascii=False), caller_identity=caller)
    return json.loads(_run(env.lk._rpc_post(data)))


def _bot_q(text="方案 B 的显存估算是 92 GB", qid="ccr-1a27375d56c", part=False):
    return {"v": 1, "id": qid, "from": "bot", "name": "Jarvis", "kind": "text", "part": part, "text": text}


# ── 1. 纯逻辑 ────────────────────────────────────────────────────────────

def test_parse_quote_whitelist_and_rejects():
    q = Q.parse_quote({**_bot_q(), "evil": "/home/x", "name": "J" * 100})
    assert q == {"id": "ccr-1a27375d56c", "from": "bot", "name": "J" * 40 + "…", "kind": "text",
                 "part": False, "text": "方案 B 的显存估算是 92 GB"}
    assert Q.parse_quote(json.dumps(_bot_q())) == Q.parse_quote(_bot_q())     # JSON 字符串（cc.voice attribute）
    for bad in (None, "", "{", [], {**_bot_q(), "v": 2}, {**_bot_q(), "id": "../x"},
                {**_bot_q(), "from": "x"}, {**_bot_q(), "kind": "video"}, {**_bot_q(), "text": "  "},
                {"v": 1, "id": "ccf-1", "from": "bot", "kind": "file"},                     # 文件没 att
                {"v": 1, "id": "ccf-1", "from": "bot", "kind": "file", "att": {"id": "../../etc"}}):
        assert Q.parse_quote(bad) is None, bad
    f = Q.parse_quote({"v": 1, "id": "ccf-1", "from": "bot", "name": "Jarvis", "kind": "file",
                       "att": {"id": ATT1, "kind": "file", "name": "report.md", "path": "/etc/x"}})
    assert f["att"] == {"id": ATT1, "kind": "file", "name": "report.md"}


def test_title_lines_say_whose_what():
    t = lambda **k: Q.title({"from": "bot", "kind": "text", **k})  # noqa: E731
    assert t() == "[引用消息 · 你的回复]"
    assert t(part=True) == "[引用消息 · 你的回复中的一段]"
    assert t(**{"from": "me"}) == "[引用消息 · 我说的]"
    assert t(**{"from": "me", "kind": "voice"}) == "[引用消息 · 我说的（语音转写）]"
    assert t(**{"from": "notice"}) == "[引用消息 · 提示]"
    assert t(kind="file") == "[引用消息 · 你发的文件]"
    assert t(kind="image") == "[引用消息 · 你发的图片]"
    assert t(**{"from": "me", "kind": "image"}) == "[引用消息 · 我发的图片]"
    assert t(**{"from": "me", "kind": "file"}) == "[引用消息 · 我发的文件]"
    assert Q.title({"from": "bot", "kind": "file"}, expired_name="report.md") == \
        "[引用消息 · 你发的文件 report.md（服务端已清理，内容拿不到了）]"


def test_truncate_2000_keeps_head_1500_tail_400():
    s = "x" * 2000
    assert Q.truncate(s) == s
    s = "a" * 1500 + "m" * 600 + "z" * 400
    out = Q.truncate(s)
    head, mid, tail = out.split("\n")
    assert head == "a" * 1500 and tail == "z" * 400
    assert mid == "……（中间省略 600 字）……"
    assert (Q.LIMIT, Q.HEAD, Q.TAIL) == (2000, 1500, 400)


def test_block_quotes_every_line_and_empty_lines():
    b = Q.block(_bot_q(), full_text="第一行\n\n第三行")
    assert b == "[引用消息 · 你的回复]\n> 第一行\n>\n> 第三行"
    assert Q.with_body(b, "正文") == b + "\n\n正文"


def test_preview_cuts_200_and_has_no_path():
    q = Q.parse_quote(_bot_q(text="字" * 1500))
    p = Q.preview({**q, "path": "/home/x", "att": {"id": ATT1, "kind": "file", "name": "a", "_dir": "/home/y"}})
    assert len(p["text"]) == 201 and p["text"].endswith("…")
    assert "part" not in p and "path" not in p and p["att"] == {"id": ATT1, "kind": "file", "name": "a"}
    assert Q.preview({"id": "x", "from": "bot", "kind": "bogus"}) is None


def test_echo_line_for_feishu():
    assert Q.echo_line(Q.parse_quote(_bot_q())) == "「引用 Jarvis：方案 B 的显存估算是 92 GB」"
    me = Q.parse_quote({"v": 1, "id": "ccv-1", "from": "me", "name": "我", "kind": "voice", "text": "长" * 100})
    e = Q.echo_line(me)
    assert e.startswith("「引用 我：[语音] 长") and e.endswith("…」")
    f = {"from": "bot", "name": "Jarvis", "kind": "file", "att": {"id": ATT1, "name": "report.md"}}
    assert Q.echo_line(f) == "「引用 Jarvis：[文件] report.md」"


def test_control_body_r11():
    for t in ("停", "停止", "stop", "暂停", "继续", "/restart", "/status x", "退出"):
        assert Q.is_control_body(t), t
    for t in ("这个很好，再把表格加一列", "/tmp/a.txt 看看这个", "", "停一下再说吧，先改第三节"):
        assert not Q.is_control_body(t), t


# ── 2. cc.post 带引用 ────────────────────────────────────────────────────

def test_post_text_quote_full_text_from_shadow(store, room, shadow):
    full = "方案 B 的显存估算是 92 GB，\n其中 KV cache 占 31 GB ……完整版"
    shadow.record("ccr-1a27375d56c", "bot", "voice", full)
    env = Env()            # 默认带飞书主通道：飞书接这一轮（inject）＋ 回显
    try:
        r = _post(env, {"cid": "q1", "text": "这个很好，再把表格加一列显存", "atts": [],
                        "quote": _bot_q(text="方案 B 的显存估算是 92 GB，…（App 截过）")})
        assert {k: r[k] for k in ("ok", "id")} == {"ok": True, "id": "cca-q1"} and isinstance(r.get("oseq"), int)
        assert env.wait(lambda: env.feishu.calls)
        content = env.feishu.calls[0][2]
        lines = content.split("\n")
        assert lines[0] == "[channel: text]" and lines[1].startswith("[当前时间: ")
        assert lines[2] == "[from: CloseCrab App]"
        assert lines[3] == "[引用消息 · 你的回复]"
        assert lines[4:6] == ["> 方案 B 的显存估算是 92 GB，", "> 其中 KV cache 占 31 GB ……完整版"]
        assert lines[6] == "" and lines[7] == "这个很好，再把表格加一列显存" and len(lines) == 8
        # 飞书回显：正文一行 ＋ 「引用 …」一行
        assert env.wait(lambda: env.feishu.sent)
        echo = env.feishu.sent[0][1]
        assert echo.split("\n") == ["📱 CloseCrab：这个很好，再把表格加一列显存",
                                    "「引用 Jarvis：方案 B 的显存估算是 92 GB，…（App 截过）」"]
        # 影子：text 只有正文，quote 是预览
        row = shadow.get_line("cca-q1")
        assert row["text"] == "这个很好，再把表格加一列显存"
        assert row["quote"]["id"] == "ccr-1a27375d56c" and row["quote"]["from"] == "bot"
        assert "引用" not in row["text"] and ">" not in row["text"]
        # cc.history 带出来
        hist = shadow.since(0)
        assert [x for x in hist["lines"] if x["id"] == "cca-q1"][0]["quote"] == row["quote"]
        # 另一台设备：先 cc.line.quote，后 lk.transcription；不回发送方
        lp = room.local_participant
        lq = [(d, dest) for t, d, dest in lp.data if t == Q.LINE_QUOTE_TOPIC]
        assert lq and lq[0][0] == {"v": 1, "id": "cca-q1", "quote": row["quote"]} and lq[0][1] == [OTHER_APP]
        tx = [t for t in lp.texts if t[3].get("lk.segment_id") == "cca-q1"]
        assert tx and tx[0][1] == "这个很好，再把表格加一列显存" and tx[0][2] == [OTHER_APP]
        assert not [t for t, *_ in lp.data if t == AF.LINE_ATTS_TOPIC]       # 没附件就不发 cc.line.atts
    finally:
        env.close()


def test_post_part_quote_uses_app_selection(store, room, shadow):
    shadow.record("ccr-1a27375d56c", "bot", "voice", "很长的整条回复……其中一段是这样的")
    env = Env(feishu=None)
    try:
        assert _post(env, {"cid": "q2", "text": "这段展开讲讲",
                           "quote": _bot_q(text="其中一段是这样的", part=True)})["ok"]
        assert env.wait(lambda: env.handled)
        c = env.handled[0].content.split("\n")
        assert c[3:7] == ["[引用消息 · 你的回复中的一段]", "> 其中一段是这样的", "", "这段展开讲讲"]
        assert env.handled[0].metadata["quote"]["part"] is True
        assert env.handled[0].metadata["display_text"] == "这段展开讲讲"      # 显示用的只有正文
    finally:
        env.close()


def test_post_long_quote_truncated_head_tail(store, room, shadow):
    full = "头" * 1500 + "Ｍ" * 1000 + "尾" * 400
    shadow.record("ccr-long", "bot", "voice", full)
    env = Env(feishu=None)
    try:
        assert _post(env, {"cid": "q3", "text": "总结一下", "quote": _bot_q(text="头" * 1500, qid="ccr-long")})["ok"]
        assert env.wait(lambda: env.handled)
        c = env.handled[0].content
        assert "> " + "头" * 1500 in c and "> ……（中间省略 1000 字）……" in c and "> " + "尾" * 400 in c
        assert "Ｍ" not in c
    finally:
        env.close()


def test_post_file_quote_gives_bot_the_path(store, room, shadow):
    env = Env(feishu=None)
    try:
        _run(env.lk._deliver_file_up(Reader(b"# report\n" * 200, ATT1, name="report.md",
                                            mime="text/markdown", attrs={"kind": "file"}), GOOD))
        q = {"v": 1, "id": "ccf-abc", "from": "bot", "name": "Jarvis", "kind": "file",
             "att": {"id": ATT1, "kind": "file", "name": "report.md"}}
        assert _post(env, {"cid": "q4", "text": "第三节再展开一下", "quote": q})["ok"]
        assert env.wait(lambda: env.handled)
        meta = AF.find_meta(ATT1)
        c = env.handled[0].content.split("\n")
        assert c[3] == "[引用消息 · 你发的文件]"
        assert c[4] == f"[Attached file: report.md (saved at {AF.model_path(meta)})]"
        assert c[5:] == ["", "第三节再展开一下"]
        _no_path(shadow.get_line("cca-q4"), store)
        _no_path([d for t, d, _ in room.local_participant.data if t == Q.LINE_QUOTE_TOPIC], store)
        _no_path(env.handled[0].metadata["quote"], store)
    finally:
        env.close()


def test_post_expired_file_quote_says_so(store, room, shadow):
    env = Env(feishu=None)
    try:
        q = {"v": 1, "id": "ccf-old", "from": "me", "name": "我", "kind": "image",
             "att": {"id": "gone-0001", "kind": "image", "name": "IMG_9.jpg"}}
        assert _post(env, {"cid": "q5", "text": "还记得这张吗", "quote": q})["ok"]
        assert env.wait(lambda: env.handled)
        c = env.handled[0].content.split("\n")
        assert c[3] == "[引用消息 · 我发的图片 IMG_9.jpg（服务端已清理，内容拿不到了）]"
        assert c[4:] == ["", "还记得这张吗"]
    finally:
        env.close()


def test_post_quote_with_attachments_one_message(store, room, shadow):
    env = Env(feishu=None)
    try:
        _run(env.lk._deliver_file_up(Reader(_jpeg(), ATT1, name="IMG_1.jpg", attrs={"kind": "image"}), GOOD))
        assert _post(env, {"cid": "q6", "text": "跟这张图对比", "atts": [ATT1], "quote": _bot_q()})["ok"]
        assert env.wait(lambda: env.handled)
        c = env.handled[0].content.split("\n")
        assert c[2] == "[from: CloseCrab App · 图片 1 张]"
        assert c[3:6] == ["[引用消息 · 你的回复]", "> 方案 B 的显存估算是 92 GB", ""]
        assert c[6] == "跟这张图对比" and c[7].startswith("[Attached image: IMG_1.jpg (saved at ")
        lp = room.local_participant
        order = [t for t, *_ in lp.data if t in (Q.LINE_QUOTE_TOPIC, AF.LINE_ATTS_TOPIC)]
        assert order == [Q.LINE_QUOTE_TOPIC, AF.LINE_ATTS_TOPIC]
        assert shadow.get_line("cca-q6")["atts"] and shadow.get_line("cca-q6")["quote"]
    finally:
        env.close()


def test_post_stop_word_with_quote_drops_quote(store, room, shadow):
    """R11：引用着一条消息打「停」，交出去的跟没引用时逐字一样（急停 / 命令判断不被引用块挡住）。"""
    env = Env(feishu=None)
    try:
        for cid, word in (("q7", "停"), ("q8", "暂停"), ("q9", "/restart")):
            assert _post(env, {"cid": cid, "text": word, "quote": _bot_q()})["ok"]
        assert env.wait(lambda: len(env.handled) == 3)
        for m, word in zip(env.handled, ("停", "暂停", "/restart")):
            assert m.content.split("\n")[3:] == [word], m.content
            assert "quote" not in m.metadata
        assert "quote" not in shadow.get_line("cca-q7")
        assert not [t for t, *_ in room.local_participant.data if t == Q.LINE_QUOTE_TOPIC]
    finally:
        env.close()


def test_post_bad_quote_still_delivers_body(store, room, shadow):
    env = Env(feishu=None)
    try:
        assert _post(env, {"cid": "q10", "text": "正文照发", "quote": {"v": 1, "id": "../x"}})["ok"]
        assert env.wait(lambda: env.handled)
        assert env.handled[0].content.split("\n")[3:] == ["正文照发"]
        # 只有引用、没正文没附件：照旧 bad_request
        assert _post(env, {"cid": "q11", "text": "", "quote": _bot_q()})["error"] == "bad_request"
    finally:
        env.close()


def test_parse_post_keeps_old_shape_without_quote():
    req, err = LC.AppChannel.parse_post(json.dumps({"cid": "c1", "text": "hi"}))
    assert err == "" and req == {"cid": "c1", "atts": [], "text": "hi", "quote": None}


# ── 3. 按住说话带引用 ────────────────────────────────────────────────────

AUDIO = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000


def test_voice_with_quote_attribute(store, room, shadow, monkeypatch, tmp_path):
    monkeypatch.setattr(LV, "_VOICE_ARCHIVE_ROOT", str(tmp_path / "arch"))
    monkeypatch.setattr(LV, "archive_voice_corpus", lambda p: None)
    monkeypatch.setattr(app_audio, "save_voice", lambda *a, **k: None)
    shadow.record("ccr-1a27375d56c", "bot", "voice", "原回复全文")
    env = Env(feishu=None, stt=FakeSTT(text="这个很好，再改一下"))
    try:
        r = ByteReader(AUDIO, sid="CLIP1")
        r.info.attributes = {Q.VOICE_ATTR: json.dumps(_bot_q(text="原回复（截过）"), ensure_ascii=False)}
        assert asyncio.run(env.lk._deliver_voice(r, GOOD)) is True
        assert env.wait(lambda: env.handled)
        c = env.handled[0].content.split("\n")
        assert c[0] == "[channel: voice]" and c[2] == "[from: CloseCrab App · 按住说话]"
        assert c[3:] == ["[引用消息 · 你的回复]", "> 原回复全文", "", "这个很好，再改一下"]
        row = shadow.get_line("ccv-CLIP1")
        assert row["text"] == "这个很好，再改一下" and row["quote"]["id"] == "ccr-1a27375d56c"
        lp = room.local_participant
        assert [d["id"] for t, d, _ in lp.data if t == Q.LINE_QUOTE_TOPIC] == ["ccv-CLIP1"]
    finally:
        env.close()


def test_voice_without_quote_unchanged(store, room, shadow, monkeypatch, tmp_path):
    monkeypatch.setattr(LV, "_VOICE_ARCHIVE_ROOT", str(tmp_path / "arch"))
    monkeypatch.setattr(LV, "archive_voice_corpus", lambda p: None)
    monkeypatch.setattr(app_audio, "save_voice", lambda *a, **k: None)
    env = Env(feishu=None, stt=FakeSTT(text="普通一句"))
    try:
        assert asyncio.run(env.lk._deliver_voice(ByteReader(AUDIO, sid="CLIP2"), GOOD)) is True
        assert env.wait(lambda: env.handled)
        assert env.handled[0].content.split("\n")[3:] == ["普通一句"]
        assert "quote" not in shadow.get_line("ccv-CLIP2")
    finally:
        env.close()


# ── 4. 影子 / 能力属性 / 契约表 ──────────────────────────────────────────

def test_shadow_quote_whitelist_and_load(shadow):
    row = shadow.record("cca-x", "user", "app", "正文", quote={"id": "ccr-1", "from": "bot", "name": "J",
                                                             "kind": "text", "text": "t" * 500,
                                                             "path": "/home/secret"})
    assert row["quote"] == {"id": "ccr-1", "from": "bot", "name": "J", "kind": "text", "text": "t" * 200 + "…"}
    assert S._clean_quote({"id": "", "from": "bot", "kind": "text"}) is None
    assert S.get_line("cca-x")["quote"]["id"] == "ccr-1" and S.get_line("nope") is None

    class Doc:
        def __init__(self, d):
            self._d = d

        def to_dict(self):
            return self._d

    class Coll:
        def order_by(self, *a, **k):
            return self

        def limit(self, n):
            return self

        def stream(self):
            return [Doc({"id": "cca-old", "seq": 5, "ts": time.time(), "side": "user", "source": "app", "text": "老",
                         "quote": {"id": "ccr-9", "from": "bot", "kind": "text", "text": "x", "evil": 1}})]

    sh = S.AppChatShadow("jarvis", "r2", db_factory=lambda: None, start_thread=False)
    sh._coll = lambda: Coll()
    sh.load()
    assert sh.get_line("cca-old")["quote"] == {"id": "ccr-9", "from": "bot", "kind": "text", "text": "x"}


def test_caps_attribute_written_on_connect():
    env = Env(feishu=None)
    try:
        got = {}

        class LP:
            async def set_attributes(self, d):
                got.update(d)
        room = types.SimpleNamespace(local_participant=LP())
        _run(env.lk._publish_caps(room))
        assert got.pop("cc.boot").isdigit()   # 启动批次号（2026-12-30），跟 cc.caps 同一次写
        assert got.pop("cc.contract_version") == "1.0"   # 跨端契约版本（2027-01-02），正本 contracts/app-livekit.v1.json
        assert got == {
            "cc.caps": '["quote","react","pipeline2","stop","cancel","voiceack","resubmit","voiceatts","a2ui","voice","lecture_mode","live_stage"]',
        }   # 显式锁死全部能力项，防止误删
        assert "quote" in json.loads(got[Q.CAPS_ATTR])
    finally:
        env.close()


def test_contract_doc_registers_quote_interfaces():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    for name in ("cc.line.quote", "cc.caps", "`quote`", "cc.quote", "[引用消息 · 你的回复]"):
        assert name in doc, name
