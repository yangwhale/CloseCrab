# CloseCrab 代码结构：现状、目标结构与搬家方案

> 状态：设计稿（2027-01-01）；**第 0～6 批已执行**（2027-01-02，`night/e2-move`）；**四个归档 A1～A4 已执行**（2027-01-02 白天，`day/archive-20270102`，待实机回归）；记录见第九节。第 7、8 批、第 9 批未做。
> 执行前提：「测试挪进 `tests/`」和「源码异常处理」这两个分支已经合并。执行的人照第六节分批做，
> 每批做完回来在第九节打勾、把实际情况写进去。
>
> 配套文件：
> - [`scripts/arch-deps.py`](../scripts/arch-deps.py)：依赖分析、分层校验、import 静态核对（只用标准库，不执行被分析的代码）
> - [`docs/architecture-moves.tsv`](architecture-moves.tsv)：搬迁对照表的机器可读版（第三节的表就是它），含拆文件的符号级分配
> - 自测：`tests/test_arch_deps.py`

## 零、一页纸结论

- **现状**：模块顶层 import **没有循环**；把函数里的 lazy import 也算上，就有一个 18 个模块的大环，外加一个两模块的小环。
  包这一级，7 个包连成一个环。最大的「下层依赖上层」是 `core/bot.py`：它在 core 里，却依赖全部 worker、30 处 voice、14 处 ui。
  环基本都是靠函数里的 lazy import 绕开的。
- **目标**：10 个包加根上的 `main` / `system_prompt` / `constants`，共 9 层（第二节）。关键是三件事：
  1. BotCore 从 `core/` 搬到新包 `bot/`；
  2. `utils/` 拆散，归到 `infra/`、`core/`、`speech/`；
  3. `voice/` 拆成 `speech/`（识别与朗读）、`playback/`（说话队列与播放）、`livekit/`（传输）、`app/`（App 功能）四块。
- **大文件**：6 个按现有函数 / 类边界切开。两个大类 `HostChannel`、`BotCore` 用「一个职责一个 mixin 文件」拆；
  `discord_voice_sidecar.py` 和 `livekit_out.py` 是模块级函数加大量全局变量，按符号分配（整张表在 tsv 里），
  共享的可变全局集中到一处，其他文件一律写成 `模块.变量` 来访问。
- **改名只改名不副实的**，共 14 项（第三节 3.4）。**日志 logger 名一律不改。**
- **归档**：Zello＋HLS、Discord 语音通道、浏览器 `/voice` 通话（`livekit_io`）、数字人（`avatar_*`）可以干净移走，
  但都要改 LiveKit 出声热路径上的共用代码。**建议白天带实机回归单独做，并且放在拆 `discord_voice_sidecar` 之前**。
  先归档，要搬的代码和测试会少一大块。
- **兼容**：仓库外没有任何地方 import 被搬的模块，Firestore 配置和 systemd 单元里也没有模块路径。
  例外只有一个：`deploy.sh` 拷到各机器 `~/.claude/skills/` 的 skill 副本，要等下次 deploy 才会更新。
  因此**仓库内全部改调用方**，只给这些副本用到的 4 个旧路径留转发壳，等全部机器重新 deploy 后删掉。
- **批次**：今晚做第 0～6 批，都是纯搬家，不碰语音热路径的逻辑。第 7、8 批和归档白天做。依赖倒置放在第 9 批，是真重构，单独排期。
- **需要 Chris 决定的事**见第八节。第一条是个安全问题：有两个 bot 没设 `gbrain_index.enabled`，代码默认当作开，
  其中一个是对外的网页 bot，日志里有它把 GBrain 索引注入 system prompt 的记录。

---

## 一、现状依赖

### 1.1 怎么算的

```bash
python3 scripts/arch-deps.py packages     # 包级矩阵 ＋ 包级环
python3 scripts/arch-deps.py cycles       # 模块级强连通分量，分「只算顶层边」和「含 lazy」两份
python3 scripts/arch-deps.py modules closecrab.core.bot   # 某个模块的全部出边（带行号和写法）
```

每条依赖按写法分三种：`top` 是模块顶层 import，加载本模块就会加载对方，成环会真的炸；
`lazy` 是函数体里的 import，跑到才加载；`type` 是 `if TYPE_CHECKING:` 里的，运行时不加载。

### 1.2 数字（2027-01-01，`night/prod-20270101`）

| 包 | 文件数（含 `__init__`） | 最大的文件 |
|---|---|---|
| `channels/` | 9 | `host.py` 6430 行、`livekit.py` 2048、`discord.py` 1494 |
| `core/` | 20 | `bot.py` 3099 行 |
| `ui/` | 8 | `cards.py` 874 |
| `utils/` | 21 | `stt.py` 801 |
| `voice/` | 31 | `discord_voice_sidecar.py` 5993 行、`livekit_out.py` 1862、`zello_voice_sidecar.py` 1532、`livekit_io.py` 1450 |
| `workers/` | 11 | `openclaw_acp.py` 2375 |
| 根 | `main.py` 1064、`constants.py` 186 | |

包级依赖（条数，top / lazy / type）里最说明问题的几行：

| 方向 | top | lazy | type | 说明 |
|---|---|---|---|---|
| core → workers | 8 | 0 | 0 | 全在 `core/bot.py` 顶部：BotCore 要建 worker |
| core → voice | 0 | 30 | 0 | `bot.py` 25 处（其中 `bot_voice_client` 13），`playback_commands` 2、`self_restart` 2、`reactions` 1 |
| core → ui | 0 | 14 | 0 | 全在 `bot.py` |
| core → channels | 0 | 0 | 1 | `bot.py` 类型注解 |
| utils → channels | 0 | 1 | 0 | `feishu_notify` → `channels.host`（借 `HostChannel._build_reply_card`） |
| ui → voice | 0 | 1 | 0 | `ui/store` → `app_chat_shadow`（借生成行 id 的小函数） |
| voice → channels | 0 | 1 | 1 | `app_quote` → `channels.host`（借命令表 `_TEXT_COMMANDS`）；`livekit_io` 类型注解 |
| workers → utils | 0 | 1 | 0 | `dsh_worker` → `utils.gcp_env`，正常 |

### 1.3 循环

- **只算顶层边：0 组。** 所以今天能 import 起来。
- **含 lazy：2 组。**
  - **18 个模块一个环**：`channels.host`、`core.playback_commands`、`core.self_restart`、`core.stop_commands`、
    `utils.feishu_notify`、`utils.firestore_inbox`，加上 voice 下的 `app_attention`、`app_audio`、`app_chat_shadow`、`app_files`、
    `app_quote`、`bot_profile`、`bot_voice_client`、`discord_voice_sidecar`、`livekit_io`、`livekit_out`、`playback`、`zello_voice_sidecar`。
    环的骨架是四个文件互相调用：`livekit_out`、`discord_voice_sidecar`、`playback`、`bot_voice_client`。
    其中 `livekit_out` 在 `_session()` / `start()` 里替上层把 App 功能挂到房间上，它们又回头 lazy import `livekit_out`。
    `core.playback_commands` ⇄ `bot_voice_client` 这一对把 core 也卷了进来。
  - **`core.reactions` ⇄ `voice.app_react`**：`reactions` 借 `app_react.canonical`，`app_react` 借 `reactions` 的语义表。

### 1.4 反向依赖清单（下层依赖上层）

按目标分层判断。同一包内部的互相引用不算。

| # | 依赖 | 根因 | 处理（批次见第六节） |
|---|---|---|---|
| R1 | `core.bot` → workers / voice / ui / utils | BotCore 不是领域逻辑，是装配中枢，放错了包 | 整体搬到 `bot/`（第 4 批） |
| R2 | `core.self_restart` → `voice.bot_voice_client` | 自重启要说话、要等说完 | 搬到 `bot/self_restart.py`（第 3 批） |
| R3 | `core.playback_commands` → `bot_voice_client`、`playback` | 一个文件里既有纯口令匹配，又有驱动播放器的执行 | 拆开：匹配留在 `core/playback_intent.py`，执行搬到 `bot/playback_commands.py`（第 2、3 批） |
| R4 | `core.reactions` ⇄ `voice.app_react` | 表情表放在上层 | `COMMON`、`MORE`、`ALLOWED`、`_VS16`、`_CANON`、`canonical` 下沉到 `core/reactions.py`，`app/react.py` 从那里导入（第 2 批） |
| R5 | `ui.store` → `voice.app_chat_shadow` | 借 `new_line_body` 和 `UI_PREFIX` | 下沉到新文件 `core/line_ids.py`；`chat_shadow`、`host`、`bot` 也改从那里导入（第 2 批） |
| R6 | `utils.feishu_notify` → `channels.host` | 借 `HostChannel._build_reply_card`，它是纯函数 | 和 `_md_table_to_column_sets`、`_flush_text_buffer`、`_MD_PATTERN`、`_CARD_REQUIRED_PATTERN` 一起挪到 `infra/feishu_reply_card.py`；`HostChannel` 上留同名 staticmethod 别名，因为测试和脚本按类属性调用（第 2 批） |
| R7 | `voice.app_quote` → `channels.host` | 借 `_TEXT_COMMANDS` | 命令表挪到 `core/text_commands.py`，`app_quote` 的 `_BOTCORE_COMMANDS` 一起放过去（第 2 批） |
| R8 | `core.turn_title` → `utils.info_scorer._get_client` | 借 LLM 客户端，而且借的是私有名 | 改名 `info_scorer.get_client`；`turn_title` 改成由调用方（BotCore）传 `client=`（第 2 批） |
| R9 | `livekit_out` 的 `_session()` / `start()` → app 功能（history、audio、attention、profile、avatar、playback RPC、reply RPC） | 传输层在替上层装配 | 第 9 批：装配挪到 `app/wiring.py`，由 bot / 通道启动时调用；`room` 只提供 `add_room_handler` / `on_start` 钩子 |
| R10 | `livekit_out._still_playing` → `playback` | 传输层问播放器在不在播 | 第 9 批：改成由 playback 注入的回调 |
| R11 | `discord_voice_sidecar` 共用部分 → `livekit_out` 的 App 同步函数（`publish_reply_*`、`local_*`、`wait_local_done` 等 22 处） | 播放这一层直接驱动 App 设备同步 | 第 9 批：`speak_queue` 暴露一个设备同步钩子，由 `app` 注册实现 |
| R12 | sidecar 的 `_write_buf_file` → `app_audio.clear_unsynthesized` | 重播缓存写盘时通知历史音频 | 同 R11 |
| R13 | `livekit_out._register_playback_rpc` → `bot_voice_client.get_client` | RPC 处理器直接找门面 | 第 9 批：`BotVoiceClient.start()` 把 `rpc` / `progress` 注册进去 |
| R14 | `playback` / `bot_voice_client` → `zello_voice_sidecar`；sidecar 共用部分 → Discord 部分 | 停用的出口还接在播放器上 | 归档时消失（第四节） |

用搬迁表预演搬完以后的违规：

```bash
python3 scripts/arch-deps.py layers --planned docs/architecture-moves.tsv
```

预演结果：R1～R8 消失，还剩 22 对模块：16 对是 R9～R13，3 对是 R14（归档时消失），3 对是 import 路径层面的假阳性。
假阳性指的是：`from closecrab.core import playback_commands as _pc` 这种整模块导入，在表里只能映射到一个代表新模块，
实际拆完以后会改成导入 `playback_intent`。清单见第七节。

---

## 二、目标结构

### 2.1 一览

```
closecrab/
├── __main__.py, main.py        [8] 装配：参数、单实例锁、信号、建通道、起语音
├── system_prompt.py            [8] 拼 system prompt（从 main.py 拆出来）
├── constants.py                [0] 全局常量（Firestore 项目 / 库名等）
├── infra/                      [0] 外部服务接入，不含业务
│     config_store, host_config, secrets, gcp_env, genai_gateway, registry, instance_lock,
│     firestore_inbox, feishu_notify, feishu_reply_card, info_scorer, session_search, session_recall
├── core/                       [1] 领域模型与纯逻辑，不做 IO（session.json 读写除外）
│     types, auth, session, agent_state, app_queue, app_status, display_tags, fleet_health, send_file,
│     speech, step_detail, step_format, stop_commands, turn_steps, turn_title, reactions,
│     ask_user, model_display, playback_intent, text_commands, line_ids
├── ui/                         [2] A2UI 卡片（不动）
├── speech/                     [2] 识别与朗读引擎
│     stt（STTEngine）, chirp_stt, chirp_phrases, funasr_stt, gemini_stt,
│     gemini_tts, cloud_tts, tts_config, voices, instant_ack（随归档删）
├── workers/                    [3] CLI worker（不动）＋ jetski_cert_watch
├── livekit/                    [3] LiveKit 传输：连房间、出声、App 身份、房间登记
│     room, speaker, identity, state, registry
├── playback/                   [4] 说话：分批、合成、说话队列、统一播放器、重播缓存
│     speak_queue, batching, synth, replay_buf, tts_pipeline, player, playstate, output
├── app/                        [5] App 专用功能（走 LiveKit 数据通道）
│     chat_shadow, files, quote, react, card_push, attention, history_audio, profile,
│     understand_ack, status, reply_text, reply_audio, playsync, playback_rpc,
│     （第 9 批加 wiring）
├── bot/                        [6] BotCore（mixin 拆开）＋ 说话门面
│     botcore, worker_pool, routing, turn, commands, outlet, lecture, speaking, app_state,
│     background, turn_meta, voice_client（BotVoiceClient）, playback_commands,
│     self_restart, tool_voice_phrases, usage_policy_fallback
└── channels/                   [7] 平台适配
      base, host/（包）, app/（包，原 livekit.py）, discord, dingtalk, web, feishu_link, feishu（兼容壳）
      待归档：discord_voice/, zello, web_voice_call
```

方括号是层号。**上层可以依赖下层，下层不许依赖上层，函数里的 lazy import 也算。**
同层之间不许互相依赖，例外登记在 `arch-deps.py` 的 `SAME_LAYER_OK`：`constants` ↔ `infra`（constants 顶层要用 gcp_env）、
`__main__` → `main`、`main` → `system_prompt`。另外有几条哪怕层级允许也禁止：worker 不碰 livekit；livekit、playback、app 不碰 worker。

### 2.2 每个包放什么、不放什么

| 包 | 放 | 不放 | 判据 |
|---|---|---|---|
| `infra/` | 跟外部服务打交道的薄层：Firestore、Secret Manager、GCP 环境探测、LLM 网关客户端、登记心跳、收件箱、会话全文索引（SQLite） | 业务判断；任何 import 本仓库上层的东西 | 换一个 bot 框架也能原样用 |
| `core/` | 数据结构、状态机、纯解析和纯判定（标签、口令、步骤、表情语义、行 id） | 网络、播放器、worker、LiveKit | 能在没装 livekit / google SDK 的机器上直接测 |
| `ui/` | A2UI 卡片的规格、模板、校验、状态存储 | 推送到 App（那是 `app/card_push`） | — |
| `speech/` | 音频 ↔ 文字的引擎和它们的配置（模型、音色、短语表） | 队列、播放、分批策略 | 输入一段音频 / 文字，输出一段文字 / PCM |
| `workers/` | 各 CLI 的进程管理和协议适配 | 语音、App、通道 | — |
| `livekit/` | 唯一一条房间连接：连接 / 重连 / token、往房间里灌音频、判断谁是 App、登记房间名单 | 任何业务 RPC、App 协议 | 换一个用 LiveKit 的产品也能用 |
| `playback/` | 一段回复怎么变成声音：分批、合成流水线、说话队列、重播 / 暂停 / 跳过、统一播放器和它的出口、重播缓存 | App 协议细节（第 9 批后）；出口开关的斜杠命令 | — |
| `app/` | 所有「只对 CloseCrab App 有意义」的东西：聊天影子、附件、引用、表情、卡片推送、注意力、历史音频、名片、状态栏、回复文字 / 音频推送、本地播放同步、播放控制 RPC | 收 App 消息（那是 `channels/app`） | 删掉 App 这个客户端，这个包就该整个删掉 |
| `bot/` | BotCore 和它拆出来的 mixin、说话门面 `BotVoiceClient`、跑在 BotCore 前面的口令执行、自重启 | 平台 SDK | — |
| `channels/` | 平台适配：把平台消息转成 `UnifiedMessage` 交给 BotCore，把回复发回平台 | 共用业务逻辑（该下沉到 bot / core） | — |
| 根 | `main.py` 装配；`system_prompt.py` | — | — |

**为什么不拆得更细**：`core/` 20 来个文件都是纯逻辑、互相几乎不依赖，再分子包只会多一层目录。
`app/` 和 `playback/` 第 9 批之前还有 R11 这条反向边。硬并成一个包能消掉它，但会把「删掉 App 就删掉整个包」这条判据弄丢，所以不并。

### 2.3 命名约定

- 包名说清楚是什么，文件名说清楚做什么，**去掉跟包名重复的前缀**：`voice/app_chat_shadow.py` → `app/chat_shadow.py`。
- 同名撞车要避开：`bot/botcore.py`，不叫 `bot/core.py`，免得和 `closecrab.core` 混；`bot/speaking.py`，不叫 `speech.py`，
  免得和 `core.speech`、`closecrab.speech` 混；`bot/worker_pool.py`，不叫 `workers.py`；
  `playback/output.py`，不叫 `playback.py`，免得出现 `closecrab.playback.playback`；`app/card_push.py`，不叫 `ui.py`。
- **logger 名不改**：搬家和拆文件都保留原来的 `getLogger("closecrab.xxx")` 字符串。日志 grep 脚本
  （`voice-watchdog-check.sh`、`.seg-probe.sh`）、`caplog` 测试、`test_host_rename` 都按 logger 名匹配。
  拆出来的每个文件用同一个名字，例如 host 包下每个文件都是 `getLogger("closecrab.channels.host")`。
  **不能用 `getLogger(__name__)`**：它会变成子 logger，而 `test_app_typed_control` 会去设父 logger 的 `disabled`。
  现在用 `__name__` 的两个文件（`utils/config_store.py`、`utils/firestore_inbox.py`），搬的时候改写成它们原来的名字。

---

## 三、逐文件搬迁对照表

机器可读版是 [`architecture-moves.tsv`](architecture-moves.tsv)，下面是给人看的。「=」表示不动。

### 3.1 整文件搬（或不动）

