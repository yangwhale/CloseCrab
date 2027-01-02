"""没连飞书的 bot 从 App 发 /lkoff 要拒绝（2027-01-02：一关就没地方再发 /lkon）。"""

import asyncio

from closecrab.channels.host.commands import CommandsMixin


class _Fake(CommandsMixin):
    def __init__(self, feishu_link):
        self._feishu_link = feishu_link
        self.sent = []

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


def test_lkoff_allowed_with_feishu(monkeypatch):
    class _C:
        def disable(self, what):
            return True, "已断开"
    import closecrab.bot.voice_client as vc
    monkeypatch.setattr(vc, "get_client", lambda: _C())
    f = _Fake(True)
    asyncio.run(f._handle_text_command("/lkoff", "u", "c", "m"))
    assert f.sent == ["已断开"]
