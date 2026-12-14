"""一轮的概括式短标题 —— App 步骤页 / sidebar tab 顶上那行（2026-12-14 晚）。

Chris 22:07：「这标题也不够短呢」。App 73992c3 起标题是从用户原话里截第一句（15 个汉字），
截出来的是「请安装 CloseCrab App（仓库…」—— 又长又没抓住重点。要的是「装 App 73992c3」这种
4–10 个字、动宾结构的概括。

做法：一轮开始时 BotCore 起一个**不等它的**后台任务调 Haiku 生成标题（`generate`），回来后
写进这一轮的状态（`cc.bot.state.title`）、内存步骤（`cc.turn.steps` 回包的 `title`）和
Firestore `logs/{id}.title`。失败 / 超时就什么都不写 —— App 照旧用它自己的截断规则兜底
（`CCTurnTitle.short`），所以这里没有服务端版的截断。

- 后台汇报轮（CLI 注入的 `<task-notification>`）不调模型，直接「后台汇报」（`quick_title`）；
- inbox 合并的轮次（`[本轮有 N 件任务同时到期…]`）每件取开头一段拼起来喂给模型；
- 客户端复用 `utils.info_scorer` 那个 Vertex 客户端（同一套 ADC / 服务账号，不新增凭据）。

纯逻辑 ＋ 一个可注入的客户端，能直接单测。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Optional

log = logging.getLogger("closecrab.core.turn_title")

__all__ = ["BACKGROUND_TITLE", "quick_title", "build_input", "clean_title", "generate"]

BACKGROUND_TITLE = "后台汇报"
#: Haiku 4.5（Vertex 上的 ID 带 @ 日期）。环境变量可换。
MODEL = os.environ.get("TURN_TITLE_MODEL", "claude-haiku-4-5@20251001")
TIMEOUT_S = float(os.environ.get("TURN_TITLE_TIMEOUT_S", "5"))
#: 喂给模型的输入上限（字符）。
MAX_INPUT = 1000
#: 合并轮次每件取多少字。
PER_ITEM = 300
#: 标题长度上限（显示宽度，中文两格）—— 超了就当模型没听话，不用（App 兜底）。
MAX_COLUMNS = 26

_TAG_RE = re.compile(r"\[(?:channel|当前时间|来自)[^\]]*\]\s*")
_FROM_RE = re.compile(r"\[from:\s*([^\]]*)\]\s*")
_INBOX_FROM_RE = re.compile(r"\[from:\s*Inbox\s*·\s*([^\]\n]+?)\s*\]")
_MERGED_HEAD_RE = re.compile(r"\[本轮有[^\]\n]*\]")
_MERGED_ITEM_RE = re.compile(r"【\d+/\d+\s*·\s*来自\s*([^】\n]*)】")
_ATTACH_RE = re.compile(r"\[Attached (?:image|file): ([^\]\(]*?)\s*(?:\(saved at [^\)]*\))?\]")


def quick_title(text: str) -> Optional[str]:
    """不用调模型就能定的标题：后台汇报轮 ⇒「后台汇报」；否则 None。"""
    if "<task-notification" in (text or ""):
        return BACKGROUND_TITLE
    return None


def build_input(raw: str) -> str:
    """用户原话（带通道标记的原文）⇒ 喂给模型的那段：去标记、附件换成一个词、合并轮次每件取开头。

    inbox 的发件人保留成「来自 tommy：」—— 「装 App」是 tommy 汇报装好了还是派 tommy 去装，模型得知道。
    """
    s = raw or ""
    sender = ""
    m = _INBOX_FROM_RE.search(s)
    if m:
        sender = m.group(1).strip()
    s = _TAG_RE.sub("", s)
    s = _FROM_RE.sub("", s)
    s = s.replace("[系统事件]", "系统事件：")
    s = _ATTACH_RE.sub(lambda mm: f"[附件 {mm.group(1).strip()}]", s)
    if _MERGED_HEAD_RE.search(s):
        s = _MERGED_HEAD_RE.sub("", s)
        parts = _MERGED_ITEM_RE.split(s)
        # split 结果：[前缀, 发件人1, 正文1, 发件人2, 正文2, …]
        items = []
        for i in range(1, len(parts) - 1, 2):
            body = parts[i + 1].strip()
            if body:
                items.append(f"- 来自 {parts[i].strip()}：{body[:PER_ITEM]}")
        if items:
            s = f"（{len(items)} 件任务合并处理）\n" + "\n".join(items)
            sender = ""
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if sender and s:
        s = f"来自 {sender}：{s}"
    return s[:MAX_INPUT]


_PROMPT = """\
给下面这一轮对话起一个标题，显示在手机任务列表上，让人一眼看出这一轮在干什么。

