#!/usr/bin/env python3
"""App ⇄ bot 的 LiveKit 端到端冒烟：真 SFU、真 `livekit_out` ＋ `LiveKitChannel`，假 BotCore。

用一个**独立的测试房间** `cc-app-e2e-<时间>`（脚本里断言了前缀，进不了任何 bot 的房间），
bot 一侧是本进程里真的 `voice/livekit_out.py`（`<bot>-speaker`）＋ 真的 `channels/livekit.py`，
App 一侧是本进程里另一个参与者（identity 照 App 的格式 `voice_assistant_user_<uuid>`）。

旁路全部换成本地的：不写 LiveKit 名单库、不写聊天影子 Firestore、不写 ~/voice-regression、
附件 / 语音原件存到临时目录、BotCore 只记账不起 worker、STT 是假的。只读 Firestore `config/livekit`
拿 SFU 地址和 key（读法同 `livekit_out._load_config`）。

    python3 scripts/app-livekit-e2e.py                 # 全部场景
    python3 scripts/app-livekit-e2e.py voice audio     # 只跑某几个
    python3 scripts/app-livekit-e2e.py --leak 6        # 另外连收 6 段 50 MB，看 RSS 涨不涨

场景名见 `SCENARIOS`。退出码：全过 0，有失败 1。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ROOM_PREFIX = "cc-app-e2e-"
BOT = "app-e2e"


# ── 环境：bot 一侧 ────────────────────────────────────────────────────────

class FakeCore:
    """BotCore 的最小替身：`submit_from_channel` 只记下消息。loop 跑在后台线程（同线上）。"""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.msgs = []
        self.notices = []
        self._t = threading.Thread(target=self.loop.run_forever, daemon=True, name="fake-core")
        self._t.start()

    def session_key(self):
        return "e2e:owner"

    async def submit_from_channel(self, msg, channel):
        self.msgs.append(msg)

    async def notify_session(self, key, text, channel, spoken=""):
        self.notices.append(text)

    def publish_app_status(self, **kw):
        pass


class FakeSTT:
    def transcribe_checked(self, path):
        return "端到端测试的一句话", "ok"


def _load_shared_cfg() -> dict:
    from google.cloud import firestore
    from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
    db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
    return db.collection("config").document("livekit").get().to_dict() or {}


def setup_bot(room: str, tmp: str):
    """装好 bot 一侧并连上测试房间。返回 (core, channel, livekit_out 模块)。"""
    from closecrab.channels import livekit as L
    from closecrab.voice import app_audio, app_chat_shadow, avatar_link, livekit_out, livekit_registry

    # 旁路都换成本地的
    livekit_registry.register = lambda *a, **k: None
    livekit_registry.stop_heartbeat = lambda *a, **k: None
    avatar_link.attach = lambda *a, **k: None
    _real_cfg = app_chat_shadow.configure
    app_chat_shadow.configure = lambda bot, rm, **kw: _real_cfg(
        bot, rm, db_factory=lambda: (_ for _ in ()).throw(RuntimeError("e2e: 不写 Firestore")),
        start_thread=False)
    app_audio.VOICE_ROOT = os.path.join(tmp, "app-voice")
    try:
        from closecrab.voice import app_files
        app_files.FILES_ROOT = os.path.join(tmp, "app-files")
    except ImportError:
        pass
    L._archive_app_voice = lambda *a, **k: None
    L.archive_voice_corpus = lambda *a, **k: None

    shared = _load_shared_cfg()
    cfg = {"url": shared["url"], "api_key": shared["api_key"],
           "api_secret": shared["api_secret"], "room": room}
    core = FakeCore()
    ch = L.LiveKitChannel(core, stt=FakeSTT(), bot_name=BOT)
    ch.attach()
    assert livekit_out.start(BOT, config=cfg)
    app_chat_shadow.get()._loaded.set()
    for _ in range(100):
        if livekit_out.is_connected():
            break
        time.sleep(0.1)
    assert livekit_out.is_connected(), "bot 一侧没连上测试房间"
    return core, ch, livekit_out, cfg


# ── App 一侧 ─────────────────────────────────────────────────────────────

class App:
    """扮 App 的参与者。收到的数据包 / 文本流 / 字节流都记下来。"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.identity = f"voice_assistant_user_{uuid.uuid4()}"
        self.packets: list[tuple[str, dict]] = []
        self.texts: list[tuple[str, str, dict]] = []      # (topic, text, attributes)
        self.files: list[tuple[str, dict, bytes]] = []    # (topic, info 摘要, 字节)
        self.room = None
        self._tasks = set()

    def _token(self) -> str:
        from datetime import timedelta
        from livekit import api
        return (api.AccessToken(self.cfg["api_key"], self.cfg["api_secret"])
                .with_identity(self.identity).with_name(self.identity)
                .with_grants(api.VideoGrants(room_join=True, room=self.cfg["room"], can_publish=True,
                                             can_subscribe=True, can_publish_data=True))
                .with_ttl(timedelta(hours=1)).to_jwt())

    async def connect(self, byte_topics=("cc.reply-audio", "cc.audio", "cc.file"),
                      text_topics=("lk.transcription",)):
        from livekit import rtc
        self.room = rtc.Room()

        @self.room.on("data_received")
        def _on_data(pkt):
            try:
                self.packets.append((pkt.topic, json.loads(pkt.data.decode())))
            except Exception:
                self.packets.append((pkt.topic, {"raw": pkt.data[:200]}))

        def _bytes_handler(topic):
            def h(reader, who):
                async def rd():
                    try:
                        buf = bytearray()
                        async for c in reader:
                            buf.extend(c)
                        i = reader.info
                        self.files.append((topic, {"name": i.name, "mime": i.mime_type, "id": i.stream_id,
                                                   "attrs": dict(i.attributes or {}), "from": who}, bytes(buf)))
                    except Exception as e:  # noqa: BLE001
                        print(f"   App 读字节流出错 {topic}: {e!r}", flush=True)
                t = asyncio.ensure_future(rd())
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)
            return h

        def _text_handler(topic):
            def h(reader, who):
                async def rd():
                    try:
                        txt = await reader.read_all()
                        self.texts.append((topic, txt, dict(reader.info.attributes or {})))
                    except Exception as e:  # noqa: BLE001
                        print(f"   App 读文本流出错 {topic}: {e!r}", flush=True)
                t = asyncio.ensure_future(rd())
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)
            return h

        for t in byte_topics:
            self.room.register_byte_stream_handler(t, _bytes_handler(t))
        for t in text_topics:
            self.room.register_text_stream_handler(t, _text_handler(t))
        await self.room.connect(self.cfg["url"], self._token())
        # 等 bot 那张嘴出现在远端参与者里
        for _ in range(100):
            if f"{BOT}-speaker" in self.room.remote_participants:
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("App 一侧看不到 bot 参与者")
        # 真 App 一连上就调 cc.history（CCChatSync），这里照做。
        await self.rpc("cc.history", {"since_seq": 0, "limit": 1})

    @property
    def bot(self) -> str:
        return f"{BOT}-speaker"

    async def send_bytes(self, topic: str, data: bytes, *, name: str, mime: str,
                         attributes: dict | None = None, stream_id: str | None = None):
        w = await self.room.local_participant.stream_bytes(
            name, total_size=len(data), mime_type=mime, attributes=attributes or {},
            stream_id=stream_id, destination_identities=[self.bot], topic=topic)
        for i in range(0, len(data), 60_000):
            await w.write(data[i:i + 60_000])
        await w.aclose()

    async def rpc(self, method: str, payload: dict, timeout: float = 15.0) -> dict:
        r = await self.room.local_participant.perform_rpc(
            destination_identity=self.bot, method=method, payload=json.dumps(payload),
            response_timeout=timeout)
        return json.loads(r)

    async def wait(self, pred, timeout=15.0, what=""):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            got = pred()
            if got:
                return got
            await asyncio.sleep(0.05)
        raise AssertionError(f"等超时: {what}")

    async def close(self):
        if self.room is not None:
            await self.room.disconnect()


