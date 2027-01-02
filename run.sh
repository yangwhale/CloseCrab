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

# CloseCrab 自动重启 wrapper
# exit code 42 = /restart 命令触发的重启
# exit code 130/137/143 = SIGINT/SIGKILL/SIGTERM，不重启
# exit code 1 = 配置错误，不重启
# exit code 75 = 启动时暂时读不到 Firestore 配置（EX_TEMPFAIL，网络没通 / 5xx / 超时），
#                等一会儿重启，计入连续失败；不打 .dirty_restart（bot 根本没跑起来）

# 工作目录设为 HOME，这样 Claude Code 继承 ~/CLAUDE.md 等配置
# PYTHONPATH 指向 CloseCrab 目录，让 python3 -m closecrab 能找到模块
# stdin 一律接 /dev/null（2026-12-08）：常见启动方式是在交互终端里
# `nohup ./run.sh tommy >/dev/null 2>&1 &` —— 只重定向了输出，stdin 还连着终端。
# 整棵进程树都在这个后台作业的进程组里，任何子进程碰终端（TTS 里的 ffmpeg 会
# 对 stdin 做 tcsetattr）都会触发 SIGTTOU，**整组被挂起**，bot 看起来就是「卡死了」，
# 终端里显示 `suspended (tty output)`。
exec </dev/null
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
export PYTHONPATH="$SCRIPT_DIR:$PYTHONPATH"
cd "$HOME"

# 确保 claude binary 在 PATH 中（nohup/cron 等非交互环境不加载 .zshrc）
# nvm 管理的 node 路径需要显式添加（nvm.sh 只在交互 shell 中加载）
NVM_NODE_DIR=""
if [ -d "$HOME/.nvm/versions/node" ]; then
    NVM_NODE_DIR="$(ls -d "$HOME/.nvm/versions/node"/v* 2>/dev/null | sort -V | tail -1)"
fi
# ~/.npm-global/bin: kilo/openclaw 等 npm 全局包. BotCore 进程通过 subprocess_exec
# 启动 worker 时走 shutil.which (查 PATH), 必须加 (即便 deploy.sh 已 symlink 到
# /usr/local/bin 作为兜底, 这里也加上确保两条路径都覆盖)
# /opt/homebrew/bin: macOS (Apple Silicon) 的 brew 前缀。kilo 就装在这里，而
# /snap/bin 是 gLinux 专有 —— 两边各加各的，互不影响（不存在的目录在 PATH 里无害）。
# 从交互 shell 手动起时能靠继承侥幸拿到，但 cron / launchd / nohup 脱离 .zshrc 后
# shutil.which("kilo") 直接找不到，worker 起不来。Intel Mac 走 /usr/local/bin，已在。
export PATH="$HOME/.npm-global/bin:$HOME/.local/bin:$HOME/google-cloud-sdk/bin:/usr/local/bin:/snap/bin:/opt/homebrew/bin:$PATH"

# The nvm entry goes LAST so it wins. Prepending it before the block above put
# ~/.local/bin ahead of it, and on gLinux that directory holds a node symlink
# pointing at nvm's v20 — so the careful "pick the newest nvm version" above was
# silently overridden and every node tool ran on v20. dsh needs >=22.19 and died
# with `Promise.withResolvers is not a function`, which reads like a dsh bug
# rather than a PATH ordering one. cc-tw has no such symlink, so it never showed.
[ -n "$NVM_NODE_DIR" ] && export PATH="$NVM_NODE_DIR/bin:$PATH"

# 第一个参数作为 bot name（必需）
BOT_NAME="$1"
if [ -z "$BOT_NAME" ]; then
    echo "Usage: ./run.sh <bot_name> [extra_args...]"
    echo "Example: ./run.sh jarvis"
    exit 1
fi
shift
export BOT_NAME

# Bot secrets 全部从 Firestore 读取，不再需要 .env
# 机器级环境变量（CC_PAGES_*等）由 ~/.claude/settings.json 或 ~/.zshrc 管理
# bash 不加载 .zshenv，需要显式 source（内容全是 export，bash 兼容）
[ -f "$HOME/.zshenv" ] && source "$HOME/.zshenv"

