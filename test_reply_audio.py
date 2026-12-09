#!/usr/bin/env python3
"""每段回复的完整音频 → App 本地缓存（LiveKit 字节流 `cc.reply-audio`，`livekit_out.publish_reply_audio`）。

2026-12-09 Chris 12-09：App 本地有这段的音频文件 → 气泡上的重播 / ±10 秒 / 暂停走本地播；
没有 → 照旧发 RPC。服务端只负责「整段写完后编码成 m4a 推过去」。

要钉住的：
  1. 编码：48k/stereo/s16 落盘 PCM → 真能解出来的 m4a（单声道 24k、AAC、moov 前置）
  2. 发送参数：topic / 文件名 / mime / attributes（fid、duration）/ 只发给 app identity
  3. 房间里没 app 不编码不发；fid 不合法、没连上直接不调度
  4. 编码 / 发送失败只返回 False，不抛
  5. 契约表有这条

跑法：`python3 -m pytest -q test_reply_audio.py`。不起 LiveKit；编码那条要本机有 ffmpeg。
"""
import asyncio
import math
import os
import shutil
import struct
import subprocess
import sys
import types

import pytest

sys.path.insert(0, ".")
from closecrab.voice import livekit_out as M  # noqa: E402

APP = "voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950e"
HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _write_pcm(path, seconds=1.5):
    """48k 立体声 s16 的 440 Hz 正弦。"""
    n = int(48000 * seconds)
    frames = bytearray()
    for i in range(n):
        v = int(8000 * math.sin(2 * math.pi * 440 * i / 48000))
        frames += struct.pack("<hh", v, v)
    with open(path, "wb") as f:
        f.write(frames)
    return len(frames)


class FakeWriter:
    def __init__(self, log):
        self.log = log

    async def write(self, data):
        self.log["data"] += data

    async def aclose(self):
        self.log["closed"] = True


class FakeLP:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
        self.log = {"data": b"", "closed": False}

    async def stream_bytes(self, name, **kw):
        if self.fail:
            raise RuntimeError("SFU 挂了")
        self.calls.append((name, kw))
        return FakeWriter(self.log)


def _room(identities, fail=False):
    parts = {i: types.SimpleNamespace(identity=i) for i in identities}
    return types.SimpleNamespace(remote_participants=parts, local_participant=FakeLP(fail))


@pytest.fixture
def connected(monkeypatch):
    def _set(room):
        monkeypatch.setattr(M, "_room", room)
        monkeypatch.setattr(M, "_connected", True)
    yield _set


# ── 1. 编码 ────────────────────────────────────────────────────────────

def test_ffmpeg_cmd_shape():
    cmd = M._reply_audio_ffmpeg_cmd("/x/a.pcm", "/y/b.m4a")
    s = " ".join(cmd)
    assert "-f s16le -ar 48000 -ac 2 -i /x/a.pcm" in s
    assert "-ac 1 -ar 24000" in s and "-c:a aac -b:a 32k" in s
    assert "+faststart" in s and cmd[-1] == "/y/b.m4a"


@pytest.mark.skipif(not HAS_FFMPEG, reason="本机没有 ffmpeg/ffprobe")
def test_encode_real_m4a(tmp_path):
    src = tmp_path / "f1.pcm"
    _write_pcm(src, 1.5)
    data = M._encode_reply_m4a(str(src))
    assert data and data[4:8] == b"ftyp"
    out = tmp_path / "o.m4a"
    out.write_bytes(data)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,channels,sample_rate:format=duration",
         "-of", "default=nw=1", str(out)], capture_output=True, text=True).stdout
    assert "codec_name=aac" in probe and "channels=1" in probe and "sample_rate=24000" in probe
    dur = float([ln for ln in probe.splitlines() if ln.startswith("duration=")][0].split("=")[1])
    assert abs(dur - 1.5) < 0.1
    # moov 前置：AVAudioPlayer(data:) 直接能播
    assert data.find(b"moov") < data.find(b"mdat")
    assert len(data) < 20_000          # 32 kbps × 1.5 s ≈ 6 KB，量级别跑偏


def test_encode_failure_is_none(tmp_path):
    assert M._encode_reply_m4a(str(tmp_path / "不存在.pcm")) is None


# ── 2. 发送参数 ────────────────────────────────────────────────────────

def test_send_params_only_to_app(tmp_path, connected, monkeypatch):
    src = tmp_path / "abc123.pcm"
    n = _write_pcm(src, 0.5)
    monkeypatch.setattr(M, "_encode_reply_m4a", lambda p: b"\x00\x00\x00\x20ftypM4A " + b"x" * 100)
    room = _room([APP, "jarvis-speaker", "agent-AJ_xyz"])
    connected(room)
    assert asyncio.run(M._send_reply_audio("abc123", str(src))) is True
    (name, kw), = room.local_participant.calls
    assert name == "abc123.m4a"
    assert kw["topic"] == "cc.reply-audio"
    assert kw["mime_type"] == "audio/mp4"
    assert kw["destination_identities"] == [APP]
    assert kw["attributes"] == {"fid": "abc123", "duration": f"{n / 192000:.2f}"}
    assert kw["total_size"] == len(room.local_participant.log["data"])
    assert room.local_participant.log["closed"]


def test_no_app_no_encode(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    called = []
    monkeypatch.setattr(M, "_encode_reply_m4a", lambda p: called.append(p) or b"x")
    room = _room(["jarvis-speaker", "agent-AJ_xyz"])
    connected(room)
    assert asyncio.run(M._send_reply_audio("f", str(src))) is False
    assert not called and not room.local_participant.calls


def test_send_failure_is_false_not_raise(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    monkeypatch.setattr(M, "_encode_reply_m4a", lambda p: b"ftyp")
    connected(_room([APP], fail=True))
    assert asyncio.run(M._send_reply_audio("f", str(src))) is False


def test_encode_failure_not_sent(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    monkeypatch.setattr(M, "_encode_reply_m4a", lambda p: None)
    room = _room([APP])
    connected(room)
    assert asyncio.run(M._send_reply_audio("f", str(src))) is False
    assert not room.local_participant.calls


def test_too_big_not_sent(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    monkeypatch.setattr(M, "_encode_reply_m4a", lambda p: b"x" * (M._REPLY_AUDIO_MAX_BYTES + 1))
    room = _room([APP])
    connected(room)
    assert asyncio.run(M._send_reply_audio("f", str(src))) is False
    assert not room.local_participant.calls


# ── 3. 调度闸门 ────────────────────────────────────────────────────────

def test_publish_noop_when_not_connected_or_bad_fid(monkeypatch):
    monkeypatch.setattr(M, "_connected", False)
    M.publish_reply_audio("abc", "/tmp/x.pcm")             # 不抛
    monkeypatch.setattr(M, "_connected", True)
    monkeypatch.setattr(M, "_loop", None)
    M.publish_reply_audio("abc", "/tmp/x.pcm")
    M.publish_reply_audio("../etc", "/tmp/x.pcm")
    M.publish_reply_audio("", "/tmp/x.pcm")


# ── 4. 接线 / 契约表 ────────────────────────────────────────────────────

def test_sidecar_calls_publish_after_end():
    src = open("closecrab/voice/discord_voice_sidecar.py", encoding="utf-8").read()
    i_end = src.index("playback.end()\n        if _tts_interrupted:")
    i_pub = src.index("livekit_out.publish_reply_audio(fid, _buf_path(fid))")
    assert i_pub > i_end


def test_contract_doc():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.reply-audio`" in doc


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
