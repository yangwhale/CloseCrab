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

"""BotCore 说话前的文字处理：这一轮念不念、念哪段、怎么滤（纯函数，不碰 IO）。

2026-12-09 App 解耦第 3 步：「说话」从飞书通道挪到 BotCore。原来散在 `FeishuChannel`（现名 `HostChannel`）
里的这几样一个字没改搬过来（`_keep_tagged_paragraphs_for_tts` / `_markdown_to_speech` /
`_extract_voice_summary` / `_extract_voice_file` / `_heard_live`），飞书只留显示用的那部分。

## 消息上的「语音模式」标记：`metadata["speech"]`

通道构造 UnifiedMessage 时声明这一轮的回复要不要念、怎么念：

    "voice"    语音模式（`[channel: voice]`）：整段回复念出来（只念带情绪标签的段落，
               漏标签的补 [casually]）。飞书的文字语音模式、App 按住说话、飞书里注入的语音都是它。
    "summary"  飞书普通文字回复：有 `<voice-summary>` 念它，没有就把正文去掉格式念
               （2026-12-06 起 text 回复不再写 voice-summary，由这里兜底出声 —— 现行为，照旧）。
    不带 / None  不念（Discord / 钉钉 / 网页这些通道原来就不经这里；App 打字且 BotCore 自己跑时也不念）。
"""

from __future__ import annotations

import re

SPEECH_VOICE = "voice"
SPEECH_SUMMARY = "summary"

# 语音情绪标签: Gemini TTS 用的 [casually] / [thinking] 这种，全小写、不跟 "(".
# 用全小写排除标题里的 [External]；用 (?!\() 排除 markdown 链接 [title](url)。
# voice mode 下「带标签的段落才念」，不带标签的（链接/列表/表格/纯展示文本）只给眼睛看。
RE_VOICE_EMOTION_TAG = re.compile(r"\[[a-z][a-z _-]*\](?!\()")


def extract_voice_summary(text: str) -> tuple:
    """提取 <voice-summary> 标签内容，返回 (clean_text, voice_text)。

    clean_text 保留 voice 文字作为 markdown 引用块 (`> 🔊 xxx`)，让
    用户既听到语音又看到文字 — Chris 2026-05-21 反馈"语音总结的文字
    也给我在对话框里打一份"。voice_text 仍用于 TTS 合成。

    双轨: voice_text (给 TTS) 保留 `[casually]` 等情绪标签 (Gemini TTS
    需要标签控制语气); visible (打印给用户) 剥掉所有标签 (用户看的是
    内容不需要 TTS 控制码).
    """
    match = re.search(r"<voice-summary>(.*?)</voice-summary>", text, re.DOTALL)
    if match:
        voice_text = match.group(1).strip()
        # 给用户看的版本: 剥掉所有 [casually] / [excitedly] 等情绪标签
        visible_text = re.sub(r"\[[a-zA-Z]+\]\s*", "", voice_text).strip()
        # 把 voice-summary 标签替换成 markdown 引用块, 既显示文字又视觉区分
        # 飞书 lark_md 支持 `>` 引用块, 渲染为左侧竖线 + 缩进
        visible = f"> 🔊 {visible_text}"
        clean_text = text[:match.start()] + visible + text[match.end():]
        clean_text = clean_text.strip()
        return clean_text, voice_text
    return text, None


def extract_voice_file(text: str) -> tuple:
    """提取 <voice-file> 标签内容，返回 (clean_text, file_path)。"""
    match = re.search(r"<voice-file>\s*(/[^\s<>]+?)\s*</voice-file>", text)
    if match:
        file_path = match.group(1)
        clean_text = text[:match.start()].rstrip() + text[match.end():]
        clean_text = clean_text.strip()
        return clean_text, file_path
    return text, None


