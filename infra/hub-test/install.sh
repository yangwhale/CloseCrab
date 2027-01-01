#!/usr/bin/env bash
# 在 cc-tw 上跑：从 Firestore config/hub_test 取凭据，渲染配置，推到 cc-hub-test 并装好三个服务。
# 幂等，可反复跑（改了 token_server.py / 名单 / 配置后重跑即可）。
# 凭据只经过 0700 临时目录 → scp → 远端 0600 文件，不落 git、不上命令行参数。
#
# 用法: infra/hub-test/install.sh
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
VM="${HUB_TEST_VM:-cc-hub-test}"
# 项目不写死（公开仓库）：HUB_TEST_PROJECT，缺省跟 Firestore 同一个项目
source "$REPO/scripts/gcp-env.sh"
PROJECT="${HUB_TEST_PROJECT:-$(gcp_env firestore_project)}" || exit 1
ZONE="${HUB_TEST_ZONE:-asia-east2-c}"
SSH=(gcloud compute ssh "$USER@$VM" --project "$PROJECT" --zone "$ZONE" --internal-ip --quiet)
SCP=(gcloud compute scp --project "$PROJECT" --zone "$ZONE" --internal-ip --quiet)

TMP="$(mktemp -d)"; chmod 700 "$TMP"; trap 'rm -rf "$TMP"' EXIT

# 1. 渲染（显式 project/database，见 closecrab.constants）
( cd "$REPO" && python3 - "$HERE" "$TMP" <<'EOF'
import sys, pathlib
from google.cloud import firestore
from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
here, out = map(pathlib.Path, sys.argv[1:])
c = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE) \
    .collection("config").document("hub_test").get().to_dict()
sub = lambda s: (s.replace("__DOMAIN__", c["domain"])
                  .replace("__API_KEY__", c["livekit_api_key"])
                  .replace("__API_SECRET__", c["livekit_api_secret"]))
(out / "Caddyfile").write_text(sub((here / "Caddyfile.tmpl").read_text()))
(out / "livekit.yaml").write_text(sub((here / "livekit.yaml.tmpl").read_text()))
(out / "token.env").write_text(
    f"LIVEKIT_API_KEY={c['livekit_api_key']}\n"
    f"LIVEKIT_API_SECRET={c['livekit_api_secret']}\n"
    f"CC_NATIVE_SECRET={c['native_secret']}\n"
    f"LIVEKIT_URL={c['livekit_url']}\n"
    f"LIVEKIT_ADMIN_URL=http://127.0.0.1:7880\n"
    f"ALLOWED_ROOMS={','.join(c['allowed_rooms'])}\n")
EOF
) 2> >(grep -v -i "FutureWarning\|warnings.warn" >&2)
chmod 600 "$TMP"/*

# 2. 推文件（livekit-server 二进制直接用本机这份，版本跟主线一致）
cp "$HERE"/token_server.py "$HERE"/*.service "$TMP"/
cp /usr/local/bin/livekit-server "$TMP"/
"${SCP[@]}" "$TMP"/* "$USER@$VM:/tmp/" >/dev/null

# 3. 远端安装
"${SSH[@]}" --command 'sudo bash -s' <<'EOF'
set -euo pipefail
if ! command -v caddy >/dev/null; then
  apt-get update -qq
  apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gpg >/dev/null
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -qq && apt-get install -y -qq caddy >/dev/null
fi
id cchub >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin cchub
install -d -m 750 -o root -g cchub /etc/cc-hub-test
install -d -m 755 /opt/cc-hub-test
install -m 640 -o root -g cchub /tmp/livekit.yaml /etc/cc-hub-test/livekit.yaml
install -m 640 -o root -g cchub /tmp/token.env /etc/cc-hub-test/token.env
install -m 644 /tmp/token_server.py /opt/cc-hub-test/token_server.py
install -m 755 /tmp/livekit-server /usr/local/bin/livekit-server
install -m 644 /tmp/Caddyfile /etc/caddy/Caddyfile
install -m 644 /tmp/livekit-server.service /tmp/cc-hub-token.service /etc/systemd/system/
rm -f /tmp/livekit.yaml /tmp/token.env /tmp/Caddyfile /tmp/token_server.py /tmp/livekit-server /tmp/*.service
systemctl daemon-reload
systemctl enable --now livekit-server cc-hub-token caddy >/dev/null 2>&1
systemctl restart livekit-server cc-hub-token
systemctl reload caddy || systemctl restart caddy
sleep 2
systemctl is-active livekit-server cc-hub-token caddy
systemctl is-enabled livekit-server cc-hub-token caddy
EOF
