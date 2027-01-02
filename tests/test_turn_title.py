#!/usr/bin/env python3
"""一轮的概括式短标题（2026-12-14 晚，Chris 22:07「这标题也不够短呢」）。

要钉住的：
  1. 生成成功：模型输出清洗后当标题（去引号 / 句末标点 / 「标题：」前缀）
  2. 超时、抛错、输出不像标题（多行解释、太长、空）⇒ None（App 用截断兜底），永远不抛
  3. 后台汇报轮（`<task-notification>`）不调模型，直接「后台汇报」
  4. 喂给模型的输入：去通道标记、inbox 发件人保留、合并轮次每件取开头、截到 1000 字
  5. 写入和推送：状态快照 `title`、`cc.turn.steps` 回包 `title`（内存和 Firestore 两份）、
     Firestore `logs/{id}.title`、回来立刻推一次状态；这一轮已经被下一轮顶掉了就不推
  6. BotCore 一轮：标题任务不阻塞这一轮（模型慢也照样先回答）
  7. app/status.py：标题刚到的那份快照不吃 0.5 秒限频

跑法：`python3 -m pytest -q test_turn_title.py`
"""
import asyncio
import sys
import types

sys.path.insert(0, ".")
from closecrab.core import turn_title as TT  # noqa: E402
from closecrab.core import turn_steps as TS  # noqa: E402
from closecrab.core.agent_state import AgentState  # noqa: E402


class _Client:
    """假 Vertex 客户端：`messages.create` 返回给定文字 / 睡一会 / 抛错。"""

    def __init__(self, text="装 App 73992c3", delay=0.0, exc=None):
        self.text, self.delay, self.exc = text, delay, exc
        self.calls = []
        self.messages = self

    async def create(self, **kw):
        self.calls.append(kw)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return types.SimpleNamespace(content=[types.SimpleNamespace(type="text", text=self.text)])


TOMMY = ("[channel: text]\n[当前时间: 2026-12-14 22:04 HKT]\n[from: Inbox · jarvis]\n"
         "请安装 CloseCrab App（仓库 ~/agent-starter-swift，main 分支，提交 73992c3：步骤页标题改成"
         "「这一轮在干什么」＋ 状态点 ＋ 开始时刻）。Mac 编 Debug ad-hoc 版")


# ── 1. 生成成功 ────────────────────────────────────────────────────

def test_generate_success_and_prompt():
    c = _Client("装 App 73992c3")
    assert asyncio.run(TT.generate(TOMMY, client=c)) == "装 App 73992c3"
    kw = c.calls[0]
    assert kw["model"] == TT.MODEL and kw["max_tokens"] <= 64
    prompt = kw["messages"][0]["content"]
    assert "73992c3" in prompt and "[channel:" not in prompt and "[当前时间" not in prompt
    assert "来自 jarvis：请安装" in prompt                # inbox 发件人保留
    assert "装 App 73992c3" in prompt and "修语音暂停 bug" in prompt   # 例子在 prompt 里


def test_clean_title():
    assert TT.clean_title("「修语音暂停 bug」。") == "修语音暂停 bug"
    assert TT.clean_title("标题：查卡预定情况") == "查卡预定情况"
    assert TT.clean_title('"Debug iPad reconnect loop."') == "Debug iPad reconnect loop"
    assert TT.clean_title("\n后台汇报\n（因为这是通知）") == "后台汇报"     # 只取第一行
    assert TT.clean_title("装 App 6168635 并测试文件查看功能") == "装 App 6168635"   # 罗列两件：留第一件
    assert TT.clean_title("") is None
    assert TT.clean_title("。。") is None
    assert TT.clean_title("这一轮用户想要安装最新版本的应用程序并且重启所有机器上的服务") is None   # 太长


# ── 2. 兜底 ────────────────────────────────────────────────────────

def test_timeout_returns_none_fast():
    c = _Client(delay=5)
    t0 = asyncio.run(asyncio.wait_for(TT.generate("修一下暂停", client=c, timeout=0.05), 2))
    assert t0 is None


def test_exception_returns_none():
    assert asyncio.run(TT.generate("修一下暂停", client=_Client(exc=RuntimeError("403")))) is None


def test_bad_output_returns_none():
    long = "好的，这一轮的标题我建议叫做安装新版本的应用程序然后重启"
    assert asyncio.run(TT.generate("修一下暂停", client=_Client(long))) is None
    assert asyncio.run(TT.generate("修一下暂停", client=_Client(""))) is None


def test_no_client_returns_none():
    # conftest 把默认客户端换成了 None（测试不许真连 Vertex）
    assert asyncio.run(TT.generate("修一下暂停")) is None


def test_empty_input_no_call():
    c = _Client()
    assert asyncio.run(TT.generate("[channel: voice]\n[from: 飞书私聊]\n", client=c)) is None
    assert c.calls == []


