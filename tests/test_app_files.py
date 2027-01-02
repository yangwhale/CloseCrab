#!/usr/bin/env python3
"""App 收发图片和文件（第一期，`app/files.py` ＋ `channels/app/` ＋ `core/send_file.py`）。

协议以 App 仓库 `docs/attachments-design.md` 为准。要钉住的：
  1. 上传 `cc.file.up`：大小上限（图 20 MB / 文件 50 MB）、读完再丢、发送方校验、重传幂等、ack 载荷
  2. 提交 `cc.post`：文字和附件合成**一条**交给 BotCore（正文格式跟飞书逐字一致）、最多 9 个、
     等附件（缺了回 missing，已知失败的不等满）、同一个 cid 重试幂等
  3. 下发 `<send-file>`：多个 / caption / 相对路径 / 黑名单 / 超 9 个 / 不存在，BotCore 统一剥
  4. 影子：只有元数据，**任何地方都不出现服务器路径**；`cc.history` 补拉后能按 id 用 `cc.file.get` 取回
  5. 飞书图：登记进仓库、路径不进影子
  6. 保留：30 天 / 5 GiB，从最旧删

跑法：`python3 -m pytest -q test_app_files.py`。不起 LiveKit。
"""
from _src import source_of  # noqa: E402
import asyncio
import io
import json
import os
import sys
import time
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.channels.app import channel as LC  # noqa: E402
from closecrab.core import send_file as SF  # noqa: E402
from closecrab.app import chat_shadow as S  # noqa: E402
from closecrab.app import files as AF  # noqa: E402
from closecrab.livekit import room as lk_room  # noqa: E402
from closecrab.livekit import state as lk_state  # noqa: E402
from _livekit_harness import GOOD, Env  # noqa: E402

OTHER_APP = "voice_assistant_user_11111111-2222-4333-8444-555555555555"
ATT1 = "a1b2c3d4-0000-4000-8000-000000000001"
ATT2 = "a1b2c3d4-0000-4000-8000-000000000002"


def _jpeg(w=1200, h=800, color=(200, 30, 30)) -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "JPEG", quality=95)
    return buf.getvalue()


def _noisy_png(w=900, h=700) -> bytes:
    from PIL import Image
    im = Image.frombytes("RGB", (w, h), os.urandom(w * h * 3))
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


# ── 假房间：记下发给 App 的一切 ─────────────────────────────────────────────

class FakeLP:
    def __init__(self):
        self.data, self.texts, self.streams, self.rpcs = [], [], [], {}

    async def publish_data(self, payload, reliable=True, topic="", destination_identities=None):
        self.data.append((topic, json.loads(payload.decode()), list(destination_identities or [])))

    async def send_text(self, text, topic="", destination_identities=None, attributes=None):
        self.texts.append((topic, text, list(destination_identities or []), dict(attributes or {})))

    async def stream_bytes(self, name, total_size=None, mime_type="", attributes=None,
                           destination_identities=None, topic=""):
        rec = {"name": name, "mime": mime_type, "attrs": dict(attributes or {}),
               "dest": list(destination_identities or []), "topic": topic, "data": bytearray()}
        self.streams.append(rec)

        class W:
            async def write(_s, b):
                rec["data"].extend(b)

            async def aclose(_s):
                pass
        return W()

    def register_rpc_method(self, name, fn):
        self.rpcs[name] = fn


class FakeRoom:
    def __init__(self, apps=(GOOD, OTHER_APP)):
        self.local_participant = FakeLP()
        self.remote_participants = {a: types.SimpleNamespace(identity=a) for a in apps}
        self.name = "jarvis"
        self.handlers = {}

    def register_text_stream_handler(self, t, h):
        self.handlers[t] = h

    def register_byte_stream_handler(self, t, h):
        self.handlers[t] = h


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(AF, "FILES_ROOT", str(tmp_path / "files"))
    AF.configure("jarvis", start_pruner=False)
    yield tmp_path
    AF.configure("", start_pruner=False)


@pytest.fixture
def shadow():
    S.reset()
    sh = S.configure("jarvis", "jarvis", db_factory=lambda: None, start_thread=False)
    sh._loaded.set()
    yield sh
    S.reset()


@pytest.fixture
def room(monkeypatch):
    """把 `livekit.room.run_in_room` 换成：在一个独立 loop 里对假房间立刻跑完。"""
    import threading
    r = FakeRoom()
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()

    def _run(fn):
        # 跟线上一样跑在另一个线程的 loop 里（livekit 线程）；测试里等它跑完，断言才稳定
        asyncio.run_coroutine_threadsafe(fn(r), loop).result(10)
        return True
    monkeypatch.setattr(lk_room, "run_in_room", _run)
    yield r
    loop.call_soon_threadsafe(loop.stop)
    th.join(2)
    loop.close()


class Reader:
    def __init__(self, data, sid, name="x.jpg", mime="image/jpeg", attrs=None, chunk=15000):
        self._chunks = [data[i:i + chunk] for i in range(0, len(data), chunk)]
        self.info = types.SimpleNamespace(stream_id=sid, name=name, mime_type=mime,
                                          attributes=dict(attrs or {}))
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


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _no_path(obj, tmp) -> None:
    s = json.dumps(obj, ensure_ascii=False)
    assert str(tmp) not in s and "/tmp/" not in s and "saved at" not in s, s


