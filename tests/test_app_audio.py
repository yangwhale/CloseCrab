#!/usr/bin/env python3
"""历史聊天行的音频按需取回（`cc.audio` RPC ＋ 字节流，`closecrab/app/history_audio.py`，2026-12-10）。

要钉住的：
  1. 索引：App 语音原件按 clip id 存（文件名就是 clip id），按 clip id 找得到；clip id 不合法 / 没配房间不存
  2. 保留：30 天、2000 段、1 GiB 三条谁先到按谁删，都从最旧删；超过 30 天的找不到
  3. RPC：取到 → 回 ok（kind/ref/mime/bytes）并把整段用字节流（topic cc.audio）只发给调用方；
     取不到 → ok=false error=expired、不发；参数不对 → bad_request
  4. reply：从播放器重播缓存（<fid>.pcm）现编 m4a；缓存没了就是 expired
  5. 接线：`_voice_to_bot` 转写成功后按 clip id 存原件；`_session` 注册 RPC；契约表有这条

跑法：`python3 -m pytest -q test_app_audio.py`。不起 LiveKit。
"""
from _src import source_of  # noqa: E402
import asyncio
import json
import os
import sys
import time
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.app import history_audio as A  # noqa: E402
from closecrab.playback import unsynth  # noqa: E402

CLIP = "0F8FAD5B-D9CB-469F-A165-70867728950E"
APP = "voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "VOICE_ROOT", str(tmp_path / "voice"))
    monkeypatch.setattr(A, "REPLY_BUF_DIR", str(tmp_path / "buf"))
    monkeypatch.setattr(unsynth, "UNSYNTH_DIR", str(tmp_path / "unsynth"))   # 账本第 9 批挪进 playback
    A.configure("jarvis")
    yield tmp_path
    A.configure("")


def _src(tmp_path, name="in.m4a", data=b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 2000):
    p = tmp_path / name
    p.write_bytes(data)
    return str(p)


# ── 1. 索引 ──────────────────────────────────────────────────────────────

def test_save_and_find_by_clip_id(store):
    dst = A.save_voice(CLIP, _src(store))
    assert dst and os.path.basename(dst) == CLIP + ".m4a"
    assert os.path.dirname(dst) == os.path.join(str(store / "voice"), "jarvis")
    assert A.find_voice(CLIP) == dst
    assert A.find_voice("OTHER-CLIP") is None


def test_save_keeps_suffix_and_overwrites_same_clip(store):
    A.save_voice(CLIP, _src(store, "a.m4a"))
    dst = A.save_voice(CLIP, _src(store, "b.wav", b"RIFF" + b"\x01" * 3000))
    assert dst.endswith(CLIP + ".wav")
    assert os.listdir(os.path.dirname(dst)) == [CLIP + ".wav"]


@pytest.mark.parametrize("bad", ["", "../etc/passwd", "a/b", "x" * 65, None])
def test_bad_clip_id_not_saved(store, bad):
    assert A.save_voice(bad, _src(store)) is None
    assert A.find_voice(bad) is None


def test_not_configured_not_saved(store):
    A.configure("")
    assert A.save_voice(CLIP, _src(store)) is None


def test_too_big_or_empty_not_saved(store, monkeypatch):
    monkeypatch.setattr(A, "VOICE_MAX_BYTES", 100)
    assert A.save_voice(CLIP, _src(store)) is None
    assert A.save_voice(CLIP, _src(store, "e.m4a", b"")) is None


def test_save_never_raises(store):
    assert A.save_voice(CLIP, str(store / "不存在.m4a")) is None


# ── 2. 保留 ──────────────────────────────────────────────────────────────

def _fill(d, n, size=10, start=1_000_000.0):
    os.makedirs(d, exist_ok=True)
    for i in range(n):
        p = os.path.join(d, f"c{i:04d}.m4a")
        with open(p, "wb") as f:
            f.write(b"x" * size)
        os.utime(p, (start + i, start + i))


def test_prune_count_drops_oldest(tmp_path):
    d = str(tmp_path / "r")
    _fill(d, 7)
    assert A.prune(d, now=1_000_010.0, keep_max=5) == 2
    assert sorted(os.listdir(d)) == [f"c{i:04d}.m4a" for i in range(2, 7)]


def test_prune_age_30_days(tmp_path):
    d = str(tmp_path / "r")
    _fill(d, 3, start=0.0)            # mtime 0,1,2
    now = 30 * 86400 + 1.5             # 截止线 1.5：0、1 过期，2 留下
    assert A.prune(d, now=now) == 2
    assert os.listdir(d) == ["c0002.m4a"]


