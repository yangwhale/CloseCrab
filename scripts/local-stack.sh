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

# 本地一键版 CloseCrab：本机起 LiveKit SFU ＋ Firestore 模拟器 ＋ 签票服务 ＋ 一个 bot。
# 使用文档：docs/local-mac-stack.md。macOS 优先（系统自带 bash 3.2 也能跑），Linux 同样可用。
#
#   scripts/local-stack.sh --check              只检查环境（13 项），什么都不启动
#   scripts/local-stack.sh setup                下载 Firestore 模拟器 jar（校验 sha256）
#   scripts/local-stack.sh up [--name ID] [--display-name 显示名] [--no-check]
#   scripts/local-stack.sh status
#   scripts/local-stack.sh down
#   scripts/local-stack.sh logs [sfu|firestore|token|bot|saver|cron]
#   scripts/local-stack.sh secret               打印 App 取票用的共享密钥（手动粘进 App 时用）
#   建议 --name 用英文编号、--display-name 写中文别名（如 --name damai --display-name 大麦）；直接传中文也支持。
#
# 全程不连云端 Firestore、不连线上 SFU：bot 和签票服务都带 CLOSECRAB_LOCAL_MODE=1，
# closecrab/constants.py 见到它会核对 FIRESTORE_EMULATOR_HOST 已设、project 是 demo- 前缀，
# 否则拒绝启动。听写 / 朗读照常走 Vertex（本机 ADC ＋ gcloud 默认项目）。

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/.." && pwd)"
ROOT="${CLOSECRAB_LOCAL_HOME:-$HOME/.closecrab-local}"

# 钉死版本：firebase-tools 16.x / 模拟器 v1.23.0 起要求 Java 25+，受管控的 Mac 上只放行了 Java 21。
# 直接 `java -jar` 跑 jar，不经 firebase CLI（省一个 Node 进程）。数据来自 firebase-tools@15.40.0
# 的 lib/emulator/downloadableEmulatorInfo.json。
EMU_VERSION="1.22.0"
EMU_JAR_NAME="cloud-firestore-emulator-v${EMU_VERSION}.jar"
EMU_URL="https://storage.googleapis.com/firebase-preview-drop/emulator/${EMU_JAR_NAME}"
EMU_SHA256="9b6498b7f62714d67f48f59b3818883cd682dbcd46b9f59511de81c97bb5166c"
EMU_CACHE="${FIREBASE_EMULATORS_PATH:-$HOME/.cache/firebase/emulators}"
EMU_JAR="$EMU_CACHE/$EMU_JAR_NAME"

# 默认端口（第一次 up 时可用环境变量改，之后记在 stack.env 里）
DEF_SFU_PORT=7880
DEF_SFU_UDP_PORT=7882
DEF_FS_PORT=8080
DEF_TOKEN_PORT=17880
DEF_FS_PROJECT="demo-closecrab-local"
SAVE_INTERVAL="${LOCAL_STACK_SAVE_INTERVAL:-60}"

OK="✅"; BAD="❌"; WARN="⚠️ "

die() { echo "$BAD $*" >&2; exit 1; }
info() { echo "  $*"; }

# ── 名字与数据目录 ────────────────────────────────────────────────────────

