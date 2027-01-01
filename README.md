# CloseCrab 🦀

<p align="right">
  <a href="README.md"><img src="https://img.shields.io/badge/lang-中文-DE2910?style=flat-square" alt="中文"/></a>
  <a href="README.en.md"><img src="https://img.shields.io/badge/lang-English-1A73E8?style=flat-square" alt="English"/></a>
  <a href="https://opensource.org/licenses/Apache-2.0"><img src="https://img.shields.io/badge/License-Apache_2.0-5F6368?style=flat-square" alt="License"/></a>
</p>

<p align="center">
  <img src="crab-with-claude-code-inside.png" alt="CloseCrab — AI Agent Bot 框架" width="600"/>
</p>

> **把 Claude Code、OpenClaw、Kilo Code、Gemini CLI、DeepSeek Harness 变成 24/7 在线的聊天 Bot——跑在飞书、Discord、钉钉上，支持共享记忆、bot 间协作、运行时热切换、实时语音。**

CloseCrab 把 AI Agent CLI 工具包装成多平台聊天 Bot。它不重新实现 agent 能力——直接驱动 CLI 进程，所以**上游生态里的每一个 Skill、Plugin、MCP Server 都能即装即用，零适配成本**。

> 🌍 **English readers**: see [README.en.md](README.en.md) for the full English documentation.

---

## 先认几个词

