> **2026-12-09 已拆除**：Chris 定 Bot Voice Client 跟 bot 同机、不做集中语音机，测试环境整台删掉（VM `cc-hub-test`、静态 IP `cc-hub-test-ip`、两条防火墙规则都已删除）。下面是当时的记录；`infra/hub-test/` 的部署脚本保留，要重建照着跑即可。Firestore `config/hub_test` 里的凭据已无用。

# CloseCrab Hub 测试环境（cc-hub-test）

一套和主线（`live.higcp.com`）**完全隔离**的 LiveKit 环境，用来配合 Mac / iOS App 和测试 bot 调 Hub，
调稳了再把主线切过去。目前只有基础设施，Hub 业务代码还没写。

> 主线不受影响：cc-tw 上的 livekit-server / Caddy / 前端 / lk-gemini-agent、hk-jmp 的 Caddy、
> GCLB 和 DNS 都没有改动。两套环境用不同的 API key，凭据互不通用。

## 机器

| 项 | 值 |
|---|---|
| VM | `cc-hub-test`，e2-standard-4，Ubuntu 24.04 LTS，30 GB pd-balanced |
| 项目 / 区域 | `chris-pgp-host` / `asia-east2-c`（跟 hk-jmp 同区） |
| 网络 | `vpc-for-peer` / `default-subnet`（和 cc-tw 所在的 `chrisya-gvnic-net-0` 有 peering） |
| 内网 IP | `10.240.32.9`（cc-tw 直接能连） |
| 外网 IP | `34.92.153.74`，静态地址 `cc-hub-test-ip`（域名靠它，别释放） |
| 网络标签 | `cc-hub-test` |
| SSH | 在 cc-tw 上：`gcloud compute ssh chrisya@cc-hub-test --project chris-pgp-host --zone asia-east2-c --internal-ip` |

**为什么不在 cc-tw 自己的项目里**：`gpu-launchpad-playground` 有 gceenforcer，对公网开放的防火墙规则会被它
几分钟内删掉（审计日志里天天有删除记录），WebRTC 从公网进来的 UDP 根本到不了。主线的媒体入口也因此放在
`chris-pgp-host` 的 hk-jmp 上（规则 `allow-livekit-media`）。测试环境沿用同一个做法，内网仍然通过 peering 和 cc-tw 互通。

## 域名、端口

- 域名：`cc-hub-test.34-92-153-74.sslip.io`（sslip.io 按名字里的 IP 解析，不用改 DNS）
- 证书：Caddy 通过 ACME HTTP-01 自动申请和续期 Let's Encrypt
- 防火墙（只作用于 `cc-hub-test` 标签）：
  - `cc-hub-test-allow-web`：tcp 80（ACME）、443
  - `cc-hub-test-allow-rtc`：tcp 7881（ICE/TCP 兜底）、udp 50000–60000（WebRTC 媒体）
  - 7880（SFU 明文 API）不对公网开放，只能走 `vpc-for-peer-allow-custom` 从 10.0.0.0/8 进

| 路径 | 去哪 |
|---|---|
| `https://<域名>/api/*`、`/native/api/*`、`/healthz` | token 服务 `127.0.0.1:8090` |
| 其他（`wss://<域名>/rtc` 等） | LiveKit 信令 `127.0.0.1:7880` |
| `ws://10.240.32.9:7880` | 内网 agent / bot 直连 SFU |

## Mac / iOS App 怎么连（App 代码不改）

设置页里：

- **取 token 的地址**：`https://cc-hub-test.34-92-153-74.sslip.io`
- **信令地址覆盖**：留空（服务端返回的 `serverUrl` 就是 `wss://cc-hub-test.34-92-153-74.sslip.io`）
- **共享密钥**：Firestore `config/hub_test.native_secret`

房间名单：`config/hub_test.allowed_rooms`（目前是 `hub-test`、`tiemu`），App 会从 `/api/rooms` 拉。

## 服务（都是 systemd、开机自启）

