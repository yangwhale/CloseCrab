#!/usr/bin/env python3
"""App 的按住说话（LiveKit 字节流 `cc.voice`）→ STT → bot 自己的对话（`channels/app/` 的 `_deliver_voice`）。

2026-12-07：App 上「按住说话」不再开麦给语音助手，改成按住录音、松手把这一段发给 bot，
跟飞书直接推语音消息同一个 STT（`[channel: voice]` 进对话）。
2026-12-09 解耦第 2 步：STT 直接调共用的 `speech/stt.py`（不再借飞书的 transcribe_audio_file），
结果交给 BotCore；飞书在时由它回显、照 `inject_synthetic_text(voice=True)` 那条路跑。

要钉住的：
  1. 发送方只收 app 用户（跟 `lk.chat` 同一条 `is_app_identity`），被拒的也要把流读完
  2. 大小：< 512 字节当空录音丢；> 5 MB 整段丢并在飞书里说一声；恰好上限收
  3. 按 stream id 去重，被拒的不占 id，投递失败把 id 还回去；跟文字那条的 id 互不影响
  4. 落盘后缀按 mime（优先）/ 文件名定，认不出当 m4a
  5. 转写成功：先转写、再回显 + 注入（回显不挡注入）；content 以 `[channel: voice]` 开头、source / voice=True 对
  6. 转写失败 / 异常：不注入，飞书里一行文字 + 念一句（带情绪标签，第 3 步起由 BotCore 念），不静默；没人声只写不念
  7. 临时文件无论成败都删；STT 前先存档（App 原件 ＋ STT_AB_DEBUG 语料旁路）
  8. 接线：处理器注册在 `cc.voice` 上、跟文字那条同一处；voice=True 的合成消息不再套第二层头；契约表有这条

跑法：`python3 -m pytest -q test_app_voice.py`。不起 LiveKit、不连飞书、不调 STT（见 `_livekit_harness.py`）。
"""
from _src import source_of  # noqa: E402
import asyncio
import os
import re
import sys
import tempfile as _tf
import time

sys.path.insert(0, ".")
from closecrab.channels.app import protocol as LP, voice_in as LV  # noqa: E402
from _livekit_harness import GOOD, ByteReader, Env, FakeFeishu, FakeSTT  # noqa: E402

AUDIO = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000

import pytest  # noqa: E402

_CORPUS = []                                                            # STT_AB_DEBUG 语料旁路：只记账


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch):
    """别往真语料目录里写。用 monkeypatch：import 时改模块会漏到同一进程里的别的测试文件。"""
    monkeypatch.setattr(LV, "_VOICE_ARCHIVE_ROOT", _tf.mkdtemp(prefix="cc-voice-archive-test-"))
    monkeypatch.setattr(LV, "archive_voice_corpus", lambda p: _CORPUS.append(p))


def deliver(env, data=AUDIO, sender=GOOD, **kw):
    r = ByteReader(data, **kw)
    return asyncio.run(env.lk._deliver_voice(r, sender)), r


# ── 1. 发送方 ──────────────────────────────────────────────────────────

def test_non_app_senders_dropped_but_drained():
    env = Env()
    try:
        for s in ["jarvis-speaker", "agent-AJ_x", "jarvis", "", None]:
            ok, r = deliver(env, sender=s)
            assert ok is False and r.drained, s
        time.sleep(0.05)
        assert env.feishu.order == [] and env.stt.paths == []
    finally:
        env.close()


# ── 2. 大小 ────────────────────────────────────────────────────────────

def test_too_small_dropped_silently():
    env = Env()
    try:
        assert deliver(env, b"x" * 511)[0] is False
        assert deliver(env, b"")[0] is False
        time.sleep(0.05)
        assert env.feishu.order == []
        assert deliver(env, b"x" * 512)[0] is True
    finally:
        env.close()


def test_too_big_dropped_and_told(monkeypatch):
    monkeypatch.setattr(LV, "_VOICE_MAX_BYTES", 3000)
    env = Env()
    try:
        ok, r = deliver(env, b"y" * 3001)
        assert ok is False and r.drained
        assert env.wait(lambda: env.feishu.sent)
        assert env.feishu.sent[0][0] == "oc_p2p" and "太长" in env.feishu.sent[0][1]
        assert env.feishu.calls == [] and env.vc.said == []
        assert deliver(env, b"y" * 3000)[0] is True          # 恰好上限收
    finally:
        env.close()


