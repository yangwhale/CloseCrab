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

"""JetskiACPWorker: Jetski CLI (`jetski acp`) as a persistent ACP worker.

The Jetski CLI speaks the same Agent Client Protocol as `gemini --acp`, so
the JSON-RPC plumbing, streaming translation, interrupt and session handling
are inherited from GeminiACPWorker. What differs:

  - spawn: `<cli> acp [$JETSKI_EXTRA_ARGS] --dangerously-skip-permissions`
    (the binary and any extra flags come from the host: JETSKI_BIN /
    JETSKI_EXTRA_ARGS; nothing host-specific is written in this repo)
  - system prompt: passed via session `_meta.antigravity.systemPrompt.append`
    (advertised in initialize) instead of a GEMINI.md file, on session/new
    only (see _session_meta / _try_load_session for why not on load)
  - MCP: Jetski loads ~/.gemini/jetski/mcp_config.json itself
  - model: `session/set_model` after the session exists, only if the id is
    in the server's availableModels (Firestore ids from other workers are
    ignored rather than failing the turn)
  - usage: final result carries `usage.inputTokens`/... and the stream sends
    `usage_update {used,size}` for context occupancy
"""

import asyncio
import hashlib
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .acp_subagent import ACPSubagentTracker, is_subagent_call, subagent_args
from .gemini_acp import GeminiACPWorker
from .jetski_subagents import SubagentWatch, read_new, read_roster, transcript_path

log = logging.getLogger("closecrab.workers.jetski_acp")

# Linux: no built-in path. Set JETSKI_BIN or put `jetski` on PATH.
DEFAULT_JETSKI_BIN = "jetski"
_MACOS_JETSKI_BIN = "/usr/local/bin/jetski"
_SHELL_NAMES = ("bash", "sh", "zsh")


def _resolve_jetski_bin(explicit: str | None = None) -> str:
    env_bin = explicit or os.environ.get("JETSKI_BIN")
    if env_bin:
        return env_bin
    if sys.platform == "darwin":
        if os.access(_MACOS_JETSKI_BIN, os.X_OK):
            return _MACOS_JETSKI_BIN
        found = shutil.which("jetski") or shutil.which("agy")
        if found:
            return found
        agy_local = str(Path.home() / ".local" / "bin" / "agy")
        if os.access(agy_local, os.X_OK):
            return agy_local
        return _MACOS_JETSKI_BIN
    return shutil.which("jetski") or DEFAULT_JETSKI_BIN


def _parse_ps_etime(raw: str) -> float:
    days = 0
    s = raw.strip()
    if "-" in s:
        d_part, s = s.split("-", 1)
        days = int(d_part)
    parts = [int(p) for p in s.split(":")]
    if len(parts) == 3:
        h, m, sec = parts
    elif len(parts) == 2:
        h, m, sec = 0, parts[0], parts[1]
    else:
        raise ValueError(f"unexpected etime: {raw!r}")
    return float(days * 86400 + h * 3600 + m * 60 + sec)

# Inserted into the accumulated reply text at every new tool call, so send()
# can tell narration ("let me check the BUILD file") from the answer.
_TOOL_MARK = "\x00jetski-tool\x00"
# Text between tool calls shorter than this is treated as narration and dropped
# from the final reply; anything longer is kept (a table written before a
# housekeeping tool call is still the answer).
_NARRATION_MAX = 200

# Jetski runs shell commands on a pty nobody types into. A command that ends up
# reading stdin (`grep pat $(ls nomatch*)` → bare `grep pat`) blocks forever and
# takes the whole turn with it. Kill anything under the CLI that sits in
# read(0) on a pty for this long.
_STDIN_GRACE = float(os.environ.get("JETSKI_STDIN_GRACE", "20"))
# A single shell command older than this is killed (process tree), which hands
# the model an error it can recover from instead of a turn that never ends.
_CMD_TIMEOUT = float(os.environ.get("JETSKI_CMD_TIMEOUT", "300"))

# Tools that legitimately keep a turn open for minutes (timers, fan-out).
_LONG_RUNNING_TOOLS = {"schedule", "invoke_subagent", "manage_subagents", "swarm",
                       "run_workflow", "manage_task"}

# 派了子 agent 时提前放行这一轮。
#
# ACP server 要等整棵会话树空闲（主 agent 空闲、子 agent 也都跑完）才让 `session/prompt` 返回，
# 照等的话用户十几分钟收不到回复、也插不进话（2026-12-30）。协议允许一轮没结束时再发一条
# `session/prompt`：旧请求立刻以 end_turn 返回，新请求接管，子 agent 不受影响（实测同日）。于是：
#   - 主 agent 说完了（文字之后来了 usage_update、没有打开的工具、安静 _SETTLE_S 秒）就结束 send()；
#   - 没返回的请求交给 `_bg_loop` 接着读，子 agent 跑完后主 agent 说的话走 `_bg_result_callback`；
#   - 下一次 send() 先停掉 `_bg_loop`，再照常发 `session/prompt`；
#   - 停止沿用 Jetski 的标准行为：`session/cancel` 连子 agent 一起停；
#   - 每个子 agent 的进度由 `_watch_loop` 每秒读一次会话记录得来（`jetski_subagents`），
#     send() 在跑时走 on_step，两轮之间走 `_bg_step_callback`。
# 哪些 bot 打开：逗号分隔的 bot 名，或 all / off。
_ASYNC_SUBAGENTS = os.environ.get("JETSKI_ASYNC_SUBAGENTS", "hulk,tiemu")
_SETTLE_S = 2.0
# 接管前，等主 agent 把正在说的那段说完，最多等这么久。
_TAKEOVER_WAIT_S = 15.0
# 多久读一次子 agent 的会话记录。
_WATCH_S = 1.0
# send_message / post_message 会叫醒停下的子 agent / swarm 成员，跟派新的一样会让请求一直挂着。
_BG_AGENT_TOOLS = {"invoke_subagent", "send_message", "run_workflow", "swarm", "post_message"}


