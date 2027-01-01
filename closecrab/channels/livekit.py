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

"""LiveKit 通道 —— CloseCrab App 跟 bot 说话的那一路（App → bot）。

设计文档：`pages/app-feishu-decouple-20261209-193753.html`（Chris 12-09 19:58 批，第 2 步）。

收两样东西，都来自 bot 自己那个房间里的 App 用户：

    lk.chat   文字（聊天框、锁屏实时活动的快捷回复，都是 `session.send(text:)`）
    cc.voice  按住说话录的一段（字节流）→ 共用的 STT（`speech/stt.py`）转文字

收下之后交给 **BotCore**（`submit_from_channel`），不再借飞书频道。BotCore 负责把
这条用户消息同步给会话挂着的其他通道显示（飞书画那行「📱 CloseCrab：…」），再决定
谁来跑这一轮。所以主通道不是飞书的 bot 也能用 App —— 那时 BotCore 自己跑，回复回到 App。

## 房间连接只有一条

这里**不连房间**。房间连接是 `voice/livekit_out.py` 那张常驻的嘴（`<bot>-speaker`），
本通道只是往它上面挂 handler（`livekit_out.add_room_handler`）：每次连上（含重连）
它会回调 `_register(room)`，这边再在 room 上注册 `lk.chat` / `cc.voice` 两个流处理器。
回给 App 的东西（转写结果、老版 App 的回显、回复文字）也借它的 room 发（`run_in_room`）。

## 图片和文件（2026-12-14，App 附件第一期）

    cc.file.up  字节流：一个附件（图 / 文件），落进附件仓库（`app/files.py`），数据包 `cc.file.ack` 回执
    cc.post     RPC：「这几样 ＋ 这段字是一条消息」，等附件到齐（≤ 30 秒）后合成**一条**交给 BotCore

bot 回复里的 `<send-file>` 由 BotCore 剥出来、调 `send_files` 推回 App（`ccf-` 一行 ＋ `cc.line.atts` ＋ 缩略图）。
飞书同步过来的图（`[Attached …(saved at /tmp/…)]`）在 `show_user_message` 里登记进仓库，
**路径不出服务器**：影子和 `lk.transcription` 里只有「[图片]」和附件元数据。协议见设计文档 §2。

## 引用（2026-12-15，App「引用」第一期，设计稿 App 仓库 `docs/quote-design.md`）

`cc.post` 多一个可缺字段 `quote`、`cc.voice` 的 attributes 多一个 `cc.quote`。交给 bot 的内容在 `[from: …]`
后面、正文前面插一块 `[引用消息 · 你的回复]` ＋ `> ` 引用（跟飞书引用回复同一个格式）；引用文件 / 图片时插
`[Attached …(saved at 绝对路径)]`，bot 能直接 Read。影子行带 `quote` 预览，别的 App 先收 `cc.line.quote`
再收那行字。正文是急停词 / 口令 / 命令时整条不带引用（R11）。连上房间时写属性 `cc.caps = ["quote"]`，
新 App 据此决定走结构化引用还是把引用折进正文（老服务端会悄悄丢掉不认识的字段）。纯逻辑在 `app/quote.py`。

## 表情回应（2026-12-16，App 表情回应第一期，设计稿 App 仓库 `docs/quote-design.md` §13）

RPC `cc.react {v, id, emoji, on}`：只给影子里 side=bot 的行点，一人多个不同表情、再点撤回。改的是影子行的
`reactions`（新 seq、ts 不变），然后数据包 `cc.line.react`（整份状态）发给房间里所有 App。飞书原消息不同步。
纯逻辑在 `app/react.py`。

第二期（12-16 16:02）：常用排的 7 个（`core/reactions.APP_TRIGGER`）点了以后开一轮 —— 同一条回复
`app_react.DEBOUNCE_SEC` 秒内连点合并成一条 `[系统通知]`（语义文字跟飞书 reaction 同一张表），撤回不触发、
窗口里撤光了也不触发，网格里的只记录。反方向：bot 回复里的 `<react emoji="…"/>` 由 BotCore 剥掉后调
`react_to_user`，挂到这一轮那条用户消息（`msg.metadata["app_line"]`：`cca-` / `ccv-` / 飞书同步来的 `ccu-`）上，
影子 user 行 `reactions` ＋ `cc.line.react {by:"bot", hint}`。

## 线程

流处理器在 livekit 线程的 loop 里被调；BotCore 和 worker 都在主通道的 loop 里
（`core.loop`）。读流在 livekit loop 里读完，处理投递到 `core.loop` 去跑 ——
跟原来投递到飞书 loop 是一回事，只是不再需要知道飞书。

## 为什么要验发送方

App 进来的消息是**主人的身份**，等于替他给 bot 下指令。房间里除了 app 用户，还有 bot
自己这张嘴（`<bot>-speaker`）和语音助手 agent（它会往 `lk.transcription` 写字，
将来也可能往 `lk.chat` 写）—— 这些都不该能替主人说话。判据精确匹配 token 服务
给人签的 identity，见 `livekit_out._APP_IDENTITY_RE`（回复音频那边也用它挑接收方）。
"""

from __future__ import annotations

import asyncio
import threading
import collections
import json as _json
import logging
import os
import tempfile
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Optional

from .base import Channel
from ..core.speech import SPEECH_VOICE
from ..core.types import UnifiedMessage
from ..speech.stt import archive_voice_corpus
from ..app import attention as app_attention, history_audio as app_audio, chat_shadow as app_chat_shadow, files as app_files, quote as app_quote, react as app_react, card_push as app_ui
from ..voice import livekit_out
from ..core import app_queue, line_ids
from ..voice.livekit_out import _app_sender_ok, _app_identities

if TYPE_CHECKING:
    from ..bot.botcore import BotCore
    from ..speech.stt import STTEngine

log = logging.getLogger("closecrab.channels.livekit")

#: 启动批次号（参与者属性 `cc.boot`）：进程启动时的毫秒时刻，进程活着就不变。
#: App 看到它变了 ＝ 服务端重启过，自己做一次「重连会做的事」（补拉 + 重挂接收），不用等用户挂断重连。
BOOT_ATTR = "cc.boot"
_BOOT_ID = str(int(time.time() * 1000))


# ── 文字（`lk.chat`） ─────────────────────────────────────────────────────
#
# 2026-10-05 Chris 定的分工：**文字直接交给 bot（bunny / jarvis），语音照旧走语音助手。**
# app 的文字聊天（`ChatInputView` 里 `session.send(text:)`）走的是 LiveKit 文本流，
# topic `lk.chat`，不指定收件人 ⇒ 房间里每个参与者都收得到。原来是语音助手 agent
# （livekit-agents 的 RoomIO 默认 `text_input` 开着）接走了；现在那边关掉，这边接。

_CHAT_TOPIC = "lk.chat"
#: 去空白后的字数上限（Python 字符数）。超了整条丢掉并记 warning，不截断 ——
#: 截半句话交给 bot 比不交更糟。
_CHAT_MAX_CHARS = 2000
#: 按 stream id 去重的窗口。SDK 重连可能把同一条流再送一遍。
_CHAT_DEDUP_TTL = 600.0


# ── 按住说话（字节流 `cc.voice`） ─────────────────────────────────────────
#
# 2026-12-07 Chris 定的：App 上「按住说话」不再开麦给语音助手（Gemini Live），改成
# **按住录音、松手把这一段发给 bot** —— 跟飞书里直接推一条语音消息一个意思：
# 同一个 STT 引擎（bot 配置的 stt_engine）转文字，以 `[channel: voice]` 进 bot 对话。
#
# 为什么是字节流不是 RPC：RPC 的 payload 上限 15 KiB，装不下一段录音。代价是**单向**，
# App 拿不到「转写失败」的回执 —— 所以失败时要**主动说出来**：别的通道里一行文字，
# 再念一句（App 里听得见），不能静默吞掉。
#
# topic 不用 `lk.` 前缀：那是 LiveKit 自家的命名空间（`lk.chat` / `lk.transcription`），
# 自定义的照 `cc.bot.step` / `cc.playback.*` 的习惯走 `cc.`。

_VOICE_TOPIC = "cc.voice"
#: 一段录音的字节上限。App 端 16 kHz 单声道 AAC 约 3–4 KB/s，最长录 120 秒 ≈ 0.5 MB；
#: 留 10 倍余量。超了整段丢、说出来（不截断 —— 截半句话交给 bot 比不交更糟）。
_VOICE_MAX_BYTES = 5 * 1024 * 1024
#: 太小的当空录音（m4a 光文件头就几百字节；App 端已经丢掉 < 0.5 秒的）。
_VOICE_MIN_BYTES = 512
#: mime → 落盘后缀。STTEngine 按后缀定 mime（`stt.py` 的 mime_map），所以后缀要对。
_VOICE_SUFFIX_BY_MIME = {
    "audio/mp4": ".m4a", "audio/m4a": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".m4a",
    "audio/ogg": ".ogg", "audio/opus": ".ogg", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "audio/webm": ".webm", "audio/mpeg": ".mp3", "audio/flac": ".flac",
}
_VOICE_SUFFIXES = {".m4a", ".ogg", ".wav", ".webm", ".mp3", ".flac"}

#: 转写失败时念给 App 听的那句（要带情绪标签 —— 只念带标签的段落）。
_VOICE_FAIL_SPOKEN = "[seriously] 刚才那段语音没识别出来，麻烦再说一遍，或者打字发我。"
#: 整段没人声时念的那句，**只在外接麦模式念**（Chris 12-22 17:11：戴着耳机锁着屏，看不见「没听到声音」那行字）。
#: 平时照 12-07 的规矩只写一行、不念。改这句要重新预存一次语音缓存，否则第一次念要现合成。
_VOICE_NO_VOICE_SPOKEN = "没听到声音，再说一遍？"
#: 判出有人声、已经应了一声，转写却是空的：不能说「没听到声音」。
_VOICE_UNCLEAR_SPOKEN = "没听清，再说一遍？"

#: App 语音原件留最近多少段（复盘「静音被编成一段话」这类误判用）。
_VOICE_ARCHIVE_KEEP = 20
_VOICE_ARCHIVE_ROOT = os.path.expanduser("~/voice-regression/audio")

#: 转写结果回给发送方 App 的数据消息 topic（2026-12-07：App 聊天框里把文字挂到对应的语音气泡下面）。
#: 载荷 JSON `{"id": <App 发来时的字节流 id>, "status": "ok"|"no_voice"|"failed", "text": "..."}`，
#: reliable，只发给那位发送方。
_TRANSCRIPT_TOPIC = "cc.voice.transcript"

# ── 按住说话带上输入框里的附件和字（Chris 12-21 13:08：「我先把图拖进去，然后输入语音，一松手语音就出去了，
#    我希望这个时候把图和语音一块发出去」） ─────────────────────────────────────────────
#
# 新 App 看 `cc.caps` 里有 `voiceatts` 才带：`cc.voice` 字节流 attributes 多两个可缺的键 ——
#   cc.atts  JSON 数组：输入框托盘里那几个附件的 att id（附件照旧走 `cc.file.up` 各传各的，这里只是引用）
#   cc.text  输入框里打的字（可缺）
# 服务端转写的同时等附件到齐（最多 `_VOICE_ATTS_WAIT` 秒，跟 `cc.post` 同一个等法），然后把
# 「转写 ＋ 打的字 ＋ 每个附件一行 `[Attached …]`」合成**一条**交给 BotCore。
# 附件没到齐不吞语音：照发，正文末尾说一句缺了几个，App 那边也出一行提示。
# 没人声 / 转写失败：带着附件或字的话，附件和字照常按 `cc.post` 的格式发一条（不能因为语音是静音就把图也丢了）。
# 老 App 不带这两个键 ⇒ 跟原来逐字一样；老服务端不认 ⇒ 新 App 不带（看 caps），退回原来的两条。

_VOICE_ATTS_ATTR = "cc.atts"
_VOICE_TEXT_ATTR = "cc.text"
#: 带附件的语音最多等附件这么久（从收下语音算，跟转写并行）。同 `cc.post` 的 `app_files.POST_WAIT`。
_VOICE_ATTS_WAIT = 30.0


def _parse_voice_bundle(attrs) -> tuple[list, str]:  # noqa: ANN001
    """`cc.voice` 的 attributes → `(附件 id 列表, 输入框文字)`。不合法的部分各自丢掉（记 warning），不拒整段语音：
    id 不合法的那个不要、超过 9 个只留前 9 个、字超 2000 只是不带字（截半句交给 bot 比不交更糟）。"""
    attrs = attrs or {}
    ids: list = []
    raw = attrs.get(_VOICE_ATTS_ATTR)
    if raw:
        try:
            arr = _json.loads(raw)
        except Exception:  # noqa: BLE001
            log.debug("App 语音的 cc.atts 不是合法 JSON", exc_info=True)
            arr = None
        if not isinstance(arr, list):
            log.warning("App 语音带的 cc.atts 不是数组，忽略（%d 字节）", len(str(raw)))
            arr = []
        for a in arr:
            if app_files.valid_id(a):
                ids.append(a)
            else:
                log.warning("App 语音带的附件 id 不合法，丢掉: %r", str(a)[:70])
        ids = list(dict.fromkeys(ids))
        if len(ids) > app_files.MAX_ATTS:
            log.warning("App 语音带了 %d 个附件，只留前 %d 个", len(ids), app_files.MAX_ATTS)
            ids = ids[:app_files.MAX_ATTS]
    text = attrs.get(_VOICE_TEXT_ATTR)
    text = text.strip() if isinstance(text, str) else ""
    if len(text) > app_files.TEXT_MAX_CHARS:
        log.warning("App 语音带的输入框文字 %d 字超上限，不带", len(text))
        text = ""
    return ids, text


