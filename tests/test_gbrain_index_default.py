"""GBrain 索引注入要显式 opt-in（2027-01-02）：没写 gbrain_index.enabled 的 bot 不注入。

以前缺省当作开，没设字段的 bot（包括对外网页 bot）会把私人记忆副本注入 system prompt。
"""
from _src import source_of  # noqa: E402
import pytest

from closecrab.main import gbrain_index_enabled


@pytest.mark.parametrize("cfg", [None, {}, {"list_limit": 30}, {"enabled": False},
                                 {"enabled": "true"}, {"enabled": 1}, "yes"])
def test_off_unless_explicit_true(cfg):
    assert gbrain_index_enabled(cfg) is False


def test_on_when_explicit_true():
    assert gbrain_index_enabled({"enabled": True}) is True


def test_main_gates_injection_on_helper():
    src = source_of("closecrab.main")
    assert "if gbrain_index_enabled(gbrain_cfg):" in src
    assert 'gbrain_cfg.get("enabled", True)' not in src
