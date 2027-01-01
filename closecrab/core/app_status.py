"""App 聊天页底部那行小灰字（参与者属性 `cc.status`）的内容。

跟飞书进度卡片底部那行是同一份信息（host `progress.py` `_build_progress_card` 的状态栏）：

    ⏱ 45s · 📊 ctx 74% · 🔄 T40 · 👷 CC · 🧠 Opus 5.5

只是飞书那边服务端拼好字、每次改卡片时带上耗时；App 这边**服务端只给原料**，字由 App 拼：

    {"busy": true, "started_at": 1765600000.0, "ctx_pct": 74, "turns": 40,
     "worker": "CC", "model": "Opus 5.5"}

- 耗时不发 —— 给 `started_at`（epoch 秒），App 本地每秒算。服务端每秒推一次属性等于拿信令刷屏。
- `busy=false` 时 `started_at` 为 null，App 只显示 ctx · 轮次 · worker · 模型。

纯逻辑，不碰 IO，方便测。发送在 `voice/livekit_out.publish_status`（去重 + 限频），
调用点在 `bot/botcore.py`（一轮开始 / 过程中 / 结束）和 LiveKit 通道启动时（空闲那一份）。
"""

from __future__ import annotations

from typing import Optional

from .model_display import shorten_model_name, shorten_worker_name

__all__ = ["build_app_status"]


def _int(v) -> int:  # noqa: ANN001
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return 0


def build_app_status(usage: Optional[dict], *, busy: bool,
                     started_at: Optional[float] = None) -> dict:
    """`BotCore.get_context_usage()` 那份 dict → `cc.status` 的 JSON 对象。

    字段取法跟飞书卡片逐项一致：ctx 用 `usage_pct`、轮次用 `turns`、
    模型优先 `session_model`（worker 实际在用的）再退 `backbone_model`。
    """
    u = usage or {}
    return {
        "busy": bool(busy),
        "started_at": round(float(started_at), 3) if (busy and started_at) else None,
        "ctx_pct": _int(u.get("usage_pct", 0)),
        "turns": _int(u.get("turns", 0)),
        "worker": shorten_worker_name(str(u.get("worker_type") or "")),
        "model": shorten_model_name(str(u.get("session_model") or u.get("backbone_model") or "")),
    }
