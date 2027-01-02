"""没连飞书的 bot 从 App 发 /lkoff 要拒绝（2027-01-02：一关就没地方再发 /lkon）。"""

import asyncio

from closecrab.channels.host.commands import CommandsMixin


class _Fake(CommandsMixin):
    def __init__(self, feishu_link):
        self._feishu_link = feishu_link
        self.sent = []
        self.notices = []
        fake = self

        class _Core:
            async def broadcast_external(self, kind, text, source, **kw):
                fake.notices.append((kind, text))
        self._core = _Core()

    async def _async_send_text(self, chat_id, text):
        self.sent.append(text)


def test_lkoff_refused_without_feishu(monkeypatch):
    called = []
    import closecrab.bot.voice_client as vc
    monkeypatch.setattr(vc, "get_client", lambda: called.append(1))
    f = _Fake(False)
    asyncio.run(f._handle_text_command("/lkoff", "u", "c", "m"))
    assert not called
    assert f.sent and "/restart" in f.sent[0]
    # 没连飞书：拒绝的话同时推给 App，不然 App 上没有任何反应
    assert f.notices and f.notices[0][0] == "notice" and "/restart" in f.notices[0][1]


def test_lkoff_allowed_with_feishu(monkeypatch):
    class _C:
        def disable(self, what):
            return True, "已断开"
    import closecrab.bot.voice_client as vc
    monkeypatch.setattr(vc, "get_client", lambda: _C())
    f = _Fake(True)
    asyncio.run(f._handle_text_command("/lkoff", "u", "c", "m"))
    assert f.sent == ["已断开"]
    assert f.notices == []   # 连着飞书：回话只走飞书
