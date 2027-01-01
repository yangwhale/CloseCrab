#!/usr/bin/env bash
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

# CloseCrab Multi-Bot Launcher
#
# Pure local operations. Bot 启动后自注册 Firestore registry，
# 停止后自动标 offline。不做远程 SSH，远程操作直接 ssh host launcher.sh。
#
# Usage:
#   ./launcher.sh start tommy         # 启动 bot
#   ./launcher.sh stop tommy          # 停止 bot
#   ./launcher.sh restart tommy       # 重启 bot
#   ./launcher.sh start all           # 启动本机 registry 中所有 bot
#   ./launcher.sh stop all            # 停止本机所有 bot 进程
#   ./launcher.sh status              # 查看所有 bot 状态 (Firestore)
#   ./launcher.sh logs tommy          # 查看 bot 日志
#   ./launcher.sh _local_start tommy  # (internal) 供远程 SSH 调用

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
STATE_BASE="$HOME/.claude/closecrab"
QUERY="$SCRIPT_DIR/firestore-query.py"

# 颜色
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

# ── Firestore helpers ──

_bot_exists() {
    python3 "$QUERY" bot-exists "$1"
}

_set_registry_offline() {
    python3 "$QUERY" registry-set "$1" status offline 2>/dev/null || true
}

# ── 进程管理 ──

_pidfile() {
    echo "$STATE_BASE/$1/bot.pid"
}

_is_running() {
    local bot_name="$1"
    local pidfile="$(_pidfile "$bot_name")"
    if [[ -f "$pidfile" ]]; then
        local pid=$(cat "$pidfile" 2>/dev/null)
        # kill -0 只说明这个 PID 有进程，不说明是这个 bot：重启后旧 PID 常被
        # 开机进程复用（2026-12-11 gLinux 实例：hulk 被判「已在跑」而没起来）。
        # 所以还要核对命令行里有 bot 名。
        # 用 ps 而不是 /proc/$pid/cmdline —— macOS 没有 /proc，这一支在 Mac 上永远判「没在跑」。
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null \
           && ps -o command= -p "$pid" 2>/dev/null | grep -qE "(run\.sh|--bot) $bot_name( |$)"; then
            return 0
        fi
    fi

    # 兜底：pidfile 会过期 —— bot 用 run.sh 直接起的时候根本不写 pidfile，
    # 机器重启后旧 PID 还可能被别的进程复用。只认 pidfile 会把活着的 bot
    # 判成「没在跑」，@reboot 一执行就起出第二个实例，同一条消息处理两遍。
    local live
    # 不能用 `pgrep -x -f "python3 -m closecrab ..."` 精确匹配：macOS 上 python3 是 framework
    # 的 shim，进程命令行变成 …/Python.app/Contents/MacOS/Python -m closecrab …，
    # 一条都对不上。两支都落空的结果是运行中的 bot 被判「没在跑」、再起一个，
    # 两个 run.sh 靠 instance-lock 互相 SIGTERM 乒乓（2026-12-18 Mac 实际发生）。
    live=$(pgrep -f -- "-m closecrab --bot $bot_name( |$)" 2>/dev/null | head -1)
    [[ -n "$live" ]] || return 1

    # 顺手把 pidfile 修回来，记的是**监管进程**（run.sh / 重启循环）而不是
    # python 本身 —— 只杀 python 的话监管进程 5 秒后又会把它拉起来。
    local sup
    sup=$(ps -o ppid= -p "$live" 2>/dev/null | tr -d ' ')
    [[ -n "$sup" && "$sup" != "1" ]] || sup="$live"
    echo "$sup" > "$pidfile" 2>/dev/null || true
    return 0
}

# stop 发 SIGTERM 后等整组退出的秒数，超时才 kill -9
STOP_GRACE_S=15

# pid 是进程组长（_local_start 用 setsid 起），组里还有任何进程就算活着
_group_alive() {
    kill -0 -- -"$1" 2>/dev/null || kill -0 "$1" 2>/dev/null
}