# 本地一键版（scripts/local-stack.sh）：CLOSECRAB_LOCAL_ENV_FILE 指向那套的环境文件，
# **每次 source .zshenv 之后都再 source 它一遍** —— .zshenv 里常有真实的 FIRESTORE_PROJECT，
# 不盖回来 bot 就会拿着线上 project 启动（closecrab/constants.py 的本地模式检查会拒绝，但别靠它）。
_source_local_env() {
    if [ -n "${CLOSECRAB_LOCAL_ENV_FILE:-}" ]; then
        if [ -f "$CLOSECRAB_LOCAL_ENV_FILE" ]; then
            set -a
            # shellcheck disable=SC1090
            . "$CLOSECRAB_LOCAL_ENV_FILE"
            set +a
        else
            echo "[$(date)] FATAL: CLOSECRAB_LOCAL_ENV_FILE=$CLOSECRAB_LOCAL_ENV_FILE 不存在"
            exit 1
        fi
    fi
}
_source_local_env

# Discord 语音 TTS 后端: 强制 Gemini 3.1 Flash TTS (走 Vertex AI, 因 GOOGLE_CLOUD_PROJECT
# 已设)。显式 export 覆盖启动 shell 可能继承的旧值 (如手动 export 的 qwen3)。
# ⛔ 2026-09-21 19:40 HKT 临时切到自建千问。原因：Gemini TTS 实测挂了 ——
#   同一句「测试。」三个字，响应 23s / 81s / >120s（还超时杀过一次），
#   而 sidecar 日志里已经出现「播放已断档 316.9s」。
#   ⭐ 顺带查到一条更硬的：我们调的 `gemini-3.1-flash-tts-preview`
#     **已经不在 Vertex 的模型列表里了**（那边现在只有 2.5-flash-tts /
#     2.5-pro-tts / live-2.5-flash-native-audio，3.x 一个 TTS 都没有）。
#     preview 模型被撤掉是常事，而它**不报 404、只是挂着**，看起来像「慢」。
#   ⭐ 自建千问同一句实测 **1.76s**（内网自建服务，九个嗓音齐）。
#   ⚠️ 这是**临时**改动。回 gemini 之前先做两件事：
#     ① 把模型名换成还在列表里的 `gemini-2.5-flash-tts`
#     ② 给 Vertex 那一层加客户端超时 —— 现在它**没有死期**，
#        所以后面 curl / Edge 两层降级永远轮不到（实测：不给超时 >120s 不返回，
#        手动加 25s 超时反而 23.4s 就回来了）。
# ✅ 2026-12-09：千问那台机器早已失效（驱动坏、服务没起），已整台删除。
#   默认改回 gemini（走 Vertex；GOOGLE_CLOUD_PROJECT 没设时 main.py 用 config/global.gcp_project 兜底）。
#   运行时还能用 ~/.closecrab/tts-backend 覆盖。
export DISCORD_TTS_BACKEND="gemini"

# Discord 语音音色**不在这里设** —— 它是每 bot 一份的配置，跟 token / 频道号
# 一样存在 Firestore `bots/{name}.channels.discord.tts_voice`，由 sidecar 启动时
# 读取并无条件覆盖 env。放 shell 里做过一次，结果环境变量被继承，五个 bot 全用了
# 同一个声音且毫无报错（见 commit 21ccc1b）。

# Kilo 7.x serve 强制 HTTP Basic Auth（password from $KILO_SERVER_PASSWORD）。
# Bot 的 kilo serve 是子进程，靠继承此 env var 启动；KiloWorker 用同一个值发请求。
# 如果已经从 .zshenv 继承（VSCode 扩展会自动设），优先用继承的；否则生成一个稳定的。
if [ -z "${KILO_SERVER_PASSWORD:-}" ]; then
    KILO_PW_FILE="$HOME/.closecrab-kilo-pw"
    if [ ! -f "$KILO_PW_FILE" ]; then
        head -c 32 /dev/urandom | xxd -p -c 32 > "$KILO_PW_FILE"
        chmod 600 "$KILO_PW_FILE"
    fi
    export KILO_SERVER_PASSWORD="$(cat "$KILO_PW_FILE")"
fi

