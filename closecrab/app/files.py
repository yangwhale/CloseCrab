# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""App 收发图片和文件的附件仓库（第一期，2026-12-14）。

设计文档在 App 仓库 `agent-starter-swift/docs/attachments-design.md`（协议以它为准）；
跨端接口登记在 `docs/livekit-cross-end-contract.md` §3c / §5c。

## 一个附件 ＝ 一个目录

    FILES_ROOT/<房间>/<att id>/<原文件名>     原件（App 传上来的 / bot 发的 / 飞书收到的）
                               thumb.jpg      只有图片有：长边 512、≤ 50 KB 的 JPEG
                               model.jpg      只有「Pillow 打得开、但不是模型认的四种格式」的图片有
                               meta.json      最后写：它在 ＝ 这个附件完整了

**目录名就是索引**（同 `app_audio` 存语音的思路），不另建表。att id 只许 `[0-9a-zA-Z_-]{1,64}`
（同 `app_audio.REF_RE`），顺带防路径穿越。**服务器路径永远不出服务器**：发给 App、进影子的
只有 `public_att()` 那几个键，worker 才拿得到绝对路径（`model_path()`）。

## 来源

- App 上传（字节流 `cc.file.up`）：`Upload` 边收边写盘到 `.incoming/`，读完再判，齐了整目录改名进来；
- bot 发的（`<send-file>`）和飞书收到的图（`[Attached …(saved at /tmp/…)]`）：`import_file` 拷进来
  （飞书那份优先硬链接）。

## 保留

**30 天且总量 ≤ 5 GiB**（拍板第 6 条），谁先到按谁删最旧的。总量按整个 `FILES_ROOT` 算（同一台机器上
几个 bot 共用这块盘）。每存一个裁一次（照 `app_audio.prune`），bot 启动时裁一次，此外进程里一条
后台线程每 6 小时裁一次 —— 一阵子没人发东西，过期的也会被删掉。过期的 `find_meta` 一律当不存在，
`cc.file.get` 回 `expired`。
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import mimetypes
import os
import re
import shutil
import threading
import time
import uuid
from typing import Optional

log = logging.getLogger("closecrab.voice.app_files")

# ── 协议常量（键名、topic 跟设计文档逐字一致） ───────────────────────────────

UP_TOPIC = "cc.file.up"          # 字节流 App → <房间>-speaker
ACK_TOPIC = "cc.file.ack"        # 数据包 bot → 发送方
POST_RPC = "cc.post"             # RPC App → <房间>-speaker
FILE_TOPIC = "cc.file"           # 字节流 bot → App（缩略图主动推 / 原件被要时发）
GET_RPC = "cc.file.get"          # RPC App → <房间>-speaker
LINE_ATTS_TOPIC = "cc.line.atts"  # 数据包 bot → App，紧挨在对应 lk.transcription 之前

KINDS = ("image", "file")
VARIANTS = ("thumb", "full")
ACK_STATUSES = ("ok", "too_big", "bad_sender", "failed")

#: att id / cid：跟 `app_audio.REF_RE` 同一条。
REF_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")
#: 房间名（落盘为单级目录名）：允许中文等 Unicode，禁路径分隔符、控制字符及点开头防穿越。
ROOM_RE = re.compile(r"^[^/\\\x00-\x1f\x7f.][^/\\\x00-\x1f\x7f]{0,63}$")

FILES_ROOT = os.path.expanduser("~/.closecrab/app-files")
KEEP_DAYS = 30
KEEP_BYTES = 5 * 1024 ** 3
PRUNE_INTERVAL = 6 * 3600
#: 收到一半的（`.incoming/` 里）超过这么久就当丢了，裁剪时删。
INCOMING_STALE = 3600

IMAGE_MAX_BYTES = 20 * 1024 * 1024
FILE_MAX_BYTES = 50 * 1024 * 1024
MAX_ATTS = 9
TEXT_MAX_CHARS = 2000            # 同 channels/app/protocol._CHAT_MAX_CHARS
POST_WAIT = 30.0                 # cc.post 最多等附件到齐这么久（App 侧 RPC 超时 40 秒）