# ── 场景 ─────────────────────────────────────────────────────────────────

async def sc_chat(env):
    """lk.chat 文字 → BotCore；另一台设备收到 cca- 同步。"""
    app, app2, core = env["app"], env["app2"], env["core"]
    n0 = len(core.msgs)
    await app.room.local_participant.send_text("e2e 文字消息", topic="lk.chat")
    await app.wait(lambda: len(core.msgs) > n0, what="BotCore 收到文字")
    assert "e2e 文字消息" in core.msgs[-1].content
    await app2.wait(lambda: [t for t in app2.texts if t[2].get("lk.segment_id", "").startswith("cca-")
                             and t[1] == "e2e 文字消息"], what="另一台设备收到同步")


async def sc_voice(env):
    """cc.voice 字节流 → STT（假）→ BotCore；发送方收到 cc.voice.transcript；原件按 clip id 存下。"""
    app, core = env["app"], env["core"]
    n0 = len(core.msgs)
    clip = f"clip{uuid.uuid4().hex[:12]}"
    await app.send_bytes("cc.voice", os.urandom(20_000), name=f"{clip}.m4a", mime="audio/mp4", stream_id=clip)
    await app.wait(lambda: len(core.msgs) > n0, what="BotCore 收到语音转写")
    assert "端到端测试的一句话" in core.msgs[-1].content
    await app.wait(lambda: [p for t, p in app.packets if t == "cc.voice.transcript" and p.get("id") == clip],
                   what="cc.voice.transcript 回执")
    env["clip"] = clip


