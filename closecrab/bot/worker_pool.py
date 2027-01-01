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

"""BotCore 的worker 创建和生命周期（五种 worker 的构造只在这里）。

mixin：不写 `__init__`、不自带状态、不用 `super()`，全部 `self._xxx` 在 `botcore.BotCore.__init__` 里初始化（docs/architecture.md 3.3.2）。
"""

import asyncio
import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from ..workers.claude_code import ClaudeCodeWorker
from ..workers.gemini_acp import GeminiACPWorker
from ..workers.dsh_worker import DSHWorker
from ..workers.jetski_acp import JetskiACPWorker
from ..workers.agy_acp import AgyACPWorker
from ..workers.kilo import KiloWorker
from ..workers.openclaw_acp import OpenClawWorker
from ..workers.base import Worker


log = logging.getLogger("closecrab.core.bot")


class WorkerPoolMixin:

    # -- 内部方法 --

    async def _get_or_create_worker(self, user_key: str) -> Worker:
        """获取或创建用户的 Worker（线程安全）。"""
        if user_key not in self._locks:
            self._locks[user_key] = asyncio.Lock()

        async with self._locks[user_key]:
            existing = self._workers.get(user_key)
            if existing and existing.is_alive():
                return existing

            # Worker 不存在或进程已死（interrupt 后）→ 需要创建/重建
            # 优先复用 existing worker 的 session_id（interrupt 保留了它）
            if existing and existing.session_id:
                session_id = existing.session_id
                log.info(f"Reusing interrupted worker's session_id={session_id}")
            else:
                session_id = self.session_mgr.get_active(
                    user_key, worker_type=self._worker_type)
                log.info(f"Loaded session_id from session_mgr: {session_id}")

            if existing:
                try:
                    await existing.stop()
                except Exception:
                    log.debug("停旧 worker 失败，照样换新的", exc_info=True)

            worker = self._create_worker(session_id=session_id)
            if self._channel and hasattr(worker, "set_bg_result_callback"):
                async def _bg_cb(text, uk=user_key):
                    await self._deliver_bg_result(uk, text)
                worker.set_bg_result_callback(_bg_cb)
            worker = await self._start_worker(worker, user_key)
            self._workers[user_key] = worker
            self._save_active_sessions()
            log.info(f"Worker created: type={self._worker_type}, "
                     f"session_id={worker.session_id}, "
                     f"alive={worker.is_alive()}, resume={'yes' if session_id else 'no'}")

            return worker

    async def _sync_model_to_firestore(self, model: str) -> None:
        """把 OpenClaw 实际 default 模型写回 Firestore bots/{name}.model。"""
        if not self._db:
            return
        try:
            await asyncio.to_thread(
                lambda: self._db.collection("bots")
                .document(self.bot_name)
                .update({"model": model})
            )
            log.info(f"Synced model to Firestore: {model}")
        except Exception as e:
            log.warning(f"Failed to sync model to Firestore: {e}")

    def _create_dsh_worker(self, session_id: Optional[str], model: str) -> DSHWorker:
        dsh_bin = os.environ.get("DSH_BIN") or shutil.which("dsh")
        if not dsh_bin:
            npm_global = Path.home() / ".npm-global" / "bin" / "dsh"
            if npm_global.exists():
                dsh_bin = str(npm_global)
        # dsh reaches models through the LiteLLM gateway declared in the
        # profile, so the Firestore model is a plain LiteLLM alias
        # (claude-opus-5, gemini-3.7-flash) — not provider/model.
        return DSHWorker(
            dsh_bin=dsh_bin or "dsh",
            profile=os.environ.get("DSH_PROFILE", "closecrab"),
            dsh_home=os.environ.get(
                "DSH_HOME", str(Path.home() / ".closecrab" / "dsh-home")),
            work_dir=self._work_dir,
            timeout=self._timeout,
            system_prompt=self._system_prompt,
            session_id=session_id,
            model=model,
            bot_name=self.bot_name,
        )

    async def _start_worker(self, worker: Worker, user_key: str) -> Worker:
        """start() 一个刚建好的 worker。jetski / agy 起不来时不再退回 dsh（12-30 起），
        证书问题照旧交给证书监视，其余直接报错让用户知道原因。"""
        if hasattr(worker, "set_bg_step_callback"):
            worker.set_bg_step_callback(self._on_idle_sub_event)
        try:
            await worker.start()
            return worker
        except Exception as e:
            if not isinstance(worker, JetskiACPWorker):
                raise
            from ..workers.jetski_cert_watch import ensure_watch, is_enokey, refresh_hint
            jetski_bin = getattr(worker, "_jetski_bin", "")
            enokey = bool(jetski_bin) and ensure_watch(self.bot_name, jetski_bin)
            if enokey or is_enokey(e):
                try:
                    await worker.stop()
                except Exception as stop_err:
                    log.warning(f"Stopping failed Jetski worker: {stop_err}")
                raise RuntimeError(
                    "Jetski 暂时打不开：这台机器的本机凭据没刷新（多半刚重启过）。"
                    f"请在机器上{refresh_hint()}，刷完自动恢复，会再发飞书通知。") from e
            log.error(f"Jetski/agy worker failed to start: {e}", exc_info=True)
            try:
                await worker.stop()
            except Exception as stop_err:
                log.warning(f"Stopping failed Jetski worker: {stop_err}")
            # 12-30 起不再退回 dsh（dsh 已从部署里移除）：直接把原因告诉用户。
            raise RuntimeError(
                f"{'agy' if isinstance(worker, AgyACPWorker) else 'Jetski'} 打不开：{e}。"
                "多半是没登录或登录过期，登录后再发一条就会重试。") from e

    def _create_worker(self, session_id: Optional[str] = None) -> Worker:
        """创建 Worker 实例（不启动），根据 worker_type 选择实现。"""
        if self._worker_type == "gemini":
            # Claude model names (claude-*) are invalid for Gemini API;
            # pass empty string to let Gemini CLI use its default model.
            gemini_model = self._backbone_model
            if gemini_model and gemini_model.startswith("claude-"):
                gemini_model = ""
            return GeminiACPWorker(
                gemini_bin=shutil.which("gemini") or "gemini",
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                claude_proxy_url=self._claude_proxy_url,
                model=gemini_model,
                bot_name=self.bot_name,
            )
        if self._worker_type == "jetski":
            return JetskiACPWorker(
                jetski_bin=os.environ.get("JETSKI_BIN"),
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=self._backbone_model,
                bot_name=self.bot_name,
            )
        if self._worker_type == "agy":
            return AgyACPWorker(
                agy_bin=os.environ.get("AGY_BIN"),
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=self._backbone_model,
                bot_name=self.bot_name,
            )
        if self._worker_type == "kilo":
            return KiloWorker(
                kilo_bin=shutil.which("kilo") or "kilo",
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=self._backbone_model,
                state_dir=str(self._state_dir),
            )
        if self._worker_type == "dsh":
            return self._create_dsh_worker(session_id, self._backbone_model or "claude-opus-5")
        if self._worker_type == "openclaw":
            oc_bin = shutil.which("openclaw")
            if not oc_bin:
                npm_global = Path.home() / ".npm-global" / "bin" / "openclaw"
                if npm_global.exists():
                    oc_bin = str(npm_global)
            # Model override: 如果 Firestore 的 model 字段是 provider/model 格式
            # （如 google/gemini-3.1-pro-preview），传给 OpenClawWorker
            # 让它在 session 创建后自动切换。否则用 Gateway 默认。
            gateway_default = OpenClawWorker.get_default_model()
            firestore_model = self._backbone_model
            use_model = ""
            if firestore_model and "/" in firestore_model:
                # Firestore model is in provider/model format — use it as override
                use_model = firestore_model
                log.info(
                    f"OpenClaw model override from Firestore: {firestore_model} "
                    f"(gateway default: {gateway_default})"
                )
            elif gateway_default and gateway_default != self._backbone_model:
                # No explicit override, sync gateway default to display
                log.info(
                    f"OpenClaw default model: {gateway_default} "
                    f"(was Firestore: {self._backbone_model})"
                )
                self._backbone_model = gateway_default
                if self._db:
                    asyncio.create_task(self._sync_model_to_firestore(gateway_default))
            return OpenClawWorker(
                openclaw_bin=oc_bin or "openclaw",
                work_dir=self._work_dir,
                timeout=self._timeout,
                system_prompt=self._system_prompt,
                session_id=session_id,
                model=use_model,  # 非空时触发 per-session model override
                bot_name=self.bot_name,
                gcp_project=os.environ.get(
                    "GOOGLE_CLOUD_PROJECT",
                    os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID", ""),
                ),
                gcp_location=os.environ.get(
                    "GOOGLE_CLOUD_LOCATION",
                    os.environ.get("ANTHROPIC_VERTEX_REGION", ""),
                ),
            )
        return ClaudeCodeWorker(
            claude_bin=self._claude_bin,
            work_dir=self._work_dir,
            timeout=self._timeout,
            system_prompt=self._system_prompt,
            session_id=session_id,
            model=self._backbone_model or None,
            effort_level=self._effort_level or None,
        )

    def _save_active_sessions(self):
        """将所有活跃 worker 的 session_id 持久化。"""
        active = {
            user_key: worker.session_id
            for user_key, worker in self._workers.items()
            if worker.session_id
        }
        if active:
            self.session_mgr.save(active, worker_type=self._worker_type)
