#!/bin/bash
# Copyright 2025-2026 Chris Yang (yangwhale)
# Licensed under the Apache License, Version 2.0
#
# install-livekit.sh — 装 / 维护 CloseCrab 语音栈的 LiveKit infra（SFU ＋ 反代）
#
# > 生产上的 SFU 和 App 签票服务在 LiveKit 专机上，由 infra/lk-hk/install.sh 在那台机器本机装
# > （见 infra/lk-hk/README.md）。本脚本适用于自建的单机 / 实验环境。
# >
# > 2027-01-02 起只剩 sfu / caddy 两个组件：浏览器 `/voice` 那套的 frontend（Next.js 网页入口）
# > 和 agent（Gemini Live agent）两个组件已归档，取回见 docs/ARCHIVED.md
# > 「浏览器语音部署工具 ＋ Live2D 素材」（tag archive/live2d-web-voice-tools-20270102）。
#
# ════════════════════════════════════════════════════════════════════
# 跟 2026-09-12 之前那版的两个根本差别，先读完再改
# ════════════════════════════════════════════════════════════════════
#
# 1. **组件可以分别装在不同机器上。** 老版本假设一台机器装全套，
#    而 SFU 要离用户近（媒体延迟），跟用它的 bot 常常不在一台机器上。
#    老版本在非 SFU 机器上直接跑不起来 —— 它读本机
#    ~/livekit-server/.api_key，那台机器上根本没有这个文件。
#
# 2. **key/secret 的唯一真相在云端**，不是某台机器上的文件：url / api_key 在
#    Firestore `config/livekit`，api_secret / native_secret 在 Secret Manager
#    （livekit-api-secret / livekit-native-secret，2026-12-30 从 Firestore 挪过去）。
#    sfu 组件生成后发布上去，别的机器从那里拉。bot 侧
#    (closecrab/voice/livekit_out.py) 读的是同一份。
#
# ── 两个组件 ────────────────────────────────────────────────────────
#   sfu       livekit-server 二进制 + /etc/livekit/config.yaml + systemd unit
#             （顺带确保 App 签票用的 native 共享密钥在 Secret Manager 里有一份）
#   caddy     反代。**drop-in 写法** —— 只写 /etc/caddy/sites/ 下的片段，
#             绝不整份覆盖 /etc/caddy/Caddyfile（那份通常还挂着别的站点）
#
# ── 不做的事 ────────────────────────────────────────────────────────
#   - DNS A 记录（手动配，脚本只在 direct 模式下检查解析）
#   - GCP firewall / GCLB / IAP（手动，注意事项写在 Caddyfile-gclb-iap.tmpl 里）
#   - Firestore bots/{name}.channels.livekit（bot 连 SFU 的开关，按 bot 配）
#
# ── 典型用法 ────────────────────────────────────────────────────────
#   # SFU + 反代那台（媒体落地的机器）
#   ./scripts/install-livekit.sh --component sfu,caddy \
#       --frontend-domain live.example.com
#
#   ./scripts/install-livekit.sh --check                  # 只体检，不改任何东西
#   ./scripts/install-livekit.sh --component sfu,caddy --refresh-templates
#   ./scripts/install-livekit.sh --component sfu --rotate-keys
#   ./scripts/install-livekit.sh --component sfu,caddy --uninstall

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
INFRA_DIR="$SCRIPT_DIR/infra/livekit"

# ----- 默认参数 -----
COMPONENTS=""
CADDY_MODE="gclb-iap"
FRONTEND_DOMAIN=""
SIGNALING_DOMAIN=""
ADMIN_EMAIL=""
FRONTEND_UPSTREAM=""
SFU_UPSTREAM="127.0.0.1:7880"
SFU_URL=""
ROTATE_NATIVE="false"
FORCE_CADDY="false"
ACTION="install"

# 这些可以用环境变量覆盖 —— 主要为了能在 scratch 目录里测脚本，正常部署别动。
LIVEKIT_VERSION="${LIVEKIT_VERSION:-v1.13.6}"
SFU_CONFIG="${SFU_CONFIG:-/etc/livekit/config.yaml}"
CADDY_SITES_DIR="${CADDY_SITES_DIR:-/etc/caddy/sites}"
CADDY_MAIN="${CADDY_MAIN:-/etc/caddy/Caddyfile}"
CADDY_DROPIN_NAME="closecrab-livekit.caddy"