| 旧 | 新 | 备注 |
|---|---|---|
| `main.py` | = ＋ `system_prompt.py` | 拆法见 3.3.6 |
| `__main__.py`、`constants.py` | = | |
| `channels/base.py`、`dingtalk.py`、`discord.py`、`web.py`、`feishu_link.py` | = | |
| `channels/feishu.py` | = | 2027-01-01 改名时留的兼容壳，这次不动 |
| `channels/host.py` | `channels/host/` 包 | 3.3.1 |
| `channels/livekit.py` | `channels/app/` 包 | 3.3.3；类 `LiveKitChannel` → `AppChannel` |
| `core/agent_state, app_queue, app_status, auth, display_tags, fleet_health, send_file, session, speech, step_detail, step_format, stop_commands, turn_steps, types` | = | |
| `core/reactions.py` | = | 吸收 `app_react` 的表情表（R4） |
| `core/turn_title.py` | = | 客户端改由调用方传入（R8） |
| `core/bot.py` | `bot/` 包 | 3.3.2 |
| `core/playback_commands.py` | `core/playback_intent.py` ＋ `bot/playback_commands.py` | 3.3.7 |
| `core/self_restart.py` | `bot/self_restart.py` | |
| `utils/ask_user.py`、`model_display.py` | `core/` | 纯解析 |
| `utils/config_store, host_config, secrets, gcp_env, genai_gateway, registry, instance_lock, firestore_inbox, feishu_notify, info_scorer, session_search, session_recall` | `infra/` 同名 | `gcp_env` 留兼容壳 |
| `utils/stt.py` | `speech/stt.py` | 留兼容壳 |
| `utils/inbound_debouncer.py` | `channels/host/debouncer.py` | 只有 host 用 |
| `utils/text_chunking.py` | `channels/host/text_chunking.py` | 只有 host 用 |
| `utils/jetski_cert_watch.py` | `workers/jetski_cert_watch.py` | |
| `utils/usage_policy_fallback.py` | `bot/usage_policy_fallback.py` | 调用方是 bot 和 main |
| `utils/gbrain_index.py` | 待定（第八节） | 建议归档 |
| `voice/__init__.py` | 删 | 只有一段过时说明 |
| `voice/chirp_phrases, chirp_stt, funasr_stt, gemini_stt, gemini_tts, tts_config, voices` | `speech/` 同名 | `tts_config` 留兼容壳 |
| `voice/instant_ack.py` | `speech/instant_ack.py` | 生产上只剩 Zello 和 `livekit_io` 用，随它们归档 |
| `voice/app_attention.py` | `app/attention.py` | |
| `voice/app_audio.py` | `app/history_audio.py` | 管的是历史行的音频取回和重新生成，`audio` 太泛 |
| `voice/app_chat_shadow.py` | `app/chat_shadow.py` | `new_line_body`、`UI_PREFIX` 下沉到 `core/line_ids.py`（R5） |
| `voice/app_files.py`、`app_quote.py`、`app_react.py` | `app/files.py`、`quote.py`、`react.py` | |
| `voice/app_ui.py` | `app/card_push.py` | 避免跟 `closecrab/ui` 撞名 |
| `voice/bot_profile.py` | `app/profile.py` | 管 App 的 `cc.profile.set`，外加写 Firestore 和房间名单 |
| `voice/understand_ack.py` | `app/understand_ack.py` | 只有 App 通道用 |
| `voice/avatar_link.py`、`avatar_policy.py` | `app/` 同名 | 建议归档（第四节） |
| `voice/livekit_registry.py` | `livekit/registry.py` | |
| `voice/livekit_out.py` | `livekit/` ＋ `app/` 共 9 个文件 | 3.3.4 |
| `voice/discord_voice_sidecar.py` | `playback/` 4 个 ＋ `speech/cloud_tts.py` ＋ `channels/discord_voice/sidecar.py` | 3.3.5 |
| `voice/playback.py` | `playback/output.py` | |
| `voice/player.py`、`playstate.py`、`tts_pipeline.py` | `playback/` 同名 | |
| `voice/bot_voice_client.py` | `bot/voice_client.py` | 类名 `BotVoiceClient` 不变 |
| `voice/tool_voice_phrases.py` | `bot/tool_voice_phrases.py` | 调用方是 BotCore，本身零依赖 |
| `voice/livekit_io.py` | `channels/web_voice_call.py` | 建议归档；纯文本函数 `strip_voice_summary_and_file` 先挪到 `core/speech.py`（4 个测试用它） |
| `voice/zello_voice_sidecar.py` | `channels/zello.py` | 建议归档 |
| `voice/web/index.html` | 随 `livekit_io` 归档 | 网页语音界面 2026-12-09 已停 |
| `voice/web/live2d-*.{js,html}` | `assets/live2d/web/` | 零运行时代码，改 `docs/live2d-emotion-system.md` 两处路径 |
| `ui/*` | = | `store._new_line_id` 改用 `core/line_ids`（R5） |
| `workers/*` | = | `dsh_worker` 名字不统一但不误导，不改 |
| 根目录 `crab-with-claude-code-inside.png` | `assets/` | 改 README、README.en、docs/full-reference、skills/imagen-generator 示例里的路径 |
| 根目录 `close-no-d-crab.png` | 删 | 零引用 |

### 3.2 拆文件的通用规则

1. **只按现有函数 / 类边界切，不改函数体。** 要改的只有下面三类，而且都是机械改动：
   - import 路径；
   - 跨文件访问共享全局的写法（规则 2）；
   - 类的方法搬进 mixin 后，原来写死 `HostChannel._MD_PATTERN` 这类类属性的地方改成模块级引用（3.3.1）。
2. **会被 `global` 重新赋值的模块级变量，跨文件一律写成 `模块.x`，禁止 `from 模块 import x`。**
   `from import` 拿到的是导入那一刻的值，之后对方重新赋值，这边看不到。常量和函数照常 `from import`。
3. **共享的可变全局集中放在一个文件**，其余文件读写它。`livekit_out` 的连接状态单独放 `livekit/state.py`；
   sidecar 共用部分的状态就留在 `playback/speak_queue.py`，它本身就是状态的主人，不另建 state 文件。
4. **测试的 monkeypatch 要打在「定义并使用」这个名字的模块上**。拆完以后补丁目标会变，逐个改。
   清单在各小节，主要来自对仓库根 `test_*.py` 的 grep；测试目录搬完以后路径会变，名字不变。
5. **读源码文本的测试**（`open("closecrab/channels/host.py")`、`F.__file__`、AST 找函数）会在拆文件后报错，或者更糟，**悄悄变成什么都没查**。
   第 0 批先加一个测试辅助函数 `tests/_src.py::source_of("closecrab.channels.host")`：
   传包就按文件名排序、把包下全部文件拼起来，传模块就读那个文件。涉及的测试全部改用它。
   按路径或 `__file__` 读源码的测试约 30 个，跟拆文件有关的至少有这些：
   - host：`test_app_chat`、`test_barge_in_rule`、`test_tts_batching`、`test_stt_silence`、`test_app_voice`、`test_feishu_notify`、
     `test_app_react2`、`test_voice_pause_queue`、`test_botcore_speech`、`test_self_restart_paths`、`test_watchdog_spam`、
     `test_voice_playback_entrypoints`。其中后三个会悄悄失效：`test_self_restart_paths` 用不递归的 `glob("*.py")`，
     `test_watchdog_spam` 读 `F.__file__`，`test_voice_playback_entrypoints` 只扫 `host.py`。
   - bot：`test_app_react2`、`test_app_files`、`test_botcore_speech`、`test_voice_pause_queue`、`test_self_restart_all_turns`。
   - main：`test_tts_inaudible_tag`、`test_ask_user`、`test_app_chat`、`test_feishu_link`、`test_host_rename`。
   - sidecar / livekit_out：`test_tts_batching`、`test_tts_inaudible_tag`、`test_reply_audio`、`test_app_chat_shadow`、`test_tts_short_batch`。
   - 做法：第 0 批先在未拆的代码上把它们全部改用 `source_of`，跑绿；之后每拆一个文件只改 `source_of` 的参数。

### 3.3 大文件拆分方案

#### 3.3.1 `channels/host.py`（6430 行）→ `channels/host/`

`HostChannel` 用 mixin 拆：**mixin 不写 `__init__`、不自带状态、不用 `super()`**（现在全文件一个 `super()` 都没有）。
全部 `self._xxx` 在 `channel.py` 的 `__init__` 里初始化。选 mixin 而不选组合，原因有两个：
- 测试大量用 `object.__new__(HostChannel)` 跳过 `__init__` 造实例，并依赖类级缺省值；
- `HostChannel._check_self_restart` 还被当成未绑定函数套在假对象上调用。

mixin 走 MRO 查找，这两种用法都不受影响；改成组合的话，这些测试得重写。

| 新文件 | 拿走的东西 | 职责 | 约行数 |
|---|---|---|---|
| `__init__.py` | 只导出 `HostChannel` | | 5 |
| `channel.py` | `class HostChannel(各 mixin…, Channel)`：`_config_section`、`__init__`、`_load_user_chats`、`_save_user_chats`、`start`、`stop`、`run` | 组合和生命周期 | 380 |
| `rules.py` | `_STOP_KEYWORDS`、`_extract_stop_and_rest`、`_MODEL_ALIASES`、`_SELF_RESTART_COOLDOWN`、`should_barge_in`、`_format_interactive_prompt`；`_TEXT_COMMANDS` 挪到 `core/text_commands.py`，这里从那里导入 | 急停、命令、抢话判据 | 130 |
| `feishu_cards.py` | 模块级纯函数：`_FEISHU_CARD_*`、`_create_feishu_card_envelope`、`_decode_feishu_card_action`、`_PROGRESS_EMOJI`、`_CRAB_FRAMES`、`_WITTY_TIPS`、`_TIP_CHANGE_EVERY`、`_get_progress_throttle`、`_make_header`、`_format_progress`、`build_mentioned_*`；原静态方法 `_has_markdown`、`_should_use_card` | 飞书卡片和进度动画 | 420 |
| `tasks.py` | `_TaskState`、`_TASK_GC_DELAY_SEC`、`_TASK_MAX_AGE_SEC`、`_GLOBAL_*`、`_LogBuffer` | 任务数据类和常量 | 80 |
| `feishu_io.py`（`FeishuIOMixin`） | `load_feishu_style`、`FEISHU_TEXT_CHUNK_LIMIT`、`FEISHU_STYLE_SKILL`；`_build_ws_client`、`_send_text`、`_delete_message`、`_send_card`、`_reply_text`、`_REPLY_FALLBACK_CODES`、全部 `_async_*`、`_update_card`、`_edit_text`、`_add_reaction`、`_remove_reaction`、`react_to_user`、`_fetch_quoted_message_text`、`_send_long`、`_resolve_chat_type`、`_download_attachment`、`_download_resource_by_key`、`_convert_image_to_jpeg`、`_fetch_bot_info`、`send_message`、`send_to_user` | 飞书平台收发（以后把飞书拆成插件就从这里下手） | 650 |
| `inbound.py`（`InboundMixin`） | `_open_id_allowed`、`_on_message_event`、`_build_debounce_key`、`_should_debounce_msg`、`_on_debounced_flush`、`_on_reaction_event`、`_handle_reaction_async`、`_OWN_ACK_EMOJI_TYPES`、`_on_bot_menu_clicked`、`_handle_bot_menu_async`、`_parse_single_message_content`、`inject_synthetic_text` | 消息入口和防抖 | 560 |
| `turn.py`（`TurnMixin`） | `_handle_message_async`（一个 677 行的方法，原样搬）、`_run_voice_message_with_card` | 一轮对话的主体 | 870 |
| `interactive.py`（`InteractiveMixin`） | `_make_input_callback`、`_on_card_action`、`_route_card_answer_as_message`、`_build_ask_question_card`、`_build_plan_approval_card`、`_send_ask_options_card`、`_close_ask_card` | 计划确认、提问卡片、按钮回调 | 650 |
| `progress.py`（`ProgressCardsMixin`） | `_finalize_progress_card`、`_build_progress_card`、`_build_error_card`、`_build_status_card`、`_build_context_card`、`_build_sessions_card` | 进度和状态卡片 | 320 |
| `inbox.py`（`InboxMixin`） | `_inbox_debounce_key`、`_should_debounce_inbox`、`_on_inbox_debounced_flush`、`_execute_task`、`_fanout`、`_on_inbox_notify`、`_on_inbox_message`、`_on_inbox_message_impl`、`_resolve_task_chat`、`_build_task_aggregation_markdown`、`_send_or_patch_task_card`、`_handle_task_kickoff`、`_handle_task_progress`、`_handle_task_done`、`_assemble_done_prompt`、`_gc_task_state` | 收件箱和多阶段任务协议 | 800 |
| `watchdog.py`（`WatchdogMixin`） | `_watchdog_select`、`_global_watchdog_ticker`、`_heartbeat_ages`、`_fire_global_watchdog` | 全局看门狗 | 220 |
| `commands.py`（`CommandsMixin`） | `_handle_text_command`、`_handle_voice_command`、`_handle_switch_session`、`_handle_sessions_command(_claude/_gemini)`、`_fetch_prompt_audit` | 斜杠命令 | 430 |
| `restart.py`（`RestartMixin`） | `_check_self_restart`、`check_self_restart`、`_say_restart_status`、`_post_restart_notice`、`_self_restart_target`、`_post_restart_greet`、`restart_requested` | 自重启收尾 | 200 |
| `voice.py`（`VoiceMixin`） | `_load_voice_mode_users`、`_persist_voice_mode_users`、`_extract_voice_summary`、`_extract_voice_file`、`_send_voice_file`、`_process_audio`、`_archive_voice_corpus`（这两个必须同文件、顺序不变，`test_stt_silence` 查）、`_build_voice_control_card`、`_fmt_progress_note`、`_kick_voice_progress`、`_VOICE_CARD_*`、`_voice_card_press`、`_on_play_state`、`_kick_voice_card`、`_ensure_voice_card_task`、`_voice_card_loop`、`_voice_progress_updater` | 语音模式名单、收语音、语音控制卡片 | 560 |
| `app_hooks.py`（`AppHooksMixin`） | `_owner_chat`、`session_owner`、`show_user_message`、`show_notice`、`on_bot_speech`、`host_turn` | 给 BotCore 和 App 用的回调 | 140 |
| `debouncer.py`、`text_chunking.py` | 从 `utils/` 搬来，原样 | | |

- **`_build_reply_card` 等 5 个**挪到 `infra/feishu_reply_card.py`（R6），`HostChannel` 上留别名 `_build_reply_card = staticmethod(build_reply_card)`。
  `_has_markdown` 等方法体里写死的 `HostChannel._MD_PATTERN`、`HostChannel._flush_text_buffer`（原文件大约 800、1415～1591 行）
  改成引用模块级名字，否则 mixin 文件要反过来 import `channel.py`。
- **死代码直接删、不搬**：`_send_voice_streaming`、`_split_into_sentences`、`_tts_and_send_one` 三个方法全仓库没有调用方
  （`scripts/feishu-notify.py` 只在注释里提到）。单独一个 commit。
- **要改的补丁点**：
  - `F.HostChannel._load_voice_mode_users = …`（`test_livekit_channel`、`test_live_lecture_stage`、`test_inbox_fanout`）和
    `monkeypatch.setattr(F.HostChannel, …)`（`test_feishu_link`）：补丁打在类上，mixin 结构下照样生效，只改 import。
  - `F.lark.Client.builder`、`F.lark_ws.Client`（`test_feishu_link`）：改成从 `channels.host.feishu_io` 取 `lark` / `lark_ws`。
  - 仓库里没有 `patch("closecrab.channels.host.xxx")` 这种按字符串写的补丁目标。
- **仓库内按 `closecrab.channels.host.<名字>` 引用的都改调用方**，`__init__` 只导出 `HostChannel`。
  主要引用点：`main.py` 的 `load_feishu_style`；`channels/feishu.py` 兼容壳（它的 `__getattr__` 改成转发到各子模块）；
  `scripts/test-inbox-protocol.py` 的 `_TaskState`；`test_stop_commands` 和 `test_app_typed_control` 的 `_STOP_KEYWORDS`；
  `test_watchdog_spam` 的 `_TASK_MAX_AGE_SEC`；`test_host_rename` 的 `log`、`_create_feishu_card_envelope`。

#### 3.3.2 `core/bot.py`（3099 行）→ `bot/`

同样是 mixin 加一个组合类。`_handle_message_locked`（约 630 行，里面有 3 个闭包）**原样作为一个方法搬进 `turn.py`**，
不改成类，不拆闭包。

| 新文件 | 拿走的东西 | 职责 | 约行数 |
|---|---|---|---|
| `__init__.py` | 只导出 `BotCore` | | 5 |
| `botcore.py` | `class BotCore(各 mixin…)`：`__init__`、`on_channel_ready`、`attach_channel`、`loop`、`session_key`、`get_status`、`supports_native_audio`、`get_context_usage`、`shutdown` | 组合、共享状态 | 250 |
| `worker_pool.py`（`WorkerPoolMixin`） | `_get_or_create_worker`、`_create_worker`、`_create_dsh_worker`、`_start_worker`、`_sync_model_to_firestore`、`_save_active_sessions`；**7 个 worker 的顶层 import 只放这里** | worker 创建和生命周期 | 230 |
| `routing.py`（`RoutingMixin`） | `submit_from_channel`、`_try_app_stop`、`_run_app_turn`、`_show_user_message`、`mirror_user_message`、`finish_reply`、`broadcast_external`、`notify_session`、`_acquire_user_task_lock`、`handle_message`；顶层 `_app_queue_state` | 消息入口、多通道镜像、每用户锁 | 330 |
| `turn.py`（`TurnMixin`） | `_handle_message_locked`（含闭包 `_publish_bot_state`、`_on_step`、`_emit_steps`） | 执行一轮 | 650 |
| `commands.py`（`CommandsMixin`） | `interrupt_worker`、`end_session`、`compact_user_session`、`set_effort`、`set_model`、`set_thinking`、`set_permission_mode_cmd`、`mcp_*_cmd`、`switch_session` | 斜杠命令的实现 | 230 |
| `outlet.py`（`OutletMixin`） | `dispatch_send_files`、`dispatch_ui`、`dispatch_react`、`_push_ui_checked`、`pop_pending_ask`、`_split_display`、`_speech_source` | 统一出口：剥标签、卡片、举手、发文件 | 300 |
| `lecture.py`（`LectureMixin`） | 顶层 `_HeldCard`、`_SegPlan`、`card_audio_id`、`MAX_CARDS_PER_REPLY`；`_hold_cards`、`_take_held_cards`、`_release_cards`、`card_sync` / `lecture_media` 开关和命令、`cards_timed` | 讲课分段和投屏卡 | 360 |
| `speaking.py`（`SpeakingMixin`） | `speak_reply`、`_clean_segment`、`_speak_segments`、`speak_text`、`_speak_hint`、`_voice_hint_callbacks` | 语音出口 | 330 |
| `app_state.py`（`AppStateMixin`） | `publish_app_status`、`_ensure_turn_store_loader`、`_record_sub_step`、`_state_snapshot`、`_claim_resumed_sub`、`_sub_step_owned`、`_transcript_agent_lookup`、`_on_idle_sub_event`、`_feed_idle_state`、`_publish_state_later`、`_publish_idle_state` | App 状态推送、子 agent 步骤 | 280 |
| `background.py`（`BackgroundMixin`） | `_deliver_bg_result`、`_send_bg_result`、`_turn_running`、`after_turn`、`_self_restart_idle_loop`、`_self_restart_idle_tick` | 后台回复、空闲时自重启 | 140 |
| `turn_meta.py`（`TurnMetaMixin`） | `_spawn_turn_title_task`、`_spawn_density_scoring_task`、`_log_conversation` | 起标题、打分、写对话日志 | 150 |

- 函数里的 lazy import **保持在函数里**，只改路径，不要提到文件顶层。测试是给被 import 的模块打补丁
  （`livekit_out._app_sender_ok`、`TS._store`、`pc._client` 等），提到顶层会让这些补丁失效，也可能重新引出循环。
