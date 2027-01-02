"""回复文字发给 App：`lk.transcription` 文本流 ＋ 附加信息 `cc.reply.meta`，以及行状态 `cc.line.state`。

`_reply_line` 把念给 TTS 的情感标签剥掉、认 markdown 代码块，App 聊天框和通知都用它。
"""

from __future__ import annotations

import json as _json
import logging
import re

from ..livekit import room as lk_room, state
from ..livekit.identity import app_identities
from . import chat_shadow as app_chat_shadow

log = logging.getLogger("closecrab.voice.livekit_out")

#: 同一个 logger 的别名 —— `publish_reply_text` 的参数 `log`（日志 id）把模块名 `log` 遮住了。
_log = log


#: 念给 TTS 的情感标签（`[casually]`、`[thinking]` …）。2026-12-21 起 App 收到的是完整回复
#: （含代码块 / 链接 / 任务列表），所以三样不当标签：后面紧跟 `(` 的（markdown 链接 `[文字](url)`）、
#: 空白开头的（`[ ]` 复选框、shell 的 `[ -f x ]`）、`[x]` 复选框。代码块 / 行内代码里一律不动（见 `_reply_line`）。
_TAG_RE = re.compile(r"\[(?![\s\]])(?![xX]\])[^\[\]\n]{1,24}\](?!\()[ \t]*")
#: 围栏代码块的开 / 关行（CommonMark 子集，跟 App 的 CCMarkdownBlocks 一致：``` / ~~~ ≥3、缩进 ≤3）。
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")


