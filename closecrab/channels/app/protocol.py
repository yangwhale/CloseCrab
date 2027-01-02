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

"""App 通道：App 协议的纯函数和常量：topic / RPC 名、语音包和位置的解析、行内容的拼法、回执。

拆法见 docs/architecture.md 3.3.1。
"""

from __future__ import annotations
import json as _json
import logging
import os
import time
from datetime import datetime
from typing import Optional

from ...app import files as app_files, quote as app_quote

log = logging.getLogger("closecrab.channels.livekit")


#: 启动批次号（参与者属性 `cc.boot`）：进程启动时的毫秒时刻，进程活着就不变。
#: App 看到它变了 ＝ 服务端重启过，自己做一次「重连会做的事」（补拉 + 重挂接收），不用等用户挂断重连。
BOOT_ATTR = "cc.boot"
_BOOT_ID = str(int(time.time() * 1000))

#: 跨端契约版本（参与者属性 `cc.contract_version`，跟 `cc.caps` / `cc.boot` 同一次写）。
#: 正本是 `contracts/app-livekit.v1.json` 的 `version`，`tests/test_app_contract.py` 对拍这两处；
#: 改契约时两处一起改（加字段 ＝ 小版本，改 / 删 ＝ 大版本，见 docs/livekit-cross-end-contract.md「版本策略」）。
#: 老 App 不认这个键，忽略即可。
CONTRACT_VERSION_ATTR = "cc.contract_version"
CONTRACT_VERSION = "1.0"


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
# 立刻从 `instant_ack` 词库（2027-01-02 随浏览器 /voice 通话归档）挑一句念出去 —— 走统一播放器的**中间提示**那一档（不带 fid）：正式回复在播 / 在排队
# 时直接丢；排在队里还没念的会被随后入队的正式回复清掉（`_flush_hints_from_queue`）。没人声念 `_VOICE_NO_VOICE_SPOKEN`
# （同一档，17:11 起）；转写失败念 `_VOICE_FAIL_SPOKEN`（不分模式）。
# 不带这个键 ⇒ 跟原来逐字一样；老服务端不认这个键 ⇒ 忽略，不影响。

_VOICE_EXTMIC_ATTR = "cc.extmic"


def _voice_extmic(attrs) -> bool:  # noqa: ANN001
    """`cc.voice` 的 attributes 里有没有 `cc.extmic=1`（App 外接麦模式开着）。"""
    return str((attrs or {}).get(_VOICE_EXTMIC_ATTR, "") or "").strip() == "1"


def _say_extmic_hint(ack: str) -> str:
    """念一句短的（中间提示那一档，低优先级）。返回念的那句；被闸门挡下 / 没出口返回空串。"""
    from ...bot.voice_client import get_client
    vc = get_client()
    ok, why = vc.hint_allowed()
    if not ok:
        log.info("即时应答（外接麦）不念（%s）: %s", why, ack)
        return ""
    if not vc.say(ack):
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

#: 别的 bot 发来的指令 / 回执在 App 里只显示前这么多字（灰字一大坨没法读；完整的在飞书里）。
_NOTICE_MAX_CHARS = 1000
_INBOX_LINE_MAX_CHARS = 500


#: S5：按 id 取一行。
LINE_GET_RPC = "cc.line.get"
#: 取消一条还在排队的 App 消息（Chris 12-17 01:00，`core/app_queue`）。
LINE_CANCEL_RPC = "cc.line.cancel"
#: 已取消的那条按原编号重发（App「已取消 · 重发」，12-17）；记住最近这么多条怎么再交一遍
LINE_RESUBMIT_RPC = "cc.line.resubmit"
_RESUBMIT_KEEP = 200
#: 收下多久还没开跑就算「排队中」（推一次状态给 App；马上就开跑的不闪一下「排队中」）。
QUEUED_AFTER = 1.0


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


def _post_content(text: str, attached_lines: list, suffix: str, now_hkt: str, quote_block: str = "") -> str:
    """`cc.post` 交给 bot 的那条：头三行同 `_chat_content`，`[from: …]` 后面带「· 图片 N 张」；
    正文先文字、再每个附件一行 `[Attached …: 名 (saved at 绝对路径)]`（跟飞书富文本消息同一个顺序和写法）。
    `quote_block`（带引用时）紧接在 `[from: …]` 后面、空一行再接正文 —— 跟飞书 `[引用消息]` 的顺序一样。"""
    body = "\n".join([t for t in [text.strip()] if t] + list(attached_lines))
    if quote_block:
        body = app_quote.with_body(quote_block, body)
    return f"[channel: text]\n[当前时间: {now_hkt}]\n[from: CloseCrab App{suffix}]\n{body}"
