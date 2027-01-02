#!/usr/bin/env python3
"""每段回复的完整音频 → App 本地缓存（LiveKit 字节流 `cc.reply-audio`，`app.reply_audio.publish_reply_audio`）。

2026-12-09 Chris 12-09：App 本地有这段的音频文件 → 气泡上的重播 / ±10 秒 / 暂停走本地播；
没有 → 照旧发 RPC。服务端只负责「整段写完后编码成 m4a 推过去」。

要钉住的：
  1. 编码：48k/stereo/s16 落盘 PCM → ALAC m4a（采样率 / 声道照源、moov 前置），
     解码回 PCM 跟源逐样本一致（无损 —— Chris 12-09 09:37 要音质和原来一模一样）
  2. 发送参数：topic / 文件名 / mime / attributes（fid、duration）/ 只发给 app identity
  3. 房间里没 app 不编码不发；fid 不合法、没连上直接不调度
  4. 编码 / 发送失败只返回 False，不抛
  5. 契约表有这条

跑法：`python3 -m pytest -q test_reply_audio.py`。不起 LiveKit；编码那条要本机有 ffmpeg。
"""
from _src import source_of  # noqa: E402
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
from closecrab.app import reply_audio  # noqa: E402
from closecrab.livekit import state as lk_state  # noqa: E402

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
        monkeypatch.setattr(lk_state, "_room", room)
        monkeypatch.setattr(lk_state, "_connected", True)
    yield _set


# ── 1. 编码 ────────────────────────────────────────────────────────────

def test_ffmpeg_cmd_shape():
    cmd = reply_audio._reply_audio_ffmpeg_cmd("/x/a.pcm", "/y/b.m4a")
    s = " ".join(cmd)
    assert "-f s16le -ar 48000 -ac 2 -i /x/a.pcm" in s
    assert "-c:a alac" in s
    # 输出端不许重采样 / 改声道 / 设码率（任何一个都意味着有损或改格式）
    out_side = s.split("-i /x/a.pcm", 1)[1]
    assert "-ar" not in out_side and "-ac" not in out_side and "-b:a" not in out_side
    assert "aac" not in out_side.replace("alac", "")
    assert "+faststart" in s and cmd[-1] == "/y/b.m4a"


def _write_pcm_rich(path, seconds=1.5, same_lr=False):
    """48k 立体声 s16：左正弦＋伪随机噪声、右另一个频率；含满幅样本。逐样本无损才过得了。"""
    import random
    rnd = random.Random(1209)
    n = int(48000 * seconds)
    frames = bytearray()
    for i in range(n):
        l = int(12000 * math.sin(2 * math.pi * 440 * i / 48000)) + rnd.randint(-3000, 3000)
        r = l if same_lr else int(9000 * math.sin(2 * math.pi * 997 * i / 48000)) + rnd.randint(-500, 500)
        if i == n // 2:
            l, r = 32767, -32768
        frames += struct.pack("<hh", l, r)
    with open(path, "wb") as f:
        f.write(frames)
    return bytes(frames)


def _probe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_name,channels,sample_rate,sample_fmt:format=duration",
         "-of", "default=nw=1", str(path)], capture_output=True, text=True).stdout
    return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)


def _decode_s16le(path):
    return subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), "-f", "s16le", "-"],
        stdin=subprocess.DEVNULL, capture_output=True, check=True).stdout


@pytest.mark.skipif(not HAS_FFMPEG, reason="本机没有 ffmpeg/ffprobe")
@pytest.mark.parametrize("same_lr", [False, True])
def test_encode_real_m4a_lossless(tmp_path, same_lr):
    src = tmp_path / "f1.pcm"
    pcm = _write_pcm_rich(src, 1.5, same_lr=same_lr)
    data = reply_audio._encode_reply_m4a(str(src))
    assert data and data[4:8] == b"ftyp"
    out = tmp_path / "o.m4a"
    out.write_bytes(data)
    p = _probe(out)
    assert p["codec_name"] == "alac"
    assert p["sample_rate"] == "48000" and p["channels"] == "2"      # 跟源一致
    assert p["sample_fmt"].startswith("s16")                          # 16 bit，没升没降
    assert abs(float(p["duration"]) - 1.5) < 0.01
    # 无损：解码回 48k/stereo/s16le 跟源逐字节（逐样本）相同
    dec = _decode_s16le(out)
    assert len(dec) == len(pcm)
    assert dec == pcm
    # moov 前置：AVAudioPlayer(data:) 直接能播
    assert data.find(b"moov") < data.find(b"mdat")
    assert len(data) <= len(pcm) + 4096   # 无损压缩不该比原始 PCM 还大（留容器头的余量）


