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

"""BotCore 的消息入口、多通道镜像、每用户锁。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
import time
from typing import Optional, TYPE_CHECKING

from ..core.types import UnifiedMessage

if TYPE_CHECKING:
    from ..channels.base import Channel

log = logging.getLogger("closecrab.core.bot")


def _app_queue_state(line_id: str, state: str) -> None:
    """App 那一行的状态改了（排队中 / 已交给 bot / 已取消）：改影子、推给所有 App（数据包 `cc.line.state`）。旁路，出错只记日志。"""
    try:
        from closecrab.app import chat_shadow as app_chat_shadow
        from closecrab.voice import livekit_out
        row = app_chat_shadow.set_state(line_id, state)
        if row:
            livekit_out.publish_line_state(row)
    except Exception:  # noqa: BLE001
        log.debug("App 行状态推送失败 %s", line_id, exc_info=True)


class RoutingMixin:

    async def submit_from_channel(self, msg: UnifiedMessage, source: "Channel") -> None:
        """副通道进来的一条用户消息：先同步显示到其他通道，再跑这一轮。

        必须在主通道的 loop 里调（副通道用 `run_coroutine_threadsafe(..., core.loop)` 投递）。
        """
        others = [ch for ch in self._channels if ch is not source]

        # ⓪ 用户暂停着又发来新消息 ⇒ 解除暂停（同飞书那一处；飞书接这一轮时那边再调一次是空操作）。
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            try:
                from closecrab.bot.voice_client import get_client as _vc
                _vc().user_message(msg.content, f"{msg.channel_type}:{msg.metadata.get('source', '')}")
            except Exception:
                log.debug("解除暂停失败（语音栈可能没起）", exc_info=True)

        # ① 显示。打字的那条先等回显发出去再处理（聊天记录里先看到自己说的话）；
        #    按住说话的回显不挡处理 —— 实测飞书发消息约 0.85 s，串行等它会让 bot 晚 0.85 s 才开始想。
        for ch in others:
            show = self._show_user_message(ch, msg)
            if msg.metadata.get("voice"):
                asyncio.ensure_future(show)
            else:
                await show

        # ② 跑这一轮。
        for ch in others:
            try:
                if await ch.host_turn(msg):
                    return
            except Exception:
                log.warning("通道接这一轮失败，换下一个: %s", type(ch).__name__, exc_info=True)
        try:
            await self._run_app_turn(msg, source)
        finally:
            # 没有通道接、BotCore 自己跑的这一轮也要消费 `.self_restart`（通道收尾碰不到它）
            await self.after_turn(msg.user_id)

    async def _try_app_stop(self, msg: UnifiedMessage):
        """没有通道接、BotCore 自己跑的 App 那一轮（主通道是 Discord / 钉钉，或飞书还没私聊过）：
        急停词和 `/stop` 在这里拦，**拿 per-user lock 之前** —— 不然 bot 干长活时它排在 lock 后面，
        活干完才轮到它，停了等于没停。

        跟飞书 `_handle_message_async` 同一套语义：先剥 `[channel: …][当前时间: …][from: …]` 头，
        整句急停词 → 中断，没在忙就照常交给模型（飞书打字「停」也是这样）；`/stop` → 中断，
        没在忙回「当前没有正在执行的操作」。别的 `/命令` 是各通道自己的，这里不管。
        """
        from ..core.playback_intent import ControlReply
        from ..core.step_format import split_channel_header
        from ..core import stop_commands
        _, body = split_channel_header(msg.content)
        is_cmd = body.lower() == "/stop"
        if not is_cmd and stop_commands.match(body) is None:
            return None
        try:
            interrupted = bool(await self.interrupt_worker(msg.user_id))
        except Exception as e:  # noqa: BLE001
            log.error("App 急停：interrupt_worker 失败: %s", e, exc_info=True)
            return ControlReply(f"⚠️ 急停失败：{e}", action=stop_commands.STOP, ok=False)
        log.info("App 急停「%s」 interrupted=%s", body[:10], interrupted)
        if interrupted:
            return ControlReply(stop_commands.REPLY_STOPPED, action=stop_commands.STOP, ok=True)
        if is_cmd:
            return ControlReply(stop_commands.REPLY_IDLE, action=stop_commands.STOP, ok=False)
        return None

    async def _run_app_turn(self, msg: UnifiedMessage, source: "Channel") -> None:
        result = None
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            result = await self._try_app_stop(msg)
        if result is None:
            result = await self.handle_message(msg)
        if not result:
            return
        from ..core.playback_intent import is_control_reply
        route = ""
        if not is_control_reply(result):
            # 语音模式（App 按住说话）先念：统一播放器收下的话，回复文字在它收下那一刻就推进
            # App 聊天框（ccr-<fid>），这里再发一遍就是同一句两个气泡。没收下才发文字。
            route = await self.speak_reply(msg, str(result))
        if route != "player":
            try:
                await msg.reply(str(result))
            except Exception:
                log.warning("回复交回来源通道失败: %s", type(source).__name__, exc_info=True)

    @staticmethod
    async def _show_user_message(ch: "Channel", msg: UnifiedMessage) -> None:
        try:
            await ch.show_user_message(msg.user_id, msg)
        except Exception as e:  # noqa: BLE001
            # 回显失败不挡处理（原来就是这样）。
            log.warning("同步用户消息到 %s 失败（不影响处理）: %s", type(ch).__name__, e)

    async def mirror_user_message(self, msg: UnifiedMessage, source: "Channel") -> None:
        """主通道里主人自己发的一条（飞书私聊），同步显示到副通道（App）。不挡处理。

        Chris 12-09 20:55：App 说的话飞书看得见，飞书说的话 App 里什么都没有 —— 补上反方向。
        """
        for ch in self._channels:
            if ch is not source:
                asyncio.ensure_future(self._show_user_message(ch, msg))

    async def finish_reply(self, msg: UnifiedMessage, result: str, source: "Channel",
                           shown: Optional[str] = None, *, speech: Optional[str] = None,
                           origin: str = "") -> str:
        """主通道显示完一轮回复之后调：先按语音模式念（`speak_reply`），
        `shown` 给了（这一轮是主人在主通道私聊里发的，或 inbox 触发的）就再同步到其他通道。

        念了且统一播放器收下的，回复文字在播放器收下那一刻就推进 App（`publish_reply_text`，不等轮到它念），
        这里再发一遍就是同一句两个气泡，所以只在没进播放器时发。
        `speech` 透传给 `speak_reply`（inbox 那条路用）；`origin` 是这一轮从哪条路来的，
        不给就取 `msg.metadata["source"]`，再不行用 `msg.channel_type`。
        """
        route = await self.speak_reply(msg, result, speech=speech)
        if shown and route != "player":
            origin = origin or str(msg.metadata.get("source") or "") or msg.channel_type
            await self.broadcast_external("reply", shown, source, origin=origin,
                                          user_key=msg.user_id)
        return route

    async def broadcast_external(self, kind: str, text: str, source: Optional["Channel"], *,
                                 sender: str = "", origin: str = "inbox", human: bool = False,
                                 user_key: str = "") -> None:
        """一件在 `source` 通道里发生的事，显示到会话挂着的**其他**通道（2026-12-10）。

        Chris 的口径：inbox 消息本身触发一个新 turn；往哪个通道显示只是显示流的岔路，
        谁开着就给谁推，飞书和 LiveKit 对等。所以扇出写在这一处，通道只管画
        （`Channel.show_external`）：

            incoming  收到的指令 / 消息（`sender` 谁发的，`human` 是不是真人）
            reply     bot 的回复
            notice    进度 / 回执

        现在 inbox 还是由主通道（飞书 / Discord）收、在那条路上「开岔」调这里；
        长期结构是 inbox 由 BotCore 持有、通道只管显示，到时调用点挪进来、这个函数不用变。
        单个通道显示失败只记一笔，不挡别的通道、不挡这一轮。
        """
        if not text or not text.strip():
            return
        channels = list(getattr(self, "_channels", None) or [])
        if not any(ch is not source for ch in channels):
            return
        uk = user_key or self.session_key()
        for ch in channels:
            if ch is source:
                continue
            try:
                await ch.show_external(uk, kind, text, sender=sender, origin=origin, human=human)
            except Exception as e:  # noqa: BLE001
                log.warning("%s 同步到 %s 失败: %s", kind, type(ch).__name__, e)

    async def notify_session(self, user_key: str, text: str, source: "Channel",
                             spoken: str = "") -> None:
        """副通道里发生了一件要让人知道的事（例如「App 的语音没识别出来」），同步到其他通道显示。

        `spoken` 非空：再念一句（要带情绪标签，见 `speak_text`）。
        """
        for ch in self._channels:
            if ch is source:
                continue
            try:
                await ch.show_notice(user_key, text)
            except Exception as e:  # noqa: BLE001
                log.warning("提示同步到 %s 失败: %s", type(ch).__name__, e)
        if spoken:
            try:
                await self.speak_text(spoken, user_key=user_key)
            except Exception as e:  # noqa: BLE001
                log.warning("提示念不出来: %s", e)

    async def _acquire_user_task_lock(self, user_key: str) -> asyncio.Lock:
        """获取 per-user 任务串行化 lock，老任务卡死则强制 evict。

        语义对齐 OpenClaw createSequentialQueue：
        - 同一用户的多条消息按 FIFO 顺序处理
        - 任一任务持有 lock 超过 _user_task_timeout 秒 → log + interrupt worker
        - interrupt 让 worker.send() 返回，老任务自然释放 lock，新任务能拿到
        - 强制 evict 后再用 10s 兜底拿 lock；仍拿不到说明出大问题，直接抛
        """
        lock = self._user_task_locks.setdefault(user_key, asyncio.Lock())
        try:
            await asyncio.wait_for(
                lock.acquire(), timeout=self._user_task_timeout,
            )
            return lock
        except asyncio.TimeoutError:
            log.warning(
                f"User task lock timeout ({self._user_task_timeout}s) for "
                f"{user_key}, evicting stale task by interrupting worker"
            )
            worker = self._workers.get(user_key)
            if worker and worker.is_alive():
                self._interrupted_turns.add(user_key)
                try:
                    await worker.interrupt()
                except Exception as e:
                    log.warning(f"Worker interrupt during eviction failed: {e}")
            await asyncio.wait_for(lock.acquire(), timeout=10.0)
            log.info(f"Lock acquired after evicting stale task for {user_key}")
            return lock

    async def handle_message(self, msg: UnifiedMessage) -> str:
        """处理来自 Channel 的消息，路由到对应 Worker。

        Returns:
            Worker 的回复文本
        """
        import time as _t
        _hm_t0 = _t.monotonic()
        user_key = msg.user_id
        on_progress = msg.metadata.get("on_progress")
        on_tui_step = msg.metadata.get("on_tui_step")

        def _finish_fast_app_line() -> None:
            _al = str(msg.metadata.get("app_line") or "")
            if not _al:
                return
            try:
                from closecrab.core import app_queue as _aq
                if _aq.state(_al) == _aq.QUEUED and _aq.start(_al):
                    _aq.finish(_al)
            except Exception:  # noqa: BLE001
                log.debug("App 排队状态收尾失败", exc_info=True)

        # 播放控制口令（暂停/继续/重播/前进/后退）直通播放器，不进模型。
        # 必须在拿 per-user lock **之前**：bot 干长活时 lock 被占着，口令要立刻生效。
        # web 是对外 channel（没有语音），bot 间派活（team）也不是人在发口令，都不拦。
        # 回执是 ControlReply，channel 见到它只发文字、不进 TTS，见 playback_commands。
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            from closecrab.bot.playback_commands import try_handle as _try_playback_cmd
            _pb_reply = _try_playback_cmd(msg.content)
            if _pb_reply is not None:
                _finish_fast_app_line()
                log.info("[handle_message] 播放口令直通: %s (%.0fms)",
                         _pb_reply.action, (_t.monotonic() - _hm_t0) * 1000)
                return _pb_reply

        # `/cardsync on|off|status` 与 `/lecture`（及 `/lon` `/loff` `/lstatus`）：飞书 / App 都从这里进来，不进模型、不出声。
        if msg.channel_type != "web" and not msg.metadata.get("is_team_task"):
            try:
                _cs = await self._try_card_sync_command(msg.content)
            except Exception:  # noqa: BLE001
                log.warning("/cardsync 处理失败", exc_info=True)
                _cs = None
            if _cs is not None:
                _finish_fast_app_line()
                from closecrab.core.playback_intent import ControlReply
                return ControlReply(_cs, action="cardsync", ok=True)
            try:
                _lm = await self._try_lecture_command(msg.content)
            except Exception:  # noqa: BLE001
                log.warning("/lecture 处理失败", exc_info=True)
                _lm = None
            if _lm is not None:
                _finish_fast_app_line()
                from closecrab.core.playback_intent import ControlReply
                return ControlReply(_lm, action="lecture", ok=True)
        try:
            await self.refresh_card_sync()
        except Exception:  # noqa: BLE001
            log.debug("刷新 ui_card_sync / lecture_media 失败", exc_info=True)

        log.info("[handle_message] 等 lock: user=%s channel=%s", user_key[:12], msg.channel_type)
        lock = await self._acquire_user_task_lock(user_key)
        log.info("[handle_message] lock 拿到: %.0fms", (_t.monotonic() - _hm_t0) * 1000)
        # App 发来、在锁上排过队的那条：排队期间被主人取消了就不交给 bot（`app_queue`，按行 id）。
        app_line = str(msg.metadata.get("app_line") or "")
        from closecrab.core import app_queue as _app_queue
        if app_line and not _app_queue.start(app_line):
            lock.release()
            log.info("[handle_message] 排队中被取消，不交给 bot: %s", app_line)
            # 完全静默（jarvis 12-17 01:3x 定）：空串 ⇒ App 那条路不回复、飞书那条路删掉进度卡不发消息；
            # App 气泡上已经写着「已取消」。
            return ""
        if app_line:
            _app_queue_state(app_line, "submitted")
        try:
            return await self._handle_message_locked(
                msg, user_key, on_progress, on_tui_step,
            )
        finally:
            if app_line:
                _app_queue.finish(app_line)
            self._last_turn_activity = time.monotonic()
            try:
                lock.release()
            except RuntimeError:
                pass
