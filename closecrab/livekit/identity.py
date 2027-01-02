"""房间里谁是 App 上的真人：identity 规则，以及「此刻房间里有哪些 App」。

回复音频、播放同步、卡片推送、附件、注意力、名片都按这条规则挑接收方或校验调用方。
"""

from __future__ import annotations

import logging
import re

from . import state

log = logging.getLogger("closecrab.voice.livekit_out")


#: token 服务（livekit-frontend `app/api/token/route.ts`）给浏览器和原生 app 签的 identity：
#: `voice_assistant_user_${crypto.randomUUID()}` —— randomUUID 输出小写 v4 UUID。
#: ⚠️ 那边改了 identity 规则，这里必须跟着改，否则 app 发的字全被丢掉、回复音频也发不到。
_APP_IDENTITY_RE = re.compile(
    r"^voice_assistant_user_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def is_app_identity(identity) -> bool:  # noqa: ANN001
    """发送方是不是 app / 浏览器里的真人。bot 的嘴（`*-speaker`）、语音助手（`agent-*`）、
    别的 bot 都天然不匹配 —— 精确匹配比「排除这几种」更紧，以后多一种机器参与者也进不来。"""
    return isinstance(identity, str) and _APP_IDENTITY_RE.fullmatch(identity) is not None


def app_identities(room) -> list[str]:  # noqa: ANN001
    """房间里所有 app 用户的 identity（`is_app_identity` 那条规则）。"""
    try:
        parts = list((room.remote_participants or {}).values())
    except Exception:  # noqa: BLE001
        log.debug("读房间参与者失败，按没有 App 算", exc_info=True)
        return []
    return [p.identity for p in parts if is_app_identity(getattr(p, "identity", None))]


def _current_apps() -> list[str]:
    room = state._room
    if room is None or not state._connected:
        return []
    return app_identities(room)