valid_name() {
    case "$1" in
        ""|.*|*/*|*" "*|*"	"*) return 1 ;;
    esac
    return 0
}

resolve_name() {
    # 参数 > ~/.closecrab-local/current
    local n="${1:-}"
    if [ -z "$n" ] && [ -f "$ROOT/current" ]; then
        n="$(cat "$ROOT/current")"
    fi
    echo "$n"
}

set_paths() {
    NAME="$1"
    DIR="$ROOT/$NAME"
    RUN="$DIR/run"
    LOGS="$DIR/logs"
    EXPORT_DIR="$DIR/firestore-export"
    STACK_ENV="$DIR/stack.env"
    BOT_ENV="$DIR/bot.env"
    TOKEN_ENV="$DIR/token.env"
    SECRET_FILE="$DIR/native_secret"
    STATE_DIR="$HOME/.claude/closecrab/$NAME"
}

load_stack_env() {
    [ -f "$STACK_ENV" ] || return 1
    # shellcheck disable=SC1090
    . "$STACK_ENV"
    return 0
}

rand_hex() { python3 -c "import secrets,sys; print(secrets.token_hex(int(sys.argv[1])))" "$1"; }

sh_quote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

write_private() {  # write_private <file>  (内容从 stdin 来，权限 600)
    local f="$1"
    ( umask 077; cat > "$f.tmp.$$" ) && chmod 600 "$f.tmp.$$" && mv "$f.tmp.$$" "$f"
}

init_stack() {
    # 第一次 up：建目录、定端口、生成两把随机密钥。已有就沿用（密钥不轮换，App 那边不用重配）。
    local req_display="${1:-}"
    mkdir -p "$RUN" "$LOGS"
    chmod 700 "$ROOT" "$DIR" 2>/dev/null
    if [ ! -f "$STACK_ENV" ]; then
        local vproj init_display
        vproj="$(gcloud config get project 2>/dev/null || true)"
        init_display="${req_display:-$NAME}"
        write_private "$STACK_ENV" <<EOF
# local-stack.sh 第一次 up 时生成。改端口：停掉整套，改这里，再 up。
NAME=$(sh_quote "$NAME")
ROOM=$(sh_quote "$NAME")
DISPLAY_NAME=$(sh_quote "$init_display")
SFU_PORT='${LOCAL_STACK_SFU_PORT:-$DEF_SFU_PORT}'
SFU_UDP_PORT='${LOCAL_STACK_SFU_UDP_PORT:-$DEF_SFU_UDP_PORT}'
FS_PORT='${LOCAL_STACK_FS_PORT:-$DEF_FS_PORT}'
TOKEN_PORT='${LOCAL_STACK_TOKEN_PORT:-$DEF_TOKEN_PORT}'
FS_PROJECT='$DEF_FS_PROJECT'
VERTEX_PROJECT=$(sh_quote "${GOOGLE_CLOUD_PROJECT:-$vproj}")
LK_API_KEY='lk-local'
LK_API_SECRET='$(rand_hex 24)'
EOF
    fi
    if [ ! -f "$SECRET_FILE" ]; then
        rand_hex 32 | write_private "$SECRET_FILE"
    fi
    load_stack_env
    DISPLAY_NAME="${req_display:-${DISPLAY_NAME:-$NAME}}"
    case "$FS_PROJECT" in demo-*) ;; *) die "stack.env 里 FS_PROJECT=$FS_PROJECT 不是 demo- 前缀，拒绝启动" ;; esac
    NATIVE_SECRET="$(cat "$SECRET_FILE")"

    # bot 的环境文件：run.sh 每次 source ~/.zshenv 之后再 source 它（CLOSECRAB_LOCAL_ENV_FILE）。
    write_private "$BOT_ENV" <<EOF
CLOSECRAB_LOCAL_MODE='1'
FIRESTORE_EMULATOR_HOST='127.0.0.1:$FS_PORT'
FIRESTORE_PROJECT='$FS_PROJECT'
FIRESTORE_DATABASE='(default)'
LIVEKIT_ROOMS_DATABASE='(default)'
CLOSECRAB_SECRETS_PROJECT='$FS_PROJECT'
LIVEKIT_API_SECRET='$LK_API_SECRET'
CC_NATIVE_SECRET='$NATIVE_SECRET'
GOOGLE_CLOUD_PROJECT='$VERTEX_PROJECT'
CLOSECRAB_CRON_PID_FILE='$RUN/cron-daemon.pid'
CLOSECRAB_CRON_LOG='$LOGS/cron-daemon.log'
EOF
    write_private "$TOKEN_ENV" <<EOF
CLOSECRAB_LOCAL_MODE='1'
LIVEKIT_API_KEY='$LK_API_KEY'
LIVEKIT_API_SECRET='$LK_API_SECRET'
CC_NATIVE_SECRET='$NATIVE_SECRET'
LIVEKIT_NATIVE_URL='ws://127.0.0.1:$SFU_PORT'
LIVEKIT_ADMIN_URL='http://127.0.0.1:$SFU_PORT'
ALLOWED_ROOMS='$ROOM'
LISTEN='127.0.0.1:$TOKEN_PORT'
FIRESTORE_PROJECT='$FS_PROJECT'
FIRESTORE_EMULATOR_HOST='127.0.0.1:$FS_PORT'
LIVEKIT_ROOMS_DATABASE='(default)'
LOCAL_NAME='$NAME'
LOCAL_ROOM='$ROOM'
LOCAL_SECRET_FILE='~/${ROOT#"$HOME"/}/$NAME/native_secret'
EOF
    echo "$NAME" > "$ROOT/current"
    # bot 状态目录跟普通 bot 一样在 ~/.claude/closecrab/<名字>/；打个记号，--check 靠它分辨是不是重名
    mkdir -p "$STATE_DIR" && touch "$STATE_DIR/.local-stack"
}

# ── 进程管理 ──────────────────────────────────────────────────────────────

pid_of() { [ -f "$RUN/$1.pid" ] && cat "$RUN/$1.pid"; }

alive() {  # alive <component>
    local p
    p="$(pid_of "$1")"
    [ -n "$p" ] && kill -0 "$p" 2>/dev/null
}

spawn() {  # spawn <component> <cmd...>   后台起、脱离终端、记 pid、日志进 logs/<component>.log
    local comp="$1"; shift
    if command -v setsid >/dev/null 2>&1; then
        setsid "$@" </dev/null >>"$LOGS/$comp.log" 2>&1 &
    else
        nohup "$@" </dev/null >>"$LOGS/$comp.log" 2>&1 &
    fi
    echo $! > "$RUN/$comp.pid"
}

stop_pid() {  # stop_pid <pid> <label> [秒]   先 SIGTERM，等够了还在才 SIGKILL
    local p="$1" label="$2" wait="${3:-15}" i=0
    [ -n "$p" ] && kill -0 "$p" 2>/dev/null || return 0
    kill -TERM "$p" 2>/dev/null
    while kill -0 "$p" 2>/dev/null && [ $i -lt $((wait * 2)) ]; do sleep 0.5; i=$((i + 1)); done
    if kill -0 "$p" 2>/dev/null; then
        echo "$WARN$label ${wait}s 没退，SIGKILL"
        kill -KILL "$p" 2>/dev/null
    fi
}

stop_comp() {  # stop_comp <component> [秒]
    local p
    p="$(pid_of "$1")"
    if [ -n "$p" ]; then
        stop_pid "$p" "$1" "${2:-15}"
        info "$1 已停（pid ${p}）"
    fi
    rm -f "$RUN/$1.pid"
}

wait_http() {  # wait_http <url> <秒> <component>
    local url="$1" secs="$2" comp="$3" i=0
    while [ $i -lt $((secs * 2)) ]; do
        if curl -s -o /dev/null --max-time 2 "$url"; then return 0; fi
        if ! alive "$comp"; then return 1; fi
        sleep 0.5; i=$((i + 1))
    done
    return 1
}

port_busy() {  # port_busy <tcp|udp> <port>   0 = 被占
    python3 - "$1" "$2" <<'PY'
import socket, sys
kind, port = sys.argv[1], int(sys.argv[2])
t = socket.SOCK_STREAM if kind == "tcp" else socket.SOCK_DGRAM
busy = False
for host in ("127.0.0.1", "0.0.0.0"):
    s = socket.socket(socket.AF_INET, t)
    try:
        s.bind((host, port))
    except OSError:
        busy = True
    finally:
        s.close()
if not busy and kind == "tcp":
    c = socket.socket()
    c.settimeout(0.5)
    busy = c.connect_ex(("127.0.0.1", port)) == 0
    c.close()
sys.exit(0 if busy else 1)
PY
}

find_java() {
    if [ -n "${LOCAL_STACK_JAVA:-}" ]; then echo "$LOCAL_STACK_JAVA"; return; fi
    local c
    for c in /opt/homebrew/opt/openjdk@21/bin/java /usr/local/opt/openjdk@21/bin/java; do
        [ -x "$c" ] && { echo "$c"; return; }
    done
    command -v java 2>/dev/null
}

find_livekit() {
    if [ -n "${LOCAL_STACK_LIVEKIT:-}" ]; then echo "$LOCAL_STACK_LIVEKIT"; return; fi
    command -v livekit-server 2>/dev/null
}

find_agy() {
    if [ -n "${AGY_BIN:-}" ]; then echo "$AGY_BIN"; return; fi
    command -v agy 2>/dev/null || { [ -x "$HOME/.local/bin/agy" ] && echo "$HOME/.local/bin/agy"; }
}

sha256_of() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
    else shasum -a 256 "$1" | awk '{print $1}'; fi
}

# ── Firestore 存档（模拟器导出 → 临时目录 → 原子替换）─────────────────────

export_firestore() {
    local tmp="$DIR/.export-tmp-$$-$(date +%s)"
    local body
    body="$(python3 -c 'import json,sys; print(json.dumps({"database": f"projects/{sys.argv[1]}/databases/(default)", "export_directory": sys.argv[2], "export_name": "firestore_export"}))' "$FS_PROJECT" "$tmp")"
    mkdir -p "$tmp"
    if ! curl -sf --max-time 60 -X POST -H "Content-Type: application/json" \
            -d "$body" "http://127.0.0.1:$FS_PORT/emulator/v1/projects/$FS_PROJECT:export" >/dev/null; then
        rm -rf "$tmp"
        return 1
    fi
    if [ ! -f "$tmp/firestore_export/firestore_export.overall_export_metadata" ]; then
        rm -rf "$tmp"
        return 1
    fi
    # 先挪旧的、再放新的：中途被打断，磁盘上至少还有一份完整的（旧的或新的）
    rm -rf "$EXPORT_DIR.old"
    [ -d "$EXPORT_DIR" ] && mv "$EXPORT_DIR" "$EXPORT_DIR.old"
    mv "$tmp" "$EXPORT_DIR"
    rm -rf "$EXPORT_DIR.old"
    return 0
}

saver_loop() {  # 后台定时存档（up 时以 `_saver` 子命令拉起）
    while sleep "$SAVE_INTERVAL"; do
        if export_firestore; then
            echo "$(date '+%F %T') 存档完成"
        else
            echo "$(date '+%F %T') 存档失败（模拟器不在？）"
        fi
    done
}

# ── --check ───────────────────────────────────────────────────────────────

CHECK_FAIL=0
pass() { echo "$OK $1"; }
fail() { echo "$BAD $1"; [ -n "${2:-}" ] && echo "     修复：$2"; CHECK_FAIL=$((CHECK_FAIL + 1)); }
warn() { echo "$WARN$1"; [ -n "${2:-}" ] && echo "     提示：$2"; }

do_check() {
    local name="${1:-}"
    CHECK_FAIL=0
    echo "本地一键版环境检查（$(uname -s)）"

    # 1 / 2  Antigravity
    local agy
    agy="$(find_agy)"
    if [ -n "$agy" ] && [ -x "$agy" ]; then
        pass "1  Antigravity 装了：$agy"
        local tok="" d
        for d in antigravity antigravity-cli; do
            [ -f "$HOME/.gemini/$d/antigravity-oauth-token-unified" ] && tok="$d"
        done
        local tdir out
        tdir="$(mktemp -d)"
        out="$(cd "$tdir" && "$agy" -p "只回复两个字母 OK，不要别的" --print-timeout 120s \
                --disable-slash-commands 2>&1 </dev/null | tail -5)"
        rm -rf "$tdir"
        if echo "$out" | grep -Eqi '^[[:space:]]*\**OK\**[.。!！]?[[:space:]]*$'; then
            if [ -n "$tok" ]; then
                pass "2  Antigravity 登录了，真问一句回来了（凭据在 ~/.gemini/${tok}）"
            else
                pass "2  Antigravity 登录了，真问一句回来了（默认凭据）"
            fi
        elif [ -z "$tok" ]; then
            fail "2  Antigravity 没登录（~/.gemini/antigravity*/ 下无 token 文件且提问失败：$(echo "$out" | tr '\n' ' ' | cut -c1-160)）" "$agy login"
        else
            fail "2  Antigravity 有凭据但提问没回来：$(echo "$out" | tr '\n' ' ' | cut -c1-200)" "$agy login（重新登录）"
        fi
    else
        fail "1  Antigravity 没装（PATH 和 ~/.local/bin 里都没有 agy）" "按 Antigravity CLI 官方安装脚本装"
        fail "2  Antigravity 登录：跳过（没装）" "先装 agy"
    fi

    # 3  ADC
    local vproj adc_ok=0
    if ! command -v gcloud >/dev/null 2>&1; then
        fail "3  没有 gcloud" "装 Google Cloud SDK"
    elif gcloud auth application-default print-access-token >/dev/null 2>&1; then
        pass "3  ADC 登录了"
        adc_ok=1
    else
        fail "3  ADC 拿不到 token" "gcloud auth application-default login"
    fi

    # 4  计费项目
    vproj="${GOOGLE_CLOUD_PROJECT:-}"
    [ -z "$vproj" ] && vproj="$(gcloud config get project 2>/dev/null || true)"
    if [ -n "$name" ] && [ -f "$ROOT/$name/stack.env" ]; then
        local sv
        sv="$(. "$ROOT/$name/stack.env"; echo "${VERTEX_PROJECT:-}")"
        [ -n "$sv" ] && vproj="$sv"
    fi
    if [ -z "$vproj" ]; then
        fail "4  没有指定计费项目" "gcloud config set project <项目>，再 gcloud auth application-default set-quota-project <项目>"
    else
        local adcf="${GOOGLE_APPLICATION_CREDENTIALS:-$HOME/.config/gcloud/application_default_credentials.json}"
        local qp
        qp="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d.get("quota_project_id",""), d.get("type",""))' "$adcf" 2>/dev/null || true)"
        local qproj="${qp% *}" qtype="${qp##* }"
        if [ "$qtype" = "service_account" ]; then
            pass "4  计费项目 ${vproj}（ADC 是服务账号，不看 quota project）"
        elif [ "$qproj" = "$vproj" ]; then
            pass "4  计费项目 ${vproj}，ADC 的 quota project 一致"
        elif [ -z "$qproj" ]; then
            warn "4  计费项目 ${vproj}，但 ADC 没设 quota project" "gcloud auth application-default set-quota-project $vproj"
        else
            fail "4  计费项目 $vproj 跟 ADC 的 quota project（${qproj}）不一致" "gcloud auth application-default set-quota-project $vproj"
        fi
    fi

    # 5  API
    if [ -n "$vproj" ] && command -v gcloud >/dev/null 2>&1; then
        local enabled
        if enabled="$(gcloud services list --enabled --project "$vproj" --format='value(config.name)' 2>/dev/null)"; then
            local miss=""
            for api in aiplatform.googleapis.com speech.googleapis.com; do
                echo "$enabled" | grep -qx "$api" || miss="$miss $api"
            done
            if [ -z "$miss" ]; then pass "5  两个 API 开了（aiplatform、speech）"
            else fail "5  没开：$miss" "gcloud services enable$miss --project $vproj"; fi
        else
            warn "5  列不出项目的 API（可能没有 serviceusage 权限），以第 6、7 项真调为准"
        fi
    else
        fail "5  API：跳过（没有项目或 gcloud）"
    fi

    # 6 / 7  朗读、听写：真调一次
    if [ -n "$vproj" ] && [ $adc_ok = 1 ]; then
        local vout line item okv detail
        vout="$(cd "$REPO" && python3 "$SCRIPT_DIR/local-stack-voicecheck.py" --project "$vproj" 2>/dev/null)"
        local tts_line chirp_line gem_line
        tts_line="$(echo "$vout" | grep '"item": "tts"')"
        chirp_line="$(echo "$vout" | grep '"item": "chirp3"')"
        gem_line="$(echo "$vout" | grep '"item": "gemini_stt"')"
        _vc() { python3 -c 'import json,sys
try:
    d=json.loads(sys.argv[1]); print(("1" if d["ok"] else "0")+"\t"+d["detail"])
except Exception: print("0\t没有输出（脚本崩了？单独跑 scripts/local-stack-voicecheck.py 看报错）")' "$1"; }
        line="$(_vc "$tts_line")"
        if [ "${line%%	*}" = 1 ]; then pass "6  朗读能用：${line#*	}"
        else fail "6  朗读失败：${line#*	}" "看报错：权限（roles/aiplatform.user）、区域、模型名"; fi
        local c g
        c="$(_vc "$chirp_line")"; g="$(_vc "$gem_line")"
        if [ "${c%%	*}" = 1 ] && [ "${g%%	*}" = 1 ]; then
            pass "7  听写能用：Chirp 3 ${c#*	}；Gemini 兜底 ${g#*	}"
        else
            fail "7  听写：Chirp 3 → ${c#*	}；Gemini 兜底 → ${g#*	}" "看报错：roles/speech.client、Chirp 3 区域（CHIRP3_LOCATION，默认 us）"
        fi
    else
        fail "6  朗读：跳过（没有项目或 ADC）" "先过第 3、4 项"
        fail "7  听写：跳过（没有项目或 ADC）" "先过第 3、4 项"
    fi

    # 8  Java
    local java jv
    java="$(find_java)"
    if [ -n "$java" ] && jv="$("$java" -version 2>&1)" && echo "$jv" | grep -qi "version"; then
        local major
        major="$(echo "$jv" | head -1 | sed -E 's/.*version "([0-9]+).*/\1/')"
        if [ -n "$major" ] && [ "$major" -ge 11 ] 2>/dev/null; then
            pass "8  Java 能跑：${java}（${major}）"
        else
            fail "8  Java 版本太老：$(echo "$jv" | head -1)" "装 JDK 21（macOS：brew install openjdk@21）"
        fi
    else
        fail "8  Java 跑不起来：$(echo "${jv:-没找到 java}" | head -1)" "走正规渠道安装/放行 JDK 21（macOS：brew install openjdk@21），不要绕过应用白名单"
    fi

    # 9  模拟器 jar
    if [ -f "$EMU_JAR" ]; then
        if [ "$(sha256_of "$EMU_JAR")" = "$EMU_SHA256" ]; then
            pass "9  Firestore 模拟器 jar 在（v${EMU_VERSION}，sha256 对）"
        else
            fail "9  模拟器 jar 校验不对：$EMU_JAR" "删掉它再跑 scripts/local-stack.sh setup"
        fi
    else
        fail "9  Firestore 模拟器 jar 没下载（${EMU_JAR}）" "scripts/local-stack.sh setup"
    fi

    # 10  LiveKit
    local lk
    lk="$(find_livekit)"
    if [ -n "$lk" ] && "$lk" --version >/dev/null 2>&1; then
        pass "10 LiveKit 在：$("$lk" --version 2>&1 | head -1)"
    else
        fail "10 没有 livekit-server" "macOS：brew install livekit；Linux：官方 release 的二进制放进 PATH（或设 LOCAL_STACK_LIVEKIT）"
    fi

    # 11  Python 依赖 + ffmpeg
    local pyerr
    pyerr="$(python3 -W ignore - <<'PY' 2>/dev/null
import importlib, sys
mods = ["google.cloud.firestore", "google.cloud.speech_v2", "google.genai", "livekit.rtc",
        "livekit.api", "livekit.agents", "aiohttp"]
bad = []
for m in mods:
    try:
        importlib.import_module(m)
    except Exception as e:  # noqa: BLE001
        bad.append(f"{m}（{type(e).__name__}）")
print(", ".join(bad))
PY
)"
    pyerr="$(echo "$pyerr" | tail -1)"
    if [ -n "$pyerr" ]; then
        fail "11 Python 缺依赖：$pyerr" "cd $REPO && ./deploy.sh --bot（或 pip install -r requirements.txt）"
    elif ! command -v ffmpeg >/dev/null 2>&1; then
        fail "11 Python 依赖齐，但没有 ffmpeg（听写前要用它解码）" "macOS：brew install ffmpeg"
    else
        pass "11 Python 依赖齐（$(python3 --version 2>&1)），ffmpeg 在"
    fi

    # 12  端口（本套自己在跑时占着算正常）
    local sp su fp tp own=0
    sp=$DEF_SFU_PORT; su=$DEF_SFU_UDP_PORT; fp=$DEF_FS_PORT; tp=$DEF_TOKEN_PORT
    if [ -n "$name" ] && [ -f "$ROOT/$name/stack.env" ]; then
        eval "$(. "$ROOT/$name/stack.env"; echo "sp=$SFU_PORT su=$SFU_UDP_PORT fp=$FS_PORT tp=$TOKEN_PORT")"
        [ -f "$ROOT/$name/run/firestore.pid" ] && kill -0 "$(cat "$ROOT/$name/run/firestore.pid")" 2>/dev/null && own=1
    else
        sp="${LOCAL_STACK_SFU_PORT:-$sp}"; su="${LOCAL_STACK_SFU_UDP_PORT:-$su}"
        fp="${LOCAL_STACK_FS_PORT:-$fp}"; tp="${LOCAL_STACK_TOKEN_PORT:-$tp}"
    fi
    if [ $own = 1 ]; then
        pass "12 端口：本套正在跑，占着 tcp/$sp udp/${su}（SFU）、${fp}（模拟器）、${tp}（签票）"
    else
        local busy=""
        port_busy tcp "$sp" && busy="$busy tcp/$sp"
        port_busy udp "$su" && busy="$busy udp/$su"
        port_busy tcp "$fp" && busy="$busy tcp/$fp"
        port_busy tcp "$tp" && busy="$busy tcp/$tp"
        if [ -z "$busy" ]; then
            pass "12 端口空着：tcp/$sp udp/${su}（SFU）、${fp}（模拟器）、${tp}（签票）"
        else
            fail "12 端口被占：$busy" "关掉占用的进程（lsof -i :<端口>），或第一次 up 前用 LOCAL_STACK_*_PORT 换端口（见文档）"
        fi
    fi

    # 名字跟本机已有 bot 重名（不算编号项，有就是 ❌）
    if [ -n "$name" ] && [ -d "$HOME/.claude/closecrab/$name" ] && [ ! -f "$HOME/.claude/closecrab/$name/.local-stack" ]; then
        fail "   名字「${name}」跟本机已有的 bot 重名（~/.claude/closecrab/$name 不是本地一键版建的）" "换一个 --name"
    fi

    # 13  App
    warn "13 App 版本：脚本判断不了，需要支持「本机发现」的 Mac 版 CloseCrab App" "App 探测 http://127.0.0.1:$tp/api/local/info，见文档「给 App 的接口」"

    echo
    if [ $CHECK_FAIL -gt 0 ]; then
        echo "$BAD 有 $CHECK_FAIL 项没过"
        return 1
    fi
    echo "$OK 全部通过"
    return 0
}