THUMB_EDGE = 512
THUMB_MAX_BYTES = 50_000
#: Claude 认的四种图片格式（Pillow 的 format 名）。别的格式另存一份 model.jpg 给模型，原件留着。
MODEL_FORMATS = {"JPEG", "PNG", "GIF", "WEBP"}
_MIME_BY_FORMAT = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}
AV_EXTS = {".ogg", ".mp3", ".wav", ".m4a", ".flac", ".aac", ".mp4", ".webm", ".mov"}

_META = "meta.json"
_THUMB = "thumb.jpg"
_MODEL = "model.jpg"
_RESERVED = {_META, _THUMB, _MODEL}
_INCOMING = ".incoming"

_room_name: Optional[str] = None
_lock = threading.Lock()
_send_tasks: set = set()
_pruner: Optional[threading.Thread] = None

# HEIC：装了 pillow_heif 就能读（转一份 model.jpg 给模型、出缩略图），没装就当普通文件。
try:  # pragma: no cover —— 取决于机器上装没装
    import pillow_heif as _heif
    _heif.register_heif_opener()
except Exception:  # noqa: BLE001
    log.debug("pillow_heif 不可用，HEIC 图片不能解码", exc_info=True)
    _heif = None


# ── 房间 / id / 名字 ─────────────────────────────────────────────────────

def configure(room: str, *, start_pruner: bool = True) -> None:
    """LiveKit 通道连上房间时调：附件存到哪个房间的目录（跟影子同一个房间名），顺手裁一次。"""
    global _room_name, _pruner
    _room_name = room if (room and ROOM_RE.match(room)) else None
    if not start_pruner or _room_name is None:
        return
    with _lock:
        if _pruner is not None and _pruner.is_alive():
            return

        def _loop() -> None:
            while True:
                try:
                    prune()
                except Exception:  # noqa: BLE001
                    log.warning("附件仓库定时裁剪失败", exc_info=True)
                time.sleep(PRUNE_INTERVAL)

        _pruner = threading.Thread(target=_loop, daemon=True, name="app-files-prune")
        _pruner.start()


def room_name() -> Optional[str]:
    """附件存在哪个房间：LiveKit 通道配过的那个；没配过就跟聊天影子的房间走（它在 `livekit.room.start` 时就定了）。"""
    if _room_name:
        return _room_name
    try:
        from . import chat_shadow as app_chat_shadow
        s = app_chat_shadow.get()
        if s is not None and ROOM_RE.match(s.room or ""):
            return s.room
    except Exception:  # noqa: BLE001
        log.debug("从聊天影子取房间名失败，退回默认规则", exc_info=True)
    return None


def valid_id(x) -> bool:  # noqa: ANN001
    return isinstance(x, str) and REF_RE.match(x) is not None


def new_id(prefix: str = "f") -> str:
    return f"{prefix}{uuid.uuid4().hex[:20]}"


_BAD_NAME_CHARS = re.compile(r"[\x00-\x1f\x7f/\\\[\]()<>]")


def sanitize_name(name: str, fallback: str = "file") -> str:
    """App / bot 给的文件名 → 落盘用的名字：只取最后一段、去掉控制符和会搅乱
    `[Attached …: 名 (saved at …)]` 那行的括号、截到 120 字符。空的、`.` 开头的、跟保留名撞的加前缀。"""
    n = os.path.basename(str(name or "").replace("\\", "/")).strip()
    n = _BAD_NAME_CHARS.sub("_", n)
    n = re.sub(r"\s+", " ", n).strip(" .")
    if not n:
        n = fallback
    if len(n) > 120:
        root, ext = os.path.splitext(n)
        n = root[: 120 - len(ext[:16])] + ext[:16]
    if n in _RESERVED or n.startswith("."):
        n = "_" + n
    return n


def _room_dir(room: Optional[str] = None, root: Optional[str] = None) -> Optional[str]:
    room = room or room_name()
    if not room or not ROOM_RE.match(room):
        return None
    return os.path.join(root or FILES_ROOT, room)


def _att_dir(att_id: str, room: Optional[str] = None, root: Optional[str] = None) -> Optional[str]:
    d = _room_dir(room, root)
    if d is None or not valid_id(att_id):
        return None
    return os.path.join(d, att_id)


