#!/usr/bin/env python3
"""本地一键版的端到端探针：照 App 的做法走一遍「发现 → 取票 → 进房间 →（可选）说一句」。

    python3 scripts/local-stack-probe.py                       # 发现 + 房间列表 + 取票 + 进房看谁在
    python3 scripts/local-stack-probe.py --say "只回复 OK"      # 再发一句文字，等 bot 回话（最多 --wait 秒）

步骤（每步打印 ✅ / ❌，有 ❌ 退出码 1）：

  1. `GET /api/local/info`（不鉴权）拿名字、房间、信令地址、密钥文件位置
  2. 读密钥文件（`~/.closecrab-local/<名字>/native_secret`，0600）
  3. `GET /api/rooms`，`X-CC-Ts` / `X-CC-Sig` = HMAC-SHA256(密钥, "rooms:<ts>")
  4. `POST /api/token?room=<房间>`，签名 scope 是房间名，body `{}`
  5. 用拿到的票进房间，列参与者（bot 在房间里时能看到 `<房间>-speaker`）
  6. `--say`：往 `lk.chat` 发一段文字（同 App 的 `session.send(text:)`），收 `lk.transcription` 上 bot 的回话

只用回环地址，不碰 Firestore。依赖 `livekit`（rtc）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request

FAILS = 0


def ok(msg: str) -> None:
    print(f"✅ {msg}", flush=True)


def bad(msg: str) -> None:
    global FAILS
    FAILS += 1
    print(f"❌ {msg}", flush=True)


def signed(secret: str, scope: str) -> dict:
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), f"{scope}:{ts}".encode(), hashlib.sha256).hexdigest()
    return {"X-CC-Ts": ts, "X-CC-Sig": sig}


def http(method: str, url: str, headers: dict | None = None, body: bytes | None = None):
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


async def join(ws_url: str, token: str, room_name: str, say: str, wait: float) -> None:
    from livekit import rtc
    room = rtc.Room()
    got: list[str] = []
    done = asyncio.Event()

    async def _read(reader, topic):
        try:
            text = await reader.read_all()
        except Exception as e:  # noqa: BLE001
            text = f"<读失败 {e}>"
        got.append(f"[{topic}] {text}")
        attrs = getattr(reader.info, "attributes", {}) or {}
        if topic == "lk.transcription" and text.strip() and attrs.get("lk.transcription_final") == "true":
            done.set()

    for topic in ("lk.transcription", "lk.chat"):
        room.register_text_stream_handler(
            topic, lambda reader, who, t=topic: asyncio.ensure_future(_read(reader, t)))

    await room.connect(ws_url, token)
    ok(f"进房间 {room.name}（我是 {room.local_participant.identity}）")
    await asyncio.sleep(1.0)
    ids = sorted(p.identity for p in room.remote_participants.values())
    speaker = f"{room_name}-speaker"
    if speaker in ids:
        ok(f"房间里有 bot：{ids}")
    else:
        print(f"⚠️  房间里没看到 {speaker}（bot 没起来？）：{ids}")
    if say:
        await room.local_participant.send_text(say, topic="lk.chat")
        ok(f"发了一句：{say}")
        try:
            await asyncio.wait_for(done.wait(), timeout=wait)
            ok("收到 bot 回话：")
        except asyncio.TimeoutError:
            bad(f"{wait:.0f}s 内没收到 bot 的最终回话")
        for line in got:
            print(f"     {line[:300]}")
    await room.disconnect()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get("LOCAL_STACK_TOKEN_URL", "http://127.0.0.1:17880"))
    ap.add_argument("--say", default="")
    ap.add_argument("--wait", type=float, default=180)
    args = ap.parse_args()

    st, body = http("GET", f"{args.base}/api/local/info")
    if st != 200:
        bad(f"发现接口 {st}：{body[:200]}")
        return 1
    info = json.loads(body)
    ok(f"发现接口：name={info['name']} room={info['room']} wsUrl={info['wsUrl']} "
       f"registered={info.get('registered')} online={info.get('online')} ready={info.get('ready')}")

    path = os.path.expanduser(info["secretFile"])
    try:
        mode = os.stat(path).st_mode & 0o777
        secret = open(path).read().strip()
        (ok if mode == 0o600 else bad)(f"密钥文件 {info['secretFile']}（权限 {oct(mode)}）")
    except OSError as e:
        bad(f"读不到密钥文件 {path}：{e}")
        return 1

    st, body = http("GET", f"{args.base}/api/rooms", signed(secret, "rooms"))
    if st == 200:
        ok(f"/api/rooms：{body[:300]}")
    else:
        bad(f"/api/rooms {st}：{body[:200]}")
    st2, _ = http("GET", f"{args.base}/api/rooms", signed("wrong-secret", "rooms"))
    (ok if st2 == 403 else bad)(f"错误密钥被拒（{st2}）")

    room = info["room"]
    from urllib.parse import quote
    st, body = http("POST", f"{args.base}/api/token?room={quote(room)}",
                    {**signed(secret, room), "Content-Type": "application/json"}, b"{}")
    if st != 200:
        bad(f"/api/token {st}：{body[:200]}")
        return 1
    tok = json.loads(body)
    ok(f"/api/token：serverUrl={tok['serverUrl']} roomName={tok['roomName']}")

    asyncio.run(join(tok["serverUrl"], tok["participantToken"], room, args.say, args.wait))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
