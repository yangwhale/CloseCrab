#!/usr/bin/env bash
# LiveKit 专机一键安装 —— 在**专机本机**用 root 跑，不依赖任何别的机器。
#
#   sudo infra/lk-hk/install.sh [选项]
#
# 装什么（幂等，可反复跑）：
#   - 依赖：python3 / curl / ca-certificates；livekit-server 二进制（缺才装，版本见 LIVEKIT_VERSION）
#   - /usr/local/sbin/lk-render-secrets  启动时用本机服务账号从 Secret Manager 拉密钥 → /run（tmpfs）
#   - /etc/livekit/render.conf            不敏感项：项目、API key、secret 名（root 0644）
#   - SFU：livekit-server.service + /etc/livekit/config.yaml（只写 key_file，不含密钥）
#          含内置 TURN 的 turn: 段（external_tls：TLS 在前面的代理型 NLB 上终结，本机收明文）
#   - 签票服务：cc-native-token.service + /opt/cc-native-token/token_server.py
#               + /etc/cc-native-token/token.env（只放不敏感项）
#
# 不装：Caddy、iptables SNAT/DNAT、负载均衡、TURN 的证书（在 Certificate Manager，挂在
#       负载均衡上，本机没有证书文件）—— 见 infra/lk-hk/README.md。
#
# 前提：本机服务账号在两个 secret（默认 livekit-api-secret / livekit-native-secret）上有
# roles/secretmanager.secretAccessor；VM 的 access scope 含 cloud-platform。
# 按设备签发（2027-01-01）另用第三个 secret livekit-native-devices（设备表），同样要给本机服务账号
# 开 secretAccessor；它还没建 / 没授权时签票服务只走旧的共享密钥路径，不影响安装。见 README「按设备签发」。
# 装之前先预检一遍能读到，读不到直接退出、什么都不改。
#
# 选项：
#   --api-key KEY        LiveKit API key（不是密钥）。首次安装必填；已有 render.conf 或旧配置里
#                        能找到就沿用
#   --project P          Secret Manager 与 livekit 库所在的 GCP 项目。首次安装必填；
#                        已有 render.conf 就沿用里面的 SECRETS_PROJECT
#   --node-ip IP         仅在本机还没有 /etc/livekit/config.yaml 时需要：NLB 的 IP
#   --allowed-rooms CSV  签票服务的兜底房间名单（正常按 livekit 库自动推，这只是一次都没读到时的兜底）
#   --native-url URL     回给 App 的信令地址（默认 wss://live.higcp.com/native/lk）
#   --turn-domain D      TURN 的域名（默认 turn.higcp.com）。LiveKit 在加入房间时把
#                        turns:D:443?transport=tcp 连同临时凭据下发给客户端（443 是 LiveKit 写死的）
#   --turn-port P        本机收明文 TURN-over-TCP 的端口（默认 5349），代理型 NLB 转到这里
#   --no-turn            不加 turn: 段（已有的不删）
#   --restart-sfu        SFU 的 unit/配置有变化时顺手重启它（会排空约 90 秒，房间里的人会断一下）。
#                        不给就只装好、提示你自己挑时间重启
#   --legacy on|off      签票服务的旧共享密钥路径（不带 X-CC-Device 的请求）。缺省沿用 token.env 里的值，
#                        没有就是 on。所有 App 都配对设备、日志里 legacy 归零后再 off
#   --no-native          不装签票服务
#   --no-sfu             不动 SFU（只装签票服务；分步上线时用）
set -euo pipefail

LIVEKIT_VERSION="1.13.6"
HERE="$(cd "$(dirname "$0")" && pwd)"
NATIVE_SRC="$(cd "$HERE/../native-token" && pwd)"

API_KEY=""; PROJECT=""; NODE_IP=""; ROOMS=""; LEGACY=""; RESTART_SFU=0; WITH_NATIVE=1; WITH_SFU=1
NATIVE_URL="wss://live.higcp.com/native/lk"
TURN_DOMAIN="turn.higcp.com"; TURN_PORT=5349; WITH_TURN=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --api-key) API_KEY="$2"; shift 2 ;;
        --project) PROJECT="$2"; shift 2 ;;
        --node-ip) NODE_IP="$2"; shift 2 ;;
        --allowed-rooms) ROOMS="$2"; shift 2 ;;
        --native-url) NATIVE_URL="$2"; shift 2 ;;
        --turn-domain) TURN_DOMAIN="$2"; shift 2 ;;
        --turn-port) TURN_PORT="$2"; shift 2 ;;
        --no-turn) WITH_TURN=0; shift ;;
        --restart-sfu) RESTART_SFU=1; shift ;;
        --no-native) WITH_NATIVE=0; shift ;;
        --no-sfu) WITH_SFU=0; shift ;;
        --legacy) LEGACY="$2"; shift 2 ;;
        -h|--help) sed -n '2,48p' "$0"; exit 0 ;;
        *) echo "未知参数 $1" >&2; exit 2 ;;
    esac
