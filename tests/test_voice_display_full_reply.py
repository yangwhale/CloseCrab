#!/usr/bin/env python3
"""App 聊天框显示完整回复、TTS 只念过滤后的那份（2026-12-21）。

起因（Chris 12-21 22:34–22:35）：语音模式下 bot 回复里有一行放在 ```bash``` 里的命令，
飞书卡片是全的，App 里那条回复只剩念出来的几段 ——「那一行也没显示出来」。
根因：`BotCore.speak_text` 先 `keep_tagged_paragraphs_for_tts`（丢代码块 / 表格 / 分隔线），
再把**同一份**交给播放器，播放器收下时又把它推进 App（`publish_reply_text` → `lk.transcription`
＋影子行 `ccr-<fid>`）。所以 App 看到的就是给 TTS 滤过的文字。

要钉住的：
  1. `speech.pick_reply_display`：跟飞书卡片同一份（剥 `<voice-file>`、`<voice-summary>` 换引用块），
     代码块 / 表格 / 链接都在；不念的模式返回 ""
  2. `BotCore.speak_reply`：念的那份（`say_route` 第一个参数）照旧没有代码块；
     `display=` 是完整回复；通道的 `on_bot_speech`（飞书播放控制卡片）仍拿念的那份
  3. 播放器 `stream_speak_text(display=…)`：推 App 的是 display，没给就是念的那份（老调用方不变）
  4. `app.reply_text._reply_line`：剥情感标签但不碰代码块（缩进、方括号、空行）、
     不吃 markdown 链接文字 / 复选框 / 行内代码
  5. 影子行（`cc.history` 补拉用）存的也是完整回复
"""
import asyncio
import os
import sys
import tempfile
import threading
import types

sys.path.insert(0, ".")
os.environ.pop("STT_AB_DEBUG", None)

import pytest  # noqa: E402

from closecrab.channels.base import Channel  # noqa: E402
from closecrab.core import speech as S  # noqa: E402
from closecrab.core.auth import Auth  # noqa: E402
from closecrab.bot.botcore import BotCore  # noqa: E402
from closecrab.core.session import SessionManager  # noqa: E402
from closecrab.core.types import UnifiedMessage  # noqa: E402
from closecrab.playback import speak_queue  # noqa: E402
from closecrab.app import chat_shadow as app_chat_shadow  # noqa: E402
from closecrab.app import reply_text  # noqa: E402
from closecrab.livekit import room as lk_room  # noqa: E402
from closecrab.livekit import state as lk_state  # noqa: E402
from _livekit_harness import FakeVoiceClient, install_voice_client  # noqa: E402

VOICE_REPLY = (
    "[casually] 好，这行命令你直接跑。\n\n"
    "```bash\n"
    "kubectl get pods -n ns | grep [a]pp\n"
    "```\n\n"
    "| 项 | 值 |\n|---|---|\n| a | 1 |\n\n"
    "[suggestion] 跑完看 [日志](https://example.com/log) 就行。"
)


# ── 1. pick_reply_display ─────────────────────────────────────────────

def test_display_keeps_code_table_link_in_voice_mode():
    d = S.pick_reply_display(VOICE_REPLY, S.SPEECH_VOICE)
    assert "```bash\nkubectl get pods -n ns | grep [a]pp\n```" in d
    assert "| a | 1 |" in d and "[日志](https://example.com/log)" in d
    # 念的那份照旧：代码块、表格都没了
    spoken = S.keep_tagged_paragraphs_for_tts(S.pick_reply_speech(VOICE_REPLY, S.SPEECH_VOICE))
    assert "```" not in spoken and "kubectl" not in spoken and "| a |" not in spoken


def test_display_same_as_feishu_card_text():
    raw = "正文\n\n<voice-summary>[happily] 搞定</voice-summary>\n<voice-file>/tmp/a.ogg</voice-file>"
    # 飞书卡片：先剥 voice-file 再拆 voice-summary（host.py 回复收尾那两行）
    t, _ = S.extract_voice_file(raw)
    t, _ = S.extract_voice_summary(t)
    for mode in (S.SPEECH_VOICE, S.SPEECH_SUMMARY):
        assert S.pick_reply_display(raw, mode) == t == "正文\n\n> 🔊 搞定"


def test_display_empty_when_not_spoken():
    assert S.pick_reply_display(VOICE_REPLY, None) == ""
    assert S.pick_reply_display("", S.SPEECH_VOICE) == ""


