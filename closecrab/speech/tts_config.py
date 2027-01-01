"""TTS 模型 / 音色配置 — 存 Firestore，on_snapshot 实时生效，故意做成零重依赖的小模块。

## 字段与优先级（2026-12-31 起）

- `bots/{name}.tts = {model?, voice?}`：按 bot 覆盖
- `config/global.tts = {model?, voice?}`：全局默认

模型：环境变量 `TTS_MODEL`（调试用，会把值钉死）> `bots/{name}.tts.model`
      > `config/global.tts.model` > 代码默认值 `DEFAULT_TTS_MODEL`
音色：`bots/{name}.tts.voice` > 旧字段 `bots/{name}.channels.discord.tts_voice`（兼容读，不删）
      > `config/global.tts.voice` > 没有就抛（宁可响亮失败，不悄悄用一个说不清来源的值）

以前模型还读本机文件 `~/.closecrab/tts_model`，这条路已去掉 —— 同一个 bot 的配置
散在 Firestore 和各台机器的文件里，换机器 / 加 bot 时谁也说不清它到底用的哪个模型。

## 生命周期

`start(bot_name)` 同步读一次两个文档，然后在两个文档上挂 on_snapshot，值放内存；
`tts_model()` / `tts_voice()` 是同步、零 IO 的读取。改了 Firestore 不用重启，
下一句话就生效（LiveKit GeminiTTS 按会话定型，对新会话生效）。

on_snapshot 的坑（见 closecrab/infra/firestore_inbox.py）：回调在 SDK 后台线程跑，
异常不吞的话线程静默死掉；监听本身也可能静默断开。所以这里：回调整个包 try；
一条守护线程每 HEALTH_CHECK_INTERVAL 秒看一次 `watch.is_active`（本地属性，不走网络），
死了就重挂（失败指数退避）并重读一次；另外每 RESUBSCRIBE_INTERVAL 强制重挂一次，
兜 is_active 仍为 True 的静默断流。不做定时轮询。

## 为什么零重依赖

音色以前住在 discord_voice_sidecar 里，而那个模块顶层 `import audioop` —— audioop 在
Python 3.13 被 PEP 594 移除，3.14 上直接 ImportError，读个音色都会把整条语音消息路径带崩。
所以这里只依赖 google.cloud.firestore（还是函数内懒加载），谁都能安全 import。
"""

from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger("closecrab.tts_config")

DEFAULT_TTS_MODEL = "gemini-3.8-flash-tts"

HEALTH_CHECK_INTERVAL = 30.0     # 秒：看一次 watch.is_active
RESUBSCRIBE_INTERVAL = 3600.0    # 秒：强制重挂，兜静默断流
BACKOFF_INITIAL = 2.0
BACKOFF_MAX = 300.0
READ_TIMEOUT = 10.0


# ── 纯函数：从两份文档算出生效值（单测直接测它们）──

def _tts_block(data: dict | None) -> dict:
    block = (data or {}).get("tts")
    return block if isinstance(block, dict) else {}


def _s(v) -> str:
    return str(v).strip() if v is not None else ""


def resolve_model(bot_name: str, bot_data: dict | None, global_data: dict | None,
                  env: str | None = None) -> tuple[str, str]:
    """返回 (模型, 来源)。env 传 None 时读 os.environ['TTS_MODEL']。"""
    env = _s(os.environ.get("TTS_MODEL", "") if env is None else env)
    if env:
        return env, "环境变量 TTS_MODEL"
    v = _s(_tts_block(bot_data).get("model"))
    if v:
        return v, f"bots/{bot_name}.tts"
    v = _s(_tts_block(global_data).get("model"))
    if v:
        return v, "config/global.tts"
    return DEFAULT_TTS_MODEL, "代码默认值"


def resolve_voice(bot_name: str, bot_data: dict | None,
                  global_data: dict | None) -> tuple[str, str]:
    """返回 (音色, 来源)；都没配返回 ("", "")。"""
    v = _s(_tts_block(bot_data).get("voice"))
    if v:
        return v, f"bots/{bot_name}.tts"
    legacy = (((bot_data or {}).get("channels") or {}).get("discord") or {})
    v = _s(legacy.get("tts_voice")) if isinstance(legacy, dict) else ""
    if v:
        return v, f"bots/{bot_name}.channels.discord.tts_voice"
    v = _s(_tts_block(global_data).get("voice"))
    if v:
        return v, "config/global.tts"
    return "", ""