# ── 3. 后台汇报轮 ──────────────────────────────────────────────────

def test_task_notification_no_model_call():
    c = _Client(exc=AssertionError("不该调模型"))
    raw = "<task-notification>\n<task-id>abc</task-id>\n<status>completed</status>\n</task-notification>"
    assert asyncio.run(TT.generate(raw, client=c)) == TT.BACKGROUND_TITLE == "后台汇报"
    assert c.calls == []


# ── 4. 输入 ────────────────────────────────────────────────────────

def test_build_input_merged_inbox():
    merged = ("[channel: text]\n[from: Inbox · tommy]\n[本轮有 2 件任务同时到期，合并在一次处理]\n\n"
              "【1/2 · 来自 tommy】\n装好了 fe00ce2\n\n【2/2 · 来自 hulk】\n" + "漏洞修完了" * 200)
    s = TT.build_input(merged)
    assert s.startswith("（2 件任务合并处理）")
    assert "- 来自 tommy：装好了 fe00ce2" in s and "- 来自 hulk：漏洞修完了" in s
    assert "【1/2" not in s and "[本轮有" not in s
    hulk = s.split("- 来自 hulk：", 1)[1]
    assert len(hulk) <= TT.PER_ITEM


def test_build_input_strips_and_caps():
    s = TT.build_input("[channel: voice]\n[当前时间: x]\n[from: CloseCrab App · 按住说话]\n" + "啊" * 3000)
    assert s == "啊" * TT.MAX_INPUT
    img = TT.build_input("[from: x]\n看这个\n[Attached image: IMG_1.jpg (saved at /home/u/a/IMG_1.jpg)]")
    assert "/home/u" not in img and "[附件 IMG_1.jpg]" in img


# ── 5. 写入：快照 / 内存步骤 / Firestore 读回 ───────────────────────

def test_snapshot_has_title_and_begin_turn_clears():
    s = AgentState()
    s.begin_turn(now=0, task="x")
    assert s.snapshot()["title"] == ""
    s.title = "装 App 73992c3"
    assert s.snapshot()["title"] == "装 App 73992c3"
    s.begin_turn(now=1, task="y")
    assert s.snapshot()["title"] == ""


def test_store_title_in_page_and_db():
    st = TS.TurnStepStore()
    st.begin("L1", task="请安装")
    assert "title" not in st.page("L1")                     # 还没有就不发
    assert st.set_title("L1", "装 App 73992c3")
    assert st.page("L1")["title"] == "装 App 73992c3"
    assert not st.set_title("nope", "x")
    st.loader = lambda lid: {"user": "[channel: text]\n请安装", "steps": ["a"], "title": "装 App"}
    assert st.load_from_db("L2")
    assert st.page("L2")["title"] == "装 App"
    st.loader = lambda lid: {"user": "老日志", "steps": []}
    assert st.load_from_db("L3") and "title" not in st.page("L3")


# ── 5/6. BotCore：写入、推送、不阻塞 ──────────────────────────────

class _VC:
    def __init__(self):
        self.states = []

    def publish_state(self, s):
        self.states.append(dict(s))

    def publish_step(self, p):
        pass

    def publish_status(self, s):
        pass


class _Ref:
    def __init__(self):
        self.updates = []

    def update(self, d):
        self.updates.append(d)


def _core():
    from closecrab.bot.botcore import BotCore
    return BotCore.__new__(BotCore)


async def _await(spawn, *a):
    """在 loop 里起任务再等它（`_spawn_turn_title_task` 要在 loop 里调）。"""
    await spawn(*a)


def _install_vc(vc):
    from _livekit_harness import install_voice_client
    return install_voice_client(vc)


def test_spawn_title_task_writes_everywhere(monkeypatch):
    vc = _VC()
    restore = _install_vc(vc)

    async def gen(text, **kw):
        return "装 App 73992c3"
    monkeypatch.setattr(TT, "generate", gen)
    store = TS.get_store()
    store.begin("LOGT1", task="请安装")
    core = _core()
    st = AgentState()
    st.begin_turn(now=0, task="请安装")
    st.log = "LOGT1"
    core._last_agent_state = st
    ref = _Ref()

    async def go():
        created = asyncio.get_event_loop().create_future()
        task = core._spawn_turn_title_task(TOMMY, "LOGT1", st, ref, created)
        await asyncio.sleep(0.01)
        assert ref.updates == []                    # 建日志那次 set 还没落地：先等
        created.set_result(None)
        await task
    try:
        asyncio.run(go())
    finally:
        restore()
    assert st.title == "装 App 73992c3"
    assert vc.states and vc.states[-1]["title"] == "装 App 73992c3" and vc.states[-1]["log"] == "LOGT1"
    assert store.page("LOGT1")["title"] == "装 App 73992c3"
    assert ref.updates == [{"title": "装 App 73992c3"}]