# ── 3. 去重 ────────────────────────────────────────────────────────────

def test_stream_id_dedup_and_separate_from_chat():
    env = Env()
    try:
        assert deliver(env, sid="V1")[0] is True
        assert deliver(env, sid="V1")[0] is False
        assert deliver(env, sid="V2")[0] is True
        assert env.wait(lambda: len(env.feishu.calls) == 2)
        # 文字那条用的是另一本账：同一个 id 不互相挡
        env.lk._chat_seen = LP._SeenIds()
        assert env.lk._chat_seen.admit("V1", time.monotonic())
    finally:
        env.close()


def test_rejected_does_not_burn_id_and_failed_delivery_returns_it(monkeypatch):
    env = Env()
    try:
        assert deliver(env, b"x", sid="K")[0] is False                  # 太小
        assert deliver(env, sender="jarvis-speaker", sid="K")[0] is False
        assert deliver(env, sid="K")[0] is True
    finally:
        env.close()
    env = Env()
    try:
        # 投递那一刻失败（loop 被关之类）⇒ id 还回去、临时文件删掉
        made = []
        real_mkstemp = LV.tempfile.mkstemp
        monkeypatch.setattr(LV.tempfile, "mkstemp", lambda **kw: made.append(real_mkstemp(**kw)) or made[-1])

        def _boom(coro, loop):
            raise RuntimeError("loop closed")
        monkeypatch.setattr(LV.asyncio, "run_coroutine_threadsafe", _boom)
        assert deliver(env, sid="F")[0] is False
        assert "F" not in env.lk._voice_seen._seen
        assert made and not os.path.exists(made[0][1])
    finally:
        monkeypatch.undo()
        env.close()


# ── 4. 后缀 ────────────────────────────────────────────────────────────

def test_suffix():
    assert LP._voice_suffix("audio/mp4", "") == ".m4a"
    assert LP._voice_suffix("audio/x-m4a", "a.bin") == ".m4a"
    assert LP._voice_suffix("audio/ogg; codecs=opus", "") == ".ogg"
    assert LP._voice_suffix("application/octet-stream", "a.wav") == ".wav"
    assert LP._voice_suffix("", "a.WEBM") == ".webm"
    assert LP._voice_suffix("", "a.exe") == ".m4a"
    assert LP._voice_suffix("", "") == ".m4a"


# ── 5. 成功路径 ────────────────────────────────────────────────────────

def test_success_inject_and_echo_and_file_removed():
    env = Env(feishu=FakeFeishu(open_id="ou_owner", chat_id="oc_dm"))
    _CORPUS.clear()
    try:
        assert deliver(env, mime="audio/mp4")[0] is True
        assert env.wait(lambda: env.feishu.calls and env.feishu.sent)
        f = env.feishu
        # 回显是后台任务、不挡注入：注入和回显都要发生（先后不限），且都在转写之后
        assert sorted(f.order) == ["inject", "send"]
        path, data = env.stt.paths[0]
        assert data == AUDIO and path.endswith(".m4a")
        assert _CORPUS == [path]                                  # 语料旁路在 STT 之前、同一个文件
        assert env.wait(lambda: not os.path.exists(path))
        assert f.sent == [("oc_dm", "📱🎤 CloseCrab 语音：帮我看下明天天气")]
        open_id, chat_id, content, source, voice = f.calls[0]
        assert (open_id, chat_id, source, voice) == ("ou_owner", "oc_dm", "closecrab-app-voice", True)
        lines = content.split("\n")
        assert lines[0] == "[channel: voice]"
        assert re.fullmatch(r"\[当前时间: \d{4}-\d{2}-\d{2} \d{2}:\d{2} HKT\]", lines[1])
        assert lines[2] == "[from: CloseCrab App · 按住说话]"
        assert lines[3:] == ["帮我看下明天天气"]
        assert f.spoken == [] and env.vc.said == []
    finally:
        env.close()


def test_content_pure():
    assert LP._voice_content("先别", "2026-12-07 15:00 HKT") == (
        "[channel: voice]\n[当前时间: 2026-12-07 15:00 HKT]\n[from: CloseCrab App · 按住说话]\n先别")


# ── 6. 失败路径 ────────────────────────────────────────────────────────

