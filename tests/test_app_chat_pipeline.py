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

"""聊天页重写的服务端第一批（docs/app-chat-pipeline-design.md §5.1：S1 S2 S3 S5 S7 S9 S10 S12）。

钉住：id 主体格式不撞；oseq 只写一次、改字 / 改表情不变；trev / rrev 各管各的；重记同一个 id 合并不冲掉附件 /
引用 / log / ts；没变不拿新 seq；latest 翻页不丢不重（含同号）；line_attrs；cc.line.get；守护：不准再用只有毫秒的 id。
"""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_app_chat_shadow import _shadow  # noqa: E402
from closecrab.app import chat_shadow as S  # noqa: E402

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # 仓库根


def test_new_line_body_format_and_unique():
    from closecrab.core.line_ids import new_line_body
    ids = {new_line_body() for _ in range(5000)}
    assert len(ids) == 5000
    for i in list(ids)[:50]:
        assert re.fullmatch(r"[0-9a-f]{10,12}-[0-9a-f]{8}", i)
        assert len("ccr-" + i) <= 40


def test_oseq_written_once_trev_rrev_separate():
    sh, _ = _shadow()
    a = sh.record("ccr-a", "bot", "voice", "你好", log="L1")
    assert a["oseq"] == a["seq"] == a["trev"] and a["rrev"] == 0
    b = sh.record("ccr-a", "bot", "voice", "你好，世界", log="L2")
    assert b["oseq"] == a["oseq"] and b["trev"] > a["trev"] and b["seq"] == b["trev"]
    assert b["log"] == "L1" and b["ts"] == a["ts"]            # 只写一次
    r, err = sh.set_reaction("ccr-a", "👍", True)
    assert not err and r["rrev"] == r["seq"] and r["trev"] == b["trev"] and r["oseq"] == a["oseq"]
    c = sh.record("ccr-a", "bot", "voice", "你好，世界")       # 没变：不拿新 seq，表情还在
    assert c["seq"] == r["seq"] and c.get("reactions")


def test_rerecord_merges_atts_and_quote():
    sh, _ = _shadow()
    sh.record("cca-x", "user", "app", "看图", atts=[{"id": "a1", "kind": "image", "name": "p.png", "path": "/tmp/x"}],
              quote={"v": 1, "id": "ccr-q", "from": "bot", "name": "j", "kind": "text", "text": "原话"})
    r = sh.record("cca-x", "user", "app", "看图")
    assert r["atts"][0]["id"] == "a1" and "path" not in r["atts"][0]
    assert r["quote"]["id"] == "ccr-q"


def test_state_is_in_text_group():
    sh, _ = _shadow()
    a = sh.record("cca-s", "user", "app", "hi", state="received")
    b = sh.set_state("cca-s", "submitted")
    assert b["state"] == "submitted" and b["trev"] > a["trev"] and b["oseq"] == a["oseq"]
    assert sh.set_state("cca-s", "submitted")["seq"] == b["seq"]
    assert sh.set_state("nope", "submitted") is None
    assert sh.set_state("cca-s", "bogus") is None


def test_same_text_three_times_three_rows():
    sh, _ = _shadow()
    for i in range(3):
        sh.record(f"cca-h{i}", "user", "app", "hi")
    page = sh.latest(10)
    assert [r["id"] for r in page["lines"]] == ["cca-h0", "cca-h1", "cca-h2"]


def test_latest_paging_no_loss_no_dup_with_ties():
    sh, _ = _shadow()
    for i in range(30):
        sh.record(f"ccm-{i:02d}", "bot", "inbox", f"第 {i} 条 " + "字" * 300)
    # 人为造同号（老行补的 oseq 只到毫秒）
    with sh._lock:
        for r in sh._lines[10:14]:
            r["oseq"] = 777
    seen, before, pages = [], None, 0
    while True:
        p = sh.latest(7, before, budget=4000)
        pages += 1
        seen = [r["id"] for r in p["lines"]] + seen
        if not p["more"]:
            break
        before = (p["oldest_oseq"], p["oldest_id"])
        assert pages < 50
    assert sorted(seen) == sorted(f"ccm-{i:02d}" for i in range(30)) and len(seen) == 30
    keys = [(r.get("oseq"), r["id"]) for r in sorted(sh._lines, key=lambda r: (r["oseq"], r["id"]))]
    assert seen == [k[1] for k in keys]
    assert p["head_seq"] == sh._last_seq