def markdown_to_speech(text: str) -> str:
    """文字回复去掉格式后念出来（2026-12-06 起 text 回复不再写 <voice-summary>，由这里兜底出声）。

    丢掉代码块、表格、分隔线和裸链接（念出来没意义，眼睛看飞书就行），
    去掉标题井号、加粗 / 斜体 / 行内代码标记、列表前缀，[文字](链接) 只留文字。
    """
    if not text or not text.strip():
        return ""
    t = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    lines = []
    for line in t.splitlines():
        s = line.strip()
        if s.startswith("|") or s in ("---", "***", "___"):
            continue
        s = re.sub(r"\[([^\]]+)\]\((?:https?://)[^)]+\)", r"\1", s)
        s = re.sub(r"https?://\S+", "", s)
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^(?:[-*+]|\d+\.)\s+", "", s)
        s = s.replace("**", "").replace("__", "").replace("`", "")
        lines.append(s)
    out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    return out


def keep_tagged_paragraphs_for_tts(text: str) -> str:
    """voice mode 过滤: 去掉不适合念的段落, 给漏标签的段落补默认标签。

    1. 过滤: 分隔线/纯代码块/纯表格 → 丢掉
    2. 兜底: 没有情绪标签的文字段落 → 自动补 [casually]
       Gemini TTS 需要情绪标签作为语音节奏锚点, 没标签容易生成静音或质量差的音频。
    """
    if not text or not text.strip():
        return text
    paras = re.split(r"\n\s*\n", text)
    kept = []
    for p in paras:
        stripped = p.strip()
        if not stripped:
            continue
        if stripped == "---" or stripped == "***":
            continue
        if stripped.startswith("```") and stripped.endswith("```"):
            continue
        if all(line.strip().startswith("|") for line in stripped.splitlines()):
            continue
        if not RE_VOICE_EMOTION_TAG.search(stripped):
            stripped = "[casually] " + stripped
        kept.append(stripped)
    return "\n\n".join(kept).strip() if kept else text


def pick_reply_speech(result: str, speech) -> str:  # noqa: ANN001
    """这一轮回复要念的那段文字；不念返回 ""。三个分支跟原来飞书回复收尾那段一模一样。

    先剥 `<voice-file>`、再拆 `<voice-summary>`（跟飞书显示前的处理同一顺序 ——
    语音模式念的「正文」就是飞书卡片上那段，含 `> 🔊 …` 引用块）。
    """
    if speech not in (SPEECH_VOICE, SPEECH_SUMMARY) or not result:
        return ""
    voice_mode = speech == SPEECH_VOICE
    # `<display>` 块只显示不念（2027-01-01）：连标签带内容删掉。BotCore 在统一出口已经剥过标签的，
    # 念的那份由 `BotCore._speech_source` 换回来；这里兜住直接带标签进来的（后台回报等）。
    from .display_tags import drop_blocks
    result = drop_blocks(result)
    if not result:
        return ""
    # `<send-file>` 已在 BotCore 剥成「📎 已发到 App：名」这种提示行 —— 给眼睛看的，不念。
    from .send_file import drop_notice_lines
    result = drop_notice_lines(result)
    text, _voice_file = extract_voice_file(result)
    text, voice_text = extract_voice_summary(text)
    # 文字 voice mode: 整段 reply (带情绪标签的 result) 走 TTS,
    # 优先于 <voice-summary> 标签 — 因为 voice mode 下整段就是给 TTS 的,
    # summary 退化为可选副产品.
    if voice_mode and text:
        return text
    if voice_text and not voice_mode:
        return voice_text
    if text:
        return markdown_to_speech(text)
    return ""