# ── 1. 上传 ──────────────────────────────────────────────────────────────

def test_upload_image_ok_makes_thumb_and_acks(store, room, shadow):
    env = Env(feishu=None)
    try:
        st = _run(env.lk._deliver_file_up(Reader(_jpeg(), ATT1, attrs={"kind": "image"}), GOOD))
        assert st == "ok"
        meta = AF.find_meta(ATT1)
        assert meta["kind"] == "image" and (meta["w"], meta["h"]) == (1200, 800)
        thumb = os.path.join(meta["_dir"], "thumb.jpg")
        assert os.path.getsize(thumb) <= AF.THUMB_MAX_BYTES
        acks = [d for t, d, _ in room.local_participant.data if t == AF.ACK_TOPIC]
        assert acks == [{"v": 1, "id": ATT1, "status": "ok", "size": meta["size"]}]
        assert room.local_participant.data[-1][2] == [GOOD]       # 只回给发送方
    finally:
        env.close()


def test_noisy_png_thumb_still_under_50kb(store):
    p = store / "n.png"
    p.write_bytes(_noisy_png())
    meta = AF.import_file(str(p), src="bot")
    assert meta["kind"] == "image" and meta.get("thumb")
    assert os.path.getsize(os.path.join(meta["_dir"], "thumb.jpg")) <= AF.THUMB_MAX_BYTES


def test_upload_too_big_reads_all_then_drops(store, room, monkeypatch):
    monkeypatch.setattr(AF, "IMAGE_MAX_BYTES", 50_000)
    monkeypatch.setattr(AF, "FILE_MAX_BYTES", 120_000)
    env = Env(feishu=None)
    try:
        r = Reader(os.urandom(80_000), ATT1, name="a.jpg", attrs={"kind": "image"})
        assert _run(env.lk._deliver_file_up(r, GOOD)) == "too_big"
        assert r.drained, "超上限也要读完"
        assert AF.find_meta(ATT1) is None
        assert not os.listdir(os.path.join(str(store / "files"), "jarvis", ".incoming"))
        # 同样大小当文件发：没超文件上限，收
        assert _run(env.lk._deliver_file_up(Reader(os.urandom(80_000), ATT2, name="a.bin",
                                                   attrs={"kind": "file"}), GOOD)) == "ok"
        assert _run(env.lk._deliver_file_up(Reader(os.urandom(130_000), "big-file", name="b.bin",
                                                   attrs={"kind": "file"}), GOOD)) == "too_big"
        statuses = [d["status"] for t, d, _ in room.local_participant.data if t == AF.ACK_TOPIC]
        assert statuses == ["too_big", "ok", "too_big"]
    finally:
        env.close()


def test_upload_limits_are_design_values():
    assert AF.IMAGE_MAX_BYTES == 20 * 1024 * 1024 and AF.FILE_MAX_BYTES == 50 * 1024 * 1024
    assert AF.MAX_ATTS == 9 and AF.POST_WAIT == 30.0


def test_upload_bad_sender_and_bad_id(store, room):
    env = Env(feishu=None)
    try:
        r = Reader(b"x" * 1000, ATT1, attrs={"kind": "file"})
        assert _run(env.lk._deliver_file_up(r, "jarvis-voice")) == "bad_sender"
        assert r.drained and AF.find_meta(ATT1) is None
        assert _run(env.lk._deliver_file_up(Reader(b"x" * 100, "../../etc", attrs={}), GOOD)) == "failed"
        assert not os.path.exists(os.path.join(str(store), "etc"))
    finally:
        env.close()


def test_upload_retry_same_id_is_idempotent(store, room):
    env = Env(feishu=None)
    try:
        assert _run(env.lk._deliver_file_up(Reader(b"A" * 5000, ATT1, name="a.txt"), GOOD)) == "ok"
        r = Reader(b"B" * 7000, ATT1, name="a.txt")
        assert _run(env.lk._deliver_file_up(r, GOOD)) == "ok"
        assert r.drained
        meta = AF.find_meta(ATT1)
        assert open(AF.model_path(meta), "rb").read() == b"A" * 5000     # 先到的那份不被覆盖
    finally:
        env.close()


def test_sanitize_name_blocks_traversal_and_marker_breakers():
    assert AF.sanitize_name("../../etc/passwd") == "passwd"
    assert AF.sanitize_name("a (saved at x).png") == "a _saved at x_.png"
    assert AF.sanitize_name("meta.json") == "_meta.json"
    assert AF.sanitize_name("") == "file"
    assert len(AF.sanitize_name("x" * 500 + ".pdf")) <= 120


# ── 2. 提交 cc.post ──────────────────────────────────────────────────────

def _post(env, payload, caller=GOOD):
    data = types.SimpleNamespace(payload=json.dumps(payload), caller_identity=caller)
    return json.loads(_run(env.lk._rpc_post(data)))