def test_since_still_works_after_reaction_reorder():
    sh, _ = _shadow()
    sh.record("ccr-1", "bot", "voice", "a")
    sh.record("ccr-2", "bot", "voice", "b")
    cur = sh.since(0)["last_seq"]
    sh.set_reaction("ccr-1", "👍", True)
    got = sh.since(cur)["lines"]
    assert [r["id"] for r in got] == ["ccr-1"] and got[0]["rrev"] > 0


def test_line_attrs():
    sh, _ = _shadow()
    r = sh.record("ccr-z", "bot", "voice", "x", log="L9", state=None)
    a = S.line_attrs(r)
    assert a["cc.oseq"] == str(r["oseq"]) and a["cc.trev"] == str(r["trev"]) and a["cc.rrev"] == "0"
    assert a["cc.log"] == "L9" and "cc.state" not in a and float(a["cc.ts"]) == r["ts"]
    assert all(isinstance(v, str) for v in a.values())
    assert S.line_attrs(None) == {}


def test_load_backfills_oseq_for_old_rows():
    sh, db = _shadow()
    b = db.batch()
    b.set(sh._coll().document("ccr-old"), {"id": "ccr-old", "ts": 1765000000.5, "side": "bot", "source": "voice",
                                           "text": "老行", "voice_ref": "", "seq": 1765000000999})
    b.commit()
    sh.load()
    r = sh.get_line("ccr-old")
    assert r["oseq"] == 1765000000500 and r["trev"] == 1765000000999 and r["rrev"] == 0


def test_line_status():
    sh, _ = _shadow()
    assert sh.line_status("cca-q")["status"] == "unknown"     # 没加载完不能判 gone
    sh._loaded.set()
    assert sh.line_status("cca-q")["status"] == "gone"
    sh.record("cca-q", "user", "app", "hi")
    st = sh.line_status("cca-q")
    assert st["status"] == "line" and st["line"]["id"] == "cca-q"


def test_post_ack():
    from closecrab.channels.app import channel as LC, protocol as LP
    assert LP.post_ack("cca-c", None) == {"ok": True, "id": "cca-c"}
    a = LP.post_ack("cca-c", {"oseq": 5, "trev": 6, "ts": 1.5, "state": "received"})
    assert a == {"ok": True, "id": "cca-c", "oseq": 5, "trev": 6, "ts": 1.5, "state": "received"}


def test_guard_no_millisecond_only_ids():
    """S12：服务端起 id 不准再用 `int(time.time() * 1000):x` 这种只有毫秒的写法（同一毫秒会撞）。"""
    bad = re.compile(r"int\((?:_?t(?:ime)?\.)?time\(\)\s*\*\s*1000\)\s*:x")
    hits = []
    for root, _dirs, files in os.walk(os.path.join(HERE, "closecrab")):
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(root, f)
            for n, line in enumerate(open(path, encoding="utf-8"), 1):
                if bad.search(line) and "secrets.token_hex" not in line and "def new_line_body" not in line:
                    hits.append(f"{os.path.relpath(path, HERE)}:{n}")
    allowed = {"closecrab/app/chat_shadow.py"}
    hits = [h for h in hits if h.split(":")[0] not in allowed]
    assert not hits, hits


def test_turn_stop_rpc():
    """cc.turn.stop：走 interrupt_worker（会话主人那把 key），回包 stopped；非 App 调用拒绝；投递不出去 not_ready。"""
    import asyncio
    import types
    from closecrab.channels.app import channel as LC, protocol as LP

    calls = []

    class Core:
        def __init__(self, loop):
            self.loop = loop

        def session_key(self):
            return "ou_chris"

        async def interrupt_worker(self, key):
            calls.append(key)
            return True

    async def run():
        loop = asyncio.get_running_loop()
        ch = LC.AppChannel(Core(loop))
        ch._core_loop = lambda: loop
        ok = await ch._rpc_turn_stop(types.SimpleNamespace(caller_identity="voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950e"))
        bad = await ch._rpc_turn_stop(types.SimpleNamespace(caller_identity="someone"))
        ch._core_loop = lambda: None
        nr = await ch._rpc_turn_stop(types.SimpleNamespace(caller_identity="voice_assistant_user_0f8fad5b-d9cb-469f-a165-70867728950e"))
        return ok, bad, nr

    ok, bad, nr = asyncio.run(run())
    import json
    assert json.loads(ok) == {"ok": True, "stopped": True} and calls == ["ou_chris"]
    assert json.loads(bad)["error"] == "bad_request"
    assert json.loads(nr)["error"] == "not_ready"


