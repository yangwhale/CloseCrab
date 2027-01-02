# Quick Start —— 从零起一个 bot

目标：在一台 Linux 机器上跑起一个**飞书**（或 Discord / 钉钉）里能对话的 bot，worker 用 Claude Code。
想先在 Mac 上试 App、不碰云端 Firestore，直接看 [本地一键版](local-mac-stack.md)。

本页每条 CloseCrab 命令都对照过仓库里的脚本；`gcloud` 命令是 Google Cloud 的标准用法。
标了 **（待核）** 的地方是没在干净环境里走过、或者取决于外部平台当前界面的，照做时请留意。

---

## 0. 先看清它会对机器做什么

`./deploy.sh` 是为「这台机器专门跑 bot」设计的，它会：

- 安装 Claude Code CLI（官方安装脚本，失败回退 npm）、Gemini CLI、OpenClaw、Kilo CLI、DeepSeek Harness（装不上的会跳过）、gcsfuse、bubblewrap；缺 Node.js 20+ 时从 NodeSource 装 22
- 用 `sudo apt-get` 装系统包；Ubuntu 24.04+ 上还会放开 AppArmor 对非特权 user namespace 的限制（bwrap 沙箱需要）
- **覆盖 `~/.claude/settings.json`**（模板 `config/settings.json`），并把仓库的 `CLAUDE.md` **软链到 `~/.claude/CLAUDE.md`**
- 把 `config/skill-allowlist.txt` 里放行的 skill 拷进 `~/.claude/skills/`
- 把你输入的 API key 写进 `~/.zshenv`，**并回写到 Firestore `config/secrets`**，方便下一台机器自动拉取
- 加一条开机自启（Linux：crontab `@reboot`；macOS：LaunchAgent）

所以：**用一个专门的 Linux 用户，或者一台专门的机器。** 别在你日常用 Claude Code 的账号上跑。

## 1. 准备

| 需要 | 说明 |
|---|---|
| Linux 机器 | Debian / Ubuntu（脚本用 `apt-get`）。macOS 也能跑，但部分步骤会跳过。要有 `sudo` |
| Python 3 | CI 和生产用的是 **3.12**。3.13+ 上语音相关模块需要额外装 `audioop-lts`（标准库移除了 `audioop`） |
| gcloud CLI | 已安装并能登录 |
| GCP 项目 | 开了计费，要用 Vertex AI 和 Firestore |
| 一个聊天平台应用 | 飞书 / Lark、Discord、钉钉 三选一，第 5 步再建也行 |

## 2. 准备 GCP：Vertex AI + Firestore

```bash
PROJECT=<你的项目 ID>

gcloud auth login
gcloud auth application-default login          # bot 和 Claude Code 都用 ADC
gcloud config set project $PROJECT
gcloud services enable aiplatform.googleapis.com firestore.googleapis.com --project=$PROJECT

# 建一个 Firestore（Native 模式）数据库。库名随意，下面 .env 里填同一个
gcloud firestore databases create --database=closecrab \
    --location=<离你近的区域> --type=firestore-native --project=$PROJECT
```

然后：

1. **在 Vertex AI Model Garden 里启用 Claude 模型**（控制台操作，首次要接受条款）。
   要启用哪些：bot 没设模型时默认用 `claude-opus-4-7@default`（`closecrab/infra/config_store.py`）；
   settings 模板里的小模型是 `claude-haiku-4-5@20251001`（`config/settings.json`）；`watch-task` 探针默认 haiku 档。
   想用别的，建好 bot 后用 `config-manage.py set-model` 换（第 6 步）。**（待核：Model Garden 当前的启用流程与可用模型以控制台为准）**
2. **权限**：跑 bot 的身份（你的账号或 VM 的服务账号）需要 Firestore 读写（`roles/datastore.user`）和调用 Vertex AI（`roles/aiplatform.user`）。
   GCE 上用服务账号时，VM 要带 `cloud-platform` scope。

## 3. 克隆、填 `.env`

```bash
git clone https://github.com/yangwhale/CloseCrab.git && cd CloseCrab
cp .env.example .env
```

`.env` 只有两行，改成你的值：

```ini
FIRESTORE_PROJECT=<你的项目 ID>
FIRESTORE_DATABASE=closecrab
```