def test_post_merges_text_and_atts_into_one_message(store, room, shadow):
    env = Env(feishu=None)
    try:
        _run(env.lk._deliver_file_up(Reader(_jpeg(), ATT1, name="IMG_1.jpg", attrs={"kind": "image"}), GOOD))
        _run(env.lk._deliver_file_up(Reader(b"%PDF-1.4" + b"x" * 3000, ATT2, name="r.pdf",
                                            mime="application/pdf", attrs={"kind": "file"}), GOOD))
        r = _post(env, {"cid": "c1", "text": " 帮我看看 ", "atts": [ATT1, ATT2]})
        assert {k: r[k] for k in ("ok", "id")} == {"ok": True, "id": "cca-c1"} and isinstance(r.get("oseq"), int)
        assert env.wait(lambda: len(env.handled) == 1)
        msg = env.handled[0]
        m1, m2 = AF.find_meta(ATT1), AF.find_meta(ATT2)
        lines = msg.content.split("\n")
        assert lines[0] == "[channel: text]" and lines[1].startswith("[当前时间: ")
        assert lines[2] == "[from: CloseCrab App · 图片 1 张 · 文件 1 个]"
        assert lines[3] == "帮我看看"
        assert lines[4] == f"[Attached image: IMG_1.jpg (saved at {AF.model_path(m1)})]"
        assert lines[5] == f"[Attached file: r.pdf (saved at {AF.model_path(m2)})]"
        assert os.path.isfile(AF.model_path(m1))
        # 给别的通道看的那句没有路径
        assert msg.metadata["display_text"] == "[图片] IMG_1.jpg [文件] r.pdf 帮我看看"
        # 影子
        row = [x for x in shadow._lines if x["id"] == "cca-c1"][0]
        assert row["side"] == "user" and row["source"] == "app" and len(row["atts"]) == 2
        _no_path(row, store)
        # 同步给另一台设备：cc.line.atts → lk.transcription → 缩略图，不回给发送方
        lp = room.local_participant
        la = [(d, dest) for t, d, dest in lp.data if t == AF.LINE_ATTS_TOPIC]
        assert la and la[0][0]["id"] == "cca-c1" and la[0][1] == [OTHER_APP]
        assert [t for t in lp.texts if t[3].get("lk.segment_id") == "cca-c1"][0][2] == [OTHER_APP]
        thumbs = [s for s in lp.streams if s["attrs"].get("variant") == "thumb"]
        assert [s["attrs"]["id"] for s in thumbs] == [ATT1] and thumbs[0]["dest"] == [OTHER_APP]
        _no_path(lp.data + [t[:2] for t in lp.texts], store)
    finally:
        env.close()


def test_post_only_atts_no_text(store, room, shadow):
    env = Env(feishu=None)
    try:
        _run(env.lk._deliver_file_up(Reader(_jpeg(), ATT1, name="a.jpg", attrs={"kind": "image"}), GOOD))
        assert _post(env, {"cid": "c2", "atts": [ATT1]})["ok"] is True
        assert env.wait(lambda: len(env.handled) == 1)
        assert env.handled[0].content.split("\n")[3].startswith("[Attached image: a.jpg (saved at ")
    finally:
        env.close()


def test_post_too_many_and_bad_requests(store, room):
    env = Env(feishu=None)
    try:
        ids = [f"id{i}" for i in range(10)]
        assert _post(env, {"cid": "c3", "atts": ids}) == {"ok": False, "error": "too_many"}
        assert _post(env, {"cid": "c3", "atts": []})["error"] == "bad_request"
        assert _post(env, {"cid": "../x", "atts": [ATT1]})["error"] == "bad_request"
        assert _post(env, {"cid": "c3", "text": "x" * 2001})["error"] == "bad_request"
        assert _post(env, {"cid": "c3", "atts": [ATT1]}, caller="jarvis-voice")["error"] == "bad_request"
        # 9 个正好不算多（缺附件那条路）
        AF.POST_WAIT, old = 0.3, AF.POST_WAIT
        try:
            r = _post(env, {"cid": "c4", "atts": ids[:9]})
        finally:
            AF.POST_WAIT = old
        assert r["error"] == "missing" and r["ids"] == ids[:9]
        assert env.handled == []
    finally:
        env.close()


def test_post_waits_for_late_attachment(store, room, shadow, monkeypatch):
    monkeypatch.setattr(AF, "POST_WAIT", 5.0)
    env = Env(feishu=None)
    try:
        async def both():
            t = asyncio.ensure_future(env.lk._rpc_post(types.SimpleNamespace(
                payload=json.dumps({"cid": "c5", "atts": [ATT1]}), caller_identity=GOOD)))
            await asyncio.sleep(0.5)
            await env.lk._deliver_file_up(Reader(b"late" * 100, ATT1, name="l.txt"), GOOD)
            return json.loads(await t)
        t0 = time.monotonic()
        assert _run(both())["ok"] is True
        assert time.monotonic() - t0 < 3
    finally:
        env.close()


