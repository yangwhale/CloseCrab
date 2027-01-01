#!/usr/bin/env python3
"""按住说话带上输入框里的附件和字，合成**一条**交给 bot（Chris 12-21 13:08：「我先把图拖进去，然后输入语音，
一松手语音就出去了，我希望这个时候把图和语音一块发出去」）。`channels/app/` 的 `_voice_to_bot`。

协议：`cc.voice` 字节流 attributes 多两个可缺的键 `cc.atts`（附件 id 的 JSON 数组，附件照旧走 `cc.file.up`）、
`cc.text`（输入框里的字）。服务端 `cc.caps` 带 `voiceatts`，新 App 看到它才带。

要钉住的：
  1. 解析：不合法的 id 丢掉、超 9 个截前 9、字超 2000 不带，都不拒整段语音
  2. 组装：转写 ＋ 字 ＋ 每个附件一行 `[Attached …]`，`[channel: voice]`、`[from: … · 按住说话 · 图片 N 张]`，**一条**、voice=True
  3. 等附件：转写完附件还没到 ⇒ 等它（不另起一轮）；到齐了马上交
  4. 超时 / 失败：附件丢了语音照发，正文末尾说明，App 出一行提示；too_big 不等满
  5. 静音 ＋ 附件：附件和字照常按 `cc.post` 的格式作为一条交出去；静音且什么都没带 ⇒ 跟原来一样不交
  6. 不带这两个键 ⇒ 跟原来逐字一样（老 App）；caps 里有 voiceatts
  7. 影子：那一行 `ccv-<clip>` 带 atts、正文是「[图片] 名 转写」兜底写法，没有服务器路径；别的设备收到 cc.line.atts

跑法：`python3 -m pytest -q test_app_voice_atts.py`。不起 LiveKit、不调 STT。
"""
import asyncio
import json
import sys
import tempfile as _tf
import time

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.channels.app import protocol as LP, voice_in as LV  # noqa: E402
from closecrab.app import files as AF  # noqa: E402
from closecrab.app import quote as Q  # noqa: E402
from _livekit_harness import GOOD, ByteReader, Env, FakeSTT  # noqa: E402
from test_app_files import OTHER_APP, Reader, _jpeg, _no_path, room, shadow, store  # noqa: E402,F401

AUDIO = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000
ATT1 = "a1b2c3d4-0000-4000-8000-0000000000a1"
ATT2 = "a1b2c3d4-0000-4000-8000-0000000000a2"


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_ARCHIVE_ROOT", _tf.mkdtemp(prefix="cc-voice-archive-test-"))
    monkeypatch.setattr(LV, "archive_voice_corpus", lambda p: None)
    monkeypatch.setattr(LV.app_audio, "save_voice", lambda *a, **k: None)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def voice(env, sid, atts=None, text=None, quote=None):
    r = ByteReader(AUDIO, sid=sid)
    attrs = {}
    if atts is not None:
        attrs[LP._VOICE_ATTS_ATTR] = json.dumps(atts)
    if text is not None:
        attrs[LP._VOICE_TEXT_ATTR] = text
    if quote is not None:
        attrs[Q.VOICE_ATTR] = json.dumps(quote)
    r.info.attributes = attrs
    return asyncio.run(env.lk._deliver_voice(r, GOOD))


def upload(env, att_id, data=None, name="IMG_1.jpg", kind="image"):
    return _run(env.lk._deliver_file_up(Reader(data if data is not None else _jpeg(), att_id, name=name,
                                               mime="image/jpeg" if kind == "image" else "text/plain",
                                               attrs={"kind": kind}), GOOD))


def _notices(room):
    return [t for t in room.local_participant.texts if t[3].get("lk.segment_id", "").startswith("ccn-")]


# ── 1. 解析 ──────────────────────────────────────────────────────────────

def test_parse_bundle_drops_bad_parts_not_the_voice():
    assert LP._parse_voice_bundle(None) == ([], "")
    assert LP._parse_voice_bundle({}) == ([], "")
    assert LP._parse_voice_bundle({"cc.atts": json.dumps([ATT1, ATT1, ATT2]), "cc.text": " 看看 "}) == ([ATT1, ATT2], "看看")
    assert LP._parse_voice_bundle({"cc.atts": json.dumps([ATT1, "../etc", 3])}) == ([ATT1], "")
    assert LP._parse_voice_bundle({"cc.atts": "{not json"}) == ([], "")
    assert LP._parse_voice_bundle({"cc.atts": json.dumps({"a": 1})}) == ([], "")
    many = [f"id{i}" for i in range(12)]
    assert LP._parse_voice_bundle({"cc.atts": json.dumps(many)})[0] == many[:9]
    assert LP._parse_voice_bundle({"cc.text": "x" * 2001}) == ([], "")
    assert LP._parse_voice_bundle({"cc.text": "x" * 2000})[1] == "x" * 2000
    assert LP._parse_voice_bundle({"cc.text": 5}) == ([], "")