def test_app_queue_state_machine_and_race():
    """排队取消：queued→cancel 成功、start 见到取消返回 False；running / done 不能取消；并发 cancel 与 start 只有一个赢。"""
    import threading
    from closecrab.core import app_queue as Q
    Q.reset()
    Q.enqueue("cca-1")
    assert Q.cancel("cca-1") == "cancelled" and Q.cancel("cca-1") == "cancelled"
    assert Q.start("cca-1") is False
    Q.enqueue("cca-2")
    assert Q.start("cca-2") is True and Q.cancel("cca-2") == "running"
    Q.finish("cca-2")
    assert Q.cancel("cca-2") == "done"
    assert Q.cancel("cca-x") == "unknown" and Q.start("cca-x") is True   # 没登记的放行
    # 竞态：200 次，cancel 和 start 同时抢，结果必须自洽
    for k in range(200):
        i = f"cca-r{k}"
        Q.enqueue(i)
        out = {}
        t1 = threading.Thread(target=lambda: out.__setitem__("c", Q.cancel(i)))
        t2 = threading.Thread(target=lambda: out.__setitem__("s", Q.start(i)))
        t1.start(); t2.start(); t1.join(); t2.join()
        assert (out["c"] == "cancelled" and out["s"] is False) or (out["c"] == "running" and out["s"] is True), out


def test_handle_message_skips_cancelled_line():
    """BotCore.handle_message：带 app_line 的消息拿到锁时已被取消 ⇒ 不进 worker，回 ControlReply。"""
    import asyncio
    import types
    from closecrab.core import app_queue as Q
    from closecrab.bot.botcore import BotCore
    from closecrab.core.playback_intent import is_control_reply
    Q.reset()
    Q.enqueue("cca-k")
    Q.cancel("cca-k")
    core = BotCore.__new__(BotCore)

    class _L:
        def release(self):
            pass

    async def _acq(_k):
        return _L()

    async def _locked(*a, **k):
        raise AssertionError("不该交给 worker")

    core._acquire_user_task_lock = _acq
    core._handle_message_locked = _locked
    msg = types.SimpleNamespace(user_id="u", channel_type="app", content="hi", metadata={"app_line": "cca-k", "is_team_task": True})
    r = asyncio.run(BotCore.handle_message(core, msg))
    assert r == "" and not is_control_reply(r)   # 完全静默：不回任何话


def test_cancelled_line_is_silent_on_app_path():
    """BotCore 自己跑 App 那一轮（没有通道接）：被取消的那条既不回文字也不念。"""
    import asyncio
    import types
    from closecrab.core import app_queue as Q
    from closecrab.bot.botcore import BotCore
    Q.reset()
    Q.enqueue("cca-s")
    Q.cancel("cca-s")
    core = BotCore.__new__(BotCore)

    class _L:
        def release(self):
            pass

    async def _acq(_k):
        return _L()

    async def _never(*a, **k):
        raise AssertionError("被取消的那条不该开口")

    core._acquire_user_task_lock = _acq
    core._handle_message_locked = _never
    core.speak_reply = _never
    replies = []

    async def _reply(t):
        replies.append(t)

    msg = types.SimpleNamespace(user_id="u", channel_type="web", content="hi",
                                metadata={"app_line": "cca-s", "is_team_task": True}, reply=_reply)
    asyncio.run(BotCore._run_app_turn(core, msg, None))
    assert replies == []