def _async_enabled(bot_name: str) -> bool:
    names = {x.strip() for x in _ASYNC_SUBAGENTS.split(",")}
    return "all" in names or bool(bot_name and bot_name in names)


# systemPrompt.append 的服务端语义（读 ACP server 源码确认）：
#   - 只有 append，没有 replace / override 之类的覆盖字段；
#   - session/new 时传的那份随会话保存，之后每轮都带上，改不了；
#   - session/load 时再传，是另一层每轮合并的 overlay，和保存的那份只按「整段字节相等」去重。
# 所以 load 时传一份哪怕只差一个字（MEMORY.md 索引改了一行）的提示词，会话里就叠成两整份，
# 前缀缓存也跟着碎。结论：只在 session/new 时传；load 时不传，靠本地记下的哈希判断要不要新建会话。
#
# main.py 把 MEMORY.md 索引拼在这行标题之后（GBrain 索引再往后）。标题之前是 CloseCrab 规则
# （频道风格、身份、Team 角色……），之后是几乎每天都变的记忆索引。两段分开算哈希。
_MEMORY_MARKER = "\n\n## Auto Memory（与其他 bot 共享）\n"
# 规则段变了以后，load 旧会话怎么办：
#   new（默认）—— 新建会话。旧会话冻结的是旧规则，不新建就永远用不上新规则；代价是丢掉旧会话上下文。
#   keep        —— 照常 load，继续用建会话时那版规则，等主人自己 /end 再换。
_PROMPT_CHANGE_POLICY = os.environ.get("JETSKI_PROMPT_CHANGE", "new").strip().lower()
_PROMPT_RECORD_MAX = 200


def _prompt_hashes(prompt: str) -> tuple[str, str]:
    """返回 (规则段哈希, 记忆段哈希)。服务端会 TrimSpace，这里也去掉首尾空白再算。"""
    rules, _, memory = (prompt or "").partition(_MEMORY_MARKER)

    def h(x: str) -> str:
        return hashlib.sha256(x.strip().encode("utf-8")).hexdigest()[:16]

    return h(rules), h(memory)


