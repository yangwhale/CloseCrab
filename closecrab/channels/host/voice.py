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

"""主通道 host：语音模式名单、收语音、语音控制卡片。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `channel.HostChannel.__init__` 里初始化；测试用 `object.__new__(HostChannel)` 造实例、给类打补丁，都照样生效（docs/architecture.md 3.3.1）。
"""

import asyncio
import json
import logging
import os
import tempfile
from typing import Optional

from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
)

from ...core.speech import extract_voice_file, extract_voice_summary
from ...speech.stt import archive_voice_corpus
from .feishu_cards import (
    _create_feishu_card_envelope,
)

log = logging.getLogger("closecrab.channels.host")


class VoiceMixin:

    def _load_voice_mode_users(self) -> set[str]:
        """开机恢复：从 Firestore 读回 voice mode 开启状态。

        镜像 discord on/off 的持久化模式（channels.<config_section>.voice_mode_users，
        config_section 是 "host" 或旧的 "feishu"，跟启动时读配置的那一段是同一段）。
        读失败只警告，返回空集合（等同关闭），不阻断启动。
        """
        try:
            from google.cloud import firestore
            from ...constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE

            db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
            snap = db.collection("bots").document(self._bot_name).get()
            if snap.exists:
                users = (
                    (snap.to_dict() or {})
                    .get("channels", {})
                    .get(self._config_section, {})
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
            from ...constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE

            db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
            db.collection("bots").document(self._bot_name).update(
                {f"channels.{self._config_section}.voice_mode_users":
                     sorted(self._text_voice_mode_users)}
            )
            log.info(
                "voice_mode_users 持久化 %d 个 (bot=%s)",
                len(self._text_voice_mode_users), self._bot_name,
            )
        except Exception as e:
            log.warning("持久化 voice_mode_users 失败 (non-fatal): %s", e)

    # ── 语音处理 ──

    # 下面两个是显示用的（卡片里把 <voice-summary> 换成 `> 🔊 …` 引用块、剥 <voice-file>）。
    # 实现在 core/speech.py —— BotCore 念之前要做同样的拆分，两边必须是同一份。
    _extract_voice_summary = staticmethod(extract_voice_summary)
    _extract_voice_file = staticmethod(extract_voice_file)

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
                log.debug("ffprobe 读音频时长失败，时长按 0 上传", exc_info=True)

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
        from ...bot.voice_client import get_client
        from ...playback.playstate import STATE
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
        from ...playback.playstate import STATE, card_view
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

    async def _register_voice_card(
        self, fid: str, card_id: str, open_id: Optional[str], chat_id: str,
    ) -> None:
        """登记一张语音控制卡片（发出去以后调一次），交给状态驱动的刷新任务。

        语音线程 `_notify_feishu_voice_card` 和 `on_bot_speech` 都调它（原名 `_voice_progress_updater`，
        2027-01-02 按它实际做的事改名）；重复调同一段不会多起任务。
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
