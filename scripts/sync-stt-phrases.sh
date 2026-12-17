#!/bin/bash
# 把 jarvis 每天学到的 STT 专有词表同步给 hulk（gLinux）。纯拷贝，不调 LLM。
# Chris 2026-12-17：「每天凌晨把 jarvis 的专有词表同步给 hulk」。stt.py 按文件 mtime 热加载，不用重启。
set -euo pipefail
SRC=~/.closecrab/stt_learned_phrases.json
python3 -c "import json,sys; json.load(open('$SRC'))"   # 坏文件不往外推
ssh -o ConnectTimeout=15 -o BatchMode=yes glinux 'mkdir -p ~/.closecrab && cat > ~/.closecrab/stt_learned_phrases.json.tmp && mv ~/.closecrab/stt_learned_phrases.json.tmp ~/.closecrab/stt_learned_phrases.json' < "$SRC"
echo "$(date -u +%FT%TZ) synced $(wc -c < "$SRC") bytes"
