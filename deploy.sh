#!/bin/bash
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

# CloseCrab 部署脚本 — 在本机执行
#
# 用法:
#   ./deploy.sh              # 完整安装: Claude Code 环境 + Skills + Bot
#   ./deploy.sh --cc-only    # 只装 Claude Code 环境 + Skills
#   ./deploy.sh --bot        # 补装 Bot（已有 CC 环境后追加）
#   ./deploy.sh --voice      # 安装 / 升级 Voice IO 依赖 (Python 包 + LiveKit infra)
#                            # 需配合 --voice-component (装哪几个组件)
#
# 组合示例:
#   ./deploy.sh --bot --voice --voice-component frontend,agent
#
# 前提: Claude Code CLI 已安装 (curl -fsSL https://claude.ai/install.sh | bash)

set -euo pipefail

# 私有 skill 目录（可选）。默认 ~/private-skills；有需要就 export 覆盖，
# 或把它软链到你自己的私有仓库。不存在则整段跳过。
PRIVATE_SKILLS_DIR="${PRIVATE_SKILLS_DIR:-$HOME/private-skills}"

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/config/env.sh"

# --- Skill allowlist helper ---
# 不在 allowlist 的 skill 在 deploy 时全部跳过 (Claude Code / Gemini / OpenClaw 一致)
SKILL_ALLOWLIST_FILE="${SKILL_ALLOWLIST_FILE:-$SCRIPT_DIR/config/skill-allowlist.txt}"
# 私有 skill 的名字不进公开仓库：它们列在 $PRIVATE_SKILLS_DIR/allowlist.txt，两份合并读
PRIVATE_SKILL_ALLOWLIST_FILE="${PRIVATE_SKILL_ALLOWLIST_FILE:-$PRIVATE_SKILLS_DIR/allowlist.txt}"
SKILL_ALLOWLIST=()
for _alf in "$SKILL_ALLOWLIST_FILE" "$PRIVATE_SKILL_ALLOWLIST_FILE"; do
    [[ -f "$_alf" ]] || continue
    while IFS= read -r _line; do
        _line="${_line%%#*}"   # 去行内注释
        _line="${_line//[[:space:]]/}"
        [[ -z "$_line" ]] && continue
        SKILL_ALLOWLIST+=("$_line")
    done < "$_alf"
done
skill_allowed() {
    # allowlist 缺失 → 不过滤 (兼容旧行为)
    [[ ${#SKILL_ALLOWLIST[@]} -eq 0 ]] && return 0
    local target="$1"
    for s in "${SKILL_ALLOWLIST[@]}"; do
        [[ "$s" == "$target" ]] && return 0
    done
    return 1
}

MODE="full"
USE_NPM=false
INSTALL_VOICE=false
# 这些只做转发, **不在这里校验**。哪个组件需要哪个参数, 由
# scripts/install-livekit.sh 一家说了算 —— 两边各写一份判断, 迟早漂移成
# 「deploy.sh 说缺参数, 直接跑安装脚本却好好的」。
VOICE_COMPONENT=""
VOICE_CADDY_MODE=""
VOICE_FRONTEND_DOMAIN=""
VOICE_SIGNALING_DOMAIN=""
VOICE_ADMIN_EMAIL=""
VOICE_PUBLIC_WSS_URL=""
VOICE_ALLOWED_ROOMS=""
VOICE_FRONTEND_UPSTREAM=""
VOICE_SFU_URL=""
# 上面那几个是常用的, 给个好记的名字。**但不要把安装脚本的旗标在这里逐条抄一遍**
# —— 它每长一个新开关, 这里就得跟着改一次, 漏一次就变成「那个参数 deploy.sh
# 传不了」。剩下的一律走这个逃生口, 原样透传:
#   --voice-arg --sfu-upstream --voice-arg 10.0.0.1:7880 --voice-arg --allow-insecure-token
VOICE_EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cc-only) MODE="cc-only"; shift ;;
        --bot)     MODE="bot"; shift ;;
        --npm)     USE_NPM=true; shift ;;
        --voice)   INSTALL_VOICE=true; shift ;;
        --nvidia-skills) NVIDIA_SKILLS=1; shift ;;
        --voice-component)        VOICE_COMPONENT="$2"; shift 2 ;;
        --voice-caddy-mode)       VOICE_CADDY_MODE="$2"; shift 2 ;;
        --voice-frontend-domain)  VOICE_FRONTEND_DOMAIN="$2"; shift 2 ;;
        --voice-signaling-domain) VOICE_SIGNALING_DOMAIN="$2"; shift 2 ;;
        --voice-email)            VOICE_ADMIN_EMAIL="$2"; shift 2 ;;
        --voice-public-wss-url)   VOICE_PUBLIC_WSS_URL="$2"; shift 2 ;;
        --voice-allowed-rooms)    VOICE_ALLOWED_ROOMS="$2"; shift 2 ;;
        --voice-frontend-upstream) VOICE_FRONTEND_UPSTREAM="$2"; shift 2 ;;
        --voice-sfu-url)          VOICE_SFU_URL="$2"; shift 2 ;;
        --voice-arg)              VOICE_EXTRA_ARGS+=("$2"); shift 2 ;;
        --help|-h)
            cat <<'HELP'
用法: ./deploy.sh [--cc-only | --bot] [--npm] [--voice ...]

  (无参数)    完整安装: Claude Code 环境 + Skills + Bot
  --cc-only   只装 Claude Code 环境 + Skills
  --bot       补装 Bot（需要先装过 CC 环境）
  --npm       用 npm 安装 Claude Code (默认用官方 install.sh)

Voice IO (LiveKit) 选项 (任何 mode 都可叠加):
  --voice                          启用 voice 安装 (Python 依赖 + LiveKit infra)
  --voice-component LIST           **必填**。装哪几个组件, 逗号分隔:
                                     sfu       livekit-server (SFU 那台)
                                     frontend  Next.js 网页入口
                                     agent     Gemini Live agent
                                     caddy     反代站点片段
                                   这几样通常**不在同一台机器上**, 所以没有默认值 ——
                                   猜一个默认等于在别人的机器上装别人的东西。
  --voice-caddy-mode MODE          gclb-iap (默认, 现行生产) | direct
  --voice-frontend-domain DOMAIN   对外域名 (装 caddy 时要)
  --voice-signaling-domain DOMAIN  独立 signaling 域名 (只有 direct 模式要)
  --voice-email EMAIL              Let's Encrypt 邮箱 (只有 direct 模式要)
  --voice-public-wss-url URL       浏览器侧 signaling URL (gclb-iap 下是 wss://<域名>/lk)
  --voice-allowed-rooms LIST       网页入口的房间白名单 (== bot 名)
                                   会写回 Firestore config/livekit.allowed_rooms；不传则沿用那里的
  --voice-frontend-upstream H:P    Caddy 回源前端的地址。**跨机时必须给** ——
                                   反代跟前端常常不在一台机器上
  --voice-sfu-url ws://H:P         frontend/agent 连 SFU 的内网地址
                                   (不给就用 Firestore config/livekit.url)

  --voice-arg TOKEN                原样透传给 install-livekit.sh 的逃生口, 可重复。
                                   上面没列出的开关都走这里, 带值的写两次:
                                     --voice-arg --sfu-upstream --voice-arg 10.0.0.1:7880
                                     --voice-arg --allow-insecure-token

  完整旗标见 scripts/install-livekit.sh --help。上面只是常用的几个 ——
  **参数齐不齐由那个脚本判断**, deploy.sh 不重复一遍。

示例 (bot 机器: 网页入口 + Gemini Live agent):
  ./deploy.sh --voice --voice-component frontend,agent \
      --voice-public-wss-url wss://live.example.com/lk \
      --voice-allowed-rooms  bunny,jarvis

示例 (SFU 机器: 服务端 + 反代片段):
  ./deploy.sh --voice --voice-component sfu,caddy \
      --voice-frontend-domain live.example.com \
      --voice-frontend-upstream 10.0.0.5:3000
HELP
            exit 0
            ;;
        *) echo "未知参数: $1"; echo "运行 $0 --help 查看用法"; exit 1 ;;
    esac
done

# ====================================================================
# 辅助函数: 将环境变量持久化到 ~/.zshenv
# ====================================================================

persist_to_zshenv() {
    local var_name="$1"
    local var_value="$2"
    local zshenv="$HOME/.zshenv"

    # 如果已有同名 export 行，替换它；否则追加
    if [[ -f "$zshenv" ]] && grep -q "^export ${var_name}=" "$zshenv"; then
        # 用 sed 原地替换。
        # ⚠️ **BSD sed（macOS）的 `-i` 必须带备份后缀参数**，GNU sed 不用。
        #    写成 `sed -i "s|...|"` 在 macOS 上会把后面那串当成备份后缀、
        #    把文件名当成脚本，报 `command c expects \ followed by text`，
        #    然后整个 deploy 在 [3/13] 就退出，走不到部署 skills 那一步。
        #    只在「.zshenv 里已有同名 export 行」时才走这条分支 —— 所以
        #    第一次装的人碰不到，**装过一次之后必踩**（2026-09-17 tommy 在 Mac 上撞到）。
        if sed --version >/dev/null 2>&1; then
            sed -i "s|^export ${var_name}=.*|export ${var_name}=\"${var_value}\"|" "$zshenv"
        else
            sed -i '' "s|^export ${var_name}=.*|export ${var_name}=\"${var_value}\"|" "$zshenv"
        fi
    else
        # 首次写入时加注释头
        if [[ ! -f "$zshenv" ]] || ! grep -q "# CloseCrab deploy secrets" "$zshenv"; then
            echo "" >> "$zshenv"
            echo "# CloseCrab deploy secrets (不要放进 git)" >> "$zshenv"
        fi
        echo "export ${var_name}=\"${var_value}\"" >> "$zshenv"
    fi
    # 当前 shell 立即生效
    export "${var_name}=${var_value}"
}

# ====================================================================
# 从 Firestore 拉取 Secrets
# ====================================================================