要求：
- 中文 4 到 10 个字，宁短勿长（英文内容就用 2 到 5 个英文单词）
- 动宾结构，只抓一件最主要的事，不要照抄第一句、不要罗列细节
- 名字能省就省：「CloseCrab App」说成「App」
- 不加标点、引号、书名号，不写「用户」「请」「帮我」这类字
- 保留关键标识：提交号、文件名、bot 名、PR/issue 号
- 只输出标题本身，一行，不解释

例子：
请安装 CloseCrab App（仓库 ~/agent-starter-swift，提交 73992c3：步骤页标题改成…  →  装 App 73992c3
语音暂停以后再点继续就没声音了，你看下是不是 bug  →  修语音暂停 bug
看看现在 v7 的卡还有多少预定，下周够不够用  →  查卡预定情况
来自 tommy：已自重启完成，当前已加载 CloseCrab 提交 94eabf9  →  tommy 重启完成
（2 件任务合并处理）- 来自 tommy：装好了 fe00ce2 - 来自 hulk：漏洞修完了  →  装好 App 和修完漏洞
Why does the websocket reconnect loop keep spinning on iPad  →  Debug iPad reconnect loop

这一轮：
<turn>
%s
</turn>"""

_STRIP_CHARS = " \t\r\n\"'“”‘’「」『』《》【】()（）[]<>.,，。！？!?;；:：、·…-—*`#"


def _width(s: str) -> int:
    return sum(2 if ord(c) > 0x2E7F else 1 for c in s)


def clean_title(raw: str) -> Optional[str]:
    """模型输出 ⇒ 能用的标题；不像标题（空、多行解释、太长）就 None（App 兜底）。"""
    if not raw:
        return None
    line = next((x.strip() for x in raw.strip().splitlines() if x.strip()), "")
    line = re.sub(r"^(?:标题|title)\s*[:：]\s*", "", line, flags=re.I)
    line = line.strip(_STRIP_CHARS)
    line = re.sub(r"[。！？!?；;，,]+$", "", line).strip()
    line = re.sub(r"\s+", " ", line)
    if line and _width(line) > MAX_COLUMNS:
        # 模型偶尔罗列两件事（「装 App 6168635 并测试文件查看」）：只留第一件
        head = re.split(r"\s*(?:并且|并|以及|及|，|,|;|；| and )\s*", line, maxsplit=1)[0].strip()
        # 前半截太短（「好的」）或者是在答话（「好的，这一轮的标题…」）就不算
        line = head if _width(head) >= 6 and not re.match(r"(?:好的|好|嗯|标题|这一轮)", head) else ""
    if not line or _width(line) > MAX_COLUMNS:
        return None
    return line


_client = None


async def _default_client():
    """复用 info_scorer 的 Vertex 客户端（同一个 ADC，连接复用）。"""
    global _client
    if _client is None:
        from closecrab.utils.info_scorer import _get_client
        _client = await _get_client()
    return _client


async def generate(raw_user_text: str, *, client=None, timeout: float = TIMEOUT_S,
                   model: str = MODEL) -> Optional[str]:
    """一轮的短标题。**永远不抛**：后台汇报轮直接给；调模型失败 / 超时 / 输出不像标题都返回 None。"""
    try:
        q = quick_title(raw_user_text)
        if q:
            return q
        text = build_input(raw_user_text)
        if not text:
            return None
        if client is None:
            client = await _default_client()
        if client is None:
            return None
        resp = await asyncio.wait_for(
            client.messages.create(
                model=model, max_tokens=40,
                messages=[{"role": "user", "content": _PROMPT % text}],
            ),
            timeout=timeout,
        )
        out = "".join(getattr(b, "text", "") or "" for b in (getattr(resp, "content", None) or [])
                      if getattr(b, "type", None) == "text")
        title = clean_title(out)
        if title is None:
            log.info("标题模型输出不像标题，丢弃: %r", out[:80])
        return title
    except asyncio.TimeoutError:
        log.info("标题生成超时（%.0fs），App 用截断兜底", timeout)
        return None
    except Exception as e:  # noqa: BLE001 —— 旁路，不许冒出去
        log.info("标题生成失败，App 用截断兜底: %s", e)
        return None
