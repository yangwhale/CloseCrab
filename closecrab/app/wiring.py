"""App 这一侧的装配：把 App 的功能接到下层（房间连接、播放状态）上。唯一的接口点（docs/architecture.md 3.5）。

下层（`livekit/`、`playback/`）不认识 App，只留了插槽；这里把 App 的实现塞进去：

- `AppRoomPlugin`（`livekit.room.RoomPlugin`）：起连接前配好聊天影子 / 历史音频的房间，
  起来后读名片并交给房间登记，每次连上注册 App 的 RPC 和进房事件，置位后补发底部状态行和播放状态。
- `playstate.STATE.listener = playsync.publish_play_state`：服务端播放状态的主监听（原来是 import `playsync` 时的副作用）。

`install()` 由 `main.py` 调一次，紧挨在 `AppChannel.attach()` 之前（Chris 2027-01-02 拍板，3.5.9）。
另起进程连房间的入口（`scripts/app-livekit-e2e.py`）也要先调它。漏了的话 `livekit.room.start()` 记 WARNING。

写法上一律 `模块.函数(...)`，每次调用时现查，不在 import / 注册时把函数捕获下来（3.5.3 细则 1）：
测试和 e2e 脚本对这些模块属性打的补丁照样生效。
"""

from __future__ import annotations

import logging

from ..core import turn_steps
from ..livekit import identity as lk_identity, room as lk_room
from ..playback import playstate
from . import attention as app_attention, history_audio as app_audio, chat_shadow as app_chat_shadow, profile as bot_profile
from . import playback_rpc, playsync, status

log = logging.getLogger("closecrab.voice.livekit_out")


class AppRoomPlugin(lk_room.RoomPlugin):
    """App 挂在房间连接上的那一份。四个阶段的内容原样搬自 `livekit/room.py` 的 `start()` / `_session()`。"""

    def starting(self, bot_name: str, room_name: str) -> None:
        """【调 `start()` 的线程】起连接线程之前：配好这个房间的聊天影子和历史音频目录。"""
        # App 聊天框的服务端影子记到这个房间（断线补拉用，见 `app_chat_shadow`）。失败不挡出声。
        try:
            app_chat_shadow.configure(bot_name, room_name)
        except Exception:
            log.warning("App 聊天影子初始化失败（不影响出声）", exc_info=True)
        # App 按住说话的原件按 clip id 存到同一个房间名的目录（`cc.audio` 取，见 `app_audio`）。
        app_audio.configure(room_name)

    def started(self, bot_name: str, room_name: str) -> dict | None:
        """【调 `start()` 的线程】连接线程起来之后：读名片，返回要跟 enabled=true 一起登记进 LiveKit 库的字段。"""
        # 名片（显示名 ＋ 头像 emoji）：从主库读一次，登记时一起抄进 LiveKit 库，App 随房间名单拿到（见 `bot_profile`）。
        bot_profile.init(bot_name, room_name)
        return bot_profile.registry_fields()

    def attach(self, room) -> None:  # noqa: ANN001
        """【livekit 线程】每次连上（含重连）、置 `_connected` 之前：在新 room 上注册 App 的 RPC 和进房事件。
        顺序照搬原来的 `_session`：playback RPC → history → turn_steps → audio → reply RPC → attention → profile → 进房事件。"""
        playback_rpc._register_playback_rpc(room)
        # App 断线回来补拉聊天记录（服务端影子，见 `app_chat_shadow`）。
        app_chat_shadow.register_history_rpc(room)
        # App 步骤详情页按日志 id 拉一轮的全部步骤（先内存后 Firestore，见 `core/turn_steps`）。
        turn_steps.register_turn_steps_rpc(room)
        # 历史行的音频按需取回（补拉出来的语音 / 回复行点播放时，见 `app_audio`）。
        app_audio.register_audio_rpc(room)
        # 回复语音本地按序播放：App 回 got / done（见 `_register_reply_rpc`）。
        playsync._register_reply_rpc(room)
        # 用户最后活跃时刻（`cc.attention` RPC ＋ 同名属性，App 闲置休眠的全局联动，见 `app_attention`）。
        app_attention.register(room)
        # App 改头像（以后也可能改显示名）：RPC `cc.profile.set`，写回主库和 LiveKit 库（见 `bot_profile`）。
        bot_profile.register(room)

        # 有人进房间：把服务端播放状态重发一遍（新设备 / 断线重连的立刻对齐，不用等下一次变化）。
        @room.on("participant_connected")
        def _on_join(participant):  # noqa: ANN001
            if lk_identity.is_app_identity(getattr(participant, "identity", None)):
                playsync.publish_play_state(playstate.STATE.touch())

    def connected(self, room) -> None:  # noqa: ANN001
        """【livekit 线程】置 `_connected` 之后：补发底部状态行和服务端播放状态。"""
        # 底部状态行补发一次：参与者属性跟着参与者走，重连后是新的参与者，旧值没了；
        # 启动时那份空闲状态也多半是在连上之前记下的（见 `app.status.publish_status_line`）。
        if status._last_status_text:
            status._spawn_publish_status(status._last_status_text)
        # 服务端播放状态也补发一次：bot 重连 / 重启时 App 早在房间里，收不到「有人进房间」那一包。
        playsync.publish_play_state(playstate.STATE.touch())


_plugin: AppRoomPlugin | None = None


def install() -> None:
    """【启动线程】幂等。挂 `AppRoomPlugin`、设播放状态主监听。要在房间连接 `start()` 之前调。"""
    global _plugin
    if _plugin is None:
        _plugin = AppRoomPlugin()
    lk_room.add_plugin(_plugin)
    playstate.STATE.listener = playsync.publish_play_state
    log.info("App 装配完成：房间插件已挂、播放状态监听已设")