def test_no_voice_text_only_not_spoken_not_injected():
    """2026-12-07：静音被转写成一大段无关解说词 —— 没人声绝不注入；负责人定：飞书写一行、但不念（不往 App 推语音）。"""
    for stt in (FakeSTT(text="", status="no_voice"), FakeSTT(text="  "), FakeSTT(text=None),
                FakeSTT(text="", status="ok")):          # 状态说 ok 但文字是空 ⇒ 也当没人声
        env = Env(stt=stt)
        try:
            assert deliver(env)[0] is True
            assert env.wait(lambda: stt.paths and not os.path.exists(stt.paths[0][0]))   # 处理完（临时文件已清）
            time.sleep(0.2)
            assert env.feishu.calls == [] and env.handled == []
            assert any("没听到声音" in t for _, t in env.feishu.sent), env.feishu.sent   # 飞书写一行
            assert env.vc.said == [] and env.feishu.spoken == []                      # 但不念
        finally:
            env.close()


def test_too_short_not_transcribed_treated_as_no_voice(monkeypatch):
    """Chris 12-17 16:10：0.1″ / 0.2″ 近乎静音的两段被转写编出了「零点零分」和一大段 Coze 教程。
    不到 0.5 秒：**不调 STT**，按没人声处理（不注入、飞书写一行不念）；恰好 0.5 秒照常转写。"""
    monkeypatch.setattr(LV, "_archive_app_voice", lambda p: "/tmp/fake.wav")
    for secs, transcribed in ((0.1, False), (0.49, False), (0.5, True)):
        monkeypatch.setattr(LV, "_wav_seconds", lambda _p, s=secs: s)
        stt = FakeSTT(text="在这个 AI 时代，拥有一个属于自己的 AI Agent……")
        env = Env(stt=stt)
        try:
            assert deliver(env)[0] is True
            if transcribed:
                assert env.wait(lambda: bool(stt.paths)), secs          # 照常转写
            else:
                assert env.wait(lambda: any("没听到声音" in t for _, t in env.feishu.sent)), secs
                time.sleep(0.2)
                assert stt.paths == [] and env.handled == [] and env.feishu.calls == [], secs
        finally:
            env.close()


def test_stt_failed_or_raises_is_told_not_swallowed():
    for stt in (FakeSTT(text="", status="failed"), FakeSTT(raises=True)):
        env = Env(stt=stt)
        try:
            assert deliver(env)[0] is True
            # 2026-12-09 第 3 步：念由 BotCore 调 Voice Client（不再借飞书的 _send_voice_summary）
            assert env.wait(lambda: env.vc.said and env.feishu.speech)
            assert env.feishu.calls == [] and env.handled == [] and env.feishu.spoken == []
            assert any("没识别出来" in t for _, t in env.feishu.sent)
            assert env.vc.said[0][0] == LP._VOICE_FAIL_SPOKEN               # 带情绪标签才会被念
            assert re.fullmatch(r"[0-9a-f]+-[0-9a-f]{8}", env.vc.said[0][1])          # 正式那一档（带 fid）
            assert env.feishu.speech[0][:3] == ("ou_chris", LP._VOICE_FAIL_SPOKEN, env.vc.said[0][1])
            assert env.wait(lambda: not os.path.exists(stt.paths[0][0]))
        finally:
            env.close()


def test_no_stt_engine_is_failed():
    env = Env()
    env.lk._stt = None
    try:
        assert deliver(env)[0] is True
        assert env.wait(lambda: env.vc.said)
        assert env.feishu.calls == []
    finally:
        env.close()


def test_core_not_ready_dropped():
    env = Env()
    env.core._loop = None
    try:
        assert deliver(env)[0] is False
    finally:
        env.close()


# ── 8. 接线 ────────────────────────────────────────────────────────────

def test_registered_on_cc_voice():
    class FakeRoom:
        def __init__(self):
            self.text, self.byte = {}, {}

        def register_text_stream_handler(self, topic, fn):
            self.text[topic] = fn

        def register_byte_stream_handler(self, topic, fn):
            if topic in self.byte:
                raise ValueError("already set")
            self.byte[topic] = fn

    env = Env()
    try:
        room = FakeRoom()
        env.lk._register(room)
        assert room.byte["cc.voice"] == env.lk._on_voice_stream
        # 2026-12-14 起同一处还挂 App 附件上行（cc.file.up），见 test_app_files.py；
        # 12-24 起再挂 App 诊断日志上行（cc.diag，fbcc14d，见 test_app_diag.py）
        assert set(room.byte) == {"cc.voice", "cc.file.up", "cc.diag"}
        assert list(room.text) == ["lk.chat"]                  # 跟文字那条同一处注册
        env.lk._register(room)                                 # 重复注册不抛出来
    finally:
        env.close()