usage() {
    cat <<EOF
用法: $0 --component <list> [OPTIONS]

组件 (逗号分隔; install/refresh/uninstall 必填, --check 不填则全查):
  sfu        livekit-server + $SFU_CONFIG + systemd unit
  caddy      反代站点片段 ($CADDY_SITES_DIR/$CADDY_DROPIN_NAME)
  (frontend / agent 两个组件 2027-01-02 已归档, 见 docs/ARCHIVED.md)

操作 (互斥, 默认 install):
  --refresh-templates  只重渲染配置/unit, 不重装二进制、不动 key
  --rotate-keys        生成新 API key/secret 并发布 (key→Firestore, secret→Secret Manager; 要重启所有 voice bot)
  --check              只体检, 不改任何东西 (退出码 0=全绿, 1=有问题)
  --uninstall          停服务 + 删 unit + 删本组件装的二进制

拓扑参数:
  --caddy-mode gclb-iap|direct   反代形态, 默认 gclb-iap (现行生产)
  --frontend-domain DOMAIN       对外域名 (caddy 必填)
  --signaling-domain DOMAIN      独立 signaling 域名 (只有 direct 模式要)
  --admin-email EMAIL            Let's Encrypt 邮箱 (只有 direct 模式要)
  --frontend-upstream HOST:PORT  direct 模式下 Caddy 回源前端的地址, 默认 127.0.0.1:3000
  --sfu-upstream HOST:PORT       Caddy 回源 SFU 的地址, 默认 127.0.0.1:7880
  --sfu-url ws://HOST:PORT       SFU 的**内网** ws 地址, 写进 Firestore config/livekit.url
                                 (不填则保留已有的, 再没有就用本机内网 IP)

sfu 可选项:
  --rotate-native-secret   换 App 签票用的 native 共享密钥 (**所有已装的 App 会立刻 401**,
                           要挨台设备重填; 所以不跟 --rotate-keys 走)

其他:
  --force-caddy            主 Caddyfile 里已有同名站点时仍然装 drop-in
                           (默认拒绝 —— 两个同地址站点块会让 Caddy 拒绝加载)

环境变量:
  LIVEKIT_VERSION   默认 $LIVEKIT_VERSION
EOF
}

# ----- 解析参数 -----
while [[ $# -gt 0 ]]; do
    case "$1" in
        --component|--components) COMPONENTS="$2"; shift 2 ;;
        --caddy-mode)         CADDY_MODE="$2"; shift 2 ;;
        --frontend-domain)    FRONTEND_DOMAIN="$2"; shift 2 ;;
        --signaling-domain)   SIGNALING_DOMAIN="$2"; shift 2 ;;
        --admin-email)        ADMIN_EMAIL="$2"; shift 2 ;;
        --frontend-upstream)  FRONTEND_UPSTREAM="$2"; shift 2 ;;
        --sfu-upstream)       SFU_UPSTREAM="$2"; shift 2 ;;
        --sfu-url)            SFU_URL="$2"; shift 2 ;;
        --rotate-native-secret) ROTATE_NATIVE="true"; shift ;;
        --force-caddy)        FORCE_CADDY="true"; shift ;;
        --refresh-templates)  ACTION="refresh"; shift ;;
        --rotate-keys)        ACTION="rotate"; shift ;;
        --check)              ACTION="check"; shift ;;
        --uninstall)          ACTION="uninstall"; shift ;;
        --help|-h)            usage; exit 0 ;;
        *) echo "未知参数: $1"; usage; exit 1 ;;
    esac
done

# ====================================================================
# 工具函数
# ====================================================================

log()  { echo "[install-livekit] $*"; }
warn() { echo "[install-livekit] WARN: $*" >&2; }
die()  { echo "[install-livekit] ERROR: $*" >&2; exit 1; }

WANT_SFU=false; WANT_CADDY=false

parse_components() {
    # --check 不填组件 = 全查; 其余操作必须显式写.
    if [[ -z "$COMPONENTS" ]]; then
        if [[ "$ACTION" == "check" ]]; then
            COMPONENTS="sfu,caddy"
        else
            die "必须指定 --component。这台机器该装哪几个只有你知道 ——
       猜一个默认值等于把老版本「一台机器装全套」的错误假设又写回来。
       例: --component sfu,caddy   或   --component sfu"
        fi
    fi
    local c
    local -a comps
    IFS=',' read -ra comps <<< "$COMPONENTS"
    for c in "${comps[@]}"; do
        case "$(echo "$c" | tr -d ' ')" in
            sfu)      WANT_SFU=true ;;
            caddy)    WANT_CADDY=true ;;
            frontend|agent)
                die "组件 $c 已于 2027-01-02 归档 (浏览器 /voice 那套), 取回见 docs/ARCHIVED.md" ;;
            "")       ;;
            *) die "未知组件: $c (可选: sfu / caddy)" ;;
        esac
    done
    if [[ "$ROTATE_NATIVE" == true && "$WANT_SFU" != true ]]; then
        die "--rotate-native-secret 要跟 sfu 组件一起用 (--component sfu[,...])"
    fi
}

