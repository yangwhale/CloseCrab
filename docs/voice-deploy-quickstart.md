# LiveKit SFU 部署 Quickstart（自建环境）

> **2027-01-02 起本文只剩 SFU ＋ 反代那部分。** 原来的主体 ——「从零部署一个带 `/voice` 的飞书 bot」
> （`config-manage.py set-livekit`、`install-livekit.sh` 的 `frontend` / `agent` 组件、
> `voice-healthcheck.sh`、浏览器点链接通话）—— 随浏览器 `/voice` 一起归档了，
> 取回见 [`ARCHIVED.md`](ARCHIVED.md)「浏览器语音部署工具 ＋ Live2D 素材」。

> **生产上的 SFU 和 App 签票服务不照本文装**：它们在 LiveKit 专机上，由
> [`infra/lk-hk/install.sh`](../infra/lk-hk/install.sh) 在那台机器本机装，见
> [`infra/lk-hk/README.md`](../infra/lk-hk/README.md)。本文是自建单机 / 实验环境用的
> `scripts/install-livekit.sh`（`config.yaml` 里写明文 `keys:`）。

现在的语音怎么跑：CloseCrab App 经 LiveKit 房间跟 bot 通话（bot 进程内的 `closecrab/livekit/room.py`，
按 `bots/{name}.channels.livekit` 开关连房间），飞书语音消息在 Channel 层做 STT
（`closecrab/speech/stt.py`），TTS 走 `closecrab/speech/tts_config.py`。SFU 是 App 这条路的传输。

---

## 前提条件

### 1. GCP 项目 + Firestore + Secret Manager

```bash
export PROJECT=<your-gcp-project>
gcloud services enable firestore.googleapis.com secretmanager.googleapis.com --project=$PROJECT
```

`install-livekit.sh` 用 gcloud 的 token 走 REST 读写 Firestore `config/livekit`（url / api_key）
和 Secret Manager（`livekit-api-secret` / `livekit-native-secret`），项目 / 库取自环境变量
`FIRESTORE_PROJECT` / `FIRESTORE_DATABASE`（有 `.env` 就 source 它）。跑脚本的身份要能写这两处。

### 2. GCP 防火墙

LiveKit 的 RTC 端口范围必须放开，否则客户端会回退 TCP（体验差）：

```bash
# Caddy + LiveKit signaling / RTC TCP
gcloud compute firewall-rules create allow-voice-tcp \
    --network=default --action=ALLOW --direction=INGRESS \
    --source-ranges=0.0.0.0/0 --rules=tcp:80,tcp:443,tcp:7881 \
    --project=$PROJECT

# LiveKit RTC UDP 端口范围
gcloud compute firewall-rules create allow-voice-rtc-udp \
    --network=default --action=ALLOW --direction=INGRESS \
    --source-ranges=0.0.0.0/0 --rules=udp:50000-60000 \
    --project=$PROJECT
```

---

## 安装

```bash
# SFU + 反代（媒体落地的那台机器）
./scripts/install-livekit.sh --component sfu,caddy --frontend-domain live.example.com

# 或经 deploy.sh（参数原样转给 install-livekit.sh）
./deploy.sh --voice --voice-component sfu,caddy --voice-frontend-domain live.example.com
```

`sfu` 组件生成 API key / secret 并发布（key → Firestore `config/livekit`，secret → Secret Manager），
顺带确保 App 签票用的 native 共享密钥在 Secret Manager 里有一份（没有就生成，有就复用）。
`caddy` 装的是 drop-in 片段，不碰主 Caddyfile。完整参数 `./scripts/install-livekit.sh --help`，
各文件的说明见 [`infra/livekit/README.md`](../infra/livekit/README.md)。

---

## 维护操作

```bash
# 体检（只看不改，退出码 0=全绿；不带 --component 就全查 sfu,caddy）
./scripts/install-livekit.sh --check

# 升级 LiveKit Server（版本不同才重装二进制，装完重启 livekit-server）
LIVEKIT_VERSION=v1.13.6 ./scripts/install-livekit.sh --component sfu

# 轮换 API key/secret（密钥泄漏时）；之后重启所有连这台 SFU 的 bot
./scripts/install-livekit.sh --component sfu --rotate-keys

# 换 App 的 native 共享密钥：所有已装的 App 立刻 401，要挨台设备重填，所以不跟 --rotate-keys 走
./scripts/install-livekit.sh --component sfu --rotate-native-secret

# 改了模板：只重渲染配置 / unit / Caddy 片段，不重装二进制、不动 key
./scripts/install-livekit.sh --component sfu,caddy --refresh-templates --frontend-domain live.example.com
sudo systemctl restart livekit-server

# 卸载（停服务 + 删 unit + 删二进制；config.yaml 和云端的 key / secret 不动）
./scripts/install-livekit.sh --component sfu,caddy --uninstall
```

### 清理 Phase 1 PoC 残留（旧机器）

如果机器上有 `livekit-agent.service`（Phase 1 PoC 阶段的独立 LLM agent），跑：

```bash
./scripts/cleanup-livekit-poc.sh                     # 仅停 service, 保留 ~/livekit-agent/ 源码
./scripts/cleanup-livekit-poc.sh --remove-source     # 连源码也删
```
