#!/usr/bin/env bash
# 让在线的 CloseCrab App 上传最近 N 分钟诊断日志（默认 30）。日志落到 ~/.closecrab/app-diag/<设备>/。
# 用法：scripts/app-diag-pull.sh [分钟] ；之后 ls -t ~/.closecrab/app-diag/*/ | head
set -euo pipefail
d=~/.closecrab/app-diag; mkdir -p "$d"
echo "${1:-30}" > "$d/REQUEST"
echo "已请求最近 ${1:-30} 分钟诊断日志；bot 5 秒内转给 App，App 上传后见：$d/<设备>/"
