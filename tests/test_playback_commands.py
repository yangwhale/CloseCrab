#!/usr/bin/env python3
"""播放控制口令直通播放器 —— 整句匹配、前缀剥离、歧义词看状态、不进 worker。

播放器是假的（只记调用），BotCore 用 __new__ 造一个空壳，只测 handle_message
最前面那段旁路：口令命中就直接返回 ControlReply、根本不去拿 lock；
没命中就照常往下走（这里用一个会抛错的 lock 方法当探针）。

跑法：`python3 test_playback_commands.py` 或 `pytest test_playback_commands.py`
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.bot import playback_commands as pc  # noqa: E402
from closecrab.bot.playback_commands import try_handle  # noqa: E402
from closecrab.core.playback_intent import (  # noqa: E402
    ControlReply, is_control_reply, match, normalize,
)


class FakePlayback:
    """模拟 closecrab.playback.output 的模块接口。state: idle / playing / paused / done。"""

    def __init__(self, state="playing", fid="abc123", started=True):
        self.state = state
        self.fid = fid
        self.calls = []
        self._player = object() if started else None

    def progress(self):
        if not self.fid:
            return None
        return (3.0, 30.0, self.state in ("playing", "paused"), self.fid)

    def is_paused(self):
        return self.state == "paused"

    def pause(self):
        self.calls.append(("pause",))
        if self.state != "playing":
            return False
        self.state = "paused"
        return True

    def resume(self):
        self.calls.append(("resume",))
        if self.state != "paused":
            return False
        self.state = "playing"
        return True

    def replay(self, fid):
        self.calls.append(("replay", fid))
        self.state = "playing"
        return True

    def seek(self, frac):
        self.calls.append(("seek", frac))
        return self.state in ("playing", "paused")

    def seek_seconds(self, sec):
        self.calls.append(("seek_seconds", sec))
        return self.state in ("playing", "paused")

    def clear_hold_next(self):
        pass

    def state_only(self, action):
        return True

    def snap(self):
        """服务端播放状态（`BotVoiceClient.intent` 换算用）跟这个假播放器对上。"""
        st = {"playing": "playing", "paused": "paused"}.get(self.state, "idle")
        return {"fid": self.fid, "st": st, "hold": False, "q": []}


def _with(fake):
    """口令查状态读 pc._playback()，执行动作走 BotVoiceClient.control —— 两个口子都换成假货。"""
    from closecrab.bot.voice_client import BotVoiceClient
    pc._playback = lambda: fake
    client = BotVoiceClient("test")
    client._pb = lambda: fake
    client._snap = fake.snap
    pc._client = lambda: client
    return fake


VOICE_PREFIX = "[channel: voice]\n[当前时间: 2026-11-30 10:00 HKT]\n[from: 飞书私聊]\n"
INBOX_PREFIX = "[channel: voice]\n[from: 语音频道]\n"


# ── 归一化 / 匹配 ──────────────────────────────────────────────────────

def test_normalize_strips_prefix_punct_space():
    assert normalize(VOICE_PREFIX + " 暂停。") == "暂停"
    assert normalize("[channel: text]\n[来自 App]\n向前 10 秒！") == "向前10秒"
    assert normalize("Pause!") == "pause"
    assert normalize("[System: Bot was restarted]\n\n停一下～") == "停一下"


def test_all_synonyms_match():
    table = {
        "pause": ["暂停播放", "暂停", "停一下", "先停一下", "别播了", "别念了", "pause"],
        "resume": ["开始播放", "继续播放", "继续", "重新开始", "接着放", "接着念", "resume", "play"],
        "replay": ["重新播放", "重播", "从头播", "从头念", "再放一遍", "replay"],
        "forward": ["前进", "快进", "向前", "往前", "向前10秒", "快进一点", "forward"],
        "back": ["后退", "快退", "向后", "往后", "向后10秒", "倒回去", "back", "rewind"],
    }
    for action, words in table.items():
        for w in words:
            m = match(w)
            assert m is not None and m[0] == action, (w, m)


def test_whole_sentence_only():
    for s in ["暂停一下讲讲这个", "能不能暂停", "快进到下一节", "继续讲上一个问题",
              "后退一步想想", "为什么要暂停播放", "停止", "replay the last part",
              "停什么停", "", "停", "停停", "stop"]:
        assert match(s) is None, s


def test_trailing_particles_stripped():
    assert normalize("别播了呀") == "别播了"
    assert normalize("停一下呀！") == "停一下"
    assert normalize("暂停吧～") == "暂停"
    assert normalize("快进啊啊") == "快进"
    assert normalize("后退哈") == "后退"
    assert normalize("继续啦") == "继续"
    assert normalize("暂停嘛") == "暂停"
    # 「了」是词的一部分，不去
    assert normalize("别播了") == "别播了" and normalize("别念了") == "别念了"
    for s in ("别播了呀", "停一下呀", "先停一下吧", "别念了啊"):
        assert match(s)[0] == "pause", s
    assert match("别播") is None


# ── try_handle：动作与回执 ─────────────────────────────────────────────

def test_voice_message_with_prefix_pauses():
    fake = _with(FakePlayback("playing"))
    r = try_handle(VOICE_PREFIX + "暂停播放。")
    assert is_control_reply(r) and r.ok and r.action == "pause"
    assert str(r) == "⏸ 已暂停"
    assert fake.calls == [("pause",)] and fake.state == "paused"


def test_inbox_voice_forward_back_replay_resume():
    fake = _with(FakePlayback("playing"))
    r = try_handle(INBOX_PREFIX + "前进")
    assert r.ok and str(r) == "⏩ 前进 10 秒" and fake.calls[-1] == ("seek_seconds", 10.0)
    r = try_handle(INBOX_PREFIX + "倒回去")
    assert r.ok and str(r) == "⏪ 后退 10 秒" and fake.calls[-1] == ("seek_seconds", -10.0)
    r = try_handle(INBOX_PREFIX + "再放一遍")
    assert r.ok and fake.calls[-1] == ("replay", "abc123") and r.fid == "abc123"
    fake.state = "paused"
    r = try_handle(INBOX_PREFIX + "接着念")
    assert r.ok and str(r) == "▶️ 继续" and fake.state == "playing"


def test_unambiguous_command_when_idle_says_not_playing():
    fake = _with(FakePlayback("done"))       # 播完了：fid 还在，active=False
    r = try_handle("快进")
    assert is_control_reply(r) and not r.ok and str(r) == "现在没有在播"
    r = try_handle("暂停")
    assert not r.ok and str(r) == "现在没有在播"


def test_player_never_started_is_idle_and_not_instantiated():
    fake = _with(FakePlayback(started=False))
    r = try_handle("后退")
    assert not r.ok and str(r) == "现在没有在播"
    assert fake.calls == []                  # 没起过的播放器一个方法都不碰
    assert try_handle("继续") is None


def test_ting_is_never_a_playback_command():
    """「停」整句一律是急停任务（stop_commands），播放器在播也不当暂停。"""
    for state in ("playing", "paused", "idle"):
        fake = _with(FakePlayback(state))
        assert try_handle("停") is None, state
        assert try_handle(VOICE_PREFIX + "停停") is None, state
        assert fake.calls == [], state


def test_resume_passes_through_when_idle():
    for state in ("idle", "done"):
        _with(FakePlayback(state, fid="" if state == "idle" else "abc123"))
        assert try_handle("继续") is None, state


def test_pause_words_unconditional():
    """「先停一下」「停一下」「别播了」不看播放器状态：空闲时也拦，如实说没在播。"""
    for w in ("先停一下", "停一下", "别播了呀"):
        _with(FakePlayback("done"))
        r = try_handle(VOICE_PREFIX + w)
        assert is_control_reply(r) and r.action == "pause" and str(r) == "现在没有在播", w


def test_pause_and_resume_when_playing_or_paused():
    fake = _with(FakePlayback("playing"))
    r = try_handle(VOICE_PREFIX + "先停一下")
    assert r.ok and r.action == "pause" and fake.state == "paused"
    r = try_handle("停一下")                # 已经暂停：仍然拦下，告诉他已经停着
    assert is_control_reply(r) and not r.ok and str(r) == "⏸ 已经是暂停状态"
    r = try_handle("继续")
    assert r.ok and fake.state == "playing"
    r = try_handle("继续")                  # 正在播时说继续
    assert not r.ok and str(r) == "▶️ 正在播"


def test_exception_falls_back_to_model():
    class Boom(FakePlayback):
        def pause(self):
            raise RuntimeError("x")
    _with(Boom("playing"))
    assert try_handle("暂停") is None


def test_control_reply_is_str():
    r = ControlReply("⏸ 已暂停", action="pause", ok=True, fid="f")
    assert r == "⏸ 已暂停" and isinstance(r, str)
    assert not is_control_reply(r.strip())   # 字符串操作会丢标记 —— channel 要第一时间判


def test_real_playback_module_has_the_interface():
    """假播放器照着真模块的接口写；真模块改名了这里要先红。"""
    from closecrab.playback import output as playback
    assert hasattr(playback, "_player")
    for name in ("pause", "resume", "replay", "seek", "progress", "is_paused"):
        assert callable(getattr(playback, name)), name


def test_real_playback_not_instantiated_by_lookup():
    from closecrab.playback import output as playback
    saved = pc._playback
    try:
        pc._playback = lambda: playback
        if playback._player is None:
            assert try_handle("继续") is None
            assert playback._player is None   # 查个状态不能把播放线程起起来
    finally:
        pc._playback = saved


# ── BotCore 接入点：命中口令不拿 lock、不进 worker ─────────────────────

def _bare_core():
    from closecrab.bot.botcore import BotCore

    core = BotCore.__new__(BotCore)

    async def _no_lock(user_key):
        raise AssertionError("口令不该去拿 per-user lock")
    core._acquire_user_task_lock = _no_lock
    return core


def _msg(content, channel="feishu", **meta):
    from closecrab.core.types import UnifiedMessage

    async def _reply(_):
        pass
    return UnifiedMessage(channel_type=channel, user_id="u1", content=content,
                          reply=_reply, metadata=meta)


def test_botcore_shortcircuits_before_lock():
    fake = _with(FakePlayback("playing"))
    core = _bare_core()
    r = asyncio.run(core.handle_message(_msg(VOICE_PREFIX + "暂停")))
    assert is_control_reply(r) and r.ok and fake.state == "paused"


def test_botcore_normal_message_goes_to_lock():
    _with(FakePlayback("playing"))
    core = _bare_core()
    for text in ("暂停一下讲讲这个", "帮我查一下天气"):
        try:
            asyncio.run(core.handle_message(_msg(text)))
        except AssertionError as e:
            assert "lock" in str(e)
        else:
            raise AssertionError(f"{text!r} 应该走到 lock")


def test_botcore_resume_when_idle_goes_to_lock():
    _with(FakePlayback("idle", fid=""))
    core = _bare_core()
    try:
        asyncio.run(core.handle_message(_msg("继续")))
    except AssertionError as e:
        assert "lock" in str(e)
    else:
        raise AssertionError("空闲时「继续」应该交给模型")


def test_botcore_skips_web_and_team():
    fake = _with(FakePlayback("playing"))
    core = _bare_core()
    for m in (_msg("暂停", channel="web"), _msg("暂停", channel="discord", is_team_task=True)):
        try:
            asyncio.run(core.handle_message(m))
        except AssertionError as e:
            assert "lock" in str(e)
        else:
            raise AssertionError("web / team 不该拦")
    assert fake.state == "playing"


if __name__ == "__main__":
    fails = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("  ✅", name)
            except Exception as e:  # noqa: BLE001
                fails += 1
                print("  ❌", name, "—", repr(e))
    print("FAIL" if fails else "ALL PASS")
    sys.exit(1 if fails else 0)