def test_spawn_title_task_no_push_when_superseded(monkeypatch):
    """标题回来时下一轮已经开始了：不推旧快照（会把 App 上「在跑」盖掉），但 Firestore / 内存照写。"""
    vc = _VC()
    restore = _install_vc(vc)

    async def gen(text, **kw):
        return "查卡预定情况"
    monkeypatch.setattr(TT, "generate", gen)
    core = _core()
    old = AgentState()
    old.begin_turn(now=0, task="a")
    old.log = "LOGT2"
    new = AgentState()
    new.begin_turn(now=1, task="b")
    new.log = "LOGT3"
    core._last_agent_state = new
    ref = _Ref()
    try:
        asyncio.run(_await(core._spawn_turn_title_task, "看看卡", "LOGT2", old, ref, None))
    finally:
        restore()
    assert vc.states == [] and old.title == "查卡预定情况" and new.title == ""
    assert ref.updates == [{"title": "查卡预定情况"}]


def test_spawn_title_task_failure_writes_nothing(monkeypatch):
    vc = _VC()
    restore = _install_vc(vc)

    async def gen(text, **kw):
        return None
    monkeypatch.setattr(TT, "generate", gen)
    core = _core()
    st = AgentState()
    st.begin_turn(now=0, task="a")
    st.log = "LOGT4"
    core._last_agent_state = st
    ref = _Ref()
    try:
        asyncio.run(_await(core._spawn_turn_title_task, "x", "LOGT4", st, ref, None))
    finally:
        restore()
    assert vc.states == [] and ref.updates == [] and st.title == ""


def test_firestore_failure_does_not_raise(monkeypatch):
    async def gen(text, **kw):
        return "修语音暂停 bug"
    monkeypatch.setattr(TT, "generate", gen)
    restore = _install_vc(_VC())

    class Bad:
        def update(self, d):
            raise RuntimeError("NOT_FOUND")
    core = _core()
    core._last_agent_state = None
    try:
        asyncio.run(_await(core._spawn_turn_title_task, "x", "LOGT5", None, Bad(), None))   # 不抛
    finally:
        restore()


def test_botcore_turn_not_blocked_by_slow_title(monkeypatch):
    """模型 3 秒才回：这一轮照样立刻答完；第一份快照 title 为空（App 先用截断兜底）。"""
    import time
    from test_turn_steps import _turn, _DB

    async def slow(text, **kw):
        await asyncio.sleep(3)
        return "不该等到我"
    monkeypatch.setattr(TT, "generate", slow)
    t0 = time.monotonic()
    vc, _tui, result = _turn([], db=_DB())
    assert time.monotonic() - t0 < 2.5
    assert result
    assert vc.states and all(s.get("title", "") == "" for s in vc.states)


def test_botcore_turn_title_pushed(monkeypatch):
    """模型很快回：一轮里推出带 title 的快照，Firestore 日志带 title。"""
    from test_turn_steps import _turn, _DB

    async def fast(text, **kw):
        assert "很长很长" in text
        return "查长东西"
    monkeypatch.setattr(TT, "generate", fast)
    db = _DB()

    async def after(core, msg):
        for t in list(getattr(core, "_title_tasks", ())):
            await t
    vc, _tui, _r = _turn([], db=db, after=after)
    assert any(s.get("title") == "查长东西" for s in vc.states)
    logs = [v for k, v in db.data.items() if "/logs/" in k]
    assert logs and logs[0].get("title") == "查长东西"


# ── 7. app/status.py 限频 ────────────────────────────────────────────

def test_publish_state_title_not_throttled(monkeypatch):
    import json
    from closecrab.app import status as app_status
    from closecrab.livekit import state as lk_state

    class _Loop:
        def __init__(self):
            self.sent = []

        def is_closed(self):
            return False

        def call_soon_threadsafe(self, fn, text):
            self.sent.append(json.loads(text))
    loop = _Loop()
    monkeypatch.setattr(lk_state, "_connected", True)
    monkeypatch.setattr(lk_state, "_loop", loop)
    monkeypatch.setattr(app_status, "_last_state_json", None)
    monkeypatch.setattr(app_status, "_last_state_at", 0.0)
    monkeypatch.setattr(app_status, "_last_state_log", None)
    monkeypatch.setattr(app_status, "_last_state_title", "")
    app_status.publish_agent_state({"on": True, "log": "A", "title": "", "act": "x"})
    app_status.publish_agent_state({"on": True, "log": "A", "title": "", "act": "y"})          # 中间态：拦
    app_status.publish_agent_state({"on": True, "log": "A", "title": "装 App", "act": "y"})    # 标题刚到：照发
    app_status.publish_agent_state({"on": True, "log": "A", "title": "装 App", "act": "z"})    # 中间态：拦
    assert [(p["title"], p["act"]) for p in loop.sent] == [("", "x"), ("装 App", "y")]
