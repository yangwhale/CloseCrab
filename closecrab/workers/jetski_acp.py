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

  - spawn: `<cli> acp --is_google_internal --dangerously-skip-permissions`
  - system prompt: passed via session `_meta.antigravity.systemPrompt.append`
    (advertised in initialize) instead of a GEMINI.md file
  - MCP: Jetski loads ~/.gemini/jetski/mcp_config.json itself
  - model: `session/set_model` after the session exists, only if the id is
    in the server's availableModels (Firestore ids from other workers are
    ignored rather than failing the turn)
  - usage: final result carries `usage.inputTokens`/... and the stream sends
    `usage_update {used,size}` for context occupancy
"""

import asyncio
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Optional

from .gemini_acp import GeminiACPWorker

log = logging.getLogger("closecrab.workers.jetski_acp")

DEFAULT_JETSKI_BIN = "/google/bin/releases/jetski-devs/tools/cli"

# Inserted into the accumulated reply text at every new tool call, so send()
# can tell narration ("let me check the BUILD file") from the answer.
_TOOL_MARK = "\x00jetski-tool\x00"
# Text between tool calls shorter than this is treated as narration and dropped
# from the final reply; anything longer is kept (a table written before a
# housekeeping tool call is still the answer).
_NARRATION_MAX = 200

# Tools that legitimately keep a turn open for minutes (timers, fan-out).
_LONG_RUNNING_TOOLS = {"schedule", "invoke_subagent", "manage_subagents", "swarm",
                       "run_workflow", "manage_task"}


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
        self._jetski_bin = (jetski_bin or os.environ.get("JETSKI_BIN")
                            or shutil.which("jetski") or DEFAULT_JETSKI_BIN)
        if bot_name:
            self._gemini_cwd = str(Path.home() / ".closecrab" / "jetski-workspace" / bot_name)
            Path(self._gemini_cwd).mkdir(parents=True, exist_ok=True)
        self._available_models: list[str] = []
        self._current_model: str = ""
        self._ctx_used = 0
        self._ctx_size = 1_048_576

    # ── spawn / session ──────────────────────────────────────────

    def _session_meta(self) -> dict:
        if not self._system_prompt:
            return {}
        return {"_meta": {"antigravity": {"systemPrompt": {"append": self._system_prompt}}}}

    def _write_gemini_md(self):
        pass

    def _load_mcp_servers(self) -> list:
        # Jetski's own mcp_config.json is usually empty on bot hosts; hand it
        # the stdio MCPs the Gemini workers already use (jina, wiki, ...).
        return super()._load_mcp_servers()

    async def _ensure_process(self, _retry: bool = False):
        if self._proc and self._proc.returncode is None:
            return

        cmd = [self._jetski_bin, "acp", "--is_google_internal",
               "--dangerously-skip-permissions"]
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
        self._available_models = [m.get("modelId") for m in models.get("availableModels", [])
                                  if m.get("modelId")]
        self._current_model = models.get("currentModelId", self._current_model)

    async def _try_load_session(self, target_id: str, mcp_servers: list) -> bool:
        resp = await self._rpc("session/load", {
            "cwd": self._gemini_cwd,
            "mcpServers": self._load_mcp_servers(),
            "sessionId": target_id,
            **self._session_meta(),
        }, timeout=90)
        if resp and "error" not in resp:
            result = resp.get("result", {})
            self._absorb_session_result(result)
            self._acp_session_id = result.get("sessionId", target_id)
            self._session_id = self._acp_session_id
            self._session_resumed = True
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
        log.info(f"Jetski session created: {self._acp_session_id} model={self._current_model}")
        return True

    async def _apply_model(self):
        want = self._model
        if not want or want == self._current_model:
            return
        if self._available_models and want not in self._available_models:
            log.warning(f"Model {want!r} not offered by Jetski, keeping {self._current_model!r}. "
                        f"Available: {self._available_models}")
            return
        resp = await self._rpc("session/set_model", {
            "sessionId": self._acp_session_id, "modelId": want}, timeout=30)
        if resp and "error" not in resp:
            self._current_model = want
            log.info(f"Jetski model set: {want}")
        else:
            log.warning(f"Jetski session/set_model {want} failed: {resp}")

    async def set_model_live(self, model: str):
        if self._available_models and model not in self._available_models:
            raise ValueError(f"Jetski 没有这个模型。可选: {', '.join(self._available_models)}")
        self._model = model
        if self._acp_session_id and not self.is_busy:
            async with self._lock:
                await self._apply_model()

    async def _send_inner(self, text: str, *args, **kwargs) -> str:
        if self._acp_session_id and self._model != self._current_model and not self.is_busy:
            async with self._lock:
                await self._apply_model()
        return await super().send(text, *args, **kwargs)

    # ── usage accounting ─────────────────────────────────────────

    async def _read_line(self, timeout: float = 30):
        msg = await super()._read_line(timeout=timeout)
        if not msg:
            return msg
        if msg.get("method") == "session/update":
            upd = (msg.get("params") or {}).get("update") or {}
            if upd.get("sessionUpdate") == "usage_update":
                self._ctx_used = upd.get("used", self._ctx_used) or 0
                self._ctx_size = upd.get("size", self._ctx_size) or self._ctx_size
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
        u["model"] = self._current_model
        u["compaction_count"] = 0
        u["compaction_pending"] = False
        return u

    async def _handle_notification(self, msg, accumulated_text, **kw):
        upd = (msg.get("params") or {}).get("update") or {}
        if upd.get("sessionUpdate") == "tool_call":
            accumulated_text.append(_TOOL_MARK)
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
        if not raw:
            return raw          # interrupted: keep the empty reply the core expects
        reply = self._drop_narration(raw)
        if not reply or reply == "(Gemini 处理完成但未生成文字回复)":
            return "（Jetski 已执行完毕，没有文字回复）"
        return reply.replace("Gemini ACP process crashed", "Jetski ACP process crashed")

    def _check_compaction_needed(self) -> None:
        # Jetski compacts server-side (/compact); don't run the Gemini summary dance.
        return

    async def stop(self):
        await super().stop()
        log.info("JetskiACPWorker stopped")
