"""bot 的「名片」：显示名 ＋ 头像 emoji ＋ TTS 声音，存服务端、所有 App 一致（2026-12-20，Chris 20:26 / 20:30；
声音 2026-12-31 Chris 12:34 加）。

Chris 原话：「正常这东西应该注册在 Firestore 里，一个叫 bot ID / 房间 ID，一个叫显示名。
App 去读它，有显示名就显示显示名，不显示 ID。」头像同理：「在一端选了，另一端都不变化，这不对。」

## 数据在哪

- 真身：主库 `bots/{name}` 的 `display_name`（字符串）、`avatar`（一个 emoji 字符串）、
  `profile_rev`（最后一次改的毫秒时间）；声音是 `tts.voice`（`tts_config` 实时监听的那个字段，写进去
  bot 下一句话就换声音，不用重启）。
- 抄一份到 LiveKit 库 `rooms/{room}`（同名字段）：签发服务（lk-hk）只读得到那个库，
  它在 `/api/rooms` 里把这几个字段带给 App。**bot 启动登记时抄一次**（`registry_fields`），
  App 改头像时再抄一次。主库没有这个字段 ＝ rooms 里也删掉（读主库失败时不动，宁旧勿空）。
  rooms 里的 `voice` 是**当前生效值**：`tts.voice`，没有就退回旧字段 `channels.discord.tts_voice`。

## App 怎么读、怎么改

- **读**：App 在启动、回前台、刷新房间列表时拉 `/api/rooms`，**不做实时广播**
  （Chris 20:30：「别为这个再做一套通知和接收」）。别的设备下次拉名单时看到新值。
- **改**：App 给这个房间 bot 的嘴（`<房间>-speaker`）发 RPC `cc.profile.set`，
  这边写回主库和 rooms，回包带改完的名片。App 本机立刻显示新值。

RPC 载荷 `{"v":1, "avatar"?: "🐰" | "" | null, "display_name"?: "铁木" | "" | null,
"voice"?: "Kore" | "" | null, "if_unset"?: bool}`：
- 键不出现 ＝ 不改；`""` / `null` ＝ 清掉（App 退回首字母 / 拼音首字母大写）。
- `voice` 必须是 `voices.VOICES` 里的名字（区分大小写），否则 bad_request。写主库 `bots/{bot}.tts.voice`
  （merge，不动 `tts.model`）；清掉 ＝ 删 `tts.voice`，退回旧字段 / `config/global.tts.voice`。
- `display_name` 接口留着，App 现在只改头像（Chris 没要求在 App 里改名）。
- `if_unset: true` ＝ **迁移用**：服务端已经有头像（显示名、声音同理）就不改（App 升级后把本机旧 emoji 推一次，
  几台设备都有本地值时**先到先得**，别来回覆盖）。
回包 `{"ok":true, "applied":bool, "profile":{"display_name"?, "avatar"?, "voice"?, "rev"}}`（`voice` ＝ 当前生效值，
`tts.voice` 没有就退回旧字段；可能不在 App 的名单里，例如 bunny 的 `Puck`）；
错误 `{"ok":false, "error":"bad_request"|"not_app"|"not_ready"}`（`not_ready` ＝ 主库读不出来，
这时不敢判「有没有」，App 下次再推）。

不认识 `cc.profile.set` 的老 bot：App 收到 1400（方法不存在），本机照旧，等 bot 重启后再推。
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import threading
import time
import unicodedata
from typing import Any, Callable, Optional

from ..speech import voices

log = logging.getLogger("closecrab.voice.bot_profile")

RPC = "cc.profile.set"
#: LiveKit 参与者属性（实时对齐多端「多媒体讲课模式」开关）：`"1"` ＝ 多媒体讲课模式，`"0"` ＝ 普通纯语音模式。
LECTURE_MEDIA_ATTR = "cc.lecture_media"
#: 头像是**一个** emoji，但一个 emoji 可以是好几个码位（家庭、肤色、国旗）。16 个码位够任何单个 emoji，挡住长文本。
AVATAR_MAX = 16
DISPLAY_NAME_MAX = 32

_UNSET = object()


def _clean_text(v: Any, limit: int) -> tuple[Optional[str], Optional[str]]:
    """`(值, 错误)`。`None` / `""` → `("", None)` 表示清掉；超长、含控制字符、不是字符串 → 错误。"""
    if v is None:
        return "", None
    if not isinstance(v, str):
        return None, "bad_request"
    s = v.strip()
    if len(s) > limit:
        return None, "bad_request"
    if any(unicodedata.category(c) in ("Cc", "Zl", "Zp") for c in s):
        return None, "bad_request"
    return s, None


def clean_avatar(v: Any) -> tuple[Optional[str], Optional[str]]:
    return _clean_text(v, AVATAR_MAX)


def clean_display_name(v: Any) -> tuple[Optional[str], Optional[str]]:
    return _clean_text(v, DISPLAY_NAME_MAX)


def clean_voice(v: Any) -> tuple[Optional[str], Optional[str]]:
    """`None` / `""` → 清掉；必须是名单里的名字（区分大小写，按名单写法存）。"""
    if v is None:
        return "", None
    if not isinstance(v, str):
        return None, "bad_request"
    s = v.strip()
    if s == "":
        return "", None
    if not voices.is_valid(s):
        return None, "bad_request"
    return s, None


def clean_lecture_media(v: Any) -> tuple[Optional[bool], Optional[str]]:
    """多媒体讲课模式开关：只收严格 bool（True ＝ 多媒体，False ＝ 纯语音），其余一律 bad_request。"""
    if not isinstance(v, bool):
        return None, "bad_request"
    return v, None


_FIELDS = (
    ("avatar", clean_avatar),
    ("display_name", clean_display_name),
    ("voice", clean_voice),
    ("lecture_media", clean_lecture_media),
)


def parse_request(payload: Any) -> tuple[Optional[dict], Optional[str]]:
    """RPC 载荷 → `{"avatar"?: str, "display_name"?: str, "voice"?: str, "if_unset": bool}`。一个字段都没有算 bad_request。"""
    try:
        body = _json.loads(payload or "{}")
    except (ValueError, TypeError):
        return None, "bad_request"
    if not isinstance(body, dict):
        return None, "bad_request"
    req: dict = {"if_unset": body.get("if_unset") is True}
    for key, clean in _FIELDS:
        if key in body:
            val, err = clean(body[key])
            if err:
                return None, err
            req[key] = val
    if not any(key in req for key, _ in _FIELDS):
        return None, "bad_request"
    return req, None


class Profile:
    """这个 bot 的名片（进程里一份）。线程安全：RPC 在 livekit 线程，加载在启动线程。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.loaded = False
        self.display_name = ""
        self.avatar = ""
        self.voice = ""          # 主库 tts.voice（按 bot 的覆盖）
        self.legacy_voice = ""   # 主库 channels.discord.tts_voice（旧字段，只读）
        self.lecture_media = True       # 多媒体讲课模式开关（缺省开）
        self._lecture_media_set = False # 主库里是否显式写过（供 if_unset 判断）
        self.rev = 0

    def load_from(self, doc: dict) -> None:
        with self._lock:
            self.display_name = str(doc.get("display_name") or "").strip()
            self.avatar = str(doc.get("avatar") or "").strip()
            tts = doc.get("tts")
            self.voice = str((tts.get("voice") if isinstance(tts, dict) else "") or "").strip()
            legacy = ((doc.get("channels") or {}).get("discord") or {}) if isinstance(doc.get("channels"), dict) else {}
            self.legacy_voice = str((legacy.get("tts_voice") if isinstance(legacy, dict) else "") or "").strip()
            lm = doc.get("lecture_media")
            if isinstance(lm, bool):
                self.lecture_media = lm
                self._lecture_media_set = True
            else:
                self.lecture_media = True
                self._lecture_media_set = False
            try:
                self.rev = int(doc.get("profile_rev") or 0)
            except (TypeError, ValueError):
                self.rev = 0
            self.loaded = True

    def apply(self, req: dict, now_ms: int) -> tuple[bool, bool]:
        """`(applied, changed)`。`if_unset` 且已有头像 ⇒ 不改头像（显示名照常）。"""
        with self._lock:
            applied = True
            changed = False
            if "avatar" in req:
                if req.get("if_unset") and self.avatar:
                    applied = False
                elif req["avatar"] != self.avatar:
                    self.avatar = req["avatar"]
                    changed = True
            if "display_name" in req and req["display_name"] != self.display_name:
                if not (req.get("if_unset") and self.display_name):
                    self.display_name = req["display_name"]
                    changed = True
            if "voice" in req and req["voice"] != self.voice:
                if not (req.get("if_unset") and (self.voice or self.legacy_voice)):
                    self.voice = req["voice"]
                    changed = True
            if "lecture_media" in req:
                if req.get("if_unset") and self._lecture_media_set:
                    applied = False
                else:
                    if req["lecture_media"] != self.lecture_media:
                        self.lecture_media = req["lecture_media"]
                        changed = True
                    self._lecture_media_set = True
            if changed:
                self.rev = max(now_ms, self.rev + 1)
            return applied, changed

    def effective_voice(self) -> str:
        """当前生效的声音：`tts.voice`，没有就退回旧字段（不含 `config/global` 的全局默认）。"""
        with self._lock:
            return self.voice or self.legacy_voice

    def snapshot(self) -> dict:
        """回给 App 的名片。空字段不出现；`lecture_media` 总是带当前布尔值。"""
        with self._lock:
            out: dict = {"rev": self.rev, "lecture_media": self.lecture_media}
            if self.display_name:
                out["display_name"] = self.display_name
            if self.avatar:
                out["avatar"] = self.avatar
            if self.voice or self.legacy_voice:
                out["voice"] = self.voice or self.legacy_voice
            return out

    def lecture_media_ready(self) -> bool:
        """名片是否已加载或已由权威来源同步过 `lecture_media`（未就绪前不抢写参与者属性）。"""
        with self._lock:
            return self.loaded or self._lecture_media_set

    def stored_fields(self) -> dict:
        """要写进 LiveKit 库 rooms 的字段（主库同名，`voice` 除外——主库的声音在 `tts.voice`，见 `_persist`）。
        空的给 `None`（写的那层换成删除字段）。没加载过 ⇒ `{}`，一个字都不动。"""
        with self._lock:
            if not self.loaded:
                return {}
            return {"display_name": self.display_name or None,
                    "avatar": self.avatar or None,
                    "voice": (self.voice or self.legacy_voice) or None,
                    "lecture_media": self.lecture_media,
                    "profile_rev": self.rev or None}


