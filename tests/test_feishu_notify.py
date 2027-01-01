#!/usr/bin/env python3
"""「只通知、不触发 turn」的消息对等显示（`scripts/feishu-notify.py` → 在跑的 bot → 飞书 ＋ App，2026-12-10）。

要钉住的：
  1. 脚本交接：bot 认领了就不再直发；6 秒没人认领 → 比较交换收回 → 直发；收回那一刻 bot 刚认领 → 交给 bot（不发两遍）；
     写文档失败 → 直发（通知不能丢）
  2. inbox listener：notify_only 消息只交给 notify handler、**不进普通 inbox handler**（那条会跑 LLM）；
     没设 notify handler 不认领（留给脚本兜底）；认领不到（脚本已收回）不处理
  3. 飞书通道：照脚本原样发飞书（同收件人、同 card/plain）＋ notice 扇给其他通道 ＋ mark_done；飞书失败 App 照样显示
  4. 消息体：卡片 / 表格 / 纯文本跟脚本原来一致
  5. 接线：脚本只在「纯文字、默认收件人、没 --direct」时交给 bot；飞书通道挂了 notify handler；§11 说明更新

跑法：`python3 -m pytest -q test_feishu_notify.py`。不连 Firestore、不调飞书。
"""
from _src import source_of  # noqa: E402
import asyncio
import json
import sys
import types

sys.path.insert(0, ".")

import pytest  # noqa: E402

from closecrab.infra import feishu_notify as FN  # noqa: E402


# ── 1. 脚本交接 ──────────────────────────────────────────────────────────

class _Snap:
    def __init__(self, d):
        self._d = d
        self.exists = d is not None

    def to_dict(self):
        return dict(self._d) if self._d else None


class _Ref:
    def __init__(self, store, on_get=None):
        self.store, self.on_get, self.gets = store, on_get, 0

    def get(self):
        self.gets += 1
        if self.on_get:
            self.on_get(self)
        return _Snap(self.store)


class _DB:
    def __init__(self, on_get=None, add_fails=False):
        self.doc = None
        self.ref = None
        self.on_get, self.add_fails = on_get, add_fails

    def collection(self, name):
        assert name == "messages"
        return self

    def add(self, data):
        if self.add_fails:
            raise RuntimeError("firestore 挂了")
        self.doc = dict(data)
        self.written = dict(data)            # 写进去那一刻的样子（doc 之后会被「bot」改）
        self.ref = _Ref(self.doc, self.on_get)
        return None, self.ref


def _cas(db, ref, expect, new):
    if ref.store.get("status") != expect:
        return False
    ref.store.update(new)
    return True


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _handoff(db, **kw):
    clk = _Clock()
    return FN.handoff_to_bot(db, "jarvis", "qwen38b", "跑到第 2 步了", "ou_owner", "open_id",
                             cas=kw.pop("cas", _cas), sleep=clk.sleep, clock=clk, **kw)


def test_doc_fields():
    db = _DB(on_get=lambda r: r.store.update(status="processing"))
    assert _handoff(db, card=True) is True
    d = db.written
    assert d["to"] == "jarvis" and d["from"] == "qwen38b" and d["instruction"] == "跑到第 2 步了"
    assert d["status"] == "pending" and d["notify_only"] is True
    assert (d["notify_to"], d["notify_id_type"], d["notify_card"], d["notify_plain"]) == ("ou_owner", "open_id", True, False)


def test_bot_claims_then_script_does_nothing():
    db = _DB(on_get=lambda r: r.store.update(status="processing") if r.gets >= 3 else None)
    calls = []
    assert _handoff(db, cas=lambda *a: calls.append(a) or True) is True
    assert calls == []                       # bot 接了，脚本不收回


def test_nobody_claims_script_takes_back_and_sends():
    db = _DB()
    assert _handoff(db) is False
    assert db.doc["status"] == "done" and db.doc["result"].startswith("fallback")
    assert db.ref.gets >= int(FN.HANDOFF_WAIT / FN.HANDOFF_POLL)    # 真等满了才收回


def test_race_bot_claims_at_the_deadline_no_double_send():
    db = _DB()

    def cas_lost(db_, ref, expect, new):     # 收回那一刻 bot 刚认领
        ref.store["status"] = "processing"
        return _cas(db_, ref, expect, new)
    assert _handoff(db, cas=cas_lost) is True
    assert db.doc["status"] == "processing"


def test_write_failure_falls_back_to_direct():
    assert _handoff(_DB(add_fails=True)) is False


def test_get_errors_keep_waiting_then_take_back():
    db = _DB()

    def boom(r):
        raise RuntimeError("读挂了")
    db.on_get = boom
    assert _handoff(db) is False and db.doc["status"] == "done"


