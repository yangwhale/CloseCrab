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

"""AgyACPWorker: the public Antigravity CLI (`agy acp`) as a persistent worker.

`agy` is the external build of the same agent Jetski ships, so the ACP wire
protocol, session handling, model switching and watchdog are all inherited
from JetskiACPWorker. What differs:

  - binary: `agy` (installed by https://antigravity.google/cli/install.sh into
    ~/.local/bin), never the internal jetski-cli
  - no `[REDACTED]`: agy is the external build
  - `--app_data_dir antigravity`: agy keeps its conversations in
    ~/.gemini/antigravity-cli by default, which the Antigravity desktop app
    does not read. Pointing it at the app's own data dir makes every bot turn
    show up live in the app under "CLI Project". Override with
    AGY_APP_DATA_DIR (empty string keeps agy's default).
  - its own workspace dir, so agy and jetski bots never share a cwd
"""

import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from .jetski_acp import JetskiACPWorker

log = logging.getLogger("closecrab.workers.agy_acp")

DEFAULT_AGY_APP_DATA_DIR = "antigravity"
DEFAULT_AGY_CLI_DATA_DIR = "antigravity-cli"
# `agy login` 写下的 OAuth 凭据文件名（在 ~/.gemini/<app_data_dir>/ 下）。
TOKEN_FILE = "antigravity-oauth-token-unified"


def _resolve_agy_bin(explicit: str | None = None) -> str:
    env_bin = explicit or os.environ.get("AGY_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("agy")
    if found:
        return found
    return str(Path.home() / ".local" / "bin" / "agy")


class AgyACPWorker(JetskiACPWorker):

    def __init__(
        self,
        agy_bin: str | None = None,
        app_data_dir: str | None = None,
        work_dir: str | None = None,
        timeout: int = 600,
        system_prompt: str = "",
        session_id: Optional[str] = None,
        model: str = "",
        bot_name: str = "",
    ):
        if app_data_dir is None:
            app_data_dir = os.environ.get("AGY_APP_DATA_DIR", DEFAULT_AGY_APP_DATA_DIR)
        self._app_data_dir = app_data_dir
        super().__init__(
            jetski_bin=_resolve_agy_bin(agy_bin),
            work_dir=work_dir,
            timeout=timeout,
            system_prompt=system_prompt,
            session_id=session_id,
            model=model,
            bot_name=bot_name,
        )
        if bot_name:
            self._gemini_cwd = str(Path.home() / ".closecrab" / "agy-workspace" / bot_name)
            Path(self._gemini_cwd).mkdir(parents=True, exist_ok=True)

    def _effective_app_data_dir(self, *, warn: bool = False) -> str:
        app_dir = self._app_data_dir
        # 登录凭据是按 app_data_dir 分开存的。没装桌面版的机器（cc-tw 这种无头 VM）
        # 只在 agy 默认目录里登录过，指过去就是 session/new「Authentication required」，
        # 然后整个 bot 退回 dsh。那个目录里没有凭据时退回默认目录。
        if app_dir and not (Path.home() / ".gemini" / app_dir / TOKEN_FILE).exists():
            if warn:
                log.warning(f"agy: ~/.gemini/{app_dir} 里没登录过，改用 agy 默认目录")
            return ""
        return app_dir

    def _brain_dir(self) -> Path:
        return Path.home() / ".gemini" / (self._effective_app_data_dir() or DEFAULT_AGY_CLI_DATA_DIR) / "brain"

    def _build_cmd(self) -> list[str]:
        cmd = [self._jetski_bin, "acp"]
        app_dir = self._effective_app_data_dir(warn=True)
        if app_dir:
            cmd += ["--app_data_dir", app_dir]
        cmd.append("--dangerously-skip-permissions")
        return cmd