- 给类打补丁的只有两处：`test_text_chunk_merge` 补 `B.BotCore._voice_hint_callbacks`，`test_sub_agent_owner` 补
  `BotCore._transcript_agent_lookup`。mixin 结构下照样生效。
- 要改 import 的地方：约 30 个测试（`from closecrab.core.bot import BotCore` / `as B`），`test_card_timing` 的 `card_audio_id`，
  4 个通道在 `TYPE_CHECKING` 下的 import，`main.py`，`deploy.sh` 末尾的 import 自检，`_livekit_harness.py`。
- **`core/bot.py` 不留转发壳**：留了就是 core 反过来 import bot。

#### 3.3.3 `channels/livekit.py`（2048 行）→ `channels/app/`

它的对端是 App，LiveKit 只是传输，而且它自己不负责连接（挂在 `livekit_out` 那条连接上）。所以改名 `AppChannel`。
模块级没有可变全局，类用 mixin 拆。mixin 里调别的模块一律写成 `publish._publish_line(...)` 这种「模块.名字」的形式，
这样补丁点只有一个。

| 新文件 | 拿走的东西 | 约行数 |
|---|---|---|
| `channel.py` | `AppChannel`：`__init__`、`start`、`stop`、`send_message`、`show_*`、`send_to_user`、`attach`、`_register`、`_spawn`、`_on_chat_stream`、`_core_loop`、`_post`、`_make_msg`、`_native_av`、`_quote_parts`、`_submit_text`、`_reply`、`_deliver_chat`、`_notice`、`_spawn_core` | 480 |
| `protocol.py` | 纯函数和常量：`BOOT_ATTR`、`_BOOT_ID`、各 topic / RPC 常量、`_parse_voice_bundle`、`_voice_extmic`、`_say_extmic_hint`、`_say_gesture_confirm`、`_parse_loc`、`_loc_line`、`_inject_loc`、`_missing_atts_line`、`_voice_bundle_content`、`_SeenIds`、`_hkt_now`、`_chat_content`、`_voice_content`、`_voice_suffix`、`_wav_seconds`、`_transcript_payload`、`_echo_line`、`_post_content`、`post_ack` | 420 |
| `publish.py` | `_seg_id`、`_clip`、`_SIDE_BY_PREFIX`、`_publish_line`、`_publish_to_other_devices`、`_publish_line_quote`、`_publish_transcript`、`_mark_queued`、`_say_understand_ack` | 170 |
| `voice_in.py`（`VoiceInMixin`） | `_VOICE_ARCHIVE_*`、`_archive_app_voice`；`_on_voice_stream`、`_transcribe`、`_voice_to_bot`、`_tell_missing_atts`、`_voice_bundle_without_speech`、`_deliver_voice(_inner)` | 420 |
| `files_in.py`（`FilesInMixin`） | `_on_file_stream` 到 `_publish_att_line` 之间的 16 个方法 | 300 |
| `rpcs.py`（`RpcMixin`） | `_rpc_line_*`、`_remember_resubmit`、`_rpc_loc`、`_rpc_turn_stop`、`push_ui(_now)`、`_rpc_ui_action`、`_submit_ui_answer`、`_publish_caps`、表情那 6 个方法 | 320 |
| `diag.py`（`DiagMixin`） | `DIAG_*`、`_diag_path`、`_take_diag_request` 和 3 个方法 | 110 |

测试：`test_app_voice*`、`test_stt_silence` → `voice_in` / `protocol`；`test_app_diag` → `diag`；`test_app_loc`、`test_app_chat*` → `protocol`；
`test_livekit_channel`、`test_inbox_fanout`、`test_app_chat_shadow`、`test_display_only` → `publish`；其余用 `LiveKitChannel` 的改成 `AppChannel`。
`test_app_chat` 断言 `main.py` 源码里有 `"from .channels.livekit import LiveKitChannel"` 这行，要改。

#### 3.3.4 `voice/livekit_out.py`（1862 行）→ `livekit/` ＋ `app/`

> **A4 之后（2027-01-02）**：`_sink`、`_set_sink`、`avatar_link` 的 `attach` / `reset` 已删，`test_avatar_sink_rotation` 也没了；下表 `state` / `speaker` 里涉及 `_sink` 的部分跳过。

名字里的「out」不准：它是 bot 在房间里唯一的连接，除了出声，还管状态属性、回复文字和音频、本地播放握手、播放控制 RPC。
符号级分配全在 tsv 里（`closecrab.voice.livekit_out:<符号>` 那些行）。概要：

| 新文件 | 内容 | 约行数 |
|---|---|---|
| `livekit/state.py` | 连接和音频的可变状态：`_thread`、`_loop`、`_room`、`_source`、`_track`、`_sink`、`_connected`、`_stopping`、`_pending`、`_has_data`、`_stop_evt`、`_room_name` | 40 |
| `livekit/identity.py` | `_APP_IDENTITY_RE`、`_app_sender_ok` → `is_app_identity`、`_app_identities` → `app_identities`、`_current_apps` | 40 |
| `livekit/room.py` | `_QuietLibwebrtc`（import 时挂载，`test_livekit_sdk_upgrade` 依赖它）、重试和卡死常量、`_load_config`、`_persist_enabled`、`_build_token`、`is_connected`、`has_listener`、`_reason_name`、`add_room_handler` / `remove_room_handler` / `_run_room_handlers`、`run_in_room`、`_publish_reliable`、`_session`、`_watch_stuck`、`_run`、`start`、`stop`、`start_sidecar` → `enable`、`stop_sidecar` → `disable` | 480 |
| `livekit/speaker.py` | 采样率和帧常量、`write_threadsafe`、`_enqueue`、`clear`、`_set_sink`、`_WARMUP_MS`、`_still_playing`、`_gate`、`_pump` | 260 |
| `app/status.py` | `publish_state` → `publish_agent_state`、`publish_step`、`publish_status` → `publish_status_line`，以及它们的 `_spawn_*`、`_do_*`、`_last_*`、属性名和限频常量 | 230 |
| `app/reply_text.py` | `_TAG_RE`、`_FENCE_RE`、`_INLINE_CODE_RE`、`_strip_tags_prose`、`_reply_line`、`REPLY_META_TOPIC`、`reply_meta_payload`、`publish_reply_text`、`LINE_STATE_TOPIC`、`publish_line_state` | 180 |
| `app/reply_audio.py` | 全部 `_REPLY_AUDIO_*`、m4a 编码、`reply_audio_attributes`、`publish_reply_audio(_pcm)` 及其私有发送函数 | 260 |
| `app/playsync.py` | 本地播放握手：`REPLY_TURN/STOP_TOPIC`、`_REPLY_RPC_*`、回执簿（`_ack_lock`、`_got`、`_done`、`_paused`、`_sync_apps`）、`note_*`、`*_local_pause*`、`local_ready`、`wait_local_done`、`all_apps_sync`、`forget_reply_acks`、`PLAY_STATE_TOPIC`、`publish_play_state`、import 时执行的 `playstate.STATE.listener = publish_play_state`、`reply_turn_payload`、`publish_reply_turn/stop`、`_register_reply_rpc` | 330 |
| `app/playback_rpc.py` | `_RPC_PREFIX`、`_sidecar` → `_playback_engine`、`_register_playback_rpc` | 140 |

- 跨文件访问 `state` 的都写 `state.X`。测试里对 `M._connected`、`_loop`、`_room`、`_sink` 的补丁改成打在 `livekit.state` 上。
- `bot_voice_client` 用 `sys.modules` 按字符串名找模块，然后读 `m._paused`。这个字符串要改成 `closecrab.app.playsync`。
- `playstate.STATE.listener = ...` 是 import 时的副作用，搬到 `app/playsync.py` 以后，要保证 `room` 启动前这个模块已经被 import 过
  （今天靠 livekit_out 被 import 来保证）。第 7 批在 `room.start()` 开头加一行 `from ..app import playsync  # noqa: F401`，
  这一行是临时的反向边，第 9 批改由装配层负责。
- 测试映射：`test_livekit_out_gate`、`test_avatar_sink_rotation` → `speaker`＋`state`；`test_turn_steps`、`test_turn_title`、
  `test_ask_user`、`test_bot_voice_client`、`test_app_status` → `app.status`＋`state`；`test_reply_audio`、`test_voice_tts_watchdog`、
  `test_card_timing` → `app.reply_audio`；`test_voice_pause_queue`、`test_voice_playback_state`、`test_voice_reply_pipeline`、
  `test_voice_playback_entrypoints` → `app.playsync`＋`app.playback_rpc`；`test_reply_text_before_voice`、
  `test_voice_display_full_reply`、`test_display_only` → `app.reply_text`；`test_app_chat`、`test_app_attention`、`test_bot_profile` →
  `identity`＋`room`；`test_secrets_util`、`test_self_restart_paths`、`test_playback_rpc`、`test_livekit_sdk_upgrade`、
  `test_voice_livekit_listener` → `room`。按字符串写模块路径的有两个：`test_secrets_util`、`test_voice_playback_wiring`。
- 仓库里的脚本 `install-livekit.sh`、`app-livekit-e2e.py`、`cleanup-livekit-poc.sh` 跟着改。

> **第 7 批实际做法（2027-01-02）**，跟上面的出入：
> - rename commit 是 `voice/livekit_out.py` → `livekit/room.py`，拆分 commit 再分出其余 8 个文件。
> - 跨文件一律 `from import`，只有两类写成 `模块.X`：`state` 里的全部名字（`state.X`），以及会被重新赋值、或被测试打补丁又在别的文件里用的
>   `status._last_status_text`、`lk_room.run_in_room` / `lk_room._publish_reliable`、`lk_identity._current_apps` —— 一个名字一个补丁点，
>   测试补丁打在定义它的模块上。
> - `room` 顶层 import `app.status`（没有环）；`app.playsync`、`app.playback_rpc` 顶层 import 了 `room`，所以 `_session` 里现取（函数体开头两行 import），
>   `start()` 开头照上面说的加了 `from ..app import playsync`。
> - `_log`（`log` 的别名，给参数名叫 `log` 的函数用）跟着用它的 `reply_text` 走，不在 `room`；「挂在这条房间连接上的 handler」那段注释跟着 `_room_handlers` 进 `room`。
> - 各文件 logger 名仍是 `closecrab.voice.livekit_out`（日志脚本按它 grep）。
> - 调用方：`bot_voice_client._lko()` 拆成 `_lk_room()` / `_app_status()`，`playback.output._lko()` 拆成 `_lk_room()` / `_lk_speaker()`；
>   `sys.modules` 里按字符串找 `_paused` 账本的改成 `closecrab.app.playsync`；`channels/app` 里 `publish._app_sender_ok` 跟着改名成 `publish.is_app_identity`。
> - **旧路径没留壳**：第五节只给已部署的 skill 副本留壳，而没有任何 skill import `livekit_out`；它拆成 9 个文件，`sys.modules` 式的壳也只能指一个。
> - 测试 `test_livekit_out_gate` 改名 `test_livekit_speaker_gate`；`test_voice_playback_wiring` 的假模块改成按完整模块名登记（`livekit.room` 和 `livekit.speaker` 共用一个假货）。

#### 3.3.5 `voice/discord_voice_sidecar.py`（5993 行）

> **A2 之后（2027-01-02）**：Discord 部分已就地删掉，文件剩 2611 行，只剩下表前五行那些共用部分；
> 下表最后一行（`channels/discord_voice/sidecar.py`）、「共用部分反过来调 Discord」那 5 处、`_discord_wake` / `_discord_connected`、
> Discord 那 10 个测试都不存在了。第 8 批照下表拆前五行即可，`set_feishu_bridge` 归 speak_queue。

名字误导：前半是**所有出口共用**的 TTS 分批、合成流水线、说话队列、重播 / 暂停 / 跳过、进度和重播缓存，
LiveKit 和 App 全靠它；后半才是 Discord 语音专用。符号级分配全在 tsv 里（`closecrab.voice.discord_voice_sidecar:<符号>` 的 400 来行）。

| 新文件 | 内容 | 约行数 |
|---|---|---|
| `playback/replay_buf.py` | 重播缓存 `_BUF_DIR`、合成缓存 `_TTS_CACHE_DIR`、`_FID_RE`（防路径穿越）、`_PCM_BYTES_PER_SEC`、进度 `_progress*` / `_set_progress` / `get_playback_progress`、缓存读写、两个 GC、`_buf_path`、`_read_buf`、`_write_buf_file` | 250 |
| `playback/batching.py` | 分批纯函数和常量：`_SENT_SPLIT_RE`…`_NON_SPEAKABLE_RE`、`_speakable_len`、`_plan_tts_batches`、`_batch_cap_for_lead`、`_split_batch_text`、`_strip_emotion_tags`、`_is_truncated_finish` 等 | 200 |
| `playback/synth.py` | `config_for_text`、`_tts_client_per_loop`、`_generate_batch_pcm`、`_gemini_tts_stream`、`_fallback_tts_pcm` | 420 |
| `speech/cloud_tts.py` | `_EMOTION_TAG_RE`、`_cloud_tts_client`、`_cloud_tts_stream`、后端选择 `_tts_backend_override`、`_resolve_tts_backend` | 120 |
| `playback/speak_queue.py` | `_SpeakItem`、队列和语音线程的状态、`_has_pending_reply` 到 `_drain_speak_queue` 的全部（`_do_speak`、合成流水线接线、`_play_job`、`_play_replay`、`request_replay`、`request_skip`、`user_returned`、`_speak_consumer`、`stream_speak_text`、`wait_voice_idle`、`interrupt_playback`、`barge_in`…）、`start_voice_loop`、`is_voice_loop_running`、IPC 监听、`set_feishu_bridge` | 1750 |
| `channels/discord_voice/sidecar.py` | 其余全部：py-cord 连接与心跳、DAVE / MLS、SSRC、RTCP / Opus 账本、STT sink、AgentSession、FunASR A/B、语料落盘、`/discordon` 那一套，加上持久 source（`_get_source_class`、`_get_persistent_source`）、`is_voice_connected`，以及已经没人调用的 `_vc`、`pause_stream`、`resume_stream`、`replay_file`、`rewind_file`、`forward_file` | 3200 |

- `speak_queue` 这次不再细拆：`_current_reply_fid`、`_tts_interrupted`、`_drop_before` 这些变量有 20 多个函数在互相读写。
- **跨文件的共享全局**（归属 → 访问者）：
  - `_sidecar_loop` / `_sidecar_thread`，归 speak_queue，改名 `_voice_loop` / `_voice_thread`。访问者：Discord 部分的
    `_build_bot`、`stop_sidecar`、`_spawn_sidecar_thread`、`_funasr_*`，以及 `output.ensure_discord_playing`。
  - `_speak_queue` / `_speak_consumer_task`，归 speak_queue。**Discord 的 `_build_bot` 会给它们重新赋值**，
    要改成 `sq._speak_queue = …`。
  - `_current_speak_task`、`_tts_active`、`_feishu_ref/_loop/_open_id/_chat_id`，归 speak_queue，Discord 部分只读。
  - `_persistent_source`、`_sidecar_bot`、`_target_voice_channel_id`，归 Discord 部分，被 `output.py` 的 discord sink 读。
- **共用部分反过来调 Discord 的 5 处**（`_do_speak`、`_play_job`、`_play_replay` 调 `_get_persistent_source`，`stream_speak_text`、
  `_start_ipc_listener` 调 `is_voice_connected`）：
  在 speak_queue 里加 `_discord_wake()`、`_discord_connected()`，用 `sys.modules.get("closecrab.channels.discord_voice.sidecar")` 取。
  行为等价：host bot 启动时 `maybe_start_discord_voice_sidecar` 一定会 import Discord 模块；没 import 时原来也是返回 None / False。
  归档 Discord 时这两个函数一起删。
- **按模块名找状态的写法**：`bot_voice_client._SIDECAR_MOD` 和 `livekit_out._sidecar()` 改成指向 `closecrab.playback.speak_queue`。
  `bot_voice_client._dvs()` 拆成 `_sq()` 和 `_dc()`。`playback._dvs()` 拆开：`_set_progress` 从 `replay_buf` 导入，sink 用 Discord 模块，
  `_voice_loop` 用 speak_queue。
- Discord 文件**保留 logger 名 `closecrab.discord_voice_sidecar`**；拆出来的共用文件也先用这个名字。日志脚本按它 grep，改名另议。
- 测试改法：
  - `test_opus_toc`、`test_rtcp_ledger`、`test_ssrc_rotation`、`test_voice_loss_position`、`test_voice_zero_frames`、
    `test_voice_dave_rejoin`、`test_voice_watchdog_survives`、`test_voice_corpus`、`test_voice_boot_verify`、`test_voice_ghost_state`：
    全部归 Discord 模块，只改 import。
  - `test_voice_pause_queue`、`test_voice_playback_state`、`test_voice_reply_pipeline`、`test_voice_tts_watchdog`、
    `test_tts_short_batch`、`test_voice_loop_without_discord`（最关键的跨模块回归）、`test_reply_text_before_voice`、
    `test_voice_display_full_reply`、`test_voice_livekit_listener`、`test_card_timing`、`test_playback_rpc`、
    `test_voice_speak_priority`、`test_app_voice_extmic`、`test_voice_playback_entrypoints`、`test_voice_tts_cache_gc`、
    `test_tts_38_usage`、`test_voice_playback_wiring`、`test_bot_voice_client`：按 tsv 把每个符号的补丁打到新模块。
    要点是 `_BUF_DIR` 的补丁要打在 `replay_buf` 上，而且 speak_queue 必须读 `replay_buf._BUF_DIR`。
- 仓库外调用：`skills/lecture-voice/scripts/offline_tts.py` 用 `S._gemini_tts_stream`，改成 `playback.synth`；
  旧路径留壳（第五节）。`app_audio` 的 `regenerate_reply_pcm` 改成从 speak_queue 导入，`_write_buf_file` 改成从 `replay_buf` 导入。
  Zello 的 `_set_progress`、`_resolve_tts_backend` 和合成函数改指 `replay_buf`、`cloud_tts`、`synth`。