# ── 2. inbox listener ────────────────────────────────────────────────────

def _inbox(notify=True, cas_ok=True, monkeypatch=None):
    from closecrab.infra import firestore_inbox as FI
    ib = FI.FirestoreInbox.__new__(FI.FirestoreInbox)
    ib._bot_name = "jarvis"
    ib._database = "closecrab"
    ib._db = object()
    updates = []
    ib._messages = types.SimpleNamespace(document=lambda did: types.SimpleNamespace(
        update=lambda d: updates.append((did, d))))
    ib._processed_docs = FI.collections.deque(maxlen=100)
    ib._handler_sig_cache = None
    got = {"msg": [], "notify": [], "done": []}

    async def on_msg(*a, **k):
        got["msg"].append(a)

    async def on_notify(from_bot, text, doc_id, **k):
        got["notify"].append((from_bot, text, doc_id, k))
    ib._on_message = on_msg
    ib._on_notify = on_notify if notify else None
    ib.mark_done = lambda did, r: got["done"].append((did, r))
    loop = asyncio.new_event_loop()
    ib._loop = loop
    monkeypatch.setattr(FI, "cas_status", lambda db, ref, expect, new: cas_ok)
    return ib, loop, got, updates


def _change(doc_id, data):
    return types.SimpleNamespace(type=types.SimpleNamespace(name="ADDED"),
                                 document=types.SimpleNamespace(id=doc_id, to_dict=lambda: dict(data)))


NOTE = {"from": "qwen38b", "to": "jarvis", "instruction": "第 3 轮完成", "status": "pending",
        "notify_only": True, "notify_to": "ou_owner", "notify_id_type": "open_id",
        "notify_card": False, "notify_plain": True}


def _drain(loop):
    loop.run_until_complete(asyncio.sleep(0.05))
    loop.close()


def test_notify_goes_to_notify_handler_not_turn(monkeypatch):
    import threading
    ib, loop, got, updates = _inbox(monkeypatch=monkeypatch)
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    ib._process_changes([_change("n1", NOTE)])
    import time
    for _ in range(50):
        if got["notify"]:
            break
        time.sleep(0.02)
    loop.call_soon_threadsafe(loop.stop)
    th.join(1)
    assert got["msg"] == []                                       # ⭐ 不进普通 inbox（不跑 LLM）
    assert got["notify"] == [("qwen38b", "第 3 轮完成", "n1",
                              {"to": "ou_owner", "id_type": "open_id", "card": False, "plain": True})]
    assert updates == []                                          # 认领走比较交换，不是盲写 processing


def test_notify_without_handler_is_left_for_script(monkeypatch):
    ib, loop, got, updates = _inbox(notify=False, monkeypatch=monkeypatch)
    ib._process_changes([_change("n2", NOTE)])
    _drain(loop)
    assert got == {"msg": [], "notify": [], "done": []} and updates == []
    assert "n2" not in ib._processed_docs


def test_notify_already_taken_back_is_skipped(monkeypatch):
    ib, loop, got, _ = _inbox(cas_ok=False, monkeypatch=monkeypatch)
    ib._process_changes([_change("n3", NOTE)])
    _drain(loop)
    assert got["notify"] == [] and got["msg"] == []


def test_normal_inbox_unchanged(monkeypatch):
    import threading
    import time
    ib, loop, got, updates = _inbox(monkeypatch=monkeypatch)
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    ib._process_changes([_change("m1", {"from": "tommy", "to": "jarvis", "instruction": "帮我查", "status": "pending"})])
    for _ in range(50):
        if got["msg"]:
            break
        time.sleep(0.02)
    loop.call_soon_threadsafe(loop.stop)
    th.join(1)
    assert got["notify"] == [] and got["msg"] and updates == [("m1", {"status": "processing"})]


# ── 3. 飞书通道 ──────────────────────────────────────────────────────────

def _feishu(monkeypatch, send_err=None):
    from closecrab.channels.host import HostChannel
    ch = HostChannel.__new__(HostChannel)
    ch._client = object()
    sent, fan, done = [], [], []
    ch._inbox = types.SimpleNamespace(mark_done=lambda did, r: done.append((did, r)))

    async def broadcast(kind, text, source, **kw):
        fan.append((kind, text, source, kw))
    ch._core = types.SimpleNamespace(broadcast_external=broadcast)   # 没有 handle_message：跑 turn 就会炸

    def send_text(client, to, id_type, text, card=False, plain=False):
        sent.append((client, to, id_type, text, card, plain))
        return send_err
    monkeypatch.setattr(FN, "send_text", send_text)
    return ch, sent, fan, done


