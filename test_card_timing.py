"""讲课投屏分段（2026-12-29 Chris 20:24：一段讲稿里插了两张卡就是两节，拆开依次发）。

- 回复带 2 张 show 卡 → 3 段：每段各自一个 fid、各自交给播放器（文字先不推），影子顺序「段1、卡1、段2、卡2、段3」
- 卡 k 在段 k 播完时推（跟着它的配套附件行），段 k+1 的文字紧跟其后
- 跳过 / 停止：后面还排着的段标成跳过；它们的文字、卡片、附件照样按顺序落影子、推 App
- 开关关 / 不念 / 没进播放器：整段一个气泡，卡片一次推完（老行为）；文字通道（飞书）不拆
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

S1 = "[warmly] 第一节先讲这一节要解决什么问题，咱们从头慢慢来说清楚。"
S2 = "[calmly] 第二节讲为什么原来的办法不够用，瓶颈到底卡在什么地方。"
S3 = "[casually] 第三节收个尾，说说下一节要接着讲的内容是什么。"


def _show(n: int) -> str:
    spec = {"template": "show", "data": {"kind": "image", "title": f"图 {n}", "src": f"cc-file://ls{n:04d}aa"}}
    return "<ui-card>" + json.dumps(spec, ensure_ascii=False) + "</ui-card>"


CHECK = '<ui-card>{"template":"checklist","data":{"title":"待办","items":["a"]}}</ui-card>'
REPLY = S1 + "\n" + _show(1) + "\n" + S2 + CHECK + _show(2) + S3


class _App:
    def __init__(self):
        self.pushed: list[str] = []         # 老路（push_ui，等回复进影子）
        self.now: list[str] = []            # 分段：前一段播完时推的
        self.files: list[str] = []

    def push_ui(self, sid):
        self.pushed.append(sid)
        return True

    def push_ui_now(self, sid):
        self.now.append(sid)

    def release_files(self, ids):
        self.files += list(ids)

    async def on_bot_speech(self, *a, **k):
        self.spoke = (a, k)


@pytest.fixture(autouse=True)
def _clean():
    card_timing.reset_for_tests()
    yield
    card_timing.reset_for_tests()


def _msg(speech):
    return UnifiedMessage(channel_type="feishu", user_id="u", content="x", reply=None,
                          metadata={"speech": speech, "turn_log": "log-1"} if speech else {})


class _VC:
    def __init__(self, route="player"):
        self.route, self.calls = route, []

    def say_route(self, text, fid="", **k):
        self.calls.append(dict(text=text, fid=fid, **k))
        return self.route

    def live_listeners(self):
        return {"livekit": True}


def _patch_vc(monkeypatch, vc):
    from closecrab.voice import bot_voice_client
    monkeypatch.setattr(bot_voice_client, "get_client", lambda: vc)


def _published(monkeypatch):
    """段文字推 App 走 `livekit_out.publish_reply_text`：记下顺序。"""
    from closecrab.voice import livekit_out
    got: list = []
    monkeypatch.setattr(livekit_out, "publish_reply_text",
                        lambda text, fid, source="voice", **k: got.append((fid, text, k)))
    return got


# ── 切段 ──────────────────────────────────────────────────────────────────

def test_dispatch_splits_at_show_cards_only(store):  # noqa: F811
    app = _App()
    core = _core([app])
    out, _ = core.dispatch_ui(REPLY, "u", timed=True)
    assert "ui-card" not in out and S1 in out and S2 in out and S3 in out      # 返回的整条正文（飞书用）不拆
    plan = core._take_held_cards("u")
    assert len(app.pushed) == 1 and app.pushed[0] not in [c.sid for c in plan.cards]   # checklist 照旧立刻推
    kinds = [type(x).__name__ for x in plan.items]
    assert kinds == ["str", "_HeldCard", "str", "_HeldCard", "str"]
    assert plan.items[0] == S1 and plan.items[2] == S2 and plan.items[4] == S3
    assert [c.att for c in plan.cards] == ["ls0001aa", "ls0002aa"] and app.now == []


def test_switch_off_or_not_voice_pushes_all_at_once(store):  # noqa: F811
    app = _App()
    core = _core([app])
    assert core.cards_timed(_msg("voice")) is True                             # 默认开
    assert core.cards_timed(_msg("summary")) is False and core.cards_timed(_msg(None)) is False
    core._card_sync = False
    assert core.cards_timed(_msg("voice")) is False
    core.dispatch_ui(REPLY, "u", timed=core.cards_timed(_msg("voice")))
    assert len(app.pushed) == 3 and core._take_held_cards("u") is None


# ── 分段念 ────────────────────────────────────────────────────────────────

def _speak(core, msg, result="整条"):
    return asyncio.new_event_loop().run_until_complete(core.speak_reply(msg, result))


def test_three_segments_each_own_fid_and_cards_between(store, monkeypatch):  # noqa: F811
    app = _App()
    core = _core([app])
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    pub = _published(monkeypatch)
    core.dispatch_ui(REPLY, "u", timed=True)
    assert _speak(core, _msg("voice")) == "player"
    # 三段各自交给播放器：各自的 fid，文字先不推，飞书进度卡只挂第一段
    assert [c["text"] for c in vc.calls] == [S1, S2, S3]
    fids = [c["fid"] for c in vc.calls]
    assert len(set(fids)) == 3 and all(fids)
    assert all(c["publish_text"] is False for c in vc.calls)
    assert [c["feishu_card"] for c in vc.calls] == [True, False, False]
    assert [c["display"] for c in vc.calls] == [S1, S2, S3]
    # 开始：只出段 1 的文字
    assert [p[0] for p in pub] == fids[:1] and app.now == []
    assert pub[0][2] == {"log": "log-1", "queued": True}
    # 段 1 播完：卡 1（先附件行）→ 段 2 的文字
    card_timing.finish(fids[0])
    assert app.files == ["ls0001aa"] and len(app.now) == 1 and [p[0] for p in pub] == fids[:2]
    card_timing.finish(fids[1])
    assert len(app.now) == 2 and [p[0] for p in pub] == fids
    card_timing.finish(fids[2])
    assert not card_timing._bound and len(app.pushed) == 1                   # checklist 只在开头推过一次


def test_skip_returns_rest_and_flushes_in_order(store, monkeypatch):  # noqa: F811
    app = _App()
    core = _core([app])
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    pub = _published(monkeypatch)
    core.dispatch_ui(REPLY, "u", timed=True)
    _speak(core, _msg("voice"))
    fids = [c["fid"] for c in vc.calls]
    assert card_timing.finish(fids[0], "跳过", stop=True) == fids[1:]          # 后面两段让播放器别再出声
    assert len(app.now) == 1 and [p[0] for p in pub] == fids[:2]
    card_timing.finish(fids[1], "这段不播了", stop=True)                        # 轮到时被丢：照样往下放
    card_timing.finish(fids[2], "这段不播了", stop=True)
    assert len(app.now) == 2 and [p[0] for p in pub] == fids and not card_timing._bound


def test_barge_in_out_of_order_finishes(store, monkeypatch):  # noqa: F811
    """barge-in 清队列时后面几段先 finish、当前段后 finish：按顺序等，当前段一结束一口气放完。"""
    app = _App()
    core = _core([app])
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    pub = _published(monkeypatch)
    core.dispatch_ui(REPLY, "u", timed=True)
    _speak(core, _msg("voice"))
    fids = [c["fid"] for c in vc.calls]
    card_timing.finish(fids[1], "打断，队列清空")
    card_timing.finish(fids[2], "打断，队列清空")
    assert app.now == [] and [p[0] for p in pub] == fids[:1]
    assert card_timing.finish(fids[0], "打断", stop=True) == []
    assert len(app.now) == 2 and [p[0] for p in pub] == fids


def test_max_hold_flushes(store, monkeypatch):  # noqa: F811
    app = _App()
    core = _core([app])
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    pub = _published(monkeypatch)
    monkeypatch.setattr(card_timing, "MAX_HOLD_S", 0.05)
    core.dispatch_ui(REPLY, "u", timed=True)
    _speak(core, _msg("voice"))
    import time
    time.sleep(0.3)
    assert len(app.now) == 2 and len(pub) == 3 and not card_timing._bound


def test_not_spoken_or_no_player_falls_back(store, monkeypatch):  # noqa: F811
    """不念（文字模式）/ 播放器没收下：卡片走老路一次推完，整段念一次。"""
    app = _App()
    core = _core([app])
    core.dispatch_ui(REPLY, "u", timed=True)
    assert _speak(core, _msg(None)) == ""
    assert len(app.pushed) == 3 and app.now == [] and app.files == ["ls0001aa", "ls0002aa"]
    app.pushed.clear()
    app.files.clear()
    vc = _VC(route="")
    _patch_vc(monkeypatch, vc)
    core.dispatch_ui(REPLY, "u", timed=True)
    assert _speak(core, _msg("voice"), "[warmly] 整条回复") == ""
    assert len(app.pushed) == 3 and app.now == [] and not card_timing._bound
    assert [c["text"] for c in vc.calls] == [S1, "[warmly] 整条回复"]          # 第一段没收下 → 退回整段念


def test_unclaimed_plan_expires(store, monkeypatch):  # noqa: F811
    app = _App()
    core = _core([app])
    monkeypatch.setattr(type(core), "_CARD_CLAIM_S", 0.02)

    async def go():
        core.dispatch_ui(REPLY, "u", timed=True)
        await asyncio.sleep(0.1)
    asyncio.new_event_loop().run_until_complete(go())
    assert len(app.pushed) == 3 and core._take_held_cards("u") is None


def test_adjacent_cards_and_trailing_card(store, monkeypatch):  # noqa: F811
    """两张卡挨着、卡在最后：空段不占 fid；卡片按顺序挂在前一段后面，最后一段播完一起出。飞书只收到一次「在播」。"""
    app = _App()
    core = _core([app])
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    pub = _published(monkeypatch)
    core.dispatch_ui(S1 + _show(1) + _show(2) + S3 + _show(3), "u", timed=True)
    _speak(core, _msg("voice"))
    fids = [c["fid"] for c in vc.calls]
    assert [c["text"] for c in vc.calls] == [S1, S3]
    assert app.spoke[1]["fid"] == fids[0]
    card_timing.finish(fids[0])
    assert len(app.now) == 2 and [p[0] for p in pub] == fids
    card_timing.finish(fids[1])
    assert len(app.now) == 3 and not card_timing._bound


# ── 播放器那一侧 ──────────────────────────────────────────────────────────

def test_sidecar_skip_marks_only_queued_rest(monkeypatch):
    import inspect
    from closecrab.voice import discord_voice_sidecar as dvs
    src = inspect.getsource(dvs._play_job)
    assert "_finish_cards(fid, \"合成失败\")" in src and "stop=bool(_tts_interrupted or stopped)" in src
    assert "stop=True" in inspect.getsource(dvs._drop_item)
    assert "_finish_cards(_it.fid" in inspect.getsource(dvs._drain_speak_queue)
    assert not hasattr(dvs, "_card_watch") and not hasattr(dvs, "_CARD_TICK_S")
    hit = []
    ch = card_timing.bind([card_timing.Step(emit=lambda f=f: hit.append(f), fid=f) for f in ("a", "b", "c")])
    card_timing.start(ch)
    q = asyncio.Queue()
    q.put_nowait(types.SimpleNamespace(fid="b"))
    monkeypatch.setattr(dvs, "_speak_queue", q)
    monkeypatch.setattr(dvs, "_skip_fids", {})
    dvs._finish_cards("a", "跳过", stop=True)
    assert set(dvs._skip_fids) == {"b"}                                       # c 不在队列里：不标（否则会挡住以后重播）
    assert hit == ["a", "b"]


def test_stream_speak_text_can_defer_text(monkeypatch):
    import inspect
    from closecrab.voice import discord_voice_sidecar as dvs
    src = inspect.getsource(dvs.stream_speak_text)
    assert "if publish_text:" in src and "feishu_card and" in src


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


# ── 真影子：顺序和附件行 ──────────────────────────────────────────────────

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


@pytest.fixture
def af_store(tmp_path, monkeypatch):
    from closecrab.voice import app_files as AF
    monkeypatch.setattr(AF, "FILES_ROOT", str(tmp_path / "files"))
    AF.configure("jarvis", start_pruner=False)
    yield tmp_path
    AF.configure("", start_pruner=False)


def test_shadow_order_seg_card_seg_card_seg(lk_env, room, shadow, af_store, tmp_path, monkeypatch):  # noqa: F811
    """影子里：段1、(附件1)、卡1、段2、(附件2)、卡2、段3 —— 各自的行 id / seq / oseq 按顺序；卡片在前一段播完时才推。
    中途打断（跳过段 2）：后面的文字、卡片、附件照样落影子。"""
    from closecrab.voice import app_files as AF
    from test_a2ui_livekit import _ui_texts
    from test_app_files import _jpeg
    env, _s = lk_env
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    figs = []
    for n in (1, 2):
        f = tmp_path / f"fig{n}.png"
        f.write_bytes(_jpeg(400, 300))
        figs.append(f)
    text = (S1 + f'\n<send-file id="ls0001aa" caption="图 1">{figs[0]}</send-file>\n' + _show(1) + "\n" + S2
            + f'\n<send-file id="ls0002aa" caption="图 2">{figs[1]}</send-file>\n' + _show(2) + "\n" + S3)
    msg = _msg("voice")

    async def go():
        out, _ = env.core.dispatch_ui(text, "u", timed=True)
        env.core.dispatch_send_files(out, "u")
        for _ in range(300):
            if AF.find_meta("ls0001aa") and AF.find_meta("ls0002aa"):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        return await env.core.speak_reply(msg, out)
    assert asyncio.run_coroutine_threadsafe(go(), env.loop).result(10) == "player"
    fids = [c["fid"] for c in vc.calls]
    assert len(fids) == 3
    assert not [x for x in shadow._lines if x["id"].startswith("ccf-")]        # 附件行等卡片
    assert [x["id"] for x in shadow._lines] == [f"ccr-{fids[0]}"] and _ui_texts(room) == []
    card_timing.finish(fids[0])
    assert len(_ui_texts(room)) == 1                                           # 段 1 播完：卡 1 推出
    assert card_timing.finish(fids[1], "跳过", stop=True) == [fids[2]]        # 跳过段 2
    card_timing.finish(fids[2], "这段不播了", stop=True)
    rows = shadow.latest()["lines"]
    ids = [r["id"] for r in rows]
    kinds = ["seg" if i.startswith("ccr-") else "card" if i.startswith("cck-") else "file" for i in ids]
    assert kinds == ["seg", "file", "card", "seg", "file", "card", "seg"]
    assert [i for i in ids if i.startswith("ccr-")] == [f"ccr-{f}" for f in fids]
    assert [r["oseq"] for r in rows] == sorted(r["oseq"] for r in rows) and len({r["oseq"] for r in rows}) == 7
    assert [r["atts"][0]["id"] for r in rows if r["id"].startswith("ccf-")] == ["ls0001aa", "ls0002aa"]
    assert [a["cc.sid"] for _, _, _, a in _ui_texts(room)] == [r["ui"]["sid"] for r in rows if r["id"].startswith("cck-")]
    texts = [r["text"] for r in rows if r["id"].startswith("ccr-")]
    assert "第一节" in texts[0] and "第二节" in texts[1] and "第三节" in texts[2]
    assert all("send-file" not in t for t in texts)
