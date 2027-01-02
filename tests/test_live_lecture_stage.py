#!/usr/bin/env python3
"""多媒体讲课模式开关 + 动态讲课画板（Live Lecture Stage）P0 后端单测（2027-01-01）。

覆盖全部 P0 后端契约与边界：
  1. 模块 A · `lecture_media` 开关：`cc.profile.set` 严格 bool 校验、Firestore 持久化、
     `/api/rooms`（Firestore REST `booleanValue` 解析）、LiveKit 参与者属性 `cc.lecture_media`、
     `cc.caps` 带 `lecture_mode` / `live_stage`、`/lecture` 斜杠命令、与 `ui_card_sync` 正交解耦；
  2. 模块 A · 双防线：① 关闭时仅往发给 worker 的本轮 `content` 注入纯语音指令（不污染 `original_user_text`），
     ② `dispatch_ui` + `dispatch_send_files` 硬闸拦截 `template=="show"` 及其关联附件，
     **绝不误伤** `<ask-form>` / `<confirm-action>` / `checklist` / `table` / 普通 `<send-file>`；
  3. 模块 D · `show` 卡 `stage` 元数据与 `fid` 建卡预绑定：`row.ui["stage"]`（`deck/fid/idx/total/kind/title/section/caption/src`
     及全文表格 `table` ≤40×10 无 60 字截断）、`cc.ui` 顶层属性 `cc.log/cc.fid/cc.stage_idx/cc.stage_total`、
     `UI_KEYS` 透传 + Firestore 往返 + 原地补录音后不丢 `stage` + 老 `surfaces.json` 兼容；
  4. 模块 B · `cc.playback.skip {scope:"section"|"turn"}` 不连杀后续节 & 默认向后兼容，
     `cc.playback.replay {fid, queue:[...]}` 历史回合多节顺序连播 & 单 fid 向后兼容。

跑法：`python3 -m pytest -q test_live_lecture_stage.py`。不起真实 LiveKit、不连真实 Firestore。
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest

sys.path.insert(0, ".")
os.environ.pop("STT_AB_DEBUG", None)
pytest.importorskip("a2ui.builder")

from closecrab.core.playback_intent import ControlReply  # noqa: E402
from closecrab.core.types import UnifiedMessage  # noqa: E402
from closecrab.ui import a2ui, card_timing, cards, confirm  # noqa: E402
from closecrab.ui.store import SurfaceStore, reset_store_for_tests  # noqa: E402
from closecrab.app import chat_shadow as S, quote as app_quote, card_push as app_ui, profile as P
from closecrab.app import playback_rpc
from closecrab.livekit import identity as lk_identity
from closecrab.livekit import room as lk_room
from closecrab.livekit import registry as R
from closecrab.playback import playstate as PS  # noqa: E402
from test_a2ui_cards import _core, store  # noqa: E402,F401
from test_app_chat_shadow import FakeDB  # noqa: E402
from test_app_files import _jpeg, room, shadow  # noqa: E402,F401
from test_voice_playback_state import Run, _old_segment, rig  # noqa: E402,F401
from closecrab.playback import speak_queue  # noqa: E402


def _token_server():
    os.environ.setdefault("LIVEKIT_API_KEY", "k")
    os.environ.setdefault("LIVEKIT_API_SECRET", "s")
    spec = importlib.util.spec_from_file_location("token_server_ls", "infra/native-token/token_server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _show(n: int, *, kind: str = "image", extra: dict | None = None) -> str:
    data: dict = {"kind": kind, "title": f"图 {n} · 架构", "section": f"第 {n} 节", "caption": f"图注 {n}"}
    if kind != "table":
        data["src"] = f"cc-file://ls{n:04d}aa"
    if extra:
        data.update(extra)
    return "<ui-card>" + json.dumps({"template": "show", "data": data}, ensure_ascii=False) + "</ui-card>"


@pytest.fixture(autouse=True)
def _reset_timing():
    card_timing.reset_for_tests()
    yield
    card_timing.reset_for_tests()


# ── 1. 模块 A：bot_profile / token_server / cc.caps / cc.lecture_media ──────────

def test_caps_include_lecture_mode_and_live_stage():
    caps = json.loads(app_quote.caps_value())
    assert "lecture_mode" in caps and "live_stage" in caps
    for old in ("quote", "react", "pipeline2", "stop", "cancel", "voiceack", "resubmit", "voiceatts", "a2ui", "voice"):
        assert old in caps


def test_profile_lecture_media_parse_apply_rpc_and_attr(monkeypatch, tmp_path):
    from closecrab.bot.botcore import BotCore
    # 严格 bool 校验
    assert P.parse_request('{"v":1,"lecture_media":false}') == ({"if_unset": False, "lecture_media": False}, None)
    assert P.parse_request('{"lecture_media":true}') == ({"if_unset": False, "lecture_media": True}, None)
    for bad in ('{"lecture_media":1}', '{"lecture_media":0}', '{"lecture_media":"false"}',
                '{"lecture_media":null}', '{"lecture_media":[]}'):
        assert P.parse_request(bad) == (None, "bad_request"), bad

    # 默认开；显式 false 时 if_unset 不覆盖
    s = P.Profile()
    s.load_from({})
    assert s.lecture_media is True and s.snapshot()["lecture_media"] is True
    assert s.apply({"lecture_media": False, "if_unset": False}, 1000) == (True, True)
    assert s.lecture_media is False and s.rev == 1000 and s.stored_fields()["lecture_media"] is False
    assert s.apply({"lecture_media": True, "if_unset": True}, 2000) == (False, False)
    assert s.lecture_media is False

    # RPC 写主库/rooms + 推 LiveKit 参与者属性 + 通知 BotCore 监听者
    persisted, attrs_pushed, notified = [], [], []
    # 监听者联动真实 BotCore.__init__ 实例：cc.profile.set 后无需等 60s TTL，BotCore 立刻感知
    core = BotCore(auth=None, session_mgr=None, bot_name="hulk", state_dir=str(tmp_path))
    assert core.lecture_media_enabled() is True
    monkeypatch.setattr(P, "STATE", P.Profile())
    P.STATE.load_from({})
    monkeypatch.setattr(P, "_bot", "hulk")
    monkeypatch.setattr(P, "_room", "hulk")
    monkeypatch.setattr(lk_identity, "is_app_identity", lambda i: i == "app")
    monkeypatch.setattr(P, "_persist", lambda *a: persisted.append(a))

    def _fake_run(coro_fn):
        async def _collect():
            got = {}

            class LP:
                async def set_attributes(self, d):
                    got.update(d)

            await coro_fn(types.SimpleNamespace(local_participant=LP()))
            attrs_pushed.append(got)

        asyncio.get_running_loop().create_task(_collect())

    monkeypatch.setattr(lk_room, "run_in_room", _fake_run)
    cb = lambda bot, on: notified.append((bot, on))  # noqa: E731
    P.add_lecture_media_listener(cb)
    try:
        async def _call_rpc():
            data = types.SimpleNamespace(payload='{"v":1,"lecture_media":false}', caller_identity="app")
            out_ = json.loads(await P.handle_rpc(data))
            await asyncio.sleep(0.02)
            return out_

        out = asyncio.run(_call_rpc())
        assert out["ok"] and out["applied"] and out["profile"]["lecture_media"] is False
        assert persisted and persisted[0][0]["lecture_media"] is False
        assert attrs_pushed == [{"cc.lecture_media": "0"}]
        assert notified == [("hulk", False)]
        assert core.lecture_media_enabled() is False          # BotCore 秒级同步，不等 60s
    finally:
        P.remove_lecture_media_listener(cb)


def test_register_publishes_lecture_media_attr_on_connect(monkeypatch):
    # 未从主库加载名片前：不抢写 cc.lecture_media="1"（建议 3）
    monkeypatch.setattr(P, "STATE", P.Profile())
    got_rpc, got_attrs = {}, {}

    class LP:
        def register_rpc_method(self, name, fn):
            got_rpc[name] = fn

        async def set_attributes(self, d):
            got_attrs.update(d)

    async def go_unloaded():
        P.register(types.SimpleNamespace(local_participant=LP()))
        await asyncio.sleep(0.02)

    asyncio.run(go_unloaded())
    assert got_rpc == {"cc.profile.set": P.handle_rpc}
    assert got_attrs == {}

    # 已加载名片后：连上房间即同步真实 cc.lecture_media
    P.STATE.load_from({"lecture_media": False})

    async def go_loaded():
        P.register(types.SimpleNamespace(local_participant=LP()))
        await asyncio.sleep(0.02)

    asyncio.run(go_loaded())
    assert got_attrs == {"cc.lecture_media": "0"}


def test_firestore_direct_toggle_not_overwritten_by_avatar_rpc(monkeypatch, tmp_path):
    """必须改 3 回归：直接在 Firestore 关掉 lecture_media 后，换头像 RPC 不覆写库里值；refresh 也会立刻同步名片/rooms/属性。"""
    from closecrab.bot.botcore import BotCore

    main_doc = {"avatar": "🐰", "lecture_media": False}
    rooms_updates: list[tuple[str, dict]] = []
    attrs_pushed: list[dict] = []

    class _FakeBots:
        def collection(self, name):
            assert name == "bots"
            return types.SimpleNamespace(document=lambda _d: types.SimpleNamespace(
                set=lambda doc, merge=False: main_doc.update(doc),
                get=lambda: types.SimpleNamespace(exists=True, to_dict=lambda: dict(main_doc)),
            ))

    monkeypatch.setattr(P, "_main_db", lambda: _FakeBots())
    monkeypatch.setattr(P, "_bot", "hulk")
    monkeypatch.setattr(P, "_room", "hulk")
    monkeypatch.setattr(R, "update", lambda room, f: rooms_updates.append((room, dict(f))))
    monkeypatch.setattr(lk_identity, "is_app_identity", lambda i: i == "app")

    def _fake_run(coro_fn):
        async def _collect():
            got = {}

            class LP:
                async def set_attributes(self, d):
                    got.update(d)

            await coro_fn(types.SimpleNamespace(local_participant=LP()))
            attrs_pushed.append(got)

        try:
            asyncio.get_running_loop().create_task(_collect())
        except RuntimeError:
            asyncio.run(_collect())

    monkeypatch.setattr(lk_room, "run_in_room", _fake_run)

    # 1) 名片内存仍是旧值 True（还没刷到库里的 False），此时 App 改头像：绝不把库里 lecture_media 写回 True！
    stale = P.Profile()
    stale.load_from({"avatar": "🐰", "lecture_media": True})
    monkeypatch.setattr(P, "STATE", stale)

    async def _change_avatar():
        data = types.SimpleNamespace(payload='{"v":1,"avatar":"🐶"}', caller_identity="app")
        return json.loads(await P.handle_rpc(data))

    out = asyncio.run(_change_avatar())
    assert out["ok"] and out["profile"]["avatar"] == "🐶"
    assert main_doc["avatar"] == "🐶"
    assert main_doc["lecture_media"] is False                 # 库里直改的 False 完好无损！
    assert rooms_updates and "lecture_media" not in rooms_updates[-1][1]

    # 2) BotCore refresh_card_sync 读到库里 lecture_media=False：立即同步名片内存、rooms 与 cc.lecture_media="0"
    rooms_updates.clear()
    attrs_pushed.clear()
    core = BotCore(auth=None, session_mgr=None, bot_name="hulk", state_dir=str(tmp_path), db=_FakeBots())
    assert core.lecture_media_enabled() is True
    asyncio.run(core.refresh_card_sync(force=True))
    assert core.lecture_media_enabled() is False
    assert P.STATE.lecture_media is False
    assert rooms_updates and rooms_updates[-1][1]["lecture_media"] is False
    assert attrs_pushed == [{"cc.lecture_media": "0"}]

    # 3) 若名片尚未从主库加载，sync_lecture_media 不得把 STATE.loaded 假置 True（否则后续换头像会把 display_name/avatar 删空）
    unloaded = P.Profile()
    monkeypatch.setattr(P, "STATE", unloaded)
    attrs_pushed.clear()
    P.sync_lecture_media("hulk", False, update_rooms=False)
    assert unloaded.loaded is False and unloaded.lecture_media is False
    assert attrs_pushed == [{"cc.lecture_media": "0"}]


def test_lecture_media_sync_nonblocking_and_race_safe(monkeypatch, tmp_path):
    """#550 必须改 2 + 建议 1 回归：
      1) `set_lecture_media` 与 `refresh_card_sync` 同步 `rooms` 均走 `to_thread`，不阻塞事件循环；
      2) 慢读 Firestore 期间若 App 经 `cc.profile.set` 切了开关，旧读数被丢弃，不把新状态翻回旧值。
    """
    import threading
    import time
    from closecrab.bot.botcore import BotCore

    slow_sync_calls: list[tuple[str, bool, bool]] = []

    def _slow_sync(bot, on, *, update_rooms=True):
        time.sleep(0.25)
        slow_sync_calls.append((bot, on, update_rooms))

    monkeypatch.setattr(P, "sync_lecture_media", _slow_sync)

    # 1) 不阻塞主事件循环：0.25s 慢写期间，每 0.02s 一次的心跳协程照常推进
    db_doc = {"lecture_media": False}

    class _FastReadDB:
        def collection(self, _n):
            return types.SimpleNamespace(document=lambda _d: types.SimpleNamespace(
                get=lambda: types.SimpleNamespace(exists=True, to_dict=lambda: dict(db_doc)),
                set=lambda payload, merge=False: db_doc.update(payload),
            ))

    core = BotCore(auth=None, session_mgr=None, bot_name="hulk", state_dir=str(tmp_path), db=_FastReadDB())

    async def _run_nonblocking(coro):
        ticks = 0
        done = False

        async def _ticker():
            nonlocal ticks
            while not done:
                await asyncio.sleep(0.02)
                ticks += 1

        t = asyncio.create_task(_ticker())
        try:
            await coro
        finally:
            done = True
            await t
        return ticks

    ticks_refresh = asyncio.run(_run_nonblocking(core.refresh_card_sync(force=True)))
    assert ticks_refresh >= 5, f"refresh_card_sync 阻塞了事件循环（ticks={ticks_refresh}）"
    assert slow_sync_calls[-1] == ("hulk", False, True)

    ticks_set = asyncio.run(_run_nonblocking(core.set_lecture_media(True)))
    assert ticks_set >= 5, f"set_lecture_media 阻塞了事件循环（ticks={ticks_set}）"
    assert slow_sync_calls[-1] == ("hulk", True, True)

    # 2) 并发竞态：refresh 正在读旧值 True，期间 App 通过 RPC 切成了 False → 读完后丢弃旧值 True
    read_started = threading.Event()
    allow_return = threading.Event()

    class _StaleReadDB:
        def collection(self, _n):
            return types.SimpleNamespace(document=lambda _d: types.SimpleNamespace(
                get=lambda: (read_started.set(), allow_return.wait(2.0),
                             types.SimpleNamespace(exists=True, to_dict=lambda: {"lecture_media": True}))[2],
            ))

    slow_sync_calls.clear()
    core2 = BotCore(auth=None, session_mgr=None, bot_name="hulk", state_dir=str(tmp_path / "r"), db=_StaleReadDB())
    assert core2.lecture_media_enabled() is True

    async def _race():
        task = asyncio.create_task(core2.refresh_card_sync(force=True))
        await asyncio.to_thread(read_started.wait, 2.0)
        # 模拟 refresh 读库中途 App 经 bot_profile 切关
        P._notify_lecture_media("hulk", False)
        assert core2.lecture_media_enabled() is False
        allow_return.set()
        await task

    asyncio.run(_race())
    assert core2.lecture_media_enabled() is False
    assert slow_sync_calls == []                              # 绝不把 rooms / 名片翻回旧值 True


def test_token_server_parses_boolean_lecture_media():
    T = _token_server()
    page = {"documents": [
        {"name": "projects/p/databases/livekit/documents/rooms/hulk",
         "fields": {"enabled": {"booleanValue": True}, "lecture_media": {"booleanValue": False},
                    "avatar": {"stringValue": "🟢"}, "profile_rev": {"integerValue": "42"}}},
        {"name": "projects/p/databases/livekit/documents/rooms/jarvis",
         "fields": {"enabled": {"booleanValue": True}, "lecture_media": {"booleanValue": True}}},
        {"name": "projects/p/databases/livekit/documents/rooms/legacy",
         "fields": {"enabled": {"booleanValue": True}}},
    ]}
    names, meta = T.parse_rooms_page(page)
    assert names == ["hulk", "jarvis", "legacy"]
    assert meta["hulk"]["lecture_media"] is False
    assert meta["jarvis"]["lecture_media"] is True
    assert "lecture_media" not in meta["legacy"]
    live = {"hulk": {"participants": 1, "speaker": True}}
    assert T.room_entry("hulk", live, meta["hulk"])["lecture_media"] is False
    assert T.room_entry("jarvis", live, meta["jarvis"])["lecture_media"] is True
    assert T.room_entry("legacy", live, meta["legacy"])["lecture_media"] is None


# ── 2. 模块 A：/lecture 命令、轮次提示词注入与出口硬闸 ─────────────────────────

class _FakeDoc:
    def __init__(self, d):
        self.d = d

    def set(self, payload, merge=False):
        self.d.update(payload)

    def get(self):
        return types.SimpleNamespace(exists=True, to_dict=lambda: dict(self.d))


class _FakeBotsDB:
    def __init__(self, initial=None):
        self.doc = dict(initial or {})

    def collection(self, name):
        assert name == "bots"
        return types.SimpleNamespace(document=lambda n: _FakeDoc(self.doc))


def test_lecture_command_and_orthogonality_with_cardsync(store, monkeypatch):  # noqa: F811
    synced = []
    monkeypatch.setattr(P, "sync_lecture_media", lambda bot, on, update_rooms=True: synced.append((bot, on, update_rooms)))
    core = _core([])
    core._db = _FakeBotsDB({"ui_card_sync": True, "lecture_media": True})

    async def go():
        assert await core._try_lecture_command("你好") is None
        # handle_message 直通拦截，不进 worker
        msg = UnifiedMessage(channel_type="feishu", user_id="u",
                             content="[channel: text]\n[当前时间: x]\n[from: CloseCrab App]\n/lecture voice",
                             reply=None, metadata={})
        rep = await core.handle_message(msg)
        assert isinstance(rep, ControlReply) and rep.action == "lecture" and rep.ok
        assert "纯语音" in rep and "lecture_media=off" in rep and "ui_card_sync=on" in rep
        assert not core.lecture_media_enabled()
        assert core.card_sync_enabled() is True               # 与 ui_card_sync 正交，不改它
        voice_msg = UnifiedMessage(channel_type="feishu", user_id="u", content="x",
                                   reply=None, metadata={"speech": "voice"})
        assert core.cards_timed(voice_msg) is True            # lecture_media 关：切段开关照旧开着，只是不发 show 卡
        assert core._db.doc["lecture_media"] is False and synced[-1] == (core.bot_name, False, True)

        # /cardsync off 不影响 lecture_media，且同报两个开关状态；ui_card_sync 关 ＝ 根本不切段
        r_cs = await core._try_card_sync_command("/cardsync off")
        assert "ui_card_sync=off" in r_cs and "lecture_media=off" in r_cs
        assert core.card_sync_enabled() is False and core.lecture_media_enabled() is False
        assert core.cards_timed(voice_msg) is False

        # /lecture media 恢复开启（ui_card_sync 仍保持 off）
        r2 = await core._try_lecture_command("/lecture media")
        assert "多媒体讲课模式" in r2 and "lecture_media=on" in r2 and "ui_card_sync=off" in r2
        assert core.lecture_media_enabled() is True and core.card_sync_enabled() is False
        assert core.cards_timed(voice_msg) is False

        # 直接改 Firestore 后 /lecture status 与 /cardsync status 均同报两开关最新态
        core._db.doc["lecture_media"] = False
        core._db.doc["ui_card_sync"] = True
        r3 = await core._try_lecture_command("/lecture status")
        assert "纯语音" in r3 and "lecture_media=off" in r3 and "ui_card_sync=on" in r3
        assert core.lecture_media_enabled() is False and core.card_sync_enabled() is True
        r4 = await core._try_card_sync_command("/cardsync status")
        assert "ui_card_sync=on" in r4 and "lecture_media=off" in r4
        assert "用法" in await core._try_lecture_command("/lecture bogus")

        # 短斜杠别名（#556）：/lon、/loff、/lstatus（大小写不敏感、忽略首尾空格、多余参数回用法）
        r_lon = await core._try_lecture_command("  /LON  ")
        assert "多媒体讲课模式" in r_lon and "lecture_media=on" in r_lon and core.lecture_media_enabled() is True
        r_lstatus = await core._try_lecture_command("/lstatus")
        assert "多媒体讲课模式" in r_lstatus and "lecture_media=on" in r_lstatus
        r_loff = await core._try_lecture_command(" /LoFf ")
        assert "纯语音" in r_loff and "lecture_media=off" in r_loff and core.lecture_media_enabled() is False
        r_lstatus2 = await core._try_lecture_command("/LSTATUS")
        assert "纯语音" in r_lstatus2 and "lecture_media=off" in r_lstatus2
        assert "用法" in await core._try_lecture_command("/lon extra")
        assert "用法" in await core._try_lecture_command("/lstatus bogus")
        for short in ("/lon", "/loff", "/lstatus", "/lecture status", "/cardsync status"):
            assert app_quote.is_control_body(short) is True, short

    asyncio.run(go())


def test_feishu_control_reply_mirrors_to_app_without_tts(monkeypatch, tmp_path):
    """#555 实机现网回归：CloseCrab App 经 Feishu host_turn / inject_synthetic_text 发送
    `/lecture status`、`/lstatus`、`/loff`、`/lon`、`/cardsync status`、播放口令，无论 `feishu_link=off`
    还是正常飞书，App 侧均收到 `ccm-` 文字回执气泡（写影子＋实时推），且绝不触发 TTS；
    飞书主人私聊直接发的 `/lstatus` 亦同步镜像回执到 App。
    """
    from closecrab.channels import host as F
    from closecrab.channels.app import channel as LC, publish as LPub
    from closecrab.core import app_queue as AQ
    from closecrab.core.auth import Auth
    from closecrab.bot.botcore import BotCore
    from closecrab.core.session import SessionManager
    from _livekit_harness import FakeSTT, FakeVoiceClient, install_voice_client

    OWNER, CHAT = "ou_owner_ctrl", "oc_dm_ctrl"

    def _run_case(*, feishu_link: bool):
        AQ.reset()
        published: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            LPub, "_publish_line",
            lambda line, sid, source="", **kw: published.append((line, sid, source)),
        )
        monkeypatch.setattr(P, "sync_lecture_media", lambda *a, **kw: None)

        core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=str(tmp_path / f"sess_{feishu_link}")),
                       bot_name="hulk", state_dir=str(tmp_path / f"state_{feishu_link}"))
        core._db = _FakeBotsDB({"ui_card_sync": True, "lecture_media": True})

        feishu_sent: list[tuple[str, str]] = []
        orig_load_vm = F.HostChannel._load_voice_mode_users
        F.HostChannel._load_voice_mode_users = lambda self: set()
        try:
            fch = F.HostChannel(
                app_id="a", app_secret="b", core=core, allowed_open_ids={OWNER},
                state_dir=str(tmp_path / f"f_{feishu_link}"), stt_engine=FakeSTT(),
                feishu_link=feishu_link,
            )
        finally:
            F.HostChannel._load_voice_mode_users = orig_load_vm

        fch._user_chats = {OWNER: CHAT}
        fch._ready, fch._bot_open_id = True, "ou_bot"
        fch._save_user_chats = lambda: None

        async def _noop(*a, **kw):
            return None

        fch._close_ask_card = _noop
        fch._send_ask_options_card = _noop
        fch._check_self_restart = _noop
        if feishu_link:
            async def _rec_send(target, text, *a, **kw):
                feishu_sent.append((target, text))
            fch._send_long = _rec_send
            fch._async_send_card_with_id = _noop
            fch._finalize_progress_card = _noop

        lk = LC.AppChannel(core, stt=FakeSTT())
        vc = FakeVoiceClient()
        restore_vc = install_voice_client(vc)
        try:
            async def _go():
                await core.on_channel_ready(fch)
                core.attach_channel(lk)

                # 1) inject_synthetic_text（模拟 AppChannel → host_turn → Feishu）：
                #    依次测试 /lecture status、/lecture off、/lstatus、/lon、/loff、/cardsync status
                cases = [
                    ("/lecture status", "lecture_media=on", "cca-st1"),
                    ("/lecture off", "lecture_media=off", "cca-off1"),
                    ("/lstatus", "lecture_media=off", "cca-lst1"),
                    ("/lon", "lecture_media=on", "cca-lon1"),
                    ("/loff", "lecture_media=off", "cca-loff1"),
                    ("/cardsync status", "ui_card_sync=on", "cca-cs1"),
                ]
                for cmd, expect, seg in cases:
                    AQ.enqueue(seg)
                    published.clear()
                    body = f"[channel: text]\n[当前时间: 2027-01-01 03:04 HKT]\n[from: CloseCrab App]\n{cmd}"
                    await fch.inject_synthetic_text(OWNER, CHAT, body, source="closecrab-app", app_line=seg)
                    assert len(published) == 1, (feishu_link, cmd, published)
                    line, sid, src = published[0]
                    assert sid.startswith("ccm-") and expect in line and src == "closecrab-app"
                    assert AQ.state(seg) == AQ.DONE            # 快速 ControlReply 不留在 QUEUED
                assert vc.said == []                           # 绝不触发 TTS！
                if feishu_link:
                    assert len(feishu_sent) == len(cases)

                # 1b) App 按住说话（voice=True, source="closecrab-app-voice"）说播放口令「暂停」→
                #     即便处于语音模式，ControlReply 也只回 ccm- 文字气泡、绝不触发 TTS！
                AQ.enqueue("ccv-pb1")
                published.clear()
                vbody = "[channel: voice]\n[当前时间: 2027-01-01 03:04 HKT]\n[from: CloseCrab App · 按住说话]\n暂停"
                await fch.inject_synthetic_text(OWNER, CHAT, vbody, source="closecrab-app-voice",
                                                voice=True, app_line="ccv-pb1")
                assert len(published) == 1 and published[0][1].startswith("ccm-")
                assert published[0][2] == "closecrab-app-voice" and published[0][0]
                assert AQ.state("ccv-pb1") == AQ.DONE
                assert vc.said == []                           # 语音模式下也绝不进 TTS！

                # 2) 飞书主人私聊真消息（om_real）发 /lstatus → 同样镜像回执到 App 且不触发 TTS
                from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
                published.clear()
                ev = P2ImMessageReceiveV1({
                    "schema": "2.0",
                    "header": {"event_type": "im.message.receive_v1", "token": "", "app_id": "a", "tenant_key": ""},
                    "event": {
                        "sender": {"sender_id": {"open_id": OWNER}, "sender_type": "user", "tenant_key": ""},
                        "message": {"message_id": "om_ctrl_1", "chat_id": CHAT, "chat_type": "p2p",
                                    "message_type": "text", "content": json.dumps({"text": "/lstatus"}),
                                    "mentions": []},
                    },
                })
                await fch._handle_message_async(ev)
                await asyncio.sleep(0.02)
                # 第 1 条是 mirror_user_message (ccu-)，第 2 条是 ControlReply 回执 (ccm-)
                ccm = [p for p in published if p[1].startswith("ccm-")]
                assert len(ccm) == 1 and "lecture_media=off" in ccm[0][0] and ccm[0][2] == "feishu"
                assert vc.said == []

            asyncio.run(_go())
        finally:
            restore_vc()
            AQ.reset()

    _run_case(feishu_link=False)
    _run_case(feishu_link=True)


def test_lecture_media_off_directive_and_hard_guard_preserve_other_cards(store, tmp_path):  # noqa: F811
    class _App:
        def __init__(self):
            self.pushed: list[str] = []
            self.now: list[str] = []
            self.sent_files: list = []

        def push_ui(self, sid):
            self.pushed.append(sid)
            return True

        def push_ui_now(self, sid):
            self.now.append(sid)

        def can_send_files(self):
            return True

        async def send_files(self, user_key, files, defer_line=False):
            self.sent_files.append((user_key, list(files), defer_line))

    app = _App()
    core = _core([app])
    core._lecture_media = False

    # ① 软引导：区分语音轮 vs 文字轮，不污染原话，不误伤普通代码/要图请求（必须改 1）
    voice_msg = UnifiedMessage(channel_type="feishu", user_id="u", content="继续讲下一节",
                               reply=None, metadata={"speech": "voice"})
    text_msg = UnifiedMessage(channel_type="feishu", user_id="u", content="帮我写一段 Python 脚本并把架构图发我",
                              reply=None, metadata={})
    summary_msg = UnifiedMessage(channel_type="feishu", user_id="u", content="总结一下",
                                 reply=None, metadata={"speech": "summary"})
    web_msg = UnifiedMessage(channel_type="web", user_id="u", content="hello", reply=None, metadata={})
    team_msg = UnifiedMessage(channel_type="feishu", user_id="u", content="task",
                              reply=None, metadata={"is_team_task": True})

    inj_voice = core._apply_lecture_media_directive("继续讲下一节", voice_msg)
    assert "lecture-show.py" in inj_voice and 'template:"show"' in inj_voice and "纯口语" in inj_voice
    assert "主动要求发送文件或图片" in inj_voice and inj_voice.endswith("继续讲下一节")
    assert voice_msg.content == "继续讲下一节"                # original_user_text 零污染

    for m in (text_msg, summary_msg):
        inj_txt = core._apply_lecture_media_directive(m.content, m)
        assert "lecture-show.py" in inj_txt and 'template:"show"' in inj_txt
        assert "不要求纯口语" in inj_txt and "请用纯口语讲清楚" not in inj_txt
        assert "代码" in inj_txt and "要图或要文件" in inj_txt
        assert inj_txt.endswith(m.content)

    assert core._apply_lecture_media_directive("hello", web_msg) == "hello"
    assert core._apply_lecture_media_directive("task", team_msg) == "task"
    core._lecture_media = True
    assert core._apply_lecture_media_directive("继续讲下一节", voice_msg) == "继续讲下一节"
    assert core._apply_lecture_media_directive(text_msg.content, text_msg) == text_msg.content

    # ② 硬闸：关闭时拦截 show 卡与关联附件，但 ask_form / confirm / checklist / table / 普通 send-file 全放行
    core._lecture_media = False
    fig = tmp_path / "fig1.png"
    fig.write_bytes(_jpeg(60, 40))
    doc = tmp_path / "report.txt"
    doc.write_text("report body", encoding="utf-8")

    ask_json = json.dumps({"q": "选哪两个？", "type": "multi", "options": ["A", "B", "C"]}, ensure_ascii=False)
    confirm_json = json.dumps({"kind": "restart_bot", "what": "重启"}, ensure_ascii=False)
    check_json = json.dumps({"template": "checklist", "data": {"title": "清单", "items": ["x"]}}, ensure_ascii=False)
    table_json = json.dumps({"template": "table", "data": {"title": "对照", "columns": ["项", "值"],
                                                           "rows": [["A", "1"]]}}, ensure_ascii=False)
    reply = (
        f"正文讲解。\n"
        f'<send-file id="ls0001aa" caption="图 1">{fig}</send-file>\n'
        f"{_show(1)}\n"
        f"<ask-form>{ask_json}</ask-form>\n"
        f"<confirm-action>{confirm_json}</confirm-action>\n"
        f"<ui-card>{check_json}</ui-card>\n"
        f"<ui-card>{table_json}</ui-card>\n"
        f'<send-file caption="报告">{doc}</send-file>'
    )

    async def go():
        out, ask = core.dispatch_ui(reply, "u", timed=True, turn_log="log-guard")
        out = core.dispatch_send_files(out, "u")
        await asyncio.sleep(0.02)
        return out, ask

    out, ask = asyncio.run(go())
    assert ask is not None and ask[0] == "选哪两个？"
    assert core._take_held_cards("u") is None                 # 没有建讲课分段计划
    assert app.now == []
    # 推出的 4 张卡：ask_form + confirm + checklist + table（零 show！）
    kinds = [(store.get(s).kind, store.get(s).spec.get("template")) for s in app.pushed]
    assert kinds == [("ask_form", None), ("confirm", None), ("ui_card", "checklist"), ("ui_card", "table")]
    # 附件：只发了普通 report.txt，ls0001aa 被静默拦截且正文不印 fig1.png
    assert "fig1.png" not in out and "📎 已发到 App：report.txt" in out
    assert len(app.sent_files) == 1
    assert [(p, aid) for p, _cap, aid in app.sent_files[0][1]] == [(str(doc), "")]

    # ③ 建议 1 回归：超过 MAX_CARDS_PER_REPLY（8 张）的第 9、10 张 show 卡附件同样被硬闸拦下，不漏发成普通附件
    app.pushed.clear()
    app.sent_files.clear()
    parts = ["十张图回复。"]
    for idx in range(1, 11):
        f_i = tmp_path / f"f{idx}.png"
        f_i.write_bytes(_jpeg(40, 30))
        parts.append(f'<send-file id="ls{idx:04d}aa" caption="图 {idx}">{f_i}</send-file>')
        parts.append(_show(idx))
    parts.append(f'<send-file caption="保留">{doc}</send-file>')
    ten_reply = "\n".join(parts)

    async def go10():
        o, _ = core.dispatch_ui(ten_reply, "u", timed=True, turn_log="log-10")
        o = core.dispatch_send_files(o, "u")
        await asyncio.sleep(0.02)
        return o

    out10 = asyncio.run(go10())
    assert app.pushed == []
    assert all(f"f{idx}.png" not in out10 for idx in range(1, 11))
    assert "📎 已发到 App：report.txt" in out10
    assert len(app.sent_files) == 1
    assert [(p, aid) for p, _cap, aid in app.sent_files[0][1]] == [(str(doc), "")]

    # 纯 show 附件（无普通文件）时，标签同样完全剥干净，不残留裸 <send-file>
    only_show = f"纯口语讲完。\n<send-file id=\"ls0001aa\">{fig}</send-file>\n{_show(1)}"
    out_only, _ = core.dispatch_ui(only_show, "u", timed=True, turn_log="log-only")
    out_only = core.dispatch_send_files(out_only, "u")
    assert "<send-file" not in out_only and "fig1.png" not in out_only and "纯口语讲完。" in out_only

    # 建议 2 回归：正文只是顺口提到 send-file（无任何标签），不得改动原有首尾空白与空行
    prose = "  说明里提到 send-file 的用法。\n\n\n第二段保留原空行。  "
    assert core.dispatch_send_files(prose, "u") == prose


def test_handle_message_locked_injects_directive_only_for_worker_not_log(store, tmp_path):  # noqa: F811
    """端到端验 `_handle_message_locked`：关闭多媒体讲课模式时，发给 worker.send 的 content 带纯语音约束，
    但写进 Firestore 对话日志的 `user` 仍是未污染的原话。"""
    from closecrab.bot.botcore import BotCore
    sent_to_worker: list[str] = []
    logged_docs: list[dict] = []

    class _FakeWorker:
        session_id = "sess-1"

        async def send(self, content, **kwargs):
            sent_to_worker.append(content)
            return "纯口语回复。"

    class _FakeLogDoc:
        id = "log-e2e-1"

        def set(self, data):
            logged_docs.append(dict(data))

        def update(self, data):
            if logged_docs:
                logged_docs[-1].update(data)

    class _FakeLogDB:
        def collection(self, name):
            assert name == "bots"
            return types.SimpleNamespace(
                document=lambda _n: types.SimpleNamespace(
                    get=lambda: types.SimpleNamespace(exists=True, to_dict=lambda: {"lecture_media": False}),
                    collection=lambda sub: types.SimpleNamespace(document=lambda: _FakeLogDoc()),
                )
            )

    core = BotCore(auth=None, session_mgr=None, bot_name="testbot", state_dir=str(tmp_path), db=_FakeLogDB())
    core._lecture_media = False
    worker = _FakeWorker()

    async def _get_worker(_uk):
        return worker

    core._get_or_create_worker = _get_worker
    msg = UnifiedMessage(channel_type="feishu", user_id="u1", content="继续讲",
                         reply=None, metadata={"speech": "voice"})
    res = asyncio.run(core._handle_message_locked(msg, "u1", None, None))
    assert res == "纯口语回复。"
    assert len(sent_to_worker) == 1
    assert "lecture-show.py" in sent_to_worker[0] and sent_to_worker[0].endswith("继续讲")
    assert logged_docs and logged_docs[0]["user"] == "继续讲"
    assert "lecture-show.py" not in logged_docs[0]["user"]


# ── 3. 模块 D：show 卡 stage 元数据、fid 预绑定、全文表格与影子持久化 ─────────────

@pytest.fixture
def lk_env(tmp_path, monkeypatch, room, shadow):  # noqa: F811
    from _livekit_harness import Env
    s = SurfaceStore(tmp_path / "s.json", confirm.TicketStore(tmp_path / "t.json"), bot_name="jarvis")
    reset_store_for_tests(s)
    monkeypatch.setattr(app_ui, "QUIET_S", 0.05)
    e = Env(feishu=None)
    yield e, s
    e.close()
    reset_store_for_tests(None)


@pytest.fixture
def af_store(tmp_path, monkeypatch):
    from closecrab.app import files as AF
    monkeypatch.setattr(AF, "FILES_ROOT", str(tmp_path / "files"))
    AF.configure("jarvis", start_pruner=False)
    yield tmp_path
    AF.configure("", start_pruner=False)


def test_segmented_show_cards_bind_stage_fid_before_audio_and_survive_update(
    lk_env, room, shadow, af_store, tmp_path, monkeypatch,  # noqa: F811
):
    from closecrab.bot import voice_client as bot_voice_client
    from test_a2ui_livekit import _ui_texts

    env, store_ = lk_env
    calls = []

    class _VC:
        def say_route(self, text, fid="", **k):
            calls.append(dict(text=text, fid=fid, **k))
            return "player"

        def live_listeners(self):
            return {"livekit": True}

    prev_get_client = bot_voice_client.get_client
    bot_voice_client.get_client = lambda: _VC()
    try:
        pre = "[warmly] 先来一句导语前言，马上进入第一张图。"
        s1 = "[calmly] 第一节讲系统架构与数据流。"
        s2 = "[casually] 第二节讲大表格的全文对照。"
        long_cell = "这是一段明显超过六十个字符的完整技术指标说明，专门用于验证全屏动态画板的表格不会在六十个字的位置被截断丢字，确保横屏与竖屏阅读时所有列内容都完整无缺。"
        assert len(long_cell) > cards.SHOW_CELL_MAX
        tbl_extra = {
            "columns": [f"列{j}" for j in range(8)],
            "rows": [[long_cell if (i == 0 and j == 0) else f"r{i}c{j}" for j in range(8)] for i in range(15)],
            "note": "共 15 行 × 8 列",
        }
        text = (
            pre + "\n" + _show(1) + "\n" + s1 + "\n"
            + _show(2, kind="table", extra=tbl_extra) + "\n" + s2 + "\n"
            + _show(3)  # 末尾卡：后面没有讲解段，fid 为 ""
        )
        msg = UnifiedMessage(channel_type="feishu", user_id="u", content="讲课",
                             reply=None, metadata={"speech": "voice", "turn_log": "log-deck-1"})

        async def go():
            out, _ = env.core.dispatch_ui(text, "u", timed=True, turn_log="log-deck-1")
            return await env.core.speak_reply(msg, out)

        assert asyncio.run_coroutine_threadsafe(go(), env.loop).result(10) == "player"
        fids = [c["fid"] for c in calls]
        assert len(fids) == 3  # pre, s1, s2

        # 前言结束 → 卡 1 推出（此时尚未合成完录音，stage.fid 必须已经绑到 fids[1]！）
        card_timing.finish(fids[0])
        ui = _ui_texts(room)
        assert len(ui) == 1
        _topic, body1, _dest, attrs1 = ui[0]
        assert attrs1["cc.log"] == "log-deck-1" and attrs1["cc.fid"] == fids[1]
        assert attrs1["cc.stage_idx"] == "1" and attrs1["cc.stage_total"] == "3"
        assert a2ui.validate(json.loads(body1)) is None
        row1 = shadow.get_line(attrs1["lk.segment_id"])
        assert row1["log"] == "log-deck-1"
        assert row1["ui"]["stage"] == {
            "deck": "log-deck-1", "fid": fids[1], "idx": 1, "total": 3,
            "kind": "image", "title": "图 1 · 架构", "section": "第 1 节",
            "caption": "图注 1", "src": "cc-file://ls0001aa",
        }

        # 第 1 节结束 → 卡 2（大表格）推出：stage.table 保留 15×8 全文且不截断 60 字！
        card_timing.finish(fids[1])
        ui = _ui_texts(room)
        assert len(ui) == 2
        _t2, body2, _d2, attrs2 = ui[1]
        assert attrs2["cc.log"] == "log-deck-1" and attrs2["cc.fid"] == fids[2]
        assert attrs2["cc.stage_idx"] == "2" and attrs2["cc.stage_total"] == "3"
        assert a2ui.validate(json.loads(body2)) is None
        row2 = shadow.get_line(attrs2["lk.segment_id"])
        st2 = row2["ui"]["stage"]
        assert st2["kind"] == "table" and len(st2["table"]["columns"]) == 8 and len(st2["table"]["rows"]) == 15
        assert st2["table"]["rows"][0][0] == long_cell

        # 补录音（原地 update_card_data + 重推）：表格全文与 stage 全部原样保留！
        sid2 = attrs2["cc.sid"]
        assert store_.update_card_data(sid2, {"audio": "cc-file://au-test2", "audio_desc": "图 2"}) is not None
        app_ui.publish_card(store_, sid2)
        row2_after = shadow.get_line(attrs2["lk.segment_id"])
        assert row2_after["ui"]["stage"]["fid"] == fids[2]
        assert row2_after["ui"]["stage"]["table"]["rows"][0][0] == long_cell
        assert _ui_texts(room)[-1][3]["cc.fid"] == fids[2]

        # 第 2 节结束 → 末尾卡 3 推出（idx=3, total=3, fid="" 不发 cc.fid 属性）
        card_timing.finish(fids[2])
        attrs3 = _ui_texts(room)[-1][3]
        assert attrs3["cc.log"] == "log-deck-1" and "cc.fid" not in attrs3
        assert attrs3["cc.stage_idx"] == "3" and attrs3["cc.stage_total"] == "3"

        # cc.history 增量分页拉全：全部卡片均原样带回 stage（含大表格全文）
        hist: dict[str, dict] = {}
        cur = 0
        for _ in range(10):
            page = shadow.since(cur)
            for r in page["lines"]:
                hist[r["id"]] = r
            if not page["more"]:
                break
            cur = page["last_seq"]
        assert hist[attrs1["lk.segment_id"]]["ui"]["stage"]["fid"] == fids[1]
        assert hist[attrs2["lk.segment_id"]]["ui"]["stage"]["table"]["rows"][0][0] == long_cell
        assert hist[attrs3["lk.segment_id"]]["ui"]["stage"]["idx"] == 3
    finally:
        bot_voice_client.get_client = prev_get_client


def test_stage_firestore_roundtrip_and_legacy_surfaces_compat(tmp_path):
    # 1) Firestore 往返保留 ui.stage，且 _clean_ui 拦截非 dict stage
    db = FakeDB()
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
    s = SurfaceStore(tmp_path / "s.json", confirm.TicketStore(tmp_path / "t.json"), bot_name="jarvis")
    card = cards.parse({"template": "show", "data": {"kind": "image", "title": "图 1", "src": "cc-file://ls1"}})
    sid = s.create_ui_card(card)
    stage = cards.show_stage_payload(card, deck="log-9", fid="fid-9", idx=1, total=4)
    assert s.set_stage(sid, stage) is True
    msgs, meta = s.snapshot(sid)
    sh.record(meta["line"], "bot", "app", meta["text"], log="log-9", ui=app_ui.row_ui(msgs, meta))
    sh.flush()

    sh2 = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
    assert sh2.load() == 1
    row = sh2.get_line(meta["line"])
    assert row["log"] == "log-9" and row["ui"]["stage"] == stage
    assert S._clean_ui({"sid": "x", "msgs": [], "stage": "bad"}) == {"sid": "x", "msgs": []}
    assert S._clean_ui({"sid": "x", "msgs": [], "stage": {"fid": "f1"}, "evil": 1}) == {
        "sid": "x", "msgs": [], "stage": {"fid": "f1"},
    }

    # 2) 老版本 surfaces.json（无 stage 字段）能正常加载
    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps([{
        "sid": "ccui_legacy", "kind": "ui_card",
        "spec": {"template": "show", "data": {"kind": "image", "title": "旧图", "src": "cc-file://ls0"}},
        "state": "open", "created": 1e12, "seq": 1, "answer": "", "ticket": "", "expires": 0.0,
        "line_id": "cck-old", "extra": {},
    }]), encoding="utf-8")
    loaded = SurfaceStore(legacy_path, confirm.TicketStore(tmp_path / "t2.json"))
    snap = loaded.snapshot("ccui_legacy")
    assert snap is not None and "stage" not in snap[1]


def test_big_table_budget_protection_64kb_shadow_and_15kib_rpc(tmp_path):
    """必须改 2 回归：
      1) 40×10 每格 60 汉字超大表：带 stage.table 超 64 KB 时不丢整张卡，先裁掉 stage.table 并标 table_cut=True，
         保住 fid/idx/total 与卡片本体；
      2) 10×5 每格 15 汉字表 & 40×10 表：cc.history（since / latest）与 cc.line.get 序列化回包严格 <= 15,360 字节（15 KiB），
         且不阻塞后续消息补拉。
    """
    RPC_HARD_LIMIT = 15_360
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: None, start_thread=False)
    sh._loaded.set()
    s = SurfaceStore(tmp_path / "big.json", confirm.TicketStore(tmp_path / "big_t.json"), bot_name="jarvis")

    # 用例 A：40×10、每格 60 个汉字（改前约 40.8 KB，带完整 stage.table 约 114 KB > 64 KB）
    cell60 = "测" * 60
    huge_spec = {
        "template": "show",
        "data": {
            "kind": "table", "title": "表 1 · 40x10 超大表", "section": "一、对照", "caption": "大表说明",
            "columns": [f"列{j}" for j in range(10)],
            "rows": [[cell60 for _ in range(10)] for _ in range(40)],
        },
    }
    card_huge = cards.parse(huge_spec)
    sid_huge = s.create_ui_card(card_huge)
    st_huge = cards.show_stage_payload(card_huge, deck="log-big", fid="fid-huge", idx=1, total=2)
    s.set_stage(sid_huge, st_huge)
    msgs_h, meta_h = s.snapshot(sid_huge)
    raw_ui_h = app_ui.row_ui(msgs_h, meta_h)
    assert len(json.dumps(raw_ui_h, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > S.UI_MAX_BYTES

    row_h = sh.record(meta_h["line"], "bot", "app", meta_h["text"], log="log-big", ui=raw_ui_h)
    assert row_h is not None and row_h.get("ui") is not None            # 卡片本体绝不从历史消失！
    assert "table" not in row_h["ui"]["stage"] and row_h["ui"]["stage"]["table_cut"] is True
    assert row_h["ui"]["stage"]["fid"] == "fid-huge"
    assert row_h["ui"]["stage"]["idx"] == 1 and row_h["ui"]["stage"]["total"] == 2
    assert isinstance(row_h["ui"]["msgs"], list) and len(row_h["ui"]["msgs"]) == 2

    # 用例 B：10×5、每格 15 个汉字（单行本身超 15 KiB）+ 后面紧跟一条普通消息
    cell15 = "数" * 15
    med_spec = {
        "template": "show",
        "data": {
            "kind": "table", "title": "表 2 · 10x5 宽表", "section": "二、对比",
            "columns": [f"指标{j}" for j in range(5)],
            "rows": [[cell15 for _ in range(5)] for _ in range(10)],
        },
    }
    card_med = cards.parse(med_spec)
    sid_med = s.create_ui_card(card_med)
    s.set_stage(sid_med, cards.show_stage_payload(card_med, deck="log-big", fid="fid-med", idx=2, total=2))
    msgs_m, meta_m = s.snapshot(sid_med)
    row_m = sh.record(meta_m["line"], "bot", "app", meta_m["text"], log="log-big", ui=app_ui.row_ui(msgs_m, meta_m))
    assert row_m is not None and row_m.get("ui") is not None
    sh.record("ccr-after", "bot", "voice", "表格后面的正常消息，补拉不能被卡住。", log="log-big")

    # 校验 cc.history (since) 每一页序列化字节数严格 <= 15,360，且全部 3 行（含后续正常消息）都能补全
    seen_since: dict[str, dict] = {}
    cur = 0
    for _ in range(10):
        resp = sh.since(cur)
        raw_bytes = len(json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        assert raw_bytes <= RPC_HARD_LIMIT, f"cc.history since 页超 15 KiB: {raw_bytes}"
        for ln in resp["lines"]:
            seen_since[ln["id"]] = ln
        if not resp["more"]:
            break
        cur = resp["last_seq"]
    assert set(seen_since) == {meta_h["line"], meta_m["line"], "ccr-after"}
    assert seen_since[meta_h["line"]]["ui"]["stage"]["fid"] == "fid-huge"
    assert seen_since[meta_h["line"]]["ui"]["stage"]["table_cut"] is True
    assert seen_since[meta_m["line"]]["ui"]["stage"]["fid"] == "fid-med"
    assert seen_since[meta_m["line"]]["ui"]["stage"]["idx"] == 2
    assert seen_since["ccr-after"]["text"] == "表格后面的正常消息，补拉不能被卡住。"

    # 校验 cc.history (latest) 每一页 <= 15,360 且翻页完整
    seen_latest: dict[str, dict] = {}
    bo, bi = None, None
    for _ in range(10):
        resp = sh.latest(before_oseq=(bo, bi) if bo is not None else None)
        raw_bytes = len(json.dumps(resp, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        assert raw_bytes <= RPC_HARD_LIMIT, f"cc.history latest 页超 15 KiB: {raw_bytes}"
        for ln in resp["lines"]:
            seen_latest[ln["id"]] = ln
        if not resp["more"]:
            break
        bo, bi = resp.get("oldest_oseq"), resp.get("oldest_id")
    assert set(seen_latest) == {meta_h["line"], meta_m["line"], "ccr-after"}

    # 校验 cc.line.get (line_status) 单行回包严格 <= 15,360 且保住 stage 同步字段
    for lid, want_fid in ((meta_h["line"], "fid-huge"), (meta_m["line"], "fid-med")):
        ls = sh.line_status(lid)
        ls_bytes = len(json.dumps(ls, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        assert ls["ok"] and ls["status"] == "line" and ls_bytes <= RPC_HARD_LIMIT, f"cc.line.get 超 15 KiB: {ls_bytes}"
        assert ls["line"]["ui"]["stage"]["fid"] == want_fid

    # 校验「msgs 本体 <= 14 KB、加上 stage.table 超 14 KB」的临界档：优先裁 stage.table 并标 table_cut=True，保住 msgs 本体
    borderline = {
        "id": "cck-border", "ts": 1.0, "side": "bot", "source": "app", "text": "表摘要",
        "voice_ref": "", "seq": 1, "oseq": 1, "trev": 1, "rrev": 0,
        "ui": {
            "v": 1, "sid": "ccui_b", "kind": "ui_card", "state": "open", "place": "inline",
            "template": "show",
            "msgs": [{"payload": "m" * 11_000}],
            "stage": {"deck": "d", "fid": "fid-b", "idx": 1, "total": 1, "kind": "table",
                      "title": "临界表", "table": {"columns": ["c"], "rows": [["x" * 500] for _ in range(10)]}},
        },
    }
    cut_b = S._cut_to_fit(borderline, S.HISTORY_BYTES_BUDGET)
    assert len(json.dumps(cut_b, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= S.HISTORY_BYTES_BUDGET
    assert "msgs" in cut_b["ui"] and "ui_trimmed" not in cut_b["ui"]
    assert "table" not in cut_b["ui"]["stage"] and cut_b["ui"]["stage"]["table_cut"] is True
    assert cut_b["ui"]["stage"]["fid"] == "fid-b"


# ── 4. 模块 B：cc.playback.skip(scope) & cc.playback.replay(queue) ──────────────

def _call_playback_rpc(name: str, payload: dict, who: str = "voice_assistant_user_test"):
    regs = {}

    class LP:
        def register_rpc_method(self, n, fn):
            regs[n] = fn

    playback_rpc._register_playback_rpc(types.SimpleNamespace(local_participant=LP()))
    data = types.SimpleNamespace(payload=json.dumps(payload), caller_identity=who)
    coro = regs["cc.playback." + name](data)
    try:
        coro.send(None)
    except StopIteration as e:
        return json.loads(e.value)
    raise AssertionError("playback RPC 不应挂起")


def test_skip_scope_section_does_not_silence_remaining_sections(rig, monkeypatch):  # noqa: F811
    """Live Lecture Stage 切「下一节」（scope='section'）只跳过当前节、不静音后续节；默认 scope='turn' 保持整轮静音。"""
    from closecrab.bot import voice_client as bot_voice_client
    monkeypatch.setattr(bot_voice_client, "_client", None)
    emitted: list[str] = []

    async def go():
        async with Run(rig) as R_:
            # 1) scope="section"：3 节链 (A, B, C)，在 A 播到一半时按「下一节」→ B 和 C 照常播放！
            ch = card_timing.bind([card_timing.Step(emit=lambda f=f: emitted.append(f), fid=f) for f in ("A", "B", "C")])
            card_timing.start(ch)
            await R_.say("A", 5)
            await R_.say("B", 1)
            await R_.say("C", 1)
            await R_.until(lambda: PS.STATE.current()[:2] == ("A", "playing"), what="A 开播")

            res = _call_playback_rpc("skip", {"fid": "A", "scope": "section"})
            assert res["ok"] is True
            await R_.until(lambda: PS.STATE.current()[:2] == ("B", "playing"), what="B 照常开播")
            assert "B" in emitted and "C" not in speak_queue._skip_fids
            await R_.until(lambda: PS.STATE.current()[:2] == ("C", "playing"), what="C 照常开播")
            await R_.until(lambda: PS.STATE.current()[:2] == ("C", "idle"), what="C 播完")
            assert emitted == ["A", "B", "C"]

            # 2) 默认 scope="turn"：跳过 D1 会把同轮剩余 D2 / D3 全部静音（向后兼容）
            emitted.clear()
            ch2 = card_timing.bind([card_timing.Step(emit=lambda f=f: emitted.append(f), fid=f)
                                    for f in ("D1", "D2", "D3")])
            card_timing.start(ch2)
            await R_.say("D1", 5)
            await R_.say("D2", 2)
            await R_.say("D3", 2)
            await R_.until(lambda: PS.STATE.current()[:2] == ("D1", "playing"), what="D1 开播")
            res2 = _call_playback_rpc("skip", {"fid": "D1"})
            assert res2["ok"] is True
            await R_.until(lambda: not card_timing.pending("D3") and PS.STATE.current()[1] == "idle",
                           what="D2/D3 全部被跳过且链清空")
            assert PS.STATE.current()[0] == "D1"              # D2/D3 未开播
            assert emitted == ["D1", "D2", "D3"]              # 但文字/卡片按顺序落完

            # 3) 非法 scope 拒绝
            bad = _call_playback_rpc("skip", {"fid": "D1", "scope": "invalid"})
            assert bad["ok"] is False

    asyncio.run(go())


def test_replay_with_queue_plays_history_sections_continuously(rig, monkeypatch):  # noqa: F811
    """历史回合连播：cc.playback.replay {fid:"H1", queue:["H2","H3"]} 顺序连播 H1 → H2 → H3，兼容单 fid 与非法入参。"""
    from closecrab.bot import voice_client as bot_voice_client
    monkeypatch.setattr(bot_voice_client, "_client", None)
    seen_fids: list[str] = []

    def _on_snap(snap):
        if snap["st"] == "playing" and (not seen_fids or seen_fids[-1] != snap["fid"]):
            seen_fids.append(snap["fid"])

    PS.STATE.add_listener(_on_snap)
    try:
        async def go():
            async with Run(rig) as R_:
                _old_segment(rig, "H1", 0.6)
                _old_segment(rig, "H2", 0.6)
                _old_segment(rig, "H3", 0.6)

                # 非法 queue 拒绝
                assert _call_playback_rpc("replay", {"fid": "H1", "queue": "not-a-list"})["ok"] is False
                assert _call_playback_rpc("replay", {"fid": "H1", "queue": ["x"] * 17})["ok"] is False

                # 含一个不存在的 "GONE"：静默跳过不存在的，H1 → H2 → H3 顺序连播
                res = _call_playback_rpc("replay", {"fid": "H1", "queue": ["H2", "GONE", "H3"]})
                assert res["ok"] is True
                await R_.until(lambda: PS.STATE.current()[:2] == ("H1", "playing"), what="H1 开播")
                assert PS.STATE.snapshot()["q"][:2] == ["H2", "H3"]
                await R_.until(lambda: PS.STATE.current()[:2] == ("H2", "playing"), what="自动切 H2")
                await R_.until(lambda: PS.STATE.current()[:2] == ("H3", "playing"), what="自动切 H3")
                await R_.until(lambda: PS.STATE.current()[:2] == ("H3", "idle"), what="H3 播完")
                assert seen_fids == ["H1", "H2", "H3"]

                # 向后兼容：单 fid 重播不带 queue
                seen_fids.clear()
                assert _call_playback_rpc("replay", {"fid": "H2"})["ok"] is True
                await R_.until(lambda: PS.STATE.current()[:2] == ("H2", "playing"), what="单段重播 H2")
                await R_.until(lambda: PS.STATE.current()[:2] == ("H2", "idle"), what="单段 H2 播完")
                assert seen_fids == ["H2"]

                # 当前段正在播时带 queue 重播：倒回当前段并把后续 H3 排进队首连播
                seen_fids.clear()
                assert _call_playback_rpc("replay", {"fid": "H1"})["ok"] is True
                await R_.until(lambda: PS.STATE.current()[:2] == ("H1", "playing"), what="H1 起播")
                assert _call_playback_rpc("replay", {"fid": "H1", "queue": ["H3"]})["ok"] is True
                await R_.until(lambda: PS.STATE.current()[:2] == ("H3", "playing"), what="当前段重播后自动连播 H3")
                await R_.until(lambda: PS.STATE.current()[:2] == ("H3", "idle"), what="H3 播完")
                assert seen_fids == ["H1", "H3"]

                # 首项过期/缺失 + 中间项缺失：跳过全部坏项，从下一个有效段 H2 起顺播到 H3，不让整队失败
                seen_fids.clear()
                res_head = _call_playback_rpc("replay", {"fid": "EXPIRED_HEAD", "queue": ["GONE_1", "H2", "GONE_MID", "H3"]})
                assert res_head["ok"] is True
                await R_.until(lambda: PS.STATE.current()[:2] == ("H2", "playing"), what="跳过过期首项直接起播 H2")
                assert PS.STATE.snapshot()["q"][:1] == ["H3"]
                await R_.until(lambda: PS.STATE.current()[:2] == ("H3", "playing"), what="跳过缺失中间项续播 H3")
                await R_.until(lambda: PS.STATE.current()[:2] == ("H3", "idle"), what="H3 播完")
                assert seen_fids == ["H2", "H3"]

                # 全部项均已过期/缺失：如实回 ok=False
                assert _call_playback_rpc("replay", {"fid": "EXPIRED_1", "queue": ["EXPIRED_2", "EXPIRED_3"]})["ok"] is False

        asyncio.run(go())
    finally:
        PS.STATE.remove_listener(_on_snap)


def test_contract_doc_covers_p0_interfaces():
    doc = pathlib.Path("docs/livekit-cross-end-contract.md").read_text(encoding="utf-8")
    for token in ("lecture_media", "cc.lecture_media", '"lecture_mode"', '"live_stage"',
                  "Participant Attributes", "消息 `attributes`", "VoiceAgent/CloseCrab/CCAttachViews.swift",
                  'scope', 'queue', 'row.ui["stage"]', 'cc.stage_idx', "table_cut", "ui_trimmed",
                  "只停当前段", "cc.playback.pause", "不得用它覆盖本地已有的完整卡片",
                  "/lon", "/loff", "/lstatus"):
        assert token in doc, token