def _parse_iso_ts(raw) -> Optional[float]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class JetskiACPWorker(GeminiACPWorker):

    def __init__(
        self,
        jetski_bin: str | None = None,
        work_dir: str | None = None,
        timeout: int = 600,
        system_prompt: str = "",
        session_id: Optional[str] = None,
        model: str = "",
        bot_name: str = "",
    ):
        super().__init__(
            gemini_bin=None,
            work_dir=work_dir,
            timeout=timeout,
            system_prompt=system_prompt,
            session_id=session_id,
            model=model,
            bot_name=bot_name,
        )
        self._jetski_bin = _resolve_jetski_bin(jetski_bin)
        if bot_name:
            self._gemini_cwd = str(Path.home() / ".closecrab" / "jetski-workspace" / bot_name)
            Path(self._gemini_cwd).mkdir(parents=True, exist_ok=True)
        self._available_models: list[str] = []
        self._model_names: dict[str, str] = {}
        self._current_model: str = ""
        self._brain: Path = self._brain_dir()
        self._model_conv: str = ""
        self._model_offset: int = 0
        self._transcript_model: str = ""
        self._user_model_pending: bool = False
        self._model_floor_ts: float = 0.0
        self._ctx_used = 0
        self._ctx_size = 1_048_576
        self._stdin_seen: dict[int, float] = {}               # pid -> first seen in read(0)
        self._killed: set[int] = set()
        self._prompt_done = True
        self._watch_notes: list[str] = []
        self._last_ps_watch = 0.0
        self._async_subs = _async_enabled(bot_name)
        self._held_id: Optional[int] = None       # 已提前放行、server 还没返回的 prompt
        self._subs_live = False
        self._released = False
        self._open_tools: set[str] = set()
        self._has_text = False                    # 最后一次工具调用之后说过话
        self._settled_at: Optional[float] = None
        self._bg_task: Optional[asyncio.Task] = None
        self._bg_stop_at: Optional[float] = None
        self._bg_reading = False
        self._bg_deliver_lock = asyncio.Lock()
        self._bg_deliveries: set[asyncio.Task] = set()
        self._carry = ""
        self._bg_step_callback = None
        self._watch: Optional[SubagentWatch] = None
        if self._async_subs:
            self._acp_subs = ACPSubagentTracker(background=True)
            self._watch = SubagentWatch(self._brain_dir())
        self._watch_task: Optional[asyncio.Task] = None
        self._watch_lock = asyncio.Lock()
        self._turn_step = None                    # send() 在跑时的 on_step

    # ── spawn / session ──────────────────────────────────────────

    def _session_meta(self) -> dict:
        # 只给 session/new 用，load 时传会叠出第二份（见 _MEMORY_MARKER 上方的说明）。
        if not self._system_prompt:
            return {}
        return {"_meta": {"antigravity": {"systemPrompt": {"append": self._system_prompt}}}}

    def _prompt_record_path(self) -> Path:
        return Path.home() / ".closecrab" / "acp-session-prompts" / f"{self._bot_name or 'default'}.json"

    def _read_prompt_records(self) -> dict:
        try:
            return json.loads(self._prompt_record_path().read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            log.warning(f"读取会话提示词哈希记录失败: {e}")
            return {}

    def _record_session_prompt(self, session_id: str):
        """记下这个会话建立时用的提示词哈希——那份会被服务端冻结在会话里。"""
        rules, memory = _prompt_hashes(self._system_prompt)
        records = self._read_prompt_records()
        records.pop(session_id, None)
        records[session_id] = {"rules": rules, "memory": memory, "ts": int(time.time())}
        records = dict(list(records.items())[-_PROMPT_RECORD_MAX:])
        path = self._prompt_record_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(records, indent=1))
            tmp.replace(path)
        except OSError as e:
            log.warning(f"写会话提示词哈希记录失败: {e}")

    def _prompt_allows_load(self, target_id: str) -> bool:
        """load 前比对建会话时的提示词哈希。返回 False 表示该新建会话。"""
        rec = self._read_prompt_records().get(target_id)
        if rec is None:
            # 这条记录机制之前建的会话：不知道冻结的是哪版，但它一定已经带着一份
            # （session/new 一直都传），所以照常 load、不再追加就是对的。
            log.info(f"Jetski session {target_id}: 没有建会话时的提示词记录，照常 load（不再追加提示词）")
            return True
        rules, memory = _prompt_hashes(self._system_prompt)
        if rec.get("rules") != rules:
            if _PROMPT_CHANGE_POLICY == "keep":
                log.warning(f"Jetski session {target_id}: CloseCrab 规则自建会话后已变，"
                            f"JETSKI_PROMPT_CHANGE=keep，继续用旧规则 load")
                return True
            log.warning(f"Jetski session {target_id}: CloseCrab 规则自建会话后已变，新建会话以用上新规则"
                        f"（想保留旧会话设 JETSKI_PROMPT_CHANGE=keep）")
            return False
        if rec.get("memory") != memory:
            log.warning(f"Jetski session {target_id}: MEMORY.md 索引自建会话后已变，照常 load，"
                        f"会话里仍是建会话时那版索引（具体记忆文件模型可以自己读）")
        return True

    def _write_gemini_md(self):
        pass

    def _load_mcp_servers(self) -> list:
        # Jetski's own mcp_config.json is usually empty on bot hosts; hand it
        # the stdio MCPs the Gemini workers already use (jina, wiki, ...).
        return super()._load_mcp_servers()

    def _brain_dir(self) -> Path:
        return Path.home() / ".gemini" / "jetski" / "brain"

    def _build_cmd(self) -> list[str]:
        cmd = [self._jetski_bin, "acp"]
        # Host-specific flags (if the build on this machine needs any) come from
        # the environment, e.g. JETSKI_EXTRA_ARGS="--some-flag". No default.
        cmd += shlex.split(os.environ.get("JETSKI_EXTRA_ARGS", ""))
        cmd.append("--dangerously-skip-permissions")
        return cmd

    async def _ensure_process(self, _retry: bool = False):
        if self._proc and self._proc.returncode is None:
            return

        cmd = self._build_cmd()
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)

        stderr_fd, self._stderr_path = tempfile.mkstemp(
            prefix="jetski_acp_stderr_", suffix=".log")
        log.info(f"Spawning Jetski ACP: {' '.join(cmd)} (cwd={self._gemini_cwd})")
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr_fd,
                limit=64 * 1024 * 1024,
                cwd=self._gemini_cwd,
                env=env,
                start_new_session=True,
            )
        finally:
            os.close(stderr_fd)

        self._initialized = False
        self._acp_session_id = None
        self._req_id = 0

        await asyncio.sleep(0.5)
        if self._proc.returncode is not None:
            tail = self._read_stderr_tail()
            if _retry:
                raise RuntimeError(f"Jetski ACP failed to start: {tail[:300]}")
            log.warning(f"Jetski ACP died during startup, retrying: {tail[:300]}")
            return await self._ensure_process(_retry=True)

        # The CLI self-updates on launch, so the first initialize can be slow.
        t0 = time.monotonic()
        resp = await self._rpc("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "closecrab", "version": "1.0"},
        }, timeout=180)
        if not resp or "error" in resp:
            err = resp.get("error", {}).get("message", "unknown") if resp else "no response"
            raise RuntimeError(f"Jetski ACP initialize failed: {err}. "
                               f"stderr: {self._read_stderr_tail()[:300]}")
        info = resp.get("result", {}).get("agentInfo", {})
        log.info(f"Jetski ACP initialized: {info.get('name')} v{info.get('version')} "
                 f"({time.monotonic() - t0:.1f}s)")
        self._initialized = True

        resumed = False
        if self._session_id:
            resumed = await self._try_load_session(self._session_id, [])
        if not resumed and not await self._create_new_session():
            raise RuntimeError("Jetski ACP session/new failed")
        await self._apply_model()

    def _absorb_session_result(self, result: dict):
        models = result.get("models") or {}
        avail = models.get("availableModels") or []
        self._available_models = [m.get("modelId") for m in avail
                                  if isinstance(m, dict) and m.get("modelId")]
        for m in avail:
            if not isinstance(m, dict):
                continue
            mid, name = m.get("modelId"), m.get("name")
            if isinstance(mid, str) and mid and isinstance(name, str) and name.strip():
                self._model_names[mid] = name.strip()
        self._current_model = models.get("currentModelId") or self._current_model

    @staticmethod
    def _valid_conv(conv: str) -> bool:
        return bool(conv) and "/" not in conv and "\\" not in conv and conv not in (".", "..")

    def _transcript_size(self, conv: str) -> int:
        if not self._valid_conv(conv):
            return 0
        try:
            return os.stat(transcript_path(self._brain, conv)).st_size
        except OSError:
            return 0

    def _reset_model_watch(self, conv: str, *, from_end: bool):
        self._model_conv = conv
        self._transcript_model = ""
        self._model_floor_ts = 0.0
        self._model_offset = self._transcript_size(conv) if from_end else 0

    def _pin_transcript_to_now(self):
        """跳过当前主会话 transcript 中已有的与更早时间戳的记录，避免盖掉刚指定的模型。"""
        conv = self._acp_session_id or ""
        self._model_conv = conv
        self._transcript_model = ""
        self._model_floor_ts = time.time()
        self._model_offset = self._transcript_size(conv)

    def _sync_model_from_transcript(self):
        """增量读取主会话 transcript.jsonl 中最新的 PLANNER_RESPONSE.model。

        仅读主会话自身的文件（不读子 agent / swarm 成员），复用 `jetski_subagents.read_new`
        按字节偏移读取。文件不存在或读不到时静默跳过，保持现有行为。
        """
        conv = self._acp_session_id or ""
        if not self._valid_conv(conv):
            return
        if conv != self._model_conv:
            self._reset_model_watch(conv, from_end=False)
        path = transcript_path(self._brain, conv)
        latest = ""
        while True:
            chunks = read_new([(conv, path, self._model_offset)])
            if not chunks:
                break
            _, old, new, rows = chunks[0]
            self._model_offset = new
            for d in rows:
                if d.get("type") != "PLANNER_RESPONSE":
                    continue
                m = d.get("model")
                if not isinstance(m, str) or not m.strip():
                    continue
                if self._model_floor_ts:
                    raw_ts = d.get("created_at")
                    ts = _parse_iso_ts(raw_ts)
                    if ts is not None:
                        # created_at 通常精确到整秒；无小数部分时按整秒比，避免误伤同秒写入的新记录。
                        floor = self._model_floor_ts if "." in str(raw_ts) else int(self._model_floor_ts)
                        if ts < floor:
                            continue
                m = m.strip()
                if self._user_model_pending and m == self._model:
                    self._user_model_pending = False
                latest = m
            if new <= old:
                break
        if not latest:
            return
        prev_seen = self._transcript_model
        prev_eff = prev_seen or self._current_model
        self._transcript_model = latest
        # 会话内被外部路径（如 swarm 换模型）切走且用户 /model / set_model_live 已确认（或无待生效指定）时，
        # 同步 self._model，让下一次 send() 发 session/set_model 固定到服务端。
        # 注：若服务端因额度等原因临时切模型并写入 PLANNER_RESPONSE，同样会被视为会话内换模型并固定。
        model_ignored = bool(self._model and self._available_models and self._model not in self._available_models)
        if (not self._user_model_pending
                and (not self._available_models or latest in self._available_models)
                and (self._model in ("", self._current_model, prev_seen) or model_ignored)):
            if latest != self._current_model or (prev_seen and self._model == prev_seen):
                self._model = latest
        if latest != prev_eff:
            log.info(f"Jetski model observed in transcript: {prev_eff!r} -> {latest!r}")

    def _apply_config_update(self, upd: dict):
        opts = upd.get("configOptions")
        if not isinstance(opts, list):
            return
        model_val = ""
        thought_val = ""
        for item in opts:
            if not isinstance(item, dict):
                continue
            cid = item.get("id")
            cur = item.get("currentValue")
            if cid == "model":
                if isinstance(cur, str) and cur:
                    model_val = cur
                raw_opts = item.get("options")
                for o in raw_opts if isinstance(raw_opts, list) else ():
                    if not isinstance(o, dict):
                        continue
                    val, name = o.get("value"), o.get("name")
                    if isinstance(val, str) and val and isinstance(name, str) and name.strip():
                        self._model_names[val] = name.strip()
            elif cid == "thought_level":
                if isinstance(cur, str) and cur:
                    thought_val = cur
        if not model_val:
            return
        combined = f"{model_val}-{thought_val}" if thought_val else ""
        chosen = combined if (combined and combined in self._available_models) else model_val
        prev = self._current_model
        prev_seen = self._transcript_model
        self._current_model = chosen
        # 只有服务端模型真变了（chosen != prev）才同步 self._model 并重置 transcript 游标；
        # chosen == prev（例如只改了别的配置项）时不能把 swarm 切过去、待固定的 self._model 冲回旧值。
        # 若用户已通过 set_model_live 排队或初始 model 尚未应用，也不覆盖；_user_model_pending
        # 需等 transcript 真正出现目标模型后再清。
        if chosen != prev:
            if not self._user_model_pending and (
                self._model == prev
                or (prev_seen and self._model == prev_seen)
                or (not self._model and self._acp_session_id)
            ):
                self._model = chosen
            self._pin_transcript_to_now()
            log.info(f"Jetski model updated by server: {prev!r} -> {chosen!r}")
        elif not self._model and self._acp_session_id and not prev_seen and not self._user_model_pending:
            self._model = chosen

    async def _try_load_session(self, target_id: str, mcp_servers: list) -> bool:
        if not self._prompt_allows_load(target_id):
            return False
        # 不带 systemPrompt.append：会话里已经冻结着建会话时那份。
        resp = await self._rpc("session/load", {
            "cwd": self._gemini_cwd,
            "mcpServers": self._load_mcp_servers(),
            "sessionId": target_id,
        }, timeout=90)
        if resp and "error" not in resp:
            result = resp.get("result", {})
            self._absorb_session_result(result)
            self._acp_session_id = result.get("sessionId", target_id)
            self._session_id = self._acp_session_id
            self._session_resumed = True
            self._reset_model_watch(self._acp_session_id, from_end=bool(self._model))
            if not self._model:
                self._sync_model_from_transcript()
            log.info(f"Jetski session resumed: {self._acp_session_id}")
            return True
        err = resp.get("error", {}).get("message", "?") if resp else "no response"
        log.warning(f"Jetski session/load failed for {target_id}: {err}")
        return False

    async def _create_new_session(self) -> bool:
        if not self._proc or self._proc.returncode is not None or not self._initialized:
            return False
        resp = await self._rpc("session/new", {
            "cwd": self._gemini_cwd,
            "mcpServers": self._load_mcp_servers(),
            **self._session_meta(),
        }, timeout=90)
        if not resp or "error" in resp:
            err = resp.get("error", {}).get("message", "unknown") if resp else "no response"
            log.error(f"Jetski session/new failed: {err}")
            return False
        result = resp["result"]
        self._absorb_session_result(result)
        self._acp_session_id = result["sessionId"]
        self._session_id = self._acp_session_id
        self._ctx_used = 0
        self._reset_model_watch(self._acp_session_id, from_end=True)
        self._record_session_prompt(self._acp_session_id)
        log.info(f"Jetski session created: {self._acp_session_id} model={self._current_model}")
        return True

    async def _apply_model(self):
        want = self._model
        if not want or want == self._current_model:
            if want and want == self._current_model and self._user_model_pending:
                self._pin_transcript_to_now()
            return
        if self._available_models and want not in self._available_models:
            log.warning(f"Model {want!r} not offered by Jetski, keeping {self._current_model!r}. "
                        f"Available: {self._available_models}")
            return
        resp = await self._rpc("session/set_model", {
            "sessionId": self._acp_session_id, "modelId": want}, timeout=30)
        if resp and "error" not in resp:
            self._current_model = want
            self._pin_transcript_to_now()
            log.info(f"Jetski model set: {want}")
        else:
            log.warning(f"Jetski session/set_model {want} failed: {resp}")

    async def set_model_live(self, model: str):
        if self._available_models and model not in self._available_models:
            raise ValueError(f"Jetski 没有这个模型。可选: {', '.join(self._available_models)}")
        self._model = model
        self._user_model_pending = True
        self._pin_transcript_to_now()
        # 有请求挂着时 `_bg_loop` 在读 stdout，不能再插一个 RPC；下一次 send() 会补上。
        if self._acp_session_id and not self.is_busy and self._held_id is None:
            async with self._lock:
                await self._apply_model()

    async def _send_inner(self, text: str, *args, **kwargs) -> str:
        self._turn_step = kwargs.get("on_step")
        try:
            return await self._send_turn(text, *args, **kwargs)
        finally:
            # 等正在送的那几条送完再交还：on_step 会写这一轮的日志，晚到的旧快照会盖掉收尾那份。
            async with self._watch_lock:
                self._turn_step = None

    async def _send_turn(self, text: str, *args, **kwargs) -> str:
        await self._stop_bg_loop()
        if self._acp_session_id:
            self._sync_model_from_transcript()
            if (self._model != self._current_model or self._user_model_pending) and not self.is_busy:
                async with self._lock:
                    await self._apply_model()
        self._stdin_seen.clear()
        self._watch_notes = []
        self._prompt_done = False
        self._released = False
        reply = await super().send(text, *args, **kwargs)
        if self._released:
            if not self._interrupted:
                self._usage["turns"] += 1
            self._held_id = self._req_id
            self._bg_stop_at = None
            self._has_text = False
            self._settled_at = None
            self._bg_task = asyncio.create_task(self._bg_loop())
            return reply
        self._held_id = None
        self._subs_live = False
        stopped = self._interrupted
        if not self._prompt_done and not self._interrupted and self._acp_session_id:
            # GeminiACPWorker gave up at its deadline but Jetski is still working
            # on the turn; left alone it would collide with the next prompt.
            log.warning(f"Jetski turn exceeded {self._timeout}s, cancelling")
            await self._cancel_and_drain()
            stopped = True
            self._watch_notes.append(f"这一轮超过 {self._timeout} 秒没做完，已中断")
        await self._finish_subs("stopped" if stopped else "unknown")
        return reply

    # ── 子 agent 还在跑时提前放行 ────────────────────────────────

    def _on_prompt_start(self):
        # 第一轮的 send() 里才起进程，握手那几个 RPC 的返回会把它置成 True。
        self._prompt_done = False
        self._has_text = False
        self._settled_at = None
        self._open_tools.clear()
        # 接管时旧的子 agent 还在跑，它们的卡片要留到真跑完再收尾。
        if self._held_id is None:
            super()._on_prompt_start()
            if self._watch:
                self._watch.begin(self._acp_session_id or "")
                self._ensure_watch()

    def _track(self, upd: dict):
        kind = upd.get("sessionUpdate")
        if kind in ("tool_call", "tool_call_update"):
            tid, status = str(upd.get("toolCallId") or ""), upd.get("status")
            if status in ("pending", "in_progress", "running"):
                self._open_tools.add(tid)
            else:
                self._open_tools.discard(tid)
            if kind == "tool_call":
                self._has_text = False
            self._settled_at = None
            if status == "completed" and (upd.get("name") in _BG_AGENT_TOOLS or is_subagent_call(upd)):
                self._subs_live = True
        elif kind in ("agent_message_chunk", "agent_message"):
            self._has_text = True
            self._settled_at = None
        elif kind in ("agent_thought_chunk", "agent_thought"):
            self._settled_at = None
        elif kind == "usage_update" and self._has_text and not self._open_tools:
            self._settled_at = time.monotonic()

    def _settled(self, quiet: float = _SETTLE_S) -> bool:
        return self._settled_at is not None and time.monotonic() - self._settled_at >= quiet

    def _release_early(self) -> bool:
        if not (self._async_subs and self._subs_live and not self._prompt_done and self._settled()):
            return False
        log.info(f"Jetski: main agent is done talking, sub-agents still running; "
                 f"releasing the turn (prompt id={self._req_id} stays open)")
        self._released = True
        return True

    async def _bg_loop(self):
        """这一轮已经放行、`session/prompt` 还没返回：接着读，把主 agent 后来说的话送出去。"""
        buf: list[str] = []
        died = False
        while self._held_id is not None:
            if self._interrupted:
                buf.clear()
            talking = self._has_text and any(x != _TOOL_MARK for x in buf)
            if self._bg_stop_at is not None:
                if not talking or self._settled(0):
                    break
                if time.monotonic() > self._bg_stop_at + _TAKEOVER_WAIT_S:
                    self._carry = self._drop_narration("".join(buf)).strip()
                    buf.clear()
                    break
            elif talking and self._settled():
                self._deliver_bg(buf)
            self._bg_reading = True
            try:
                msg = await self._read_line(timeout=1)
            finally:
                self._bg_reading = False
            if msg is None:
                if self._proc is None or self._proc.returncode is not None:
                    died = True
                    break
                continue
            try:
                if "method" in msg and "id" in msg:
                    await self._handle_server_request(msg)
                elif "method" in msg:
                    await self._handle_notification(msg, buf, on_step=self._on_bg_step)
            except Exception as e:  # noqa: BLE001 - 一条坏消息不能让后面的汇报都丢掉
                log.warning(f"Jetski background update failed: {e}")
        if died:
            self._held_id = None
            buf.append("后台助手中断了：Jetski 进程退出了。")
        self._deliver_bg(buf)
        if self._held_id is None:
            self._subs_live = False
            self._prompt_done = True
            await self._finish_subs("unknown" if died else "completed")
            log.info(f"Jetski: held prompt finished in background (died={died})")

    async def _stop_bg_loop(self):
        task = self._bg_task
        if task is None:
            return
        self._bg_stop_at = time.monotonic()
        # 只在等 stdout 时取消：readline 被取消不丢数据，处理到一半取消会丢一条。
        if self._bg_reading and not self._has_text:
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        self._bg_reading = False
        self._bg_task = None

    def _deliver_bg(self, buf: list[str]):
        text = self._drop_narration("".join(buf)).strip()
        buf.clear()
        self._has_text = False
        self._settled_at = None
        if not text or self._interrupted or not self._bg_result_callback:
            return

        async def run():
            async with self._bg_deliver_lock:
                try:
                    await self._bg_result_callback(text)
                except Exception as e:  # noqa: BLE001
                    log.error(f"Jetski background reply not delivered: {e}", exc_info=True)

        t = asyncio.create_task(run())
        self._bg_deliveries.add(t)
        t.add_done_callback(self._bg_deliveries.discard)

    def set_bg_step_callback(self, callback):
        self._bg_step_callback = callback

    # ── 子 agent 各自的进度 ──────────────────────────────────────

    async def _on_bg_step(self, d: dict):
        """两轮之间主 agent 自己的话和工具不记步骤，只有派子 agent 那几条要送出去。"""
        blocks = (d.get("message") or {}).get("content") or []
        if (d.get("type") == "system" or d.get("parent_tool_use_id")
                or any(isinstance(b, dict) and b.get("name") == "Agent" for b in blocks)):
            await self._emit_sub([d])

    async def _emit_sub(self, events: list[dict]):
        for ev in events:
            ev = dict(ev, _polled=True)
            if self._turn_step:
                await self._safe_callback(self._turn_step, ev, name="on_step")
            elif self._bg_step_callback:
                try:
                    self._bg_step_callback(ev)
                except Exception as e:  # noqa: BLE001
                    log.debug(f"bg_step_callback failed: {e}")

    def _note_spawn(self, upd: dict):
        if not self._watch:
            return
        if is_subagent_call(upd):
            a = dict(subagent_args(upd), bg=True)
            if self._acp_subs.is_open(a["tu"]):
                self._watch.register(a)
            else:
                self._watch.drop(a["tu"])
        self._ensure_watch()

    def _watching(self) -> bool:
        # 在等的 swarm 成员只会被这一轮的主 agent 叫醒，没有请求开着就不用看。
        return bool(self._watch.open_count or self._subs_live
                    or (self._turn_step and self._watch.alive_count))

    def _ensure_watch(self):
        if self._watching() and (self._watch_task is None or self._watch_task.done()):
            self._watch_task = asyncio.create_task(self._watch_loop())

    async def _watch_loop(self):
        while self._watching():
            async with self._watch_lock:
                await self._emit_sub(await self._poll_subs())
            await asyncio.sleep(_WATCH_S)

    async def _poll_subs(self) -> list[dict]:
        try:
            roster = self._watch.roster()
            chunks = await asyncio.to_thread(read_new, self._watch.sources())
            return self._watch.feed(chunks, roster=await asyncio.to_thread(read_roster, *roster))
        except Exception as e:  # noqa: BLE001 - 记录格式变了也不能影响收发消息
            log.warning(f"Jetski sub-agent transcript poll failed: {e}", exc_info=True)
            return []

    async def _emit_subagent_done(self, on_step, ok: bool = True):
        if not self._watch:
            await super()._emit_subagent_done(on_step, ok=ok)
        elif ok:
            await self._finish_subs("completed")

    async def _finish_subs(self, status: str):
        if not self._watch or not self._watch.alive_count:
            return
        async with self._watch_lock:
            # 收尾前再读一次：已经自己跑完的按跑完算，也把最后几步补上。
            await self._emit_sub(await self._poll_subs() + self._watch.finish(status))

    async def interrupt(self) -> bool:
        ok = await super().interrupt()
        if ok and self._held_id is not None and not self.is_busy:
            self._subs_live = False
            await self._finish_subs("stopped")
        return ok

    async def _cancel_and_drain(self):
        try:
            await self._send_json({"jsonrpc": "2.0", "method": "session/cancel",
                                   "params": {"sessionId": self._acp_session_id}})
        except Exception as e:
            log.warning(f"Jetski cancel failed: {e}")
            return
        end = time.monotonic() + 30
        while time.monotonic() < end:
            msg = await GeminiACPWorker._read_line(self, timeout=2)
            if msg is None:
                if self._proc and self._proc.returncode is not None:
                    return
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                return

    # ── command watchdog ─────────────────────────────────────────

    def _descendants(self) -> list[int]:
        if not self._proc or self._proc.returncode is not None:
            return []
        children: dict[int, list[int]] = {}
        for e in os.listdir("/proc"):
            if not e.isdigit():
                continue
            try:
                with open(f"/proc/{e}/stat") as f:
                    ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            children.setdefault(ppid, []).append(int(e))
        out, todo = [], [self._proc.pid]
        while todo:
            for c in children.get(todo.pop(), []):
                out.append(c)
                todo.append(c)
        return out

    @staticmethod
    def _proc_age(pid: int) -> float:
        with open(f"/proc/{pid}/stat") as f:
            start_ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        return uptime - start_ticks / os.sysconf("SC_CLK_TCK")

    @staticmethod
    def _cmdline(pid: int) -> str:
        if os.path.isdir("/proc"):
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    return f.read().replace(b"\0", b" ").decode(errors="replace").strip()[:160]
            except OSError:
                return "?"
        try:
            r = subprocess.run(
                ["ps", "-p", str(pid), "-o", "command="],
                capture_output=True, text=True, timeout=1, check=False,
            )
            return r.stdout.strip()[:160] or "?"
        except Exception:
            log.debug("ps 取进程命令行失败", exc_info=True)
            return "?"

    def _kill(self, pid: int, why: str):
        sig = signal.SIGKILL if pid in self._killed else signal.SIGTERM
        cmd = self._cmdline(pid)
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if pid not in self._killed:
            log.warning(f"Jetski watchdog killed pid={pid} ({why}): {cmd}")
            self._watch_notes.append(f"{why}，已强制结束：`{cmd[:80]}`")
        self._killed.add(pid)

    def _watchdog_ps(self):
        if not self._proc or self._proc.returncode is not None:
            return
        now = time.monotonic()
        if now - self._last_ps_watch < 5.0:
            return
        self._last_ps_watch = now
        r = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,etime=,comm="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if r.returncode != 0:
            return
        children: dict[int, list[int]] = {}
        info: dict[int, tuple[int, float, str]] = {}
        for line in r.stdout.splitlines():
            parts = line.split(None, 3)
            if len(parts) < 4:
                continue
            try:
                pid, ppid = int(parts[0]), int(parts[1])
                age = _parse_ps_etime(parts[2])
            except ValueError:
                continue
            comm = os.path.basename(parts[3].strip()).lstrip("-")
            children.setdefault(ppid, []).append(pid)
            info[pid] = (ppid, age, comm)
        root = self._proc.pid
        for shell_pid in children.get(root, []):
            _, age, comm = info.get(shell_pid, (0, 0.0, ""))
            if comm not in _SHELL_NAMES or age < _CMD_TIMEOUT:
                continue
            subtree, todo = [shell_pid], [shell_pid]
            while todo:
                for c in children.get(todo.pop(), []):
                    subtree.append(c)
                    todo.append(c)
            for sub in subtree:
                self._kill(sub, f"命令运行超过 {int(_CMD_TIMEOUT)} 秒")

    def _watchdog(self):
        # Run for the whole turn, not just while a tool call is open: Jetski
        # turns any command running past ~10 s into a background task, closes
        # the tool call, and has the model wait on the task instead.
        if self._prompt_done:
            return
        if not os.path.isdir("/proc"):
            self._watchdog_ps()
            return
        now = time.monotonic()
        pids = self._descendants()
        alive = set(pids)
        self._stdin_seen = {p: t for p, t in self._stdin_seen.items() if p in alive}
        for pid in pids:
            try:
                with open(f"/proc/{pid}/syscall") as f:
                    sc = f.read().split()
                stdin = os.readlink(f"/proc/{pid}/fd/0")
            except OSError:
                continue
            # "0 0x0 ..." = blocked in read(fd 0)
            if sc[:2] == ["0", "0x0"] and stdin.startswith("/dev/pts/"):
                first = self._stdin_seen.setdefault(pid, now)
                if now - first >= _STDIN_GRACE:
                    self._kill(pid, "命令在等终端输入")
        for pid in pids:
            try:
                comm = open(f"/proc/{pid}/comm").read().strip()
                # Commands run in a shell right under the CLI. Its other children
                # (envelope, MCP servers via `npm exec`) live for the whole
                # session and must never be touched.
                if comm not in ("bash", "sh") or self._proc_age(pid) < _CMD_TIMEOUT:
                    continue
                with open(f"/proc/{pid}/stat") as f:
                    ppid = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                continue
            if ppid == self._proc.pid:          # one shell per command, right under the CLI
                for sub in [pid] + [d for d in pids if self._is_under(d, pid)]:
                    self._kill(sub, f"命令运行超过 {int(_CMD_TIMEOUT)} 秒")

    @staticmethod
    def _is_under(pid: int, root: int) -> bool:
        cur = pid
        for _ in range(64):
            try:
                with open(f"/proc/{cur}/stat") as f:
                    cur = int(f.read().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError, IndexError):
                return False
            if cur == root:
                return True
            if cur <= 1:
                return False
        return False

    # ── usage accounting ─────────────────────────────────────────

    async def _read_line(self, timeout: float = 30):
        if not self._prompt_done:
            timeout = min(timeout, 10)
            if self._settled_at is not None:
                left = self._settled_at + _SETTLE_S - time.monotonic()
                timeout = min(timeout, 1, max(0.05, left))
        msg = await super()._read_line(timeout=timeout)
        try:
            self._watchdog()
        except Exception as e:  # noqa: BLE001 - a watchdog bug must not break the turn
            log.warning(f"Jetski watchdog error: {e}")
        if not msg:
            return msg
        if "id" in msg and "method" not in msg:
            if msg["id"] == self._held_id:
                self._held_id = None
                if self._req_id == msg["id"]:
                    self._prompt_done = True
                return None
            if msg["id"] != self._req_id:
                return None
            self._prompt_done = True
        if msg.get("method") == "session/update":
            upd = (msg.get("params") or {}).get("update") or {}
            self._track(upd)
            kind = upd.get("sessionUpdate")
            if kind == "usage_update":
                self._ctx_used = upd.get("used", self._ctx_used) or 0
                self._ctx_size = upd.get("size", self._ctx_size) or self._ctx_size
            elif kind == "config_option_update":
                self._apply_config_update(upd)
        elif "id" in msg and isinstance(msg.get("result"), dict):
            usage = msg["result"].get("usage")
            if isinstance(usage, dict) and "inputTokens" in usage:
                self._usage["input_tokens"] = usage.get("inputTokens", 0)
                self._usage["output_tokens"] = usage.get("outputTokens", 0)
                self._usage["cache_read_input_tokens"] = usage.get("cachedReadTokens", 0)
                self._usage["cache_creation_input_tokens"] = usage.get("cachedWriteTokens", 0)
        return msg

    def get_context_usage(self) -> dict:
        u = self._usage.copy()
        u["total_context_tokens"] = self._ctx_used
        u["context_window"] = self._ctx_size
        u["usage_pct"] = round(self._ctx_used / self._ctx_size * 100, 1) if self._ctx_size else 0
        u["session_duration_s"] = int(time.monotonic() - self._start_time) if self._start_time else 0
        if self._start_wall:
            u["session_start_ts"] = self._start_wall
        self._sync_model_from_transcript()
        model = self._transcript_model or self._current_model
        if model == "auto":
            model = self._model_names.get("auto") or model
        u["model"] = model
        if model:
            u["session_model"] = model
        u["compaction_count"] = 0
        u["compaction_pending"] = False
        return u

    async def _handle_notification(self, msg, accumulated_text, **kw):
        upd = (msg.get("params") or {}).get("update") or {}
        if upd.get("sessionUpdate") == "tool_call":
            accumulated_text.append(_TOOL_MARK)
        done = await self._handle_update(msg, upd, accumulated_text, **kw)
        if upd.get("sessionUpdate") in ("tool_call", "tool_call_update"):
            self._note_spawn(upd)
        return done

    async def _handle_update(self, msg, upd, accumulated_text, **kw):
        if upd.get("sessionUpdate") in ("tool_call", "tool_call_update") \
                and upd.get("name") in _LONG_RUNNING_TOOLS:
            await super()._handle_notification(msg, accumulated_text, **kw)
            return upd.get("status") in ("in_progress", "pending", "running")
        return await super()._handle_notification(msg, accumulated_text, **kw)

    @staticmethod
    def _drop_narration(reply: str) -> str:
        """Jetski 边干边说（「先看下 BUILD」「还在跑，等它完成」），ACP 把这些和
        答案混在同一条文本流里。只保留最后一段，以及中间够长、像正文的段落。"""
        if _TOOL_MARK not in reply:
            return reply
        segs = [x.strip() for x in reply.split(_TOOL_MARK)]
        last = segs.pop()
        keep = [x for x in segs if len(x) >= _NARRATION_MAX]
        return "\n\n".join(keep + [last]).strip()

    async def send(self, text: str, *args, **kwargs) -> str:
        raw = await self._send_inner(text, *args, **kwargs)
        notes = "\n".join(f"- {n}" for n in self._watch_notes)
        if not raw:
            # interrupted: keep the empty reply the core expects, unless we did it
            return f"（Jetski 兜底）\n{notes}" if notes else raw
        reply = self._drop_narration(raw)
        if self._carry:
            reply, self._carry = f"{self._carry}\n\n{reply}", ""
        if not reply or reply == "(Gemini 处理完成但未生成文字回复)":
            reply = "（Jetski 已执行完毕，没有文字回复）"
        reply = reply.replace("Gemini ACP process crashed", "Jetski ACP process crashed")
        return f"{reply}\n\n（Jetski 兜底）\n{notes}" if notes else reply

    def _check_compaction_needed(self) -> None:
        # Jetski compacts server-side (/compact); don't run the Gemini summary dance.
        return

    async def stop(self):
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            await asyncio.gather(self._bg_task, return_exceptions=True)
        self._bg_task = None
        self._held_id = None
        self._subs_live = False
        await self._finish_subs("stopped")
        if self._watch_task:
            self._watch_task.cancel()
            await asyncio.gather(self._watch_task, return_exceptions=True)
            self._watch_task = None
        await super().stop()
        log.info("JetskiACPWorker stopped")
