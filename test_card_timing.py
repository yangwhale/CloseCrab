"""`<ui-card>` 跟着语音播放的进度弹出（2026-12-29，Chris 18:28：「一边讲一边把图发出来，两个得配套」）。

- 正文里三张卡分别挂到第 1、3、5 批：按播放位置依次推出，没到那一批不推
- 打断 / 跳过 / 这段结束：剩下的卡一次补推，不丢
- 没有语音（不念 / 没进播放器 / 开关关了）：回复一出来一次推完
- 影子顺序：卡片行按正文顺序排在这一轮回复后面；到点推时换新 seq，oseq 不变
- `/cardsync on|off|status`：切开关、写回 Firestore
"""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

sys.path.insert(0, ".")
pytest.importorskip("a2ui.builder")

from closecrab.core.types import UnifiedMessage  # noqa: E402
from closecrab.ui import card_timing  # noqa: E402
from test_a2ui_cards import _core, store  # noqa: E402,F401

SENT = ["[warmly] 第一句先讲这一节要解决什么问题，咱们从头慢慢来说清楚。",
        "第二句讲为什么原来的办法不够用，瓶颈到底卡在什么地方上面。",
        "第三句讲新办法的核心想法，其实就是把一件事拆成两步来做完。",
        "第四句讲拆开以后每一步各自要花多少时间，以及能不能并行跑。",
        "第五句讲实测出来的数字，跟我们事先估算的结果基本上对得上。",
        "第六句收个尾，说说下一节要接着讲的内容是什么，先预告一下。"]


def _show(n: int) -> str:
    spec = {"template": "show", "data": {"kind": "image", "title": f"图 {n}", "src": f"cc-file://ls{n:04d}aa"}}
    return "<ui-card>" + json.dumps(spec, ensure_ascii=False) + "</ui-card>"


# 卡 1 在第 1 句之前（第 1 批）、卡 2 在第 2、3 句之间（第 3 批）、卡 3 在第 4、5 句之间（第 5 批）
REPLY = (_show(1) + SENT[0] + SENT[1] + "\n" + _show(2) + SENT[2] + SENT[3] + _show(3) + SENT[4] + SENT[5])


class _TimedApp:
    def __init__(self):
        self.pushed: list[str] = []         # 立刻推的
        self.held: list[str] = []           # 记影子、先不推的
        self.released: list[str] = []       # 到点推的（按顺序）

    def push_ui(self, sid, hold=False):
        (self.held if hold else self.pushed).append(sid)
        return True

    def release_ui(self, sid):
        self.released.append(sid)


class _Job:
    """`tts_pipeline.SynthJob` 的替身：六批，每批 10 秒。"""

    def __init__(self, pieces, sec=10.0):
        self.pieces, self.plan_ver, self.finished, self._sec = list(pieces), 1, False, sec
        self.done_pieces = 0

    def piece_start_s(self, i):
        return i * self._sec if i <= self.done_pieces else None


@pytest.fixture(autouse=True)
def _clean():
    card_timing.reset_for_tests()
    yield
    card_timing.reset_for_tests()


def _held(core, uk="u"):
    return core._take_held_cards(uk)


def test_three_cards_follow_batches_1_3_5(store):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    out, _ = core.dispatch_ui(REPLY, "u", timed=True)
    assert "ui-card" not in out and app.pushed == [] and len(app.held) == 3
    cards = _held(core)
    assert [c.sid for c in cards] == app.held
    job = _Job(SENT)
    assert [card_timing.batch_index(c.anchor, job.pieces) for c in cards] == [0, 2, 4]
    card_timing.bind("f1", cards)
    job.done_pieces = 6
    card_timing.tick("f1", 0.0, job)
    assert app.released == [app.held[0]]                       # 开播：第 1 批的卡
    card_timing.tick("f1", 15.0, job)
    assert app.released == [app.held[0]]                       # 第 2 批中间：第 3 批的卡还没到
    card_timing.tick("f1", 19.8, job)
    assert app.released == app.held[:2]                        # 离第 3 批开头 0.3 秒内就推
    card_timing.tick("f1", 39.0, job)
    assert app.released == app.held[:2]
    card_timing.tick("f1", 40.0, job)
    assert app.released == app.held                            # 第 5 批
    assert not card_timing.pending("f1")
    assert card_timing.finish("f1") == 0                       # 都推过了，结束时不重推


