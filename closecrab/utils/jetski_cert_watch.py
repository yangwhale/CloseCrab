"""Jetski 打不开时的证书看门狗。

有的机器上 Jetski CLI 所在的目录要等用户本人刷新过本机凭据才能读，重启后、刷新前
exec 它会报 ENOKEY（"Required key not available"）。2026-12-18 那次 bot 七点五十四分
就起来了，却因此哑了两个半小时：退到 dsh 也超时，没人知道。

这里做三件事：检测 ENOKEY、发一次飞书提醒、后台轮询到能读为止再发一条「已恢复」。
刷新凭据要用户本人操作（通常要插安全密钥），只能提醒，不能替用户做。
提醒里写的刷新方法取自 JETSKI_CERT_REFRESH_HINT（没设就只说「刷新本机凭据」）。
"""

import errno
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger("closecrab.jetski_cert_watch")

POLL_SECONDS = 60


def refresh_hint() -> str:
    return os.environ.get("JETSKI_CERT_REFRESH_HINT", "").strip() or "刷新本机凭据"
_lock = threading.Lock()
_watching = False


def is_enokey(exc: BaseException | None) -> bool:
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno == errno.ENOKEY:
            return True
        if "Required key not available" in str(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def probe(path: str) -> bool | None:
    """True 能读；False 是 ENOKEY（证书没刷）；None 是别的问题（不归这里管）。"""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.read(fd, 1)
        finally:
            os.close(fd)
        return True
    except OSError as e:
        return False if e.errno == errno.ENOKEY else None


def _notify(bot_name: str, text: str) -> None:
    script = Path.home() / "CloseCrab" / "scripts" / "feishu-notify.py"
    try:
        subprocess.run([sys.executable, str(script), text],
                       env={**os.environ, "BOT_NAME": bot_name},
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except Exception as e:
        log.warning("飞书提醒发送失败: %s", e)


def _watch_loop(bot_name: str, path: str) -> None:
    global _watching
    host = os.uname().nodename
    _notify(bot_name, f"⚠️ {bot_name} 在 {host} 上打不开 Jetski：本机凭据没刷新（多半是机器刚重启）。"
                      f"请在这台机器上{refresh_hint()}，刷完我会自动恢复，不用重启我。")
    start = time.time()
    while True:
        time.sleep(POLL_SECONDS)
        if probe(path):
            mins = int((time.time() - start) / 60)
            log.info("Jetski CLI 恢复可读（等了 %d 分钟）", mins)
            _notify(bot_name, f"✅ 证书已刷新，Jetski 恢复了（等了 {mins} 分钟），可以继续找我。")
            break
    with _lock:
        _watching = False


def ensure_watch(bot_name: str, path: str) -> bool:
    """CLI 是 ENOKEY 就起看门狗（已在看则跳过）。返回当前是否处于 ENOKEY。"""
    global _watching
    if probe(path) is not False:
        return False
    with _lock:
        if _watching:
            return True
        _watching = True
    log.error("Jetski CLI %s 读不了 (ENOKEY)，等用户刷新凭据；已发飞书提醒", path)
    threading.Thread(target=_watch_loop, args=(bot_name, path),
                     name="jetski-cert-watch", daemon=True).start()
    return True
