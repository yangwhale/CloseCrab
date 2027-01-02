# CloseCrab

<p align="right">
  <a href="README.md"><img src="https://img.shields.io/badge/lang-中文-DE2910?style=flat-square" alt="中文"/></a>
  <a href="README.en.md"><img src="https://img.shields.io/badge/lang-English-1A73E8?style=flat-square" alt="English"/></a>
  <a href="https://github.com/yangwhale/CloseCrab/actions/workflows/ci.yml"><img src="https://github.com/yangwhale/CloseCrab/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-5F6368?style=flat-square" alt="License"/></a>
</p>

<p align="center">
  <img src="crab-with-claude-code-inside.png" alt="CloseCrab" width="520"/>
</p>

<p align="center"><b>把 Claude Code 这类 Agent CLI 变成 7×24 在线的助理：<br/>
在飞书、Discord、钉钉里给它发消息，或者在自己的 iPhone / Mac App 里按住说话 —— 它在你的机器上真的动手干活。</b></p>

<!-- screenshot: hero-app-and-feishu —— 左边 iPhone App 聊天页、右边飞书里同一个 bot 的进度卡片，拼成一张横图 -->

CloseCrab 不重新实现 agent。它直接驱动官方 CLI 进程（Claude Code、Gemini CLI、Antigravity CLI、OpenClaw、
Kilo Code、DeepSeek Harness……），自己只负责「消息怎么进来、结果怎么回去、bot 之间怎么配合」。
所以上游生态里的 skill、MCP server、插件装上就能用，CLI 一升级新能力就到手。

---

## 它能做什么

