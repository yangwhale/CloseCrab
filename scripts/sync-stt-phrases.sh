#!/bin/bash
# 把本机每天学到的 STT 专有词表同步给另一台跑 bot 的机器。纯拷贝，不调 LLM。
# stt.py 按文件 mtime 热加载，对方不用重启。
# 目标机是 ssh 别名，从 STT_SYNC_HOST 读（cron 环境里也读得到：缺省再看 ~/.closecrab/stt-sync-host）。
# 两处都没有就跳过，不报错。
set -euo pipefail
SRC=~/.closecrab/stt_learned_phrases.json
HOST="${STT_SYNC_HOST:-$(cat ~/.closecrab/stt-sync-host 2>/dev/null || true)}"
if [ -z "$HOST" ]; then
    echo "$(date -u +%FT%TZ) STT_SYNC_HOST 没设，跳过"
    exit 0
fi
python3 -c "import json,sys; json.load(open('$SRC'))"   # 坏文件不往外推
ssh -o ConnectTimeout=15 -o BatchMode=yes "$HOST" 'mkdir -p ~/.closecrab && cat > ~/.closecrab/stt_learned_phrases.json.tmp && mv ~/.closecrab/stt_learned_phrases.json.tmp ~/.closecrab/stt_learned_phrases.json' < "$SRC"
echo "$(date -u +%FT%TZ) synced $(wc -c < "$SRC") bytes to $HOST"