@pytest.mark.skipif(not HAS_FFMPEG, reason="本机没有 ffmpeg/ffprobe")
def test_encode_odd_tail_bytes_lossless(tmp_path):
    """落盘被截在半帧（字节数不是 4 的倍数）：整帧部分照样逐样本一致。"""
    src = tmp_path / "f2.pcm"
    pcm = _write_pcm_rich(src, 0.3)
    with open(src, "ab") as f:
        f.write(b"\x01\x02\x03")
    data = reply_audio._encode_reply_m4a(str(src))
    assert data
    out = tmp_path / "o2.m4a"
    out.write_bytes(data)
    assert _decode_s16le(out) == pcm


def test_encode_failure_is_none(tmp_path):
    assert reply_audio._encode_reply_m4a(str(tmp_path / "不存在.pcm")) is None


# ── 2. 发送参数 ────────────────────────────────────────────────────────

def test_send_params_only_to_app(tmp_path, connected, monkeypatch):
    src = tmp_path / "abc123.pcm"
    n = _write_pcm(src, 0.5)
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: b"\x00\x00\x00\x20ftypM4A " + b"x" * 100)
    room = _room([APP, "jarvis-speaker", "agent-AJ_xyz"])
    connected(room)
    assert asyncio.run(reply_audio._send_reply_audio("abc123", str(src))) is True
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
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: called.append(p) or b"x")
    room = _room(["jarvis-speaker", "agent-AJ_xyz"])
    connected(room)
    assert asyncio.run(reply_audio._send_reply_audio("f", str(src))) is False
    assert not called and not room.local_participant.calls


def test_send_failure_is_false_not_raise(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: b"ftyp")
    connected(_room([APP], fail=True))
    assert asyncio.run(reply_audio._send_reply_audio("f", str(src))) is False


def test_encode_failure_not_sent(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: None)
    room = _room([APP])
    connected(room)
    assert asyncio.run(reply_audio._send_reply_audio("f", str(src))) is False
    assert not room.local_participant.calls


def test_too_big_not_sent(tmp_path, connected, monkeypatch):
    src = tmp_path / "f.pcm"
    _write_pcm(src, 0.1)
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: b"x" * (reply_audio._REPLY_AUDIO_MAX_BYTES + 1))
    room = _room([APP])
    connected(room)
    assert asyncio.run(reply_audio._send_reply_audio("f", str(src))) is False
    assert not room.local_participant.calls


# ── 3. 调度闸门 ────────────────────────────────────────────────────────

def test_publish_noop_when_not_connected_or_bad_fid(monkeypatch):
    monkeypatch.setattr(lk_state, "_connected", False)
    reply_audio.publish_reply_audio("abc", "/tmp/x.pcm")             # 不抛
    monkeypatch.setattr(lk_state, "_connected", True)
    monkeypatch.setattr(lk_state, "_loop", None)
    reply_audio.publish_reply_audio("abc", "/tmp/x.pcm")
    reply_audio.publish_reply_audio("../etc", "/tmp/x.pcm")
    reply_audio.publish_reply_audio("", "/tmp/x.pcm")


# ── 4. 接线 / 契约表 ────────────────────────────────────────────────────

def test_sidecar_calls_publish_after_end():
    src = source_of("closecrab.playback.speak_queue")
    i_end = src.index("playback.end()\n        if _tts_interrupted:")
    i_pub = src.index("reply_audio.publish_reply_audio(fid, replay_buf._buf_path(fid))")
    assert i_pub > i_end


def test_contract_doc():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.reply-audio`" in doc


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
