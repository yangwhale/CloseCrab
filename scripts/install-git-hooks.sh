#!/usr/bin/env bash
# 安装 CloseCrab 的 git 钩子（幂等）。目前只有一个：pre-commit → scripts/precommit-scan.py
#
#   scripts/install-git-hooks.sh          # 安装 / 更新
#   scripts/install-git-hooks.sh --check  # 只检查装没装，不改动
#
# 已有的 pre-commit 不是本脚本装的 → 不覆盖，在末尾追加一段调用，并提示检查。
# 钩子目录用 `git rev-parse --git-path hooks` 取，尊重 core.hooksPath 和 worktree。
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MARKER="closecrab-precommit-scan"
CHECK_ONLY=0
[[ "${1:-}" == "--check" ]] && CHECK_ONLY=1

if ! git -C "$REPO_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    echo "install-git-hooks: $REPO_DIR 不是 git 仓库，跳过" >&2
    exit 0
fi

HOOKS_DIR="$(cd "$REPO_DIR" && git rev-parse --git-path hooks)"
[[ "$HOOKS_DIR" = /* ]] || HOOKS_DIR="$REPO_DIR/$HOOKS_DIR"
HOOK="$HOOKS_DIR/pre-commit"

# 调用段：在提交时的仓库根目录里找扫描脚本（老 commit 的 worktree 里可能没有，就跳过）
read -r -d '' CALL_BLOCK <<'EOF' || true
# >>> closecrab-precommit-scan (scripts/install-git-hooks.sh) >>>
_cc_top="$(git rev-parse --show-toplevel)"
if [ -f "$_cc_top/scripts/precommit-scan.py" ]; then
    python3 "$_cc_top/scripts/precommit-scan.py" || exit 1
else
    echo "precommit-scan: 本工作树没有 scripts/precommit-scan.py，跳过扫描" >&2
fi
# <<< closecrab-precommit-scan <<<
EOF

if [[ -f "$HOOK" ]] && grep -q "$MARKER" "$HOOK"; then
    if (( CHECK_ONLY )); then echo "pre-commit 钩子已安装：$HOOK"; exit 0; fi
    # 是我们装的：只刷新调用段，钩子里别的内容原样保留
    python3 - "$HOOK" "$CALL_BLOCK" <<'PY'
import re, sys
path, block = sys.argv[1], sys.argv[2]
s = open(path).read()
s2 = re.sub(r"# >>> closecrab-precommit-scan.*?# <<< closecrab-precommit-scan <<<", lambda m: block, s, flags=re.S)
if s2 != s:
    open(path, "w").write(s2)
PY
    chmod +x "$HOOK"
    echo "pre-commit 钩子已是最新：$HOOK"
    exit 0
fi

if (( CHECK_ONLY )); then echo "pre-commit 钩子未安装（$HOOK）" >&2; exit 1; fi

mkdir -p "$HOOKS_DIR"
if [[ -f "$HOOK" ]]; then
    cp -p "$HOOK" "$HOOK.bak-$(date +%Y%m%d%H%M%S)"
    printf '\n%s\n' "$CALL_BLOCK" >> "$HOOK"
    chmod +x "$HOOK"
    echo "⚠️  $HOOK 原来就有内容，已在末尾追加扫描调用（原文件备份为 .bak-*）。"
    echo "    如果原钩子中途 exit 0，追加的扫描不会执行 —— 请打开检查。"
else
    printf '#!/bin/sh\n%s\n' "$CALL_BLOCK" > "$HOOK"
    chmod +x "$HOOK"
    echo "pre-commit 钩子已安装：$HOOK"
fi