async def sc_reply_audio(env):
    """livekit_out.publish_reply_audio → App 收到 cc.reply-audio（ALAC m4a）。"""
    app, lo = env["app"], env["lo"]
    pcm = os.path.join(env["tmp"], "r.pcm")
    with open(pcm, "wb") as f:
        f.write(b"\x00\x01" * 48000 * 2)       # 1 秒 48k 立体声 s16
    fid = f"e2e{uuid.uuid4().hex[:8]}"
    lo.publish_reply_audio(fid, pcm)
    got = await app.wait(lambda: [f for f in app.files if f[0] == "cc.reply-audio" and f[1]["attrs"].get("fid") == fid],
                         timeout=30, what="cc.reply-audio")
    assert got[0][2][4:8] == b"ftyp", "不是 m4a"


async def sc_audio(env):
    """cc.audio RPC 回执 ＋ 字节流取回刚才那段语音原件。"""
    app = env["app"]
    clip = env.get("clip")
    assert clip, "先跑 voice"
    r = await app.rpc("cc.audio", {"kind": "voice", "ref": clip})
    assert r.get("ok") and r.get("bytes") == 20_000, r
    await app.wait(lambda: [f for f in app.files if f[0] == "cc.audio" and f[1]["attrs"].get("ref") == clip],
                   what="cc.audio 字节流")
    r = await app.rpc("cc.audio", {"kind": "voice", "ref": "nosuchclip"})
    assert r == {"ok": False, "kind": "voice", "ref": "nosuchclip", "error": "expired"}, r


async def sc_history(env):
    """cc.history 补拉（内存影子）。"""
    r = await env["app"].rpc("cc.history", {"since_seq": 0, "limit": 50})
    assert r.get("ok") and isinstance(r.get("lines"), list), r