pull_secrets_from_firestore() {
    # 确保 google-cloud-firestore 可用
    if ! python3 -c "from google.cloud import firestore" 2>/dev/null; then
        echo "  安装 google-cloud-firestore..."
        # 确保 pip 可用
        if ! command -v pip3 &>/dev/null && ! python3 -m pip --version &>/dev/null; then
            sudo apt-get update -qq && sudo apt-get install -y -qq python3-pip 2>/dev/null || true
        fi
        local PIP="pip3"
        command -v pip3 &>/dev/null || PIP="python3 -m pip"
        $PIP install --break-system-packages --quiet google-cloud-firestore 2>/dev/null || \
        $PIP install --user --quiet google-cloud-firestore 2>/dev/null || true
    fi

    # 需要 .env 中的 FIRESTORE_PROJECT
    local fs_project="${FIRESTORE_PROJECT:-}"
    local fs_database="${FIRESTORE_DATABASE:-closecrab}"

    if [[ -z "$fs_project" ]]; then
        # 尝试从 repo 的 .env 读取
        if [[ -f "$SCRIPT_DIR/.env" ]]; then
            fs_project=$(grep '^FIRESTORE_PROJECT=' "$SCRIPT_DIR/.env" | cut -d= -f2)
            fs_database=$(grep '^FIRESTORE_DATABASE=' "$SCRIPT_DIR/.env" | cut -d= -f2)
        fi
    fi

    if [[ -z "$fs_project" ]]; then
        echo "  Firestore 未配置，跳过远程拉取"
        return
    fi

    echo "  从 Firestore config/secrets 拉取..."
    local pulled
    pulled=$(python3 -c "
import json
try:
    from google.cloud import firestore
    db = firestore.Client(project='$fs_project', database='${fs_database:-closecrab}')
    doc = db.collection('config').document('secrets').get()
    if doc.exists:
        print(json.dumps(doc.to_dict()))
    else:
        print('{}')
except Exception as e:
    import sys
    print(f'ERROR: {e}', file=sys.stderr)
    print('{}')
" 2>/dev/null) || pulled="{}"

    if [[ "$pulled" == "{}" ]]; then
        echo "  Firestore 无 secrets 或连接失败"
        return
    fi

    # 解析 JSON，export 缺失的变量
    local count=0
    for var in "${CC_SECRETS[@]}"; do
        val="${!var:-}"
        if [[ -z "$val" ]]; then
            fs_val=$(echo "$pulled" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('$var',''))" 2>/dev/null)
            if [[ -n "$fs_val" ]]; then
                export "$var=$fs_val"
                persist_to_zshenv "$var" "$fs_val"
                count=$((count + 1))
            fi
        fi
    done
    echo "  从 Firestore 拉取了 $count 个 secrets"
}

# ====================================================================
# 交互式收集缺失的 Secrets（Firestore 拉不到时 fallback）
# ====================================================================

collect_secrets() {
    echo ""
    echo "--- 检查环境变量 ---"

    # 先从 Firestore 拉取
    pull_secrets_from_firestore

    local has_missing=false
    # 检测 stdin 是否为 terminal（非交互模式下跳过提示）
    local interactive=false
    [[ -t 0 ]] && interactive=true

    # 变量描述（交互模式下显示帮助）
    # 用函数代替 declare -A，兼容 bash 3.2（macOS 自带）
    _var_desc() {
        case "$1" in
            ANTHROPIC_VERTEX_PROJECT_ID) echo "Vertex AI 项目 ID（必填，用于调用 Claude 模型）" ;;
            GCS_BUCKET) echo "GCS 桶名（CC Pages 和共享 Memory 需要，如 my-bucket）" ;;
            CC_PAGES_URL_PREFIX) echo "CC Pages 公网 URL（如 https://cc.example.com）" ;;
            GITHUB_PERSONAL_ACCESS_TOKEN) echo "GitHub PAT（GitHub MCP Server 需要）" ;;
            GEMINI_API_KEY) echo "Gemini API Key（Gemini CLI 需要）" ;;
            CONTEXT7_API_KEY) echo "Context7 API Key（Context7 MCP Server）" ;;
            JINA_API_KEY) echo "Jina AI API Key（Jina MCP Server）" ;;
            TAVILY_API_KEY) echo "Tavily API Key（Tavily MCP Server）" ;;
        esac
    }

    # CC 相关 secrets (从 config/env.sh 的 CC_SECRETS 数组读取)
    for var in "${CC_SECRETS[@]}"; do
        val="${!var:-}"
        if [[ -n "$val" ]]; then
            echo "  ✓ $var 已设置"
        else
            has_missing=true
            if $interactive; then
                local desc
                desc=$(_var_desc "$var")
                echo ""
                echo "  ✗ $var 未设置"
                [[ -n "$desc" ]] && echo "    $desc"
                read -rp "    请输入 ${var} (直接回车跳过): " input
                if [[ -n "$input" ]]; then
                    persist_to_zshenv "$var" "$input"
                    echo "    已保存"
                else
                    echo "    已跳过 (settings.json 中将保留占位符)"
                fi
            else
                echo "  ✗ $var 未设置 (非交互模式，跳过提示)"
            fi
        fi
    done

    # Bot token 已迁移到 Firestore bots/{name} 文档，不再通过环境变量管理

    if $has_missing; then
        if $interactive; then
            echo ""
            echo "  提示: secrets 已保存到 Firestore，下次部署其他机器自动拉取"
        else
            echo ""
            echo "  ============================================"
            echo "  ⚠⚠⚠ 关键 secrets 缺失！"
            echo "  gcsfuse 挂载和部分 MCP 功能将不可用"
            echo "  请以交互模式重新运行: ./deploy.sh"
            echo "  或写入 Firestore config/secrets 后重新部署"
            echo "  ============================================"
        fi
    fi

    # 回写新收集的 secrets 到 Firestore（下次部署其他机器可自动拉取）
    push_secrets_to_firestore

    echo ""
}

push_secrets_to_firestore() {
    local fs_project="${FIRESTORE_PROJECT:-}"
    if [[ -z "$fs_project" && -f "$SCRIPT_DIR/.env" ]]; then
        fs_project=$(grep '^FIRESTORE_PROJECT=' "$SCRIPT_DIR/.env" | cut -d= -f2)
    fi
    [[ -z "$fs_project" ]] && return

    local fs_database="${FIRESTORE_DATABASE:-closecrab}"
    if [[ -f "$SCRIPT_DIR/.env" ]]; then
        fs_database=$(grep '^FIRESTORE_DATABASE=' "$SCRIPT_DIR/.env" | cut -d= -f2)
    fi

    python3 -c "
import os
try:
    from google.cloud import firestore
    db = firestore.Client(project='$fs_project', database='${fs_database:-closecrab}')
    updates = {}
    for var in ['ANTHROPIC_VERTEX_PROJECT_ID', 'CC_PAGES_URL_PREFIX', 'CONTEXT7_API_KEY',
                'GCS_BUCKET', 'GEMINI_API_KEY', 'GITHUB_PERSONAL_ACCESS_TOKEN',
                'JINA_API_KEY', 'TAVILY_API_KEY']:
        val = os.environ.get(var, '')
        if val:
            updates[var] = val
    if updates:
        db.collection('config').document('secrets').set(updates, merge=True)
except Exception:
    pass
" 2>/dev/null || true
}

# ====================================================================
# gcsfuse 自动挂载（CC Pages + 共享 Memory）
# ====================================================================

setup_gcsfuse() {
    if [[ "$(uname)" == "Darwin" ]]; then
        echo "  macOS 检测到，跳过 gcsfuse（macOS 用 gsutil 或 Cloud Storage FUSE 替代）"
        return
    fi

    # 判断是否有 sudo
    local has_sudo=false
    sudo -n true 2>/dev/null && has_sudo=true

    # 1. 安装 gcsfuse（不依赖 GCS_BUCKET，确保二进制可用）
    if command -v gcsfuse &>/dev/null; then
        echo "  gcsfuse 已安装: $(gcsfuse --version 2>/dev/null | head -1)"
    elif $has_sudo && command -v apt-get &>/dev/null; then
        echo "  通过 apt 安装 gcsfuse..."
        local codename
        codename=$(lsb_release -c -s 2>/dev/null || echo "bookworm")
        export GCSFUSE_REPO="gcsfuse-${codename}"
        echo "deb [signed-by=/usr/share/keyrings/cloud.google.asc] https://packages.cloud.google.com/apt $GCSFUSE_REPO main" \
            | sudo tee /etc/apt/sources.list.d/gcsfuse.list >/dev/null
        curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \
            | sudo tee /usr/share/keyrings/cloud.google.asc >/dev/null
        sudo apt-get update -qq && sudo apt-get install -y -qq gcsfuse
        echo "  gcsfuse 安装完成"
    else
        echo "  无 sudo，下载 gcsfuse binary..."
        local gcsfuse_version="3.7.1"
        local tmpdir
        tmpdir=$(mktemp -d)
        (
            cd "$tmpdir"
            curl -fsSL -o gcsfuse.deb \
                "https://github.com/GoogleCloudPlatform/gcsfuse/releases/download/v${gcsfuse_version}/gcsfuse_${gcsfuse_version}_amd64.deb"
            ar x gcsfuse.deb
            tar xf data.tar.* 2>/dev/null || tar xf data.tar.gz 2>/dev/null
            mkdir -p "$HOME/.local/bin"
            cp usr/bin/gcsfuse "$HOME/.local/bin/"
            chmod +x "$HOME/.local/bin/gcsfuse"
        )
        rm -rf "$tmpdir"
        export PATH="$HOME/.local/bin:$PATH"
        echo "  gcsfuse 已安装到 $HOME/.local/bin/gcsfuse"
    fi

    if ! command -v gcsfuse &>/dev/null; then
        echo "  ⚠ gcsfuse 安装失败，跳过挂载"
        return
    fi

    # 2. 检查 GCS_BUCKET（挂载需要，安装不需要）
    local bucket="${GCS_BUCKET:-}"
    if [[ -z "$bucket" ]]; then
        echo "  ⚠ GCS_BUCKET 未设置，gcsfuse 已安装但跳过挂载（后续可手动挂载或重新 deploy）"
        return
    fi

    # 3. 确定挂载点（整个 bucket）
    local mount_parent
    if $has_sudo; then
        mount_parent="/gcs"
    else
        mount_parent="$HOME/gcs-mount"
    fi

    # 3. 挂载整个 bucket
    # 先检查是否已挂载（已挂载时 mkdir/stat 可能因 fuse 权限失败）
    if mountpoint -q "$mount_parent" 2>/dev/null; then
        echo "  $mount_parent 已挂载"
    else
        # 目录不存在时创建
        if [[ ! -d "$mount_parent" ]]; then
            if $has_sudo; then
                sudo mkdir -p "$mount_parent"
                sudo chown "$(id -u):$(id -g)" "$mount_parent"
            else
                mkdir -p "$mount_parent"
            fi
        fi
        echo "  挂载 $bucket → $mount_parent ..."
        if gcsfuse --implicit-dirs "$bucket" "$mount_parent"; then
            echo "  挂载成功"
        else
            echo "  ⚠ gcsfuse 挂载失败"
            return
        fi
    fi

    # 4. 创建 cc-pages 子目录结构
    mkdir -p "$mount_parent/cc-pages/pages" "$mount_parent/cc-pages/assets" 2>/dev/null || true
    echo "  cc-pages/pages/ 和 cc-pages/assets/ 目录已就绪"

    # 5. 共享 Memory 挂载：将 bucket 内 memory/shared/ 链接到 project memory 目录
    local project_name
    project_name=$(echo "$HOME" | tr '/' '-')
    local memory_shared="$HOME/.claude/projects/${project_name}/memory/shared"
    local gcs_shared="$mount_parent/memory/shared"
    mkdir -p "$mount_parent/memory/shared" 2>/dev/null || true

    if [[ -L "$memory_shared" ]]; then
        echo "  shared memory symlink 已存在: $(readlink "$memory_shared")"
    elif [[ -d "$memory_shared" ]]; then
        echo "  shared memory 目录已存在（非 symlink），跳过"
    else
        mkdir -p "$(dirname "$memory_shared")"
        ln -s "$gcs_shared" "$memory_shared"
        echo "  shared memory: $memory_shared → $gcs_shared"
    fi

    # 6. fstab 持久化（仅有 sudo 时）
    if $has_sudo; then
        local fstab_entry="${bucket} ${mount_parent} gcsfuse implicit_dirs,allow_other,_netdev 0 0"
        if grep -qF "$bucket" /etc/fstab 2>/dev/null; then
            echo "  fstab 条目已存在"
        else
            echo "$fstab_entry" | sudo tee -a /etc/fstab >/dev/null
            echo "  fstab 条目已添加"
        fi
    fi

    echo "  gcsfuse 设置完成: CC_PAGES_WEB_ROOT=$mount_parent/cc-pages"
}

