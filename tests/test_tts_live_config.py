"""TTS 模型 / 音色实时配置（closecrab/speech/tts_config.py）的单测，全部 mock Firestore。

守的事：
1. 优先级：模型 env > bots.tts > global.tts > 默认；音色 bots.tts > 旧字段 > global.tts > 抛
2. 兼容旧字段 channels.discord.tts_voice
3. on_snapshot 回调更新内存值；文档被删 → 回落
4. 回调抛异常不崩（异常被吞，值不变）
5. 监听断开（is_active=False）→ 重挂并重读；重挂失败按退避重试
6. 不再读本机文件 ~/.closecrab/tts_model

跑法：python3 -m pytest -q test_tts_live_config.py
"""
import importlib.util
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from closecrab.speech import tts_config as tc  # noqa: E402

M31, M38, M38L = "gemini-3.1-flash-tts-preview", "gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"


# ── fake Firestore ──

class FakeSnap:
    def __init__(self, data):
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeWatch:
    def __init__(self, ref, cb):
        self.ref, self.cb, self.is_active, self.unsubscribed = ref, cb, True, False

    def unsubscribe(self):
        self.unsubscribed = True
        self.is_active = False


class FakeRef:
    def __init__(self, client, path):
        self.client, self.path = client, path

    def get(self, timeout=None):
        self.client.reads.append(self.path)
        if self.client.fail_get:
            raise RuntimeError("boom get")
        return FakeSnap(self.client.docs.get(self.path))

    def on_snapshot(self, cb):
        if self.client.fail_subscribe:
            raise RuntimeError("boom subscribe")
        w = FakeWatch(self, cb)
        self.client.watches.append(w)
        return w


class FakeCollection:
    def __init__(self, client, name):
        self.client, self.name = client, name

    def document(self, doc_id):
        return FakeRef(self.client, f"{self.name}/{doc_id}")


class FakeClient:
    def __init__(self, docs):
        self.docs = docs
        self.reads, self.watches = [], []
        self.fail_get = self.fail_subscribe = False

    def collection(self, name):
        return FakeCollection(self, name)

    def live(self, path):
        return [w for w in self.watches if w.ref.path == path and not w.unsubscribed][-1]

    def push(self, path, data):
        """模拟服务端改文档：更新存储并触发当前监听的回调。"""
        self.docs[path] = data
        self.live(path).cb([FakeSnap(data)] if data is not None else [], [], None)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("TTS_MODEL", raising=False)
    monkeypatch.setattr(tc, "HEALTH_CHECK_INTERVAL", 3600.0)  # 守护线程别自己跑，测试手动 check_once
    tc.stop()
    yield
    tc.stop()


# ── 1/2. 纯优先级 ──

def test_model_priority():
    assert tc.resolve_model("j", None, None, env="") == (tc.DEFAULT_TTS_MODEL, "代码默认值")
    assert tc.resolve_model("j", {}, {"tts": {"model": M31}}, env="") == (M31, "config/global.tts")
    assert tc.resolve_model("j", {"tts": {"model": M38L}}, {"tts": {"model": M31}}, env="") \
        == (M38L, "bots/j.tts")
    assert tc.resolve_model("j", {"tts": {"model": M38L}}, {"tts": {"model": M31}}, env=M38)[0] == M38
    assert tc.resolve_model("j", {"tts": {"model": "  "}}, {"tts": {"model": M31}}, env="  ")[0] == M31
    assert tc.resolve_model("j", {"tts": "bad"}, {"tts": None}, env="")[0] == tc.DEFAULT_TTS_MODEL


def test_voice_priority_and_legacy():
    legacy = {"channels": {"discord": {"tts_voice": "Orus"}}}
    assert tc.resolve_voice("j", None, None) == ("", "")
    assert tc.resolve_voice("j", {}, {"tts": {"voice": "Puck"}}) == ("Puck", "config/global.tts")
    assert tc.resolve_voice("j", legacy, {"tts": {"voice": "Puck"}}) \
        == ("Orus", "bots/j.channels.discord.tts_voice")
    both = dict(legacy, tts={"voice": "Leda"})
    assert tc.resolve_voice("j", both, {"tts": {"voice": "Puck"}}) == ("Leda", "bots/j.tts")


# ── 实时配置 ──