def test_stt_wiring():
    src = source_of("closecrab.channels.app")
    seg = src[src.index("async def _transcribe"):src.index("async def _voice_to_bot")]
    assert "self._stt.transcribe_checked" in seg and "archive_voice_corpus" in seg
    fsrc = source_of("closecrab.channels.host")
    assert "async def transcribe_audio_file" not in fsrc       # 不再借飞书的 STT
    # 飞书那边：voice=True 记 id；处理时强制语音、不套第二层头
    assert "self._voice_injected_ids.add(synthetic_id)" in fsrc
    assert "in_voice_mode = _injected_voice or user_key in self._text_voice_mode_users" in fsrc
    assert "if not _injected_voice:" in fsrc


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
        assert LV._archive_app_voice(src, root=root, keep=3)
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
    assert LV._archive_app_voice(str(p), root=str(tmp_path / "a")) is None


def test_contract_doc():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.voice`" in doc


# ── 转写结果回传 App（cc.voice.transcript，App 聊天框把文字挂到语音气泡下面）──────

def test_transcript_sent_back_for_each_status(monkeypatch):
    for stt, want in [(FakeSTT(text="帮我看下明天天气"), ("ok", "帮我看下明天天气")),
                      (FakeSTT(text="", status="no_voice"), ("no_voice", "")),
                      (FakeSTT(text="", status="failed"), ("failed", ""))]:
        got = []
        monkeypatch.setattr(LV, "_publish_transcript", lambda s, i, st, tx: got.append((s, i, st, tx)))
        env = Env(stt=stt)
        try:
            assert deliver(env, sid="CLIP-1")[0] is True
            assert env.wait(lambda: got)
            assert got == [(GOOD, "CLIP-1", want[0], want[1])], got
        finally:
            env.close()


def test_transcript_payload_shape():
    import json as _j
    assert _j.loads(LP._transcript_payload("A", "ok", "你好")) == {"id": "A", "status": "ok", "text": "你好"}
    assert _j.loads(LP._transcript_payload("A", "no_voice", "幻觉")) == {"id": "A", "status": "no_voice", "text": ""}
    assert LP._TRANSCRIPT_TOPIC == "cc.voice.transcript"


def test_publish_transcript_noop_when_not_connected():
    from closecrab.livekit import state as lk_state
    lk_state._connected = False
    LV._publish_transcript(GOOD, "A", "ok", "x")          # 不抛
    LV._publish_transcript(GOOD, "", "ok", "x")


def test_publish_transcript_goes_through_the_one_room(monkeypatch):
    """回传借 `livekit/room.py` 那条连接（run_in_room），新版 App 只发数据消息，老版 App 只发回显。"""
    from closecrab.livekit import room as lk_room

    class LP:
        def __init__(self):
            self.data, self.text = [], []

        async def publish_data(self, payload, **kw):
            self.data.append((payload, kw))

        async def send_text(self, line, **kw):
            self.text.append((line, kw))

    room = type("R", (), {})()
    room.local_participant = LP()
    ran = []
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: ran.append(asyncio.run(fn(room))) or True)
    LV._publish_transcript(GOOD, "CLIP", "ok", "你好")
    LV._publish_transcript(GOOD, "", "failed", "")
    lp = room.local_participant
    assert len(ran) == 2
    assert lp.data[0][1]["topic"] == "cc.voice.transcript" and lp.data[0][1]["destination_identities"] == [GOOD]
    assert lp.text == [("⚠️ CloseCrab App 的语音没识别出来，请再说一遍或改打字",
                        {"topic": "lk.transcription", "destination_identities": [GOOD],
                         "attributes": {"lk.transcription_final": "true",
                                        "lk.segment_id": lp.text[0][1]["attributes"]["lk.segment_id"]}})]
    assert lp.text[0][1]["attributes"]["lk.segment_id"].startswith("ccv-")


def test_contract_doc_has_transcript_topic():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.voice.transcript`" in doc


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