# 先加载已有环境变量（之前成功 deploy 可能已写入 ~/.zshenv）
# set +u: ~/.zshenv 可能引用未定义变量（zsh 插件等），在 set -u 下会报错
if [[ -f "$HOME/.zshenv" ]]; then
    set +u; source "$HOME/.zshenv" 2>/dev/null || true; set -u
fi

collect_secrets
echo "=== CloseCrab Deploy (mode: $MODE) ==="

# ====================================================================
# Claude Code 环境安装
# ====================================================================

# ─────────────────────────────────────────────────────────────────────
# Helper: install npm package globally + symlink to /usr/local/bin
#
# Why symlink: BotCore python is launched by systemd/launcher, its PATH is
# inherited from systemd (no ~/.npm-global/bin). KiloWorker / OpenClawWorker
# call subprocess_exec(bin_name, ...) → shutil.which(bin_name) at __init__
# returns None → silent fail when spawning. /usr/local/bin is in default
# systemd PATH, so symlinking there bypasses the PATH-isolation gap.
#
# Usage: install_npm_bin <npm_pkg> <bin_name> [display_name]
# Example: install_npm_bin "@kilocode/cli" "kilo" "Kilo CLI"
# ─────────────────────────────────────────────────────────────────────
ensure_symlink() {
    local src="$1"
    local name="$2"
    local dst="/usr/local/bin/$name"
    if [[ "$(readlink -f "$dst" 2>/dev/null)" == "$(readlink -f "$src" 2>/dev/null)" ]]; then
        return 0
    fi
    if sudo -n true 2>/dev/null; then
        sudo ln -sf "$src" "$dst" 2>/dev/null && \
            echo "  symlink: $dst -> $src"
    else
        echo "  ⚠ sudo 需密码, 跳过 symlink $dst (BotCore python 可能找不到 $name)"
    fi
}

install_npm_bin() {
    local pkg="$1"
    local bin_name="$2"
    local display_name="${3:-$bin_name}"

    # 1. Already installed?
    if command -v "$bin_name" &>/dev/null; then
        local existing="$(command -v "$bin_name")"
        echo "  $display_name 已装: $existing ($("$bin_name" --version 2>&1 | head -1))"
        # Always re-ensure symlink (handles case where user installed to ~/.npm-global but no /usr/local symlink)
        if [[ "$existing" != "/usr/local/bin/$bin_name" ]]; then
            ensure_symlink "$existing" "$bin_name"
        fi
        return 0
    fi

    # 2. Standardize npm prefix (avoid sudo for npm install)
    local NPM_PREFIX
    NPM_PREFIX="$(npm config get prefix 2>/dev/null)"
    if [[ "$NPM_PREFIX" == "/usr" || "$NPM_PREFIX" == "/usr/local" ]]; then
        echo "  npm prefix=$NPM_PREFIX (系统级), 切到 ~/.npm-global 避免 sudo"
        mkdir -p "$HOME/.npm-global"
        npm config set prefix "$HOME/.npm-global" 2>/dev/null
        export PATH="$HOME/.npm-global/bin:$PATH"
        # Add to .bashrc for interactive shells
        if [[ -f "$HOME/.bashrc" ]] && ! grep -q "npm-global/bin" "$HOME/.bashrc" 2>/dev/null; then
            echo 'export PATH="$HOME/.npm-global/bin:$PATH"' >> "$HOME/.bashrc"
        fi
    fi

    # 3. Install (try user-level first, sudo fallback)
    echo "  装 $display_name ($pkg)..."
    if npm install -g "$pkg" 2>&1 | tail -3; then
        echo "  ✅ $display_name 已装"
    elif sudo -n true 2>/dev/null && sudo npm install -g "$pkg" 2>&1 | tail -3; then
        echo "  ✅ $display_name 已装 (via sudo)"
    else
        echo "  ⚠ $display_name 安装失败, 手动跑: npm install -g $pkg"
        return 1
    fi

    # 4. Symlink to /usr/local/bin (BotCore python PATH workaround)
    local BIN_PATH="$HOME/.npm-global/bin/$bin_name"
    if [[ -x "$BIN_PATH" ]]; then
        ensure_symlink "$BIN_PATH" "$bin_name"
    elif command -v "$bin_name" &>/dev/null; then
        ensure_symlink "$(command -v "$bin_name")" "$bin_name"
    fi
}