| | 能力 | 一句话 |
|---|---|---|
| 💬 | **多平台聊天 bot** | 飞书 / Lark（功能最全）、Discord 文字频道、钉钉，外加一个自建 HTTP 入口。流式进度卡、计划审批卡、表情快捷表态、`/status` `/sessions` 等命令、一句「停」就急刹车 |
| 📱 | **手机和 Mac App 里对话** | 配套的 iOS / macOS App（[agent-starter-swift](https://github.com/yangwhale/agent-starter-swift)）：打字或按住说话，回复可以听，能暂停、快进、重播；一个 bot 一个房间，侧栏切换；图片文件双向发 |
| 🎙️ | **语音进、语音出** | 聊天平台里发语音消息会先转写再交给 agent，回复可附带语音；App 里走 LiveKit 实时音频 |
| 🤝 | **多个 bot 协作** | Leader / Teammate 角色，群里 @ 派活；bot 之间走 Firestore 收件箱实时投递；多阶段任务协议把「中间进度」和「最终交接」分开，不白烧 token |
| ⏰ | **定时和盯梢** | `cron-tool` 到点叫醒某个 bot；`watch-task` 定期派一个小模型去看长跑任务，没变化就不出声，有进展才汇报，跑完自动交接 |
| 🔄 | **7 种 worker 可换** | `claude` `gemini` `agy` `jetski` `openclaw` `kilo` `dsh` —— 改一条配置、重启 bot 就换了「大脑」，通道、身份、团队角色不变 |

每一项的细节和截图见 **[功能展示](docs/features.md)**。

---

## 架构

```mermaid
flowchart LR
    subgraph ENTRY["入口"]
        FS_CHAT["飞书 / Lark"]
        DC["Discord 文字"]
        DT["钉钉"]
        WEB["web（HTTP）"]
        APP["iOS / Mac App"]
    end

    APP <-->|"文字 · 按住说话 · 回复音频"| SFU["LiveKit SFU"]

    subgraph BOT["一个 bot ＝ 一个进程（run.sh 看护）"]
        CH["通道适配<br/>UnifiedMessage"]
        APPCH["App 通道<br/>＋ 语音输出"]
        CORE["BotCore<br/>路由 · 会话 · 日志 · 急刹车"]
        SPEECH["STT / TTS"]
        WK["Worker"]
    end

    FS_CHAT --> CH
    DC --> CH
    DT --> CH
    WEB --> CH
    SFU <--> APPCH
    CH --> CORE
    APPCH --> CORE
    CORE <--> SPEECH
    CORE --> WK
    WK <-->|"stdio / socketpair / HTTP"| CLI["Agent CLI<br/>Claude Code · Gemini CLI · agy · ..."]
    CLI --> TOOLS["Skills · MCP · Shell"]

    CORE <--> DB[("Firestore<br/>配置 · 日志 · 收件箱 · 定时任务")]
    CRON["cron-daemon<br/>定时 · 盯梢"] --> DB
    OTHER["其他 bot"] <--> DB
```

- **一个 bot 一个进程**，由 `run.sh` 按退出码决定要不要重启（`/restart` 走 42、配置错误走 1 不重启……，见 [退出码](docs/quick-start.md#退出码)）。
- **配置全在 Firestore**：机器上的 `.env` 只有 `FIRESTORE_PROJECT` 和 `FIRESTORE_DATABASE` 两行，平台凭据、模型、白名单、团队角色都在 `bots/{name}` 文档里，用 `scripts/config-manage.py` 改。
- **worker 是可插拔的**：Claude Code 走 Unix socketpair 上的 stream-JSON；Gemini CLI / agy / jetski / OpenClaw 走 ACP（JSON-RPC over NDJSON）；Kilo 走 HTTP + SSE；DeepSeek Harness 走 stdio JSON-RPC。
- 代码结构、分层和搬家计划见 [docs/architecture.md](docs/architecture.md)。

---

## 快速开始

最短路径：GCP 项目（Vertex AI + Firestore）→ `./deploy.sh` → 建一个飞书或 Discord 应用 → `config-manage.py create` → `launcher.sh start`。

```bash
git clone https://github.com/yangwhale/CloseCrab.git && cd CloseCrab
cp .env.example .env            # 填 FIRESTORE_PROJECT / FIRESTORE_DATABASE
./deploy.sh                     # 交互式；会改动本机的 Claude Code 环境，先读 Quick Start 里的说明
python3 scripts/config-manage.py create mybot --channel host \
    --app-id cli_xxx --app-secret xxx --allowed-open-ids ou_xxx
scripts/launcher.sh start mybot
```

**每一步的前提、参数和排障见 [docs/quick-start.md](docs/quick-start.md)**。
只想在 Mac 上试一下 App，不碰云端 Firestore：看 [本地一键版](docs/local-mac-stack.md)。

---

## 优点

- **不造 agent，只接 agent。** 直接驱动官方 CLI，skill / MCP / 插件零适配；同一套通道、团队、定时能力在 7 种 worker 上通用。
- **为「一直开着」设计。** 进程看护和退出码约定、开机自启（Linux `@reboot` / macOS LaunchAgent）、启动时读不到 Firestore 会退避重试、部署后有体检脚本。
- **省 token 是一等需求。** 只通知不推理的消息不触发 turn；盯梢用小模型探针，没变化就静默；多阶段任务只有最后一步才让主 bot 推理一次。
- **一处改配置，多机多 bot 生效。** Firestore 当控制面，不用挨台机器 ssh 改文件；`/status`、`session-status.py`、`prompt-audit.py` 能看到每个 bot 的模型、用量和冷启动 token 账。
- **工程上有护栏。** pytest + ruff + CI、依赖全部锁版本、提交前扫描凭据和内网信息、App 跨端接口有带版本号的契约正本和对拍测试。

## 已知局限

写实，部署前请看完：

- **离不开 Google Cloud。** Firestore 是硬依赖（配置、日志、收件箱、定时任务都在里面），没有别的存储后端可选。
  `deploy.sh` 生成的 Claude Code 配置默认走 **Vertex AI**（`CLAUDE_CODE_USE_VERTEX=1`），直连 Anthropic API 要自己改 `~/.claude/settings.json`。
  语音转写和合成用的是 Google Cloud Speech / Gemini。本地一键版用 Firestore 模拟器，但语音仍要 gcloud 凭据。
- **依赖上游 CLI 的行为。** CloseCrab 的能力上限就是所驱动 CLI 的上限；CLI 改协议或出回归（比如 Claude Code 某些版本的上下文窗口问题），worker 得跟着改。升级 CLI 前建议先拿一个非主力 bot 试。
- **实时语音只走 LiveKit ＋ 自家 App。** 聊天平台里只有「发一段语音、回一段语音」，没有实时通话。
  App 要自己用 Xcode 编译签名（没有上架），服务端要自建 LiveKit SFU 和签票服务；目前只有作者自己那套的部署实录，**通用的自建教程还没写**。
- **部署会接管这台机器的 Claude Code 环境。** `deploy.sh` 会覆盖 `~/.claude/settings.json`、把仓库的 `CLAUDE.md` 软链到 `~/.claude/CLAUDE.md`、装 skill 和几个 CLI、加一条开机自启，还会用 `sudo apt-get` 装系统包。请用**专门的 Linux 用户或专门的机器**。
- **没有沙箱，多用户不等于多租户。** agent 的权限就是运行它的那个系统用户的权限；同一个 bot 的不同用户共享文件系统。能写 Firestore 的人就能给任意 bot 投递指令。
- **中文和飞书优先。** 代码注释、日志、大部分文档是中文；飞书的功能最全，钉钉只有文字；`cron-tool` 的时区只支持 `Asia/Hong_Kong` 和 `UTC`。
- **单人维护、迭代快。** 配置字段和命令会变（例如 2027-01-01 主通道从 `feishu` 改名 `host`，旧名仍兼容）；不同 worker 的能力并不对等；切 worker 要重启 bot；只用 App 的 bot 目前也要填一组占位的飞书凭据。

## 安全须知

**这个项目的本质是「把聊天消息变成你机器上的 shell 命令」。**

- 白名单为空 ＝ **拒绝所有人**；要对所有人开放必须显式写 `allow_all: true`。飞书 / 钉钉用 `channels.<通道>.allowed_open_ids`，Discord 用顶层 `allowed_user_ids`。
- agent 会读网页、PDF、别人发来的消息，这些内容里可能藏着指令（prompt injection）。别让它在能碰生产凭据的机器上处理不可信输入。
- 平台 token 存在 Firestore，不进 git；给 Firestore 配好 IAM。
- 漏洞报告见 [SECURITY.md](SECURITY.md)。

---

## 文档

| 想做什么 | 看这里 |
|---|---|
| 从零起一个 bot | [Quick Start](docs/quick-start.md) |
| 看它都能干什么 | [功能展示](docs/features.md) |
| 在 Mac 上一键跑一整套（不连云端 Firestore） | [本地一键版](docs/local-mac-stack.md) |
| 在用的几个仓库怎么拼在一起、各自怎么跑测试 | [全栈总览](docs/stack-overview.md) |
| 全套部署（bot ＋ LiveKit SFU ＋ 签票服务 ＋ App） | [全栈部署](docs/stack-deploy.md) |
| 配置项、平台细节、故障排查 | [完整参考](docs/full-reference.md) |
| 代码结构与分层 | [架构](docs/architecture.md) |
| App 和服务端之间的接口 | [LiveKit 跨端契约](docs/livekit-cross-end-contract.md)（正本 [`contracts/app-livekit.v1.json`](contracts/app-livekit.v1.json)） |
| 定时任务与盯梢 | [Timeline 设计](docs/task-scheduler-design.md) |
| bot 之间的多阶段任务 | [Inbox 任务协议](docs/inbox-task-protocol.md) · [汇报经理](docs/manager-pattern.md) |
| 各 worker 的部署 | [OpenClaw](docs/openclaw-deploy-quickstart.md) · [DeepSeek Harness](docs/dsh-worker-deploy.md) · [Kilo 设计](docs/kilo-worker-design.md) |
| 自建 LiveKit SFU | [SFU 部署速查](docs/voice-deploy-quickstart.md) |
| 跑测试、CI | [测试](docs/testing.md) · [CI 与本地复现](docs/ci.md) |
| 已经停用的功能（Zello、Discord 语音、浏览器语音通话、数字人、Live2D） | [归档登记](docs/ARCHIVED.md) |

## 参与贡献

见 [CONTRIBUTING.md](CONTRIBUTING.md) 和 [行为准则](CODE_OF_CONDUCT.md)。

## License

Copyright 2025-2026 Chris Yang (yangwhale). [Apache License 2.0](LICENSE)。
配套 App 是另一个仓库，许可以那边为准（其中个别文件来自非商用许可的第三方作品，见该仓库 README）。
