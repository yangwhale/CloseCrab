#!/usr/bin/env python3
"""App 聊天框的服务端影子 + `cc.history` 补拉（2026-12-10）。

要钉住的：
  1. 影子记录：字段齐、文字截 10K、空的不记、同 id 再记覆盖并拿新 seq
  2. seq 单调：同一毫秒、时钟回拨、从 Firestore 读回老 seq 之后都只增不减
  3. RPC 分页：since_seq=0 给最近 limit 条；since_seq>0 只给更大的；limit 封顶 500；
     回包按字节预算截（`more` + `last_seq` 接着拉能拉全）；单行超预算截短标 `cut`
  4. Firestore 失败降级：写失败不挡 record / 显示、行留着下次写成；读回失败照样能答 RPC
  5. 保留：内存 2000 条 / 30 天；写时裁剪删多余的
  6. 接到显示出口上：`_publish_line` / `publish_reply_text`（没连上也记）/ App 打字 / App 语音

跑法：`python3 -m pytest -q test_app_chat_shadow.py` 或 `python3 test_app_chat_shadow.py`。
"""
from _src import source_of  # noqa: E402
import asyncio
import json
import os
import sys
import types

sys.path.insert(0, ".")
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.app import chat_shadow as S  # noqa: E402


# ── 假 Firestore（只实现影子用到的那几个调用） ─────────────────────────────

class _Doc:
    def __init__(self, store, path, did):
        self.store, self.path, self.id = store, path, did

    @property
    def reference(self):
        return self

    def to_dict(self):
        return dict(self.store.data[self.path][self.id])


class _Query:
    def __init__(self, store, path, ops=()):
        self.store, self.path, self.ops = store, path, list(ops)

    def order_by(self, field, direction=None):
        return _Query(self.store, self.path, self.ops + [("order", field, str(direction))])

    def limit(self, n):
        return _Query(self.store, self.path, self.ops + [("limit", n)])

    def offset(self, n):
        return _Query(self.store, self.path, self.ops + [("offset", n)])

    def where(self, field, op, value):
        assert op == "<"
        return _Query(self.store, self.path, self.ops + [("lt", field, value)])

    def stream(self):
        if self.store.fail_read:
            raise RuntimeError("firestore 读挂了")
        rows = list(self.store.data.get(self.path, {}).items())
        for op in self.ops:
            if op[0] == "order":
                rows.sort(key=lambda kv: kv[1][op[1]], reverse="DESC" in op[2].upper())
            elif op[0] == "lt":
                rows = [kv for kv in rows if kv[1][op[1]] < op[2]]
            elif op[0] == "offset":
                rows = rows[op[1]:]
            elif op[0] == "limit":
                rows = rows[:op[1]]
        return [_Doc(self.store, self.path, k) for k, _ in rows]


class _Coll(_Query):
    def document(self, did):
        return _DocRef(self.store, self.path + "/" + did)


class _DocRef:
    def __init__(self, store, path):
        self.store, self.path = store, path

    def collection(self, name):
        return _Coll(self.store, self.path + "/" + name)


class _Batch:
    def __init__(self, store):
        self.store, self.ops = store, []

    def set(self, ref, data):
        self.ops.append(("set", ref, dict(data)))

    def delete(self, ref):
        self.ops.append(("del", ref, None))

    def commit(self):
        if self.store.fail_write:
            raise RuntimeError("firestore 写挂了")
        for kind, ref, data in self.ops:
            if kind == "set":
                coll, did = ref.path.rsplit("/", 1)
                self.store.data.setdefault(coll, {})[did] = data
            else:
                self.store.data.get(ref.path, {}).pop(ref.id, None)
        self.store.commits += 1


class FakeDB:
    def __init__(self):
        self.data = {}        # 集合路径 → {doc id: dict}
        self.fail_write = False
        self.fail_read = False
        self.commits = 0

    def collection(self, name):
        return _Coll(self, name)

    def batch(self):
        return _Batch(self)

    def lines(self, bot="jarvis", room="jarvis"):
        return self.data.get(f"bots/{bot}/app_chat/{room}/lines", {})


