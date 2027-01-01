#!/usr/bin/env python3
"""CloseCrab App（iOS / Mac）native 入口的签票服务，跑在 SFU 所在的 LiveKit 专机 lk-hk 上
（2026-12-12 从 hk-jmp 搬来，见 infra/lk-hk/README.md）。

取代 cc-tw 上 Next.js 前端（infra/livekit/frontend）里给 App 用的三条路由，
**逐项照抄它的行为**，App 代码不用改：

- ``POST /api/token?room=<房间>``  ← app/api/token/route.ts
- ``GET  /api/rooms``              ← app/api/rooms/route.ts（2026-12-20 起每项多带名片：
  ``display_name`` / ``avatar`` / ``profile_rev``，见 ``room_entry``；老 App 忽略多出的键）
- ``/api/avatar/persona/...``      → 404（数字人已归档；App 里调用它的
  ``CCPersona`` 没有任何调用方，而且它本身把 404 当「没设过形象图」）

验签 = lib/native-auth.ts：``X-CC-Ts`` + ``X-CC-Sig``，
``sig = hex(HMAC-SHA256(CC_NATIVE_SECRET, "<scope>:<ts>"))``，
scope 对 token 是房间名、对 rooms 是字面量 ``rooms``，时间戳只收 ±300 秒。

## 跟 Next.js 唯一的有意差别：没有「浏览器免签」分支

Next.js 看到没有 ``X-CC-Entry: native`` 就当成 IAP 那条路、直接放行。
这里没有 IAP 那条路 —— 只有本机 Caddy 在 ``/native/api/*`` 上打
``X-CC-Entry: native`` 后转过来。所以不带这个头的请求**一律拒绝（403）**，
而不是放行：本服务只听 127.0.0.1，但「哪天有人把它换到别的入口后面」
不该让它变成一个免签发 token 的接口。

## 按设备签发（2027-01-01）

每台设备（iPhone / Mac / 以后同事的设备）一把自己的密钥，能单独停用、单独轮换，日志看得出是哪台：

- 请求多带 ``X-CC-Device: <设备 id>``，签名串变成 ``"<scope>:<ts>:<设备 id>"``，用**该设备的密钥**算
  HMAC-SHA256（密钥串的 UTF-8 字节直接当 key，跟旧路径一样）。设备 id 签进去了，抓到的请求改不成别的设备。
- 设备表是一个 JSON 文件（``CC_NATIVE_DEVICES_FILE``；线上由 lk-render-secrets 从 Secret Manager 的
  ``livekit-native-devices`` 渲染到 /run），格式见 ``parse_devices``。**不重启重读**：收到 SIGHUP 立刻重读，
  另外每 30 秒看一眼文件 mtime。线上 ``systemctl reload cc-native-token`` = 先从 Secret Manager 重新渲染、再 HUP。
  重读失败（文件坏了 / 没了）沿用上一份并打 ERROR / WARNING。
- 停用（``enabled: false``）或删掉的设备，新请求立刻 403；已签出的 LiveKit token 照旧有效到过期（``TOKEN_TTL``，15 分钟），
  已连上的会话不会断 —— 要立刻踢用 ``token_server.py kick <设备 id>``（见 ``kick_device``）。
- 设备可带 ``rooms`` 白名单（缺省 / ``["*"]`` = 全部房间）：``/api/token`` 不在白名单回 403，``/api/rooms`` 只列白名单里的。
- 签出的 token 里带参与者属性 ``cc.device_id``（identity 格式**不变**，bot 侧不用改）。注意 App 有
  ``canUpdateOwnMetadata``，能改自己的属性，所以**权威记录是本服务的日志**（``token issued … device=…``），属性只是方便。
- **旧路径照旧**：不带 ``X-CC-Device`` 的请求继续用 ``CC_NATIVE_SECRET`` 验，签出的 token 跟以前一模一样。
  每次用到打一条 WARNING（``legacy native auth``），看它什么时候归零；``CC_NATIVE_LEGACY=off`` 关掉旧路径。

## 本地一键版（``CLOSECRAB_LOCAL_MODE=1``，``scripts/local-stack.sh`` 起）

同一份代码跑在用户自己的电脑上，指向本机 SFU 和 Firestore 模拟器。差别只有这几条：

- **只准监听回环地址**（127.0.0.1 / ::1 / localhost），配成别的直接拒绝启动；
- 房间名单从模拟器读（``FIRESTORE_EMULATOR_HOST``，REST，``Authorization: Bearer owner``），
  不找元数据服务器要令牌；库名照旧由 ``LIVEKIT_ROOMS_DATABASE`` 决定（本地是 ``(default)``）；
- 不要求 ``X-CC-Entry: native``：本地没有 Caddy 来打这个头，App 是直连的。
  **HMAC 验签照旧**，native secret 是 ``local-stack.sh`` 随机生成、写在只有本人能读的文件里；
- 校验 ``Host`` 头只能是回环地址 —— 挡 DNS rebinding（恶意网页把自己的域名解析到 127.0.0.1
  再来读本服务）；
- 设备表缺省不启用（``local-stack.sh`` 不设 ``CC_NATIVE_DEVICES_FILE``），只走共享密钥那条旧路径，
  旧路径在本地模式下不打 WARNING；想在本机试按设备签发，自己设这个变量指向一个设备表文件即可；
- 多一个不鉴权的发现接口 ``GET /api/local/info``，只回名字、房间、信令地址这些不敏感的东西，
  App 靠它判断「本机有没有一套在跑」。

## 实现约束

只用标准库（lk-hk 是 Debian 系统 Python，不往里 pip 装东西）。
JWT 是 HS256 自己签，claims 的形状逐字段对齐 livekit-server-sdk（Node）
签出来的那份：header 只有 ``alg``、``nbf`` 为 0、带一份全缺省值的 ``roomConfig``。
配置全部来自环境变量（systemd EnvironmentFile）：不敏感项在 /etc/cc-native-token/token.env，
密钥和 API key 由 ExecStartPre 的 lk-render-secrets 启动时从 Secret Manager 现拉、渲染到
/run/cc-native-token/secrets.env（tmpfs，root 0600），见 infra/lk-hk/install.sh。
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import signal
import sys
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
# 可写多把、逗号分隔，任一把验过即放行 —— 轮换时新旧并存，等所有设备换完再删旧的。
NATIVE_SECRETS = [s.strip() for s in os.environ.get("CC_NATIVE_SECRET", "").split(",") if s.strip()]
# 回给 App 的信令地址：wss://live.higcp.com/native/lk（不在 IAP 后面那条）。
LIVEKIT_NATIVE_URL = os.environ.get("LIVEKIT_NATIVE_URL", "")
ADMIN_URL = os.environ.get("LIVEKIT_ADMIN_URL", "http://127.0.0.1:7880")
ALLOWED_ROOMS_RAW = os.environ.get("ALLOWED_ROOMS", "")
LISTEN = os.environ.get("LISTEN", "127.0.0.1:3001")

# 本地一键版（见文件头）。LOCAL_NAME / LOCAL_ROOM 由 local-stack.sh 写进环境。
LOCAL_MODE = os.environ.get("CLOSECRAB_LOCAL_MODE", "").strip() == "1"
LOCAL_NAME = os.environ.get("LOCAL_NAME", "").strip()
LOCAL_ROOM = os.environ.get("LOCAL_ROOM", "").strip() or LOCAL_NAME
LOCAL_SECRET_FILE = os.environ.get("LOCAL_SECRET_FILE", "").strip()
FIRESTORE_EMULATOR_HOST = os.environ.get("FIRESTORE_EMULATOR_HOST", "").strip()
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")

# 按设备签发（见文件头）。设备表文件不设 = 不启用，带 X-CC-Device 的请求回 503。
DEVICES_FILE = os.environ.get("CC_NATIVE_DEVICES_FILE", "").strip()
# 旧路径（不带 X-CC-Device、用 CC_NATIVE_SECRET 验）的开关，缺省开着。off / 0 / false / no 关掉。
LEGACY_ENABLED = os.environ.get("CC_NATIVE_LEGACY", "on").strip().lower() not in ("off", "0", "false", "no")
DEVICE_ATTR = "cc.device_id"
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DEVICES_POLL_SECONDS = 30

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
# 要手改、还要重跑安装脚本才生效），改成按「哪些 bot 打开了 LiveKit」自动推。
# 新 bot 打开 LiveKit，最多一分钟后 App 里就出现；关掉就消失。
#
# 2026-12-12 起读的是 **LiveKit 自己的库 `livekit`** 的 `rooms/<房间名>`（各 bot 的语音客户端
# 启动时登记、每分钟心跳，见 closecrab/voice/livekit_registry.py），**不再读 bot 主库**。
# 这台机器的服务账号只被授权读 `livekit` 这一个库（IAM 条件锁 resource.name），
# 主库里的渠道令牌和部署密钥它碰不到。
#
# 读 Firestore 走 REST + 元数据服务器的令牌（本机服务账号，cloud-platform scope），
# 只用标准库。读失败就**沿用上一次成功的名单**；一次都没成功过就用 env 里的 ALLOWED_ROOMS 兜底
# —— 名单还管着「票只能进这几个房间」，宁可旧、不可空。
# 项目 ID 不写默认值（公开仓库）：由 infra/lk-hk/install.sh 写进 token.env。
FIRESTORE_PROJECT = os.environ.get("FIRESTORE_PROJECT", "").strip()
LIVEKIT_ROOMS_DATABASE = os.environ.get("LIVEKIT_ROOMS_DATABASE", "livekit")
ROOMS_REFRESH_SECONDS = 60
_META = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_rooms_lock = threading.Lock()
_rooms_cache: list | None = None


# 名片字段（2026-12-20，Chris 20:26 / 20:30）：bot 登记时从主库 `bots/{bot}` 抄进 `rooms/{room}`
# （`closecrab/voice/bot_profile.py`），这里原样带给 App。这台机器仍然只读 `livekit` 库。
# 2026-12-31 加 `voice`：当前生效的 TTS 声音（主库 `tts.voice`，没有就退回旧字段），App 换声音用。
# 2027-01-01 加 `lecture_media`：多媒体讲课模式开关（bool，缺省 true），App 顶栏/房间设置读取。
PROFILE_FIELDS = ("display_name", "avatar", "voice", "lecture_media", "profile_rev")
_rooms_meta: dict = {}


def _fs_scalar(v: dict):
    """Firestore REST 的一个值 → Python。只认名片会用到的四种，别的当没有。"""
    if "stringValue" in v:
        return v["stringValue"]
    if "booleanValue" in v:
        return bool(v["booleanValue"])
    if "integerValue" in v:
        try:
            return int(v["integerValue"])
        except (TypeError, ValueError):
            return None
    if "doubleValue" in v:
        return int(v["doubleValue"])
    return None


def parse_rooms_page(d: dict) -> tuple[list, dict]:
    """一页 Firestore 列表结果 → (enabled 的房间名, {房间: 名片})。名片只放有值的字段。"""
    names, meta = [], {}
    for doc in d.get("documents", []):
        fields = doc.get("fields", {})
        if fields.get("enabled", {}).get("booleanValue") is not True:
            continue
        name = doc["name"].rsplit("/", 1)[-1]
        names.append(name)
        m = {}
        for k in PROFILE_FIELDS:
            val = _fs_scalar(fields.get(k) or {})
            if isinstance(val, str):
                val = val.strip()
            if val is not None and val != "":
                m[k] = val
        meta[name] = m
    return names, meta


def _fetch_livekit_bots() -> tuple[list, dict]:
    if not FIRESTORE_PROJECT:
        raise RuntimeError("FIRESTORE_PROJECT 没设（token.env 里缺这一行），只能用 ALLOWED_ROOMS 兜底")
    if FIRESTORE_EMULATOR_HOST:
        # 模拟器：明文 HTTP，不要真令牌；`Bearer owner` 是模拟器约定的「管理员」身份（绕过安全规则）。
        token = "owner"
        base = f"http://{FIRESTORE_EMULATOR_HOST}"
    else:
        req = urllib.request.Request(_META, headers={"Metadata-Flavor": "Google"})
        with urllib.request.urlopen(req, timeout=5) as r:
            token = json.load(r)["access_token"]
        base = "https://firestore.googleapis.com"
    mask = "".join(f"mask.fieldPaths={k}&" for k in ("enabled",) + PROFILE_FIELDS)
    url = (f"{base}/v1/projects/{FIRESTORE_PROJECT}/databases/"
           f"{LIVEKIT_ROOMS_DATABASE}/documents/rooms?{mask}pageSize=300")
    names, meta = [], {}
    while url:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.load(r)
        n, m = parse_rooms_page(d)
        names += n
        meta.update(m)
        nxt = d.get("nextPageToken")
        url = (url.split("&pageToken=")[0] + f"&pageToken={nxt}") if nxt else None
    return sorted(names), meta


def _refresh_rooms_once() -> None:
    global _rooms_cache, _rooms_meta
    try:
        names, meta = _fetch_livekit_bots()
    except Exception as e:                       # noqa: BLE001
        log.warning("从 Firestore 刷新房间名单失败，沿用旧名单：%s", e)
        return
    with _rooms_lock:
        if names != _rooms_cache:
            log.info("房间名单：%s", ",".join(names) or "（空）")
        _rooms_cache = names
        _rooms_meta = meta


def room_profile(name: str) -> dict:
    with _rooms_lock:
        return dict(_rooms_meta.get(name) or {})


def room_entry(name: str, live, profile: dict) -> dict:
    """`/api/rooms` 里的一项。老 App 只解码 name / online / ready / participants，多出的键忽略。

    `avatar` **总是出现**（没有就是 null）：新 App 靠「键在不在」分辨「新签发服务说没有头像」
    和「老签发服务根本不知道头像」—— 后者不能拿来清掉本机缓存。`voice` / `lecture_media` 同理总是出现
    （`lecture_media` 缺省由 App 当 true，2027-01-01 加）。`display_name` 没有就不出现。
    """
    info = live.get(name) if live is not None else None
    entry = {
        "name": name,
        # null = 没查到 SFU，别让客户端把「不知道」画成「离线」
        "online": None if live is None else info is not None,
        "ready": None if live is None else bool((info or {}).get("speaker")),
        "participants": info["participants"] if info else None,
        "avatar": profile.get("avatar"),
        "voice": profile.get("voice"),
        "lecture_media": profile.get("lecture_media"),
    }
    if profile.get("display_name"):
        entry["display_name"] = profile["display_name"]
    if profile.get("profile_rev"):
        entry["profile_rev"] = profile["profile_rev"]
    return entry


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


def participant_token(identity: str, name: str, room: str, room_config: dict,
                      attributes: dict | None = None) -> str:
    # 字段顺序照 livekit-server-sdk 的输出排，方便肉眼逐项比对。
    claims = {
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
    }
    # 只有按设备签发的票才带；旧路径的票跟以前逐字段一样。
    if attributes:
        claims["attributes"] = attributes
    return sign_jwt(claims)


# ── 设备表（按设备签发，见文件头）────────────────────────────────────────────
#
# 文件 / Secret Manager 里的格式（scripts/native-devices.py 写，lk-render-secrets 渲染时也校验一遍）：
#
#   {"version": 1,
#    "devices": {
#      "d_7f3k9q": {"secrets": ["<64 位 hex，新>", "<旧，轮换期才有>"],
#                   "enabled": true,
#                   "rooms": ["jarvis"],          # 可缺；缺省或含 "*" = 全部房间
#                   "note": "Chris iPhone", "created": "2027-01-01T12:00:00Z", ...}}}
#
# 解析后：{设备 id: {"secrets": [...], "enabled": bool, "rooms": None | [..]}}。
# enabled 缺省当 false（宁可拒，不可放）；secrets 为空的设备也当停用。

_devices_lock = threading.Lock()
_devices: dict | None = None        # None = 没有设备表（没配 / 一次都没读成功）
_devices_mtime: float | None = None
_devices_reload = threading.Event()


def parse_devices(obj) -> dict:
    """设备表 JSON（已 loads）→ 内部结构。格式不对抛 ValueError（消息里不带密钥）。"""
    if not isinstance(obj, dict) or not isinstance(obj.get("devices"), dict):
        raise ValueError("设备表顶层要是 {\"devices\": {...}}")
    out = {}
    for dev_id, d in obj["devices"].items():
        if not isinstance(dev_id, str) or not DEVICE_ID_RE.match(dev_id):
            raise ValueError(f"设备 id 不合法：{dev_id!r}（只能 [A-Za-z0-9_-]，1–64 位）")
        if not isinstance(d, dict):
            raise ValueError(f"设备 {dev_id} 的内容不是对象")
        secrets_ = d.get("secrets")
        if not isinstance(secrets_, list) or not all(isinstance(x, str) and x.strip() for x in secrets_):
            raise ValueError(f"设备 {dev_id} 的 secrets 要是非空字符串的列表")
        rooms = d.get("rooms")
        if rooms is not None:
            if not isinstance(rooms, list) or not all(isinstance(r, str) and r for r in rooms):
                raise ValueError(f"设备 {dev_id} 的 rooms 要是字符串列表")
            if "*" in rooms:
                rooms = None
        out[dev_id] = {
            "secrets": [x.strip() for x in secrets_],
            "enabled": d.get("enabled") is True and bool(secrets_),
            "rooms": None if rooms is None else list(rooms),
        }
    return out


def load_devices_file(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return parse_devices(json.load(f))


def reload_devices(reason: str = "") -> bool:
    """重读设备表文件。成功返回 True；文件没了 / 坏了沿用上一份（打日志）返回 False。"""
    global _devices, _devices_mtime
    if not DEVICES_FILE:
        return False
    try:
        mtime = os.stat(DEVICES_FILE).st_mtime
        table = load_devices_file(DEVICES_FILE)
    except FileNotFoundError:
        with _devices_lock:
            had = _devices is not None
        if had:
            log.warning("设备表 %s 不见了，沿用上一份（%s）", DEVICES_FILE, reason or "重读")
        else:
            log.warning("设备表 %s 不存在，按设备签发暂不可用（带 X-CC-Device 的请求回 503）", DEVICES_FILE)
        return False
    except (OSError, ValueError) as e:
        log.error("设备表 %s 读不了，沿用上一份：%s", DEVICES_FILE, e)
        return False
    with _devices_lock:
        _devices, _devices_mtime = table, mtime
    on = sum(1 for d in table.values() if d["enabled"])
    log.info("设备表已加载（%s）：%d 台，启用 %d 台：%s", reason or "启动", len(table), on,
             ",".join(f"{k}{'' if v['enabled'] else '(停用)'}" for k, v in sorted(table.items())) or "（空）")
    return True


def _devices_watcher() -> None:
    """SIGHUP 立刻重读；平时每 30 秒看一眼 mtime，变了就重读。"""
    while True:
        forced = _devices_reload.wait(DEVICES_POLL_SECONDS)
        _devices_reload.clear()
        if forced:
            reload_devices("SIGHUP")
            continue
        try:
            mtime = os.stat(DEVICES_FILE).st_mtime
        except OSError:
            continue
        with _devices_lock:
            changed = mtime != _devices_mtime
        if changed:
            reload_devices("文件有变化")


def current_devices() -> dict | None:
    with _devices_lock:
        return _devices


def _check_ts(headers):
    ts, sig = headers.get("X-CC-Ts"), headers.get("X-CC-Sig")
    if not ts or not sig:
        return (401, "缺少 X-CC-Ts / X-CC-Sig"), None, None
    try:
        ts_num = float(ts)
    except ValueError:
        ts_num = math.nan
    if not math.isfinite(ts_num):
        return (401, "X-CC-Ts 不是数字"), None, None
    if abs(time.time() - ts_num) > SKEW_SECONDS:
        return (401, "时间戳超出 ±300 秒，检查设备时钟"), None, None
    return None, ts, sig


def _match_key(secrets_: list, message: str, sig: str) -> int:
    """命中第几把（0 起），都不中返回 -1。大小写敏感（App 发小写 hex）；
    每把都算一遍、不提前退出，耗时不随「命中第几把」变化。"""
    hit = -1
    for i, secret in enumerate(secrets_):
        expected = hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()
        if len(sig) == len(expected) and hmac.compare_digest(sig.encode(), expected.encode()) and hit < 0:
            hit = i
    return hit


def authenticate(headers, scope: str):
    """验签。返回 (err, who)：err 为 None 表示通过，否则 (status, message)（App 会原样显示）。

    who = {"device": 设备 id 或 None（旧路径）, "key": 命中第几把, "rooms": None | [房间]}。
    """
    # 本地模式没有 Caddy 打这个头（App 直连 127.0.0.1），只靠下面的 HMAC。
    if not LOCAL_MODE and headers.get("X-CC-Entry") != "native":
        return (403, "只接受 native 入口（X-CC-Entry: native）"), None
    device = headers.get("X-CC-Device")
    if device is None:
        return _authenticate_legacy(headers, scope)

    device = device.strip()
    if not DEVICE_ID_RE.match(device):
        return (400, "X-CC-Device 格式不对（只能 [A-Za-z0-9_-]，1–64 位）"), None
    table = current_devices()
    if table is None:
        return (503, "设备表未配置，按设备取票暂不可用"), None
    err, ts, sig = _check_ts(headers)
    if err:
        return err, None
    entry = table.get(device)
    if entry is None:
        log.warning("设备取票被拒 device=%s scope=%s：未登记", device, scope)
        return (403, f"设备未登记：{device}，请重新配对"), None
    key = _match_key(entry["secrets"], f"{scope}:{ts}:{device}", sig)
    if key < 0:
        log.warning("设备取票被拒 device=%s scope=%s：签名不匹配", device, scope)
        return (403, "签名不匹配"), None
    # 先验签再说「已停用」：只有拿着密钥的人才知道这台设备被停了
    if not entry["enabled"]:
        log.warning("设备取票被拒 device=%s scope=%s：已停用", device, scope)
        return (403, f"设备已停用：{device}，请重新配对"), None
    return None, {"device": device, "key": key, "rooms": entry["rooms"]}


def _authenticate_legacy(headers, scope: str):
    if not LEGACY_ENABLED:
        return (403, "旧的共享密钥取票已停用：请在 App 里配对设备（X-CC-Device）"), None
    if not NATIVE_SECRETS:
        return (503, "CC_NATIVE_SECRET 未配置，native 入口关闭"), None
    err, ts, sig = _check_ts(headers)
    if err:
        return err, None
    key = _match_key(NATIVE_SECRETS, f"{scope}:{ts}", sig)
    if key < 0:
        return (403, "签名不匹配"), None
    return None, {"device": None, "key": key, "rooms": None}


def check_native_auth(headers, scope: str):
    """None = 通过；否则 (status, message)。保留给只关心过没过的调用方。"""
    return authenticate(headers, scope)[0]


def device_room_ok(who: dict, room: str) -> bool:
    rooms = (who or {}).get("rooms")
    return rooms is None or room in rooms


def _twirp(method: str, payload: dict, video: dict, service: str = "RoomService") -> dict:  # noqa: E501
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
            # 12-09 起语音助手（Gemini Live）归档，App 房间页的「在岗」看 bot 本体（<房间>-speaker）在不在。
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

    def _client(self) -> str:
        return self.headers.get("X-Forwarded-For", self.client_address[0])

    def _auth(self, scope: str):
        """验签 + 旧路径的 WARNING。返回 (err, who)。"""
        err, who = authenticate(self.headers, scope)
        if not err and who["device"] is None:
            # 本地一键版只有这一条路，不算「该迁没迁」，不刷 WARNING。
            (log.debug if LOCAL_MODE else log.warning)(
                "legacy native auth（无 X-CC-Device，共享密钥）path=%s scope=%s from=%s —— "
                "App 全部配对设备后设 CC_NATIVE_LEGACY=off", self.path.split("?")[0], scope, self._client())
        return err, who

    def _host_ok(self) -> bool:
        """本地模式：Host 头只能是回环地址（挡 DNS rebinding）。线上不查（前面有 Caddy）。"""
        if not LOCAL_MODE:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if host.startswith("["):
            name = host.split("]", 1)[0] + "]"
        else:
            name = host.rsplit(":", 1)[0] if ":" in host else host
        return name in _LOOPBACK_HOSTS

    def _dispatch(self):
        path, q = self._route()
        method = self.command
        if not self._host_ok():
            self._read_body()
            return self._send(403, "本地模式只接受回环地址的 Host")
        if path == "/healthz" and method in ("GET", "HEAD"):
            return self._send(200, "ok")
        if path == "/api/local/info":
            self._read_body()
            if not LOCAL_MODE:
                return self._send(404, "not found")
            if method not in ("GET", "HEAD"):
                return self._send(405)
            return self._local_info()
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
        err, who = self._auth(room)
        if err:
            return self._send(*err)
        if not device_room_ok(who, room):
            log.warning("设备取票被拒 device=%s room=%s：不在该设备的房间白名单", who["device"], room)
            return self._send(403, f"该设备无权进入房间：{room}")

        if not LIVEKIT_NATIVE_URL:
            return self._send(500, "LIVEKIT_NATIVE_URL is not defined but the request came from the native entry")

        # identity 必须用 UUID：同房间同 identity 只能有一个连接，撞了就是互踢。
        identity = f"voice_assistant_user_{uuid.uuid4()}"
        device = who["device"]
        token = participant_token(identity, "user", room, room_config,
                                  {DEVICE_ATTR: device} if device else None)
        log.info("token issued room=%s identity=%s device=%s key=%d from=%s",
                 room, identity, device or "legacy", who["key"], self._client())
        return self._send(200, json_body={
            "serverUrl": LIVEKIT_NATIVE_URL,
            "roomName": room,
            "participantName": "user",
            "participantToken": token,
        }, extra={"Cache-Control": "no-store"})

    # ── /api/local/info（只在本地模式）──────────────────────────────
    def _local_info(self):
        """App 探测本机有没有一套在跑。不鉴权，所以**只放不敏感的东西**（没有任何密钥）。"""
        live = live_rooms([LOCAL_ROOM]) if LOCAL_ROOM else None
        profile = room_profile(LOCAL_ROOM) if LOCAL_ROOM else {}
        host, port = LISTEN.rsplit(":", 1)
        return self._send(200, json_body={
            "local": True,
            "version": 1,
            "name": LOCAL_NAME,
            "room": LOCAL_ROOM,
            "display_name": profile.get("display_name") or LOCAL_NAME,
            "avatar": profile.get("avatar"),
            # 房间名单里有没有它（bot 的语音客户端登记过、enabled=true）
            "registered": LOCAL_ROOM in allowed_rooms(),
            "online": None if live is None else LOCAL_ROOM in live,
            "ready": None if live is None else bool((live.get(LOCAL_ROOM) or {}).get("speaker")),
            "wsUrl": LIVEKIT_NATIVE_URL,
            "tokenBaseUrl": f"http://{host}:{port}",
            # 共享密钥所在的文件（~ 开头，App 用真实 home 展开）。文件 0600，只有本人能读。
            "secretFile": LOCAL_SECRET_FILE,
            "at": int(time.time() * 1000),
        }, extra={"Cache-Control": "no-store"})

    # ── /api/rooms ────────────────────────────────────────────────
    def _rooms(self):
        err, who = self._auth("rooms")
        if err:
            return self._send(*err)
        allowed = allowed_rooms()
        if not allowed:
            return self._send(500, json_body={"error": "ALLOWED_ROOMS 未配置"})
        # 设备有房间白名单就只列白名单里的（名单为空也照常回空列表，不算 500）
        allowed = [r for r in allowed if device_room_ok(who, r)]
        live = live_rooms(allowed)
        rooms = [room_entry(name, live, room_profile(name)) for name in allowed]
        return self._send(200, json_body={"rooms": rooms, "at": int(time.time() * 1000)})


def kick_device(device: str, dry_run: bool = False) -> list:
    """把某台设备当前在房间里的参与者全部踢掉（RoomService.RemoveParticipant）。返回 [(房间, identity)]。

    按参与者属性 ``cc.device_id`` 认人（只有按设备签发的票才带）。App 理论上能改掉自己的属性，
    所以踢完还要看签票日志里这台设备最近签的 identity 是不是都不在了；漏网的用 LiveKit 控制台 /
    ``lk room participants remove`` 按 identity 补踢。要走本机管理口（ADMIN_URL），所以只能在签票服务那台机器上跑。
    """
    hits = []
    for r in _twirp("ListRooms", {}, {"roomList": True}).get("rooms", []):
        name = r["name"]
        ps = _twirp("ListParticipants", {"room": name}, {"roomAdmin": True, "room": name}).get("participants", [])
        for p in ps:
            if (p.get("attributes") or {}).get(DEVICE_ATTR) == device:
                hits.append((name, p.get("identity", "")))
    for room, ident in hits:
        if not dry_run:
            _twirp("RemoveParticipant", {"room": room, "identity": ident}, {"roomAdmin": True, "room": room})
        log.warning("%s device=%s room=%s identity=%s", "（演练）会踢" if dry_run else "已踢", device, room, ident)
    return hits


def _kick_main(argv: list) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    dry = "--dry-run" in argv
    args = [a for a in argv if a != "--dry-run"]
    if len(args) != 1 or not DEVICE_ID_RE.match(args[0]):
        print("用法：token_server.py kick <设备 id> [--dry-run]", file=sys.stderr)
        return 2
    hits = kick_device(args[0], dry_run=dry)
    print(f"{'会踢' if dry else '踢了'} {len(hits)} 个参与者" + "".join(f"\n  {r} {i}" for r, i in hits))
    return 0


def main():
    if sys.argv[1:2] == ["kick"]:
        raise SystemExit(_kick_main(sys.argv[2:]))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    _refresh_rooms_once()
    threading.Thread(target=_rooms_refresher, daemon=True, name="rooms-refresher").start()
    if DEVICES_FILE:
        reload_devices("启动")
        signal.signal(signal.SIGHUP, lambda *_: _devices_reload.set())
        threading.Thread(target=_devices_watcher, daemon=True, name="devices-watcher").start()
    host, port = LISTEN.rsplit(":", 1)
    if LOCAL_MODE and host.strip("[]") not in ("127.0.0.1", "localhost", "::1"):
        raise SystemExit(f"本地模式只准监听回环地址，LISTEN={LISTEN} 拒绝启动")
    log.info("listening on %s rooms=%s serverUrl=%s admin=%s native_secret=%s legacy=%s devices=%s",
             LISTEN, allowed_rooms(), LIVEKIT_NATIVE_URL, ADMIN_URL,
             f"{len(NATIVE_SECRETS)} key(s)" if NATIVE_SECRETS else "MISSING",
             "on" if LEGACY_ENABLED else "off",
             (f"{len(current_devices() or {})} 台" if current_devices() is not None else "未加载")
             if DEVICES_FILE else "未启用")
    if not LEGACY_ENABLED and current_devices() is None:
        log.error("旧路径已关（CC_NATIVE_LEGACY=off）而设备表没加载：所有 App 取票都会失败")
    ThreadingHTTPServer((host.strip("[]"), int(port)), Handler).serve_forever()


if __name__ == "__main__":
    main()