require_caddy_args() {
    # 必须写成 if, 不能用 `[[ -z X ]] && die`. 后者作为函数最后一条语句时,
    # 参数齐全 → 条件为假 → 整个 && 复合命令返回 1 → 函数返回 1 →
    # set -e 把脚本干掉, 而且一个字都不打. 2026-09-12 踩到: 参数明明全对,
    # 脚本静默 exit 1, 日志空白.
    if [[ -z "$FRONTEND_DOMAIN" ]]; then die "caddy 组件缺 --frontend-domain"; fi
    if [[ "$CADDY_MODE" == "direct" ]]; then
        if [[ -z "$SIGNALING_DOMAIN" ]]; then die "--caddy-mode direct 缺 --signaling-domain"; fi
        if [[ -z "$ADMIN_EMAIL"      ]]; then die "--caddy-mode direct 缺 --admin-email"; fi
    elif [[ "$CADDY_MODE" != "gclb-iap" ]]; then
        die "--caddy-mode 只能是 gclb-iap 或 direct, 收到: $CADDY_MODE"
    fi
    if [[ -z "$FRONTEND_UPSTREAM" ]]; then FRONTEND_UPSTREAM="127.0.0.1:3000"; fi
}

render_template() {
    # 用法: render_template <src.tmpl> <dst> <KEY1=VAL1> <KEY2=VAL2> ...
    # 把 __KEY__ 替换成 VAL, 输出到 dst. 用 python 一次完成所有替换避免 bash $() 吃掉末尾换行.
    local src="$1" dst="$2"; shift 2
    python3 - "$src" "$dst" "$@" <<'PYEOF'
import sys, pathlib
src, dst, *pairs = sys.argv[1:]
text = pathlib.Path(src).read_text()
for pair in pairs:
    k, _, v = pair.partition("=")
    text = text.replace(f"__{k}__", v)
pathlib.Path(dst).write_text(text)
PYEOF
}

dns_check() {
    local domain="$1" resolved
    resolved="$(getent hosts "$domain" | awk '{print $1}' | head -1 || true)"
    if [[ -z "$resolved" ]]; then
        warn "$domain 解析失败, Caddy 申请 LE 证书会失败. 请先配 DNS A 记录指向本机."
    else
        log "  $domain → $resolved"
    fi
}

unit_state() { systemctl is-active "$1" 2>/dev/null || echo "absent"; }

# ── Firestore config/livekit + Secret Manager 是 key/secret 的唯一真相 ──
#
# 为什么不放本机文件: 签票服务和 bot 常常跟 SFU 不在一台机器上, 它们需要
# 同一对 key 才能签 JWT. 靠人肉 scp 那对值, 迟早出现「某台机器
# 上还是旧 key」—— 表现是那一路静默连不上, 两边日志全绿.
#
# Firestore config/livekit: url (SFU ws 地址) / api_key —— 不敏感.
# Secret Manager: livekit-api-secret / livekit-native-secret —— 两把密钥.
# 主库的读者远比需要密钥的人多, Secret Manager 可以按 secret 单独授权.
# closecrab/voice/livekit_out.py 读的是同一份, 部署侧跟它同源.
# 项目 / secret 名可用 CLOSECRAB_SECRETS_PROJECT / CLOSECRAB_LIVEKIT_API_SECRET_NAME /
# CLOSECRAB_LIVEKIT_NATIVE_SECRET_NAME 覆盖 (跟 closecrab/infra/secrets.py 同一套).

LK_API_KEY=""; LK_API_SECRET=""; LK_URL=""; LK_NATIVE_SECRET=""

# ── 怎么访问 Firestore: REST + gcloud token, **不用 google-cloud-firestore** ──
#
# 这是个 bootstrap 脚本 —— 它要能在一台什么都没装的机器上把 SFU 跑起来.
# 用 `from google.cloud import firestore` 就等于要求目标机先装好 pip 包,
# 而 SFU 那台机器上根本没有 bot 的 Python 环境 (实测 hk-jmp:
# `ModuleNotFoundError: No module named 'google'`), 还要跟 PEP 668 的
# externally-managed 打架. REST 只要 curl + python3 标准库的 json.
#
# project / database 仍然只有**一个来源**: FIRESTORE_PROJECT /
# FIRESTORE_DATABASE 这两个环境变量 —— 跟 closecrab/constants.py 读的是同一对,
# 不是另起炉灶. 有 .env 就 source 它 (deploy.sh 生成的就是这两行), 没有就报错.
FS_TOKEN=""

fs_bootstrap() {
    if [[ -z "${FIRESTORE_PROJECT:-}" || -z "${FIRESTORE_DATABASE:-}" ]]; then
        # shellcheck disable=SC1091
        [[ -f "$SCRIPT_DIR/.env" ]] && source "$SCRIPT_DIR/.env"
    fi
    [[ -n "${FIRESTORE_PROJECT:-}" && -n "${FIRESTORE_DATABASE:-}" ]] || die \
        "FIRESTORE_PROJECT / FIRESTORE_DATABASE 没有值。要么 export 它们,
   要么让 $SCRIPT_DIR/.env 存在 (deploy.sh 生成)。**不猜默认值** ——
   猜错会静默写进另一个库, 那种错最难查。"
    if [[ -z "$FS_TOKEN" ]]; then
        FS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
        [[ -n "$FS_TOKEN" ]] || die \
            "拿不到 access token。先跑 gcloud auth login (或让本机有 metadata SA)。"
    fi
}