# ── setup ────────────────────────────────────────────────────────────────

do_setup() {
    mkdir -p "$EMU_CACHE"
    if [ -f "$EMU_JAR" ] && [ "$(sha256_of "$EMU_JAR")" = "$EMU_SHA256" ]; then
        echo "$OK 模拟器 jar 已在：$EMU_JAR"
        return 0
    fi
    echo "下载 ${EMU_URL}（约 130 MB）..."
    curl -fL --progress-bar -o "$EMU_JAR.part" "$EMU_URL" || die "下载失败"
    [ "$(sha256_of "$EMU_JAR.part")" = "$EMU_SHA256" ] || { rm -f "$EMU_JAR.part"; die "sha256 不对，已删除"; }
    mv "$EMU_JAR.part" "$EMU_JAR"
    echo "$OK 已下载并校验：$EMU_JAR"
}

# ── up ───────────────────────────────────────────────────────────────────

do_up() {
    local name="" display_name="" no_check=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --name)
                [ $# -ge 2 ] || die "--name 需要一个值"
                name="$2"; shift 2 ;;
            --name=*) name="${1#--name=}"; shift ;;
            --display-name)
                [ $# -ge 2 ] || die "--display-name 需要一个值"
                display_name="$2"; shift 2 ;;
            --display-name=*) display_name="${1#--display-name=}"; shift ;;
            --no-check) no_check=1; shift ;;
            *) die "up 不认识的参数：$1" ;;
        esac
    done
    name="$(resolve_name "$name")"
    [ -n "$name" ] || die "第一次 up 要给 --name <名字>（推荐英文 ID ＋ --display-name <显示名>）"
    valid_name "$name" || die "名字不能为空、不能以点开头、不能含 / 或空白：$name"
    case "$display_name" in
        *$'\n'*|*$'\r'*) die "显示名不能含换行符" ;;
    esac
    if [ -f "$ROOT/current" ] && [ "$(cat "$ROOT/current")" != "$name" ]; then
        local cur
        cur="$(cat "$ROOT/current")"
        if [ -f "$ROOT/$cur/run/firestore.pid" ] && kill -0 "$(cat "$ROOT/$cur/run/firestore.pid")" 2>/dev/null; then
            die "另一套「${cur}」正在跑，先 scripts/local-stack.sh down"
        fi
    fi
    set_paths "$name"
    if [ -f "$STACK_ENV" ] && load_stack_env && alive firestore; then
        echo "「${NAME}」已经在跑了："
        do_status
        return 0
    fi

    if [ $no_check = 0 ]; then
        do_check "$name" || die "--check 没过，不启动（确认要跳过：up --no-check）"
        echo
    fi

    init_stack "$display_name"
    local java lk
    java="$(find_java)"; lk="$(find_livekit)"
    [ -n "$java" ] || die "找不到 java"
    [ -n "$lk" ] || die "找不到 livekit-server"
    [ -f "$EMU_JAR" ] || die "模拟器 jar 没下载：scripts/local-stack.sh setup"

    if [ "$DISPLAY_NAME" != "$NAME" ]; then
        echo "启动「${DISPLAY_NAME}」（ID ${NAME}，数据 ${DIR}）"
    else
        echo "启动「${NAME}」（数据 ${DIR}）"
    fi

    # ① Firestore 模拟器
    local seed_args=()
    local meta="$EXPORT_DIR/firestore_export/firestore_export.overall_export_metadata"
    if [ -f "$meta" ]; then
        seed_args=(--seed_from_export "$meta")
        info "模拟器：从上次存档读回（${EXPORT_DIR}）"
    fi
    spawn firestore "$java" -Xmx512m -XX:+IgnoreUnrecognizedVMOptions -Duser.language=en \
        -jar "$EMU_JAR" --host 127.0.0.1 --port "$FS_PORT" --project_id "$FS_PROJECT" \
        ${seed_args[@]+"${seed_args[@]}"}
    wait_http "http://127.0.0.1:$FS_PORT/" 60 firestore \
        || { tail -20 "$LOGS/firestore.log"; down_all; die "Firestore 模拟器没起来（日志 $LOGS/firestore.log）"; }
    info "$OK Firestore 模拟器 127.0.0.1:${FS_PORT}（project ${FS_PROJECT}）"

    # ② 种子
    if ! ( cd "$REPO" && FIRESTORE_EMULATOR_HOST="127.0.0.1:$FS_PORT" FIRESTORE_PROJECT="$FS_PROJECT" \
            GOOGLE_CLOUD_PROJECT="$VERTEX_PROJECT" \
            python3 "$SCRIPT_DIR/local-stack-seed.py" --name "$NAME" --room "$ROOM" \
                --display-name "$DISPLAY_NAME" \
                --livekit-url "ws://127.0.0.1:$SFU_PORT" --api-key "$LK_API_KEY" ) >>"$LOGS/seed.log" 2>&1; then
        tail -20 "$LOGS/seed.log"; down_all; die "写种子数据失败（$LOGS/seed.log）"
    fi
    info "$OK 种子数据（bots/${NAME}、config/livekit、config/global、rooms/${ROOM}）"

    # ③ SFU：--dev（回环、开发日志格式）但**不用开发模式那对人人都知道的 devkey/secret** ——
    #    那对密钥谁都能拿来自己签票，任何网页都能经 ws://127.0.0.1 进房间给 agent 下指令。
    #    密钥走环境变量 LIVEKIT_KEYS（不上命令行，ps 看不到）。
    #    媒体也只走回环：UDP mux 只绑 127.0.0.1（enable_loopback_candidate ＋ ips 过滤）；
    #    ICE-TCP 的监听器不认绑定地址、一开就是全网卡，所以 tcp_port 设 0 关掉 —— 回环上 UDP 不会被挡。
    LIVEKIT_KEYS="$LK_API_KEY: $LK_API_SECRET" spawn sfu "$lk" --dev --bind 127.0.0.1 \
        --config-body "$(printf 'port: %s\nrtc:\n  tcp_port: 0\n  udp_port: %s\n  use_external_ip: false\n  node_ip: 127.0.0.1\n  enable_loopback_candidate: true\n  ips:\n    includes: [127.0.0.1/32]\nlogging:\n  level: info\n' \
            "$SFU_PORT" "$SFU_UDP_PORT")"
    wait_http "http://127.0.0.1:$SFU_PORT/" 30 sfu \
        || { tail -20 "$LOGS/sfu.log"; down_all; die "LiveKit SFU 没起来（$LOGS/sfu.log）"; }
    info "$OK LiveKit SFU ws://127.0.0.1:${SFU_PORT}（媒体 udp ${SFU_UDP_PORT}，只走回环）"

    # ④ 签票服务
    spawn token /bin/sh -c "set -a; . '$TOKEN_ENV'; set +a; exec python3 '$REPO/infra/native-token/token_server.py'"
    wait_http "http://127.0.0.1:$TOKEN_PORT/healthz" 20 token \
        || { tail -20 "$LOGS/token.log"; down_all; die "签票服务没起来（$LOGS/token.log）"; }
    info "$OK 签票服务 http://127.0.0.1:${TOKEN_PORT}（发现接口 /api/local/info）"

    # ⑤ 定时存档
    spawn saver "$0" _saver "$NAME"
    info "$OK 定时存档：每 ${SAVE_INTERVAL}s 一次 → $EXPORT_DIR"

    # ⑥ bot（run.sh，带本地模式环境）
    if [ -z "$(find_agy)" ]; then
        echo "${WARN}没有 agy，bot 不启动；SFU / 模拟器 / 签票照常在跑"
    else
        CLOSECRAB_LOCAL_ENV_FILE="$BOT_ENV" spawn bot "$REPO/run.sh" "$NAME"
        info "$OK bot「${NAME}」已拉起（run.sh pid $(pid_of bot)，日志 $STATE_DIR/bot.log）"
    fi
    echo
    echo "App：打开 Mac 版 CloseCrab，它会探测 http://127.0.0.1:$TOKEN_PORT/api/local/info"
    echo "停：scripts/local-stack.sh down    看日志：scripts/local-stack.sh logs bot"
}