def _client():
    return FakeClient({
        "bots/jarvis": {"channels": {"discord": {"tts_voice": "Orus"}}},
        "config/global": {"tts": {"model": M31}},
    })


def test_start_reads_once_and_subscribes_both():
    c = _client()
    tc.start("jarvis", client=c)
    assert sorted(c.reads) == ["bots/jarvis", "config/global"]
    assert sorted(w.ref.path for w in c.watches) == ["bots/jarvis", "config/global"]
    assert tc.tts_model() == M31
    assert tc.tts_voice() == "Orus"
    n = len(c.reads)
    for _ in range(100):  # 读取零 IO
        tc.tts_model(), tc.tts_voice()
    assert len(c.reads) == n


def test_env_overrides_live_value(monkeypatch):
    tc.start("jarvis", client=_client())
    monkeypatch.setenv("TTS_MODEL", M38L)
    assert tc.tts_model() == M38L
    monkeypatch.delenv("TTS_MODEL")
    assert tc.tts_model() == M31


def test_snapshot_updates_memory(caplog):
    c = _client()
    tc.start("jarvis", client=c)
    with caplog.at_level("INFO", logger="closecrab.tts_config"):
        c.push("bots/jarvis", {"tts": {"model": M38, "voice": "Leda"},
                               "channels": {"discord": {"tts_voice": "Orus"}}})
    assert tc.tts_model() == M38 and tc.tts_voice() == "Leda"
    assert any("TTS 模型 %s → %s（来源 bots/jarvis.tts）" % (M31, M38) in r.getMessage()
               for r in caplog.records)
    c.push("config/global", {"tts": {"model": M38L}})
    assert tc.tts_model() == M38  # bot 级仍优先
    c.push("bots/jarvis", {"channels": {"discord": {"tts_voice": "Orus"}}})
    assert tc.tts_model() == M38L and tc.tts_voice() == "Orus"
    c.push("config/global", None)  # 文档被删
    assert tc.tts_model() == tc.DEFAULT_TTS_MODEL


def test_no_voice_raises():
    c = FakeClient({"bots/x": {}, "config/global": {}})
    tc.start("x", client=c)
    with pytest.raises(RuntimeError, match="bots/x.tts.voice"):
        tc.tts_voice()
    c.push("config/global", {"tts": {"voice": "Puck"}})
    assert tc.tts_voice() == "Puck"


def test_callback_exception_is_swallowed(caplog):
    c = _client()
    tc.start("jarvis", client=c)

    class BadSnap:
        exists = True

        def to_dict(self):
            raise ValueError("corrupt")

    cb = c.live("config/global").cb
    with caplog.at_level("ERROR", logger="closecrab.tts_config"):
        cb([BadSnap()], [], None)  # 不能抛
    assert tc.tts_model() == M31
    assert any("回调异常" in r.getMessage() for r in caplog.records)
    c.push("config/global", {"tts": {"model": M38}})  # 之后照常工作
    assert tc.tts_model() == M38


def test_dead_listener_resubscribes_and_rereads():
    c = _client()
    live = tc.start("jarvis", client=c)
    old = c.live("config/global")
    old.is_active = False                      # 模拟 SDK 线程静默死掉
    c.docs["config/global"] = {"tts": {"model": M38L}}  # 断开期间被改，没收到推送
    reads_before = len(c.reads)
    live.check_once()
    new = c.live("config/global")
    assert new is not old and old.unsubscribed
    assert len(c.reads) == reads_before + 1    # 重挂时重读一次
    assert tc.tts_model() == M38L
    c.push("config/global", {"tts": {"model": M38}})  # 新监听能收
    assert tc.tts_model() == M38


def test_resubscribe_failure_backs_off(monkeypatch):
    c = _client()
    live = tc.start("jarvis", client=c)
    clock = [1000.0]
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock[0])
    c.live("bots/jarvis").is_active = False
    c.fail_subscribe = True
    live.check_once()
    assert live._fail["bot"] == 1 and live._next_try["bot"] == 1000.0 + tc.BACKOFF_INITIAL
    live.check_once()                       # 未到时间不重试
    assert live._fail["bot"] == 1
    clock[0] += tc.BACKOFF_INITIAL
    live.check_once()                       # 到点重试，仍失败 → 退避翻倍
    assert live._fail["bot"] == 2 and live._next_try["bot"] == clock[0] + 2 * tc.BACKOFF_INITIAL
    c.fail_subscribe = False
    clock[0] += 2 * tc.BACKOFF_INITIAL
    live.check_once()
    assert live._fail["bot"] == 0 and "bot" not in live._next_try
    c.push("bots/jarvis", {"tts": {"voice": "Leda"}})
    assert tc.tts_voice() == "Leda"