def test_post_known_failed_upload_fails_fast(store, room, monkeypatch):
    monkeypatch.setattr(AF, "FILE_MAX_BYTES", 1000)
    env = Env(feishu=None)
    try:
        _run(env.lk._deliver_file_up(Reader(b"x" * 5000, ATT1, name="b.bin"), GOOD))
        t0 = time.monotonic()
        r = _post(env, {"cid": "c6", "atts": [ATT1]})
        assert r == {"ok": False, "error": "missing", "ids": [ATT1]}
        assert time.monotonic() - t0 < 2
    finally:
        env.close()


def test_post_same_cid_is_idempotent_but_missing_can_retry(store, room, shadow, monkeypatch):
    monkeypatch.setattr(AF, "POST_WAIT", 0.3)
    env = Env(feishu=None)
    try:
        assert _post(env, {"cid": "c7", "atts": [ATT1]})["error"] == "missing"
        _run(env.lk._deliver_file_up(Reader(b"y" * 100, ATT1, name="y.txt"), GOOD))
        assert {k: v for k, v in _post(env, {"cid": "c7", "atts": [ATT1]}).items() if k in ("ok", "id")} == {"ok": True, "id": "cca-c7"}
        assert {k: v for k, v in _post(env, {"cid": "c7", "atts": [ATT1]}).items() if k in ("ok", "id")} == {"ok": True, "id": "cca-c7"}
        time.sleep(0.3)
        assert len(env.handled) == 1, "重试不该交第二遍"
    finally:
        env.close()


def test_post_not_ready_when_core_loop_missing(store, room):
    env = Env(feishu=None)
    try:
        env.core._loop = None
        env.lk._core_loop = lambda: None
        assert _post(env, {"cid": "c8", "text": "hi"})["error"] == "not_ready"
    finally:
        env.close()


# ── 3. <send-file> ───────────────────────────────────────────────────────

def test_send_file_parse_multi_caption_and_rejections(tmp_path):
    a = tmp_path / "chart.png"
    a.write_bytes(_jpeg(100, 100))
    b = tmp_path / "r.pdf"
    b.write_bytes(b"%PDF" + b"x" * 10)
    text = (f"看图\n<send-file caption=\"本周 MFU\">{a}</send-file>\n<send-file>{b}</send-file>\n"
            f"<send-file>rel/x.png</send-file><send-file>{tmp_path}/nope.png</send-file>")
    p = SF.parse(text)
    assert [(f.name, f.ok, f.caption) for f in p.files] == [
        ("chart.png", True, "本周 MFU"), ("r.pdf", True, ""), ("x.png", False, ""), ("nope.png", False, "")]
    assert "send-file" not in p.text
    assert "📎 已发到 App：chart.png" in p.text and "⚠️ 没发 x.png：要写绝对路径" in p.text
    assert "⚠️ 没发 nope.png：文件不存在" in p.text


def test_send_file_blacklist(tmp_path):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "config").write_text("x")
    (home / ".config" / "gcloud").mkdir(parents=True)
    (home / ".config" / "gcloud" / "adc.json").write_text("x")
    (home / ".claude").mkdir()
    for rel in (".env", ".env.prod", "my-credentials.json", "srv.pem", "tls.key", ".claude.json",
                ".claude/settings.json", ".claude/settings.local.json", "proj/.env"):
        f = home / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("secret")
    link = home / "innocent.txt"
    link.symlink_to(home / ".ssh" / "config")
    ok = home / "notes.txt"
    ok.write_text("fine")
    bad = [".ssh/config", ".config/gcloud/adc.json", ".env", ".env.prod", "my-credentials.json", "srv.pem",
           "tls.key", ".claude.json", ".claude/settings.json", ".claude/settings.local.json", "proj/.env",
           "innocent.txt"]
    for rel in bad:
        good, why, _ = SF.check(str(home / rel), home=str(home))
        assert not good and why, rel
    assert SF.check(str(ok), home=str(home))[0]
    # 黑名单排在「存在」前面：不泄露文件在不在
    assert "不外发" in SF.check(str(home / ".ssh" / "missing_key"), home=str(home))[1]


def test_send_file_size_and_count_limits(tmp_path, monkeypatch):
    f = tmp_path / "a.bin"
    f.write_bytes(b"x" * 2000)
    assert SF.check(str(f), max_bytes=1000)[1] == "超过 0 MB 上限"
    p = SF.parse("".join(f"<send-file>{f}</send-file>" for _ in range(11)))
    assert len(p.ok_files) == 9
    assert p.text.count("一条回复最多发 9 个") == 2
    empty = tmp_path / "e.txt"
    empty.write_bytes(b"")
    assert SF.check(str(empty))[1] == "是空文件"
    assert SF.check(str(tmp_path))[1] == "不是普通文件"


def test_send_file_stray_and_strip():
    assert SF.parse("a <send-file>/x").text == "a /x"
    assert SF.strip("念这段<send-file>/tmp/a.png</send-file>") == "念这段"


def test_botcore_dispatch_without_app_marks_undeliverable(tmp_path):
    f = tmp_path / "a.png"
    f.write_bytes(_jpeg(10, 10))
    env = Env(feishu=None)
    try:
        env.core._channels = [c for c in env.core._channels if c is not env.lk]
        out = env.core.dispatch_send_files(f"给你<send-file>{f}</send-file>")
        assert out == "给你⚠️ 没发 a.png：这个 bot 没接 App"
    finally:
        env.close()