_fs_doc_url() {
    echo "https://firestore.googleapis.com/v1/projects/${FIRESTORE_PROJECT}/databases/${FIRESTORE_DATABASE}/documents/config/livekit"
}

_sm_project() { echo "${CLOSECRAB_SECRETS_PROJECT:-$FIRESTORE_PROJECT}"; }
_sm_api_name() { echo "${CLOSECRAB_LIVEKIT_API_SECRET_NAME:-livekit-api-secret}"; }
_sm_native_name() { echo "${CLOSECRAB_LIVEKIT_NATIVE_SECRET_NAME:-livekit-native-secret}"; }

# 读 Secret Manager latest 版本, 值打到 stdout (调用方用 $(...) 接, 不回显).
# 不存在 (404) 输出空串 —— 首次安装的正常路径; 其他错误 (403 等) 直接停,
# **不回退 Firestore**: 回退会把「权限没配好」藏成一条照常能用的连接.
sm_access() {
    local name="$1" body code
    body="$(curl -s -m 20 -w '\n%{http_code}' -H "Authorization: Bearer $FS_TOKEN" \
        "https://secretmanager.googleapis.com/v1/projects/$(_sm_project)/secrets/${name}/versions/latest:access" || true)"
    code="${body##*$'\n'}"
    case "$code" in
        200) SM_BODY="${body%$'\n'*}" python3 -c '
import base64, json, os
print(base64.b64decode(json.loads(os.environ["SM_BODY"])["payload"]["data"]).decode().strip())' ;;
        404) echo "" ;;
        *)   echo "读 Secret Manager ${name} 失败 (HTTP $code)" >&2; return 1 ;;
    esac
}

# 往 Secret Manager 加一个新版本 (secret 不存在先建). 值从环境变量 SM_VALUE 进,
# 经 stdin 交给 curl —— 不上命令行参数.
sm_put() {
    local name="$1" base code
    base="https://secretmanager.googleapis.com/v1/projects/$(_sm_project)/secrets"
    code="$(curl -s -m 20 -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $FS_TOKEN" "$base/$name" || true)"
    if [[ "$code" == 404 ]]; then
        code="$(curl -s -m 20 -o /dev/null -w '%{http_code}' -X POST "$base?secretId=$name" \
            -H "Authorization: Bearer $FS_TOKEN" -H "Content-Type: application/json" \
            -d '{"replication":{"automatic":{}}}' || true)"
        [[ "$code" == 200 ]] || die "建 Secret Manager ${name} 失败 (HTTP $code)"
    elif [[ "$code" != 200 ]]; then
        die "查 Secret Manager ${name} 失败 (HTTP $code)"
    fi
    code="$(python3 -c '
import base64, json, os
print(json.dumps({"payload": {"data": base64.b64encode(os.environ["SM_VALUE"].encode()).decode()}}))' \
        | curl -s -m 20 -o /dev/null -w '%{http_code}' -X POST "$base/$name:addVersion" \
            -H "Authorization: Bearer $FS_TOKEN" -H "Content-Type: application/json" -d @- || true)"
    [[ "$code" == 200 ]] || die "写 Secret Manager ${name} 失败 (HTTP $code)"
}

fs_get_keys() {
    fs_bootstrap
    local body
    body="$(curl -s -m 20 -H "Authorization: Bearer $FS_TOKEN" "$(_fs_doc_url)" || true)"
    # 文档不存在时 Firestore 回 404 JSON, 下面解析成空串 —— 那是 sfu 首次
    # 安装的正常路径 (随后会生成并 fs_put_keys). 拿不到 key 该不该停由调用方
    # 决定 (sfu 不停, 随后生成).
    local out
    out="$(FS_BODY="$body" python3 -c '
import json, os
try:
    f = (json.loads(os.environ["FS_BODY"]) or {}).get("fields", {})
except Exception:
    f = {}
for k in ("api_key", "url"):
    print(f.get(k, {}).get("stringValue", ""))
' 2>/dev/null || true)"
    LK_API_KEY="$(echo "$out"       | sed -n 1p)"
    LK_URL="$(echo "$out"           | sed -n 2p)"
    LK_API_SECRET="$(sm_access "$(_sm_api_name)")" || die "api_secret 读不到 (见上一行), 不回退 Firestore"
    LK_NATIVE_SECRET="$(sm_access "$(_sm_native_name)")" || die "native_secret 读不到 (见上一行), 不回退 Firestore"
}

