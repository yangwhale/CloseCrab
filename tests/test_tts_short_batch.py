#!/usr/bin/env python3
"""太短的批 Gemini 回 0 字节 → App 上「音频已过期」（2026-12-16）。

起因（jarvis bot.log 12-16 05:55 UTC，fid=1a27d6be67d）：回复以「[thinking] 能起。」开头，逐句单播把它单独切成
首批（14 字，能念的只有 3 个字），Gemini 连回 3 次 0 字节，Qwen3 兜底服务（12-09 已整台删除）3 秒连不上；
流水线兜底那一轮又切出同样的首批、又是 3 次 0 字节 → 补不全 → 按 12-15 的规矩不推、重播缓存删掉 →
App 点播放 `cc.audio` 回 `expired`，气泡写「音频已过期」—— 其实是根本没合成出来。

四份日志里首次就回 0 字节的批 132 个，靠原样重试救回来的 0 个；实测「[thinking] 能起。」三次全空、
「能起。」有声、并上下一句有声。

要钉住的：
  1. 分批：单播那几批能念的字（去掉标签 / 标点 / 空白）不到 12 个就并上下一句；落单的短尾巴并进前一批；
     拼起来一个字不丢。
  2. 合成：短批回 0 字节**不原样重试**，并到下一批重合成（首批流式路径、预取路径都要）；没有下一批的去掉
     情绪标签再试；再不行走 Cloud TTS 兜底（不再连那台已删的 Qwen3 机器）。
  3. `cc.audio` 分清「没合成出来」（`not_synthesized`，可重新生成）和「过期」（`expired`）；
     `cc.audio.regen` 现合成一次、写回重播缓存、走同一个字节流发给调用方。

跑法：`python3 -m pytest -q test_tts_short_batch.py`。不连 Gemini、不起 LiveKit。
"""
from _src import source_of  # noqa: E402
import asyncio
import json
import os
import re
import sys
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.app import history_audio as A  # noqa: E402
from closecrab.playback import tts_pipeline as T  # noqa: E402
from test_voice_tts_watchdog import BPC, gem, run  # noqa: E402,F401  （gem 是 fixture）
from closecrab.playback import batching  # noqa: E402
from closecrab.playback import replay_buf  # noqa: E402
from closecrab.playback import speak_queue  # noqa: E402
from closecrab.playback import synth  # noqa: E402
from closecrab.playback import unsynth  # noqa: E402
from closecrab.speech import cloud_tts  # noqa: E402

INCIDENT = ("[thinking] 能起。exos 上也挂 64 片常驻吗？两边一起的话，exos 现在就挂 64 片常驻跑积压，"
            "NAP 照样订 6 小时保底，哪边先跑完撤另一边。只等 NAP 的话，exos 只跑小探针。")


# ── 1. 分批 ──────────────────────────────────────────────────────────────

def test_speakable_len_ignores_tags_punct_space():
    assert batching._speakable_len("[thinking] 能起。") == 2
    assert batching._speakable_len("[casually] 好，以后都按 K") == 6
    assert batching._speakable_len("exos 64 片") == 7
    assert batching._speakable_len("……）") == 0


def test_incident_first_batch_is_merged():
    batches = batching._plan_tts_batches(INCIDENT)
    assert "".join(batches) == INCIDENT, "拼起来一个字不丢"
    assert batches[0].startswith("[thinking] 能起。exos 上也挂"), batches[0]
    assert batching._speakable_len(batches[0]) >= batching._MIN_SOLO_SPEAKABLE


@pytest.mark.parametrize("text", [
    INCIDENT,
    "好。对。行。可以，这就去改配置然后重启服务。改完我再看一眼日志。",
    "[casually] 嗯。[thinking] 我看一下。这个问题其实是分批切得太碎了，首批只有几个字。后面还有很长的一段话要念给你听，"
    "所以要把它们都念完才行。好的。",
    "第一句已经足够长了能单独成批没有问题。）",
])
def test_every_batch_has_enough_speakable_chars(text):
    batches = batching._plan_tts_batches(text)
    assert "".join(batches) == text
    if len(batches) > 1:
        short = [b for b in batches if batching._speakable_len(b) < batching._MIN_SOLO_SPEAKABLE]
        assert short == [], f"还有太短的批：{short}"


def test_single_short_reply_still_one_batch():
    assert batching._plan_tts_batches("[thinking] 好。") == ["[thinking] 好。"]


# ── 2. 合成：短批 0 字节并到下一批，不原样重试 ─────────────────────────────

def _dead_exact(fake, texts):
    """这几段文本（完全相等时）永远 0 字节；并上别的字就有声 —— 跟实测一致。"""
    orig = fake.generate_content_stream

    async def gen(model, contents, config):
        if contents in texts:
            fake.calls.append(contents)
            return fake._stream(contents, 0, "STOP")
        return await orig(model, contents, config)
    fake.aio.models.generate_content_stream = gen