done
[[ $EUID -eq 0 ]] || { echo "要用 root 跑：sudo $0" >&2; exit 1; }

say() { echo "==> $*"; }
TS="$(date +%Y%m%d-%H%M%S)"
BAK="/root/lk-install-backup/$TS"   # 迁移前的旧文件（可能含明文密钥），验证完自己删
backup() { install -d -m 700 "$BAK"; cp -a "$1" "$BAK/"; say "已备份 $1 → $BAK/（含明文密钥的话，验证完删掉）"; }
# 装文件：内容变了才写，返回 0 = 有变化
put() {  # put <src> <dst> <mode>
    if [[ -f "$2" ]] && cmp -s "$1" "$2"; then return 1; fi
    install -D -m "$3" -o root -g root "$1" "$2"; return 0
}
# 从 KEY=VALUE 文件里取一项（不 source，防注入）
getkv() { [[ -f "$1" ]] && sed -n "s/^$2=//p" "$1" | head -1 || true; }

# ── 1. 依赖 ─────────────────────────────────────────────────────────────
need=()
for p in python3 curl; do command -v "$p" >/dev/null || need+=("$p"); done
[[ -f /etc/ssl/certs/ca-certificates.crt ]] || need+=(ca-certificates)
if ((${#need[@]})); then say "apt 装 ${need[*]}"; apt-get update -qq; apt-get install -y -qq "${need[@]}"; fi
if [[ ! -x /usr/local/bin/livekit-server ]]; then
    say "装 livekit-server v$LIVEKIT_VERSION"
    arch="$(dpkg --print-architecture)"; arch="${arch/aarch64/arm64}"
    t="$(mktemp -d)"
    curl -fsSL "https://github.com/livekit/livekit/releases/download/v${LIVEKIT_VERSION}/livekit_${LIVEKIT_VERSION}_linux_${arch}.tar.gz" | tar -xz -C "$t"
    install -m 755 "$t/livekit-server" /usr/local/bin/livekit-server; rm -rf "$t"
fi

# ── 2. render.conf（不敏感项）──────────────────────────────────────────
CONF=/etc/livekit/render.conf
install -d -m 755 /etc/livekit
if [[ -z "$API_KEY" ]]; then API_KEY="$(getkv "$CONF" LIVEKIT_API_KEY)"; fi
if [[ -z "$PROJECT" ]]; then PROJECT="$(getkv "$CONF" SECRETS_PROJECT)"; fi
[[ -n "$PROJECT" ]] || { echo "不知道 GCP 项目，首次安装请给 --project" >&2; exit 1; }
# 迁移：旧版签票服务 env 或 config.yaml 的 keys: 段里有 API key
if [[ -z "$API_KEY" ]]; then API_KEY="$(getkv /etc/cc-native-token/token.env LIVEKIT_API_KEY)"; fi
if [[ -z "$API_KEY" && -f /etc/livekit/config.yaml ]]; then
    API_KEY="$(awk '/^keys:/{k=1;next} k&&/^[[:space:]]+[^#[:space:]]/{sub(/^[[:space:]]+/,"");sub(/:.*/,"");print;exit} k&&/^[^[:space:]]/{exit}' /etc/livekit/config.yaml)"
fi
[[ -n "$API_KEY" ]] || { echo "找不到 LiveKit API key，首次安装请给 --api-key" >&2; exit 1; }
t="$(mktemp)"
cat > "$t" <<EOF
# lk-render-secrets 的不敏感配置（infra/lk-hk/install.sh 写）。不含密钥。
SECRETS_PROJECT=$PROJECT
LIVEKIT_API_KEY=$API_KEY
LIVEKIT_API_SECRET_NAME=$(getkv "$CONF" LIVEKIT_API_SECRET_NAME | grep . || echo livekit-api-secret)
CC_NATIVE_SECRET_NAME=$(getkv "$CONF" CC_NATIVE_SECRET_NAME | grep . || echo livekit-native-secret)
CC_NATIVE_DEVICES_NAME=$(getkv "$CONF" CC_NATIVE_DEVICES_NAME | grep . || echo livekit-native-devices)
NATIVE_GROUP=ccnative
EOF
put "$t" "$CONF" 644 && say "写了 $CONF"; rm -f "$t"

# ── 3. 渲染脚本 + 预检（读不到就退出，什么服务都不动）────────────────────
put "$HERE/lk-render-secrets" /usr/local/sbin/lk-render-secrets 755 && say "装了 /usr/local/sbin/lk-render-secrets"
say "预检：用本机服务账号读 Secret Manager"
/usr/local/sbin/lk-render-secrets --check

systemd_changed=0

# ── 4. SFU ──────────────────────────────────────────────────────────────
sfu_changed=0
CFG=/etc/livekit/config.yaml
# turn: 段（内置 TURN）。TLS 由前面的代理型 NLB（Certificate Manager 证书）终结，
# 本机 TURN_PORT 收明文 TURN-over-TCP；下发给客户端的地址固定是 turns:<域名>:443。
TURN_BLOCK_FILE="$(mktemp)"; trap 'rm -f "$TURN_BLOCK_FILE"' EXIT
if ((WITH_TURN)); then
    [[ "$TURN_PORT" =~ ^[0-9]+$ ]] || { echo "--turn-port 要是数字" >&2; exit 2; }
    cat > "$TURN_BLOCK_FILE" <<EOF
# 内置 TURN（TURN/TLS on 443）：给只放 TCP 443、封 UDP 的网络兜底。
# TLS 在代理型 NLB 上终结（证书在 Certificate Manager，自动续期，本机没有证书文件），
# 明文 TURN-over-TCP 转到本机 $TURN_PORT。客户端拿到的是 turns:$TURN_DOMAIN:443?transport=tcp
# （LiveKit 写死 443）和每次进房现签的临时凭据，客户端不用配。见 infra/lk-hk/README.md。
turn:
  enabled: true
  domain: $TURN_DOMAIN
  tls_port: $TURN_PORT
  external_tls: true
EOF
fi
if ((!WITH_SFU)); then
    say "跳过 SFU（--no-sfu）"
elif [[ ! -f "$CFG" ]]; then
    [[ -n "$NODE_IP" ]] || { echo "本机没有 $CFG，首次安装要给 --node-ip <NLB IP>" >&2; exit 1; }
    t="$(mktemp)"; sed "s/__NODE_IP__/$NODE_IP/" "$HERE/config.yaml.tmpl" \
        | python3 -c 'import sys; b=open(sys.argv[1]).read(); sys.stdout.write(sys.stdin.read().replace("__TURN_BLOCK__\n", b))' \
            "$TURN_BLOCK_FILE" > "$t"
    install -m 600 -o root -g root "$t" "$CFG"; rm -f "$t"; sfu_changed=1; say "从模板渲染了 $CFG"
elif grep -q '^keys:' "$CFG" || ! grep -q '^key_file:' "$CFG"; then
    # 迁移：去掉 keys: 段（明文 secret），加 key_file。别的行原样保留。
    backup "$CFG"
    t="$(mktemp)"; chmod 600 "$t"
    python3 - "$CFG" "$t" "$API_KEY" <<'PY'
import re, sys
src, dst, api_key = sys.argv[1:]
out, in_keys, found = [], False, []
for line in open(src):
    if re.match(r"^keys:\s*$", line):
        in_keys = True
        continue
    if in_keys:
        if re.match(r"^\s+\S", line) and not line.lstrip().startswith("#"):
            found.append(line.strip().split(":", 1)[0].strip().strip('"\''))
            continue
        in_keys = False
    if re.match(r"^key_file:", line):
        continue
    out.append(line)
if found and found != [api_key]:
    sys.exit(f"config.yaml 的 keys: 段里是 {found}，跟 render.conf 的 API key 不一致，拒绝迁移")
text = "".join(out).rstrip("\n") + "\n"
text += ("# 密钥由 lk-render-secrets 在 ExecStartPre 渲染（tmpfs，root 0600），见 infra/lk-hk/\n"
         "key_file: /run/livekit/keys.yaml\n")
open(dst, "w").write(text)
PY
    install -m 600 -o root -g root "$t" "$CFG"; rm -f "$t"; sfu_changed=1
    say "迁移了 $CFG：去掉 keys: 段，改用 key_file"
fi
if ((WITH_SFU && WITH_TURN)) && [[ -f "$CFG" ]] && ! grep -q '^turn:' "$CFG"; then
    # 迁移：已有配置没有 turn: 段就追加（已有的不覆盖）
    backup "$CFG"
    t="$(mktemp)"; chmod 600 "$t"
    { sed -e '$a\' "$CFG"; cat "$TURN_BLOCK_FILE"; } > "$t"
    install -m 600 -o root -g root "$t" "$CFG"; rm -f "$t"; sfu_changed=1
    say "给 $CFG 加了 turn: 段（$TURN_DOMAIN，本机明文端口 $TURN_PORT）"
fi
if ((WITH_SFU)) && put "$HERE/livekit-server.service" /etc/systemd/system/livekit-server.service 644; then
    sfu_changed=1; systemd_changed=1; say "装了 livekit-server.service"
fi

# ── 5. 签票服务 ─────────────────────────────────────────────────────────
native_changed=0
if ((WITH_NATIVE)); then
    id ccnative >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ccnative
    install -d -m 700 -o root -g root /etc/cc-native-token
    ENV=/etc/cc-native-token/token.env
    [[ -n "$ROOMS" ]] || ROOMS="$(getkv "$ENV" ALLOWED_ROOMS)"
    [[ -n "$LEGACY" ]] || LEGACY="$(getkv "$ENV" CC_NATIVE_LEGACY)"
    LEGACY="${LEGACY:-on}"
    [[ "$LEGACY" == on || "$LEGACY" == off ]] || { echo "--legacy 只能是 on / off" >&2; exit 2; }
    if grep -qE '^(LIVEKIT_API_SECRET|CC_NATIVE_SECRET|LIVEKIT_API_KEY)=' "$ENV" 2>/dev/null; then
        backup "$ENV"
    fi
    t="$(mktemp)"
    cat > "$t" <<EOF
# cc-native-token 的不敏感配置（infra/lk-hk/install.sh 写）。
# 密钥和 API key 不在这里：启动时渲染到 /run/cc-native-token/secrets.env。
LIVEKIT_NATIVE_URL=$NATIVE_URL
LIVEKIT_ADMIN_URL=http://127.0.0.1:7880
ALLOWED_ROOMS=$ROOMS
LISTEN=127.0.0.1:3001
FIRESTORE_PROJECT=$PROJECT
# 旧共享密钥路径（不带 X-CC-Device）。off = 只认按设备签发。改它用 install.sh --legacy on|off
CC_NATIVE_LEGACY=$LEGACY
EOF
    put "$t" "$ENV" 644 && { native_changed=1; say "写了 $ENV（不含密钥）"; }; rm -f "$t"
    put "$NATIVE_SRC/token_server.py" /opt/cc-native-token/token_server.py 644 && native_changed=1
    if put "$NATIVE_SRC/cc-native-token.service" /etc/systemd/system/cc-native-token.service 644; then
        native_changed=1; systemd_changed=1
    fi
fi

# ── 6. 启服务 ───────────────────────────────────────────────────────────
((systemd_changed)) && systemctl daemon-reload
((WITH_SFU)) && systemctl enable livekit-server >/dev/null 2>&1
if ((!WITH_SFU)); then
    :
elif ! systemctl is-active -q livekit-server; then
    say "启动 livekit-server"; systemctl start livekit-server
elif ((sfu_changed)); then
    if ((RESTART_SFU)); then
        say "重启 livekit-server（排空约 90 秒）"; systemctl restart livekit-server
    else
        say "SFU 的 unit/配置已更新，正在跑的进程还是旧的（内存里的 key 照常可用）。"
        say "挑时间执行：sudo systemctl restart livekit-server   （排空约 90 秒）"
    fi
fi
if ((WITH_NATIVE)); then
    systemctl enable cc-native-token >/dev/null 2>&1
    if ((native_changed)) || ! systemctl is-active -q cc-native-token; then
        say "重启 cc-native-token"; systemctl restart cc-native-token
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        curl -fsS http://127.0.0.1:3001/healthz >/dev/null 2>&1 && break; sleep 1
    done
    printf 'cc-native-token: %s / healthz: %s\n' "$(systemctl is-active cc-native-token)" \
        "$(curl -fsS http://127.0.0.1:3001/healthz 2>/dev/null || echo FAIL)"
fi
printf 'livekit-server: %s\n' "$(systemctl is-active livekit-server)"
[[ -d "$BAK" ]] && say "旧文件备份在 $BAK —— 验证没问题后：sudo rm -rf $BAK"
exit 0
