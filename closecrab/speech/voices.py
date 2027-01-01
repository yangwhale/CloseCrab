"""App 里可选的 TTS 声音（Gemini TTS 预置音色，Chris 2026-12-31 12:34 挑的 18 个）。

`cc.profile.set` 的 `voice` 只收这里的名字（区分大小写，按这里的写法存进 `bots/{bot}.tts.voice`）。
性别和中文特征词给 App / 以后的选择界面复用。

注意：名单是「App 能选的」，不是「TTS 支持的全部」—— 主库里已有的值可以不在名单里
（例如 bunny 的 `Puck`），照常生效、照常回给 App，只是 App 不能把它设回去。
"""

from __future__ import annotations

#: 名字 → (性别, 中文特征词)。性别 "female" / "male"。
VOICES: dict[str, tuple[str, str]] = {
    # 女声
    "Achernar": ("female", "柔和"),
    "Aoede": ("female", "轻快"),
    "Despina": ("female", "顺滑"),
    "Erinome": ("female", "清晰"),
    "Gacrux": ("female", "成熟"),
    "Kore": ("female", "坚定"),
    "Leda": ("female", "青春"),
    "Sulafat": ("female", "温暖"),
    "Zephyr": ("female", "明亮"),
    # 男声
    "Achird": ("male", "友好"),
    "Alnilam": ("male", "坚定"),
    "Charon": ("male", "知性"),
    "Fenrir": ("male", "兴奋"),
    "Orus": ("male", "坚定"),
    "Rasalgethi": ("male", "知性"),
    "Sadachbia": ("male", "活泼"),
    "Schedar": ("male", "平稳"),
    "Zubenelgenubi": ("male", "随意"),
}

FEMALE: tuple[str, ...] = tuple(n for n, (g, _) in VOICES.items() if g == "female")
MALE: tuple[str, ...] = tuple(n for n, (g, _) in VOICES.items() if g == "male")


def is_valid(name: str) -> bool:
    """区分大小写。"""
    return name in VOICES