def guess_mime(name: str, given: str = "") -> str:
    g = (given or "").split(";")[0].strip().lower()
    if re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", g or ""):
        return g
    return mimetypes.guess_type(name or "")[0] or "application/octet-stream"


# ── 图片：探测、缩略图、给模型的那份 ───────────────────────────────────────

def _probe_image(path: str):
    """Pillow 打得开就返回 `(format, w, h)`（按 EXIF 方向转正后的尺寸），打不开 None。"""
    try:
        from PIL import Image, ImageOps
        with Image.open(path) as im:
            fmt = (im.format or "").upper()
            im2 = ImageOps.exif_transpose(im)
            w, h = im2.size
        return fmt, int(w), int(h)
    except Exception:  # noqa: BLE001
        log.debug("读图片尺寸 / 格式失败，按非图片处理", exc_info=True)
        return None


def _rgb(im):  # noqa: ANN001
    from PIL import Image
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        return bg
    return im.convert("RGB")


def _make_thumb(src: str, dst: str) -> bool:
    """长边 512 的 JPEG，压到 ≤ 50 KB（先降质量，再缩尺寸）。"""
    try:
        import io
        from PIL import Image, ImageOps
        with Image.open(src) as im:
            im.seek(0)
            im = _rgb(ImageOps.exif_transpose(im))
        edge = THUMB_EDGE
        while edge >= 64:
            t = im.copy()
            t.thumbnail((edge, edge))
            for q in (80, 70, 60, 50, 40):
                buf = io.BytesIO()
                t.save(buf, "JPEG", quality=q, optimize=True)
                if buf.tell() <= THUMB_MAX_BYTES:
                    with open(dst, "wb") as f:
                        f.write(buf.getvalue())
                    return True
            edge = int(edge * 0.75)
        return False
    except Exception as e:  # noqa: BLE001
        log.warning("缩略图生成失败 %s: %s", os.path.basename(src), e)
        return False


def _make_model_copy(src: str, dst: str) -> bool:
    try:
        from PIL import Image, ImageOps
        with Image.open(src) as im:
            im.seek(0)
            _rgb(ImageOps.exif_transpose(im)).save(dst, "JPEG", quality=90)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("转 JPEG 给模型失败 %s: %s", os.path.basename(src), e)
        return False


# ── 落一个附件 ────────────────────────────────────────────────────────────

def _finalize(tmpdir: str, file_name: str, *, att_id: str, kind_hint: str, mime: str,
              src: str, cap: str = "", w=None, h=None, room: Optional[str] = None,  # noqa: ANN001
              root: Optional[str] = None, now: Optional[float] = None) -> Optional[dict]:
    """`tmpdir/<file_name>` 已经写好：探测、缩略图、写 meta，整目录改名到 `<房间>/<att id>`。
    同一个 id 已经在了（重传 / 竞争）就丢掉这份、返回已有的那份。"""
    path = os.path.join(tmpdir, file_name)
    size = os.path.getsize(path)
    kind = kind_hint if kind_hint in KINDS else (
        "image" if os.path.splitext(file_name)[1].lower() in IMAGE_EXTS else "file")
    meta = {"v": 1, "id": att_id, "kind": kind, "name": file_name, "mime": mime, "size": size,
            "src": src, "ts": round(time.time() if now is None else now, 3), "file": file_name}
    if cap:
        meta["cap"] = str(cap)[:200]
    if kind == "image":
        probe = _probe_image(path)
        if probe is None:
            meta["kind"] = "file"           # 说是图、其实打不开：当普通文件，不给模型说成图
        else:
            fmt, pw, ph = probe
            meta["w"], meta["h"] = pw, ph
            if fmt in _MIME_BY_FORMAT and meta["mime"] in ("", "application/octet-stream"):
                meta["mime"] = _MIME_BY_FORMAT[fmt]
            if fmt not in MODEL_FORMATS and _make_model_copy(path, os.path.join(tmpdir, _MODEL)):
                meta["model"] = _MODEL
            if _make_thumb(path, os.path.join(tmpdir, _THUMB)):
                meta["thumb"] = True
    with open(os.path.join(tmpdir, _META), "w") as f:
        _json.dump(meta, f, ensure_ascii=False)
    dst = _att_dir(att_id, room, root)
    if dst is None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None
    try:
        os.rename(tmpdir, dst)
    except OSError:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return find_meta(att_id, room=room, root=root)
    meta["_dir"] = dst
    try:
        prune(root=root, now=now)
    except Exception:  # noqa: BLE001
        log.warning("附件仓库裁剪失败", exc_info=True)
    return meta