def test_prune_bytes_cap(tmp_path):
    d = str(tmp_path / "r")
    _fill(d, 5, size=100)
    assert A.prune(d, now=1_000_010.0, keep_bytes=250) == 3     # 新的两段 200 字节，第三段就超
    assert sorted(os.listdir(d)) == ["c0003.m4a", "c0004.m4a"]


def test_prune_ignores_other_files(tmp_path):
    d = str(tmp_path / "r")
    _fill(d, 3)
    open(os.path.join(d, "notes.txt"), "w").write("x")
    A.prune(d, now=1_000_010.0, keep_max=1)
    assert sorted(os.listdir(d)) == ["c0002.m4a", "notes.txt"]


def test_defaults_match_shadow_retention():
    from closecrab.app import chat_shadow as S
    assert A.KEEP_MAX == S.KEEP_MAX == 2000 and A.KEEP_DAYS == S.KEEP_DAYS == 30
    assert A.KEEP_BYTES == 1024 ** 3


def test_save_prunes(store, monkeypatch):
    monkeypatch.setattr(A, "KEEP_MAX", 2)
    for i in range(4):
        A.save_voice(f"clip{i}", _src(store, f"s{i}.m4a"))
        p = A.find_voice(f"clip{i}")
        os.utime(p, (time.time() - 100 + i, time.time() - 100 + i))
    names = sorted(os.listdir(str(store / "voice" / "jarvis")))
    assert names == ["clip2.m4a", "clip3.m4a"]


def test_find_voice_expired_after_30_days(store):
    p = A.save_voice(CLIP, _src(store))
    old = time.time() - 31 * 86400
    os.utime(p, (old, old))
    assert A.find_voice(CLIP) is None


# ── 3. RPC ───────────────────────────────────────────────────────────────

class _Writer:
    def __init__(self, log):
        self.log = log

    async def write(self, data):
        self.log["data"] += data

    async def aclose(self):
        self.log["closed"] = True


class _LP:
    def __init__(self, fail=False):
        self.methods, self.calls, self.fail = {}, [], fail
        self.log = {"data": b"", "closed": False}

    def register_rpc_method(self, name, fn):
        self.methods[name] = fn

    async def stream_bytes(self, name, **kw):
        if self.fail:
            raise RuntimeError("SFU 挂了")
        self.calls.append((name, kw))
        return _Writer(self.log)


def _room(fail=False):
    return types.SimpleNamespace(local_participant=_LP(fail))


def _call(room, payload, caller=APP):
    fn = room.local_participant.methods["cc.audio"]

    async def go():
        resp = json.loads(await fn(types.SimpleNamespace(payload=payload, caller_identity=caller)))
        await asyncio.sleep(0)                      # 让回执之后起的发送 task 跑完
        for t in list(A._send_tasks):
            await t
        return resp
    return asyncio.run(go())


def test_rpc_voice_found_streams_to_caller_only(store):
    data = b"\x00\x00\x00\x20ftypM4A " + b"\x22" * 3000
    A.save_voice(CLIP, _src(store, data=data))
    room = _room()
    A.register_audio_rpc(room)
    resp = _call(room, json.dumps({"kind": "voice", "ref": CLIP}))
    assert resp == {"ok": True, "kind": "voice", "ref": CLIP, "mime": "audio/mp4", "bytes": len(data)}
    (name, kw), = room.local_participant.calls
    assert name == CLIP + ".m4a"
    assert kw["topic"] == "cc.audio" and kw["mime_type"] == "audio/mp4"
    assert kw["destination_identities"] == [APP]
    assert kw["attributes"] == {"kind": "voice", "ref": CLIP, "mime": "audio/mp4"}
    assert kw["total_size"] == len(data)
    assert room.local_participant.log["data"] == data and room.local_participant.log["closed"]


def test_rpc_voice_missing_is_expired_and_nothing_sent(store):
    room = _room()
    A.register_audio_rpc(room)
    resp = _call(room, json.dumps({"kind": "voice", "ref": CLIP}))
    assert resp == {"ok": False, "kind": "voice", "ref": CLIP, "error": "expired"}
    assert room.local_participant.calls == []


@pytest.mark.parametrize("payload", ["", "not json", "[1]", '{"kind":"video","ref":"a"}',
                                     '{"kind":"voice","ref":"../x"}', '{"kind":"voice"}'])
def test_rpc_bad_request(store, payload):
    room = _room()
    A.register_audio_rpc(room)
    assert _call(room, payload) == {"ok": False, "error": "bad_request"}
    assert room.local_participant.calls == []


def test_rpc_send_failure_does_not_raise(store):
    A.save_voice(CLIP, _src(store))
    room = _room(fail=True)
    A.register_audio_rpc(room)
    assert _call(room, json.dumps({"kind": "voice", "ref": CLIP}))["ok"] is True


# ── 4. reply ─────────────────────────────────────────────────────────────