# ── 外接麦模式的即时应答（Chris 12-22 12:00 / 12:03：插着外接麦时锁屏只拿麦克风，发一句话希望马上有个响应；
#    不用模型、简单稳定优先，照 Zello 那套） ───────────────────────────────────────────────────────
#
# ⚠️ 12-22 20:44 起词库那句不念了（Chris：理解复述 `_say_understand_ack` 更准、两句重叠），下面只剩没人声 / 没听清提示。
# App（iOS）外接麦模式开着时，`cc.voice` 字节流 attributes 带 `cc.extmic` = `1`。服务端判出有人声（Silero，转写之前）原来就
# 立刻从 `instant_ack` 词库挑一句念出去 —— 走统一播放器的**中间提示**那一档（不带 fid）：正式回复在播 / 在排队
# 时直接丢；排在队里还没念的会被随后入队的正式回复清掉（`_flush_hints_from_queue`）。没人声念 `_VOICE_NO_VOICE_SPOKEN`
# （同一档，17:11 起）；转写失败念 `_VOICE_FAIL_SPOKEN`（不分模式）。
# 不带这个键 ⇒ 跟原来逐字一样；老服务端不认这个键 ⇒ 忽略，不影响。

_VOICE_EXTMIC_ATTR = "cc.extmic"


def _voice_extmic(attrs) -> bool:  # noqa: ANN001
    """`cc.voice` 的 attributes 里有没有 `cc.extmic=1`（App 外接麦模式开着）。"""
    return str((attrs or {}).get(_VOICE_EXTMIC_ATTR, "") or "").strip() == "1"


def _say_extmic_hint(ack: str) -> str:
    """念一句短的（中间提示那一档，低优先级）。返回念的那句；被闸门挡下 / 没出口返回空串。"""
    from ..bot.voice_client import get_client
    vc = get_client()
    ok, why = vc.hint_allowed()
    if not ok:
        log.info("即时应答（外接麦）不念（%s）: %s", why, ack)
        return ""
    if not vc.say(ack, zello_fallback=False):
        log.info("即时应答（外接麦）没有出口在线，不念: %s", ack)
        return ""
    log.info("即时应答（外接麦）: %s", ack)
    return ack


# ── 头部手势回答（Chris 12-22 22:47）：bot 在等回话（`cc.bot.state` 的 wait/opts）时 App 武装 10 秒，
#    AirPods 点头＝选第一个推荐答案、摇头＝选第二个，照快捷回复那样 `lk.chat` 发出去，文本流 attributes 多带
#    `cc.gesture`（nod / shake）和 `cc.optl`（那个按钮的短标签）。服务端照常交给 bot，另外按中间提示那一档念一句确认。
#    不带这两个键 ⇒ 跟原来一样；老服务端不认 ⇒ 忽略。

_GESTURE_ATTR = "cc.gesture"
_GESTURE_LABEL_ATTR = "cc.optl"
_GESTURE_NAMES = {"nod": "点头", "shake": "摇头", "wobble": "摆头"}


def _say_gesture_confirm(attrs) -> str:  # noqa: ANN001
    """`lk.chat` 带 `cc.gesture` 时念一句确认（「好，<短标签>」）。返回念的那句；不带 / 不合法 / 没念返回空串。"""
    a = attrs or {}
    g = str(a.get(_GESTURE_ATTR, "") or "").strip()
    if g not in _GESTURE_NAMES:
        return ""
    label = str(a.get(_GESTURE_LABEL_ATTR, "") or "").strip()[:12]
    line = f"好，{label}" if label else "好的"
    log.info("头部手势回答（%s）: %s", _GESTURE_NAMES[g], label or "（没带标签）")
    try:
        return _say_extmic_hint(line)
    except Exception as e:  # noqa: BLE001
        log.warning("头部手势确认念不出来: %s", e)
        return ""


async def _say_understand_ack(text: str) -> None:
    """转写出来后并行要一句理解复述（`app/understand_ack.py`），回来了就按中间提示那一档念：
    正式回复在播 / 在排队就丢，排着没念的被正式回复清掉，所以晚到不会撞上。三秒没回来不念。"""
    try:
        from ..app.understand_ack import understand
        ack = await understand(text)
        if ack:
            _say_extmic_hint(ack)
    except Exception as e:  # noqa: BLE001
        log.warning("理解复述失败: %s", e)


# ── 位置（Chris 12-23 10:21）：App 位置变了（移动几百米 / 隔半小时 / 换时区）才调一次 RPC `cc.loc {name, tz}`，
#    手机自己把坐标翻成粗略地名。服务端记下，**下一条**交给 bot 的消息在 `[当前时间: …]` 下面插一行
#    `[位置: <地名> · 时区 <tz>]`（时区不是香港时再带当地时间），插完就清 —— 不是每句都带。
#    只收粗略地名和时区，不收坐标（精确位置走加号里的「发送位置」，App 直接发成一条文字）。

# ── App 诊断日志远程上传（Chris 12-24 19:20）：App 把 diag 日志用字节流 `cc.diag` 传上来，服务端落盘到
#    `~/.closecrab/app-diag/<设备>/`，不用再靠同一 Wi-Fi 的 devicectl 拉。按需拉：往
#    `~/.closecrab/app-diag/REQUEST` 写分钟数（`scripts/app-diag-pull.sh`），频道每 5 秒查一次，
#    查到就对房间里的 App 调 RPC `cc.diag.upload {minutes}`，App 收到后上传最近 N 分钟。
DIAG_TOPIC = "cc.diag"
DIAG_UPLOAD_RPC = "cc.diag.upload"
DIAG_DIR = os.path.expanduser("~/.closecrab/app-diag")
DIAG_REQUEST = os.path.join(DIAG_DIR, "REQUEST")
DIAG_MAX_BYTES = 30 * 1024 * 1024


def _diag_path(sender: str, name: str) -> str:
    """落盘路径：<DIAG_DIR>/<设备名或 identity>/<HKT 时间>-<文件名>；名字只留安全字符。"""
    import re
    from datetime import timezone, timedelta
    dev = re.sub(r"[^A-Za-z0-9._-]", "_", sender or "unknown")[:64] or "unknown"
    base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "diag.log"))[:80] or "diag.log"
    ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    return os.path.join(DIAG_DIR, dev, f"{ts}-{base}")


def _take_diag_request() -> int:
    """有 REQUEST 文件就读出分钟数（默认 30，限 1..1440）并删掉；没有返回 0。"""
    try:
        with open(DIAG_REQUEST, encoding="utf-8") as f:
            raw = f.read().strip()
        os.remove(DIAG_REQUEST)
    except FileNotFoundError:
        return 0
    except Exception as e:  # noqa: BLE001
        log.warning("读诊断日志请求失败: %s", e)
        return 0
    try:
        n = int(raw or 30)
    except ValueError:
        n = 30
    return max(1, min(n, 1440))


LOC_RPC = "cc.loc"
_LOC_NAME_MAX = 60


def _parse_loc(payload: str) -> Optional[dict]:
    """`cc.loc` 入参 → `{name, tz}`；不合法返回 None。tz 必须是 IANA 时区名（zoneinfo 认得）。"""
    try:
        d = _json.loads(payload or "{}")
    except Exception:  # noqa: BLE001
        log.debug("cc.loc 入参不是合法 JSON，忽略", exc_info=True)
        return None
    if not isinstance(d, dict):
        return None
    name = str(d.get("name") or "").strip()[:_LOC_NAME_MAX]
    tz = str(d.get("tz") or "").strip()
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            log.debug("cc.loc 的时区不认识，丢掉时区", exc_info=True)
            tz = ""
    if not name and not tz:
        return None
    return {"name": name, "tz": tz}


def _loc_line(loc: dict) -> str:
    """`[位置: 西贡 桥咀洲 · 时区 Asia/Hong_Kong]`；时区不是香港时补当地时间。"""
    parts = []
    if loc.get("name"):
        parts.append(loc["name"])
    tz = loc.get("tz") or ""
    if tz:
        seg = f"时区 {tz}"
        if tz not in ("Asia/Hong_Kong", "Asia/Shanghai", "Asia/Macau", "Asia/Taipei"):
            try:
                from zoneinfo import ZoneInfo
                seg += f"（当地 {datetime.now(ZoneInfo(tz)).strftime('%m-%d %H:%M')}）"
            except Exception:  # noqa: BLE001
                log.debug("算当地时间失败，位置串不带当地时间", exc_info=True)
        parts.append(seg)
    return f"[位置: {' · '.join(parts)}]"


def _inject_loc(content: str, loc: Optional[dict]) -> str:
    """在 `[当前时间: …]` 那行下面插位置行；没有那行就插在第一行后面。loc 为空原样返回。"""
    if not loc:
        return content
    lines = content.split("\n")
    at = next((i for i, l in enumerate(lines[:4]) if l.startswith("[当前时间:")), 0)
    lines.insert(at + 1, _loc_line(loc))
    return "\n".join(lines)


def _missing_atts_line(n: int) -> str:
    """附件没到齐时正文末尾那句（交给 bot，也是 App 上那行提示的意思）。"""
    return f"[另有 {n} 个附件没收到（上传失败或超时），这条只带了收到的部分]"


def _voice_bundle_content(transcript: str, typed: str, attached_lines: list, suffix: str, now_hkt: str,
                          quote_block: str = "", missing: int = 0) -> str:
    """带附件 / 字的那段语音交给 bot 的那条：头三行同 `_voice_content`（`[from: …]` 后面再带「· 图片 N 张」）；
    正文先转写、再输入框里的字、再每个附件一行 `[Attached …]`（跟 `cc.post` 同一种写法），缺附件末尾一句。"""
    parts = [t for t in [transcript.strip(), typed.strip()] if t] + list(attached_lines)
    if missing:
        parts.append(_missing_atts_line(missing))
    body = "\n".join(parts)
    if quote_block:
        body = app_quote.with_body(quote_block, body)
    return f"[channel: voice]\n[当前时间: {now_hkt}]\n[from: CloseCrab App · 按住说话{suffix}]\n{body}"


class _SeenIds:
    """TTL 内同一个 id 只放行一次。只在 livekit 线程的 loop 里用，不加锁。"""

    def __init__(self, ttl: float = _CHAT_DEDUP_TTL):
        self.ttl = ttl
        self._seen: dict[str, float] = {}

    def admit(self, key: str, now: float) -> bool:
        # 顺手清过期的（时钟往回拨的也清掉，别让一个「未来」时刻永久挡住）。
        for k in [k for k, t in self._seen.items() if now - t >= self.ttl or now < t]:
            del self._seen[k]
        if key in self._seen:
            return False
        self._seen[key] = now
        return True

    def forget(self, key: str) -> None:
        self._seen.pop(key, None)


def _hkt_now() -> str:
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M HKT")


def _chat_content(text: str, now_hkt: str) -> str:
    """交给 bot 的那条消息。头三行跟 Zello 那条同一种格式，bot 的 prompt 认得。"""
    return f"[channel: text]\n[当前时间: {now_hkt}]\n[from: CloseCrab App]\n{text}"


def _voice_content(text: str, now_hkt: str, quote_block: str = "") -> str:
    """交给 bot 的那条消息。跟 Zello PTT 那条同一种格式；第一行 `[channel: voice]`
    让 bot 按语音模式作答（飞书接这一轮时认 `voice=True`，不会再在前面套一层头）。
    `quote_block`：带引用时的引用块（`app_quote.block`），插在 `[from: …]` 和转写之间、空一行。"""
    body = app_quote.with_body(quote_block, text) if quote_block else text
    return f"[channel: voice]\n[当前时间: {now_hkt}]\n[from: CloseCrab App · 按住说话]\n{body}"


def _voice_suffix(mime: str, name: str) -> str:
    """按 mime（优先）或文件名定后缀；都认不出就当 m4a（App 发的就是它）。"""
    suf = _VOICE_SUFFIX_BY_MIME.get((mime or "").split(";")[0].strip().lower())
    if suf:
        return suf
    ext = os.path.splitext(name or "")[1].lower()
    return ext if ext in _VOICE_SUFFIXES else ".m4a"


#: 短于这个的 App 语音不转写、按没人声处理（Chris 12-17 16:10：0.1″ / 0.2″ 两段近乎静音，转写编出了
#: 「零点零分」和一大段 Coze 教程）。新 App 自己也丢 < 0.5 秒的，这里兜老 App / 别的客户端。
_VOICE_MIN_SECONDS = 0.5


def _wav_seconds(path: str | None) -> float | None:
    """wav 的时长；读不了返回 None（不判）。"""
    if not path:
        return None
    import wave
    try:
        with wave.open(path) as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:  # noqa: BLE001
        log.debug("读 wav 时长失败", exc_info=True)
        return None


def _archive_app_voice(path: str, root: str | None = None, keep: int | None = None) -> str | None:
    """把 App 发来的一段原样存一份，**总共只留最近 `keep` 段**。返回存下的 wav 路径，失败 None。

    规格跟飞书语音语料（`utils/stt.archive_voice_corpus`）一样：`app-<日期>/NNN.wav` ＋
    `NNN.json`，48 kHz 单声道，**先 wav 后 json**（推送进程拿 json 当 wav 写完的判据）；
    另外留一份原始 m4a（`NNN.m4a`），重放到 STT 时跟线上收到的字节完全一样。
    2026-12-07 静音被转写成解说词那几段没留下来，没法复盘 —— 这个就是补那个洞。不受 STT_AB_DEBUG 控制。
    """
    import glob
    import shutil
    import subprocess
    import wave
    from datetime import datetime
    root = root or _VOICE_ARCHIVE_ROOT
    keep = _VOICE_ARCHIVE_KEEP if keep is None else keep
    try:
        day = datetime.now().strftime("%Y%m%d")
        out = os.path.join(root, f"app-{day}")
        os.makedirs(out, exist_ok=True)
        # 序号取已有最大值 + 1，不能数文件个数 —— 删旧的之后个数会变小，新的就覆盖了别人
        nums = [int(os.path.basename(f)[:3]) for f in glob.glob(os.path.join(out, "[0-9][0-9][0-9].json"))]
        seq = max(nums, default=0) + 1
        wav = os.path.join(out, f"{seq:03d}.wav")
        # 绝对路径 + close_fds=False → posix_spawn，避开 macOS fork 带 gRPC 线程的崩溃（见 voice/livekit_out.py）
        subprocess.run([shutil.which("ffmpeg") or "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", path,
                        "-ac", "1", "-ar", "48000", wav], check=True, timeout=30, close_fds=False)
        shutil.copyfile(path, os.path.join(out, f"{seq:03d}{os.path.splitext(path)[1] or '.m4a'}"))
        with wave.open(wav) as w:
            dur = w.getnframes() / w.getframerate()
        with open(os.path.join(out, f"{seq:03d}.json"), "w") as f:
            _json.dump({"seq": seq, "dur_sec": round(dur, 2), "source": "closecrab-app",
                        "bytes": os.path.getsize(path),
                        "wall": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}, f)
        # 只留最近 keep 段：按 json 的修改时间排（跨日期目录）
        metas = sorted(glob.glob(os.path.join(root, "app-*", "*.json")), key=os.path.getmtime)
        for m in metas[:-keep] if keep > 0 else metas:
            base = m[:-5]
            for f in glob.glob(base + ".*"):
                try:
                    os.unlink(f)
                except OSError:
                    pass
        log.info("App 语音已存档: %s (%.1fs)", wav, dur)
        return wav
    except Exception as e:  # noqa: BLE001
        log.warning("App 语音存档失败（不影响转写）: %s", e)
        return None