def test_botcore_dispatch_to_livekit_records_ccf_line(store, room, shadow, tmp_path):
    f = tmp_path / "chart.png"
    f.write_bytes(_jpeg(600, 300))
    env = Env(feishu=None)
    try:
        async def go():
            out = env.core.dispatch_send_files(f"图<send-file caption=\"MFU\">{f}</send-file>", "u")
            for _ in range(200):
                if any(x["id"].startswith("ccf-") for x in shadow._lines):
                    break
                await asyncio.sleep(0.01)
            return out
        out = asyncio.run_coroutine_threadsafe(go(), env.loop).result(5)
        assert out == "图📎 已发到 App：chart.png"
        row = [x for x in shadow._lines if x["id"].startswith("ccf-")][0]
        assert row["side"] == "bot" and row["text"] == "[图片] chart.png\nMFU"
        assert row["atts"][0]["cap"] == "MFU" and row["atts"][0]["w"] == 600
        _no_path(row, tmp_path)
        lp = room.local_participant
        assert [d for t, d, _ in lp.data if t == AF.LINE_ATTS_TOPIC][0]["id"] == row["id"]
        assert any(s["attrs"].get("variant") == "thumb" for s in lp.streams)
        assert sorted(lp.data[0][2]) == sorted([GOOD, OTHER_APP])          # 发给所有 App
    finally:
        env.close()


def test_botcore_send_file_with_id_keeps_att_id(store, room, shadow, tmp_path):
    """讲课投屏：`<send-file id=…>` 指定的 att id 一路进附件仓库（卡片里的 cc-file://<id> 对得上）；
    同一个 id 再投一次不重拷、照样再发一行（兜底：App 不认 cc-file 时图照样作为普通附件进聊天）。"""
    f = tmp_path / "fig.png"
    f.write_bytes(_jpeg(400, 300))
    env = Env(feishu=None)
    try:
        async def go(n):
            env.core.dispatch_send_files(f'<send-file id="lsfixed01" caption="图 3">{f}</send-file>', "u")
            for _ in range(200):
                if sum(1 for x in shadow._lines if x["id"].startswith("ccf-")) >= n:
                    break
                await asyncio.sleep(0.01)
        asyncio.run_coroutine_threadsafe(go(1), env.loop).result(5)
        asyncio.run_coroutine_threadsafe(go(2), env.loop).result(5)
        rows = [x for x in shadow._lines if x["id"].startswith("ccf-")]
        assert len(rows) == 2 and all(r["atts"][0]["id"] == "lsfixed01" for r in rows)
        assert AF.find_meta("lsfixed01")["cap"] == "图 3"
        _no_path(rows[0], tmp_path)
    finally:
        env.close()


def test_handle_message_strips_send_file_for_every_channel():
    """BotCore 统一出口（同 <ask-user/>）：飞书 / Discord 拿到的是剥干净的文字。"""
    src = source_of("closecrab.bot")  # BotCore 拆成 mixin，整个包一起查
    i = src.index("parse_ask_user(result or \"\")")
    assert "self.dispatch_send_files(result, user_key)" in src[i:i + 1500]
    # Discord 没有绕过 handle_message 直接喂 worker 的路了（inbox 回执 2027-01-01 起只显示不开轮），
    # 所以也就不需要自己剥 `<send-file>`
    assert "worker.send(" not in source_of("closecrab.channels.discord")


def test_speech_does_not_read_notice_lines():
    from closecrab.core.speech import SPEECH_VOICE, pick_reply_speech
    out = pick_reply_speech("[casually] 图来了。\n📎 已发到 App：a.png", SPEECH_VOICE)
    assert "a.png" not in out and "图来了" in out


def test_send_file_hide_ids_and_mark_undeliverable(tmp_path):
    a = tmp_path / "card.png"
    b = tmp_path / "plain.png"
    a.write_bytes(_jpeg(20, 20))
    b.write_bytes(_jpeg(20, 20))
    text = (f"前文\n<send-file id=\"ls1\">{a}</send-file>\n"
            f"<send-file id=\"other\">{b}</send-file>\n"
            f"<send-file id=\"lsbad\">{tmp_path}/nope.png</send-file>")
    p = SF.parse(text, hide_ids={"ls1", "lsbad"})
    assert [f.name for f in p.ok_files] == ["card.png", "plain.png"]
    assert "card.png" not in p.text
    assert "📎 已发到 App：plain.png" in p.text
    assert "⚠️ 没发 nope.png：文件不存在" in p.text
    # 没接 App：普通文件和被隐藏的卡片文件都要在原位改成「⚠️ 没发 …」
    SF.mark_undeliverable(p, "这个 bot 没接 App")
    assert p.ok_files == []
    assert "⚠️ 没发 card.png：这个 bot 没接 App" in p.text
    assert "⚠️ 没发 plain.png：这个 bot 没接 App" in p.text
    assert "⚠️ 没发 nope.png：文件不存在" in p.text
    assert "📎" not in p.text
    assert p.text.index("card.png") < p.text.index("plain.png")


