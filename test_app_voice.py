#!/usr/bin/env python3
"""App 的按住说话（LiveKit 字节流 `cc.voice`）→ STT → bot 自己的对话（`livekit_out._deliver_voice`）。

2026-12-07：App 上「按住说话」不再开麦给语音助手，改成按住录音、松手把这一段发给 bot，
跟飞书直接推语音消息同一条路（飞书频道的 STT → `[channel: voice]` 注入）。

要钉住的：
  1. 发送方只收 app 用户（跟 `lk.chat` 同一条 `_app_sender_ok`），被拒的也要把流读完
  2. 大小：< 512 字节当空录音丢；> 5 MB 整段丢并在飞书里说一声；恰好上限收
  3. 按 stream id 去重，被拒的不占 id，投递失败把 id 还回去；跟文字那条的 id 互不影响
  4. 落盘后缀按 mime（优先）/ 文件名定，认不出当 m4a
  5. 转写成功：先回显、再注入；content 以 `[channel: voice]` 开头、source / voice=True 对
  6. 转写失败 / 异常：不注入，飞书里一行文字 + 念一句（带情绪标签），不静默
  7. 临时文件无论成败都删
  8. 接线：处理器注册在 `cc.voice` 上、跟文字那条同一处；飞书频道有 transcribe_audio_file，
     voice=True 的合成消息不再套第二层 `[channel: ...]` 头、强制走语音模式；契约表有这条

跑法：`python3 -m pytest -q test_app_voice.py`。不起 LiveKit、不连飞书、不调 STT。
"""
import asyncio
import os
import re
import sys
import threading
import time
import types

sys.path.insert(0, ".")
from closecrab.voice import livekit_out as M  # noqa: E402

GOOD = "voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950e"
AUDIO = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000


class FakeFeishu:
    def __init__(self, stt="帮我看下明天天气", stt_raises=False, status=None):
        self.stt = stt
        self.stt_raises = stt_raises
        self.status = status
        self.order = []
        self.sent = []
        self.spoken = []
        self.calls = []
        self.paths = []          # (path, 当时文件内容)

    async def transcribe_audio_file(self, path):
        self.order.append("stt")
        with open(path, "rb") as f:
            self.paths.append((path, f.read()))
        if self.stt_raises:
            raise RuntimeError("Vertex 挂了")
        if self.status is not None:
            return self.stt or "", self.status
        return self.stt, ("ok" if (self.stt or "").strip() else "no_voice")

    async def send_message(self, target, text):
        self.order.append("send")
        self.sent.append((target, text))

    async def _send_voice_summary(self, chat_id, text):
        self.order.append("speak")
        self.spoken.append((chat_id, text))

    async def inject_synthetic_text(self, open_id, chat_id, text, source="zello-stt", voice=False):
        self.order.append("inject")
        self.calls.append((open_id, chat_id, text, source, voice))


class FakeReader:
    _n = 0

    def __init__(self, data, sid=None, mime="audio/mp4", name="ptt.m4a", chunk=1000):
        FakeReader._n += 1
        self._chunks = [data[i:i + chunk] for i in range(0, len(data), chunk)] or []
        self.info = types.SimpleNamespace(stream_id=sid or f"BS_{FakeReader._n}", mime_type=mime, name=name)
        self.drained = False

    def __aiter__(self):
        self._it = iter(self._chunks)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            self.drained = True
            raise StopAsyncIteration