def test_batch_not_synthesized_yet_waits(store):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    core.dispatch_ui(REPLY, "u", timed=True)
    card_timing.bind("f2", _held(core))
    job = _Job(SENT)
    job.done_pieces = 2                                        # 第 3 批开头已知（前两批交完）、第 5 批还不知道
    card_timing.tick("f2", 100.0, job)
    assert app.released == app.held[:2]
    job.done_pieces = 4
    card_timing.tick("f2", 100.0, job)
    assert app.released == app.held


def test_interrupt_flushes_remaining(store):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    core.dispatch_ui(REPLY, "u", timed=True)
    card_timing.bind("f3", _held(core))
    job = _Job(SENT)
    job.done_pieces = 6
    card_timing.tick("f3", 5.0, job)
    assert app.released == app.held[:1]
    assert card_timing.finish("f3", "打断") == 2               # 打断：剩下两张一次补推
    assert app.released == app.held
    card_timing.tick("f3", 50.0, job)                          # 之后再来的进度不会重推
    assert app.released == app.held


def test_sidecar_play_job_end_flushes(store, monkeypatch):  # noqa: F811
    """`_play_job` 收尾（不管播完还是被打断）都调 `_finish_cards`；被丢掉的段（`_drop_item`）也一样。"""
    import inspect
    from closecrab.voice import discord_voice_sidecar as dvs
    src = inspect.getsource(dvs._play_job)
    assert "_start_card_watch(job)" in src and "_stop_card_watch(card_task" in src
    assert "_finish_cards(fid, \"合成失败\")" in src
    assert "_finish_cards(item.fid" in inspect.getsource(dvs._drop_item)
    assert "_finish_cards(_it.fid" in inspect.getsource(dvs._drain_speak_queue)
    app = _TimedApp()
    core = _core([app])
    core.dispatch_ui(REPLY, "u", timed=True)
    card_timing.bind("f4", _held(core))
    dvs._stop_card_watch(None, "f4", "打断")
    assert app.released == app.held


def test_card_watch_ticks_with_playback_progress(store, monkeypatch):  # noqa: F811
    from closecrab.voice import discord_voice_sidecar as dvs, playback
    app = _TimedApp()
    core = _core([app])
    core.dispatch_ui(REPLY, "u", timed=True)
    card_timing.bind("f5", _held(core))
    job = _Job(SENT)
    job.fid, job.done_pieces = "f5", 6
    pos = {"t": 0.0}
    monkeypatch.setattr(playback, "progress", lambda: (pos["t"], 60.0, True, "f5"))
    monkeypatch.setattr(dvs, "_CARD_TICK_S", 0.01)

    async def go():
        task = dvs._start_card_watch(job)
        assert task is not None
        for t in (0.0, 25.0, 45.0):
            pos["t"] = t
            await asyncio.sleep(0.05)
        await asyncio.wait_for(task, 1.0)
    asyncio.new_event_loop().run_until_complete(go())
    assert app.released == app.held


# ── 没有语音：一次推完 ───────────────────────────────────────────────────

def test_not_timed_pushes_all_at_once(store):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    core.dispatch_ui(REPLY, "u", timed=False)
    assert len(app.pushed) == 3 and app.held == [] and _held(core) == []


def _msg(speech):
    return UnifiedMessage(channel_type="feishu", user_id="u", content="x", reply=None,
                          metadata={"speech": speech} if speech else {})


def test_switch_off_means_push_at_once(store):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    assert core.cards_timed(_msg("voice")) is True             # 默认开
    assert core.cards_timed(_msg("summary")) is False and core.cards_timed(_msg(None)) is False
    core._card_sync = False                                    # 关掉
    assert core.cards_timed(_msg("voice")) is False
    core.dispatch_ui(REPLY, "u", timed=core.cards_timed(_msg("voice")))
    assert len(app.pushed) == 3 and app.held == []


def test_speak_reply_not_spoken_releases(store, monkeypatch):  # noqa: F811
    """挂着的卡：这一轮不念（文字模式）/ 没进播放器（没有语音出口）都一次推完。"""
    app = _TimedApp()
    core = _core([app])

    async def go():
        core.dispatch_ui(REPLY, "u", timed=True)
        assert await core.speak_reply(_msg(None), "正文") == ""
        assert app.released == app.held
        app.released.clear()
        app.held.clear()

        class VC:
            def say_route(self, *a, **k):
                return ""                                      # 一个语音出口都不在线
        from closecrab.voice import bot_voice_client
        monkeypatch.setattr(bot_voice_client, "get_client", lambda: VC())
        core.dispatch_ui(REPLY, "u", timed=True)
        assert await core.speak_reply(_msg("voice"), "[warmly] 正文") == ""
        assert app.released == app.held and not card_timing._bound
    asyncio.new_event_loop().run_until_complete(go())