def test_display_drops_sent_but_keeps_failed_send_file_lines():
    # App 直接看附件气泡 / 卡片：显示去掉「📎 已发到 App：…」，保留「⚠️ 没发 …」；TTS 两类都不念。
    raw = "[casually] 图发你了\n\n📎 已发到 App：chart.png\n⚠️ 没发 bad.png：文件不存在"
    for mode in (S.SPEECH_VOICE, S.SPEECH_SUMMARY):
        d = S.pick_reply_display(raw, mode)
        assert "📎" not in d and "chart.png" not in d
        assert "⚠️ 没发 bad.png：文件不存在" in d
    spoken = S.pick_reply_speech(raw, S.SPEECH_VOICE)
    assert "📎" not in spoken and "⚠️ 没发" not in spoken and "图发你了" in spoken


# ── 2. BotCore.speak_reply：念的、显示的分两份 ─────────────────────────

class Rec(Channel):
    def __init__(self):
        self.speech = []

    async def start(self): pass
    async def stop(self): pass
    async def send_message(self, target, text): pass
    async def send_to_user(self, user_key, text): pass

    async def on_bot_speech(self, user_key, text, *, fid="", heard_live=False, msg=None):
        self.speech.append(text)


def _msg(speech):
    async def _r(t):
        pass
    return UnifiedMessage(channel_type="feishu", user_id="ou_x", content="", reply=_r,
                          metadata={"chat_id": "oc_x", "speech": speech})


def _speak(speech, reply):
    vc = FakeVoiceClient()
    restore = install_voice_client(vc)
    ch = Rec()

    async def go():
        core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
        await core.on_channel_ready(ch)
        return await core.speak_reply(_msg(speech), reply)
    try:
        route = asyncio.run(go())
    finally:
        restore()
    return route, vc, ch


def test_voice_reply_speaks_filtered_but_displays_full():
    route, vc, ch = _speak(S.SPEECH_VOICE, VOICE_REPLY)
    assert route == "player"
    [(spoken, _fid)] = vc.said
    assert "```" not in spoken and "kubectl" not in spoken and "| a |" not in spoken
    assert spoken.startswith("[casually] 好，这行命令你直接跑。")
    [display] = vc.displays
    assert display == S.pick_reply_display(VOICE_REPLY, S.SPEECH_VOICE)
    assert "kubectl get pods" in display and "| a | 1 |" in display
    # 飞书那头（播放控制卡片）拿的还是念的那份，不受影响
    assert ch.speech == [spoken]


def test_summary_mode_tts_unchanged_display_full():
    reply = "## 标题\n- **一**\n```\ncode\n```"
    _, vc, _ = _speak(S.SPEECH_SUMMARY, reply)
    assert [t for t, _ in vc.said] == ["[casually] 标题\n一"]      # markdown_to_speech 那条路照旧
    assert vc.displays == [reply]


def test_speak_text_without_display_passes_none():
    """提示 / 后台回报直接调 speak_text：没有显示版，`display=None` ⇒ 播放器用念的那份。"""
    vc = FakeVoiceClient()
    restore = install_voice_client(vc)

    async def go():
        core = BotCore(auth=Auth(), session_mgr=SessionManager(state_dir=tempfile.mkdtemp()))
        await core.on_channel_ready(Rec())
        await core.speak_text("[casually] 你好", user_key="u")
    try:
        asyncio.run(go())
    finally:
        restore()
    assert vc.displays == [None]


# ── 3. 播放器收下时推 App 的是 display ─────────────────────────────────

async def _make_queue():
    return asyncio.Queue()


@pytest.fixture
def sidecar(monkeypatch):
    loop = asyncio.new_event_loop()
    th = threading.Thread(target=loop.run_forever, daemon=True)
    th.start()
    q = asyncio.run_coroutine_threadsafe(_make_queue(), loop).result(2)
    monkeypatch.setattr(speak_queue, "_voice_loop", loop)
    monkeypatch.setattr(speak_queue, "_speak_queue", q)
    monkeypatch.setattr(speak_queue, "_feishu_ref", None)
    monkeypatch.setattr(lk_room, "is_connected", lambda: True)

    async def _enqueue(text, fid, backend=""):   # 只看文字推给谁，不真去合成
        q.put_nowait((text, fid))
    monkeypatch.setattr(speak_queue, "_enqueue_speak", _enqueue)
    got = []
    monkeypatch.setattr(reply_text, "publish_reply_text", lambda text, fid, **kw: got.append((text, fid)))
    yield types.SimpleNamespace(got=got, q=q, loop=loop)
    loop.call_soon_threadsafe(loop.stop)
    th.join(2)


def test_player_publishes_display_text(sidecar):
    full = "[casually] 跑这行：\n\n```bash\nls -la\n```"
    assert speak_queue.stream_speak_text("[casually] 跑这行：", fid="f1", turn_log="L", display=full) is True
    assert sidecar.got == [(full, "f1")]
    # 进 TTS 队列的是念的那份
    queued = asyncio.run_coroutine_threadsafe(_drain(sidecar.q), sidecar.loop).result(2)
    assert queued == [("[casually] 跑这行：", "f1")]