> **第 8 批按 A2 之后的实际文件做（2027-01-02）**。拆之前核对过：2585 行里 126 个顶层符号，tsv 全部有去处，
> 分到上表前五行；Discord 那一行、上面列的 Discord 访问者和「反过来调 Discord 的 5 处」都已经不存在。跟上表的出入：
> - rename commit 是 `voice/discord_voice_sidecar.py` → `playback/speak_queue.py`，拆分 commit 再分出另外四个文件。
>   实际行数：`replay_buf` 247、`batching` 227、`synth` 452、`speech/cloud_tts` 117、`speak_queue` 1597。
> - 不加 `_discord_wake()` / `_discord_connected()`（没有 Discord 模块可找）；`bot_voice_client._dvs()` 只改成 `_sq()`，没有 `_dc()`；
>   `_SIDECAR_MOD` 改名 `_SPEAK_QUEUE_MOD`。`playback._dvs()` 现在只剩写进度一个用处，改成 `_replay_buf()`（懒取 `replay_buf`，
>   接线测试照旧能换假模块）；discord sink 和 `_voice_loop` 的访问随 A2 没了。
> - 共享全局：会被重新赋值的全在 `speak_queue` 自己手里（`_voice_loop` / `_voice_thread`、`_speak_queue` 等），没有跨文件写的。
>   跨文件写成 `模块.X` 的只有被测试打补丁、又在别的文件里用的 8 个：`replay_buf._BUF_DIR` / `_buf_path` / `_maybe_gc_buf_dir` /
>   `_maybe_gc_tts_cache` / `_cache_get_pcm` / `_cache_save_pcm`、`cloud_tts._cloud_tts_stream`、`synth._gemini_tts_stream`；其余 `from import`。
> - 文件末尾那行 `from ..speech.tts_config import apply_tts_voice, tts_voice` 挪到 `synth` 开头：`tts_voice` 是合成用的；
>   `apply_tts_voice` 本身没人用，留着是因为旧路径的壳指到 `synth`，原来能从旧路径 import 它。
> - 改名照 3.4：`_sidecar_loop` / `_sidecar_thread` → `_voice_loop` / `_voice_thread`，`set_feishu_bridge` → `set_host_bridge`。
>   `BotVoiceClient._sidecar()` 这个方法名没改（不在改名清单里，返回的是 `speak_queue`）。
> - `_plan_tts_batches` 前面那段「流式直生路径」的注释讲的是合成，跟着 `synth` 走。
> - 测试：`tests/_src.py::source_of` 改成可以传几个模块（原来读一个文件的断言传几个名字）；
>   新增 `tests/test_compat_shims.py` 对四个兼容壳逐个断言「新旧名字是同一个模块对象、副本用到的名字在」。

#### 3.3.6 `main.py`（1064 行）

- **留在 main**：参数解析、daemon、单实例锁、信号处理、环境变量、logging、按配置建通道、起语音门面的顺序、读 bot 配置
  （`_load_bot_config`、`_resolve_config`，`test_host_rename` 对它们打补丁）。
- **拆到 `closecrab/system_prompt.py`**：`build_system_prompt`（约 435 行）和给非 Claude worker 注入 MEMORY.md 那一段。
  它要调四个通道的 `load_*_style`，所以放在装配层，不放进 `bot/`。
  - 它的调用方：`scripts/prompt-audit.py`，以及 `test_display_only`、`test_local_stack`、`test_app_files`、`test_host_rename`。
  - 读 main.py 源码里提示词文案的两个测试 `test_tts_inaudible_tag`、`test_ask_user`，改成读 `system_prompt.py`。
  - `build_system_prompt(livekit_enabled=)` 这个参数文档里早写着作废了，但**这次不删**（删参数算改接口），记入第八节。
- 启动入口是 `run.sh` 里的 `python3 -m closecrab`（经 `__main__.py`），`deploy.sh` 的提示写的也是这个。所以 `main.py` 不挪。
  顺带发现：`uninstall.sh` 用 `pgrep -f 'python3 -m closecrab\.main'` 找进程，跟 run.sh 的启动命令对不上，实际上找不到在跑的 bot。
  这是个现存的 bug，跟搬家无关，记入第八节（2027-01-02 已修）。

#### 3.3.7 小拆分（断环用，第 2 批）

| 旧 | 拆成 | 说明 |
|---|---|---|
| `core/playback_commands.py` | `core/playback_intent.py`：`PAUSE`…`BACK`、`_COMMANDS`、`_NEED_ACTIVE`、三个正则、`_REPLIES`、`_NOT_PLAYING`、`ControlReply`、`is_control_reply`、`normalize`、`_LOOKUP`、`match`<br>`bot/playback_commands.py`：`_playback`、`_player_started`、`_progress`、`_is_active`、`_is_paused`、`_client`、`_INTENT`、`_do`、`try_handle` | `stop_commands`、`app/quote`、三个通道只用匹配那一半 |
| `voice/app_react.py` 的表情表 | `core/reactions.py` | R4 |
| `voice/app_chat_shadow.py` 的 `new_line_body`、`UI_PREFIX` | `core/line_ids.py` | R5 |
| `channels/host.py` 的 `_TEXT_COMMANDS`；`app_quote` 的 `_BOTCORE_COMMANDS` | `core/text_commands.py` | R7 |
| `HostChannel._build_reply_card` 等 5 个 | `infra/feishu_reply_card.py` | R6 |

### 3.4 改名清单（只改名不副实的）

| 旧 | 新 | 理由 |
|---|---|---|
| 模块 `voice/discord_voice_sidecar.py` | 按 3.3.5 拆 | 大半是所有出口共用的 |
| 模块 `voice/livekit_out.py` | 按 3.3.4 拆 | 不只是「out」，是唯一的房间连接加一堆 App 协议 |
| 模块 `channels/livekit.py`、类 `LiveKitChannel` | `channels/app/`、`AppChannel` | 对端是 App；它自己也不负责连接 |
| 模块 `voice/livekit_io.py`、类 `LiveKitVoiceIO` | `channels/web_voice_call.py`、`WebVoiceCall`（如果不归档的话） | 它就是浏览器 `/voice` 通话 |
| 模块 `voice/app_audio.py` | `app/history_audio.py` | 管历史行音频的取回和重生成，不是「App 音频」的总称 |
| `livekit_out.start_sidecar` / `stop_sidecar` | `enable` / `disable` | 背后没有 sidecar 进程，只是 `/lkon` `/lkoff` 的持久化开关 |
| `livekit_out._sidecar()` | `_playback_engine()` | 它返回的是播放引擎模块 |
| `_app_sender_ok` / `_app_identities` | `is_app_identity` / `app_identities` | 被 3 个模块 import，不该是私有名；也拿来判断参与者，不只判断发送方 |
| `publish_state` / `publish_status` | `publish_agent_state`（属性 `cc.bot.state`）/ `publish_status_line`（属性 `cc.status`） | 两个名字几乎一样，发的是两个不同的属性 |
| `_sidecar_loop` / `_sidecar_thread` | `_voice_loop` / `_voice_thread` | 共用的语音线程，不属于 Discord；拆文件时每处访问本来就要改 |
| `set_feishu_bridge` | `set_host_bridge` | 注册的是 HostChannel；调用方只有 host |
| `info_scorer._get_client` | `info_scorer.get_client` | 私有名被别的模块跨文件调用 |
| `HostChannel._voice_progress_updater` | `_register_voice_card` | 它自己的 docstring 就说只是登记卡片，交给刷新任务 |
| `HostChannel.inject_synthetic_text(source="zello-stt")` | 默认值改成 `""` | App 也走这个入口。`test_app_chat` 断言了默认值，一起改。**这一条是改默认参数**，放进 Zello 归档那个 commit |

**不改的**（看着像但名副其实，或者改了没好处）：`maybe_start_discord_voice_sidecar`（共用 loop 是 `start_voice_loop` 起的，
它只是兜底调一次）；`load_feishu_style`、`_send_long`、`_create_feishu_card_envelope`（确实是讲飞书平台的）；
进程内的通道标记 `"feishu"`（channels.md 定过）；`BotVoiceClient`；`dsh_worker.py`。

### 3.5 第 9 批：依赖倒置设计

> 状态：**设计已审（Chris 2027-01-02 16:48 拍板，见 3.5.9）；9a～9c 已做（分支 `day/batch9abc`，等实机回归）；9d 已做（分支 `day/batch9d`，等实机回归）；9e～9g 未动。** 3.5.2 的行号以 main `4efca79` 为准（做 9a～9c 之前）。
> 范围：R9～R13（第 7、8 批显形的 24 条分层违规、15 个模块对），外加同层的小环 `app.chat_shadow ⇄ app.files`（下文叫 C2）。

#### 3.5.1 目标和验收口径

- `python3 scripts/arch-deps.py layers` 裸跑 **0 条**；`cycles` 的 top 和 top+lazy 两份都是 **0 组**。
  `docs/architecture-baseline.txt` 删到只剩文件头注释。
- **行为逐条不变**：RPC 名、topic、参与者属性、磁盘路径、logger 名不变；每个调用在哪条线程上跑、先后顺序如何，也都不变。
  这一批只改「谁认识谁」，不改「做什么」。
- 做完以后 `livekit/`、`playback/` 两个包**不再出现 `closecrab.app` 和 `closecrab.bot`**，包括字符串形式的模块名。
  不装 App 也能单独 import 它们、单独测。App 接到下层的地方只剩 `app/wiring.py` 这一个文件，由 `main.py` 调一次。
- 用模拟核对过（把下表要消掉的边从 `arch-deps` 的依赖图里删掉，再重算强连通分量）：删掉 24 条违规边 ＋ C2 的一条边以后，两组环都没了，也不会冒出新环。
  新加的边全是向下的：`main → app.wiring`，`app.wiring → livekit / playback / app.*`，`playback.* → playback.device_sync / playback.unsynth`，
  `app.chat_shadow / app.files → core.attach_markers`。

#### 3.5.2 逐条清单：谁引用谁、为什么

每一行都对照源码核对过。L 是 `arch-deps` 报的行号，「用途」写的是这一行 import 进来以后实际调了什么。

**R9：房间连接替 App 装配（`livekit.room`，10 条 / 8 对）**

| # | 边 | 写法 / 行 | 用途 |
|---|---|---|---|
| 1 | `room → app.attention` | top L50 | `_session` 连上后调 `app_attention.register(room)`：注册 `cc.attention` RPC，并补写一次 `cc.attention` 属性 |
| 2 | `room → app.chat_shadow` | top L50 | `_session` 调 `register_history_rpc(room)`（`cc.history`）；`start()` 在起线程前调 `configure(bot_name, room)` |
| 3 | `room → app.history_audio` | top L50 | `_session` 调 `register_audio_rpc(room)`（`cc.audio` / `cc.audio.regen`）；`start()` 调 `configure(room)` |
| 4 | `room → app.profile` | top L50 | `_session` 调 `register(room)`（`cc.profile.set` ＋ 补写 `cc.lecture_media`）；`start()` 起线程后调 `init(bot, room)`，再把 `registry_fields()` 作为 `livekit_registry.register(extra=…)` 一起写进 LiveKit 库 |
| 5 | `room → app.status` | top L51 | 连上后读 `status._last_status_text`，有就补发底部状态行 |
| 6 | `room → app.status` | top L52 | 同上，补发用的是 `_spawn_publish_status` |
| 7 | `room → app.playback_rpc` | lazy L349 | `_session` 调 `_register_playback_rpc(room)`（`cc.playback.*` 八个 RPC） |
| 8 | `room → app.playsync` | lazy L350 | `_session` 调 `_register_reply_rpc(room)`（`cc.reply.got/done`）；有 App 进房和刚连上时调 `publish_play_state(...)` |
| 9 | `room → app.playsync` | lazy L482 | `start()` 开头 `import playsync` 只为了它的 import 副作用：把 `publish_play_state` 挂成 `playstate.STATE.listener`（第 7 批留下的临时边） |
| 10 | `room → playback.playstate` | top L53 | 上面两处补发用 `playstate.STATE.touch()` 取快照 |

另外 `room → core.turn_steps`（lazy L375，`register_turn_steps_rpc`）不算违规（livekit 在 3 层，core 在 1 层），但它注册的是 App 的 RPC。按 2.2「livekit 不放任何业务 RPC」，这一处一起挪走。

**R10：出声那头问播放器（1 条）**

| # | 边 | 写法 / 行 | 用途 |
|---|---|---|---|
| 11 | `speaker → playback.output` | lazy L90 | `_pump` 等了一秒没新音频时调 `_still_playing()`：播放器还在播这一段（TTS 句间停顿）就不关轨，播完了或暂停了才关 |

**R12：重播缓存写盘后清「没合成」记录（1 条）**

| # | 边 | 写法 / 行 | 用途 |
|---|---|---|---|
| 12 | `replay_buf → app.history_audio` | lazy L244 | `_write_buf_file` 写好完整 PCM 以后调 `clear_unsynthesized(fid)`：这段已经有音频了，`cc.audio` 不该再回「没合成」 |

**R11：说话队列直接驱动 App 设备同步（`playback.speak_queue`，11 条 / 4 对）**

| # | 边 | 写法 / 行 | 所在函数 → 调了什么 |
|---|---|---|---|
| 13 | `→ app.history_audio` | lazy L895 | `_note_unsynthesized` → `note_unsynthesized(fid, text, why)`：合成失败时记一笔 |
| 14 | `→ app.playsync` | lazy L364 | `_cancel_reply_jobs` → `publish_reply_stop(seq)`：打断时让 App 停本地播放 |
| 15 | `→ app.playsync` | lazy L390 | `_play_job` → `publish_reply_turn`（none / local / live / skip，可带 paused）、`local_ready`、`mark_local_paused`、`wait_local_done` |
| 16 | `→ app.playsync` | lazy L584 | `_play_replay` → `local_ready`、`publish_reply_turn`、`wait_local_done` |
| 17 | `→ app.playsync` | lazy L1000 | `is_paused_for_user` → `local_paused(cur)` |
| 18 | `→ app.playsync` | lazy L1047 | `user_returned` → `clear_local_pause(cur)` |
| 19 | `→ app.playsync` | lazy L1133 | `_drop_item` → `publish_reply_turn(fid, seq, "skip")` |
| 20 | `→ app.reply_audio` | lazy L259 | `_do_speak` 流水线外的老路径（带 fid、但不在合成流水线里的段）：整段落盘后 `publish_reply_audio(fid, path)` |
| 21 | `→ app.reply_audio` | lazy L322 | `_on_synth_done` → `publish_reply_audio_pcm(...)`：合成完提前推 |
| 22 | `→ app.reply_audio` | lazy L827 | `_finish_missing` → `publish_reply_audio_pcm(...)`：截断的段补完后推完整版 |
| 23 | `→ app.reply_text` | lazy L1279 | `_publish_reply_text_now` → `publish_reply_text(...)`：播放器收下回复时，文字立刻进 App 聊天框 |

**R13：播放控制 RPC 找门面（1 条）**

| # | 边 | 写法 / 行 | 用途 |
|---|---|---|---|
| 24 | `app.playback_rpc → bot.voice_client` | lazy L57 | `_register_playback_rpc` 里 `get_client()`：六个改状态的 RPC 交给 `BotVoiceClient.rpc`（唯一执行入口，12-15 定的规矩），`progress` 查询和 replay 的入参校验也要用 `progress()` |

**C2：同层小环（不算分层违规，`cycles` 会报）**

| 边 | 写法 / 行 | 用途 |
|---|---|---|
| `app.chat_shadow → app.files` | lazy L218 | `AppChatShadow.record` 兜底：正文里漏进来的附件标记用 `scrub_markers` 抹掉服务器路径（纯文本函数） |
| `app.files → app.chat_shadow` | lazy L149 | `room_name()` 兜底：附件仓库没配过房间时，跟聊天影子用同一个房间 |

**13 个模块那组环是怎么连起来的**：环里每一条「回头」的边，都正好是上表 R9～R13 的某一条。
例如 `room → app.playsync → room`、`speak_queue → app.history_audio → speak_queue`、
`speaker → playback.output → livekit.room → speaker`、`app.playback_rpc → bot.voice_client → livekit.room → app.playback_rpc`。
`playback.synth`、`playback.replay_buf` 被卷进来，是因为 `replay_buf → app.history_audio → speak_queue → synth → replay_buf`。
模拟结果：9a～9c 做完，违规少 3 条，大环还在（缩到 10 个模块）；再做完 9d（R9），这组环就没了（逐批预期见 3.5.6）。

#### 3.5.3 总体做法：接口放哪一层、谁注册、谁调用

原则就一条：**接口由用它的一方定义，放在下层；上层去实现，由装配点（`main.py`）把两边接上。**
不能倒置的地方（数据本来就属于下层，或者只是个纯函数），直接把它挪到下层，不绕回调。

| 机制 | 接口定义在 | 实现者 | 谁注册 | 谁调用 | 消掉 |
|---|---|---|---|---|---|
| 房间插件 `RoomPlugin` | `livekit/room.py`（3 层） | `app/wiring.py::AppRoomPlugin` | `main` → `app.wiring.install()` → `room.add_plugin()` | `room.start()`、`room._session()` | R9（#1～#10）|
| 设备同步端口 `DeviceSync` | 新文件 `playback/device_sync.py`（4 层） | `app/wiring.py::AppDeviceSync` | 同上 → `device_sync.install()` | `speak_queue` | R11 里的 #14～#23 |
| 播放探针（一个 `Callable[[], bool]`） | `livekit/speaker.py` | `playback/output.py::player_sounding` | `playback.output.get_player()` 建播放器时 | `speaker._still_playing()` | R10（#11）|
| 播放控制 `PlaybackControl` | `app/playback_rpc.py`（5 层） | `bot.voice_client.BotVoiceClient`（签名本来就对得上） | `main` 把 `get_client` 交给 `app.wiring.install(playback_control=…)` → `playback_rpc.set_controller()` | `cc.playback.*` 的 handler | R13（#24）|
| 下沉：「没合成」账本 | 新文件 `playback/unsynth.py` | — | — | `speak_queue`、`replay_buf` 写；`app.history_audio` 读 | R12（#12）、R11 里的 #13 |
| 下沉：附件标记抹路径 | 新文件 `core/attach_markers.py` | — | — | `app.chat_shadow`、`app.files` | C2 |
| 播放状态主监听 | 已有的 `playstate.STATE.listener` 槽位 | `app.playsync.publish_play_state` | `app.wiring.install()` 显式赋值，删掉 import 副作用 | `PlayState` 每次变化 | R9 里的 #9 |

接口长这样（评审用的草图，落地时 docstring 照现有风格补全）：

```python
# livekit/room.py
class RoomPlugin:
    """挂在这条房间连接上的插件。四个阶段都有空实现，插件只覆盖用得到的。"""
    def starting(self, bot_name: str, room_name: str) -> None: ...   # 【调 start() 的线程】起连接线程之前
    def started(self, bot_name: str, room_name: str) -> dict | None: ...  # 【同上】线程起来之后；返回要并进房间登记的字段
    def attach(self, room) -> None: ...      # 【livekit 线程】每次连上（含重连）、置 _connected 之前：在新 room 上注册 RPC / 事件
    def connected(self, room) -> None: ...   # 【livekit 线程】置 _connected 之后：补发属性 / 状态

def add_plugin(p: RoomPlugin) -> None: ...   # 幂等；要在 start() 之前挂
def remove_plugin(p: RoomPlugin) -> None: ...

# playback/device_sync.py
class DeviceSync(Protocol):
    """播放这一层要让「远端设备」知道的事和要问它们的事。现在只有 App 实现它。"""
    def reply_text(self, text: str, fid: str, *, turn_log: str | None) -> None: ...          # 【任意线程】
    def reply_audio_file(self, fid: str, path: str) -> None: ...                           # 【任意线程】
    def reply_audio_pcm(self, fid: str, pcm: bytes, seq: int, *, what: str) -> None: ...   # 【任意线程】
    def turn(self, fid: str, seq: int, mode: str, *, paused: bool = False) -> None: ...    # 【任意线程】
    def stop(self, seq: int) -> None: ...                                                  # 【任意线程】
    def local_ready(self, fid: str) -> bool: ...                                           # 【任意线程】
    def mark_local_paused(self, fid: str) -> None: ...
    def local_paused(self, fid: str) -> bool: ...
    def clear_local_pause(self, fid: str) -> None: ...
    async def wait_local_done(self, fid: str, timeout: float, *, cancelled, follow_state: bool) -> str: ...
        # 【语音线程 loop】只准轮询线程安全的账，不准 await 别的 loop 上的东西

class NoDevices:   # 默认值：没有设备 ＝ 今天「LiveKit 没连上」时的行为
    # 推送类全部空操作；local_ready / local_paused → False；wait_local_done → "no_app"

def install(impl: DeviceSync | None) -> None: ...   # None ＝ 换回 NoDevices
def current() -> DeviceSync: ...

# livekit/speaker.py
def set_playing_probe(fn: Callable[[], bool] | None) -> None: ...

# app/playback_rpc.py
class PlaybackControl(Protocol):
    def rpc(self, method: str, payload: dict | None = None, who: str = "") -> bool: ...
    def progress(self): ...     # (played, total, active, fid, paused) 或 None
def set_controller(provider: Callable[[], PlaybackControl] | None) -> None: ...

# app/wiring.py
def install(*, playback_control: Callable[[], "PlaybackControl"]) -> None:
    """幂等。挂 AppRoomPlugin、装 AppDeviceSync、设 STATE.listener、交出播放控制。main 在 AppChannel.attach 之前调一次。"""
```