def _transcript_payload(clip_id: str, status: str, text: str) -> str:
    return _json.dumps({"id": clip_id, "status": status, "text": text if status == "ok" else ""},
                       ensure_ascii=False, separators=(",", ":"))


def _echo_line(status: str, text: str) -> str:
    """App 聊天框里那行回显，跟飞书里的写法一致。"""
    if status == "ok" and text:
        return f"📱🎤 CloseCrab 语音：{text}"
    if status == "no_voice":
        return "🎤 CloseCrab App 这段语音里没听到声音"
    return "⚠️ CloseCrab App 的语音没识别出来，请再说一遍或改打字"


def _publish_transcript(sender: str, clip_id: str, status: str, text: str) -> None:
    """【任意线程】把转写结果发回给发送方 App。没连上 / 没有 id 就算了（这一路是旁路）。"""
    payload = _transcript_payload(clip_id, status, text) if clip_id else None

    async def _do(room) -> None:  # noqa: ANN001
        try:
            if payload is not None:   # 老版 App 不带 id：只发下面那行聊天框回显
                await room.local_participant.publish_data(
                    payload.encode("utf-8"), reliable=True, topic=_TRANSCRIPT_TOPIC,
                    destination_identities=[sender])
        except Exception as e:  # noqa: BLE001
            log.warning("转写结果回传 App 失败: %s", e)
        # 新版 App（带 clip id）把转写直接写进自己那个语音气泡里，再回显一行就是同一句话两遍
        # （负责人 12-07 22:51 要去重）。只给老版 App（不带 id、收不到上面那条）补聊天框回显。
        if payload is not None:
            return
        # 走 LiveKit 的 lk.transcription 文本流 —— 老版 App 的聊天框（session.messages）本来就收它。
        line = _echo_line(status, text)
        try:
            seg = f"ccv-{clip_id or line_ids.new_line_body()}"
            await room.local_participant.send_text(
                line, topic="lk.transcription", destination_identities=[sender],
                attributes={"lk.transcription_final": "true", "lk.segment_id": seg,
                            **app_chat_shadow.attrs_for(seg)})
        except Exception as e:  # noqa: BLE001
            log.warning("回显到 App 聊天框失败: %s", e)

    livekit_out.run_in_room(_do)


#: 段 id 前缀 → 影子里的 side。App 按前缀决定画法（ChatView.swift）：
#:   ccu- 右边（主人说的）  ccm- / ccr- 左边（bot）  ccn- 居中灰字（提示 / 回执 / 别的 bot 来的指令）
_SIDE_BY_PREFIX = {"ccu": "user", "ccm": "bot", "ccr": "bot", "ccn": "notice", "cca": "user", "ccv": "user",
                   "ccf": "bot", "cck": "bot"}

#: 别的 bot 发来的指令 / 回执在 App 里只显示前这么多字（灰字一大坨没法读；完整的在飞书里）。
_NOTICE_MAX_CHARS = 1000
_INBOX_LINE_MAX_CHARS = 500


def _seg_id(prefix: str) -> str:
    """段 id：前缀 ＋ `line_ids.new_line_body()`（毫秒 hex ＋ 8 位随机 hex，S1）。
    原来是毫秒 ＋ 进程内计数，计数器重启归零，跨重启可能撞。"""
    return f"{prefix}-{line_ids.new_line_body()}"


def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _publish_line(line: str, segment_id: str, *, source: str = "", voice_ref: str = "",
                  atts: Optional[list] = None, turn_log: Optional[str] = None) -> None:
    """【任意线程】往 App 聊天框发一行（房间里所有人）。没连上就算了（旁路）。

    **先记影子**（`app_chat_shadow`，同一个段 id）：App 不在场时发的行，回来后靠 `cc.history` 补出来。
    side 由段 id 前缀定（`_SIDE_BY_PREFIX`），`source` 是这一行从哪条路来的（原样交给影子，
    由 `app_chat_shadow.source_of` 归成 app / voice / feishu / inbox）。

    `atts`（附件元数据）非空时：`cc.line.atts` → `lk.transcription` → 缩略图，发给房间里所有 App。
    附件标记里的服务器路径在这里兜底抹掉（正常调用方已经先登记、换成「[图片]」了）。
    """
    if app_files.has_marker(line):
        line = app_files.scrub_markers(line)[0]
    side = _SIDE_BY_PREFIX.get(segment_id.split("-", 1)[0], "bot")
    row = app_chat_shadow.record(segment_id, side, source, line, voice_ref=voice_ref, atts=atts, log=turn_log)
    extra = app_chat_shadow.line_attrs(row)   # S7：cc.oseq / cc.trev / cc.ts …，新 App 读，老 App 忽略

    async def _do(room) -> None:  # noqa: ANN001
        if atts:
            await app_files.publish_atts_line(room, segment_id, line, list(atts), _app_identities(room), extra=extra)
            return
        try:
            await room.local_participant.send_text(
                line, topic="lk.transcription",
                attributes={"lk.transcription_final": "true", "lk.segment_id": segment_id, **extra})
        except Exception as e:  # noqa: BLE001
            log.warning("同步到 App 聊天框失败: %s", e)

    livekit_out.run_in_room(_do)


def _publish_to_other_devices(line: str, segment_id: str, sender: str, quote: Optional[dict] = None) -> None:
    """【任意线程】主人在一台设备（手机）上说的话，同步显示到房间里的其他 App（Mac 等）。

    Chris 12-10 21:22：飞书手机端和电脑端是同步的，CloseCrab 的手机和 Mac 也该一样。只发给除发送方以外的
    App 用户（`_app_sender_ok`）；发送方自己已经画过这条，不回给它。影子在调用方已记过，这里不重复记。
    段 id 前缀 `cca-`（打字）/ `ccv-`（语音转写），App 把它们和 `ccu-` 一样画在右边。
    `quote`（引用预览）给了就先发一包 `cc.line.quote`，再发这行字（同 `cc.line.atts` 的顺序）。
    """
    async def _do(room) -> None:  # noqa: ANN001
        try:
            dest = [ident for ident in list(getattr(room, "remote_participants", {}) or {})
                    if ident != sender and _app_sender_ok(ident)]
            if not dest:
                return
            if quote:
                await _publish_line_quote(room, segment_id, quote, dest)
            await room.local_participant.send_text(
                line, topic="lk.transcription", destination_identities=dest,
                attributes={"lk.transcription_final": "true", "lk.segment_id": segment_id,
                            **app_chat_shadow.attrs_for(segment_id)})
        except Exception as e:  # noqa: BLE001
            log.warning("同步到其他设备的 App 失败: %s", e)

    livekit_out.run_in_room(_do)


async def _publish_line_quote(room, segment_id: str, quote: dict, dest: list) -> None:  # noqa: ANN001
    """【livekit loop】数据包 `cc.line.quote {v, id, quote}`，紧挨在那行 `lk.transcription` 之前发（reliable）。
    App 的 SDK 读不到 `lk.transcription` 的 attributes，所以跟 `cc.line.atts` / `cc.reply.meta` 一样另发一包。
    老 App 没有这个 topic 的处理器，直接丢 —— 只是看不到引用块，正文不受影响。"""
    if not dest:
        return
    try:
        await room.local_participant.publish_data(
            app_quote.line_quote_payload(segment_id, quote), reliable=True,
            topic=app_quote.LINE_QUOTE_TOPIC, destination_identities=list(dest))
    except Exception as e:  # noqa: BLE001
        log.warning("cc.line.quote 发送失败 %s: %s", segment_id, e)


#: S5：按 id 取一行。
LINE_GET_RPC = "cc.line.get"
#: 取消一条还在排队的 App 消息（Chris 12-17 01:00，`core/app_queue`）。
LINE_CANCEL_RPC = "cc.line.cancel"
#: 已取消的那条按原编号重发（App「已取消 · 重发」，12-17）；记住最近这么多条怎么再交一遍
LINE_RESUBMIT_RPC = "cc.line.resubmit"
_RESUBMIT_KEEP = 200
#: 收下多久还没开跑就算「排队中」（推一次状态给 App；马上就开跑的不闪一下「排队中」）。
QUEUED_AFTER = 1.0


def _mark_queued(seg: str, core=None) -> None:  # noqa: ANN001
    """【livekit loop】收下一条 App 消息：登记进排队表；`QUEUED_AFTER` 秒后还没开跑、**而且 bot 确实在忙**，
    才把影子状态改成 queued 并推给 App（不在忙却没开跑的，是急停词 / 命令这类不进锁的消息，不该挂「排队中」）。"""
    app_queue.enqueue(seg)

    def _busy() -> bool:
        try:
            return any(getattr(w, "is_busy", False) for w in list(getattr(core, "_workers", {}).values()))
        except Exception:  # noqa: BLE001
            log.debug("查 worker 忙不忙失败，按不忙算", exc_info=True)
            return False

    def _later() -> None:
        if app_queue.state(seg) == app_queue.QUEUED and _busy():
            row = app_chat_shadow.set_state(seg, "queued")
            if row:
                livekit_out.publish_line_state(row)
                log.info("排队中已推给 App: %s", seg)
    try:
        asyncio.get_running_loop().call_later(QUEUED_AFTER, _later)
    except RuntimeError:
        pass   # 不在事件循环里（测试直接调）


#: 停掉当前前台这一轮（App 长按「处理中」卡片，Chris 12-17 00:58）。后台任务不动。
TURN_STOP_RPC = "cc.turn.stop"
TURN_STOP_TIMEOUT = 10.0


def post_ack(seg: str, row: Optional[dict]) -> dict:
    """`cc.post` 成功回包（S2）：`{ok, id, oseq, trev, ts}`。老 App 只读 ok / id，多出的键忽略。"""
    out: dict = {"ok": True, "id": seg}
    if row:
        for k in ("oseq", "trev"):
            if isinstance(row.get(k), int):
                out[k] = row[k]
        if row.get("ts") is not None:
            out["ts"] = row["ts"]
        if row.get("state"):
            out["state"] = row["state"]
    return out