def _new_tmpdir(room: Optional[str], root: Optional[str], att_id: str) -> Optional[str]:
    d = _room_dir(room, root)
    if d is None:
        return None
    inc = os.path.join(d, _INCOMING)
    os.makedirs(inc, exist_ok=True)
    tmp = os.path.join(inc, f"{att_id}.{uuid.uuid4().hex[:8]}")
    os.makedirs(tmp)
    return tmp


class Upload:
    """收一个 `cc.file.up` 字节流：边收边写盘（`.incoming/` 下），超上限就停写、删掉、**接着读完**。

    在 livekit loop 里逐块 `write()`（每块不到 15 KB，同步写盘够快）；读完调 `finish()`
    （阻塞：探测 / 缩略图，放 executor）。"""

    def __init__(self, att_id: str, name: str, mime: str, kind: str, *,
                 room: Optional[str] = None, root: Optional[str] = None,
                 w=None, h=None):  # noqa: ANN001
        self.att_id = att_id
        self.kind = kind if kind in KINDS else "file"
        self.limit = IMAGE_MAX_BYTES if self.kind == "image" else FILE_MAX_BYTES
        self.name = sanitize_name(name, fallback=("image.jpg" if self.kind == "image" else "file"))
        self.mime = guess_mime(self.name, mime)
        self.room, self.root = room, root
        self.size = 0
        self.over = False
        self.failed = False
        self._tmp = None
        self._f = None
        try:
            self._tmp = _new_tmpdir(room, root, att_id) if valid_id(att_id) else None
            if self._tmp is None:
                self.failed = True
            else:
                self._f = open(os.path.join(self._tmp, self.name), "wb")
        except OSError as e:
            log.warning("附件落盘准备失败 %s: %s", att_id, e)
            self.failed = True

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.over or self.failed:
            return
        if self.size > self.limit:
            self.over = True
            self._drop()
            return
        try:
            self._f.write(chunk)
        except OSError as e:
            log.warning("附件写盘失败 %s: %s", self.att_id, e)
            self.failed = True
            self._drop()

    def _drop(self) -> None:
        try:
            if self._f is not None:
                self._f.close()
        except OSError:
            pass
        self._f = None
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    def abort(self) -> None:
        self._drop()

    def finish(self, src: str = "app") -> tuple[str, Optional[dict]]:
        """【阻塞】返回 `(ack 状态, meta)`。"""
        if self.over:
            return "too_big", None
        if self.failed or self._f is None:
            self._drop()
            return "failed", None
        try:
            self._f.close()
            self._f = None
            if self.size <= 0:
                self._drop()
                return "failed", None
            meta = _finalize(self._tmp, self.name, att_id=self.att_id, kind_hint=self.kind,
                             mime=self.mime, src=src, room=self.room, root=self.root)
            self._tmp = None
            return ("ok", meta) if meta else ("failed", None)
        except Exception as e:  # noqa: BLE001
            log.warning("附件收尾失败 %s: %s", self.att_id, e)
            self._drop()
            return "failed", None


