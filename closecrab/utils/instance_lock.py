# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""同一台机器上，同一个 bot 只许跑一个实例。

## 为什么要有

崩溃重启时旧进程偶尔没退干净，变成父进程为 1 的孤儿，跟 run.sh 新拉起的那个
同时在线（tommy 2026-10-03、10-06、12-08 三次）。两个实例：

- 都连着聊天通道 —— 同一条消息被处理两遍；
- 共用一个 kilo serve（端口 4096）—— 每个实例启动 / 重连时都会把「不是自己起的」
  kilo serve 当孤儿杀掉再起一个，于是互相杀，正在跑的那一轮断掉，用户看到
  ``Cannot connect to host 127.0.0.1:4096``。

## 规则：新的赢

新实例拿不到锁，就让旧的退出再接手。理由：新实例是 run.sh 刚拉起的、有人管；
旧的多半是孤儿（run.sh 早没了），留它的话 run.sh 会一遍遍拉新实例、一遍遍撞锁。

自重启（exit 42）不受影响：旧进程先退出、锁随之释放，run.sh 才拉新的。

## 安全

- 锁用 ``flock``：进程死了内核自动释放，不会留下死锁文件。
- 只杀**命令行确实是这个 bot 的 closecrab 进程**的那个 pid（防 pid 被系统复用给别的进程），
  绝不杀自己、也绝不杀自己的父进程。
"""

from __future__ import annotations

import fcntl
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

log = logging.getLogger("closecrab.instance_lock")

#: 进程活着期间一直持有，别让它被垃圾回收关掉（关掉 fd 就是放锁）。
_lock_fd: int | None = None


def _read_pid(fd: int) -> int | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 64).decode().strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def _cmdline(pid: int) -> str:
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip()
    except Exception:
        log.debug("ps 取进程命令行失败", exc_info=True)
        return ""


def _is_same_bot(pid: int, bot_name: str) -> bool:
    cmd = _cmdline(pid)
    return "closecrab" in cmd and f"--bot {bot_name}" in cmd


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _wait_lock(fd: int, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _try_lock(fd):
            return True
        time.sleep(0.5)
    return _try_lock(fd)


def acquire(state_dir: str | os.PathLike, bot_name: str,
            term_wait: float = 15.0, kill_wait: float = 5.0) -> None:
    """拿到「本 bot 唯一实例」的锁；拿不到就让旧实例退出后再拿。实在拿不到就退出本进程。"""
    global _lock_fd
    path = Path(state_dir) / "instance.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)

    if not _try_lock(fd):
        old = _read_pid(fd)
        me, parent = os.getpid(), os.getppid()
        if old is None or old in (me, parent) or not _alive(old) or not _is_same_bot(old, bot_name):
            # 锁被占着却认不出是谁（或是自己 / 父进程）：不冒险杀，等它自己放。
            log.warning(f"[instance-lock] 锁被占用但持有者不可确认（pid={old}），等待 {term_wait:.0f}s")
            if not _wait_lock(fd, term_wait):
                log.error("[instance-lock] 拿不到锁，本实例退出，避免双实例")
                sys.exit(3)
        else:
            log.warning(f"[instance-lock] 发现旧实例还在跑（pid={old}，父进程 {_ppid(old)}），"
                        f"新的接手：先 SIGTERM 它")
            try:
                os.kill(old, signal.SIGTERM)
            except ProcessLookupError:
                pass
            if not _wait_lock(fd, term_wait):
                log.warning(f"[instance-lock] 旧实例 {term_wait:.0f}s 没退，SIGKILL pid={old}")
                try:
                    os.kill(old, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                if not _wait_lock(fd, kill_wait):
                    log.error("[instance-lock] 旧实例杀不掉、锁拿不到，本实例退出")
                    sys.exit(3)
            log.info(f"[instance-lock] 旧实例 pid={old} 已退出，接手")

    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, str(os.getpid()).encode())
    os.fsync(fd)
    _lock_fd = fd
    log.info(f"[instance-lock] 已持有 {path}（pid={os.getpid()}）")


def _ppid(pid: int) -> str:
    try:
        out = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() or "?"
    except Exception:
        log.debug("ps 取父进程失败", exc_info=True)
        return "?"