async def _drain(q):
    await asyncio.sleep(0)
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_player_falls_back_to_spoken_text(sidecar):
    assert speak_queue.stream_speak_text("[casually] 好", fid="f2", turn_log="L") is True
    assert speak_queue.stream_speak_text("[casually] 好", fid="f3", turn_log="L", display="  ") is True
    assert sidecar.got == [("[casually] 好", "f2"), ("[casually] 好", "f3")]


# ── 4. _reply_line 认 markdown ──────────────────────────────────────────

def test_reply_line_keeps_code_block_verbatim():
    src = ("[casually] 跑这个：\n\n```bash\nif [ -f x ]; then\n    echo  \"a   b\"  [warmly]\n\n"
           "fi\n```\n\n[thinking]   看完再说")
    assert reply_text._reply_line(src) == ("跑这个：\n\n```bash\nif [ -f x ]; then\n    echo  \"a   b\"  [warmly]\n\n"
                                  "fi\n```\n\n看完再说")


def test_reply_line_keeps_links_checkboxes_inline_code():
    src = "[casually] 看 [GitHub](https://x.y)，`[casually]` 是标签\n- [ ] 待办\n- [x] 完成"
    assert reply_text._reply_line(src) == "看 [GitHub](https://x.y)，`[casually]` 是标签\n- [ ] 待办\n- [x] 完成"


def test_reply_line_old_behaviour_for_plain_speech():
    # 原来的纯口语回复：剥标签、并空白、多个空行并成一个 —— 跟改动前一样
    assert reply_text._reply_line("[casually] 你好  啊\n\n\n[warmly]  再见") == "你好 啊\n\n再见"
    assert reply_text._reply_line("[casually] 好。\n\n[casually] > 🔊 搞定") == "好。\n\n> 🔊 搞定"
    assert reply_text._reply_line("") == "" and reply_text._reply_line("[casually]") == ""


def test_reply_line_unclosed_fence_is_code_to_end():
    assert reply_text._reply_line("[casually] 看：\n```\n[a]  b\n") == "看：\n```\n[a]  b"


def test_reply_line_drops_sent_notice_keeps_warning_and_code_block():
    src = (
        "[casually] 看图\n\n"
        "[casually] 📎 已发到 App：chart.png\n"
        "  📎 已发到 App：second.pdf\n\n"
        "⚠️ 没发 secret.key：凭据 / 密钥类文件不外发\n\n"
        "已去掉 📎 已发到 App：行内说明不动\n\n"
        "```text\n📎 已发到 App：in-code.png\n```"
    )
    out = reply_text._reply_line(src)
    assert "chart.png" not in out and "second.pdf" not in out
    assert "⚠️ 没发 secret.key：凭据 / 密钥类文件不外发" in out
    assert "已去掉 📎 已发到 App：行内说明不动" in out
    assert "```text\n📎 已发到 App：in-code.png\n```" in out
    assert "\n\n\n" not in out
    assert reply_text._reply_line("📎 已发到 App：only.png") == ""
    assert reply_text._reply_line("[casually] 📎 已发到 App：only.png") == ""


def test_publish_reply_text_skips_when_only_sent_notice(monkeypatch):
    rows = []
    monkeypatch.setattr(app_chat_shadow, "record",
                        lambda seg, side, source, text, **kw: rows.append((seg, text)) or {})
    monkeypatch.setattr(lk_state, "_connected", False)
    reply_text.publish_reply_text("📎 已发到 App：only.png", "f10", source="app")
    assert rows == []
    reply_text.publish_reply_text("⚠️ 没发 bad.png：文件不存在\n📎 已发到 App：ok.png", "f11", source="app")
    assert rows == [("ccr-f11", "⚠️ 没发 bad.png：文件不存在")]


# ── 5. 影子行存完整回复 ─────────────────────────────────────────────────

def test_shadow_row_gets_full_reply(monkeypatch):
    rows = []
    monkeypatch.setattr(app_chat_shadow, "record",
                        lambda seg, side, source, text, **kw: rows.append((seg, text)) or {})
    monkeypatch.setattr(lk_state, "_connected", False)
    display = S.pick_reply_display(VOICE_REPLY, S.SPEECH_VOICE)
    reply_text.publish_reply_text(display, "f9", log="L", queued=True)
    [(seg, text)] = rows
    assert seg == "ccr-f9"
    assert "```bash\nkubectl get pods -n ns | grep [a]pp\n```" in text
    assert "| a | 1 |" in text and "[日志](https://example.com/log)" in text
    assert "[casually]" not in text and "[suggestion]" not in text


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
