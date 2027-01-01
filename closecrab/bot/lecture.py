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

"""BotCore 的讲课分段和投屏卡。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
import os
import shutil
import threading
import time
from typing import Optional

from ..core.types import UnifiedMessage


log = logging.getLogger("closecrab.core.bot")


MAX_CARDS_PER_REPLY = 8   # 一条回复里每种卡片最多几张


class _HeldCard:
    """讲课分段里的一张 show 卡（`dispatch_ui` 建好、校验过、还没推）。`att`：配套 `<send-file id=…>` 的 att id。

    一张卡 ＝ 一节的开头；这一节的 TTS 合成完以后 `attach_audio` 把录音挂进卡里（原地更新同一个 surface）。"""

    def __init__(self, sid: str, att: str, target, store=None) -> None:  # noqa: ANN001
        self.sid, self.att, self.target, self.store = sid, att, target, store
        self.done = False
        self.pushed = False          # 已经分段推出去了（之后补录音要重推一份快照）
        self._lock = threading.Lock()

    def push(self, now: bool) -> None:
        """先发配套附件那一行，再推卡。`now=True`（这一节要开始了）：卡片现在就记影子并推；
        `False`（退回老路）：卡片等这一轮回复进了影子再排在它后面（`push_ui`）。"""
        t = self.target
        if self.att and callable(getattr(t, "release_files", None)):
            try:
                t.release_files([self.att])
            except Exception:  # noqa: BLE001
                log.warning("发卡片配套附件 %s 失败", self.att, exc_info=True)
        with self._lock:
            if now:
                t.push_ui_now(self.sid)
                self.pushed = True
            else:
                t.push_ui(self.sid)

    def attach_audio(self, fid: str, pcm: bytes) -> bool:
        """【阻塞，后台线程】这一节（段 `fid`）的 TTS 合成完了：编成 m4a（跟气泡重播同一份编码）→ 存进 App 附件仓库
        （att id 由 fid 派生，私有通道 `cc.file.get` 取）→ 卡片 `data` 补上 `audio` / `audio_desc` → 过 STRICT 校验 →
        已经推出去的卡原地重推一份快照（还没推的等推的时候自然带上）。哪一步不成就算了，卡里只有图。"""
        from closecrab.ui import a2ui
        from closecrab.ui.store import get_store
        from ..app import files as app_files
        from ..voice import livekit_out
        aid = card_audio_id(fid)
        if not aid or app_files.room_name() is None:
            return False
        store = self.store or get_store()
        e = store.get(self.sid)
        if e is None:
            return False
        title = str((e.spec.get("data") or {}).get("title") or "讲解")
        data = livekit_out._encode_reply_m4a_bytes(pcm)  # noqa: SLF001
        if not data:
            log.info("卡片 %s 的录音没编出来（段 %s），卡里只有图", self.sid, fid)
            return False
        import tempfile
        tmp = tempfile.mkdtemp(prefix="cc-card-audio-")
        try:
            path = os.path.join(tmp, f"{title}-讲解.m4a")
            with open(path, "wb") as f:
                f.write(data)
            meta = app_files.import_file(path, src="bot", cap=title, att_id=aid)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if meta is None:
            log.info("卡片 %s 的录音没存进附件仓库（段 %s），卡里只有图", self.sid, fid)
            return False
        with self._lock:
            old = store.update_card_data(self.sid, {"audio": f"cc-file://{aid}", "audio_desc": title})
            if old is None:
                return False
            snap = store.snapshot(self.sid)
            err = a2ui.validate(snap[0]) if snap is not None else "没有快照"
            if err:
                log.error("卡片 %s 加录音后没通过 A2UI 校验，退回只有图: %s", self.sid, err)
                store.restore_card_data(self.sid, old)
                return False
            log.info("卡片 %s 挂上这一节的录音 %s（段 %s，%d KB）%s", self.sid, aid, fid, len(data) // 1024,
                     "，原地更新" if self.pushed else "，还没推，推的时候带上")
            if self.pushed:
                self.target.push_ui_now(self.sid)
        return True


def card_audio_id(fid: str) -> str:
    """段 fid → 卡里那份录音在 App 附件仓库里的 att id（`app_files.valid_id`）。"""
    aid = f"au-{fid}"[:64]
    from ..app import files as app_files
    return aid if app_files.valid_id(aid) else ""


class _SegPlan:
    """一条回复按 show 卡切出来的计划：`items` ＝ 段原文（str，可能是空串）和 `_HeldCard` 交替，按正文顺序。
    `card_atts`：这一轮所有 `show` 卡片引用的 `cc-file://<id>` 附件 id，分段剥 `<send-file>` 时省略成功提示行。"""

    def __init__(self, items: list, card_atts=()) -> None:  # noqa: ANN001
        self.items = list(items)
        self.card_atts: frozenset[str] = frozenset(card_atts) | frozenset(
            x.att for x in self.items if isinstance(x, _HeldCard) and x.att
        )

    @property
    def cards(self) -> list:
        return [x for x in self.items if isinstance(x, _HeldCard)]


class LectureMixin:

    #: 讲课分段的计划最多等多久被 `speak_reply` 取走（秒）；这一轮没念（没进语音那条路）就到点一次推完
    _CARD_CLAIM_S = 60.0

    def _hold_cards(self, user_key: str, plan: "_SegPlan") -> None:
        """这一轮的分段计划先挂着，等 `speak_reply` 取。上一轮没被取走的卡先一次推完（不丢）。"""
        held = self.__dict__.setdefault("_held_cards", {})
        old = held.pop(user_key, None)
        if old is not None:
            self._release_cards(old.cards, "下一轮的卡来了")
        held[user_key] = plan

        def _expire(uk=user_key, mine=plan) -> None:
            if held.get(uk) is mine:
                held.pop(uk, None)
                self._release_cards(mine.cards, "这一轮没念")
        try:
            asyncio.get_running_loop().call_later(self._CARD_CLAIM_S, _expire)
        except RuntimeError:
            pass

    def _take_held_cards(self, user_key: str) -> Optional["_SegPlan"]:
        return self.__dict__.setdefault("_held_cards", {}).pop(user_key, None)

    @staticmethod
    def _release_cards(cards: list, why: str) -> None:
        """不分段了（不念 / 没进播放器 / 没人取）：卡片照老路推 —— 附件行先发，卡片等这一轮回复进影子后排在它后面。"""
        for c in cards or []:
            if c.done:
                continue
            c.done = True
            try:
                c.push(now=False)
                log.info("卡片 %s 一次推出（%s）", c.sid, why)
            except Exception:  # noqa: BLE001
                log.warning("推卡片 %s 失败", c.sid, exc_info=True)

    # ── 讲课投屏分段的开关（`bots/{name}.ui_card_sync`，默认开；`/cardsync on|off|status`）──────

    _CARD_SYNC_TTL = 60.0

    _CARD_SYNC_READ_TIMEOUT = 3.0

    def card_sync_enabled(self) -> bool:
        return bool(self.__dict__.get("_card_sync", True))

    def lecture_media_enabled(self) -> bool:
        """多媒体讲课模式开关（`bots/{name}.lecture_media`，默认 True；与 `ui_card_sync` 正交）。"""
        return bool(self.__dict__.get("_lecture_media", True))

    _LECTURE_VOICE_ONLY_DIRECTIVE = (
        "[讲课模式: 普通纯语音（多媒体讲课投屏已关闭）。本轮禁止调用 lecture-show.py，"
        "禁止输出 template:\"show\" 的 <ui-card> 与讲课投屏配图 <send-file>，"
        "也不要口头说「给你弹了张图」「看屏幕」之类引向投屏的话；讲课内容请用纯口语讲清楚。"
        "若用户主动要求发送文件或图片，仍照常发送普通 <send-file>。]"
    )

    _LECTURE_TEXT_NO_SHOW_DIRECTIVE = (
        "[讲课模式: 多媒体讲课投屏已关闭。如本轮涉及讲课，禁止调用 lecture-show.py 或输出 template:\"show\" 的 <ui-card>；"
        "普通文字问答、代码、表格、以及用户明确要图或要文件（<send-file>）均照常输出，不要求纯口语。]"
    )

    def _apply_lecture_media_directive(self, content: str, msg: Optional[UnifiedMessage] = None) -> str:
        """关闭多媒体讲课模式时，按语音轮 vs 文字轮区分注入本轮约束（仅送 worker，不改 original_user_text）。"""
        if self.lecture_media_enabled():
            return content
        if msg is not None and (msg.channel_type == "web" or msg.metadata.get("is_team_task")):
            return content
        from ..core.speech import SPEECH_VOICE
        is_voice = msg is not None and msg.metadata.get("speech") == SPEECH_VOICE
        directive = self._LECTURE_VOICE_ONLY_DIRECTIVE if is_voice else self._LECTURE_TEXT_NO_SHOW_DIRECTIVE
        return f"{directive}\n\n{content}" if content else directive

    def cards_timed(self, msg: UnifiedMessage) -> bool:
        """这一轮要不要按 show 卡分段发：只看整段念语音模式（`speech == voice`）与底层开关 `ui_card_sync`（与 `lecture_media` 正交）。
        `ui_card_sync` 关 ⇒ 根本不切段；`lecture_media` 关 ⇒ 切段开关照旧，只是硬闸不发 `show` 媒体卡。"""
        from ..core.speech import SPEECH_VOICE
        return bool(msg is not None and msg.metadata.get("speech") == SPEECH_VOICE and self.card_sync_enabled())

    async def refresh_card_sync(self, force: bool = False) -> bool:
        """隔 `_CARD_SYNC_TTL` 秒从 Firestore 读一次 `ui_card_sync` 与 `lecture_media`（运行时直接改 Firestore 也生效）。"""
        now = time.monotonic()
        if not force and now - float(self.__dict__.get("_card_sync_at", 0.0)) < self._CARD_SYNC_TTL \
                and self.__dict__.get("_card_sync_at"):
            return self.card_sync_enabled()
        self._card_sync_at = now
        db = getattr(self, "_db", None)
        if db is None:
            return self.card_sync_enabled()
        lm_gen = int(self.__dict__.get("_lecture_media_gen", 0))
        try:
            # 消息主路径上等这一读，Firestore 首读偶尔挂一分钟（tommy 12-30 实测 64 s），超时就沿用旧值
            doc = await asyncio.wait_for(
                asyncio.to_thread(lambda: db.collection("bots").document(self.bot_name).get()),
                timeout=self._CARD_SYNC_READ_TIMEOUT)
            data = (doc.to_dict() or {}) if doc is not None and doc.exists else {}
            v = data.get("ui_card_sync")
            if isinstance(v, bool):
                self._card_sync = v
            lm = data.get("lecture_media")
            if isinstance(lm, bool):
                if int(self.__dict__.get("_lecture_media_gen", 0)) != lm_gen:
                    log.debug("refresh_card_sync 期间 lecture_media 已被切换，丢弃旧读数 %s", lm)
                else:
                    prev_lm = self.lecture_media_enabled()
                    self._lecture_media = lm
                    if lm != prev_lm:
                        self._lecture_media_gen = lm_gen + 1
                        try:
                            from ..app import profile as bot_profile
                            await asyncio.wait_for(
                                asyncio.to_thread(bot_profile.sync_lecture_media, self.bot_name, lm, update_rooms=True),
                                timeout=self._CARD_SYNC_READ_TIMEOUT,
                            )
                        except Exception:  # noqa: BLE001
                            log.debug("刷新同步 lecture_media 到 bot_profile 失败", exc_info=True)
        except Exception as e:  # noqa: BLE001
            log.debug("读 ui_card_sync / lecture_media 失败，保持 %s / %s: %s",
                      self.card_sync_enabled(), self.lecture_media_enabled(), e)
        return self.card_sync_enabled()

    async def set_lecture_media(self, on: bool) -> bool:
        """切换多媒体讲课模式并写回 Firestore（同时异步同步 `bot_profile` / LiveKit 属性 `cc.lecture_media`）。"""
        on = bool(on)
        self._lecture_media = on
        self._lecture_media_gen = int(self.__dict__.get("_lecture_media_gen", 0)) + 1
        self._card_sync_at = time.monotonic()
        saved = False
        db = getattr(self, "_db", None)
        if db is not None:
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(lambda: db.collection("bots").document(self.bot_name)
                                      .set({"lecture_media": on}, merge=True)),
                    timeout=self._CARD_SYNC_READ_TIMEOUT,
                )
                saved = True
            except Exception as e:  # noqa: BLE001
                log.warning("写 lecture_media 失败: %s", e)
        try:
            from ..app import profile as bot_profile
            await asyncio.wait_for(
                asyncio.to_thread(bot_profile.sync_lecture_media, self.bot_name, on, update_rooms=saved),
                timeout=self._CARD_SYNC_READ_TIMEOUT,
            )
        except Exception:  # noqa: BLE001
            log.debug("同步 lecture_media 到 bot_profile 失败", exc_info=True)
        return saved

    _LECTURE_SHORT_ALIASES = {
        "/lstatus": "status",
        "/lon": "on",
        "/loff": "off",
    }

    async def _try_lecture_command(self, content: str) -> Optional[str]:
        """`/lecture media|voice|on|off|status` 及短别名 `/lon` `/loff` `/lstatus`（飞书 / App 都从 `handle_message` 进来）。不是这条命令返回 None。"""
        from ..core.step_format import split_channel_header
        _, body = split_channel_header(content or "")
        parts = body.strip().split()
        if not parts:
            return None
        cmd = parts[0].lower()
        usage = "用法：/lecture media | voice | status（快捷：/lon | /loff | /lstatus）"
        if cmd in self._LECTURE_SHORT_ALIASES:
            if len(parts) > 1:
                return usage
            arg = self._LECTURE_SHORT_ALIASES[cmd]
        elif cmd == "/lecture":
            arg = parts[1].lower() if len(parts) > 1 else "status"
        else:
            return None
        saved = True
        if arg in ("media", "on", "多媒体", "开", "1", "true"):
            saved = await self.set_lecture_media(True)
        elif arg in ("voice", "plain", "off", "普通", "纯语音", "关", "0", "false"):
            saved = await self.set_lecture_media(False)
        elif arg not in ("status", "状态"):
            return usage
        else:
            await self.refresh_card_sync(force=True)
        lm_flag = "on" if self.lecture_media_enabled() else "off"
        cs_flag = "on" if self.card_sync_enabled() else "off"
        state = (f"多媒体讲课模式（lecture_media={lm_flag}，ui_card_sync={cs_flag}）："
                 f"讲课时按节弹出图/动图/表格，支持全屏动态画板与多端同步"
                 if self.lecture_media_enabled()
                 else f"普通讲课模式（纯语音，lecture_media={lm_flag}，ui_card_sync={cs_flag}）："
                      f"切段开关照旧但关闭讲课投屏，仅口头讲解（交互确认/表单卡不受影响）")
        tail = "" if saved else "（没写进 Firestore，重启后会回到 Firestore 里的值）"
        return f"讲课模式：{state}{tail}"

    async def set_card_sync(self, on: bool) -> bool:
        """切开关并写回 Firestore（重启后保持）。返回写没写成功（内存里的值总是先改）。"""
        self._card_sync = bool(on)
        self._card_sync_at = time.monotonic()
        db = getattr(self, "_db", None)
        if db is None:
            return False
        try:
            await asyncio.to_thread(lambda: db.collection("bots").document(self.bot_name)
                                    .set({"ui_card_sync": bool(on)}, merge=True))
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("写 ui_card_sync 失败: %s", e)
            return False

    async def _try_card_sync_command(self, content: str) -> Optional[str]:
        """`/cardsync on|off|status`（飞书 / App 都从 `handle_message` 进来）。不是这条命令返回 None。"""
        from ..core.step_format import split_channel_header
        _, body = split_channel_header(content or "")
        parts = body.strip().split()
        if not parts or parts[0].lower() != "/cardsync":
            return None
        arg = parts[1].lower() if len(parts) > 1 else "status"
        saved = True
        if arg in ("on", "开", "1", "true"):
            saved = await self.set_card_sync(True)
        elif arg in ("off", "关", "0", "false"):
            saved = await self.set_card_sync(False)
        elif arg != "status":
            return "用法：/cardsync on | off | status"
        else:
            await self.refresh_card_sync(force=True)
        lm_flag = "on" if self.lecture_media_enabled() else "off"
        cs_flag = "on" if self.card_sync_enabled() else "off"
        state = (f"开：语音回复按 show 卡分段，每张卡是一节的开头，先出卡再念这一节，卡里挂这一节的录音"
                 f"（ui_card_sync={cs_flag}，lecture_media={lm_flag}）"
                 if self.card_sync_enabled()
                 else f"关：不切段，卡片在回复一出来时一次推完（ui_card_sync={cs_flag}，lecture_media={lm_flag}）")
        tail = "" if saved else "（没写进 Firestore，重启后会回到 Firestore 里的值）"
        return f"卡片同步 {state}{tail}"