def _strip_tags_prose(line: str) -> str:
    """一行正文：剥情感标签（行内代码里的不动）、行内连续空白并成一个（行首缩进保留）。"""
    out, pos = [], 0
    for m in _INLINE_CODE_RE.finditer(line):
        out.append(_TAG_RE.sub("", line[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_TAG_RE.sub("", line[pos:]))
    s = "".join(out)
    indent = s[:len(s) - len(s.lstrip(" \t"))]
    return indent + re.sub(r"[ \t]+", " ", s[len(indent):]).rstrip()


def _reply_line(text: str) -> str:
    """App 聊天框左边显示的那条回复：把念给 TTS 的情感标签剥掉，并去掉正文里的「📎 已发到 App：…」
    成功提示行（App 直接看附件气泡或卡片；「⚠️ 没发 …」失败警告保留，2026-12-30）。

    2026-12-21 起推给 App 的是完整回复（`speech.pick_reply_display`），不再是给 TTS 滤过的那份，
    所以这里要认 markdown：围栏代码块原样（缩进、空行、方括号都不动），正文里只剥标签、并空白，
    连续空行并成一个。
    """
    if not text:
        return ""
    from ..core.send_file import is_sent_line
    # `<display>` 标签不显示、内容留着（2027-01-01）。BotCore 出口已经剥过，这里兜漏网的。
    from ..core.display_tags import strip_tags
    text = strip_tags(text)
    lines: list[str] = []
    fence = ""          # 当前所在代码块的开围栏（如 "```"）；空＝在正文里
    blank = False
    for raw in text.splitlines():
        if fence:
            lines.append(raw)
            m = _FENCE_RE.match(raw)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) \
                    and not raw.strip()[len(m.group(1)):].strip():
                fence = ""
            continue
        m = _FENCE_RE.match(raw)
        if m and not (m.group(1)[0] == "`" and "`" in raw.strip()[len(m.group(1)):]):
            fence = m.group(1)
            lines.append(raw.rstrip())
            blank = False
            continue
        s = _strip_tags_prose(raw)
        if is_sent_line(s):
            continue
        if not s.strip():
            if not blank and lines:
                lines.append("")
            blank = True
            continue
        lines.append(s)
        blank = False
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip("\n").lstrip()


#: 回复的附加信息（数据包，reliable）：`{"v":1, "fid", "log"?, "queued"}`。App 拿它
#: ① 把气泡挂到对应那一轮的「步骤」图标上（`log`，不再按到达先后猜）；
#: ② 知道这段声音还在排队（`queued`），播放控制先画成「待播」。
#: App 读不到 `lk.transcription` 的 attributes（SDK 的 `session.messages` 只给 id / 时间 / 文字），所以另发一包。
REPLY_META_TOPIC = "cc.reply.meta"


def reply_meta_payload(fid: str, log: str | None, queued: bool) -> dict:
    """`cc.reply.meta` 的内容。`log is None`（调用方不知道这段属于哪一轮）就不带 `log` 键 ——
    跟「明确不属于任何一轮」（空串）分开：App 对前者照老规矩按先后猜，对后者不猜。"""
    d: dict = {"v": 1, "fid": fid, "queued": bool(queued)}
    if log is not None:
        d["log"] = str(log)
    return d


def publish_reply_text(text: str, fid: str, source: str = "voice", *,
                       log: str | None = None, queued: bool = False, spoken: bool = False) -> None:
    """【任意线程】bot 一条完整回复，文字进 App 聊天框（左边、bot 一侧）。

    负责人 12-07 23:0x：聊天框里只有自己的语音条、看不到 bot 回了什么，像在自言自语。
    走 `lk.transcription` 文本流（App 的 session.messages 本来就收），发给房间里所有人。
    没连上就算了，这一路是旁路 —— 但**先记影子**（`app_chat_shadow`，段 id 同一个 `ccr-<fid>`）：
    App 不在场时 bot 说的话，回来后靠 `cc.history` 补出来（2026-12-10）。
    `source`：播放器念的回复是 ``voice``；BotCore 自己跑 App 打字那一轮时回 ``app``。

    **什么时候调**（2026-12-14 改）：播放器**收下**这一段的那一刻（`discord_voice_sidecar.stream_speak_text`），
    不是轮到它开播时 —— 声音排队不再压着文字。`queued=True` 表示声音还在排队，App 先画「待播」。
    `log`：这段属于哪一轮（日志 id；空串＝不属于任何一轮；None＝不知道），进影子、进 `cc.reply.meta`、
    也挂在 `lk.transcription` 的 attributes `cc.log` 上（App 目前读不到，留给以后）。
    `spoken`：这一行有没有真的进 TTS（播放器收下的 ⇒ True；BotCore 自己跑那一轮没念、只发文字的 ⇒ False），
    进影子 `spoken`、随 `lk.transcription` 下发 `cc.spoken`（2027-01-01）。
    """
    line = _reply_line(text)
    if not line:
        return
    row = app_chat_shadow.record(f"ccr-{fid}", "bot", source, line, log=log, spoken=spoken)
    if not state._connected or state._loop is None or state._loop.is_closed():
        return
    attrs = {"lk.transcription_final": "true", "lk.segment_id": f"ccr-{fid}"}
    if log is not None:
        attrs["cc.log"] = str(log)
    attrs.update(app_chat_shadow.line_attrs(row))   # S7
    meta = _json.dumps(reply_meta_payload(fid, log, queued), ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")

    async def _do() -> None:
        # 附加信息先发：App 拿到文字那一刻就知道它属于哪一轮（两路先后到都行，App 按 fid 存）。
        try:
            await state._room.local_participant.publish_data(meta, reliable=True, topic=REPLY_META_TOPIC)
        except Exception as e:  # noqa: BLE001
            _log.warning("回复附加信息发 App 失败: %s", e)
        try:
            await state._room.local_participant.send_text(
                line, topic="lk.transcription", attributes=attrs)
        except Exception as e:  # noqa: BLE001
            _log.warning("回复文字发到 App 聊天框失败: %s", e)

    try:
        state._loop.call_soon_threadsafe(lambda: state._loop.create_task(_do()) if state._room is not None else None)
    except RuntimeError:
        pass


#: App 一行的状态变了（排队中 / 已交给 bot / 已取消，`core/app_queue`）。老 App 没有这个 topic 的处理器，直接丢。
LINE_STATE_TOPIC = "cc.line.state"


def publish_line_state(row: dict) -> None:
    """【任意线程】数据包 `cc.line.state {v, id, state, trev}` 发给房间里所有 App（reliable）。"""
    if not row or not row.get("id"):
        return
    payload = _json.dumps({"v": 1, "id": row["id"], "state": row.get("state"), "trev": row.get("trev")},
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    async def _do(room) -> None:  # noqa: ANN001
        dest = app_identities(room)
        if not dest:
            return
        try:
            await room.local_participant.publish_data(payload, reliable=True, topic=LINE_STATE_TOPIC,
                                                      destination_identities=dest)
        except Exception as e:  # noqa: BLE001
            _log.warning("cc.line.state 发送失败 %s: %s", row.get("id"), e)

    lk_room.run_in_room(_do)
