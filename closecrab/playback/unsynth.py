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

"""「没合成出来」的回复记录（第 9 批 9b，从 `app/history_audio.py` 挪下来）。

合成失败时说话队列（`speak_queue._note_unsynthesized`）记一笔：一个 fid 一个小 JSON（`{"text", "why", "ts"}`），
放在 `UNSYNTH_DIR/<fid>.json`；重播缓存写好完整 PCM 以后（`replay_buf._write_buf_file`）清掉。
App 的 `cc.audio` 读它分清「没合成」和「过期」，`cc.audio.regen` 用记下的原文重新合成（`app/history_audio.py`）。

记录写的是播放这一层的事实，由播放层写、由播放层清，所以放在 playback；app 从这里导入。
**磁盘目录和 logger 名都跟挪之前一样**（`~/.closecrab/reply-unsynth`、`closecrab.voice.app_audio`），
新旧代码读写同一份数据，回滚不用迁移。测试要把目录改到临时目录时打在 `playback.unsynth.UNSYNTH_DIR` 上。
"""

from __future__ import annotations

import json as _json
import logging
import os
import re
import time
from typing import Optional

log = logging.getLogger("closecrab.voice.app_audio")

#: fid 只许字母数字下划线连字符（跟 `replay_buf._FID_RE`、`app/history_audio.REF_RE` 同一条），顺带防路径穿越。
_FID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")


def valid_ref(ref) -> bool:  # noqa: ANN001
    return isinstance(ref, str) and _FID_RE.match(ref) is not None


#: 没合成出来的回复（12-16）：一个 fid 一个小 JSON（`{"text", "why", "ts"}`），留 7 天（跟重播缓存同寿）、最多 500 个。
UNSYNTH_DIR = os.path.expanduser("~/.closecrab/reply-unsynth")
UNSYNTH_KEEP_DAYS = 7
UNSYNTH_KEEP_MAX = 500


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
