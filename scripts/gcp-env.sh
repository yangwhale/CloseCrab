# shellcheck shell=bash
# Source me. Resolves GCP identifiers the same way as closecrab/infra/gcp_env.py:
# environment variable → CloseCrab .env → (bucket only) Firestore config/global.
# No real project / bucket name lives in this public repo.
#
#   source "$(dirname "$0")/gcp-env.sh"
#   PROJECT="$(gcp_env firestore_project)" || exit 1
#
# gcp_env <firestore_project|firestore_database|vertex_project|gcs_bucket>
#   prints the value; on failure prints the reason to stderr and returns non-zero.

_CLOSECRAB_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

gcp_env() {
    PYTHONPATH="$_CLOSECRAB_ROOT${PYTHONPATH:+:$PYTHONPATH}" \
        python3 -W ignore -m closecrab.infra.gcp_env "$1"
}