其它配置都不放在这里 —— 平台凭据、模型、白名单都在 Firestore `bots/{name}` 文档里。
（也可以不建 `.env`，先 `export FIRESTORE_PROJECT=... FIRESTORE_DATABASE=...` 再跑 deploy，它会替你生成。）

## 4. 部署

```bash
./deploy.sh              # 完整安装 = Claude Code 环境 + Skills + Bot 依赖
```

它会逐个检查这些变量，缺的会提示你输入，**直接回车就是跳过**：

| 变量 | 要不要 | 用途 |
|---|---|---|
| `ANTHROPIC_VERTEX_PROJECT_ID` | **必填** | Claude Code 通过 Vertex AI 调 Claude 用的项目，一般就是上面的项目 |
| `GEMINI_API_KEY` | 可选 | Gemini CLI worker |
| `LITELLM_KEY` | 可选 | DeepSeek Harness（`dsh`）worker 经 LiteLLM 网关取模型 |
| `GCS_BUCKET` / `CC_PAGES_URL_PREFIX` | 可选 | 发布 HTML 报告、gcsfuse 挂载 |
| `GITHUB_PERSONAL_ACCESS_TOKEN` / `CONTEXT7_API_KEY` / `JINA_API_KEY` / `TAVILY_API_KEY` | 可选 | 对应 MCP server |

（变量清单的正本是 `config/env.sh` 里的 `CC_SECRETS`。）

分步装也行：`./deploy.sh --cc-only`（只装 Claude Code 环境和 skill）、`./deploy.sh --bot`（只补 bot 的 Python 依赖）。`./deploy.sh --help` 看全部选项。

装完确认 Claude Code 自己能用：

```bash
claude -p "say hi"        # 能回话就说明 Vertex 认证和模型都通了（待核：首次运行可能还有 CLI 自己的交互提示）
```

## 5. 建聊天平台应用

选一个就行。飞书的功能最全（进度卡片、审批卡、表情快捷表态、bot 菜单），Discord 和钉钉是基础支持。

### 飞书 / Lark

