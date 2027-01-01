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

"""Feishu (飞书) Channel implementation.

Handles:
- Message receiving via WebSocket long connection (lark-oapi SDK)
- Message sending (text + interactive cards)
- Text commands (/status, /end, /restart, /stop, /docs, /context, /sessions)
- Voice message STT
- Emergency stop keywords
- Interactive tool prompts (ExitPlanMode / AskUserQuestion)
- Progress reporting
- Log channel (日志群)
- Team bot collaboration
"""

import asyncio
import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from io import BytesIO
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import lark_oapi as lark
from lark_oapi import ws as lark_ws
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    CreateMessageReactionRequest,
    CreateMessageReactionRequestBody,
    DeleteMessageReactionRequest,
    DeleteMessageRequest,
    Emoji,
    GetMessageResourceRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
    PatchMessageRequest,
    PatchMessageRequestBody,
)
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1
from lark_oapi.api.im.v1.model.p2_im_message_reaction_created_v1 import (
    P2ImMessageReactionCreatedV1,
)
from lark_oapi.event.callback.model.p2_card_action_trigger import (
    P2CardActionTrigger,
    P2CardActionTriggerResponse,
)

from .base import Channel
from ..constants import G
from ..core.types import UnifiedMessage
from ..core.playback_commands import is_control_reply
from ..core.step_format import split_channel_header
from ..core.speech import SPEECH_SUMMARY, SPEECH_VOICE, extract_voice_file, extract_voice_summary
from ..utils.stt import STTEngine, archive_voice_corpus
from ..utils.text_chunking import chunk_text_for_outbound
from ..utils.model_display import shorten_model_name as _shorten_model_name
from ..utils.model_display import shorten_worker_name as _shorten_worker_name

# 飞书纯文本消息长度上限（飞书 API 实际允许 ~30k，但 4000 与 OpenClaw 对齐，保留缓冲）
FEISHU_TEXT_CHUNK_LIMIT = 4000

if TYPE_CHECKING:
    from ..core.bot import BotCore
    from ..voice.livekit_io import LiveKitVoiceIO

log = logging.getLogger("closecrab.channels.feishu")


# 飞书输出风格
FEISHU_STYLE_SKILL = Path.home() / ".claude/skills/feishu-style/SKILL.md"

# 急刹车关键词 (复用 Discord 的)
_STOP_KEYWORDS = {"停", "停停", "停停停", "停止", "停止执行", "停止任务", "stop", "取消", "算了", "打住", "急刹车", "停下", "别做了", "不要了"}

# 文本指令
_TEXT_COMMANDS = {"/status", "/end", "/restart", "/stop", "/docs", "/context", "/sessions", "/voice", "/cmp", "/low", "/medium", "/high", "/xhigh", "/model", "/think", "/mode", "/mcp", "/discordon", "/discordoff", "/zelloon", "/zellooff", "/hlson", "/hlsoff", "/lkon", "/lkoff"}

# inbox sender 带这个后缀 = 语音助理替真人转交的，不是 bot-to-bot 派活。
# 两者处理方式完全不同（见 _on_inbox_message_impl 里的 is_voice_src 分支）：
# bot 派活是工单，语音转交是**真人在说话**，要按 voice 用户消息对待。
# 后缀由 gemini_live_bridge._ask_owner 写死（env BOT_NAME = f"{BOT_NAME}-voice"）。
_VOICE_SENDER_SUFFIX = "-voice"


# Model 简写 map (chris 的约定: O/S/H + 版本数字)
# 用于 /model 命令: `/model O46` 等价于 `/model claude-opus-4-6`
# self-restart 冷却锁（秒）：boot 后这段时间内拒绝模型自重启，防无限循环。
# 因为重启后的续接 turn 也是真 LLM turn，若它又写 marker 而无冷却就会自杀式
# 循环；exit 42 不算 crash，run.sh 的 ">10 次连崩" 保护拦不住它。
# 数值住在 core/self_restart.py（三个主通道共用一份）。
from ..core.self_restart import COOLDOWN_S as _SELF_RESTART_COOLDOWN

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

# 进度 emoji 映射
_PROGRESS_EMOJI = {
    "reading file": "📖 读取文件",
    "writing file": "✏️ 写入文件",
    "editing file": "✏️ 编辑文件",
    "running command": "⚡ 执行命令",
    "searching files": "🔍 搜索文件",
    "searching code": "🔍 搜索代码",
    "spawning subtask": "🤖 启动子任务",
    "fetching web page": "🌐 抓取网页",
    "searching web": "🌐 搜索网页",
    "responding": "💬 回复中",
    "thinking": "🧠 思考中",
}

# header 动画帧：满头大汗的螃蟹（左右晃动 = 忙碌感）
_CRAB_FRAMES = ["🦀💦", "💦🦀💨", "🦀🔥", "💨🦀💦"]

# voice mode 切换标记: 在 user message 第一行加 [channel: voice],
# 实际行为规则在 system prompt 的"交互模式"段定义 (main.py:build_system_prompt).
# 这样改规则只动 system prompt, 每条 user message 只多 5 个 token 不是 350.

# 俏皮话每 N 帧换一次（螃蟹晃 4 下换一句）
_TIP_CHANGE_EVERY = 2  # 动画帧换一句俏皮话的间隔（帧数）
# 从 Firestore config/global 读取，默认 5 秒（可在 Control Board 修改）
def _get_progress_throttle() -> float:
    return G.FEISHU_PROGRESS_INTERVAL


def _get_animate_interval() -> float:
    return G.FEISHU_ANIMATE_INTERVAL

# 俏皮话列表：AI 大模型思考中的场景
_WITTY_TIPS = [
    "脑子正在高速运转...",
    "神经网络正在放电...",
    "token 正在排队出场...",
    "大模型正在深度思考...",
    "算力已拉满，请稍候...",
    "正在翻阅人类全部知识...",
    "思考中，比你想得认真...",
    "Attention 机制全力运转...",
    "我知道你很急，但先别急...",
    "正在消耗大量电力为你思考...",
    "别催了，再催也不会更快...",
    "大脑（GPU）正在冒烟...",
    "正在用十亿参数帮你想...",
    "比你上次等外卖快，放心...",
    "AI 也需要时间酝酿灵感...",
    "服务器正在为你燃烧经费...",
    "思考这件事和酿酒一样，急不来...",
    "正在组织语言，毕竟要体面...",
    "你的问题很好，让我好好想想...",
    "正在把想法从向量空间拽回来...",
    "推理引擎全速运行中...",
    "每多等一秒，答案质量 +1...",
    "Transformer 正在自注意力...",
    "比 ChatGPT 转圈圈有诚意吧...",
    "模型正在做 beam search...",
    "答案已在路上，堵在最后一层...",
    "正在用 softmax 挑最好的词...",
    "别盯着看了，盯着也不会更快...",
    "你就当这是一个冥想环节...",
    "温馨提示：趁等待喝杯水吧...",
    "正在从知识海洋里捞答案...",
    "快了快了，最后几层了...",
    "模型说：容我三思...",
    "一大波 token 正在赶来...",
    "正在反复推敲，追求完美...",
    "前方高能计算，请稍候...",
    "神经元们正在开会讨论...",
    "解码器正在逐字蹦答案...",
    "正在把混沌变成有序...",
    "你的耐心比 99% 的人好...",
    "想了想，又想了想...",
    "好饭不怕晚，好答案也是...",
    "这不叫慢，这叫稳...",
    "正在进行最后的 sanity check...",
    "先做个深呼吸，马上就好...",
    "已经在组织输出了...",
    "再给我两秒，骗你是小螃蟹...",
    "正在穿越 Transformer 的每一层...",
    "GPU 已就位，火力全开...",
    "正在用 Chain of Thought 推理...",
    "你的问题值得多花点算力...",
    "Embedding 空间遨游中...",
    "其实我也想快点，算力不够...",
    "正在做最后的质量把关...",
    "激活函数已激活，请等待...",
    "预计还要亿点点时间...",
    "反向传播不需要，但正向推理要...",
    "来都来了，等会儿呗...",
    "客官别急，小蟹马上就来...",
    "不是在摸鱼，是在深度学习...",
    "模型：我尽力了，你还要怎样...",
    "是金子总会发光，是答案总会出来...",
    "比开会出结论快多了...",
    "Loss 已经很低了，快出结果了...",
    "正在把 logits 变成人话...",
    "如果你看到这句话，说明还在算...",
    "恭喜你解锁了新的等待文案...",
    "KV Cache 命中，加速中...",
    "数学题要验算，AI 也要检查...",
    "正在召唤十亿参数之力...",
    "大模型：让我再看一眼你的问题...",
    "Context Window 里全是你的事...",
    "你是今天第 N 个让我思考的人...",
    "思考，是 AI 最后的倔强...",
    "多模态处理中，请保持耐心...",
    "据说耐心等待的人运气不会太差...",
    "世界上最远的距离是推理的最后一层...",
    "闭上眼数到三——没好？再数三个...",
    "正在以 FP16 精度为你计算...",
    "建议先把微信消息回了...",
    "这个速度和你的工资涨幅差不多...",
    "不急不急，反正你也没别的事对吧...",
    "全世界都在等你的耐心...",
    "正在和其他请求抢 GPU 资源...",
    "服务器表示：你的请求很重要...",
    "正在执行，头发又少了一根...",
    "假装很快的样子 .jpg...",
    "你有多久没给爸妈打电话了？...",
    "MoE 路由已就绪，专家在线...",
    "量化压缩后速度提升 0.01%...",
    "每一个 token 都是用爱发电...",
    "投入产出比正在计算中...",
    "Batch 队列排到你了，马上处理...",
    "正在做 top-p 采样，挑最好的...",
    "Temperature 已调至最佳...",
    "长文本推理中，请系好安全带...",
    "你问的问题太好了，得多想想...",
    "AGI 还没来，但我在努力...",
    "再等等，心急吃不了热豆腐...",
    "比等核酸结果快，别慌...",
    "罗马不是一天建成的，答案也不是...",
    "趁这会儿检查一下坐姿，你驼背了...",
]


def _make_header(crab_frame: str, tip_idx: int = 0) -> str:
    """组合螃蟹动画帧 + 俏皮话。"""
    return f"{crab_frame} {_WITTY_TIPS[tip_idx % len(_WITTY_TIPS)]}"




def load_feishu_style() -> str:
    """从 feishu-style skill 文件加载格式规则，fallback 到 chat-style。"""
    for path in [FEISHU_STYLE_SKILL, Path.home() / ".claude/skills/chat-style/SKILL.md"]:
        try:
            content = path.read_text()
            parts = content.split("---", 2)
            body = parts[2].strip() if len(parts) >= 3 else content
            return f"你正在通过飞书与用户交互。\n\n{body}"
        except FileNotFoundError:
            continue
    return "你正在通过飞书与用户交互，请用简短对话式风格回复，不要用表格。"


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


def _format_progress(text: str) -> str:
    """将 Worker 层通用进度文本转为带 emoji 的格式。"""
    for key, emoji_label in _PROGRESS_EMOJI.items():
        if text.startswith(key):
            return f"{emoji_label}{text[len(key):]}".strip()
    return f"🔧 {text}"


# P0-2: 飞书卡片交互防伪 envelope（搬运自
# @openclaw/feishu/dist/send-result-zZZOR3qT.js）。把卡片按钮/选择器的
# value 包装成带版本戳和声明（claims）的 envelope，卡片回调时校验：
# (1) malformed schema、(2) 过期、(3) 错误的用户、(4) 错误的会话。
# 防止 plan approval 等卡片被转发到群后被任意人点。
_FEISHU_CARD_INTERACTION_VERSION = "ocf1"
_FEISHU_CARD_INTERACTION_KINDS = ("button", "quick", "meta")
# 卡片默认 15 分钟过期。pending input wait_for 是 300 秒，给 envelope 多
# 一点缓冲，避免 wait_for 还没超时 envelope 就先 stale 了。
_FEISHU_CARD_DEFAULT_EXPIRY_MS = 15 * 60 * 1000


def _create_feishu_card_envelope(
    action_name: str,
    *,
    answer: Optional[str] = None,
    kind: str = "button",
    metadata: Optional[dict] = None,
    expected_user_open_id: Optional[str] = None,
    expected_chat_id: Optional[str] = None,
    expected_chat_type: Optional[str] = None,
    session_id: Optional[str] = None,
    expires_in_ms: Optional[int] = _FEISHU_CARD_DEFAULT_EXPIRY_MS,
    now_ms: Optional[int] = None,
) -> dict:
    """构造一个签名的卡片 envelope，可直接作为飞书 action.value 使用。

    字段缩写沿用 OpenClaw schema，方便后续 cherry-pick 上游：
      oc - version stamp ("ocf1")
      k  - interaction kind ("button"/"quick"/"meta")
      a  - action 名（必填非空）
      q  - quick reply / answer 文本（可选）
      m  - metadata dict
      c  - claims: u=open_id, h=chat_id, t=p2p|group, s=session, e=expiry_ms

    expires_in_ms 显式传 None 时不设过期；传 0 也视作无过期。
    """
    if kind not in _FEISHU_CARD_INTERACTION_KINDS:
        kind = "button"
    env: dict = {
        "oc": _FEISHU_CARD_INTERACTION_VERSION,
        "k": kind,
        "a": action_name,
    }
    if answer is not None:
        env["q"] = answer
    if metadata:
        env["m"] = metadata
    claims: dict = {}
    if expected_user_open_id:
        claims["u"] = expected_user_open_id
    if expected_chat_id:
        claims["h"] = expected_chat_id
    if expected_chat_type in ("p2p", "group"):
        claims["t"] = expected_chat_type
    if session_id:
        claims["s"] = session_id
    if expires_in_ms:
        if now_ms is None:
            now_ms = int(time.time() * 1000)
        claims["e"] = now_ms + int(expires_in_ms)
    if claims:
        env["c"] = claims
    return env


def _decode_feishu_card_action(
    value: dict,
    *,
    operator_open_id: str,
    chat_id: str,
    now_ms: Optional[int] = None,
) -> dict:
    """解析 + 校验卡片回调 value。镜像 OpenClaw decodeFeishuCardAction。

    返回 dict，kind 为下列之一：
      - "legacy": 旧版未签名 value，退化为 value.action/answer 直读
      - "invalid": envelope 校验失败，reason 为 malformed/stale/wrong_user/wrong_conversation
      - "structured": 签名校验通过，返回 action/answer/metadata/claims
    """
    if not isinstance(value, dict):
        return {"kind": "legacy", "action": "", "answer": None}
    if value.get("oc") != _FEISHU_CARD_INTERACTION_VERSION:
        # 旧卡片或被剥掉签名的 value — fall back 旧字段名
        return {
            "kind": "legacy",
            "action": value.get("action", ""),
            "answer": value.get("answer"),
        }

    if value.get("k") not in _FEISHU_CARD_INTERACTION_KINDS:
        return {"kind": "invalid", "reason": "malformed"}
    action_name = value.get("a")
    if not isinstance(action_name, str) or not action_name:
        return {"kind": "invalid", "reason": "malformed"}
    answer = value.get("q")
    if answer is not None and not isinstance(answer, str):
        return {"kind": "invalid", "reason": "malformed"}
    metadata = value.get("m")
    if metadata is not None and not isinstance(metadata, dict):
        return {"kind": "invalid", "reason": "malformed"}

    claims_raw = value.get("c")
    claims: dict = {}
    if claims_raw is not None:
        if not isinstance(claims_raw, dict):
            return {"kind": "invalid", "reason": "malformed"}
        for key in ("u", "h", "s"):
            v = claims_raw.get(key)
            if v is not None and not isinstance(v, str):
                return {"kind": "invalid", "reason": "malformed"}
        ct = claims_raw.get("t")
        if ct is not None and ct not in ("p2p", "group"):
            return {"kind": "invalid", "reason": "malformed"}
        exp = claims_raw.get("e")
        if exp is not None:
            try:
                exp_num = float(exp)
            except (TypeError, ValueError):
                return {"kind": "invalid", "reason": "malformed"}
            now = now_ms if now_ms is not None else int(time.time() * 1000)
            if exp_num < now:
                return {"kind": "invalid", "reason": "stale"}
        expected_user = (claims_raw.get("u") or "").strip()
        if expected_user and expected_user != (operator_open_id or "").strip():
            return {"kind": "invalid", "reason": "wrong_user"}
        expected_chat = (claims_raw.get("h") or "").strip()
        if expected_chat and expected_chat != (chat_id or "").strip():
            return {"kind": "invalid", "reason": "wrong_conversation"}
        claims = claims_raw

    return {
        "kind": "structured",
        "action": action_name,
        "answer": answer,
        "metadata": metadata or {},
        "claims": claims,
    }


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


class _LogBuffer:
    """日志攒批器（复用 Discord 版逻辑，适配飞书发送）。"""

    def __init__(self, send_fn, interval: float = 30.0):
        self._send_fn = send_fn  # async fn(text) -> None
        self._interval = interval
        self._buffer: list[str] = []
        self._task: asyncio.Task | None = None

    async def add(self, line: str):
        self._buffer.append(line)
        if not self._task:
            self._task = asyncio.create_task(self._flush_after_delay())

    async def flush(self):
        if self._task:
            self._task.cancel()
            self._task = None
        await self._do_flush()

    async def send_now(self, text: str):
        await self.flush()
        try:
            await self._send_fn(text[:2000])
        except Exception as e:
            log.debug(f"Log send failed: {e}")

    async def _flush_after_delay(self):
        try:
            await asyncio.sleep(self._interval)
        except asyncio.CancelledError:
            return
        await self._do_flush()
        self._task = None

    async def _do_flush(self):
        if not self._buffer:
            return
        lines = self._buffer[-15:]
        self._buffer.clear()
        text = "\n\n".join(lines)
        if len(text) > 1900:
            text = text[:1900] + "\n…"
        try:
            await self._send_fn(text)
        except Exception as e:
            log.debug(f"Log flush failed: {e}")


# =====================================================================
# 多阶段任务协议 (V1) — 详见 docs/inbox-task-protocol.md
# =====================================================================
_TASK_GC_DELAY_SEC = 1800  # done 后保留 30 min 供 UI 引用, 然后清
# 永远等不到 done 的 task 的硬上限。超过就停止跟踪 —— 这不是判它失败，是承认
# 已经跟丢了。没有这条，一个漏发 done 的 task 会在 registry 里活到进程重启，
# 每次「有别的流量 → 又静默十分钟」就重报一次警，永不停止。
_TASK_MAX_AGE_SEC = 6 * 3600
# V22: 全局 watchdog — 把 fleet 当一个 bot. 只要任何 bot 还在发 inbox 消息
# (progress/done/任何 from_bot), 全局 activity 就被刷新. 全 fleet 静默 N 分钟
# 且 _task_registry 还有 active task → 报警让 jarvis 自查 (找静默 task).
# 临时测试值: 30s + 10s tick. 测试完改回 production 值 (600s + 60s tick).
_GLOBAL_INBOX_SILENCE_TIMEOUT_SEC = int(os.environ.get("CC_WATCHDOG_SILENCE_SEC", "600"))  # 10 min, prod
_GLOBAL_WATCHDOG_TICK_SEC = int(os.environ.get("CC_WATCHDOG_TICK_SEC", "60"))      # 60s tick, prod


@dataclass
class _TaskState:
    """单个多阶段任务的内存状态。jarvis 重启即丢 (V1 接受)。"""
    task_id: str
    task_name: str
    worker_bot: str           # 发起方 bot name (即 inbox 的 from_bot)
    kickoff_at: datetime
    last_update_at: datetime
    chat_id: str
    main_card_id: str = ""    # kickoff 主消息 id (V1 用 _send_long, id 暂存空)
    # progress_buffer: [{seq:int, label:str, content:str, ts:datetime}, ...]
    progress_buffer: list = field(default_factory=list)
    status: str = "active"    # "active" | "done" | "timeout"
    # 上次为这条 task 报过警的时刻。报过就不再重复报，除非之后又收到新进展。
    alerted_at: Optional[datetime] = None