fs_put_keys() {
    fs_bootstrap
    # updateMask 列出这两个字段 == SDK 的 merge=True: 只动这两个,
    # 同一个文档里别人加的字段原样留着. 两把密钥另写 Secret Manager.
    local url; url="$(_fs_doc_url)"
    url+="?updateMask.fieldPaths=api_key&updateMask.fieldPaths=url"
    local payload
    payload="$(LK_K="$LK_API_KEY" LK_U="$LK_URL" python3 -c '
import json, os
print(json.dumps({"fields": {
    "api_key":    {"stringValue": os.environ["LK_K"]},
    "url":        {"stringValue": os.environ["LK_U"]},
}}))')"
    local code
    code="$(curl -s -m 20 -o /dev/null -w '%{http_code}' -X PATCH "$url" \
        -H "Authorization: Bearer $FS_TOKEN" -H "Content-Type: application/json" \
        -d "$payload" || true)"
    [[ "$code" == 200 ]] || die "写 Firestore config/livekit 失败 (HTTP $code)"
    SM_VALUE="$LK_API_SECRET" sm_put "$(_sm_api_name)"
    SM_VALUE="$LK_NATIVE_SECRET" sm_put "$(_sm_native_name)"
    log "  已发布: api_key/url → Firestore config/livekit, 两把密钥 → Secret Manager (key 前缀 ${LK_API_KEY:0:8}…)"
}

native_ensure_secret() {
    # 原生 app（iOS）走 /native/* 那条不过 IAP 的路, 鉴权换成 HMAC 验签,
    # 这把密钥就是验签用的. 跟 api_secret 一样放 Secret Manager ——
    # 换机器重装时能原样取回, 不然每装一次手机上就得重填一次.
    #
    # **不随 --rotate-keys 轮换**: api_key/secret 换了只影响服务端自己,
    # 这把换了要走到每一台手机上重填. 想换用 --rotate-native-secret 显式说.
    #
    # 2027-01-02 前由 frontend 组件调 (网页前端兼管 App 签票); frontend 归档后挂到 sfu 组件上,
    # 行为不变: 没有就生成, 有就复用, 只有 --rotate-native-secret 才换.
    if [[ "$ROTATE_NATIVE" == true || -z "$LK_NATIVE_SECRET" ]]; then
        LK_NATIVE_SECRET="$(openssl rand -hex 32)"
        log "  生成新的 native 共享密钥 (rotate=$ROTATE_NATIVE)"
        log "  ⚠️  每台装了 iOS app 的设备都要重填一次「共享密钥」, 否则一律 401"
        fs_put_keys
    else
        log "  复用 Secret Manager 里已有的 native 共享密钥"
    fi
}

# ====================================================================
# 组件: sfu
# ====================================================================

install_sfu_binary() {
    log "[sfu] livekit-server $LIVEKIT_VERSION..."
    if [[ -x /usr/local/bin/livekit-server ]]; then
        local current
        current="v$(/usr/local/bin/livekit-server --version 2>&1 | awk '{print $NF}')"
        if [[ "$current" == "$LIVEKIT_VERSION" ]]; then
            log "  已装 $current, 跳过"
            return
        fi
        log "  当前 $current, 换成 $LIVEKIT_VERSION"
    fi
    local arch tar_url tmp
    case "$(uname -m)" in
        x86_64)  arch="amd64" ;;
        aarch64) arch="arm64" ;;
        *) die "不支持的 CPU 架构: $(uname -m)" ;;
    esac
    tar_url="https://github.com/livekit/livekit/releases/download/${LIVEKIT_VERSION}/livekit_${LIVEKIT_VERSION#v}_linux_${arch}.tar.gz"
    tmp="$(mktemp -d)"
    log "  下载 $tar_url"
    curl -fsSL "$tar_url" -o "$tmp/lk.tar.gz" || die "下载失败: $tar_url"
    tar -xzf "$tmp/lk.tar.gz" -C "$tmp"
    sudo install -m 0755 "$tmp/livekit-server" /usr/local/bin/livekit-server
    rm -rf "$tmp"
    log "  装到 /usr/local/bin/livekit-server"
}

sfu_ensure_keys() {
    fs_get_keys
    if [[ "$ACTION" == "rotate" || -z "$LK_API_KEY" || -z "$LK_API_SECRET" ]]; then
        # key 格式 API + 16 hex; secret 是 32 字节 base64 (LiveKit 建议 ≥32 字节),
        # 转成 URL-safe 字母表, 免得它出现在 YAML / .env 里时还要考虑转义.
        LK_API_KEY="API$(openssl rand -hex 8)"
        LK_API_SECRET="$(openssl rand -base64 32 | tr -d '=' | tr '/+' '_-')"
        log "  生成新 API key/secret (rotate=$([[ $ACTION == rotate ]] && echo yes || echo no))"
    else
        log "  复用已有的 API key (Firestore) / secret (Secret Manager)"
    fi
    # url 优先用显式给的; 否则保留已有; 再否则拿本机内网 IP 拼一个.
    if [[ -n "$SFU_URL" ]]; then
        LK_URL="$SFU_URL"
    elif [[ -z "$LK_URL" ]]; then
        local ip
        ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
        [[ -n "$ip" ]] || die "推不出本机内网 IP, 显式给 --sfu-url ws://<ip>:7880"
        LK_URL="ws://$ip:7880"
        log "  SFU url 未指定, 用本机内网地址: $LK_URL"
    fi
    fs_put_keys
}

