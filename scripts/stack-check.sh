#!/usr/bin/env bash
# 全栈状态一把过 —— 三个现役仓库 + 在跑的服务（已归档的见 docs/ARCHIVED.md）。
# 只读，不改任何东西。用法：scripts/stack-check.sh
#
# 设计原则：**查不到就说查不到，不猜**。每一项都标明判据来源，
# 免得「没输出」被当成「没问题」。
set -u

while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "未知参数: $1" >&2; exit 2 ;;
  esac
done

G="\033[32m"; Y="\033[33m"; R="\033[31m"; D="\033[90m"; N="\033[0m"
ok(){ printf "  ${G}✓${N} %s\n" "$*"; }
warn(){ printf "  ${Y}!${N} %s\n" "$*"; }
bad(){ printf "  ${R}✗${N} %s\n" "$*"; }
dim(){ printf "     ${D}%s${N}\n" "$*"; }

echo "━━━ 仓库 ━━━"
check_repo(){ # check_repo <本地路径> <期望 origin 关键字> <标签>
  local p="$1" want="$2" label="$3"
  if [ ! -d "$p/.git" ]; then warn "$label — 本机没有克隆（$p）"; return; fi
  local origin ahead dirty branch
  origin=$(git -C "$p" remote get-url origin 2>/dev/null || echo "")
  branch=$(git -C "$p" rev-parse --abbrev-ref HEAD 2>/dev/null)
  dirty=$(git -C "$p" status --porcelain 2>/dev/null | wc -l)
  if [ -z "$origin" ]; then
    bad "$label — ${R}没有 origin，只存在于本机${N}"; return
  fi
  case "$origin" in *"$want"*) ;; *) warn "$label — origin 不是预期的：$origin"; return ;; esac
  ahead=$(git -C "$p" log --oneline "@{u}..HEAD" 2>/dev/null | wc -l)
  local msg="$label @ $branch"
  [ "$ahead" -gt 0 ] && msg="$msg，${Y}$ahead 个提交没推${N}"
  [ "$dirty" -gt 0 ] && msg="$msg，$dirty 个文件有改动"
  if [ "$ahead" -gt 0 ]; then warn "$msg"; else ok "$msg"; fi
}
check_repo "$HOME/CloseCrab"            CloseCrab             "CloseCrab"
check_repo "$HOME/agent-starter-swift"  agent-starter-swift   "agent-starter-swift（iOS）"
check_repo "$HOME/gpu-tpu-pedia"        gpu-tpu-pedia         "gpu-tpu-pedia"

echo
echo "━━━ 在跑的服务 ━━━"
n=$(pgrep -fc "run.sh" 2>/dev/null || echo 0)
if [ "$n" -gt 0 ]; then ok "CloseCrab bot wrapper：$n 个"; else warn "没看到 run.sh 进程（可能这台不跑 bot）"; fi

echo
echo "━━━ 测试怎么跑（各家不一样）━━━"
dim "CloseCrab            python3 -m pytest -q（单测，见 docs/testing.md）  且  scripts/closecrab-smoke-test.sh <bot> --json --actions"
dim "详见 docs/stack-overview.md"