def import_file(src_path: str, *, src: str, name: str = "", cap: str = "", att_id: str = "",
                link: bool = False, room: Optional[str] = None, root: Optional[str] = None,
                now: Optional[float] = None) -> Optional[dict]:
    """【阻塞】把服务器上已有的一个文件登记进仓库（bot 的 `<send-file>`、飞书收到的图）。返回 meta，失败 None。

    `link=True` 先试硬链接（飞书 /tmp 那份之后可能被清，链接住就不怕），不行再拷。永远不抛。"""
    try:
        att_id = att_id or new_id()
        nm = sanitize_name(name or os.path.basename(src_path))
        tmp = _new_tmpdir(room, root, att_id)
        if tmp is None:
            return None
        dst = os.path.join(tmp, nm)
        done = False
        if link:
            try:
                os.link(src_path, dst)
                done = True
            except OSError:
                pass
        if not done:
            shutil.copyfile(src_path, dst)
        return _finalize(tmp, nm, att_id=att_id, kind_hint="", mime=guess_mime(nm), src=src, cap=cap,
                         room=room, root=root, now=now)
    except Exception as e:  # noqa: BLE001
        log.warning("登记附件失败 %s: %s", os.path.basename(str(src_path)), e)
        return None


# ── 找 / 读 ──────────────────────────────────────────────────────────────

def find_meta(att_id: str, *, room: Optional[str] = None, root: Optional[str] = None,
              now: Optional[float] = None) -> Optional[dict]:
    """att id → meta（带一个内部键 `_dir`）；没有 / 超过 30 天 / 原件不在返回 None。"""
    d = _att_dir(att_id, room, root)
    if d is None:
        return None
    try:
        with open(os.path.join(d, _META)) as f:
            meta = _json.load(f)
    except (OSError, ValueError):
        return None
    cutoff = (time.time() if now is None else now) - KEEP_DAYS * 86400
    if float(meta.get("ts") or 0) < cutoff:
        return None
    if not os.path.isfile(os.path.join(d, str(meta.get("file") or ""))):
        return None
    meta["_dir"] = d
    return meta


def model_path(meta: dict) -> str:
    """给 worker 的绝对路径：不是模型认的格式就给那份 model.jpg。"""
    return os.path.join(meta["_dir"], meta.get("model") or meta["file"])


def public_att(meta: dict) -> dict:
    """发给 App / 进影子的那几个键（设计 §2.2 `cc.line.atts`）。**没有路径**。"""
    a = {"id": meta["id"], "kind": meta["kind"], "name": meta["name"],
         "mime": meta.get("mime") or "application/octet-stream", "size": int(meta.get("size") or 0)}
    for k in ("w", "h"):
        if isinstance(meta.get(k), int):
            a[k] = meta[k]
    if meta.get("cap"):
        a["cap"] = meta["cap"]
    return a


def load(att_id: str, variant: str, *, room: Optional[str] = None,
         root: Optional[str] = None) -> tuple[str, Optional[tuple[bytes, str, str]]]:
    """【阻塞】`cc.file.get` 的取数：返回 `(状态, (字节, mime, 名字))`。状态 ok / expired / bad_request。"""
    if not valid_id(att_id) or variant not in VARIANTS:
        return "bad_request", None
    meta = find_meta(att_id, room=room, root=root)
    if meta is None:
        return "expired", None
    if variant == "thumb":
        if not meta.get("thumb"):
            return "bad_request", None   # 只有图片有缩略图
        p, mime, name = os.path.join(meta["_dir"], _THUMB), "image/jpeg", f"{att_id}-thumb.jpg"
    else:
        p, mime, name = os.path.join(meta["_dir"], meta["file"]), meta.get("mime") or "application/octet-stream", meta["name"]
    try:
        with open(p, "rb") as f:
            return "ok", (f.read(), mime, name)
    except OSError:
        return "expired", None


# ── 裁剪 ─────────────────────────────────────────────────────────────────

