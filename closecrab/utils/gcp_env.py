"""One place to resolve GCP identifiers (project / database / bucket).

This repo is public, so no real project, database or bucket name is written
in code. Every value comes from the machine:

  1. the process environment (``FIRESTORE_PROJECT`` ...)
  2. the bootstrap ``.env`` written by deploy.sh (``KEY=VALUE`` or
     ``export KEY=VALUE`` lines). Looked up at ``$CLOSECRAB_ENV_FILE``,
     then the repo root, then ``~/CloseCrab/.env``
  3. for ``gcs_bucket()`` / ``vertex_project()``: Firestore ``config/global``
     (``gcs_bucket`` / ``gcp_project``)

If none of them has it, a ``RuntimeError`` says which variable to set.

Importing this module has no side effects (no Firestore client, no prompt),
so scripts and skills can use it freely. Shell scripts can call it as

    python3 -m closecrab.utils.gcp_env firestore_project
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

log = logging.getLogger("closecrab.gcp_env")

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _env_file_candidates() -> list[Path]:
    out = []
    explicit = os.environ.get("CLOSECRAB_ENV_FILE")
    if explicit:
        out.append(Path(explicit).expanduser())
    out.append(_REPO_ROOT / ".env")
    out.append(Path.home() / "CloseCrab" / ".env")
    return out


def _read_env_file() -> dict[str, str]:
    """Parse the first existing .env candidate. Never raises."""
    for path in _env_file_candidates():
        try:
            text = path.read_text()
        except OSError:
            continue
        values: dict[str, str] = {}
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].lstrip()
            key, sep, value = line.partition("=")
            if not sep:
                continue
            key = key.strip()
            if key:
                values[key] = value.strip().strip("'\"")
        return values
    return {}


def lookup(*names: str) -> str:
    """First non-empty value among ``names`` in env, then in .env. '' if none."""
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    file_vals = _read_env_file()
    for name in names:
        val = file_vals.get(name, "").strip()
        if val:
            return val
    return ""


def require(*names: str, what: str = "") -> str:
    val = lookup(*names)
    if val:
        return val
    label = what or names[0]
    raise RuntimeError(
        f"{label} is not configured: set {' or '.join(names)} in the environment "
        f"or in the CloseCrab .env file"
    )


def firestore_project() -> str:
    return require("FIRESTORE_PROJECT", what="Firestore project")


def firestore_database() -> str:
    return require("FIRESTORE_DATABASE", what="Firestore database")


_VERTEX_VARS = ("ANTHROPIC_VERTEX_PROJECT_ID", "GOOGLE_CLOUD_PROJECT",
                "GOOGLE_VERTEX_PROJECT", "GCLOUD_PROJECT")


def _global_config_value(key: str) -> str:
    """Firestore config/global.<key>, '' on any failure."""
    try:
        doc = firestore_client().collection("config").document("global").get()
        return str(((doc.to_dict() or {}).get(key) or "") if doc.exists else "").strip()
    except Exception as e:  # noqa: BLE001 - caller raises the clear error
        log.warning("config/global.%s lookup failed: %s", key, e)
        return ""


def vertex_project() -> str:
    """GCP project for Vertex AI calls (Claude on Vertex, Gemini, TTS ...).

    env / .env (ANTHROPIC_VERTEX_PROJECT_ID, GOOGLE_CLOUD_PROJECT, ...) first,
    then Firestore config/global.gcp_project. Call it lazily (not at import
    time): main.py may fill GOOGLE_CLOUD_PROJECT after modules are imported.
    """
    val = lookup(*_VERTEX_VARS) or _global_config_value("gcp_project")
    if not val:
        raise RuntimeError(
            "Vertex AI project is not configured: set ANTHROPIC_VERTEX_PROJECT_ID or "
            "GOOGLE_CLOUD_PROJECT, or gcp_project in Firestore config/global"
        )
    return val


def local_mode() -> bool:
    """本地一键版（``scripts/local-stack.sh``）起的进程：``CLOSECRAB_LOCAL_MODE=1``。"""
    return os.environ.get("CLOSECRAB_LOCAL_MODE", "").strip() == "1"


def assert_local_mode_safe(project: str) -> None:
    """本地模式下，Firestore 必须指向模拟器、project 必须是 ``demo-`` 前缀，否则拒绝启动。

    防的是「本地进程误写线上」：``run.sh`` 每轮都 source ``~/.zshenv``，那里常有真实的
    ``FIRESTORE_PROJECT``；只要有一处没被本地配置盖住，这里就直接抛，而不是悄悄连上云端。
    ``demo-`` 前缀的 project 在 Google 侧不存在，即使哪条路没走模拟器也写不进任何真实资源。
    """
    if not local_mode():
        return
    if not os.environ.get("FIRESTORE_EMULATOR_HOST", "").strip():
        raise RuntimeError("CLOSECRAB_LOCAL_MODE=1 但 FIRESTORE_EMULATOR_HOST 没设：拒绝连云端 Firestore")
    if not project.startswith("demo-"):
        raise RuntimeError(f"CLOSECRAB_LOCAL_MODE=1 但 FIRESTORE_PROJECT={project!r} 不是 demo- 前缀：拒绝启动")


def firestore_client(database: str | None = None):
    """Firestore client for the main (or a named) database."""
    from google.cloud import firestore
    assert_local_mode_safe(firestore_project())
    return firestore.Client(project=firestore_project(),
                            database=database or firestore_database())


def gcs_bucket() -> str:
    """Bucket name without ``gs://``. Env/.env first, then config/global."""
    val = lookup("GCS_BUCKET") or _global_config_value("gcs_bucket")
    val = val.strip()
    if val.startswith("gs://"):
        val = val[len("gs://"):]
    val = val.rstrip("/")
    if not val:
        raise RuntimeError(
            "GCS bucket is not configured: set GCS_BUCKET in the environment or "
            "the CloseCrab .env file, or gcs_bucket in Firestore config/global"
        )
    return val


_CLI = {
    "firestore_project": firestore_project,
    "firestore_database": firestore_database,
    "vertex_project": vertex_project,
    "gcs_bucket": gcs_bucket,
}


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in _CLI:
        print(f"usage: python3 -m closecrab.utils.gcp_env {{{'|'.join(_CLI)}}}",
              file=sys.stderr)
        return 2
    try:
        print(_CLI[argv[0]]())
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