def _synth(text):
    async def go():
        p = T.SynthPipeline(speak_queue._synth_job_stream, stall_s=20 * 0.01)
        j = p.submit(T.SynthJob("sb1", text, 1))
        await j.wait()
        return j
    return run(go())


def _no_identical_retry(calls):
    seen = [c for c in calls if c != "。"]
    return len(seen) == len(set(seen))


def test_first_batch_empty_merges_into_next(gem):
    text = "这是第一句刚好够十二个字了。" + "第二句是一段比较长的普通文字内容用来凑数。" * 3
    first = batching._plan_tts_batches(text)[0]
    _dead_exact(gem.fake, {first})
    j = _synth(text)
    assert j.complete, (j.state, j.reason, j.missing_text)
    assert gem.fake.calls.count(first) == 1, "回 0 字节的那批只调了一次（不原样重试）"
    assert any(c.startswith(first) and len(c) > len(first) for c in gem.fake.calls), "并上下一批重合成了"
    assert _no_identical_retry(gem.fake.calls), gem.fake.calls
    assert abs(j.nbytes - len(text) * BPC * 4) <= 400, "整段都念出来了（假 Gemini 按字数出音频）"


def test_prefetched_batch_empty_merges_into_next(gem):
    text = ("第一句是足够长的开头可以单独成批。" + "第二句短但够十二个字吧。"
            + "后面是比较长的普通文字内容用来凑够字数让它分成好几批。" * 6)
    batches = batching._plan_tts_batches(text)
    assert len(batches) >= 3
    _dead_exact(gem.fake, {batches[1]})
    j = _synth(text)
    assert j.complete, (j.state, j.reason)
    assert gem.fake.calls.count(batches[1]) == 1
    assert _no_identical_retry(gem.fake.calls), gem.fake.calls


def test_last_batch_empty_retries_without_tag_then_ok(gem):
    text = "[thinking] 能起。"
    _dead_exact(gem.fake, {text})
    j = _synth(text)
    assert j.complete, (j.state, j.reason)
    assert gem.fake.calls.count(text) == 1 and "能起。" in gem.fake.calls, gem.fake.calls


def test_dead_everywhere_falls_back_to_cloud_tts(gem, monkeypatch):
    gem.fake.dead("能起")
    used = []

    async def cloud(text):
        used.append(text)
        yield b"\x07" * 9600
    monkeypatch.setattr(cloud_tts, "_cloud_tts_stream", cloud)
    j = _synth("[thinking] 能起。")
    assert j.complete and used == ["[thinking] 能起。"]
    assert _no_identical_retry(gem.fake.calls), gem.fake.calls


def test_qwen3_backend_gone():
    assert cloud_tts._resolve_tts_backend("qwen3") == "gemini"
    assert cloud_tts._resolve_tts_backend("cloud_tts") == "cloud_tts"
    for m in (speak_queue, synth, cloud_tts):
        assert not hasattr(m, "_qwen3_tts_stream"), m.__name__
    for p in ("closecrab.playback.speak_queue", "closecrab.playback.synth", "closecrab.speech.cloud_tts"):
        src = source_of(p)
        assert "QWEN3_TTS" not in src and ":8091" not in src and "_qwen3_tts_stream" not in src, p


# ── 3. cc.audio 分清「没合成」和「过期」；cc.audio.regen ──────────────────

APP = "voice_assistant_user_0f8fad5b"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "VOICE_ROOT", str(tmp_path / "voice"))
    monkeypatch.setattr(A, "REPLY_BUF_DIR", str(tmp_path / "buf"))
    monkeypatch.setattr(unsynth, "UNSYNTH_DIR", str(tmp_path / "unsynth"))   # 账本第 9 批挪进 playback
    monkeypatch.setattr(replay_buf, "_BUF_DIR", str(tmp_path / "buf"))
    from closecrab.app import reply_audio
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: b"\x00\x00\x00\x20ftypM4A " + open(p, "rb").read()[:64])
    A._regen_inflight.clear()
    A._regen_waiters.clear()
    A.configure("jarvis")
    yield tmp_path
    A.configure("")


class _Writer:
    def __init__(self, log):
        self.log = log

    async def write(self, data):
        self.log.append(data)

    async def aclose(self):
        pass


class _LP:
    def __init__(self):
        self.methods, self.calls, self.data = {}, [], []

    def register_rpc_method(self, name, fn):
        self.methods[name] = fn

    async def stream_bytes(self, name, **kw):
        self.calls.append((name, kw))
        return _Writer(self.data)


def _room():
    r = types.SimpleNamespace(local_participant=_LP())
    A.register_audio_rpc(r)
    return r


async def _drain():
    for _ in range(5):
        await asyncio.sleep(0)
        for t in list(A._send_tasks):
            await t