_local_stop() {
    local bot_name="$1"

    # 防自杀：BOT_NAME 环境变量由 closecrab 主进程设置（main.py:275）
    # 如果当前 shell 继承了这个变量且等于要 stop 的 bot，说明 bot 在 stop 自己
    if [[ "${BOT_NAME:-}" == "$bot_name" ]]; then
        echo -e "${RED}REFUSED: bot '$bot_name' cannot stop itself${NC}"
        return 1
    fi

    local pidfile="$(_pidfile "$bot_name")"

    if _is_running "$bot_name"; then
        local pid=$(cat "$pidfile")
        echo -e "${CYAN}Stopping bot '$bot_name' (PID: $pid)...${NC}"
        # 发 SIGTERM，不发 SIGINT：run.sh 是从非交互 shell 以后台任务起的（见 _local_start），
        # 进来时 SIGINT 就是 SIG_IGN（nohup 再加上 SIGHUP），bash 和 python 都恢复不了，
        # SIGINT 等于没发，以前每次都是 5 秒后 kill -9，main.py 的优雅关闭从来不跑。
        # SIGTERM 没被忽略：run.sh 没 trap，当场退出（不会再进重启循环）；python 由 main.py 的
        # SIGTERM 处理器 sys.exit(143) → core.shutdown() 停 worker。143 在退出码约定里也是「不重启」。
        kill -TERM -- -"$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || true
        # 等的是整组，不只是 run.sh：run.sh 收到 TERM 立刻就没了，python 的优雅关闭还在跑
        # （worker.stop() 最长 5+3 秒），这时 kill -9 就又把它掐了。
        for i in $(seq 1 "$STOP_GRACE_S"); do
            _group_alive "$pid" || break
            sleep 1
        done
        if _group_alive "$pid"; then
            echo -e "${YELLOW}Force killing...${NC}"
            kill -9 -- -"$pid" 2>/dev/null || kill -9 "$pid" 2>/dev/null || true
            sleep 1
        fi
        rm -f "$pidfile"
    else
        rm -f "$pidfile"
        echo -e "${YELLOW}No PID file for '$bot_name', searching by pattern...${NC}"
    fi

    # 兜底：pgrep 找残留（排除自身进程链，防止 bot 执行 stop 时自杀）
    local my_pids="$$"
    local p_walk=$$
    while [[ "$p_walk" -gt 1 ]]; do
        p_walk=$(ps -o ppid= -p "$p_walk" 2>/dev/null | tr -d ' ') || break
        [[ -z "$p_walk" || "$p_walk" == "1" ]] && break
        my_pids="$my_pids|$p_walk"
    done

    local pids
    pids=$(pgrep -f "[c]losecrab --bot.*$bot_name" 2>/dev/null || true)
    for p in $pids; do
        if echo "$p" | grep -qE "^($my_pids)$"; then
            echo -e "${YELLOW}Skipping ancestor PID $p (self)${NC}"
            continue
        fi
        kill -9 "$p" 2>/dev/null || true
    done
    sleep 1

    # 最终确认（同样排除自身）
    local remaining
    remaining=$(pgrep -f "[c]losecrab --bot.*$bot_name" 2>/dev/null || true)
    local real_remaining=false
    for p in $remaining; do
        if ! echo "$p" | grep -qE "^($my_pids)$"; then
            real_remaining=true
            break
        fi
    done
    if [[ "$real_remaining" == "true" ]]; then
        echo -e "${RED}WARNING: Bot '$bot_name' still has residual processes${NC}"
        pgrep -af "[c]losecrab --bot.*$bot_name"
        return 1
    fi

    # 更新 registry status → offline
    _set_registry_offline "$bot_name"

    echo -e "${GREEN}Bot '$bot_name' stopped${NC}"
}

# cron-daemon 的单例检查已挪进 run.sh —— 它必须跟 bot 拿到同一份环境。
# launcher / boot-autostart 各自的环境跟 run.sh 不同，在这里起会让 daemon
# 的 PATH 跟 bot 分叉（2026-08-09 探针找不到 gcloud 就是这么来的）。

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

_CLOSECRAB_SCOPE_SEQ=0