class Clock:
    def __init__(self, t=1_765_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def _shadow(db=None, clock=None):
    db = db or FakeDB()
    return S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: db, clock=clock or Clock(),
                           start_thread=False), db


# ── 1. 记录 ───────────────────────────────────────────────────────────────

def test_record_fields_and_truncation():
    sh, _ = _shadow()
    r = sh.record("ccm-1", "bot", "inbox", "  " + "字" * 12000 + "  ", voice_ref="")
    assert set(r) == {"id", "ts", "side", "source", "text", "voice_ref", "seq", "oseq", "trev", "rrev", "spoken"}
    assert r["id"] == "ccm-1" and r["side"] == "bot" and r["source"] == "inbox"
    assert len(r["text"]) == S.TEXT_MAX
    assert sh.record("ccm-2", "bot", "inbox", "   ") is None
    assert sh.record("", "bot", "inbox", "x") is None
    v = sh.record("ccv-C1", "user", "voice", "打开灯", voice_ref="C1")
    assert v["voice_ref"] == "C1"


def test_unknown_side_and_source_are_normalised_not_raised():
    sh, _ = _shadow()
    r = sh.record("x-1", "weird", "zello", "hi")
    assert r["side"] == "bot" and r["source"] == "feishu"


def test_same_id_rerecord_replaces_and_gets_new_seq():
    sh, _ = _shadow()
    a = sh.record("ccr-f1", "bot", "voice", "第一版")
    b = sh.record("ccr-f1", "bot", "voice", "第二版")
    lines = sh.since(0)["lines"]
    assert [l["text"] for l in lines] == ["第二版"] and b["seq"] > a["seq"]


# ── 2. seq 单调 ───────────────────────────────────────────────────────────

def test_seq_monotonic_same_ms_and_clock_going_back():
    clk = Clock()
    sh, _ = _shadow(clock=clk)
    seqs = [sh.record(f"a{i}", "bot", "feishu", "x")["seq"] for i in range(5)]   # 同一毫秒
    clk.t -= 3600                                                                  # 时钟回拨一小时
    seqs.append(sh.record("b", "bot", "feishu", "x")["seq"])
    clk.t += 7200
    seqs.append(sh.record("c", "bot", "feishu", "x")["seq"])
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert seqs[0] == int(Clock().t * 1000)


def test_seq_stays_above_loaded_rows_after_restart():
    db = FakeDB()
    clk = Clock()
    old, _ = _shadow(db, clk)
    for i in range(3):
        old.record(f"m{i}", "bot", "feishu", f"老{i}")
    old.flush()
    top = max(r["seq"] for r in db.lines().values())
    clk.t -= 10        # 新进程起来时钟慢了 10 秒
    new, _ = _shadow(db, clk)
    assert new.load() == 3
    assert new.record("n", "bot", "feishu", "新")["seq"] > top
    assert [l["text"] for l in new.since(0)["lines"]] == ["老0", "老1", "老2", "新"]


# ── 3. 分页 ───────────────────────────────────────────────────────────────

def test_since_zero_gives_latest_limit_ascending():
    sh, _ = _shadow()
    for i in range(10):
        sh.record(f"m{i}", "bot", "feishu", f"行{i}")
    resp = sh.since(0, limit=3)
    assert [l["text"] for l in resp["lines"]] == ["行7", "行8", "行9"]
    assert resp["more"] is False and resp["last_seq"] == resp["head_seq"]


def test_since_seq_only_newer_and_paged():
    sh, _ = _shadow()
    rows = [sh.record(f"m{i}", "bot", "feishu", f"行{i}") for i in range(10)]
    resp = sh.since(rows[4]["seq"], limit=3)
    assert [l["text"] for l in resp["lines"]] == ["行5", "行6", "行7"] and resp["more"] is True
    resp2 = sh.since(resp["last_seq"], limit=3)
    assert [l["text"] for l in resp2["lines"]] == ["行8", "行9"] and resp2["more"] is False
    assert sh.since(rows[-1]["seq"])["lines"] == []
    assert sh.since(rows[-1]["seq"])["last_seq"] == rows[-1]["seq"]