def test_drop_sent_lines_preserves_warnings():
    raw = "正文\n\n📎 已发到 App：a.png\n⚠️ 没发 b.png：文件不存在\n  📎 已发到 App：c.pdf"
    assert SF.drop_sent_lines(raw) == "正文\n\n⚠️ 没发 b.png：文件不存在"
    assert SF.drop_sent_lines("📎 已发到 App：only.png") == ""
    assert SF.drop_sent_lines("讨论 📎 已发到 App：说明") == "讨论 📎 已发到 App：说明"
    assert SF.drop_notice_lines(raw) == "正文"


@pytest.mark.parametrize("timed", [False, True])
def test_show_card_hides_sent_notice_all_ends_and_keeps_plain(store, room, shadow, tmp_path, timed):
    """被 show 卡片引用的 <send-file id=…> 全端不印「📎 已发到 App：…」（无论 timed 真假）；
    普通 <send-file> 在返回给飞书/Discord 的正文里保留，失败的卡片文件保留警告，且不串到下一轮。"""
    from closecrab.ui import confirm
    from closecrab.ui.store import SurfaceStore, reset_store_for_tests
    fig = tmp_path / "fig.png"
    plain = tmp_path / "plain.png"
    fig.write_bytes(_jpeg(40, 40))
    plain.write_bytes(_jpeg(40, 40))
    ui_store = SurfaceStore(tmp_path / f"s-{timed}.json", confirm.TicketStore(tmp_path / f"t-{timed}.json"),
                            bot_name="jarvis")
    reset_store_for_tests(ui_store)
    env = Env(feishu=None)
    card_ok = json.dumps({"template": "show", "data": {"kind": "image", "title": "图 1", "src": "cc-file://ls01"}},
                         ensure_ascii=False)
    card_bad = json.dumps({"template": "show", "data": {"kind": "image", "title": "图 2", "src": "cc-file://ls02"}},
                          ensure_ascii=False)
    raw = (f"看图\n<send-file id=\"ls01\">{fig}</send-file>\n<ui-card>{card_ok}</ui-card>\n"
           f"<send-file id=\"ls02\">{tmp_path}/missing.png</send-file>\n<ui-card>{card_bad}</ui-card>\n"
           f"<send-file>{plain}</send-file>")
    try:
        async def go():
            t1, _ = env.core.dispatch_ui(raw, "u", timed=timed)
            out = env.core.dispatch_send_files(t1, "u")
            for _ in range(200):
                if AF.find_meta("ls01"):
                    break
                await asyncio.sleep(0.01)
            # 下一轮不含 show 卡，不应沿用上一轮的 ls01
            out2 = env.core.dispatch_send_files(f"<send-file id=\"ls01\">{fig}</send-file>", "u")
            # 即使只调 dispatch_ui 没有 show 卡，也会清掉
            t3, _ = env.core.dispatch_ui(f"<send-file id=\"ls01\">{fig}</send-file><ui-card>{card_ok}</ui-card>", "u")
            t4, _ = env.core.dispatch_ui(f"<send-file id=\"ls01\">{fig}</send-file>", "u")
            out4 = env.core.dispatch_send_files(t4, "u")
            # 释放 held cards 避免 timer 残留
            env.core._take_held_cards("u")
            return out, out2, t3, out4
        out, out2, _t3, out4 = asyncio.run_coroutine_threadsafe(go(), env.loop).result(5)
        assert "fig.png" not in out
        assert "⚠️ 没发 missing.png：文件不存在" in out
        assert "📎 已发到 App：plain.png" in out
        assert AF.find_meta("ls01") is not None
        assert out2 == "📎 已发到 App：fig.png"
        assert out4 == "📎 已发到 App：fig.png"
    finally:
        from closecrab.app import card_push as app_ui
        app_ui.flush_pending_for_tests()
        env.close()
        reset_store_for_tests(None)


def test_show_card_without_app_marks_both_undeliverable(tmp_path):
    """没接 App 的 bot：show 卡片文件和普通文件都要替换成「⚠️ 没发 …：这个 bot 没接 App」。"""
    fig = tmp_path / "fig.png"
    plain = tmp_path / "plain.png"
    fig.write_bytes(_jpeg(20, 20))
    plain.write_bytes(_jpeg(20, 20))
    card = json.dumps({"template": "show", "data": {"kind": "image", "title": "图 1", "src": "cc-file://ls01"}},
                      ensure_ascii=False)
    raw = f"看图\n<send-file id=\"ls01\">{fig}</send-file>\n<ui-card>{card}</ui-card>\n<send-file>{plain}</send-file>"
    env = Env(feishu=None)
    try:
        env.core._channels = [c for c in env.core._channels if c is not env.lk]
        t1, _ = env.core.dispatch_ui(raw, "u")
        out = env.core.dispatch_send_files(t1, "u")
        assert "⚠️ 没发 fig.png：这个 bot 没接 App" in out
        assert "⚠️ 没发 plain.png：这个 bot 没接 App" in out
        assert "📎" not in out
    finally:
        env.close()