# ── 实时配置 ──

class LiveTTSConfig:
    """持有 bots/{name} 与 config/global 两份文档的 tts 相关内容，on_snapshot 实时更新。"""

    def __init__(self, bot_name: str, client=None):
        self.bot_name = bot_name or ""
        self._client = client
        self._lock = threading.RLock()
        self._docs: dict[str, dict] = {"bot": {}, "global": {}}
        self._watches: dict[str, object] = {}
        self._subscribed_at: dict[str, float] = {}
        self._fail: dict[str, int] = {}
        self._next_try: dict[str, float] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 上次算出的生效值（不含环境变量），用于「变化才打日志」
        self._model = (DEFAULT_TTS_MODEL, "代码默认值")
        self._voice = ("", "")
        self._started = False   # 启动那次同步读不算「变化」，start() 末尾统一打一行

    # —— Firestore 句柄 ——
    def _db(self):
        if self._client is None:
            from google.cloud import firestore
            from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
            self._client = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        return self._client

    def _ref(self, key: str):
        db = self._db()
        if key == "bot":
            return db.collection("bots").document(self.bot_name)
        return db.collection("config").document("global")

    def _keys(self) -> list[str]:
        return ["bot", "global"] if self.bot_name else ["global"]

    # —— 读取 / 更新 ——
    def _read(self, key: str) -> None:
        snap = self._ref(key).get(timeout=READ_TIMEOUT)
        self._set_doc(key, (snap.to_dict() or {}) if snap.exists else {})

    def _set_doc(self, key: str, data: dict) -> None:
        with self._lock:
            self._docs[key] = data or {}
            self._recompute()

    def _recompute(self) -> None:
        bot_d, glob_d = self._docs["bot"], self._docs["global"]
        model = resolve_model(self.bot_name, bot_d, glob_d, env="")
        voice = resolve_voice(self.bot_name, bot_d, glob_d)
        if not self._started:
            self._model, self._voice = model, voice
            return
        if model != self._model:
            log.info("TTS 模型 %s → %s（来源 %s）", self._model[0], model[0], model[1])
            self._model = model
        if voice != self._voice:
            if voice[0]:
                log.info("TTS 音色 %s → %s（来源 %s）", self._voice[0] or "(未配)", voice[0], voice[1])
            else:
                log.error("TTS 音色 %s → (未配)：bots/%s.tts.voice / channels.discord.tts_voice / "
                          "config/global.tts.voice 都没有，任何 TTS 调用都会直接报错",
                          self._voice[0] or "(未配)", self.bot_name or "<bot>")
            self._voice = voice

    def model(self) -> tuple[str, str]:
        env = _s(os.environ.get("TTS_MODEL", ""))
        if env:
            return env, "环境变量 TTS_MODEL"
        return self._model

    def voice(self) -> tuple[str, str]:
        return self._voice

    # —— on_snapshot ——
    def _make_callback(self, key: str):
        def _cb(doc_snapshots, changes, read_time):
            # SDK 后台线程：任何异常都必须吞掉，否则监听线程静默死掉
            try:
                snap = doc_snapshots[0] if doc_snapshots else None
                data = (snap.to_dict() or {}) if (snap is not None and snap.exists) else {}
                self._set_doc(key, data)
            except Exception as e:
                log.error("TTS 配置 on_snapshot 回调异常（已吞掉，监听继续）[%s]: %s",
                          key, e, exc_info=True)
        return _cb

    def _subscribe(self, key: str) -> None:
        old = self._watches.pop(key, None)
        if old is not None:
            try:
                old.unsubscribe()
            except Exception as e:
                log.debug("退订旧 TTS 配置监听失败（可忽略）[%s]: %s", key, e)
        self._watches[key] = self._ref(key).on_snapshot(self._make_callback(key))
        self._subscribed_at[key] = time.monotonic()

    def _resubscribe(self, key: str, reason: str) -> None:
        """重挂 + 重读一次；失败按指数退避排下次。"""
        try:
            self._subscribe(key)
            self._read(key)
            if self._fail.get(key):
                log.info("TTS 配置监听已恢复 [%s]（%s）", key, reason)
            else:
                log.info("TTS 配置监听已重挂 [%s]（%s）", key, reason)
            self._fail[key] = 0
            self._next_try.pop(key, None)
        except Exception as e:
            n = self._fail.get(key, 0) + 1
            self._fail[key] = n
            delay = min(BACKOFF_MAX, BACKOFF_INITIAL * (2 ** (n - 1)))
            self._next_try[key] = time.monotonic() + delay
            log.warning("TTS 配置监听重挂失败 [%s]（%s，第 %d 次），%.0fs 后再试: %s",
                        key, reason, n, delay, e)

    def check_once(self) -> None:
        """守护线程每轮做的事，拆出来便于单测。"""
        now = time.monotonic()
        for key in self._keys():
            if self._stop.is_set():
                return
            if key in self._next_try:
                if now >= self._next_try[key]:
                    self._resubscribe(key, "上次重挂失败，退避后重试")
                continue
            w = self._watches.get(key)
            try:
                alive = w is not None and bool(w.is_active)
            except Exception:
                log.debug("读 Firestore 监听状态失败，按已断开重挂", exc_info=True)
                alive = False
            if not alive:
                log.warning("TTS 配置监听已断开 [%s]，重新挂上", key)
                self._resubscribe(key, "监听断开")
            elif now - self._subscribed_at.get(key, now) >= RESUBSCRIBE_INTERVAL:
                self._resubscribe(key, "定期重挂，兜静默断流")

    def _supervise(self) -> None:
        while not self._stop.wait(HEALTH_CHECK_INTERVAL):
            try:
                self.check_once()
            except Exception as e:
                log.error("TTS 配置守护线程异常（继续）: %s", e, exc_info=True)

    def start(self) -> None:
        for key in self._keys():
            try:
                self._read(key)
            except Exception as e:
                log.warning("读取 TTS 配置失败 [%s]: %s", key, e)
            try:
                self._subscribe(key)
            except Exception as e:
                log.warning("挂 TTS 配置监听失败 [%s]，稍后重试: %s", key, e)
                self._fail[key] = 1
                self._next_try[key] = time.monotonic() + BACKOFF_INITIAL
        with self._lock:
            self._started = True
            self._recompute()   # 启动期间若已有回调到达，以最新文档为准
        m, v = self.model(), self.voice()
        log.info("TTS 模型: %s（来源 %s）", m[0], m[1])
        if v[0]:
            log.info("TTS 音色: %s（来源 %s）", v[0], v[1])
        else:
            log.error("bots/%s 没配 TTS 音色（tts.voice / channels.discord.tts_voice / "
                      "config/global.tts.voice 都没有），任何 TTS 调用都会直接报错",
                      self.bot_name or "<bot>")
        self._thread = threading.Thread(target=self._supervise, daemon=True,
                                        name="tts-config-watch")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for key, w in list(self._watches.items()):
            try:
                w.unsubscribe()
            except Exception:
                log.debug("退订 TTS 配置监听失败（忽略）", exc_info=True)
        self._watches.clear()