install_sfu_config() {
    log "[sfu] $SFU_CONFIG..."
    local tmp; tmp="$(mktemp)"
    render_template "$INFRA_DIR/livekit-server-config.yaml.tmpl" "$tmp" \
        "API_KEY=$LK_API_KEY" "API_SECRET=$LK_API_SECRET"
    sudo install -D -m 0600 -o root -g root "$tmp" "$SFU_CONFIG"
    rm -f "$tmp"
    log "  写入 $SFU_CONFIG (root:root 0600)"
}

install_sfu_unit() {
    local tmp; tmp="$(mktemp)"
    render_template "$INFRA_DIR/livekit-server.service.tmpl" "$tmp" \
        "CONFIG_PATH=$SFU_CONFIG"
    sudo install -m 0644 "$tmp" /etc/systemd/system/livekit-server.service
    rm -f "$tmp"
    sudo systemctl daemon-reload
    sudo systemctl enable livekit-server 2>&1 | tail -1
    log "  unit 就绪: livekit-server.service"
}

# ====================================================================
# 组件: caddy —— drop-in, 绝不整份覆盖
# ====================================================================

install_caddy_pkg() {
    if command -v caddy &>/dev/null; then
        log "  caddy $(caddy version | head -1) 已装"
        return
    fi
    log "  apt install caddy"
    sudo apt-get install -y debian-keyring debian-archive-keyring apt-transport-https curl 2>&1 | tail -1
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        | sudo tee /etc/apt/sources.list.d/caddy-stable.list > /dev/null
    sudo apt-get update -qq
    sudo apt-get install -y caddy 2>&1 | tail -1
}

ensure_caddy_import() {
    # 主 Caddyfile 只加一行 import, 其余一个字不动.
    #
    # 老版本这里是 `sudo install -m 0644 "$tmp" /etc/caddy/Caddyfile` —— 整份覆盖。
    # 生产那台机器的 Caddyfile 同时挂着 CC Pages、飞书回调和另外几个站点,
    # 跑一次老脚本 = 那些全没了, 而 Caddy 会照常 reload 成功, 不报任何错。
    sudo mkdir -p "$CADDY_SITES_DIR"
    if [[ -f "$CADDY_MAIN" ]] && sudo grep -qE "^\s*import\s+.*sites/\*\.caddy" "$CADDY_MAIN"; then
        log "  主 Caddyfile 已有 import, 不动"
        return
    fi
    if [[ -f "$CADDY_MAIN" ]]; then
        local bak="$CADDY_MAIN.bak-closecrab-$(date +%Y%m%d-%H%M%S)"
        sudo cp -a "$CADDY_MAIN" "$bak"
        log "  主 Caddyfile 备份到 $bak"
    else
        sudo mkdir -p "$(dirname "$CADDY_MAIN")"
        sudo touch "$CADDY_MAIN"
    fi
    # import 路径相对于主 Caddyfile 所在目录; 追加到文件末尾是安全的 ——
    # 只有全局选项块要求在最前面, 站点块之间的顺序不影响匹配.
    printf '\n# 由 scripts/install-livekit.sh 追加: 加载 %s 下的站点片段。\n# 这一行以外的内容脚本不会碰。\nimport %s/*.caddy\n' \
        "$CADDY_SITES_DIR" "$(basename "$CADDY_SITES_DIR")" \
        | sudo tee -a "$CADDY_MAIN" > /dev/null
    log "  主 Caddyfile 追加了 import $(basename "$CADDY_SITES_DIR")/*.caddy"
}

caddy_conflict_check() {
    # 同一个站点地址在主文件里已经手写过的话, 再装一份 drop-in, Caddy 会报
    # 重复站点定义并**拒绝加载整份配置** —— 连原来能用的站点一起停掉.
    # 这种失败方式比「没装上」严重得多, 所以默认拦下来.
    local addr="$1" esc
    esc="${addr//./\\.}"
    if [[ -f "$CADDY_MAIN" ]] && sudo grep -qE "^\s*(https?://)?${esc}([ :,{]|$)" "$CADDY_MAIN"; then
        if [[ "$FORCE_CADDY" == "true" ]]; then
            warn "$CADDY_MAIN 里已经手写了 $addr 的站点块, --force-caddy 强行继续"
            return
        fi
        die "$CADDY_MAIN 里已经手写了 $addr 的站点块。
       两个同地址站点块会让 Caddy 拒绝加载整份配置, 把这台机器上**所有**站点一起停掉。
       先把那一段从主文件里剪掉 (脚本会把等价内容写进
       $CADDY_SITES_DIR/$CADDY_DROPIN_NAME), 再重跑。
       确认过要并存就加 --force-caddy。"
    fi
}

