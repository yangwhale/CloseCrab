#!/usr/bin/env bash
# 薄壳：把本地工作区的 infra/lk-hk + infra/native-token 拷到专机，在专机上 sudo 跑 install.sh。
# 本机不读任何密钥、不传任何密钥 —— 密钥由专机自己用它的服务账号从 Secret Manager 拉。
# 专机上没 git checkout 时用它最方便；有 checkout 就直接在专机上 `sudo infra/lk-hk/install.sh`。
#
# 用法: infra/lk-hk/remote-install.sh [ssh-host，默认 lk-hk] [install.sh 的选项...]
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
INFRA="$(cd "$HERE/.." && pwd)"
HOST="lk-hk"
if [[ $# -gt 0 && "$1" != -* ]]; then HOST="$1"; shift; fi
RTMP="$(ssh "$HOST" 'mktemp -d')"
tar -C "$INFRA" --exclude=__pycache__ -cf - lk-hk native-token | ssh "$HOST" "tar -C '$RTMP' -xf -"
ARGS=""; (($#)) && ARGS="$(printf '%q ' "$@")"
ssh "$HOST" "sudo bash '$RTMP/lk-hk/install.sh' $ARGS; rc=\$?; rm -rf '$RTMP'; exit \$rc"
