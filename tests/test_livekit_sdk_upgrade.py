"""livekit rtc SDK 1.1.8 → 1.3.0（2026-12-14）：锁文件、deploy 装法、日志降噪。

为什么升：1.1.8 收字节流有原生内存泄漏（同一进程每收 50 MB，RSS 涨 50 MB 不回落），
App 收发附件全走字节流。真房间回归见 `scripts/app-livekit-e2e.py`（含 `--leak N`）。
"""
import logging
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ver(s):
    return tuple(int(x) for x in s.split("."))


def test_voice_lock_pins_rtc_at_least_130():
    lock = open(os.path.join(ROOT, "requirements/voice.lock")).read()
    m = re.search(r"^livekit==([0-9.]+)$", lock, re.M)
    assert m, "voice.lock 里没有 livekit=="
    assert _ver(m.group(1)) >= (1, 3, 0)


def test_deploy_installs_voice_lock_without_resolver():
    """livekit-agents 硬钉 livekit==1.1.8，跟锁里的 1.3.0 冲突 —— 不 --no-deps 的话 pip 整份拒装。"""
    sh = open(os.path.join(ROOT, "deploy.sh")).read()
    line = [ln for ln in sh.splitlines() if '-r "$VOICE_LOCK"' in ln]
    assert line and all("--no-deps" in ln for ln in line), line


def test_installed_rtc_is_new_enough():
    from livekit import rtc
    assert _ver(rtc.__version__) >= (1, 3, 0), rtc.__version__


def _record(target, level):
    return logging.LogRecord("livekit", level, __file__, 1, "%s:%s:%s - %s",
                             (target, 1, "m", "msg"), None)


def test_libwebrtc_noise_demoted_but_sdk_errors_kept():
    from closecrab.voice import livekit_out  # noqa: F401  —— import 时挂上过滤器
    lg = logging.getLogger("livekit")
    f = next(x for x in lg.filters if type(x).__name__ == "_QuietLibwebrtc")
    old = lg.level
    try:
        lg.setLevel(logging.INFO)
        r = _record("libwebrtc", logging.ERROR)
        assert f.filter(r) is False and r.levelno == logging.DEBUG
        r = _record("livekit::room", logging.ERROR)
        assert f.filter(r) is True and r.levelno == logging.ERROR
        r = _record("libwebrtc", logging.CRITICAL)
        assert f.filter(r) is True
        lg.setLevel(logging.DEBUG)
        assert f.filter(_record("libwebrtc", logging.WARNING)) is True
    finally:
        lg.setLevel(old)


def test_filter_installed_once():
    from closecrab.voice import livekit_out  # noqa: F401
    n = sum(1 for x in logging.getLogger("livekit").filters if type(x).__name__ == "_QuietLibwebrtc")
    assert n == 1