class Bridge:
    def __init__(self, feishu=None, open_id="ou_chris", chat_id="oc_p2p"):
        self.feishu = feishu or FakeFeishu()
        self.loop = asyncio.new_event_loop()
        self.th = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.th.start()
        M.set_chat_bridge(lambda: (self.feishu, self.loop, open_id, chat_id))

    def wait(self, pred, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.th.join(timeout=2)
        self.loop.close()


import tempfile as _tf
M._VOICE_ARCHIVE_ROOT = _tf.mkdtemp(prefix="cc-voice-archive-test-")   # 别往真语料目录里写


def reset():
    M.set_chat_bridge(None)
    M._voice_seen = None
    M._chat_seen = None


def deliver(data=AUDIO, sender=GOOD, **kw):
    r = FakeReader(data, **kw)
    return asyncio.run(M._deliver_voice(r, sender)), r


# ── 1. 发送方 ──────────────────────────────────────────────────────────

def test_non_app_senders_dropped_but_drained():
    reset()
    b = Bridge()
    try:
        for s in ["jarvis-speaker", "agent-AJ_x", "jarvis", "", None]:
            ok, r = deliver(sender=s)
            assert ok is False and r.drained, s
        time.sleep(0.05)
        assert b.feishu.order == []
    finally:
        b.close()


# ── 2. 大小 ────────────────────────────────────────────────────────────

def test_too_small_dropped_silently():
    reset()
    b = Bridge()
    try:
        assert deliver(b"x" * 511)[0] is False
        assert deliver(b"")[0] is False
        time.sleep(0.05)
        assert b.feishu.order == []
        assert deliver(b"x" * 512)[0] is True
    finally:
        b.close()


def test_too_big_dropped_and_told(monkeypatch):
    reset()
    monkeypatch.setattr(M, "_VOICE_MAX_BYTES", 3000)
    b = Bridge()
    try:
        ok, r = deliver(b"y" * 3001)
        assert ok is False and r.drained
        assert b.wait(lambda: b.feishu.sent)
        assert "太长" in b.feishu.sent[0][1]
        assert b.feishu.calls == []
        assert deliver(b"y" * 3000)[0] is True          # 恰好上限收
    finally:
        b.close()


# ── 3. 去重 ────────────────────────────────────────────────────────────

def test_stream_id_dedup_and_separate_from_chat():
    reset()
    b = Bridge()
    try:
        assert deliver(sid="V1")[0] is True
        assert deliver(sid="V1")[0] is False
        assert deliver(sid="V2")[0] is True
        assert b.wait(lambda: len(b.feishu.calls) == 2)
        # 文字那条用的是另一本账：同一个 id 不互相挡
        M._chat_seen = M._SeenIds()
        assert M._chat_seen.admit("V1", time.monotonic())
    finally:
        b.close()


def test_rejected_does_not_burn_id_and_failed_delivery_returns_it():
    reset()
    b = Bridge()
    try:
        assert deliver(b"x", sid="K")[0] is False                  # 太小
        assert deliver(sender="jarvis-speaker", sid="K")[0] is False
        assert deliver(sid="K")[0] is True
    finally:
        b.close()
    reset()
    b = Bridge()
    b.close()                                                   # loop 关了 ⇒ 投递失败
    assert deliver(sid="F")[0] is False
    assert "F" not in M._voice_seen._seen


# ── 4. 后缀 ────────────────────────────────────────────────────────────

def test_suffix():
    assert M._voice_suffix("audio/mp4", "") == ".m4a"
    assert M._voice_suffix("audio/x-m4a", "a.bin") == ".m4a"
    assert M._voice_suffix("audio/ogg; codecs=opus", "") == ".ogg"
    assert M._voice_suffix("application/octet-stream", "a.wav") == ".wav"
    assert M._voice_suffix("", "a.WEBM") == ".webm"
    assert M._voice_suffix("", "a.exe") == ".m4a"
    assert M._voice_suffix("", "") == ".m4a"


# ── 5. 成功路径 ────────────────────────────────────────────────────────

def test_success_inject_and_echo_and_file_removed():
    reset()
    b = Bridge(open_id="ou_owner", chat_id="oc_dm")
    try:
        assert deliver(mime="audio/mp4")[0] is True
        assert b.wait(lambda: b.feishu.calls and b.feishu.sent)
        f = b.feishu
        # 回显改成后台任务、不挡注入：先转写，注入和回显都要发生（先后不限）
        assert f.order[0] == "stt" and sorted(f.order[1:]) == ["inject", "send"]
        path, data = f.paths[0]
        assert data == AUDIO and path.endswith(".m4a")
        assert b.wait(lambda: not os.path.exists(path))
        assert f.sent == [("oc_dm", "📱🎤 CloseCrab 语音：帮我看下明天天气")]
        open_id, chat_id, content, source, voice = f.calls[0]
        assert (open_id, chat_id, source, voice) == ("ou_owner", "oc_dm", "closecrab-app-voice", True)
        lines = content.split("\n")
        assert lines[0] == "[channel: voice]"
        assert re.fullmatch(r"\[当前时间: \d{4}-\d{2}-\d{2} \d{2}:\d{2} HKT\]", lines[1])
        assert lines[2] == "[from: CloseCrab App · 按住说话]"
        assert lines[3:] == ["帮我看下明天天气"]
        assert f.spoken == []
    finally:
        b.close()


def test_content_pure():
    assert M._voice_content("先别", "2026-12-07 15:00 HKT") == (
        "[channel: voice]\n[当前时间: 2026-12-07 15:00 HKT]\n[from: CloseCrab App · 按住说话]\n先别")


# ── 6. 失败路径 ────────────────────────────────────────────────────────

def test_no_voice_text_only_not_spoken_not_injected():
    """2026-12-07：静音被转写成一大段无关解说词 —— 没人声绝不注入；负责人定：飞书写一行、但不念（不往 App 推语音）。"""
    import time
    for fk in (FakeFeishu(stt="", status="no_voice"), FakeFeishu(stt="  "), FakeFeishu(stt=None),
               FakeFeishu(stt="", status="ok")):          # 状态说 ok 但文字是空 ⇒ 也当没人声
        reset()
        b = Bridge(feishu=fk)
        try:
            assert deliver()[0] is True
            assert b.wait(lambda: fk.paths and not os.path.exists(fk.paths[0][0]))   # 处理完（临时文件已清）
            time.sleep(0.2)
            assert fk.calls == []
            assert any("没听到声音" in t for _, t in fk.sent), fk.sent   # 飞书写一行
            assert fk.spoken == []                                      # 但不念

        finally:
            b.close()


def test_stt_failed_or_raises_is_told_not_swallowed():
    for fk in (FakeFeishu(stt="", status="failed"), FakeFeishu(stt_raises=True)):
        reset()
        b = Bridge(feishu=fk)
        try:
            assert deliver()[0] is True
            assert b.wait(lambda: fk.spoken)
            assert fk.calls == []
            assert any("没识别出来" in t for _, t in fk.sent)
            assert fk.spoken[0][1].startswith("[")                 # 带情绪标签才会被念
            assert b.wait(lambda: not os.path.exists(fk.paths[0][0]))
        finally:
            b.close()


def test_not_feishu_dropped():
    reset()
    assert deliver()[0] is False


# ── 8. 接线 ────────────────────────────────────────────────────────────

def test_registered_on_cc_voice():
    class FakeRoom:
        def __init__(self):
            self.handlers = {}

        def register_byte_stream_handler(self, topic, fn):
            if topic in self.handlers:
                raise ValueError("already set")
            self.handlers[topic] = fn

    room = FakeRoom()
    M._register_voice_stream(room)
    assert room.handlers == {"cc.voice": M._on_voice_stream}
    M._register_voice_stream(room)                  # 重复注册不抛出来
    src = open("closecrab/voice/livekit_out.py", encoding="utf-8").read()
    assert "    _register_chat_stream(room)\n    _register_voice_stream(room)\n" in src


def test_feishu_side_wiring():
    src = open("closecrab/channels/feishu.py", encoding="utf-8").read()
    assert "async def transcribe_audio_file(self, path: str) -> tuple[str, str]:" in src
    seg = src[src.index("async def transcribe_audio_file"):][:1200]
    assert "self._stt.transcribe_checked" in seg and "_archive_voice_corpus" in seg
    # voice=True 记 id；处理时强制语音、不套第二层头；回复整段 TTS 认同一个判据
    assert "self._voice_injected_ids.add(synthetic_id)" in src
    assert "in_voice_mode = _injected_voice or user_key in self._text_voice_mode_users" in src
    assert "if not _injected_voice:" in src
    assert "if in_voice_mode and result:" in src


def _m4a(path, sec=1.0, freq=440):
    import subprocess
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"sine=frequency={freq}:duration={sec}", "-ac", "1", "-ar", "16000", "-c:a", "aac", path],
                   check=True)