# 生成独立的 transient scope unit 名：贴近 closecrab-<name>-<epoch>，
# 附加当前 PID（以及同进程同秒多次调用时的自增序号）避免同秒冲突。
_next_scope_unit() {
    local prefix="$1"
    local safe="${prefix//[^A-Za-z0-9_.:@-]/-}"
    _CLOSECRAB_SCOPE_SEQ=$((_CLOSECRAB_SCOPE_SEQ + 1))
    _SD_UNIT="${safe}-$(date +%s)-$$"
    if (( _CLOSECRAB_SCOPE_SEQ > 1 )); then
        _SD_UNIT="${_SD_UNIT}-${_CLOSECRAB_SCOPE_SEQ}"
    fi
}

_local_start() {
    local bot_name="$1"

    if _is_running "$bot_name"; then
        local pid=$(cat "$(_pidfile "$bot_name")")
        echo -e "${YELLOW}Bot '$bot_name' is already running (PID: $pid)${NC}"
        return 0
    fi

    local state_dir="$STATE_BASE/$bot_name"
    mkdir -p "$state_dir"

    echo -e "${CYAN}Starting bot '$bot_name'...${NC}"

    # 直接交给 run.sh，不要自己再抄一份重启循环。
    # 以前这里内联了一份 run.sh 的循环副本，但**漏掉了 run.sh 开头那整段环境
    # 设置** —— .zshenv、nvm/npm-global 的 PATH、KILO_SERVER_PASSWORD、TTS 后端。
    # 于是 kilo worker 的 bot（hulk / tommy）从 launcher 起来就连不上自己的
    # kilo serve。两份循环还会各自漂移（run.sh 处理 exit 0 和 143，副本不处理）。
    cd "$PROJECT_DIR"
    # 关掉 job control，保证后台子进程不是进程组长，setsid 原地 exec 不 fork（$! == run.sh PID）。
    set +m 2>/dev/null || true
    # Linux + user systemd 可用时用独立 transient scope 脱离父 service 的 cgroup
    # （防止 KillMode=control-group 的父服务如 jetski-hub.service 重启时连坐 SIGTERM）。
    # setsid + nohup + systemd-run --scope 均原地 exec：保留 $! 作为 run.sh 监管 PID，
    # 且 pgid == sid == $!，确保 _local_stop 的 `kill -TERM -- -$pid` 仍命中整组。
    # macOS 或无 user systemd 时保持原有 setsid / perl -MPOSIX 回退。
    if _can_use_user_systemd; then
        _next_scope_unit "closecrab-${bot_name}"
        local target_cmd=(./run.sh "$bot_name")
        if (( ${#_SD_UNSET_ARGS[@]} > 0 )); then
            target_cmd=(env "${_SD_UNSET_ARGS[@]}" "${target_cmd[@]}")
        fi
        if command -v setsid >/dev/null 2>&1; then
            setsid nohup "${_SD_RUN_PREFIX[@]}" --unit="$_SD_UNIT" -- \
                "${target_cmd[@]}" >> "$state_dir/nohup.out" 2>&1 < /dev/null &
        else
            perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or die "exec: $!"' \
                nohup "${_SD_RUN_PREFIX[@]}" --unit="$_SD_UNIT" -- \
                "${target_cmd[@]}" >> "$state_dir/nohup.out" 2>&1 < /dev/null &
        fi
    elif command -v setsid >/dev/null 2>&1; then
        setsid nohup ./run.sh "$bot_name" >> "$state_dir/nohup.out" 2>&1 < /dev/null &
    else
        perl -MPOSIX -e 'POSIX::setsid(); exec @ARGV or die "exec: $!"' \
            nohup ./run.sh "$bot_name" >> "$state_dir/nohup.out" 2>&1 < /dev/null &
    fi
    local pid=$!
    echo "$pid" > "$state_dir/bot.pid"

    sleep 2
    if kill -0 "$pid" 2>/dev/null; then
        echo -e "${GREEN}Bot '$bot_name' started (PID: $pid)${NC}"
        echo -e "  Log: $state_dir/bot.log"
    else
        echo -e "${RED}Bot '$bot_name' failed to start. Check log:${NC}"
        echo -e "  tail -20 $state_dir/nohup.out"
        exit 1
    fi
}

# ── 命令 ──

cmd_start() {
    local bot_name="$1"

    if ! _bot_exists "$bot_name"; then
        echo -e "${RED}Error: bot '$bot_name' not found in Firestore${NC}"
        exit 1
    fi

    _local_start "$bot_name"
}

cmd_stop() {
    local bot_name="$1"
    _local_stop "$bot_name"
}

cmd_restart() {
    local bot_name="$1"
    cmd_stop "$bot_name"
    sleep 1
    cmd_start "$bot_name"
}

cmd_status() {
    echo -e "${CYAN}CloseCrab Bot Status${NC}"
    echo -e "${CYAN}====================${NC}"
    echo ""
    echo -e "  Host: ${CYAN}$(hostname -f)${NC}"
    echo ""
    python3 "$QUERY" status
    echo ""

    # 本机进程
    echo -e "${CYAN}Local processes:${NC}"
    local found=false
    for dir in "$STATE_BASE"/*/; do
        [[ -d "$dir" ]] || continue
        local name=$(basename "$dir")
        local pidfile="$dir/bot.pid"
        if [[ -f "$pidfile" ]] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
            echo -e "  ${GREEN}*${NC} $name (PID: $(cat "$pidfile"))"
            found=true
        fi
    done
    if [[ "$found" == "false" ]]; then
        echo "  (none)"
    fi
    echo ""
}

cmd_logs() {
    local bot_name="$1"
    local log_file="$STATE_BASE/$bot_name/bot.log"
    if [[ -f "$log_file" ]]; then
        tail -50 "$log_file"
    else
        echo "No log file found: $log_file"
    fi
}

# ── Main ──

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 {start|stop|restart|status|logs} [bot_name|all]"
    exit 1
fi

ACTION="$1"
ARG_BOT="${2:-}"

case "$ACTION" in
    status)
        cmd_status
        ;;
    start|stop|restart)
        if [[ -z "$ARG_BOT" ]]; then
            echo "Usage: $0 $ACTION <bot_name|all>"
            exit 1
        fi
        if [[ "$ARG_BOT" == "all" ]]; then
            if [[ "$ACTION" == "stop" ]]; then
                # stop all: 停本机所有有 pidfile 的 bot
                for dir in "$STATE_BASE"/*/; do
                    [[ -d "$dir" ]] || continue
                    # 顶层不在函数里，不能用 local（以前写了 local：bash 报错、name 为空，stop all 什么都不停）
                    name=$(basename "$dir")
                    if _is_running "$name"; then
                        _local_stop "$name" || true
                    fi
                done
            else
                # start/restart all: 查 registry 中 hostname 在本机的 bot
                my_hostname="$(hostname -f)"
                my_short="$(hostname -s)"
                while IFS= read -r bot; do
                    bot_host=$(python3 "$QUERY" registry "$bot" hostname 2>/dev/null || true)
                    if [[ "$bot_host" == "$my_hostname" || "$bot_host" == "$my_short"* ]]; then
                        if [[ "$ACTION" == "start" ]]; then
                            _local_start "$bot" || true
                        else
                            _local_stop "$bot" || true
                            sleep 1
                            _local_start "$bot" || true
                        fi
                    fi
                done < <(python3 "$QUERY" all-bots)
            fi
        else
            cmd_"$ACTION" "$ARG_BOT"
        fi
        ;;
    logs)
        if [[ -z "$ARG_BOT" ]]; then
            echo "Usage: $0 logs <bot_name>"
            exit 1
        fi
        cmd_logs "$ARG_BOT"
        ;;
    _local_start)
        # 供远程 SSH 调用
        if [[ -z "$ARG_BOT" ]]; then echo "Usage: $0 _local_start <bot_name>"; exit 1; fi
        _local_start "$ARG_BOT"
        ;;
    _local_stop)
        if [[ -z "$ARG_BOT" ]]; then echo "Usage: $0 _local_stop <bot_name>"; exit 1; fi
        _local_stop "$ARG_BOT"
        ;;
    *)
        echo "Unknown action: $ACTION"
        echo "Usage: $0 {start|stop|restart|status|logs} [bot_name|all]"
        exit 1
        ;;
esac