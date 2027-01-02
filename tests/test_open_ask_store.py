"""未回答举手落盘：自重启后读回来（2027-01-02 Chris 报选项卡重启即消失）。"""

from closecrab.bot.open_ask import OpenAskStore
from tests._src import source_of


def test_roundtrip_survives_new_instance(tmp_path):
    p = tmp_path / "open_ask.bot.json"
    s = OpenAskStore(p)
    s["u1"] = ("先修哪个？", ["先修麦克风", "先做锁屏"], ["修麦克风", "切房间"])
    again = OpenAskStore(p)
    assert again["u1"] == ("先修哪个？", ["先修麦克风", "先做锁屏"], ["修麦克风", "切房间"])


def test_pop_and_clear_persist(tmp_path):
    p = tmp_path / "oa.json"
    s = OpenAskStore(p)
    s["a"] = ("q", [], [])
    s["b"] = ("q2", ["x"], ["X"])
    assert s.pop("a") == ("q", [], [])
    assert s.pop("missing", None) is None
    assert list(OpenAskStore(p)) == ["b"]
    s.clear()
    assert dict(OpenAskStore(p)) == {}


def test_corrupt_file_is_empty_not_crash(tmp_path):
    p = tmp_path / "oa.json"
    p.write_text("{not json", encoding="utf-8")
    assert dict(OpenAskStore(p)) == {}


def test_none_path_is_plain_memory():
    s = OpenAskStore(None)
    s["u"] = ("q", [], [])
    assert s.pop("u") == ("q", [], [])


def test_restart_continuation_turn_keeps_open_ask():
    # 自重启续接轮（[系统事件]）和表情通知（[系统通知]）都不算 Chris 回话
    src = source_of("closecrab.bot.turn")
    assert '"[系统事件]"' in src and '"[系统通知]"' in src and '"[from: Inbox"' in src