STATE = Profile()
_bot: str = ""
_room: str = ""
_lecture_media_listeners: list[Callable[[str, bool], None]] = []
_listener_lock = threading.Lock()


def add_lecture_media_listener(fn: Callable[[str, bool], None]) -> None:
    """监听 `lecture_media` 变更（BotCore 用来即时同步开关，不必等 60s Firestore 刷新）。"""
    with _listener_lock:
        if fn not in _lecture_media_listeners:
            _lecture_media_listeners.append(fn)


def remove_lecture_media_listener(fn: Callable[[str, bool], None]) -> None:
    with _listener_lock:
        if fn in _lecture_media_listeners:
            _lecture_media_listeners.remove(fn)


def _notify_lecture_media(bot: str, on: bool) -> None:
    with _listener_lock:
        fns = list(_lecture_media_listeners)
    for fn in fns:
        try:
            fn(bot, bool(on))
        except Exception:  # noqa: BLE001
            log.debug("lecture_media 监听回调失败", exc_info=True)


def lecture_media_attr_value() -> str:
    return "1" if STATE.lecture_media else "0"


async def publish_lecture_media(room) -> None:  # noqa: ANN001
    """把当前多媒体讲课模式写入 LiveKit 参与者属性 `cc.lecture_media`（`"1"` / `"0"`）。
    名片尚未加载且未经权威同步前不抢写默认值（宁旧/空勿误写）。"""
    if not STATE.lecture_media_ready():
        return
    try:
        await room.local_participant.set_attributes({LECTURE_MEDIA_ATTR: lecture_media_attr_value()})
    except Exception as e:  # noqa: BLE001
        log.warning("写参与者属性 %s 失败: %s", LECTURE_MEDIA_ATTR, e)