def test_livekit_text_and_mirror_drop_sent_only_no_empty_bubble(store, room, shadow, monkeypatch):
    """App 纯文字回复与飞书同步：去掉成功提示、保留失败警告；剥完变空时不发气泡不记影子。"""
    monkeypatch.setattr(lk_state, "_connected", False)
    ch = LC.AppChannel(types.SimpleNamespace(loop=None), bot_name="jarvis")

    async def go():
        await ch.send_to_user("u", "📎 已发到 App：only.png")
        await ch.show_bot_reply("u", "📎 已发到 App：only2.png", origin="feishu")
        await ch.show_notice("u", "📎 已发到 App：only3.png", origin="feishu")
        await ch.send_to_user("u", "好了\n📎 已发到 App：ok.png\n⚠️ 没发 no.png：文件不存在")
        await ch.show_bot_reply("u", "飞书回\n📎 已发到 App：ok2.png", origin="feishu")
    asyncio.run(go())
    texts = [x["text"] for x in shadow._lines]
    assert texts == ["好了\n⚠️ 没发 no.png：文件不存在", "飞书回"]


def test_system_prompt_mentions_send_file_for_all_channels():
    from closecrab.system_prompt import build_system_prompt
    for ch in ("feishu", "discord", "dingtalk"):
        p = build_system_prompt("jarvis", channel_type=ch)
        assert "<send-file>/abs/path</send-file>" in p and "caption=" in p


# ── 4. 影子 / 补拉 / 取回 ────────────────────────────────────────────────

def test_shadow_drops_unknown_att_keys_and_scrubs_marker_text(shadow):
    row = shadow.record("ccu-1", "user", "feishu",
                        "💬 飞书：[Attached file: a.jpg (saved at /tmp/feishu_x.jpg)]",
                        atts=[{"id": ATT1, "kind": "image", "name": "a.jpg", "mime": "image/jpeg",
                               "size": 10, "_dir": "/home/u/.closecrab/app-files/x", "file": "a.jpg"}])
    assert row["text"] == "💬 飞书：[图片] a.jpg"
    assert row["atts"] == [{"id": ATT1, "kind": "image", "name": "a.jpg", "mime": "image/jpeg", "size": 10}]


def test_history_then_fetch_by_id(store, shadow):
    """补拉：cc.history 回包带 atts（9 个也塞得下），App 拿 id 调 cc.file.get 取回缩略图和原件。"""
    atts = []
    for i in range(9):
        p = store / f"img{i}.jpg"
        p.write_bytes(_jpeg(300, 200))
        atts.append(AF.public_att(AF.import_file(str(p), src="bot", name=f"一张很长很长的名字_{i}.jpg")))
    shadow.record("ccf-x", "bot", "app", AF.bot_line_text(atts), atts=atts)
    resp = shadow.since(0, 50)
    assert len(json.dumps(resp, ensure_ascii=False).encode()) < S.HISTORY_BYTES_BUDGET + 1000
    line = [x for x in resp["lines"] if x["id"] == "ccf-x"][0]
    assert len(line["atts"]) == 9 and "cut" not in line
    _no_path(resp, store)

    r = FakeRoom()
    AF.register_get_rpc(r)
    get = r.local_participant.rpcs[AF.GET_RPC]

    async def call(p):
        out = json.loads(await get(types.SimpleNamespace(payload=json.dumps(p), caller_identity=GOOD)))
        await asyncio.sleep(0.05)
        return out
    loop = asyncio.new_event_loop()
    aid = line["atts"][0]["id"]
    ok = loop.run_until_complete(call({"id": aid, "variant": "full"}))
    assert ok["ok"] and ok["mime"] == "image/jpeg" and ok["bytes"] == line["atts"][0]["size"]
    th = loop.run_until_complete(call({"id": aid, "variant": "thumb"}))
    assert th["ok"] and th["bytes"] <= AF.THUMB_MAX_BYTES
    st = r.local_participant.streams
    assert [(s["topic"], s["attrs"]["variant"], s["dest"]) for s in st] == [
        (AF.FILE_TOPIC, "full", [GOOD]), (AF.FILE_TOPIC, "thumb", [GOOD])]
    assert st[0]["name"] == "一张很长很长的名字_0.jpg" and len(st[0]["data"]) == ok["bytes"]
    assert loop.run_until_complete(call({"id": "nosuch", "variant": "full"}))["error"] == "expired"
    assert loop.run_until_complete(call({"id": "../x"}))["error"] == "bad_request"
    loop.close()


def test_file_kind_has_no_thumb(store):
    p = store / "a.txt"
    p.write_text("hi")
    m = AF.import_file(str(p), src="bot")
    assert m["kind"] == "file" and AF.load(m["id"], "thumb")[0] == "bad_request"
    assert AF.load(m["id"], "full")[0] == "ok"


# ── 5. 飞书图：登记、路径不进影子 ───────────────────────────────────────────