def test_startup_failure_degrades_then_recovers(monkeypatch):
    c = _client()
    c.fail_get = c.fail_subscribe = True
    live = tc.start("jarvis", client=c)      # 不抛
    assert tc.tts_model() == tc.DEFAULT_TTS_MODEL
    c.fail_get = c.fail_subscribe = False
    clock = [10 ** 9]
    monkeypatch.setattr(tc.time, "monotonic", lambda: clock[0])
    live.check_once()
    assert tc.tts_model() == M31 and tc.tts_voice() == "Orus"


def test_periodic_resubscribe(monkeypatch):
    c = _client()
    live = tc.start("jarvis", client=c)
    old = c.live("bots/jarvis")
    t0 = live._subscribed_at["bot"]
    monkeypatch.setattr(tc.time, "monotonic", lambda: t0 + tc.RESUBSCRIBE_INTERVAL + 1)
    live.check_once()
    assert old.unsubscribed and c.live("bots/jarvis") is not old


def test_without_bot_name_reads_global_only():
    c = _client()
    tc.start("", client=c)
    assert c.reads == ["config/global"]
    assert tc.tts_model() == M31


def test_not_started_ignores_local_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".closecrab").mkdir(parents=True)
    (home / ".closecrab" / "tts_model").write_text(M38L + "\n")
    monkeypatch.setenv("HOME", str(home))
    assert tc.tts_model() == tc.DEFAULT_TTS_MODEL
    from closecrab.speech import gemini_tts as gt
    assert gt.tts_model() == tc.DEFAULT_TTS_MODEL
    assert gt.DEFAULT_TTS_MODEL == tc.DEFAULT_TTS_MODEL


def test_gemini_tts_follows_live_config():
    from closecrab.speech import gemini_tts as gt
    c = _client()
    tc.start("jarvis", client=c)
    assert gt.tts_model() == M31
    c.push("config/global", {"tts": {"model": M38}})
    assert gt.tts_model() == M38


# ── tts-generate.py：单次运行读一次 Firestore ──

def _load_tg(monkeypatch, docs, bot=""):
    fake_client = FakeClient(docs)
    fake_mod = types.ModuleType("google.cloud.firestore")
    fake_mod.Client = lambda project=None, database=None: fake_client
    import google.cloud
    monkeypatch.setitem(sys.modules, "google.cloud.firestore", fake_mod)
    monkeypatch.setattr(google.cloud, "firestore", fake_mod, raising=False)
    monkeypatch.setenv("FIRESTORE_PROJECT", "p")
    monkeypatch.setenv("FIRESTORE_DATABASE", "d")
    if bot:
        monkeypatch.setenv("BOT_NAME", bot)
    else:
        monkeypatch.delenv("BOT_NAME", raising=False)
    p = ROOT / "skills/tts-generator/scripts/tts-generate.py"
    spec = importlib.util.spec_from_file_location("tts_generate_t", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m, fake_client


def test_tts_generate_priority(monkeypatch):
    docs = {"bots/jarvis": {"tts": {"model": M38L}}, "config/global": {"tts": {"model": M31}}}
    m, _ = _load_tg(monkeypatch, docs, bot="jarvis")
    assert m.TTS_MODEL == M38L
    m, c = _load_tg(monkeypatch, docs, bot="")
    assert m.TTS_MODEL == M31 and c.reads == ["config/global"]
    m, _ = _load_tg(monkeypatch, {"bots/jarvis": {}, "config/global": {}}, bot="jarvis")
    assert m.TTS_MODEL == m._DEFAULT_TTS_MODEL
    monkeypatch.setenv("TTS_MODEL", M38)
    m, c = _load_tg(monkeypatch, docs, bot="jarvis")
    assert m.TTS_MODEL == M38 and c.reads == []


def test_tts_generate_firestore_error_falls_back(monkeypatch):
    m, c = _load_tg(monkeypatch, {}, bot="jarvis")
    c.fail_get = True
    assert m._firestore_tts_model() == ("", "")