def test_content_pure():
    c = LP._voice_bundle_content("帮我看下这张图", "补充一句", ["[Attached image: a.jpg (saved at /x/a.jpg)]"],
                                " · 图片 1 张", "2026-12-21 13:10 HKT", missing=1)
    assert c.split("\n") == [
        "[channel: voice]", "[当前时间: 2026-12-21 13:10 HKT]", "[from: CloseCrab App · 按住说话 · 图片 1 张]",
        "帮我看下这张图", "补充一句", "[Attached image: a.jpg (saved at /x/a.jpg)]",
        LP._missing_atts_line(1)]


def test_caps_has_voiceatts():
    assert "voiceatts" in json.loads(Q.caps_value())


# ── 2. 组装成一条 ────────────────────────────────────────────────────────

def test_voice_with_atts_and_text_is_one_message(store, room, shadow):
    env = Env(feishu=None)
    try:
        upload(env, ATT1, name="IMG_1.jpg")
        upload(env, ATT2, data=b"hello" * 50, name="n.txt", kind="file")
        assert voice(env, "VA1", atts=[ATT1, ATT2], text="顺便看下这个文件") is True
        assert env.wait(lambda: len(env.handled) == 1)
        time.sleep(0.2)
        assert len(env.handled) == 1, "附件和语音必须是一轮"
        msg = env.handled[0]
        m1, m2 = AF.find_meta(ATT1), AF.find_meta(ATT2)
        lines = msg.content.split("\n")
        assert lines[0] == "[channel: voice]"
        assert lines[2] == "[from: CloseCrab App · 按住说话 · 图片 1 张 · 文件 1 个]"
        assert lines[3:] == ["帮我看下明天天气", "顺便看下这个文件",
                             f"[Attached image: IMG_1.jpg (saved at {AF.model_path(m1)})]",
                             f"[Attached file: n.txt (saved at {AF.model_path(m2)})]"]
        assert msg.metadata["voice"] is True and msg.metadata["source"] == "closecrab-app-voice"
        assert msg.metadata["app_line"] == "ccv-VA1"
        assert [a["id"] for a in msg.metadata["attachments"]] == [ATT1, ATT2]
        assert "saved at" not in msg.metadata["display_text"]
        # 影子：同一行 ccv-<clip>，带附件，兜底正文，没路径
        row = [x for x in shadow._lines if x["id"] == "ccv-VA1"][0]
        assert row["side"] == "user" and row["voice_ref"] == "VA1" and len(row["atts"]) == 2
        assert row["text"] == "[图片] IMG_1.jpg [文件] n.txt 帮我看下明天天气\n顺便看下这个文件"
        _no_path(row, store)
        # 别的设备：cc.line.atts 只发给另一台，不回发送方；没有缺附件的提示
        lp = room.local_participant
        la = [(d, dest) for t, d, dest in lp.data if t == AF.LINE_ATTS_TOPIC and d["id"] == "ccv-VA1"]
        assert la and la[0][1] == [OTHER_APP]
        assert _notices(room) == []
    finally:
        env.close()


def test_quote_still_rides_along(store, room, shadow):
    env = Env(feishu=None)
    try:
        upload(env, ATT1)
        q = {"v": 1, "id": "ccr-abc", "from": "bot", "name": "Jarvis", "kind": "text", "text": "方案 B"}
        assert voice(env, "VQ1", atts=[ATT1], quote=q) is True
        assert env.wait(lambda: len(env.handled) == 1)
        c = env.handled[0].content
        assert "[引用消息 · 你的回复]" in c and "> 方案 B" in c and "[Attached image: IMG_1.jpg" in c
        assert c.index("> 方案 B") < c.index("帮我看下明天天气") < c.index("[Attached image")
    finally:
        env.close()


# ── 3. 等附件 ────────────────────────────────────────────────────────────