# ── down ─────────────────────────────────────────────────────────────────

stop_bot() {
    local rp
    rp="$(pid_of bot)"
    if [ -n "$rp" ] && kill -0 "$rp" 2>/dev/null; then
        # 先给 python 子进程发 SIGTERM（graceful：清理 worker 子进程），exit 143 后 run.sh 自己退出、不重启。
        local kids
        kids="$(pgrep -P "$rp" 2>/dev/null | tr '\n' ' ')"
        if [ -n "$kids" ]; then
            local k
            for k in $kids; do stop_pid "$k" "bot" 30; done
        fi
        local i=0
        while kill -0 "$rp" 2>/dev/null && [ $i -lt 20 ]; do sleep 0.5; i=$((i + 1)); done
        stop_pid "$rp" "run.sh" 5
        info "bot 已停"
    fi
    rm -f "$RUN/bot.pid"
    # 本地那份 cron-daemon（pid 文件在本套目录里，不会碰到线上的那份）
    if [ -f "$RUN/cron-daemon.pid" ]; then
        stop_pid "$(cat "$RUN/cron-daemon.pid")" "cron-daemon" 10
        rm -f "$RUN/cron-daemon.pid"
        info "cron-daemon 已停"
    fi
}

down_all() {
    stop_bot
    stop_comp saver 5
    stop_comp token 10
    stop_comp sfu 15
    if alive firestore; then
        if export_firestore; then info "Firestore 已存档 → $EXPORT_DIR"
        else echo "$WARN Firestore 存档失败，沿用上一次的存档"; fi
    fi
    stop_comp firestore 20
}

