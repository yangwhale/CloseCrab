"""模型自重启 marker（`.self_restart`）的消费：所有通道共用的一份。

模型想重启自己（改完自己的代码要生效）时跑 `scripts/self-restart.py`，它只在
state 目录里写一个 `.self_restart`（带一句续接 note）。**谁来读它、什么时候读**
是这个模块管的事。

## 为什么要单独一个模块

原来消费逻辑只写在飞书通道的 `_check_self_restart` 里，挂在两处轮次收尾上
（人类消息 `_handle_message_async`、inbox `_execute_task`）。可一轮结束的路
不止这两条：

- **后台汇报轮**：后台子 agent 跑完，CLI 在两轮之间自己开一轮
  （task-notification），回复走 `BotCore._deliver_bg_result` 直接发出去，
  根本碰不到通道的收尾。2026-12-14 23:20、12-15 12:2x 两次：marker 写在
  这种轮里，一直躺到 Chris 下一条消息那一轮结束才被读，修复晚半小时上线，
  他测到的是旧代码。
- **App（LiveKit）进来、BotCore 自己跑的轮**（飞书接不了的时候）。
- **Discord / 钉钉**：一处都没挂，system prompt 却告诉每个 bot 都能自重启。

所以收成两层：

1. `consume_marker()` —— 读、删、冷却、写 `.restart_greet`、等语音播完、
   请求 exit 42。每个主通道的 `check_self_restart()` 都只是把「往哪发提示」
   「怎么停」两件事交给它。
2. BotCore 在**每一种**轮次收尾都调主通道的 `check_self_restart()`
   （`BotCore.after_turn`），再加一个空闲轮询兜底（`idle_watch`）：以后再冒出
   新的轮次类型漏检，最多晚几十秒。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Awaitable, Callable, Optional, Union

log = logging.getLogger("closecrab.core.self_restart")

MARKER = ".self_restart"
GREET = ".restart_greet"
#: 有意重启前写下、boot 后读：聊天里补一行「重启完成」（Chris 12-22 17:14：App 上重启没有任何状态）。
#: 跟 `.restart_greet` 分开：那个要跑一轮 LLM、而且不一定有；这个只是一行字，每次有意重启都有。
NOTICE = ".restart_notice"
#: 重启前后各念一句（Chris 12-22 17:21：锁着屏看不见那两行字）。≤30 字、固定写法 ⇒ 念过一次就有语音缓存，直接播。
SPEAK_BEFORE = "我要重启了，稍等。"
SPEAK_AFTER = "重启好了。"

#: boot 后这段时间内拒绝自重启，防无限循环。重启后的续接轮也是真 LLM 轮，它要是又写
#: marker 而没有冷却就会循环自杀；exit 42 不算崩溃，run.sh 的「连崩 >10 次」拦不住。
COOLDOWN_S = 45.0

#: 空闲兜底：每隔多久看一眼 marker。
IDLE_POLL_S = 15.0
#: 空闲兜底：最后一次看到「有轮在跑」之后，至少安静这么久才动手。
#: 正常轮次「锁放了 → 回复发出 → 收尾自己读 marker」那几秒要让给收尾去做，
#: 不能抢在回复发出之前把进程停掉。
IDLE_GRACE_S = 20.0

#: 进程启动时刻（模块第一次被 import ≈ boot）。没有自己 `_boot_time` 的通道用它算冷却。
PROCESS_START = time.time()

Notify = Callable[[str], Awaitable[None]]
RequestRestart = Callable[[], Union[None, Awaitable[None]]]


def marker_path(state_dir: Optional[Path]) -> Optional[Path]:
    return Path(state_dir) / MARKER if state_dir else None


def speak(text: str) -> bool:
    """念一句重启状态（中间提示那一档：正式回复在念 / 用户暂停着就不念）。没出口、出错都返回 False，不挡重启。"""
    try:
        from ..voice.bot_voice_client import get_client
        vc = get_client()
        ok, why = vc.hint_allowed()
        if not ok:
            log.info("重启状态不念（%s）: %s", why, text)
            return False
        return bool(vc.say(text, zello_fallback=False))
    except Exception:
        log.debug("重启状态念不出来", exc_info=True)
        return False


def write_notice(state_dir: Optional[Path], chat_id: str = "") -> None:
    """马上要退出了：记下此刻，boot 后 `take_notice` 算断开了多久。失败不挡重启。"""
    if not state_dir:
        return
    try:
        (Path(state_dir) / NOTICE).write_text(json.dumps({"chat_id": chat_id, "ts": time.time()}))
    except OSError as e:
        log.warning("写 %s 失败: %s", NOTICE, e)


def take_notice(state_dir: Optional[Path]) -> Optional[dict]:
    """boot 时读一次就删。没有 / 读不懂返回 None（崩溃重启不会有这个文件）。"""
    if not state_dir:
        return None
    p = Path(state_dir) / NOTICE
    try:
        raw = p.read_text()
        p.unlink()
        info = json.loads(raw)
        return info if isinstance(info, dict) else None
    except (OSError, ValueError):
        return None


def done_text(info: dict, version: str = "", now: Optional[float] = None) -> str:
    """「✅ 重启完成（断开 11 秒，版本 61dc433）」。时间对不上（时钟跳了、隔了很久）就不写秒数。"""
    try:
        gap = int((now if now is not None else time.time()) - float(info.get("ts")))
    except (TypeError, ValueError):
        gap = -1
    parts = ([f"断开 {gap} 秒"] if 0 <= gap <= 600 else []) + ([f"版本 {version}"] if version else [])
    return "✅ 重启完成" + (f"（{'，'.join(parts)}）" if parts else "")


def code_version() -> str:
    """此刻代码的短提交号；拿不到就空。"""
    import subprocess
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5,
                           cwd=str(Path(__file__).resolve().parent))
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def pending(state_dir: Optional[Path]) -> bool:
    """state 目录里有没有一个还没消费的 marker。"""
    p = marker_path(state_dir)
    try:
        return bool(p and p.exists())
    except OSError:
        return False


async def _wait_voice_idle() -> None:
    """⚠️ **必须等语音播完再退出。**

    发语音那条路（`stream_speak_text`）是 fire-and-forget，文字一发完就
    返回，声音在后台慢慢念。平时没问题，进程要退出时就致命：

      2026-09-17 实测 —— `Self-restart triggered` 打在 04:55:17,929，
      `TTS 分批: 561c → 5 批` 打在 04:55:17,933，**相隔 4 毫秒**，
      随即 loop.stop()。那条播报连第一批都没生成完。

    而「重启前那条回复」恰恰是最长的一类（要交代改了什么、为什么重启）——
    **最需要被听完的那一条，是最必然被切掉的那一条。**

    用户看到的现象跟 TTS 分批欠载一模一样（「只播出第一句」），
    所以这个 bug 一直藏在那个 bug 后面。

    超时上限 180s：宁可切掉尾巴也不能让进程永远退不掉。
    """
    try:
        from ..voice.bot_voice_client import get_client
        waited = await get_client().wait_idle(timeout=180.0)
        if waited > 1.0:
            log.info("自重启前等语音播完: %.1fs", waited)
    except Exception:
        log.debug("等语音播完失败，直接重启", exc_info=True)


async def consume_marker(
    state_dir: Optional[Path],
    boot_time: float,
    *,
    user_key: str,
    chat_id: str,
    notify: Optional[Notify],
    request_restart: RequestRestart,
    cooldown: float = COOLDOWN_S,
    write_greet: bool = True,
    origin: str = "",
) -> bool:
    """有 marker 就消费它，返回是否真的请求了重启。

      1. 先读再删（中途崩溃下次 boot 不会重复消费）。坏 JSON 也删，照样重启。
      2. 冷却：boot 后不足 `cooldown` 秒 ⇒ 拒绝，**并且要说出来**（静默拒绝会让
         模型以为重启成功，拿着旧代码继续汇报）。
      3. 有 note 且 `write_greet` ⇒ 把 note + user_key/chat_id 写进
         `.restart_greet`，让重启后第一轮接着干。
      4. 等语音播完，再调 `request_restart()`（各通道自己的干净通道 → exit 42）。
         绝不 kill 自己（kill = 子进程自杀 + 137 不重启）。

    `notify(text)` 往用户那边发一行提示，None 表示找不到地方发（只记日志）。
    `origin` 只用于日志：哪条路发现的（turn / background / idle …）。
    """
    marker = marker_path(state_dir)
    if marker is None or not marker.exists():
        return False
    try:
        info = json.loads(marker.read_text())
        if not isinstance(info, dict):
            info = {}
    except Exception:
        log.warning(".self_restart 读不了或不是合法 JSON，按没有留言处理", exc_info=True)
        info = {}
    try:
        marker.unlink()
    except Exception:
        log.warning("删 .self_restart 失败：重启后过了冷却期可能会再被消费一次", exc_info=True)

    async def _say(text: str) -> None:
        if notify is None:
            return
        try:
            await notify(text)
        except Exception:
            log.debug("自重启提示发送失败", exc_info=True)

    note = str(info.get("note") or "").strip()
    elapsed = time.time() - boot_time
    if elapsed < cooldown:
        log.warning(
            f"Self-restart refused: cooldown ({elapsed:.0f}s < {cooldown}s since boot)"
            f" [origin={origin or '?'}]"
        )
        await _say(
            f"⚠️ 自重启被冷却锁拦下（boot 后仅 {elapsed:.0f}s，"
            f"需 ≥{int(cooldown)}s）。防无限重启循环，已忽略。"
        )
        return False

    if note and write_greet:
        try:
            (Path(state_dir) / GREET).write_text(json.dumps({
                "user_key": user_key,
                "chat_id": chat_id,
                "note": note,
                "ts": time.time(),
            }))
        except Exception as e:
            log.warning(f"Failed to write .restart_greet for self-restart: {e}")

    log.info(
        f"Self-restart triggered by model (note={note[:80]!r}, origin={origin or '?'}, "
        f"user={user_key[:12] if user_key else '-'}, chat={'yes' if chat_id else 'none'})"
    )
    if note and write_greet:
        await _say("🔄 准备重启，等语音念完就断开…（留言已存，重启后接着做）")
    elif note:
        # 这个通道 boot 时没有续接轮（Discord / 钉钉），留言只能当场交给用户
        await _say(f"🔄 自重启中…（这个通道重启后不会自动续接，留言：{note[:300]}）")
    else:
        await _say("🔄 准备重启，等语音念完就断开…")

    await _wait_voice_idle()
    if speak(SPEAK_BEFORE):
        await asyncio.sleep(0.3)        # 等它进播放队列，不然下面一看「没在放」就过去了
        await _wait_voice_idle()
    write_notice(state_dir, chat_id)

    res = request_restart()
    if hasattr(res, "__await__"):
        await res
    return True
