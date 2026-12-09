#!/usr/bin/env python3
"""CloseCrab App（iOS / Mac）native 入口的签票服务，跑在 SFU 所在的 hk-jmp 上。

取代 cc-tw 上 Next.js 前端（infra/livekit/frontend）里给 App 用的三条路由，
**逐项照抄它的行为**，App 代码不用改：

- ``POST /api/token?room=<房间>``  ← app/api/token/route.ts
- ``GET  /api/rooms``              ← app/api/rooms/route.ts
- ``/api/avatar/persona/...``      → 404（数字人已归档；App 里调用它的
  ``CCPersona`` 没有任何调用方，而且它本身把 404 当「没设过形象图」）

验签 = lib/native-auth.ts：``X-CC-Ts`` + ``X-CC-Sig``，
``sig = hex(HMAC-SHA256(CC_NATIVE_SECRET, "<scope>:<ts>"))``，
scope 对 token 是房间名、对 rooms 是字面量 ``rooms``，时间戳只收 ±300 秒。

## 跟 Next.js 唯一的有意差别：没有「浏览器免签」分支

Next.js 看到没有 ``X-CC-Entry: native`` 就当成 IAP 那条路、直接放行。
这里没有 IAP 那条路 —— 只有 hk-jmp 的 Caddy 在 ``/native/api/*`` 上打
``X-CC-Entry: native`` 后转过来。所以不带这个头的请求**一律拒绝（403）**，
而不是放行：本服务只听 127.0.0.1，但「哪天有人把它换到别的入口后面」
不该让它变成一个免签发 token 的接口。

## 实现约束

只用标准库（hk-jmp 是 Debian 系统 Python，不往里 pip 装东西）。
JWT 是 HS256 自己签，claims 的形状逐字段对齐 livekit-server-sdk（Node）
签出来的那份：header 只有 ``alg``、``nbf`` 为 0、带一份全缺省值的 ``roomConfig``。
配置全部来自环境变量（systemd EnvironmentFile，root 0600，不进 git）。
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

log = logging.getLogger("closecrab.native_token")

API_KEY = os.environ["LIVEKIT_API_KEY"]
API_SECRET = os.environ["LIVEKIT_API_SECRET"]
# 没配就让 native 入口整条 503，**不要**退化成放行（同 native-auth.ts）。
NATIVE_SECRET = os.environ.get("CC_NATIVE_SECRET", "")
# 回给 App 的信令地址：wss://live.higcp.com/native/lk（不在 IAP 后面那条）。
LIVEKIT_NATIVE_URL = os.environ.get("LIVEKIT_NATIVE_URL", "")
ADMIN_URL = os.environ.get("LIVEKIT_ADMIN_URL", "http://127.0.0.1:7880")
ALLOWED_ROOMS_RAW = os.environ.get("ALLOWED_ROOMS", "")
LISTEN = os.environ.get("LISTEN", "127.0.0.1:3001")

SKEW_SECONDS = 300
TOKEN_TTL = 15 * 60
MAX_BODY = 1 << 20

# livekit-server-sdk 在 body 没给 room_config 时塞进 JWT 的就是这一份
# （`new RoomConfiguration()` 的 toJson，含缺省值）。照抄，不省略 ——
# 现在线上跑的就是带它的 token，别引入一个没验证过的差别。
_ROOM_CONFIG_DEFAULT = {
    "name": "",
    "emptyTimeout": 0,
    "departureTimeout": 0,
    "maxParticipants": 0,
    "minPlayoutDelay": 0,
    "maxPlayoutDelay": 0,
    "syncStreams": False,
    "agents": [],
    "metadata": "",
}
# protobuf JSON 两种写法都认（fromJson 的行为）
_ROOM_CONFIG_ALIASES = {
    "empty_timeout": "emptyTimeout",
    "departure_timeout": "departureTimeout",
    "max_participants": "maxParticipants",
    "min_playout_delay": "minPlayoutDelay",
    "max_playout_delay": "maxPlayoutDelay",
    "sync_streams": "syncStreams",
}


# ── 房间名单：从 Firestore 里「打开了 LiveKit 的 bot」自动推出来，每分钟刷新 ──────
#
# Chris 12-09 16:5x：房间名 = bot 名。名单不再单独维护（原来的 config/livekit.allowed_rooms
# 要手改、还要重跑 install.sh 才生效）：bots/<名字>.channels.livekit.enabled == true 的就算进名单。
# 新 bot 打开 LiveKit，最多一分钟后 App 里就出现；关掉就消失。
#
# 读 Firestore 走 REST + 元数据服务器的令牌（hk-jmp 默认服务账号，cloud-platform scope），
# 只用标准库。读失败就**沿用上一次成功的名单**；一次都没成功过就用 env 里的 ALLOWED_ROOMS 兜底
# —— 名单还管着「票只能进这几个房间」，宁可旧、不可空。
FIRESTORE_PROJECT = os.environ.get("FIRESTORE_PROJECT", "chris-pgp-host")
FIRESTORE_DATABASE = os.environ.get("FIRESTORE_DATABASE", "closecrab")
ROOMS_REFRESH_SECONDS = 60
_META = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_rooms_lock = threading.Lock()
_rooms_cache: list | None = None


def _fetch_livekit_bots() -> list:
    req = urllib.request.Request(_META, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=5) as r:
        token = json.load(r)["access_token"]
    url = (f"https://firestore.googleapis.com/v1/projects/{FIRESTORE_PROJECT}/databases/"
           f"{FIRESTORE_DATABASE}/documents/bots?mask.fieldPaths=channels.livekit.enabled&pageSize=300")
    names = []
    while url:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        for doc in d.get("documents", []):
            f = doc.get("fields", {})
            for key in ("channels", "livekit"):
                f = f.get(key, {}).get("mapValue", {}).get("fields", {})
            if f.get("enabled", {}).get("booleanValue") is True:
                names.append(doc["name"].rsplit("/", 1)[-1])
        nxt = d.get("nextPageToken")
        url = (url.split("&pageToken=")[0] + f"&pageToken={nxt}") if nxt else None
    return sorted(names)


def _refresh_rooms_once() -> None:
    global _rooms_cache
    try:
        names = _fetch_livekit_bots()
    except Exception as e:                       # noqa: BLE001
        log.warning("从 Firestore 刷新房间名单失败，沿用旧名单：%s", e)
        return
    with _rooms_lock:
        if names != _rooms_cache:
            log.info("房间名单：%s", ",".join(names) or "（空）")
        _rooms_cache = names


_last_forced = 0.0
FORCED_REFRESH_MIN_GAP = 10.0


def _refresh_rooms_now() -> bool:
    """名单里查不到某个房间时当场刷新一次。最多每 10 秒一次（这个入口对公网开放，防被刷）。返回是否真刷了。"""
    global _last_forced
    now = time.monotonic()
    with _rooms_lock:
        if now - _last_forced < FORCED_REFRESH_MIN_GAP:
            return False
        _last_forced = now
    _refresh_rooms_once()
    return True


# ── 按需派发语音助手（Chris 12-09 17:10：点了「语音通话」才拨通）─────────────────
#
# App 点「语音通话」= 打开麦克风。Swift SDK 第二次起开麦只是 unmute、不重新发布轨，
# SFU 的 webhook 收不到，所以这里每秒轮询：某个房间里有 App 参与者
# （voice_assistant_user_*）的麦克风轨处于未静音、而房间里没有 agent → CreateDispatch。
# agent 那边进房即起会话，没人开麦 N 秒自己退出（livekit-gemini-agent）。
AGENT_NAME = os.environ.get("AGENT_NAME", "gemini-live")
DISPATCH_POLL_SECONDS = 1.0
DISPATCH_COOLDOWN_SECONDS = 20.0     # 派出去以后 agent 进房要几秒，别重复派
_last_dispatch: dict = {}


def _mic_on(p: dict) -> bool:
    if not p.get("identity", "").startswith("voice_assistant_user_"):
        return False
    for t in p.get("tracks", []) or []:
        if t.get("source") == "MICROPHONE" and not t.get("muted", False):
            return True
    return False


def _dispatch_once() -> None:
    for name in allowed_rooms():
        try:
            ps = _twirp("ListParticipants", {"room": name},
                        {"roomAdmin": True, "room": name}).get("participants", [])
        except Exception:                        # noqa: BLE001 —— 房间不在 / SFU 抖动，下一秒再看
            continue
        # 只认 agent-* 身份：bot 本体 <房间>-speaker 的 kind 也报 AGENT（12-09 实测），不能拿 kind 判断。
        if any(p.get("identity", "").startswith("agent-") for p in ps):
            continue
        who = next((p["identity"] for p in ps if _mic_on(p)), None)
        if not who:
            continue
        now = time.monotonic()
        if now - _last_dispatch.get(name, 0) < DISPATCH_COOLDOWN_SECONDS:
            continue
        _last_dispatch[name] = now
        try:
            _twirp("CreateDispatch", {"room": name, "agent_name": AGENT_NAME},
                   {"roomAdmin": True, "room": name}, service="AgentDispatchService")
            log.info("派语音助手进房：room=%s（%s 开了麦）", name, who)
        except Exception as e:                   # noqa: BLE001
            log.warning("派语音助手失败 room=%s：%s", name, e)


def _dispatcher() -> None:
    while True:
        time.sleep(DISPATCH_POLL_SECONDS)
        try:
            _dispatch_once()
        except Exception:                        # noqa: BLE001
            log.exception("派发轮询出错")


def _rooms_refresher() -> None:
    while True:
        time.sleep(ROOMS_REFRESH_SECONDS)
        _refresh_rooms_once()


def allowed_rooms():
    with _rooms_lock:
        if _rooms_cache is not None:
            return list(_rooms_cache)
    return [s.strip() for s in ALLOWED_ROOMS_RAW.split(",") if s.strip()]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_jwt(claims: dict) -> str:
    head = _b64(json.dumps({"alg": "HS256"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":"), ensure_ascii=False).encode())
    sig = hmac.new(API_SECRET.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def room_config_from_body(body) -> dict:
    """body.room_config → JWT 里的 roomConfig。App 发的是 ``{}``，走缺省那份。

    未知字段忽略（``ignoreUnknownFields: true``）。
    """
    cfg = dict(_ROOM_CONFIG_DEFAULT)
    rc = body.get("room_config") if isinstance(body, dict) else None
    if not isinstance(rc, dict):
        return cfg
    for k, v in rc.items():
        k = _ROOM_CONFIG_ALIASES.get(k, k)
        if k == "agents" and isinstance(v, list):
            cfg["agents"] = [
                {
                    "agentName": a.get("agentName", a.get("agent_name", "")),
                    "metadata": a.get("metadata", ""),
                }
                for a in v
                if isinstance(a, dict)
            ]
        elif k in cfg and k != "agents":
            cfg[k] = v
    return cfg


def participant_token(identity: str, name: str, room: str, room_config: dict) -> str:
    # 字段顺序照 livekit-server-sdk 的输出排，方便肉眼逐项比对。
    return sign_jwt({
        "name": name,
        "video": {
            "room": room,
            "roomJoin": True,
            "canPublish": True,
            "canPublishData": True,
            "canSubscribe": True,
            # 客户端要往自己身上写 participant attributes，没有这条 SFU 会静默拒
            # （见 app/api/token/route.ts 里 2026-09-18 那段注释）。
            "canUpdateOwnMetadata": True,
        },
        "roomConfig": room_config,
        "iss": API_KEY,
        "exp": int(time.time()) + TOKEN_TTL,
        "nbf": 0,
        "sub": identity,
    })


def check_native_auth(headers, scope: str):
    """None = 通过；否则 (status, message)。文案与 native-auth.ts 一致，App 会原样显示。"""
    if headers.get("X-CC-Entry") != "native":
        return 403, "只接受 native 入口（X-CC-Entry: native）"
    if not NATIVE_SECRET:
        return 503, "CC_NATIVE_SECRET 未配置，native 入口关闭"
    ts, sig = headers.get("X-CC-Ts"), headers.get("X-CC-Sig")
    if not ts or not sig:
        return 401, "缺少 X-CC-Ts / X-CC-Sig"
    try:
        ts_num = float(ts)
    except ValueError:
        ts_num = math.nan
    if not math.isfinite(ts_num):
        return 401, "X-CC-Ts 不是数字"
    if abs(time.time() - ts_num) > SKEW_SECONDS:
        return 401, "时间戳超出 ±300 秒，检查设备时钟"
    expected = hmac.new(NATIVE_SECRET.encode(), f"{scope}:{ts}".encode(), hashlib.sha256).hexdigest()
    # 大小写敏感，跟 timingSafeEqual 一样（App 发的是小写十六进制）。
    if len(sig) != len(expected) or not hmac.compare_digest(sig.encode(), expected.encode()):
        return 403, "签名不匹配"
    return None


def _twirp(method: str, payload: dict, video: dict, service: str = "RoomService") -> dict:
    now = int(time.time())
    token = sign_jwt({"video": video, "iss": API_KEY, "exp": now + 600, "nbf": 0, "sub": ""})
    req = urllib.request.Request(
        f"{ADMIN_URL}/twirp/livekit.{service}/{method}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        return json.loads(resp.read() or b"{}")


def live_rooms(allowed):
    """{房间: {participants, agents}}；SFU 查不通返回 None，降级成只回名单。"""
    try:
        rooms = _twirp("ListRooms", {"names": allowed}, {"roomList": True}).get("rooms", [])
        live = {}
        for r in rooms:
            name = r["name"]
            ps = _twirp("ListParticipants", {"room": name},
                        {"roomAdmin": True, "room": name}).get("participants", [])
            agents = sum(1 for p in ps if p.get("identity", "").startswith("agent-"))
            speaker = any(p.get("identity") == f"{name}-speaker" for p in ps)
            # 12-09 起语音助手不再常驻（点「语音通话」才派进来），App 房间页的「在岗」
            # 改成看 bot 本体（<房间>-speaker）在不在，不再看 agent。
            live[name] = {"participants": len(ps) - agents, "agents": agents, "speaker": speaker}
        return live
    except Exception as e:  # noqa: BLE001 — 降级是设计行为，记日志
        log.warning("列房间失败，降级成只回名单：%s", e)
        return None


class Handler(BaseHTTPRequestHandler):
    server_version = "cc-native-token/1"
    sys_version = ""

    def log_message(self, fmt, *args):
        log.info("%s %s", self.headers.get("X-Forwarded-For", self.client_address[0]), fmt % args)

    def _send(self, status: int, body=None, json_body=None, extra=None):
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False, separators=(",", ":")).encode()
            ctype = "application/json"
        else:
            data = (body or "").encode()
            ctype = "text/plain; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _route(self):
        parts = urlsplit(self.path)
        path = parts.path
        # Caddy 会剥掉 /native；直连调试时带着也认。
        if path.startswith("/native/"):
            path = path[len("/native"):]
        return path, parse_qs(parts.query, keep_blank_values=True)

    def _read_body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(min(n, MAX_BODY)) if n > 0 else b""

    def _dispatch(self):
        path, q = self._route()
        method = self.command
        if path == "/healthz" and method in ("GET", "HEAD"):
            return self._send(200, "ok")
        if path == "/api/token":
            body = self._read_body()
            if method != "POST":
                return self._send(405)
            return self._token(q, body)
        if path == "/api/rooms":
            self._read_body()
            if method not in ("GET", "HEAD"):
                return self._send(405)
            return self._rooms()
        if path.startswith("/api/avatar/"):
            self._read_body()
            return self._send(404, "数字人已归档，形象图接口下线")
        self._read_body()
        return self._send(404, "not found")

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _dispatch

    # ── /api/token ────────────────────────────────────────────────
    def _token(self, q, raw: bytes):
        # 顺序照 route.ts：先解 body（App 发 {}；空 body 在 Next.js 那边是 500）
        try:
            body = json.loads(raw.decode() if raw else "")
        except (ValueError, UnicodeDecodeError) as e:
            log.error("token body 解析失败：%s", e)
            return self._send(500, "Unexpected end of JSON input" if not raw else f"invalid JSON body: {e}")
        room_config = room_config_from_body(body)

        room = (q.get("room") or [""])[0]
        if room:
            allowed = allowed_rooms()
            if not allowed:
                return self._send(500, "ALLOWED_ROOMS is not defined but ?room= was requested")
            if room not in allowed and _refresh_rooms_now():
                # 名单里没有：可能是刚在 Firestore 打开 LiveKit、还没到每分钟那次刷新。
                # 当场再读一次（有节流），省得新 bot 刚上线 App 要干等一分钟。
                allowed = allowed_rooms()
            if room not in allowed:
                return self._send(400, f"room not allowed: {room}")
        else:
            return self._send(400, "native 入口必须带 ?room=")

        # 签名按房间名签，所以在白名单之后验（同 route.ts）
        err = check_native_auth(self.headers, room)
        if err:
            return self._send(*err)

        if not LIVEKIT_NATIVE_URL:
            return self._send(500, "LIVEKIT_NATIVE_URL is not defined but the request came from the native entry")

        # identity 必须用 UUID：同房间同 identity 只能有一个连接，撞了就是互踢。
        identity = f"voice_assistant_user_{uuid.uuid4()}"
        token = participant_token(identity, "user", room, room_config)
        log.info("token issued room=%s identity=%s", room, identity)
        return self._send(200, json_body={
            "serverUrl": LIVEKIT_NATIVE_URL,
            "roomName": room,
            "participantName": "user",
            "participantToken": token,
        }, extra={"Cache-Control": "no-store"})

    # ── /api/rooms ────────────────────────────────────────────────
    def _rooms(self):
        err = check_native_auth(self.headers, "rooms")
        if err:
            return self._send(*err)
        allowed = allowed_rooms()
        if not allowed:
            return self._send(500, json_body={"error": "ALLOWED_ROOMS 未配置"})
        live = live_rooms(allowed)
        rooms = []
        for name in allowed:
            info = live.get(name) if live is not None else None
            rooms.append({
                "name": name,
                # null = 没查到 SFU，别让客户端把「不知道」画成「离线」
                "online": None if live is None else info is not None,
                "ready": None if live is None else bool((info or {}).get("speaker")),
                "participants": info["participants"] if info else None,
            })
        return self._send(200, json_body={"rooms": rooms, "at": int(time.time() * 1000)})


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    _refresh_rooms_once()
    threading.Thread(target=_rooms_refresher, daemon=True, name="rooms-refresher").start()
    threading.Thread(target=_dispatcher, daemon=True, name="agent-dispatcher").start()
    host, port = LISTEN.rsplit(":", 1)
    log.info("listening on %s rooms=%s serverUrl=%s admin=%s native_secret=%s",
             LISTEN, allowed_rooms(), LIVEKIT_NATIVE_URL, ADMIN_URL,
             "set" if NATIVE_SECRET else "MISSING")
    ThreadingHTTPServer((host, int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
