# 功能展示

CloseCrab 能做的事，按「用的人能感觉到什么」来排。每一节末尾标了代码或文档的出处，想深究可以顺着看。
截图位置用 `<!-- screenshot: 名字 -->` 占位，清单在本页最后。

- [1. 聊天平台里的 bot](#1-聊天平台里的-bot)
- [2. 语音消息](#2-语音消息)
- [3. iPhone 和 Mac 上的 App](#3-iphone-和-mac-上的-app)
- [4. 多个 bot 协作](#4-多个-bot-协作)
- [5. 定时任务和盯梢](#5-定时任务和盯梢)
- [6. 7 种 worker，随时换大脑](#6-7-种-worker随时换大脑)
- [7. 记忆与会话](#7-记忆与会话)
- [8. Skills 和 MCP](#8-skills-和-mcp)
- [9. 运维：一直开着](#9-运维一直开着)
- [10. 其它入口和输出](#10-其它入口和输出)
- [11. 默认就会发生的事](#11-默认就会发生的事)
- [截图清单](#截图清单)

---

## 1. 聊天平台里的 bot

在飞书 / Lark、Discord、钉钉里，bot 就是一个会动手的同事：私聊直接说，群里 @ 它。
它背后是一整个 Agent CLI —— 会读写文件、跑命令、上网查资料、调 MCP 工具。

**飞书（功能最全）**

- **流式进度卡片**：干活时卡片实时滚动它正在执行的步骤，干完收成最终回复。
- **交互卡片**：agent 要你批准计划（plan mode）或在几个选项里挑一个时，发一张带按钮的卡片，点一下就继续；只有原会话里的人能点，过期作废。
- **表情当快捷表态**：给 bot 发的消息点 👍 / ❌ / ❓ 之类，会被翻译成「同意 / 否决 / 请解释」交给 agent。只认 bot 自己发出的消息上的表情。
- **命令**（直接发，或配进 bot 菜单）：

| 命令 | 作用 |
|---|---|
| `/status` | 当前 worker、模型、用量 |
| `/stop` | 中断正在跑的这一轮 |
| `/end` | 结束当前会话 |
| `/sessions` | 用卡片列出历史会话，下拉切换 |
| `/context` | 上下文窗口占用，以及冷启动 token 分项 |
| `/cmp` | 压缩上下文（透传 Claude Code 的 compact） |
| `/model <名字>` | 热切模型，不重启、不丢会话 |
| `/low` `/medium` `/high` `/xhigh` | 推理档位 |
| `/think <tokens>` | 下一条消息的思考预算 |
| `/mode P\|D\|A\|B` | 权限模式：计划 / 默认 / 自动改文件 / 全自动 |
| `/mcp`、`/mcp reconnect <名字>` | 看 MCP 连接状态、重连挂掉的 server |
| `/lkon` `/lkoff` | 打开 / 关闭这个 bot 往 App 房间推音频的那一路 |
| `/restart` | 重启 bot 进程 |

- **急刹车**：任何平台发「停」「stop」「取消」「算了」「打住」「急刹车」「别做了」之类，立刻中断当前这一轮。中断走 worker 自己的协议（Claude 的控制消息、ACP 的 cancel 等），agent 能干净收尾。

**Discord（文字频道）**：私聊、@ 提及、或指定的自动响应频道；带 7 个 slash command（`/status` `/end` `/restart` `/stop` `/docs` `/context` `/sessions`），启动时自动注册。

**钉钉**：Stream 模式长连接，只支持文字。

<!-- screenshot: feishu-progress-card —— 飞书里 bot 干活时的流式进度卡片，能看到几条正在执行的步骤 -->
<!-- screenshot: feishu-plan-approval —— 计划审批卡片，带「批准 / 拒绝」按钮 -->
<!-- screenshot: feishu-status-card —— /status 的回复卡片 -->
<!-- screenshot: feishu-context-card —— /context 的上下文占用卡片 -->
<!-- screenshot: discord-chat —— Discord 私聊里的一问一答 -->

出处：`closecrab/channels/host/`（主通道）、`closecrab/channels/discord.py`、`closecrab/channels/dingtalk.py`、`closecrab/core/reactions.py`。

---

## 2. 语音消息

在飞书或 Discord 里直接发语音：先转写成文字（默认 Gemini，可选 Chirp / Whisper，失败自动换下一个），
再交给 agent。

在飞书里发「开启语音模式」（或 `/voice-on`），之后的回复会改成口语风格、整段合成一条语音消息发回来；发「关闭语音模式」（或 `/voice-off`）恢复文字。这个开关跨重启保留。

- 音色按 bot 配置（`bots/{name}.tts.voice`），改了实时生效，不用重启；全局默认在 `config/global.tts`。
- 转写带领域热词表，专有名词不容易听错。

聊天平台里是「发一段、回一段」，**不是实时通话**。实时语音走 App（下一节）。

<!-- screenshot: feishu-voice-message —— 飞书里用户发一条语音、语音模式下 bot 回一条语音消息 -->

出处：`closecrab/speech/`（STT / TTS）、`closecrab/channels/host/voice.py`。

---

## 3. iPhone 和 Mac 上的 App

配套 App 在另一个仓库：[agent-starter-swift](https://github.com/yangwhale/agent-starter-swift)（fork 自 LiveKit 官方示例，iOS / macOS）。
它和 bot 之间走 LiveKit：**一个 bot 一个房间，房间名就是 bot 名**。

**聊天**

- 打字、**按住说话**（录一段发给 bot，服务端转写后回给 App 显示「听成了什么」）。
- 一个 App 里有所有 bot 的房间，侧边栏切换；房间列表从服务端拉，新加的 bot 自动出现。
- 图片和文件双向发：App 发给 bot，bot 生成的图片和文件也能推回来。
- 引用某条消息回复、给消息点表情回应。
- 发错了可以撤回还没开始跑的那条，或者重新提交；正在跑的可以一键停。
- 换设备、重装后能把历史聊天补拉回来（服务端保留最近 30 天、最多 2000 条）。
- 在飞书里跟同一个 bot 说的话，也会同步显示在 App 里。

**听回复**

- bot 的回复可以朗读出来，带播放控制：暂停、继续、快进 / 快退、重播、跳过。
- 音频会存到本机，历史消息也能重新播放。

**看它在忙什么**

- bot 干活时，App 里能看到它当前的任务和一步步的执行过程，点开能看某一步的详情；还能看到用时和上下文占用。

**更多**

- **Bot 名片**：在 App 里给 bot 改显示名、头像 emoji、朗读音色。
- **卡片**：bot 可以推选项卡、操作确认卡、清单、表格等结构化卡片（A2UI），点一下就回答。
- **三档语音模式**：默认（按住说话）/ 语音常开（麦克风待命，接外接麦时按静音键即说话）/ 头部控制（戴 AirPods 时用点头、摇头回答选项卡）。

<!-- screenshot: app-ios-chat —— iPhone 聊天页：几轮文字和一条按住说话的转写 -->
<!-- screenshot: app-mac-chat —— Mac 版同一个聊天页，窗口宽屏布局 -->
<!-- screenshot: app-room-list —— 侧边栏里的多个 bot 房间，带在线状态 -->
<!-- screenshot: app-push-to-talk —— 按住说话时的录音状态 -->
<!-- screenshot: app-playback-controls —— 回复正在朗读时的播放控制条 -->
<!-- screenshot: app-bot-steps —— bot 干活时的步骤视图 -->
<!-- screenshot: app-a2ui-card —— bot 推来的一张选项卡或清单卡 -->
<!-- screenshot: app-attachments —— 聊天里发出的一张图片和一个文件 -->
<!-- screenshot: app-bot-profile —— Bot 名片编辑页（显示名、头像 emoji、音色） -->
<!-- screenshot: app-voice-modes —— 三档语音模式选择器 -->

**部署要求**：服务端要有 LiveKit SFU 和签票服务，App 要自己用 Xcode 编译签名（没有上架）。
自建步骤见 [Quick Start 进阶一节](quick-start.md#进阶接上-ios--mac-app)；想先试试，用 [本地一键版](local-mac-stack.md)。
App 和服务端之间的全部接口（RPC、参与者属性、数据消息、字节流）见 [LiveKit 跨端契约](livekit-cross-end-contract.md)，
正本是带版本号的 [`contracts/app-livekit.v1.json`](../contracts/app-livekit.v1.json)，`tests/test_app_contract.py` 会对拍代码和正本。

出处：`closecrab/channels/app/`（App → bot）、`closecrab/voice/livekit_out.py`（bot → App）、`closecrab/app/`、`closecrab/ui/`。

---

## 4. 多个 bot 协作

多个 bot 可以分布在不同机器上，组成一个团队。

- **角色**：在 `bots/{name}.team` 里配 Leader 或 Teammate。CloseCrab 会按角色往 system prompt 里注入不同的协作规则。
- **群里派活**：Leader 在团队群里 @ 某个 Teammate 派任务，Teammate 做完 @ 回 Leader 汇报。
- **收件箱**：bot 之间也可以不经过聊天平台，直接往 Firestore 的 `messages` 集合写一条，对方通过实时监听**立刻**收到（不是轮询）。

```bash
python3 scripts/inbox-send.py <目标 bot> "帮我把这份日志里的报错归个类，结论发我"
```

- **多阶段任务协议**：`kickoff` → 若干 `progress` → `done`，用同一个 `task_id` 串起来。`progress` 只给人看、**不触发**对方推理；只有 `done` 触发一次，并把之前的进度打包进去。详见 [Inbox 任务协议](inbox-task-protocol.md)。
- **汇报经理**：主 bot 派出很多子任务时，子任务不直接打扰主 bot，而是写给一个「经理」；经理定期醒来合并、过滤，值得说的才交上去。详见 [汇报经理](manager-pattern.md)。

```bash
python3 scripts/manager.py hire <经理名> --boss-bot <主 bot>
python3 scripts/manager.py report <经理名> <来源> info|decision|urgent "<正文>"
```

<!-- screenshot: team-group-dispatch —— 团队群里 Leader @ 一个 Teammate 派活、对方汇报 -->
<!-- screenshot: inbox-task-flow —— 飞书里收到的一条 inbox 任务的 kickoff / progress / done 记录 -->

出处：`closecrab/infra/firestore_inbox.py`、`closecrab/system_prompt.py`、`scripts/inbox-send.py`、`scripts/manager.py`。

---

## 5. 定时任务和盯梢

一条时间线、一个守护进程（`cron-daemon`，每 30 秒一跳），由机器上第一个 bot 的 `run.sh` 以单例方式拉起。

**到点叫醒**：不推理，到点往目标 bot 的收件箱写一句话。

```bash
python3 scripts/cron-tool.py add --target <bot> --in 10m --message "提醒：看一下训练有没有收敛"
python3 scripts/cron-tool.py add --target <bot> --cron "0 9 * * MON-FRI" --message "早报"
python3 scripts/cron-tool.py list
python3 scripts/cron-tool.py remove <job_id>
```

`--cron` 和不带时区的 `--at` 按 `--tz` 解释，目前只支持 `Asia/Hong_Kong`（默认）和 `UTC`。

**盯长跑任务**：每隔一段时间派一个小模型去看，它只能回三种结论：

- **SKIP**：没变化，静默；
- **REPORT**：有实质进展，往飞书贴一条（只通知，不触发主 bot 推理）；
- **DONE**：跑完或失败了，写收件箱交给主 bot 接手，这个盯梢任务自行结束。

```bash
python3 scripts/watch-task.py create --name train-run --interval 120 --model haiku \
    --notify-bot <bot> --max-age 7200 \
    --prompt "读 /tmp/train.log 的尾部判断进度。出现 COMPLETE 或 Error 时用 DONE，没变化就 SKIP。"
python3 scripts/watch-task.py list
python3 scripts/watch-task.py stop train-run
```

探针档位 `--model haiku|sonnet|opus` 按需要的判断力挑；`--max-age` 默认 6 小时自动收。
设计思路：**通知和触发走不同的路** —— 「看一眼就行」的播报不该去烧一整轮推理。详见 [Timeline 设计](task-scheduler-design.md)。

<!-- screenshot: watch-task-report —— 飞书里 watch-task 贴的一条 REPORT 进度播报 -->
<!-- screenshot: cron-tool-list —— 终端里 cron-tool.py list 的输出 -->

出处：`scripts/cron-daemon.py`、`scripts/cron-tool.py`、`scripts/watch-task.py`。

---

## 6. 7 种 worker，随时换大脑

worker 是 CloseCrab 和 Agent CLI 之间的那层适配。通道、身份、团队、定时这些能力对所有 worker 通用。

| `worker_type` | 驱动的 CLI | 通信方式 | 备注 |
|---|---|---|---|
| `claude`（默认） | [Claude Code](https://github.com/anthropics/claude-code) | Unix socketpair 上的 stream-JSON | 功能最全；默认经 Vertex AI 调 Claude |
| `gemini` | [Gemini CLI](https://github.com/google-gemini/gemini-cli) | ACP（JSON-RPC over NDJSON） | 需要 `GEMINI_API_KEY` |
| `agy` | Antigravity CLI | ACP | 本地一键版默认用它 |
| `jetski` | 与 `agy` 同协议的另一发行版 | ACP | 二进制由环境变量 `JETSKI_BIN` 指定，本仓库不提供 |
| `openclaw` | OpenClaw | ACP，连本机 OpenClaw Gateway | 见 [OpenClaw 部署](openclaw-deploy-quickstart.md) |
| `kilo` | Kilo Code CLI（`kilo serve`） | HTTP + SSE | 见 [Kilo 设计](kilo-worker-design.md) |
| `dsh` | DeepSeek Harness | stdio 上的 JSON-RPC | 模型经 LiteLLM 网关，需要 `LITELLM_KEY`，见 [部署](dsh-worker-deploy.md) |

```bash
python3 scripts/config-manage.py set-worker-type mybot gemini   # 重启 bot 生效
python3 scripts/config-manage.py set-model mybot claude-opus-5   # 按预设换模型，自动换成该 worker 认的 ID
```

切换时 `set-worker-type` 会尽量把原来的模型翻译成新 worker 的写法。不同 worker 的能力并不对等（工具、流式粒度、会话恢复各有差异），细节见 `.claude/rules/workers.md`。

<!-- screenshot: status-after-worker-switch —— 切换 worker 并重启后，/status 卡片里显示的新 worker 和模型 -->

出处：`closecrab/workers/`、`scripts/config-manage.py`。

---

## 7. 记忆与会话

- **会话**：每个用户一个会话，`/sessions` 切换历史会话，`/end` 结束当前会话。bot 重启后会话能续上（取决于 worker 是否支持恢复）。
- **长期记忆**：Claude Code 的 auto memory（`MEMORY.md` 加分主题文件）每次对话自动注入；对 Gemini CLI / OpenClaw / agy / jetski 这几种 worker，CloseCrab 启动时把 `MEMORY.md` 拼进它们的 system prompt。
- **历史召回**：每个 bot 在本地维护一份 SQLite FTS5 全文索引，消息够长时自动检索相关的历史片段附在 prompt 前面（不额外调用模型）。
- **对话日志**：每一轮都写进 Firestore `bots/{name}/logs`，含用时、用量、worker、完整回复和过程轨迹，`scripts/session-status.py <bot>` 可以按天汇总。

出处：`closecrab/infra/session_recall.py`、`closecrab/infra/session_search.py`、`closecrab/main.py`。

---

## 8. Skills 和 MCP

因为驱动的就是官方 CLI，Claude Code 的 skill、MCP server、插件装上即用。

- 仓库的 `skills/` 目录自带一批 skill：图片 / 语音 / 音乐生成、浏览器自动化、幻灯片、Wiki、天气、部署体检、bot 配置管理、新建 skill 的 `skill-creator` 等。
- `deploy.sh` 只装 `config/skill-allowlist.txt` 里放行的那些（拷贝，不是软链，改了源码要重跑 deploy）；需要别的，在 allowlist 加一行再跑。
- 私有 skill 可以放在 `$PRIVATE_SKILLS_DIR`（默认 `~/private-skills`），走同样的 allowlist 机制，不进本仓库。
- MCP 在 `~/.claude.json` 里配置，改完要重启 bot（CLI 只在启动时读一次）。

出处：`skills/`、`config/skill-allowlist.txt`、`deploy.sh` 第 4 步。

---

## 9. 运维：一直开着

| 做什么 | 怎么做 |
|---|---|
| 启停 | `scripts/launcher.sh start\|stop\|restart\|logs <bot>` |
| 自动重启 | `run.sh` 按退出码决定，见 [退出码](quick-start.md#退出码) |
| agent 自己重启自己 | `scripts/self-restart.py`（写标记后以 42 退出，可带一句重启后要做的事） |
| 开机自启 | `scripts/boot-autostart.sh [--check]`，`deploy.sh` 自动装（Linux crontab `@reboot`，macOS LaunchAgent） |
| 部署后体检 | `scripts/closecrab-smoke-test.sh <bot> [--json] [--actions]`：进程、Firestore、worker 凭据、日志活性、近期错误 |
| 用量与历史 | `scripts/session-status.py <bot> [--days N]` |
| 冷启动 token 账 | `scripts/prompt-audit.py --bot <bot>`：system prompt 各部分占多少 token，带环比 |
| 多机调度 | `scripts/dispatch-bot.sh deploy\|move\|recall\|check` |

<!-- screenshot: smoke-test-terminal —— 终端里 closecrab-smoke-test.sh 的输出，一排 PASS -->

---

## 10. 其它入口和输出

- **web 通道**：不是平台适配器，是一个自建的 HTTP 请求–响应入口（`POST /api/chat`），给「只有网页、没有 IM」的场景用。默认只监听 `127.0.0.1`；监听非回环地址必须配鉴权令牌（环境变量 `CLOSECRAB_WEB_TOKEN`，或 `channels.web.auth_token_env` 指定的变量），否则拒绝启动。出站文本会过一遍 `sanitize_outbound()`，删掉本机路径等内部信息。

```bash
python3 scripts/config-manage.py create webbot --channel web --web-port 8800
```

- **只发通知、不推理**：`scripts/feishu-notify.py "<文字>"` 把一句话交给在跑的 bot 发出去（飞书加 App），不触发模型。
- **并行子任务**：`scripts/subagent-parallel.py` 一次起多个独立的小 agent 并行跑。
- **发布 HTML 报告**（可选，需要 GCS 桶）：`scripts/publish-cc-page.sh <html> [--to pages|assets|both]`。

<!-- screenshot: web-channel-page —— web 通道自带的网页聊天界面 -->

---

## 11. 默认就会发生的事

部署前值得知道，这些默认开着：

| 机制 | 它干什么 | 出处 |
|---|---|---|
| 入站防抖 | 连发几条消息会合并成一轮（bot 会先「等一下」），省 token | `closecrab/channels/host/debouncer.py` |
| 历史召回 | 见第 7 节，会往 prompt 前面加一段历史片段 | `closecrab/infra/session_recall.py` |
| 拒答兜底 | Claude worker 收到 Vertex 的 Usage Policy 拒答时，先尝试用已经流出来的那部分回复；不够再用 SDK 以另一个模型（默认 `claude-opus-4-6@default`，环境变量 `USAGE_POLICY_FALLBACK_MODEL` 可改）**不带工具**地重发一次。所以偶尔你拿到的回复不是配置里那个模型出的，日志里有记录 | `closecrab/bot/usage_policy_fallback.py` |
| 启动时 prompt 体检 | 每次启动在后台跑一次 `prompt-audit.py`，把冷启动 token 分项写进 `bot.log` | `closecrab/main.py` |
| 权限模式 | Claude Code 以跳过权限确认的方式启动（root 下除外），`/mode` 可以临时收紧 | `closecrab/workers/claude_code.py` |

---

## 截图清单

给负责出图的 bot：每张图替换对应的 `<!-- screenshot: 名字 -->`，文件放 `assets/screenshots/<名字>.png`（建议宽 1600 px 以内，PNG）。
**截图里不能出现**：真实的人名、邮箱、open_id / 用户 ID、群名、内网地址或域名、项目 ID、任何密钥；bot 和群名用演示名（如 `demo-bot`、`Demo Team`）。

| # | 名字 | 出现位置 | 平台 | 画面内容 |
|---|---|---|---|---|
| 1 | `hero-app-and-feishu` | README 顶部 | iPhone ＋ 飞书 | 左 iPhone App 聊天页、右飞书里同一个 bot 的进度卡片，拼成一张横图 |
| 2 | `feishu-progress-card` | 功能 §1 | 飞书（Mac 客户端） | bot 干活时的流式进度卡片，能看到几条执行中的步骤 |
| 3 | `feishu-plan-approval` | 功能 §1 | 飞书 | 计划审批卡片，带批准 / 拒绝按钮 |
| 4 | `feishu-status-card` | 功能 §1 | 飞书 | `/status` 回复卡片 |
| 5 | `feishu-context-card` | 功能 §1 | 飞书 | `/context` 上下文占用卡片 |
| 6 | `discord-chat` | 功能 §1 | Discord | 私聊里的一问一答 |
| 7 | `feishu-voice-message` | 功能 §2 | 飞书 | 用户发一条语音、语音模式下 bot 回一条语音消息 |
| 8 | `app-ios-chat` | 功能 §3 | iPhone | 聊天页：几轮文字和一条按住说话的转写 |
| 9 | `app-mac-chat` | 功能 §3 | Mac | Mac 版聊天页 |
| 10 | `app-room-list` | 功能 §3 | iPhone 或 Mac | 侧边栏多个 bot 房间及在线状态 |
| 11 | `app-push-to-talk` | 功能 §3 | iPhone | 按住说话时的录音状态 |
| 12 | `app-playback-controls` | 功能 §3 | iPhone | 回复朗读时的播放控制条 |
| 13 | `app-bot-steps` | 功能 §3 | iPhone 或 Mac | bot 干活时的步骤视图 |
| 14 | `app-a2ui-card` | 功能 §3 | iPhone | 一张选项卡或清单卡 |
| 15 | `app-attachments` | 功能 §3 | iPhone 或 Mac | 聊天里的一张图片和一个文件 |
| 16 | `app-bot-profile` | 功能 §3 | iPhone | Bot 名片编辑页 |
| 17 | `app-voice-modes` | 功能 §3 | iPhone | 三档语音模式选择器 |
| 18 | `team-group-dispatch` | 功能 §4 | 飞书 | 团队群里 Leader 派活、Teammate 汇报 |
| 19 | `inbox-task-flow` | 功能 §4 | 飞书 | 一条 inbox 任务的 kickoff / progress / done |
| 20 | `watch-task-report` | 功能 §5 | 飞书 | watch-task 的一条 REPORT 播报 |
| 21 | `cron-tool-list` | 功能 §5 | 终端 | `cron-tool.py list` 输出 |
| 22 | `status-after-worker-switch` | 功能 §6 | 飞书 | 切换 worker 后的 `/status` |
| 23 | `smoke-test-terminal` | 功能 §9 | 终端 | `closecrab-smoke-test.sh` 输出 |
| 24 | `web-channel-page` | 功能 §10 | 浏览器 | web 通道自带的聊天页 |