def test_limit_capped_and_bad_args_tolerated():
    sh, _ = _shadow()
    for i in range(600):
        sh.record(f"m{i}", "bot", "feishu", "x")
    assert len(sh.since(0, limit=10_000, budget=10**9)["lines"]) == S.HISTORY_MAX_LIMIT
    assert len(sh.since("abc", limit="zz", budget=10**9)["lines"]) == S.HISTORY_DEFAULT_LIMIT


def test_byte_budget_pages_until_complete():
    sh, _ = _shadow()
    for i in range(200):
        sh.record(f"m{i}", "bot", "feishu", f"第{i}行 " + "汉字" * 100)
    got, since, pages = [], 0, 0
    while True:
        resp = sh.since(since, limit=200)
        assert len(S._dumps(resp).encode("utf-8")) <= S.HISTORY_BYTES_BUDGET
        got += resp["lines"]
        since = resp["last_seq"]
        pages += 1
        if not resp["more"]:
            break
    assert pages > 1 and [l["id"] for l in got] == [f"m{i}" for i in range(200)]


def test_single_oversized_line_is_cut_to_fit():
    sh, _ = _shadow()
    sh.record("big", "bot", "inbox", "长" * 9000)        # 27 KB UTF-8，比 RPC 上限还大
    sh.record("small", "bot", "inbox", "短")
    resp = sh.since(0)
    assert len(S._dumps(resp).encode("utf-8")) <= S.HISTORY_BYTES_BUDGET
    assert resp["lines"][0]["id"] == "big" and resp["lines"][0]["cut"] is True
    assert 1000 < len(resp["lines"][0]["text"]) < 9000 and resp["more"] is True
    assert sh.since(resp["last_seq"])["lines"][0]["id"] == "small"


# ── 4. Firestore 失败降级 ─────────────────────────────────────────────────

def test_write_failure_keeps_rows_and_retries():
    sh, db = _shadow()
    db.fail_write = True
    sh.record("m1", "bot", "feishu", "一")
    assert sh.flush() == 0                       # 失败：只 log
    assert sh.since(0)["lines"][0]["text"] == "一"   # 显示 / RPC 不受影响
    db.fail_write = False
    sh.record("m2", "bot", "feishu", "二")
    assert sh.flush() == 2
    assert set(db.lines()) == {"m1", "m2"}
    assert db.lines()["m1"]["text"] == "一" and isinstance(db.lines()["m1"]["seq"], int)


def test_db_factory_failure_does_not_raise():
    def boom():
        raise RuntimeError("没凭据")
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=boom, clock=Clock(), start_thread=False)
    sh.record("m1", "bot", "feishu", "一")
    assert sh.flush() == 0 and sh.load() == 0 and sh.prune() == 0
    assert sh.wait_loaded(0) is True             # 读回失败也算加载完（RPC 不用干等）
    assert len(sh.since(0)["lines"]) == 1


def test_read_failure_still_answers_from_memory():
    db = FakeDB()
    db.fail_read = True
    sh, _ = _shadow(db)
    sh.record("m1", "bot", "feishu", "一")
    assert sh.load() == 0 and sh.since(0)["lines"][0]["id"] == "m1"


def test_path_is_bots_bot_app_chat_room_lines():
    db = FakeDB()
    sh = S.AppChatShadow("bunny", "testroom", db_factory=lambda: db, clock=Clock(), start_thread=False)
    sh.record("ccn-1", "notice", "inbox", "📬 tommy 回报")
    sh.flush()
    assert list(db.data) == ["bots/bunny/app_chat/testroom/lines"]


# ── 5. 保留 ───────────────────────────────────────────────────────────────