| 服务 | 作用 | 配置 |
|---|---|---|
| `livekit-server` | SFU，v1.13.6（和主线同版本的二进制） | `/etc/cc-hub-test/livekit.yaml`（0640 root:cchub） |
| `cc-hub-token` | `/api/token`、`/api/rooms` | `/opt/cc-hub-test/token_server.py` + `/etc/cc-hub-test/token.env`（0640） |
| `caddy` | TLS + 反代 | `/etc/caddy/Caddyfile` |

两个自家服务都用系统用户 `cchub` 跑。

```bash
# 在 VM 上
sudo systemctl restart livekit-server cc-hub-token
sudo systemctl reload caddy
sudo journalctl -u cc-hub-token -f        # 每个请求一行
sudo journalctl -u livekit-server -o cat -f
```

## token 服务协议

和主线前端 native 入口（`infra/livekit/frontend/lib/native-auth.ts`、`app/api/token`、`app/api/rooms`）兼容：

- `POST /api/token?room=<房间>` → `{serverUrl, roomName, participantName, participantToken}`，token 15 分钟有效
- `GET /api/rooms` → `{rooms:[{name, online, ready, participants}], at}`
- 鉴权：`X-CC-Ts` + `X-CC-Sig = hex(HMAC-SHA256(native_secret, "<scope>:<ts>"))`；
  scope 对 token 是房间名，对 rooms 是 `rooms`；时间戳 ±300 秒
- 和主线不同的地方：**没有免签入口**，每个请求都验签；`/api/avatar/persona/*` 一律 404（App 当作「没设形象图」）

## 凭据

全部在 Firestore **`chris-pgp-host` / database `closecrab` / `config/hub_test`**：
`livekit_api_key`、`livekit_api_secret`、`native_secret`（App 的登录密码），以及域名、IP、房间名单。
不进 git，也不写进任何文件；VM 上的落盘副本只有上面那两个 0640 文件。

## 改配置 / 重装

源码和模板在 `infra/hub-test/`。改完 `token_server.py`、模板，或者改了 Firestore 里的名单 / 密钥，
在 cc-tw 上重跑（幂等）：

```bash
~/CloseCrab/infra/hub-test/install.sh
```

换密钥：改 Firestore `config/hub_test` 里对应字段 → 重跑 `install.sh` → App 里填新密钥。

## 自检

```bash
cd ~/CloseCrab && python3 infra/hub-test/selftest.py
```

测：错密码 403、无签名 401、过期时间戳 401、非白名单房间 400、对密码 200；两个 SDK 参与者经公网 wss 进房间，
一个推 440 Hz 音频、另一个收到，并检查媒体候选走的是 UDP。2026-12-09 建好时和 VM 重启后各跑一遍，全部通过。

## 费用

e2-standard-4 在 asia-east2 按需约 $0.19/小时（约 $137/月，按 gcloud-compute.com 的报价，不是官方价目表），
加上静态外网 IP 和 30 GB 磁盘，每月多几美元。不用的时候可以 `gcloud compute instances stop`，
静态 IP 留着，域名就不变。

## 删掉整套

```bash
P=chris-pgp-host
gcloud compute instances delete cc-hub-test --project $P --zone asia-east2-c
gcloud compute firewall-rules delete cc-hub-test-allow-web cc-hub-test-allow-rtc --project $P
gcloud compute addresses delete cc-hub-test-ip --project $P --region asia-east2
# Firestore config/hub_test 手动删
```

## Hub 语音调用走哪个项目（Chris 12-09 11:3x 定）

Hub 的语音合成（Gemini TTS）和语音识别（Chirp / Gemini）沿用主线口径：**`gpu-launchpad-playground` 的 Vertex AI**（`GOOGLE_CLOUD_PROJECT=gpu-launchpad-playground`）。VM 本身建在 `chris-pgp-host`，那边只记机器、IP、磁盘的费用；API 额度和账单记在 `gpu-launchpad-playground`。Hub 上线前要给 VM 的服务账号在 `gpu-launchpad-playground` 授 Vertex AI User（或用现有 SA key），这一步写 Hub 时做。