async def sc_track(env):
    """bot 的常驻音轨：喂 1 秒 440 Hz，App 订阅到并收到有能量的帧（单 PC 默认值改变后也要出声）。"""
    import math
    import struct
    from livekit import rtc
    app, lo = env["app"], env["lo"]
    pub = await app.wait(lambda: [p for p in app.room.remote_participants[app.bot].track_publications.values()
                                  if p.kind == rtc.TrackKind.KIND_AUDIO], what="bot 音轨发布")
    pub[0].set_subscribed(True)
    trk = await app.wait(lambda: pub[0].track, what="订阅到 bot 音轨")
    energy = []

    async def listen():
        async for ev in rtc.AudioStream(trk, sample_rate=48000, num_channels=1):
            d = ev.frame.data
            energy.append(max(abs(x) for x in d) if len(d) else 0)
    task = asyncio.ensure_future(listen())
    tone = b"".join(struct.pack("<hh", v, v) for v in
                    (int(8000 * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(48000)))
    lo.write_threadsafe(tone)
    try:
        await app.wait(lambda: sum(1 for e in energy if e > 2000) >= 20, timeout=15, what="收到有声音的帧")
    finally:
        task.cancel()


SCENARIOS = {"chat": sc_chat, "voice": sc_voice, "reply_audio": sc_reply_audio,
             "audio": sc_audio, "history": sc_history, "track": sc_track}


async def leak_check(env, n: int):
    """连收 n 段 50 MB（走 cc.voice：读完再丢），看 bot 进程 RSS 涨不涨。"""
    import psutil
    p = psutil.Process()
    app = env["app"]
    blob = os.urandom(50_000_000)
    rss = [p.memory_info().rss // 2**20]
    for i in range(n):
        n0 = len(env["core"].notices)
        t0 = time.monotonic()
        await app.send_bytes("cc.voice", blob, name="big.m4a", mime="audio/mp4")
        await app.wait(lambda: len(env["core"].notices) > n0, timeout=120, what="超限提示")
        rss.append(p.memory_info().rss // 2**20)
        print(f"  leak #{i + 1}: 50 MB 用时 {time.monotonic() - t0:.1f}s，RSS {rss[-1]} MB", flush=True)
    return rss


async def main_async(args) -> int:
    from livekit import rtc
    print(f"livekit rtc {rtc.__version__} ({rtc.__file__})", flush=True)
    room = f"{ROOM_PREFIX}{time.strftime('%Y%m%d-%H%M%S')}"
    assert room.startswith(ROOM_PREFIX)
    tmp = tempfile.mkdtemp(prefix="cc-app-e2e-")
    core, ch, lo, cfg = setup_bot(room, tmp)
    env = {"core": core, "ch": ch, "lo": lo, "tmp": tmp, "cfg": cfg}
    env["app"], env["app2"] = App(cfg), App(cfg)
    await env["app"].connect()
    await env["app2"].connect()
    # bot 那一侧要等一会儿（实测约 1 秒）才在 remote_participants 里看到新进来的人；
    # 没看到之前「发给其他设备」「发给所有 App」那几样会找不到收件人。
    for _ in range(100):
        seen = set(lo._room.remote_participants)
        if {env["app"].identity, env["app2"].identity} <= seen:
            break
        await asyncio.sleep(0.1)
    print(f"房间 {room} 已就绪（bot + 两台 App）", flush=True)
    names = args.scenarios or list(SCENARIOS)
    fails = 0
    for name in names:
        t0 = time.monotonic()
        try:
            await SCENARIOS[name](env)
            print(f"✅ {name}  ({time.monotonic() - t0:.1f}s)", flush=True)
        except Exception as e:  # noqa: BLE001
            fails += 1
            print(f"❌ {name}: {type(e).__name__}: {e}", flush=True)
            if args.verbose:
                for a in ("app", "app2"):
                    print(f"   {a}.texts={env[a].texts[-5:]}\n   {a}.packets={env[a].packets[-5:]}")
    if args.leak:
        rss = await leak_check(env, args.leak)
        print(f"RSS 序列 (MB): {rss}", flush=True)
    await env["app"].close()
    await env["app2"].close()
    lo.stop()
    print(f"{'全部通过' if not fails else f'{fails} 个失败'}（临时目录 {tmp}）", flush=True)
    return 1 if fails else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("scenarios", nargs="*", help="场景名，缺省全跑: " + " ".join(SCENARIOS))
    ap.add_argument("-v", "--verbose", action="store_true", help="失败时打印 App 收到的东西")
    ap.add_argument("--leak", type=int, default=0, help="另外连收 N 段 50 MB，打印 RSS")
    args = ap.parse_args()
    bad = [s for s in args.scenarios if s not in SCENARIOS]
    if bad:
        ap.error(f"不认识的场景: {bad}")
    import logging
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
