"""讲课投屏分段（2026-12-29 Chris 20:24：一段讲稿里插了两张卡就是两节，拆开依次发）。

- 回复带 2 张 show 卡 → 3 段：每段各自一个 fid、各自交给播放器（文字先不推），影子顺序「段1、卡1、段2、卡2、段3」
- 卡 k 在段 k 播完时推（跟着它的配套附件行），段 k+1 的文字紧跟其后
- 跳过 / 停止：后面还排着的段标成跳过；它们的文字、卡片、附件照样按顺序落影子、推 App
- 开关关 / 不念 / 没进播放器：整段一个气泡，卡片一次推完（老行为）；文字通道（飞书）不拆
- `/cardsync on|off|status`：切开关、写回 Firestore
- 21:34 起：一张卡 ＝ 一节的**开头**（第一张卡之前是前言段）；前言为空时卡在第一段交给播放器之前就推；
  这一节 TTS 合成完，录音存进 App 附件仓库、卡片原地更新加 AudioPlayer（`cc-file://au-<fid>`），cc.history 也带着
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
    from closecrab.bot import voice_client as bot_voice_client
    monkeypatch.setattr(bot_voice_client, "get_client", lambda: vc)


def _published(monkeypatch):
    """段文字推 App 走 `app.reply_text.publish_reply_text`：记下顺序。"""
    from closecrab.app import reply_text
    got: list = []
    monkeypatch.setattr(reply_text, "publish_reply_text",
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
    assert pub[0][2] == {"log": "log-1", "queued": True, "spoken": True}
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
    from closecrab.playback import speak_queue
    src = inspect.getsource(speak_queue._play_job)
    assert "_finish_cards(fid, \"合成失败\")" in src and "stop=bool(_tts_interrupted or stopped)" in src
    assert "stop=True" in inspect.getsource(speak_queue._drop_item)
    assert "_finish_cards(_it.fid" in inspect.getsource(speak_queue._drain_speak_queue)
    assert not hasattr(speak_queue, "_card_watch") and not hasattr(speak_queue, "_CARD_TICK_S")
    hit = []
    ch = card_timing.bind([card_timing.Step(emit=lambda f=f: hit.append(f), fid=f) for f in ("a", "b", "c")])
    card_timing.start(ch)
    q = asyncio.Queue()
    q.put_nowait(types.SimpleNamespace(fid="b"))
    monkeypatch.setattr(speak_queue, "_speak_queue", q)
    monkeypatch.setattr(speak_queue, "_skip_fids", {})
    speak_queue._finish_cards("a", "跳过", stop=True)
    assert set(speak_queue._skip_fids) == {"b"}                                       # c 不在队列里：不标（否则会挡住以后重播）
    assert hit == ["a", "b"]


def test_stream_speak_text_can_defer_text(monkeypatch):
    import inspect
    from closecrab.playback import speak_queue
    src = inspect.getsource(speak_queue.stream_speak_text)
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
    from closecrab.app import card_push as app_ui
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


def test_shadow_order_seg_card_seg_card_seg(lk_env, room, shadow, af_store, tmp_path, monkeypatch):  # noqa: F811
    """影子里：段1、(附件1)、卡1、段2、(附件2)、卡2、段3 —— 各自的行 id / seq / oseq 按顺序；卡片在前一段播完时才推。
    中途打断（跳过段 2）：后面的文字、卡片、附件照样落影子。"""
    from closecrab.app import files as AF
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
        out = env.core.dispatch_send_files(out, "u")
        assert "📎" not in out and "fig1.png" not in out and "fig2.png" not in out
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
    assert all("send-file" not in t and "📎" not in t for t in texts)


def test_clean_segment_hides_card_file_and_keeps_failure(tmp_path):
    from closecrab.bot.botcore import BotCore
    from test_app_files import _jpeg
    fig = tmp_path / "fig.png"
    other = tmp_path / "other.png"
    fig.write_bytes(_jpeg(20, 20))
    other.write_bytes(_jpeg(20, 20))
    raw = (f"讲解\n<send-file id=\"ls0001aa\">{fig}</send-file>\n"
           f"<send-file id=\"lsbad\">{tmp_path}/nope.png</send-file>\n"
           f"<send-file>{other}</send-file>")
    cleaned = BotCore._clean_segment(raw, hide_ids={"ls0001aa", "lsbad"})
    assert "fig.png" not in cleaned
    assert "⚠️ 没发 nope.png：文件不存在" in cleaned
    assert "📎 已发到 App：other.png" in cleaned


def test_segments_drop_sent_and_keep_warning_in_display(store, tmp_path, monkeypatch):  # noqa: F811
    from test_app_files import _jpeg
    fig = tmp_path / "fig.png"
    other = tmp_path / "other.png"
    fig.write_bytes(_jpeg(20, 20))
    other.write_bytes(_jpeg(20, 20))
    app = _App()
    core = _core([app])
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    pub = _published(monkeypatch)
    reply = (S1 + f'\n<send-file id="ls0001aa">{fig}</send-file>\n'
             + _show(1) + f'\n<send-file>{other}</send-file>\n'
             + _show(2) + f'\n<send-file>{tmp_path}/bad.png</send-file>\n' + S2)
    out, _ = core.dispatch_ui(reply, "u", timed=True)
    assert _speak(core, _msg("voice"), out) == "player"
    fids = [c["fid"] for c in vc.calls]
    assert len(fids) == 2
    assert "📎" not in vc.calls[0]["display"] and "📎" not in vc.calls[1]["display"]
    assert "⚠️ 没发 bad.png：文件不存在" in vc.calls[1]["display"]
    card_timing.finish(fids[0])
    card_timing.finish(fids[1])
    assert len(pub) == 2 and all("📎" not in t for _, t, _ in pub)



# ── 一张卡 ＝ 一节的开头，卡里挂这一节的录音（2026-12-29 21:34）──────────────────────────

PRE = "[warmly] 前言先说两句，今天讲两张图，咱们一张一张看，慢慢来。"
PCM = b"\x00\x01" * 48000            # 0.25 秒 48k 立体声 s16


def _wait(cond, t=10.0):
    import time
    end = time.monotonic() + t
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _aud(msgs):
    """快照里的 AudioPlayer 组件（没有返回 None）。"""
    for m in msgs:
        body = m.get("createSurface") or m.get("updateComponents") or {}
        for c in body.get("components") or []:
            if c.get("component") == "AudioPlayer":
                return c
    return None


def _lecture(env, vc, tmp_path, text):
    from closecrab.app import files as AF
    msg = _msg("voice")

    async def go():
        out, _ = env.core.dispatch_ui(text, "u", timed=True)
        out = env.core.dispatch_send_files(out, "u")
        assert "📎" not in out and "fig1.png" not in out and "fig2.png" not in out
        for _ in range(300):
            if all(AF.find_meta(a) for a in ("ls0001aa", "ls0002aa") if a in text):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        return await env.core.speak_reply(msg, out)
    assert asyncio.run_coroutine_threadsafe(go(), env.loop).result(10) == "player"
    return [c["fid"] for c in vc.calls]


def _figs(tmp_path):
    from test_app_files import _jpeg
    out = []
    for n in (1, 2):
        f = tmp_path / f"fig{n}.png"
        f.write_bytes(_jpeg(400, 300))
        out.append(f)
    return out


def _sec_text(figs, pre=PRE):
    return (pre + f'\n<send-file id="ls0001aa" caption="图 1">{figs[0]}</send-file>\n' + _show(1) + "\n" + S1
            + f'\n<send-file id="ls0002aa" caption="图 2">{figs[1]}</send-file>\n' + _show(2) + "\n" + S2)


def test_card_at_section_start_shadow_order(lk_env, room, shadow, af_store, tmp_path, monkeypatch):  # noqa: F811
    """前言、卡1、段1、卡2、段2：卡片在它那一节开讲之前推出；前言段在最前面、不带卡。"""
    from test_a2ui_livekit import _ui_texts
    env, _s = lk_env
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    fids = _lecture(env, vc, tmp_path, _sec_text(_figs(tmp_path)))
    assert [c["text"] for c in vc.calls] == [PRE, S1, S2] and _ui_texts(room) == []
    card_timing.finish(fids[0])                                                # 前言念完 → 卡 1 → 第 1 节的文字
    rows = shadow.latest()["lines"]
    assert [r["id"][:4] for r in rows] == ["ccr-", "ccf-", "cck-", "ccr-"] and rows[-1]["id"] == f"ccr-{fids[1]}"
    card_timing.finish(fids[1])
    card_timing.finish(fids[2])
    rows = shadow.latest()["lines"]
    kinds = ["seg" if r["id"].startswith("ccr-") else "card" if r["id"].startswith("cck-") else "file" for r in rows]
    assert kinds == ["seg", "file", "card", "seg", "file", "card", "seg"]
    assert [r["id"] for r in rows if r["id"].startswith("ccr-")] == [f"ccr-{f}" for f in fids]
    assert "前言" in rows[0]["text"] and "第一节" in rows[3]["text"] and "第二节" in rows[6]["text"]


def test_no_preface_card_goes_out_before_first_section(lk_env, room, shadow, af_store, tmp_path, monkeypatch):  # noqa: F811
    """没有前言（回复以卡开头）：卡 1 在第一段交给播放器之前就推了 —— 先出图，再开始讲。"""
    from test_a2ui_livekit import _ui_texts
    env, _s = lk_env
    order = []
    vc = _VC()
    real = vc.say_route
    vc.say_route = lambda text, fid="", **k: (order.append(("say", len(_ui_texts(room)))), real(text, fid, **k))[1]
    _patch_vc(monkeypatch, vc)
    fids = _lecture(env, vc, tmp_path, _sec_text(_figs(tmp_path), pre=""))
    assert [c["text"] for c in vc.calls] == [S1, S2]
    assert order[0] == ("say", 1)                                              # 交给播放器时卡 1 已经推了
    rows = shadow.latest()["lines"]
    assert [r["id"][:4] for r in rows] == ["ccf-", "cck-", "ccr-"] and rows[-1]["id"] == f"ccr-{fids[0]}"


def test_section_audio_attaches_into_card(lk_env, room, shadow, af_store, tmp_path, monkeypatch):  # noqa: F811
    """这一节合成完：录音进 App 附件仓库（id 由 fid 派生）、卡片原地更新（同一个 surface、同一行、oseq 不变），
    带 AudioPlayer ＋ cc-file，过 STRICT；还没推的卡（第 2 节提前合成好了）推的时候直接带着。cc.history 也带着。"""
    from closecrab.bot.lecture import card_audio_id
    from closecrab.ui import a2ui
    from closecrab.app import files as AF
    from test_a2ui_livekit import _ui_texts
    env, store_ = lk_env
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    fids = _lecture(env, vc, tmp_path, _sec_text(_figs(tmp_path)))
    assert card_timing.wants_audio(fids[1]) and card_timing.wants_audio(fids[2])
    assert not card_timing.wants_audio(fids[0])                               # 前言段不带卡、不挂录音
    card_timing.finish(fids[0])                                                # 卡 1 推出（只有图）
    ui = _ui_texts(room)
    assert len(ui) == 1 and _aud(json.loads(ui[0][1])) is None
    sid1, line1 = ui[0][3]["cc.sid"], ui[0][3]["lk.segment_id"]
    before = shadow.get_line(line1)
    # 第 1 节合成完 → 卡 1 原地更新
    assert card_timing.audio_ready(fids[1], PCM) is True
    assert _wait(lambda: len(_ui_texts(room)) == 2)
    topic, body, _dest, attrs = _ui_texts(room)[1]
    msgs = json.loads(body)
    aid = card_audio_id(fids[1])
    assert attrs["cc.sid"] == sid1 and attrs["lk.segment_id"] == line1
    assert a2ui.validate(msgs) is None
    ap = _aud(msgs)
    assert ap and ap["url"] == f"cc-file://{aid}" and ap["description"] == "图 1"
    meta = AF.find_meta(aid)
    assert meta and meta["name"].endswith(".m4a") and meta["size"] > 0
    after = shadow.get_line(line1)
    assert after["oseq"] == before["oseq"] and after["trev"] > before["trev"] and _aud(after["ui"]["msgs"])
    assert store_.get(sid1).spec["data"]["audio"] == f"cc-file://{aid}"
    # 第 2 节提前合成好（卡 2 还没推）：不额外推，等卡 2 推的时候直接带着
    assert card_timing.audio_ready(fids[2], PCM) is True
    sid2 = [c for c in store_._entries if c != sid1][0]
    assert _wait(lambda: "audio" in store_.get(sid2).spec["data"])
    assert len(_ui_texts(room)) == 2
    card_timing.finish(fids[1])
    ui = _ui_texts(room)
    assert len(ui) == 3 and ui[2][3]["cc.sid"] == sid2 and _aud(json.loads(ui[2][1]))["url"] == \
        f"cc-file://{card_audio_id(fids[2])}"
    # cc.history（since / latest）回放带着录音
    hist = {r["id"]: r for r in shadow.since(0)["lines"]}
    cards_ = [r for r in shadow.latest()["lines"] if r["id"].startswith("cck-")]
    assert len(cards_) == 2 and all(_aud(hist[r["id"]]["ui"]["msgs"]) for r in cards_)
    # 只认第一次
    assert card_timing.audio_ready(fids[1], PCM) is False


def test_synth_failure_card_keeps_only_image(lk_env, room, shadow, af_store, tmp_path, monkeypatch):  # noqa: F811
    """没合成出来（从来不调 audio_ready）/ 编码失败：卡里只有图，不报错；被跳过的节音频合成了照样挂进卡里。"""
    from closecrab.app import reply_audio
    from test_a2ui_livekit import _ui_texts
    env, store_ = lk_env
    vc = _VC()
    _patch_vc(monkeypatch, vc)
    fids = _lecture(env, vc, tmp_path, _sec_text(_figs(tmp_path)))
    card_timing.finish(fids[0])
    assert card_timing.finish(fids[1], "跳过", stop=True) == [fids[2]]        # 跳过第 1 节 → 第 2 节也不出声
    card_timing.finish(fids[2], "这段不播了", stop=True)
    ui = _ui_texts(room)
    assert len(ui) == 2 and all(_aud(json.loads(b)) is None for _, b, _, _ in ui)
    # 第 1 节编码失败：卡还是只有图
    real_enc = reply_audio._encode_reply_m4a_bytes
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a_bytes", lambda pcm: None)
    assert card_timing.audio_ready(fids[1], PCM) is True
    import time
    time.sleep(0.3)
    assert len(_ui_texts(room)) == 2
    assert all("audio" not in e.spec["data"] for e in store_._entries.values())
    # 第 2 节被跳过、没播，但合成好了：照样挂进卡里（原地更新）
    monkeypatch.setattr(reply_audio, "_encode_reply_m4a_bytes", real_enc)
    assert card_timing.audio_ready(fids[2], PCM) is True
    assert _wait(lambda: len(_ui_texts(room)) == 3)
    assert _aud(json.loads(_ui_texts(room)[2][1])) is not None and _ui_texts(room)[2][3]["cc.sid"] == ui[1][3]["cc.sid"]


def test_switch_off_no_audio_slots(store, monkeypatch):  # noqa: F811
    """开关关 / 不念：老行为，不登记任何录音；播放器没收下第一段：登记的也撤掉。"""
    app = _App()
    core = _core([app])
    core._card_sync = False
    core.dispatch_ui(PRE + _show(1) + S1, "u", timed=core.cards_timed(_msg("voice")))
    assert len(app.pushed) == 1 and core._take_held_cards("u") is None and not card_timing._audio
    core._card_sync = True
    vc = _VC(route="")
    _patch_vc(monkeypatch, vc)
    core.dispatch_ui(PRE + _show(1) + S1, "u", timed=True)
    assert _speak(core, _msg("voice"), "[warmly] 整条回复") == ""
    assert not card_timing._audio and not card_timing._bound


def test_show_template_optional_audio(store):  # noqa: F811
    """show 模板：audio 可选、只收 cc-file://；补进去后快照带 AudioPlayer 且过 STRICT。"""
    from closecrab.ui import a2ui, cards
    c = cards.parse({"template": "show", "data": {"kind": "image", "title": "图 1", "src": "cc-file://ls0001aa"}})
    assert "audio" not in c.data and _aud(cards.build_messages("ccui_x", c)) is None
    bad = cards.parse({"template": "show", "data": {"kind": "image", "title": "图 1", "src": "cc-file://ls0001aa",
                                                    "audio": "https://example.com/a.mp3"}})
    assert "audio" not in bad.data
    sid = store.create_ui_card(c)
    seq = store.get(sid).seq
    assert store.update_card_data(sid, {"audio": "cc-file://au-1", "audio_desc": "图 1"}) is not None
    assert store.get(sid).seq == seq + 1
    msgs, _meta = store.snapshot(sid)
    assert a2ui.validate(msgs) is None and _aud(msgs)["url"] == "cc-file://au-1"
    assert store.update_card_data(sid, {"audio": "cc-file://au-1", "audio_desc": "图 1"}) is None   # 没变化
    t = cards.parse({"template": "show", "data": {"kind": "table", "title": "表", "columns": ["a"], "rows": [["1"]],
                                                  "audio": "cc-file://au-2"}})
    assert a2ui.validate(cards.build_messages("ccui_t", t)) is None and _aud(cards.build_messages("ccui_t", t))


def test_sidecar_hands_section_audio_to_card(monkeypatch):
    """播放器侧：合成完整（流水线 / 补完 / 老路）都交给 card_timing；没卡在等就不取 PCM。"""
    import inspect
    from closecrab.playback import speak_queue
    assert "_card_audio(job.fid, job.pcm)" in inspect.getsource(speak_queue._on_synth_done)
    got, pulled = [], []
    card_timing.want_audio("f1", lambda pcm: got.append(pcm))
    speak_queue._card_audio("f2", lambda: pulled.append(1) or b"x")
    assert pulled == []
    speak_queue._card_audio("f1", lambda: b"pcm")
    assert _wait(lambda: got == [b"pcm"]) and not card_timing.wants_audio("f1")
