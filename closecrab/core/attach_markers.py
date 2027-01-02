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

"""附件标记和附件文件名的纯函数 / 常量（第 9 批 9a，从 `app/files.py` 挪下来）。

飞书收到的附件在正文里长这样：`[Attached image|file: 名 (saved at 路径)]`。`scrub_markers` 把它换成
「[图片] 名」/「[文件] 名」，服务器路径不出服务器。聊天影子（`app/chat_shadow.py`）兜底抹路径、附件仓库
（`app/files.py`）登记附件都要用，以前影子去 lazy import 附件仓库，附件仓库又回头问影子房间名，成了一个小环
（docs/architecture.md 3.5 的 C2）。这里只有正则和字符串处理，不碰盘、不碰网络。

`app/files.py` 从这里导入这些名字，`app_files.scrub_markers` 这类旧写法照旧能用。
"""

import os
import re

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}

#: 附件目录里的保留文件名（`app/files.py` 的目录布局），原文件名撞上了要加前缀。
_META = "meta.json"
_THUMB = "thumb.jpg"
_MODEL = "model.jpg"
_RESERVED = {_META, _THUMB, _MODEL}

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
