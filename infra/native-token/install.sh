#!/usr/bin/env bash
# 在 cc-tw 上跑：从 Firestore config/livekit 取凭据，渲染 env，推到 LiveKit 专机（lk-hk）装好 cc-native-token。
# 幂等，可反复跑（改了 token_server.py / 名单 / 密钥后重跑即可）。
# 凭据只经过 0700 临时目录 → scp → 远端 root 0600 文件，不落 git、不上命令行参数。
#
# 只装服务，不碰 Caddy。Caddy 那段见同目录 Caddyfile.native-token.snippet。
#
# 用法: infra/native-token/install.sh [ssh-host，默认 lk-hk（~/.ssh/config 里走 IAP 的别名）]
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
HOST="${1:-lk-hk}"
# 回给 App 的信令地址。不是密钥，Firestore 里也没有这一项，所以写在这里。
NATIVE_URL="wss://live.higcp.com/native/lk"

TMP="$(mktemp -d)"; chmod 700 "$TMP"; trap 'rm -rf "$TMP"' EXIT

# 1. 渲染 env（显式 project/database，见 closecrab.constants）
( cd "$REPO" && NATIVE_URL="$NATIVE_URL" python3 - "$TMP/token.env" <<'EOF'
import os, sys
from google.cloud import firestore
from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
c = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE) \
    .collection("config").document("livekit").get().to_dict()
rooms = c["allowed_rooms"]
if isinstance(rooms, list):
    rooms = ",".join(rooms)
for k in ("api_key", "api_secret", "native_secret"):
    if not c.get(k):
        sys.exit(f"config/livekit.{k} 为空，拒绝渲染")
# 轮换期：native_secret_previous 里的旧值（可逗号分隔多把）一并放行，等所有设备换完再从 Firestore 删掉它。
native = ",".join([c["native_secret"]] + [s.strip() for s in (c.get("native_secret_previous") or "").split(",") if s.strip()])
with open(sys.argv[1], "w") as f:
    f.write(
        f"LIVEKIT_API_KEY={c['api_key']}\n"
        f"LIVEKIT_API_SECRET={c['api_secret']}\n"
        f"CC_NATIVE_SECRET={native}\n"
        f"LIVEKIT_NATIVE_URL={os.environ['NATIVE_URL']}\n"
        f"LIVEKIT_ADMIN_URL=http://127.0.0.1:7880\n"
        f"ALLOWED_ROOMS={rooms}\n"
        f"LISTEN=127.0.0.1:3001\n")
EOF
) 2> >(grep -v -i "FutureWarning\|warnings.warn" >&2)
chmod 600 "$TMP/token.env"
cp "$HERE/token_server.py" "$HERE/cc-native-token.service" "$TMP/"

# 2. 推到远端 0700 临时目录
RTMP="$(ssh "$HOST" 'mktemp -d')"
scp -q "$TMP"/token.env "$TMP"/token_server.py "$TMP"/cc-native-token.service "$HOST:$RTMP/"

# 3. 远端安装
ssh "$HOST" "sudo RTMP='$RTMP' bash -s" <<'EOF'
set -euo pipefail
id ccnative >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ccnative
install -d -m 700 -o root -g root /etc/cc-native-token
install -d -m 755 /opt/cc-native-token
install -m 600 -o root -g root "$RTMP/token.env" /etc/cc-native-token/token.env
install -m 644 "$RTMP/token_server.py" /opt/cc-native-token/token_server.py
install -m 644 "$RTMP/cc-native-token.service" /etc/systemd/system/cc-native-token.service
rm -rf "$RTMP"
systemctl daemon-reload
systemctl enable cc-native-token >/dev/null 2>&1
systemctl restart cc-native-token
sleep 1
systemctl is-active cc-native-token
systemctl is-enabled cc-native-token
curl -fsS http://127.0.0.1:3001/healthz; echo
EOF