class LiveKitChannel(Channel):
    """App 那一路。每个 bot 进程一个，main.py 建好后 `core.attach_channel()` + `attach()`。"""

    def __init__(self, core: "BotCore", stt: "STTEngine | None" = None, bot_name: str = ""):
        self._core = core
        self._stt = stt
        self._bot_name = bot_name
        self._chat_seen: _SeenIds | None = None     # 懒建
        self._voice_seen: _SeenIds | None = None    # 跟文字分开记，两种流的 id 不该互相挡
        # 正在收 / 正在转写、影子里还没有那一行的 `cc.voice` 流 id：`cc.line.get ccv-<id>` 回 pending，
        # App 据此分清「服务端在处理」和「根本没收到」（Chris 12-17 13:54：语音显示发出、服务端没收到）。
        # 读流在 livekit loop、转写在 BotCore loop，两边只做 add / discard / in，靠 GIL 足够。
        self._voice_inflight: set[str] = set()
        # 交给 BotCore 的每条 App 消息怎么再交一遍（行 id → 造协程的函数）：取消后「重发」用同一个编号原样再交
        # （Chris 12-17 14:55）。只留最近 _RESUBMIT_KEEP 条，进程重启就没了（App 提示重新发）。
        self._resubmit: "collections.OrderedDict[str, Callable[[], Any]]" = collections.OrderedDict()
        self._tasks: set = set()                    # 读流的 task，留强引用防被 GC
        self._file_seen: _SeenIds | None = None     # cc.file.up 的流 id（10 分钟）
        self._upload_status: dict[str, tuple[str, float]] = {}   # att id → (ack 状态, 时刻)，cc.post 快速失败用
        self._posts: dict[str, tuple[asyncio.Future, float]] = {}  # cid → (结果, 时刻)：重试幂等
        self._react_debounce: Optional[app_react.Debouncer] = None   # 表情 → 开一轮的合并窗口（livekit loop 里用）

    # ── Channel 基类 ──────────────────────────────────────────────────────

    async def start(self):
        self.attach()

    async def stop(self):
        livekit_out.remove_room_handler(self._register)

    async def send_message(self, target: str, text: str):
        await self._reply(text)

    # ── 别的通道里发生的事，显示到 App 聊天框 ───────────────────────────────
    #
    # Chris 12-09 20:55 要两边一致。走 `lk.transcription`（App 的 session.messages 本来就收），
    # 段 id 的前缀告诉 App 画在哪边：`ccu-` 是主人说的（右边），`ccm-` 是 bot 的回复（左边，
    # 不用 `ccr-` —— 那个前缀 App 会当成播放器里的一段、挂上重播按钮），`ccn-` 是提示（居中灰字，
    # 12-10 加：inbox 回执 / 多阶段进度 / 别的 bot 发来的指令）。

    async def show_user_message(self, user_key: str, msg: UnifiedMessage) -> None:
        text = (msg.metadata.get("display_text") or "").strip()
        if not text:
            return
        source = str(msg.metadata.get("source") or "")
        atts: list = []
        if app_files.has_marker(text):
            # 飞书发来的图 / 文件：登记进附件仓库（硬链接 /tmp 那份），文字里换成「[图片]」，
            # **路径不出服务器**（设计 §2.3、§0.3 的隐私口子）。bot 自己看到的正文不受影响。
            try:
                text, atts = await asyncio.get_running_loop().run_in_executor(
                    None, app_files.register_markers, text)
            except Exception:  # noqa: BLE001
                log.warning("登记飞书附件失败，只抹路径", exc_info=True)
                text, atts = app_files.scrub_markers(text)[0], []
        if source == "inbox":
            sender = str(msg.metadata.get("sender") or "inbox")
            line = f"📨 {sender}：{_clip(text, _INBOX_LINE_MAX_CHARS)}"
            # inbox 来的一律是 bot 派来的指令 → 灰字提示（2027-01-01 起发件人叫 chris、
            # 以 -voice 结尾的都不当真人：from 是写入方自填的）
            _publish_line(line, _seg_id("ccn"), source="inbox", atts=atts)
        else:
            line = f"🎤 飞书语音：{text}" if msg.metadata.get("voice") else f"💬 飞书：{text}"
            seg = _seg_id("ccu")
            # 飞书私聊里主人说的话：bot 回点表情时 App 上这一行也挂上（飞书原消息由飞书通道挂）
            msg.metadata.setdefault("app_line", seg)
            _publish_line(line, seg, source=source, atts=atts)

    async def show_bot_reply(self, user_key: str, text: str, *, origin: str = "") -> None:
        line = livekit_out._reply_line(text or "")
        if line:
            _publish_line(line, _seg_id("ccm"), source=origin)

    async def show_notice(self, user_key: str, text: str, *, origin: str = "") -> None:
        line = _clip(livekit_out._reply_line(text or ""), _NOTICE_MAX_CHARS)
        if line:
            _publish_line(line, _seg_id("ccn"), source=origin)

    async def show_external(self, user_key: str, kind: str, text: str, *,
                            sender: str = "", origin: str = "", human: bool = False) -> None:
        """BotCore 扇出过来的（inbox 回合等）。跟基类一样转给上面三个，只是把 `origin` 带进影子。"""
        if kind == "reply":
            await self.show_bot_reply(user_key, text, origin=origin or "inbox")
        elif kind == "notice":
            await self.show_notice(user_key, text, origin=origin or "inbox")
        else:
            await super().show_external(user_key, kind, text, sender=sender, origin=origin, human=human)

    async def send_to_user(self, user_key: str, text: str):
        await self._reply(text)

    # ── 接到房间上 ────────────────────────────────────────────────────────

    def attach(self) -> None:
        """挂到 livekit_out 那条唯一的房间连接上。要在它连房间之前调（main.py 里在语音 client 启动前）。"""
        livekit_out.add_room_handler(self._register)
        # App 底部那行小灰字（`cc.status`）先给一份空闲的：ctx · 轮次 · worker · 模型。
        # 这时候多半还没连上房间 —— livekit_out 会记下来，连上时补发（见 `publish_status`）。
        # 之后每一轮的开始 / 过程 / 结束由 BotCore 发（`_handle_message_locked`）。
        publish = getattr(self._core, "publish_app_status", None)
        if callable(publish):
            publish(busy=False)

    def _register(self, room) -> None:  # noqa: ANN001
        """【livekit 线程】每次连上房间（含重连）回调一次：在新 room 上注册两个流处理器。"""
        try:
            room.register_text_stream_handler(_CHAT_TOPIC, self._on_chat_stream)
            log.info("App 文字消息处理器已注册: topic=%s", _CHAT_TOPIC)
        except Exception:
            log.exception("注册文本流处理器失败: %s", _CHAT_TOPIC)
        try:
            room.register_byte_stream_handler(_VOICE_TOPIC, self._on_voice_stream)
            log.info("App 语音处理器已注册: topic=%s", _VOICE_TOPIC)
        except Exception:
            log.exception("注册字节流处理器失败: %s", _VOICE_TOPIC)
        # 图片和文件：附件仓库跟这个房间走；上行字节流 ＋ 提交 RPC ＋ 取回 RPC。
        try:
            app_files.configure(app_files.room_name() or str(getattr(room, "name", "") or ""))
        except Exception:
            log.exception("附件仓库初始化失败")
        try:
            room.register_byte_stream_handler(app_files.UP_TOPIC, self._on_file_stream)
            room.local_participant.register_rpc_method(app_files.POST_RPC, self._rpc_post)
            app_files.register_get_rpc(room)
            log.info("App 附件处理器已注册: %s / %s / %s", app_files.UP_TOPIC, app_files.POST_RPC,
                     app_files.GET_RPC)
        except Exception:
            log.exception("注册附件处理器失败")
        try:
            room.register_byte_stream_handler(DIAG_TOPIC, self._on_diag_stream)
            self._diag_room = room
            if not getattr(self, "_diag_watch_started", False):
                self._diag_watch_started = True
                self._spawn(self._diag_request_watch())
            log.info("App 诊断日志处理器已注册: topic=%s", DIAG_TOPIC)
        except Exception:
            log.exception("注册诊断日志处理器失败: %s", DIAG_TOPIC)
        try:
            room.local_participant.register_rpc_method(LINE_CANCEL_RPC, self._rpc_line_cancel)
            log.info("取消排队消息 RPC 已注册: %s", LINE_CANCEL_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LINE_CANCEL_RPC)
        try:
            room.local_participant.register_rpc_method(LINE_RESUBMIT_RPC, self._rpc_line_resubmit)
            log.info("已取消的重发 RPC 已注册: %s", LINE_RESUBMIT_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LINE_RESUBMIT_RPC)
        try:
            room.local_participant.register_rpc_method(TURN_STOP_RPC, self._rpc_turn_stop)
            log.info("停止这一轮 RPC 已注册: %s", TURN_STOP_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", TURN_STOP_RPC)
        try:
            room.local_participant.register_rpc_method(LINE_GET_RPC, self._rpc_line_get)
            log.info("按 id 取一行 RPC 已注册: %s", LINE_GET_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LINE_GET_RPC)
        try:
            room.local_participant.register_rpc_method(LOC_RPC, self._rpc_loc)
            log.info("位置 RPC 已注册: %s", LOC_RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", LOC_RPC)
        try:
            room.local_participant.register_rpc_method(app_react.RPC, self._rpc_react)
            log.info("App 表情回应 RPC 已注册: %s", app_react.RPC)
        except Exception:
            log.exception("注册 RPC 失败: %s", app_react.RPC)
        # A2UI 卡片（`closecrab/ui/`）：App 点卡片 → `cc.ui.action`。卡片是聊天影子里的一行，补拉走 `cc.history`。
        try:
            room.local_participant.register_rpc_method(app_ui.ACTION_RPC, self._rpc_ui_action)
            log.info("A2UI 卡片 RPC 已注册: %s", app_ui.ACTION_RPC)
        except Exception:
            log.exception("注册 A2UI 卡片 RPC 失败")
        # 能力声明（`cc.caps`）：新 App 看到 quote 才走结构化引用。每次连上（含重连）写一次，跟 cc.status 补发同一时机。
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            log.debug("不在事件循环里（测试直接调），cc.caps 不写")
        else:
            self._spawn(self._publish_caps(room))

    async def _rpc_line_cancel(self, data) -> str:  # noqa: ANN001
        """RPC `cc.line.cancel {id}`：取消一条还在排队的 App 消息（按行 id，不按文字）。

        回包 `{ok:true, status:"cancelled"|"running"|"done"|"unknown"}`：cancelled ＝ 摘掉了、不会交给 bot（影子状态改
        cancelled 并推 `cc.line.state`）；running ＝ 正在处理（App 提示「长按处理中卡片停止」）；done ＝ 已处理完；
        unknown ＝ 不是这次进程收下的（太老 / 服务端重启过）。`{ok:false, error:"bad_request"}`。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("cc.line.cancel 入参不是合法 JSON", exc_info=True)
            req = {}
        line_id = req.get("id") if isinstance(req, dict) else None
        if not _app_sender_ok(caller) or not isinstance(line_id, str) or not app_files.valid_id(line_id):
            return _json.dumps({"ok": False, "error": "bad_request"})
        status = app_queue.cancel(line_id)
        if status == app_queue.CANCELLED:
            row = app_chat_shadow.set_state(line_id, "cancelled")
            if row:
                livekit_out.publish_line_state(row)
        log.info("cc.line.cancel %s (from=…%s) → %s", line_id, caller[-8:], status)
        return _json.dumps({"ok": True, "status": status})

    def _remember_resubmit(self, seg: str, make) -> None:  # noqa: ANN001
        self._resubmit[seg] = make
        self._resubmit.move_to_end(seg)
        while len(self._resubmit) > _RESUBMIT_KEEP:
            self._resubmit.popitem(last=False)

    async def _rpc_line_resubmit(self, data) -> str:  # noqa: ANN001
        """RPC `cc.line.resubmit {id}`：已取消的那条按**同一个编号**重新交给 bot（App「已取消 · 重发」）。

        回包 `{ok:true, status:"resubmitted"|"running"|"queued"|"done"|"unknown"}`：resubmitted ＝ 重新排进去了（影子状态
        改回 received 并推 `cc.line.state`，之后照常推 queued / submitted）；unknown ＝ 这个进程没收过它（重启过 / 太老），
        App 提示重新发。`{ok:false, error:"bad_request"|"not_ready"}`。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("cc.line.resubmit 入参不是合法 JSON", exc_info=True)
            req = {}
        line_id = req.get("id") if isinstance(req, dict) else None
        if not _app_sender_ok(caller) or not isinstance(line_id, str) or not app_files.valid_id(line_id):
            return _json.dumps({"ok": False, "error": "bad_request"})
        make = self._resubmit.get(line_id)
        if make is None:
            status = "unknown"
        else:
            status = app_queue.requeue(line_id)
        if status in ("revived", "requeued"):
            row = app_chat_shadow.set_state(line_id, "received")
            if row:
                livekit_out.publish_line_state(row)
            _mark_queued(line_id, self._core)
        if status == "revived":
            # 原来那条还在排队等锁：原地复活，它到时照常跑，不再交第二遍
            status = "resubmitted"
        elif status == "requeued":
            if self._post(make(), "App 重发") is None:
                app_queue.mark_dropped(line_id)
                row = app_chat_shadow.set_state(line_id, "cancelled")
                if row:
                    livekit_out.publish_line_state(row)
                return _json.dumps({"ok": False, "error": "not_ready"})
            status = "resubmitted"
        log.info("cc.line.resubmit %s (from=…%s) → %s", line_id, caller[-8:], status)
        return _json.dumps({"ok": True, "status": status})

    async def _rpc_loc(self, data) -> str:  # noqa: ANN001
        """RPC `cc.loc {name, tz}`：App 位置变了时调一次。记下来，下一条交给 bot 的消息带上位置行（`_inject_loc`）。
        回包 `{ok:true}` / `{ok:false, error:"bad_request"}`。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        if not _app_sender_ok(caller):
            return _json.dumps({"ok": False, "error": "bad_request"})
        loc = _parse_loc(str(getattr(data, "payload", "") or ""))
        if loc is None:
            return _json.dumps({"ok": False, "error": "bad_request"})
        # 跟上次交给 bot 的位置一样就不再插：App 每次重连、每隔半小时、几台设备各自都会调 cc.loc，
        # 地名没变也照调；上下文里已经有了，再插一行纯属浪费（Chris 12-28 11:18）。
        line = _loc_line(loc)
        if line == getattr(self, "_loc_last_line", None):
            self._loc_pending = None
            log.info("App 位置未变 (from=…%s)，不再插: %s", caller[-8:], line)
            return _json.dumps({"ok": True})
        self._loc_pending = loc
        log.info("App 位置更新 (from=…%s): %s", caller[-8:], line)
        return _json.dumps({"ok": True})

    async def _rpc_turn_stop(self, data) -> str:  # noqa: ANN001
        """RPC `cc.turn.stop {log?}`：停掉当前前台这一轮（App 长按「处理中」卡片）。

        走跟打字急停同一个出口 `BotCore.interrupt_worker`（worker 软中断，默认放过后台子 agent / 后台任务，3ae9e07），
        但**不往聊天里写一行「停」**。回包 `{ok:true, stopped:bool}`（false ＝ 当时没有在跑的一轮）/
        `{ok:false, error:"bad_request"|"not_ready"|"timeout"|"failed"}`。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        if not _app_sender_ok(caller):
            return _json.dumps({"ok": False, "error": "bad_request"})
        app_attention.note("cc.turn.stop", caller)
        core = self._core
        fut = self._post(core.interrupt_worker(core.session_key()), "停止这一轮")
        if fut is None:
            return _json.dumps({"ok": False, "error": "not_ready"})
        try:
            stopped = bool(await asyncio.wait_for(asyncio.wrap_future(fut), TURN_STOP_TIMEOUT))
        except asyncio.TimeoutError:
            return _json.dumps({"ok": False, "error": "timeout"})
        except Exception as e:  # noqa: BLE001
            log.warning("cc.turn.stop 失败: %s", e)
            return _json.dumps({"ok": False, "error": "failed"})
        log.info("cc.turn.stop (from=…%s) → stopped=%s", caller[-8:], stopped)
        return _json.dumps({"ok": True, "stopped": stopped})

    async def _rpc_line_get(self, data) -> str:  # noqa: ANN001
        """RPC `cc.line.get {id}`（S5）：引用跳转、未确认核对、重启后核对用。
        回 `{status: "pending"}`（cc.post 还在处理）/ `{status: "line", line}` / `"unknown"`（影子没加载完）/ `"gone"`。"""
        try:
            req = _json.loads(getattr(data, "payload", "") or "{}") or {}
        except Exception:  # noqa: BLE001
            log.debug("cc.line.get 入参不是合法 JSON", exc_info=True)
            req = {}
        line_id = req.get("id") if isinstance(req, dict) else None
        if not isinstance(line_id, str) or not app_files.valid_id(line_id):
            return app_files.dumps({"ok": False, "error": "bad_request"})
        if line_id.startswith("cca-"):
            p = self._posts.get(line_id[4:])
            if p is not None and not p[0].done():
                return app_files.dumps({"ok": True, "status": "pending"})
        s = app_chat_shadow.get()
        if line_id.startswith("ccv-") and line_id[4:] in self._voice_inflight:
            # 语音流在收 / 在转写：影子里还没有这一行 ⇒ pending（有了就照常回 line）
            if s is None or s.get_line(line_id) is None:
                return app_files.dumps({"ok": True, "status": "pending"})
        if s is None:
            return app_files.dumps({"ok": True, "status": "unknown"})
        if not s._loaded.is_set():
            await asyncio.get_running_loop().run_in_executor(None, s.wait_loaded, app_chat_shadow.LOAD_WAIT)
        return app_files.dumps(s.line_status(line_id))

    # ── A2UI 卡片（`<ask-form>` / `<confirm-action>`，closecrab/ui/） ─────────────

    def push_ui(self, sid: str) -> bool:
        """【任意线程】BotCore 建好一张卡后调：等这一轮回复进了影子，再把卡片记成影子里的一行、经 `cc.ui` 推给所有 App
        （`app_ui.enqueue_new_card`）。"""
        from ..ui.store import get_store
        app_ui.enqueue_new_card(get_store(getattr(self._core, "bot_name", None)), sid)
        return True

    def push_ui_now(self, sid: str) -> None:
        """【任意线程】讲课投屏分段：前一段播完，这张 show 卡现在就记影子并推（`closecrab/ui/card_timing.py`）。"""
        from ..ui.store import get_store
        app_ui.push_card_now(get_store(getattr(self._core, "bot_name", None)), sid)

    async def _rpc_ui_action(self, data) -> str:  # noqa: ANN001
        """RPC `cc.ui.action`：App 在卡片上点了按钮。入参 `{"message": <A2UI v1.0 renderer→agent 消息>, "gesture"?}`。

        回 `{ok, result: "sent_to_model"|"logged"|"rejected", sid?, line?, reason?, detail?}`。通过校验 ⇒ 改影子里卡片那一行、
        新快照推给所有 App（另一台设备上的卡同步变只读）→ 那句人话作为用户的一行记进影子、显示在所有 App 上 → 交给 bot 开一轮。
        确认卡只做票据校验和告诉模型，不执行任何动作（见 `closecrab/ui/confirm.py`）。只认 App 用户调。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        if not _app_sender_ok(caller):
            return _json.dumps({"ok": False, "result": "rejected", "reason": "bad_request"})
        req = app_ui.parse_json(data)
        if req is None:
            return _json.dumps({"ok": False, "result": "rejected", "reason": "bad_request"})
        app_attention.note(app_ui.ACTION_RPC, caller)
        from ..ui.store import get_store
        store = get_store(getattr(self._core, "bot_name", None))
        try:
            res = store.handle_action(req)
        except Exception:  # noqa: BLE001
            log.exception("cc.ui.action 处理失败")
            return _json.dumps({"ok": False, "result": "rejected", "reason": "failed"})
        if res.changed:
            app_ui.publish_card(store, res.sid)
        log.info("cc.ui.action %s (from=…%s) → %s", res.sid or "-", caller[-8:], res.reply())
        if res.ok and res.result == "sent_to_model":
            if self._core_loop() is None:
                log.warning("卡片回答收下了但 bot 主通道还没就绪: %s", res.shown[:60])
            else:
                seg = _seg_id("cca")
                _mark_queued(seg, self._core)
                if self._post(self._submit_ui_answer(res.model_text, res.shown, seg, res.kind), "卡片回答") is not None:
                    _publish_line(res.shown, seg, source="app")
                    if res.gesture:
                        _say_gesture_confirm({_GESTURE_ATTR: res.gesture, _GESTURE_LABEL_ATTR: res.gesture_label})
        return _json.dumps(res.reply(), ensure_ascii=False)

    async def _submit_ui_answer(self, model_text: str, shown: str, seg: str, kind: str) -> None:
        """【BotCore 的 loop】卡片回答 → BotCore。头三行同打字那条，`[from: …]` 标出是哪种卡。"""
        src = {"confirm": "确认卡", "ui_card": "场景卡"}.get(kind, "卡片回答")
        content = f"[channel: text]\n[当前时间: {_hkt_now()}]\n[from: CloseCrab App · {src}]\n{model_text}"
        msg = self._make_msg(content, shown, voice=False, source="closecrab-app", app_line=seg)
        msg.metadata["ui_kind"] = kind
        await self._core.submit_from_channel(msg, self)

    async def _publish_caps(self, room) -> None:  # noqa: ANN001
        try:
            await room.local_participant.set_attributes({app_quote.CAPS_ATTR: app_quote.caps_value(),
                                                         BOOT_ATTR: _BOOT_ID})
            log.info("能力属性已写: %s=%s %s=%s", app_quote.CAPS_ATTR, app_quote.caps_value(), BOOT_ATTR, _BOOT_ID)
        except Exception as e:  # noqa: BLE001
            log.warning("写能力属性 %s 失败（新 App 会把引用折进正文，不丢）: %s", app_quote.CAPS_ATTR, e)

    async def _rpc_react(self, data) -> str:  # noqa: ANN001
        """RPC `cc.react`：给 bot 的一行点 / 撤回表情。回包 `{ok:true, id, reactions}` /
        `{ok:false, error:"bad_request"|"not_found"|"not_bot"|"not_ready"}`。成功后整份状态发给所有 App。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        req, err = app_react.parse_request(getattr(data, "payload", ""))
        if err or not _app_sender_ok(caller):
            return _json.dumps({"ok": False, "error": err or "bad_request"})
        app_attention.note("cc.react", caller)
        row, err = app_chat_shadow.set_reaction(req["id"], req["emoji"], req["on"])
        if row is None:
            log.info("cc.react %s %s → %s", req["id"], req["emoji"], err)
            return _json.dumps({"ok": False, "id": req["id"], "error": err})
        reactions = row.get("reactions") or {}
        payload = app_react.line_payload(req["id"], reactions, rrev=row.get("rrev"))

        async def _do(room) -> None:  # noqa: ANN001
            dest = _app_identities(room)
            if not dest:
                return
            try:
                await room.local_participant.publish_data(payload, reliable=True, topic=app_react.LINE_TOPIC,
                                                          destination_identities=dest)
            except Exception as e:  # noqa: BLE001
                log.warning("cc.line.react 发送失败 %s: %s", req["id"], e)

        livekit_out.run_in_room(_do)
        log.info("cc.react %s %s %s (from=…%s) → %s", req["id"], req["emoji"], "on" if req["on"] else "off",
                 caller[-8:], "".join(reactions))
        self._react_clicked(req["id"], req["emoji"], req["on"])
        return _json.dumps({"ok": True, "id": req["id"], "reactions": reactions, "rrev": row.get("rrev", 0)}, ensure_ascii=False)

    # ── 表情 → bot 开一轮（第二期） ───────────────────────────────────────────

    def _react_clicked(self, line_id: str, emoji: str, on: bool) -> None:
        """【livekit loop】`cc.react` 成功后：会开一轮的表情排进合并窗口，窗口到了再看要不要开。"""
        if self._react_debounce is None:
            self._react_debounce = app_react.Debouncer()
        if not self._react_debounce.click(line_id, emoji, on, time.monotonic()):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return      # 测试直接调、不在 loop 里：由测试自己 `_react_flush`
        self._spawn(self._react_later(self._react_debounce.window))

    async def _react_later(self, delay: float) -> None:
        await asyncio.sleep(delay + 0.05)
        self._react_flush(time.monotonic())

    def _react_flush(self, now: float) -> list:
        """窗口到了的那几条：按影子现状再过一遍（窗口里在别的设备撤了的去掉），剩下的合成一条交给 BotCore。返回交出去的 `[(id, 通知)]`（测试用）。"""
        from ..core import reactions as RX
        out = []
        for line_id, emojis in (self._react_debounce.due(now) if self._react_debounce else []):
            row = app_chat_shadow.get_line(line_id)
            still = set((row or {}).get("reactions") or {})
            items = [(e, RX.APP_TRIGGER[e]) for e in emojis if e in still]
            if not items:
                log.info("表情 %s 在合并窗口里撤光了，不开一轮: %s", "".join(emojis), line_id)
                continue
            text = RX.notice(items, RX.snippet((row or {}).get("text", "")),
                             latest=app_chat_shadow.is_latest_bot(line_id))
            display = f"{' '.join(e for e, _ in items)}（表情回应）"
            if self._post(self._submit_reaction(text, display), "App 表情回应") is None:
                continue
            log.info("App 表情 → bot: %s %s", line_id, "".join(e for e, _ in items))
            out.append((line_id, text))
        return out

    async def _submit_reaction(self, notice: str, display: str) -> None:
        """【BotCore 的 loop】表情回应 → BotCore。头三行同打字那条，`[from: …]` 标「表情回应」。"""
        content = f"[channel: text]\n[当前时间: {_hkt_now()}]\n[from: CloseCrab App · 表情回应]\n{notice}"
        msg = self._make_msg(content, display, voice=False, source="closecrab-app")
        msg.metadata["reaction"] = True
        await self._core.submit_from_channel(msg, self)

    # ── bot → 用户：`<react/>`（第二期） ─────────────────────────────────────

    async def react_to_user(self, msg: UnifiedMessage, emoji: str) -> bool:
        """【BotCore 的 loop】bot 这一轮写了 `<react emoji="…"/>`：挂到这一轮那条用户消息（App 上的那一行）上。
        `msg.metadata["app_line"]` 是那行的段 id（App 打字 `cca-` / 按住说话 `ccv-` / 飞书同步过来的 `ccu-`）；
        没有 ⇒ 这一轮不是用户在 App / 飞书私聊里说的话（表情回应、inbox、后台），不挂。"""
        line_id = str(msg.metadata.get("app_line") or "")
        if not line_id:
            return False
        row, err = app_chat_shadow.set_reaction(line_id, emoji, True, side="user")
        if row is None:
            log.info("<react> %s → %s 没挂上: %s", emoji, line_id, err)
            return False
        payload = app_react.line_payload(line_id, row.get("reactions") or {}, by_bot=True, hint=row.get("text", ""),
                                         rrev=row.get("rrev"))

        async def _do(room) -> None:  # noqa: ANN001
            dest = _app_identities(room)
            if not dest:
                return
            try:
                await room.local_participant.publish_data(payload, reliable=True, topic=app_react.LINE_TOPIC,
                                                          destination_identities=dest)
            except Exception as e:  # noqa: BLE001
                log.warning("cc.line.react (bot) 发送失败 %s: %s", line_id, e)

        livekit_out.run_in_room(_do)
        log.info("<react> %s → App %s", emoji, line_id)
        return True

    def _spawn(self, coro) -> None:  # noqa: ANN001
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _on_chat_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        """`register_text_stream_handler` 的回调：同步的，在 livekit loop 里被调。读流要另起 task。"""
        self._spawn(self._deliver_chat(reader, participant_identity))

    def _on_diag_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        self._spawn(self._deliver_diag(reader, participant_identity))

    async def _deliver_diag(self, reader, sender: str) -> str:  # noqa: ANN001
        """读完一个 `cc.diag` 字节流并落盘。先读完再判；只收 App 用户、上限 30 MiB。返回落盘路径（不收返回空串）。"""
        info = getattr(reader, "info", None)
        ok = _app_sender_ok(sender)
        buf, size, too_big = bytearray(), 0, False
        try:
            async for chunk in reader:
                size += len(chunk)
                if ok and not too_big:
                    if size > DIAG_MAX_BYTES:
                        too_big = True
                        buf.clear()
                    else:
                        buf.extend(chunk)
        except Exception as e:  # noqa: BLE001
            log.warning("读 App 诊断日志流失败 (from=%s): %s", sender, e)
            return ""
        if not ok or too_big:
            log.warning("App 诊断日志不收 (from=%s, %d 字节, 超限=%s)", sender, size, too_big)
            return ""
        attrs = dict(getattr(info, "attributes", None) or {})
        path = _diag_path(attrs.get("cc.device") or sender, str(getattr(info, "name", "") or "diag.log"))
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(bytes(buf))
        except Exception as e:  # noqa: BLE001
            log.warning("App 诊断日志落盘失败: %s", e)
            return ""
        log.info("App 诊断日志已收 (from=…%s): %s（%d 字节）", sender[-8:], path, size)
        return path

    async def _diag_request_watch(self) -> None:
        """【livekit loop】每 5 秒看一眼 REQUEST；有就对房间里每个 App 参与者调 `cc.diag.upload`。"""
        while True:
            await asyncio.sleep(5)
            minutes = _take_diag_request()
            if not minutes:
                continue
            room = getattr(self, "_diag_room", None)
            targets = [i for i in list(getattr(room, "remote_participants", {}) or {}) if _app_sender_ok(i)] if room else []
            if not targets:
                log.warning("诊断日志请求 %d 分钟：房间里没有 App 在线", minutes)
                continue
            for ident in targets:
                try:
                    resp = await room.local_participant.perform_rpc(
                        destination_identity=ident, method=DIAG_UPLOAD_RPC,
                        payload=_json.dumps({"minutes": minutes}), response_timeout=15.0)
                    log.info("诊断日志请求已发给 …%s（%d 分钟）: %s", ident[-8:], minutes, str(resp)[:120])
                except Exception as e:  # noqa: BLE001
                    log.warning("诊断日志请求发给 …%s 失败: %s", ident[-8:], e)

    def _on_voice_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        """`register_byte_stream_handler` 的回调：同步的，读流另起 task。"""
        self._spawn(self._deliver_voice(reader, participant_identity))

    def _on_file_stream(self, reader, participant_identity: str) -> None:  # noqa: ANN001
        self._spawn(self._deliver_file_up(reader, participant_identity))

    def _core_loop(self):
        loop = getattr(self._core, "loop", None)
        if loop is None or loop.is_closed():
            return None
        return loop

    def _post(self, coro, what: str):  # noqa: ANN001
        """把协程投递到 BotCore 的 loop。投递不出去返回 None（协程已关掉）。"""
        loop = self._core_loop()
        if loop is None:
            coro.close()
            return None
        try:
            fut = asyncio.run_coroutine_threadsafe(coro, loop)
        except Exception as e:      # noqa: BLE001  —— loop 已关等
            coro.close()            # 没投递出去的协程要关掉，否则 "never awaited"
            log.warning("%s投递到 bot 失败: %s", what, e)
            return None

        def _done(f) -> None:  # noqa: ANN001
            # 不等它跑完（一个回合可能几分钟）；只在异常时留一笔，别让异常静默消失。
            if f.cancelled():
                return
            exc = f.exception()
            if exc is not None:
                log.warning("%s交给 bot 后处理异常: %s", what, exc, exc_info=exc)

        fut.add_done_callback(_done)
        return fut

    # ── 交给 BotCore ──────────────────────────────────────────────────────

    def _make_msg(self, content: str, display_text: str, *, voice: bool, source: str,
                  app_line: str = "") -> UnifiedMessage:
        loc, self._loc_pending = getattr(self, "_loc_pending", None), None
        if loc:
            self._loc_last_line = _loc_line(loc)
        msg = UnifiedMessage(
            channel_type="livekit",
            user_id=self._core.session_key(),
            content=_inject_loc(content, loc),
            reply=self._reply,
            # speech：语音模式标记（按住说话 → 念；打字 → 不念）。只在 BotCore 自己跑这一轮时用得上 ——
            # 飞书接的话它按自己的规则重新判（跟原来逐字一样）。
            metadata={"source": source, "voice": voice, "display_text": display_text,
                      "speech": SPEECH_VOICE if voice else None},
        )
        # 这条用户消息在 App 上那一行的段 id：bot 回点表情（`<react/>`）挂到它上面（第二期）。飞书接这一轮时
        # `host_turn` 把它带过去。
        if app_line:
            msg.metadata["app_line"] = app_line
        # 回复带上这一轮的日志 id（BotCore 跑这一轮时记在 metadata["turn_log"]），App 按它挂「步骤」图标。
        msg.reply = lambda text: self._reply(text, log=str(msg.metadata.get("turn_log") or ""))
        return msg

    def _native_av(self) -> bool:
        sna = getattr(self._core, "supports_native_audio", None)
        if callable(sna):
            try:
                return bool(sna())
            except Exception:  # noqa: BLE001
                log.debug("supports_native_audio 出错，按支持算", exc_info=True)
                return True
        return True

    def _quote_parts(self, quote: Optional[dict], body: str) -> tuple[str, Optional[dict]]:
        """引用 → `(交给 bot 的引用块, 影子 / 别的设备用的预览)`。没引用、或正文是口令（R11）→ `("", None)`。

        文字：整条引用且影子里有那一行就用影子原文（服务端为准），否则用 App 给的；超 2000 字截头尾。
        文件 / 图片：附件仓库里还在 ⇒ 带 `[Attached …(saved at 绝对路径)]`；清理掉了 ⇒ 标题行明说拿不到。
        """
        if not quote:
            return "", None
        if app_quote.is_control_body(body):
            log.info("正文是急停词 / 口令 / 命令，这条不带引用: %s", body[:20])
            return "", None
        try:
            if quote.get("kind") in ("image", "file"):
                att = quote.get("att") or {}
                meta = app_files.find_meta(att.get("id", "")) if app_files.valid_id(att.get("id")) else None
                line = app_files.attached_line(meta, native_av=self._native_av()) if meta else None
                if meta is None:
                    log.info("引用的附件 %s 已不在仓库（过期 / 清理）", att.get("id"))
                block = app_quote.block(quote, attached_line=line)
            else:
                row = app_chat_shadow.get_line(quote["id"])
                block = app_quote.block(quote, full_text=app_quote.source_text(quote, row))
        except Exception:  # noqa: BLE001
            log.warning("拼引用块失败，用 App 给的文字兜底", exc_info=True)
            block = app_quote.block(quote) if quote.get("kind") in ("text", "voice") else ""
        return block, app_quote.preview(quote)

    async def _submit_text(self, text: str, seg: str = "") -> None:
        """【BotCore 的 loop】一条 App 文字 → BotCore。`seg`：这条在影子里的段 id（`cca-<流 id>`）。"""
        msg = self._make_msg(_chat_content(text, _hkt_now()), text, voice=False, source="closecrab-app",
                             app_line=seg)
        await self._core.submit_from_channel(msg, self)

    async def _reply(self, text: str, log: Optional[str] = None) -> None:
        """BotCore 自己跑这一轮时（没有通道接），回复回到 App 聊天框（bot 一侧）。
        `log`：这一轮的日志 id（`_make_msg` 那个闭包给）。"""
        livekit_out.publish_reply_text(text, line_ids.new_line_body(), source="app", log=log)

    # ── 文字 ──────────────────────────────────────────────────────────────

    async def _deliver_chat(self, reader, sender: str) -> bool:  # noqa: ANN001
        """读完一条 `lk.chat` 文本流，过滤后交给 BotCore。返回是否交出去了。

        **先读完再判**：不读的话 SDK 那边这条流的 reader 一直挂着收块。
        nonce 式的去重（stream id）放在最后，被拒的不占 id。
        """
        try:
            text = await reader.read_all()
        except Exception as e:      # noqa: BLE001
            log.warning("读 App 文字流失败 (from=%s): %s", sender, e)
            return False
        if not _app_sender_ok(sender):
            # 语音助手 / 别的 bot 也可能往这个 topic 写，不是错误，只留 debug。
            log.debug("lk.chat 丢弃：发送方 %r 不是 app 用户", sender)
            return False
        app_attention.note("lk.chat")          # 用户在关注（`app_attention`）
        text = (text or "").strip()
        if not text:
            return False
        if len(text) > _CHAT_MAX_CHARS:
            log.warning("App 文字消息 %d 字超过上限 %d，丢弃", len(text), _CHAT_MAX_CHARS)
            return False
        if self._core_loop() is None:
            log.warning("收到 App 文字消息但 bot 主通道还没就绪，丢弃: %s", text[:60])
            return False

        sid = str(getattr(getattr(reader, "info", None), "stream_id", "") or "")
        if self._chat_seen is None:
            self._chat_seen = _SeenIds()
        if sid and not self._chat_seen.admit(sid, time.monotonic()):
            log.info("App 文字消息 stream id 重复，忽略: %s", sid[:16])
            return False

        # 影子：App 自己打的字也记一份（另一台设备 / 重装后补拉得到）。段 id 用字节流 id —— App 本地那条
        # 是 SDK 起的 UUID，对不上，App 补拉时按 source=app ＋ 文字去重（CCChatSync）。段 id 先定好交给这一轮：
        # bot 回点表情（`<react/>`）按它找到这一行（这一轮跑完才挂，影子早记上了）。
        seg = f"cca-{sid or _seg_id('x')}"
        _mark_queued(seg, self._core)
        if self._post(self._submit_text(text, seg), "App 文字消息") is None:
            if sid:
                self._chat_seen.forget(sid)
            return False
        app_chat_shadow.record(seg, "user", "app", text)
        _publish_to_other_devices(text, seg, sender)
        log.info("App 文字 → bot (from=…%s): %s", sender[-8:], text[:60])
        _say_gesture_confirm(getattr(getattr(reader, "info", None), "attributes", None))
        return True

    # ── 按住说话 ──────────────────────────────────────────────────────────

    async def _notice(self, text: str) -> None:
        """【BotCore 的 loop】一行提示同步到别的通道（字节流没有回执，被拒的也要让人知道）。"""
        await self._core.notify_session(self._core.session_key(), text, self)

    async def _transcribe(self, path: str, on_voiced=None) -> tuple[str, str]:  # noqa: ANN001
        """跟飞书语音消息同一个 STT 引擎、同一条语料存档旁路。返回 `(文字, 状态)`，
        状态 `ok` / `no_voice`（整段静音或 STT 判无人声）/ `failed`，见 `STTEngine.transcribe_checked`。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, archive_voice_corpus, path)
        if self._stt is None:
            log.warning("LiveKit 通道没有 STT 引擎，App 语音转不了")
            return "", "failed"
        if on_voiced is None:
            return await loop.run_in_executor(None, self._stt.transcribe_checked, path)
        return await loop.run_in_executor(
            None, lambda: self._stt.transcribe_checked(
                path, on_voiced=lambda secs: loop.call_soon_threadsafe(on_voiced, secs)))

    async def _voice_to_bot(self, path: str, notify=None, clip_id: str = "", sender: str = "",  # noqa: ANN001
                            quote: Optional[dict] = None, atts: Optional[list] = None, typed: str = "",
                            extmic: bool = False) -> bool:
        """【BotCore 的 loop】存档 → 转写 → 交给 BotCore。失败要说出来。返回是否交出去了。临时文件最后删。

        `notify(status, text)`：转写一出结果就调（回传给 App 聊天框，见 `_publish_transcript`），
        ok / no_voice / failed 都调；异常不影响主流程。
        `quote`：这段语音带的引用（`cc.voice` attribute `cc.quote`，已过 `parse_quote`）。转写失败 / 没人声时跟着作废
        （除非带着附件或字 —— 那时照常跟着那一条走）。
        `atts` / `typed`：输入框里一起带过来的附件 id 和字（`cc.atts` / `cc.text`，见 `_parse_voice_bundle`）。
        转写的同时等附件到齐，合成**一条**交给 bot；没人声 / 转写失败时附件和字照常作为一条发。
        `extmic`：App 外接麦模式开着（`cc.extmic=1`）—— 没人声念 `_VOICE_NO_VOICE_SPOKEN`，判出过人声但转写为空念 `_VOICE_UNCLEAR_SPOKEN`。词库即时应答 12-22 20:44 起不念，由理解复述代替。
        """
        def _tell_app(status: str, text: str) -> None:
            if notify is None:
                return
            try:
                notify(status, text)
            except Exception as e:  # noqa: BLE001
                log.warning("转写结果回传回调异常: %s", e)

        acked: list = []

        def _early_ack(secs: float) -> None:
            # 只记「判出过有人声」（转写为空时念「没听清」而不是「没听到声音」）。
            # 词库即时应答 12-22 20:44 起不念了：理解复述（`_say_understand_ack`）更准，两句重叠（Chris）。
            acked.append(1)

        att_ids = list(atts or [])
        # 附件跟转写并行地等（App 托盘一出现就在传，多半早到了）
        att_wait = (asyncio.ensure_future(self._await_atts(att_ids, _VOICE_ATTS_WAIT, stop_on_failed=False))
                    if att_ids else None)
        try:
            wav = None
            try:
                wav = await asyncio.get_running_loop().run_in_executor(None, _archive_app_voice, path)
            except Exception as e:  # noqa: BLE001
                log.warning("App 语音存档异常: %s", e)
            secs = _wav_seconds(wav)
            if secs is not None and secs < _VOICE_MIN_SECONDS:
                log.info("App 语音只有 %.2f 秒，不转写、按没人声处理: %s", secs, path)
                text, status = "", "no_voice"
            else:
                try:
                    text, status = await self._transcribe(path, _early_ack if extmic else None)
                    text = (text or "").strip()
                except Exception as e:  # noqa: BLE001
                    log.warning("App 语音转写异常: %s", e)
                    text, status = "", "failed"
            if status == "ok" and not text:
                status = "no_voice"
            _tell_app(status, text)
            if status == "ok":
                # 理解复述：并行让快模型回一句「听懂了要干什么」，不挡交给 bot 这条主路（12-22 20:37）
                asyncio.ensure_future(_say_understand_ack(text))
            got: list = []
            missing: list = []
            if att_wait is not None:
                metas, missing = await att_wait
                got = [metas[i] for i in att_ids if i in metas]
                if missing:
                    log.warning("App 语音 ccv-%s 带的附件没到齐：缺 %s", clip_id[:8], missing)
                    self._tell_missing_atts(len(missing))
            if status != "ok" and (got or typed):
                # 语音没听到 / 没识别出来，但一起带了附件或字：那几样照常作为一条发（不能因为语音是静音就把图也丢了）
                return await self._voice_bundle_without_speech(status, clip_id, sender, quote, got, typed, len(missing))
            if status != "ok":
                # 没人声（静音判据或 STT 返回空）和转写失败分开说；两种都**不交给 bot** ——
                # 2026-12-07 一段静音被转写成一大段无关解说词，交进去 bot 就认真回答了一段幻觉。
                no_voice = status == "no_voice"
                log.warning("App 语音%s: %s", "没人声" if no_voice else "转写失败", path)
                written = ("🎤 CloseCrab App 这段语音里没听到声音" if no_voice
                           else "⚠️ CloseCrab App 的语音没识别出来，请再说一遍或改打字")
                # 这段语音在影子里也记一行（同一个 `ccv-<clip>`、带 oseq，状态 rejected）：发送方 App 用 `cc.line.get`
                # 核对得到、按序号落定，不再一直留在待发尾段钉在最底下（Chris 12-17 01:02）；别的设备也看得到「没听清」。
                if clip_id:
                    seg = f"ccv-{clip_id}"
                    placeholder = "（没听到声音）" if no_voice else "（没识别出来）"
                    app_chat_shadow.record(seg, "user", "voice", placeholder, voice_ref=clip_id, state="rejected")
                    self._voice_inflight.discard(clip_id)
                    app_queue.finish(seg)
                    if sender:
                        _publish_to_other_devices(f"🎤 {placeholder}", seg, sender)
                # 12-07 负责人定：没人声只写一行，不念（不往 App 推语音）；转写失败才念。
                # 12-22 17:11 起外接麦模式例外：没人声也念一句（锁屏看不见那行字）。
                if no_voice and extmic:
                    try:
                        _say_extmic_hint(_VOICE_UNCLEAR_SPOKEN if acked else _VOICE_NO_VOICE_SPOKEN)
                    except Exception as e:  # noqa: BLE001
                        log.warning("没人声提示（外接麦）念不出来: %s", e)
                await self._core.notify_session(self._core.session_key(), written, self,
                                                spoken="" if no_voice else _VOICE_FAIL_SPOKEN)
                return False
            # 影子：转写记一份，语音只记 clip id（音频不进 Firestore）。App 本地有这个 clip 就不重复画。
            seg = f"ccv-{clip_id or _seg_id('x')}"
            qblock, qprev = self._quote_parts(quote, text)
            pub = [app_files.public_att(m) for m in got]
            said = "\n".join(t for t in (text, typed) if t)
            # 带附件的：影子正文用 `cc.post` 同一种兜底写法（「[图片] 名 转写」），老 App 画成「图 ＋ 说明」
            shadow_text = app_files.human_text(pub, said) if pub else said
            app_chat_shadow.record(seg, "user", "voice", shadow_text, voice_ref=clip_id, quote=qprev,
                                   atts=pub or None)
            self._voice_inflight.discard(clip_id)
            _mark_queued(seg, self._core)
            # 原件按 clip id 存一份（30 天 / 2000 段 / 1 GiB），别的设备补拉到这行时用 `cc.audio` 取。
            if clip_id:
                try:
                    await asyncio.get_running_loop().run_in_executor(None, app_audio.save_voice, clip_id, path)
                except Exception as e:  # noqa: BLE001
                    log.warning("App 语音原件按 clip id 存档异常: %s", e)
            if sender:
                if pub:
                    self._publish_post_to_others(app_files.human_text(pub, f"🎤 {said}"), seg, pub, sender, qprev)
                else:
                    _publish_to_other_devices(f"🎤 {said}", seg, sender, quote=qprev)
            if att_ids or typed:
                native_av = self._native_av()
                content = _voice_bundle_content(text, typed, [app_files.attached_line(m, native_av=native_av) for m in got],
                                                app_files.header_suffix(pub), _hkt_now(), qblock, len(missing))
                log.info("App 语音 ccv-%s 带 %d 个附件%s 合成一条交给 bot", clip_id[:8], len(pub),
                         f"、{len(typed)} 字" if typed else "")
            else:
                content = _voice_content(text, _hkt_now(), qblock)
            display = app_files.human_text(pub, said) if pub else said

            def _voice_msg():
                m = self._make_msg(content, display, voice=True, source="closecrab-app-voice", app_line=seg)
                if pub:
                    m.metadata["attachments"] = list(pub)
                if qprev:
                    m.metadata["quote"] = qprev
                return m

            self._remember_resubmit(seg, lambda: self._core.submit_from_channel(_voice_msg(), self))
            await self._core.submit_from_channel(_voice_msg(), self)
            return True
        finally:
            if att_wait is not None and not att_wait.done():
                att_wait.cancel()
            if clip_id:
                self._voice_inflight.discard(clip_id)
            try:
                os.unlink(path)
            except OSError:
                pass

    def _tell_missing_atts(self, n: int) -> None:
        """【BotCore 的 loop】带附件的语音有附件没到：App 聊天里一行居中提示，别的通道也写一行（不念）。"""
        line = f"⚠️ 有 {n} 个附件没收到（上传失败或超时），语音照常发了"
        try:
            _publish_line(line, _seg_id("ccn"), source="notice")
        except Exception as e:  # noqa: BLE001
            log.warning("缺附件提示发不到 App: %s", e)
        self._spawn_core(self._core.notify_session(self._core.session_key(), line, self))

    def _spawn_core(self, coro) -> None:  # noqa: ANN001
        """【BotCore 的 loop】起一个不等结果的任务（提示类，失败只记一笔）。"""
        try:
            t = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        t.add_done_callback(lambda f: f.cancelled() or (f.exception() and log.warning("提示任务异常: %s", f.exception())))

    async def _voice_bundle_without_speech(self, status: str, clip_id: str, sender: str, quote: Optional[dict],
                                           got: list, typed: str, missing: int) -> bool:
        """【BotCore 的 loop】语音没人声 / 没识别出来，但一起带了附件或字：照 `cc.post` 的格式把它们作为一条交给 bot。
        影子里还是那一行 `ccv-<clip>`（App 本机那条就是它，核对得上），正文写明语音没听到。"""
        no_voice = status == "no_voice"
        placeholder = "（没听到声音）" if no_voice else "（没识别出来）"
        seg = f"ccv-{clip_id or _seg_id('x')}"
        pub = [app_files.public_att(m) for m in got]
        qblock, qprev = self._quote_parts(quote, typed)
        native_av = self._native_av()
        extra = [app_files.attached_line(m, native_av=native_av) for m in got]
        if not no_voice:
            extra.append("[另有一段语音没识别出来]")
        if missing:
            extra.append(_missing_atts_line(missing))
        content = _post_content(typed, extra, app_files.header_suffix(pub), _hkt_now(), qblock)
        shown = "\n".join(t for t in (f"🎤 {placeholder}", typed) if t)
        shadow_text = app_files.human_text(pub, shown) if pub else shown
        app_chat_shadow.record(seg, "user", "voice", shadow_text, voice_ref=clip_id, quote=qprev, atts=pub or None)
        if clip_id:
            self._voice_inflight.discard(clip_id)
        _mark_queued(seg, self._core)
        if sender:
            if pub:
                self._publish_post_to_others(shadow_text, seg, pub, sender, qprev)
            else:
                _publish_to_other_devices(shadow_text, seg, sender, quote=qprev)
        display = app_files.human_text(pub, typed) if pub else typed
        log.info("App 语音 ccv-%s %s，带的 %d 个附件%s 照常作为一条交给 bot", clip_id[:8],
                 "没人声" if no_voice else "没识别出来", len(pub), f"、{len(typed)} 字" if typed else "")
        self._remember_resubmit(seg, lambda: self._submit_post(content, display, pub, qprev, seg))
        await self._submit_post(content, display, pub, qprev, seg)
        return True

    async def _deliver_voice(self, reader, sender: str) -> bool:  # noqa: ANN001
        """读完一段 `cc.voice` 字节流，过滤后落临时文件，交给 BotCore 的 loop 转写并处理。返回是否投递了。

        跟 `_deliver_chat` 同一个顺序：**先读完再判**（超上限也读完、只是不再攒），
        stream id 去重放在最后，被拒的不占 id，投递失败把 id 还回去。
        """
        info0 = getattr(reader, "info", None)
        sid0 = str(getattr(info0, "stream_id", "") or "")
        # 「App 开始发 → 服务端见到流头」延迟（发送方时钟，含两边钟差）：攒数据给 App 定「没有送达」阈值（12-17）
        t_head = time.time()
        try:
            sent_ms = int(getattr(info0, "timestamp", 0) or 0)
        except (TypeError, ValueError):
            sent_ms = 0
        if sent_ms:
            log.info("App 语音流头到达: ccv-%s 发送方时间差 %+d ms", sid0[:8], int(t_head * 1000) - sent_ms)
        # 同一个 id 已经在收（补发撞上第一次）⇒ 不是这次加的，这次失败也不能把它摘掉
        mine = bool(sid0) and sid0 not in self._voice_inflight
        if mine:
            self._voice_inflight.add(sid0)
        posted = False
        try:
            posted = await self._deliver_voice_inner(reader, sender)
            return posted
        finally:
            if mine and not posted:
                self._voice_inflight.discard(sid0)

    async def _deliver_voice_inner(self, reader, sender: str) -> bool:  # noqa: ANN001
        t_read0 = time.time()
        buf = bytearray()
        over = False
        try:
            async for chunk in reader:
                if over:
                    continue
                buf.extend(chunk)
                if len(buf) > _VOICE_MAX_BYTES:
                    over = True
                    buf = bytearray()
        except Exception as e:      # noqa: BLE001
            log.warning("读 App 语音流失败 (from=%s): %s", sender, e)
            return False
        if not _app_sender_ok(sender):
            log.debug("cc.voice 丢弃：发送方 %r 不是 app 用户", sender)
            return False
        app_attention.note("cc.voice")         # 用户在关注（`app_attention`）
        if self._core_loop() is None:
            log.warning("收到 App 语音但 bot 主通道还没就绪，丢弃")
            return False

        if over:
            log.warning("App 语音超过 %d 字节上限，丢弃", _VOICE_MAX_BYTES)
            self._post(self._notice("⚠️ CloseCrab App 的这段语音太长了，没处理，请分段说"), "App 语音提示")
            return False
        if len(buf) < _VOICE_MIN_BYTES:
            log.info("App 语音只有 %d 字节，当空录音丢弃", len(buf))
            return False

        info = getattr(reader, "info", None)
        sid = str(getattr(info, "stream_id", "") or "")
        if self._voice_seen is None:
            self._voice_seen = _SeenIds()
        if sid and not self._voice_seen.admit(sid, time.monotonic()):
            log.info("App 语音 stream id 重复，忽略: %s", sid[:16])
            return False
        # 补发（App 按同一个 clip id 重发）：影子里已经有这一行 ⇒ 第一次其实到了，不再交给 bot 一遍。
        # 去重表只记 10 分钟，影子按 id 记得更久。
        shadow = app_chat_shadow.get()
        if sid and shadow is not None and shadow.get_line(f"ccv-{sid}") is not None:
            log.info("App 语音补发但影子里已有这一行，忽略: ccv-%s", sid[:16])
            return False

        suffix = _voice_suffix(str(getattr(info, "mime_type", "") or ""), str(getattr(info, "name", "") or ""))
        try:
            fd, path = tempfile.mkstemp(suffix=suffix, prefix="closecrab_app_voice_", dir="/tmp")
            with os.fdopen(fd, "wb") as f:
                f.write(buf)
        except OSError as e:
            if sid:
                self._voice_seen.forget(sid)
            log.warning("App 语音落盘失败: %s", e)
            return False

        quote = None
        raw_quote = (getattr(info, "attributes", None) or {}).get(app_quote.VOICE_ATTR)
        if raw_quote:
            quote = app_quote.parse_quote(raw_quote)
            if quote is None:
                log.warning("App 语音带的引用不合法，忽略（%d 字节）", len(str(raw_quote)))
        att_ids, typed = _parse_voice_bundle(getattr(info, "attributes", None))
        extmic = _voice_extmic(getattr(info, "attributes", None))
        coro = self._voice_to_bot(path, notify=lambda st, tx: _publish_transcript(sender, sid, st, tx),
                                  clip_id=sid, sender=sender, quote=quote, atts=att_ids, typed=typed,
                                  extmic=extmic)
        if self._post(coro, "App 语音") is None:
            if sid:
                self._voice_seen.forget(sid)
            try:
                os.unlink(path)
            except OSError:
                pass
            return False
        log.info("App 语音 → bot (from=…%s): %d 字节 %s%s%s", sender[-8:], len(buf), suffix,
                 f"，带 {len(att_ids)} 个附件" if att_ids else "", "，外接麦模式" if extmic else "")
        log.info("App 语音读流用时: ccv-%s %.2f s（%d 字节）", sid[:8], time.time() - t_read0, len(buf))
        return True

    # ── 图片和文件：App → bot（`cc.file.up` ＋ `cc.post`） ─────────────────────

    def _ack_file(self, sender: str, att_id: str, status: str, size: Optional[int] = None) -> None:
        """【任意线程】`cc.file.ack` 只发给发送方（reliable）。没连上就算了 —— App 等不到回执照样发 cc.post。"""
        payload = app_files.ack_payload(att_id, status, size)

        async def _do(room) -> None:  # noqa: ANN001
            try:
                await room.local_participant.publish_data(
                    payload, reliable=True, topic=app_files.ACK_TOPIC, destination_identities=[sender])
            except Exception as e:  # noqa: BLE001
                log.warning("cc.file.ack 发送失败 %s: %s", att_id, e)

        livekit_out.run_in_room(_do)

    async def _deliver_file_up(self, reader, sender: str) -> str:  # noqa: ANN001
        """读完一个 `cc.file.up` 字节流，落进附件仓库并回执。返回 ack 状态（测试用）。

        跟 `cc.voice` 同一套习惯：**先读完再判**（超上限、发送方不对也读完，只是不写盘），
        发送方精确匹配 App identity，流 id ＝ att id；同一个 id 已经在仓库里 ⇒ 直接回 ok（重传幂等）。"""
        info = getattr(reader, "info", None)
        att_id = str(getattr(info, "stream_id", "") or "")
        attrs = dict(getattr(info, "attributes", None) or {})
        ok_sender = _app_sender_ok(sender)
        existing = app_files.find_meta(att_id) if (ok_sender and app_files.valid_id(att_id)) else None
        up = None
        if ok_sender and existing is None and app_files.valid_id(att_id):
            up = app_files.Upload(att_id, str(getattr(info, "name", "") or ""),
                                  str(getattr(info, "mime_type", "") or ""), attrs.get("kind", "file"))
        try:
            async for chunk in reader:
                if up is not None:
                    up.write(chunk)
        except Exception as e:      # noqa: BLE001
            log.warning("读 App 附件流失败 (from=%s id=%s): %s", sender, att_id[:16], e)
            if up is not None:
                up.abort()
            status = "failed"
            self._note_upload(att_id, status)
            if ok_sender and att_id:
                self._ack_file(sender, att_id, status)
            return status

        if not ok_sender:
            log.debug("cc.file.up 丢弃：发送方 %r 不是 app 用户", sender)
            status, meta = "bad_sender", None
        elif not app_files.valid_id(att_id):
            log.warning("cc.file.up 丢弃：流 id 不合法 %r", att_id[:70])
            status, meta = "failed", None
        elif existing is not None:
            status, meta = "ok", existing
            log.info("App 附件重传，已有同 id 的，直接回 ok: %s", att_id)
        elif app_files.room_name() is None:
            up.abort()
            log.warning("收到 App 附件但附件仓库没配置（没连上房间？），丢弃 %s", att_id)
            status, meta = "failed", None
        else:
            status, meta = await asyncio.get_running_loop().run_in_executor(None, up.finish)
            if status == "too_big":
                log.warning("App 附件 %s 超过上限（%d 字节，kind=%s），丢弃", att_id, up.size, up.kind)
            elif status == "ok" and meta:
                log.info("App 附件已收 %s: %s %s %d KB", att_id, meta["kind"], meta["name"], meta["size"] // 1024)
        self._note_upload(att_id, status)
        if att_id:
            self._ack_file(sender, att_id, status, (meta or {}).get("size"))
        return status

    def _note_upload(self, att_id: str, status: str) -> None:
        now = time.monotonic()
        for k in [k for k, (_s, t) in self._upload_status.items() if now - t > _CHAT_DEDUP_TTL]:
            del self._upload_status[k]
        if att_id:
            self._upload_status[att_id] = (status, now)

    @staticmethod
    def parse_post(payload) -> tuple[Optional[dict], str]:  # noqa: ANN001
        """`cc.post` 入参校验：返回 `(请求, 错误)`，错误空串 ＝ 合法。"""
        try:
            req = _json.loads(payload or "{}")
        except Exception:  # noqa: BLE001
            log.debug("cc.post 入参不是合法 JSON", exc_info=True)
            return None, "bad_request"
        if not isinstance(req, dict):
            return None, "bad_request"
        cid = req.get("cid")
        atts = req.get("atts") or []
        text = req.get("text") or ""
        if not app_files.valid_id(cid) or not isinstance(atts, list) or not isinstance(text, str):
            return None, "bad_request"
        if any(not app_files.valid_id(a) for a in atts):
            return None, "bad_request"
        ids = list(dict.fromkeys(atts))          # 去重、保序
        if len(ids) > app_files.MAX_ATTS:
            return None, "too_many"
        text = text.strip()
        if len(text) > app_files.TEXT_MAX_CHARS:
            return None, "bad_request"
        if not text and not ids:
            return None, "bad_request"
        quote = None
        if req.get("quote") is not None:
            # 引用不合法不拒整条：正文照发，只是不带引用（App 那边气泡上照样画着引用）
            quote = app_quote.parse_quote(req.get("quote"))
            if quote is None:
                log.warning("cc.post cid=%s 的引用不合法，忽略", cid)
        return {"cid": cid, "atts": ids, "text": text, "quote": quote}, ""

    async def _rpc_post(self, data) -> str:  # noqa: ANN001
        """RPC `cc.post`：「这几个附件 ＋ 这段字是一条消息」。等附件到齐（最多 30 秒）后合成一条交给 BotCore。

        回包：`{"ok":true,"id":"cca-<cid>"}` / `{"ok":false,"error":"missing","ids":[…]}` /
        `"too_many"` / `"not_ready"` / `"bad_request"`。同一个 cid 再来（App 重试）⇒ 成功过的原样回 ok、
        不再交第二遍；`missing` 不记账（App 补传后用同一个 cid 再发）。"""
        caller = str(getattr(data, "caller_identity", "") or "")
        req, err = self.parse_post(getattr(data, "payload", ""))
        if err or not _app_sender_ok(caller):
            return app_files.dumps({"ok": False, "error": err or "bad_request"})
        app_attention.note("cc.post", caller)   # 发消息本身就是「用户在关注」（手机闲置计时复位，`app_attention`）
        cid = req["cid"]
        now = time.monotonic()
        for k in [k for k, (_f, t) in self._posts.items() if now - t > _CHAT_DEDUP_TTL]:
            del self._posts[k]
        prev = self._posts.get(cid)
        if prev is not None:
            return await asyncio.shield(prev[0])
        fut = asyncio.get_running_loop().create_future()
        self._posts[cid] = (fut, now)
        try:
            resp = await self._do_post(req, caller)
        except Exception:  # noqa: BLE001
            log.exception("cc.post 处理异常 cid=%s", cid)
            resp = app_files.dumps({"ok": False, "error": "not_ready"})
        if '"ok":true' not in resp:
            self._posts.pop(cid, None)           # 失败不记账，App 重试会重新处理
        fut.set_result(resp)
        return resp

    async def _do_post(self, req: dict, caller: str) -> str:
        cid, ids, text = req["cid"], req["atts"], req["text"]
        if self._core_loop() is None:
            return app_files.dumps({"ok": False, "error": "not_ready"})
        metas, missing = await self._await_atts(ids, app_files.POST_WAIT)
        if missing:
            log.warning("cc.post cid=%s 缺附件 %s", cid, missing)
            return app_files.dumps({"ok": False, "error": "missing", "ids": missing})
        ordered = [metas[i] for i in ids]
        atts = [app_files.public_att(m) for m in ordered]
        native_av = self._native_av()
        lines = [app_files.attached_line(m, native_av=native_av) for m in ordered]
        qblock, qprev = self._quote_parts(req.get("quote"), text)
        content = _post_content(text, lines, app_files.header_suffix(atts), _hkt_now(), qblock)
        display = app_files.human_text(atts, text)
        seg = f"cca-{cid}"
        # 先记影子、再交 bot（S8 第①步的内存那一半）：回包要带这一行的 oseq / trev / ts（S2）。
        # 影子的 text 只放正文（不拼引用）：引用丢了只是少一块显示，正文里不会混进 `>`（设计 §6）
        row = app_chat_shadow.record(seg, "user", "app", display, atts=atts, quote=qprev, state="received")
        _mark_queued(seg, self._core)
        self._remember_resubmit(seg, lambda: self._submit_post(content, display, atts, qprev, seg))
        if self._post(self._submit_post(content, display, atts, qprev, seg), "App 消息") is None:
            app_chat_shadow.set_state(seg, "failed")
            return app_files.dumps({"ok": False, "error": "not_ready"})
        self._publish_post_to_others(display, seg, atts, caller, qprev)
        log.info("App 消息 (cc.post) → bot (from=…%s): %d 个附件，%d 字%s", caller[-8:], len(atts), len(text),
                 f"，引用 {qprev['kind']} {qprev['id']}" if qprev else "")
        return app_files.dumps(post_ack(seg, row))

    async def _await_atts(self, ids: list, wait: float, *, stop_on_failed: bool = True) -> tuple[dict, list]:
        """等这几个附件落进仓库，最多 `wait` 秒。返回 `(id → meta, 还缺的 id)`。
        `stop_on_failed`：有一个已经明确失败（too_big / failed / bad_sender）就不再等 —— `cc.post` 要据此马上回 missing；
        带附件的语音传 False：`failed`（读流断了）App 会重传，接着等；只有缺的全是重传也没用的（too_big / bad_sender）才提前收手。
        `cc.post`（livekit loop）和带附件的语音（BotCore 的 loop）都用；只读文件系统和 `_upload_status`。"""
        metas: dict[str, dict] = {}
        deadline = time.monotonic() + wait
        while True:
            for i in ids:
                if i not in metas:
                    m = app_files.find_meta(i)
                    if m is not None:
                        metas[i] = m
            missing = [i for i in ids if i not in metas]
            if not missing or time.monotonic() >= deadline:
                break
            st = [self._upload_status.get(i, ("", 0))[0] for i in missing]
            if stop_on_failed and any(x in ("too_big", "failed", "bad_sender") for x in st):
                break           # 已经明确失败的（too_big / failed）不用等满 30 秒
            if not stop_on_failed and all(x in ("too_big", "bad_sender") for x in st):
                break
            await asyncio.sleep(0.2)
        return metas, missing

    async def _submit_post(self, content: str, display: str, atts: list,
                           quote: Optional[dict] = None, seg: str = "") -> None:
        """【BotCore 的 loop】合成好的那一条 → BotCore（文字、附件、引用是**一条**消息）。"""
        msg = self._make_msg(content, display, voice=False, source="closecrab-app", app_line=seg)
        msg.metadata["attachments"] = list(atts)
        if quote:
            msg.metadata["quote"] = quote     # 结构化引用（预览，无路径）：飞书回显那行「「引用 …」」用
        await self._core.submit_from_channel(msg, self)
        # 「已交给 bot」由 BotCore 拿到每用户锁、开跑那一刻标（`core/app_queue` ＋ `_app_queue_state`）；
        # 这里不再补标 —— 排队时被取消的那条，跑完这一句会把 cancelled 冲成 submitted（12-17 jarvis-lab 实测）。

    def _publish_post_to_others(self, line: str, seg: str, atts: list, sender: str,
                                quote: Optional[dict] = None) -> None:
        """主人在一台设备上用 `cc.post` 发的一条，同步给房间里其他 App：
        `cc.line.quote`（带引用时）→ `cc.line.atts` ＋ `lk.transcription` ＋ 缩略图（带附件时）/ 只有 `lk.transcription`。"""
        async def _do(room) -> None:  # noqa: ANN001
            dest = [i for i in _app_identities(room) if i != sender]
            if not dest:
                return
            if quote:
                await _publish_line_quote(room, seg, quote, dest)
            extra = app_chat_shadow.attrs_for(seg)
            if atts:
                await app_files.publish_atts_line(room, seg, line, atts, dest, extra=extra)
                return
            try:
                await room.local_participant.send_text(
                    line, topic="lk.transcription", destination_identities=dest,
                    attributes={"lk.transcription_final": "true", "lk.segment_id": seg, **extra})
            except Exception as e:  # noqa: BLE001
                log.warning("同步到其他设备的 App 失败 %s: %s", seg, e)

        livekit_out.run_in_room(_do)

    # ── 图片和文件：bot → App（`<send-file>`） ─────────────────────────────────

    def can_send_files(self) -> bool:
        """这个 bot 接了 App（LiveKit 开着、附件仓库有房间）才发得出去。没连上也算：存进仓库和影子，App 回来补拉。"""
        return app_files.room_name() is not None

    async def send_files(self, user_key: str, files: list, defer_line: bool = False) -> list:
        """【BotCore 的 loop】BotCore 剥出来的 `<send-file>`（已过黑名单）：拷进附件仓库、记一行 `ccf-`、推给在线 App。
        `files` 是 `[(绝对路径, 说明[, 指定的 att id]), …]`（指定 id 的是讲课投屏，`<ui-card>` 用 `cc-file://<id>` 引用它）。
        `defer_line=True`（讲课投屏分段：配套的 show 卡要等前一段播完才推，`closecrab/ui/card_timing.py`）：照样先拷进
        仓库（卡片到了 `cc.file.get` 立刻取得到），但 `ccf-` 那一行先不发，等 `release_files` —— 紧挨在卡片前面出。
        返回登记成功的 atts（测试用）。"""
        loop = asyncio.get_running_loop()
        atts = []
        for item in files:
            path, cap = item[0], item[1]
            aid = item[2] if len(item) > 2 and app_files.valid_id(item[2]) else ""
            meta = await loop.run_in_executor(
                None, lambda p=path, c=cap, a=aid: app_files.import_file(p, src="bot", cap=c or "", att_id=a))
            if meta is None:
                log.warning("<send-file> 登记失败: %s", os.path.basename(path))
                continue
            atts.append(app_files.public_att(meta))
        if not atts:
            return []
        if defer_line:
            self._defer_att_lines(atts)
            return atts
        seg = _seg_id("ccf")
        _publish_line(app_files.bot_line_text(atts), seg, source="app", atts=atts)
        log.info("<send-file> → App: %s", [a["name"] for a in atts])
        return atts

    def _deferred(self) -> tuple:
        d = self.__dict__.get("_att_defer")
        if d is None:
            d = self.__dict__.setdefault("_att_defer", (threading.Lock(), {}, set()))
        return d          # (锁, att id → 已登记的 att, 已到点但还没登记完的 att id)

    def _defer_att_lines(self, atts: list) -> None:
        lock, parked, early = self._deferred()
        now = []
        with lock:
            for a in atts:
                aid = str(a.get("id") or "")
                if aid in early:
                    early.discard(aid)
                    now.append(a)
                else:
                    parked[aid] = a
        if now:
            self._publish_att_line(now)

    def release_files(self, att_ids: list) -> None:
        """【任意线程】配套的卡片到点了：先发它的附件行（`ccf-`）。还没拷完的，拷完立刻发。"""
        lock, parked, early = self._deferred()
        now = []
        with lock:
            for aid in att_ids or []:
                a = parked.pop(aid, None)
                if a is not None:
                    now.append(a)
                elif aid:
                    early.add(aid)
        if now:
            self._publish_att_line(now)

    @staticmethod
    def _publish_att_line(atts: list) -> None:
        _publish_line(app_files.bot_line_text(atts), _seg_id("ccf"), source="app", atts=atts)
        log.info("<send-file> → App（跟着卡片）: %s", [a["name"] for a in atts])


def _post_content(text: str, attached_lines: list, suffix: str, now_hkt: str, quote_block: str = "") -> str:
    """`cc.post` 交给 bot 的那条：头三行同 `_chat_content`，`[from: …]` 后面带「· 图片 N 张」；
    正文先文字、再每个附件一行 `[Attached …: 名 (saved at 绝对路径)]`（跟飞书富文本消息同一个顺序和写法）。
    `quote_block`（带引用时）紧接在 `[from: …]` 后面、空一行再接正文 —— 跟飞书 `[引用消息]` 的顺序一样。"""
    body = "\n".join([t for t in [text.strip()] if t] + list(attached_lines))
    if quote_block:
        body = app_quote.with_body(quote_block, body)
    return f"[channel: text]\n[当前时间: {now_hkt}]\n[from: CloseCrab App{suffix}]\n{body}"