_live: LiveTTSConfig | None = None
_live_lock = threading.Lock()


def start(bot_name: str, client=None) -> LiveTTSConfig:
    """启动（幂等）。同一进程换 bot 名时停掉旧的再起新的。"""
    global _live
    with _live_lock:
        if _live is not None and _live.bot_name == (bot_name or ""):
            return _live
        if _live is not None:
            _live.stop()
        _live = LiveTTSConfig(bot_name, client=client)
        _live.start()
        return _live


def stop() -> None:
    global _live
    with _live_lock:
        if _live is not None:
            _live.stop()
        _live = None


def tts_model() -> str:
    """当前 TTS 模型（同步、零 IO）。没 start 过时只看环境变量和代码默认值。"""
    if _live is not None:
        return _live.model()[0]
    return resolve_model("", None, None)[0]


def apply_tts_voice(bot_name: str) -> str:
    """兼容旧入口：启动实时配置并返回当前音色（没配返回空串）。

    在 bot_voice_client.start() 里无条件调用一次 —— 不能挂在 Discord sidecar 的启动流程里，
    否则 /discordoff 之后重启就静默失效（2026-08-09 小爱因此用上了别人的声音）。
    """
    return start(bot_name).voice()[0]


def tts_voice() -> str:
    """当前音色（同步、零 IO）。没配就抛 —— 宁可响亮失败，也不要悄悄用一个谁也说不清来源的值。"""
    v = _live.voice()[0] if _live is not None else ""
    if not v:
        name = (_live.bot_name if _live is not None else "") or "<bot>"
        raise RuntimeError(
            f"TTS 音色未配置: 请设 bots/{name}.tts.voice"
            "（或旧字段 channels.discord.tts_voice，或全局 config/global.tts.voice）"
        )
    return v