def prune(*, root: Optional[str] = None, now: Optional[float] = None,
          keep_days: Optional[float] = None, keep_bytes: Optional[int] = None) -> int:
    """删超过 30 天的、总量超过 5 GiB 的（整个 FILES_ROOT 一起算，从最旧删起），和收了一半丢下的。返回删了几个附件。"""
    root = root or FILES_ROOT
    now = time.time() if now is None else now
    keep_days = KEEP_DAYS if keep_days is None else keep_days
    keep_bytes = KEEP_BYTES if keep_bytes is None else keep_bytes
    cutoff = now - keep_days * 86400
    atts = []   # (ts, bytes, dir)
    try:
        rooms = [e.path for e in os.scandir(root) if e.is_dir(follow_symlinks=False)]
    except OSError:
        return 0
    for rd in rooms:
        try:
            entries = list(os.scandir(rd))
        except OSError:
            continue
        for e in entries:
            if not e.is_dir(follow_symlinks=False):
                continue
            if e.name == _INCOMING:
                for inc in _safe_scandir(e.path):
                    try:
                        if now - inc.stat(follow_symlinks=False).st_mtime > INCOMING_STALE:
                            shutil.rmtree(inc.path, ignore_errors=True)
                    except OSError:
                        pass
                continue
            ts = None
            try:
                with open(os.path.join(e.path, _META)) as f:
                    ts = float(_json.load(f).get("ts") or 0)
            except (OSError, ValueError):
                try:
                    ts = e.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
            size = 0
            for f in _safe_scandir(e.path):
                try:
                    size += f.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
            atts.append((ts, size, e.path))
    atts.sort(reverse=True)            # 新的在前
    total, full, drop = 0, False, []
    for ts, size, path in atts:
        # 一旦超了总量，更旧的一律删（留下的永远是「最近的连续一段」，同 app_audio.prune）
        full = full or total + size > keep_bytes
        if full or ts < cutoff:
            drop.append(path)
        else:
            total += size
    for p in drop:
        shutil.rmtree(p, ignore_errors=True)
    if drop:
        log.info("附件仓库裁掉 %d 个（留 %d 个 %.1f MB）", len(drop), len(atts) - len(drop), total / 1e6)
    return len(drop)


def _safe_scandir(p: str):
    try:
        return list(os.scandir(p))
    except OSError:
        return []


# ── 交给 worker 的正文 / 给人看的兜底文字 ──────────────────────────────────

def attached_line(meta: dict, *, native_av: bool = True) -> str:
    """`[Attached image: 名 (saved at 绝对路径)]` / `[Attached file: …]` —— 跟飞书逐字一致（设计 §2.1）。
    音视频且后端不吃原生音视频时追加飞书那段 [NOTE]（照搬 host 的 `_handle_message_async`）。"""
    word = "image" if meta["kind"] == "image" else "file"
    line = f"[Attached {word}: {meta['name']} (saved at {model_path(meta)})]"
    if word == "file" and not native_av and os.path.splitext(meta["name"])[1].lower() in AV_EXTS:
        line += (" [NOTE: the current backbone model has no native "
                 "audio/video understanding — do NOT call "
                 "read_multimodal on this file; tell the user the "
                 "backend must be switched to a Gemini model first.]")
    return line


def header_suffix(atts: list[dict]) -> str:
    """头部 `[from: CloseCrab App]` 后面那段：` · 图片 N 张` / ` · 文件 N 个`。"""
    n_img = sum(1 for a in atts if a.get("kind") == "image")
    n_file = len(atts) - n_img
    s = ""
    if n_img:
        s += f" · 图片 {n_img} 张"
    if n_file:
        s += f" · 文件 {n_file} 个"
    return s


# 兜底文字只用三种写法：「[图片] ×N」「[图片] 名」「[文件] 名」（设计 §8 第 6 条：App 靠它们把标签
# 从说明里去掉，换别的写法标签就漏进说明）。

def human_text(atts: list[dict], text: str = "") -> str:
    """影子 / `lk.transcription` / 飞书回显里的人话兜底：「[图片] ×3 帮我看看这个报错」。没有路径。
    一张图写「[图片] 名」，多张「[图片] ×N」；文件每个一段「[文件] 名」。"""
    imgs = [a for a in atts if a.get("kind") == "image"]
    files = [a for a in atts if a.get("kind") != "image"]
    parts = []
    if len(imgs) == 1:
        parts.append(f"[图片] {imgs[0].get('name', '')}".rstrip())
    elif imgs:
        parts.append(f"[图片] ×{len(imgs)}")
    for f in files:
        parts.append(f"[文件] {f.get('name', '')}".rstrip())
    t = (text or "").strip()
    if t:
        parts.append(t)
    return " ".join(parts)