# dsh worker 的凭据。两个名字都是 dsh 的 cordis profile 里写死的, 缺了不报错,
# 只在第一次调模型时失败。LITELLM_KEY 由 deploy.sh 从 Firestore config/secrets
# 拉进 .zshenv (上面已 source)。JINA_AUTH 不单独存 —— 它就是 JINA_API_KEY 加个
# Bearer 前缀, 存两份迟早对不上。
if [ -n "${JINA_API_KEY:-}" ] && [ -z "${JINA_AUTH:-}" ]; then
    export JINA_AUTH="Bearer $JINA_API_KEY"
fi
if [ -z "${LITELLM_KEY:-}" ]; then
    echo "[$(date)] WARN: LITELLM_KEY 未设 —— worker_type=dsh 的 bot 调不到模型。" \
         "跑 ./deploy.sh 从 Firestore 拉, 或手动 export。"
fi

# 数字人（closecrab-avatar 控制面）的地址与凭据。
#
# **文件不存在 = 这台机器不接数字人**，这是正常配置不是故障 —— 控制面只在
# 一台机器上跑，其余 bot 照常只出声。所以这里不 WARN。
#
# ⚠️ 2026-09-18 踩过：给语音助手和前端都配了这三个变量, **唯独漏了 bot 自己**,
#    而数字人的归属那天刚挪到 bot 这一路。现象极具误导性 —— app 上显示
#    「数字人这会儿用不了（服务没响应，或者并发满了）」, 看着像 GPU 那头出事,
#    实际是这个进程连网关地址都没有, 探活当然失败。
#    **判据：`tr '\0' '\n' < /proc/<pid>/environ | grep LIVEAVATAR`**,
#    别看配置文件写没写 —— 要看进程手里到底有没有。
LIVEAVATAR_ENV_FILE="$HOME/.closecrab-liveavatar"
if [ -f "$LIVEAVATAR_ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$LIVEAVATAR_ENV_FILE"
    set +a
    echo "[$(date)] 数字人网关已配置: ${LIVEAVATAR_GATEWAY_URL:-?}"
fi

# ── gcsfuse 挂载检测 ─────────────────────────────────────────
# gLinux 没有 fstab 权限，重启后 gcsfuse 挂载会丢失
# 在 Bot 启动前自动检测并恢复，确保 CC Pages 和 shared memory 可用
GCS_MOUNT="${CC_PAGES_GCS_MOUNT:-$HOME/gcs-mount}"
GCS_BUCKET_NAME="${CC_PAGES_GCS_BUCKET_NAME:-}"
if command -v gcsfuse &>/dev/null && [ -n "$GCS_BUCKET_NAME" ] && ! mountpoint -q "$GCS_MOUNT" 2>/dev/null; then
    if [ -d "$GCS_MOUNT" ]; then
        echo "[$(date)] gcsfuse not mounted, remounting $GCS_BUCKET_NAME → $GCS_MOUNT ..."
        gcsfuse --implicit-dirs "$GCS_BUCKET_NAME" "$GCS_MOUNT" 2>/dev/null && \
            echo "[$(date)] gcsfuse mounted." || \
            echo "[$(date)] gcsfuse mount failed (sync will fallback to gsutil)."
    fi
fi

# ── cron-daemon 单例 ─────────────────────────────────────────
# 定时任务的 timeline 挂在它上面。**在这里起**，不在 boot-autostart / launcher
# 里起 —— 那两处各有一份自己的环境，daemon 拿到的 PATH 就跟 bot 不一样
# (2026-08-09 探针因此找不到 gcloud，而同机 bot 好好的)。放在 run.sh 里，
# daemon 与 bot 同源同环境；机器上没 bot 时也就不会有 daemon。
# 放在重启循环里每轮都查一次：daemon 中途死了，bot 下次重启会把它带回来。
_SD_RUN_PREFIX=()
_SD_UNSET_ARGS=()
_SD_UNIT=""

# Linux 下探测 user systemd 是否可安全创建 transient scope。
# 1. 不依赖 `systemctl --user is-system-running`：degraded 时退出码为 1，
#    但 `systemd-run --user --scope` 仍可正常工作。
# 2. 仅当 user 启用 linger 或当前进程已在 user@UID.service 内时才切入 scope：
#    否则在未开 linger 的机器上，最后一个 SSH 会话退出时 systemd 会停掉 user@UID.service
#    并连带杀掉里面的 bot，回退 setsid 可避免引入该风险。
# 3. 兼容非交互 SSH / cron / service 内未设 XDG_RUNTIME_DIR / DBUS_SESSION_BUS_ADDRESS 的情况；
#    仅对本次补齐的变量记录 _SD_UNSET_ARGS，在 `--` 后用 `env -u` 去掉，避免改变子进程环境。
# 4. 优先加 `-p OOMPolicy=continue`（scope 默认 stop，子进程 OOM 会带走整个监管进程）；
#    若旧版 systemd 不支持该属性，则去掉它再探测一次。
_can_use_user_systemd() {
    _SD_RUN_PREFIX=()
    _SD_UNSET_ARGS=()
    if [[ "$(uname -s)" != "Linux" ]]; then
        return 1
    fi
    command -v systemd-run >/dev/null 2>&1 || return 1

    local uid rt xdg dbus cg_file linger=""
    uid="$(id -u 2>/dev/null || true)"
    [[ -n "$uid" ]] || return 1

    cg_file="${CLOSECRAB_SELF_CGROUP_FILE:-/proc/self/cgroup}"
    local in_user_service=0
    if [[ -r "$cg_file" ]] && grep -qF "user@${uid}.service" "$cg_file" 2>/dev/null; then
        in_user_service=1
    fi
    if (( in_user_service == 0 )); then
        if command -v loginctl >/dev/null 2>&1; then
            if command -v timeout >/dev/null 2>&1; then
                linger="$(timeout 5 loginctl show-user "$uid" -p Linger --value 2>/dev/null < /dev/null || true)"
            else
                linger="$(loginctl show-user "$uid" -p Linger --value 2>/dev/null < /dev/null || true)"
            fi
        fi
        if [[ "$linger" != "yes" ]]; then
            return 1
        fi
    fi

    rt="/run/user/${uid}"
    xdg="${XDG_RUNTIME_DIR:-}"
    if [[ -z "$xdg" && -d "$rt" ]]; then
        xdg="$rt"
    fi
    dbus="${DBUS_SESSION_BUS_ADDRESS:-}"
    if [[ -z "$dbus" && -n "$xdg" && -S "$xdg/bus" ]]; then
        dbus="unix:path=$xdg/bus"
    fi

    local prefix=()
    if [[ -n "$xdg" && "$xdg" != "${XDG_RUNTIME_DIR:-}" ]]; then
        prefix+=(env "XDG_RUNTIME_DIR=$xdg")
        _SD_UNSET_ARGS+=(-u XDG_RUNTIME_DIR)
    fi
    if [[ -n "$dbus" && "$dbus" != "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
        if [[ ${#prefix[@]} -eq 0 ]]; then
            prefix+=(env)
        fi
        prefix+=("DBUS_SESSION_BUS_ADDRESS=$dbus")
        _SD_UNSET_ARGS+=(-u DBUS_SESSION_BUS_ADDRESS)
    fi
    prefix+=(systemd-run --user --scope --quiet --collect)

    local probe_with_oom=("${prefix[@]}" -p OOMPolicy=continue -- true)
    local probe_plain=("${prefix[@]}" -- true)
    if command -v timeout >/dev/null 2>&1; then
        if timeout 5 "${probe_with_oom[@]}" >/dev/null 2>&1 < /dev/null; then
            _SD_RUN_PREFIX=("${prefix[@]}" -p OOMPolicy=continue)
            return 0
        fi
        if timeout 5 "${probe_plain[@]}" >/dev/null 2>&1 < /dev/null; then
            _SD_RUN_PREFIX=("${prefix[@]}")
            return 0
        fi
    else
        if "${probe_with_oom[@]}" >/dev/null 2>&1 < /dev/null; then
            _SD_RUN_PREFIX=("${prefix[@]}" -p OOMPolicy=continue)
            return 0
        fi
        if "${probe_plain[@]}" >/dev/null 2>&1 < /dev/null; then
            _SD_RUN_PREFIX=("${prefix[@]}")
            return 0
        fi
    fi

    _SD_UNSET_ARGS=()
    return 1
}

_CLOSECRAB_CRON_SCOPE_SEQ=0

_ensure_cron_daemon() {
    local pid_file="${CLOSECRAB_CRON_PID_FILE:-/tmp/closecrab-cron-daemon.pid}"
    local script="$SCRIPT_DIR/scripts/cron-daemon.py"
    [ -f "$script" ] || return 0
    if [ -f "$pid_file" ] && kill -0 "$(cat "$pid_file" 2>/dev/null)" 2>/dev/null; then
        return 0
    fi
    rm -f "$pid_file"
    echo "[$(date)] cron-daemon 不在，拉起 (随 $BOT_NAME 同环境)"
    # cron-daemon.py 前台常驻且是整机单例：在 Linux + user systemd 可用时放进独立
    # transient scope（--scope 保留当前进程全部环境），避免随拉起它的父 service
    # 或单个 bot scope（KillMode=control-group）一起被 SIGTERM 连坐杀掉。
    # macOS 或无 user systemd 时回退 setsid / nohup。
    set +m 2>/dev/null || true
    if _can_use_user_systemd; then
        _CLOSECRAB_CRON_SCOPE_SEQ=$((_CLOSECRAB_CRON_SCOPE_SEQ + 1))
        _SD_UNIT="closecrab-cron-daemon-$(date +%s)-$$"
        if (( _CLOSECRAB_CRON_SCOPE_SEQ > 1 )); then
            _SD_UNIT="${_SD_UNIT}-${_CLOSECRAB_CRON_SCOPE_SEQ}"
        fi
        local target_cmd=(python3 "$script" start)
        if (( ${#_SD_UNSET_ARGS[@]} > 0 )); then
            target_cmd=(env "${_SD_UNSET_ARGS[@]}" "${target_cmd[@]}")
        fi
        if command -v setsid >/dev/null 2>&1; then
            setsid nohup "${_SD_RUN_PREFIX[@]}" --unit="$_SD_UNIT" -- \
                "${target_cmd[@]}" </dev/null >/dev/null 2>&1 &
        else
            nohup "${_SD_RUN_PREFIX[@]}" --unit="$_SD_UNIT" -- \
                "${target_cmd[@]}" </dev/null >/dev/null 2>&1 &
        fi
    elif command -v setsid >/dev/null 2>&1; then
        setsid python3 "$script" start </dev/null >/dev/null 2>&1 &
    else
        nohup python3 "$script" start </dev/null >/dev/null 2>&1 &
    fi
}

# ── Bot 重启循环 ──────────────────────────────────────────────

FAIL_COUNT=0

while true; do
    # 每轮都重读 .zshenv：secrets 轮换（如 GEMINI_API_KEY）后，exit-42 只重启
    # python 子进程，run.sh 自己的 env 不会更新，子进程继承的还是轮换前的旧值。
    [ -f "$HOME/.zshenv" ] && source "$HOME/.zshenv"
    _source_local_env
    _ensure_cron_daemon
    python3 -m closecrab --bot "$BOT_NAME" "$@"
    EXIT_CODE=$?

    case $EXIT_CODE in
        42)
            echo "[$(date)] Restart requested (/restart), restarting..."
            FAIL_COUNT=0
            sleep 2
            ;;
        0)
            echo "[$(date)] Bot exited abnormally (exit 0), marking dirty restart..."
            touch "$HOME/.claude/closecrab/$BOT_NAME/.dirty_restart"
            FAIL_COUNT=$((FAIL_COUNT + 1))
            sleep 5
            ;;
        130|137|143)
            echo "[$(date)] Bot stopped by signal (exit $EXIT_CODE), not restarting."
            break
            ;;
        1)
            echo "[$(date)] Bot config error (exit 1), not restarting."
            break
            ;;
        75)
            # main.py 进程内已经退避重试过约 1 分钟；这里再等 30 秒重来。
            # 计入 FAIL_COUNT，下面「>10 次停止」照样兜底（真配错了权限之类也不会无限转）。
            # 不 touch .dirty_restart：bot 没跑起来，没有「被打断的上下文」可言。
            echo "[$(date)] Bot config temporarily unreadable (exit 75), retrying in 30s..."
            FAIL_COUNT=$((FAIL_COUNT + 1))
            sleep 30
            ;;
        *)
            echo "[$(date)] Bot crashed (exit $EXIT_CODE), marking dirty restart..."
            touch "$HOME/.claude/closecrab/$BOT_NAME/.dirty_restart"
            FAIL_COUNT=$((FAIL_COUNT + 1))
            sleep 5
            ;;
    esac

    if [ $FAIL_COUNT -ge 10 ]; then
        echo "[$(date)] Too many failures ($FAIL_COUNT), stopping."
        break
    fi
done