def _push_lecture_media_attr() -> None:
    if not STATE.lecture_media_ready():
        return
    try:
        from ..livekit import room as lk_room
        lk_room.run_in_room(publish_lecture_media)
    except Exception:  # noqa: BLE001
        log.debug("推参与者属性 %s 失败", LECTURE_MEDIA_ATTR, exc_info=True)


def sync_lecture_media(bot: str, on: bool, *, update_rooms: bool = True) -> None:
    """BotCore（如 `/lecture` 命令或 Firestore 定时刷新）发现 `lecture_media` 变化后同步到名片内存、rooms 副本与 LiveKit 参与者属性。"""
    on = bool(on)
    with STATE._lock:  # noqa: SLF001
        changed = STATE.lecture_media != on or not STATE._lecture_media_set  # noqa: SLF001
        STATE.lecture_media = on
        STATE._lecture_media_set = True  # noqa: SLF001
        if changed:
            STATE.rev = max(int(time.time() * 1000), STATE.rev + 1)
    if update_rooms and _room and (not _bot or _bot == bot):
        try:
            from ..livekit import registry as livekit_registry
            livekit_registry.update(_room, {"lecture_media": on, "profile_rev": STATE.rev or None})
        except Exception as e:  # noqa: BLE001
            log.warning("同步 lecture_media 到 rooms 失败 (room=%s): %s", _room, e)
    _push_lecture_media_attr()


def _main_db():
    from google.cloud import firestore
    from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
    return firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)


def init(bot: str, room: str) -> bool:
    """【启动线程】`livekit.room.start` 调：读主库 `bots/{bot}` 的名片。失败只 warning，返回是否读到。"""
    global _bot, _room
    _bot, _room = bot, room
    return _load()