def test_speak_reply_player_binds_by_fid(store, monkeypatch):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    seen = {}

    class VC:
        def say_route(self, text, fid="", **k):
            seen["fid"] = fid
            seen["bound"] = card_timing.pending(fid)            # 交给播放器之前已经登记好
            return "player"

        def live_listeners(self):
            return {"livekit": True}
    from closecrab.voice import bot_voice_client
    monkeypatch.setattr(bot_voice_client, "get_client", lambda: VC())

    async def go():
        core.dispatch_ui(REPLY, "u", timed=True)
        assert await core.speak_reply(_msg("voice"), "[warmly] 正文") == "player"
    asyncio.new_event_loop().run_until_complete(go())
    assert seen["bound"] and app.released == []                # 等播放进度
    assert card_timing.finish(seen["fid"]) == 3 and app.released == app.held


def test_unclaimed_cards_expire(store, monkeypatch):  # noqa: F811
    app = _TimedApp()
    core = _core([app])
    monkeypatch.setattr(type(core), "_CARD_CLAIM_S", 0.02)

    async def go():
        core.dispatch_ui(REPLY, "u", timed=True)
        await asyncio.sleep(0.1)
    asyncio.new_event_loop().run_until_complete(go())
    assert app.released == app.held and _held(core) == []


# ── /cardsync ─────────────────────────────────────────────────────────────

class _Doc:
    def __init__(self, store_):
        self.s = store_

    def set(self, d, merge=False):
        self.s.update(d)

    def get(self):
        s = self.s
        return types.SimpleNamespace(exists=True, to_dict=lambda: dict(s))


class _DB:
    def __init__(self):
        self.doc = {}

    def collection(self, name):
        assert name == "bots"
        return types.SimpleNamespace(document=lambda n: _Doc(self.doc))


def test_cardsync_command_persists(store):  # noqa: F811
    core = _core([])
    core._db = _DB()

    async def go():
        assert await core._try_card_sync_command("你好") is None
        r = await core._try_card_sync_command("[channel: text]\n[当前时间: x]\n[from: CloseCrab App]\n/cardsync off")
        assert "关" in r and core._db.doc == {"ui_card_sync": False} and not core.card_sync_enabled()
        r = await core._try_card_sync_command("/cardsync on")
        assert "开" in r and core._db.doc == {"ui_card_sync": True} and core.card_sync_enabled()
        core._db.doc["ui_card_sync"] = False                   # 直接改 Firestore：status 现读
        r = await core._try_card_sync_command("/cardsync status")
        assert "关" in r and not core.card_sync_enabled()
        assert "用法" in await core._try_card_sync_command("/cardsync maybe")
    asyncio.new_event_loop().run_until_complete(go())


# ── 影子顺序 ──────────────────────────────────────────────────────────────

from test_app_files import room, shadow  # noqa: E402,F401


@pytest.fixture
def lk_env(tmp_path, monkeypatch, room, shadow):  # noqa: F811
    from closecrab.ui import confirm
    from closecrab.ui.store import SurfaceStore, reset_store_for_tests
    from closecrab.voice import app_ui
    from _livekit_harness import Env
    s = SurfaceStore(tmp_path / "s.json", confirm.TicketStore(tmp_path / "t.json"), bot_name="jarvis")
    reset_store_for_tests(s)
    monkeypatch.setattr(app_ui, "QUIET_S", 0.05)
    e = Env(feishu=None)
    yield e, s
    e.close()
    reset_store_for_tests(None)