class FeishuChannel(Channel):
    """飞书平台适配器。

    使用 WebSocket 长连接接收消息，lark.Client 发送消息。

    Args:
        app_id: 飞书应用 App ID
        app_secret: 飞书应用 App Secret
        core: BotCore 实例
        auto_respond_chats: 自动响应的群聊 chat_id 集合
        stt_engine: STT 引擎实例
        bot_name: Bot 名称
        known_team_bots: 已知 team bot 的 open_id 集合
        team_config: Team 配置
        log_chat_id: 日志群 chat_id
        inbox_config: Bitable inbox 配置
    """

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        core: "BotCore",
        auto_respond_chats: set[str] | None = None,
        stt_engine: STTEngine | None = None,
        bot_name: str = "default",
        known_team_bots: set[str] | None = None,
        team_config: dict | None = None,
        log_chat_id: str | None = None,
        allowed_open_ids: set[str] | None = None,
        inbox_config: dict | None = None,
        state_dir: str | None = None,
        domain=None,
        livekit_config: dict | None = None,
        feishu_link: bool = True,
    ):
        self._app_id = app_id
        # Firestore bots/{name}.feishu_link（缺省 on）。off：不连飞书 WebSocket、出站全部跳过，
        # 其余（主循环、BotCore、LiveKit / App、inbox）照常。见 channels/feishu_link.py。
        self._feishu_link = feishu_link
        self._app_secret = app_secret
        self._core = core
        self._bot_name = bot_name
        self._domain = domain or lark.FEISHU_DOMAIN
        self._auto_respond_chats = auto_respond_chats or set()
        self._stt = stt_engine or STTEngine()
        self._restart_requested = False
        # boot 时刻 (run() 里设真值)；self-restart 冷却锁用，防无限重启循环
        self._boot_time = 0.0
        self._known_team_bots: set[str] = known_team_bots or set()
        self._team_config = team_config
        self._log_chat_id = log_chat_id
        self._log_buffer: _LogBuffer | None = None
        self._allowed_open_ids = allowed_open_ids or set()

        # voice IO 实例引用 (run() 时如果 livekit_config 启用, 实例化并 await start)
        # 注: voice 不做异步双推 — bg callback 只发飞书,
        # voice 同步对话内闭环走 LLM stream,简化为单一推送路径
        self._voice_io: "LiveKitVoiceIO | None" = None
        self._livekit_config = livekit_config or {}

        # user_key -> 最后活跃的 chat_id
        # 从磁盘加载持久化的 user_chats
        self._user_chats_file = None
        self._state_path: Path | None = None
        if state_dir:
            state_path = Path(state_dir)
            state_path.mkdir(parents=True, exist_ok=True)
            self._state_path = state_path
            self._user_chats_file = state_path / "user_chats.json"
        self._user_chats: dict[str, str] = self._load_user_chats()
        # 文字 voice mode: 用户在飞书私聊里说"开启语音模式"后, 后续每条回复
        # (a) 注入 voice-mode-rules 让模型用口语+情绪标签作答
        # (b) 整段 reply 文本走 TTS 合成一条 ogg 语音消息发飞书
        # 跟 /voice livekit 通话是两套独立流程, 这套不需要 webrtc / 浏览器.
        self._text_voice_mode_users: set[str] = self._load_voice_mode_users()
        # 外部注入时声明「这条是用嘴说的」的合成消息 id（CloseCrab App 按住说话）。
        # 处理时按语音模式走（[channel: voice] + 整段 TTS），不管主人有没有开文字语音模式；
        # 处理到就移除。见 inject_synthetic_text(voice=True)。
        self._voice_injected_ids: set[str] = set()
        # user_key -> asyncio.Future（交互式工具回复等待）
        self._pending_input: dict[str, asyncio.Future] = {}
        # 缓存最近的审批/问题卡片（按钮点击后用于保留内容）
        self._last_interactive_card: dict[str, dict] = {}
        #: user_key -> (message_id, card)：还挂着按钮的推荐答案卡（`_send_ask_options_card`）。
        self._open_ask_cards: dict = {}
        # 语音控制卡片: fid -> card message_id（重播进度条 patch 用）
        self._voice_cards: dict[str, str] = {}
        # 跟着服务端播放状态刷新的卡片（2026-12-15）：fid -> (card_id, open_id, chat_id)；每张卡片一个刷新任务
        self._voice_card_meta: dict[str, tuple] = {}
        self._voice_card_tasks: dict[str, asyncio.Task] = {}
        self._voice_card_wake: dict[str, asyncio.Event] = {}
        self._voice_card_shown: dict[str, tuple] = {}
        self._voice_card_cur = ""
        try:
            from ..voice.playstate import STATE as _PLAY_STATE
            _PLAY_STATE.add_listener(self._on_play_state)
        except Exception:
            log.warning("语音卡片挂不上播放状态监听（卡片不会跟着 App 的操作刷新）", exc_info=True)
        # bot 自身的 open_id（on_ready 时获取）
        self._bot_open_id: str = ""
        self._ready = False  # on_channel_ready 之前为 False

        # asyncio event loop 引用（WebSocket 回调在别的线程）
        self._loop: asyncio.AbstractEventLoop | None = None

        # lark API client（发送消息用）。feishu_link=off 时换成替身：所有飞书 API 调用在这一处结束，
        # 写操作返回「成功但跳过」、读操作返回失败，不出网（channels/feishu_link.py）。
        if feishu_link:
            self._client = lark.Client.builder() \
                .app_id(app_id) \
                .app_secret(app_secret) \
                .domain(self._domain) \
                .build()
        else:
            from .feishu_link import make_client as _feishu_link_off_client
            self._client = _feishu_link_off_client(bot_name)
            log.info("feishu_link=off (bot=%s)：飞书收发全部关闭，其余功能照常", bot_name)

        # WebSocket client（接收消息用）
        self._ws_client: lark_ws.Client | None = None

        # Bot 间通信 Inbox (Firestore)
        self._inbox = None
        if inbox_config:
            from closecrab.utils.firestore_inbox import FirestoreInbox
            self._inbox = FirestoreInbox(
                bot_name=bot_name,
                project=inbox_config.get("project"),
                database=inbox_config.get("database"),
            )

        # 多阶段任务协议 V1 (详见 docs/inbox-task-protocol.md):
        # task_id -> _TaskState. 进程内存, jarvis 重启即丢 (V1 接受).
        self._task_registry: dict[str, _TaskState] = {}
        # 真人经 inbox 发来、转成合成飞书事件的那些 message_id（见 _on_inbox_message_impl）：
        # 走到镜像点时只同步回复到 App、不再同步原话（原话在 inbox 入口已经扇出过）。
        self._inbox_synth_ids: set[str] = set()
        # CloseCrab App 经 host_turn → inject_synthetic_text 注入的合成 message_id → 原始 source
        # （供 is_control_reply 这种不走播放器的文字回执按原路扇回 App，绝不进 TTS）。
        self._app_synth_sources: dict[str, str] = {}

        # V22: 全局 last inbox activity 时间. 任何 inbox 消息 (kickoff/progress/
        # done/老 fallback receipt) 来都更新. _global_watchdog_ticker 看这个.
        self._last_inbox_activity_at: Optional[datetime] = None

        # P3-3: 入站防抖（合并 1 秒内连续短消息为 1 次 worker turn）
        # 镜像 OpenClaw extensions/feishu/src/auto-reply/inbound-debounce.ts
        # 仅对真人用户文本消息生效；语音/文件/team-bot 直通
        from closecrab.utils.inbound_debouncer import InboundDebouncer
        self._inbound_debouncer = InboundDebouncer(
            debounce_s=0.8,
            build_key=self._build_debounce_key,
            should_debounce=self._should_debounce_msg,
            on_flush=self._on_debounced_flush,
        )

        # 同一次 cron tick 里到期的多条任务会在几十毫秒内连续落进 inbox。
        # 不合并就是 N 个完整 turn，还被 per-user lock 串成一列挨个跑。
        # 窗口比用户消息那条长：Firestore on_snapshot 的投递可能批到一起也
        # 可能拆开，0.8s 抓不全。
        self._inbox_debouncer = InboundDebouncer(
            debounce_s=1.5,
            build_key=self._inbox_debounce_key,
            on_flush=self._on_inbox_debounced_flush,
        )

    @staticmethod
    def _inbox_debounce_key(item: dict) -> Optional[str]:
        """待合并的归到同一个 buffer；直通的返回 None。

        **必须用 build_key 而不是 should_debounce 来区分。** InboundDebouncer 的
        直通分支会先 `self._buffers.pop(key)`，把同 key 下已攒的东西拖出来跟自己
        拼成一批再 flush。对用户消息路径这是对的（都是同类文本，控制指令理应把
        前面攒的一起冲掉）；对 inbox 是错的——一条 phase 消息会把正在攒的独立
        任务卷走合并，V1 协议的顺序语义当场破坏。

        返回 None 走的是另一条路：单条立即 flush，完全不碰 buffer。
        """
        return "inbox" if FeishuChannel._should_debounce_inbox(item) else None

    @staticmethod
    def _should_debounce_inbox(item: dict) -> bool:
        """只合并「无 phase 的独立任务」。

        V1 多阶段协议的 kickoff / progress / done 带顺序语义，揉进一个 turn 会
        破坏它；系统命令和回执各有短路分支，合并了会走错路。这些一律零延迟直通。
        """
        if item.get("phase"):
            return False
        ins = item.get("instruction") or ""
        if ins.startswith("[system:restart]") or ins.startswith("✅ 任务完成:"):
            return False
        # 真人经 inbox 说话走的是聊天路径，合并会打乱对话节奏
        from_bot = (item.get("from_bot") or "").lower()
        if from_bot in {"chris", "chrisya"}:
            return False
        # 语音转交同样是真人在说话。合并两句会让两个回答揉成一段 TTS 念出来，
        # 用户分不清哪句答的是哪个问题 —— 语音没有滚动条可以回看。
        if from_bot.endswith(_VOICE_SENDER_SUFFIX):
            return False
        return True

    async def _on_inbox_debounced_flush(self, items: list) -> None:
        """把窗口内累积的独立任务合成一次 turn。

        合并后 agent 一次看到全部，可以自己排优先级、共用一次 cold start；
        原来是 N 次 turn 且被 per-user lock 串行。
        """
        if not items:
            return
        if len(items) == 1:
            await self._on_inbox_message_impl(**items[0])
            return

        log.info(f"INBOX DEBOUNCE flush: merging {len(items)} independent tasks into one turn")
        n = len(items)
        parts = [f"[本轮有 {n} 件任务同时到期，合并在一次处理]"]
        for i, it in enumerate(items, 1):
            parts.append(f"\n【{i}/{n} · 来自 {it.get('from_bot','?')}】\n{it.get('instruction','')}")
        merged = {**items[-1], "instruction": "\n".join(parts)}

        # 先执行再结记录，跟 _execute_task 自己的顺序一致（handle_message 完成
        # 后才 mark_done）。反过来写会在崩溃时留下「已完成，merged into X」的
        # 不实记录，而 X 其实从没跑过。
        #
        # 不必担心这期间被重复投递：firestore_inbox 在派发前就把消息置成
        # processing 了（firestore_inbox.py:231），而重订阅只查 pending。
        await self._on_inbox_message_impl(**merged)

        loop = asyncio.get_running_loop()
        for it in items[:-1]:
            if self._inbox and it.get("record_id"):
                try:
                    await loop.run_in_executor(
                        None, self._inbox.mark_done, it["record_id"],
                        f"merged into {items[-1].get('record_id')}",
                    )
                except Exception as e:
                    log.warning(f"inbox merge mark_done failed: {e}")

    def _make_input_callback(self, chat_id: str, user_key: str, is_inbox: bool = False):
        """为 inbox/飞书 task 消息创建 on_input_needed 回调。

        is_inbox=True: bot-to-bot 派活，没有真用户在线答 ExitPlanMode/AskUserQuestion。
        走 fast-path 立即返回 sane default，避免 5 min × N control_request 累积
        触发 BotCore 1800s user lock timeout（Round 1 case-3 实测 28 min 死锁）。
        """
        async def on_input_needed(info: dict) -> Optional[str]:
            tool = info.get("tool", "")
            inp = info.get("input", {})
            # Inbox 来源：bot 间派活没有真人能答控制请求，立即 auto-approve
            if is_inbox:
                if tool == "ExitPlanMode":
                    return "approved"
                elif tool == "AskUserQuestion":
                    qs = inp.get("questions", []) or []
                    parts = []
                    for q in qs:
                        opts = q.get("options") or []
                        label = opts[0].get("label", "继续") if opts else "继续"
                        parts.append(label)
                    return "\n".join(parts) if parts else "继续"
                return "继续"
            # inbox 路径没有原始消息的 chat_type 信息，envelope 仅锁定 u+h+e。
            if tool == "ExitPlanMode":
                card = self._build_plan_approval_card(
                    inp.get("plan", ""),
                    expected_user_open_id=user_key,
                    expected_chat_id=chat_id,
                )
                self._last_interactive_card[user_key] = card
                await self._async_send_card(chat_id, card)
            elif tool == "AskUserQuestion":
                card = self._build_ask_question_card(
                    inp,
                    expected_user_open_id=user_key,
                    expected_chat_id=chat_id,
                )
                self._last_interactive_card[user_key] = card
                await self._async_send_card(chat_id, card)
            else:
                prompt_text = _format_interactive_prompt(info)
                await self._async_send_text(chat_id, prompt_text)
            future = asyncio.get_running_loop().create_future()
            self._pending_input[user_key] = future
            try:
                return await asyncio.wait_for(future, timeout=300)
            except asyncio.TimeoutError:
                await self._async_send_text(chat_id, "⏰ 等待回复超时（5 分钟），自动继续。")
                return "继续"
            except asyncio.CancelledError:
                return None
            finally:
                self._pending_input.pop(user_key, None)
                self._last_interactive_card.pop(user_key, None)
        return on_input_needed

    def _load_user_chats(self) -> dict[str, str]:
        """从磁盘加载 user_chats。"""
        if self._user_chats_file and self._user_chats_file.exists():
            try:
                data = json.loads(self._user_chats_file.read_text())
                log.info(f"Loaded {len(data)} user_chats from {self._user_chats_file}")
                return data
            except Exception as e:
                log.warning(f"Failed to load user_chats: {e}")
        return {}

    def _save_user_chats(self):
        """持久化 user_chats 到磁盘（原子写入）。"""
        if self._user_chats_file:
            try:
                tmp = self._user_chats_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._user_chats))
                tmp.replace(self._user_chats_file)
            except Exception as e:
                log.warning(f"Failed to save user_chats: {e}")

    def _load_voice_mode_users(self) -> set[str]:
        """开机恢复：从 Firestore 读回 voice mode 开启状态。

        镜像 discord on/off 的持久化模式（channels.feishu.voice_mode_users）。
        读失败只警告，返回空集合（等同关闭），不阻断启动。
        """
        try:
            from google.cloud import firestore
            from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE

            db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
            snap = db.collection("bots").document(self._bot_name).get()
            if snap.exists:
                users = (
                    (snap.to_dict() or {})
                    .get("channels", {})
                    .get("feishu", {})
                    .get("voice_mode_users", [])
                )
                if users:
                    log.info(
                        "voice_mode_users 恢复 %d 个 (bot=%s)",
                        len(users), self._bot_name,
                    )
                    return set(users)
        except Exception as e:
            log.warning("读取 voice_mode_users 失败 (non-fatal): %s", e)
        return set()

    def _persist_voice_mode_users(self) -> None:
        """把 voice mode 开关写回 Firestore，跨重启保持状态。

        每次开/关后调用。镜像 discord 的 _persist_sidecar_enabled。
        持久化失败只警告，不阻断对话。
        """
        try:
            from google.cloud import firestore
            from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE

            db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
            db.collection("bots").document(self._bot_name).update(
                {"channels.feishu.voice_mode_users": sorted(self._text_voice_mode_users)}
            )
            log.info(
                "voice_mode_users 持久化 %d 个 (bot=%s)",
                len(self._text_voice_mode_users), self._bot_name,
            )
        except Exception as e:
            log.warning("持久化 voice_mode_users 失败 (non-fatal): %s", e)

    def _build_ws_client(self):
        """构建 WebSocket 客户端和事件处理器。"""
        handler_builder = lark.EventDispatcherHandler.builder("", "")

        # 注册消息接收事件
        handler_builder.register_p2_im_message_receive_v1(self._on_message_event)

        # 注册卡片回调
        handler_builder.register_p2_card_action_trigger(self._on_card_action)

        # P3-2: reaction → 合成 inbound（用户给 bot 消息加 emoji 当作一次输入）
        handler_builder.register_p2_im_message_reaction_created_v1(
            self._on_reaction_event
        )

        # P3-5: bot menu（左下角"+"菜单按钮）→ 合成命令
        # 飞书 app 后台「机器人能力 → 自定义菜单」配置菜单项，event_key 决定动作
        try:
            handler_builder.register_p2_application_bot_menu_v6(
                self._on_bot_menu_clicked
            )
        except Exception as e:
            log.debug(f"bot_menu_v6 register failed (SDK 旧版本忽略): {e}")

        event_handler = handler_builder.build()

        self._ws_client = lark_ws.Client(
            app_id=self._app_id,
            app_secret=self._app_secret,
            event_handler=event_handler,
            domain=self._domain,
            log_level=lark.LogLevel.INFO,
        )

    # ── 消息发送 ──

    def _send_text(self, chat_id: str, text: str, id_type: str = "chat_id") -> Optional[str]:
        """同步发送文本消息，返回 message_id（失败返回 None）。"""
        body = CreateMessageRequestBody.builder() \
            .receive_id(chat_id) \
            .msg_type("text") \
            .content(json.dumps({"text": text})) \
            .build()
        req = CreateMessageRequest.builder() \
            .receive_id_type(id_type) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.create(req)
        if not resp.success():
            log.error(f"Send text failed: {resp.code} {resp.msg}")
            return None
        return resp.data.message_id if resp.data else None

    def _delete_message(self, message_id: str) -> bool:
        """同步撤回/删除消息。"""
        req = DeleteMessageRequest.builder().message_id(message_id).build()
        resp = self._client.im.v1.message.delete(req)
        if not resp.success():
            log.warning(f"Delete message failed: {resp.code} {resp.msg}")
            return False
        return True

    def _send_card(self, chat_id: str, card: dict, id_type: str = "chat_id") -> Optional[str]:
        """同步发送 Interactive Card，返回 message_id。"""
        body = CreateMessageRequestBody.builder() \
            .receive_id(chat_id) \
            .msg_type("interactive") \
            .content(json.dumps(card)) \
            .build()
        req = CreateMessageRequest.builder() \
            .receive_id_type(id_type) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.create(req)
        if not resp.success():
            log.error(f"Send card failed: {resp.code} {resp.msg}")
            return None
        return resp.data.message_id if resp.data else None

    # 飞书"被引用消息已撤回/不存在"错误码（OpenClaw 实测）：
    # - 230011: The message was withdrawn
    # - 231003: The message is not found
    _REPLY_FALLBACK_CODES = (230011, 231003)

    def _reply_text(
        self,
        message_id: str,
        text: str,
        fallback_chat_id: Optional[str] = None,
        fallback_id_type: str = "chat_id",
    ) -> bool:
        """同步回复指定消息。被引用消息撤回/删除时自动 fallback 到顶层 send。

        参数:
          message_id: 要 reply 的目标消息 ID
          text: 文本内容
          fallback_chat_id: 失败 fallback 用的目标 chat/user ID（None 不 fallback）
          fallback_id_type: chat_id 或 open_id（与 _send_text 一致）
        """
        body = ReplyMessageRequestBody.builder() \
            .msg_type("text") \
            .content(json.dumps({"text": text})) \
            .build()
        req = ReplyMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.reply(req)
        if resp.success():
            return True

        # reply 失败：被撤回/不存在 → 退回到顶层 send（保留 toast 友好度）
        if resp.code in self._REPLY_FALLBACK_CODES and fallback_chat_id:
            log.info(
                f"Reply target {message_id} unavailable (code={resp.code} {resp.msg}), "
                f"falling back to top-level send"
            )
            sent_id = self._send_text(fallback_chat_id, text, fallback_id_type)
            return sent_id is not None

        log.error(f"Reply failed: {resp.code} {resp.msg}")
        return False

    async def _async_send_text(self, chat_id: str, text: str):
        """异步发送文本消息（在 executor 中运行同步 API）。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._send_text, chat_id, text)

    async def _async_send_text_with_id(self, chat_id: str, text: str) -> Optional[str]:
        """异步发送文本消息，返回 message_id。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._send_text, chat_id, text)

    async def _async_delete_message(self, message_id: str):
        """异步删除消息。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._delete_message, message_id)

    def _update_card(self, message_id: str, card: dict) -> bool:
        """同步更新已发送的卡片消息内容（原地替换，使用 PatchMessage API）。"""
        body = PatchMessageRequestBody.builder() \
            .content(json.dumps(card)) \
            .build()
        req = PatchMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.patch(req)
        if not resp.success():
            log.warning(f"Update card failed: {resp.code} {resp.msg}")
            return False
        return True

    @staticmethod
    def build_mentioned_text(targets: list[dict], message: str) -> str:
        """构造文本消息的 @mention 前缀。

        targets: [{"open_id": "ou_xxx", "name": "Alice"}, ...]
        返回 "<at user_id=\"ou_xxx\">Alice</at> <at ...>Bob</at> message"

        镜像 OpenClaw extensions/feishu/src/mention.ts:buildMentionedMessage。
        飞书 text 消息内的 <at user_id="..."> 标签会被自动渲染为 mention。
        """
        if not targets:
            return message
        parts = [
            f'<at user_id="{t["open_id"]}">{t.get("name", "")}</at>'
            for t in targets if t.get("open_id")
        ]
        if not parts:
            return message
        return " ".join(parts) + " " + message

    @staticmethod
    def build_mentioned_card_text(targets: list[dict], message: str) -> str:
        """构造 lark_md 卡片正文的 @mention 前缀。

        卡片格式与 text 不同：<at id=OPEN_ID></at>（不带 user_id 属性，name 内嵌）。
        镜像 OpenClaw extensions/feishu/src/mention.ts:buildMentionedCardContent。
        """
        if not targets:
            return message
        parts = [
            f'<at id={t["open_id"]}></at>'
            for t in targets if t.get("open_id")
        ]
        if not parts:
            return message
        return " ".join(parts) + " " + message

    def _edit_text(self, message_id: str, text: str) -> bool:
        """同步原地编辑一条 text 消息（用 PatchMessage API）。

        典型场景：进度条原地刷新（"已读 3 文件 → 已读 12 文件"），不刷屏。
        镜像 OpenClaw extensions/feishu/src/send.ts:editMessageFeishu。

        飞书侧约束：被 patch 的消息 msg_type 必须与 content 格式匹配。
        本方法只用于编辑 text 类型消息，content 格式 {"text": "..."}。
        编辑卡片用 _update_card。
        """
        body = PatchMessageRequestBody.builder() \
            .content(json.dumps({"text": text})) \
            .build()
        req = PatchMessageRequest.builder() \
            .message_id(message_id) \
            .request_body(body) \
            .build()
        resp = self._client.im.v1.message.patch(req)
        if not resp.success():
            log.warning(f"Edit text failed: {resp.code} {resp.msg}")
            return False
        return True

    async def _async_edit_text(self, message_id: str, text: str) -> bool:
        """异步原地编辑 text 消息。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._edit_text, message_id, text)

    def _add_reaction(self, message_id: str, emoji_type: str) -> Optional[str]:
        """同步给消息加 emoji 反应，返回 reaction_id 用于后续删除。

        emoji_type 是飞书 enum 字符串（SMILE / THUMBSUP / HEART / OK / DONE 等）。
        见 https://open.feishu.cn/document/server-docs/im-v1/message-reaction/emojis-introduce
        """
        try:
            req = CreateMessageReactionRequest.builder().message_id(message_id).request_body(
                CreateMessageReactionRequestBody.builder().reaction_type(
                    Emoji.builder().emoji_type(emoji_type).build()
                ).build()
            ).build()
            resp = self._client.im.v1.message_reaction.create(req)
            if not resp.success():
                log.warning(f"Add reaction failed: {resp.code} {resp.msg}")
                return None
            return resp.data.reaction_id if resp.data else None
        except Exception as e:
            log.warning(f"Add reaction exception: {e}")
            return None

    def _remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        """同步删除一个 emoji 反应。"""
        try:
            req = DeleteMessageReactionRequest.builder() \
                .message_id(message_id).reaction_id(reaction_id).build()
            resp = self._client.im.v1.message_reaction.delete(req)
            if not resp.success():
                log.warning(f"Remove reaction failed: {resp.code} {resp.msg}")
                return False
            return True
        except Exception as e:
            log.warning(f"Remove reaction exception: {e}")
            return False

    async def _async_add_reaction(self, message_id: str, emoji_type: str) -> Optional[str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._add_reaction, message_id, emoji_type,
        )

    async def react_to_user(self, msg: UnifiedMessage, emoji: str) -> bool:
        """bot 这一轮写了 `<react emoji="…"/>`（App 表情回应第二期）：给触发这一轮的飞书原消息加表情。

        只认真消息（`om_…`）—— App 注入 / inbox / 表情回应合成的那条在飞书里不存在。表情换成飞书 emoji_type
        （`core/reactions.FEISHU_TYPE`，都在官方表情列表里），没有对应的不加。bot 自己加的 reaction 回调里按
        operator_type=app 丢掉，不会自己触发自己。"""
        from ..core.reactions import FEISHU_TYPE
        mid = str(msg.metadata.get("message_id") or "")
        etype = FEISHU_TYPE.get(emoji)
        # 飞书 reaction 合成的那条 id 是 `om_…:reaction:…`（`_handle_reaction_async`），也是 om_ 开头，要排除
        if not re.fullmatch(r"om_[0-9A-Za-z_-]+", mid) or not etype:
            return False
        rid = await self._async_add_reaction(mid, etype)
        log.info("<react> %s(%s) → 飞书 %s: %s", emoji, etype, mid, "ok" if rid else "失败")
        return bool(rid)

    async def _async_remove_reaction(self, message_id: str, reaction_id: str) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._remove_reaction, message_id, reaction_id,
        )

    async def _async_send_card(self, chat_id: str, card: dict):
        """异步发送卡片消息。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._send_card, chat_id, card)

    async def _async_send_card_with_id(self, chat_id: str, card: dict, id_type: str = "") -> Optional[str]:
        """异步发送卡片，返回 message_id。id_type 自动推断: ou_ → open_id, oc_ → chat_id。"""
        if not id_type:
            id_type = "open_id" if chat_id.startswith("ou_") else "chat_id"
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._send_card, chat_id, card, id_type)

    async def _async_update_card(self, message_id: str, card: dict) -> bool:
        """异步更新卡片消息。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._update_card, message_id, card)

    async def _finalize_progress_card(self, card_id: str, log_context: str = "") -> None:
        """安全终结进度卡片：先删除（带 timeout），失败则 patch 成 ✅ 完成态卡片。

        Why: fallback 路径里 _async_delete_message 之前是 silent except，飞书 API
        偶发失败会让卡片冻结在最后一帧 timer（用户看到的"357s 卡死"）。这里两段
        兜底：删失败就改成短的 "✅ 完成" 卡，至少让 UI 终结，不再误导用户。
        """
        if not card_id:
            return
        try:
            await asyncio.wait_for(
                self._async_delete_message(card_id), timeout=10,
            )
            return
        except Exception as e:
            log.warning(
                f"Progress card delete failed "
                f"(card_id={card_id}, ctx={log_context}): {type(e).__name__}: {e}"
            )
        try:
            done_card = self._build_progress_card(
                current_action="✅ 已完成", history=[], elapsed=0,
                header_text="✅ 完成", usage={},
            )
            await asyncio.wait_for(
                self._async_update_card(card_id, done_card), timeout=5,
            )
        except Exception as e:
            log.warning(
                f"Progress card terminal-patch fallback also failed "
                f"(card_id={card_id}, ctx={log_context}): {type(e).__name__}: {e}"
            )

    async def _fetch_quoted_message_text(self, message_id: str) -> str:
        """拉被引用消息的文本内容. 用于把 chris 引用的上下文一并传给 Worker.

        飞书 message event 带 `parent_id` 字段标记引用源消息, 但 SDK 不自动 fetch
        被引消息内容. 没这个 helper 时 Worker 只看到当前 user message, 不知道
        chris 在引用什么 → 答非所问 ("ACP initialize failed 怎么来的?" 但 worker
        看不到引用的报错文本, 自信地胡编 — 2026-05-24 实测).

        支持类型:
          - text: 拿 content.text
          - post (富文本): flatten 所有 text element
          - interactive (bot 卡片): 拿 header.title 或 elements 的 text

        失败 (消息被撤回 / API 错 / 不支持类型) 返回空 string, 调用方 fallback 到
        只发当前 text. 永不抛异常阻塞消息处理.
        """
        if not message_id:
            return ""
        try:
            from lark_oapi.api.im.v1 import GetMessageRequest
            req = GetMessageRequest.builder().message_id(message_id).build()
            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message.get, req
            )
            if not resp.success() or not resp.data or not resp.data.items:
                return ""
            item = resp.data.items[0]
            mtype = item.msg_type or ""
            body_content = ""
            if item.body and item.body.content:
                body_content = item.body.content
            if not body_content:
                return ""
            data = json.loads(body_content)
            if mtype == "text":
                return (data.get("text") or "").strip()
            elif mtype == "post":
                # post 富文本: flatten 所有 paragraph 的 text element
                # locale 包装: {"zh_cn": {"title": ..., "content": [[{...},{...}], ...]}}
                # 或者直接 {"title":..., "content": [...]}
                body = None
                for locale in ("zh_cn", "en_us", "ja_jp"):
                    if locale in data:
                        body = data[locale]
                        break
                if body is None:
                    body = data
                title = body.get("title", "") or ""
                parts = [title] if title else []
                for paragraph in body.get("content", []) or []:
                    if not isinstance(paragraph, list):
                        continue
                    para_text = []
                    for elem in paragraph:
                        if isinstance(elem, dict) and elem.get("tag") == "text":
                            para_text.append(elem.get("text", "") or "")
                    if para_text:
                        parts.append("".join(para_text))
                return "\n".join(parts).strip()
            elif mtype == "interactive":
                # bot 发的卡片 — 提取 header.title 作为概要
                header = data.get("header") or {}
                title = (header.get("title") or {}).get("content", "") or ""
                # 也试 elements 第一段 plain_text
                elements = data.get("elements") or data.get("body", {}).get("elements", []) or []
                extra = []
                for el in elements[:3]:  # 只取前 3 段避免过长
                    if isinstance(el, dict):
                        if el.get("tag") == "div":
                            txt = (el.get("text") or {}).get("content", "")
                            if txt:
                                extra.append(txt)
                summary = title
                if extra:
                    summary = (title + "\n" + "\n".join(extra)).strip() if title else "\n".join(extra)
                return summary[:500]  # 卡片可能很长, 截断
            elif mtype in ("image", "file", "audio", "media"):
                return f"[引用了一个 {mtype} 消息]"
            else:
                return f"[引用了 {mtype} 类型消息, 无法提取文本]"
        except Exception as e:
            log.warning(f"_fetch_quoted_message_text({message_id}) failed: {e}")
            return ""

    async def _async_reply_text(self, message_id: str, text: str):
        """异步回复消息。"""
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._reply_text, message_id, text)

    _MD_PATTERN = re.compile(r'\*\*|`[^`]|~~|\[.+?\]\(.+?\)')
    # 与 OpenClaw shouldUseCard 完全对齐：fenced 代码块 OR markdown 表格（含分隔行）
    _CARD_REQUIRED_PATTERN = re.compile(
        r'```[\s\S]*?```|\|.+\|[\r\n]+\|[-:| ]+\|'
    )

    @staticmethod
    def _has_markdown(text: str) -> bool:
        """检测文本是否包含 markdown 格式（粗体/inline code/删除线/链接）。"""
        return bool(FeishuChannel._MD_PATTERN.search(text))

    @staticmethod
    def _should_use_card(text: str) -> bool:
        """更严格的 card 需求检测：fenced 代码块或 markdown 表格必须走 card，
        否则纯文本发送会出现"一行乱码"（表格列对不齐、代码缩进丢失）。

        镜像 OpenClaw extensions/feishu/src/outbound.ts:shouldUseCard。
        """
        return bool(FeishuChannel._CARD_REQUIRED_PATTERN.search(text))

    @staticmethod
    def _md_table_to_column_sets(table_lines: list[str]) -> list[dict]:
        """将 markdown 表格转换为 column_set 元素列表（真正的表格效果）。"""
        # 解析表头
        headers = [h.strip() for h in table_lines[0].strip('|').split('|')]
        headers = [h for h in headers if h]  # 去掉空字符串
        # 跳过分隔行（|---|---|）
        data_start = 1
        if len(table_lines) > 1 and re.match(r'^[\s|:\-]+$', table_lines[1]):
            data_start = 2
        rows = []
        for line in table_lines[data_start:]:
            cells = [c.strip() for c in line.strip('|').split('|')]
            cells = [c for c in cells if c or cells.index(c) > 0]  # 保留非空
            # 去掉首尾空字符串（split('|') 产生的）
            if cells and cells[0] == '':
                cells = cells[1:]
            if cells and cells[-1] == '':
                cells = cells[:-1]
            rows.append(cells)

        num_cols = len(headers)
        elements = []

        def _make_row(cells: list[str], bold: bool = False, bg: str = 'default') -> dict:
            columns = []
            for ci in range(num_cols):
                cell_text = cells[ci] if ci < len(cells) else ''
                # column_set 内的 lark_md 不支持行内代码，去掉反引号
                cell_text = cell_text.replace('`', '')
                if bold:
                    cell_text = f'**{cell_text}**'
                columns.append({
                    'tag': 'column',
                    'width': 'weighted',
                    'weight': 1,
                    'vertical_align': 'center',
                    'elements': [{
                        'tag': 'div',
                        'text': {'tag': 'lark_md', 'content': cell_text}
                    }]
                })
            return {
                'tag': 'column_set',
                'flex_mode': 'none',
                'background_style': bg,
                'columns': columns,
            }

        # 表头行
        elements.append(_make_row(headers, bold=True, bg='grey'))
        # 数据行（灰白交替）
        for ri, row in enumerate(rows):
            bg = 'default' if ri % 2 == 0 else 'grey'
            elements.append(_make_row(row, bold=False, bg=bg))

        return elements

    @staticmethod
    def _flush_text_buffer(buf: list[str], elements: list[dict]):
        """将累积的文本行 flush 为 div + lark_md 元素。"""
        text = '\n'.join(buf).strip()
        if not text:
            return
        while text:
            if len(text) <= 4500:
                elements.append({
                    'tag': 'div',
                    'text': {'tag': 'lark_md', 'content': text}
                })
                break
            split_at = text.rfind('\n', 0, 4500)
            if split_at == -1:
                split_at = 4500
            elements.append({
                'tag': 'div',
                'text': {'tag': 'lark_md', 'content': text[:split_at]}
            })
            text = text[split_at:].lstrip('\n')

    @staticmethod
    def _build_reply_card(text: str) -> dict:
        """构建富文本回复卡片。表格→column_set，分隔线→hr，标题→header。"""
        lines = text.split('\n')

        # 提取第一个 # 标题作为卡片 header
        header_title = None
        content_lines = []
        for line in lines:
            if header_title is None:
                m = re.match(r'^#{1,2}\s+(.+)$', line)
                if m:
                    header_title = m.group(1).strip()
                    continue
            content_lines.append(line)

        # 逐行解析，直接生成元素列表
        elements = []
        text_buf = []  # 累积普通文本行
        i = 0
        while i < len(content_lines):
            line = content_lines[i]

            # 分隔线 --- 或 ────── → flush + hr
            if re.match(r'^[─━\-]{3,}$', line.strip()):
                FeishuChannel._flush_text_buffer(text_buf, elements)
                text_buf = []
                elements.append({'tag': 'hr'})
                i += 1
                continue

            # ## Header → **Header**
            m = re.match(r'^#{1,6}\s+(.+)$', line)
            if m:
                text_buf.append(f'**{m.group(1)}**')
                i += 1
                continue

            # markdown 表格 → flush text，然后生成 column_set
            if re.match(r'^\s*\|.+\|', line):
                FeishuChannel._flush_text_buffer(text_buf, elements)
                text_buf = []
                table_lines = []
                while i < len(content_lines) and re.match(r'^\s*\|.+\|', content_lines[i]):
                    table_lines.append(content_lines[i])
                    i += 1
                elements.extend(FeishuChannel._md_table_to_column_sets(table_lines))
                continue

            # 代码块 ```...``` → 单独用 markdown 组件渲染
            # 飞书 lark_md(div.text)不支持 fenced code block, 会把 ``` 围栏和内容
            # 原样当普通文字吐出来; 而 markdown 组件(tag: markdown)支持代码块(7.6+)。
            # 所以这里先 flush 前面的普通文本(继续走 lark_md), 代码块自己走 markdown。
            # 官方语法对照见 docs: lark_md ⊂ markdown 组件。
            if line.strip().startswith('```'):
                FeishuChannel._flush_text_buffer(text_buf, elements)
                text_buf = []
                code_lines = [line]
                i += 1
                while i < len(content_lines):
                    code_lines.append(content_lines[i])
                    if content_lines[i].strip().startswith('```'):
                        i += 1
                        break
                    i += 1
                else:
                    # 未闭合围栏: 补一个, 避免 markdown 组件解析异常
                    code_lines.append('```')
                elements.append({
                    'tag': 'markdown',
                    'content': '\n'.join(code_lines),
                })
                continue

            # > 引用 → 💬 粗体
            m2 = re.match(r'^>\s*(.+)$', line)
            if m2:
                text_buf.append(f'**💬 {m2.group(1)}**')
                i += 1
                continue

            text_buf.append(line)
            i += 1

        # flush 剩余文本
        FeishuChannel._flush_text_buffer(text_buf, elements)

        card = {
            'config': {'wide_screen_mode': True},
            'elements': elements,
        }
        if header_title:
            card['header'] = {
                'title': {'tag': 'plain_text', 'content': header_title},
                'template': 'indigo',
            }
        return card

    async def _send_long(self, chat_id: str, content: str):
        """发送长消息。含 markdown 时自动用富文本卡片，否则纯文本。"""
        content = content.strip()
        if not content:
            return

        # markdown 内容用卡片发送，失败则 fallback 到纯文本
        # 用 _has_markdown OR _should_use_card：前者捕粗体/inline/链接，后者捕表格/代码块
        if self._has_markdown(content) or self._should_use_card(content):
            card = self._build_reply_card(content)
            card_json = json.dumps(card)
            if len(card_json) > 28000:
                # 卡片 JSON 超 28KB，飞书 API 大概率拒绝，直接走纯文本
                log.warning(f"Card JSON too large ({len(card_json)} bytes), fallback to plain text")
            else:
                msg_id = await self._async_send_card_with_id(chat_id, card)
                if msg_id:
                    return
                log.warning("Card send failed, fallback to plain text")
            # fallback: 去掉 markdown 格式标记后按纯文本分割发送（继续走下面的纯文本逻辑）

        # 纯文本：边界感知切分（优先换行 → 空格 → 硬切，与 OpenClaw 对齐）
        chunks = chunk_text_for_outbound(content, FEISHU_TEXT_CHUNK_LIMIT)
        for i, chunk in enumerate(chunks):
            await self._async_send_text(chat_id, chunk)
            if i < len(chunks) - 1:
                await asyncio.sleep(0.3)

    # ── 消息接收事件处理 ──

    # P3-2: 我们自己用 DONE 做完成 ack，听到这个 emoji 必须忽略，
    # 否则 bot 给自己加 reaction → 触发 reaction event → bot 觉得有人 react →
    # 又 ack 一次 → 死循环。
    _OWN_ACK_EMOJI_TYPES = {"DONE"}

    # 用户 → bot 的语义映射（reaction 当作"快捷指令"）在 `core/reactions.py`，跟 App 的 `cc.react` 共用一张语义表
    # （2026-12-16 App 表情回应第二期）。未列出的 emoji 转一句通用的「用户加了 emoji Y」，由 LLM 自行判断。
    # 必须明确告诉模型这是用户表态信号，不是 yes/no 问题 —— 早期写「请理解为：批准」让 R1 这类模型回了 NO。
    # 原来表里的 X / QUESTION / AGREE / NO_GOOD 不在飞书官方表情列表里（永远等不到），已换成表里的代号。

    def _on_reaction_event(self, data: P2ImMessageReactionCreatedV1) -> None:
        """SDK 线程入口：reaction 事件 → 合成消息事件 → 进 BotCore。

        镜像 OpenClaw extensions/feishu/src/monitor.account.ts:resolveReactionSyntheticEvent。
        过滤逻辑保留与 OpenClaw 一致：app/operator_type=app/自反应/ack emoji 一律忽略。
        """
        if self._loop is None:
            log.warning("reaction event but loop not ready, dropping")
            return
        try:
            evt = data.event
            if not evt:
                return
            emoji_type = evt.reaction_type.emoji_type if evt.reaction_type else None
            message_id = evt.message_id
            user_open_id = evt.user_id.open_id if evt.user_id else None
            operator_type = evt.operator_type
            app_id = evt.app_id
        except Exception as e:
            log.warning(f"reaction event parse failed: {e}")
            return

        log.info(
            f"REACTION raw: user={user_open_id} emoji={emoji_type} "
            f"target_msg={message_id} op_type={operator_type} app_id={app_id}"
        )

        if not emoji_type or not message_id or not user_open_id:
            log.debug(f"reaction event missing required fields, ignored")
            return

        # 自反应：bot 自己加的 EYES/DONE 也会触发此回调，必须丢弃
        if operator_type == "app":
            log.debug(f"REACTION ignored: operator_type=app")
            return
        if user_open_id == self._bot_open_id:
            log.debug(f"REACTION ignored: from self (bot_open_id)")
            return
        if app_id and self._app_id and app_id == self._app_id:
            log.debug(f"REACTION ignored: from self (app_id match)")
            return
        if emoji_type in self._OWN_ACK_EMOJI_TYPES:
            log.debug(f"REACTION ignored: own ack emoji {emoji_type}")
            return

        log.info(
            f"REACTION dispatch: user={user_open_id} emoji={emoji_type} target_msg={message_id}"
        )
        asyncio.run_coroutine_threadsafe(
            self._handle_reaction_async(message_id, emoji_type, user_open_id),
            self._loop,
        )

    async def _resolve_chat_type(self, chat_id: str) -> str:
        """查 chat_mode 区分 p2p vs group（飞书两者 chat_id 都是 oc_ 前缀）。

        缓存在 self._chat_type_cache（永久 — chat_mode 不会变）。
        失败时返回 "p2p"（保守默认，让消息能通过 group @bot 过滤）。
        """
        if not chat_id:
            return "p2p"
        if not hasattr(self, "_chat_type_cache"):
            self._chat_type_cache = {}
        if chat_id in self._chat_type_cache:
            return self._chat_type_cache[chat_id]
        try:
            from lark_oapi.api.im.v1 import GetChatRequest
            req = GetChatRequest.builder().chat_id(chat_id).build()
            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.chat.get, req
            )
            if resp.success() and resp.data and resp.data.chat_mode:
                chat_type = "group" if resp.data.chat_mode == "group" else "p2p"
            else:
                chat_type = "p2p"
        except Exception as e:
            log.debug(f"chat.get failed for {chat_id}: {e}, defaulting to p2p")
            chat_type = "p2p"
        self._chat_type_cache[chat_id] = chat_type
        return chat_type

    async def _handle_reaction_async(
        self, message_id: str, emoji_type: str, user_open_id: str
    ) -> None:
        """异步：reaction → lookup 原消息拿 chat_id → 合成 P2ImMessageReceiveV1 → 路由。

        约束（与 OpenClaw 对齐）：只对 bot 自己发出的消息上的 reaction 响应，避免
        群聊里别人互相 reaction 触发 bot。
        """
        # 鉴权：reactor 必须在白名单
        if self._allowed_open_ids and user_open_id not in self._allowed_open_ids:
            log.info(f"reaction from unauthorized {user_open_id}, ignored")
            return

        # 查原消息（取 chat_id + 验证是否 bot 自己的消息）
        try:
            from lark_oapi.api.im.v1 import GetMessageRequest
            req = GetMessageRequest.builder().message_id(message_id).build()
            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message.get, req
            )
            if not resp.success() or not resp.data or not resp.data.items:
                log.info(f"reaction target {message_id} not found, ignored")
                return
            original = resp.data.items[0]
            target_chat_id = original.chat_id
            target_sender_id = (
                original.sender.id if original.sender else None
            )
            target_sender_type = (
                original.sender.sender_type if original.sender else None
            )
            # SDK 的 Message 不返回 chat_type，飞书 p2p/group 的 chat_id 都是 oc_ 前缀，
            # 必须调 chat.get 查 chat_mode 才能区分（缓存避免每次 reaction 都打 API）
            target_chat_type = await self._resolve_chat_type(target_chat_id)
        except Exception as e:
            log.warning(f"reaction lookup failed for {message_id}: {e}")
            return

        # 安全边界：只对 bot 发出的消息响应（避免群里别人间互相 reaction 触发 bot）
        is_bot_msg = (
            target_sender_type == "app"
            or target_sender_id == self._bot_open_id
        )
        if not is_bot_msg:
            log.info(
                f"reaction on non-bot message {message_id} (sender={target_sender_id}), ignored"
            )
            return

        if not target_chat_id:
            log.info(f"reaction target {message_id} missing chat_id, ignored")
            return

        # 语义映射：未识别的 emoji 用通用模板
        from ..core.reactions import feishu_notice
        synthetic_text = feishu_notice(emoji_type)

        # 构造伪 P2ImMessageReceiveV1，最小字段，复用 _handle_message_async
        synthetic_id = f"{message_id}:reaction:{emoji_type}:{int(asyncio.get_running_loop().time()*1000)}"
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": user_open_id},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "root_id": message_id,
                    "parent_id": message_id,
                    "create_time": "0",
                    "chat_id": target_chat_id,
                    "chat_type": target_chat_type or "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": synthetic_text}),
                    "mentions": [],
                },
            },
        }
        # 用 SDK 的反序列化器将 dict → P2ImMessageReceiveV1
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
        except Exception as e:
            log.warning(f"reaction synthetic event construct failed: {e}")
            return

        await self._handle_message_async(synthetic_event)

    async def inject_synthetic_text(self, open_id: str, chat_id: str, text: str,
                                    source: str = "zello-stt", voice: bool = False, app_line: str = ""):
        """外部注入一条文字消息到消息处理流程，当作 open_id 在 chat_id 里发的一条私聊。

        通用接口，调用方有 Zello PTT（`zello_voice_sidecar`）、CloseCrab App 的文字消息
        （`livekit_out`，LiveKit `lk.chat`）和 App 的按住说话（`livekit_out`，`cc.voice`）。
        `source` 只用来拼合成消息 id 和打日志，方便在日志里分清是谁注入的；
        默认值保持 Zello 原来的 `zello-stt-<毫秒>`。

        `voice=True`：这条是用嘴说的（已经过 STT），`text` 自带完整的头
        （`[channel: voice]` 开头）。处理时强制走语音模式 —— 不再套一层
        `[channel: ...]` 头、整段回复送 TTS —— 跟主人有没有开文字语音模式无关。

        `app_line`：这条在 App 上那一行的段 id（App 表情回应第二期）。带进这一轮的 `metadata["app_line"]`，
        bot 回点表情（`<react/>`）时 LiveKit 通道按它挂到 App 那一行上。
        """
        import time as _t
        _t0 = _t.monotonic()
        from ..voice.app_chat_shadow import new_line_body
        synthetic_id = f"{source}-{new_line_body()}"   # 同一毫秒两条不串（S1）
        if voice:
            self._voice_injected_ids.add(synthetic_id)
        if app_line:
            if not hasattr(self, "_injected_app_lines"):
                self._injected_app_lines = {}
            self._injected_app_lines[synthetic_id] = app_line
        if str(source or "").startswith("closecrab-app") or app_line:
            if not hasattr(self, "_app_synth_sources"):
                self._app_synth_sources = {}
            if len(self._app_synth_sources) > 200:
                for _k in list(self._app_synth_sources)[: len(self._app_synth_sources) - 100]:
                    self._app_synth_sources.pop(_k, None)
            self._app_synth_sources[synthetic_id] = str(source or "closecrab-app")
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": open_id},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "chat_id": chat_id,
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": text}),
                    "mentions": [],
                },
            },
        }
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
        except Exception as e:
            log.warning(f"inject_synthetic_text construct failed: {e}")
            return
        log.info("[%s inject] event 构造: %.0fms, 进入 _handle_message_async",
                 source, (_t.monotonic() - _t0) * 1000)
        await self._handle_message_async(synthetic_event)
        log.info("[%s inject] _handle_message_async 完成: %.0fms", source,
                 (_t.monotonic() - _t0) * 1000)

    # ── 会话挂多个通道：App（LiveKit 通道）进来的消息在飞书这边怎么显示、怎么跑 ──
    #
    # 2026-12-09 App 解耦（设计文档第 2 步）。原来是 livekit_out 经 main.py 那座桥直接拿到
    # 飞书频道对象，自己回显、自己注入。现在 LiveKit 通道只交给 BotCore，BotCore 再调下面
    # 这几个能力。**用户看到的一切跟原来逐字一样**：回显那行、进度卡、回复卡、念。

    def _owner_chat(self, user_key: str) -> str:
        """主人跟 bot 的私聊 chat_id；还没私聊过返回 ""。每次现取。"""
        return (self._user_chats or {}).get(user_key, "") if user_key else ""

    def session_owner(self) -> str:
        """主人：allowed_open_ids 第一个，没有就退回最近活跃的那位（跟语音大脑桥同一个认法）。"""
        open_id = next(iter(self._allowed_open_ids or ()), "")
        if not open_id and self._user_chats:
            open_id = list(self._user_chats.keys())[-1]
        return open_id

    async def show_user_message(self, user_key: str, msg: UnifiedMessage) -> None:
        """在主人私聊里回显一行「你在 App 里说了什么」。

        Chris 2026-10-06：点 app / 通知上的快捷回复，bot 收到也处理了，但飞书里只看得见 bot 的回复，
        看不见自己回了啥 —— 合成消息不会出现在聊天记录里（它不是真的从飞书发出来的）。
        语音那条跟飞书语音消息那行「🎤 语音识别: …」同一个用意：看得见识别得对不对。
        回显只走文字（send_message → _send_long），不进语音。失败由 BotCore 记一笔、不挡处理。
        """
        chat_id = self._owner_chat(user_key)
        if not chat_id:
            return
        text = msg.metadata.get("display_text", "")
        if msg.metadata.get("source") == "inbox":
            # BotCore.broadcast_external 扇过来的（别的通道收到的 inbox）—— 跟这边 inbox 那行一个写法
            line = f"📨 {msg.metadata.get('sender') or 'inbox'}: {text}"
        elif msg.metadata.get("voice"):
            line = f"📱🎤 CloseCrab 语音：{text}"
        else:
            line = f"📱 CloseCrab：{text}"
        # App「引用」（2026-12-15）：飞书挂不了原生引用（这条不是飞书消息），下一行用文字写引了谁的什么
        if msg.metadata.get("quote"):
            from ..voice.app_quote import echo_line
            echo = echo_line(msg.metadata["quote"])
            if echo:
                line = f"{line}\n{echo}"
        await self.send_message(chat_id, line)

    async def show_notice(self, user_key: str, text: str) -> None:
        chat_id = self._owner_chat(user_key)
        if chat_id:
            await self.send_message(chat_id, text)

    async def on_bot_speech(self, user_key: str, text: str, *, fid: str = "",
                            heard_live: bool = False, msg: Optional[UnifiedMessage] = None) -> None:
        """BotCore 念了一段（2026-12-09 第 3 步：说话挪到 BotCore，飞书只管显示）。

        原来 `_send_voice_summary` 里「念」之后的那半段，一个字没改：
          - 正式回复（fid 非空）：**有人真在听**才发暂停/继续/重播控制卡片（控制的是服务器侧
            那个统一播放器，Discord 和 LiveKit 的听众都归它管），再推一份给 LiveKit broadcast page；
          - 中间播报（fid 空）：只推 broadcast page（不等）。
        发到哪个聊天：这一轮消息自己的 chat（群里派活就回群里），没有就主人的私聊。
        """
        if not fid:
            # 路径 B: LiveKit broadcast（AgentSession 自己那条 FIFO 队列）
            if self._voice_io is not None and self._voice_io.has_active_session(user_key):
                asyncio.create_task(self._voice_io.say_to_user(user_key, text))
            return
        chat_id = ""
        if msg is not None and msg.channel_type == "feishu":
            chat_id = msg.metadata.get("chat_id", "") or ""
        chat_id = chat_id or self._owner_chat(user_key)
        if not chat_id:
            return
        # 反查 open_id (供控制卡片签名 + LiveKit 推送复用)
        open_id = next(
            (oid for oid, cid in self._user_chats.items() if cid == chat_id), None
        )
        if heard_live and fid not in self._voice_cards:
            try:
                card = self._build_voice_control_card(open_id, chat_id, fid=fid)
                card_id = await self._async_send_card_with_id(chat_id, card)
                if card_id:
                    self._voice_cards[fid] = card_id
                    asyncio.create_task(
                        self._voice_progress_updater(fid, card_id, open_id, chat_id)
                    )
            except Exception:
                log.exception("发送语音控制卡片失败")

        # ── LiveKit broadcast (浏览器收音机, 开着 /broadcast page 才推) ──
        # 串行: 把最终回复推到 broadcast 并等播完 (drain opener + tool hints + 这条)。
        # AgentSession 是 FIFO 队列, await 最后一句的 wait_for_playout 就意味着前面
        # 排队的 hint 都已播完。没开 broadcast 时 say_to_user 立刻 return False。
        if self._voice_io is not None and text and text.strip():
            if open_id and self._voice_io.has_active_session(open_id):
                # ⚠️ **播之前先举旗。** 这条路（AgentSession.say）跟统一播放器
                #    是两条互不知情的队列，而中间播报的闸门原来只看播放器那条 ——
                #    于是「最终回复正在这儿播」对闸门是不可见的，
                #    步骤提示照样挤进来。2026-09-22 的真因就是这个。
                #
                # ⚠️ `try/finally` 不能省：漏掉落旗会把中间播报**永久静音**，
                #    而那是个没有任何报错的静默故障。
                try:
                    from ..voice.discord_voice_sidecar import set_broadcast_reply
                    set_broadcast_reply(True)
                except Exception:
                    set_broadcast_reply = None  # type: ignore[assignment]
                try:
                    await self._voice_io.say_to_user(open_id, text, wait_for_playout=True)
                finally:
                    if set_broadcast_reply is not None:
                        set_broadcast_reply(False)

    async def host_turn(self, msg: UnifiedMessage) -> bool:
        """把 App 进来的这条当成主人在私聊里发的一条，走飞书自己的整条处理路径。

        内容（`msg.content`）是 LiveKit 通道拼好的、带 `[channel: …]` 头的那几行，原样注入 ——
        跟原来 `livekit_out` 调 `inject_synthetic_text` 一字不差。主人还没跟 bot 私聊过
        （没有 chat_id）就接不了，返回 False，由 BotCore 自己跑、回复回到 App。
        """
        chat_id = self._owner_chat(msg.user_id)
        if not chat_id:
            return False
        await self.inject_synthetic_text(
            msg.user_id, chat_id, msg.content,
            source=msg.metadata.get("source", "closecrab-app"),
            voice=bool(msg.metadata.get("voice")),
            app_line=str(msg.metadata.get("app_line") or ""),
        )
        return True

    def _on_bot_menu_clicked(self, data) -> None:
        """P3-5: bot 自定义菜单点击事件回调（SDK 线程）。

        飞书 app 后台「机器人能力 → 自定义菜单」配置 event_key。
        约定：event_key 为 _TEXT_COMMANDS 里的命令名（带 / 或不带均可），
        如 `/restart` `restart` `voice`。未知 key 当普通文本输入处理。

        飞书 menu 事件不带 chat_id，需要从 _user_chats 反查用户最近活跃 chat。
        """
        if self._loop is None:
            log.warning("bot menu event but loop not ready, dropping")
            return
        try:
            evt = data.event
            if not evt:
                return
            operator = evt.operator
            user_open_id = ""
            if operator:
                op_id = getattr(operator, "operator_id", None) or getattr(operator, "id", None)
                if op_id:
                    user_open_id = getattr(op_id, "open_id", "") or ""
                if not user_open_id:
                    user_open_id = getattr(operator, "open_id", "") or ""
            event_key = (evt.event_key or "").strip()
            log.info(f"BOT_MENU click: user={user_open_id} key={event_key!r}")
            if not user_open_id or not event_key:
                log.debug("bot menu event missing operator open_id or event_key, ignored")
                return
            asyncio.run_coroutine_threadsafe(
                self._handle_bot_menu_async(user_open_id, event_key),
                self._loop,
            )
        except Exception as e:
            log.error(f"_on_bot_menu_clicked failed: {e}", exc_info=True)

    async def _handle_bot_menu_async(self, user_open_id: str, event_key: str) -> None:
        """处理 bot menu 点击：鉴权 → 找 chat → 转为文本命令或合成消息。"""
        # 鉴权
        if self._allowed_open_ids and user_open_id not in self._allowed_open_ids:
            log.warning(f"BOT_MENU unauthorized: {user_open_id}")
            return

        # 找用户最近活跃 chat
        chat_id = self._user_chats.get(user_open_id)
        if not chat_id:
            log.warning(
                f"BOT_MENU dropped: no known chat for user {user_open_id} "
                f"(用户从未跟 bot 私聊过)"
            )
            return

        # 命令规范化：event_key=restart / Restart / /restart → /restart
        normalized = event_key.lower().strip()
        if not normalized.startswith("/"):
            normalized = "/" + normalized

        if normalized in _TEXT_COMMANDS:
            log.info(f"BOT_MENU dispatch as text command: {normalized}")
            # _handle_text_command 需要 message_id 用于 reply；这里没有原消息，传空
            await self._handle_text_command(normalized, user_open_id, chat_id, "")
            return

        # 未知 event_key → 当作普通文本消息合成 inbound 走正常流程
        log.info(f"BOT_MENU unknown event_key {event_key!r}, treating as text input")
        synthetic_id = f"botmenu:{event_key}:{int(asyncio.get_running_loop().time()*1000)}"
        # chat_type 用 chat.get 查（与 reaction 一致）
        chat_type = await self._resolve_chat_type(chat_id)
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": user_open_id},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "create_time": "0",
                    "chat_id": chat_id,
                    "chat_type": chat_type or "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": event_key}),
                    "mentions": [],
                },
            },
        }
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
            # 菜单触发不走 debouncer（用户点击是明确意图）
            await self._handle_message_async(synthetic_event)
        except Exception as e:
            log.warning(f"BOT_MENU synthetic event construct failed: {e}")

    def _on_message_event(self, data: P2ImMessageReceiveV1) -> None:
        """WebSocket 消息事件回调（在 SDK 线程中执行）。

        将处理调度到 asyncio event loop，经过 InboundDebouncer 合并连发。
        """
        if self._loop is None:
            try:
                sender_id = data.event.sender.sender_id.open_id if data.event and data.event.sender and data.event.sender.sender_id else "?"
                chat_id = data.event.message.chat_id if data.event and data.event.message else "?"
            except Exception:
                sender_id, chat_id = "?", "?"
            log.error(f"Event loop not ready, dropping message from {sender_id} in chat {chat_id}")
            return
        asyncio.run_coroutine_threadsafe(
            self._inbound_debouncer.enqueue(data), self._loop
        )

    def _build_debounce_key(self, data: P2ImMessageReceiveV1) -> Optional[str]:
        """同一 chat 内同一 sender 的消息进一个 buffer。"""
        try:
            evt = data.event
            if not evt or not evt.message or not evt.sender or not evt.sender.sender_id:
                return None
            sender = evt.sender.sender_id.open_id
            chat = evt.message.chat_id
            if not sender or not chat:
                return None
            return f"{chat}::{sender}"
        except Exception:
            return None

    def _should_debounce_msg(self, data: P2ImMessageReceiveV1) -> bool:
        """只对真人用户的普通消息防抖，合并短时间内的多模态连发。

        跳过：
        - team bot（sender_type=app）：bot 互发不需要合并
        - 特殊控制命令（例如以 / 或 停止 开头的消息）：不防抖，立即冲刷处理
        """
        try:
            evt = data.event
            if not evt or not evt.message or not evt.sender:
                return False
            if evt.sender.sender_type == "app":
                return False
            msg_type = evt.message.message_type
            if msg_type not in ("text", "image", "media", "audio", "file", "post"):
                return False
            if msg_type == "text":
                raw = evt.message.content or "{}"
                try:
                    text = (json.loads(raw) if raw else {}).get("text", "")
                    is_stop, _ = _extract_stop_and_rest(text)
                    if text.startswith("/") or is_stop:
                        return False
                except Exception:
                    pass
            return True
        except Exception:
            return False

    async def _on_debounced_flush(self, items: list) -> None:
        """Debouncer flush 回调：合并 items 后调用 _handle_message_async。

        - 1 条：直通
        - N 条：合并所有文本与多模态附件后统一 dispatch
        """
        if not items:
            return
        if len(items) == 1:
            await self._handle_message_async(items[0])
            return

        try:
            log.info(f"DEBOUNCE flush: merging {len(items)} multimodal messages")
            await self._handle_message_async(items[-1], merged_items=items)
        except Exception as e:
            log.error(f"debounced flush failed: {e}", exc_info=True)
            for item in items:
                try:
                    await self._handle_message_async(item)
                except Exception:
                    pass
                except Exception:
                    pass

    def _on_card_action(self, data: P2CardActionTrigger) -> P2CardActionTriggerResponse:
        """卡片回调事件（在 SDK 线程中执行）。

        处理按钮点击：
        - 有 pending_input 时：直接 resolve future（ExitPlanMode / AskUserQuestion 流程）
        - 无 pending_input 时：把按钮答案当作新用户消息路由到 bot core

        Envelope 校验：所有新卡片用 _create_feishu_card_envelope 包装，回调时
        用 _decode_feishu_card_action 校验发起人、会话、过期时间。校验失败
        立即用 toast 拒绝，不路由消息。legacy 卡片向后兼容（旧 worker 启动
        时已发出的卡片可能没 envelope）。
        """
        try:
            action = data.event.action
            value = action.value or {}
            operator = data.event.operator
            open_id = operator.open_id if operator else ""
            context = data.event.context
            chat_id = context.open_chat_id if context else ""

            decoded = _decode_feishu_card_action(
                value,
                operator_open_id=open_id,
                chat_id=chat_id,
            )

            if decoded["kind"] == "invalid":
                reason = decoded.get("reason", "malformed")
                toast_map = {
                    "stale": "卡片已过期，请重新触发",
                    "wrong_user": "只有原始发起人可以操作此卡片",
                    "wrong_conversation": "此卡片不能在当前会话使用",
                    "malformed": "卡片数据异常，请重试",
                }
                msg = toast_map.get(reason, "卡片不可用")
                log.warning(
                    f"Card action rejected: reason={reason} from={open_id} "
                    f"chat={chat_id} value_keys={list(value.keys())}"
                )
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "error", "content": msg}}
                )

            action_type = decoded.get("action", "") or ""
            answer_payload = decoded.get("answer")
            log.info(
                f"Card action: {action_type} from {open_id} "
                f"kind={decoded['kind']} chat={chat_id}"
            )

            if action_type in ("approve_plan", "reject_plan", "ask_answer"):
                user_key = open_id
                # legacy 模式 answer 可能在 value 里；structured 模式从 decoded 拿
                if answer_payload is not None:
                    answer = answer_payload
                else:
                    answer = value.get("answer", "可以了")
                # 整个 pending 检查+路由必须在 event loop 线程执行，避免跨线程竞态
                def _handle_pending(uid=open_id, ukey=user_key, ans=answer):
                    pending = self._pending_input.get(ukey)
                    if pending and not pending.done():
                        pending.set_result(ans)
                        log.info(f"Card action fulfilled pending input: {ans[:80]}")
                    else:
                        self._route_card_answer_as_message(uid, ans)
                        log.info(f"Card action routed as message: {ans[:80]}")
                self._loop.call_soon_threadsafe(_handle_pending)

                # 返回更新后的卡片，保留内容，移除按钮防止重复点击
                if action_type == "approve_plan":
                    result_text = "✅ 已批准，开始执行"
                    template = "green"
                elif action_type == "reject_plan":
                    result_text = "✏️ 已标记需要修改，请回复修改意见"
                    template = "orange"
                else:
                    result_text = f"✅ 已选择：{answer}"
                    template = "green"

                # 从缓存取原卡片 elements，去掉 action 按钮，加结果 note
                cached = self._last_interactive_card.pop(open_id, None)
                self._open_ask_cards.pop(open_id, None)   # 点的就是这张，回调直接改卡，不用再收
                if cached and "elements" in cached:
                    # 保留非 action 的 elements（方案内容、分割线等）
                    kept = [e for e in cached["elements"] if e.get("tag") != "action"]
                    kept.append({
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": result_text}],
                    })
                else:
                    kept = [{
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": result_text}],
                    }]

                return P2CardActionTriggerResponse({
                    "toast": {"type": "info", "content": "收到"},
                    "card": {
                        "type": "raw",
                        "data": {
                            "config": {"wide_screen_mode": True},
                            "header": {
                                "title": {"tag": "plain_text", "content": result_text},
                                "template": template,
                            },
                            "elements": kept,
                        },
                    },
                })

            elif action_type == "switch_session":
                # select_static 选中的值在 action.option 中
                target_sid = action.option or ""
                if target_sid and self._loop:
                    user_key = open_id
                    asyncio.run_coroutine_threadsafe(
                        self._handle_switch_session(user_key, target_sid),
                        self._loop,
                    )
                    return P2CardActionTriggerResponse(
                        {"toast": {"type": "info", "content": f"切换到 {target_sid[:8]}…"}}
                    )

            elif action_type in ("voice_toggle", "voice_pause", "voice_resume", "voice_replay",
                                 "voice_rewind", "voice_forward", "voice_skip"):
                # 2026-12-15（Chris 11:50「飞书那几个按钮做得跟 App 一样，用同样的 API 调同样的接口」）：
                # 卡片是个不会读状态的哑终端 —— 按钮只说「意图 ＋ 这张卡片是哪段」，由 `BotVoiceClient.intent`
                # 按 App 的同一套规则（`playstate.command_for` ＝ App 的 `CCPlaySync.command`）看服务端播放状态
                # 换算成同一条 `cc.playback.*`，再进唯一执行入口 `rpc`。改的是服务端状态，状态一变就广播：
                # 每台 App 跟着走，这张卡片（和别的卡片）也由状态监听刷新，不用这里再拉进度条。
                # voice_pause / voice_resume 是老卡片上那两颗键（不带 fid），翻历史还点得到，照不点名处理。
                fid = (decoded.get("metadata") or {}).get("fid", "") or ""
                ok, msg = self._voice_card_press(action_type, fid)
                if fid:
                    self._kick_voice_card(fid)
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "info" if ok else "warning", "content": msg}}
                )

            return P2CardActionTriggerResponse(
                {"toast": {"type": "info", "content": "收到"}}
            )
        except Exception as e:
            log.error(f"Card action error: {e}", exc_info=True)
            return P2CardActionTriggerResponse(
                {"toast": {"type": "error", "content": str(e)}}
            )

    async def _execute_task(self, task_id: str, summary: str, description: str,
                           chat_id: str, id_type: str = "chat_id",
                           inbox_from: str = "", inbox_record_id: str = "",
                           inbox_display: Optional[str] = None):
        """执行飞书任务：发进度卡片 → 调 Claude → 更新任务 → 完成。

        inbox 触发的（`inbox_from` 非空）：收到的指令和最终回复同时扇出到别的通道（App），
        见 `BotCore.broadcast_external`。`inbox_display` 是给别的通道看的那行指令：
        None ＝ 用指令原文；"" ＝ 不显示（多阶段 done 那条已经单独发过汇总，prompt 本身太长）。
        """
        user_key = list(self._user_chats.keys())[-1] if self._user_chats else chat_id
        log.info(f"_execute_task: task={task_id[:8]}, user={user_key}, chat={chat_id}, id_type={id_type}")

        # 如果是 open_id 模式，先发一条消息获取真正的 chat_id
        if id_type == "open_id":
            loop = asyncio.get_running_loop()
            mid = await loop.run_in_executor(
                None, self._send_text, chat_id, f"📋 开始执行任务: {summary}", "open_id"
            )
            if mid:
                # 从 message_id 获取 chat_id（通过 get message API）
                try:
                    from lark_oapi.api.im.v1 import GetMessageRequest
                    req = GetMessageRequest.builder().message_id(mid).build()
                    resp = await loop.run_in_executor(None, self._client.im.v1.message.get, req)
                    if resp.success() and resp.data and resp.data.items:
                        real_chat_id = resp.data.items[0].chat_id
                        if real_chat_id:
                            chat_id = real_chat_id
                            self._user_chats[user_key] = chat_id
                            self._save_user_chats()
                            log.info(f"Resolved open_id to chat_id: {chat_id}")
                except Exception as e:
                    log.warning(f"Failed to resolve chat_id from message: {e}")

        instruction = summary
        if description:
            instruction += f"\n\n{description}"

        # 语音助理转交 = 真人在说话，按 voice 用户消息处理（不是 bot-to-bot 工单）。
        is_voice_src = bool(inbox_from) and inbox_from.endswith(_VOICE_SENDER_SUFFIX)

        # 把用户原话**作为一条独立消息**留在窗口里，再开始干活。
        # Why: 进度卡片处理完会被 _finalize_progress_card 删掉，原话如果只存在于
        # 卡片里就跟着一起蒸发 —— 用户翻聊天记录只看到我的回复、看不到自己问了啥。
        # 真人打字时飞书自己会留档，语音这条没人替它留，只能我们补发。
        # 失败不阻断：留档是体验问题，不该让活儿干不成。
        if is_voice_src:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(
                    None, self._send_text, chat_id, f"🎙️ {instruction}",
                )
            except Exception as e:
                log.warning(f"voice-src transcript echo failed: {e}")

        # inbox 触发的一轮：收到的指令同时显示到别的通道（App）。2026-12-10 Chris：
        # inbox 消息本身触发一个新 turn，往哪个通道显示只是岔路，谁开着就给谁推。
        _inbox_origin = "voice" if is_voice_src else "inbox"
        if inbox_from:
            shown_instr = instruction if inbox_display is None else inbox_display
            if shown_instr:
                await self._fanout(
                    "incoming", shown_instr, sender=inbox_from, origin=_inbox_origin,
                    human=is_voice_src, user_key=user_key)

        # 发送进度卡片
        _start_time = asyncio.get_running_loop().time()
        _progress_card_id: list = [None]
        _progress_history: list = []
        # V18: placeholder 必须 sanitize, 否则 done turn 把整个 markdown prompt
        # 当 summary 传进来时, summary[:40] 会截到 `**`/`` ` ``/`\n\n` 中间, 外层
        # `**{...}**` 包裹后飞书 lark_md 因跨行 + 孤儿反引号渲染失败, 全字符裸露.
        _safe_pl = re.sub(r"[`*_#~|<>\\]+", "", summary)
        _safe_pl = re.sub(r"\s+", " ", _safe_pl).strip()
        _pending_action: list = [f"📋 执行任务: {_safe_pl[:40]}"]
        _card_dirty = [True]
        _anim_task: list = [None]

        init_card = self._build_progress_card(
            current_action=_pending_action[0],
            history=[], elapsed=0,
            header_text=_make_header(_CRAB_FRAMES[0], random.randint(0, len(_WITTY_TIPS) - 1)),
            usage=self._core.get_context_usage(user_key) or {},
        )
        _progress_card_id[0] = await self._async_send_card_with_id(chat_id, init_card)

        async def on_progress(text: str):
            """只缓存进度文本，由 _card_update_loop 统一刷新。"""
            _pending_action[0] = _format_progress(text)
            _card_dirty[0] = True

        async def on_log(text: str):
            if self._log_buffer:
                await self._log_buffer.add(text)

        async def reply_fn(text: str):
            await self._send_long(chat_id, text)

        # 统一卡片更新循环（动画 + 进度合并）
        _anim_frame = [0]
        _tip_idx = [random.randint(0, len(_WITTY_TIPS) - 1)]
        _tip_counter = [0]

        async def _card_update_loop_inbox():
            try:
                while True:
                    await asyncio.sleep(_get_progress_throttle())
                    if not _progress_card_id[0]:
                        continue
                    _anim_frame[0] = (_anim_frame[0] + 1) % len(_CRAB_FRAMES)
                    _tip_counter[0] += 1
                    if _tip_counter[0] >= _TIP_CHANGE_EVERY:
                        _tip_counter[0] = 0
                        _tip_idx[0] = random.randint(0, len(_WITTY_TIPS) - 1)
                    now = asyncio.get_running_loop().time()
                    header = _make_header(_CRAB_FRAMES[_anim_frame[0]], _tip_idx[0])
                    current = _pending_action[0]
                    card = self._build_progress_card(
                        current_action=current, history=_progress_history,
                        elapsed=now - _start_time, header_text=header,
                        usage=self._core.get_context_usage(user_key) or {},
                    )
                    if _card_dirty[0]:
                        # V17: skip initial "📋 执行任务:" placeholder — it's already shown
                        # as current_action; appending it to history caused the visible
                        # "duplicate display" bug (current + history[0] both render the
                        # same task summary, second one with markdown bold).
                        is_initial_placeholder = current.startswith("📋 执行任务:")
                        if (not is_initial_placeholder
                                and (not _progress_history or _progress_history[-1] != current)):
                            _progress_history.append(current)
                            if len(_progress_history) > 20:
                                _progress_history[:] = _progress_history[-20:]
                        _card_dirty[0] = False
                    try:
                        # 10s timeout: 飞书 PatchCard API 偶发 hang，没 timeout
                        # 整个 loop 会卡死，elapsed 冻在最后一帧
                        await asyncio.wait_for(
                            self._async_update_card(_progress_card_id[0], card),
                            timeout=10,
                        )
                    except Exception:
                        pass
            except asyncio.CancelledError:
                pass

        _anim_task[0] = asyncio.create_task(_card_update_loop_inbox())

        # 构造消息送入 Claude
        # 语音转交按真人 voice 消息构造：不贴 Inbox 来源头（那会让模型把它当工单，
        # 回出 "已完成，结果如下" 的汇报腔），只标 [channel: voice] 让整段走口语。
        if is_voice_src:
            content = f"[channel: voice]\n[from: 语音频道]\n{instruction}"
        else:
            sender_tag = f"Inbox · {inbox_from}" if inbox_from else "Inbox"
            # bot-to-bot 始终文字模式 (无 TTS), 显式贴 [channel: text] 保持对称
            content = f"[channel: text]\n[from: {sender_tag}]\n{instruction}"
        metadata = {
            "chat_id": chat_id,
            "on_progress": on_progress,
            "on_input_needed": self._make_input_callback(chat_id, user_key, is_inbox=bool(inbox_from)),
            "on_log": on_log if self._log_buffer else None,
        }
        msg = UnifiedMessage(
            channel_type="feishu",
            user_id=user_key,
            content=content,
            reply=reply_fn,
            metadata=metadata,
        )

        result = None
        try:
            result = await self._core.handle_message(msg)
        except Exception as e:
            log.error(f"Task execution failed: {e}", exc_info=True)
            result = f"任务执行失败: {e}"
        finally:
            if _anim_task[0]:
                _anim_task[0].cancel()

        # 删除进度卡片（失败 fallback 到 ✅ 完成态，避免 357s 冻屏）
        await self._finalize_progress_card(_progress_card_id[0], log_context="inbox")

        # 提取语音文件/语音总结 + 发送结果
        if is_control_reply(result):
            # 播放口令（语音助手转过来的「暂停」之类）：只发文字，**绝不进 TTS** ——
            # 语音来源下面那条分支会把整段念出来，正好顶掉刚暂停的播放。
            await reply_fn(str(result))
            self._kick_voice_progress(result, user_key, chat_id)
            if inbox_from:
                await self._fanout(
                    "reply", str(result), origin=_inbox_origin, user_key=user_key)
        elif result:
            raw_result = result
            result, voice_file = self._extract_voice_file(result)
            result, voice_text = self._extract_voice_summary(result)
            await reply_fn(result)
            if voice_file:
                asyncio.create_task(self._send_voice_file(chat_id, voice_file))
            # 念不念、念哪段交给 BotCore（2026-12-09 第 3 步）。
            # 语音来源：念**整段**，不是只念末尾摘要 —— 之前两条路共用 voice_text，
            # 语音用户听到的只有最后两三句。voice 模式下正文本身就是口语稿，整段送 TTS 才对；
            # 滤表格/代码块、给漏标签的段落补 [casually] 在 BotCore 那边（speech.keep_tagged_paragraphs_for_tts）。
            # 这条路原来没有中间播报，所以语音模式只在这里传、不挂到 metadata 上。
            # inbox 触发的：念完（或没念）再把回复同步到别的通道 —— 播放器收下的由它推 ccr-，
            # 没收下的由 finish_reply 补一条（跟主人私聊那条路同一个规矩，BotCore 一处管）。
            _speech = SPEECH_VOICE if is_voice_src else SPEECH_SUMMARY
            if inbox_from:
                asyncio.create_task(self._core.finish_reply(
                    msg, raw_result, self, shown=result, speech=_speech, origin=_inbox_origin))
            else:
                asyncio.create_task(self._core.speak_reply(msg, raw_result, speech=_speech))
            # inbox / 定时器触发的回复里举手（<ask-user> 带推荐答案）也补按钮卡。
            # 之前只有用户直接发消息、点卡片、后台回报三条路径会补，经理转来的「需拍板」
            # 回复因此一直没有按钮（Chris 2026-12-06：「他怎么不弹出那个选择的按钮？」）。
            await self._send_ask_options_card(chat_id, user_key)

        # Inbox 回执允许 ~8000 字（firestore_inbox.mark_done 还会冸底到 10000）。
        # 以前是 2000，给 MCP 多源调研这种长结果会被切掉 sub-agent 报告末尾。
        result_summary = (result or "已完成")[:8000]

        # Inbox 回执：通知发送者任务已完成
        if inbox_from and inbox_record_id and self._inbox:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None, self._inbox.mark_done, inbox_record_id, result_summary
            )
            # 自己给自己发的 inbox（watch-task 的 notify_bot 就是本 bot）不写回执：
            # 回执绕一圈落回自己的收件箱，被渲染成「XXX 回报」卡片，把原文和刚
            # 发出去的回复又贴一遍。发送者就是自己时没有第二个人需要被通知。
            # 语音转交同理，而且更彻底：`<bot>-voice` 根本不是一个在跑的 bot，
            # 没人监听那个收件箱，回执只会在 Firestore 里堆成永不消费的死信。
            # 用户已经听到 TTS 了，回执没有任何收件人。
            if inbox_from != self._bot_name and not is_voice_src:
                await loop.run_in_executor(
                    None, self._inbox.send_to, inbox_from,
                    f"✅ 任务完成: {summary}\n结果: {result_summary}",
                    f"{task_id}-receipt" if task_id else "",
                )

        log.info(f"Task {task_id[:8]} completed: {summary[:60]}")

        # 跟 _handle_message_async 末尾同一件事：回复发出后消费自重启 marker。
        #
        # 为什么要在这儿也来一遍：2026-09-12 我在一个 watch-task 触发的 turn 里
        # 调了 self-restart.py，脚本回「本轮回复发出后会走 exit-42 干净重启」，
        # 然后什么都没发生 —— 修好的代码一直没上生产，下一轮 watch 报回来的还是
        # 旧行为，看上去像「修复无效」。
        #
        # 真因是这个检测只挂在人类消息那条路上（_handle_message_async）。
        # inbox / watch-task / cron 触发的 turn 全走 _execute_task，碰不到它，
        # marker 就静静躺在盘上等下一条人类消息。**不是失败，是根本没被调用**，
        # 所以日志里连一行警告都没有。
        await self._check_self_restart(user_key, chat_id)

    async def _fanout(self, kind: str, text: str, **kw) -> None:
        """inbox 回合里「往这边显示」的同时，扇出到会话挂着的其他通道（App）。

        扇出本身在 `BotCore.broadcast_external` 一处（谁开着推给谁，飞书 / Discord / LiveKit 对等），
        这里只是个不许失败的薄壳：显示岔路出错不能把 inbox 处理带崩。
        """
        fn = getattr(self._core, "broadcast_external", None)
        if fn is None:
            return
        try:
            await fn(kind, text, self, **kw)
        except Exception as e:  # noqa: BLE001
            log.warning(f"inbox {kind} 同步到其他通道失败（不影响处理）: {e}")

    async def _on_inbox_notify(self, from_bot: str, text: str, record_id: str, *, to: str = "",
                               id_type: str = "", card: bool = False, plain: bool = False) -> None:
        """「只通知、不触发 turn」的消息（`scripts/feishu-notify.py` 交过来的，2026-12-10）。

        Chris 12-10：后台 agent 用 feishu-notify 发的进度，CC App 里没有。现在脚本先交给在跑的 bot：
        这里**照脚本原样**发飞书（同一个收件人、同一套文字 / 卡片 —— `feishu_notify.send_text`，脚本直发也是它），
        再以 notice 扇给会话挂着的其他通道（App 里 `ccn-` 左侧收件箱气泡）。
        **不跑 LLM、不进 `_on_inbox_message`、不占 per-user lock、不进防抖。**
        """
        from ..utils import feishu_notify
        loop = asyncio.get_running_loop()
        text = (text or "").strip()
        result = "notified"
        if text and to:
            try:
                err = await loop.run_in_executor(
                    None, lambda: feishu_notify.send_text(self._client, to, id_type or feishu_notify.id_type_of(to),
                                                          text, card=card, plain=plain))
            except Exception as e:  # noqa: BLE001
                err = str(e)
            if err:
                log.warning(f"notify 发飞书失败（App 照样显示）: {err}")
                result = f"feishu failed: {err}"
        if text:
            await self._fanout("notice", text, sender=from_bot, origin="inbox")
        if self._inbox:
            await loop.run_in_executor(None, self._inbox.mark_done, record_id, result)

    async def _on_inbox_message(
        self,
        from_bot: str,
        instruction: str,
        record_id: str,
        task_id: str = "",
        task_name: str = "",
        phase: str = "",
        phase_seq: int = 0,
        phase_label: str = "",
        parent_task_id: str = "",
    ):
        """Inbox 入口：独立任务先过防抖合并，其余直通。

        真正的处理逻辑在 `_on_inbox_message_impl`。这层只负责判断该不该攒一下。
        """
        item = {
            "from_bot": from_bot, "instruction": instruction, "record_id": record_id,
            "task_id": task_id, "task_name": task_name, "phase": phase,
            "phase_seq": phase_seq, "phase_label": phase_label,
            "parent_task_id": parent_task_id,
        }
        await self._inbox_debouncer.enqueue(item)

    async def _on_inbox_message_impl(
        self,
        from_bot: str,
        instruction: str,
        record_id: str,
        task_id: str = "",
        task_name: str = "",
        phase: str = "",
        phase_seq: int = 0,
        phase_label: str = "",
        parent_task_id: str = "",
    ):
        """处理 inbox 收到的消息.

        路由优先级:
        1. 系统命令 ([system:restart]) 短路
        2. 老式回执 (✅ 任务完成:) 短路 — 向后兼容老 receipt 协议
        3. 有 phase 字段 -> 走多阶段任务协议 V1 (kickoff/progress/done)
        4. 无 phase 字段 -> 老 fallback (单条消息当独立任务执行)
        """
        log.info(
            f"Processing inbox message from {from_bot} "
            f"phase={phase or 'none'} task_id={task_id}: {instruction[:60]}"
        )
        # V22: 任何 inbox 消息都是 fleet 还活着的证据, 刷全局 activity 时间
        self._last_inbox_activity_at = datetime.now(timezone.utc)
        loop = asyncio.get_running_loop()

        # 系统重启命令（如 control board 切换 channel 后触发）
        if instruction.startswith("[system:restart]"):
            log.info(f"System restart requested via inbox: {instruction}")
            if self._inbox:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id, "restarting"
                )
            from ..core import self_restart as _sr
            _chat = self._self_restart_target()[1]
            await self._say_restart_status("🔄 正在重启…", _chat)
            await asyncio.sleep(0.5)
            _sr.write_notice(self._state_path, _chat)
            self._restart_requested = True
            loop.stop()  # 让 run_forever() 退出，触发 run.sh 重启
            return

        # 回执消息：展示给用户，但不再执行（防止乒乓循环）
        if instruction.startswith("✅ 任务完成:"):
            log.info(f"Receipt from {from_bot}: {instruction[:80]}")
            if self._inbox:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id, "receipt acknowledged"
                )
            # 通知用户
            chat_id = next(reversed(self._user_chats.values()), "")
            if chat_id:
                await self._send_long(chat_id, f"📬 **{from_bot}** 回报：\n{instruction}")
            await self._fanout(
                "notice", f"📬 {from_bot} 回报：{instruction}", sender=from_bot)
            return

        # 多阶段任务协议 V1 分流
        if phase == "kickoff":
            await self._handle_task_kickoff(
                from_bot, task_id, task_name, instruction, record_id
            )
            return
        if phase == "progress":
            await self._handle_task_progress(
                from_bot, task_id, phase_seq, phase_label, instruction, record_id
            )
            return
        if phase == "done":
            await self._handle_task_done(
                from_bot, task_id, phase_seq, phase_label, instruction, record_id
            )
            return

        # Fallback: 无 phase -> 老行为, 单条消息当独立任务
        chat_id = next(reversed(self._user_chats.values()), "")

        # 语音助手转来的急停口令（「停止」等整句）：跟用户直接打字急停一样，
        # 抢在 _execute_task（进度卡片 + per-user lock）之前处理。只认本 bot 的
        # `<bot>-voice`，别的 bot 发「停止」不触发。真人走下面的聊天路径，那里
        # 本来就有急停检查。见 closecrab/core/stop_commands.py。
        if from_bot.lower().endswith(_VOICE_SENDER_SUFFIX):
            if await self._try_inbox_stop(from_bot, instruction, record_id, chat_id):
                return

        if not chat_id:
            log.warning(f"No user chat for inbox task, skipping")
            if self._inbox:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id, "❌ 无可用的用户会话"
                )
            return

        # 人类用户通过 inbox 发消息时, 不回写 inbox (他们直接看飞书窗口)
        _HUMAN_SENDERS = {"chris", "chrisya"}
        is_human = from_bot.lower() in _HUMAN_SENDERS

        if is_human and self._inbox:
            await loop.run_in_executor(
                None, self._inbox.mark_done, record_id, "human-sender, reply in chat"
            )
            user_open_id = next(iter(self._user_chats), "")
            synthetic_id = f"inbox:{record_id}:{int(loop.time()*1000)}"
            fake_data = {
                "schema": "2.0",
                "header": {
                    "event_id": synthetic_id,
                    "event_type": "im.message.receive_v1",
                    "create_time": "0", "token": "",
                    "app_id": self._app_id, "tenant_key": "",
                },
                "event": {
                    "sender": {
                        "sender_id": {"open_id": user_open_id},
                        "sender_type": "user", "tenant_key": "",
                    },
                    "message": {
                        "message_id": synthetic_id,
                        "root_id": "", "parent_id": "",
                        "create_time": "0",
                        "chat_id": chat_id,
                        "chat_type": "p2p",
                        "message_type": "text",
                        "content": json.dumps({"text": instruction}),
                        "mentions": [],
                    },
                },
            }
            try:
                synthetic_event = P2ImMessageReceiveV1(fake_data)
            except Exception as e:
                log.warning(f"inbox human synthetic event failed: {e}")
                return
            log.info(f"Inbox human sender {from_bot} → normal chat path: {instruction[:60]}")
            await self._async_send_text(chat_id, f"📨 {from_bot}: {instruction}")
            # 别的通道（App）：原话这里扇出（合成事件可能在命令 / 急停那几处就截走了，到不了镜像点）；
            # 回复由 _handle_message_async 的镜像那条路补（记下这个合成 id，让它只镜像回复、不再镜像原话）。
            await self._fanout(
                "incoming", instruction, sender=from_bot, origin="inbox", human=True,
                user_key=user_open_id)
            if not hasattr(self, "_inbox_synth_ids"):
                self._inbox_synth_ids = set()
            if len(self._inbox_synth_ids) > 200:
                self._inbox_synth_ids.clear()
            self._inbox_synth_ids.add(synthetic_id)
            await self._handle_message_async(synthetic_event)
            return

        await self._execute_task(
            task_id=task_id, summary=instruction, description="",
            chat_id=chat_id, id_type="chat_id",
            inbox_from=from_bot,
            inbox_record_id=record_id,
        )

    async def _try_inbox_stop(
        self, from_bot: str, instruction: str, record_id: str, chat_id: str,
    ) -> bool:
        """inbox 急停：命中就 cancel pending input + interrupt_worker + 回一行文字。

        返回 True ＝ 已作为急停处理完（调用方直接 return）。回执只发文字，
        不进 TTS —— 新合成的语音会跟刚被打断的播放抢喇叭。
        """
        from ..core import stop_commands
        user_key = next(reversed(self._user_chats), "") if self._user_chats else ""

        def _cancel_pending():
            pending = self._pending_input.get(user_key)
            if pending and not pending.done():
                pending.cancel()

        reply = await stop_commands.try_handle(
            self._core, user_key, instruction,
            from_bot=from_bot, bot_name=self._bot_name,
            cancel_pending=_cancel_pending,
        )
        if reply is None:
            return False
        loop = asyncio.get_running_loop()
        if self._inbox:
            try:
                await loop.run_in_executor(
                    None, self._inbox.mark_done, record_id, f"stop: {reply}",
                )
            except Exception as e:
                log.warning(f"inbox stop mark_done failed: {e}")
        if chat_id:
            try:
                # 原话留档 + 回执，跟语音转交的其它消息一个样子。
                await self._async_send_text(chat_id, f"🎙️ {instruction}\n{reply}")
            except Exception as e:
                log.warning(f"inbox stop reply failed: {e}")
        await self._fanout(
            "notice", f"🎙️ {instruction}\n{reply}", sender=from_bot, origin="voice")
        return True

    # ===================================================================
    # 多阶段任务协议 V1 — 3 个 phase handler + helpers
    # 详见 docs/inbox-task-protocol.md
    # ===================================================================

    def _resolve_task_chat(self, from_bot: str) -> str:
        """找一个合适的 chat_id 渲染 task timeline.

        策略: 用最近活跃的用户 chat (与老 fallback 一致). V1 不支持
        per-task 独立 channel, 后续可扩展.
        """
        return next(reversed(self._user_chats.values()), "")

    def _build_task_aggregation_markdown(
        self, task: _TaskState,
        done_text: str = "", done_label: str = "",
        kickoff_text: str = "",
    ) -> str:
        """V1.1: task 聚合卡片 markdown (kickoff/progress/done 都更新同一卡片).

        Progress 按 `phase_seq` 排序展示, 乱序到达也能整齐 1, 2, 3...
        done 时加 ✅ 完成区域. progress content > 300 字符截断.
        """
        kickoff_ts = task.kickoff_at.strftime("%H:%M:%S")
        last_ts = task.last_update_at.strftime("%H:%M:%S")
        status_emoji = "✅" if task.status == "done" else "⏳"
        header_line = f"# {status_emoji} {task.task_name or '(unnamed task)'}"

        lines = [
            header_line,
            "",
            f"**来自** `{task.worker_bot}` | **ID** `{task.task_id}` | "
            f"**开始** {kickoff_ts} | **更新** {last_ts}",
            "",
        ]

        # Kickoff text (仅显示, 不污染 progress 时间线)
        if kickoff_text:
            kickoff_short = kickoff_text[:200]
            lines.extend([f"> {kickoff_short}", ""])

        # Progress 时间线 (按 seq 排序)
        if task.progress_buffer:
            lines.append(f"## 进度时间线 (共 {len(task.progress_buffer)} 项)")
            lines.append("")
            for b in task.progress_buffer:
                ts = b["ts"].strftime("%H:%M:%S")
                label = b.get("label") or "(无标签)"
                content = (b.get("content") or "").strip()
                lines.append(f"**✓ {b['seq']}. {label}** _{ts}_")
                if content:
                    # 截断 + blockquote
                    content_short = content[:300]
                    truncated = " ..." if len(content) > 300 else ""
                    for cl in content_short.split("\n")[:5]:
                        lines.append(f"> {cl}")
                    if truncated:
                        lines.append(f"> {truncated}")
                lines.append("")
        else:
            lines.extend(["_(还没有进度)_", ""])

        # Done 区域 (仅 status==done 时显示)
        if task.status == "done":
            lines.append("---")
            lines.append("")
            done_label_text = f" — {done_label}" if done_label else ""
            lines.append(f"## ✅ 完成{done_label_text} _{last_ts}_")
            lines.append("")
            if done_text:
                done_short = done_text[:500]
                truncated = " ..." if len(done_text) > 500 else ""
                lines.append(done_short + truncated)
        else:
            lines.append("_等待更多进度..._")

        return "\n".join(lines)

    async def _send_or_patch_task_card(
        self, task: _TaskState,
        kickoff_text: str = "", done_text: str = "", done_label: str = "",
    ) -> None:
        """V1.1: 发或 patch task 聚合卡片. 失败 fallback 走 _send_long.

        - main_card_id 空 -> _async_send_card_with_id 发新卡, 存 id
        - main_card_id 有 -> _async_update_card patch 卡片
        - 任何失败 -> 用 _send_long 发当前 markdown 当兜底, 至少用户看得到
        """
        if not task.chat_id:
            return  # 没 chat, kickoff handler 已 warn 过
        md = self._build_task_aggregation_markdown(
            task, done_text=done_text, done_label=done_label,
            kickoff_text=kickoff_text,
        )
        card = self._build_reply_card(md)

        if not task.main_card_id:
            # 发新主卡
            try:
                mid = await self._async_send_card_with_id(task.chat_id, card)
                if mid:
                    task.main_card_id = mid
                    return
            except Exception as e:
                log.warning(f"Task aggregation card send failed: {e}")
            # fallback: 至少发个文本不让用户看不见
            try:
                await self._send_long(task.chat_id, md)
            except Exception as e:
                log.warning(f"Task aggregation fallback _send_long failed: {e}")
            return

        # patch 已有主卡
        try:
            await self._async_update_card(task.main_card_id, card)
        except Exception as e:
            log.warning(
                f"Task aggregation card patch failed "
                f"(task={task.task_id}, card={task.main_card_id}): {e}"
            )

    async def _handle_task_kickoff(
        self, from_bot: str, task_id: str, task_name: str,
        kickoff_text: str, record_id: str,
    ):
        """Kickoff: 注册 task, 发聚合主卡片, mark inbox done. 不触发 Claude turn."""
        chat_id = self._resolve_task_chat(from_bot)
        loop = asyncio.get_running_loop()

        if not chat_id:
            log.warning(
                f"Task kickoff {task_id} from {from_bot}: no user chat, "
                f"still register task in memory"
            )

        # V1.1: 先注册 task (拿到 _TaskState 对象), 再发聚合卡 (拿 main_card_id 存进去)
        now = datetime.now(timezone.utc)
        task = _TaskState(
            task_id=task_id,
            task_name=task_name,
            worker_bot=from_bot,
            kickoff_at=now,
            last_update_at=now,
            chat_id=chat_id,
            progress_buffer=[],
            status="active",
        )
        self._task_registry[task_id] = task

        # 发聚合主卡片 — 把 main_card_id 写入 task 供后续 patch
        await self._send_or_patch_task_card(task, kickoff_text=kickoff_text)
        await self._fanout(
            "notice", f"📨 {from_bot} 开始任务「{task_name or task_id}」"
                      + (f"：{kickoff_text[:200]}" if kickoff_text else ""), sender=from_bot)

        if self._inbox:
            await loop.run_in_executor(
                None, self._inbox.mark_done, record_id, "kickoff received"
            )
        # V21: global ticker (channel.start 启动) 扫 _task_registry 找超时任务,
        # 不再 per-task watchdog. last_update_at 字段就是 ticker 的判断依据.
        log.info(
            f"Task kickoff registered: id={task_id} name={task_name!r} "
            f"from={from_bot} chat={chat_id or 'N/A'} "
            f"card={task.main_card_id or 'N/A'}"
        )

    async def _handle_task_progress(
        self, from_bot: str, task_id: str, phase_seq: int,
        phase_label: str, content: str, record_id: str,
    ):
        """Progress: buffer 写入 + 发小消息. 关键: 不触发 Claude turn (省 token)."""
        task = self._task_registry.get(task_id)
        loop = asyncio.get_running_loop()

        if not task:
            # 孤立 progress (jarvis 重启 / 没收到 kickoff). 走 fallback 独立处理.
            log.warning(
                f"Orphan progress task_id={task_id} from {from_bot}, "
                f"fallback to independent task"
            )
            chat_id = self._resolve_task_chat(from_bot)
            if not chat_id:
                if self._inbox:
                    await loop.run_in_executor(
                        None, self._inbox.mark_done, record_id,
                        "❌ orphan progress + 无用户 chat",
                    )
                return
            await self._execute_task(
                task_id=task_id,
                summary=f"[孤立进度 task_id={task_id}] {content}",
                description="",
                chat_id=chat_id, id_type="chat_id",
                inbox_from=from_bot, inbox_record_id=record_id,
            )
            return

        # 写 buffer (相同 seq 后到覆盖先到, 按 seq 排序)
        task.progress_buffer = [
            b for b in task.progress_buffer if b["seq"] != phase_seq
        ]
        task.progress_buffer.append({
            "seq": phase_seq,
            "label": phase_label,
            "content": content,
            "ts": datetime.now(timezone.utc),
        })
        task.progress_buffer.sort(key=lambda b: b["seq"])
        task.last_update_at = datetime.now(timezone.utc)
        # V21: ticker 直接看 last_update_at, 不需要每 progress 都 reset asyncio.Task.

        # V1.1: patch 主聚合卡片 (旁路 BotCore, 不触发 turn)
        # 进度内容按 seq 排序整齐展示, 即使乱序到达
        await self._send_or_patch_task_card(task)
        await self._fanout(
            "notice", f"⏳ {from_bot}「{task.task_name or task_id}」进度 {phase_seq}"
                      + (f" {phase_label}" if phase_label else "")
                      + (f"：{content.strip()[:200]}" if (content or "").strip() else ""), sender=from_bot)

        if self._inbox:
            await loop.run_in_executor(
                None, self._inbox.mark_done, record_id,
                f"progress {phase_seq} buffered",
            )
        log.info(
            f"Task progress buffered: id={task_id} seq={phase_seq} "
            f"label={phase_label!r} buffer_size={len(task.progress_buffer)}"
        )

    async def _handle_task_done(
        self, from_bot: str, task_id: str, phase_seq: int,
        phase_label: str, done_text: str, record_id: str,
    ):
        """Done: 组装完整 prompt, 调 _execute_task 触发 1 次 Claude turn."""
        task = self._task_registry.get(task_id)
        loop = asyncio.get_running_loop()

        if not task:
            # 孤立 done (jarvis 重启 / 没收到 kickoff/progress). 走 fallback.
            log.warning(
                f"Orphan done task_id={task_id} from {from_bot}, "
                f"fallback to independent task"
            )
            chat_id = self._resolve_task_chat(from_bot)
            if not chat_id:
                if self._inbox:
                    await loop.run_in_executor(
                        None, self._inbox.mark_done, record_id,
                        "❌ orphan done + 无用户 chat",
                    )
                return
            await self._execute_task(
                task_id=task_id,
                summary=f"[孤立 done task_id={task_id}] {done_text}",
                description="",
                chat_id=chat_id, id_type="chat_id",
                inbox_from=from_bot, inbox_record_id=record_id,
            )
            return

        task.status = "done"
        task.last_update_at = datetime.now(timezone.utc)
        # V21: ticker 看 status != "active" 就跳过, 不需要单独 cancel watchdog.

        # V19: done 一到立即撤主聚合卡. 不再 patch ✅ 完成区域 (省一次 API call).
        # 理由 (chris 拍板): done summary 内容跟接下来 jarvis 综合分析 reply
        # 高度重叠, 留着主卡是冗余. 视觉: 进度卡 → [done 立即消失] → 螃蟹卡
        # (jarvis 综合中) → reply. jarvis turn 失败也无所谓 — 用户已经在 inbox
        # done 触发的 user prompt 里看到了 done 原文 (作为新 turn 的输入).
        if task.main_card_id:
            try:
                await self._async_delete_message(task.main_card_id)
                log.info(
                    f"Task main card deleted on done (V19): "
                    f"task={task.task_id} card={task.main_card_id}"
                )
            except Exception as e:
                log.warning(
                    f"Task main card delete failed "
                    f"(task={task.task_id}, card={task.main_card_id}): {e}"
                )
            task.main_card_id = None

        prompt = self._assemble_done_prompt(task, done_text, phase_label)
        chat_id = task.chat_id or self._resolve_task_chat(from_bot)
        # 别的通道（App）看一行汇总就够了；下面那轮的 prompt 是整段组装稿，不再当指令显示一遍。
        await self._fanout(
            "notice", f"✅ {from_bot}「{task.task_name or task_id}」完成"
                      + (f" — {phase_label}" if phase_label else "")
                      + (f"：{done_text.strip()[:300]}" if (done_text or "").strip() else ""), sender=from_bot)

        # _execute_task 的 summary 字段就是 prompt body, 直接传组装好的 prompt
        # 这是一个新的螃蟹动画卡 (LLM 处理 turn), 跟聚合卡区分
        await self._execute_task(
            task_id=record_id,  # 用 firestore record_id 做防重 dedup
            summary=prompt,
            description="",
            chat_id=chat_id, id_type="chat_id",
            inbox_from=from_bot, inbox_record_id=record_id,
            inbox_display="",
        )

        # GC: 保留 30 min 供 UI 引用, 然后从 registry 移除
        asyncio.create_task(self._gc_task_state(task_id, delay=_TASK_GC_DELAY_SEC))

    def _assemble_done_prompt(
        self, task: _TaskState, done_text: str, done_label: str,
    ) -> str:
        """组装多阶段任务的总结 prompt 给 Claude."""
        now = datetime.now(timezone.utc)
        lines = [
            f"# 多阶段任务完成 — {task.task_name}",
            "",
            f"由 `{task.worker_bot}` 执行 | task_id=`{task.task_id}`",
            f"开始: {task.kickoff_at.isoformat(timespec='seconds')}",
            f"结束: {now.isoformat(timespec='seconds')}",
            f"完成标签: {done_label or '(unspecified)'}",
            "",
            f"## 过程回顾 (共 {len(task.progress_buffer)} 个阶段)",
            "",
        ]
        for b in task.progress_buffer:
            lines.extend([
                f"### 阶段 {b['seq']}: {b['label'] or '(无标签)'}",
                f"_{b['ts'].isoformat(timespec='seconds')}_",
                "",
                b["content"],
                "",
            ])
        lines.extend([
            "## 最终结论",
            "",
            done_text,
            "",
            "---",
            "请基于以上完整过程给我综合分析与下一步建议。",
        ])
        return "\n".join(lines)

    async def _gc_task_state(self, task_id: str, delay: float):
        """延迟清 _task_registry 条目, 释放内存."""
        try:
            await asyncio.sleep(delay)
            task = self._task_registry.pop(task_id, None)
            if task:
                log.info(
                    f"Task state GCed: id={task_id} name={task.task_name!r}"
                )
        except asyncio.CancelledError:
            pass

    def _watchdog_select(self, now: datetime) -> list["_TaskState"]:
        """挑出这一轮该报警的 task（顺带把超龄的停掉）。

        抽成独立方法是为了能直接测：ticker 本体是个带 sleep 的无限循环，测试里
        跑不了，而**判定规则**恰恰是这里最容易写错的部分。测试照抄一份判定
        等于测了个不存在的系统。

        防 spam 按 **task** 计，不按 fire 时刻计。老逻辑用一个全局
        `_last_watchdog_fired_at`，要求「上次 fire 之后又有新 inbox activity」
        才允许再 fire —— 但那个 activity 可以来自**完全无关的**消息。
        2026-08-08 实测：10:41 报了一次 7205ecb3，10:59 一条发给别人的 cron
        回执刷新了时钟，11:10 同一条 task 又报一次，内容一字不差。只要 fleet
        偶尔有点流量，一条漏发 done 的 task 就能永远报下去。

        报警的价值在于「告诉你一件你还不知道的事」。同一条 task 没有新进展
        就没有新信息，报第二次纯属噪音。
        """
        for t in self._task_registry.values():
            if (t.status == "active"
                    and (now - t.kickoff_at).total_seconds() > _TASK_MAX_AGE_SEC):
                t.status = "timeout"
                log.warning(
                    f"Task tracking abandoned (no done in {_TASK_MAX_AGE_SEC}s): "
                    f"id={t.task_id} name={t.task_name!r} worker={t.worker_bot}"
                )
        return [
            t for t in self._task_registry.values()
            if t.status == "active"
            and (t.alerted_at is None or t.last_update_at > t.alerted_at)
        ]

    async def _global_watchdog_ticker(self) -> None:
        """V22: 全局看门狗 — 把整个 fleet 当一个 bot 处理.

        Chris 设计核心: 只要 fleet 里**任何** bot 还在发 inbox 消息, 全局
        activity 时间被刷新, 不算超时. **全 fleet 都静默** + 还有 active task
        没 done → 报警让 jarvis 自查谁挂了.

        条件 fire:
          1. _task_registry 还有 status='active' 的 task (有派出去的活)
          2. (now - _last_inbox_activity_at) > _GLOBAL_INBOX_SILENCE_TIMEOUT_SEC
          3. 这些 task 里**至少有一条还没被报过**, 或报过之后又收到了新进展
             (防 spam 按 task 计, 不按 fire 时刻计 —— 理由见下面代码里的注释)

        另有硬上限 _TASK_MAX_AGE_SEC: 超时的 task 标 timeout 停止跟踪, 免得
        一条漏发 done 的 task 在 registry 里活到进程重启。

        Fire 行为:
          - 不撤主卡 (让 jarvis 自己看 active task 清单当诊断 anchor)
          - 不标 task status=timeout (chris: 不 prejudge, 让 jarvis 判断)
          - 按 chat_id 分组, 每组派 1 个 self-diagnose turn (带 active task 清单)

        与 V20/V21 区别: V20/V21 是 per-task 计时 (last_update_at), V22 是
        fleet 维度 (last_inbox_activity_at). 副作用: 1 bot 挂 + 别的 bot 还活
        时 V22 不 fire (符合 chris 直觉: 多 bot 派活时只要有 reply 就先处理那个,
        全静默才报警).
        """
        log.info(
            f"Global watchdog ticker started: tick={_GLOBAL_WATCHDOG_TICK_SEC}s "
            f"silence_timeout={_GLOBAL_INBOX_SILENCE_TIMEOUT_SEC}s"
        )
        while True:
            try:
                await asyncio.sleep(_GLOBAL_WATCHDOG_TICK_SEC)
            except asyncio.CancelledError:
                log.info("Global watchdog ticker cancelled")
                return

            try:
                now = datetime.now(timezone.utc)

                fresh = self._watchdog_select(now)
                if not fresh:
                    continue

                if not self._last_inbox_activity_at:
                    continue  # 没收过 inbox 消息

                silent_for = (now - self._last_inbox_activity_at).total_seconds()
                if silent_for < _GLOBAL_INBOX_SILENCE_TIMEOUT_SEC:
                    continue

                log.warning(
                    f"Global watchdog fire: fleet silent {silent_for:.0f}s, "
                    f"{len(fresh)} unreported task(s): "
                    f"{[t.task_id for t in fresh]}"
                )
                for t in fresh:
                    t.alerted_at = now

                # 按 chat_id 分组 (不同 chat 不合并 self-diagnose turn)
                by_chat: dict[str, list[_TaskState]] = {}
                for t in fresh:
                    chat = t.chat_id or self._resolve_task_chat(t.worker_bot)
                    if chat:
                        by_chat.setdefault(chat, []).append(t)

                for chat_id, tasks in by_chat.items():
                    asyncio.create_task(
                        self._fire_global_watchdog(chat_id, tasks, silent_for)
                    )
            except Exception as e:
                log.error(f"Watchdog ticker iteration failed: {e}", exc_info=True)

    def _heartbeat_ages(self, workers: list[str]) -> dict[str, float | None]:
        """每个 worker 的心跳距今多少秒。查不到给 `None`。

        **阻塞调用**（Firestore 同步客户端），调用方负责丢进 executor。
        """
        from closecrab.constants import FIRESTORE_DATABASE, FIRESTORE_PROJECT
        from google.cloud import firestore

        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        now = datetime.now(timezone.utc).timestamp()
        out: dict[str, float | None] = {}
        for w in workers:
            try:
                d = db.collection("registry").document(w).get()
                ls = (d.to_dict() or {}).get("last_seen") if d.exists else None
                if ls is None:
                    out[w] = None
                elif hasattr(ls, "timestamp"):
                    out[w] = now - ls.timestamp()
                else:
                    out[w] = now - float(ls)
            except Exception:       # noqa: BLE001
                # 单个查不到不该让整条报警失败 —— 它落进 unknown 那一档，
                # 文案里会如实写「查不到」。
                out[w] = None
        return out

    async def _fire_global_watchdog(
        self, chat_id: str, tasks: list[_TaskState], silent_for: float,
    ) -> None:
        """V22: 全 fleet 静默 → 派 jarvis 自查 turn. 不撤主卡, 让 jarvis 看清单."""
        now = datetime.now(timezone.utc)
        silent_min = silent_for / 60
        worker_set = sorted({t.worker_bot for t in tasks})

        # ⭐ **先分清是「挂了」还是「活干完没闭环」，再决定怎么说。**
        #
        #    这两种情况同时满足 fire 条件（有 active task ＋ 全 fleet 静默），
        #    原来的文案都说「大概率有 worker 挂了」。tommy 2026-09-20 连着
        #    两次被叫起来，两次都得手动跑 registry ＋ 翻日志排除，两次都是
        #    后者。**假警报的代价不是浪费一次诊断，是把真警报变得不可信。**
        #
        #    判据就是它每次手动查的那个：registry 的心跳。挪到报警之前。
        from closecrab.core.fleet_health import advice, classify_silence, headline
        try:
            ago = await asyncio.get_running_loop().run_in_executor(
                None, self._heartbeat_ages, worker_set)
        except Exception as e:      # noqa: BLE001
            # 查不到心跳**不能不报** —— 宁可退回旧文案，也不能把一次可能是
            # 真故障的静默吞掉。
            log.warning(f"Watchdog 查心跳失败，退回不分类的文案: {e}")
            ago = {w: None for w in worker_set}
        verdict = classify_silence(ago)

        lines = [
            headline(verdict, len(tasks), silent_min),
            "",
            f"派出去的 **{len(tasks)} 个任务** 都还没收到 done，"
            f"而且 fleet 里**任何 bot** 都没在最近 {silent_min:.0f} min 发消息回来。",
            "",
            f"涉及 worker: {', '.join(f'`{w}`' for w in worker_set)}",
            "",
            "## 还在等的任务清单",
            "",
        ]
        for t in tasks:
            elapsed_min = (now - t.kickoff_at).total_seconds() / 60
            last_update_min = (now - t.last_update_at).total_seconds() / 60
            prog_summary = ", ".join(
                f"seq{b['seq']}({b.get('label') or '?'})"
                for b in t.progress_buffer
            ) or "无"
            lines.extend([
                f"### {t.task_name}",
                f"- worker: `{t.worker_bot}` | task_id: `{t.task_id}`",
                f"- 派活: {t.kickoff_at.isoformat(timespec='seconds')} "
                f"({elapsed_min:.1f} min 前)",
                f"- 最后更新: {t.last_update_at.isoformat(timespec='seconds')} "
                f"({last_update_min:.1f} min 前)",
                f"- 已收 progress ({len(t.progress_buffer)} 个): {prog_summary}",
                "",
            ])
        lines.extend([
            "## 建议下一步",
            "",
        ])
        lines.extend(advice(verdict, [t.task_id for t in tasks]))
        lines.append("")
        if verdict.needs_rescue and len(worker_set) > 1:
            lines.append(
                f"⚠️ **{len(worker_set)} 个 worker 都静默** — 可能是共享基础设施问题 "
                f"(host 死 / OpenClaw Gateway port 18789 死 / Anthropic API 全 region 5xx). "
                f"先查 host 级 (ps + uptime + Gateway 18789), 再 per-worker 排查."
            )
        else:
            wb = worker_set[0]
            lines.append(
                f"请主动诊断 `{wb}`: 查进程 (ps aux), 查最近日志 "
                f"(~/.claude/closecrab/{wb}/bot.log), 必要时重启它. "
                f"如果是远程 bot 通过 SSH 查."
            )

        prompt = "\n".join(lines)
        anchor_task_id = tasks[0].task_id
        try:
            await self._execute_task(
                task_id=f"watchdog-fleet-{anchor_task_id}-{int(now.timestamp())}",
                summary=prompt,
                description="",
                chat_id=chat_id, id_type="chat_id",
                inbox_from="",
                inbox_record_id="",
            )
        except Exception as e:
            log.error(f"Global watchdog self-diagnose failed: {e}", exc_info=True)

    def _route_card_answer_as_message(self, open_id: str, answer: str):
        """将卡片按钮答案作为新用户消息路由到 bot core。"""
        if not self._loop:
            return
        chat_id = self._user_chats.get(open_id)
        if not chat_id:
            log.warning(f"Card answer routing: no chat_id for {open_id}")
            return

        async def _handle():
            _start = asyncio.get_running_loop().time()
            _last_prog = [0.0]
            _prog_history: list = []
            _card_id: list = [None]

            async def _on_progress(text: str):
                now = asyncio.get_running_loop().time()
                if now - _last_prog[0] < _get_progress_throttle():
                    return
                _last_prog[0] = now
                formatted = _format_progress(text)
                card = self._build_progress_card(
                    current_action=formatted,
                    history=_prog_history,
                    elapsed=now - _start,
                    usage=self._core.get_context_usage(open_id) or {},
                )
                if _card_id[0]:
                    try:
                        ok = await self._async_update_card(_card_id[0], card)
                        if ok:
                            _prog_history.append(formatted)
                    except Exception:
                        pass  # 更新失败就跳过，不删旧发新
                    return
                # 首次发送
                try:
                    _card_id[0] = await self._async_send_card_with_id(chat_id, card)
                    _prog_history.append(formatted)
                except Exception:
                    pass

            reply_fn_local = lambda text: self._send_long(chat_id, text)

            metadata = {
                "chat_id": chat_id,
                "on_progress": _on_progress,
                "on_input_needed": self._make_input_callback(chat_id, open_id),
                "on_log": None,
            }
            # 卡片按钮答案跟随用户当前模式, 保持标签对称
            _tag = "voice" if open_id in self._text_voice_mode_users else "text"
            msg = UnifiedMessage(
                channel_type="feishu",
                user_id=open_id,
                content=f"[channel: {_tag}]\n{answer}",
                reply=reply_fn_local,
                metadata=metadata,
            )

            # 发送 progress card
            init_card = self._build_progress_card(
                current_action="🧠 思考中...",
                history=[],
                elapsed=0,
                usage=self._core.get_context_usage(open_id) or {},
            )
            _card_id[0] = await self._async_send_card_with_id(chat_id, init_card)

            try:
                result = await self._core.handle_message(msg)
            except Exception as e:
                log.error(f"Card answer handling error: {e}", exc_info=True)
                if _card_id[0]:
                    try:
                        error_card = self._build_error_card(str(e), "处理卡片选择时发生异常")
                        await self._async_update_card(_card_id[0], error_card)
                    except Exception:
                        pass
                return

            # 删除 progress card
            if _card_id[0]:
                try:
                    await self._async_delete_message(_card_id[0])
                except Exception:
                    pass

            if is_control_reply(result):
                # 播放口令：只发文字，不进 TTS（见 _handle_message_async 同名分支）
                await self._send_long(chat_id, str(result))
                if open_id == self._core.session_key() and chat_id == self._owner_chat(open_id):
                    await self._fanout("reply", str(result), origin="feishu", user_key=open_id)
                self._kick_voice_progress(result, open_id, chat_id)
            elif result:
                raw_result = result
                result, voice_file = self._extract_voice_file(result)
                result, voice_text = self._extract_voice_summary(result)
                await self._send_long(chat_id, result)
                if voice_file:
                    asyncio.create_task(self._send_voice_file(chat_id, voice_file))
                # 语音模式的用户点卡片按钮回答，回复也要整段念出来 —— 跟文字主路径同一条规则。
                # 原来这里只念 <voice-summary>，语音模式下回复里没有这个标签，于是点完按钮就没声音了
                # （Chris 2026-10-06：「为啥不输出音频呢」）。念交给 BotCore（第 3 步）。
                asyncio.create_task(self._core.speak_reply(
                    msg, raw_result,
                    speech=SPEECH_VOICE if open_id in self._text_voice_mode_users else SPEECH_SUMMARY))
                await self._send_ask_options_card(chat_id, open_id)

        asyncio.run_coroutine_threadsafe(_handle(), self._loop)

    async def _run_voice_message_with_card(
        self,
        chat_id: str,
        user_key: str,
        content: str,
        on_input_needed_cb=None,
        on_tool_use_cb=None,
        on_voice_opening_text_cb=None,
    ) -> str:
        """voice 路径专用: 跑 worker 时挂上和文本路径一样的小螃蟹进度卡片。

        文本路径 _handle_message_async 里那一坨 progress card lifecycle (建初
        始卡 → on_progress/on_tui_step 缓存 → _card_update_loop 每 N 秒动画
        合并刷新 → 关闭卡片) 是 voice 用户最关心的"我没死"反馈, 但 voice
        路径之前直接调 _core.handle_message 跳过了它。这个 helper 把那段
        生命周期搬到这里, voice 的 _do_feishu_side 调它就好。

        关键约束:
          - 必须在 feishu loop 里被 await (voice 用 _cross_loop 跨过来)。所有
            _async_send_card / _async_update_card 走的是 feishu loop 的 executor。
          - 不发回复消息; 不剥 voice tag; raw result 原样返回。voice 自己负责
            strip_voice_summary_and_file + 推飞书 + TTS。
          - on_input_needed_cb 由 voice 用 _make_input_callback 提前构造好传入,
            helper 不重新构造 (保留现有 ExitPlanMode/AskUserQuestion 卡片审批)。

        刻意复制 _handle_message_async 里的 card 段落, 不抽公共 helper —
        文本/inbox/voice 三处 lifecycle 微妙差异 (是否走 stop/cmd/team-msg/
        echo) 难以一刀切, 强统一会引入回归。等三处都稳定再 refactor。
        """
        _start_time = asyncio.get_running_loop().time()
        _progress_card_id: list = [None]
        _anim_task: list = [None]

        # ── Living Progress Card (unified update loop) ──
        _progress_history: list = []
        _pending_action: list = ["🧠 思考中..."]  # 缓存当前 action 文本
        _pending_tui: list = [None]                # TUI 模式优先 (lines 列表)
        _card_dirty = [True]

        def _get_usage_info() -> dict:
            try:
                return self._core.get_context_usage(user_key) or {}
            except Exception:
                return {}

        async def on_progress(text: str):
            formatted = _format_progress(text)
            _pending_action[0] = formatted
            _pending_tui[0] = None
            _card_dirty[0] = True

        async def on_tui_step(lines: list):
            _pending_tui[0] = lines
            _card_dirty[0] = True

        # voice 也接日志频道 (跟文本路径一致)
        _log = self._log_buffer

        async def on_log(text: str):
            if _log:
                await _log.add(text)

        # 卡片更新循环 (节流统一出口, 避免高频 API)
        _anim_frame = [0]
        _tip_idx = [random.randint(0, len(_WITTY_TIPS) - 1)]
        _tip_counter = [0]

        async def _card_update_loop():
            try:
                while True:
                    await asyncio.sleep(_get_progress_throttle())
                    if not _progress_card_id[0]:
                        continue

                    _anim_frame[0] = (_anim_frame[0] + 1) % len(_CRAB_FRAMES)
                    _tip_counter[0] += 1
                    if _tip_counter[0] >= _TIP_CHANGE_EVERY:
                        _tip_counter[0] = 0
                        _tip_idx[0] = random.randint(0, len(_WITTY_TIPS) - 1)

                    now = asyncio.get_running_loop().time()
                    elapsed = now - _start_time
                    header = _make_header(_CRAB_FRAMES[_anim_frame[0]], _tip_idx[0])

                    # TUI 模式 > progress 模式
                    if _pending_tui[0] is not None:
                        lines = _pending_tui[0]
                        display = lines[-20:] if len(lines) > 20 else lines
                        history = display[:-1] if len(display) > 1 else []
                        current = display[-1] if display else "🧠 思考中..."
                    else:
                        history = _progress_history
                        current = _pending_action[0]

                    card = self._build_progress_card(
                        current_action=current,
                        history=history,
                        elapsed=elapsed,
                        header_text=header,
                        usage=_get_usage_info(),
                    )

                    # 把当前 action 提交到 history
                    if _card_dirty[0] and _pending_tui[0] is None:
                        action = _pending_action[0]
                        if action != "🧠 思考中..." and (
                            not _progress_history or _progress_history[-1] != action
                        ):
                            _progress_history.append(action)
                            if len(_progress_history) > 20:
                                _progress_history[:] = _progress_history[-20:]

                    _card_dirty[0] = False

                    try:
                        # 10s timeout（防 PatchCard API hang 让 loop 卡死）
                        await asyncio.wait_for(
                            self._async_update_card(_progress_card_id[0], card),
                            timeout=10,
                        )
                    except Exception:
                        pass
            except asyncio.CancelledError:
                pass

        # BotCore.handle_message 不会主动调 reply, voice 自己发, 这里 noop
        async def _noop_reply(_text: str):
            pass

        content_with_override = "[channel: voice]\n" + content

        metadata = {
            "chat_id": chat_id,
            "from_voice": True,
            "on_progress": on_progress,
            "on_tui_step": on_tui_step,
            "on_input_needed": on_input_needed_cb,
            "on_log": on_log if _log else None,
            "on_tool_use": on_tool_use_cb,
            "on_voice_opening_text": on_voice_opening_text_cb,
        }
        msg = UnifiedMessage(
            channel_type="feishu",
            user_id=user_key,
            content=content_with_override,
            reply=_noop_reply,
            metadata=metadata,
        )

        # 发送初始 progress card
        init_card = self._build_progress_card(
            current_action="🧠 思考中...",
            history=[],
            elapsed=0,
            header_text=_make_header(_CRAB_FRAMES[0], random.randint(0, len(_WITTY_TIPS) - 1)),
            usage=self._core.get_context_usage(user_key) or {},
        )
        _progress_card_id[0] = await self._async_send_card_with_id(chat_id, init_card)

        # 启动更新循环
        _anim_task[0] = asyncio.create_task(_card_update_loop())

        try:
            result = await self._core.handle_message(msg)
        except Exception as e:
            log.error(f"_run_voice_message_with_card worker failed: {e}", exc_info=True)
            result = "嗯抱歉,我这边出了点问题。"
        finally:
            # 停止更新循环
            if _anim_task[0]:
                _anim_task[0].cancel()
                try:
                    await _anim_task[0]
                except (asyncio.CancelledError, Exception):
                    pass
            # 删除 progress card（失败 fallback 到 ✅ 完成态）
            await self._finalize_progress_card(_progress_card_id[0], log_context="voice")

        return result or ""

    async def _parse_single_message_content(self, message) -> str:
        """解析单条消息内容（文本、语音、图片、视频、附件、富文本、位置）。"""
        msg_type = getattr(message, "message_type", "") or ""
        chat_id = getattr(message, "chat_id", "") or ""
        content = ""
        if msg_type == "text":
            try:
                content_json = json.loads(message.content)
                content = content_json.get("text", "")
            except (json.JSONDecodeError, TypeError):
                content = message.content or ""
            # 去掉 @bot 的 mention 占位符
            if message.mentions:
                for m in message.mentions:
                    if m.key:
                        content = content.replace(m.key, "").strip()

        elif msg_type == "audio":
            # 只有后端模型原生吃音频（Gemini）才透传附件；dsh 挂 Claude 时
            # 透传会让 read_multimodal 失败，必须退回 STT。
            if self._core and self._core.supports_native_audio():
                file_info = await self._download_attachment(message)
                if file_info:
                    path, fname = file_info
                    content = f"[Attached file: {fname} (saved at {path})]"
                else:
                    if chat_id:
                        await self._async_send_text(chat_id, "⚠️ 音频下载失败")
                    return ""
            else:
                # 传统 worker：下载并 STT
                voice_text = await self._process_audio(message)
                if voice_text is None:
                    if chat_id:
                        await self._async_send_text(chat_id, "🎤 没听到声音（这段语音里没有清晰的人声）")
                    return ""
                if voice_text:
                    if chat_id:
                        await self._async_send_text(chat_id, f"🎤 语音识别: {voice_text}")
                    content = voice_text
                else:
                    if chat_id:
                        await self._async_send_text(chat_id, "⚠️ 语音识别失败")
                    return ""

        elif msg_type in ("file", "image", "media"):
            # 文件、图片或视频附件：下载到 /tmp
            file_info = await self._download_attachment(message)
            if file_info:
                path, fname = file_info
                content = f"[Attached file: {fname} (saved at {path})]"
                is_av = msg_type == "media" or Path(fname).suffix.lower() in (
                    ".ogg", ".mp3", ".wav", ".m4a", ".flac", ".aac",
                    ".mp4", ".webm", ".mov",
                )
                if is_av and self._core and \
                        not self._core.supports_native_audio():
                    content += (
                        " [NOTE: the current backbone model has no native "
                        "audio/video understanding — do NOT call "
                        "read_multimodal on this file; tell the user the "
                        "backend must be switched to a Gemini model first.]"
                    )
            else:
                if chat_id:
                    await self._async_send_text(chat_id, "⚠️ 附件下载失败")
                return ""

        elif msg_type == "post":
            # 富文本消息（图文混合、带格式文本等）
            try:
                post_json = json.loads(message.content) if message.content else {}
                # 飞书 post 有 locale 包装: {"zh_cn": {"title": ..., "content": [...]}}
                post_body = None
                for locale in ("zh_cn", "en_us", "ja_jp"):
                    if locale in post_json:
                        post_body = post_json[locale]
                        break
                if not post_body and "content" in post_json:
                    post_body = post_json  # 无 locale 包装

                if not post_body:
                    content = "(无法解析富文本消息)"
                else:
                    text_parts = []
                    image_keys = []
                    title = post_body.get("title", "")
                    if title:
                        text_parts.append(title)

                    for paragraph in post_body.get("content", []):
                        para_texts = []
                        for elem in paragraph:
                            tag = elem.get("tag", "")
                            if tag == "text":
                                para_texts.append(elem.get("text", ""))
                            elif tag == "a":
                                link_text = elem.get("text", "")
                                href = elem.get("href", "")
                                para_texts.append(f"{link_text}({href})" if href else link_text)
                            elif tag == "at":
                                # 跳过 @bot 自身
                                uid = elem.get("user_id", "")
                                if uid != self._bot_open_id:
                                    para_texts.append(elem.get("text", f"@{uid}"))
                            elif tag == "img":
                                key = elem.get("image_key", "")
                                if key:
                                    image_keys.append(key)
                        if para_texts:
                            text_parts.append("".join(para_texts))

                    # 下载嵌入的图片
                    for img_key in image_keys:
                        file_info = await self._download_resource_by_key(
                            message.message_id, img_key, "image", ".jpg",
                        )
                        if file_info:
                            path, fname = file_info
                            text_parts.append(f"[Attached image: {fname} (saved at {path})]")
                        else:
                            text_parts.append(f"[Failed to download image: {img_key}]")

                    content = "\n".join(text_parts)
            except Exception as e:
                log.error(f"Post message parse failed: {e}", exc_info=True)
                content = "(富文本消息解析失败)"

            # 去掉 @bot 的 mention 占位符
            if message.mentions:
                for m in message.mentions:
                    if m.key:
                        content = content.replace(m.key, "").strip()

        elif msg_type == "location":
            try:
                loc_data = json.loads(message.content)
                lat = loc_data.get("latitude", "")
                lon = loc_data.get("longitude", "")
                name = loc_data.get("name", "")
                addr = loc_data.get("address", "")
                content = f"[用户分享了位置] {name} {addr} (lat={lat}, lon={lon})"
                log.info(f"Location message: {content}")
            except Exception as e:
                log.warning(f"Location parse failed: {e}")
                content = "(位置消息解析失败)"

        else:
            log.info(f"Unsupported msg_type: {msg_type}")
            return ""

        return content

    async def _handle_message_async(
        self,
        data: P2ImMessageReceiveV1,
        merged_items: Optional[list] = None,
    ):
        """异步处理飞书消息。"""
        try:
            event = data.event
            if not event or not event.message:
                return

            message = event.message
            sender = event.sender

            # 启动守护：on_channel_ready 前收到的消息回复提示
            if not self._ready:
                chat_id = message.chat_id
                if chat_id:
                    try:
                        await self._async_send_text(chat_id, f"⏳ {self._bot_name} 正在启动，请稍后再试～")
                    except Exception:
                        pass
                return

            # 解析基本信息
            chat_id = message.chat_id
            chat_type = message.chat_type  # "p2p" (私聊) or "group" (群聊)
            msg_type = message.message_type  # "text", "audio", "file", etc.
            message_id = message.message_id
            sender_open_id = sender.sender_id.open_id if sender and sender.sender_id else ""
            sender_type = sender.sender_type if sender else ""  # "user" or "app"

            log.info(f"MSG: sender={sender_open_id} type={sender_type} "
                     f"chat={chat_id} chat_type={chat_type} msg_type={msg_type} "
                     f"merged_count={len(merged_items) if merged_items else 1}")

            # 忽略 bot 自身消息
            if sender_open_id == self._bot_open_id:
                return

            # Team bot 消息处理
            is_team_msg = False
            if sender_type == "app" and sender_open_id in self._known_team_bots:
                # 检查是否 @了自己
                mentions = message.mentions or []
                mentioned_self = any(
                    m.id and m.id.open_id == self._bot_open_id
                    for m in mentions
                )
                if mentioned_self:
                    is_team_msg = True
                    log.info(f"TEAM MSG from bot {sender_open_id}")
                else:
                    return  # 未知 bot 或没 @自己
            elif sender_type == "app":
                return  # 其他 bot 消息忽略

            # 鉴权
            if not is_team_msg and self._allowed_open_ids:
                if sender_open_id not in self._allowed_open_ids:
                    # P2-1: 用户撤回原消息时不应 silent fail，fallback 到顶层 send
                    self._reply_text(
                        message_id,
                        "You are not authorized to use this bot.",
                        fallback_chat_id=chat_id,
                    )
                    log.warning(f"Unauthorized: {sender_open_id}")
                    return

            # 群聊需要 @bot 或在 auto_respond_chats 中
            is_mentioned = False
            if merged_items:
                is_mentioned = any(
                    any(m.id and m.id.open_id == self._bot_open_id for m in (it.event.message.mentions or []))
                    for it in merged_items if it.event and it.event.message
                )
            elif message.mentions:
                is_mentioned = any(
                    m.id and m.id.open_id == self._bot_open_id
                    for m in message.mentions
                )

            is_auto_chat = chat_id in self._auto_respond_chats

            if not is_team_msg and chat_type == "group" and not is_mentioned and not is_auto_chat:
                return

            # ── barge-in：**只在用户真的开口时**才掐掉正在念的 ──────────────
            # 语音通话那条路早就有 barge-in（`livekit_io.py` 里 CloseCrabLLM
            # flush 时调），但飞书语音消息走的是 STT → BotCore 这条，一路上没有
            # 任何地方碰得到 TTS 队列。而队列里的 reply 是**永不过期**的
            # （`discord_voice_sidecar.py` 里 `is_reply` 那个判断），于是上一轮
            # 的回复会一直排着，等这一轮说完才轮到它播 —— 听感就是「永远慢一拍」。
            # 只对真人私聊触发：群里别人说话不该掐掉正在念给本人听的内容。
            #
            # ⛔⛔ 2026-09-17 现场报的 bug：**打字也被当成了抢麦。**
            #   原来的判据是「私聊里用户发了消息」，没有区分他是用嘴还是用手。
            #   于是上一轮的正式回复正念到一半，用户在飞书里敲一行字，
            #   那一段语音就被当场掐断 —— 而他压根没开口，两个通道根本不冲突。
            #   现场原话：「这东西得排队输出，你不能把上一个正在输出的突然给停。」
            #
            # ⭐⭐⭐ 判据：**barge-in 的触发条件是「同一个通道被抢占」，
            #   不是「有新输入进来」。** 用嘴抢麦 → 该停；用手打字 → 该排队。
            #   ⭐ 排队这条链本来就是通的（单 consumer ＋ `wait_playout`），
            #     所以这里只要**不去掐它**，队列自己会把两段前后串好。
            #
            # ⚠️ 合并消息（同时发了语音和图）里只要有一条是语音，就算开口。
            if should_barge_in(sender_type, chat_type, msg_type, merged_items):
                try:
                    from ..voice.bot_voice_client import get_client
                    get_client().interrupt(f"feishu:{msg_type}", queue="all")
                except Exception:
                    log.debug("barge-in 失败（语音栈可能没起）", exc_info=True)
            elif sender_type == "user" and chat_type == "p2p":
                log.info("不 barge-in：用户是打字不是开口（msg_type=%s）—— "
                         "让上一段念完，这一轮排在它后面", msg_type)

            # 解析消息内容（单条或合并多模态消息）
            if merged_items:
                extracted_parts = []
                for it in merged_items:
                    if it.event and it.event.message:
                        part = await self._parse_single_message_content(it.event.message)
                        if part:
                            extracted_parts.append(part)
                content = "\n\n".join(extracted_parts)
            else:
                content = await self._parse_single_message_content(message)

            if not content:
                return

            # 引用消息处理: 飞书 message.parent_id 标记 chris 在引用某条原消息.
            # 拉原消息内容 prepend 到 content, 让 Worker 看到完整上下文. 没这段
            # Worker 只看到 user 当前文字, 不知道在问哪条消息 → 答非所问.
            parent_id = getattr(message, "parent_id", "") or ""
            if parent_id:
                quoted_text = await self._fetch_quoted_message_text(parent_id)
                if quoted_text:
                    # 多行 quoted 每行加 "> " 前缀, 跟 markdown blockquote 一致
                    quoted_block = "\n".join(f"> {line}" for line in quoted_text.split("\n"))
                    content = f"[引用消息]\n{quoted_block}\n\n{content}"
                    log.info(
                        f"Injected quoted message (parent_id={parent_id[:16]}..., "
                        f"quoted_len={len(quoted_text)})"
                    )

            # 提前声明，确保 exception handler 可安全访问
            _progress_card_id: list = [None]
            _anim_task: list = [None]

            # 记录用户活跃 chat（移到 dict 末尾以标记为最近活跃）
            user_key = sender_open_id
            self._user_chats.pop(user_key, None)
            self._user_chats[user_key] = chat_id
            self._save_user_chats()

            # 注入消息来源
            raw_content = content
            if is_team_msg:
                content = f"[Teammate {sender_open_id} 的回复]\n\n{content}"
            else:
                if chat_type == "p2p":
                    content = f"[from: 飞书私聊]\n{content}"
                else:
                    content = f"[from: 飞书群 {chat_id}]\n{content}"

            # 用户暂停着又发来新消息（打字 / App 按住说话 / 点选项都走到这里）⇒ 人回来了：解除暂停、
            # 丢掉停着的和排着的旧段，这一轮的回复照常立刻播（Chris 2026-12-14 22:45 / 22:49）。
            # 不暂停时什么都不做（打字不打断正在念的）；播放口令、单独的急停词不算。
            if sender_type == "user" and chat_type == "p2p" and not is_team_msg:
                try:
                    from ..voice.bot_voice_client import get_client
                    get_client().user_message(raw_content, f"feishu:{msg_type}")
                except Exception:
                    log.debug("解除暂停失败（语音栈可能没起）", exc_info=True)

            # 急刹车 / 文本指令 / 退出词都只看用户自己的正文：外部注入的合成消息（App 打字、
            # 按住说话、Zello）开头带 `[channel: …][当前时间: …][from: …]` 头，不剥的话
            # 「停」「/restart」的第一个词是 `[channel:`，一个都认不出。飞书原生消息没有这串头，不受影响。
            # team 消息不剥（bot 间派活里一句带头的「停」不该急停）。
            _ctl_header, _ctl_body = ("", raw_content.strip()) if is_team_msg \
                else split_channel_header(raw_content)

            # 急刹车
            is_stop, rest_content = _extract_stop_and_rest(_ctl_body)
            if is_stop:
                pending = self._pending_input.get(user_key)
                if pending and not pending.done():
                    pending.cancel()
                interrupted = await self._core.interrupt_worker(user_key)
                if interrupted:
                    await self._async_send_text(chat_id, "⏹ 已中断。")
                    if rest_content:
                        _ctl_body = rest_content
                        # 注入消息的那串头接回去（跟没急停时交给模型的格式一样）
                        rest_content = _ctl_header + rest_content
                        if is_team_msg:
                            content = f"[Teammate {sender_open_id} 的回复]\n\n{rest_content}"
                        elif chat_type == "p2p":
                            content = f"[from: 飞书私聊]\n{rest_content}"
                        else:
                            content = f"[from: 飞书群 {chat_id}]\n{rest_content}"
                        raw_content = rest_content
                    else:
                        return

            # 交互式工具回复拦截（用原始内容，不带 [from:] 前缀）
            pending = self._pending_input.get(user_key)
            if pending and not pending.done():
                pending.set_result(raw_content)
                log.info(f"Interactive input fulfilled: {raw_content[:80]}")
                return

            # 文本指令处理
            cmd = _ctl_body.split()[0].lower() if _ctl_body else ""
            if cmd in _TEXT_COMMANDS:
                arg = _ctl_body[len(cmd):].strip()
                await self._handle_text_command(cmd, user_key, chat_id, message_id, arg)
                return

            # 退出命令
            if _ctl_body.lower() in ("exit", "quit", "bye", "退出", "结束"):
                result = await self._core.end_session(user_key)
                await self._async_send_text(chat_id, result or "Session ended.")
                return

            # 文字 voice mode 开关 (per-user 状态, 持久化到 Firestore, 跨重启保持)
            # 去尾标点 (中英文句号/感叹号/问号/逗号), 用户语音转写常带终标点
            normalized = raw_content.strip().lower().rstrip("。.!！?？,，")
            # typo 容错: "语音" 常被打成 "语言"
            if normalized in (
                "开启语音模式", "开启语言模式",
                "/voice-mode-on", "/voice-on",
            ):
                self._text_voice_mode_users.add(user_key)
                self._persist_voice_mode_users()
                await self._async_send_text(
                    chat_id,
                    "🎤 已开启语音模式。后续回复用口语风格 + 情绪标签, "
                    "整段合成一条语音消息给你。说\"关闭语音模式\"恢复正常。",
                )
                return
            if normalized in (
                "关闭语音模式", "关闭语言模式",
                "/voice-mode-off", "/voice-off",
            ):
                self._text_voice_mode_users.discard(user_key)
                self._persist_voice_mode_users()
                await self._async_send_text(chat_id, "✅ 已关闭语音模式, 恢复正常回复。")
                return
            # 单说"语音模式" / "语言模式" 当 toggle: 当前关→开, 当前开→关
            if normalized in ("语音模式", "语言模式", "/voice-mode", "/voice"):
                if user_key in self._text_voice_mode_users:
                    self._text_voice_mode_users.discard(user_key)
                    self._persist_voice_mode_users()
                    await self._async_send_text(
                        chat_id, "✅ 已关闭语音模式, 恢复正常回复。",
                    )
                else:
                    self._text_voice_mode_users.add(user_key)
                    self._persist_voice_mode_users()
                    await self._async_send_text(
                        chat_id,
                        "🎤 已开启语音模式。后续回复用口语风格 + 情绪标签, "
                        "整段合成一条语音消息给你。再说\"语音模式\"可关闭。",
                    )
                return

            # 始终注入 channel 标记 (规则在 system prompt 的"交互模式"段), 对称设计:
            # voice mode → [channel: voice] 走口语 + 情绪标签 + TTS;
            # 否则     → [channel: text]  走正常 markdown 文字.
            # 时刻都有标签, 避免"有时有有时无"让模型困惑.
            #
            # 例外: 外部注入、声明了「用嘴说的」的合成消息 (App 按住说话, 见
            # inject_synthetic_text(voice=True)) 自带完整的 [channel: voice] 头,
            # 这里强制语音模式且不再套第二层头 —— 套了第一行就成了 [channel: text]。
            _injected_voice = message_id in self._voice_injected_ids
            self._voice_injected_ids.discard(message_id)
            in_voice_mode = _injected_voice or user_key in self._text_voice_mode_users
            if not _injected_voice:
                _channel_tag = "voice" if in_voice_mode else "text"
                from datetime import datetime, timezone, timedelta
                _hkt = datetime.now(timezone(timedelta(hours=8)))
                _hkt_str = _hkt.strftime("%Y-%m-%d %H:%M HKT")
                content = f"[channel: {_channel_tag}]\n[当前时间: {_hkt_str}]\n" + content

            # 日志
            _log = self._log_buffer
            _start_time = asyncio.get_running_loop().time()
            if _log:
                preview = content[:1800]
                if len(content) > 1800:
                    preview += f"… ({len(content)} chars)"
                asyncio.create_task(
                    _log.send_now(f"📩 **{sender_open_id}** ({chat_type}):\n{preview}")
                )

            # 日志回调
            async def on_log(text: str):
                if _log:
                    await _log.add(text)

            # ── Living Progress Card (unified update loop) ──
            _progress_history: list = []
            # 缓冲区：on_progress / on_tui_step 只写这里，不直接调 API
            _pending_action: list = ["🧠 思考中..."]  # [current_action_text]
            _pending_tui: list = [None]  # [lines] or None
            _pending_reply_text: list = [""]  # [full_accumulated_text] from on_text_chunk
            _card_dirty = [True]  # 首次发送后立即标脏以触发第一帧

            def _get_usage_info() -> dict:
                """获取当前 session 的 usage 信息。"""
                try:
                    return self._core.get_context_usage(user_key) or {}
                except Exception:
                    return {}

            async def on_progress(text: str):
                """只缓存进度文本，不调飞书 API。由 _card_update_loop 统一刷新。"""
                formatted = _format_progress(text)
                _pending_action[0] = formatted
                _pending_tui[0] = None  # progress 模式优先于 tui 模式
                _card_dirty[0] = True

            async def on_tui_step(lines: list[str]):
                """只缓存 TUI 行，不调飞书 API。由 _card_update_loop 统一刷新。"""
                _pending_tui[0] = lines
                _card_dirty[0] = True

            async def on_text_chunk(delta: str, full: str):
                """流式 LLM text 累积回调。只写缓冲区，由 _card_update_loop 统一刷新。

                full = 本次 send() 内所有 assistant turn 的 text 拼接。每来一段就
                整体替换缓冲区（不做 append，由 worker 维护累积），让 progress card
                在原地展示"打字机式"逐段填充的回复。
                """
                # `<display>` 标签不显示（内容留着）；最终卡片拿的是 BotCore 剥好的那份
                from ..core.display_tags import strip_tags as _strip_display
                _pending_reply_text[0] = _strip_display(full or "")
                _card_dirty[0] = True

            # 交互式工具回调
            async def on_input_needed(info: dict) -> Optional[str]:
                tool = info.get("tool", "")
                inp = info.get("input", {})

                # 尝试用卡片（ExitPlanMode 和 AskUserQuestion）
                # 卡片 envelope 签名：锁定 only user_key 在 only chat_id 中
                # 的本次对话能点。chat_type ("p2p"|"group") 用于额外校验。
                if tool == "ExitPlanMode":
                    plan_content = inp.get("plan", "")
                    card = self._build_plan_approval_card(
                        plan_content,
                        expected_user_open_id=user_key,
                        expected_chat_id=chat_id,
                        expected_chat_type=chat_type,
                    )
                    self._last_interactive_card[user_key] = card
                    await self._async_send_card(chat_id, card)
                elif tool == "AskUserQuestion":
                    card = self._build_ask_question_card(
                        inp,
                        expected_user_open_id=user_key,
                        expected_chat_id=chat_id,
                        expected_chat_type=chat_type,
                    )
                    self._last_interactive_card[user_key] = card
                    await self._async_send_card(chat_id, card)
                else:
                    prompt_text = _format_interactive_prompt(info)
                    await self._async_send_text(chat_id, prompt_text)

                future = asyncio.get_running_loop().create_future()
                self._pending_input[user_key] = future
                try:
                    response = await asyncio.wait_for(future, timeout=300)
                    return response
                except asyncio.TimeoutError:
                    await self._async_send_text(chat_id, "⏰ 等待回复超时（5 分钟），自动继续。")
                    return "继续"
                except asyncio.CancelledError:
                    return None
                finally:
                    self._pending_input.pop(user_key, None)
                    self._last_interactive_card.pop(user_key, None)

            # 回复函数
            async def reply_fn(text: str):
                await self._send_long(chat_id, text)

            # Team 消息路由：用最近活跃用户的 key，保持上下文连贯
            if is_team_msg:
                if self._user_chats:
                    # dict 保持插入顺序，最后一个 key 是最近活跃的
                    user_key = list(self._user_chats.keys())[-1]
                elif self._allowed_open_ids:
                    user_key = next(iter(self._allowed_open_ids))
                else:
                    log.error(f"Team msg from {sender_open_id} but no known users, dropping")
                    return

            # voice mode 中间过程播报（开场白 + 工具提示）2026-12-09 起由 BotCore 念：
            # 它看 metadata["speech"] == "voice" 自己装回调、自己问闸门、自己调 Voice Client，
            # 飞书只在 on_bot_speech 里推 LiveKit broadcast page（路径 B）。见 BotCore._speak_hint。

            # 构造 UnifiedMessage
            metadata = {
                "chat_id": chat_id,
                "on_progress": on_progress,
                "on_tui_step": on_tui_step,
                "on_input_needed": on_input_needed,
                "on_log": on_log if _log else None,
                "on_text_chunk": on_text_chunk,
                # 语音模式标记（BotCore 据此念回复、念中间播报）：语音模式整段念；
                # 否则念 <voice-summary> 或去格式的正文（2026-12-06 起的现行为）。
                "speech": SPEECH_VOICE if in_voice_mode else SPEECH_SUMMARY,
            }
            if is_team_msg:
                metadata["is_team_task"] = True
                metadata["from_bot"] = sender_open_id

            # 主人在私聊里亲手发的（真飞书消息 om_…，不是 App 注入 / inbox / 卡片按钮）→ 同步到 App。
            _mirror = (chat_type == "p2p" and not is_team_msg and bool(raw_content)
                       and str(message_id or "").startswith("om_")
                       and user_key == self._core.session_key())
            # 真人经 inbox 发来的（合成事件）：原话在 inbox 入口已经扇出过了，这里只让回复也同步过去。
            _synth_ids = getattr(self, "_inbox_synth_ids", None) or set()
            _inbox_synth = str(message_id or "") in _synth_ids
            if _inbox_synth:
                _synth_ids.discard(str(message_id))
            if _mirror:
                metadata["display_text"] = raw_content
                metadata["source"] = "feishu"
                metadata["voice"] = msg_type == "audio"
            elif _inbox_synth:
                metadata["source"] = "inbox"
                # 真人经 inbox 发来的：照普通私聊念回复（`speech.is_inbox_turn` 只让 bot 派来的不念）
                metadata["human"] = True
            # bot 回点表情（`<react/>`，App 表情回应第二期）挂到哪：飞书原消息（只认真消息 om_…，
            # `react_to_user` 判）；App 注入的那条带着 App 上那一行的段 id。
            metadata["message_id"] = str(message_id or "")
            _app_line = (getattr(self, "_injected_app_lines", None) or {}).pop(str(message_id or ""), "")
            if _app_line:
                metadata["app_line"] = _app_line
            _app_synth_src = (getattr(self, "_app_synth_sources", None) or {}).pop(str(message_id or ""), "")
            _app_synth = (chat_type == "p2p" and not is_team_msg
                          and (bool(_app_synth_src) or bool(_app_line)
                               or str(message_id or "").startswith("closecrab-app-")))

            msg = UnifiedMessage(
                channel_type="feishu",
                user_id=user_key,
                content=content,
                reply=reply_fn,
                metadata=metadata,
            )
            if _mirror:
                await self._core.mirror_user_message(msg, self)
            # 用户开口了：之前还挂着的推荐答案卡收起按钮（从 app / 通知 / 打字回答都走到这里）。
            await self._close_ask_card(user_key, content)

            # ── 统一卡片更新循环（动画 + 进度合并为单一出口）──
            _anim_frame = [0]
            _tip_idx = [random.randint(0, len(_WITTY_TIPS) - 1)]
            _tip_counter = [0]

            async def _card_update_loop():
                """唯一的卡片更新出口：每 tick 合并动画帧 + 最新进度，发一次 API。"""
                try:
                    while True:
                        await asyncio.sleep(_get_progress_throttle())
                        if not _progress_card_id[0]:
                            continue

                        # 推进动画帧（每 tick 都转）
                        _anim_frame[0] = (_anim_frame[0] + 1) % len(_CRAB_FRAMES)
                        _tip_counter[0] += 1
                        if _tip_counter[0] >= _TIP_CHANGE_EVERY:
                            _tip_counter[0] = 0
                            _tip_idx[0] = random.randint(0, len(_WITTY_TIPS) - 1)

                        now = asyncio.get_running_loop().time()
                        elapsed = now - _start_time
                        header = _make_header(_CRAB_FRAMES[_anim_frame[0]], _tip_idx[0])

                        # 确定当前显示内容：TUI 模式 > progress 模式
                        if _pending_tui[0] is not None:
                            lines = _pending_tui[0]
                            display = lines[-20:] if len(lines) > 20 else lines
                            history = display[:-1] if len(display) > 1 else []
                            current = display[-1] if display else "🧠 思考中..."
                        else:
                            history = _progress_history
                            current = _pending_action[0]

                        card = self._build_progress_card(
                            current_action=current,
                            history=history,
                            elapsed=elapsed,
                            header_text=header,
                            usage=_get_usage_info(),
                            reply_text=_pending_reply_text[0],
                        )

                        # 如果有新进度，先提交到 history（在发 API 之前）
                        if _card_dirty[0] and _pending_tui[0] is None:
                            action = _pending_action[0]
                            if action != "🧠 思考中..." and (not _progress_history or _progress_history[-1] != action):
                                _progress_history.append(action)
                                if len(_progress_history) > 20:
                                    _progress_history[:] = _progress_history[-20:]

                        _card_dirty[0] = False

                        # 唯一的 API 调用点：更新卡片，失败就跳过等下次
                        try:
                            # 10s timeout（防 PatchCard API hang 让 loop 卡死）
                            await asyncio.wait_for(
                                self._async_update_card(_progress_card_id[0], card),
                                timeout=10,
                            )
                        except Exception:
                            pass
                except asyncio.CancelledError:
                    pass

            # 发送初始 Progress Card
            init_card = self._build_progress_card(
                current_action="🧠 思考中...",
                history=[],
                elapsed=0,
                header_text=_make_header(_CRAB_FRAMES[0], random.randint(0, len(_WITTY_TIPS) - 1)),
                usage=self._core.get_context_usage(user_key) or {},
            )
            # 启动统一更新循环 (card_id 为 None 时自动跳过更新)
            _anim_task[0] = asyncio.create_task(_card_update_loop())

            # 进度卡片后台创建，不阻塞 BotCore 调用 (省 ~900ms)
            async def _create_card_bg():
                _progress_card_id[0] = await self._async_send_card_with_id(chat_id, init_card)
            _card_bg_task = asyncio.create_task(_create_card_bg())

            result = await self._core.handle_message(msg)

            # 停止卡片更新循环
            if _anim_task[0]:
                _anim_task[0].cancel()

            # 播放口令（暂停/后退…）：BotCore 毫秒级直接返回，**只发文字不出声** ——
            # 新合成的回执会把刚暂停的播放顶掉。进度卡是后台建的，这时多半还没建好，
            # 得等它建完再删，否则会留下一张永远「思考中」的卡。
            if is_control_reply(result):
                try:
                    await asyncio.wait_for(_card_bg_task, timeout=10)
                except Exception:
                    pass
                await self._finalize_progress_card(
                    _progress_card_id[0], log_context="playback-cmd",
                )
                await reply_fn(str(result))
                # ControlReply 绝不进 TTS / 播放器（不会发 ccr-），必须把文字回执显式同步到 App
                # （特别是从 App 注入或 feishu_link=off 时，否则 App 侧完全无回音）。
                if _mirror or _inbox_synth or _app_synth:
                    _ctrl_origin = (
                        _app_synth_src if _app_synth_src
                        else ("closecrab-app-voice" if (_app_synth and _injected_voice)
                              else ("closecrab-app" if _app_synth
                                    else ("inbox" if _inbox_synth else "feishu")))
                    )
                    await self._fanout(
                        "reply", str(result), origin=_ctrl_origin, user_key=user_key,
                    )
                self._kick_voice_progress(result, user_key, chat_id)
                return

            # P1-3: 处理完给原消息加 ✅ 表示完成
            # 失败 graceful（API 限流/无权限不影响主流程）
            # P3-2 修复: reaction 合成消息的 fake message_id 不是真飞书 ID（含 :reaction: 标记），
            #          飞书 API 会返回 99992354 拒绝；跳过 ack 避免污染日志
            if message_id and ":reaction:" not in message_id:
                async def _done_reaction():
                    await self._async_add_reaction(message_id, "DONE")
                asyncio.create_task(_done_reaction())

            if result:
                raw_result = result
                result, voice_file = self._extract_voice_file(result)
                result, voice_text = self._extract_voice_summary(result)

                # 流式 UI 收尾：把 progress card 原地 patch 为最终 reply card。
                # 用户体验：同一张卡从「思考中 → 工具历史 → 流式预览」最后变成
                # 「完整富文本回复」，不再删卡再发新消息。卡片 JSON 超 28KB 或
                # patch 失败时 fallback 到旧路径（删卡 + 发新消息）。
                patched = False
                if _progress_card_id[0]:
                    try:
                        final_card = self._build_reply_card(result)
                        card_json = json.dumps(final_card)
                        if len(card_json) <= 28000:
                            patched = await self._async_update_card(
                                _progress_card_id[0], final_card,
                            )
                        else:
                            log.info(
                                f"Final reply card too large ({len(card_json)}B), "
                                f"fallback to delete+send"
                            )
                    except Exception as e:
                        log.warning(f"Final card patch failed: {e}", exc_info=True)

                if not patched:
                    # Fallback: 删 progress card + 发新消息（与改造前行为一致）
                    # 删失败时 fallback 到 ✅ 完成态，避免卡片冻在 timer
                    await self._finalize_progress_card(
                        _progress_card_id[0], log_context="text-fallback",
                    )
                    await reply_fn(result)

                if voice_file:
                    asyncio.create_task(self._send_voice_file(chat_id, voice_file))

                # 回复显示完了 → BotCore 按 metadata["speech"] 决定念不念、念哪段
                # （语音模式整段念；否则念 <voice-summary> 或去格式的正文）。2026-12-09 第 3 步。
                # 主人私聊里的这一轮再同步到 App（没念出来的那种，念了的由播放器推）。
                asyncio.create_task(self._core.finish_reply(
                    msg, raw_result, self, shown=result if (_mirror or _inbox_synth) else None))
                # bot 举手且带了推荐答案：正文后面补一张按钮卡。
                await self._send_ask_options_card(chat_id, user_key)
            else:
                # 空 result：删 progress card（无内容可保留）
                await self._finalize_progress_card(
                    _progress_card_id[0], log_context="text-empty",
                )

            # 日志
            if _log:
                await _log.flush()
                elapsed = asyncio.get_running_loop().time() - _start_time
                chars = len(result) if result else 0
                reply_preview = ""
                if result:
                    lines = result.strip().split("\n")
                    preview_lines = lines[:5]
                    preview_text = "\n".join(preview_lines)
                    if len(preview_text) > 400:
                        preview_text = preview_text[:400] + "…"
                    if len(lines) > 5:
                        preview_text += f"\n… (+{len(lines) - 5} lines)"
                    reply_preview = f"\n```\n{preview_text}\n```"
                await _log.send_now(
                    f"✅ 回复完成 ({chars} chars, {elapsed:.1f}s){reply_preview}"
                )

            # 回复已发出 → 检测模型本轮是否写了 .self_restart marker。
            # 放最后：保证用户先收到回复，再走干净的 exit-42 重启通道。
            await self._check_self_restart(user_key, chat_id)

        except Exception as e:
            # 异常时也要停止 dots 动画
            if _anim_task[0]:
                _anim_task[0].cancel()
            log.error(f"Error handling message: {e}", exc_info=True)
            if self._log_buffer:
                await self._log_buffer.flush()
                await self._log_buffer.send_now(f"❌ Error: {e}")
            try:
                chat_id = data.event.message.chat_id if data.event and data.event.message else None
                if chat_id:
                    # 尝试将 progress card 原地更新为 error card
                    error_card = self._build_error_card(
                        error=str(e),
                        context="处理消息时发生异常",
                    )
                    card_id = _progress_card_id[0]
                    if card_id:
                        try:
                            await self._async_update_card(card_id, error_card)
                            return
                        except Exception:
                            pass
                    # fallback: 发新 error card
                    sent = await self._async_send_card_with_id(chat_id, error_card)
                    if not sent:
                        await self._async_send_text(chat_id, f"⚠️ Error: {e}")
            except Exception:
                pass

    async def _check_self_restart(self, user_key: str, chat_id: str):
        """turn 结束 + 回复已发出后调用：检测模型写下的 .self_restart marker。

        逻辑本体在 `core/self_restart.consume_marker`（三个主通道共用）：读完即删、
        冷却锁（boot 后 _SELF_RESTART_COOLDOWN 秒内拒绝并说出来）、note 写进
        .restart_greet 供重启后续接、等语音播完、再走和 /restart 一样的干净通道
        （_restart_requested=True + loop.stop() → exit 42）。绝不 kill 自己。
        这里只交代两件飞书自己的事：提示发到哪个 chat、怎么停。
        """
        from ..core import self_restart as _sr

        async def _notify(text: str) -> None:
            await self._say_restart_status(text, chat_id)

        def _request() -> None:
            self._restart_requested = True
            if self._loop:
                self._loop.stop()

        await _sr.consume_marker(
            self._state_path, self._boot_time,
            user_key=user_key, chat_id=chat_id,
            notify=_notify,
            request_restart=_request,
            cooldown=_SELF_RESTART_COOLDOWN,
        )

    async def _say_restart_status(self, text: str, chat_id: str) -> None:
        """重启状态写一行：飞书 ＋ 会话挂着的其他通道（App 聊天里的提示行）。不念、不跑 LLM。

        Chris 12-22 17:14：重启时只有飞书看得到状态，App 上什么都没有。"""
        try:
            await self._fanout("notice", text, origin="notice")
        except Exception as e:  # noqa: BLE001
            log.warning("重启状态同步到其他通道失败: %s", e)
        if chat_id:
            await self._async_send_text(chat_id, text)

    async def _post_restart_notice(self) -> None:
        """boot 后补一行「重启完成」。有意重启才有（`core/self_restart.write_notice`）；App 那路连上房间再发，最多等 20 秒
        （没连上也发：影子里记着，App 重连后补拉得到）。"""
        from ..core import self_restart as _sr
        info = _sr.take_notice(self._state_path)
        if info is None:
            return
        loop = asyncio.get_running_loop()
        text = _sr.done_text(info, await loop.run_in_executor(None, _sr.code_version))
        from ..voice import livekit_out
        deadline = loop.time() + 20.0
        while not livekit_out.is_connected() and loop.time() < deadline:
            await asyncio.sleep(0.2)
        _sr.speak(_sr.SPEAK_AFTER)
        chat_id = str(info.get("chat_id") or "") or self._self_restart_target()[1]
        try:
            await self._say_restart_status(text, chat_id)
        except Exception as e:  # noqa: BLE001
            log.warning("「重启完成」发不出去: %s", e)

    def _self_restart_target(self, user_key: str = "", chat_id: str = "") -> tuple[str, str]:
        """后台汇报轮 / 空闲兜底这类拿不到本轮 chat 的地方，补一个续接目标。

        顺序：给了 chat_id 就用；给了 user_key 用他跟 bot 的私聊；都没有就用会话主人
        （allowed_open_ids 第一个，否则最近活跃那位，`session_owner`）的私聊；再不行
        用最近活跃的那个私聊。一个都没有 ⇒ ("", "")：照样重启，只是提示和续接发不出去
        （`_post_restart_greet` boot 时会再按同样顺序补一次）。
        """
        uk = user_key or ""
        cid = chat_id or ""
        if not cid and uk:
            cid = self._owner_chat(uk)
        if not cid:
            owner = self.session_owner()
            if owner and self._owner_chat(owner):
                uk, cid = owner, self._owner_chat(owner)
        if not cid and self._user_chats:
            uk, cid = next(reversed(self._user_chats.items()))
        if cid and not uk:
            uk = next((oid for oid, c in (self._user_chats or {}).items() if c == cid), "")
        return uk, cid

    async def check_self_restart(self, user_key: str = "", chat_id: str = "") -> None:
        """BotCore 在后台汇报轮 / App 轮收尾、以及空闲兜底时调（见 `BotCore.after_turn`）。"""
        if getattr(self, "_restart_requested", False):
            return
        from ..core import self_restart as _sr
        if not _sr.pending(getattr(self, "_state_path", None)):
            return
        uk, cid = self._self_restart_target(user_key, chat_id)
        await self._check_self_restart(uk, cid)

    async def _post_restart_greet(self):
        """boot 时消费 .restart_greet marker：跑一个真 LLM turn 报到。

        只有用户显式 /restart 才会留下 marker，崩溃重启走 .dirty_restart
        另一条路径（下条消息加前缀）。读到就删，一次性消费。

        关键：不是发硬编码字符串 + 只 spawn 子进程（那样 LLM 没真正
        prefill，用户第一句仍要现付 prefill）。这里构造一条合成消息走
        完整 `_handle_message_async`，让模型实际处理一遍 —— prefill 完成
        且被服务端 cache，报到语是模型真说的，用户下一句直接命中暖 cache。
        套路同 emoji reaction 合成事件。
        """
        if not self._state_path:
            return
        marker = self._state_path / ".restart_greet"
        if not marker.exists():
            return
        try:
            info = json.loads(marker.read_text())
        except Exception as e:
            log.warning(f"Failed to read .restart_greet marker: {e}")
            try:
                marker.unlink()
            except Exception:
                pass
            return
        # 先删 marker，避免 turn 中途崩溃导致下次 boot 重复报到
        try:
            marker.unlink()
        except Exception:
            pass

        user_key = info.get("user_key") or ""
        chat_id = info.get("chat_id") or ""
        if not user_key or not chat_id:
            # 后台汇报轮 / 空闲兜底触发的自重启，写 marker 时可能拿不到 chat：
            # boot 时按同样的回退顺序再补一次，补不到才放弃（续接留言只记日志）。
            user_key, chat_id = self._self_restart_target(user_key, chat_id)
        if not user_key or not chat_id:
            log.warning(f"Post-restart greet: 找不到续接目标，留言丢弃: {str(info.get('note') or '')[:80]!r}")
            return

        note = (info.get("note") or "").strip()
        if note:
            # 自重启续接：不只是打招呼，要把重启前留给自己的任务接着做完
            synthetic_text = (
                "[系统事件] 你刚刚【自己触发了重启】并已恢复，session 健在。"
                "下面是你重启前留给自己的续接留言。重启只是整个流程里的一步，"
                "别停在“重启成功”就收尾——请据此把任务接着往下做完：\n\n"
                f"{note}\n\n"
                "（这不是用户提问。「重启好了」已经念过、聊天里也显示了，别再说一遍你回来了。先用一句话说在继续什么，"
                "然后立刻继续执行，不要复述这条系统事件。）"
            )
        else:
            synthetic_text = (
                "[系统事件] 你刚刚被用户通过 /restart 重启完毕，session 已恢复。"
                "请主动跟用户打个招呼报到：一句话、自然口语、可带点性格，"
                "让他知道你回来了、随时待命。这不是用户提问，不要追问任何东西，"
                "也不要复述这条系统事件。"
            )
        synthetic_id = (
            f"restart-greet:{int(asyncio.get_running_loop().time()*1000)}"
        )
        fake_data = {
            "schema": "2.0",
            "header": {
                "event_id": synthetic_id,
                "event_type": "im.message.receive_v1",
                "create_time": "0",
                "token": "",
                "app_id": self._app_id,
                "tenant_key": "",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": user_key},
                    "sender_type": "user",
                    "tenant_key": "",
                },
                "message": {
                    "message_id": synthetic_id,
                    "create_time": "0",
                    "chat_id": chat_id,
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": synthetic_text}),
                    "mentions": [],
                },
            },
        }
        try:
            synthetic_event = P2ImMessageReceiveV1(fake_data)
        except Exception as e:
            log.warning(f"Post-restart greet synthetic event failed: {e}")
            return
        log.info(f"Post-restart greet: running warm-up turn for {user_key}")
        try:
            await self._handle_message_async(synthetic_event)
        except Exception as e:
            log.warning(f"Post-restart greet turn failed: {e}")

    # ── 文本指令处理 ──

    async def _handle_text_command(self, cmd: str, user_key: str, chat_id: str, message_id: str, arg: str = ""):
        """处理文本指令。arg 为命令后的剩余文本（如 /model 的模型名）。"""
        if cmd == "/status":
            info = self._core.get_status()
            card = self._build_status_card(info)
            await self._async_send_card(chat_id, card)

        elif cmd == "/end":
            result = await self._core.end_session(user_key)
            await self._async_send_text(chat_id, result or "No active session.")

        elif cmd == "/restart":
            if self._allowed_open_ids and user_key not in self._allowed_open_ids:
                await self._async_send_text(chat_id, "Not authorized.")
                return
            await self._say_restart_status("🔄 正在重启…", chat_id)
            await asyncio.sleep(0.5)        # App 那行在另一个线程发，给它一点时间，别跟着进程一起没了
            from ..core import self_restart as _sr
            _sr.write_notice(self._state_path, chat_id)
            log.info(f"Restart requested by {user_key}")
            # 留个条：boot 时读它 → 暖 worker + 主动报到，不用用户先开口
            if self._state_path:
                try:
                    (self._state_path / ".restart_greet").write_text(
                        json.dumps({
                            "user_key": user_key,
                            "chat_id": chat_id,
                            "ts": time.time(),
                        })
                    )
                except Exception as e:
                    log.warning(f"Failed to write .restart_greet marker: {e}")
            self._restart_requested = True
            # 停止 event loop，让 run() 的 finally 块清理资源
            if self._loop:
                self._loop.stop()

        elif cmd == "/stop":
            interrupted = await self._core.interrupt_worker(user_key)
            if interrupted:
                await self._async_send_text(chat_id, "⏹ 已中断当前操作。")
            else:
                await self._async_send_text(chat_id, "当前没有正在执行的操作。")

        elif cmd == "/docs":
            from ..constants import G
            await self._async_send_text(chat_id, f"{G.CC_PAGES_URL}/pages/index.html")

        elif cmd == "/discordon":
            # 运行时连进 Discord General 语音频道 + 持久化 voice_sidecar=true。
            # to_thread: 连接要等 ~数秒，别阻塞飞书 event loop。多 bot 通用 (各用各 token)。
            from ..voice.bot_voice_client import get_client
            await self._async_send_text(chat_id, "正在连 Discord 语音频道…")
            ok, msg = await asyncio.to_thread(get_client().enable, "discord")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/discordoff":
            # 断开 Discord 语音 + 持久化 voice_sidecar=false (重启后也不连)。
            from ..voice.bot_voice_client import get_client
            ok, msg = await asyncio.to_thread(get_client().disable, "discord")
            await self._async_send_text(chat_id, msg)


        elif cmd == "/zelloon":
            from ..voice.bot_voice_client import get_client
            await self._async_send_text(chat_id, "正在连 Zello closecrab 频道…")
            ok, msg = await asyncio.to_thread(get_client().enable, "zello")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/zellooff":
            from ..voice.bot_voice_client import get_client
            ok, msg = await asyncio.to_thread(get_client().disable, "zello")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/lkon":
            # 给 LiveKit 房间**额外加**一路音频输出。跟 /discordon 不是二选一 ——
            # 两边都开就两边都出声，Discord 关了就只往 LiveKit 灌。
            from ..voice.bot_voice_client import get_client
            await self._async_send_text(chat_id, "正在接进 LiveKit 房间…")
            ok, msg = await asyncio.to_thread(get_client().enable, "livekit")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/lkoff":
            from ..voice.bot_voice_client import get_client
            ok, msg = await asyncio.to_thread(get_client().disable, "livekit")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/hlson":
            from ..voice.bot_voice_client import get_client
            _, msg = get_client().enable("hls")
            from ..constants import G
            await self._async_send_text(chat_id, f"{msg}\n{G.CC_PAGES_URL}/assets/live/stream.m3u8")

        elif cmd == "/hlsoff":
            from ..voice.bot_voice_client import get_client
            _, msg = get_client().disable("hls")
            await self._async_send_text(chat_id, msg)

        elif cmd == "/context":
            usage = self._core.get_context_usage(user_key)
            if not usage:
                await self._async_send_text(chat_id, "No active session.")
                return
            # 并发拉 prompt-audit breakdown (Chris R5 增强可观测性)
            audit_data = await self._fetch_prompt_audit()
            card = self._build_context_card(usage, user_key, audit_data)
            await self._async_send_card(chat_id, card)

        elif cmd == "/sessions":
            await self._handle_sessions_command(user_key, chat_id)

        elif cmd == "/voice":
            await self._handle_voice_command(user_key, chat_id)

        elif cmd == "/cmp":
            import time as _time
            await self._async_send_text(chat_id, "🗜 Compact 中... (预计 ~60s, 1MB ctx)")
            _start = _time.monotonic()
            _stop = asyncio.Event()

            async def _heartbeat():
                # 每 15s 报一次进度，直到 stop 被 set
                while not _stop.is_set():
                    try:
                        await asyncio.wait_for(_stop.wait(), timeout=15.0)
                        return  # stop set 期间内 → 退出
                    except asyncio.TimeoutError:
                        elapsed = int(_time.monotonic() - _start)
                        try:
                            await self._async_send_text(
                                chat_id, f"🗜 还在压缩... ({elapsed}s elapsed)"
                            )
                        except Exception:
                            return  # send 失败就停

            hb_task = asyncio.create_task(_heartbeat())
            try:
                result = await self._core.compact_user_session(user_key)
            finally:
                _stop.set()
                try:
                    await asyncio.wait_for(hb_task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    hb_task.cancel()
            elapsed = int(_time.monotonic() - _start)
            await self._async_send_text(
                chat_id, f"✅ Compacted in {elapsed}s | {result[:400]}"
            )

        elif cmd in ("/low", "/medium", "/high", "/xhigh"):
            level = cmd[1:]  # 去掉前导 /
            result = await self._core.set_effort(user_key, level)
            await self._async_send_text(chat_id, result)

        elif cmd == "/model":
            if not arg:
                lines = [
                    "**用法**: `/model <简写或全名>` 热切模型（不重启不丢 session）",
                    "回退默认: `/model default`",
                    "",
                    "| 简写 | Model ID | 说明 |",
                    "| --- | --- | --- |",
                ]
                for alias, (mid, desc) in _MODEL_ALIASES.items():
                    lines.append(f"| **{alias}** | `{mid}` | {desc} |")
                lines.append("")
                lines.append("例: `/model O46` 切到 Opus 4.6")
                await self._async_send_text(chat_id, "\n".join(lines))
                return
            resolved = _MODEL_ALIASES.get(arg.strip().upper(), (arg, ""))[0]
            result = await self._core.set_model(user_key, resolved)
            await self._async_send_text(chat_id, result)

        elif cmd == "/think":
            if not arg:
                await self._async_send_text(
                    chat_id,
                    "用法 `/think <tokens>` 设思考预算上限（对下一条消息生效）。\n"
                    "例: `/think 0`（基本关思考，秒回）/ `/think 2000`（轻思考）/ "
                    "`/think 32000`（深思考）。",
                )
                return
            try:
                n = int(arg.split()[0])
            except ValueError:
                await self._async_send_text(chat_id, "tokens 必须是整数，例 `/think 2000`。")
                return
            result = await self._core.set_thinking(user_key, n)
            await self._async_send_text(chat_id, result)

        elif cmd == "/mode":
            raw = arg.split()[0].lower() if arg else ""
            _alias = {
                "p": "plan", "plan": "plan",
                "d": "default", "default": "default",
                "a": "acceptEdits", "acceptedits": "acceptEdits",
                "b": "bypassPermissions", "bypass": "bypassPermissions",
                "bypasspermissions": "bypassPermissions",
            }
            if raw not in _alias:
                await self._async_send_text(
                    chat_id,
                    "**`/mode <模式>` 热切权限模式**（不重启不丢 session）\n"
                    "- `/mode P` — plan 计划模式（只读，先出方案给你审批）\n"
                    "- `/mode D` — default 默认（敏感操作逐个审批）\n"
                    "- `/mode A` — acceptEdits 自动批准改文件，跑命令仍审批\n"
                    "- `/mode B` — bypassPermissions 全自动（当前 bot 默认）\n"
                    "宽松度 P < D < A < B。可用全名或单字母。",
                )
                return
            result = await self._core.set_permission_mode_cmd(user_key, _alias[raw])
            await self._async_send_text(chat_id, result)

        elif cmd == "/mcp":
            parts = arg.split() if arg else []
            sub = parts[0].lower() if parts else "status"
            if sub == "status":
                result = await self._core.mcp_status_cmd(user_key)
                await self._async_send_text(chat_id, result)
            elif sub == "reconnect":
                if len(parts) < 2:
                    await self._async_send_text(
                        chat_id,
                        "用法 `/mcp reconnect <name>` 重连指定 MCP server。\n"
                        "先用 `/mcp` 看 server 名字。",
                    )
                    return
                result = await self._core.mcp_reconnect_cmd(user_key, parts[1])
                await self._async_send_text(chat_id, result)
            else:
                await self._async_send_text(
                    chat_id,
                    "用法 `/mcp` 查 MCP 连接状态，"
                    "`/mcp reconnect <name>` 重连挂掉的 server（不重启不丢 session）。",
                )

    async def _handle_voice_command(self, user_key: str, chat_id: str):
        """/voice 命令: 签 LiveKit JWT, 把加入链接发回飞书。

        浏览器点击链接 -> 加入 room -> voice IO 起 AgentSession ->
        STT/TTS 同步对话, 同时 transcript 和 result 推飞书 (内部双推)。
        """
        if self._voice_io is None:
            await self._async_send_text(
                chat_id,
                "⚠️ Voice IO 未启用。请确认 Firestore 配置里 livekit.enabled=true。",
            )
            return

        try:
            # URL 由 voice_io 一家拼 —— 这里以前自己拼了一份
            # `?bot=X&openId=Y`，跟现役前端只认 `?room=` 的契约对不上，
            # 结果是每次都进随机房间、接电话的是默认人格，而且不报错。
            # 两处各拼一份 URL 就迟早漂到这个下场，所以只留一个出口。
            url = self._voice_io.make_join_url()
        except Exception as e:
            log.error(f"build voice url failed: {e}", exc_info=True)
            await self._async_send_text(chat_id, f"⚠️ 生成 voice 链接失败: {e}")
            return

        text = (
            f"🎤 点这里加入语音通话:\n{url}\n\n"
            "进去后允许麦克风, 直接说话即可。挂断浏览器 tab 关掉即可。"
        )
        await self._async_send_text(chat_id, text)
        log.info(f"/voice command: sent join URL to {user_key}")

    async def _handle_switch_session(self, user_key: str, target_sid: str):
        """处理卡片回调中的 session 切换。"""
        chat_id = self._user_chats.get(user_key)
        if not chat_id:
            log.warning(f"switch_session: no known chat for {user_key}")
            return
        try:
            result = await self._core.switch_session(user_key, target_sid)
            await self._async_send_text(chat_id, result)
        except Exception as e:
            log.error(f"Session switch failed: {e}", exc_info=True)
            await self._async_send_text(chat_id, f"切换失败: {e}")

    async def _handle_sessions_command(self, user_key: str, chat_id: str):
        """处理 /sessions 命令 — 用卡片展示 session 列表。"""
        is_gemini = self._core._worker_type == "gemini"

        if is_gemini:
            await self._handle_sessions_command_gemini(user_key, chat_id)
        else:
            await self._handle_sessions_command_claude(user_key, chat_id)

    async def _handle_sessions_command_claude(self, user_key: str, chat_id: str):
        """Claude worker 的 /sessions — 扫描 .jsonl 文件。"""
        active = self._core.session_mgr.get_active(user_key)
        mgr = self._core.session_mgr
        all_sessions = mgr.get_all_sessions(limit=25)

        if not all_sessions and not active:
            await self._async_send_text(chat_id, "No sessions found.")
            return

        bot_ids = mgr.get_bot_session_ids()
        lines = []
        if active:
            tag = "[bot]" if active in bot_ids else "[cli]"
            summary = mgr.get_summary(active)
            lines.append(f"**Active:** `{active[:8]}…` `{tag}` — {summary}")

        options = []
        for i, s in enumerate(all_sessions):
            sid = s["id"]
            if sid == active:
                continue
            tag = "[bot]" if sid in bot_ids else "[cli]"
            summary = s["summary"]
            label = summary[:50] if len(summary) <= 50 else f"{summary[:47]}..."
            lines.append(f"{i+1}. `{sid[:8]}…` `{tag}` — {summary}")
            if len(options) < 10:
                options.append({"text": label, "value": sid})

        card = self._build_sessions_card(
            lines,
            options,
            expected_user_open_id=user_key,
            expected_chat_id=chat_id,
        )
        await self._async_send_card(chat_id, card)

    async def _handle_sessions_command_gemini(self, user_key: str, chat_id: str):
        """Gemini worker 的 /sessions — 通过 ACP session/list 查询。"""
        worker = self._core._workers.get(user_key)
        active = self._core.session_mgr.get_active(user_key)

        gemini_sessions = []
        if worker and hasattr(worker, "list_sessions") and worker.is_alive():
            try:
                gemini_sessions = await worker.list_sessions(limit=25)
            except Exception as e:
                log.warning(f"Gemini list_sessions failed: {e}")

        if not gemini_sessions and not active:
            await self._async_send_text(chat_id, "No sessions found.")
            return

        lines = []
        if active:
            summary = ""
            for s in gemini_sessions:
                if s["id"] == active:
                    summary = s.get("summary", "")
                    break
            if not summary:
                summary = self._core.session_mgr.get_summary(active)
            lines.append(f"**Active:** `{active[:8]}…` — {summary or '(current session)'}")

        options = []
        for i, s in enumerate(gemini_sessions):
            sid = s["id"]
            if sid == active:
                continue
            summary = s.get("summary", "") or s.get("title", "") or "(no title)"
            label = summary[:50] if len(summary) <= 50 else f"{summary[:47]}..."
            lines.append(f"{i+1}. `{sid[:8]}…` — {summary}")
            if len(options) < 10:
                options.append({"text": label, "value": sid})

        card = self._build_sessions_card(
            lines,
            options,
            expected_user_open_id=user_key,
            expected_chat_id=chat_id,
        )
        await self._async_send_card(chat_id, card)

    # ── 语音处理 ──

    # 下面两个是显示用的（卡片里把 <voice-summary> 换成 `> 🔊 …` 引用块、剥 <voice-file>）。
    # 实现在 core/speech.py —— BotCore 念之前要做同样的拆分，两边必须是同一份。
    _extract_voice_summary = staticmethod(extract_voice_summary)
    _extract_voice_file = staticmethod(extract_voice_file)

    async def _tts_and_send_one(self, chat_id: str, text: str) -> bool:
        """生成 TTS + 上传 + 发送一段语音消息。返回是否成功。"""
        ogg_path = None
        try:
            tts_script = os.path.expanduser("~/.claude/skills/tts-generator/scripts/tts-generate.py")
            # 音色走 Firestore，跟流式 TTS 同一个来源。以前这里写死 "orus"，
            # 结果 Chloe 那台机器只能手改代码才能让 athena 用女声，改动挂在
            # 本地未提交，git pull 必冲突。
            from ..voice.tts_config import tts_voice

            # 生成 ogg opus 文件
            proc = await asyncio.create_subprocess_exec(
                "python3", tts_script, text, "--voice", tts_voice(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if stderr:
                log.info(f"TTS stderr: {stderr.decode().strip()}")
            if proc.returncode != 0:
                log.warning(f"TTS generation failed (rc={proc.returncode})")
                return False
            ogg_path = stdout.decode().strip()
            if not ogg_path or not os.path.exists(ogg_path):
                log.warning(f"TTS output file not found: {ogg_path}")
                return False

            # 获取音频时长（毫秒）
            duration = 10000
            try:
                dur_proc = await asyncio.create_subprocess_exec(
                    "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                    "-of", "csv=p=0", ogg_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                dur_out, _ = await dur_proc.communicate()
                duration = int(float(dur_out.decode().strip()) * 1000)
            except Exception:
                pass

            # 上传文件到飞书获取 file_key
            loop = asyncio.get_running_loop()
            with open(ogg_path, "rb") as f:
                body = CreateFileRequestBody.builder() \
                    .file_type("opus") \
                    .file_name("voice_summary.ogg") \
                    .duration(duration) \
                    .file(f) \
                    .build()
                req = CreateFileRequest.builder() \
                    .request_body(body) \
                    .build()
                resp = await loop.run_in_executor(
                    None, self._client.im.v1.file.create, req
                )

            if not resp.success() or not resp.data or not resp.data.file_key:
                log.warning(f"Upload audio failed: {resp.code} {resp.msg}")
                return False

            file_key = resp.data.file_key

            # 发送语音消息
            msg_body = CreateMessageRequestBody.builder() \
                .receive_id(chat_id) \
                .msg_type("audio") \
                .content(json.dumps({"file_key": file_key})) \
                .build()
            msg_req = CreateMessageRequest.builder() \
                .receive_id_type("chat_id") \
                .request_body(msg_body) \
                .build()
            msg_resp = await loop.run_in_executor(
                None, self._client.im.v1.message.create, msg_req
            )
            if not msg_resp.success():
                log.warning(f"Send audio failed: {msg_resp.code} {msg_resp.msg}")
                return False

            return True
        except Exception as e:
            log.warning(f"TTS+send failed: {e}")
            return False
        finally:
            if ogg_path and os.path.exists(ogg_path):
                try:
                    os.unlink(ogg_path)
                except OSError:
                    pass

    @staticmethod
    def _split_into_sentences(text: str) -> list[str]:
        """按中英文句末标点切分成句子列表。保留标点。"""
        import re as _re
        # 在句末标点后切断（保留标点跟在前一句）
        parts = _re.split(r"(?<=[。！？!?\n])", text)
        return [p.strip() for p in parts if p.strip()]

    async def _send_voice_streaming(self, chat_id: str, text: str):
        """指数级切片流式 TTS：1, 2, 4, 8, 16, 32... 句一段。
        用户尽快听到第一句, 后续段在前段播放期间生成。串行生成保证顺序。
        """
        sentences = self._split_into_sentences(text)
        if not sentences:
            return
        total = len(sentences)
        idx = 0
        chunk_size = 1
        seg_no = 0
        while idx < total:
            seg = sentences[idx:idx + chunk_size]
            seg_text = "".join(seg)
            seg_no += 1
            log.info(
                f"Voice streaming seg #{seg_no}: {len(seg)} sentences "
                f"({idx}-{idx + len(seg)}/{total})"
            )
            await self._tts_and_send_one(chat_id, seg_text)
            idx += chunk_size
            chunk_size *= 2
        log.info(f"Voice streaming done: {seg_no} segments, {total} sentences -> {chat_id}")

    async def _send_voice_file(self, chat_id: str, file_path: str):
        """上传已有 ogg 文件并作为飞书语音消息发送。chat_id 支持 oc_ (chat) 或 ou_ (open_id)。"""
        try:
            if not os.path.exists(file_path):
                log.warning(f"Voice file not found: {file_path}")
                return

            duration = 10000
            try:
                dur_proc = await asyncio.create_subprocess_exec(
                    "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                    "-of", "csv=p=0", file_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                dur_out, _ = await dur_proc.communicate()
                duration = int(float(dur_out.decode().strip()) * 1000)
            except Exception:
                pass

            loop = asyncio.get_running_loop()
            with open(file_path, "rb") as f:
                body = CreateFileRequestBody.builder() \
                    .file_type("opus") \
                    .file_name("voice.ogg") \
                    .duration(duration) \
                    .file(f) \
                    .build()
                req = CreateFileRequest.builder() \
                    .request_body(body) \
                    .build()
                resp = await loop.run_in_executor(
                    None, self._client.im.v1.file.create, req
                )

            if not resp.success() or not resp.data or not resp.data.file_key:
                log.warning(f"Upload voice file failed: {resp.code} {resp.msg}")
                return

            id_type = "open_id" if chat_id.startswith("ou_") else "chat_id"
            msg_body = CreateMessageRequestBody.builder() \
                .receive_id(chat_id) \
                .msg_type("audio") \
                .content(json.dumps({"file_key": resp.data.file_key})) \
                .build()
            msg_req = CreateMessageRequest.builder() \
                .receive_id_type(id_type) \
                .request_body(msg_body) \
                .build()
            msg_resp = await loop.run_in_executor(
                None, self._client.im.v1.message.create, msg_req
            )
            if not msg_resp.success():
                log.warning(f"Send voice file failed: {msg_resp.code} {msg_resp.msg}")
                return

            log.info(f"Voice file sent to {chat_id}: {file_path}")
        except Exception as e:
            log.warning(f"Voice file send failed: {e}")

    async def _process_audio(self, message) -> Optional[str]:
        """下载并转写语音消息。返回文字；失败返回 ""；**没人声返回 None**（调用方回「没听到声音」）。"""
        tmp_path = None
        try:
            # 解析 content 获取 file_key
            content_json = json.loads(message.content) if message.content else {}
            file_key = content_json.get("file_key", "")
            if not file_key:
                log.warning("Audio message without file_key")
                return ""

            # 下载音频文件
            req = GetMessageResourceRequest.builder() \
                .message_id(message.message_id) \
                .file_key(file_key) \
                .type("file") \
                .build()

            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message_resource.get, req
            )

            if not resp.success() or not resp.file:
                log.error(f"Download audio failed: {resp.code} {resp.msg}")
                return ""

            # 保存到临时文件
            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=".ogg", dir="/tmp", prefix="feishu_audio_"
            )
            tmp_path = tmp.name  # 立即赋值，确保 finally 能清理
            data = resp.file.read() if hasattr(resp.file, "read") else resp.file
            tmp.write(data)
            tmp.close()

            log.info(f"Audio downloaded: {tmp_path}")
            await loop.run_in_executor(None, self._archive_voice_corpus, tmp_path)

            # STT 转写（先判静音：整段没人声就不调 STT，免得模型编一段话出来）
            text, status = await loop.run_in_executor(None, self._stt.transcribe_checked, tmp_path)
            if status == "no_voice":
                return None

            # Debug: 同时用 FunASR 转写做 A/B 对比
            log.info("[STT-AB] check: STT_AB_DEBUG=%s, tmp=%s exists=%s",
                     os.environ.get("STT_AB_DEBUG"), tmp_path, os.path.exists(tmp_path) if tmp_path else False)
            if False:  # 飞书 A/B: Gemini + FunASR 双路对比 (2026-06-06 关闭, 对比已完成)
                try:
                    import time as _ab_time
                    from ..utils.stt import STTEngine
                    funasr_stt = STTEngine(engine="funasr")
                    t0 = _ab_time.monotonic()
                    funasr_text = await loop.run_in_executor(None, funasr_stt.transcribe, tmp_path)
                    funasr_ms = int((_ab_time.monotonic() - t0) * 1000)
                    # Gemini 耗时从上面的 transcribe 推算
                    gemini_ms = int((t0 - (_ab_time.monotonic() - funasr_ms/1000 - (t0 - _ab_time.monotonic() + funasr_ms/1000))) * 1000) if False else 0
                    log.info("[STT-AB] Gemini: %s | FunASR(%dms): %s", text[:80], funasr_ms, funasr_text[:80])
                    chat_id = getattr(message, "chat_id", "") or ""
                    if chat_id:
                        ab_msg = (f"🔬 飞书 STT A/B 对比\n"
                                  f"Gemini: {text}\n"
                                  f"FunASR ({funasr_ms}ms): {funasr_text}")
                        await self.send_message(chat_id, ab_msg)
                except Exception:
                    log.exception("[STT-AB] FunASR 对比失败")

            return text

        except Exception as e:
            log.error(f"Audio processing failed: {e}", exc_info=True)
            return ""
        finally:
            if tmp_path and os.path.exists(tmp_path):
                os.unlink(tmp_path)

    @staticmethod
    def _archive_voice_corpus(ogg_path: str) -> None:
        """把收到的飞书语音存一份进语料目录（STT_AB_DEBUG=1 才开）。

        实现搬到了 `utils/stt.archive_voice_corpus`（App 按住说话那条也要用，
        而 LiveKit 通道不该依赖飞书）。落点和格式一个没变，理由见那边的注释。
        """
        archive_voice_corpus(ogg_path)

    @staticmethod
    def _convert_image_to_jpeg(data: bytes) -> tuple[bytes, str]:
        """将图片数据转换为 JPEG 格式。

        Vertex AI 可能不支持 PNG，统一转 JPEG 最安全。
        返回 (jpeg_bytes, suffix)。如果转换失败则原样返回。
        """
        try:
            from PIL import Image
            img = Image.open(BytesIO(data))
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGB")
            out = BytesIO()
            img.save(out, format="JPEG", quality=95)
            return out.getvalue(), ".jpg"
        except Exception as e:
            log.warning(f"Image JPEG conversion failed, using original: {e}")
            return data, ".png"

    async def _download_attachment(self, message) -> Optional[tuple[str, str]]:
        """下载文件、图片、视频或音频附件。"""
        try:
            content_json = json.loads(message.content) if message.content else {}
            file_key = content_json.get("file_key", "")
            image_key = content_json.get("image_key", "")
            file_name = content_json.get("file_name", "")
            msg_type = getattr(message, "message_type", "") or ""

            if file_key:
                resource_type = "file"
                key = file_key
                if not file_name:
                    if msg_type == "media":
                        file_name = "video.mp4"
                    elif msg_type == "audio":
                        file_name = "voice.ogg"
                    else:
                        file_name = "attachment"
            elif image_key:
                resource_type = "image"
                key = image_key
                file_name = f"{image_key}.jpg"
            else:
                return None

            req = GetMessageResourceRequest.builder() \
                .message_id(message.message_id) \
                .file_key(key) \
                .type(resource_type) \
                .build()

            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message_resource.get, req
            )

            if not resp.success() or not resp.file:
                log.error(f"Download file failed: {resp.code} {resp.msg}")
                return None

            data = resp.file.read() if hasattr(resp.file, "read") else resp.file

            # 图片类型：转换为 JPEG（Vertex AI 兼容性）
            if resource_type == "image":
                data, suffix = self._convert_image_to_jpeg(data)
                file_name = Path(file_name).stem + suffix
            else:
                suffix = Path(file_name).suffix
                if not suffix:
                    if msg_type == "media":
                        suffix = ".mp4"
                    elif msg_type == "audio":
                        suffix = ".ogg"
                    else:
                        suffix = ".bin"

            prefix = "feishu_video_" if msg_type == "media" else ("feishu_audio_" if msg_type == "audio" else "feishu_")
            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=suffix, dir="/tmp", prefix=prefix
            )
            tmp.write(data)
            tmp.close()

            log.info(f"File downloaded: {file_name} -> {tmp.name}")
            return tmp.name, file_name

        except Exception as e:
            log.error(f"File download failed: {e}", exc_info=True)
            return None

    async def _download_resource_by_key(
        self, message_id: str, file_key: str,
        resource_type: str = "image", suffix: str = ".jpg",
    ) -> Optional[tuple[str, str]]:
        """通过 file_key/image_key 下载消息中的资源。"""
        try:
            req = GetMessageResourceRequest.builder() \
                .message_id(message_id) \
                .file_key(file_key) \
                .type(resource_type) \
                .build()

            loop = asyncio.get_running_loop()
            resp = await loop.run_in_executor(
                None, self._client.im.v1.message_resource.get, req
            )

            if not resp.success() or not resp.file:
                log.error(f"Download resource failed: {resp.code} {resp.msg}")
                return None

            data = resp.file.read() if hasattr(resp.file, "read") else resp.file

            # 图片类型：转换为 JPEG（Vertex AI 兼容性）
            if resource_type == "image":
                data, suffix = self._convert_image_to_jpeg(data)

            tmp = tempfile.NamedTemporaryFile(
                delete=False, suffix=suffix, dir="/tmp", prefix="feishu_"
            )
            tmp.write(data)
            tmp.close()

            fname = f"{file_key}{suffix}"
            log.info(f"Resource downloaded: {fname} -> {tmp.name}")
            return tmp.name, fname

        except Exception as e:
            log.error(f"Resource download failed: {e}", exc_info=True)
            return None

    # ── Interactive Cards ──

    def _build_status_card(self, info: dict) -> dict:
        """构建 /status 状态卡片。"""
        bot_name = info.get("bot_name", "default")
        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"Bot Status: {bot_name}"},
                "template": "green",
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Status:** Online"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Workers:** {info.get('active_workers', 0)}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Model:** {_shorten_model_name(info.get('backbone_model', '')) or '?'}"}},
                        {"is_short": True, "text": {"tag": "lark_md", "content": f"**Worker:** {info.get('worker_type', 'claude')}"}},
                    ],
                },
                {"tag": "hr"},
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": f"Checked at {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"},
                    ],
                },
            ],
        }

    async def _fetch_prompt_audit(self) -> Optional[dict]:
        """跑 prompt-audit.py --json 拿 cold-start prompt breakdown.

        Chris 2026-05-21 需求: /context 卡片增加 9 段 breakdown 观测.
        异步 subprocess 5s 超时, 失败返回 None (卡片仍显示总量).
        """
        try:
            script = os.path.expanduser("~/CloseCrab/scripts/prompt-audit.py")
            if not os.path.exists(script):
                return None
            proc = await asyncio.create_subprocess_exec(
                "python3", script, "--bot", self._bot_name, "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode != 0:
                return None
            return json.loads(stdout.decode())
        except (asyncio.TimeoutError, json.JSONDecodeError, Exception):
            return None

    def _build_context_card(
        self, usage: dict, user_key: str, audit_data: Optional[dict] = None,
    ) -> dict:
        """构建 /context 上下文使用量卡片。

        audit_data: prompt-audit.py --json 输出, 含 9 段 token breakdown.
        缺失则只显示总量 (向后兼容).
        """
        total = usage["total_context_tokens"]
        window = usage["context_window"]
        pct = usage["usage_pct"]

        bar_len = 20
        filled = int(bar_len * pct / 100)
        bar = "█" * filled + "░" * (bar_len - filled)

        if pct < 50:
            template = "green"
        elif pct < 80:
            template = "orange"
        else:
            template = "red"

        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": (
                        f"`{bar}` **{pct}%**\n"
                        f"**{total:,}** / {window:,} tokens\n"
                        f"Input: {usage['input_tokens']:,} | "
                        f"Cache read: {usage['cache_read_input_tokens']:,} | "
                        f"Cache create: {usage['cache_creation_input_tokens']:,}\n"
                        f"Output: {usage['output_tokens']:,} | "
                        f"Turns: {usage['turns']} | "
                        f"Cost: ${usage['cost_usd']:.4f}"
                    ),
                },
            },
        ]

        # Cold-start prompt breakdown (audit_data 来自 prompt-audit.py --json)
        if audit_data and "sections" in audit_data:
            sections = audit_data["sections"]
            est_total = sum(s.get("est_tokens", s.get("tokens", 0)) for s in sections.values())
            # 按 token 降序排
            sorted_secs = sorted(
                sections.items(),
                key=lambda x: -x[1].get("est_tokens", x[1].get("tokens", 0)),
            )
            # markdown table 格式 — 飞书 lark_md 会自动转 column_set
            lines = [
                f"---",
                f"**Cold-start prompt breakdown** (估算 {est_total:,} tokens):",
                f"",
                f"| 段 | tokens | 占比 |",
                f"|---|---|---|",
            ]
            for name, s in sorted_secs:
                tk = s.get("est_tokens", s.get("tokens", 0))
                pct_sec = 100 * tk / est_total if est_total else 0
                # 去掉前缀数字 "1. "
                clean_name = name.split(". ", 1)[-1] if ". " in name else name
                lines.append(f"| {clean_name} | {tk:,} | {pct_sec:.1f}% |")
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": "\n".join(lines)},
            })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "Context Window Usage"},
                "template": template,
            },
            "elements": elements,
        }

    def _build_sessions_card(
        self,
        lines: list[str],
        options: list[dict],
        *,
        expected_user_open_id: Optional[str] = None,
        expected_chat_id: Optional[str] = None,
        expected_chat_type: Optional[str] = None,
    ) -> dict:
        """构建 /sessions 卡片（含下拉切换）。"""
        elements = [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": "\n".join(lines[:20]),
                },
            },
        ]

        if options:
            elements.append({"tag": "hr"})
            elements.append({
                "tag": "action",
                "actions": [
                    {
                        "tag": "select_static",
                        "placeholder": {"tag": "plain_text", "content": "切换到..."},
                        "options": [
                            {
                                "text": {"tag": "plain_text", "content": opt["text"][:30]},
                                "value": opt["value"],
                            }
                            for opt in options
                        ],
                        "value": _create_feishu_card_envelope(
                            "switch_session",
                            expected_user_open_id=expected_user_open_id,
                            expected_chat_id=expected_chat_id,
                            expected_chat_type=expected_chat_type,
                        ),
                    },
                ],
            })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "All Sessions"},
                "template": "blue",
            },
            "elements": elements,
        }

    def _build_plan_approval_card(
        self,
        plan_content: str = "",
        *,
        expected_user_open_id: Optional[str] = None,
        expected_chat_id: Optional[str] = None,
        expected_chat_type: Optional[str] = None,
    ) -> dict:
        """构建 ExitPlanMode 方案审批卡片，展示方案内容。

        expected_* 用于卡片 envelope 签名（防伪），传入则只有原用户在原会话
        15 分钟内能点。caller 一般传 (user_open_id, chat_id, chat_type)。
        """
        elements = []

        # 方案内容：转换 markdown → lark_md 格式
        if plan_content:
            # # Header → **Header**（lark_md 不支持 # 标题）
            lines = plan_content.split('\n')
            converted = []
            for line in lines:
                m = re.match(r'^(#{1,6})\s+(.+)$', line)
                if m:
                    converted.append(f'**{m.group(2)}**')
                else:
                    converted.append(line)
            md_content = '\n'.join(converted)

            # 截断防止卡片过长，分多个 div（单个 div 限 4500 字符）
            if len(md_content) > 6000:
                md_content = md_content[:6000] + "\n\n…（方案过长，已截断）"
            while md_content:
                chunk_size = min(len(md_content), 4500)
                if chunk_size < len(md_content):
                    split_at = md_content.rfind('\n', 0, chunk_size)
                    if split_at == -1:
                        split_at = chunk_size
                else:
                    split_at = chunk_size
                elements.append({
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": md_content[:split_at]},
                })
                md_content = md_content[split_at:].lstrip('\n')
        else:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": "Claude 的实施方案已准备好，请审批。"},
            })

        approve_value = _create_feishu_card_envelope(
            "approve_plan",
            answer="可以了",
            expected_user_open_id=expected_user_open_id,
            expected_chat_id=expected_chat_id,
            expected_chat_type=expected_chat_type,
        )
        reject_value = _create_feishu_card_envelope(
            "reject_plan",
            answer="__REJECT__",
            expected_user_open_id=expected_user_open_id,
            expected_chat_id=expected_chat_id,
            expected_chat_type=expected_chat_type,
        )

        elements.append({"tag": "hr"})
        elements.append({
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "✅ 批准执行"},
                    "type": "primary",
                    "value": approve_value,
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "✏️ 需要修改"},
                    "type": "danger",
                    "value": reject_value,
                },
            ],
        })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "📋 方案已就绪，请审批"},
                "template": "blue",
            },
            "elements": elements,
        }

    def _build_voice_control_card(
        self,
        open_id: Optional[str],
        chat_id: str,
        fid: str = "",
        progress_note: str = "",
        playing: bool = False,
    ) -> dict:
        """构建语音控制卡片：主键（⏸ / ▶️）、后退 10 秒、前进 10 秒、重播、跳过。

        按钮操作的是**服务端播放状态**（`playstate.STATE`），跟 CloseCrab App 的气泡 / 播放条同一个东西：
        按下去走 `BotVoiceClient.intent` → 同一条 `cc.playback.*` → 唯一执行入口 `rpc`（见 `_voice_card_press`）。
        卡片的样子也只看状态（`playstate.card_view`）：`playing` ＝ 这段此刻在出声 → 主键画 ⏸，否则 ▶️；
        `progress_note` 是底下那行进度（`_voice_card_loop` 跟着状态 patch 进来）。
        envelope 锁定发起人 + 会话，防他人误操作。fid 标识这张卡片是哪段回复。
        """
        def _btn(action_name: str, label: str, style: str,
                 metadata: Optional[dict] = None) -> dict:
            return {
                "tag": "button",
                "text": {"tag": "plain_text", "content": label},
                "type": style,
                "value": _create_feishu_card_envelope(
                    action_name,
                    kind="meta",
                    metadata=metadata or {},
                    expected_user_open_id=open_id,
                    expected_chat_id=chat_id,
                    # 语音控制卡片不过期: 核心用例就是往上翻历史还能点重播。
                    # 安全靠 user+chat claim 锁定发起人, 不靠时效。
                    expires_in_ms=None,
                ),
            }

        meta = {"fid": fid}
        actions = [
            # 一颗主键跟 App 气泡一样：这段在放 → 暂停；停着 → 继续；别的段 / 放完了 → 从头放这段。
            _btn("voice_toggle", "⏸" if playing else "▶️", "default", metadata=meta),
            _btn("voice_rewind", "⏪", "default", metadata=meta),
            _btn("voice_forward", "⏩", "default", metadata=meta),
            _btn("voice_replay", "🔁", "default", metadata=meta),
            _btn("voice_skip", "⏭", "default", metadata=meta),
        ]
        # layout=flow: 按钮横向流式排列, 到边界才折行。不加这个手机飞书会把每个
        # 按钮各占一整行 (PC 端正常, 移动端竖堆), 占满竖向空间。Chris 2026-06-01 要求。
        elements = [{"tag": "action", "layout": "flow", "actions": actions}]
        # 进度 (如 5/5s) 单独做成按钮下方一条 note 小灰字。早先把它做成 action 行里的
        # disabled 按钮, 但加 layout=flow 后流式布局会丢掉不可点的 disabled 按钮 →
        # 进度消失 (Chris 2026-06-01 发现)。note 元素必渲染且占地极小, 最稳。
        if progress_note:
            elements.append({
                "tag": "note",
                "elements": [{"tag": "plain_text", "content": progress_note}],
            })

        # 轻量贴近: 不带彩色 header, 就是一条贴在内容下方的图标按钮条。
        return {
            "config": {"wide_screen_mode": True},
            "elements": elements,
        }

    @staticmethod
    def _fmt_progress_note(played: float, total: float, active: bool) -> str:
        """渲染进度文本: 极简单行, 只显示 已播放/总时长 (如 11/11s)。

        去掉了 20 格长条和播放状态 —— 长条在手机飞书上会折成两行, 而 Chris 只
        要一眼看出进度, 已播/总秒数就够。

        ⚠️ **总长未知时绝不能编一个分母出来。** 播放器在生成阶段会把 total 报 0
        (见 player._report), 因为那时的「已落盘长度」不是最终长度。这里要如实
        显示「还在生成」—— 2026-09-17 就是因为卡片显示 `15/16s`, 看着像播完了,
        用户按了重播, 连锁触发 replay 冻结直播段, 整条回复只剩前 16 秒。
        既然分母是假的, 就别显示分母。
        """
        if total <= 0:
            # 仍然给出已播秒数 —— 只显示一个省略号看不出它到底动没动。
            return f"{played:.0f}s ⏳ 生成中" if played >= 1 else "⏳ 生成中"
        return f"{played:.0f}/{total:.0f}s"

    def _kick_voice_progress(self, reply, open_id: Optional[str], chat_id: str) -> None:
        """播放口令生效后刷一下对应语音卡片（状态监听本来也会刷，这里只是不等那一拍）。"""
        try:
            if reply.ok and reply.fid:
                self._kick_voice_card(reply.fid)
        except Exception:
            log.debug("播放口令后刷语音卡片失败", exc_info=True)

    # ── 语音卡片 ⇄ 服务端播放状态（2026-12-15）──────────────────────────────
    #
    # 原来卡片的进度条读的是服务端播放器的进度（`get_playback_progress`），每次点按钮再起一个 updater：
    #   · App 各自本地放的段（local，播放器不经手）卡片读不到，停在「排队等待」；在 App 上暂停，卡片不知道；
    #   · 按一次重播起一个 updater、旧的不退，12-15 11:48 同一张卡片三个 updater 一起 patch（日志里每秒两三条）。
    # 现在：卡片只看服务端播放状态（`playstate.card_view`，跟 App 气泡同一个来源）；状态一变（任何设备、
    # 任何入口）由监听 `_on_play_state` 叫醒这张卡片的**唯一**刷新任务；patch 最快 1.5 秒一次（跟原来的节奏一样）。

    _VOICE_CARD_TICK_S = 1.5
    _VOICE_CARD_MIN_PATCH_S = 1.5

    def _voice_card_press(self, action_type: str, fid: str) -> tuple[bool, str]:
        """飞书卡片按钮 → 意图 → `BotVoiceClient.intent`（跟 App 同一套换算、同一个执行入口）。返回 (成没成, 提示语)。"""
        from ..voice.bot_voice_client import get_client
        from ..voice.playstate import STATE
        f = fid or None
        try:
            vc = get_client()
            if action_type == "voice_toggle":
                snap = STATE.snapshot()
                # 这段就是状态里的当前段、而且在放 / 停着：在放 → 停，停着 → 放（App 气泡同一颗键）；
                # 别的段在管 / 这段放完了 / 还排着：▶️ ＝ 从头放这段（App 在旧气泡上点「播放」同理）。
                mine = bool(f) and snap.get("fid") == f and snap.get("st") != "idle"
                ok, method = vc.intent("toggle" if mine else "resume", f)
            else:
                intent = {"voice_pause": "pause", "voice_resume": "resume", "voice_replay": "replay",
                          "voice_rewind": "rewind", "voice_forward": "forward",
                          "voice_skip": "skip"}[action_type]
                ok, method = vc.intent(intent, f)
        except Exception as e:
            log.error(f"Voice {action_type} failed: {e}", exc_info=True)
            return False, "操作失败"
        if ok:
            return True, {"pause": "⏸ 已暂停", "resume": "▶️ 继续", "replay": "🔁 开始播放",
                          "seek": "⏪ 已后退 10 秒" if action_type == "voice_rewind" else "⏩ 已前进 10 秒",
                          "skip": "⏭ 已跳过", "stop": "⏹ 已停止"}.get(method, "好")
        if method == "pause":
            # 没有段在放（两段之间）：跟 App 一样记成「下一段先停住」（`playback.pause`）
            return True, "⏸ 下一段回复开播时先停住"
        if not method:
            return False, {"voice_pause": "已经停着了", "voice_resume": "正在播",
                           "voice_toggle": "正在播",
                           "voice_rewind": "这段没在播", "voice_forward": "这段没在播",
                           "voice_replay": "没有可重播的段", "voice_skip": "没有可跳过的段"}.get(
                action_type, "没事可做")
        return False, {"replay": "重播失败（这段的音频已经过期）", "skip": "这段已经不在队列里了",
                       "seek": "这段没在播"}.get(method, "当前没有在播的语音")

    def _on_play_state(self, snap: dict) -> None:
        """【任意线程】服务端播放状态变了（`playstate.STATE` 的旁听者）：叫醒相关卡片的刷新任务。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        fid = snap.get("fid") or ""
        prev = getattr(self, "_voice_card_cur", "")
        self._voice_card_cur = fid
        for f in {fid, prev}:
            if f and f in self._voice_card_meta:
                try:
                    loop.call_soon_threadsafe(self._ensure_voice_card_task, f)
                except RuntimeError:
                    return

    def _kick_voice_card(self, fid: str) -> None:
        """【任意线程】刷一下 `fid` 那张卡片（没发过卡片的段不管）。"""
        loop = self._loop
        if not fid or fid not in self._voice_card_meta or loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._ensure_voice_card_task, fid)
        except RuntimeError:
            pass

    def _ensure_voice_card_task(self, fid: str) -> None:
        """【飞书 loop 内】一张卡片只有一个刷新任务：在跑就叫醒它，没在跑就起一个。"""
        if fid not in self._voice_card_meta:
            return
        t = self._voice_card_tasks.get(fid)
        if t is not None and not t.done():
            ev = self._voice_card_wake.get(fid)
            if ev is not None:
                ev.set()
            return
        self._voice_card_wake[fid] = asyncio.Event()
        self._voice_card_tasks[fid] = asyncio.ensure_future(self._voice_card_loop(fid))

    async def _voice_card_loop(self, fid: str) -> None:
        """跟着服务端播放状态刷 `fid` 那张卡片，直到这段不在出声（停着 / 排着 / 别的段在放 / 放完）。

        退出以后状态再变（有人按了继续、轮到它了），`_on_play_state` 会再起一个。
        只在画面真变了时 patch（主键图标 ＋ 那行进度），两次 patch 至少隔 1.5 秒。
        """
        from ..voice.playstate import STATE, card_view
        import time as _time
        card_id, open_id, chat_id = self._voice_card_meta[fid]
        # (note, playing)。刚发出去的卡片就是「没有进度、主键 ▶️」，跟它一样就不 patch。
        last = self._voice_card_shown.get(fid, ("", False))
        last_patch = 0.0
        quiet = 0
        try:
            for _ in range(7200):                        # 1.5 秒一拍，最多 3 小时
                gap = _time.monotonic() - last_patch
                if gap < self._VOICE_CARD_MIN_PATCH_S:
                    await asyncio.sleep(self._VOICE_CARD_MIN_PATCH_S - gap)
                v = card_view(fid, STATE.snapshot())
                note = v["note"] if v["note"] is not None else (last[0] if last else "")
                view = (note, bool(v["playing"]))
                if view != last:
                    card = self._build_voice_control_card(open_id, chat_id, fid=fid,
                                                          progress_note=note, playing=view[1])
                    try:
                        ok = await self._async_update_card(card_id, card)
                        log.info(f"[voice-progress] patch fid={fid} note='{note}' "
                                 f"{'⏸' if view[1] else '▶️'} ok={ok}")
                    except Exception as e:
                        log.warning(f"[voice-progress] patch 异常: {type(e).__name__}: {e}")
                    last_patch = _time.monotonic()
                    last = view
                    self._voice_card_shown[fid] = view
                if v["playing"]:
                    quiet = 0
                else:
                    quiet += 1
                    if quiet >= 2:
                        break
                ev = self._voice_card_wake.get(fid)
                if ev is None:
                    break
                try:
                    await asyncio.wait_for(ev.wait(), timeout=self._VOICE_CARD_TICK_S)
                except asyncio.TimeoutError:
                    pass
                ev.clear()
        finally:
            if self._voice_card_tasks.get(fid) is asyncio.current_task():
                self._voice_card_tasks.pop(fid, None)

    async def _voice_progress_updater(
        self, fid: str, card_id: str, open_id: Optional[str], chat_id: str,
    ) -> None:
        """登记一张语音控制卡片（发出去以后调一次），交给状态驱动的刷新任务。

        名字沿用原来那个轮询 updater（语音线程 `_notify_feishu_voice_card` 和 `on_bot_speech` 都这么调）；
        重复调同一段不会多起任务。
        """
        if not fid or not card_id or card_id == "pending":
            return
        self._voice_card_meta[fid] = (card_id, open_id, chat_id)
        # 只留最近 200 张卡片的账（往上翻再老的卡片照样能点，只是不再跟着状态刷新）
        while len(self._voice_card_meta) > 200:
            old = next(iter(self._voice_card_meta))
            self._voice_card_meta.pop(old, None)
            self._voice_card_shown.pop(old, None)
        log.info(f"[voice-progress] 卡片登记 fid={fid} card_id={card_id}")
        self._ensure_voice_card_task(fid)

    def _build_ask_question_card(
        self,
        inp: dict,
        *,
        expected_user_open_id: Optional[str] = None,
        expected_chat_id: Optional[str] = None,
        expected_chat_type: Optional[str] = None,
    ) -> dict:
        """构建 AskUserQuestion 问题卡片。

        expected_* 参数同 _build_plan_approval_card，用于卡片 envelope 签名。
        """
        questions = inp.get("questions", [])
        elements = []

        # 整张卡片是否含多选问题 — 影响底部 hint 文案
        has_multi = any(q.get("multiSelect", False) for q in questions)

        for i, q in enumerate(questions):
            text = q.get("question", "")
            options = q.get("options", [])
            multi = q.get("multiSelect", False)

            # 多选问题在标题加 [多选] 标记，提示用户用文字回复
            title_prefix = "🔢 [多选] " if multi else ""
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**{title_prefix}{text}**"},
            })

            if options:
                if multi:
                    # 多选：不渲染按钮（飞书没有原生 multi-checkbox + 提交 UI 的简洁实现），
                    # 把选项列成带编号的文本，让用户打字回复（feishu.py:2955 已承接文字 → pending future）
                    opt_lines = []
                    for j, opt in enumerate(options):
                        label = opt.get("label", "")
                        desc = opt.get("description", "")
                        line = f"`{j+1}.` **{label}**"
                        if desc:
                            line += f" — {desc}"
                        opt_lines.append(line)
                    elements.append({
                        "tag": "div",
                        "text": {"tag": "lark_md", "content": "\n".join(opt_lines)},
                    })
                else:
                    # 单选：保留按钮 UI（点一个就 resolve future）
                    actions = []
                    for j, opt in enumerate(options):
                        label = opt.get("label", "")
                        desc = opt.get("description", "")
                        btn_text = f"{j+1}. {label}"
                        actions.append({
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": btn_text[:20]},
                            "type": "default",
                            "value": _create_feishu_card_envelope(
                                "ask_answer",
                                answer=label,
                                expected_user_open_id=expected_user_open_id,
                                expected_chat_id=expected_chat_id,
                                expected_chat_type=expected_chat_type,
                            ),
                        })
                    elements.append({"tag": "action", "actions": actions})

        elements.append({"tag": "hr"})
        hint = (
            "多选题请用文字回复，例如：`1,3,4` 或 `A、C、D` 或 `第一个和第三个`"
            if has_multi
            else "点击按钮或直接回复文字"
        )
        elements.append({
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": hint},
            ],
        })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "❓ Claude 想确认一下"},
                "template": "orange",
            },
            "elements": elements,
        }

    def _build_progress_card(self, current_action: str, history: list, elapsed: float = 0,
                             header_text: str = "⏳ 处理中...", usage: dict | None = None,
                             reply_text: str = "") -> dict:
        """构建实时进度卡片 (Living Progress Card)。

        Args:
            reply_text: 流式回复正文（CC 每个 LLM turn 输出的 text 累积）。非空时
                在进度区下方插入「💬 实时回复」段，让用户看到字"打字机式"逐段
                填充而不是憋几十秒突然 pop。Truncate 到最后 1500 字符避免卡片
                JSON 超 28KB（飞书上限）。
        """
        u = usage or {}
        ctx_pct = u.get("usage_pct", 0)
        turns = u.get("turns", 0)

        elements = []

        # 已完成步骤，保留最近 5 条，正常显示（不加删除线）
        if history:
            done_text = "\n".join(history[-5:])
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": done_text},
            })

        # 当前步骤（加粗高亮）
        elements.append({
            "tag": "div",
            "text": {"tag": "lark_md", "content": f"**{current_action}**"},
        })

        # V1.2 (2026-05-21): 流式回复预览段已移除, 防止跟独立 final reply 消息重复
        # (Chris UX 反馈: 上下两段显示一样的东西). `reply_text` 参数保留兼容 caller,
        # `on_text_chunk` / `_pending_reply_text` 也保留 (未来可能用于其他渲染需求).
        # 用户体验: 卡片只显示 Steps (tool 调用) + status, final reply 走独立消息.
        _ = reply_text  # 显式标记参数仍被接收 (静默 unused 警告)

        # 底部状态栏：耗时 · 上下文 · 轮次 · Worker · Model
        elements.append({"tag": "hr"})
        time_str = f"{elapsed:.0f}s" if elapsed >= 1 else "刚开始"
        wt = u.get("worker_type", "")
        w_label = _shorten_worker_name(wt)
        # 优先用 sessions.json 里的真实 model（OpenClaw 路径），fallback backbone_model
        m_label = _shorten_model_name(u.get("session_model") or u.get("backbone_model", ""))
        parts = [f"⏱ {time_str}", f"📊 ctx {ctx_pct:.0f}%", f"🔄 T{turns}"]
        if w_label:
            parts.append(f"👷 {w_label}")
        if m_label:
            parts.append(f"🧠 {m_label}")
        elements.append({
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": " · ".join(parts)}],
        })

        # header 只保留螃蟹动画文字，不追加 ctx 百分比

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": header_text},
                "template": "turquoise",
            },
            "elements": elements,
        }

    def _build_error_card(self, error: str, context: str = "") -> dict:
        """构建错误卡片（红色醒目）。"""
        elements = [
            {
                "tag": "div",
                "text": {"tag": "lark_md", "content": f"**{error}**"},
            },
        ]

        if context:
            elements.append({
                "tag": "div",
                "text": {"tag": "lark_md", "content": context},
            })

        elements.append({"tag": "hr"})
        elements.append({
            "tag": "note",
            "elements": [
                {"tag": "plain_text", "content": f"{datetime.now().strftime('%H:%M:%S')} | 如需帮助请重试"},
            ],
        })

        return {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "⚠️ 出错了"},
                "template": "red",
            },
            "elements": elements,
        }

    # ── Channel interface ──

    async def start(self):
        """启动飞书 bot（ABC 接口，实际入口是 run()）。"""
        log.info("Starting Feishu channel...")
        # 实际启动逻辑在 run() 中（阻塞式），此方法仅满足 ABC 接口

    async def stop(self):
        """停止飞书 bot。"""
        log.info("Stopping Feishu channel...")
        for _name, _d in (
            ("inbound_debouncer", self._inbound_debouncer),
            ("inbox_debouncer", self._inbox_debouncer),
        ):
            try:
                await _d.close()
            except Exception as e:
                log.debug(f"{_name}.close error (ignored): {e}")

    async def _send_ask_options_card(self, chat_id: str, user_key: str) -> None:
        """bot 举手且带了推荐答案 ⇒ 正文发完之后补一张带按钮的卡。

        Chris 2026-10-06：「app 上那个选 A/B/C/D 回复的，飞书上也加一个，顺道的事。」
        点按钮走现成的 `ask_answer` 回调（`_on_card_action`）：把**完整答案**当作这个用户的新消息
        交给 bot，卡片收起按钮、标「✅ 已选择：…」。按钮上写短的按钮字，完整答案列在卡片正文里。
        """
        if not chat_id or self._core is None:
            return
        # A2UI 卡片（`<ask-form>` / `<confirm-action>` / `<ui-card>`）飞书不补文字版（Chris 12-29 18:31：
        # 飞书渲染不了这些卡，只收正文；卡片只在 App 上，见 closecrab/ui/）。
        try:
            pending = self._core.pop_pending_ask(user_key)
        except Exception:
            log.debug("取推荐答案失败", exc_info=True)
            return
        if not pending:
            return
        summary, options, labels = pending
        log.info("推荐答案按钮卡 → %s：%s %s", chat_id[-8:], summary, labels or options)
        lines = []
        actions = []
        for i, full in enumerate(options):
            label = (labels[i] if i < len(labels) else "") or full
            lines.append(f"{i + 1}. **{label}**" + (f" — {full}" if full != label else ""))
            actions.append({
                "tag": "button",
                "text": {"tag": "plain_text", "content": f"{i + 1}. {label}"[:20]},
                "type": "primary" if i == 0 else "default",
                "value": _create_feishu_card_envelope(
                    "ask_answer",
                    answer=full,
                    expected_user_open_id=user_key,
                    expected_chat_id=chat_id,
                    # 默认有效期太短：人常常过半小时才回来点（2026-10-06 点的时候已「卡片已过期」）。
                    # 给一天 —— 过时的选择题由 bot 自己判断（回答原样作为新消息进来，bot 看得懂上下文）。
                    expires_in_ms=24 * 3600 * 1000,
                ),
            })
        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"❓ {summary}"[:60]},
                "template": "orange",
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
                {"tag": "action", "actions": actions},
                {"tag": "note", "elements": [{"tag": "plain_text", "content": "点按钮回答，或者直接回复文字"}]},
            ],
        }
        # 点完之后 `_on_card_action` 从这里取原卡片，去掉按钮、加「已选择」。
        self._last_interactive_card[user_key] = card
        try:
            mid = await self._async_send_card_with_id(chat_id, card)
        except Exception as e:
            log.warning(f"推荐答案按钮卡发送失败: {e}")
            return
        if mid:
            # 记下来：用户从别处（app 按钮 / 通知 / 直接打字）回答了，这张卡也要收起按钮（`_close_ask_card`）。
            self._open_ask_cards[user_key] = (mid, card)

    async def _close_ask_card(self, user_key: str, content) -> None:
        """用户已经开口了（任何渠道）⇒ 把还挂着的推荐答案卡收起按钮、标上回了什么。

        Chris 2026-10-06：「我在手机 app 上点了回答之后，飞书这边的按钮会消失吗？」—— 原来不会，
        卡片一直挂着两颗能点的按钮，像是还在等。点卡片本身的按钮由 `_on_card_action` 收起；
        这里管的是**从别处回答**：app 快捷回复、通知按钮、直接打字/说话（都会走到 `_handle_message_async`）。
        """
        entry = self._open_ask_cards.pop(user_key, None)
        if not entry:
            return
        mid, card = entry
        self._last_interactive_card.pop(user_key, None)
        text = content if isinstance(content, str) else ""
        # 去掉 channel / 时间 / 来源那几行方括号头，只留用户说的话。
        said = " ".join(ln.strip() for ln in text.splitlines()
                        if ln.strip() and not ln.strip().startswith("[")).strip()
        note = f"✅ 已回复：{said[:40]}" if said else "✅ 已回复"
        kept = [e for e in card.get("elements", []) if e.get("tag") not in ("action", "note")]
        kept.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
        done = dict(card, elements=kept,
                    header={"title": card["header"]["title"], "template": "green"})
        try:
            await self._async_update_card(mid, done)
        except Exception as e:
            log.debug(f"收起推荐答案卡失败: {e}")

    async def send_message(self, target: str, text: str):
        """发送消息到指定 chat。"""
        await self._send_long(target, text)

    async def send_to_user(self, user_key: str, text: str):
        """发送消息给用户 (BotCore bg callback 用)。

        后台任务通知（task-notification）触发的回复走这里而不是主回复路径，
        所以语音处理要在这里再做一遍，规则与主路径一致：voice mode 整段念，
        否则只念 <voice-summary>。早先这里只发文字 —— 后台回复永远没有声音，
        标签还原样露在卡片里。
        """
        chat_id = self._user_chats.get(user_key)
        if not chat_id:
            log.warning(f"send_to_user: no known chat for {user_key}")
            return
        raw_text = text
        text, voice_file = self._extract_voice_file(text)
        text, voice_text = self._extract_voice_summary(text)
        if text:
            await self._send_long(chat_id, text)
            await self._send_ask_options_card(chat_id, user_key)
        if voice_file:
            asyncio.create_task(self._send_voice_file(chat_id, voice_file))
        # 念交给 BotCore（2026-12-09 第 3 步），规则跟主路径一样。
        msg = UnifiedMessage(channel_type="feishu", user_id=user_key, content="",
                             reply=lambda t: self._send_long(chat_id, t),
                             metadata={"chat_id": chat_id})
        asyncio.create_task(self._core.speak_reply(
            msg, raw_text,
            speech=SPEECH_VOICE if user_key in self._text_voice_mode_users else SPEECH_SUMMARY))

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested

    def run(self, core=None):
        """启动飞书 channel（阻塞式，类似 Discord 的 bot.run()）。"""
        if self._feishu_link:
            self._build_ws_client()

        # 创建 event loop
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._boot_time = time.time()  # self-restart 冷却基准

        # 初始化日志
        if self._log_chat_id:
            async def log_send(text):
                await self._async_send_text(self._log_chat_id, text)
            self._log_buffer = _LogBuffer(log_send)

        # 获取 bot 自身 open_id（feishu_link=off 不问飞书，用占位符 —— 跟取失败时同一个兜底）
        if self._feishu_link:
            self._fetch_bot_info()
        else:
            self._bot_open_id = "_UNKNOWN_BOT_"

        # 通知 Core
        loop.run_until_complete(self._core.on_channel_ready(self))
        self._ready = True

        # 注册飞书大脑桥 → Discord 语音 sidecar 可全双工复用 CloseCrabLLM
        # (Discord 麦克风进 → STT → CloseCrabLLM 飞书 worker → GeminiTTS → Discord 喇叭)
        try:
            from ..voice.discord_voice_sidecar import set_feishu_bridge
            # open_id 优先 allowed_open_ids; 为空时回落最近活跃的 user_chats (持久化加载)
            _voice_open_id = next(iter(self._allowed_open_ids), "")
            if not _voice_open_id and self._user_chats:
                _voice_open_id = list(self._user_chats.keys())[-1]
            _voice_chat_id = self._user_chats.get(_voice_open_id, "") if _voice_open_id else ""
            set_feishu_bridge(self, loop, _voice_open_id, chat_id=_voice_chat_id)
        except Exception as e:
            log.debug(f"注册 Discord 语音大脑桥失败 (不影响飞书/Discord TTS): {e}")

        # 注册飞书桥 → Zello PTT sidecar (接收方向: Zello → STT → BotCore)
        try:
            from ..voice.zello_voice_sidecar import set_feishu_bridge as zello_set_bridge
            zello_set_bridge(self, loop, _voice_open_id, chat_id=_voice_chat_id)
        except Exception:
            pass

        # 上线通知
        if self._log_chat_id:
            self._send_text(self._log_chat_id, f"🟢 **{self._bot_name}** 上线")

        log.info(f"Feishu channel ready: bot_open_id={self._bot_open_id}")
        log.info(f"Auto-respond chats: {self._auto_respond_chats}")

        # 启动 Inbox（Firestore listener 或 Bitable 轮询）
        if self._inbox:
            self._inbox.set_handler(self._on_inbox_message)
            # 「只通知」的消息（feishu-notify.py 交过来的）：零 turn，照原样发飞书 ＋ 扇给 App（12-10）
            if hasattr(self._inbox, "set_notify_handler"):
                self._inbox.set_notify_handler(self._on_inbox_notify)
            self._inbox.start(loop)
            log.info("Inbox started")

        # 有意重启：聊天里补一行「重启完成」（飞书 ＋ App）
        self._restart_notice_task = asyncio.ensure_future(self._post_restart_notice(), loop=loop)

        # /restart 后主动报到 + 暖 worker（读 .restart_greet marker）
        self._restart_greet_task = asyncio.ensure_future(
            self._post_restart_greet(), loop=loop,
        )

        # V22: 启动 V1 任务全局看门狗 ticker (fleet-level, 60s tick / 20min silence)
        self._watchdog_ticker_task = asyncio.ensure_future(
            self._global_watchdog_ticker(), loop=loop,
        )

        # 启动 Registry 心跳
        from ..utils.registry import heartbeat_loop
        inbox_cfg = {"project": self._inbox._project, "database": self._inbox._database} if self._inbox else {}
        self._heartbeat_task = asyncio.ensure_future(heartbeat_loop(self._bot_name, inbox_cfg.get("project"), inbox_cfg.get("database")), loop=loop)

        # 启动 Voice IO (LiveKit Worker, 如果配置启用)
        if self._livekit_config.get("enabled"):
            try:
                from ..voice.livekit_io import LiveKitVoiceIO
                # api_secret 只在 Secret Manager；读不到抛 SecretUnavailable，落到下面的 except。
                from ..utils.secrets import livekit_api_secret
                self._voice_io = LiveKitVoiceIO(
                    feishu_channel=self,
                    bot_name=self._bot_name,
                    lk_url=self._livekit_config["url"],
                    lk_api_key=self._livekit_config["api_key"],
                    lk_api_secret=livekit_api_secret(),
                    frontend_url=self._livekit_config["frontend_url"],
                    hmac_secret=self._livekit_config.get("hmac_secret"),
                    vertex_project=self._livekit_config.get("vertex_project"),
                    vertex_location=self._livekit_config.get("vertex_location", "global"),
                    stt_provider=self._livekit_config.get("stt_provider"),
                    stt_phrase_boost=bool(self._livekit_config.get("stt_phrase_boost", False)),
                )
                loop.run_until_complete(self._voice_io.start())
                # 如果 secret 是新生成的, 回写 Firestore 持久化, 重启后复用
                if self._voice_io.hmac_secret_was_generated:
                    try:
                        from google.cloud import firestore as _fs
                        from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
                        db = _fs.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
                        db.collection("bots").document(self._bot_name).set(
                            {"livekit": {"hmac_secret": self._voice_io.hmac_secret}},
                            merge=True,
                        )
                        log.info("Generated new HMAC secret and persisted to Firestore")
                    except Exception as e:
                        log.warning(f"Failed to persist HMAC secret to Firestore: {e}")
                log.info("LiveKit Voice IO started")
            except Exception as e:
                log.error(f"Failed to start Voice IO (continuing without): {e}", exc_info=True)
                self._voice_io = None

        # 启动 WebSocket（在后台线程中运行，因为 start() 会阻塞）
        # event loop 必须在主线程跑，否则 run_coroutine_threadsafe 的任务无法执行
        try:
            if self._feishu_link:
                ws_thread = threading.Thread(
                    target=self._ws_client.start, daemon=True, name="feishu-ws"
                )
                ws_thread.start()
            else:
                log.info("feishu_link=off：不连飞书 WebSocket（不起 feishu-ws 线程）")
            loop.run_forever()
        except KeyboardInterrupt:
            log.info("Feishu channel stopped by KeyboardInterrupt")
            # 必须重新抛出。吞掉它 → run() 正常返回 → main.py 的 exit_code 停在 0
            # → run.sh 把 0 判成「异常退出」，于是每次 `launcher.sh stop`（它发的是
            # SIGINT）都会：打一个假的 .dirty_restart 崩溃标记、把 FAIL_COUNT +1、
            # 而且**不退出反而 5 秒后重启**。那个假标记会给下一条用户消息前面插一句
            # 「本 bot 因崩溃重启，忽略之前的 teammate 消息」—— 一句不实的指令。
            # FAIL_COUNT 攒到 10 还会让 run.sh 彻底罢工。
            # 抛出去 main.py 就能判成 130，run.sh 认「信号停止，不重启」。
            # finally 里的清理在异常传播前照常执行。
            raise
        except SystemExit as e:
            if e.code == 42:
                log.info("Restart requested")
                self._restart_requested = True
        finally:
            # Voice IO 先收: 它的 server_task 跑在这个 loop 上,
            # loop 关之前必须把它 await 干净, 不然 livekit-server 那边
            # worker 状态会残留, 正在通话的用户也会突然没回应。
            if self._voice_io is not None:
                try:
                    loop.run_until_complete(
                        asyncio.wait_for(self._voice_io.stop(), timeout=5.0)
                    )
                except asyncio.TimeoutError:
                    log.warning("Voice IO stop timeout, forcing shutdown")
                except Exception as e:
                    log.warning(f"Voice IO stop failed: {e}")
            if hasattr(self, "_heartbeat_task") and not self._heartbeat_task.done():
                self._heartbeat_task.cancel()
            loop.run_until_complete(self._core.shutdown())
            loop.close()

    def _fetch_bot_info(self):
        """获取 bot 自身的 open_id。失败时设置占位符防止回复自身消息的无限循环。"""
        try:
            req = lark.BaseRequest.builder() \
                .http_method(lark.HttpMethod.GET) \
                .uri("/open-apis/bot/v3/info") \
                .token_types({lark.AccessTokenType.TENANT}) \
                .build()
            resp = self._client.request(req)
            if resp.success():
                data = json.loads(resp.raw.content)
                bot_info = data.get("bot", {})
                self._bot_open_id = bot_info.get("open_id", "")
                if not self._bot_open_id:
                    self._bot_open_id = "_UNKNOWN_BOT_"
                    log.error("Bot info returned empty open_id, using placeholder")
                else:
                    log.info(f"Bot info: open_id={self._bot_open_id}, "
                             f"name={bot_info.get('app_name', '')}")
            else:
                self._bot_open_id = "_UNKNOWN_BOT_"
                log.error(f"Failed to get bot info: {resp.code} {resp.msg}, using placeholder")
        except Exception as e:
            self._bot_open_id = "_UNKNOWN_BOT_"
            log.error(f"Failed to fetch bot info: {e}, using placeholder", exc_info=True)