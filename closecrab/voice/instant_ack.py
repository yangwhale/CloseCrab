"""Instant ack 词库 + 选择器 — 独立模块，不依赖 livekit。

Zello (子线程) 和 livekit_io (主线程) 都 import 这里，
避免 Zello import livekit_io 触发 silero 主线程注册限制。
"""

import random

_GREETINGS = [
    "嗨！你好你好！", "哟！来了来了！", "嘿，在呢在呢，说吧！",
    "诶！又见面啦！", "Roger roger，我在线！",
    "收到收到，Jarvis 已上线！", "哟呵，今天精神不错啊！",
    "Copy that，说吧老板！",
]
_GENERIC = [
    "Roger，收到，让我想想！", "Copy that，马上整！",
    "收到收到，这就安排！", "10-4，容我三秒！",
    "Roger that，有点东西啊！", "Copy，等我查查看！",
    "收到，这个我知道，稍等！", "Roger，来活了来活了！",
    "收到收到，搁这等着！", "Copy that，冲了冲了！",
    "10-4，让我捋一捋！", "Roger，脑子已经转起来了！",
    "收到，大脑加载中！", "Copy copy，马上出活！",
    "Roger that，问对人了！", "收到，这题我会！",
    "10-4 老板，安排上了！", "Roger，整起来整起来！",
]
_JOKE = [
    "Roger，我的快乐回来了！", "Copy that，你说我听着！",
    "10-4 老板，遵命遵命！", "Roger，随叫随到！",
    "Copy that，你可算来了！", "Roger roger，来活了，兴奋！",
    "收到收到，不嘻嘻，认真给你整！",
    "10-4，Jarvis 待命中，说吧！",
]
_LONG = [
    "Roger，这个得想想，你等一下下！",
    "Copy that，让我翻翻资料！",
    "收到收到，有点复杂，我捋一捋！",
    "Roger，这个烧脑，仔细想想再回你！",
    "10-4，内容有点多，整理一下！",
    "Copy that，含金量太高了，好好想想！",
    "Roger，这题硬控我了，等我缓缓！",
    "收到，让我翻翻 wiki 再回你！",
]

_GREETING_TRIGGERS = frozenset((
    "嗨", "hi", "hey", "嘿", "你好", "早", "早上好", "晚上好",
    "嗨嗨", "嗨嗨嗨", "hello", "哈喽",
))


# ── App 外接麦模式用的（Chris 12-22 17:30：贴着我的说话习惯，通用，像过了脑子；40 多句都要用上）──────────
#
# 应的时候还没转写，不知道说了什么，所以每句都得放在哪儿都不错：只表示「听到了 / 在想」，
# **不答应、不下结论**（「没问题」「马上改」「这题我会」都不行 —— 他可能是在问该不该删）。
# 依据：最近 21 天 938 条按住说话，约一成 ≤8 字（哈喽 / 嗯 / 好），一半以上超过 30 字、一次讲好几层。
# 每句连标签 ≤30 字，才进语音缓存；改了要重新预存（跑一遍合成就行）。
_APP_SHORT = [
    "[friendly] 哎，在呢。", "[friendly] 嗯，我听着呢。", "[casually] 来了来了。", "[friendly] 在的，你说。",
    "[casually] 嗯嗯，听到了。", "[friendly] 哎，听见了。", "[casually] 嗯，我在这儿。", "[friendly] 听得见，听得见。",
]
_APP_MID = [
    "[thinking] 嗯，我想一下啊。", "[thinking] 我琢磨一下。", "[thinking] 等我捋一捋。", "[casually] 嗯，我先看看。",
    "[thinking] 我过过脑子。", "[thinking] 让我想想怎么说。", "[casually] 稍等，我理一理。", "[thinking] 我先消化一下。",
    "[curiosity] 哦，这个啊，我想想。", "[thinking] 嗯，这个我得看看。", "[casually] 听到了，我合计合计。",
    "[casually] 等下啊，我看一眼。", "[thinking] 我认真想一下。", "[curiosity] 有点意思，我想想。",
    "[thinking] 嗯，我掂量掂量。", "[casually] 好，听到了，我看看。",
]
_APP_LONG = [
    "[thinking] 信息量不小，我理一理。", "[thinking] 我得好好解读一下。", "[seriously] 这个我得认真处理一下。",
    "[casually] 说得挺细，我挨个看看。", "[thinking] 我先把你的意思捋顺。", "[casually] 都听到了，我慢慢理。",
    "[seriously] 这个不能随便答，我想想。", "[thinking] 容我仔细琢磨琢磨。", "[thinking] 我拆开来一点点看。",
    "[thinking] 我先抓抓重点啊。", "[casually] 等我消化消化。", "[thinking] 这段我得细品一下。",
    "[casually] 听完了，我整理下思路。", "[thinking] 嗯，我得动动脑子。", "[seriously] 我从头到尾过一遍。",
    "[thinking] 让我想清楚再回你。",
]
APP_ACKS = _APP_SHORT + _APP_MID + _APP_LONG

#: 按说话时长（只算有人声的秒数）分档。
_SHORT_SECONDS = 1.8
_LONG_SECONDS = 7.0

_bags: dict = {}
_last: list = []


def _draw(name: str, pool: list) -> str:
    """像抽牌：一档抽完一轮才重洗，保证每句都轮得到、不连着重复。"""
    bag = _bags.get(name)
    if not bag:
        bag = random.sample(pool, len(pool))
        if _last and bag[-1] == _last[0]:
            bag.reverse()
        _bags[name] = bag
    ack = bag.pop()
    _last[:] = [ack]
    return ack


def pick_ack_by_seconds(seconds: float) -> str:
    """还没转写时按说了多久挑一句（App 外接麦模式）。"""
    if seconds < _SHORT_SECONDS:
        return _draw("short", _APP_SHORT)
    return _draw("long", _APP_LONG) if seconds >= _LONG_SECONDS else _draw("mid", _APP_MID)


def pick_instant_ack(user_text: str = "") -> str:
    """根据用户输入选一句即时应答。空文本 = 通用 ack (PTT 松手时 STT 还没出来)。"""
    t = user_text.strip().lower()
    if not t:
        return random.choice(_GENERIC)
    if t in _GREETING_TRIGGERS:
        return random.choice(_GREETINGS)
    if len(t) > 30:
        return random.choice(_LONG)
    return random.choice(_GENERIC + _JOKE)