def test_shadow_order_follows_text(lk_env, room, shadow):  # noqa: F811
    from closecrab.voice import app_chat_shadow as S, app_ui
    from test_a2ui_livekit import _ui_texts
    env, _s = lk_env
    out, _ = env.core.dispatch_ui(REPLY, "u", timed=True)
    cards = env.core._take_held_cards("u")
    assert len(cards) == 3
    S.record("ccr-lec1", "bot", "voice", out)                    # 播放器收下这段回复（文字先进影子）
    app_ui.flush_pending_for_tests()
    assert _ui_texts(room) == []                                  # 记进影子了，但一张都没推
    reply = shadow.get_line("ccr-lec1")
    lines = [r for r in shadow.since(0)["lines"] if r["id"].startswith("cck-")]
    assert len(lines) == 3
    assert [r["ui"]["sid"] for r in lines] == [c.sid for c in cards]          # 正文顺序
    assert all(r["oseq"] > reply["oseq"] for r in lines)
    assert [r["oseq"] for r in lines] == sorted(r["oseq"] for r in lines)
    before = {r["ui"]["sid"]: dict(r) for r in lines}
    # 中间来了一条别的（下一轮的回复）：之后推的卡位置不动（oseq 不变）、seq 换新（增量补拉拿得到）
    S.record("ccr-next", "bot", "voice", "下一段")
    card_timing.bind("flec", cards)
    job = _Job(SENT)
    job.done_pieces = 6
    for t in (0.0, 20.0, 40.0):
        card_timing.tick("flec", t, job)
    sent = _ui_texts(room)
    assert [a["cc.sid"] for _, _, _, a in sent] == [c.sid for c in cards]     # 按播放顺序推
    nxt = shadow.get_line("ccr-next")
    for _, _, _, a in sent:
        row = shadow.get_line(a["lk.segment_id"])
        b = before[a["cc.sid"]]
        assert row["oseq"] == b["oseq"] < nxt["oseq"] and row["seq"] > nxt["seq"] and row["trev"] == b["trev"]
        assert a["cc.oseq"] == str(b["oseq"])
    got = [r["id"] for r in shadow.latest()["lines"]]
    assert got.index("ccr-lec1") < got.index(sent[0][3]["lk.segment_id"]) < got.index("ccr-next")


def test_release_before_shadow_record_pushes_on_record(lk_env, room, shadow):  # noqa: F811
    """卡在第一批：开播比「回复进影子后安静 0.8 秒」还早 —— 记影子时直接推。"""
    from closecrab.voice import app_chat_shadow as S, app_ui
    from test_a2ui_livekit import _ui_texts
    env, _s = lk_env
    out, _ = env.core.dispatch_ui(_show(1) + SENT[0], "u", timed=True)
    (c,) = env.core._take_held_cards("u")
    c.release()
    assert _ui_texts(room) == []
    S.record("ccr-lec2", "bot", "voice", out)
    app_ui.flush_pending_for_tests()
    (_, _, _, a), = _ui_texts(room)
    assert a["cc.sid"] == c.sid


@pytest.fixture
def af_store(tmp_path, monkeypatch):
    from closecrab.voice import app_files as AF
    monkeypatch.setattr(AF, "FILES_ROOT", str(tmp_path / "files"))
    AF.configure("jarvis", start_pruner=False)
    yield tmp_path
    AF.configure("", start_pruner=False)


def test_paired_send_file_line_waits_for_card(lk_env, room, shadow, af_store, tmp_path):  # noqa: F811
    """讲课投屏那一对 `<send-file id=X>` ＋ `<ui-card src=cc-file://X>`：附件先拷进仓库（`cc.file.get` 取得到），
    聊天里的附件行（`ccf-`）等卡片到点才发、紧挨在卡片前面；没配对的附件照旧立刻发。"""
    from closecrab.voice import app_chat_shadow as S, app_files as AF, app_ui
    from test_a2ui_livekit import _ui_texts
    from test_app_files import _jpeg
    env, _s = lk_env
    f = tmp_path / "fig.png"
    f.write_bytes(_jpeg(400, 300))
    g = tmp_path / "other.png"
    g.write_bytes(_jpeg(300, 200))
    text = (SENT[0] + f'<send-file id="ls0002aa" caption="图 2">{f}</send-file>' + _show(2) + SENT[1]
            + f"<send-file>{g}</send-file>")

    async def go():
        out, _ = env.core.dispatch_ui(text, "u", timed=True)
        env.core.dispatch_send_files(out, "u")
        for _ in range(300):
            if AF.find_meta("ls0002aa") and any(x["id"].startswith("ccf-") for x in shadow._lines):
                break
            await asyncio.sleep(0.01)
        return out
    out = asyncio.run_coroutine_threadsafe(go(), env.loop).result(10)
    ccf = [x for x in shadow._lines if x["id"].startswith("ccf-")]
    assert AF.find_meta("ls0002aa") is not None                          # 已经在仓库里
    assert len(ccf) == 1 and ccf[0]["atts"][0]["id"] != "ls0002aa"       # 只发了没配对的那张
    (c,) = env.core._take_held_cards("u")
    assert c.att == "ls0002aa"
    S.record("ccr-lec3", "bot", "voice", out)
    app_ui.flush_pending_for_tests()
    c.release()
    ccf = [x for x in shadow._lines if x["id"].startswith("ccf-")]
    assert len(ccf) == 2 and ccf[1]["atts"][0]["id"] == "ls0002aa"
    (_, _, _, a), = _ui_texts(room)
    assert a["cc.sid"] == c.sid