两条落地细则，目的是让现有测试和脚本里的 monkeypatch 不失效：

1. `AppRoomPlugin` 和 `AppDeviceSync` 里**一律写 `模块.函数(...)`**（如 `playsync.publish_reply_turn(...)`、`app_chat_shadow.configure(...)`），
   每次调用时现查，不在 import 或注册时把函数捕获下来。这样今天对 `playsync.local_ready`、`reply_audio.publish_reply_audio_pcm` 打的补丁照样生效，
   `scripts/app-livekit-e2e.py` 对 `app_chat_shadow.configure` 的替换也照样生效。
2. 插件的 `attach` 里，注册顺序照抄今天 `_session` 的顺序：playback RPC → history → turn_steps → audio → reply RPC → attention → profile → 进房事件。
   room 先跑全部插件的 `attach`，再跑老的 `_room_handlers`（AppChannel 的文字 / 语音 / 附件）。这样整体次序跟今天逐条一致。

#### 3.5.4 每条为什么这么选

**R9 用「带生命周期的插件」，不用另外几种**
- 不用「每个阶段一个回调列表」（`on_start` / `on_started` / `add_room_handler` / `on_connected` 四个口子）：
  一个功能要分别挂四处，漏挂一处就静默失效（这个仓库吃过好几次「做好了没挂上」的亏）。插件是一个对象一次注册，四个阶段齐了。
- 不用发布订阅：`started()` 要有返回值（名片字段要跟 `enabled: true` 在同一次写入里进 LiveKit 库，今天就是一次写，拆成两次会多一次 Firestore 写、顺序也变）；
  `connected()` 必须排在 `state._connected = True` **之后**（见 3.5.5 里状态行的例子）。这两点发布订阅都表达不了。
- 不在 room 里留一张「要注册的模块清单」：那样 room 仍然知道 App 有哪些功能，只是从 import 换成了字符串。
- 基类带空实现，而不是 ABC 强制全实现：插件多半只用一两个阶段（AppChannel 只用 `attach`）。
- `add_room_handler` 保留（AppChannel 在用，`test_app_chat` 钉着），内部不改。AppChannel 要不要也改成插件，不在这一批做。

**R10 用「单个探针回调」，由播放器的主人注册**
- 要问的只是一个布尔值，一个 `Callable` 就够了。为它定义 Protocol 是多余的仪式。
- 不改成「播放器主动通知 speaker 开关轨」：开关轨的时机（一秒没新数据才问一次）是 09-24 实测调出来的。改成推送等于重写这段逻辑，不是倒置依赖。
- 不放到 `app/wiring` 里注册：这一条是 playback 和 livekit 之间的事，跟 App 无关。
  注册点放在 `output.get_player()`（建播放器单例的那一刻），是因为有一个现成的不变式：**音频只能经播放器的 sink 写进 speaker**，
  所以 speaker 里一旦有数据，探针必然已经挂上。没挂的时候按「不在播」处理，跟今天播放器里没有段时的答案一样。
- 行为上唯一的差别：今天 `_still_playing()` 会顺手 `get_player()`，把播放器线程建出来（`test_livekit_speaker_gate` 的注释专门为这个收尾）。
  改完以后不再有这个副作用，播放器照旧在第一次出声时建。

**R11 用「一个端口（Protocol）＋ 空对象默认值 ＋ 单槽注册」**
- 不拆成十个独立回调：十个操作里有三个要返回值、一个是协程，它们是同一个对端（房间里的 App）的同一份握手协议。
  一份有类型的契约、一个注册点、测试里一个假实现，比十个散落的槽位好维护。
- 不用发布订阅：`local_ready`、`local_paused`、`wait_local_done` 必须有唯一的回答者，还要有返回值。
  推送类（turn / stop / 音频 / 文字）看着像通知，但它们和 `playstate` 广播之间有严格的先后（见 3.5.5 第 1 条），只有一个订阅者（App），没必要上总线。
- 用空对象（`NoDevices`），而不是在 20 来个调用点写 `if hook is None`：「没有设备时该怎么办」只写一处，
  而且就等于今天 LiveKit 没连上时的行为（推送静默丢、`local_ready` 为假所以走直播、`wait_local_done` 立刻回 `no_app`）。
- 接口按十个方法一起放，不再按「推送」和「本地播放握手」拆两个接口：实现者只有一个，生命周期相同，拆开以后要注册两次。需要时可以再拆，记为可选。
- `speak_queue` 里现有的 `lk_room.is_connected()` 判断**原样留着**：playback → livekit 是合法的方向，挪进适配器等于改了「没连上时打哪行日志」，
  这一批不夹带这种改动。

**R12 和 #13：把「没合成」账本挪进 playback，不做倒置**
- 这份账本记的是播放这一层的事实：这段回复没有音频，原文是什么。它由 `speak_queue` 写、由 `replay_buf` 清，只有 `cc.audio` 在读。
  数据的主人应该是写它的一层。用回调的话，数据留在 app、由 playback 去「通知」，这本来不是通知，而是状态，回调只会多绕一圈。
- 挪成 `playback/unsynth.py`：`UNSYNTH_DIR`、`UNSYNTH_KEEP_*`、`_unsynth_path`、`note_unsynthesized`、`unsynthesized`、`clear_unsynthesized`、`_prune_unsynth`。
  **磁盘目录 `~/.closecrab/reply-unsynth` 不变**，logger 名保留 `closecrab.voice.app_audio`，`history_audio` 从它导入。新旧代码读写同一份数据，回滚不用迁移。

**R13 用「控制器提供者注入」，接口由 App 这边定义**
- `PlaybackControl` 由用它的一方（`app/playback_rpc.py`）定义。`BotVoiceClient` 不用改、不用继承，签名本来就满足这个接口。
- 注入的是提供者（`get_client` 这个函数），不是实例：现有注释写明「client 每次现取，不在注册时捕获」，测试也会换单例，传提供者就保住了这一点。
- 不把 `playback_rpc` 挪进 `bot/`：它是 App 协议，按 2.2 的判据（删掉 App 就该整个删掉）属于 `app/`。
- 不让 handler 绕过门面、直接调 `speak_queue` / `output`：那会破坏 12-15 定下的「播放控制唯一执行入口」。
- 没连上控制器时，handler 回 `{"ok": false, "error": "播放控制没接上"}`，并记一条 WARNING。今天这种情况不会发生（单例总能取到），将来漏接了也看得见。

**C2：纯函数下沉到 core（照第 2 批 `line_ids` 的做法）**
- 把 `scrub_markers`、`MARKER_RE`、`_FAILED_IMG_RE`、`IMAGE_EXTS`、`sanitize_name` 挪进 `core/attach_markers.py`，`app/files.py` 再从那里导入，
  这样 `app_files.scrub_markers` 这些调用写法（`channels/app`、`scripts/app-chat-scrub-paths.py`、`test_app_files`）都不用改。
- 另一种断法是砍 `files → chat_shadow`：由装配层在启动时就给附件仓库配好房间。但那会让附件清理线程提前启动，是行为改动。下沉纯函数则是零行为改动。

**统一禁止的做法：用字符串找模块来绕分层。** `sys.modules.get("closecrab.app.…")`、`importlib.import_module("closecrab.bot…")`
这类写法 `arch-deps` 看不见，但依赖照样存在（第七节表里 R14 那一行就是前车之鉴）。9g 加一条守卫测试：
`livekit/`、`playback/`、`speech/`、`core/`、`infra/` 下出现指向更上层的模块名字符串就失败。
现有的 `bot.voice_client` 用 `sys.modules.get("closecrab.app.playsync")`、`app.playback_rpc` 用 `sys.modules.get("closecrab.playback.speak_queue")`，
都是上层查下层，方向合法，不动。

#### 3.5.5 线程和 asyncio 的边界

**现状（读代码确认）**：一个 bot 进程里跟这批有关的线程有下面这些。

| 线程 | 里面跑什么 | 事件循环 |
|---|---|---|
| 主线程 / 主通道的 loop | BotCore 一轮、`BotVoiceClient.say` → `stream_speak_text`、`_publish_reply_text_now` | 主通道自己的 |
| `livekit-out` | `room._run` / `_session` / `_pump`、LiveKit SDK 派发的全部 RPC handler 和房间事件、`run_in_room` 起的 task | `state._loop` |
| `voice-sidecar-loop` | 说话队列 consumer、`_play_job` / `_play_replay`、合成流水线、`wait_local_done` 的轮询 | `speak_queue._voice_loop` |
| `voice-player` | `UnifiedPlayer` 的时钟：按帧喂 sink（→ `speaker.write_threadsafe`），回调 `output._on_progress` → `STATE.reanchor` → 监听器 | 无 |
| executor / 后台线程 | `history_audio` 的 `run_in_executor`、名片读写、房间登记心跳、附件清理 | 无 |

现在的代码靠五条规矩保证跨线程安全，第 9 批一条都不破：

1. **进 livekit 线程只走 `call_soon_threadsafe`**：`_publish_reliable`、`run_in_room`、`app.status` 的 `publish_*`、`reply_audio` / `reply_text` 的发送，
   都是在调用方线程上把 payload 编好，再送进 `state._loop`。唯一的例外是只读快照：`has_listener`、`identity._current_apps` 跨线程读 `remote_participants`，注释里写明了差一拍无所谓。
   因为都是 FIFO 送进同一个 loop，**同一线程先后发出的包，到 App 的顺序跟调用顺序一致**。比如 `_play_job` 里先 `publish_reply_turn`、再 `STATE.start(...)`（后者经监听器发 `cc.playback.state`），两包的先后就靠这一点保证。
2. **进语音线程只走 `run_coroutine_threadsafe` / `call_soon_threadsafe`**：`stream_speak_text`、`barge_in` → `_drain_speak_queue`、`request_replay` 里的 `_go`。
3. **共享的账都用 `threading.Lock`**：`playsync._ack_lock`、`PlayState._lock`、播放器的 `RLock`、`attention`、`history_audio._lock`。`PlayState` 的监听器在锁外调用。
4. **语音线程等 App 用轮询，不跨 loop await**：`wait_local_done` 每 0.1 秒读一次加锁的回执簿，不拿 livekit loop 上的 future。
5. **RPC handler 在 livekit 线程上同步调门面**：`BotVoiceClient.rpc` 改的是播放器（RLock）、`STATE`（Lock），`request_*` 再自己跳进语音线程。

**第 9 批给新接口定的规矩**

- **钩子在调用方线程上同步执行，调用点就是今天直接调用的那一行。** 不引入总线线程，也不引入队列。这样规矩 1 里的包序、返回值、异常位置全部不变。
  这也是 R11 不选发布订阅的第二个理由：异步派发会让 `cc.reply.turn` 和 `cc.playback.state` 的先后变得不确定。
- **每个接口方法标线程标签**（沿用仓库里已有的【任意线程】/【语音线程 loop】/【livekit 线程】写法，见 3.5.3 草图）。实现必须不阻塞；要去别的线程就自己跳过去。
  `AppDeviceSync` 全是转调今天的函数，这些函数本来就满足这一点。
- **`DeviceSync.wait_local_done` 是在调用方的 loop（语音线程）里跑的协程**：实现只准轮询线程安全的状态，不准 await 绑在 livekit loop 上的对象。今天的实现满足。
- **插件阶段和「已连上」标志的先后是契约**：`attach` 在 `state._connected = True` 之前，`connected` 在它之后。
  例子：`app.status.publish_status_line` 是「先记 `_last_status_text`，再看 `_connected`」，`_session` 是「先置 `_connected`，再读 `_last_status_text`」。
  两边这样交叉，任何一份状态都不会两边都错过。`connected()` 必须留在置位之后，3.5.6 的 9d 用源码顺序测试把它钉住（今天 `test_app_status` 就是这么钉的）。
- **注册只在启动时发生一次**：在 `main` 里，`AppChannel.attach()` 和 `BotVoiceClient.start()` 之前，这时 livekit 线程和语音线程都还没起。
  之后槽位只读不写，读是一次属性访问，不加锁。插件列表照 `_run_room_handlers` 的做法先 `list(...)` 拷一份再遍历。
- **每个钩子调用都包一层 try / log**，跟今天各调用点的写法一致：App 那边出错，不能把播放或连接带崩。
  `starting` / `started` 出错的处理从「跟着 `start()` 一起抛」变成「按插件隔离、记 exception」。今天能抛的只有 `history_audio.configure`，它只做赋值，实际上不会抛，所以实际行为等价。
- **插件不得跨连接缓存 room**：每次重连都是新的 room 对象，要晚点发东西就用 `run_in_room`，跟今天一样。

#### 3.5.6 小批：怎么切、每批做什么

先做三个跟语音热路径无关、零行为改动的（9a～9c），再做装配层（9d），最后是两个依赖 9d 的（9e、9f）。每批一到两个 commit，可以单独 revert。
依赖关系：9a、9b、9c 互不依赖，也不依赖后面；9e、9f 依赖 9d；9e 和 9f 之间互不依赖。回滚 9d 之前要先回滚 9e、9f。

| 批 | 改什么 | layers（条 / 对） | cycles（top+lazy） | 估计改动 | 实机回归 |
|---|---|---|---|---|---|
| 开工前 | — | 24 / 15 | 2 组（13 ＋ 2） | — | — |
| **9a** C2 | `core/attach_markers.py` | 24 / 15 | 1 组（13） | 约 60 行（多是搬） | 轻 |
| **9b** R12 ＋ #13 | `playback/unsynth.py` | 22 / 13 | 1 组（11） | 约 200 行（多是搬） | 轻 |
| **9c** R10 | speaker 探针 | 21 / 12 | 1 组（10） | 约 60 行 | 中 |
| **9d** R9 | `RoomPlugin` ＋ `app/wiring.py` | 11 / 4 | **0** | 约 450 行 | **全量** |
| **9e** R13 | `PlaybackControl` 注入 | 10 / 3 | 0 | 约 120 行 | 播放控制 |
| **9f** R11 | `DeviceSync` 端口 | **0 / 0** | 0 | 约 450 行 | **全量** |
| **9g** 收尾 | 守卫测试、CI 改严、文档 | 0 / 0 | 0 | 约 120 行 | 不用 |

行数是按调用点数和要搬的函数长度估的，包括测试，不包括文档。每批的验证照 6.1 第 3 步那套（`check-imports`、`import closecrab.main`、ruff、全量 pytest、layers、cycles），
外加在本批的提交里删掉基线里对应的行。

**9a：断 C2**
- 范围：新建 `core/attach_markers.py`，放 `scrub_markers`、`MARKER_RE`、`_FAILED_IMG_RE`、`IMAGE_EXTS`、`sanitize_name`。`app/files.py` 改成从那里导入（名字照旧能从 `app_files` 上取到）；
  `chat_shadow.record` 里那行 lazy import 改成顶层导入 `core.attach_markers`。
- 测试：新增 `tests/test_attach_markers.py`，把 `test_app_files` 里 `scrub_markers` 的用例挪过去直接测 core，并断言 `app_files.scrub_markers is attach_markers.scrub_markers`。
- 实机：飞书发一张带图的消息，App 聊天记录（含断线补拉）里那行显示「[图片] 名」，不带服务器路径。

**9b：「没合成」账本下沉**
- 范围：新建 `playback/unsynth.py`（函数和常量见 3.5.4）。`history_audio` 改成从它导入，`note_unsynthesized` / `clear_unsynthesized` / `unsynthesized` 这些名字仍然能从 `history_audio` 上取到；
  `speak_queue._note_unsynthesized` 和 `replay_buf._write_buf_file` 改成调同层的 `unsynth`。
- 测试：`test_tts_short_batch`、`test_app_audio`、`test_voice_reply_pipeline` 三处对 `A.UNSYNTH_DIR` 的补丁按 3.2 规则 4 改打在 `playback.unsynth` 上。
  新增一条用例：import `playback.replay_buf` 写一段 PCM 以后，记录被清掉，而且整个过程 `sys.modules` 里没有 `closecrab.app.*`（在子进程里跑，跟别的测试隔离）。
- 实机：对一条已经记过「没合成」的旧回复点播放，App 显示「语音没生成」；点「重新生成」能播，`~/.closecrab/reply-unsynth/` 里那个 fid 的文件随后消失。再验一次普通回复照常出声。

**9c：speaker 的播放探针**
- 范围：`output.py` 新增公开函数 `player_sounding()`，内容就是今天 `_still_playing` 里判断的那两行；`get_player()` 建好播放器以后调 `speaker.set_playing_probe(player_sounding)`。
  `speaker._still_playing()` 改成调探针（没挂就返回 False），函数名保留，因为 `test_livekit_speaker_gate` 对它打补丁。
- 测试：`test_voice_playback_state::test_live_gate_ignores_local_state` 改测 `output.player_sounding()`；新增探针的三种情况（没挂、挂了返回真、探针抛异常按假）。
  `test_livekit_speaker_gate` 里为「顺手建出播放器」写的收尾可以删掉。
- 实机：说一段 30 秒以上、句间有停顿的回复，中途不出现「本地音轨静音」（bot.log 里应该是「缓冲空了一秒但播放器还在播」）；播放中按暂停，出现静音那行；按继续，重新打开。

**9d：房间插件和装配层（R9，风险最高的一批之一）**
- 范围：
  - `livekit/room.py`：加 `RoomPlugin` / `add_plugin` / `remove_plugin` / `_run_plugins`。`start()` 里按「starting → 起线程 → started（合并 extra）→ 登记」跑；
    `_session()` 里按「发布音轨 → 插件 attach → `_room_handlers` → 置 `_connected` → 插件 connected → 关门 `_gate(False)`」跑。
    删掉 L50～L53 的 import、L349～L350 的 lazy import、`start()` 开头的 `import playsync`，以及对 `turn_steps`、`status`、`playstate` 的直接调用。
    没挂任何插件时，`start()` 记一条 WARNING（「房间连接上没有插件：App 的 RPC 都不会注册」），措辞里不提 App 的具体模块。
  - 新建 `app/wiring.py`：`AppRoomPlugin` 四个阶段的内容逐行搬自 `room.py`，`install()` 负责挂插件、设 `STATE.listener = playsync.publish_play_state`；
    `app/playsync.py` 删掉 import 时那行副作用。
  - `main.py`：在 `AppChannel(...)` 之前加一段 `from .app import wiring; wiring.install(...)`，包 try/warning，跟上下文写法一致。
  - `scripts/app-livekit-e2e.py`：`lk_room.start` 之前补一行 `wiring.install(...)`。
