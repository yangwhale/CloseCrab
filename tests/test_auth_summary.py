"""启动日志 `Components assembled: ... auth=...` 按当前主通道报白名单人数。

回归：以前一律打 Discord 的 `allowed_user_ids` 人数，主通道（host）bot 上永远是 0。
"""
from closecrab.main import auth_summary


def _cfg(**kw):
    base = {"allowed_user_ids": set(), "allowed_open_ids": set(), "allow_all": False}
    base.update(kw)
    return base


def test_host_reports_open_ids_not_discord():
    cfg = _cfg(allowed_open_ids={"ou_a", "ou_b"})
    assert auth_summary("feishu", cfg) == "host 2 open_ids"
    assert auth_summary("lark", cfg) == "host 2 open_ids"


def test_host_also_lists_discord_when_set():
    cfg = _cfg(allowed_open_ids={"ou_a"}, allowed_user_ids={1, 2, 3})
    assert auth_summary("feishu", cfg) == "host 1 open_ids; discord 3 users"


def test_discord_and_dingtalk_and_web():
    assert auth_summary("discord", _cfg(allowed_user_ids={1})) == "discord 1 users"
    assert auth_summary("dingtalk", _cfg(allowed_open_ids={"s1"})) == "dingtalk 1 staff_ids"
    assert auth_summary("web", _cfg()) == "web bearer token"


def test_allow_all_flagged():
    assert auth_summary("feishu", _cfg(allow_all=True)) == "host 0 open_ids; allow_all"