def test_feishu_notify_sends_same_and_fans_out(monkeypatch):
    ch, sent, fan, done = _feishu(monkeypatch)
    asyncio.run(ch._on_inbox_notify("qwen38b", " 第 3 轮完成 ", "n1", to="ou_owner", id_type="open_id",
                                    card=True, plain=False))
    assert sent == [(ch._client, "ou_owner", "open_id", "第 3 轮完成", True, False)]   # 飞书一条，照原样
    assert fan == [("notice", "第 3 轮完成", ch, {"sender": "qwen38b", "origin": "inbox"})]
    assert done == [("n1", "notified")]


def test_feishu_failure_still_shows_in_app(monkeypatch):
    ch, sent, fan, done = _feishu(monkeypatch, send_err="99991663 token expired")
    asyncio.run(ch._on_inbox_notify("x", "进度", "n2", to="oc_chat", id_type=""))
    assert sent[0][2] == "chat_id"                                     # id_type 缺省按前缀推
    assert fan and fan[0][0] == "notice"
    assert done == [("n2", "feishu failed: 99991663 token expired")]


# ── 4. 消息体 ────────────────────────────────────────────────────────────

def test_build_message_text_card_table_plain():
    t, c = FN.build_message("跑到第 2 步了")
    assert t == "text" and json.loads(c) == {"text": "跑到第 2 步了"}
    table = "结果\n| a | b |\n|---|---|\n| 1 | 2 |"
    assert FN.build_message(table)[0] == "interactive"
    assert FN.build_message(table, plain=True)[0] == "text"
    assert FN.build_message("x", card=True)[0] == "interactive"


def test_default_target_and_id_type():
    assert FN.default_target({"voice_mode_users": ["ou_a", "ou_b"]}) == "ou_a"
    assert FN.default_target({}) == ""
    assert FN.id_type_of("ou_x") == "open_id" and FN.id_type_of("oc_x") == "chat_id"


# ── 5. 接线 ──────────────────────────────────────────────────────────────

def test_script_hands_off_only_for_plain_default_target():
    src = open("scripts/feishu-notify.py", encoding="utf-8").read()
    assert "if text and not args.voice and not args.to and not args.direct and fn.bot_accepts_notify(_db(), args.bot):" in src
    assert "fn.handoff_to_bot(" in src and 'print("ok (via bot)")' in src
    i, j = src.index("fn.handoff_to_bot("), src.index("fn.send_text(client")
    assert i < j                                         # 先交接，没人接才直发
    assert "--direct" in src


def test_feishu_channel_registers_notify_handler():
    src = source_of("closecrab.channels.host")
    assert "self._inbox.set_notify_handler(self._on_inbox_notify)" in src


def test_prompt_section_11_mentions_app():
    doc = open("closecrab/prompts/universal-worker-rules.md", encoding="utf-8").read()
    i = doc.index("### 11.")
    assert "App" in doc[i:i + 1500]


# ── 6. 老版本 bot 闸门（registry 标记）────────────────────────────────────

class _RegDB:
    def __init__(self, doc=None, fails=False):
        self.d, self.fails, self.sets = doc, fails, []

    def collection(self, name):
        assert name == "registry"
        return self

    def document(self, bot):
        self.bot = bot
        return self

    def get(self):
        if self.fails:
            raise RuntimeError("读挂了")
        return _Snap(self.d)

    def set(self, data, merge=False):
        self.sets.append((self.bot, data, merge))


def test_only_new_bots_get_handoff():
    assert FN.bot_accepts_notify(_RegDB({"notify_handoff": True}), "jarvis") is True
    assert FN.bot_accepts_notify(_RegDB({"last_seen": "x"}), "jarvis") is False      # ⭐ 老版本：不交
    assert FN.bot_accepts_notify(_RegDB(None), "jarvis") is False
    assert FN.bot_accepts_notify(_RegDB(fails=True), "jarvis") is False


def test_inbox_start_advertises_only_with_notify_handler(monkeypatch):
    ib, loop, _, _ = _inbox(monkeypatch=monkeypatch)
    reg = _RegDB()
    ib._db = reg
    ib._listener = None
    ib._subscribe = lambda: None
    monkeypatch.setattr(asyncio, "run_coroutine_threadsafe", lambda coro, lp: coro.close())
    ib._resubscribe_task = ib._health_check_task = None
    ib.start(loop)
    assert reg.sets == [("jarvis", {"notify_handoff": True}, True)]
    ib2, loop2, _, _ = _inbox(notify=False, monkeypatch=monkeypatch)
    reg2 = _RegDB()
    ib2._db, ib2._listener, ib2._subscribe = reg2, None, (lambda: None)
    ib2.start(loop2)
    assert reg2.sets == []
    loop.close()
    loop2.close()