- 测试（都能在 Linux 上跑，不装 livekit SDK）：
  - 新增 `tests/test_room_plugins.py`：用假插件驱动 `start()`（登记 / 线程都换成假的），验证阶段顺序、一个插件抛异常不影响别的、`started()` 返回的字段并进 `livekit_registry.register(extra=…)`；
    源码顺序测试钉住「attach → `_run_room_handlers` → 置 `_connected` → connected」。
  - 新增 `tests/test_app_wiring.py`：在假 room 上跑 `AppRoomPlugin.attach`，注册到的 RPC 名集合写死在测试里，就是今天 `_session` 注册的 17 个：`cc.playback.*` 8 个、`cc.history`、`cc.turn.steps`、`cc.turn.step.detail`、`cc.audio`、`cc.audio.regen`、`cc.reply.got`、`cc.reply.done`、`cc.attention`、`cc.profile.set`，不多不少，并且每个都在 `contracts/app-livekit.v1.json` 的 `rpcs` 里；
    `connected()` 补发状态行和播放状态（补丁打在 `_publish_reliable`）；`install()` 调两次只挂一次；装完以后 `STATE.listener is playsync.publish_play_state`。
  - 改：`test_app_chat` 第 243～244 行的源码顺序断言改成新的写法；`test_app_status::test_session_resends_last_status_after_connect` 改成钉插件 `connected` 的位置；
    `test_voice_playback_state::test_state_is_published_on_livekit_topic` 先 `wiring.install()`（fixture）。
  - 新增一条装配测试：`main.py` 源码里 `wiring.install(` 在 `AppChannel(` 和 `init_client(` 之前。
- 实机：6.2 的全量清单，重点看 `/lkoff` → `/lkon`、`/restart` 后 App 立刻有底部状态行和播放状态（不用等下一次变化）、第二台设备进房立刻对齐、历史补拉和旧语音行播放、
  改头像、步骤详情页、手机闲置联动。每次连上房间，bot.log 里这些「已注册」都要在：播放控制 RPC、聊天补拉 RPC、步骤详情 RPC（两行）、历史音频 RPC（两行）、用户活跃 RPC、bot 名片 RPC（`cc.reply.got/done` 注册成功不打日志，靠 App 上出现 local 播放来验）。

**9e：播放控制注入（R13）**
- 范围：`app/playback_rpc.py` 加 `PlaybackControl`、`set_controller()`，handler 里的 `get_client()` 换成 `_controller()`；`wiring.install(playback_control=…)` 转交；`main` 传 `bot.voice_client.get_client`。
- 测试：`test_playback_rpc` 今天为了不 import 模块，把函数源码抠出来 exec。改完以后可以直接 import，传一个假控制器，这个 exec 的办法可以退掉。
  `test_live_lecture_stage::_call_playback_rpc` 也改成先 `set_controller(假的)`。新增「没接控制器时回 ok=false 并记 WARNING」。
- 实机：App 上的暂停 / 继续 / 跳过（含 `scope=section`）/ 重播（含 `queue`）/ seek / progress；两台设备互相跟着停。飞书卡片五个按钮走的是 `intent` → `rpc`，不经过这里，顺带验一遍。

**9f：设备同步端口（R11，另一批高风险）**
- 范围：新建 `playback/device_sync.py`（`DeviceSync`、`NoDevices`、`install`、`current`）；`app/wiring.py` 加 `AppDeviceSync`（纯转调，照 3.5.3 细则 1 现查模块属性），由 `install()` 装上。
  `speak_queue` 里 10 处函数体内的 `from ..app import …` 和后面的调用换成 `device_sync.current().xxx(...)`，每处原来的 try / except 和日志照旧。
- 测试：
  - 新增 `tests/test_speak_queue_devices.py`：只用 `FakeDeviceSync`（记调用、可设定 `local_ready` 和 `wait_local_done` 的结果）加假播放器，驱动 `_play_job` 的 none / local / live / 两段之间暂停 / 跳过，
    以及 `_play_replay`、`_drop_item`、`_cancel_reply_jobs`、`user_returned`，断言发给设备的调用序列。用子进程断言整个过程没有 import 任何 `closecrab.app.*`。
  - 新增 `NoDevices` 的语义测试（等于「没连上」）。
  - 现有对 `playsync.*` / `reply_audio.*` / `reply_text.*` 打补丁的测试（`test_voice_reply_pipeline`、`test_voice_pause_queue`、`test_voice_playback_state`、`test_reply_audio`、
    `test_voice_loop_without_discord`、`test_voice_tts_watchdog`、`test_reply_text_before_voice`、`test_voice_display_full_reply`、`test_card_timing`）加一个装好真 `AppDeviceSync` 的 fixture。
    补丁点不用改，因为适配器是现查的。
- 实机：6.2 全量清单，加上预合成这一路特有的：两台设备都回 got 以后走 local（bot.log 里「→ local」）、两段之间按暂停（下一段装好先停住）、按住说话自动暂停后松手继续、
  暂停着发新消息（那段被搁置，之后能从原位置继续）、说话中打断、合成截断后补完再推（出现「从第 N 字起补完了」）。

**9g：收尾**
- 守卫测试（见 3.5.4 最后一段）；`arch-deps.py cycles` 加 `--strict`（有环退 1），CI 的 `arch` job 改成 `layers --strict`（不带基线）加上 `cycles --strict`，同步改 `docs/ci.md`。
- 文档：本文件第一节 1.4 表、第七节现状和预演表、第九节；`.claude/rules/` 里提到 `room._session` 注册 App 功能的地方；`playstate.py`、`playsync.py`、`room.py` 模块 docstring 里「由 `_session` 注册」的说法。
- 删掉 `architecture-baseline.txt` 里最后的注释分组，只留文件头。

#### 3.5.7 做完以后

- 按 3.5.6 全做完，`layers` 是 0 条，`cycles` 两份都是 0 组。**没有哪条做不到**，也没有哪条不值得做：
  最大的两批（9d、9f）是真重构，但都只是「把调用点换成接口」，函数体不重写。
- 不在这一批做、但会记下来的：
  - `core.turn_steps.register_turn_steps_rpc` 把一个 LiveKit RPC 的注册写在 core 里。分层上合法（它只对 room 做鸭子类型调用），但跟 2.2「core 不做 IO」有点出入。这次只把调用挪进 App 插件，函数本身不动。
  - `history_audio.REPLY_BUF_DIR` 跟 `replay_buf._BUF_DIR` 是同一个目录的两份常量（注释里自己写了「三处同一个目录」）。9b 之后 app 可以直接从 playback 导入，是个顺手的清理，不在本批。
  - AppChannel 从 `add_room_handler` 改成插件。

#### 3.5.8 风险和回滚

| 风险 | 表现 | 防法 |
|---|---|---|
| 某条启动路径漏调 `wiring.install` | App 的 RPC 没注册、推送全被 `NoDevices` 吞掉，而且**不报错** | 启动时没插件记 WARNING；装配源码测试；e2e 脚本同步改；实机看 bot.log 里那几行「已注册」。`scripts/closecrab-smoke-test.sh` 可以加一项：近一次启动的日志里要有「播放控制 RPC 已注册」 |
| 注册或包的先后变了 | 偶发的「重连后状态行没补发」「新设备进房不对齐」 | 插件 attach 先于老 handler、connected 后于置位，两处都用源码顺序测试钉住；钩子同步执行，不引入异步派发 |
| 测试补丁悄悄落空 | 测试还绿，但测的已经不是真路径 | 适配器和插件一律现查模块属性；新测试用假实现直接测 playback，不依赖补丁 |
| 用字符串找模块绕过分层 | `arch-deps` 看不见的反向依赖又长回来 | 9g 守卫测试 |
| 半新半旧的进程 | `git pull` 了没重启，旧进程 lazy import 新文件时 ImportError 或新旧模块混用 | 照 5.3：拉代码紧接着 `scripts/launcher.sh restart all`，每台跑 smoke test |

- **回滚**：每个小批一到两个 commit，`git revert` 即可；9d 要连同 9e、9f 一起倒序回滚。
  这批不改 Firestore、不改 App 协议（契约 `contracts/app-livekit.v1.json` 不动，`test_app_contract` 照常对拍）、不改磁盘路径和 logger 名，所以回滚不用迁移数据，App 也不用跟着回滚。
- **上线节奏**：每批合并以后先在一个 bot 上跑实机回归，过了再 `launcher.sh restart all`。9d 和 9f 各自单独占一个白天，不跟别的批次合在一起上。

#### 3.5.9 拍板结果（Chris 2027-01-02 16:48）

1. **`wiring.install()` 放在 `main.py`，紧挨在 App 通道挂接（`AppChannel.attach()`）之前。已定。** 9d 用到，9d 照这个做。
   不放进 `BotVoiceClient.start()`：bot 层的门面不认识 App 的装配。
2. **「没合成」账本下沉到 `playback/`。已定，就是 9b**（`playback/unsynth.py`，磁盘目录、logger 名不变），不改成回调。
3. **开工前提已满足**：第 7、8 批 2027-01-02 在 tiemu 上实机回归通过（Chris 16:20），见第九节。
4. **环的检查要挡合并。已定，在 9g 做**：`cycles --strict` 进 CI 的 `arch` job，以后新长出来的 lazy 环也会让 CI 变红。
5. 实机回归的节奏照 3.5.8：9a～9c 一起推 `day/batch9abc`，先在 tiemu 上实机回归，过了再合 main；9d、9f 各自单独占一个白天。

---

## 四、Discord 语音 / Zello / 网页语音通话 / 数字人 归档

> **已执行（2027-01-02，A1～A4）**，实际做法和跟下文的出入见第九节，恢复方法见 `docs/ARCHIVED.md`。

现状（12-28 的 Firestore 配置快照）：所有 bot 的 `channels.zello.enabled` 都是 false 或没设，`hls_enabled` 没有一个是 true，
`channels.discord.voice_sidecar` 也都是 false 或没设，顶层 `livekit.enabled`（浏览器 `/voice` 通话的开关）全部没开。

### 4.1 最小改法（调用方已在全仓库 grep 过）

**Zello ＋ HLS**（tag `archive/zello-20270102`）
- 删 `voice/zello_voice_sidecar.py`。
- `playback.py`：删 `_zsv`、`_zello_online`、`_zello_write`、zello sink、`_on_progress` 里的 `zello_signal_done`，以及只为 Zello 服务的
  `_last_active`；`outlets()` 去掉 `"zello"` 键。sidecar 里有两处日志直接取 `outs["zello"]`，要一起改。
- `BotVoiceClient`：删 `start` / `stop` 里的 zello，删 `enable` / `disable` 的 `"zello"` 和 `"hls"`。
  `say` / `say_route` 去掉 `zello_fallback` 参数和返回值 `"zello"`，调用方有 `core/bot.py` 两处、`core/self_restart.py` 一处、
  `channels/livekit.py` 一处。
- `core/speech.heard_live` 去掉 `zello_took`，调用点在 `bot.py` 两处。
- `host.py`：从 `_TEXT_COMMANDS` 删四个命令、删 `/zelloon` `/zellooff` `/hlson` `/hlsoff` 四个分支、删 Zello 桥注册；
  `inject_synthetic_text` 的默认值见 3.4。
- 测试：`test_voice_fanout`、`test_voice_playback_wiring`、`test_tts_short_batch`、`test_bot_voice_client`、`test_botcore_speech`、
  `test_display_only`、`test_turn_steps`、`_livekit_harness`。
- 文档：README、README.en、`docs/full-reference.md`、CLAUDE.md 的 `config/zello` 行、`docs/stack-overview.md` 仓库表里的「Zello」。
- **风险**：`say_route` 的返回值决定要不要发播放控制卡片。改返回契约时，每个调用方都要核对它拿返回值做什么。

**Discord 语音通道**（tag `archive/discord-voice-20270102`）
- 删 `channels/discord_voice/`（拆完以后）或者 sidecar 的后半（没拆的话）。
- `playback.py`：删 discord sink 和 `ensure_discord_playing`（`begin` / `resume` / `replay` 里各调一次）。
- speak_queue：删 `_discord_wake` / `_discord_connected`，入队闸门只剩 `livekit_out.is_connected()`。
- `BotVoiceClient`：删 `maybe_start`、`enable` / `disable("discord")`；`live_listeners` 去掉 `"discord"` 键，连带 `heard_live(discord_connected)`。
- `host.py`：删 `/discordon` `/discordoff`、Discord 语音桥注册、`on_bot_speech` 里的 `set_broadcast_reply`。
  这个闸门如果还要，得先挪进 speak_queue 或 BotCore。删掉 sidecar 以后，`_send_voice_file` 在 host 里还有 4 处在用，要保留。
- `livekit_io` 里对 Discord 的回显（约 473 行）。
- 测试：3.3.5 列的 Discord 那 10 个整个删掉；其余 Discord 相关的断言逐个改。
- 日志脚本 `scripts/voice-watchdog-check.sh`、`scripts/.seg-probe.sh` 按 `closecrab.discord_voice_sidecar` grep，要判断还要不要。
- **风险**：改的正好是 LiveKit 出声的热路径：`_play_job` 开播前的唤醒、`stream_speak_text` 的入队闸门。

**浏览器 `/voice` 通话（`livekit_io`）＋ `instant_ack`**（tag `archive/web-voice-call-20270102`）
- 用到它的只有两处：host 在 `livekit.enabled` 时起 `LiveKitVoiceIO`（没有 bot 开），以及 Discord AgentSession 自己 new 的 `CloseCrabLLM`。
- sidecar 里那三处 `_closecrab_llm_instance()`，只有浏览器通话在进行时才有值，所以 Discord 那边永远拿到 None。
- 先把 `strip_voice_summary_and_file` 挪到 `core/speech.py`（4 个 a2ui / ask_user 测试用它），再删模块、`voice/web/index.html`、
  host 的 `/voice` 命令和启动段，以及 `instant_ack`（`pick_ack_by_seconds` 只有测试在调）。

**数字人（`avatar_link`、`avatar_policy`）**（tag `archive/avatar-20270102`）
- 数字人整条线 2026-12-09 停了，但它**没有开关**：每次连房间都会 attach；本机装了契约包，所以每次房间属性变化都会去探网关。
- 调用方只有 `livekit_out`（`attach`、`reset`、`_set_sink`，`local_ready` 里的 `avatar=_sink is not None`）和 `scripts/app-livekit-e2e.py`。
- 归档后 `speaker` 的 `_sink` 支线连同 4 个 `test_avatar_*` 一起去掉。**这是逻辑改动，不能混进纯搬家的 commit。**

**统一播放器的多出口抽象**：这次不动，只摘出口。只剩 livekit 一个出口时，`UnifiedPlayer` 照样靠自己的时钟走。
抽象要不要简化，等归档跑稳以后再议。

**四个 tag 都打在归档前的那个提交上**（执行时再定哈希，写进 `docs/ARCHIVED.md`）。如果先搬家后归档，
tag 要打在搬完、归档之前的提交上，恢复说明里的文件路径也用新路径。

### 4.2 判断：白天带实机回归做，放在拆 sidecar 之前

- 上面几处改的都是 LiveKit 出声的热路径，正确性只有真 App 会话验得出来，测试里的出口全是 mock 的。
- 跟搬家混在一起，出了问题没法二分定位。
- **先归档再拆 sidecar**：Discord 那 3200 行和约 12 个测试直接没了，3.3.5 里「共用部分反过来调 Discord」那 5 处也不用加过渡函数。
  所以推荐的顺序是：今晚第 0～6 批 → 白天四个归档（各自一个 commit ＋ 实机回归）→ 第 7、8 批。
- 如果白天来不及归档，第 7、8 批照 3.3.4 / 3.3.5 原样拆也行，Discord 部分整体进 `channels/discord_voice/`，归档时删一个目录即可。

---

## 五、兼容策略

### 5.1 查了什么

| 可能的调用方 | 结果 |
|---|---|
| 私有 skill 目录（只读查看） | **没有任何 `import closecrab`**；只引用了本仓库 `scripts/` 下几个脚本的路径和 `config/skill-allowlist.txt`，这些都不搬 |
| 仓库 `skills/` | 4 个 skill 用到被搬的模块：`lecture-voice`（`voice.discord_voice_sidecar`、`voice.tts_config`、`utils.stt`）、`hk-bus`（`utils.gcp_env`）、`smoke-test` 的 SKILL.md 示例（`utils.gcp_env`）。`evolution` 和 `feishu-user-msg` 只用 `constants`，不动 |
| 各机器 `~/.claude/skills/` 和 `~/.closecrab/openclaw-workspace/*/skills/` | 是 `deploy.sh` **拷贝**过去的副本（见 rules/skills.md），内容同上。**只有下次 deploy 才会更新** |
| `scripts/` | 约 30 个脚本 import `constants` 和 `utils.*`（主要是 `gcp_env`、`host_config`、`session_search`、`firestore_inbox`），外加 `channels.host`、`workers.claude_code`、`ui.confirm`、`voice.*`。都在仓库里，直接改 |
| `deploy.sh` | 末尾 import 自检用了 `core.bot`、`workers.claude_code`、`utils.stt`、三个通道；另有 `python3 -m closecrab.utils.gcp_env vertex_project`。直接改 |
| `scripts/gcp-env.sh` | `python3 -m closecrab.utils.gcp_env`。直接改 |
| `infra/` | `hub-test` 只用 `constants`。不动 |
| `run.sh`、`launcher.sh`、`boot-autostart.sh` | 只用 `python3 -m closecrab`。不受影响 |
| crontab | 只有脚本路径（`boot-autostart.sh`、`firestore-backup-cron.sh`、`sync-stt-phrases.sh`），不受影响 |
| systemd 单元 | 本机与 CloseCrab 相关的几个单元都不 import closecrab（它们跑各自仓库的代码） |
| Firestore 配置 | 12-28 配置快照里出现的 `closecrab.xxx` 全是日志和回复正文，不是配置值；配置里只有通道名（`host` / `feishu` / `web` …）和 worker 名，跟模块路径无关 |
| 其他仓库（语音助手、数字人网关） | 不 import closecrab |
| memory / 文档 | 有不少文字提到旧路径，不影响运行。仓库里的 docs 和 `.claude/rules` 每批跟着改；仓库外的 memory 由 bot 自己慢慢更新 |

复查命令：`python3 scripts/arch-deps.py consumers <目录>...`，列出目录里引用 `closecrab.` 的每一行。

### 5.2 结论