def pick_reply_display(result: str, speech) -> str:  # noqa: ANN001
    """这一轮回复**给眼睛看**的那份（推 App 聊天框 / 影子行）；跟 `pick_reply_speech` 配对用。

    Chris 12-21 22:34：语音模式下回复里的代码块，App 里那条回复一行都没有，飞书卡片里是全的。
    根因：App 那条回复文字原来就是**念给 TTS 的那份**（`keep_tagged_paragraphs_for_tts`
    丢了代码块 / 表格 / 分隔线；文字模式还会被 `markdown_to_speech` 去掉格式、只剩
    `<voice-summary>`）。现在显示和念分两份：念的照旧过滤，显示的跟飞书卡片同一份 ——
    剥 `<voice-file>`、`<voice-summary>` 换成 `> 🔊 …` 引用块（顺序同 `pick_reply_speech`），
    代码块 / 表格 / 链接 / 「⚠️ 没发」警告行都留着；「📎 已发到 App：…」成功提示行在 App 侧去掉
    （App 直接看附件气泡或卡片，2026-12-30）。情绪标签由 `livekit_out._reply_line` 剥。
    不念（`pick_reply_speech` 会返回 "" 的那些模式）返回 ""。
    """
    if speech not in (SPEECH_VOICE, SPEECH_SUMMARY) or not result:
        return ""
    from .send_file import drop_sent_lines
    from .display_tags import strip_tags
    text, _voice_file = extract_voice_file(strip_tags(result))
    text, _voice_text = extract_voice_summary(text)
    return drop_sent_lines(text).strip()


def is_inbox_turn(msg) -> bool:  # noqa: ANN001
    """这一轮是不是别的 bot 经收件箱派来的（Chris 2027-01-01 13:03：这种轮的最终回复只显示、不念）。

    判据（以代码里已有的字段为准）：
    - 用户消息开头那串通道标记里有 `[from: Inbox…]`（飞书 `_execute_task` 拼的 `[from: Inbox · <sender>]`，
      多阶段任务没有 sender 时是 `[from: Inbox]`；BotCore 判「别的 bot 派来的」也是这一条）；
    - 或 `metadata["source"] == "inbox"`。

    inbox 里没有「真人」（2027-01-01 起）：`from` 是写入方自填的，发件人写 chris / chrisya、
    或以 `-voice` 结尾（原来当「语音助手替真人转交」、头是 `[from: 语音频道]`）都照 bot 派来的活处理，
    飞书 / Discord 一律贴 `[from: Inbox · <sender>]`。飞书不再把这类消息合成主人私聊，也不再设 `metadata["human"]`，
    这里也不再看这个字段。
    """
    if msg is None:
        return False
    md = getattr(msg, "metadata", None) or {}
    if md.get("source") == "inbox":
        return True
    from .step_format import split_channel_header
    head, _ = split_channel_header(getattr(msg, "content", "") or "")
    return "[from: inbox" in head.lower()


def heard_live(*, streaming: bool, zello_took: bool,
               discord_connected: bool, livekit_listener: bool) -> bool:
    """这条回复有没有**真人正在流式听**。决定要不要让通道发播放控制卡片。

    （原来是飞书的 `_heard_live`，决定要不要跳过那条 ogg 兜底；ogg 兜底 12-09 删了，
    判据还用来决定控制卡片发不发。）抽成纯函数是因为这个判断很容易写歪，而写歪的两种方式后果都不响：

    - **拿「播放器收下了」当「有人听见了」。** `stream_speak_text` 的闸门
      2026-09-14 放宽到也认 LiveKit 之后，`streaming` 会因为 `<bot>-speaker`
      那条**常驻**音轨在线而恒为 True —— 那条轨不管房间里有没有人都连着（空房
      被 SFU 关掉，看门狗还会连回来）。
    - **反过来，只看房间里有没有人。** 没跑 Discord sidecar 的 bot
      （只挂飞书的那几个就是）`stream_speak_text` 在第一道门就返回 False，
      一个字节都没进队列 —— 这时候房间里有人也没人听得见。

    所以是两级：先问**有没有人收下**（`streaming` / `zello_took`），
    再问**收下的那头有没有人在听**。三个出口的「有人听」判据不一样：

    - Discord / Zello —— 连着就算。人先在频道里，bot 才进去。
    - LiveKit —— 必须真去数房间里有没有非 agent 的参与者（`has_listener()`）。

    Zello 走的是 `say_route` 里那条独立分支、不经统一播放器，
    所以它自己认账，不看 `streaming`。
    """
    if zello_took:
        return True
    return bool(streaming and (discord_connected or livekit_listener))
