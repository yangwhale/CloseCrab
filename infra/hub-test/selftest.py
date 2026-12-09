#!/usr/bin/env python3
"""cc-hub-test 自检：token 接口鉴权 + 真实进房间收发音频（看 ICE 是否走 UDP）。

在 cc-tw 上跑：``python3 infra/hub-test/selftest.py``（从 CloseCrab 仓库根目录）。
凭据从 Firestore ``config/hub_test`` 读，不打印。全过退出码 0。
"""

import asyncio
import hashlib
import hmac
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import warnings

warnings.filterwarnings("ignore")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from google.cloud import firestore  # noqa: E402
from livekit import rtc  # noqa: E402

from closecrab.constants import FIRESTORE_DATABASE, FIRESTORE_PROJECT  # noqa: E402

C = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE) \
    .collection("config").document("hub_test").get().to_dict()
ROOM = C["allowed_rooms"][0]
FAIL = []


def call(method, path, scope, secret, ts=None, headers=True):
    ts = str(int(time.time()) if ts is None else ts)
    h = {"Content-Type": "application/json"}
    if headers:
        h["X-CC-Ts"] = ts
        h["X-CC-Sig"] = hmac.new(secret.encode(), f"{scope}:{ts}".encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(C["base_url"] + path, data=b"{}" if method == "POST" else None,
                                 headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def expect(name, got, want):
    ok = got[0] == want
    print(f"[{'OK' if ok else 'FAIL'}] {name}: {got[0]} {got[1][:80] if not ok or got[0] != 200 else ''}")
    if not ok:
        FAIL.append(name)
    return got


def auth_checks():
    s = C["native_secret"]
    expect("错密码 → 403", call("POST", f"/api/token?room={ROOM}", ROOM, "wrong-password-xxxxxxxx"), 403)
    expect("无签名 → 401", call("POST", f"/api/token?room={ROOM}", ROOM, s, headers=False), 401)
    expect("过期时间戳 → 401", call("POST", f"/api/token?room={ROOM}", ROOM, s, ts=int(time.time()) - 1000), 401)
    expect("非白名单房间 → 400", call("POST", "/api/token?room=jarvis", "jarvis", s), 400)
    expect("rooms 错密码 → 403", call("GET", "/api/rooms", "rooms", "wrong-password-xxxxxxxx"), 403)
    expect("rooms 对密码 → 200", call("GET", "/api/rooms", "rooms", s), 200)
    _, body = expect("token 对密码 → 200", call("POST", f"/api/token?room={ROOM}", ROOM, s), 200)
    return json.loads(body)


async def media_check():
    a, b = auth_checks(), json.loads(call("POST", f"/api/token?room={ROOM}", ROOM, C["native_secret"])[1])
    pub, sub = rtc.Room(), rtc.Room()
    got, n = asyncio.Event(), [0]

    @sub.on("track_subscribed")
    def _on(track, *_):
        async def read():
            async for ev in rtc.AudioStream(track):
                if any(ev.frame.data[:50]):
                    n[0] += 1
                if n[0] >= 50:
                    got.set()
                    break
        asyncio.ensure_future(read())

    await sub.connect(b["serverUrl"], b["participantToken"])
    await pub.connect(a["serverUrl"], a["participantToken"])
    print(f"[OK] 两端信令连上 {a['serverUrl']}")
    src = rtc.AudioSource(48000, 1)
    await pub.local_participant.publish_track(
        rtc.LocalAudioTrack.create_audio_track("tone", src),
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))

    async def feed():
        i = 0
        while not got.is_set():
            f = rtc.AudioFrame.create(48000, 1, 480)
            for k in range(480):
                f.data[k] = int(8000 * math.sin(2 * math.pi * 440 * (i * 480 + k) / 48000))
            await src.capture_frame(f)
            i += 1
    feeder = asyncio.ensure_future(feed())
    try:
        await asyncio.wait_for(got.wait(), 30)
        print(f"[OK] 订阅端收到 {n[0]} 帧非零音频")
    except asyncio.TimeoutError:
        print("[FAIL] 30 秒内没收到音频")
        FAIL.append("media")
    feeder.cancel()
    stats = await pub.get_rtc_stats()
    remotes = {(s.remote_candidate.candidate.address, s.remote_candidate.candidate.protocol)
               for s in stats.publisher_stats if s.WhichOneof("stats") == "remote_candidate"
               and s.remote_candidate.candidate.address}
    print(f"[{'OK' if any(p == 'udp' for _, p in remotes) else 'FAIL'}] SFU 媒体候选: {sorted(remotes)}")
    await pub.disconnect()
    await sub.disconnect()


asyncio.run(media_check())
print("全部通过" if not FAIL else f"失败: {FAIL}")
sys.exit(1 if FAIL else 0)