- **仓库内全部改调用方，不留转发**。包括 tests、scripts、skills、deploy.sh、docs、`.claude/rules`、CLAUDE.md。
- **只为已经部署出去的 skill 副本留 4 个转发壳**，放在旧路径：
  - `closecrab/utils/gcp_env.py` → `infra.gcp_env`
  - `closecrab/utils/stt.py` → `speech.stt`
  - `closecrab/voice/tts_config.py` → `speech.tts_config`
  - `closecrab/voice/discord_voice_sidecar.py` → `playback.synth`（副本只用 `_gemini_tts_stream`）

  壳的写法统一如下。用 `sys.modules` 指过去，新旧两个名字拿到的是同一个模块对象，补丁和全局状态都不会分叉；
  不用 `from x import *`，它不带下划线名字，而且会生成第二个模块对象：
  ```python
  """兼容壳：旧路径，只给各机器上还没重新 deploy 的 skill 副本用。新代码用 closecrab.infra.gcp_env。
  删除条件见 docs/architecture.md 5.2。"""
  import sys
  from closecrab.infra import gcp_env as _m
  sys.modules[__name__] = _m
  ```
  这 4 个壳在 `arch-deps.py` 的分层表里不登记。`layers` 会把它们列在「不在分层表里的模块」里（只列出，`--strict` 也不算失败），看得见、也提醒着删。
- **删壳的条件**：每台跑 bot 的机器都重新跑过 `./deploy.sh --cc-only`，并且在那台机器上执行
  `grep -rn "closecrab\.utils\|closecrab\.voice" ~/.claude/skills ~/.closecrab/openclaw-workspace/*/skills` 没有结果。
  删完 `closecrab/utils/`、`closecrab/voice/` 这两个目录就彻底没了。
- `channels/feishu.py`（改名时留的兼容壳）这次不动。

### 5.3 上线注意：拉代码和重启要挨着做

在跑的 bot 进程手里是旧模块。如果先 `git pull`（文件搬了）但没重启，进程里**还没 import 过的模块**在第一次 lazy import 时会找不到文件，
报 ImportError。所以每台机器合并以后要 **`git pull` 紧接着 `scripts/launcher.sh restart all`**（或者让每个 bot `/restart`），
不要先拉代码过夜。重启以后跑一遍 `scripts/closecrab-smoke-test.sh <bot>`。

---

## 六、执行步骤

### 6.1 每批都一样的流程

1. 从上一批的结果切分支。先 `git mv` 保住历史，**移动和改内容分两个 commit**：第一个 commit 只有 rename，第二个改 import。
   这样 `git log --follow` 能接上，review 也好看。
2. 改 import 用脚本，不要手改：按 tsv 生成 `sed` 规则，覆盖 `from closecrab.x.y`、`from ..x.y`、`from .y`（同包）、`import closecrab.x.y`、
   字符串里的 `"closecrab.x.y"`（`sys.modules` 查找、`mock.patch` 目标、`getLogger` **除外**）。改完人工看 diff。
3. 验证（全部通过才提交）：
   ```bash
   python3 scripts/arch-deps.py check-imports tests scripts skills infra   # 每条 import（含 lazy）都指得到
   python3 -c "import closecrab.main"                                      # 顶层 import 链
   ruff check .
   python3 -m pytest -q                      # 全量，串行，单个测试 300 秒超时（CI 同款）
   python3 scripts/arch-deps.py layers       # 看违规有没有按预期减少，不许新增
   python3 scripts/arch-deps.py cycles       # 顶层边必须保持 0 组
   ```
   cc-tw 上别装依赖，按 `docs/ci.md` 在 /tmp 起临时 venv。
4. 改对应文档：本文件第九节打勾；`.claude/rules/*.md`、CLAUDE.md、`docs/*.md` 里的旧路径当批改掉。
   用 `grep -rn "<旧路径>" docs .claude CLAUDE.md README*` 找。
5. 每批一个或几个 commit，**单独可回滚**：回滚就是 `git revert` 这一批的 commit。因为一批之内不混逻辑改动，revert 不会跟别的批冲突。

### 6.2 批次

改动量按「要改的引用行数」估，由第一节的脚本加 grep 统计。相对 import 没统计进去，实际会多一些。

| 批 | 内容 | 要改的引用 | 风险 | 时机 |
|---|---|---|---|---|
| **0** | 测试辅助 `source_of()`，读源码、会受拆文件影响的测试全部改用它；把本文件的分层校验以「只报告」接进 CI（第七节） | 测试约 30 处 | 低 | 今晚 |
| **1** | 建 `infra/`、`speech/`；`utils/` 拆散（整文件搬：`infra/` 12 个、`core/` 2 个、`speech/stt`、`channels/host/` 2 个、`workers/jetski_cert_watch`、`bot/usage_policy_fallback`）；语音引擎 7 个搬进 `speech/`；加 `utils/gcp_env`、`utils/stt`、`voice/tts_config` 三个壳 | 包内约 80、scripts/skills 约 45、测试约 25、文档约 50 | 低 | 今晚 |
| **2** | 断环小拆分（3.3.7）：`playback_intent`、`text_commands`、`line_ids`、表情表下沉、`feishu_reply_card`、`turn_title` 传 client、`info_scorer.get_client` | 约 40 | 低：只挪纯函数和常量 | 今晚 |
| **3** | 建 `app/`、`livekit/`、`playback/`、`bot/`：整文件搬 `app_*` 七个、`bot_profile`、`understand_ack`、`livekit_registry`、`player`、`playstate`、`playback.py` → `output.py`、`tts_pipeline`、`bot_voice_client`、`self_restart`、`playback_commands` 执行那一半、`tool_voice_phrases`。`sys.modules` 里按字符串找模块的地方逐个改 | 包内约 80、测试约 40、文档约 35 | 中：字符串形式的模块名 grep 不全就会在运行时才暴露，靠 `check-imports` 加全量测试兜 | 今晚 |
| **4** | `core/bot.py` → `bot/` 包（3.3.2）；`main.py` → `main.py` ＋ `system_prompt.py` | 测试约 45、其他约 15 | 中：mixin 拆分本身是机械的，注意共享状态都留在 `botcore.__init__` | 今晚 |
| **5** | `channels/host.py` → `channels/host/` 包（3.3.1）；先删三个死方法（单独 commit） | 测试约 40、scripts 约 30 | 中 | 今晚 |
| **6** | `channels/livekit.py` → `channels/app/` 包（3.3.3），`LiveKitChannel` → `AppChannel` | 约 30 | 中 | 今晚 |
| A1～A4 | 四个归档（第四节），各自一个 commit ＋ tag ＋ `docs/ARCHIVED.md` 登记 ＋ 实机 App 回归 | — | **高（热路径）** | 白天 |
| **7** | `livekit_out` 拆分（3.3.4）、改名 | 测试约 30 | 中高：共享状态改 `state.X` | 白天，A4 之后 |
| **8** | `discord_voice_sidecar` 拆分（3.3.5）；加 `voice/discord_voice_sidecar.py` 壳 | 测试约 60（归档后少一半） | 中高 | 白天，A2 之后 |
| **9** | 依赖倒置：R9～R13（`app/wiring.py`、speak_queue 的设备同步钩子、speaker 的播放状态回调、playback RPC 注入）；删分层基线里对应的行 | 设计见 3.5，拆成 9a～9g 七个小批 | 高：真重构，9d、9f 要全量实机回归 | 单独排期 |
| 收尾 | 删兼容壳（5.2 的条件满足以后）；删 `docs/architecture-moves.tsv`；`arch-deps.py` 的 `--planned` 说明去掉例子 | — | 低 | 一周后 |

**实机回归清单**（A1～A4、第 7、8、9 批做完都要跑）：
- App 发文字、语音，bot 回复有声音；
- 播放中点暂停 / 继续 / 重播 / 前进 / 后退；
- 两台设备同时在房间里，都能播、都能同步暂停；
- 历史记录补拉，旧的语音行能播；
- 飞书语音控制卡片的五个按钮；
- `/lkoff` 以后再 `/lkon`；
- `/restart` 之后自重启的播报。

---

## 七、分层检查

`scripts/arch-deps.py` 的 `layers` 子命令按第二节的分层校验。规则写在脚本顶部：`LAYERS`、`SAME_LAYER_OK`、`FORBIDDEN`。
**分层改了，先改这里，再改本文件第二节。**

```bash
python3 scripts/arch-deps.py layers                      # 当前违规 ＋ 不在分层表里的模块
python3 scripts/arch-deps.py layers --planned docs/architecture-moves.tsv   # 预演搬完以后的违规（搬家前用）
python3 scripts/arch-deps.py layers --write-baseline docs/architecture-baseline.txt   # 把当前违规记成基线
python3 scripts/arch-deps.py layers --baseline docs/architecture-baseline.txt --strict   # 只报基线以外的新违规，有就退 1
python3 scripts/arch-deps.py check-imports tests scripts skills   # import 静态核对
```

- `type`（`TYPE_CHECKING` 里的）边不算违规，`top` 和 `lazy` 都算。
- 搬家前 `layers` 会把 `utils/`、`voice/` 下的模块列为「不在分层表里」。这是预期的：它们的依赖暂时不参与校验，用 `--planned` 预演。
- **接 CI 的做法**（第 0 批做）：在 `.github/workflows/ci.yml` 加一个 job 跑 `layers` 和 `check-imports`，先**只报告**
  （`continue-on-error: true`）。第 6 批做完以后生成 `docs/architecture-baseline.txt`，改成 `--baseline … --strict`，
  从那以后新增的反向依赖会让 CI 变红。第 9 批每消掉一条就删掉基线里的一行。改完 CI 要同步改 `docs/ci.md` 那张表。
- **现状（第 8 批后）**：基线里是第 7、8 批显形的 R9～R13，共 15 个模块对，每组带 R 编号注释；第 9 批每消掉一条删一行。`voice/` 下只剩两个兼容壳，列在「不在分层表里的模块」。CI 的 `arch` job 已改成挡合并。

预演（`--planned`）目前剩下的违规，按模块对列出，也就是第 9 批和归档要消掉的：

| 违规 | 对应 | 消失于 |
|---|---|---|
| `livekit.room` → `app.{attention, avatar_link, chat_shadow, history_audio, playback_rpc, playsync, profile, status}`、`playback.playstate` | R9（装配） | 第 9 批 |
| `livekit.speaker` → `playback.output` | R10 | 第 9 批 |
| `playback.speak_queue` → `app.{playsync, reply_audio, reply_text, history_audio}` | R11 | 第 9 批 |
| `playback.replay_buf` → `app.history_audio` | R12 | 第 9 批 |
| `app.playback_rpc` → `bot.voice_client` | R13 | 第 9 批 |
| `playback.speak_queue` → `channels.discord_voice.sidecar` | R14（搬完以后改成按字符串找模块，`arch-deps` 看不见，但仍然存在） | A2 |
| `playback.output`、`bot.voice_client` → `channels.zello` | R14 | A1 |
| `core.stop_commands`、`app.quote` → `bot.playback_commands` | 假阳性：整模块导入在表里只能映射到一个代表模块，实际改成导入 `core.playback_intent` | 第 2 批 |
| `infra.feishu_notify` → `channels.host` | 假阳性：借的是类的静态方法，符号级表管不到方法；实际按 R6 改 | 第 2 批 |

---

## 八、需要 Chris 决定的事

1. **GBrain 索引注入（安全）**。`main.py` 里 `gbrain_index.enabled` 缺省当作 **true**。12-28 的配置快照里有两个 bot 没设这个字段，
   其中一个是对外的网页 bot。本机日志里有它启动时注入 GBrain 索引（2190 字符）的记录，最近一次是 2026-09。
   GBrain 装的是私人记忆的副本，注入对外 bot 的 system prompt 等于把私人记忆放到外部用户能套话的地方。
   - 建议：把 `utils/gbrain_index.py` 连同 main 里那段、`scripts/prompt-audit.py` 第 7 段、`local-stack-seed.py` 那一行一起**归档**。
     归档而不是删，因为 GBrain 服务本身保留着、有恢复说明。打 tag `archive/gbrain-index-20270102`，登记进 `docs/ARCHIVED.md`。
   - 或者最少把缺省改成 false。
   - 这两种都是行为改动，这份设计没有动。
2. **搬家顺序**：推荐今晚第 0～6 批，白天四个归档，然后第 7、8 批。如果今晚一定要把 `voice/` 目录全部清空，
   第 7、8 批也可以今晚照原样拆（Discord 部分整体进 `channels/discord_voice/`），但那两批改的是共享全局，风险高一档。
3. ~~**`uninstall.sh` 找不到在跑的 bot**~~ **已修（2027-01-02）**：模式改成跟 run.sh 一致的 `^python3 -m closecrab --bot `，
   写在 `BOT_PROC_PATTERN` 一处，测试 `tests/test_uninstall_bot_pattern.py`（不执行卸载，只对 run.sh 命令行和一个假进程做只读匹配）。
4. **`build_system_prompt(livekit_enabled=)` 作废参数**删不删：删就是改接口，调用方只有 main 和测试。
5. **第 9 批（依赖倒置）要不要做、什么时候做**：不做的话，分层基线会长期留着约 20 对已知违规。
6. **`voice/web/live2d-*`**：搬到 `assets/live2d/web/`，还是一起归档（Live2D 线上 Demo 在 CC Pages，不靠这两个文件）。
   **A4（2027-01-02）先按归档做了**（tag `archive/avatar-20270102` 里取得回来）；要改成搬家就从 tag 取回放进 `assets/live2d/web/`。
   ~~还剩 `assets/live2d/`（模型资源）、`scripts/download-live2d-models.sh`、`docs/live2d-emotion-system.md` 要不要一起归档待定。~~
   **已定（2027-01-02 Chris 拍板）**：三样一起归档，见第九节 A5。
7. ~~**浏览器 `/voice` 的部署工具要不要跟着归档**（A3 之后，2027-01-02）：`scripts/config-manage.py set-livekit`、
   `scripts/install-livekit.sh`（`frontend` / `agent` 组件）、`scripts/voice-healthcheck.sh`、`docs/voice-deploy-quickstart.md`、
   `infra/livekit/frontend*`。代码那头已经没有读顶层 `livekit` 配置的了，装出来没人用；但 `install-livekit.sh` 的 `sfu` 组件
   和 `infra/livekit/` 的 SFU 模板跟 App 的传输是同一套东西，要拆得分清哪些还要。这次没动。~~
   **已定（2027-01-02 Chris 拍板）**：归档，SFU 和 App 链路要用的一行不动，见第九节 A5。

---

## 九、执行记录