def _load() -> bool:
    if not _bot:
        return False
    try:
        doc = _main_db().collection("bots").document(_bot).get()
        STATE.load_from((doc.to_dict() or {}) if doc.exists else {})
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("读 bot 名片失败 (bot=%s, non-fatal): %s", _bot, e)
        return False


def registry_fields() -> dict:
    """bot 登记 `rooms/{room}` 时一起写的字段（`livekit_registry.register(extra=…)`）。"""
    return STATE.stored_fields()


def _persist(fields: dict, tts_voice: Any = _UNSET, lecture_media: Any = _UNSET) -> None:
    """【executor】写回主库 ＋ LiveKit 库。`None` 值 ＝ 删除字段。失败只 warning（内存里已经是新值，下次重启以主库为准）。

    `fields` 是 `stored_fields()`：主库不收 `voice`（那是生效值的副本），也不盲写 `lecture_media`。
    `tts_voice` / `lecture_media` 各自只在本次 RPC 确实改动了该字段时才给 —— 免得换头像/改昵称时把别处
    （控制台 / 脚本直接改 Firestore）刚改的 `tts.voice` 或 `lecture_media` 用内存旧值盖回去。
    """
    if not fields:
        return
    try:
        from google.cloud import firestore
        doc = {k: (firestore.DELETE_FIELD if v is None else v)
               for k, v in fields.items() if k not in ("voice", "lecture_media")}
        if tts_voice is not _UNSET:
            doc["tts"] = {"voice": firestore.DELETE_FIELD if not tts_voice else tts_voice}
        if lecture_media is not _UNSET:
            doc["lecture_media"] = bool(lecture_media)
        _main_db().collection("bots").document(_bot).set(doc, merge=True)
    except Exception as e:  # noqa: BLE001
        log.warning("写 bot 名片到主库失败 (bot=%s): %s", _bot, e)
    from ..livekit import registry as livekit_registry
    rooms_fields = dict(fields)
    if lecture_media is _UNSET:
        rooms_fields.pop("lecture_media", None)
    livekit_registry.update(_room, rooms_fields)


async def handle_rpc(data) -> str:  # noqa: ANN001
    """RPC `cc.profile.set`（协议见模块注释）。"""
    from ..livekit import identity as lk_identity
    caller = str(getattr(data, "caller_identity", "") or "")
    if not lk_identity.is_app_identity(caller):
        return _json.dumps({"ok": False, "error": "not_app"})
    req, err = parse_request(getattr(data, "payload", ""))
    if err or req is None:
        return _json.dumps({"ok": False, "error": err or "bad_request"})
    loop = asyncio.get_running_loop()
    just_loaded = False
    if not STATE.loaded:
        if not await loop.run_in_executor(None, _load):
            return _json.dumps({"ok": False, "error": "not_ready"})
        just_loaded = True
    voice_before = STATE.voice
    lecture_before = STATE.lecture_media
    applied, changed = STATE.apply(req, int(time.time() * 1000))
    if changed:
        voice_changed = STATE.voice != voice_before
        lecture_changed = STATE.lecture_media != lecture_before
        if voice_changed and lecture_changed:
            await loop.run_in_executor(None, _persist, STATE.stored_fields(), STATE.voice or None, STATE.lecture_media)
        elif voice_changed:
            await loop.run_in_executor(None, _persist, STATE.stored_fields(), STATE.voice or None)
        elif lecture_changed:
            await loop.run_in_executor(None, _persist, STATE.stored_fields(), _UNSET, STATE.lecture_media)
        else:
            await loop.run_in_executor(None, _persist, STATE.stored_fields())
        if lecture_changed:
            _push_lecture_media_attr()
            _notify_lecture_media(_bot, STATE.lecture_media)
        elif just_loaded:
            _push_lecture_media_attr()
    elif just_loaded:
        _push_lecture_media_attr()
    log.info("cc.profile.set (from=…%s) %s → applied=%s changed=%s", caller[-8:],
             {k: v for k, v in req.items() if k != "if_unset"} | ({"if_unset": True} if req["if_unset"] else {}),
             applied, changed)
    return _json.dumps({"ok": True, "applied": applied, "profile": STATE.snapshot()}, ensure_ascii=False)


def register(room) -> None:  # noqa: ANN001
    """`livekit.room._session` 每次连上房间调一次：注册 `cc.profile.set`，名片已加载时同步 `cc.lecture_media` 参与者属性。"""
    try:
        room.local_participant.register_rpc_method(RPC, handle_rpc)
        log.info("bot 名片 RPC 已注册: %s", RPC)
    except Exception:
        log.exception("注册 RPC 失败: %s", RPC)
    if not STATE.lecture_media_ready():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if callable(getattr(getattr(room, "local_participant", None), "set_attributes", None)):
        loop.create_task(publish_lecture_media(room))