do_down() {
    local name
    name="$(resolve_name "${1:-}")"
    [ -n "$name" ] || die "没有在跑的本地套件（~/.closecrab-local/current 不存在）"
    set_paths "$name"
    load_stack_env || die "没有 $STACK_ENV"
    echo "停止「${NAME}」"
    down_all
    echo "$OK 已全部停掉，数据留在 $DIR"
}

# ── status / logs / secret ───────────────────────────────────────────────

do_status() {
    if [ -z "${NAME:-}" ]; then
        local name
        name="$(resolve_name "${1:-}")"
        [ -n "$name" ] || { echo "还没 up 过（~/.closecrab-local/current 不存在）"; return 1; }
        set_paths "$name"
        load_stack_env || { echo "没有 $STACK_ENV"; return 1; }
    fi
    if [ -n "${DISPLAY_NAME:-}" ] && [ "$DISPLAY_NAME" != "$NAME" ]; then
        echo "本地套件「${DISPLAY_NAME}」（ID ${NAME}）  数据 $DIR"
    else
        echo "本地套件「${NAME}」  数据 $DIR"
    fi
    local comp port
    for comp in firestore sfu token saver bot; do
        case $comp in
            firestore) port="127.0.0.1:$FS_PORT" ;;
            sfu) port="127.0.0.1:$SFU_PORT (udp $SFU_UDP_PORT)" ;;
            token) port="127.0.0.1:$TOKEN_PORT" ;;
            *) port="" ;;
        esac
        if alive $comp; then echo "  $OK $comp  pid $(pid_of $comp)  $port"
        else echo "  $BAD $comp  不在  $port"; fi
    done
    if [ -f "$RUN/cron-daemon.pid" ] && kill -0 "$(cat "$RUN/cron-daemon.pid")" 2>/dev/null; then
        echo "  $OK cron-daemon  pid $(cat "$RUN/cron-daemon.pid")"
    fi
    if alive token; then
        echo "  发现接口：$(curl -s --max-time 3 "http://127.0.0.1:$TOKEN_PORT/api/local/info")"
    fi
    if [ -f "$EXPORT_DIR/firestore_export/firestore_export.overall_export_metadata" ]; then
        echo "  最近存档：$(ls -ld "$EXPORT_DIR" | awk '{print $6, $7, $8}')"
    fi
    echo "  bot 日志：$STATE_DIR/bot.log"
}

