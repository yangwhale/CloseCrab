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

"""主通道 host：飞书卡片和进度动画的纯函数 / 常量：卡片交互信封、进度 emoji、螃蟹动画、段子。

拆法见 docs/architecture.md 3.3.1。
"""

import logging
import time
from typing import Optional

from ...constants import G

log = logging.getLogger("closecrab.channels.host")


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
# 实际行为规则在 system prompt 的"交互模式"段定义 (system_prompt.py:build_system_prompt).
# 这样改规则只动 system prompt, 每条 user message 只多 5 个 token 不是 350.

# 俏皮话每 N 帧换一次（螃蟹晃 4 下换一句）
_TIP_CHANGE_EVERY = 2  # 动画帧换一句俏皮话的间隔（帧数）
# 从 Firestore config/global 读取，默认 5 秒（可在 Control Board 修改）
def _get_progress_throttle() -> float:
    return G.FEISHU_PROGRESS_INTERVAL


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