def _call(room, method, payload, caller=APP):
    fn = room.local_participant.methods[method]

    async def go():
        resp = json.loads(await fn(types.SimpleNamespace(payload=payload, caller_identity=caller)))
        await _drain()
        return resp
    return asyncio.run(go())


def test_never_synthesized_is_not_expired(store):
    assert A.note_unsynthesized("f1a2", "[thinking] 能起。后面的话。", "补不全")
    room = _room()
    resp = _call(room, "cc.audio", json.dumps({"kind": "reply", "ref": "f1a2"}))
    assert resp == {"ok": False, "kind": "reply", "ref": "f1a2", "error": "not_synthesized", "can_regen": True}
    assert room.local_participant.calls == []


def test_no_record_is_expired(store):
    room = _room()
    resp = _call(room, "cc.audio", json.dumps({"kind": "reply", "ref": "gone9"}))
    assert resp == {"ok": False, "kind": "reply", "ref": "gone9", "error": "expired"}


def test_record_older_than_7_days_is_expired(store):
    A.note_unsynthesized("old1", "x", "补不全", now=time.time() - 8 * 86400)
    assert A.unsynthesized("old1") is None
    resp = _call(_room(), "cc.audio", json.dumps({"kind": "reply", "ref": "old1"}))
    assert resp["error"] == "expired"


def test_voice_kind_never_not_synthesized(store):
    A.note_unsynthesized("C1", "x", "")
    resp = _call(_room(), "cc.audio", json.dumps({"kind": "voice", "ref": "C1"}))
    assert resp["error"] == "expired"


def test_sidecar_drop_partial_records_and_write_clears(store):
    os.makedirs(store / "buf", exist_ok=True)
    (store / "buf" / "fp1.pcm").write_bytes(b"\x01" * 100)
    speak_queue._drop_partial_buf_file("fp1", "补不全", "[thinking] 能起。")
    assert not (store / "buf" / "fp1.pcm").exists()
    assert A.unsynthesized("fp1")["text"] == "[thinking] 能起。"
    replay_buf._write_buf_file("fp1", b"\x02" * 400)
    assert A.unsynthesized("fp1") is None, "有完整音频了就不再是「没合成」"


def test_regen_synthesizes_writes_cache_and_streams(store, monkeypatch):
    A.note_unsynthesized("fr1", "[thinking] 能起。后面的话。", "补不全")
    got = []

    async def fake_synth(text):
        got.append(text)
        return b"\x03\x00" * 4800
    monkeypatch.setattr(A, "_synthesize_reply", fake_synth)
    room = _room()
    resp = _call(room, "cc.audio.regen", json.dumps({"kind": "reply", "ref": "fr1"}))
    assert resp == {"ok": True, "kind": "reply", "ref": "fr1", "pending": True}
    assert got == ["[thinking] 能起。后面的话。"]
    assert (store / "buf" / "fr1.pcm").read_bytes() == b"\x03\x00" * 4800
    assert A.unsynthesized("fr1") is None
    (name, kw), = room.local_participant.calls
    assert name == "fr1.m4a" and kw["topic"] == "cc.audio" and kw["destination_identities"] == [APP]
    assert kw["attributes"]["kind"] == "reply" and kw["attributes"]["ref"] == "fr1"
    # 之后 cc.audio 就取得到了
    assert _call(room, "cc.audio", json.dumps({"kind": "reply", "ref": "fr1"}))["ok"] is True


def test_regen_incomplete_sends_nothing_keeps_record(store, monkeypatch):
    A.note_unsynthesized("fr2", "文字", "补不全")

    async def fake_synth(text):
        return b""
    monkeypatch.setattr(A, "_synthesize_reply", fake_synth)
    room = _room()
    assert _call(room, "cc.audio.regen", json.dumps({"kind": "reply", "ref": "fr2"}))["pending"] is True
    assert room.local_participant.calls == []
    assert A.unsynthesized("fr2") is not None
    assert not A._regen_inflight


def test_regen_without_record_is_expired_and_bad_kind(store):
    room = _room()
    assert _call(room, "cc.audio.regen", json.dumps({"kind": "reply", "ref": "nope"}))["error"] == "expired"
    assert _call(room, "cc.audio.regen", json.dumps({"kind": "voice", "ref": "C1"})) == \
        {"ok": False, "error": "bad_request"}


def test_regen_when_cache_exists_behaves_like_cc_audio(store):
    os.makedirs(store / "buf", exist_ok=True)
    (store / "buf" / "fr3.pcm").write_bytes(b"\x01\x00" * 100)
    room = _room()
    resp = _call(room, "cc.audio.regen", json.dumps({"kind": "reply", "ref": "fr3"}))
    assert resp["ok"] and "pending" not in resp and resp["bytes"] > 0
    assert len(room.local_participant.calls) == 1


def test_contract_doc_has_new_codes():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "not_synthesized" in doc and "`cc.audio.regen`" in doc
    assert not re.search(r"10\.\d+\.\d+\.\d+", doc), "契约文档不写内网地址"