install_cc() {
    # ----------------------------------------------------------------
    # 0. 基础工具检查 (nodejs, npm, git)
    # ----------------------------------------------------------------
    echo "[0/13] 检查基础工具..."
    # git
    if ! command -v git &>/dev/null; then
        echo "  安装 git..."
        sudo apt-get update -qq && sudo apt-get install -y -qq git 2>/dev/null || true
    fi
    # Node.js: 需要 20+，Debian/Ubuntu apt 默认版本太旧，自动加 nodesource 源
    local need_node=false
    if ! command -v node &>/dev/null; then
        need_node=true
    elif [[ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 20 ]]; then
        echo "  Node.js $(node -v) 版本过低 (需要 20+)，升级中..."
        need_node=true
    fi
    if $need_node; then
        echo "  安装 Node.js 22 (nodesource)..."
        if curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - 2>/dev/null \
            && sudo apt-get install -y -qq nodejs 2>/dev/null; then
            echo "  ✓ node: $(node --version)"
        else
            echo "  ⚠ Node.js 22 自动安装失败，请手动安装: https://nodejs.org/"
        fi
    fi
    # 验证
    for pkg_cmd in git node npm; do
        if command -v "$pkg_cmd" &>/dev/null; then
            echo "  ✓ $pkg_cmd: $($pkg_cmd --version 2>/dev/null | head -1)"
        else
            echo "  ⚠ $pkg_cmd 未找到"
        fi
    done

    # ----------------------------------------------------------------
    # 1. Claude CLI 检查
    # ----------------------------------------------------------------
    # 确保 ~/.local/bin 在 PATH 中（Claude CLI 默认安装位置）
    export PATH="$HOME/.local/bin:$PATH"

    echo "[1/13] 检查 Claude Code CLI..."
    if command -v claude &>/dev/null; then
        echo "  已安装: $(claude --version)"
    else
        echo "  未安装，正在安装..."
        local installed=false
        if ! $USE_NPM; then
            # 优先尝试官方安装脚本
            if curl -fsSL https://claude.ai/install.sh 2>/dev/null | bash 2>&1; then
                export PATH="$HOME/.local/bin:$PATH"
                installed=true
            else
                echo "  官方安装脚本失败（可能是区域限制），尝试 npm 安装..."
            fi
        fi
        if ! $installed; then
            # npm fallback（或 --npm 模式）
            # 先试不带 sudo（Homebrew/nvm 环境），失败再 sudo
            if npm install -g @anthropic-ai/claude-code 2>&1 | tail -3; then
                installed=true
            elif sudo -n true 2>/dev/null && sudo npm install -g @anthropic-ai/claude-code 2>&1 | tail -3; then
                installed=true
            fi
        fi
        if $installed && command -v claude &>/dev/null; then
            echo "  安装完成: $(claude --version)"
        else
            echo "  ✗ 安装失败，请手动安装: https://docs.anthropic.com/en/docs/claude-code"
            exit 1
        fi
    fi

    # ----------------------------------------------------------------
    # 1.5. Sandbox 依赖（bwrap）
    # ----------------------------------------------------------------
    echo "[1.5/11] 检查 sandbox 依赖..."
    if [[ "$(uname)" == "Darwin" ]]; then
        echo "  macOS 检测到，跳过 bwrap（macOS 不需要 Linux sandbox）"
    elif ! command -v bwrap &>/dev/null; then
        echo "  安装 bubblewrap..."
        sudo apt-get install -y -qq bubblewrap 2>/dev/null || echo "  ⚠ bubblewrap 安装失败（非 Debian 系统？）"
    fi
    # Ubuntu 24.04+ AppArmor 限制 unprivileged user namespaces，会导致 bwrap 报错
    if [[ -f /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]]; then
        val=$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns)
        if [[ "$val" == "1" ]]; then
            echo "  解除 AppArmor unprivileged userns 限制..."
            sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 >/dev/null
            echo "kernel.apparmor_restrict_unprivileged_userns=0" | sudo tee /etc/sysctl.d/99-bwrap.conf >/dev/null
            echo "  AppArmor userns 限制已解除并持久化"
        fi
    fi
    if command -v bwrap &>/dev/null; then
        if bwrap --ro-bind / / --dev /dev --proc /proc echo test &>/dev/null; then
            echo "  ✓ bwrap sandbox 正常"
        else
            echo "  ⚠ bwrap 已安装但验证失败，Claude Code sandbox 可能异常"
        fi
    fi

    # ----------------------------------------------------------------
    # 2. GCP 认证
    # ----------------------------------------------------------------
    echo "[2/13] GCP 认证..."
    GCLOUD_ACCOUNT=$(gcloud auth list --filter='status:ACTIVE' --format='value(account)' 2>/dev/null || true)
    if [[ -n "$GCLOUD_ACCOUNT" ]]; then
        echo "  gcloud 已认证: $GCLOUD_ACCOUNT"
    else
        # 非交互模式下不尝试 login
        if [[ -t 0 ]]; then
            echo "  需要 gcloud 认证..."
            gcloud auth login --no-launch-browser --update-adc
        else
            echo "  ⚠ gcloud 未认证 (非交互模式，跳过 — GCE VM 通常已有 SA 认证)"
        fi
    fi
    # ADC: 优先检查文件，GCE VM 有 metadata server 也可用
    if [[ -f ~/.config/gcloud/application_default_credentials.json ]]; then
        echo "  ADC 已就绪"
    elif python3 -c "import google.auth; google.auth.default()" 2>/dev/null; then
        echo "  ADC 通过 metadata server 可用 (GCE VM)"
    elif [[ -t 0 ]]; then
        echo "  ADC 缺失，认证中..."
        if ! gcloud auth application-default login --no-launch-browser; then
            echo "  ✗ ADC 认证失败，无法继续部署"
            exit 1
        fi
        echo "  ADC 认证成功"
    else
        echo "  ⚠ ADC 缺失 (非交互模式，跳过)"
    fi

    # ----------------------------------------------------------------
    # 3. Claude Code 配置
    # ----------------------------------------------------------------
    echo "[3/13] 配置 Claude Code..."
    mkdir -p ~/.claude ~/.claude/closecrab

    # 确保 ~/.zshenv 中的环境变量在非登录 shell 中也能用
    [[ -f "$HOME/.zshenv" ]] && source "$HOME/.zshenv"

    # settings.json — 统一用 envsubst 替换所有变量（secrets + dynamic）
    if [[ -f "$SCRIPT_DIR/config/settings.json" ]]; then
        # 1. 计算动态变量（按 hostname），export 到当前 shell
        compute_dynamic_vars

        # 2. 一次性 envsubst 替换所有占位符
        envsubst "$CC_ENVSUBST_VARS" < "$SCRIPT_DIR/config/settings.json" > ~/.claude/settings.json

        # 3. 检查 secret 变量是否实际注入
        MISSING=""
        for var in "${CC_SECRETS[@]}"; do
            val="${!var:-}"
            if [[ -z "$val" ]]; then
                MISSING="$MISSING $var"
            fi
        done
        if [[ -n "$MISSING" ]]; then
            echo "  ⚠ settings.json 有未注入的变量:$MISSING (功能不受影响，后续补充即可)"
        else
            echo "  settings.json 已配置 (所有变量已注入)"
        fi

        # 4. 动态变量持久化到 ~/.zshenv
        for var in "${CC_DYNAMIC_PERSIST[@]}"; do
            persist_to_zshenv "$var" "${!var}"
        done
        echo "  CC_PAGES_URL_PREFIX=$CC_PAGES_URL_PREFIX"
    elif [[ ! -f ~/.claude/settings.json ]]; then
        echo "  警告: 无 settings.json 模板，请手动配置"
    fi

    # CLAUDE.md: symlink 到 ~/.claude/（全局生效，不受 cwd 影响）
    if [[ -f "$SCRIPT_DIR/CLAUDE.md" ]]; then
        ln -sf "$SCRIPT_DIR/CLAUDE.md" ~/.claude/CLAUDE.md
        echo "  CLAUDE.md symlink: ~/.claude/CLAUDE.md → $SCRIPT_DIR/CLAUDE.md"
        # 清理旧位置的 symlink（如果存在）
        [[ -L ~/CLAUDE.md ]] && rm ~/CLAUDE.md && echo "  已清理旧 ~/CLAUDE.md symlink"
    fi

    # ----------------------------------------------------------------
    # 4. Skills 部署（增量拷贝，不删除用户自行添加的 skill）
    # ----------------------------------------------------------------
    echo "[4/13] 部署 Skills..."
    # 如果存在旧的 symlink，先移除
    if [[ -L ~/.claude/skills ]]; then
        echo "  移除旧 symlink: $(readlink ~/.claude/skills)"
        rm ~/.claude/skills
    fi
    mkdir -p ~/.claude/skills
    # Public skills — 按 allowlist 过滤
    for skill_dir in "$SCRIPT_DIR/skills/"*/; do
        [[ -d "$skill_dir" ]] || continue
        local skill_name="$(basename "$skill_dir")"
        skill_allowed "$skill_name" || continue
        rm -rf ~/.claude/skills/"$skill_name"
        cp -a "$skill_dir" ~/.claude/skills/
    done
    local _private_blocked=0
    # 私有 skills — 同样按 allowlist 过滤。目录由 PRIVATE_SKILLS_DIR 指定
    #
    # ⛔⛔ 落点若在 git 工作区里，**拒绝部署私有 skill**。
    #
    # 2026-09-17 实测：某台机器上 `~/.claude/skills` 是个软链，指向
    # **公开仓库**的工作区。`cp -a` 于是把私有 skill 的实体文件拷进了那个
    # 公开仓库 —— 内容包括证书来源、密码库名、内部系统名。当时还是 untracked
    # 没泄出去，但只要有人在那个仓库里跑一次 `git add -A` 就进公开历史了，
    # 而**公开仓库的历史是清不干净的**（旧 commit 仍可匿名下载）。
    #
    # 不用 .gitignore 兜：那只挡 `git add`，挡不住 `git add -f`，
    # 更挡不住「实体内部文件就躺在公开工作区里」这件事本身。
    # 判据取「在不在 git 工作区」而不是「仓库公不公开」—— 后者要联网要 auth，
    # 而且**判错的代价是不可逆的**。宁可对私有仓库也误报，让人显式放行。
    if [[ -d "$PRIVATE_SKILLS_DIR" ]]; then
        local _skills_real; _skills_real="$(cd ~/.claude/skills 2>/dev/null && pwd -P || echo "")"
        local _repo_top=""
        [[ -n "$_skills_real" ]] && _repo_top="$(git -C "$_skills_real" rev-parse --show-toplevel 2>/dev/null || true)"
        if [[ -n "$_repo_top" && "${ALLOW_PRIVATE_SKILLS_IN_REPO:-0}" != "1" ]]; then
            echo "" >&2
            echo "  ⛔ 拒绝部署私有 skills：落点在一个 git 工作区里" >&2
            echo "     ~/.claude/skills → $_skills_real" >&2
            echo "     所属仓库          $_repo_top" >&2
            echo "     remote           $(git -C "$_repo_top" remote get-url origin 2>/dev/null || echo '(无)')" >&2
            echo "" >&2
            echo "     私有 skill 含内部信息，不能躺在任何仓库的工作区里。三条路：" >&2
            echo "       1) 把 ~/.claude/skills 改成普通目录（治本，推荐）" >&2
            echo "       2) 确认该仓库确为私有后，ALLOW_PRIVATE_SKILLS_IN_REPO=1 重跑" >&2
            echo "       3) 不装私有 skill：unset PRIVATE_SKILLS_DIR" >&2
            echo "" >&2
            echo "     ⚠️ 公共 skills 已部署，私有的全部跳过。" >&2
            echo "" >&2
            _private_blocked=1
        fi
    fi
    #
    # ⚠️ **只跳过私有 skills，不中止整个 deploy。**
    #    脚本开头是 `set -euo pipefail` 且 install_cc 是裸调用 —— 在这里
    #    `return 1` 会让 deploy 停在 [4/13]，后面九步全不跑。那样的话，
    #    赶时间的人会直接 ALLOW_PRIVATE_SKILLS_IN_REPO=1 绕过去，
    #    **闸门反而变成了促使人绕过它的理由**。
    #    所以：公共 skills 照装、其余步骤照跑，私有的跳过并在结尾再喊一次。
    if [[ -d "$PRIVATE_SKILLS_DIR" && "${_private_blocked:-0}" != "1" ]]; then
        for skill_dir in "$PRIVATE_SKILLS_DIR"/*/; do
            [[ -d "$skill_dir" ]] || continue
            local skill_name="$(basename "$skill_dir")"
            skill_allowed "$skill_name" || continue
            rm -rf ~/.claude/skills/"$skill_name"
            cp -a "$skill_dir" ~/.claude/skills/
        done
        echo "  Skills 已部署 ($(ls ~/.claude/skills/ | wc -l) 个, 含私有 skills, allowlist 过滤)"
    elif [[ "${_private_blocked:-0}" == "1" ]]; then
        echo "  Skills 已部署 ($(ls ~/.claude/skills/ | wc -l) 个, ⛔ 私有 skills 被安全闸门拦下, 见上面)"
    else
        echo "  Skills 已部署 ($(ls ~/.claude/skills/ | wc -l) 个, allowlist 过滤)"
    fi

    # allowlist 里列了、但本机两个源都找不到的条目 —— 必须说出来。
    # 之前是静默跳过：循环是「遍历源目录 → 查名单」，名单里多一行找不到源的，
    # deploy 从头到尾不会提它一个字。后果是私有 skill 写进公开 allowlist 后，
    # 对没配 PRIVATE_SKILLS_DIR 的人「看起来装上了、实际没有」，
    # 而这正是我们到处在修的那个模式：静默失效。
    local _missing=()
    for _sk in "${SKILL_ALLOWLIST[@]}"; do
        [[ -d "$SCRIPT_DIR/skills/$_sk" ]] && continue
        [[ -d "$PRIVATE_SKILLS_DIR/$_sk" ]] && continue
        [[ -d "$SCRIPT_DIR/skills-nvidia/$_sk" ]] && continue
        _missing+=("$_sk")
    done
    if (( ${#_missing[@]} )); then
        echo "  ⚠️  allowlist 有 ${#_missing[@]} 条在本机找不到源，未安装："
        printf '        %s\n' "${_missing[@]}"
        echo "      多为只存在于私有 skill 目录的条目 —— 设 PRIVATE_SKILLS_DIR 后重跑即可。"
    fi

    # NVIDIA GPU Skills (可选, --nvidia-skills 参数启用)
    if [[ "${NVIDIA_SKILLS:-}" == "1" ]] && [[ -d "$SCRIPT_DIR/skills-nvidia" ]]; then
        for skill_dir in "$SCRIPT_DIR/skills-nvidia/"*/; do
            [[ -d "$skill_dir" ]] || continue
            local skill_name="$(basename "$skill_dir")"
            rm -rf ~/.claude/skills/"$skill_name"
            cp -a "$skill_dir" ~/.claude/skills/
        done
        echo "  NVIDIA Skills 已部署 ($(ls "$SCRIPT_DIR/skills-nvidia/" | wc -l) 个: Megatron-Core/NeMo/TileGym)"
    fi

    # Gemini CLI skills linking (if gemini CLI is available)
    if command -v gemini &>/dev/null; then
        echo "  检测到 Gemini CLI，链接 Skills..."
        # Gemini 不需要的 Claude 专属 skill (Gemini 已有等价能力或不适配)
        local GEMINI_SKIP="session-handoff skill-creator"
        local gemini_linked=0
        for skill_dir in "$SCRIPT_DIR/skills/"*/; do
            local skill_name=$(basename "$skill_dir")
            skill_allowed "$skill_name" || continue
            if echo "$GEMINI_SKIP" | grep -qw "$skill_name"; then
                continue
            fi
            if [[ -f "$skill_dir/SKILL.md" ]]; then
                gemini skills link "$skill_dir" --consent 2>/dev/null && ((gemini_linked++)) || true
            fi
        done
        # 私有 skills 也链接到 Gemini
        if [[ -d "$PRIVATE_SKILLS_DIR" ]]; then
            for skill_dir in "$PRIVATE_SKILLS_DIR"/*/; do
                [[ -d "$skill_dir" ]] || continue
                local skill_name=$(basename "$skill_dir")
                skill_allowed "$skill_name" || continue
                if echo "$GEMINI_SKIP" | grep -qw "$skill_name"; then
                    continue
                fi
                if [[ -f "$skill_dir/SKILL.md" ]]; then
                    gemini skills link "$skill_dir" --consent 2>/dev/null && ((gemini_linked++)) || true
                fi
            done
        fi
        echo "  Gemini Skills 已链接 ($gemini_linked 个)"
    fi

    # ----------------------------------------------------------------
    # 5. Helper Scripts 部署
    # ----------------------------------------------------------------
    echo "[5/13] 部署 Helper Scripts..."
    mkdir -p ~/.claude/scripts
    for f in "$SCRIPT_DIR/scripts/"*; do
        cp -a "$f" ~/.claude/scripts/
    done
    chmod +x ~/.claude/scripts/*.sh 2>/dev/null || true
    # imagen-generate.sh 已移至 skills/imagen-generator/scripts/，不再需要额外拷贝
    echo "  Scripts 部署完成 ($(ls ~/.claude/scripts/ | wc -l) 个)"
    # 本仓库是公开的：装 pre-commit 钩子，提交前扫凭据和私密词（scripts/precommit-scan.py）。
    # 失败只告警，不阻断部署。
    if [[ -x "$SCRIPT_DIR/scripts/install-git-hooks.sh" ]]; then
        "$SCRIPT_DIR/scripts/install-git-hooks.sh" | sed 's/^/  /' \
            || echo "  ⚠️  git 钩子安装失败（不影响部署），可手动跑 scripts/install-git-hooks.sh"
    fi

    # ----------------------------------------------------------------
    # 6. Auto Memory 同步（从 private repo）
    # ----------------------------------------------------------------
    echo "[6/13] 同步 Auto Memory..."
    # 检测 CC project 目录名（依赖 $HOME 路径）
    PROJECT_NAME=$(echo "$HOME" | tr '/' '-')
    MEMORY_DIR="$HOME/.claude/projects/${PROJECT_NAME}/memory"
    PRIVATE_REPO="$HOME/my-private"

    if [[ -n "${MEMORY_REPO_URL:-}" ]]; then
        if [[ ! -d "$PRIVATE_REPO/claude-code/memory" ]]; then
            echo "  克隆 private repo..."
            if git clone "$MEMORY_REPO_URL" "$PRIVATE_REPO" 2>/dev/null; then
                echo "  克隆成功"
            else
                echo "  警告: git clone 失败 (可能无 GitHub 认证)"
            fi
        else
            echo "  private repo 已存在, pull 最新..."
            git -C "$PRIVATE_REPO" pull --ff-only 2>/dev/null || true
        fi
    else
        echo "  MEMORY_REPO_URL 未设置, 跳过 private repo 同步"
    fi

    mkdir -p "$MEMORY_DIR"
    if [[ -d "$PRIVATE_REPO/claude-code/memory" ]]; then
        rsync -av "$PRIVATE_REPO/claude-code/memory/" "$MEMORY_DIR/"
        echo "  Auto Memory 同步完成 ($(ls "$MEMORY_DIR" | wc -l) 个文件)"
    else
        echo "  警告: memory 文件不可用, 跳过"
    fi

    # ----------------------------------------------------------------
    # 7. Plugins 恢复
    # ----------------------------------------------------------------
    echo "[7/13] 恢复 Plugins..."
    mkdir -p ~/.claude/plugins
    if [[ -d "$PRIVATE_REPO/claude-code/plugins" ]]; then
        # 恢复插件注册和市场配置
        for pf in installed_plugins.json known_marketplaces.json; do
            if [[ -f "$PRIVATE_REPO/claude-code/plugins/$pf" ]]; then
                cp "$PRIVATE_REPO/claude-code/plugins/$pf" ~/.claude/plugins/
            fi
        done
        echo "  插件配置已恢复 (cache 会在 CC 首次启动时自动下载)"
    else
        echo "  警告: private repo 无 plugins 配置, 跳过"
    fi

    # ----------------------------------------------------------------
    # 8. gcsfuse 挂载 (CC Pages + 共享 Memory)
    # ----------------------------------------------------------------
    echo "[8/13] 设置 gcsfuse..."
    setup_gcsfuse

    # ----------------------------------------------------------------
    # 9. Gemini CLI 安装
    # ----------------------------------------------------------------
    echo "[9/13] 安装 Gemini CLI..."
    if command -v gemini &>/dev/null; then
        echo "  已安装: $(gemini --version 2>/dev/null || echo 'unknown')"
        echo "  更新到最新版..."
        sudo npm install -g @google/gemini-cli@latest 2>&1 | tail -1
    else
        # 检查 Node.js 版本
        if ! command -v node &>/dev/null; then
            echo "  ⚠ Node.js 未安装，跳过 Gemini CLI (需要 Node.js 20+)"
        elif [[ "$(node -v | sed 's/v//' | cut -d. -f1)" -lt 20 ]]; then
            echo "  ⚠ Node.js $(node -v) 版本过低，跳过 Gemini CLI (需要 20+)"
        else
            echo "  安装中..."
            if sudo npm install -g @google/gemini-cli@latest 2>&1 | tail -1; then
                echo "  安装完成"
            else
                echo "  ⚠ 安装失败，请手动安装: npm install -g @google/gemini-cli@latest"
            fi
        fi
    fi

    # Gemini CLI 配置
    if command -v gemini &>/dev/null; then
        mkdir -p ~/.gemini
        # settings.json — Vertex AI 认证
        if [[ ! -f ~/.gemini/settings.json ]]; then
            cat > ~/.gemini/settings.json <<'GEMINI_SETTINGS'
{"ide":{"hasSeenNudge":true,"enabled":true},"security":{"auth":{"selectedType":"vertex-ai"}}}
GEMINI_SETTINGS
            echo "  settings.json 已配置 (Vertex AI)"
        else
            echo "  settings.json 已存在, 跳过"
        fi
        # .env — project + region + API key
        GEMINI_KEY="${GEMINI_API_KEY:-}"
        if [[ ! -f ~/.gemini/.env ]]; then
            VERTEX_PROJECT="${ANTHROPIC_VERTEX_PROJECT_ID:-${GOOGLE_CLOUD_PROJECT:-}}"
            cat > ~/.gemini/.env <<GEMINI_ENV
GOOGLE_CLOUD_PROJECT="${VERTEX_PROJECT}"
GOOGLE_CLOUD_LOCATION="global"
GEMINI_ENV
            if [[ -n "$GEMINI_KEY" ]]; then
                echo "GEMINI_API_KEY=\"${GEMINI_KEY}\"" >> ~/.gemini/.env
                echo "  .env 已配置 (project + region + API key)"
            else
                echo "  .env 已配置 (project + region, 无 API key)"
            fi
        else
            echo "  .env 已存在, 跳过"
        fi

        # Gemini CLI MCP — 注入与 Claude Code 相同的外部 MCP servers
        python3 -c "
import json, os
path = os.path.expanduser('~/.gemini/settings.json')
with open(path) as f:
    cfg = json.load(f)
cfg.setdefault('mcpServers', {})
changed = False
# jina-ai MCP (Gemini CLI still uses stdio; remote MCP not supported in Gemini CLI ACP)
jina_key = os.environ.get('JINA_API_KEY', '')
if 'jina-ai' not in cfg['mcpServers'] and jina_key:
    cfg['mcpServers']['jina-ai'] = {
        'command': 'npx',
        'args': ['-y', 'jina-ai-mcp-server'],
        'env': {'JINA_API_KEY': jina_key}
    }
    print('  [gemini] jina-ai MCP 已注入 (stdio, Gemini CLI 不支持远程 MCP)')
    changed = True
elif 'jina-ai' in cfg['mcpServers']:
    print('  [gemini] jina-ai MCP 已存在, 跳过')
# chrome-devtools-mcp
if 'chrome-devtools-mcp' not in cfg['mcpServers']:
    cfg['mcpServers']['chrome-devtools-mcp'] = {
        'command': 'npx',
        'args': ['-y', 'chrome-devtools-mcp@latest', '--browserUrl', 'http://127.0.0.1:9222'],
        'env': {}
    }
    print('  [gemini] chrome-devtools-mcp 已注入')
    changed = True
else:
    print('  [gemini] chrome-devtools-mcp 已存在, 跳过')
# wiki MCP
# 目录和脚本名都**探测**，不写死：不同机器管的 wiki 不是同一个
# (2026-08-09 实测：写死 ~/my-wiki-v2/mcp-server/wiki_mcp.py 这条路径根本不存在，
#  注入进去是一条死配置，而且不报错 —— 只有 Study Wiki 的机器更是永远注入不上)
wiki_dir = os.environ.get('WIKI_REPO') or ''
if not wiki_dir:
    for cand in ('~/my-wiki-v2', '~/my-wiki', '~/my-wiki-study'):
        if os.path.isdir(os.path.expanduser(cand)):
            wiki_dir = cand
            break
wiki_dir = os.path.expanduser(wiki_dir) if wiki_dir else ''
wiki_script = ''
for rel in ('scripts/wiki-mcp-server.py', 'mcp-server/wiki_mcp.py', 'scripts/wiki_mcp.py'):
    if wiki_dir and os.path.isfile(os.path.join(wiki_dir, rel)):
        wiki_script = os.path.join(wiki_dir, rel)
        break
if 'wiki' not in cfg['mcpServers'] and wiki_script:
    cfg['mcpServers']['wiki'] = {
        'command': 'python3',
        'args': [wiki_script],
        'env': {}
    }
    print(f'  [gemini] wiki MCP 已注入 ({wiki_script})')
    changed = True
elif 'wiki' in cfg['mcpServers']:
    print('  [gemini] wiki MCP 已存在, 跳过')
elif wiki_dir:
    print(f'  [gemini] 找到 wiki 目录 {wiki_dir} 但没找到 MCP server 脚本, 跳过')
else:
    print('  [gemini] 未检测到 wiki 仓库 (可设 WIKI_REPO 指定), 跳过')
# Migrate URL-based MCPs: add type=sse if missing (Gemini CLI defaults to http which fails with SSE proxies)
for name, mcfg in cfg['mcpServers'].items():
    if 'url' in mcfg and 'type' not in mcfg:
        mcfg['type'] = 'sse'
        print(f'  [gemini] {name}: added type=sse')
        changed = True
# Remove redundant stdio MCPs (parity with Claude side, ~7.8K tokens saved at cold start)
for redundant in ('github', 'playwright'):
    if redundant in cfg['mcpServers']:
        del cfg['mcpServers'][redundant]
        print(f'  [gemini] Removed redundant {redundant} stdio MCP')
        changed = True
if changed:
    with open(path, 'w') as f:
        json.dump(cfg, f, indent=2)
    print('  [gemini] settings.json 已更新')
else:
    print('  [gemini] MCP 无变更')
"
    fi

    # ----------------------------------------------------------------
    # 10. MCP Config 注入
    # ----------------------------------------------------------------
    echo "[10/13] 配置 MCP Server..."
    if [[ ! -f ~/.claude.json ]]; then
        echo '{}' > ~/.claude.json
        echo "  ~/.claude.json 已创建"
    fi
    if [[ -f ~/.claude.json ]]; then
        python3 -c "
import json, os
path = os.path.expanduser('~/.claude.json')
with open(path) as f:
    cfg = json.load(f)
cfg.setdefault('mcpServers', {})
# Remove deprecated cc-memory if present
if 'cc-memory' in cfg['mcpServers']:
    del cfg['mcpServers']['cc-memory']
    print('  Removed deprecated cc-memory MCP')
# jina-ai MCP (remote server at mcp.jina.ai)
jina_key = os.environ.get('JINA_API_KEY', '')
old_jina = cfg['mcpServers'].get('jina-ai', {})
if old_jina.get('command') == 'npx':
    # Upgrade from old stdio NPM package to remote server
    if jina_key or old_jina.get('env', {}).get('JINA_API_KEY'):
        key = jina_key or old_jina['env']['JINA_API_KEY']
        cfg['mcpServers']['jina-ai'] = {
            'type': 'http',
            'url': 'https://mcp.jina.ai/v1',
            'headers': {'Authorization': f'Bearer {key}'}
        }
        print('  jina-ai MCP 已从 stdio 升级到远程 mcp.jina.ai')
        changed = True
    else:
        print('  jina-ai MCP 跳过升级 (无 API key)')
elif 'jina-ai' not in cfg['mcpServers'] and jina_key:
    cfg['mcpServers']['jina-ai'] = {
        'type': 'http',
        'url': 'https://mcp.jina.ai/v1',
        'headers': {'Authorization': f'Bearer {jina_key}'}
    }
    print('  jina-ai MCP 配置已注入 (远程)')
    changed = True
elif 'jina-ai' in cfg['mcpServers']:
    print('  jina-ai MCP 配置已存在, 跳过')
else:
    print('  jina-ai MCP 跳过 (JINA_API_KEY 未设置)')
# Remove deprecated pipecat MCP if present
if 'pipecat' in cfg['mcpServers']:
    del cfg['mcpServers']['pipecat']
    print('  Removed deprecated pipecat MCP')
# Remove redundant stdio MCPs covered by official plugins (~7.8K tokens saved per cold start)
# These are historical npx installs superseded by github@/playwright@ plugins in settings.json.enabledPlugins
for redundant in ('github', 'playwright'):
    if redundant in cfg['mcpServers']:
        del cfg['mcpServers'][redundant]
        print(f'  Removed redundant {redundant} stdio MCP (use plugin version in settings.json instead)')
# Remove low-utility MCPs (2026-05-22 usage audit: context7 had 2 calls in 30 sessions vs jina-ai 80 calls)
# context7 ROI = 1.4K tokens / 0.4% calls = 689 tok/call (worst in the fleet). Removed.
if 'context7' in cfg['mcpServers']:
    del cfg['mcpServers']['context7']
    print('  Removed low-utility context7 stdio MCP (~1.4K tokens saved)')
with open(path, 'w') as f:
    json.dump(cfg, f, indent=2)
"
    else
        echo "  警告: ~/.claude.json 不存在, 跳过 MCP 配置"
    fi

    # ------------------------------------------------------------------
    # [11/13] OpenClaw 安装 + 配置
    # ------------------------------------------------------------------
    echo "[11/13] 安装 + 配置 OpenClaw..."
    install_npm_bin "openclaw" "openclaw" "OpenClaw"

    local OPENCLAW_BIN=""
    if command -v openclaw &>/dev/null; then
        OPENCLAW_BIN="$(command -v openclaw)"
    elif [[ -x "$HOME/.npm-global/bin/openclaw" ]]; then
        OPENCLAW_BIN="$HOME/.npm-global/bin/openclaw"
    fi

    if [[ -n "$OPENCLAW_BIN" ]]; then
        mkdir -p "$HOME/.openclaw/agents/main/agent"

        if [[ ! -f "$HOME/.openclaw/openclaw.json" ]]; then
            if [[ -f "$SCRIPT_DIR/config/openclaw.json" ]]; then
                # gateway 令牌每台机器一把：外部没给就现生成，绝不用仓库里的固定值。
                # 只在子 shell 里 export，不落 ~/.zshenv；令牌只存在生成的配置文件里。
                (
                    umask 077
                    if [[ -z "${OPENCLAW_GATEWAY_TOKEN:-}" ]]; then
                        OPENCLAW_GATEWAY_TOKEN="$(python3 -c "import secrets;print(secrets.token_hex(24))")"
                    fi
                    export OPENCLAW_GATEWAY_TOKEN
                    envsubst < "$SCRIPT_DIR/config/openclaw.json" > "$HOME/.openclaw/openclaw.json"
                )
                echo "  已生成 ~/.openclaw/openclaw.json（gateway 令牌为本机随机生成）"
            fi
        else
            echo "  ~/.openclaw/openclaw.json 已存在, 跳过"
        fi

        if [[ ! -f "$HOME/.openclaw/agents/main/agent/models.json" ]]; then
            if [[ -f "$SCRIPT_DIR/config/openclaw-models.json" ]]; then
                envsubst < "$SCRIPT_DIR/config/openclaw-models.json" > "$HOME/.openclaw/agents/main/agent/models.json"
                echo "  已生成 ~/.openclaw/agents/main/agent/models.json"
            fi
        else
            echo "  models.json 已存在, 跳过"
        fi

        # 装 anthropic-vertex provider plugin (external, 不在 OpenClaw stock)
        # 这是 ~/.openclaw/openclaw.json 里 "plugins.entries.anthropic-vertex.enabled=true"
        # 必需的实际 npm 包. 缺了 Gateway 启动报 "Unable to resolve bundled plugin
        # public surface anthropic-vertex/api.js" 然后 fallback 全失败.
        if [[ ! -d "$HOME/.openclaw/npm/node_modules/@openclaw/anthropic-vertex-provider" ]]; then
            echo "  装 anthropic-vertex provider plugin..."
            "$OPENCLAW_BIN" plugins install @openclaw/anthropic-vertex-provider 2>&1 | tail -3
        else
            echo "  anthropic-vertex plugin 已装, 跳过"
        fi

        # 提示: Gateway 是 daemon, deploy.sh 不自动起 (按需), 手动跑:
        #   nohup openclaw gateway > /tmp/openclaw-gateway.log 2>&1 &
        if ! ss -tlnp 2>/dev/null | grep -q ":18789 "; then
            echo "  ⚠ OpenClaw Gateway (port 18789) 未起. 切到 openclaw worker 前手动跑:"
            echo "    nohup openclaw gateway > /tmp/openclaw-gateway.log 2>&1 &"
        else
            echo "  Gateway 已 running on :18789"
        fi

        # bugged 双路径: gLinux (有 CLI) 用 skill 直调, 云上机器用 SSE MCP
        local IS_GLINUX=0
        if command -v bugged &>/dev/null; then
            IS_GLINUX=1
        fi

        # OpenClaw 不支持 symlink (symlink-escape 安全机制), 必须 cp -r
        # 同样按 allowlist 过滤; archive 的 skill 主动从 workspace 清掉
        mkdir -p "$HOME/.openclaw/workspace/skills"
        local OC_SKILL_COUNT=0
        if [[ -d "$SCRIPT_DIR/skills" ]]; then
            for skill_dir in "$SCRIPT_DIR/skills"/*/; do
                [[ -d "$skill_dir" ]] || continue
                local skill_name="$(basename "$skill_dir")"
                if ! skill_allowed "$skill_name"; then
                    rm -rf "$HOME/.openclaw/workspace/skills/$skill_name"
                    continue
                fi
                # 跳过 Claude 专属 skill (清理历史残留)
                if [[ "$skill_name" == "skill-creator" ]]; then
                    rm -rf "$HOME/.openclaw/workspace/skills/skill-creator"
                    continue
                fi
                rm -rf "$HOME/.openclaw/workspace/skills/$skill_name"
                cp -r "$skill_dir" "$HOME/.openclaw/workspace/skills/"
                OC_SKILL_COUNT=$((OC_SKILL_COUNT + 1))
            done
        fi
        # 私有 skills (如有)
        if [[ -d "$PRIVATE_SKILLS_DIR" ]]; then
            for skill_dir in "$PRIVATE_SKILLS_DIR"/*/; do
                [[ -d "$skill_dir" ]] || continue
                local skill_name="$(basename "$skill_dir")"
                if ! skill_allowed "$skill_name"; then
                    rm -rf "$HOME/.openclaw/workspace/skills/$skill_name"
                    continue
                fi
                # bugged skill 仅在 gLinux 上保留 (CLI 直调), 云上机器删除
                if [[ "$skill_name" == "bugged" && $IS_GLINUX -eq 0 ]]; then
                    rm -rf "$HOME/.openclaw/workspace/skills/bugged"
                    continue
                fi
                rm -rf "$HOME/.openclaw/workspace/skills/$skill_name"
                cp -r "$skill_dir" "$HOME/.openclaw/workspace/skills/"
                OC_SKILL_COUNT=$((OC_SKILL_COUNT + 1))
            done
        fi
        echo "  已部署 $OC_SKILL_COUNT 个 skills 到 ~/.openclaw/workspace/skills/ (allowlist 过滤)"

        # bugged MCP 仅在云上机器保留, gLinux 上删除以走 CLI 路径
        if [[ $IS_GLINUX -eq 1 ]]; then
            "$OPENCLAW_BIN" mcp unset bugged &>/dev/null && \
                echo "  bugged: gLinux 路径 (skill + CLI), 已删除 SSE MCP" || \
                echo "  bugged: gLinux 路径 (skill + CLI)"
        else
            echo "  bugged: 云上路径 (SSE MCP), 已跳过 skill"
        fi
    else
        echo "[11/13] OpenClaw 未安装, 跳过配置 (install_npm_bin 失败)"
    fi

    # ------------------------------------------------------------------
    # [12/13] Kilo CLI 安装 + 配置
    #
    # Kilo serve is a long-lived HTTP daemon spawned by KiloWorker on first
    # message. KiloWorker._ensure_kilo_config() auto-generates ~/.kilo/{
    # system-prompt.md, memory-guide.md, kilo.jsonc} at runtime, so deploy.sh
    # only needs the CLI + ~/.config/kilo/kilo.json (provider + MCP).
    # ------------------------------------------------------------------
    echo "[12/13] 安装 + 配置 Kilo CLI..."
    install_npm_bin "@kilocode/cli" "kilo" "Kilo CLI"

    local KILO_BIN=""
    if command -v kilo &>/dev/null; then
        KILO_BIN="$(command -v kilo)"
    elif [[ -x "$HOME/.npm-global/bin/kilo" ]]; then
        KILO_BIN="$HOME/.npm-global/bin/kilo"
    fi

    if [[ -n "$KILO_BIN" ]]; then
        mkdir -p "$HOME/.config/kilo"

        if [[ ! -f "$HOME/.config/kilo/kilo.json" ]]; then
            if [[ -f "$SCRIPT_DIR/config/kilo.json" ]]; then
                # envsubst SHELL-FORMAT: 只替换指定 3 个 vars, 否则 envsubst 会把
                # JSON 的 "$schema" 字段当 shell var 替换成空 string -> Kilo 报
                # "Configuration is invalid: Unrecognized key:" (因为 $schema 变成 "")
                # 项目不写死（公开仓库）：环境变量 → .env → Firestore config/global.gcp_project
                _kilo_proj="${ANTHROPIC_VERTEX_PROJECT_ID:-$(PYTHONPATH="$SCRIPT_DIR" python3 -W ignore -m closecrab.utils.gcp_env vertex_project 2>/dev/null)}"
                [[ -n "$_kilo_proj" ]] || echo "  ⚠️ 不知道 Vertex 项目（设 ANTHROPIC_VERTEX_PROJECT_ID），kilo.json 里的 project 会是空的"
                HOME="$HOME" \
                ANTHROPIC_VERTEX_PROJECT_ID="$_kilo_proj" \
                JINA_API_KEY="${JINA_API_KEY:-}" \
                envsubst '${HOME} ${ANTHROPIC_VERTEX_PROJECT_ID} ${JINA_API_KEY}' < "$SCRIPT_DIR/config/kilo.json" > "$HOME/.config/kilo/kilo.json"
                echo "  已生成 ~/.config/kilo/kilo.json (provider=google-vertex-anthropic + jina/wiki MCP)"
            else
                echo "  ⚠ 未找到 config/kilo.json 模板, 跳过"
            fi
        else
            echo "  ~/.config/kilo/kilo.json 已存在, 跳过 (要重写删后 re-deploy)"
        fi

        # ~/.kilo/* 由 KiloWorker._ensure_kilo_config() 启动时自动生成, deploy.sh 不写
        echo "  ~/.kilo/{system-prompt.md, memory-guide.md, kilo.jsonc} 由 KiloWorker 启动时自动生成"
    else
        echo "[12/13] Kilo CLI 未安装, 跳过配置 (install_npm_bin 失败)"
    fi


    # ------------------------------------------------------------------
    # [13/13] DeepSeek Harness (dsh) 安装 + profile
    #
    # DSHWorker 不用 dsh 自带的 web / headless profile —— 前者是浏览器 UI,
    # 后者跑完一个任务就退出, 都撑不起一个常驻会话。scripts/dsh-setup.sh 建
    # 第三个 profile, 在 dsh-base 之上挂 sdk-jsonrpc-server, 一个进程同时拿到
    # 常驻 session、流式事件和 MCP。脚本幂等, 失败不阻断部署。
    # ------------------------------------------------------------------
    echo "[13/13] 安装 + 配置 DeepSeek Harness (dsh)..."
    # dsh 要 Node ^22.19 || >=24。
    # 这里必须跟 run.sh 用同一套解析：run.sh 取 nvm 下**版本号最高**的那个
    # （`sort -V | tail -1`），而裸 `command -v node` 拿到的是 nvm 的 default
    # 别名。gLinux 上 default 指向 v20、实际装着 v22 和 v24 —— 只看 default
    # 会得出「这台机器没法跑 dsh」的错误结论，而 bot 运行时明明有 v24。
    if [[ -d "$HOME/.nvm/versions/node" ]]; then
        DSH_NVM_DIR="$(ls -d "$HOME/.nvm/versions/node"/v* 2>/dev/null | sort -V | tail -1)"
        [[ -n "$DSH_NVM_DIR" ]] && export PATH="$DSH_NVM_DIR/bin:$PATH"
    fi
    if ! command -v node &>/dev/null; then
        echo "  未装 node（含 nvm 也没有），跳过 dsh（worker_type=dsh 在这台机器上不可用）"
    else
        DSH_NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
        DSH_NODE_MINOR="$(node -p 'process.versions.node.split(".")[1]' 2>/dev/null || echo 0)"
        if [[ "$DSH_NODE_MAJOR" -lt 22 || ( "$DSH_NODE_MAJOR" -eq 22 && "$DSH_NODE_MINOR" -lt 19 ) ]]; then
            echo "  node $(node --version) 低于 dsh 要求的 22.19，跳过"
        else
            install_npm_bin "@deepseek-ai/dsh" "dsh" "DeepSeek Harness" || true
        fi
    fi

    local DSH_BIN=""
    if command -v dsh &>/dev/null; then
        DSH_BIN="$(command -v dsh)"
    elif [[ -x "$HOME/.npm-global/bin/dsh" ]]; then
        DSH_BIN="$HOME/.npm-global/bin/dsh"
    fi

    if [[ -n "$DSH_BIN" ]]; then
        if [[ -x "$SCRIPT_DIR/scripts/dsh-setup.sh" ]]; then
            # LITELLM_KEY / JINA_AUTH 有就用, 没有就跳过冒烟测试与 MCP 那一行,
            # 不让缺凭据变成部署失败。
            if DSH_HOME="${DSH_HOME:-$HOME/.closecrab/dsh-home}" \
               "$SCRIPT_DIR/scripts/dsh-setup.sh"; then
                echo "  dsh profile 就绪"
            else
                echo "  ⚠ dsh-setup.sh 失败, dsh worker 不可用 (其他 worker 不受影响)"
            fi
        else
            echo "  ⚠ 未找到 scripts/dsh-setup.sh, 跳过 profile 配置"
        fi
    else
        echo "[13/13] dsh 未安装, 跳过配置 (install_npm_bin 失败)"
    fi
    echo ""
    echo "Claude Code 环境就绪！"
    echo "  Skills: $(ls "$SCRIPT_DIR/skills" 2>/dev/null | wc -l) 个"
    echo "  Scripts: $(ls ~/.claude/scripts/ 2>/dev/null | wc -l) 个"
    echo "  Memory: $(ls "$MEMORY_DIR" 2>/dev/null | wc -l) 个文件"
    echo "  Gemini CLI: $(command -v gemini &>/dev/null && echo '已安装' || echo '未安装')"
    echo "  OpenClaw: $([[ -n "$OPENCLAW_BIN" ]] && echo '已配置' || echo '未安装')"
    echo "  Kilo CLI: $([[ -n "$KILO_BIN" ]] && echo '已配置' || echo '未安装')"
    echo "  dsh: $([[ -n "$DSH_BIN" ]] && echo '已配置' || echo '未安装')"
    echo "  运行 'claude' 开始使用"
}

# ====================================================================
# Bot 安装
# ====================================================================

install_bot() {
    echo "[Bot] 安装 Bot 依赖..."

    # 确保 pip 可用
    if ! command -v pip3 &>/dev/null && ! python3 -m pip --version &>/dev/null; then
        echo "  安装 pip3..."
        sudo apt-get update -qq && sudo apt-get install -y -qq python3-pip 2>/dev/null || true
    fi
    local PIP="pip3"
    command -v pip3 &>/dev/null || PIP="python3 -m pip"

    # Python 依赖：优先用 requirements/base.lock (exact-pinned, supply-chain
    # safe). Fallback 到 unpinned array 兼容老仓库（无 requirements/ 目录的
    # git checkout）。升级流程见 requirements/README.md。
    local BASE_LOCK="$SCRIPT_DIR/requirements/base.lock"
    local VOICE_LOCK="$SCRIPT_DIR/requirements/voice.lock"

    # 装之前先数一遍包数。**空 lockfile 不是「没有依赖」，是 lockfile 坏了** ——
    # `pip install -r <空文件>` 退 0，于是「什么都没装」会伪装成「装完了」。
    # 2026-09-10 到 09-13，requirements/voice.lock 就是空的（只有 header），
    # 三个月里每次 `deploy.sh --voice` 都报「Voice 依赖安装完成 (pinned)」，
    # 实际一个包没装。生成侧已经在 scripts/lock-deps.sh 堵了，这里是消费侧 ——
    # 老 checkout / 半路 git pull 一样能拿到空 lock，所以两边都要判。
    #
    # ⚠️ 数法不能写成 `$(grep -c ... || echo 0)`。零匹配时 grep **既打印 0 又退 1**,
    #    那个 `|| echo 0` 于是再补一个 0, 结果是字符串 "0\n0" ——
    #    `[[ "$n" -eq 0 ]]` 直接报 syntax error。改成赋值失败才兜底。
    lock_pkg_count() {
        local n
        n=$(grep -cE '^[a-zA-Z0-9]' "$1" 2>/dev/null) || n=0
        echo "${n:-0}"
    }

    if [[ -f "$BASE_LOCK" ]]; then
        local base_count
        base_count=$(lock_pkg_count "$BASE_LOCK")
        if [[ "$base_count" -eq 0 ]]; then
            echo "  ERROR: requirements/base.lock 是空的（0 个包）。"
            echo "         这不是「没有依赖」，是 lockfile 坏了 —— 照装会静默"
            echo "         装出一个缺依赖的 bot。先跑 scripts/lock-deps.sh 重新生成。"
            exit 1
        fi
        echo "  使用 lockfile: requirements/base.lock (${base_count} 个 pinned 包)"
        if $PIP install --break-system-packages -q -r "$BASE_LOCK" 2>&1 | tail -3; then
            echo "  Base 依赖安装完成 (${base_count} 个 pinned 包)"
        else
            echo "  警告: base lock 安装失败"
        fi
        if [[ "$INSTALL_VOICE" == "true" && -f "$VOICE_LOCK" ]]; then
            local voice_count
            voice_count=$(lock_pkg_count "$VOICE_LOCK")
            if [[ "$voice_count" -eq 0 ]]; then
                echo "  ERROR: requirements/voice.lock 是空的（0 个包）。"
                echo "         --voice 要装的东西一个都没有。先跑 scripts/lock-deps.sh。"
                exit 1
            fi
            # --no-deps：voice.lock 本来就是完整闭包（lock-deps.sh 逐层走出来的），而且里面
            # **故意**让 livekit（rtc）跟 livekit-agents 的硬钉不一致 —— agents 1.5.16 写死
            # livekit==1.1.8，1.1.8 收字节流有原生内存泄漏（每收 50 MB 涨 50 MB 不回落），
            # 我们锁的是 1.3.0（agents 用到的 rtc 接口实测不受影响，见 requirements/voice.in）。
            # 不加 --no-deps，pip 的解析器会因为这条冲突整份拒装。
            if $PIP install --break-system-packages -q --no-deps -r "$VOICE_LOCK" 2>&1 | tail -3; then
                echo "  Voice 依赖安装完成 (${voice_count} 个 pinned 包)"
            else
                echo "  警告: voice lock 安装失败"
            fi
        fi
    else
        echo "  [WARN] requirements/base.lock 不存在，使用 unpinned 依赖"
        echo "  [WARN] 这是不安全的（无供应链版本保护），请 git pull 拿最新仓库"
        local DEPS=(
            # 核心
            google-cloud-firestore
            google-cloud-speech
            google-genai
            fastapi
            uvicorn
            python-dotenv
            # Discord (py-cord 2.8.0+ 才有 DAVE E2EE; PyNaCl=RTP 传输层加密,
            # davey=原生 DAVE E2EE 实现; 三者缺任一语音连不上/被 4017 拒)
            py-cord
            PyNaCl
            davey
            # 飞书 / Lark
            lark-oapi
            # 钉钉
            dingtalk-stream
            # 中文分词 (S1 召回选词，缺失则降级 bigram)
            jieba
        )
        if [[ "$INSTALL_VOICE" == "true" ]]; then
            DEPS+=(
                livekit-agents
                livekit-plugins-silero
            )
        fi
        if $PIP install --break-system-packages -q "${DEPS[@]}" 2>&1 | tail -3; then
            echo "  Python 依赖安装完成 (${#DEPS[@]} 个 unpinned 包)"
        else
            echo "  警告: 部分依赖安装失败"
        fi
        if [[ "$INSTALL_VOICE" == "true" ]]; then
            # livekit-agents 硬钉的老 rtc 收字节流漏内存，单独升上去（理由见上面 voice.lock 那段）
            $PIP install --break-system-packages -q --no-deps 'livekit>=1.3.0' 2>&1 | tail -3 || true
        fi
    fi

    # .env 配置（只需 Firestore 引导信息，bot 配置在 Firestore 里）
    # 保护已有的 .env：只要文件存在且 FIRESTORE_PROJECT 不是占位符就不覆盖
    if [[ -f "$SCRIPT_DIR/.env" ]] && grep -q '^FIRESTORE_PROJECT=' "$SCRIPT_DIR/.env" \
       && ! grep -q 'YOUR_FIRESTORE_PROJECT' "$SCRIPT_DIR/.env"; then
        echo "  .env 已存在 ($(grep '^FIRESTORE_PROJECT=' "$SCRIPT_DIR/.env"))，跳过"
    else
        # 优先使用环境变量中的值，其次保留已有文件中的值
        local env_project="${FIRESTORE_PROJECT:-}"
        local env_database="${FIRESTORE_DATABASE:-closecrab}"
        if [[ -z "$env_project" && -f "$SCRIPT_DIR/.env" ]]; then
            env_project=$(grep '^FIRESTORE_PROJECT=' "$SCRIPT_DIR/.env" 2>/dev/null | cut -d= -f2)
        fi
        cat > "$SCRIPT_DIR/.env" <<EOF
FIRESTORE_PROJECT=${env_project:-YOUR_FIRESTORE_PROJECT}
FIRESTORE_DATABASE=${env_database}
EOF
        echo "  .env 已生成 (Firestore: ${env_project:-未设置}/${env_database})"
    fi

    # 验证
    echo "[Bot] 验证 imports..."
    cd "$SCRIPT_DIR"
    python3 -c '
from closecrab.core.bot import BotCore
from closecrab.workers.claude_code import ClaudeCodeWorker
from closecrab.utils.stt import STTEngine
print("  核心模块 OK")
# Channel imports (任一可用即可)
ok = []
try:
    from closecrab.channels.discord import DiscordChannel
    ok.append("discord")
except: pass
try:
    from closecrab.channels.feishu import FeishuChannel
    ok.append("feishu")
except: pass
try:
    from closecrab.channels.dingtalk import DingTalkChannel
    ok.append("dingtalk")
except: pass
print(f"  可用 channels: {ok}")
'

    echo ""
    echo "Bot 就绪！"
    echo "  配置: python3 scripts/config-manage.py create <bot_name> --channel <discord|feishu|dingtalk>"
    echo "  启动: python3 -m closecrab --bot <bot_name>"
}

# ====================================================================
# install_voice — 安装 LiveKit voice infra (server + frontend + caddy)
# ====================================================================

install_voice() {
    echo "[Voice] 安装 LiveKit voice infra..."
    # 只校验 --voice-component 这一个。它是**这一层**的信息 (这台机器该扮演
    # 什么角色), 安装脚本无从推断; 其余参数缺不缺由那个脚本判断, 不在这里抄
    # 第二份 —— 抄第二份就会出现「deploy.sh 说缺参数, 直接跑安装脚本却好好的」。
    if [[ -z "$VOICE_COMPONENT" ]]; then
        echo "  ERROR: --voice 必须配合 --voice-component <list>"
        echo "    sfu / frontend / agent / caddy, 逗号分隔"
        echo "  这几样通常不在同一台机器上, 所以没有默认值。例如:"
        echo "    ./deploy.sh --voice --voice-component frontend,agent"
        exit 1
    fi

    local args=(--component "$VOICE_COMPONENT")
    [[ -z "$VOICE_CADDY_MODE"        ]] || args+=(--caddy-mode        "$VOICE_CADDY_MODE")
    [[ -z "$VOICE_FRONTEND_DOMAIN"   ]] || args+=(--frontend-domain   "$VOICE_FRONTEND_DOMAIN")
    [[ -z "$VOICE_SIGNALING_DOMAIN"  ]] || args+=(--signaling-domain  "$VOICE_SIGNALING_DOMAIN")
    [[ -z "$VOICE_ADMIN_EMAIL"       ]] || args+=(--admin-email       "$VOICE_ADMIN_EMAIL")
    [[ -z "$VOICE_PUBLIC_WSS_URL"    ]] || args+=(--public-wss-url    "$VOICE_PUBLIC_WSS_URL")
    [[ -z "$VOICE_ALLOWED_ROOMS"     ]] || args+=(--allowed-rooms     "$VOICE_ALLOWED_ROOMS")
    [[ -z "$VOICE_FRONTEND_UPSTREAM" ]] || args+=(--frontend-upstream "$VOICE_FRONTEND_UPSTREAM")
    [[ -z "$VOICE_SFU_URL"           ]] || args+=(--sfu-url           "$VOICE_SFU_URL")
    # 逃生口里的东西原样追加, 不解析不校验 —— 由安装脚本自己判。
    # `${arr[@]+...}` 那层是给 set -u 用的: 空数组直接展开会报 unbound variable。
    args+=(${VOICE_EXTRA_ARGS[@]+"${VOICE_EXTRA_ARGS[@]}"})

    "$SCRIPT_DIR/scripts/install-livekit.sh" "${args[@]}"
}

# ====================================================================
# 主逻辑
# ====================================================================

case "$MODE" in
    full)
        install_cc
        echo ""
        install_bot
        ;;
    cc-only)
        install_cc
        ;;
    bot)
        install_bot
        ;;
esac

# Voice 是个独立维度, 任何 mode 都可叠加, 但 --cc-only 会跳过 install_bot,
# 这意味着 voice Python deps (livekit-agents 等) 不会装. 提前提示.
if [[ "$INSTALL_VOICE" == "true" ]]; then
    if [[ "$MODE" == "cc-only" ]]; then
        echo ""
        echo "[Voice] WARN: --cc-only 模式只装 CC 环境, 不会装 voice Python 依赖"
        echo "         (livekit-agents / livekit-plugins-silero)."
        echo "         LiveKit infra 会装好, 但 bot 跑 voice 会 ImportError."
        echo "         之后必须再跑 ./deploy.sh --bot --voice 补 Python 依赖."
        echo ""
    fi
    install_voice
fi

# ====================================================================
# install_gbrain_monitor — Phase D 主动行为采样 cron (idempotent)
# ====================================================================
# 装一条 crontab 让 host 每小时跑 monitor，把 4 个 bot 对 GBrain 的调用率
# 写回 brain (analytics/gbrain-usage-{date} page)。新机器装好后自动生效。
# 已存在该 cron 则跳过；当前 brain 不可达则只记 warning 不挂部署。
install_gbrain_monitor() {
    local monitor="$SCRIPT_DIR/scripts/gbrain-usage-monitor.py"
    local creds="$HOME/.gbrain/cc-tw-claude-creds.json"
    local marker="gbrain-usage-monitor.py"

    echo ""
    echo "[GBrain Monitor] 装小时 cron (Phase D 主动行为采样)..."

    if [[ ! -f "$monitor" ]]; then
        echo "  WARN: $monitor 不存在, 跳过"
        return 0
    fi
    if [[ ! -f "$creds" ]]; then
        echo "  WARN: GBrain creds 不存在 ($creds)"
        echo "        Monitor cron 已装但不会写回 brain。要启用 GBrain server, 见 docs/gbrain-integration.md"
    fi

    # idempotent: 已有该行就跳过
    if crontab -l 2>/dev/null | grep -q "$marker"; then
        echo "  已存在该 cron, 跳过"
        return 0
    fi

    (crontab -l 2>/dev/null; \
     echo "17 * * * * /usr/bin/python3 $monitor --days 1 >/tmp/gbrain-monitor.log 2>&1") | crontab -
    echo "  已加 crontab: 每小时 :17 跑 monitor"
}

install_gbrain_monitor

# ====================================================================
# install_timeline — 定时任务 timeline 的开机自启 (idempotent)
# ====================================================================
# 这台机器上的「一条 timeline」由 cron-daemon.py 承载（30s 心跳，驱动
# cron-tool 与 watch-task 两个调度器）。平时它由 launcher.sh 启 bot 时
# 顺带拉起，但**机器重启后没人管** —— 定时任务会静默停摆。
#
# boot-autostart.sh 是幂等的：已经在跑的一律跳过，所以装完可以立刻手动
# 执行一次来验证，不必真去重启一台在服役的机器。
install_timeline() {
    local boot="$SCRIPT_DIR/scripts/boot-autostart.sh"
    local marker="boot-autostart.sh"

    echo ""
    echo "[Timeline] 装定时任务 timeline 的开机自启..."

    if [[ ! -f "$boot" ]]; then
        echo "  WARN: $boot 不存在, 跳过"
        return 0
    fi
    chmod +x "$boot"

    if [[ "$(uname)" == "Darwin" ]]; then
        install_timeline_macos "$boot"
        return $?
    fi

    if crontab -l 2>/dev/null | grep -q "$marker"; then
        echo "  已存在 @reboot 条目, 跳过"
    else
        (crontab -l 2>/dev/null; \
         echo "@reboot $boot >> /tmp/boot-autostart.log 2>&1") | crontab -
        echo "  已加 crontab: @reboot 拉起 bot + cron-daemon + Gateway"
    fi

    # @reboot 只在 cron 服务本身开机自启时才执行 —— 不查这条的话，
    # 上面那行看着装好了，其实永远不会跑。
    if ! systemctl is-enabled cron >/dev/null 2>&1; then
        echo "  WARN: cron 服务未 enabled, @reboot 不会执行。"
        echo "        跑: sudo systemctl enable --now cron"
    fi

    echo "  自检 (幂等, 已在跑的会跳过):"
    "$boot" --check 2>&1 | sed 's/^/    /' | head -5
}

# macOS 走 launchd，不走 crontab @reboot（2026-12-18 Tommy 重启后没起来）：
#   - 那台 Mac 的 crontab 根本是空的，@reboot 从没装上；
#   - 就算装上，仓库在 ~/Documents 下受 TCC 保护，后台起的 bash 读不了脚本，
#     launchd 实测报 `Operation not permitted`（exit 126）。
# 所以：① 用 LaunchAgent（登录时触发，RunAtLoad）；② 仓库在受保护目录就直接拒装并说明。
# AbandonProcessGroup 必须开 —— 否则 boot-autostart 一退出，launchd 会把
# launcher 拉起的 bot 整组收掉。
install_timeline_macos() {
    local boot="$1"
    local label="com.closecrab.boot-autostart"
    local plist="$HOME/Library/LaunchAgents/$label.plist"
    local domain="gui/$(id -u)"
    local real_dir
    real_dir="$(cd "$SCRIPT_DIR" && pwd -P)"

    case "$real_dir" in
        "$HOME/Documents"*|"$HOME/Desktop"*|"$HOME/Downloads"*|"$HOME/Library/Mobile Documents"*)
            echo "  WARN: 仓库在 ${real_dir} —— macOS 隐私保护目录，launchd 起的进程读不了。"
            echo "        把仓库挪出去（如 ~/CloseCrab）再跑 deploy，否则开机自启不会生效。"
            return 0
            ;;
    esac
    boot="$real_dir/scripts/boot-autostart.sh"

    mkdir -p "$(dirname "$plist")"
    cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$label</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/bash</string>
        <string>$boot</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>AbandonProcessGroup</key>
    <true/>
    <key>ProcessType</key>
    <string>Interactive</string>
    <key>LegacyTimers</key>
    <true/>
    <key>EnvironmentVariables</key>
    <dict>
        <key>HOME</key>
        <string>$HOME</string>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>StandardOutPath</key>
    <string>/tmp/boot-autostart.log</string>
    <key>StandardErrorPath</key>
    <string>/tmp/boot-autostart.log</string>
</dict>
</plist>
EOF
    # 重新 bootstrap 让路径变更生效；RunAtLoad 会立刻跑一次，脚本幂等无副作用
    launchctl bootout "$domain/$label" 2>/dev/null || true
    if launchctl bootstrap "$domain" "$plist"; then
        echo "  已装 LaunchAgent: ${plist}（登录时拉起 bot + cron-daemon）"
    else
        echo "  WARN: launchctl bootstrap 失败，手动跑: launchctl bootstrap $domain $plist"
    fi
    echo "  注意: LaunchAgent 在用户登录后才触发；停在登录界面时 bot 不会起。"
}

install_timeline

echo ""
echo "=== 部署完成 ==="