def test_rpc_reply_encodes_from_buffer(store, monkeypatch):
    from closecrab.app import reply_audio
    os.makedirs(store / "buf")
    (store / "buf" / "f123.pcm").write_bytes(b"\x01\x00" * 4800)
    seen = []
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: seen.append(p) or b"\x00\x00\x00\x20ftypM4A " + b"z" * 50)
    room = _room()
    A.register_audio_rpc(room)
    resp = _call(room, json.dumps({"kind": "reply", "ref": "f123"}))
    assert resp["ok"] and resp["mime"] == "audio/mp4" and resp["ref"] == "f123"
    assert seen == [str(store / "buf" / "f123.pcm")]
    (name, kw), = room.local_participant.calls
    assert name == "f123.m4a" and kw["attributes"]["kind"] == "reply"


def test_rpc_reply_cache_gone_is_expired(store, monkeypatch):
    from closecrab.app import reply_audio
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: pytest.fail("缓存不在不该编码"))
    room = _room()
    A.register_audio_rpc(room)
    resp = _call(room, json.dumps({"kind": "reply", "ref": "gone1"}))
    assert resp == {"ok": False, "kind": "reply", "ref": "gone1", "error": "expired"}


def test_rpc_reply_encode_failure_is_expired(store, monkeypatch):
    from closecrab.app import reply_audio
    os.makedirs(store / "buf")
    (store / "buf" / "f9.pcm").write_bytes(b"\x01\x00" * 100)
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a", lambda p: None)
    room = _room()
    A.register_audio_rpc(room)
    assert _call(room, json.dumps({"kind": "reply", "ref": "f9"}))["ok"] is False


def test_reply_buf_dir_matches_player():
    from closecrab.playback import player
    assert A.REPLY_BUF_DIR == player._BUF_DIR


# ── 5. 接线 ──────────────────────────────────────────────────────────────

def test_voice_to_bot_saves_original_by_clip_id(store):
    from closecrab.channels.app import voice_in as LV
    from _livekit_harness import GOOD, ByteReader, Env, FakeSTT
    env = Env(stt=FakeSTT(text="打开灯"))
    orig_arch, orig_corpus = LV._archive_app_voice, LV.archive_voice_corpus
    LV._archive_app_voice = lambda p, root=None, keep=None: None
    LV.archive_voice_corpus = lambda p: None
    try:
        audio = b"\x00\x00\x00\x20ftypM4A " + b"\x33" * 2000
        assert asyncio.run(env.lk._deliver_voice(ByteReader(audio, sid=CLIP), GOOD)) is True
        assert env.wait(lambda: A.find_voice(CLIP) is not None)
        with open(A.find_voice(CLIP), "rb") as f:
            assert f.read() == audio
    finally:
        LV._archive_app_voice, LV.archive_voice_corpus = orig_arch, orig_corpus
        env.close()


def test_failed_transcript_not_saved(store):
    from closecrab.channels.app import voice_in as LV
    from _livekit_harness import GOOD, ByteReader, Env, FakeSTT
    env = Env(stt=FakeSTT(text="", status="no_voice"))
    orig_arch, orig_corpus = LV._archive_app_voice, LV.archive_voice_corpus
    LV._archive_app_voice = lambda p, root=None, keep=None: None
    LV.archive_voice_corpus = lambda p: None
    try:
        assert asyncio.run(env.lk._deliver_voice(ByteReader(b"\x00" * 2000, sid="NOVOICE1"), GOOD)) is True
        time.sleep(0.5)
        assert A.find_voice("NOVOICE1") is None
    finally:
        LV._archive_app_voice, LV.archive_voice_corpus = orig_arch, orig_corpus
        env.close()


def test_session_registers_audio_rpc_and_start_configures():
    # 第 9 批 9d 起在 App 的房间插件里（`app/wiring.py::AppRoomPlugin`），行为测试见 test_app_wiring。
    src = source_of("closecrab.app.wiring")
    i = src.index("app_chat_shadow.register_history_rpc(room)")
    assert "app_audio.register_audio_rpc(room)" in src[i:i + 300]
    assert "app_audio.configure(room_name)" in src


def test_contract_doc_has_cc_audio():
    doc = open("docs/livekit-cross-end-contract.md", encoding="utf-8").read()
    assert "`cc.audio`" in doc
    assert "kind" in doc and "expired" in doc


def test_unicode_room_name_allowed_and_traversal_rejected(store):
    A.configure("中文房间")
    dst = A.save_voice(CLIP, _src(store))
    assert dst and os.path.dirname(dst) == os.path.join(str(store / "voice"), "中文房间")
    assert A.find_voice(CLIP) == dst
    for bad in ("../etc", "..", ".hidden", "a/b", "a\\b", "x\ny", "长" * 65):
        assert A._voice_dir(bad) is None