1. [飞书开放平台](https://open.feishu.cn/app)（Lark 用 [Lark Developer](https://open.larksuite.com/app)）→ 创建企业自建应用，记下 **App ID**（`cli_` 开头）和 **App Secret**
2. **添加「机器人」能力**
3. **事件与回调** → 订阅方式选**长连接**（不需要公网回调地址），添加事件：
   - `im.message.receive_v1` —— 收消息（必需）
   - `im.message.reaction.created_v1` —— 给 bot 的消息点表情当快捷表态（可选）
   - `application.bot.menu_v6` —— bot 菜单点击（可选）
   - 卡片按钮回调 `card.action.trigger` 走同一条长连接
   （这四个是代码里注册的处理器：`closecrab/channels/host/feishu_io.py`）
4. **权限管理**：收发消息、读取群信息、下载消息里的图片 / 语音等资源。**（待核：权限的确切名称以飞书开放平台当前界面为准，常见的是 `im:message`、`im:message:send_as_bot`、`im:chat:readonly`、`im:resource`）**
5. 可选：**机器人菜单**，`event_key` 填命令名（如 `status`、`stop`、`sessions`，带不带 `/` 都行）
6. 创建版本 → 发布（企业内可能需要管理员审批）

### Discord

1. [Developer Portal](https://discord.com/developers/applications) → New Application → **Bot** → 复制 Token
2. 打开 **Message Content Intent**（代码里开了 `intents.message_content`，不开收不到消息内容）
3. OAuth2 → URL Generator：scope 勾 `bot` 和 `applications.commands`，权限至少 `Send Messages`、`Read Message History`、`Attach Files`，用生成的链接把 bot 拉进服务器
4. 记下你自己的 Discord 用户 ID（开发者模式 → 右键头像 → Copy ID）

### 钉钉

[钉钉开放平台](https://open-dev.dingtalk.com/) → 企业内部应用 → 创建应用，记下 **Client ID / Client Secret**，开启 **Stream 模式**的机器人。钉钉只支持文字。

## 6. 在 Firestore 里建 bot

**白名单为空 ＝ 拒绝所有人。** 建 bot 时就把自己加进去。

```bash
# 飞书（主通道 host；旧名 feishu 也认）
python3 scripts/config-manage.py create mybot --channel host \
    --app-id cli_xxx --app-secret xxx --allowed-open-ids ou_xxx

# Lark
python3 scripts/config-manage.py create mybot --channel lark \
    --app-id cli_xxx --app-secret xxx --allowed-open-ids ou_xxx

# Discord（白名单在顶层 allowed_user_ids，create 没有对应参数，建完再设）
python3 scripts/config-manage.py create mybot --channel discord --token <Bot Token>
python3 scripts/config-manage.py set mybot allowed_user_ids '[123456789012345678]'

# 钉钉（白名单字段 allowed_staff_ids，同样建完再设）
python3 scripts/config-manage.py create mybot --channel dingtalk \
    --client-id dingxxx --client-secret xxx
python3 scripts/config-manage.py set mybot channels.dingtalk.allowed_staff_ids '["<staff id>"]'
```

**不知道自己的飞书 open_id？** 先不带 `--allowed-open-ids` 建好、启动，给 bot 发一条消息。
bot 会回「You are not authorized to use this bot.」，同时在日志里打一行 `Unauthorized: ou_xxx`。把它加进去再重启：

```bash
python3 scripts/config-manage.py set mybot channels.host.allowed_open_ids '["ou_xxx"]'
scripts/launcher.sh restart mybot
```

其它常用配置：

```bash
python3 scripts/config-manage.py show mybot                       # 看配置（密钥打码）
python3 scripts/config-manage.py set-model mybot claude-sonnet-5  # 按预设换模型，会按 worker 自动换成对应的 ID
python3 scripts/config-manage.py set-worker-type mybot gemini     # 换 worker，重启生效
python3 scripts/config-manage.py set mybot <字段路径> '<JSON 值>'   # 任意字段，点号路径，值按 JSON 解析
```

`set-model` 的预设名和 `set-worker-type` 的可选值都以 `config-manage.py` 里的 `MODEL_PRESETS` / `VALID_WORKER_TYPES` 为准（`--help` 会列出来）。

在群里：bot 只响应 **@它** 的消息，或者你用 `--auto-respond-chats`（飞书）/ `--auto-respond-channels`（Discord）指定的群 / 频道。私聊直接说。

## 7. 启动

```bash
scripts/launcher.sh start mybot      # 后台起 run.sh（带自动重启）
scripts/launcher.sh logs mybot       # 看日志最后 50 行；完整日志在 ~/.claude/closecrab/mybot/bot.log
scripts/launcher.sh stop mybot       # 停（SIGTERM 整个进程组，走正常退出清理子进程）
```

也可以前台跑 `./run.sh mybot` 看输出，或者 `nohup ./run.sh mybot > /tmp/mybot.log 2>&1 &`。
**别直接 `kill -9` bot 进程**：用 `/stop`、`launcher.sh stop` 或 SIGTERM，才会清理它拉起的 CLI 子进程。

## 8. 验证

1. 在飞书 / Discord 私聊 bot 说一句话，应该先看到进度提示，然后收到回复
2. 发 `/status` 看当前 worker、模型、用量
3. 跑体检脚本：

```bash
scripts/closecrab-smoke-test.sh mybot            # 进程 / Firestore / worker 凭据 / 日志活性 / 近期错误
scripts/closecrab-smoke-test.sh mybot --json --actions
```

## 9. 开机自启

`deploy.sh` 已经装好了（Linux 的 crontab `@reboot` 调 `scripts/boot-autostart.sh`）。随时可以手动跑一次验证，它是幂等的：

```bash
scripts/boot-autostart.sh --check    # 只报状态，不启动
scripts/boot-autostart.sh            # 已在跑的跳过，没跑的拉起
```

`@reboot` 只有在 cron 服务本身开机自启时才会执行：`sudo systemctl enable --now cron`。

---

## 退出码

`run.sh` 按 bot 进程的退出码决定要不要重启：

| 码 | 含义 | 重启 |
|---|---|---|
| `42` | `/restart` 命令或 `scripts/self-restart.py` | 立即重启 |
| `0` | **算异常**（bot 正常运行时不该自己退出） | 重启，并记一次脏重启 |
| `130` / `137` / `143` | SIGINT / SIGKILL / SIGTERM | 不重启 |
| `1` | 配置错误 | 不重启 |
| `75` | 启动时暂时读不到 Firestore 配置（进程内已退避重试） | 30 秒后重启 |
| 其它非零 | 崩溃 | 重启，连续超过 10 次停止 |

## 常见问题

| 现象 | 先查 |
|---|---|
| bot 回「You are not authorized」 | 白名单。飞书看 `channels.host.allowed_open_ids`（老 bot 可能在 `channels.feishu`），Discord 看顶层 `allowed_user_ids` |
| 启动就退出、不重启 | 退出码 1 ＝ 配置错误，看 `bot.log` 最后几行（常见：app_id / token 没填、`active_channel` 写错） |
| 一直不回、Claude 卡住 | `~/.claude/closecrab/mybot/` 下的 stderr 文件里有没有 API 错误；`claude -p "hi"` 单独试一下 |
| Firestore 403 | 运行身份缺 `roles/datastore.user`；用服务账号 key 时检查 `GOOGLE_APPLICATION_CREDENTIALS` |
| 同一个 bot 起了两份 | `ps aux \| grep "run.sh\|closecrab"`，只留一组 |
| 换了 worker 不生效 | `set-worker-type` 后要重启 bot |

更多配置项和排障见 [完整参考](full-reference.md)。

---

## 进阶：接上 iOS / Mac App

App 通过 LiveKit 房间和 bot 说话：**一个 bot 一个房间，房间名就是 bot 名**。需要这几样：

| 组件 | 作用 | 在哪 |
|---|---|---|
| LiveKit SFU | 音频和数据的传输 | 自建；装法见 [SFU 部署速查](voice-deploy-quickstart.md)、`scripts/install-livekit.sh` |
| 签票服务 | App 凭设备密钥换进房 token、拉房间列表 | `infra/native-token/token_server.py` |
| Firestore `config/livekit` | SFU 地址和 API key（不敏感，全 bot 共用） | 主库 |
| Secret Manager `livekit-api-secret` | bot 签 JWT 用的密钥 | 只从 Secret Manager 读，读不到这一路就不起 |
| Firestore 独立库 `livekit` | 房间名单，bot 启动时登记、签票服务只读它 | 单独的 database |
| bot 侧开关 | `bots/{name}.channels.livekit.enabled` | 飞书里发 `/lkon` / `/lkoff`，或 `config-manage.py set mybot channels.livekit.enabled true` |
| App | iOS / macOS 客户端 | [agent-starter-swift](https://github.com/yangwhale/agent-starter-swift)，Xcode 编译，签名选自己的 Team |

只用 App、不连飞书的 bot：仍然用主通道（`--channel host`，飞书凭据填占位值），再 `config-manage.py set-feishu-link mybot off` 关掉飞书连接。

**（待核）** 上面这套在「一台全新的 GCP 项目」上从零装起的完整步骤还没有写成通用教程 ——
仓库 `infra/` 目录下有作者自己那套生产环境的部署脚本和实录（负载均衡、TURN/TLS、按设备签发），可以参考，但不是照抄就能用的通用步骤。
各组件放哪、怎么装、怎么验见 [全栈部署](stack-deploy.md)；接口细节见 [LiveKit 跨端契约](livekit-cross-end-contract.md)。

**最省事的体验方式**是 [本地一键版](local-mac-stack.md)：在 Mac 上一条命令起 SFU、Firestore 模拟器、签票服务和一个 bot，Mac 版 App 自动发现本机 bot。

```bash
scripts/local-stack.sh --check                              # 环境检查，有 ❌ 照提示修
scripts/local-stack.sh setup                                # 第一次：下载 Firestore 模拟器
scripts/local-stack.sh up --name xiaozhu --display-name 小助   # 一键拉起
python3 scripts/local-stack-probe.py --say "你好"             # 不开 App，照 App 的流程走一遍
scripts/local-stack.sh down
```

本地一键版的 worker 是 Antigravity CLI（`agy`，要先 `agy login`），语音仍走 Google Cloud（本机 ADC）。前提和限制见那篇文档。