| 批 | 状态 | commit | 备注 |
|---|---|---|---|
| 0 | 完成 | f4b66fd | `tests/_src.py::source_of`，约 30 个读源码的测试改用它；CI 加 `arch` job（只报告） |
| 1 | 完成 | 27b71e9（rename）、1f169f3 | 按表搬 25 个文件 ＋ 3 个壳。**`inbound_debouncer`、`text_chunking` 留在 `utils/`**：`channels/host/` 要到第 5 批 host 变成包以后才存在（`host.py` 和 `host/` 目录不能并存）。`gbrain_index` 按 tsv 进了 `infra/`（归不归档仍待第八节定）。`speech/stt` 按文件加载同目录的 `chirp_phrases.py`，路径一起改了 |
| 2 | 完成 | b871149 | 按 3.3.7 做完：`core/playback_intent`（执行那一半先留在 `core/playback_commands`，第 3 批搬）、`core/text_commands`、`core/line_ids`、表情表下沉 `core/reactions`、`infra/feishu_reply_card`（`HostChannel._build_reply_card` 留别名）、`info_scorer.get_client`。R8 的做法：`turn_title.generate` 加 `get_client=`（真要调模型时才取客户端，快速标题命中不建客户端，跟原来一样），BotCore 传 `info_scorer.get_client`；`conftest` 改成桩掉 `info_scorer.get_client`。含 lazy 的大环从 18 个模块降到 9 个，`reactions ⇄ app_react` 小环消失 |
| 3 | 完成 | 4a87298（rename）、bb5b77f | 按表整文件搬 18 个。文件里原来的模块名（`app_chat_shadow`、`app_audio`…）在 import 处用 `as` 保留，函数体不动。`avatar_link` / `avatar_policy` 没搬（等归档）。按字符串找模块的地方（`sys.modules.get`）指的都是还没搬的 `livekit_out` / `discord_voice_sidecar`，不用改；`test_playback_rpc` 里按源码文本替换的那句 import 跟着改了 |
| 4 | 完成 | b43ada3（rename）、8f50a0d、73a6679 | `core/bot.py` → `bot/botcore.py`（rename commit）再按 3.3.2 拆成 10 个 mixin；方法体用 AST 比对过，只有相对 import 的写法变了。`bot/__init__.py` **没有**导出 `BotCore`：包里还有 `voice_client` 这类很多地方 lazy import 的轻模块，导出 BotCore 会让它们顺带加载全部 worker；仓库内一律 `from closecrab.bot.botcore import BotCore`。`main.py` 的 `build_system_prompt` 整个函数挪到 `system_prompt.py`（`SAME_LAYER_OK` 登记 `main → system_prompt`）；**给非 Claude worker 注入 MEMORY.md 那一段没挪**：它是 `main()` 里的一段内联代码，挪出去就得新建函数、改函数体，不算纯搬家 |
| 5 | 完成 | 0346cfd（删死方法）、ddde113（rename）、564c8e1 | 先删三个死方法（单独 commit），再 rename commit（`host.py` → `host/channel.py`，`utils/inbound_debouncer`、`utils/text_chunking` 也在这批搬进 `host/`），再按 3.3.1 拆。跟表的出入：`build_mentioned_*`、`_has_markdown`、`_should_use_card` 原来是类上的静态方法，**留在 `FeishuIOMixin` 里当静态方法**（不改成模块级函数，调用写法 `self._has_markdown(...)` 不用动）；`_inbox_debounce_key` 里写死的 `HostChannel._should_debounce_inbox` 改成 `InboxMixin._should_debounce_inbox`（同文件）。改名 `_voice_progress_updater` → `_register_voice_card`（3.4）。`channels/feishu.py` 兼容壳的 `__getattr__` 改成按顺序在各子模块里找 |
| 6 | 完成 | 95814b4（rename）、eca773c ＋ 分层基线 / CI 挡合并那个 commit | rename commit 后按 3.3.3 拆成 `channel` ＋ `protocol` / `publish`（模块级）＋ `voice_in` / `files_in` / `rpcs` / `diag`（mixin，`voice_in`、`diag` 也放各自的模块级常量和函数）；`LiveKitChannel` → `AppChannel`。mixin 体内只改了两个名字的写法：被多个文件用、又被测试打补丁的 `_publish_line`、`_app_sender_ok` 写成 `publish.X(...)`（一个补丁点）；其余方法体 AST 比对不变。测试按「补丁打在用这个名字的模块上」改：`voice_in` 用的 `_VOICE_ATTS_WAIT` / `_archive_app_voice` / `archive_voice_corpus` 等补在 `voice_in`。logger 仍是 `closecrab.channels.livekit`；Firestore 配置键 `channels.livekit` 不动 |
| A1 Zello | 完成 | 本行所在提交（`archive(zello): ...`） | 删 `voice/zello_voice_sidecar.py`（1532 行）＋ 按 4.1 摘调用点。跟 4.1 的出入：`say` / `say_route` 的 `zello_fallback` 直接删参数（调用方全是传 False 或用默认）；`inject_synthetic_text` 默认 `""` 时合成 id 用 `injected-` 前缀（不留空前缀）；`tools/cc_api_live.py` 的 HLS 路由是另一个服务的，没动。sidecar 「TTS 出口」日志去掉 `zello=`。归档前核查：Firestore 全部 bot `channels.zello.enabled` 为 false / 没设、`hls_enabled` 无 true；本机 6 个 bot 近 7 天日志只有启动时「Zello sidecar 未配置」。长期分支 `archive/zello` ＋ tag `archive/zello-20270102` → `a64b940`（本地，待推） |
| A2 Discord 语音 | 完成 | 本行所在提交（`archive(discord-voice): ...`） | sidecar **没拆**（第 8 批未做），就地删 Discord 部分约 3490 行（6026 → 2611），文件名和 logger 名照旧，模块 docstring 改成讲语音线程；共用部分只摘了 6 处 `_get_persistent_source()` 唤醒和两处入队闸门里的 `is_voice_connected()`（闸门只剩 `livekit_out.is_connected()`）。按 4.1 摘 playback 的 discord sink / `ensure_discord_playing`、`BotVoiceClient` 的 `maybe_start` / `enable`·`disable("discord")` / `live_listeners` 的 `"discord"`、`heard_live(discord_connected)`、host 的 `/discordon` `/discordoff`、`livekit_io` 的 Discord 回显。跟 4.1 的出入：`on_bot_speech` 里的 `set_broadcast_reply` 管的是浏览器 `/voice`（`_voice_io`）那条，不是 Discord，留给 A3；`set_feishu_bridge` 共用部分发飞书语音进度卡要用，留着；Discord 文字通道的 `/say` `/leave` 要 PyNaCl，一起归档；`voice-corpus-push.py` 还推飞书 / App 语料，留着。依赖：base.in / base.lock 去掉 PyNaCl、davey、dave.py（临时 venv ＋ `lock-deps.sh`；voice.lock / test.lock 重生成时只有日期和一处与本次无关的 pygments 漂移，没提交）。测试删 10 个 Discord 专用文件，其余按出口收缩改。归档前核查：Firestore 全部 bot `voice_sidecar` 为 false / 没设；本机近 7 天日志无 Discord 语音活动。长期分支 `archive/discord-voice` ＋ tag `archive/discord-voice-20270102` → `a64b940`（本地，待推） |
| A3 网页通话 | 完成 | 本行所在提交（`archive(web-voice-call): ...`） | 删 `voice/livekit_io.py`（1452 行）、`voice/instant_ack.py`、`voice/web/index.html`；host 去掉 `livekit_config` / `_voice_io` 和起停两段，`on_bot_speech` 去掉 broadcast page，sidecar 去掉 `set_broadcast_reply`（它管的是这条路，不是 Discord）。跟 4.1 的出入：`strip_voice_summary_and_file` 挪到 `ui/tags.py` 而不是 `core/speech.py`（要调 `strip_ui_tags`，core → ui 是分层违规）；`/voice` 命令留一个只回提示的壳（删掉会落进「语音模式」开关）；部署脚本（`set-livekit`、`install-livekit.sh`、`voice-healthcheck.sh`）和 `infra/livekit/` 没动，记第八节。归档前核查：Firestore 没有一个 bot 开顶层 `livekit.enabled`；本机近 7 天日志无 `livekit_io`。tag `archive/web-voice-call-20270102` → `a64b940`（本地，待推） |
| A4 数字人 | 完成 | 本行所在提交（`archive(avatar): ...`） | 删 `voice/avatar_link.py`（662 行）、`voice/avatar_policy.py`、4 个 `test_avatar_*`；`livekit_out` 去掉 `_sink` / `_set_sink` 和 5 处调用、`attach` / `reset`（`_pump` 恒发本地音轨，跟原来 `_sink is None` 逐行等价）；`test_livekit_out_gate` 删数字人用例；`run.sh` 去掉 source `~/.closecrab-liveavatar`。按第八节第 6 条，`voice/web/live2d-*` 两个前端文件这次跟着归档（没有调用方，`closecrab/voice/web/` 目录随之没了）；`assets/live2d/`、下载脚本、设计文档没动。`playstate.choose_mode(avatar=)` 参数留着（共用接口，不动）。归档前核查：本机近 7 天日志无 `avatar_link`；数字人网关 12-09 起没在跑。tag `archive/avatar-20270102` → `a64b940`（本地，待推） |
| A5 浏览器语音部署工具 ＋ Live2D | 完成 | 本行所在提交（`archive(web-voice-tools): ...`） | 按第八节第 6、7 条（Chris 2027-01-02 拍板）。删 `assets/live2d/`（25 个文件）、`scripts/download-live2d-models.sh`、`docs/live2d-emotion-system.md`、`scripts/voice-healthcheck.sh`、`infra/livekit/frontend-env.local.tmpl`、`livekit-frontend.service.tmpl`；`config-manage.py` 删 `set-livekit` 和 `set livekit` 防呆；`install-livekit.sh` 删 `frontend` / `agent` 组件、房间白名单和只给前端用的 5 个旗标（1093 → 699 行），`deploy.sh` 删两个只转发给前端的旗标；`voice-deploy-quickstart.md` 改写成只讲 SFU ＋ 反代。跟第八节的出入：App 签票的 native 共享密钥原来只由 frontend 组件确保，改挂到 `sfu` 组件（规则不变）；`infra/livekit/frontend/` 没删（签票服务照抄的原型，`test_app_chat` 对拍），`infra/livekit/agent/` 和它的 unit 模板没删（App「语音常开」的 Gemini Live 助手，只摘了安装组件）；Caddy 两个模板整份留（gclb-iap 挂 App 的 `/native/*`，direct 回源前端和 SFU 分不开）。SFU、签票、TURN、`infra/lk-hk/` 一行没动。tag `archive/live2d-web-voice-tools-20270102` → `a64b940`（本地，待推） |
| 7 | 完成 | 378e74e（rename）＋ 0a31b6e（`arch batch 7: split livekit_out ...`） | 按 3.3.4 拆成 `livekit/{state,identity,room,speaker}` ＋ `app/{status,reply_text,reply_audio,playsync,playback_rpc}`，按 3.4 改名 `enable` / `disable`、`_playback_engine`、`is_app_identity` / `app_identities`、`publish_agent_state` / `publish_status_line`。134 个顶层符号 AST 比对：除 import、`global` 和 `state.X` / `模块.X` 的写法外逐字不变（唯一的正文差异是 `app_identities` 的 docstring 里旧名 `_app_sender_ok` 改成新名）。出入见 3.3.4 末尾「第 7 批实际做法」：旧路径不留壳；少数被测试打补丁的名字写成 `模块.X`；`_log` 归 `reply_text`。分层：这批把 R9 / R10 / R13 搬进分层表，`layers` 显出 12 条（10 个模块对），全是第七节预演表里的，登记进 `architecture-baseline.txt`（带 R 编号注释），`--baseline --strict` 0 条新违规。循环：top 边 0 组；top+lazy 仍是 2 组，大组里 `voice.livekit_out` 换成了它拆出来的 `livekit.room`、`livekit.speaker`、`app.playsync`、`app.playback_rpc`、`app.reply_text`（7 → 11 个模块），没有新的组。**；2027-01-02 在 tiemu 上实机回归通过（Chris 16:20），快进合入 main 4efca79 |
| 8 | 完成 | 2be71f8（rename）＋ 4367f87（`arch batch 8: split discord_voice_sidecar ...`） | 按 A2 之后的实际文件调整 3.3.5（见该节末尾「第 8 批按 A2 之后的实际文件做」）：拆成 `playback/{replay_buf,batching,synth,speak_queue}` ＋ `speech/cloud_tts`，旧路径留壳指向 `playback.synth`（第五节）。按 3.4 改名 `_voice_loop` / `_voice_thread`、`set_host_bridge`。126 个顶层符号 AST 比对（含 `global` 声明逐个核对）：除 import 和 8 个写成 `模块.X` 的名字外逐字不变，函数体里的 import 一行没动。分层：R11 / R12 显形，`layers` 从 12 条到 24 条（新增 5 个模块对，全在第七节预演表里），登记进基线，`--baseline --strict` 0 条新违规。循环：top 边 0 组；top+lazy 仍是 2 组，大组里 `voice.discord_voice_sidecar` 换成 `playback.replay_buf`、`playback.speak_queue`、`playback.synth`（11 → 13 个模块），`batching`、`cloud_tts` 不在环里。**；2027-01-02 在 tiemu 上实机回归通过（Chris 16:20），快进合入 main 4efca79 |
| 9 | 进行中 | | 设计见 3.5（Chris 2027-01-02 16:48 拍板，结果记在 3.5.9）。9a～9c 在分支 `day/batch9abc`（rebase 在 main `a9da93f` 上），**未合 main，等 tiemu 实机回归**；9d～9g 未动 |
| 9a C2 | 完成 | 本行所在提交（`arch batch 9a: ...`） | 新建 `core/attach_markers.py`，`app/files.py` 改成从它导入（`app_files.scrub_markers` 等旧写法照旧能用，`channels/app`、`scripts/app-chat-scrub-paths.py` 没改）；`chat_shadow.record` 里那行 lazy import 改成顶层导入 core。10 个名字 AST 比对逐字不变（含 docstring），`files.py` 其余 66 个、`chat_shadow.py` 47 个顶层符号除 import 外逐字不变。**跟设计的出入**：除了设计列的 5 个名字，`sanitize_name` 还要用 `_BAD_NAME_CHARS` 和 `_RESERVED`，`_RESERVED` 又由附件目录的三个保留文件名 `_META` / `_THUMB` / `_MODEL` 组成，这 4 个一起挪下来（只有一份定义，`files.py` 从 core 导入）。测试：新增 `test_attach_markers.py`（6 条：抹路径三条、`sanitize_name`、`app_files` 上的旧名字 `is` core 里的对象、子进程里 import core 不带进 `closecrab.app.*`），`test_app_files` 里 `sanitize_name` 和 `scrub_markers` 两条挪过去。pytest 1809 过（基线 1805 ＋ 新 6 − 挪走 2）；ruff 过；`check-imports` 0；`layers --baseline --strict` 0 条新违规。`layers` 24 条不变；`cycles` top 0 组，top+lazy 2 → **1 组**（13 个模块，`chat_shadow ⇄ files` 那组没了）。基线文件没有要删的行（C2 是同层环，不在基线里） |
| 9b R12 ＋ #13 | 完成 | 本行所在提交（`arch batch 9b: ...`） | 新建 `playback/unsynth.py`，「没合成」记录整份挪过去：`UNSYNTH_DIR` / `UNSYNTH_KEEP_DAYS` / `UNSYNTH_KEEP_MAX`、`_unsynth_path`、`note_unsynthesized`、`unsynthesized`、`clear_unsynthesized`、`_prune_unsynth`，9 个名字（含 logger）AST 比对逐字不变；**磁盘目录 `~/.closecrab/reply-unsynth` 和 logger 名 `closecrab.voice.app_audio` 不变**。`history_audio` 从它导入，`note_unsynthesized` / `unsynthesized` / `clear_unsynthesized` 三个名字照旧能从 `history_audio` 上取到（同一个对象），其余 44 个顶层符号除 import 外逐字不变。`speak_queue._note_unsynthesized`、`replay_buf._write_buf_file` 里的 lazy `from ..app import history_audio as app_audio` 删掉，改成顶层 `from . import unsynth`，调用从 `app_audio.X` 换成 `unsynth.X`（把旧源码里的 `app_audio.` 换成 `unsynth.` 后 AST 相同，别的一字没动）。**跟设计的出入**：① `_unsynth_path` 要用 `history_audio.valid_ref`（`REF_RE`），不能回头 import app，`unsynth.py` 里自带一份 `_FID_RE` ＋ `valid_ref`（跟 `replay_buf._FID_RE`、`history_audio.REF_RE` 同一条正则，仓库里这条本来就有四份）；不跟 `replay_buf._FID_RE` 共用，因为 `replay_buf → unsynth` 已经是一条边，反过来就成环。② 兼容按第五节「仓库内全部改调用方」：`UNSYNTH_*` 三个常量**不在** `history_audio` 上留别名 —— 留了也是一份拷贝，对它打补丁会静默落空；三处测试补丁改打在 `playback.unsynth` 上，漏改的补丁会直接 AttributeError。测试：新增 `test_unsynth.py`（6 条：目录和 logger 没变、`history_audio` 上的旧名字 `is` 新对象、读写清和过期、非法 fid 不落盘、裁剪留最新的、子进程里说话队列记一笔 ＋ 重播缓存写盘清掉且 `sys.modules` 没有 `closecrab.app.*`）。pytest 1815 过；ruff 过；`check-imports` 0；`--baseline --strict` 0 条新违规。`layers` 24 → **22** 条；`cycles` top 0 组，top+lazy 仍 1 组，13 → **11** 个模块（`playback.replay_buf`、`playback.synth` 出环）。基线删 2 行：`speak_queue -> app.history_audio`、`replay_buf -> app.history_audio`（连同 R12 的注释） |
| 9c R10 | 完成 | 本行所在提交（`arch batch 9c: ...`） | `livekit/speaker.py` 加 `_playing_probe` 槽和 `set_playing_probe()`；`_still_playing()` 改成只调探针（没挂 → 不在播，抛异常 → 记 debug 按不在播，跟原来的 except 同一行日志），函数名保留（`test_livekit_speaker_gate` 对它打补丁）。`playback/output.py` 新增公开函数 `player_sounding()`，函数体就是原来 `_still_playing` 里那两行判断（连同 12-15 那段注释搬过来），`get_player()` 建好播放器单例以后经已有的 `_lk_speaker()` 挂 `set_playing_probe(player_sounding)`（只在新建那一次挂，import 失败就不挂）。其余顶层符号（speaker 12 个、output 35 个）除 import 外逐字不变。**行为上唯一的差别**照 3.5.4：`_still_playing()` 不再顺手建出播放器；生产上音频只能经播放器的 sink 写进 speaker，所以 speaker 里有数据时探针已经挂上，答案跟原来一样。**跟设计的出入**：`test_livekit_speaker_gate` 的收尾没有直接删，改成「先摘探针、测完放回」—— 同进程前面的测试建过播放器就会留下真探针，而 `player_sounding` 照原样调 `get_player()`，不摘的话还是可能把单例建出来。测试：新增 `test_speaker_playing_probe.py`（5 条：没挂、真 / 假、抛异常按假、`get_player()` 用假播放器验证挂上的就是 `player_sounding` 且在播 / 暂停 / 没段三种答案对、子进程里 import speaker 并调 `_still_playing()` 不带进 `closecrab.playback.*`）；`test_voice_playback_state::test_live_gate_ignores_local_state` 改测 `output.player_sounding()`。pytest 1820 过；ruff 过；`check-imports` 0；`--baseline --strict` 0 条新违规。`layers` 22 → **21** 条；`cycles` top 0 组，top+lazy 仍 1 组，11 → **10** 个模块（`livekit.speaker` 出环）。基线删 1 行：`livekit.speaker -> playback.output`（连同 R10 的注释） |
| 9d R9 | 完成，等实机回归 | 本行所在提交（`arch batch 9d: ...`，分支 `day/batch9d`） | `livekit/room.py` 加 `RoomPlugin`（starting / started / attach / connected 四阶段，基类空实现）、`add_plugin`（幂等）/ `remove_plugin` / `_run_plugins`（按挂的先后跑，每个插件每个阶段各包一层 try，出错记 exception 不影响别的）。`start()`：没插件记 WARNING「房间连接上没有插件：App 的 RPC 都不会注册」→ starting → 起线程 → started（返回的字段合并成 `extra`，仍是同一次 `livekit_registry.register`）；`_session()`：发布音轨 → 插件 attach → `_room_handlers` → 置 `_connected` → 插件 connected → `_gate(False)`。删掉对 `app.*`、`playback.playstate`、`core.turn_steps` 的全部引用和 `start()` 开头的 `import playsync`，room 也不再 import `is_app_identity`。新建 `app/wiring.py`：`AppRoomPlugin` 四个阶段逐行搬自原 `start()` / `_session()`，`install()` 挂插件并显式设 `STATE.listener = playsync.publish_play_state`；`playsync.py` 删掉 import 时那行副作用。`main.py` 在 `AppChannel(...)` 之前 `app_wiring.install()`（try / warning）；`scripts/app-livekit-e2e.py` 在建通道和 `lk_room.start` 之前同样补一行。web 通道、本机一键版（`local-stack.sh` → `run.sh` → `closecrab.main`）都走 main.py 同一段，没有别的建房间连接的入口。AST 比对：room 其余 25 个顶层符号、playsync 其余 31 个顶层符号逐字不变；搬走的四段语句按 3.5.3 细则 1 只把裸名字换成 `模块.函数`（`playback_rpc._register_playback_rpc`、`playsync._register_reply_rpc` / `publish_play_state`、`lk_identity.is_app_identity`、`status._spawn_publish_status`、`turn_steps.register_turn_steps_rpc`，turn_steps 的函数内 import 改成 wiring 顶层 import）和 `cfg["room"]` → `room_name`，其余逐字相同（含注释）。测试：新增 `test_room_plugins.py`（9 条：start 阶段顺序和字段合并、插件出错隔离、没插件 WARNING、有插件不报、幂等 / 摘除、假 SDK 真跑 `_session` 钉阶段和 `_connected` 的先后、两处源码顺序、子进程 import room 不带进 app / bot / playback）和 `test_app_wiring.py`（11 条：attach 注册的 17 个 RPC 名和顺序写死并逐个对拍契约 `rpcs`、进房事件只对 App 重发、connected 补发、starting / started、install 幂等 ＋ 监听、同线程 `cc.reply.turn` 先于 `cc.playback.state`、import playsync 不再挂监听、main.py 里 install 在 `AppChannel(` 和 `init_client(` 之前、所有建 `AppChannel(` 的文件都先 install）；改 6 处读源码 / 依赖副作用的旧断言（`test_app_attention`、`test_app_audio`、`test_app_chat`、`test_app_status`、`test_bot_profile`、`test_voice_playback_state`）。pytest 1840 过（1820 ＋ 新增 20；rebase 到 main `8630bbc` 后 1845，多的 5 条是 main 新加的 `test_open_ask_store`）；ruff 过；`check-imports` 0；`--baseline --strict` 0 条新违规。`layers` 21 → **11** 条（4 对）；`cycles` top 0 组，top+lazy 1 组（10 个模块）→ **0 组**，跟 3.5.6 预期一致。基线删 R9 的 8 行连同注释。**跟设计的出入**：① `install()` 这批不带参数，`playback_control=` 留给 9e；② 多记一行 INFO「App 装配完成：房间插件已挂、播放状态监听已设」，实机好认；③ 设计里 `test_voice_playback_state` 说「先 `wiring.install()`（fixture）」，落地是在那条用例里就地装并用 monkeypatch 还原；④ `RoomPlugin` 的 docstring、room 里的注释只写「装配层」不写模块名，给 9g 的字符串守卫留余地；⑤ 各 `app/*.register*` docstring 里「`livekit.room._session` 每次连上调一次」这类说法没改，按 3.5.6 留给 9g。|