def test_memory_keeps_2000_and_30_days():
    clk = Clock()
    sh, _ = _shadow(clock=clk)
    sh.record("ancient", "bot", "feishu", "老")
    clk.t += 31 * 86400
    for i in range(S.KEEP_MAX + 5):
        sh.record(f"m{i}", "bot", "feishu", "x")
    ids = [l["id"] for l in sh.since(0, limit=500, budget=10**9)["lines"]]
    assert "ancient" not in ids
    assert len(sh._lines) == S.KEEP_MAX and sh._lines[0]["id"] == "m5"


def test_prune_deletes_beyond_keep_and_older_than_30_days(monkeypatch):
    monkeypatch.setattr(S, "KEEP_MAX", 5)
    clk = Clock()
    db = FakeDB()
    sh, _ = _shadow(db, clk)
    sh.record("old", "bot", "feishu", "老")
    sh.flush()
    clk.t += 31 * 86400
    for i in range(7):
        sh.record(f"m{i}", "bot", "feishu", "x")
    sh.flush()
    sh.prune()
    assert sorted(db.lines()) == [f"m{i}" for i in range(2, 7)]


# ── 6. RPC ───────────────────────────────────────────────────────────────

class _FakeRoom:
    def __init__(self):
        self.methods = {}
        self.local_participant = types.SimpleNamespace(register_rpc_method=self._reg)

    def _reg(self, name, fn):
        self.methods[name] = fn


def _call(fn, payload):
    return json.loads(asyncio.run(fn(types.SimpleNamespace(payload=payload, caller_identity="app"))))


def test_history_rpc_registered_and_answers(monkeypatch):
    sh, _ = _shadow()
    sh._loaded.set()
    monkeypatch.setattr(S, "_shadow", sh)
    for i in range(5):
        sh.record(f"m{i}", "bot", "feishu", f"行{i}")
    room = _FakeRoom()
    S.register_history_rpc(room)
    fn = room.methods["cc.history"]
    resp = _call(fn, json.dumps({"since_seq": sh._lines[1]["seq"], "limit": 2}))
    assert resp["ok"] and [l["text"] for l in resp["lines"]] == ["行2", "行3"] and resp["more"]
    assert [l["text"] for l in _call(fn, "")["lines"]] == [f"行{i}" for i in range(5)]
    assert _call(fn, "not json")["ok"] is True
    assert _call(fn, "[1,2]")["ok"] is True


def test_history_rpc_without_shadow(monkeypatch):
    monkeypatch.setattr(S, "_shadow", None)
    room = _FakeRoom()
    S.register_history_rpc(room)
    resp = _call(room.methods["cc.history"], "{}")
    assert resp["ok"] is False and resp["lines"] == []


def test_history_rpc_waits_for_load(monkeypatch):
    """启动加载没完成时 RPC 先等它：否则 App 先拿到新行、seq 推到最新，老行永远补不出来。"""
    db = FakeDB()
    old, _ = _shadow(db)
    old.record("old1", "bot", "feishu", "老")
    old.flush()
    sh, _ = _shadow(db)
    monkeypatch.setattr(S, "_shadow", sh)
    sh.record("new1", "bot", "feishu", "新")

    def _late_load(timeout):
        sh.load()
        return True
    monkeypatch.setattr(sh, "wait_loaded", _late_load)
    room = _FakeRoom()
    S.register_history_rpc(room)
    resp = _call(room.methods["cc.history"], "{}")
    assert [l["id"] for l in resp["lines"]] == ["old1", "new1"]


def test_module_record_is_noop_when_not_configured(monkeypatch):
    monkeypatch.setattr(S, "_shadow", None)
    assert S.record("x", "bot", "feishu", "hi") is None


# ── 7. 接在显示出口上 ─────────────────────────────────────────────────────

@pytest.fixture
def shadow(monkeypatch):
    sh, _ = _shadow()
    monkeypatch.setattr(S, "_shadow", sh)
    return sh