def test_feishu_image_registered_and_path_never_reaches_app(store, room, shadow, tmp_path):
    img = tmp_path / "feishu_abc.jpg"
    img.write_bytes(_jpeg(400, 300))
    env = Env(feishu=None)
    try:
        from closecrab.core.types import UnifiedMessage
        raw = f"这是啥\n[Attached image: img_v3_k.jpg (saved at {img})]\n[Failed to download image: k2]"
        msg = UnifiedMessage(channel_type="feishu", user_id="u", content=raw, reply=None,
                             metadata={"display_text": raw, "source": "feishu"})
        asyncio.run_coroutine_threadsafe(env.lk.show_user_message("u", msg), env.loop).result(5)
        row = [x for x in shadow._lines if x["id"].startswith("ccu-")][0]
        assert row["text"] == "💬 飞书：这是啥\n[图片] img_v3_k.jpg\n[图片下载失败]"
        assert row["atts"][0]["kind"] == "image" and row["atts"][0]["w"] == 400
        _no_path(row, tmp_path)
        lp = room.local_participant
        _no_path([t[1] for t in lp.texts] + [d for _t, d, _ in lp.data], tmp_path)
        # 原件已经登记进仓库（硬链接 / 拷贝），/tmp 那份删了也取得到
        os.unlink(img)
        assert AF.load(row["atts"][0]["id"], "full")[0] == "ok"
    finally:
        env.close()


def test_feishu_marker_with_missing_file_still_scrubbed(store, room, shadow):
    env = Env(feishu=None)
    try:
        from closecrab.core.types import UnifiedMessage
        raw = "[Attached file: r.pdf (saved at /tmp/feishu_gone.pdf)]"
        msg = UnifiedMessage(channel_type="feishu", user_id="u", content=raw, reply=None,
                             metadata={"display_text": raw, "source": "feishu"})
        asyncio.run_coroutine_threadsafe(env.lk.show_user_message("u", msg), env.loop).result(5)
        row = [x for x in shadow._lines if x["id"].startswith("ccu-")][0]
        assert row["text"] == "💬 飞书：[文件] r.pdf" and "atts" not in row
    finally:
        env.close()


def test_scrub_script_logic():
    t = "💬 飞书：看\n[Attached file: a.jpg (saved at /tmp/feishu_1.jpg)] [NOTE: x]\n[Attached file: b.mp4 (saved at /tmp/f.mp4)]"
    out, n = AF.scrub_markers(t)
    assert n == 2 and out == "💬 飞书：看\n[图片] a.jpg\n[文件] b.mp4"


def test_fallback_text_uses_only_three_forms():
    """设计 §8 第 6 条：App 只认「[图片] ×N」「[图片] 名」「[文件] 名」。"""
    one = [{"kind": "image", "name": "a.jpg"}]
    many = one * 3
    files = [{"kind": "file", "name": "x.pdf"}, {"kind": "file", "name": "y.csv"}]
    assert AF.human_text(one, "hi") == "[图片] a.jpg hi"
    assert AF.human_text(many) == "[图片] ×3"
    assert AF.human_text(files) == "[文件] x.pdf [文件] y.csv"


# ── 6. 保留 ──────────────────────────────────────────────────────────────

def test_prune_30_days_and_total_cap(store):
    now = time.time()
    ids = []
    for i, age_days in enumerate([40, 10, 5, 1]):
        p = store / f"f{i}.bin"
        p.write_bytes(b"x" * 1000)
        m = AF.import_file(str(p), src="bot", now=now - age_days * 86400)
        ids.append(m["id"])
    # 40 天前的那个：import 时顺手裁剪按 now 判断，已过期 → 被删
    assert AF.find_meta(ids[0]) is None
    assert all(AF.find_meta(i) for i in ids[1:])
    # 总量封顶：只留得下最新的两个
    n = AF.prune(now=now, keep_bytes=2 * 1000 + 600)
    assert n == 1 and AF.find_meta(ids[1]) is None and AF.find_meta(ids[3])
    assert AF.KEEP_DAYS == 30 and AF.KEEP_BYTES == 5 * 1024 ** 3


def test_prune_removes_stale_incoming(store):
    inc = store / "files" / "jarvis" / ".incoming" / "zzz.1"
    inc.mkdir(parents=True)
    old = time.time() - 2 * AF.INCOMING_STALE
    os.utime(inc, (old, old))
    AF.prune()
    assert not inc.exists()


def test_contract_doc_registers_new_interfaces():
    doc = open("docs/livekit-cross-end-contract.md").read()
    for name in ("cc.file.up", "cc.file.ack", "cc.post", "cc.file.get", "cc.line.atts", "`cc.file`", "ccf-",
                 "<send-file>", "atts"):
        assert name in doc, name


def test_unicode_room_name_allowed_and_traversal_rejected(store):
    AF.configure("中文房间", start_pruner=False)
    assert AF.room_name() == "中文房间"
    p = store / "hello.png"
    p.write_bytes(_jpeg(300, 200))
    m = AF.import_file(str(p), src="bot")
    found = AF.find_meta(m["id"]) if m else None
    assert found is not None and "/中文房间/" in AF.model_path(found)
    for bad in ("../etc", "..", ".hidden", "a/b", "a\\b", "x\ny", "长" * 65):
        assert AF._room_dir(bad) is None
        AF.configure(bad, start_pruner=False)
        assert AF._room_name is None