def bot_line_text(atts: list[dict]) -> str:
    """bot 发的那一行 `ccf-` 的兜底文字：每个附件一行「[图片] chart.png」，有说明另起一行跟在后面
    （App 去掉「[图片] 名」后剩下的说明照常画成文字）。"""
    out = []
    for a in atts:
        out.append(f"{'[图片]' if a.get('kind') == 'image' else '[文件]'} {a.get('name', '')}".rstrip())
        if a.get("cap"):
            out.append(str(a["cap"]))
    return "\n".join(out)


# ── 飞书标记：`[Attached image|file: 名 (saved at 路径)]` ─────────────────────

#: 跟 App `CCChatText.attachments` 认的同一种格式。后面可能跟飞书那段 [NOTE: …]，一并吃掉（那是写给模型的）。
MARKER_RE = re.compile(
    r"\[Attached (image|file): ([^\]\n]*?) \(saved at (/[^)\n]+)\)\]"
    r"(?:\s*\[NOTE: [^\]\n]*\])?")
_FAILED_IMG_RE = re.compile(r"\[Failed to download image: [^\]\n]*\]")


def scrub_markers(text: str) -> tuple[str, int]:
    """只抹路径、不登记（一次性清理脚本、影子兜底用）：标记换成「[图片] 名」/「[文件] 名」。返回 `(新文字, 换了几处)`。"""
    n = 0

    def _sub(m):  # noqa: ANN001
        nonlocal n
        n += 1
        word, name = m.group(1), sanitize_name(m.group(2).strip())
        ext = os.path.splitext(name)[1].lower()
        if word == "image" or ext in IMAGE_EXTS:
            return f"[图片] {name}"
        return f"[文件] {name}"

    out = MARKER_RE.sub(_sub, text or "")
    out, k = _FAILED_IMG_RE.subn("[图片下载失败]", out)
    return out, n + k


def register_markers(text: str, *, src: str = "feishu", room: Optional[str] = None,
                     root: Optional[str] = None) -> tuple[str, list[dict]]:
    """【阻塞】把一行里的附件标记登记进仓库：返回 `(给人看的文字, atts)`。**路径不出服务器**：
    登记不了（文件已经没了）也照样把路径抹掉，只是没有 att。"""
    atts: list[dict] = []

    def _sub(m):  # noqa: ANN001
        word, name, path = m.group(1), m.group(2).strip(), m.group(3)
        meta = None
        if room_name() or room:
            if os.path.isfile(path):
                meta = import_file(path, src=src, name=name, link=True, room=room, root=root)
        if meta is not None:
            atts.append(public_att(meta))
            return f"[图片] {meta['name']}" if meta["kind"] == "image" else f"[文件] {meta['name']}"
        nm = sanitize_name(name)
        return f"[图片] {nm}" if (word == "image" or os.path.splitext(nm)[1].lower() in IMAGE_EXTS) \
            else f"[文件] {nm}"

    out = MARKER_RE.sub(_sub, text or "")
    out = _FAILED_IMG_RE.sub("[图片下载失败]", out)
    return out, atts


def has_marker(text: str) -> bool:
    return bool(text) and ("[Attached " in text or "[Failed to download image:" in text)


# ── 载荷 ─────────────────────────────────────────────────────────────────

def dumps(obj) -> str:  # noqa: ANN001
    return _json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def ack_payload(att_id: str, status: str, size: Optional[int] = None) -> bytes:
    d: dict = {"v": 1, "id": att_id, "status": status}
    if size is not None and status == "ok":
        d["size"] = int(size)
    return dumps(d).encode("utf-8")


def line_atts_payload(seg_id: str, atts: list[dict]) -> bytes:
    return dumps({"v": 1, "id": seg_id, "atts": atts}).encode("utf-8")


# ── 发给 App ─────────────────────────────────────────────────────────────

