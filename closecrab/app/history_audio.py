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

"""历史聊天行的音频按需取回 —— `cc.audio` RPC ＋ 字节流（2026-12-10）。

Chris 12-10：后上线的 App 用 `cc.history` 补出来的语音行只有文字，**音频也要能在新设备上播**。
影子（`app_chat_shadow`）里只记文字和编号（`voice_ref` ＝ App 的 clip id、`ccr-<fid>`），
音频不进 Firestore；这里负责「按编号把音频找出来、点了才发过去」。

## 两种音频

    kind=voice  App 按住说话的原件。收到时（`channels/livekit.py` 的 `_voice_to_bot`，转写成功的那段）
                原样存一份到 `VOICE_ROOT/<房间>/<clip id>.<后缀>` —— **文件名就是索引**，不另建表。
                跟 `~/voice-regression/audio` 那份 STT 复盘语料（只留 20 段、按序号命名）是两回事。
    kind=reply  bot 念的回复。播放器本来就把整段 PCM 落在 `/tmp/jarvis-tts-buf/<fid>.pcm`
                （重播缓存，`discord_voice_sidecar._maybe_gc_buf` 保留 7 天，/tmp 重启也会清）。
                取的时候现编成 ALAC m4a（跟 `cc.reply-audio` 同一个编码函数，无损）。缓存没了就是「不可用」。

## 保留（voice 原件，跟影子一致）

最近 **30 天且最多 2000 段**，另加总量 **1 GiB** 封顶（三条谁先到按谁删，删最旧的）。
每存一段顺手裁一次。磁盘占用估算：手机录 AAC 64 kbps ≈ 8 KB/s，一句 10 秒 ≈ 80 KB，
2000 段 ≈ 160 MB；最坏（每段都录满前台上限 120 秒 ≈ 1 MB）会撞 1 GiB 那条，按它裁 ——
所以**这个目录最多 1 GiB**。

## 协议

RPC `cc.audio`（注册在 `<房间>-speaker` 上，App 调）：入参 `{"kind": "voice"|"reply", "ref": "<clip id 或 fid>"}`。
- 找得到：回 `{"ok": true, "kind", "ref", "mime", "bytes"}`，**然后**用字节流把整段发给调用方：
  topic `cc.audio`，名字 `<ref><后缀>`，attributes `kind` / `ref` / `mime`，`destination_identities = [调用方]`。
- 找不到 / 过期：`{"ok": false, "kind", "ref", "error": "expired"}`；参数不对 `error: "bad_request"`。
- **这段回复从来没合成成功**（2026-12-16）：`{"ok": false, "kind": "reply", "ref", "error": "not_synthesized",
  "can_regen": true}`。以前也回 `expired`，App 上写「音频已过期」—— 误导：不是过期，是根本没合成出来
  （例：Gemini 对太短的首批回 0 字节、兜底也没救回来，按 12-15 的规矩不推半截、重播缓存删掉）。
  合成失败时 sidecar 调 `note_unsynthesized` 记一笔（`UNSYNTH_DIR/<fid>.json`，带原文，留 7 天），
  `cc.audio` 据此分清；记录过了 7 天（跟重播缓存同寿）就回 `expired`。老 App 不认这个错误码 → 当「没取到」处理。

RPC `cc.audio.regen`（2026-12-16）：入参同 `cc.audio`（只收 `kind = "reply"`）。让服务端拿记下的原文**现合成一次**：
- 立刻回 `{"ok": true, "kind", "ref", "pending": true}`（合成要几秒到几十秒，RPC 等不了），合成完整了写进
  重播缓存、清掉记录，再用跟 `cc.audio` **同一个字节流**（topic `cc.audio`）发给调用方；合成不全就什么都不发，
  App 等超时回到「语音没生成」。
- 重播缓存本来就在：等同 `cc.audio`（回 ok ＋ 字节数，马上发）。没有记录（不知道原文）：`expired`。

RPC 回包 15 KiB 装不下音频，所以音频走字节流、RPC 只回执（跟 `cc.voice` 不回执是反过来的原因）。
音频**不进 Firestore**。不在这一层鉴权（同 `cc.playback.*`：能进房间就是拿过 bot 签的 token）。
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import os
import re
import shutil
import threading
import time
from typing import Optional

log = logging.getLogger("closecrab.voice.app_audio")

AUDIO_RPC = "cc.audio"
AUDIO_TOPIC = "cc.audio"
KINDS = ("voice", "reply")

#: clip id / fid 只许字母数字下划线连字符（跟 `_REPLY_AUDIO_FID_RE`、sidecar `_FID_RE` 同一条），顺带防路径穿越。
REF_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")
#: 房间名（单级目录名）：允许中文等 Unicode，禁路径分隔符、控制字符及点开头。
ROOM_RE = re.compile(r"^[^/\\\x00-\x1f\x7f.][^/\\\x00-\x1f\x7f]{0,63}$")

VOICE_ROOT = os.path.expanduser("~/.closecrab/app-voice")
KEEP_MAX = 2000
KEEP_DAYS = 30
KEEP_BYTES = 1024 * 1024 * 1024
#: 单段上限跟收 `cc.voice` 时一样（`channels/livekit._VOICE_MAX_BYTES`）。
VOICE_MAX_BYTES = 5 * 1024 * 1024

#: 回复音频的重播缓存（`player._BUF_DIR` / sidecar `_BUF_DIR`，三处同一个目录）。
REPLY_BUF_DIR = "/tmp/jarvis-tts-buf"

_MIME_BY_SUFFIX = {
    ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".wav": "audio/wav",
    ".webm": "audio/webm", ".mp3": "audio/mpeg", ".flac": "audio/flac",
}

#: 没合成出来的回复（12-16）：一个 fid 一个小 JSON（`{"text", "why", "ts"}`），留 7 天（跟重播缓存同寿）、最多 500 个。
UNSYNTH_DIR = os.path.expanduser("~/.closecrab/reply-unsynth")
UNSYNTH_KEEP_DAYS = 7
UNSYNTH_KEEP_MAX = 500
REGEN_RPC = "cc.audio.regen"

_room_name: Optional[str] = None
_lock = threading.Lock()
_send_tasks: set = set()     # 发字节流的 task，留强引用防被 GC


def configure(room: str) -> None:
    """`livekit_out.start` 调：原件存到哪个房间的目录（跟影子同一个房间名）。"""
    global _room_name
    _room_name = room or None


def _voice_dir(room: Optional[str] = None, root: Optional[str] = None) -> Optional[str]:
    room = room or _room_name
    if not room or not ROOM_RE.match(room):
        return None
    return os.path.join(root or VOICE_ROOT, room)


def valid_ref(ref) -> bool:  # noqa: ANN001
    return isinstance(ref, str) and REF_RE.match(ref) is not None


# ── voice 原件：存、找、裁 ────────────────────────────────────────────────

def save_voice(clip_id: str, src_path: str, *, room: Optional[str] = None,
               root: Optional[str] = None, now: Optional[float] = None) -> Optional[str]:
    """【阻塞，放 executor】把 App 发来的一段按 clip id 存一份，顺手裁剪。返回存下的路径，失败 / 不存返回 None。

    没配置房间（这个 bot 没开 LiveKit）、clip id 不合法（老版 App 不带 id）、文件太大都不存。永远不抛。
    """
    try:
        d = _voice_dir(room, root)
        if d is None or not valid_ref(clip_id):
            return None
        size = os.path.getsize(src_path)
        if size <= 0 or size > VOICE_MAX_BYTES:
            return None
        suffix = os.path.splitext(src_path)[1].lower()
        if suffix not in _MIME_BY_SUFFIX:
            suffix = ".m4a"
        os.makedirs(d, exist_ok=True)
        with _lock:
            for old in _matches(d, clip_id):      # 同一个 clip 再存（重发）：后到的覆盖
                try:
                    os.unlink(old)
                except OSError:
                    pass
            dst = os.path.join(d, clip_id + suffix)
            tmp = dst + ".part"
            shutil.copyfile(src_path, tmp)
            os.replace(tmp, dst)
            prune(d, now=now)
        return dst
    except Exception as e:  # noqa: BLE001 —— 旁路，不影响转写和对话
        log.warning("App 语音原件存档失败 clip=%s: %s", clip_id, e)
        return None


def _matches(d: str, clip_id: str) -> list[str]:
    try:
        return [os.path.join(d, n) for n in os.listdir(d)
                if os.path.splitext(n)[0] == clip_id and os.path.splitext(n)[1] in _MIME_BY_SUFFIX]
    except OSError:
        return []


def find_voice(clip_id: str, *, room: Optional[str] = None, root: Optional[str] = None,
               now: Optional[float] = None) -> Optional[str]:
    """clip id → 原件路径；没有 / 超过 30 天返回 None。"""
    d = _voice_dir(room, root)
    if d is None or not valid_ref(clip_id):
        return None
    cutoff = (time.time() if now is None else now) - KEEP_DAYS * 86400
    for p in _matches(d, clip_id):
        try:
            if os.path.getmtime(p) >= cutoff and os.path.getsize(p) > 0:
                return p
        except OSError:
            continue
    return None


def prune(d: str, *, now: Optional[float] = None, keep_max: Optional[int] = None,
          keep_days: Optional[float] = None, keep_bytes: Optional[int] = None) -> int:
    """删掉超过 30 天的、超过 2000 段的、总量超过 1 GiB 的（都从最旧删起）。返回删了几个。"""
    now = time.time() if now is None else now
    keep_max = KEEP_MAX if keep_max is None else keep_max
    keep_days = KEEP_DAYS if keep_days is None else keep_days
    keep_bytes = KEEP_BYTES if keep_bytes is None else keep_bytes
    cutoff = now - keep_days * 86400
    files = []
    try:
        with os.scandir(d) as it:
            for e in it:
                if not e.is_file(follow_symlinks=False):
                    continue
                if os.path.splitext(e.name)[1] not in _MIME_BY_SUFFIX:
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                files.append((st.st_mtime, st.st_size, e.path))
    except OSError:
        return 0
    files.sort(reverse=True)            # 新的在前
    keep, drop, total, full = [], [], 0, False
    for mtime, size, path in files:
        # 一旦超了条数 / 总量，更旧的一律删（不拿更小的老文件去填缝 —— 留下的永远是「最近的连续一段」）
        full = full or len(keep) >= keep_max or total + size > keep_bytes
        if full or mtime < cutoff:
            drop.append(path)
        else:
            keep.append(path)
            total += size
    n = 0
    for p in drop:
        try:
            os.unlink(p)
            n += 1
        except OSError:
            pass
    if n:
        log.info("App 语音原件裁掉 %d 段（留 %d 段 %.1f MB）", n, len(keep), total / 1e6)
    return n


# ── reply：从播放器重播缓存现编 ─────────────────────────────────────────

def find_reply_pcm(fid: str, *, buf_dir: Optional[str] = None) -> Optional[str]:
    if not valid_ref(fid):
        return None
    p = os.path.join(buf_dir or REPLY_BUF_DIR, f"{fid}.pcm")
    try:
        return p if os.path.getsize(p) > 0 else None
    except OSError:
        return None


def load(kind: str, ref: str) -> Optional[tuple[bytes, str, str]]:
    """【阻塞，放 executor】按 kind / ref 取音频。返回 `(字节, mime, 后缀)`，取不到返回 None。"""
    if kind == "voice":
        p = find_voice(ref)
        if p is None:
            return None
        try:
            with open(p, "rb") as f:
                data = f.read()
        except OSError:
            return None
        suffix = os.path.splitext(p)[1].lower()
        return (data, _MIME_BY_SUFFIX.get(suffix, "audio/mp4"), suffix) if data else None
    if kind == "reply":
        pcm = find_reply_pcm(ref)
        if pcm is None:
            return None
        from ..voice import livekit_out
        data = livekit_out._encode_reply_m4a(pcm)
        if not data or len(data) > livekit_out._REPLY_AUDIO_MAX_BYTES:
            return None
        return data, "audio/mp4", ".m4a"
    return None


# ── 没合成出来的回复：记一笔，`cc.audio` 才分得清「没合成」和「过期」 ──────────

def _unsynth_path(fid: str, root: Optional[str] = None) -> Optional[str]:
    if not valid_ref(fid):
        return None
    return os.path.join(root or UNSYNTH_DIR, f"{fid}.json")


def note_unsynthesized(fid: str, text: str, why: str = "", *, root: Optional[str] = None,
                       now: Optional[float] = None) -> bool:
    """【阻塞，很快】记下「这段回复没合成出来」（带原文，`cc.audio.regen` 用）。永远不抛。"""
    p = _unsynth_path(fid, root)
    if p is None:
        return False
    try:
        d = os.path.dirname(p)
        os.makedirs(d, exist_ok=True)
        rec = {"text": text or "", "why": why or "", "ts": time.time() if now is None else now}
        tmp = p + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(rec, f, ensure_ascii=False)
        os.replace(tmp, p)
        _prune_unsynth(d, now=now)
        log.info("记下没合成出来的回复 fid=%s（%s，%d 字）", fid, why or "?", len(text or ""))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("记没合成的回复失败 fid=%s: %s", fid, e)
        return False


def unsynthesized(fid: str, *, root: Optional[str] = None, now: Optional[float] = None) -> Optional[dict]:
    """这段回复有没有「没合成出来」的记录（7 天内）；有就返回 `{"text", "why", "ts"}`。"""
    p = _unsynth_path(fid, root)
    if p is None:
        return None
    try:
        with open(p, encoding="utf-8") as f:
            rec = _json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    cutoff = (time.time() if now is None else now) - UNSYNTH_KEEP_DAYS * 86400
    if float(rec.get("ts") or 0) < cutoff:
        return None
    return rec


def clear_unsynthesized(fid: str, *, root: Optional[str] = None) -> None:
    """这段后来合成好了（重新生成成功 / 重播缓存写好了）：记录删掉。"""
    p = _unsynth_path(fid, root)
    if p is None:
        return
    try:
        os.unlink(p)
        log.info("没合成的记录清掉 fid=%s（已经有完整音频了）", fid)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("清没合成的记录失败 fid=%s: %s", fid, e)


def _prune_unsynth(d: str, *, now: Optional[float] = None) -> None:
    now = time.time() if now is None else now
    cutoff = now - UNSYNTH_KEEP_DAYS * 86400
    try:
        files = sorted(((e.stat().st_mtime, e.path) for e in os.scandir(d)
                        if e.is_file() and e.name.endswith(".json")), reverse=True)
    except OSError:
        return
    for i, (mtime, path) in enumerate(files):
        if i >= UNSYNTH_KEEP_MAX or mtime < cutoff:
            try:
                os.unlink(path)
            except OSError:
                pass


def missing_error(kind: str, ref: str) -> dict:
    """取不到时回什么：回复没合成过 → `not_synthesized`（带 `can_regen`），其余 `expired`。"""
    if kind == "reply":
        rec = unsynthesized(ref)
        if rec is not None:
            return {"ok": False, "kind": kind, "ref": ref, "error": "not_synthesized",
                    "can_regen": bool(rec.get("text"))}
    return {"ok": False, "kind": kind, "ref": ref, "error": "expired"}


# ── RPC ＋ 字节流 ─────────────────────────────────────────────────────────

def _dumps(obj) -> str:  # noqa: ANN001
    return _json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def parse_request(payload) -> tuple[str, str] | None:  # noqa: ANN001
    try:
        req = _json.loads(payload or "{}")
    except Exception:   # noqa: BLE001
        log.debug("App 音频请求 JSON 解析失败，按坏请求处理", exc_info=True)
        return None
    if not isinstance(req, dict):
        return None
    kind, ref = req.get("kind"), req.get("ref")
    if kind not in KINDS or not valid_ref(ref):
        return None
    return kind, ref


async def _send(room, dest: str, kind: str, ref: str, data: bytes, mime: str, suffix: str) -> bool:  # noqa: ANN001
    try:
        writer = await room.local_participant.stream_bytes(
            f"{ref}{suffix}",
            total_size=len(data),
            mime_type=mime,
            attributes={"kind": kind, "ref": ref, "mime": mime},
            destination_identities=[dest],
            topic=AUDIO_TOPIC,
        )
        await writer.write(data)
        await writer.aclose()
    except Exception as e:  # noqa: BLE001
        log.warning("cc.audio 发送失败 %s/%s → %s: %s", kind, ref, dest, e)
        return False
    log.info("cc.audio 已发 %s/%s → …%s: %d KB", kind, ref, dest[-8:], len(data) // 1024)
    return True


def register_audio_rpc(room) -> None:  # noqa: ANN001
    """在房间连接上注册 `cc.audio`。`livekit_out._session` 每次连上调一次（新 room 新注册）。

    预期调用方：App 的 `CCHistoryAudio`（点历史语音行 / 历史回复行的播放键、本地没有时）。手机和 Mac 同一套。
    """
    async def _audio(data) -> str:  # noqa: ANN001
        req = parse_request(getattr(data, "payload", ""))
        if req is None:
            return _dumps({"ok": False, "error": "bad_request"})
        kind, ref = req
        caller = str(getattr(data, "caller_identity", "") or "")
        got = await asyncio.get_running_loop().run_in_executor(None, load, kind, ref)
        if got is None or not caller:
            miss = await asyncio.get_running_loop().run_in_executor(None, missing_error, kind, ref)
            log.info("cc.audio %s/%s 不可用: %s (from=%s)", kind, ref, miss["error"], caller or "?")
            return _dumps(miss)
        blob, mime, suffix = got
        # 先回执再发：RPC 有超时，大段音频发完再回会超。App 收到 ok 之后等字节流。
        _spawn(_send(room, caller, kind, ref, blob, mime, suffix))
        return _dumps({"ok": True, "kind": kind, "ref": ref, "mime": mime, "bytes": len(blob)})

    async def _regen(data) -> str:  # noqa: ANN001
        req = parse_request(getattr(data, "payload", ""))
        if req is None or req[0] != "reply":
            return _dumps({"ok": False, "error": "bad_request"})
        kind, ref = req
        caller = str(getattr(data, "caller_identity", "") or "")
        if not caller:
            return _dumps({"ok": False, "kind": kind, "ref": ref, "error": "bad_request"})
        loop = asyncio.get_running_loop()
        got = await loop.run_in_executor(None, load, kind, ref)
        if got is not None:                 # 已经有了（别的设备刚重新生成过）：等同 cc.audio
            blob, mime, suffix = got
            _spawn(_send(room, caller, kind, ref, blob, mime, suffix))
            return _dumps({"ok": True, "kind": kind, "ref": ref, "mime": mime, "bytes": len(blob)})
        rec = await loop.run_in_executor(None, unsynthesized, ref)
        if rec is None or not rec.get("text"):
            log.info("cc.audio.regen %s 不知道原文（没有记录 / 过期），回 expired (from=%s)", ref, caller)
            return _dumps({"ok": False, "kind": kind, "ref": ref, "error": "expired"})
        _regen_waiters.setdefault(ref, set()).add(caller)
        if ref not in _regen_inflight:
            _regen_inflight.add(ref)
            _spawn(_regen_and_send(room, ref, rec["text"]))
        return _dumps({"ok": True, "kind": kind, "ref": ref, "pending": True})

    for name, fn in ((AUDIO_RPC, _audio), (REGEN_RPC, _regen)):
        try:
            room.local_participant.register_rpc_method(name, fn)
            log.info("历史音频 RPC 已注册: %s", name)
        except Exception:
            log.exception("注册 RPC 失败: %s", name)


def _spawn(coro) -> None:  # noqa: ANN001
    task = asyncio.get_running_loop().create_task(coro)
    _send_tasks.add(task)
    task.add_done_callback(_send_tasks.discard)


#: 正在重新生成的 fid（同一段同时只合成一次）；等着它的调用方（合成完逐个发）。
_regen_inflight: set = set()
_regen_waiters: dict = {}


async def _synthesize_reply(text: str) -> bytes:
    """重新生成用的合成函数（测试里换成假的）：完整合成出来才返回 PCM，缺字返回 b""。"""
    from ..voice import discord_voice_sidecar
    return await discord_voice_sidecar.regenerate_reply_pcm(text)


async def _regen_and_send(room, fid: str, text: str) -> None:  # noqa: ANN001
    """现合成一次 → 写重播缓存 → 清记录 → 编 m4a → 用 `cc.audio` 字节流发给等着的每个调用方。"""
    t0 = time.monotonic()
    try:
        try:
            pcm = await _synthesize_reply(text)
        except Exception as e:  # noqa: BLE001
            log.warning("重新生成失败 fid=%s: %s", fid, e)
            pcm = b""
        loop = asyncio.get_running_loop()
        if not pcm:
            log.warning("重新生成没合成全 fid=%s（%d 字，%.1fs）：不发，App 等超时后仍显示「语音没生成」",
                        fid, len(text), time.monotonic() - t0)
            await loop.run_in_executor(None, note_unsynthesized, fid, text, "重新生成也没合成全")
            return
        from ..voice import discord_voice_sidecar
        await loop.run_in_executor(None, discord_voice_sidecar._write_buf_file, fid, pcm)
        await loop.run_in_executor(None, clear_unsynthesized, fid)
        got = await loop.run_in_executor(None, load, "reply", fid)
        if got is None:
            log.warning("重新生成 fid=%s 合成好了但编码失败", fid)
            return
        blob, mime, suffix = got
        log.info("重新生成好了 fid=%s：%.1fs 音频，用时 %.1fs，发给 %d 个设备", fid,
                 len(pcm) / (48000 * 4), time.monotonic() - t0, len(_regen_waiters.get(fid, ())))
        for dest in sorted(_regen_waiters.get(fid, ())):
            await _send(room, dest, "reply", fid, blob, mime, suffix)
    finally:
        _regen_inflight.discard(fid)
        _regen_waiters.pop(fid, None)