install_caddy_site() {
    log "[caddy] 站点片段 (mode=$CADDY_MODE)..."
    install_caddy_pkg
    caddy_conflict_check "$FRONTEND_DOMAIN"
    [[ "$CADDY_MODE" != "direct" ]] || caddy_conflict_check "$SIGNALING_DOMAIN"
    ensure_caddy_import

    local tmp; tmp="$(mktemp)"
    if [[ "$CADDY_MODE" == "gclb-iap" ]]; then
        render_template "$INFRA_DIR/Caddyfile-gclb-iap.tmpl" "$tmp" \
            "FRONTEND_DOMAIN=$FRONTEND_DOMAIN" \
            "FRONTEND_UPSTREAM=$FRONTEND_UPSTREAM" \
            "SFU_UPSTREAM=$SFU_UPSTREAM"
    else
        dns_check "$FRONTEND_DOMAIN"
        dns_check "$SIGNALING_DOMAIN"
        render_template "$INFRA_DIR/Caddyfile.tmpl" "$tmp" \
            "FRONTEND_DOMAIN=$FRONTEND_DOMAIN" \
            "SIGNALING_DOMAIN=$SIGNALING_DOMAIN" \
            "ADMIN_EMAIL=$ADMIN_EMAIL" \
            "FRONTEND_UPSTREAM=$FRONTEND_UPSTREAM" \
            "SFU_UPSTREAM=$SFU_UPSTREAM"
    fi

    # 先备份旧片段, 装上, validate; 不过就回滚. 语法错的 Caddyfile 会让 reload
    # 失败并保持旧配置**继续运行**, 所以当场看不出问题 —— 但下一次 restart
    # (比如机器重启) 整个 Caddy 就起不来了, 那时候没人会想到是这次改的.
    local dst="$CADDY_SITES_DIR/$CADDY_DROPIN_NAME" bak=""
    if sudo test -f "$dst"; then bak="$(mktemp)"; sudo cp -a "$dst" "$bak"; fi
    sudo install -m 0644 "$tmp" "$dst"
    rm -f "$tmp"
    if ! sudo caddy validate --adapter caddyfile --config "$CADDY_MAIN" >/dev/null 2>&1; then
        if [[ -n "$bak" ]]; then sudo install -m 0644 "$bak" "$dst"; else sudo rm -f "$dst"; fi
        sudo caddy validate --adapter caddyfile --config "$CADDY_MAIN" 2>&1 | tail -20 >&2 || true
        die "新的 Caddy 配置校验不过, 已回滚 $dst"
    fi
    [[ -z "$bak" ]] || rm -f "$bak"
    log "  写入 $dst, caddy validate 通过"
    sudo systemctl reload caddy 2>/dev/null || sudo systemctl restart caddy
    log "  caddy: $(unit_state caddy)"
}

# ====================================================================
# 体检
# ====================================================================

CHECK_BAD=0
ck() {
    if [[ "$1" == 0 ]]; then printf '  ✅ %s\n' "$2"; else CHECK_BAD=1; printf '  ❌ %s\n' "$2"; fi
}
ck_warn() { printf '  ⚠️  %s\n' "$1"; }
b2rc() { [[ "$1" == true ]] && echo 0 || echo 1; }

port_open() { (exec 3<>"/dev/tcp/${1}/${2}") 2>/dev/null && { exec 3<&-; return 0; } || return 1; }

do_check() {
    log "体检 (components=$COMPONENTS)"

    echo "── Firestore config/livekit ──"
    fs_get_keys
    ck "$([[ -n $LK_API_KEY    ]] && echo 0 || echo 1)" "api_key 存在${LK_API_KEY:+ (${LK_API_KEY:0:8}…)}"
    ck "$([[ -n $LK_API_SECRET ]] && echo 0 || echo 1)" "api_secret 存在"
    ck "$([[ -n $LK_URL        ]] && echo 0 || echo 1)" "url = ${LK_URL:-<空>}"

    if [[ "$WANT_SFU" == true ]]; then
        echo "── sfu ──"
        if [[ -x /usr/local/bin/livekit-server ]]; then
            local v; v="v$(/usr/local/bin/livekit-server --version 2>&1 | awk '{print $NF}')"
            ck 0 "二进制 $v"
            [[ "$v" == "$LIVEKIT_VERSION" ]] || ck_warn "跟脚本钉的 $LIVEKIT_VERSION 不一致"
        else
            ck 1 "/usr/local/bin/livekit-server 不存在"
        fi
        sudo test -f "$SFU_CONFIG" && ck 0 "$SFU_CONFIG 存在" || ck 1 "$SFU_CONFIG 不存在"
        [[ "$(unit_state livekit-server)" == active ]] \
            && ck 0 "livekit-server.service active" \
            || ck 1 "livekit-server.service $(unit_state livekit-server)"
        port_open 127.0.0.1 7880 && ck 0 "7880 在听" || ck 1 "7880 没在听"
        # 本机 config 里的 key 必须和 Firestore 那份一致, 否则 bot / 签票服务签的 JWT 会被
        # SFU 拒 —— 而日志里只有一行 401, 看不出是 key 不一致.
        if sudo test -f "$SFU_CONFIG" && [[ -n "$LK_API_KEY" ]]; then
            sudo grep -q "$LK_API_KEY:" "$SFU_CONFIG" \
                && ck 0 "config 里的 key 和 Firestore 一致" \
                || ck 1 "config 里的 key 跟 Firestore **对不上** (跑 --component sfu --refresh-templates)"
        fi
    fi

    if [[ "$WANT_CADDY" == true ]]; then
        echo "── caddy ──"
        [[ "$(unit_state caddy)" == active ]] && ck 0 "caddy active" || ck 1 "caddy $(unit_state caddy)"
        sudo test -f "$CADDY_SITES_DIR/$CADDY_DROPIN_NAME" \
            && ck 0 "站点片段存在" \
            || ck_warn "$CADDY_SITES_DIR/$CADDY_DROPIN_NAME 不存在 (站点可能还手写在主 Caddyfile 里)"
        sudo caddy validate --adapter caddyfile --config "$CADDY_MAIN" >/dev/null 2>&1 \
            && ck 0 "caddy validate 通过" || ck 1 "caddy validate 不过"
    fi

    echo
    if [[ $CHECK_BAD == 0 ]]; then log "全绿"; else log "有问题, 见上面的 ❌"; fi
    return $CHECK_BAD
}