async def send_variant(room, dest: list[str], att_id: str, variant: str, got=None) -> bool:  # noqa: ANN001
    """【livekit loop】用字节流 `cc.file` 把一个附件的缩略图 / 原件发给 `dest`。失败只记 warning。
    `got`：调用方已经读出来的 `(字节, mime, 名字)`，不给就现读。"""
    if not dest:
        return False
    if got is None:
        status, got = await asyncio.get_running_loop().run_in_executor(None, lambda: load(att_id, variant))
        if status != "ok" or got is None:
            return False
    data, mime, name = got
    try:
        writer = await room.local_participant.stream_bytes(
            name, total_size=len(data), mime_type=mime,
            attributes={"id": att_id, "variant": variant},
            destination_identities=list(dest), topic=FILE_TOPIC)
        for i in range(0, len(data), 256 * 1024):
            await writer.write(data[i:i + 256 * 1024])
        await writer.aclose()
    except Exception as e:  # noqa: BLE001
        log.warning("cc.file 发送失败 %s/%s: %s", att_id, variant, e)
        return False
    log.info("cc.file 已发 %s/%s → %d 个 App: %d KB", att_id, variant, len(dest), len(data) // 1024)
    return True


async def publish_atts_line(room, seg_id: str, line: str, atts: list[dict], dest: list[str],  # noqa: ANN001
                            extra: Optional[dict] = None) -> None:
    """【livekit loop】一行带附件的：`cc.line.atts` → `lk.transcription` → 每张图的缩略图。
    `dest` 为空就什么都不发（没有在线的 App）。"""
    if not dest:
        return
    lp = room.local_participant
    try:
        await lp.publish_data(line_atts_payload(seg_id, atts), reliable=True,
                              topic=LINE_ATTS_TOPIC, destination_identities=list(dest))
    except Exception as e:  # noqa: BLE001
        log.warning("cc.line.atts 发送失败 %s: %s", seg_id, e)
    try:
        await lp.send_text(line, topic="lk.transcription", destination_identities=list(dest),
                           attributes={"lk.transcription_final": "true", "lk.segment_id": seg_id,
                                       **(extra or {})})
    except Exception as e:  # noqa: BLE001
        log.warning("附件行发 App 失败 %s: %s", seg_id, e)
    for a in atts:
        if a.get("kind") == "image":
            await send_variant(room, dest, a["id"], "thumb")


def parse_get(payload) -> Optional[tuple[str, str]]:  # noqa: ANN001
    try:
        req = _json.loads(payload or "{}")
    except Exception:  # noqa: BLE001
        log.debug("App 文件请求 JSON 解析失败，按坏请求处理", exc_info=True)
        return None
    if not isinstance(req, dict):
        return None
    att_id, variant = req.get("id"), req.get("variant", "full")
    if not valid_id(att_id) or variant not in VARIANTS:
        return None
    return att_id, variant


def register_get_rpc(room) -> None:  # noqa: ANN001
    """在房间连接上注册 `cc.file.get`（照 `app_audio.register_audio_rpc`）：先回执，再用字节流发给调用方一个人。

    预期调用方：App 点开图片 / 文件卡片、本地没有时（`CCFileStore`）；补拉出来的行要缩略图时也用它。"""
    async def _get(data) -> str:  # noqa: ANN001
        req = parse_get(getattr(data, "payload", ""))
        if req is None:
            return dumps({"ok": False, "error": "bad_request"})
        att_id, variant = req
        caller = str(getattr(data, "caller_identity", "") or "")
        loop = asyncio.get_running_loop()
        status, got = await loop.run_in_executor(None, lambda: load(att_id, variant))
        if status != "ok" or got is None or not caller:
            log.info("cc.file.get %s/%s → %s (from=%s)", att_id, variant, status, caller or "?")
            return dumps({"ok": False, "id": att_id, "variant": variant,
                          "error": status if status != "ok" else "expired"})
        data_, mime, _name = got
        task = loop.create_task(send_variant(room, [caller], att_id, variant, got))
        _send_tasks.add(task)
        task.add_done_callback(_send_tasks.discard)
        return dumps({"ok": True, "id": att_id, "variant": variant, "mime": mime, "bytes": len(data_)})

    try:
        room.local_participant.register_rpc_method(GET_RPC, _get)
        log.info("附件取回 RPC 已注册: %s", GET_RPC)
    except Exception:
        log.exception("注册 RPC 失败: %s", GET_RPC)


if __name__ == "__main__":  # 手动裁一次：python3 -m closecrab.app.files
    logging.basicConfig(level=logging.INFO)
    print(f"裁掉 {prune()} 个")