def test_publish_line_records_with_side_from_prefix(shadow, monkeypatch):
    from closecrab.channels.app import publish as LPub, voice_in as LV
    from closecrab.livekit import room as lk_room
    monkeypatch.setattr(lk_room, "run_in_room", lambda fn: False)       # 没连上
    LPub._publish_line("💬 飞书：喂", "ccu-1", source="feishu")
    LPub._publish_line("好的", "ccm-2", source="inbox")
    LPub._publish_line("📬 tommy 回报", "ccn-3", source="inbox")
    got = [(l["id"], l["side"], l["source"]) for l in shadow.since(0)["lines"]]
    assert got == [("ccu-1", "user", "feishu"), ("ccm-2", "bot", "inbox"), ("ccn-3", "notice", "inbox")]


def test_publish_reply_text_records_even_when_not_connected(shadow, monkeypatch):
    from closecrab.app import reply_text
    from closecrab.livekit import state as lk_state
    monkeypatch.setattr(lk_state, "_connected", False)
    reply_text.publish_reply_text("[casually] 搞定了", "f123")
    reply_text.publish_reply_text("[casually] 文字那轮", "f124", source="app")
    lines = shadow.since(0)["lines"]
    assert [(l["id"], l["side"], l["source"], l["text"]) for l in lines] == [
        ("ccr-f123", "bot", "voice", "搞定了"), ("ccr-f124", "bot", "app", "文字那轮")]


def test_sidecar_publishes_reply_text_regardless_of_livekit_outlet():
    """播放器收下回复时 LiveKit 这一路不在线也要调 publish_reply_text（先记影子）。
    2026-12-14 起在 `_publish_reply_text_now`（收下那一刻）调，不再在 `_do_speak` 开播时调。"""
    src = source_of("closecrab.voice.discord_voice_sidecar")
    i = src.index("reply_text.publish_reply_text(text, fid, log=turn_log, queued=True, spoken=True)")
    assert 'if not fid:\n        return' in src[i - 300:i]
    assert 'outs["livekit"]:\n        try:\n            from ..app import reply_text' not in src


def test_app_text_and_voice_recorded_on_receive(shadow):
    from closecrab.channels.app import publish as LPub, voice_in as LV
    from _livekit_harness import GOOD, ByteReader, Env, FakeSTT, TextReader
    env = Env(stt=FakeSTT(text="打开灯"))
    try:
        LV._archive_app_voice, orig_arch = (lambda p, root=None, keep=None: None), LV._archive_app_voice
        LV.archive_voice_corpus, orig_corpus = (lambda p: None), LV.archive_voice_corpus
        try:
            assert asyncio.run(env.lk._deliver_chat(TextReader("几点了", "S9"), GOOD)) is True
            assert asyncio.run(env.lk._deliver_voice(ByteReader(b"\x00" * 2000, sid="CLIP7"), GOOD)) is True
            assert env.wait(lambda: len(shadow._lines) >= 2)
        finally:
            LV._archive_app_voice, LV.archive_voice_corpus = orig_arch, orig_corpus
        by_id = {l["id"]: l for l in shadow._lines}
        assert by_id["cca-S9"]["side"] == "user" and by_id["cca-S9"]["source"] == "app"
        assert by_id["cca-S9"]["text"] == "几点了"
        v = by_id["ccv-CLIP7"]
        assert v["source"] == "voice" and v["voice_ref"] == "CLIP7" and v["text"] == "打开灯"
    finally:
        env.close()


def test_configure_is_idempotent_per_room(monkeypatch):
    monkeypatch.setattr(S, "_shadow", None)
    db = FakeDB()
    try:
        a = S.configure("jarvis", "jarvis", db_factory=lambda: db, start_thread=False)
        assert S.configure("jarvis", "jarvis") is a
        b = S.configure("jarvis", "other", db_factory=lambda: db, start_thread=False)
        assert b is not a and S.get() is b
    finally:
        S.reset()


if __name__ == "__main__":
    sys.exit(pytest.main(["-q", __file__]))