| 词 | 意思 |
|---|---|
| **Runtime** | 后端的 AI Agent CLI 进程。CloseCrab 不自己实现 agent，而是驱动 [Claude Code](https://github.com/anthropics/claude-code) / [Gemini CLI](https://github.com/google-gemini/gemini-cli) / OpenClaw / Kilo Code / DeepSeek Harness 这些现成的 CLI |
| **turn** | 一次「用户消息进来 → agent 想完 → 回复发出」的完整往返。**它是本文的成本单位** —— 说「零 turn」就是不花模型钱 |
| **Channel** | 聊天平台适配层（飞书 / Discord / 钉钉，外加一个自建网页入口），负责把各家消息统一成 `UnifiedMessage` |
| **ACP** | Agent Client Protocol，Gemini CLI 和 OpenClaw 用的 JSON-RPC over NDJSON 协议 |
| **CC Pages** | 本项目的 HTML 发布通道：bot 写文件到 GCS，通过你自己的域名访问。（注意：下文「Claude Code CLI」不缩写成 CC，避免混淆） |
| **allowlist** | `config/skill-allowlist.txt`。仓库里的 skill 很多，只有列在这里的才会被 deploy 装上 |
| **gcsfuse** | 把 GCS 桶挂成本地目录的工具，多机共享 memory 和 CC Pages 靠它 |

---

## 能力矩阵一览

**5 个 Agent Runtime · 3 个聊天平台 + 1 个自建网页入口 · 默认部署 30 个 Skill（25 个公共 + 5 个私有；仓库共 48 个，按 allowlist 放行）· 4 条语音通道 · 1 套统一身份和记忆。**

| 维度 | 能力 |
|---|---|
| 💬 **平台（3+1，飞书为主）** | 飞书 / Lark（一等公民）· Discord · 钉钉 · `web`（自建 HTTP 入口，给只有网页没有 IM 的对外 bot） |
| 🔄 **Runtime（5 个，热切换）** | Claude Code · OpenClaw · Kilo Code · Gemini CLI · DeepSeek Harness——任意 bot 15 秒切换 |
| 🎙️ **语音（4 条通道）** | 语音消息 STT+TTS · Discord 常驻语音频道**实时直播流** · Zello PTT 对讲 · LiveKit 浏览器通话 / 房间输出 |
| 🧠 **共享记忆** | MEMORY.md + 100+ topic 文件 + GCS 同步 + OpenClaw sqlite 向量索引 |
| ⏰ **Timeline（定时 + 盯梢）** | `cron-tool` 到点叫醒 · `watch-task` 起小 agent 自己判断进度，SKIP/REPORT/DONE 三态 |
| 🤝 **Bot 团队** | 多 bot 跨机器协作 · `#team-ops` 频道派活 · Firestore inbox 实时推送 |
| 🔧 **Skill（默认 25 个公共）** | Wiki · Imagen/TTS/音乐生成 · 飞书邮件 · 浏览器自动化 · 多模态讲解文档 · TPU 配置顾问 · skill-creator 自举 |
| 📄 **CC Pages** | bot 生成 HTML 报告，一条命令发布到 GCS + 自定义域名 |
| 🔌 **完整上游生态** | Claude Code skills · MCP servers · Gemini extensions · OpenClaw plugins |

---

## 架构

<p align="center">
  <img src="assets/architecture.svg" alt="CloseCrab Architecture" width="900"/>
</p>

### 模块清单

| 层 | 路径 | 实现 |
|---|---|---|
| **入口** | `closecrab/main.py` | CLI 解析、配置加载、system prompt 构造、TTS 音色加载、信号处理 |
| **核心** | `closecrab/core/bot.py` | BotCore：消息路由、per-user worker、Firestore 日志、急刹车 |
| **Channels (4)** | `closecrab/channels/` | `host.py`（主通道，所有 bot 共用的主处理流程；原名 `feishu.py`，旧名留了兼容壳）· `feishu_streaming_card.py` · `discord.py` · `dingtalk.py` · `web.py`（**不是平台适配器**，自建 aiohttp 请求–响应入口，出站文本走 `sanitize_outbound()`） |
| **Workers (5 active)** | `closecrab/workers/` | `claude_code.py` · `openclaw_acp.py` · `kilo.py` · `gemini_acp.py` · `dsh_worker.py`（`gemini_cli.py` 是死代码，见 `core/bot.py:91`） |
| **Voice** | `closecrab/voice/` | `player.py` + `playback.py`（**统一播放器**：一个时钟、一个播放位置、三个哑出口）· `discord_voice_sidecar.py`（直播流 + DAVE E2EE）· `livekit_out.py`（房间里那张常驻的嘴，单向只发不收）· `zello_voice_sidecar.py`（PTT）· `gemini_live_bridge.py`（Gemini Live 双向流桥）· `instant_ack.py` / `tool_voice_phrases.py`（先应一声再干活）· `chirp_phrases.py`（~450 条 STT 热词，Speech v2 adaptation）· `tts_config.py`（音色单一来源）· `gemini_tts.py` · `gemini_stt.py` / `chirp_stt.py` / `funasr_stt.py` · `livekit_io.py` · `personas/`（语音助理人格）· `web/`（自带网页语音端 + Live2D） |
| **STT** | `closecrab/utils/stt.py` | Gemini → Chirp2 → Whisper fallback 链 |
| **Inbox** | `closecrab/utils/firestore_inbox.py` | Bot 间实时消息（Firestore `on_snapshot`） |
| **Timeline** | `scripts/cron-daemon.py` · `cron-tool.py` · `watch-task.py` | 单例 daemon 30s tick，定时任务与长跑盯梢共用一条时间线 |

---

## 5 个 Runtime · 运行时热切换

每个 runtime 是一个不同的 AI Agent CLI。CloseCrab 让同一个 bot 在它们之间运行时切换——**身份 / 记忆 / 团队上下文在切换中全部保留**。

<p align="center">
  <img src="assets/runtime-switch.svg" alt="Runtime Hot-Swap" width="900"/>
</p>

| Runtime | 通信方式 | 强项 | 切换命令 |
|---|---|---|---|
| **Claude Code** | Unix socketpair · stream-JSON | 工具最丰富、原生 skills、并发 tool_use、plan mode | `set-worker-type bot claude` |
| **OpenClaw** | ACP / JSON-RPC + 外部 Gateway | 模型最广、1M-token 可用、sqlite 语义记忆、共享 Gateway 省资源 | `set-worker-type bot openclaw` |
| **Kilo Code** | HTTP SSE | 启动最快 (~3s)、真流式 part.delta、Cloud-managed | `set-worker-type bot kilo` |
| **Gemini CLI** | ACP / NDJSON | Google Search 接地、Workspace 扩展、自带 web_fetch | `set-worker-type bot gemini` |
| **DeepSeek Harness** | line-framed JSON-RPC on stdio | **唯一能跑 Gemini 3.x 模型的 runtime**（走 LiteLLM 网关）、10 个委派工具（subagent / ralph / workflow / goal 状态机）、按消费者分档路由模型 | `set-worker-type bot dsh` |

> **dsh 的三个反直觉点**：① `session/prompt` 一提交就返回，一轮结束看 `session.status: idle`；
> ② session id **不能复用**，进程一重启 dsh 侧对话历史就没了；③ `interrupt()` 是硬中断（杀进程）。
> 部署与 LiteLLM 网关要求见 [docs/dsh-worker-deploy.md](docs/dsh-worker-deploy.md)。

**切换中自动处理**：model 命名空间翻译（`claude-opus-4-7` → `provider/model:openclaw`）· workspace 文件自愈（GEMINI.md / AGENTS.md 缺失自动重写）· memory 索引重建（OpenClaw sqlite 启动扫描）。

> 延伸阅读：[Hybrid Agent Runtimes——4 个 Agent CLI 如何互相吸收对方的能力](https://blog.higcp.com/2026/05/17/hybrid-agent-runtimes/)

---

## 持久化共享记忆

<p align="center">
  <img src="assets/auto-memory.svg" alt="Auto Memory" width="900"/>
</p>

每个 bot 都有四层持久化记忆，重启、runtime 切换、迁移机器后不丢（另有第五层「会话自动召回」，见[跑起来之后会自动发生的事](#跑起来之后会自动发生的事)）：

| 层 | 内容 | 加载时机 |
|---|---|---|
| **① MEMORY.md** | bot 身份 + 用户偏好 + topic 索引（~200 行硬上限） | 每次对话自动注入 system prompt |
| **② memory/*.md** | 100+ topic 文件：`feedback_*` 经验 · `project_*` 项目 · `user_*` 偏好 · `reference_*` 参考 | 按需 Read |
| **③ shared/*.md** | 团队基础设施文档，gcsfuse 挂载 GCS 桶 | 多 bot 实时共享 |
| **④ OpenClaw sqlite 向量索引** | 启动时扫描所有 `.md`，提供 `memory_search` MCP tool | OpenClaw runtime 加成（其他 worker 用 Read+Grep） |

**自动写入**：agent 在对话中发现 user / feedback / project / reference 级别的信息时主动落盘——参考 [Karpathy LLM Wiki](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) 理念，**知识编译而非检索**。

---

## Bot 团队协作

多 bot 跨机器协作，分两层通道：

- **协调通道**：Leader 在 `#team-ops` 飞书/Discord 频道用 `@mention` 派活，Teammate 完成后 `@Leader` 汇报
- **异步通道**：`scripts/inbox-send.py` 写 Firestore `messages` 集合，对端 bot 通过 `on_snapshot` **实时推送**（不是轮询）

<p align="center">
  <img src="assets/bot-team-arch.svg" alt="Bot 团队架构" width="800"/>
</p>

```bash
# Leader 给 teammate 派任务（异步，非阻塞）
python3 scripts/inbox-send.py bunny "在 B200 上跑 Llama 4 benchmark，写到 CC Pages 给我链接"
```

**Team 角色配置**存 Firestore `bots/{name}.team`，`build_system_prompt()` 根据角色动态注入协调规则，所以 Leader 看到的 system prompt 跟 Teammate 不一样。

多阶段任务走 **Inbox 协议 V1**：`kickoff` / `progress` / `done` 三种 phase 用同一个 `task_id` 串起来。progress **不触发**对端 LLM turn（只给人看），只有 done 触发一次，把全部 progress 打包进 prompt。详见 [docs/inbox-task-protocol.md](docs/inbox-task-protocol.md)。

---

## 语音 I/O

四条独立的语音通道，可以同时开：

| 通道 | 触发 | 链路 |
|---|---|---|
| **语音消息** | 用户在飞书 / Discord 发语音 | Channel 层 STT（Gemini→Chirp2→Whisper）→ BotCore → 回复 + TTS ogg 语音摘要 |
| **Discord 常驻语音频道** | `/discordon` | bot 常驻语音频道，回复**边生成边推流**（首帧 ~0.9s），支持 DAVE E2EE、暂停/继续/重播 |
| **Zello PTT 对讲** | `/zelloon` | Zello Channel API：对讲机按住说话 → Opus 解码 → STT → 走飞书消息通道；回复反向推成 PTT 流 |
| **LiveKit 房间输出** | `/lkon` | 往同名 LiveKit 房间**额外加一路**音频（只发不收）。跟上面两个并联，不是二选一 |
| **LiveKit 浏览器通话** | `/voice` | bot 回一条链接，浏览器打开就是双向实时对话（Gemini Live + 每 bot 独立人格与音色） |

### 统一播放器 —— 一个时钟，一个位置，三个哑出口

飞书卡片上那五个按钮（⏸ ▶️ ⏪ 🔁 ⏩）**曾经只对 Discord 管用**，病根不是漏配：
实时播报走 TTS 分流点，播放控制走 py-cord 自己的 voice client，**两条路**。
于是有几个出口就有几套播放器，每加一路控制功能就得再抄一遍，抄漏了还不报错。

现在只有一个 `UnifiedPlayer`（`voice/player.py`）持有时钟和播放位置，
每 20 ms 按单调时钟对表发一帧；Discord / Zello / LiveKit 三个 sink 是**哑的** ——
给一帧写一帧，不知道自己在播第几秒。所以 seek 一次三路同时跳，**新增出口不用再抄控制逻辑**。

直播和重播也合成了同一条路：TTS 边生成边播时音频先落盘再由播放器顺读，
「正在播的这一秒」永远只有一个定义，暂停/快进在首播途中就能用。
欠载时不前进位置，只按出口各自策略补帧——Zello 不发包会掉线所以补静音，LiveKit 安静就该真安静。

### 其它约定

**音色是 bot 级配置**，存 Firestore `bots/{name}.channels.discord.tts_voice`（Gemini TTS 的 15 个 voice 任选）。流式直播和 ogg 语音消息**共用同一个来源**，没配就直接报错——不做静默兜底，避免"改了配置不生效"这类问题。

**开关都会落盘**：`/discordon` `/discordoff` `/zelloon` `/zellooff` `/lkon` `/lkoff` 写回 Firestore，跨重启保持。Zello 全网只有一个账号，`/zelloon` 会先检查是否已被别的 bot 占用（同账号双登会互踢）。

**三个出口的判断规则不一样**：Discord 和 Zello 互斥（Zello 只在 Discord 没连时顶上，它俩回答的是「人的耳朵在哪」这同一个问题）；**LiveKit 是并联的第三路** —— 两边都开就两边出声，Discord 关了就只往 LiveKit 灌。

> `/lkon` 是一条**常驻车道**，不是「说话时连、说完就断」。连 SFU 是重量级操作，
> 跟 `/discordon` `/zelloon` 一样由斜杠命令控制生死，跟 Discord 那一路各开各的。
> 房间里的本体是**单向的**：只发不收，也不是完整的 LiveKit agent，就是一根推流管道。
> **bot 与 bot 之间完全禁止说话。**

### 装 LiveKit 语音栈

`/voice` 那条浏览器通话链路由四个组件拼成，**可以分散在不同机器上**，所以安装脚本按组件装：

| 组件 | 是什么 |
|---|---|
| `sfu` | livekit-server 本体 + `/etc/livekit/config.yaml` + systemd unit |
| `frontend` | Next.js 前端 + systemd unit |
| `agent` | Gemini Live agent（接电话的那一位） + systemd unit |
| `caddy` | 反代站点片段（**drop-in，不整份覆盖主 Caddyfile**） |

```bash
# 在前端那台机器上：只装前端 + 反代，SFU 指向另一台
./deploy.sh --voice --voice-component frontend,caddy \
    --voice-frontend-domain voice.example.com \
    --voice-sfu-url ws://10.0.0.1:7880

# 安装脚本自己还有十几个旗标，deploy.sh 不逐条镜像，走逃生口原样透传
./deploy.sh --voice --voice-component caddy \
    --voice-arg --sfu-upstream --voice-arg 10.0.0.1:7880 \
    --voice-arg --allow-insecure-token

# 体检 / 只重渲染配置 / 轮换 key，全都不碰二进制
scripts/install-livekit.sh --check
scripts/install-livekit.sh --component frontend --refresh-templates
```

**三个一错就静默失败的地方**：

- **房间名就是 bot 名**，它贯穿三个进程 —— 前端拿 `?room=` 查 `--allowed-rooms` 白名单并签
  token，agent 按同一个名字读 `personas/<房间名>.md` 决定人格和音色。名字对不上不会报错，
  只会**每个 bot 都用默认人格接电话**，而三边日志全绿。
- **`--agent-name` 必须留空**（Gemini Live agent 匿名注册，走自动派发）。填了名字就变显式派发，
  两边对不上时浏览器一直转圈，**双方都不打错误日志**。
- **Caddy 用 drop-in 片段**。同一个地址出现两个站点块会让 Caddy 拒绝加载**整份配置** ——
  那台机器上所有站点一起下线。所以主 Caddyfile 里已有同名站点时脚本默认拒装，要覆盖得显式 `--force-caddy`。

细节见 [infra/livekit/README.md](infra/livekit/README.md)。

---

## Timeline —— 定时任务与长跑盯梢

一条时间线，一个 daemon，两种用法。**由第一个 bot 的 `run.sh` 以单例方式拉起**，所以 daemon 跟 bot 同环境；机器上没 bot 就不会有 daemon。

| 用法 | 工具 | daemon 行为 |
|---|---|---|
| **到点叫醒某个 bot** | `cron-tool.py` | 不推理，到点往目标 bot 的 inbox 写一句话 |
| **盯长跑任务** | `watch-task.py` | 每隔 N 秒起一个小 agent 自己判断，三态：**SKIP** 静默 / **REPORT** 贴飞书（零 turn）/ **DONE** 写 inbox 交接并自行终止 |

```bash
# 定时提醒（--cron 与 --at 按 HKT 解释）
python3 scripts/cron-tool.py add --target <bot> --in 10m --message "..."
python3 scripts/cron-tool.py add --target <bot> --cron "0 9 * * MON-FRI" --message "..."
python3 scripts/cron-tool.py list|remove <job_id>

# 盯一个训练/压测，有进展才出声
python3 scripts/watch-task.py create --name t80 --interval 120 --model sonnet \
    --notify-bot <bot> --max-age 7200 \
    --prompt "读 /tmp/t80.log 判断进度。出现 TRAINING COMPLETE 或 Error 时用 DONE。没变化就 SKIP。"
python3 scripts/watch-task.py list|stop <name>
```

**设计要点**：

- **通知与触发事件走不同通道**。REPORT 用 `feishu-notify.py` 直接贴消息，**零 turn 零 token**；DONE 写 inbox，触发主进程一次完整 turn 来接手。别让"看一眼就行"的播报去烧 turn。
- **探针档位自选**：`--model haiku`（看日志变没变，默认）/ `sonnet`（要读懂内容再判断）/ `opus`（要做真取舍）。
- **任务钉在创建它的机器上**。每条记录带 host 归属，多机共驱一条时间线靠 Firestore 事务抢占；没有 host 归属的记录会被直接删除。
- **有硬上限**：`--max-age` 默认 6 小时自动收，`--stall-after` 连续无进展算疑似卡住。**不要往系统 crontab 里塞会调 LLM 的东西**——那种条目没有 owner、`list` 看不见、不会自终止。

设计细节见 [docs/task-scheduler-design.md](docs/task-scheduler-design.md)。

---

## 默认部署的 Skill（25 个公共）

每个 skill 是 `skills/{name}/SKILL.md` 加可选的 `scripts/` 和 `references/`。**deploy.sh 只装 `config/skill-allowlist.txt` 里放行的**（是 `cp -a` **不是 symlink**，所以改了源码要重跑 deploy 才生效）——仓库里另有 23 个低频 skill，源码都在、默认不装，需要时在 allowlist 加一行再跑 deploy 就回来。新建 skill 用 `skill-creator` 自举。

| 分类 | Skills |
|---|---|
| **知识与记忆** | `wiki`（Quartz Wiki + 9 个 MCP tools）· `session-handoff`（会话崩了写交接）· `tpuguru`（TPU 训练配置顾问：CPU 上 AOT 编译判显存、读 profile、定位静默错误） |
| **多媒体生成** | `imagen-generator` · `tts-generator`（15 voice + 情绪标签）· `music-generator`（Lyria）· `deck-builder`（PPT / Google Docs）· `live-canvas`（实时白板讲解）· `multimodal-explainer`（讲解文档 + 内嵌 TTS 语音段） |
| **浏览器 / 阅读** | `browser-cli`（CDP 直连；一次页面快照 ~350 token，走 MCP 是 15-20K）· `wechat-reader`（公众号文章，绕验证码） |
| **飞书** | `feishu-mail`（企业邮箱收发）· `feishu-user-msg` |
| **生活 / 本地** | `weather-forecast`（香港天文台 + Open-Meteo）· `hk-bus`（Maps + KMB/Citybus 实时到站）· `hk-share-award-tax-dipn38`（香港股票报税 DIPN 38） |
| **运维** | `smoke-test`（部署后健康检查）· `cc-pages-backup` · `bot-config` |
| **元能力** | `skill-creator`（自举）· `agent-teams`（团队协调）· `evolution`（三方互评优化 worker）· `notify`（多平台通知）· `chat-style` / `page-style`（输出风格，注入式） |

> 另有 5 个 skill 依赖内部环境（内网 MCP、专有集群工具等），装在 `$PRIVATE_SKILLS_DIR`（默认 `~/private-skills`），
> 过同一份 allowlist，**不在本仓库、也不在这份清单里**。所以一台全量部署的机器上是 30 个。

## 跨 Worker 通用脚本

不依赖具体 worker 的运行时能力，所有 bot 都能调：

```bash
# 真并行多个 LLM sub-agent（每个独立推理 + bash + read）
python3 scripts/subagent-parallel.py --inline '{"tasks":[{"label":"A","prompt":"..."}]}'

# 定时 / 盯梢（见上面 Timeline 章节）
python3 scripts/cron-tool.py   add|list|remove ...
python3 scripts/watch-task.py  create|list|stop ...

# 只发通知，零 turn 零 token（跟"写 inbox 触发 turn"是两回事）
python3 scripts/feishu-notify.py "跑到第 2 步了"

# 自查 model / cost / token / 历史 turns
python3 scripts/session-status.py <bot> [--days N]

# 安全自重启（agent 不能 kill 自己的父进程，用这个写 marker 走 exit-42）
BOT_NAME=<bot> python3 scripts/self-restart.py --note "重启后要做的事"

# 图片 / 语音生成
skills/imagen-generator/scripts/imagen-generate.sh "prompt" --aspect 16:9
skills/tts-generator/scripts/tts-generate.py "[casually] hello"
```

---

## 跑起来之后会自动发生的事

这些默认开启、用户看不见，但**在花钱或在改写 prompt**，部署前值得知道：

| 机制 | 代码 | 它干什么 | 怎么关 |
|---|---|---|---|
| **会话自动召回（记忆第五层）** | `utils/session_recall.py` + `session_search.py` | 消息超过一定长度时，自动到历史会话里检索相关片段**前置注入 prompt**；每 turn 还起一次小模型给召回结果打相关性分。本地 SQLite FTS5 索引 | 见 `core/bot.py` 里的召回开关 |
| **GBrain 索引注入** | `utils/gbrain_index.py` | 启动时把知识库索引塞进 system prompt，吃 cold-start token | `bots/{name}.gbrain_index.enabled = false` |
| **Vertex 用量策略兜底** | `utils/usage_policy_fallback.py` | 撞到 Usage Policy 限制时**静默换一个模型用 SDK 重发** —— 你拿到的回复可能不是配置里那个模型出的 | 看日志里的 fallback 记录 |
| **入站消息防抖** | `utils/inbound_debouncer.py` | 连发几条消息会被合并成一次 turn（bot 会先「愣一下」），省 token | — |

### 语音相关的两个标签

- `<voice-summary>` —— 文字回复末尾加这个，内容会被 TTS 念出来做口语摘要
- `<voice-file>/tmp/xxx.ogg</voice-file>` —— 已经生成好的 ogg 直接发出去（tts / music skill 的产物走这条）

### 聊天平台之外的入口

`tools/cc-api.py` 是一个 HTTP 入口，让 Siri 快捷指令这类外部客户端也能给 bot 发消息，
不必经过飞书/Discord。配套 `tools/board-push.sh` 服务 `live-canvas` skill 的实时白板。

### 发布 HTML 到 CC Pages

```bash
scripts/publish-cc-page.sh <本地html> [--to pages|assets|both]
```

> **内部文档必须显式 `--to pages`** —— 默认 `both` 会同时传一份到无鉴权的公开路径。

---

## 你需要准备什么

| 必备 | 说明 |
|---|---|
| **GCP 项目** | Vertex AI（Claude / Gemini 模型）+ Firestore（配置 + inbox + logs） |
| **聊天平台 Bot** | 飞书 / Discord / 钉钉任选（推荐飞书） |
| **Linux 机器** | GCE VM、gLinux、WSL、Ubuntu/Debian 均可。Python 3.10+, Node.js 20+ |

| 可选 | 用处 |
|---|---|
| **GCS 桶** | CC Pages（Web 报告）+ 跨机器共享 memory（gcsfuse 挂载） |
| **MCP API keys** | GitHub · Context7 · Jina——各解锁一个 MCP server |
| **Zello 账号** | PTT 对讲通道（开发者 token 由本地私钥每次登录现签） |

> **Python 3.13+ 注意**：`audioop` 已被 PEP 594 移除，Discord 语音 sidecar 在新系统上需要先装 `audioop-lts`。音色配置模块 `voice/tts_config.py` 已刻意做成零重依赖，不受影响。

---

## ⚠️ 安全边界（部署前请务必读完）

**这个项目的本质是：把聊天消息变成你机器上的 shell 命令。** agent 拥有 Read / Edit / Bash
和所有 MCP，权限等同于跑它的那个 Linux 用户。请按这个前提评估风险。

| 风险 | 现状 | 你该做什么 |
|---|---|---|
| **谁能使唤它** | `allowed_user_ids` / `allowed_open_ids` **默认为空 = 任何人都能对话** | 部署第一件事就是配白名单。群聊里还要确认 bot 只响应被 @ 或指定 chat |
| **它能干什么** | 任意 shell、读写整个 home、调用全部 MCP。没有沙箱 | 用**独立的 Linux 用户**跑，别用你的主账号；敏感目录别放在它的 `work_dir` 下 |
| **凭据放在哪** | 平台 token、API key 存 Firestore，不进 git | 给 Firestore 配 IAM 白名单；`.env` 只放 project + database 两个非敏感值 |
| **多用户之间** | 会话隔离，但**文件系统共享** —— A 建的文件 B 的 agent 读得到 | 别把「多用户」当成「多租户」，它不是 |
| **prompt injection** | agent 会读网页、PDF、别人发的消息，这些内容可能包含指令 | 别让它在能碰生产凭据的机器上处理不可信输入 |
| **成本** | 每条消息就是一次模型调用，长会话会带大量 cache_read | 用 `/status` 和 `scripts/session-status.py` 盯用量；探针类任务挑 haiku 档 |

> 一句话：**当作「给别人一个你机器上的 shell」来对待**，而不是当作一个聊天机器人。

---

## 快速开始

```bash
# 1. 克隆
git clone https://github.com/yangwhale/CloseCrab.git && cd CloseCrab

# 2. 配置 Firestore（只填 project + database，其它走 Firestore）
cp .env.example .env && vim .env

# 3. 一键部署（交互式引导 API keys，会装 Claude Code + Gemini CLI + Skills + Python 依赖）
./deploy.sh

# 4. 创建 bot（默认 channel 推荐飞书）
python3 scripts/config-manage.py create mybot --channel feishu \
    --app-id "cli_xxxxxxx" --app-secret "xxxxxxxxxxxx"

# 5. 启动（run.sh 是带自动重启的 wrapper，同时负责单例拉起 cron-daemon）
nohup ./run.sh mybot > /tmp/mybot.log 2>&1 &
```

> **Pro tip**：已经装了 Claude Code？在这个目录跑 `claude`，然后说"按照 README 帮我部署成飞书 bot"——它会读这份文档帮你搞定全程。

### 开机自启

```bash
# 三台机器的 @reboot 都调它；幂等，随时可手动跑验证
scripts/boot-autostart.sh [--check]
```

顺序：补 cron 最小环境 → 等 DNS → gcsfuse → OpenClaw Gateway → `launcher.sh start all`。**cron-daemon 不在这里起**，由第一个 bot 的 run.sh 拉起，这样它跟 bot 拿到同一份 PATH。

---

## 平台配置详解

> 飞书是 CloseCrab 的 **一等公民**——下面的配置最完整。Discord 和钉钉是基础支持。

### 飞书 / Lark（推荐）

飞书是 CloseCrab 主力平台，配套 4 类事件订阅 + 4 类回调 + 完整命令体系。**只复制 App ID 和 Secret 是远远不够的**，需要额外配置以下内容：

#### Step 1 — 创建应用 & 拿凭据

1. 打开 [飞书开放平台](https://open.feishu.cn/app) → **创建企业自建应用**
2. 在 **凭证与基础信息** 复制 `App ID`（形如 `cli_xxxxxxx`）和 `App Secret`
3. Lark 海外版同样流程，在 [Lark Developer](https://open.larksuite.com/app) 操作

#### Step 2 — 事件与回调（4 类必备订阅）

进 **事件与回调 → 事件订阅**，订阅方式选 **长连接**（CloseCrab 不需要 webhook URL），添加以下 4 个事件：

| 事件名 | API 标识 | 作用 |
|---|---|---|
| **消息接收** | `im.message.receive_v1` | 基础：用户发文字 / 语音 / 卡片消息给 bot |
| **消息表情回应** | `im.message.reaction.created_v1` | **点赞功能**：用户给 bot 上一条消息加 emoji 当快捷指令 |
| **卡片回调** | `card.action.trigger`（自动绑定，无需单独订阅）| 卡片按钮 / 下拉菜单点击事件 |
| **机器人菜单** | `application.bot.menu_v6` | **斜杠命令的回调**：用户点击 bot 头像里的菜单项 |

> ⚠️ **常被遗漏的两项**：`reaction.created_v1` 和 `bot.menu_v6` 默认不订阅，导致用户给 bot 加 👍 没反应、点 bot 菜单没反应。

#### Step 3 — 权限管理

进 **权限管理**，申请以下 scope：

| 权限组 | 子权限 | 用途 |
|---|---|---|
| **`im:message`** | `im:message`（接收）· `im:message:send_as_bot`（发送）· `im:message.reaction:write`（加 emoji 反应）| 文字 + 语音 + 卡片 |
| **`im:chat`** | `im:chat:readonly` | 区分单聊/群聊（reaction 处理用到） |
| **`im:resource`** | `im:resource` | 下载语音 / 图片附件 |
| **`contact:user.base:readonly`**（可选）| | 拿到用户名做日志展示 |

#### Step 4 — 机器人菜单配置

进 **机器人能力 → 自定义菜单**，`event_key` 填命令名（带不带 `/` 都行，bot 会自动规范化）。推荐配这 8 个：

| 显示名 | event_key | 作用 |
|---|---|---|
| 📊 状态 | `status` | 显示当前 worker / model / cost / token 用量卡片 |
| 🔄 重启 | `restart` | 重启 bot 进程（用 run.sh 的 exit 42 触发） |
| 🛑 停止 | `stop` | 中断当前 turn（同 "停" "取消" 等关键词） |
| 🧹 结束 session | `end` | 清空当前 session 上下文 |
| 📋 Session 列表 | `sessions` | 用卡片+下拉切换历史 session |
| 📈 Context | `context` | 展示当前 context window 使用率 |
| 📚 文档 | `docs` | 飞书内显示 CloseCrab 文档链接 |
| 🎙️ Discord 语音 | `discordon` | 让 bot 连进 Discord 常驻语音频道 |

**完整命令集（25 个，直接发消息也能用）**：

| 分组 | 命令 |
|---|---|
| 会话 | `/status` `/end` `/restart` `/stop` `/context` `/sessions` `/docs` |
| 模型与推理档位 | `/model` `/low` `/medium` `/high` `/xhigh` `/think` `/mode` `/mcp` |
| 上下文压缩 | `/cmp`（透传 Claude Code 的 compact） |
| 语音 | `/voice`（LiveKit 浏览器通话）· `/discordon` `/discordoff` · `/zelloon` `/zellooff` · `/lkon` `/lkoff`（LiveKit 房间输出）· `/hlson` `/hlsoff`（HLS 直播） |

#### Step 5 — Reaction 快捷指令（点赞语义）

用户给 bot 上一条消息加 emoji，会被合成为一段"用户表态"消息发给 LLM。**约束**：只对 **bot 自己发出的消息** 上的 reaction 响应（避免群里别人互相 reaction 触发 bot）。

| Emoji | 飞书 type | 语义 |
|---|---|---|
| 👍 | `THUMBSUP` | 批准 / 满意 / 继续 |
| 👌 | `OK` | 确认收到 |
| ✅ | `AGREE` | 同意 |
| ❌ | `X` | 否决 / 取消刚才的提议 |
| 🙅 | `NO_GOOD` | 否决 / 不要这样做 |
| ❓ | `QUESTION` | 希望进一步解释 |
| 🤔 | `THINKING` | 希望深入分析 |

其他 emoji 默认不映射，由 LLM 自行判断是否响应。

#### Step 6 — 卡片按钮回调

bot 发的交互卡片（如 `ExitPlanMode` 审批卡、`/sessions` 切换卡）的按钮 / 下拉菜单点击，通过 `card.action.trigger` 事件回传。卡片用 `_decode_feishu_card_action()` 校验：
- 发起人必须是原 chat 的用户（防止群里别人点别人的卡片）
- 卡片必须未过期（默认 1 小时）
- 卡片必须在当前 session 上下文

无需额外订阅，绑定卡片即生效。

#### Step 7 — 发布

创建版本 → 申请发布 → 管理员审批通过后，bot 才能在企业内使用。

#### Step 8 — 把凭据填到 Firestore

```bash
python3 scripts/config-manage.py create mybot --channel feishu \
    --app-id "cli_xxxxxxx" --app-secret "xxxxxxxxxxxxx"

# 可选：白名单 + 日志群。set 用 Firestore 点号路径，值按 JSON 解析
python3 scripts/config-manage.py set mybot channels.feishu.allowed_open_ids '["ou_xxx","ou_yyy"]'
python3 scripts/config-manage.py set mybot channels.feishu.log_chat_id '"oc_zzzz"'
```

> 主通道 2027-01-01 起改名 host：`--channel host` 会写 `active_channel: host` 和 `channels.host`（之后 set 也写 `channels.host.…`）。
> 上面按旧名 `feishu` 写的照样能用；已有的 bot 用 `scripts/migrate-feishu-to-host.py` 迁移（默认只打印）。

#### Step 9 — 选填：飞书企业邮件

每个 bot 可独立配置企业邮件，详见 [docs/full-reference.md](docs/full-reference.md)。

---

### Discord

1. 打开 [Developer Portal](https://discord.com/developers/applications) → **New App** → 改名 → **Bot** 子页 → 复制 Token
2. 开启 **Message Content Intent**（必须，否则收不到消息内容）
3. **OAuth2 → URL Generator**：勾 `bot` + `applications.commands`，权限勾 `Send Messages` `Read Message History` `Connect`（语音）`Speak`（语音）
4. 拿生成的邀请 URL 邀请到 server
5. 配置到 Firestore：

```bash
python3 scripts/config-manage.py create mybot --channel discord --token "DISCORD_TOKEN"
python3 scripts/config-manage.py set mybot allowed_user_ids '[123,456]'
```

Discord 自带 9 个 slash command（`/status` `/end` `/restart` `/stop` `/docs` `/context` `/sessions` `/say` `/leave`），bot 启动时自动注册到 Server。

**常驻语音频道**（可选）：active channel 是飞书时，也能让 bot 额外连一条只做语音输出的 Discord 连接。配 `channels.discord.voice_sidecar=true` + `voice_channel_id` + `tts_voice`，或运行时发 `/discordon`（会落盘，跨重启保持）。

---

### 钉钉（基础支持）

1. [钉钉开放平台](https://open-dev.dingtalk.com/) → **企业内部开发** → 创建应用
2. 复制 `Client ID` + `Client Secret`
3. 开启 **Stream 模式**（CloseCrab 长连接），勾 **企业内机器人** 权限
4. 配到 Firestore：

```bash
python3 scripts/config-manage.py create mybot --channel dingtalk \
    --client-id "dingxxxx" --client-secret "xxxxxxxxxxxx"
```

钉钉只支持文字消息，不支持语音 / 斜杠命令 / 卡片按钮回调。

---

### web —— 自建网页入口（跟上面三个不是一类）

前三个是**平台适配器**：用各家 SDK 建长连接、等平台把消息推进来。`web` 没有平台 ——
它自己起一个 aiohttp server，交互是**请求–响应**：前端 POST 一条消息，跑完才返回。
给「只有网页、没有 IM」的对外 bot 用。

```bash
python3 scripts/config-manage.py create mybot --channel web --web-port 8080
```

改它之前记住三条差异：

1. **没有主动推送。** `send_message()` 只能把文本塞进 `_history` 等前端轮询，别指望像飞书那样随时 push 卡片。
2. **交互式工具一律 auto-continue。** 网页上没有按钮，ExitPlanMode 按 `approved`、AskUserQuestion 取第一项。
   不这么做，控制请求会一直挂到 BotCore 的 user lock 超时。
3. **出站文本必须走 `_emit()`**，它调 `sanitize_outbound()` 做确定性删除（装饰块、内网域名、本机路径）。
   这个 channel 面向**外部用户**——靠 system prompt 自觉压不住另一个 prompt 注入的东西，所以在 channel 层兜死。
   **新增对外 channel 时复用这个函数。**

---

## 平台功能对比

| 功能 | 飞书 / Lark | Discord | 钉钉 |
|---|---|---|---|
| 文字消息 | ✅ | ✅ | ✅ |
| 语音输入 STT | ✅ 语音消息 | ✅ 语音频道 | — |
| 语音摘要 TTS（ogg） | ✅ | ✅ | — |
| 常驻语音频道实时推流 | — | ✅ `/discordon`（DAVE E2EE） | — |
| LiveKit 浏览器通话 | ✅ `/voice` | — | — |
| Zello PTT 对讲 | ✅ 消息回灌飞书 | — | — |
| 交互卡片 | ✅ animated card · streaming card · 卡片按钮回调 | edit + emoji | — |
| 点赞 → 快捷指令 | ✅ 7 种 emoji 语义 | — | — |
| 命令 | ✅ 25 个 | ✅ 9 个 slash command | — |
| 消息引用 | ✅ | ✅ | — |
| 连接方式 | WebSocket (lark_ws 长连接) | Discord Gateway | Stream |

---

## 急刹车

任何平台发以下关键词立即中断当前 turn：

`停` `stop` `取消` `算了` `打住` `急刹车` `停下` `别做了` `不要了`

中断不是 SIGINT，是通过 worker 自己的协议传过去（Claude socketpair / ACP `session/cancel` / SSE close），保证 agent 干净退出。

---

## 运维工具

```bash
# 本地 bot 管理（内部直接调 run.sh，不另抄重启循环）
scripts/launcher.sh start|stop|restart|status|logs <bot>

# 开机自启（幂等）
scripts/boot-autostart.sh [--check]

# 健康检查（进程 / Firestore / worker secrets / 日志活性 / 近期错误）
scripts/closecrab-smoke-test.sh <bot> [--json] [--actions]

# 远程部署（多 bot 调度）
scripts/dispatch-bot.sh deploy <bot> <host>   # 三种动作签名不同，别套同一个模板
scripts/dispatch-bot.sh move   <bot> <host>
scripts/dispatch-bot.sh recall <bot>          # 不收 host
scripts/dispatch-bot.sh check  <ssh_host>     # 只收 host，不收 bot

# Runtime 切换
scripts/config-manage.py set-worker-type <bot> claude|openclaw|kilo|gemini|dsh

# LiveKit 语音栈（按组件装/体检/轮换 key，见「装 LiveKit 语音栈」）
scripts/install-livekit.sh --component sfu,frontend,agent,caddy [--check|--refresh-templates]

# Bot 间消息（Firestore inbox，on_snapshot 实时推送）
scripts/inbox-send.py <target> "<msg>"

# 记忆同步备份（GCS + private repo）
scripts/sync-memory.sh --push|--pull
```

### 退出码约定（run.sh 行为）

| 码 | 含义 | 重启 |
|----|------|------|
| `42` | `/restart` 或 `self-restart.py` | 立即重启 |
| `130` / `137` / `143` | SIGINT / SIGKILL / SIGTERM | 不重启 |
| `1` | 配置错误 | 不重启 |
| 其他非零 | 崩溃 | 重启（连续 >10 次停止） |

---

## ⚠️ Claude Code CLI 升级注意事项

> **别随便升级**。Claude Code CLI 没有 auto-upgrade，所有升级都是手动 `claude install <version>`。历史上 **2.1.144 / 2.1.145 出现过 900K 上下文 regression**，所以每次升级前**必须**先验证「上下文有没有被卡死在 200K」。

### 历史 regression（2026-05-21 二分法实测）

| 版本 | 状态 | 行为 |
|------|------|------|
| 2.1.143 | ✅ 当时的良品 | autoCompactWindow=900000 生效，peak cache_read 369K 无 compact |
| 2.1.144 | ❌ Compact thrashing | 5 分钟内 3 次 compact；post-compact 仅 20K 可用预算 |
| 2.1.145 | ❌ Cap 钳死 ~200K | 不 thrash 但完全锁死 900K 配置 |
| **2.1.226** | ✅ **当前主力** | 2026-08-09 实测：peak cache_read **805K**，新增 compact **0** |

根因（反编译验证）：`Math.min(jL() cap, autoCompactWindow) - min(CqH(H), 20000)`，144 改了 compact decision function 让 `autoCompactWindow` 失效。

### 升级前必检清单

```bash
# Step 1: 记下当前良品版本（旧版本留在 versions/ 目录里当回滚点）
readlink ~/.local/bin/claude

# Step 2: 装目标版本（原生 installer 只换 symlink）
~/.local/bin/claude install <target-version>

# Step 3: 拿一个非主力 bot 做压力测试，让它连读 5 个大文件
python3 scripts/inbox-send.py <test-bot> "请依次 Read 这 5 个大文件不要停 ..."

# Step 4: 验收标准（两项都要满足才算 PASS）
#   ✅ peak cache_read > 250K        （证明 cap 没被钳到 200K）
#   ✅ 本次新增 compact 事件 = 0      （证明没 thrash）

# Step 5: 失败 → 立即回滚
~/.local/bin/claude install <known-good-version>

# Step 6: PASS 才推全 fleet
```

> **两个测量陷阱**：
> 1. `claude --version` 查的是 **PATH 上**那个（可能是 npm 装的），**不是 bot 实际调用的**。要问就问代码：`_resolve_config(bot)["claude_bin"]` 再对它 `--version`。
> 2. 别把 `claude_bin` 写成 `versions/2.1.143` 这种**绝对版本路径**——那会让该 bot 永远停在那个版本，`claude install` 换的是 symlink，绕不过绝对路径。统一指向 `~/.local/bin/claude`。

---

## 文档

| 文档 | 内容 |
|---|---|
| [完整参考](docs/full-reference.md) | 详细部署指南、配置参考、故障排查 |
| [Wiki 部署指南](docs/wiki-deploy.md) | 在新机器上从零跑起 Wiki：v1/v2 差异 · WIKI_REPO 归属 · **一条命令装 MCP**（`scripts/install-wiki-mcp.sh`）· 中文检索的坑 |
| [Timeline 设计](docs/task-scheduler-design.md) | cron-daemon 单例、watch-task 三态协议、多机事务抢占 |
| [Inbox 任务协议 V1](docs/inbox-task-protocol.md) | kickoff / progress / done 三阶段，progress 旁路省 turn |
| [OpenClaw 部署指南](docs/openclaw-deploy-quickstart.md) | OpenClaw Gateway + agent.json 配置 |
| [OpenClaw Worker 设计](docs/openclaw-worker-design.md) | ACP 协议、per-bot session 路由、context 压缩 |
| [Kilo Worker 设计](docs/kilo-worker-design.md) | HTTP SSE、part.delta + emitted_len 不变量 |
| [DSH Worker 部署](docs/dsh-worker-deploy.md) | DeepSeek Harness + LiteLLM 网关要求、profile patch 的两条反直觉规则 |
| [LiveKit 语音栈](infra/livekit/README.md) | 四组件分机部署、房间名契约、Caddy drop-in |
| [语音部署速查](docs/voice-deploy-quickstart.md) | STT/TTS 与语音通道的上手步骤 |
| [CI 与本地复现](docs/ci.md) | GitHub 上每次 push / PR 跑的三件事（pytest · ruff · 泄露扫描）和本地一模一样的跑法；依赖升级见 [requirements/README.md](requirements/README.md) |
| [GBrain 集成指南](docs/gbrain-integration.md) | PGLite memory bank + OAuth MCP + per-bot 独立部署（可选） |
| [博客: Hybrid Agent Runtimes](https://blog.higcp.com/2026/05/17/hybrid-agent-runtimes/) | 4 个 runtime 互相吸收能力的设计哲学 |

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines.

## License

Copyright 2025-2026 Chris Yang (yangwhale). Apache License 2.0 — see [LICENSE](LICENSE).