def test_guard_every_app_line_carries_cc_attrs():
    """所有发往 App 的 `lk.transcription` 行都要带影子的 cc.* 属性（oseq / trev / ts …），否则新 App 只能按时间猜位置。
    静态扫：每个出现 "lk.segment_id" 的 attributes 字面量，同一语句里必须合并 cc.* 属性。"""
    import re as _re
    ok_markers = ("**extra", "attrs_for(", "line_attrs(", "extra or {}")
    hits = []
    for root, _d, files in os.walk(os.path.join(HERE, "closecrab")):
        for f in files:
            if not f.endswith(".py"):
                continue
            path = os.path.join(root, f)
            src = open(path, encoding="utf-8").read()
            for m in _re.finditer(r'"lk\.segment_id"', src):
                window = src[m.start(): m.start() + 260]
                before = src[max(0, m.start() - 400): m.start()]
                if not any(k in window for k in ok_markers) and "attrs.update(app_chat_shadow.line_attrs" not in src[m.start(): m.start() + 400] \
                        and not ("attrs = {" in before[-120:] and "line_attrs(" in src[m.start(): m.start() + 400]):
                    line = src[: m.start()].count("\n") + 1
                    hits.append(f"{os.path.relpath(path, HERE)}:{line}")
    assert not hits, hits


def test_voice_line_get_pending_while_receiving_and_resend_dedup(monkeypatch):
    """语音送达判定（Chris 12-17 13:54：App 显示发出、服务端没收到）：
    ① 流在收 / 在转写、影子里还没那行 ⇒ `cc.line.get ccv-<id>` 回 pending（不是 gone）；
    ② 影子里有了 ⇒ line；③ 从没收到过的 id ⇒ gone（App 据此标「没有送达」）；
    ④ 补发同一个 clip id、影子里已有 ⇒ 不再交给 bot；⑤ 补发撞上第一次还在收 ⇒ 第一次的 pending 标记不被摘掉；
    ⑥ caps 里有 voiceack。"""
    import asyncio
    import json
    import threading
    import types
    from closecrab.channels.app import channel as LC, protocol as LP
    from closecrab.app import quote as app_quote
    from _livekit_harness import GOOD, ByteReader, Env

    sh, _ = _shadow()
    sh._loaded.set()
    monkeypatch.setattr(S, "_shadow", sh)
    gate = threading.Event()

    class SlowSTT:
        paths = []

        def transcribe_checked(self, path):
            gate.wait(3)
            return "帮我看下明天天气", "ok"

    env = Env(stt=SlowSTT())
    try:
        def get(line_id):
            return json.loads(asyncio.run(env.lk._rpc_line_get(types.SimpleNamespace(payload=json.dumps({"id": line_id})))))

        audio = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000
        assert asyncio.run(env.lk._deliver_voice(ByteReader(audio, sid="V1"), GOOD)) is True
        assert get("ccv-V1")["status"] == "pending"                       # ① 在转写
        # ⑤ 补发撞上第一次：被去重挡掉，但不能把第一次的 pending 摘掉
        assert asyncio.run(env.lk._deliver_voice(ByteReader(audio, sid="V1"), GOOD)) is False
        assert get("ccv-V1")["status"] == "pending"
        gate.set()
        assert env.wait(lambda: sh.get_line("ccv-V1") is not None, 3)
        st = get("ccv-V1")
        assert st["status"] == "line" and st["line"]["text"] == "帮我看下明天天气"   # ②
        assert env.wait(lambda: "V1" not in env.lk._voice_inflight, 3)
        assert get("ccv-NEVER")["status"] == "gone"                       # ③ 根本没收到
        # ④ 去重表过期后再补发：影子里已有这行 ⇒ 不再投递
        env.lk._voice_seen = LP._SeenIds()
        n = len(env.handled)
        assert asyncio.run(env.lk._deliver_voice(ByteReader(audio, sid="V1"), GOOD)) is False
        assert "V1" not in env.lk._voice_inflight and len(env.handled) == n
        # 被拒的流（太小）不留 pending 标记
        assert asyncio.run(env.lk._deliver_voice(ByteReader(b"x", sid="V2"), GOOD)) is False
        assert get("ccv-V2")["status"] == "gone"
    finally:
        gate.set()
        env.close()
    assert "voiceack" in json.loads(app_quote.caps_value())                # ⑥