# ====================================================================
# Action 派发
# ====================================================================

start_services() {
    local u
    for u in "$@"; do
        sudo systemctl restart "$u"
        log "  $u: $(unit_state "$u")"
    done
}

do_install() {
    local units=()
    if [[ "$WANT_CADDY" == true ]]; then require_caddy_args; fi
    if [[ "$WANT_SFU" == true ]]; then
        install_sfu_binary; sfu_ensure_keys; native_ensure_secret
        install_sfu_config; install_sfu_unit
        units+=(livekit-server)
    fi
    if [[ "$WANT_CADDY" == true ]];    then install_caddy_site; fi
    [[ ${#units[@]} -eq 0 ]] || start_services "${units[@]}"

    cat <<EOT

[install-livekit] === 完成 (components=$COMPONENTS) ===

下一步:
  1. ./scripts/install-livekit.sh --check     体检
  2. 要连这台 SFU 的 bot 重启一次 (启动时读 Firestore config/livekit + Secret Manager)

排障: sudo journalctl -u livekit-server -u caddy -n 50
EOT
}

do_refresh() {
    log "重渲染配置/unit (不重装二进制, 不动 key)"
    if [[ "$WANT_SFU" == true ]]; then
        fs_get_keys
        [[ -n "$LK_API_KEY" ]] || die "Firestore config/livekit 里没有 key, 先跑 install"
        native_ensure_secret
        install_sfu_config; install_sfu_unit
    fi
    if [[ "$WANT_CADDY" == true ]]; then require_caddy_args; install_caddy_site; fi
    log "刷新完成. 手动 systemctl restart 相应 unit 生效."
}

do_rotate() {
    [[ "$WANT_SFU" == true ]] || die "--rotate-keys 必须在 SFU 那台机器上跑 (--component sfu[,...])"
    log "轮换 API key/secret..."
    sfu_ensure_keys                 # ACTION=rotate, 强制重生成并发布
    native_ensure_secret
    install_sfu_config
    sudo systemctl restart livekit-server
    log "  livekit-server: $(unit_state livekit-server)"
    warn "旧 key 已失效。还没做的事:"
    warn "  1. 重启所有连这台 SFU 的 bot (它们启动时读 config/livekit + Secret Manager)"
    warn "  2. 签票服务在别的机器上的, 让它重新拉一次密钥 (lk-hk 见 infra/lk-hk/README.md)"
}

do_uninstall() {
    log "卸载 (components=$COMPONENTS)"
    if [[ "$WANT_SFU" == true ]]; then
        sudo systemctl disable --now livekit-server 2>/dev/null || true
        sudo rm -f /etc/systemd/system/livekit-server.service /usr/local/bin/livekit-server
        log "  留着没动: $SFU_CONFIG (含 key, 要删自己来)"
    fi
    if [[ "$WANT_CADDY" == true ]]; then
        sudo rm -f "$CADDY_SITES_DIR/$CADDY_DROPIN_NAME"
        sudo systemctl reload caddy 2>/dev/null || true
        log "  删了站点片段; 主 Caddyfile 的 import 行留着 (目录空了也不影响)"
    fi
    sudo systemctl daemon-reload
    log "Firestore config/livekit 和 Secret Manager 里的密钥都没动"
}

parse_components
case "$ACTION" in
    install)   do_install ;;
    refresh)   do_refresh ;;
    rotate)    do_rotate ;;
    check)     do_check ;;
    uninstall) do_uninstall ;;
esac
