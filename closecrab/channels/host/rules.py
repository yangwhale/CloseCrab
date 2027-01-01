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

"""主通道 host：急停词、模型简写、抢话判据、交互式提示的纯文本格式（纯函数 / 常量）。文本指令表在 `core/text_commands.py`。

拆法见 docs/architecture.md 3.3.1。
"""

import logging

log = logging.getLogger("closecrab.channels.host")


# 急刹车关键词 (复用 Discord 的)
_STOP_KEYWORDS = {"停", "停停", "停停停", "停止", "停止执行", "停止任务", "stop", "取消", "算了", "打住", "急刹车", "停下", "别做了", "不要了"}

# 文本指令（表在 core/text_commands.py，App 的引用判定也要查）。这里转出来给 host 的其他文件用
from ...core.text_commands import _TEXT_COMMANDS  # noqa: E402,F401

# 发件人以 `-voice` 结尾的 inbox 消息**不再特殊对待**（2027-01-01 起）：以前当「语音助手替真人转交」，
# 照常念、能急停。但 inbox 的 from 是写入方自填的，谁都能冒充；发送方（Gemini Live 语音助手）12-09 已归档，
# Firestore messages 里已没有这类消息。现在一律按普通 bot 派活处理（只显示不念、不能经 inbox 急停）。


# Model 简写 map (chris 的约定: O/S/H + 版本数字)
# 用于 /model 命令: `/model O46` 等价于 `/model claude-opus-4-6`
# self-restart 冷却锁（秒）：boot 后这段时间内拒绝模型自重启，防无限循环。
# 因为重启后的续接 turn 也是真 LLM turn，若它又写 marker 而无冷却就会自杀式
# 循环；exit 42 不算 crash，run.sh 的 ">10 次连崩" 保护拦不住它。
# 数值住在 bot/self_restart.py（三个主通道共用一份）。
from ...bot.self_restart import COOLDOWN_S as _SELF_RESTART_COOLDOWN  # noqa: E402,F401

# Opus 4.6 配 ANTHROPIC_BETAS=context-1m-2025-08-07 解锁 1M ctx
_MODEL_ALIASES: dict[str, tuple[str, str]] = {
    # alias -> (raw_model_id, 一句话说明)
    "O46": ("claude-opus-4-6", "Opus 4.6, 稳, 1M ctx"),
    "O47": ("claude-opus-4-7", "新一代, 1M ctx (当前默认)"),
    "O48": ("claude-opus-4-8", "Opus 4.8, 1M ctx"),
    "O50": ("claude-opus-5", "Opus 5.0, 1M ctx"),
    "O55": ("claude-opus-5-5", "最新 Opus 5.5, 1M ctx"),
    "S45": ("claude-sonnet-4-5", "中速 Sonnet"),
    "S46": ("claude-sonnet-4-6", "中速 Sonnet, 1M ctx"),
    "H45": ("claude-haiku-4-5", "秒回 Haiku"),
}


def _extract_stop_and_rest(content: str) -> tuple[bool, str]:
    """检查消息是否以停车关键词开头。"""
    stripped = content.strip()
    for kw in _STOP_KEYWORDS:
        if stripped.lower() == kw:
            return True, ""
        for sep in (" ", "，", ",", "、", "。", "\n"):
            if stripped.lower().startswith(kw + sep):
                return True, stripped[len(kw) + len(sep):].strip()
    return False, content


def _format_interactive_prompt(info: dict) -> str:
    """将交互式工具事件格式化为文本。"""
    tool = info.get("tool", "")
    inp = info.get("input", {})

    if tool == "ExitPlanMode":
        plan_content = inp.get("plan", "")
        header = "📋 **方案已就绪，等你审批**\n"
        footer = "\n回复「可以了」继续执行，或说明需要修改的地方。"
        if plan_content:
            # 飞书卡片消息也有长度限制，截断到 4000 字符
            max_plan_len = 4000 - len(header) - len(footer)
            if len(plan_content) > max_plan_len:
                plan_content = plan_content[:max_plan_len] + "\n…(方案过长已截断)"
            return f"{header}\n{plan_content}{footer}"
        return f"{header}回复「可以了」继续执行，或说明需要修改的地方。"

    if tool == "AskUserQuestion":
        questions = inp.get("questions", [])
        if not questions:
            return "❓ Claude 想问你一个问题。回复任意内容继续。"
        parts = ["❓ **Claude 想确认一下：**\n"]
        for i, q in enumerate(questions):
            text = q.get("question", "")
            options = q.get("options", [])
            if len(questions) > 1:
                parts.append(f"**Q{i+1}: {text}**")
            else:
                parts.append(f"**{text}**")
            for j, opt in enumerate(options):
                label = opt.get("label", "")
                desc = opt.get("description", "")
                parts.append(f"{j+1}. {label}" + (f" — {desc}" if desc else ""))
            parts.append("")
        parts.append("回复选项编号或直接说你的想法。")
        return "\n".join(parts)

    return f"🔧 Claude 需要你的输入 ({tool})。回复任意内容继续。"


def should_barge_in(sender_type: str, chat_type: str, msg_type: str,
                    merged_items=None) -> bool:
    """用户这条消息该不该掐掉正在念的语音。

    ⭐⭐⭐ 判据：**barge-in 的触发条件是「同一个通道被抢占」，
    不是「有新输入进来」。** 用嘴抢麦 →&nbsp;该停；用手打字 →&nbsp;该排队。

    ⛔⛔ 2026-09-17 之前这里只判「私聊 ＋ 发消息的是真人」，
      **没有区分他是用嘴还是用手**。于是上一轮的正式回复念到一半，
      用户在飞书里敲一行字，那段语音就被当场掐断 ——&nbsp;而他压根没开口，
      两个通道根本不冲突。现场原话：
      「这东西得排队输出，你不能把上一个正在输出的突然给停。」

    ⭐ 排队那条链本来就是通的（单 consumer ＋ `playback.wait_playout`），
      所以这里只要**不去掐它**，队列自己会把两段前后串好。

    ⚠️ 合并消息里只要有一条是语音，就算开口。
    """
    if sender_type != "user" or chat_type != "p2p":
        return False            # 群里别人说话，不该掐正念给本人听的内容
    if msg_type == "audio":
        return True
    for it in (merged_items or []):
        ev = getattr(it, "event", None)
        msg = getattr(ev, "message", None) if ev else None
        if getattr(msg, "message_type", "") == "audio":
            return True
    return False