def test_requeue_and_line_resubmit_rpc(monkeypatch):
    """已取消的那条「重发」（Chris 12-17 14:55）：按同一个编号原样再交给 bot。
    ① app_queue.requeue 只认 cancelled → queued；② RPC：取消过的 ⇒ resubmitted、真的再交一遍、影子状态改回 received；
    再点一次 ⇒ queued（不重复交）；没记过的 ⇒ unknown；不是 App 调 ⇒ bad_request；③ 真实语音路径会登记怎么重发；④ caps。"""
    import asyncio
    import json
    import types
    from closecrab.channels.app import channel as LC, protocol as LP
    from closecrab.core import app_queue as Q
    from closecrab.app import quote as app_quote
    from _livekit_harness import GOOD, ByteReader, Env

    Q.reset()
    assert Q.requeue("x") == "unknown"
    Q.enqueue("x")
    assert Q.requeue("x") == "queued"
    Q.cancel("x")
    # 原来那条还在排队等锁 ⇒ 原地复活（不再交第二遍），它拿到锁照常跑
    assert Q.requeue("x") == "revived" and Q.state("x") == Q.QUEUED
    assert Q.start("x") is True
    assert Q.requeue("x") == "running"
    # 原来那条拿锁时已经被丢掉 ⇒ requeued（要重新交一遍）
    Q.enqueue("y")
    Q.cancel("y")
    assert Q.start("y") is False and Q.state("y") == Q.CANCELLED and Q.cancel("y") == Q.CANCELLED
    assert Q.requeue("y") == "requeued" and Q.state("y") == Q.QUEUED
    assert Q.start("y") is True
    Q.finish("x")
    assert Q.requeue("x") == "done"

    sh, _ = _shadow()
    sh._loaded.set()
    monkeypatch.setattr(S, "_shadow", sh)
    sh.record("cca-r", "user", "app", "帮我查天气", state="received")
    ran = []

    class Core:
        _workers = {}

        def __init__(self, loop):
            self.loop = loop

    async def run():
        loop = asyncio.get_running_loop()
        ch = LC.AppChannel(Core(loop))
        ch._core_loop = lambda: loop

        async def again():
            ran.append("cca-r")
        ch._remember_resubmit("cca-r", again)
        Q.enqueue("cca-r")
        Q.cancel("cca-r")
        assert Q.start("cca-r") is False          # 原来那条拿锁时被丢掉了
        sh.set_state("cca-r", "cancelled")
        # 另一条：取消了但原来那条还在排队 ⇒ 重发只原地复活，不再交
        async def never():
            ran.append("cca-w")
        ch._remember_resubmit("cca-w", never)
        Q.enqueue("cca-w")
        Q.cancel("cca-w")

        def call(i, who=GOOD):
            return ch._rpc_line_resubmit(types.SimpleNamespace(caller_identity=who, payload=json.dumps({"id": i})))
        r1 = json.loads(await call("cca-r"))
        await asyncio.sleep(0.05)
        r2 = json.loads(await call("cca-r"))
        r3 = json.loads(await call("cca-never"))
        r4 = json.loads(await call("cca-r", who="someone"))
        r5 = json.loads(await call("cca-w"))
        await asyncio.sleep(0.05)
        return r1, r2, r3, r4, r5

    r1, r2, r3, r4, r5 = asyncio.run(run())
    assert r5 == {"ok": True, "status": "resubmitted"} and "cca-w" not in ran and Q.start("cca-w") is True   # 原地复活、只跑一遍
    assert r1 == {"ok": True, "status": "resubmitted"} and ran == ["cca-r"]
    assert sh.get_line("cca-r")["state"] == "received" and Q.state("cca-r") == Q.QUEUED
    assert r2 == {"ok": True, "status": "queued"} and ran == ["cca-r"]      # 不重复交
    assert r3["status"] == "unknown"
    assert r4 == {"ok": False, "error": "bad_request"}

    # ③ 真实语音路径：交给 bot 时登记好怎么再交一遍
    env = Env()
    try:
        audio = b"\x00\x00\x00\x20ftypM4A " + b"\x11" * 4000
        assert asyncio.run(env.lk._deliver_voice(ByteReader(audio, sid="RV1"), GOOD)) is True
        assert env.wait(lambda: "ccv-RV1" in env.lk._resubmit, 3)
    finally:
        env.close()
    assert "resubmit" in json.loads(app_quote.caps_value())                # ④
