#!/usr/bin/env python3
"""CloseCrab Hub 测试环境的最小 token 服务。

和主线前端（infra/livekit/frontend 的 /api/token、/api/rooms + lib/native-auth.ts）
的 **native 入口协议逐字节兼容**，所以 iOS / Mac App 只换「服务器地址」和「共享密钥」
就能连，App 代码不用改：

- ``POST /api/token?room=<房间>``，body 随意（App 发 ``{}``）
  → ``{"serverUrl","roomName","participantName","participantToken"}``（小驼峰）
- ``GET /api/rooms`` → ``{"rooms":[{"name","online","ready","participants"}],"at"}``
- ``/api/avatar/persona/...`` → 404（App 把 404 当「没设过形象图」，是正常状态）
- 路径可以带 ``/native`` 前缀，方便沿用主线那种根地址写法

鉴权 = 主线 native 入口那套：``X-CC-Ts`` + ``X-CC-Sig``，
``sig = hex(HMAC-SHA256(CC_NATIVE_SECRET, "<scope>:<ts>"))``，
scope 对 token 是房间名、对 rooms 是字面量 ``rooms``；时间戳只收 ±300 秒。
**本服务没有「浏览器免签」分支** —— 它直接对公网，每个请求都验签。

只用标准库：机器上不装 node / pip 依赖，少一个会坏的东西。
配置全部从环境变量来（systemd 的 EnvironmentFile，0600，不进 git）。
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("closecrab.hub_test.token")

API_KEY = os.environ["LIVEKIT_API_KEY"]
API_SECRET = os.environ["LIVEKIT_API_SECRET"]
NATIVE_SECRET = os.environ["CC_NATIVE_SECRET"]
LIVEKIT_URL = os.environ["LIVEKIT_URL"]  # 回给客户端的 wss 信令地址
ADMIN_URL = os.environ.get("LIVEKIT_ADMIN_URL", "http://127.0.0.1:7880")
ALLOWED_ROOMS = [r.strip() for r in os.environ["ALLOWED_ROOMS"].split(",") if r.strip()]
LISTEN = os.environ.get("LISTEN", "127.0.0.1:8090")
SKEW_SECONDS = 300
TOKEN_TTL = 15 * 60

if len(NATIVE_SECRET) < 16:
    raise SystemExit("CC_NATIVE_SECRET 太短（<16 字符），拒绝启动")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def mint_jwt(identity: str, video: dict, name: str = "", ttl: int = TOKEN_TTL) -> str:
    now = int(time.time())
    claims = {"iss": API_KEY, "sub": identity, "nbf": now - 5, "exp": now + ttl, "video": video}
    if name:
        claims["name"] = name
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(API_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def check_sig(headers, scope: str):
    """返回 None 表示通过，否则 (status, message)。文案与主线一致，App 会原样显示。"""
    ts, sig = headers.get("X-CC-Ts"), headers.get("X-CC-Sig")
    if not ts or not sig:
        return 401, "缺少 X-CC-Ts / X-CC-Sig"
    try:
        ts_num = int(ts)
    except ValueError:
        return 401, "X-CC-Ts 不是数字"
    if abs(time.time() - ts_num) > SKEW_SECONDS:
        return 401, "时间戳超出 ±300 秒，检查设备时钟"
    expected = hmac.new(NATIVE_SECRET.encode(), f"{scope}:{ts}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.lower(), expected):
        return 403, "签名不匹配"
    return None


def twirp(method: str, payload: dict, video: dict) -> dict:
    token = mint_jwt("hub-test-token-server", video, ttl=60)
    req = urllib.request.Request(
        f"{ADMIN_URL}/twirp/livekit.RoomService/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.loads(resp.read() or b"{}")


def room_status():
    """名单是静态的；在线状态查不到 SFU 就降级成 null，不让整个列表挂掉。"""
    try:
        rooms = twirp("ListRooms", {"names": ALLOWED_ROOMS}, {"roomList": True}).get("rooms", [])
        live = {}
        for r in rooms:
            ps = twirp("ListParticipants", {"room": r["name"]},
                       {"roomAdmin": True, "room": r["name"]}).get("participants", [])
            agents = sum(1 for p in ps if p.get("identity", "").startswith("agent-"))
            live[r["name"]] = {"participants": len(ps) - agents, "agents": agents}
        return live
    except Exception as e:  # noqa: BLE001 — 降级是设计行为，记日志
        log.warning("列房间失败，降级成只回名单：%s", e)
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "cc-hub-test-token/1"

    def log_message(self, fmt, *args):
        log.info("%s %s", self.headers.get("X-Forwarded-For", self.client_address[0]), fmt % args)

    def _send(self, status: int, body, ctype="application/json; charset=utf-8"):
        data = json.dumps(body, ensure_ascii=False).encode() if not isinstance(body, (bytes, str)) \
            else (body.encode() if isinstance(body, str) else body)
        if isinstance(body, str):
            ctype = "text/plain; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self):
        parts = urlsplit(self.path)
        path = parts.path
        if path.startswith("/native/"):
            path = path[len("/native"):]
        return path, parse_qs(parts.query)

    def _drain(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(min(n, 1 << 20))

    def do_GET(self):
        path, _ = self._route()
        if path == "/healthz":
            return self._send(200, "ok")
        if path == "/api/rooms":
            err = check_sig(self.headers, "rooms")
            if err:
                return self._send(err[0], err[1])
            live = room_status()
            rooms = []
            for name in ALLOWED_ROOMS:
                info = live.get(name) if live is not None else None
                rooms.append({
                    "name": name,
                    "online": None if live is None else info is not None,
                    "ready": None if live is None else bool(info and info["agents"] > 0),
                    "participants": info["participants"] if info else None,
                })
            return self._send(200, {"rooms": rooms, "at": int(time.time() * 1000)})
        if path.startswith("/api/avatar/persona/"):
            return self._send(404, "no persona in hub-test")
        return self._send(404, "not found")

    def do_PUT(self):
        self._drain()
        path, _ = self._route()
        if path.startswith("/api/avatar/persona/"):
            return self._send(404, "no persona in hub-test")
        return self._send(404, "not found")

    def do_POST(self):
        self._drain()
        path, q = self._route()
        if path != "/api/token":
            return self._send(404, "not found")
        room = (q.get("room") or [""])[0]
        if not room:
            return self._send(400, "native 入口必须带 ?room=")
        if room not in ALLOWED_ROOMS:
            return self._send(400, f"room not allowed: {room}")
        err = check_sig(self.headers, room)
        if err:
            return self._send(err[0], err[1])
        identity = f"voice_assistant_user_{uuid.uuid4()}"
        token = mint_jwt(identity, {
            "room": room, "roomJoin": True, "canPublish": True, "canPublishData": True,
            "canSubscribe": True, "canUpdateOwnMetadata": True,
        }, name="user")
        return self._send(200, {
            "serverUrl": LIVEKIT_URL, "roomName": room,
            "participantName": "user", "participantToken": token,
        })


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    host, port = LISTEN.rsplit(":", 1)
    log.info("listening on %s, rooms=%s, serverUrl=%s", LISTEN, ALLOWED_ROOMS, LIVEKIT_URL)
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
