# 全栈部署

在用的组件怎么装、装在哪、装完怎么验。仓库职责与依赖关系见 [`stack-overview.md`](stack-overview.md)。
只起一个聊天 bot 的最短路径见 [`quick-start.md`](quick-start.md)；想在一台 Mac 上一次起全套，见 [`local-mac-stack.md`](local-mac-stack.md)。

> 语音助手（livekit-gemini-agent）、数字人控制面和 GPU worker 的部署步骤随组件一起归档了，
> 需要恢复时见 [`ARCHIVED.md`](ARCHIVED.md) 的「配套仓库与服务」一节。

---

## 一、放哪儿

| 组件 | 机器 | 为什么 |
|---|---|---|
| CloseCrab bot | 一机一 bot（VM / Pod / 工作站） | 每个 bot 独立进程、独立 Claude Code 环境 |
| LiveKit SFU ＋ 签票服务 | 独立的小机器 | 媒体转发，**所有 App 和 bot 都连它**；跟 bot 分开，bot 机器重启不影响别的 bot 的房间 |
| App | 用户自己的 iPhone / Mac | Xcode 编译签名，没有上架 |

---

## 二、装：按依赖顺序

### 1. LiveKit SFU ＋ 签票服务

凭据分两处放：

- **不敏感的**（SFU 地址、API key、允许的房间）放 Firestore 主库的 `config/livekit`；
- **两把密钥**放 Secret Manager：`livekit-api-secret`（签进房 JWT，bot 和 SFU 都要读）、`livekit-native-secret`（App 取票的共享密钥，只有签票服务读）。
  统一经 `closecrab/infra/secrets.py` 读，读不到不回退 Firestore。

**自建环境（通用）**：按组件装 SFU 和反代，见 [`voice-deploy-quickstart.md`](voice-deploy-quickstart.md)。

```bash
./deploy.sh --voice --voice-component sfu,caddy --voice-frontend-domain <你的域名>
scripts/install-livekit.sh --check                              # 体检，不碰二进制
scripts/install-livekit.sh --component sfu --refresh-templates  # 只重渲染配置
```

**作者生产环境的做法**（供参考）：SFU 和签票服务装在一台专机上，机器启动时用本机服务账号从 Secret Manager 现拉密钥到 `/run`（tmpfs），
`/etc` 下没有明文密钥。换机器只需：

```bash
# 1. 给新机器的服务账号开两个 secret 的读权限
for s in livekit-api-secret livekit-native-secret; do
  gcloud secrets add-iam-policy-binding $s --project <项目> \
    --member serviceAccount:<服务账号> --role roles/secretmanager.secretAccessor
done
# 2. 在新机器本机跑安装脚本（幂等；首次安装 --api-key 和 --project 必填）
sudo infra/lk-hk/install.sh --api-key <LiveKit API key> --project <项目> --node-ip <负载均衡 IP>
```

负载均衡、TURN/TLS 443、按设备签发等网络和鉴权细节见 `infra/lk-hk/README.md`。那份是具体环境的实录，照搬前要换成你自己的域名和网段。

### 2. CloseCrab bot

```bash
git clone https://github.com/yangwhale/CloseCrab.git && cd CloseCrab
cp .env.example .env              # FIRESTORE_PROJECT / FIRESTORE_DATABASE
./deploy.sh                       # 完整安装；要让 bot 进 LiveKit 房间加 --voice（--voice 必须配 --voice-component，见 ./deploy.sh --help）
scripts/launcher.sh start <bot>   # 后台起 run.sh（带自动重启）
```

要让某个 bot 出现在 App 里：在飞书里对它发 `/lkon`，或者 `python3 scripts/config-manage.py set <bot> channels.livekit.enabled true` 再重启。
bot 进房后会把自己登记进 Firestore 的 `livekit` 库，签票服务据此把它列进 App 的房间列表。

退出码约定见 [`quick-start.md`](quick-start.md#退出码)（`0` 算异常是故意的）。

### 3. iOS / macOS 客户端

```bash
git clone https://github.com/yangwhale/agent-starter-swift.git
# Xcode 打开，Signing 里选自己的 Team；macOS 目标必须保留 entitlements 里这两条：
#   com.apple.security.network.client
#   com.apple.security.device.audio-input
# 缺了能编译能签名，但跑起来连不上也听不见，而且不会有像样的报错
```

---

## 三、不能省的配置

| 配置 | 省了会怎样 |
|---|---|
| Secret Manager 上的读权限 | bot 读不到 `livekit-api-secret` 就不进房，App 里看不到它（`bot.log` 里有「api_secret 读不到」） |
| macOS entitlements 那两条 | App 跑起来连不上、听不见，**而且没有像样的报错** |
| bot 的 TTS 音色 | 没配就直接报错、不出声（不做静默兜底）。按 bot 配在 `bots/{name}.tts.voice`，全局默认在 `config/global.tts` |

---

## 四、验

```bash
scripts/closecrab-smoke-test.sh <bot> --json --actions   # bot 体检
scripts/install-livekit.sh --check                       # SFU 那台（自建环境）
python3 scripts/app-livekit-e2e.py                       # App ⇄ bot 端到端冒烟：真 SFU、独立测试房间，不进任何 bot 的房间（场景见 --help）
```

---

## 五、跟上游

```bash
# agent-starter-swift
git fetch upstream && git log --oneline upstream/main..HEAD   # 看漂了多少
```

`livekit-agents` 是**纯依赖不 fork** —— 直接升版本号；升级流程和锁文件见 [`requirements/README.md`](../requirements/README.md)。
App 用的 LiveKit Swift SDK 是单独的 fork，升级步骤在 App 仓库的 `docs/livekit-sdk-upgrade.md`。