do_logs() {
    local comp="${1:-}" name
    name="$(resolve_name "")"
    [ -n "$name" ] || die "还没 up 过"
    set_paths "$name"
    case "$comp" in
        "") tail -n 20 "$LOGS"/*.log 2>/dev/null; return ;;
        bot) exec tail -n 100 -F "$STATE_DIR/bot.log" ;;
        cron) exec tail -n 100 -F "$LOGS/cron-daemon.log" ;;
        sfu|firestore|token|saver|seed) exec tail -n 100 -F "$LOGS/$comp.log" ;;
        *) die "logs 认识：sfu / firestore / token / bot / saver / seed / cron" ;;
    esac
}

do_secret() {
    local name
    name="$(resolve_name "${1:-}")"
    [ -n "$name" ] || die "还没 up 过"
    set_paths "$name"
    [ -f "$SECRET_FILE" ] || die "没有 $SECRET_FILE"
    cat "$SECRET_FILE"
}

# ── 入口 ─────────────────────────────────────────────────────────────────

cmd="${1:-}"
[ $# -gt 0 ] && shift
case "$cmd" in
    --check|check)
        n="${1:-}"
        [ "$n" = "--name" ] && n="${2:-}"
        do_check "$(resolve_name "$n")" ;;
    setup) do_setup ;;
    up) do_up "$@" ;;
    down) do_down "${1:-}" ;;
    status) do_status "${1:-}" ;;
    logs) do_logs "${1:-}" ;;
    secret) do_secret "${1:-}" ;;
    _saver)
        set_paths "${1:?}"
        load_stack_env || exit 1
        saver_loop ;;
    ""|-h|--help|help)
        sed -n '16,27p' "$0" | sed 's/^# \{0,1\}//' ;;
    *) die "不认识的命令：${cmd}（scripts/local-stack.sh --help）" ;;
esac