def test_waits_for_late_attachment_then_one_turn(store, room, shadow, monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_ATTS_WAIT", 5.0)
    env = Env(feishu=None)
    try:
        assert voice(env, "VL1", atts=[ATT1]) is True
        time.sleep(0.6)
        assert env.handled == [], "附件还没到就不该先交语音"
        t0 = time.monotonic()
        upload(env, ATT1, name="late.jpg")
        assert env.wait(lambda: len(env.handled) == 1, timeout=3)
        assert time.monotonic() - t0 < 2
        assert "[Attached image: late.jpg" in env.handled[0].content
        assert LP._missing_atts_line(1) not in env.handled[0].content
    finally:
        env.close()


# ── 4. 超时 / 失败 ───────────────────────────────────────────────────────

def test_missing_attachment_does_not_swallow_voice(store, room, shadow, monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_ATTS_WAIT", 0.5)
    env = Env(feishu=None)
    try:
        upload(env, ATT1)
        assert voice(env, "VM1", atts=[ATT1, ATT2]) is True
        assert env.wait(lambda: len(env.handled) == 1)
        c = env.handled[0].content
        assert "帮我看下明天天气" in c and "[Attached image: IMG_1.jpg" in c
        assert c.split("\n")[-1] == LP._missing_atts_line(1)
        assert [a["id"] for a in env.handled[0].metadata["attachments"]] == [ATT1]
        assert env.wait(lambda: _notices(room))
        assert "1 个附件没收到" in _notices(room)[0][1]
    finally:
        env.close()


def test_all_missing_still_voice_only(store, room, shadow, monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_ATTS_WAIT", 0.3)
    env = Env(feishu=None)
    try:
        assert voice(env, "VM2", atts=[ATT1]) is True
        assert env.wait(lambda: len(env.handled) == 1)
        lines = env.handled[0].content.split("\n")
        assert lines[2] == "[from: CloseCrab App · 按住说话]"
        assert lines[3:] == ["帮我看下明天天气", LP._missing_atts_line(1)]
        assert "attachments" not in env.handled[0].metadata
    finally:
        env.close()


def test_too_big_does_not_wait_full_timeout(store, room, shadow, monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_ATTS_WAIT", 10.0)
    monkeypatch.setattr(AF, "FILE_MAX_BYTES", 100)
    env = Env(feishu=None)
    try:
        upload(env, ATT1, data=b"x" * 500, name="big.txt", kind="file")
        t0 = time.monotonic()
        assert voice(env, "VB1", atts=[ATT1]) is True
        assert env.wait(lambda: len(env.handled) == 1, timeout=4)
        assert time.monotonic() - t0 < 3
        assert env.handled[0].content.split("\n")[-1] == LP._missing_atts_line(1)
    finally:
        env.close()


# ── 5. 静音 ＋ 附件 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("stt", [FakeSTT(text="", status="no_voice"), FakeSTT(text="", status="failed")])
def test_silent_voice_with_atts_sends_atts_as_one_post(store, room, shadow, stt):
    env = Env(feishu=None, stt=stt)
    try:
        upload(env, ATT1)
        assert voice(env, "VS1", atts=[ATT1], text="这张图什么意思") is True
        assert env.wait(lambda: len(env.handled) == 1)
        time.sleep(0.2)
        assert len(env.handled) == 1
        msg = env.handled[0]
        lines = msg.content.split("\n")
        assert lines[0] == "[channel: text]"
        assert lines[2] == "[from: CloseCrab App · 图片 1 张]"
        assert lines[3] == "这张图什么意思"
        assert lines[4].startswith("[Attached image: IMG_1.jpg (saved at ")
        if stt.status == "failed":
            assert lines[5:] == ["[另有一段语音没识别出来]"]
        else:
            assert lines[5:] == []
        assert msg.metadata["voice"] is False and msg.metadata["app_line"] == "ccv-VS1"
        row = [x for x in shadow._lines if x["id"] == "ccv-VS1"][0]
        assert row.get("state") != "rejected" and len(row["atts"]) == 1
        _no_path(row, store)
        assert env.vc.said == []           # 不念「没识别出来」：这一条照常交出去了
    finally:
        env.close()


def test_silent_voice_with_only_text_sends_text(store, room, shadow):
    env = Env(feishu=None, stt=FakeSTT(text="", status="no_voice"))
    try:
        assert voice(env, "VS2", atts=[], text="就这句") is True
        assert env.wait(lambda: len(env.handled) == 1)
        assert env.handled[0].content.split("\n")[2:] == ["[from: CloseCrab App]", "就这句"]
    finally:
        env.close()


def test_silent_voice_nothing_else_unchanged(store, room, shadow, monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_ATTS_WAIT", 0.3)
    env = Env(stt=FakeSTT(text="", status="no_voice"))
    try:
        # 附件全没到 ＋ 没字 ＋ 静音 ⇒ 什么都交不出去，跟原来一样只写「没听到声音」
        assert voice(env, "VS3", atts=[ATT1]) is True
        assert env.wait(lambda: any("没听到声音" in t for _, t in env.feishu.sent))
        time.sleep(0.2)
        assert env.handled == [] and env.feishu.calls == []
        row = [x for x in shadow._lines if x["id"] == "ccv-VS3"][0]
        assert row["state"] == "rejected"
    finally:
        env.close()


# ── 6. 老 App ────────────────────────────────────────────────────────────

def test_no_bundle_keys_is_byte_identical_to_before(store, room, shadow):
    env = Env(feishu=None)
    try:
        assert voice(env, "VO1") is True
        assert env.wait(lambda: len(env.handled) == 1)
        msg = env.handled[0]
        assert msg.content.split("\n")[2:] == ["[from: CloseCrab App · 按住说话]", "帮我看下明天天气"]
        assert "attachments" not in msg.metadata
        row = [x for x in shadow._lines if x["id"] == "ccv-VO1"][0]
        assert row["text"] == "帮我看下明天天气" and not row.get("atts")
    finally:
        env.close()