def test_archive_keeps_last_n(tmp_path):
    import glob
    import json as _json
    src = str(tmp_path / "in.m4a")
    _m4a(src)
    root = str(tmp_path / "arch")
    for _ in range(5):
        assert M._archive_app_voice(src, root=root, keep=3)
        time.sleep(0.02)
    metas = sorted(glob.glob(os.path.join(root, "app-*", "*.json")))
    assert len(metas) == 3
    d = os.path.dirname(metas[0])
    names = sorted(os.listdir(d))
    assert names == ["003.json", "003.m4a", "003.wav", "004.json", "004.m4a", "004.wav",
                     "005.json", "005.m4a", "005.wav"], names
    meta = _json.load(open(metas[-1]))
    assert meta["source"] == "closecrab-app" and 0.9 < meta["dur_sec"] < 1.2


def test_archive_failure_is_none(tmp_path):
    p = tmp_path / "bad.m4a"
    p.write_bytes(b"junk")
    assert M._archive_app_voice(str(p), root=str(tmp_path / "a")) is None


def test_contract_doc():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.voice`" in doc


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main(["-q", __file__]))


# ── 转写结果回传 App（cc.voice.transcript，App 聊天框把文字挂到语音气泡下面）──────

def test_transcript_sent_back_for_each_status(monkeypatch):
    for fk, want in [(FakeFeishu(stt="帮我看下明天天气"), ("ok", "帮我看下明天天气")),
                     (FakeFeishu(stt="", status="no_voice"), ("no_voice", "")),
                     (FakeFeishu(stt="", status="failed"), ("failed", ""))]:
        reset()
        got = []
        monkeypatch.setattr(M, "_publish_transcript", lambda s, i, st, tx: got.append((s, i, st, tx)))
        b = Bridge(feishu=fk)
        try:
            assert deliver(sid="CLIP-1")[0] is True
            assert b.wait(lambda: got)
            assert got == [(GOOD, "CLIP-1", want[0], want[1])], got
        finally:
            b.close()


def test_transcript_payload_shape():
    import json as _j
    assert _j.loads(M._transcript_payload("A", "ok", "你好")) == {"id": "A", "status": "ok", "text": "你好"}
    assert _j.loads(M._transcript_payload("A", "no_voice", "幻觉")) == {"id": "A", "status": "no_voice", "text": ""}
    assert M._TRANSCRIPT_TOPIC == "cc.voice.transcript"


def test_publish_transcript_noop_when_not_connected():
    M._connected = False
    M._publish_transcript(GOOD, "A", "ok", "x")          # 不抛
    M._publish_transcript(GOOD, "", "ok", "x")


def test_contract_doc_has_transcript_topic():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.voice.transcript`" in doc
