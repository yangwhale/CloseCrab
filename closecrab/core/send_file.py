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

"""bot 往 App 发图和文件的标签 `<send-file>`（App 附件第一期，2026-12-14）。

    <send-file>/abs/path/chart.png</send-file>
    <send-file caption="本周 MFU 曲线">/abs/path/chart.png</send-file>
    <send-file id="ls3f9a…" caption="图 3">/abs/path/fig.png</send-file>

- `id`（可缺，12-29 讲课投屏加）：指定附件 id（`[0-9a-zA-Z_-]{1,64}`），同一条回复里的 `<ui-card>` 就能用
  `cc-file://<id>` 引用这份附件（`show` 模板，`scripts/lecture-show.py` 产出）。不合法的 id 忽略、照常发（id 由服务端起）。
  同一个 id 已经在附件仓库里 ⇒ 不重拷，照旧发一行（重复投同一张图是幂等的）。

- 只有**一个**标签（拍板第 5 条），是图还是文件由服务端判；一条回复最多 9 个，多的拒发。
- BotCore 统一剥（同 `<ask-user/>`，所有通道都剥）：每个标签原地换成一行人话 ——
  发得出去的「📎 已发到 App：名」，拒发的「⚠️ 没发 名：原因」。飞书 / Discord 第一期照旧显示普通文件的
  这一行（飞书发图是第二期），App 聊天显示去掉成功提示行（直接看附件气泡或卡片）；被 `<ui-card>` `show`
  卡片引用的 `<send-file id="…">` 成功时全端不印。失败 / 拦截警告「⚠️ 没发 …」全端保留。
- 路径校验用**黑名单**（拍板第 8 条）：凭据、密钥这类一律拒发，命中在回复里说明。

纯函数，不碰网络；真正拷进附件仓库、推给 App 的是 LiveKit 通道（`LiveKitChannel.send_files`）。
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass, field

MAX_FILES = 9
MAX_BYTES = 50 * 1024 * 1024

_TAG_RE = re.compile(
    r"<\s*send-file(?P<attrs>(?:\s+[a-zA-Z_-]+\s*=\s*(?:\"[^\"]*\"|'[^']*'))*)\s*>"
    r"(?P<path>.*?)<\s*/\s*send-file\s*>",
    re.IGNORECASE | re.DOTALL)
#: 落单的、没闭合的、自闭合的 —— 也剥掉，别让裸标签露给用户。
_STRAY_RE = re.compile(r"<\s*/?\s*send-file\b[^>]*>", re.IGNORECASE)
_CAPTION_RE = re.compile(r"caption\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.IGNORECASE)
_ID_ATTR_RE = re.compile(r"(?:^|\s)id\s*=\s*(?:\"([^\"]*)\"|'([^']*)')", re.IGNORECASE)
_ATT_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,64}$")

SENT_PREFIX = "📎"
SENT_LINE_PREFIX = f"{SENT_PREFIX} 已发到 App："

# ── 黑名单（设计 §3.4，命中就拒发） ─────────────────────────────────────────
#
# 设计文档那张表：~/.ssh/、~/.config/gcloud/、.env、*credentials*.json、*.pem、*.key、
# ~/.claude.json、~/.claude/settings*.json。下面另补了几样同一类的（标「补」）。
# 按**原路径和解开软链之后的真路径**各判一次 —— 软链指过去的也拦。

#: 目录前缀（相对 $HOME）
_DENY_HOME_DIRS = (
    ".ssh", ".config/gcloud",
    ".gnupg", ".aws", ".kube", ".docker",          # 补
)
#: 文件（相对 $HOME，fnmatch）
_DENY_HOME_FILES = (
    ".claude.json", ".claude/settings*.json",
    ".netrc", ".git-credentials", ".pgpass",       # 补
    ".closecrab-*",                                # 补：bot 的网关 key / 鉴权文件放在这
    ".claude/.credentials.json",                   # 补
)
#: 文件名（任意目录，fnmatch，大小写不敏感）
_DENY_NAMES = (
    ".env", ".env.*",
    "*credentials*.json", "*.pem", "*.key",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*",   # 补
    "*.p12", "*.pfx", "*service-account*.json", "*sa-key*.json",  # 补
)
#: 绝对路径前缀（补）
_DENY_ABS = ("/etc/shadow", "/etc/gshadow", "/etc/ssl/private", "/proc", "/sys", "/dev")


@dataclass
class SendFile:
    path: str
    caption: str = ""
    ok: bool = False
    reason: str = ""
    size: int = 0
    #: 指定的附件 id（`id="…"`，合法才有；空 ＝ 服务端自己起）
    att_id: str = ""

    @property
    def name(self) -> str:
        return os.path.basename(self.path.rstrip("/")) or self.path


@dataclass
class Parsed:
    text: str
    files: list[SendFile] = field(default_factory=list)
    #: `parse` 留下的占位模板（含 `\x00SF<i>\x00`），供 `mark_undeliverable` 在原位重渲染被隐藏的卡片文件。
    _tpl: str = field(default="", repr=False, compare=False)
    #: 被 `drop_ids` 静默剥掉的标签数量（供调用方区分「确实剥过标签」与「正文只提了 send-file 词」）
    dropped: int = 0

    @property
    def ok_files(self) -> list[SendFile]:
        return [f for f in self.files if f.ok]


def denied(path: str, home: str | None = None) -> str:
    """命中黑名单返回原因（中文短语），否则空串。原路径和真路径都判。"""
    home = os.path.normpath(home or os.path.expanduser("~"))
    cands = {os.path.normpath(path)}
    try:
        cands.add(os.path.realpath(path))
    except OSError:
        pass
    for p in cands:
        base = os.path.basename(p).lower()
        for pat in _DENY_NAMES:
            if fnmatch.fnmatch(base, pat.lower()):
                return "凭据 / 密钥类文件不外发"
        for a in _DENY_ABS:
            if p == a or p.startswith(a + "/"):
                return "系统敏感路径不外发"
        if p == home or p.startswith(home + "/"):
            rel = os.path.relpath(p, home)
            for d in _DENY_HOME_DIRS:
                if rel == d or rel.startswith(d + "/"):
                    return "凭据目录里的文件不外发"
            for pat in _DENY_HOME_FILES:
                if fnmatch.fnmatch(rel, pat):
                    return "凭据 / 配置文件不外发"
    return ""


def check(path: str, *, home: str | None = None, max_bytes: int = MAX_BYTES) -> tuple[bool, str, int]:
    """一个路径能不能发：`(ok, 原因, 字节数)`。顺序：绝对路径 → 黑名单 → 存在 → 普通文件 → 大小。
    黑名单排在「存在」前面：被拒的理由不该泄露那个文件在不在。"""
    if not path or not path.startswith("/"):
        return False, "要写绝对路径", 0
    if "\x00" in path:
        return False, "路径不合法", 0
    why = denied(path, home)
    if why:
        return False, why, 0
    if not os.path.exists(path):
        return False, "文件不存在", 0
    if not os.path.isfile(path):
        return False, "不是普通文件", 0
    try:
        size = os.path.getsize(path)
    except OSError:
        return False, "读不到", 0
    if size <= 0:
        return False, "是空文件", 0
    if size > max_bytes:
        return False, f"超过 {max_bytes // (1024 * 1024)} MB 上限", size
    if not os.access(path, os.R_OK):
        return False, "没有读权限", size
    return True, "", size


def _render(tpl: str, files: list[SendFile], *, validate: bool = True,
            hide_ids=()) -> str:  # noqa: ANN001
    hidden = frozenset(hide_ids) if hide_ids else frozenset()

    def _line(i: int) -> str:
        f = files[i]
        if not validate:
            return ""
        if f.ok:
            if hidden and f.att_id and f.att_id in hidden:
                return ""
            return f"{SENT_LINE_PREFIX}{f.name}"
        return f"⚠️ 没发 {f.name or '(空路径)'}：{f.reason}"

    out = re.sub(r"\x00SF(\d+)\x00", lambda m: _line(int(m.group(1))), tpl)
    out = re.sub(r"[ \t]+\n", "\n", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def parse(text: str, *, home: str | None = None, validate: bool = True,
          hide_ids=(), drop_ids=()) -> Parsed:  # noqa: ANN001
    """剥掉 `<send-file>`、校验每个路径。返回剥干净的文字（标签原地换成提示行）和文件列表。

    `validate=False` 只剥不判（流式开场白那种「这段要念、不发文件」的地方用 `strip`）。
    `hide_ids`：指定 `att_id` 集合（被 `show` 卡片引用的附件），校验通过时不印「📎 已发到 App：…」，
    但 `files` / `ok` 仍如实保留；校验失败或后续调用 `mark_undeliverable` 仍会在原位印出「⚠️ 没发 …」。
    `drop_ids`：指定 `att_id` 集合（被硬闸静默拦截的 `show` 卡片附件），直接整条剥掉，不占 `MAX_FILES` 名额、不校验、不印提示。"""
    if not text or "send-file" not in text.lower():
        return Parsed(text=text or "")
    files: list[SendFile] = []
    dropped = frozenset(drop_ids) if drop_ids else frozenset()
    dropped_count = 0

    def _sub(m: re.Match) -> str:
        nonlocal dropped_count
        cm = _CAPTION_RE.search(m.group("attrs") or "")
        cap = (cm.group(1) if cm and cm.group(1) is not None else (cm.group(2) if cm else "")) or ""
        cap = " ".join(cap.split())[:200]
        im = _ID_ATTR_RE.search(_CAPTION_RE.sub("", m.group("attrs") or ""))
        aid = ((im.group(1) if im.group(1) is not None else im.group(2)) or "").strip() if im else ""
        valid_aid = aid if _ATT_ID_RE.match(aid) else ""
        if dropped and valid_aid and valid_aid in dropped:
            dropped_count += 1
            return ""
        f = SendFile(path=(m.group("path") or "").strip(), caption=cap,
                     att_id=valid_aid)
        if len(files) >= MAX_FILES:
            f.reason = f"一条回复最多发 {MAX_FILES} 个"
        elif validate:
            f.ok, f.reason, f.size = check(f.path, home=home)
        files.append(f)
        return "\x00SF%d\x00" % (len(files) - 1)

    tpl = _TAG_RE.sub(_sub, text)
    tpl, stray_count = _STRAY_RE.subn("", tpl)
    if not files and not dropped_count and not stray_count:
        return Parsed(text=text)
    out = _render(tpl, files, validate=validate, hide_ids=hide_ids)
    return Parsed(text=out, files=files, _tpl=tpl, dropped=dropped_count)


def strip(text: str) -> str:
    """只剥标签不留提示（要念出来的文字用：TTS 开场白、语音兜底）。"""
    return parse(text, validate=False).text


def mark_undeliverable(parsed: Parsed, reason: str) -> Parsed:
    """这个 bot 没接 App（没有 LiveKit 通道 / 没开）：把所有原本通过校验的项改成「⚠️ 没发 名：原因」
    （含先前因 `hide_ids` 省略成功提示的卡片文件）。"""
    if not parsed.ok_files:
        return parsed
    if parsed._tpl:
        for f in parsed.ok_files:
            f.ok, f.reason = False, reason
        parsed.text = _render(parsed._tpl, parsed.files)
        return parsed
    text = parsed.text
    for f in parsed.ok_files:
        text = text.replace(f"{SENT_LINE_PREFIX}{f.name}", f"⚠️ 没发 {f.name}：{reason}", 1)
        f.ok, f.reason = False, reason
    parsed.text = text
    return parsed


_SENT_LINE_RE = re.compile(rf"^[ \t]*{re.escape(SENT_LINE_PREFIX)}.*$\n?", re.MULTILINE)
_NOTICE_LINE_RE = re.compile(rf"^[ \t]*(?:{re.escape(SENT_LINE_PREFIX)}|⚠️ 没发 ).*$\n?", re.MULTILINE)


def is_sent_line(line: str) -> bool:
    """这一行是不是「📎 已发到 App：…」成功提示行（允许行首空白；「⚠️ 没发 …」不算）。"""
    return bool(line) and line.lstrip(" \t").startswith(SENT_LINE_PREFIX)


def drop_sent_lines(text: str) -> str:
    """只去掉「📎 已发到 App：…」成功提示行，保留「⚠️ 没发 …」失败 / 拦截警告行（App 显示用）。"""
    if not text or SENT_LINE_PREFIX not in text:
        return text
    return re.sub(r"\n{3,}", "\n\n", _SENT_LINE_RE.sub("", text)).strip()


def drop_notice_lines(text: str) -> str:
    """去掉上面那些提示行（念给 TTS 之前用：「已发到 App：chart.png」是给眼睛看的）。"""
    if not text or ("📎" not in text and "⚠️ 没发" not in text):
        return text
    return re.sub(r"\n{3,}", "\n\n", _NOTICE_LINE_RE.sub("", text)).strip()
