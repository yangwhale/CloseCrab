"""Model ID → 卡片上显示的短名。

⭐ 四个 channel（feishu / discord / dingtalk / web）都要显示当前模型，
   这份映射只能有一份 —— 2026-09-24 之前它私有在 feishu.py（现 channels/host/）里，
   于是只有飞书的**回复卡片**走了映射，`/status` 卡片和另外三个 channel
   全在打印 `claude-opus-5-5[1m]@default` 这种 30 字符的原始 ID。
⛔ 判据：**一个格式化函数只被一处调用、而同样的值在别处也要显示**，
   那不是「还没用上」，是已经漂了。
"""

import re

def shorten_model_name(raw: str) -> str:
    """将原始 model ID 转为简短显示名 (chris 的简写规则: G/C/O + 版本数 + 后缀)."""
    if not raw:
        return ""
    name = raw.rsplit("/", 1)[-1] if "/" in raw else raw
    name = name.split("@")[0]
    # 剥掉 [1m] 长上下文标记 (CC 内部后门, 不该出现在 user-facing 显示)
    name = name.replace("[1m]", "")
    _MAP = {
        # Claude
        "claude-opus-4-6": "Opus 4.6",
        "claude-opus-4-7": "Opus 4.7",
        "claude-opus-4-8": "Opus 4.8",
        "claude-opus-5": "Opus 5.0",
        "claude-opus-5-5": "Opus 5.5",
        "claude-sonnet-4-6": "Sonnet 4.6",
        "claude-sonnet-4-5": "Sonnet 4.5",
        "claude-haiku-4-5": "Haiku 4.5",
        "claude-sonnet-5": "Sonnet 5.0",
        # Gemini
        "gemini-3.8-flash": "G38F",
        "gemini-3.7-flash": "G37F",
        "gemini-3.7-pro": "G37P",
        "gemini-3.6-flash": "G36F",
        "gemini-3.5-flash": "G35F",
        "gemini-3.1-pro": "G31P",
        "gemini-3.1-flash": "G31F",
        "gemini-3.1-flash-lite": "G31FL",
        "gemini-3-flash": "G3F",
        "gemini-3-pro": "G3P",
        "gemini-2.5-pro": "G25P",
        "gemini-2.5-flash": "G25F",
        "gemini-2.5-flash-lite": "G25FL",
    }
    hit = _MAP.get(name)
    if hit:
        return hit
    # Fall back by normalizing the decorations providers keep adding, so a model
    # the table has not caught up with still renders short instead of dumping a
    # 30-character id onto the card. gemini-3.7-flash arrived as
    # "litellm/gemini-3.7-flash" and showed raw for exactly this reason.
    suffix = ""
    base = name
    if base.endswith("-preview"):
        base, suffix = base[: -len("-preview")], "-prev"
    base = re.sub(r"-\d{8}$", "", base)          # dated pins: -20251001
    hit = _MAP.get(base)
    if hit:
        return hit + suffix
    # 表里还没收录的 Claude 新版本按规则缩写：claude-opus-6-1 → Opus 6.1
    m = re.fullmatch(r"claude-(opus|sonnet|haiku)-(\d+)(?:-(\d+))?", base)
    if m:
        return f"{m.group(1).capitalize()} {m.group(2)}.{m.group(3) or 0}{suffix}"
    # 表里没有的 Gemini：标准档位按规则缩（gemini-4-flash → G4F），其余变体显示变体名。
    # 2026-12-13 Chris：hulk / tommy 的状态行把整串 gemini 模型 id 打出来，太长。
    m = re.fullmatch(r"gemini-(\d+)(?:\.(\d+))?-(.+)", base)
    if m:
        ver = m.group(1) + (m.group(2) or "")
        tier = {"flash": "F", "pro": "P", "flash-lite": "FL"}.get(m.group(3))
        if tier:
            return f"G{ver}{tier}{suffix}"
        # 带变体名的（gemini-<版本>-<变体>[-<思考档>]）显示变体名，思考档缩成一个字母：
        # 「<变体> H」。Chris 12-13：要看出用的是哪个变体，不要笼统写「Gemini 4」。
        parts = m.group(3).split("-")
        effort = _EFFORT_SHORT.get(parts[-1]) if len(parts) > 1 else None
        variant = "-".join(parts[:-1] if effort else parts).capitalize()
        return f"{variant}{' ' + effort if effort else ''}{suffix}"
    # 不带版本号的 Gemini 变体（gemini-<变体>-<思考档>）：如 gemini-helium-medium → Helium M。
    m = re.fullmatch(r"gemini-([a-z][a-z0-9-]*)", base)
    if m:
        parts = m.group(1).split("-")
        effort = _EFFORT_SHORT.get(parts[-1]) if len(parts) > 1 else None
        stem = parts[:-1] if effort else parts
        if effort and stem and stem[0] not in _GEMINI_GENERIC_TIERS:
            variant = "-".join(stem).capitalize()
            return f"{variant} {effort}{suffix}"
    # GPT 带变体名（gpt-<版本>-<变体>[-<思考档>]）：只留变体名 + 思考档，如 gpt-6.3-astra-medium → Astra M。
    m = re.fullmatch(r"gpt-\d+(?:\.\d+)?-([a-z][a-z0-9-]*)", base)
    if m:
        parts = m.group(1).split("-")
        effort = _EFFORT_SHORT.get(parts[-1]) if len(parts) > 1 else None
        stem = parts[:-1] if effort else parts
        if stem and stem[0] not in _GPT_GENERIC_TIERS:
            variant = "-".join(stem).capitalize()
            return f"{variant}{' ' + effort if effort else ''}{suffix}"
    return name


_EFFORT_SHORT = {"xhigh": "XH", "high": "H", "medium": "M", "low": "L", "minimal": "Min", "max": "Max"}
_GEMINI_GENERIC_TIERS = {"flash", "pro", "ultra", "nano"}
_GPT_GENERIC_TIERS = {"mini", "nano", "turbo", "pro", "codex"}


#: worker_type → 状态行上的两字母简称（飞书进度卡片底部、App 底部那行共用）。
_WORKER_SHORT = {"claude": "CC", "openclaw": "OC", "kilo": "KL", "gemini": "GM",
                 "jetski": "JS", "agy": "AG"}


def shorten_worker_name(worker_type: str) -> str:
    """worker_type → 简称。表里没有的取前两个字母大写；空串给 "?"（跟飞书卡片原来一样）。"""
    wt = worker_type or ""
    return _WORKER_SHORT.get(wt, wt[:2].upper() if wt else "?")
