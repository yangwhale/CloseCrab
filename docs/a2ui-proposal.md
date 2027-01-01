# A2UI 接入 CloseCrab —— 方案

> 状态：**方案，未动代码**（2026-12-29）。六个场景都写进来了，之后一个一个做，
> 做每一个之前再定先做哪个。
> 涉及两个仓库：服务端 `CloseCrab`（本仓库），客户端 `agent-starter-swift`（CloseCrab App，iOS / iPadOS / macOS）。
> 跨端接口一律照 [`livekit-cross-end-contract.md`](livekit-cross-end-contract.md) 的风格，落地时登记进那张表。

---

> **12-29 11:17 已定（覆盖本文与之冲突的地方）**
> 1. **不考虑老版 App**：App 只有我们自己用，要升就一起升，不做老 App 兼容。文字版只留给飞书等非 App 端。
> 2. **只用官方的，不自己造轮子**：A2UI 官方 Swift 渲染器和官方组件清单里有什么就用什么；官方没有的（表格、可折叠小节、倒计时等），保持现在的样子，不写自定义组件，也不自写渲染器。
> 3. **先在 Mac 上做和测**：macOS App 先跑通，iPhone / iPad 等 Mac 上都搞定了再移植。
> 4. **第一批**：升级版选项卡（②）＋ 操作确认卡（③），都只用官方 Basic 组件。
> 5. **（12-29 11:36）卡片是聊天影子里的一行**（`cck-`，带 `ui` 字段），跟普通消息同一套 `seq` / `oseq` 排序、`cc.history` 带回；**不设 `cc.ui.sync`**，也没有 `cck-` 文字版行。
>
> 服务端第一批已按上面几条落地，实际接口以 [`livekit-cross-end-contract.md`](livekit-cross-end-contract.md) §5g 和 [`a2ui-app-handoff.md`](a2ui-app-handoff.md) 为准（正文 §4.3–§4.5 里的 `cc.ui.sync`、`cck-` 文字行、`cc.ui.caps`、`ConfirmPanel` 等自定义组件都不做了）。
> 5. **引入方式（11:23）**：受管控 Mac 上的 [REDACTED] 会拦 SwiftPM 为每个包编出来的 `*-manifest` 可执行文件，所以官方 Swift 渲染器和它的依赖**原样 vendor 进 App 工程**（独立目录、保留 LICENSE、写明版本与同步步骤），不走 SwiftPM 解析。默认不改官方代码；真要改，在源码层改并记录。

## 0. 一页纸

**为什么做。** bot 现在给 App 的东西只有三样：一段文字（`lk.transcription`）、一段语音、
最多四颗按钮（`<ask-user>`）。凡是结构化的信息 —— 七个后台助手各做到第几轮、
两套方案的十项对比、五个定时任务 —— 要么念一大段，要么在气泡里排一张 Markdown 表。
念的人累，听的人记不住。A2UI 让 bot 发一张**原生卡片**：表格、勾选框、滑杆、倒计时、按钮，
用户点了什么结构化地回到 bot。**屏幕补语音，不是替代语音。**

**不做什么。**

- 不替代语音结论。结论照样念出来，卡片只放细节（「三个里第二个最快，细节在屏幕上」）。
- 不让模型发任意界面。App 只认我们自己清单（catalog）里的组件，不执行任何代码、不加载网页。
- 不改飞书 / Discord / 钉钉的现有体验。那几个通道拿到的是卡片的文字版（第一期）。
- 不动锁屏实时活动和手表。它们继续吃 `cc.bot.state` 的 `wait` / `opts`。
- 不在 App 里做「通用表单引擎」。每一种卡都有明确的场景和数据来源。

**A2UI 现在什么样（2026-12-29 核实）。** 协议 **v1.0 是当前版本**；官方仓库里有
**SwiftUI 渲染器**（`A2UISwiftUI` ＋ `BasicCatalogSwiftUI`，Apache-2.0，iOS 17+ / macOS 14+），
最新 `v0.14.0+swift`（2026-12-21），首版 `v0.10.0+swift` 是 2026-11-09 —— **只有七周大、
每个版本都有 BREAKING CHANGE**。它只实现了 Basic 清单（18 个组件），**没有表格组件**。
所以：用官方 SDK，钉死版本，表格 / 倒计时 / 可折叠小节这几个自己写成自定义组件挂进去。详见 §3。

**推荐的第一步。** 先搭底座（`cc.ui` 下发 ＋ `cc.ui.action` 回传 ＋ CloseCrab 清单 ＋ 模板库），
同时做 **② 升级版选项卡** 和 **③ 操作确认卡**。理由见 §6：两者都只用 Basic 组件、
都走模板（不碰 Express）、一个验证「点了回到模型」、一个验证「点了由服务端校验后放行」，
后面四个场景要的底座和安全机制这两个做完就都有了。

---

## 1. 名词

| 词 | 意思 |
|---|---|
| surface | A2UI 的一张「画布」，有 `surfaceId`。本方案里一张卡 ＝ 一个 surface |
| catalog（清单） | 允许用的组件和函数的 JSON Schema。渲染器只画清单里有的东西 |
| data model | surface 上绑定的数据。组件用 `{"@path": "/x"}` 读它，输入组件双向绑定 |
| action | 用户在卡上点了按钮，渲染器发回给 agent 的消息（`name` ＋ `context`） |
| Express | A2UI 的一种「推理格式」：模型写一行一个组件的紧凑语法，SDK 编译成标准 A2UI JSON |
| 模板 | 本方案自己的叫法：Python 代码按固定样子拼 A2UI JSON，不经过模型 |

---

## 2. 现状（从两个仓库里读出来的）

### 2.1 bot → App 的消息路径

bot 进程里有一条 LiveKit 房间连接，参与者 identity 是 `<bot名>-speaker`。
往 App 推东西分四类（全表见 [`livekit-cross-end-contract.md`](livekit-cross-end-contract.md)）：

| 推什么 | 走哪条 | 服务端函数 | App 端 |
|---|---|---|---|
| 回复文字 | 文本流 `lk.transcription`，段 id 前缀决定画法（`ccr-` 回复、`ccn-` 提示、`ccf-` 文件…） | `closecrab/voice/livekit_out.py` `publish_reply_text`；别的通道同步过来的行走 `closecrab/channels/livekit.py` `_publish_line` | `CCChatFeed`（`registerTextStreamHandler(for: "lk.transcription")`），气泡正文 `CCChatType` 里 `AttributedString(markdown:)` |
| 回复语音 | 音轨直播 ＋ 字节流 `cc.reply-audio`（整段 ALAC） | `publish_reply_audio` / `publish_reply_turn` | `CCReplyAudioStore`、`CCReplyQueue` |
| bot 状态 | 参与者属性 `cc.bot.state`（含 `wait` / `opts` / `optl`）、`cc.status` | `livekit_out.publish_state` / `publish_status`，内容来自 `closecrab/core/agent_state.py` `AgentState.snapshot()` | `CCBotStatus`（`ingest`）→ 各视图 |
| 图片 / 文件 | 数据消息 `cc.line.atts` ＋ 字节流 `cc.file`（缩略图主动推、原件按 RPC `cc.file.get` 拉） | `closecrab/voice/app_files.py`、`LiveKitChannel.send_files` | `CCFileStore`、`CCFileViewer` |

App → bot：文字走文本流 `lk.chat`（`closecrab/channels/livekit.py` 收、只认 token 服务签的 App identity），
带附件的消息走 RPC `cc.post`，其余动作全是 RPC（`cc.playback.*`、`cc.turn.stop`、`cc.react` …）。
所有在 App 上出现过的行进 Firestore 聊天影子 `bots/{name}/app_chat/{room}/lines`，断线用 `cc.history` 补拉。

几条约束后面会用到：

- **RPC 回包上限 15 KiB**，现有接口一律按 14 KB 截、分页（`cc.history`、`cc.turn.step.detail`）。
- 文本流没有这个上限，有 topic、可带 attributes。
- 契约文档的判据：**要回执的动作用 RPC，状态用属性，丢了不要紧的事件用数据消息。**

### 2.2 选项卡（`<ask-user>`）的数据流

1. **提示词**：`closecrab/main.py` `build_system_prompt()` 里那段「`<ask-user/>` 举手标记」：
   回复最末尾写 `<ask-user>摘要|按钮字::完整答案|…</ask-user>`，2–4 个，第一个必须是推荐的
   （因为用户可能用摆头直接选第一个）。
2. **解析**：`closecrab/utils/ask_user.py` `parse_ask_user()` —— 全仓库只有这一份正则。
   上限：摘要 40 字、最多 4 个、完整答案 80 字、按钮字 10 字。
3. **统一出口剥离**：`closecrab/core/bot.py` 主路径在 `_handle_message_locked` 收尾处调 `parse_ask_user`，
   `finally` 里置 `agent_state.waiting_for / wait_options / wait_labels`；后台回复走 `_send_bg_result`。
   语音那边 `closecrab/voice/livekit_io.py` 再兜底剥一次，TTS 不会念出标签。
4. **下发**：`AgentState.snapshot()` 的 `wait` / `opts` / `optl` → 参与者属性 `cc.bot.state`。
   飞书另由 `BotCore.pop_pending_ask()` 取出，`closecrab/channels/feishu.py` `_send_ask_options_card` 补一张按钮卡。
5. **App 渲染**：`CCBotStatus` 收快照 → `CCQuickReply.choices(options:labels:)` →
   `CCQuickReplyBar`（浮在「按住说话」条上方，2–4 颗胶囊）；锁屏实时活动（`CCLiveActivityWidget`）、
   `CCAskNotifier` 复用同一份判定。
6. **回答**：点按钮 → `CCQuickReplySender.send` → 普通 `lk.chat` 文字，**原样发完整答案**。
   服务端看到的就是一句用户输入，**不知道它来自按钮**，也不校验它是不是选项之一。
7. **头部手势**（`feat/head-gesture-proto` 分支，12-27 起三档语音模式，`CCAudioRecoveryRules.swift` `CCVoiceMode`）：
   只有「头部控制」档响应。`HeadGestureDetector.swift` 里 `HeadGestureAnswerArmer.handleGesture`：
   有选项卡时**摆头 ＝ 选第一个**（`.send(gesture: .wobble, text: opts[0])`），
   点头 ＝ 开始说话（录音中点头 ＝ 结束并发送），摇头 ＝ 跳过当前音频，画圈 ＝ 重播。
   手势回答也走 `lk.chat`，多带 attributes `cc.gesture` / `cc.optl`，服务端念一句「好，<短标签>」。
   > ⚠️ 契约文档里写的还是 12-23 的映射（点头＝左、摆头＝中、摇头＝右），**分支上的代码已经改了**，
   > 分支合进主干时要回来改那张表。本方案以分支代码为准。

**现状的天花板**：只能单选、最多四个、每个 80 字；没有多选、没有「选了再补一句」、
没有数值和时间；回答回来是一句自然语言，服务端分不清「点的」和「打的」。

### 2.3 App 能不能装 A2UI 的 Swift 包

- App 部署目标 iOS 26.0 / macOS 26.0（`VoiceAgent.xcodeproj`），高于 A2UI Swift 要求的 iOS 17 / macOS 14。
- A2UI 的 `Package.swift` 要 `swift-tools-version: 6.1`，依赖 `swift-json-schema`（0.13.x）和 `Yams`。
  App 现有 SwiftPM 依赖是 LiveKit 的 components 和自维护的 client-sdk fork，加两个新依赖要 tommy 那边先编一次确认。

---

## 3. A2UI 能力与限制（都有出处）

### 3.1 协议版本

- 当前版本 **v1.0**，v0.9.1 / v0.9 为 previous，v0.8 deprecated。
  出处：仓库 `specification/versions.json`（官网同样发布在 `a2ui.org/specification/versions.json`）。
- 仓库已从 `google/A2UI` 迁到 **`github.com/a2ui-project/a2ui`**（旧地址重定向；Swift README 里的 SPM 地址用的是新的）。
- v1.0 相对 v0.9 的变化（`specification/v1_0/docs/a2ui_protocol.md`「Changes from previous versions」）：
  双向函数调用、`createSurface` 里可以一次带上组件树和数据（单条消息出一张卡）、去掉 `theme`
  （样式交给宿主框架）、清单 schema 改成对象表、标识符一律 UAX #31。

### 3.2 消息

agent → 渲染器六种：`createSurface`、`updateComponents`、`updateDataModel`、`deleteSurface`、
`callRendererFunction`、`agentFunctionResponse`。渲染器 → agent 四种：`action`、`callAgentFunction`、
`rendererFunctionResponse`、`error`（同上，Introduction 节）。

- **增量更新**：组件是邻接表（扁平数组、按 id 引用孩子），`updateComponents` 只发改了的那几个，
  `updateDataModel` 按 JSON Pointer 路径改数据。巴士倒计时、看板换一行都只发一小包。
- **事件回传**：按钮的 `action.event` 带 `name` 和 `context`，`context` 里的 `@path` 在点的那一刻按
  data model 求值；可选 `userMessage`（渲染器解析成一句人话）。表单类 surface 设 `sendDataModel: true`，
  点按钮时整份数据作为元数据 `a2uiRendererDataModel` 一起带回。出处：`a2ui.org/guides/client-integration`
  「Wire format: outbound action message」与「Synchronize client data models」。
- **本地动作**：`action.functionCall` 调清单里的函数（如 `openUrl`）；声明了 `requiresUserActivation`
  的函数只能由用户手势触发，被动绑定里引用会被渲染器拦下（协议文档「Local actions」）。
- **传输无关**：协议只要求传输层「按序可靠、能分帧、能带元数据」，回传通道可选
  （协议文档「The transport contract」）。官方绑定有 AG-UI、A2A、MCP，**LiveKit 不在其中** ——
  我们自己做一层薄绑定，见 §4.3。

### 3.3 SwiftUI 渲染器 —— 核实结论

| 项 | 结论 | 出处 |
|---|---|---|
| 存在吗 | **存在，官方维护**，在主仓库 `swift/` 下，客户端集成指南的 SwiftUI 标签页就指向它 | 仓库 `swift/README.md`；`a2ui.org/guides/client-integration` |
| 包 | `A2UISwiftCore`（`A2UICore` 运行时 ＋ `A2UIJSON` schema 校验）、`A2UISwiftUI`（`Surface` 视图）、`BasicCatalog`、`BasicCatalogSwiftUI` | 根 `Package.swift` |
| 平台 | iOS / iPadOS 17+，macOS 14+ | `swift/README.md` |
| 协议版本 | v0.9、v0.9.1、v1.0 都支持（首版起） | `swift/CHANGELOG.md` 0.10.0 条 |
| 成熟度 | 首版 `v0.10.0+swift` 2026-11-09；至今五个版本，最新 `v0.14.0+swift` 2026-12-21。**0.12 / 0.13 / 0.14 每一版都有 BREAKING CHANGE**（如 0.14 改了 `Node.id` 规则和 `addCatalog` 行为）。有示例 App（`swift/sample`，iPhone 画廊，可逐条看渐进渲染） | GitHub releases；`swift/CHANGELOG.md` |
| 组件 | Basic 清单 18 个：`Text Image Icon Video AudioPlayer Row Column List Card Tabs Modal Divider Button TextField CheckBox ChoicePicker Slider DateTimeInput`；函数 14 个（校验、格式化、`openUrl`、与或非） | `catalogs/basic/v1/catalog.json`；`swift/swiftui/Sources/BasicCatalog/` |
| 没有的 | **没有 Table**；没有可折叠小节；没有倒计时；**Foundation 清单（26 个组件，含 Badge / Chips / Switch / ProgressIndicator）Swift 没实现** | 同上；`catalogs/foundation/README.md` |
| 自定义组件 | 支持：`ComponentImplementation(api:) { node in … }` 注册进 `Catalog`，传给 `Surface(viewModel:catalogs:)` 或用 `.a2uiCatalog(_:)` 从祖先视图注入 | `swift/swiftui/README.md` §3 |
| 无障碍 | v1.0 的 `@accessibility` 自动映射到 VoiceOver 标签 / 提示 / live region | 同上「Accessibility」 |
| 防护 | 校验组件树（`maxExpandedNodes` 默认 1 万）、正则安全子集、标识符校验，出错走 `outboundListener` 报 `error` | `swift/CHANGELOG.md` 0.14.0 条 |

**结论**：成熟到「可以用、但要当成快速变化的依赖」的程度。做法：

1. **钉死精确版本**（`exact: 0.14.0`，不用 `upToNextMinor`），升级当成一次单独的改动，照 App 里
   LiveKit SDK fork 那套「升级文档 ＋ 版本记录」的办法做。
2. **只用核心 ＋ SwiftUI 适配层 ＋ Basic 里我们清单允许的那部分**；表格、倒计时、可折叠小节写成自定义组件。
3. **备选（官方包装不上或太重时）**：自己写最小渲染器 —— 只解析 v1.0 的 `createSurface`（带内联组件和数据）/
   `updateComponents` / `updateDataModel` / `deleteSurface` 四种消息，只画我们清单里约 15 个组件，
   不做函数调用和表达式。线协议和官方一致，以后随时能换回官方包，服务端不用动。估算见 §6。
4. **再退一步**：底座没好之前，个别场景可以先用现有的 `<send-file>` 发一张图或一个 HTML 文件顶着
   （App 已有 `CCFileViewer` 能开 HTML）——只读、不能回传，只当过渡。

### 3.4 agent 侧：模板、受控生成、Express

- **Express**：模型写一行一个组件（`title=Text($/title)`），SDK 按清单 schema 编译成标准 A2UI JSON；
  块用 `<a2ui>…</a2ui>` 包起来（规范 `specification/proposals/express/a2ui_express.md`）。
  官方说同样的界面 token 少到约三分之一、延迟最多降约 3 倍（Google Developers Blog
  《Fast, reliable A2UI, with swappable inference formats》，2026-10-27）。
  **因为提示词和编译器都从清单生成，模型写不出清单外的组件。**
- **Agent SDK**：Python 包 `a2ui-agent-sdk`（PyPI 当前 0.15.0，Express 自 0.9.0 起）。
  `parse_response` 对整段回复编译 ＋ 校验，遇到未知组件、缺 `root`、悬空的孩子 id 会回滚状态并抛 `A2uiError`，
  方便把错误喂回模型重试（`a2ui.org/guides/agent-integration`「Non-streaming generation and validation retry」）。
  `ComponentPruningTransformer` 可以把清单裁成只剩几个组件；Python SDK 还有 `@macro`：模型只写
  `OrderStatus("ord_42")`，宏去取真实数据填进去（同上，及上面那篇博客）。
  `SkillGenerator` 能从清单生成教模型写 Express 的 skill（博客「Try it」）。
- **受控生成（controlled generation）**：博客里指的是用一个「决策模型」在预先定义好的若干版式里做选择，
  代码按选择拼组件、小模型只填文字；示例是第三方开源项目，**A2UI Agent SDK 里还没有这种推理格式**（博客原话）。
  对我们来说，固定样子的卡连「选版式」都不需要 —— **直接用模板（确定性代码）就是受控生成的极限情形**：
  零模型调用、零格式错误、数据全部来自真实状态。本方案里「模板 / 受控」指的就是这条路。

**取舍**：固定样子的卡（②③①⑥，以及④的课程卡）走模板；样子不固定的（⑤报告和对比表、④每日新知卡的正文部分）走 Express。

---

## 4. 总体架构

```
                    ┌─────────────────────── bot 进程（BotCore） ───────────────────────┐
 模型回复 <ask-form>  │ 统一出口剥标签 ─┐                                                   │
 脚本 ui-card.py ────┼─ 本地 socket ──┼→ UIComposer ─→ 校验(清单/签名) ─→ UISurfaceStore ─┼─ 文本流 cc.ui ──→ App
 （模板 / Express）   │                │   (模板库 + Express 编译)           │ 影子持久化    │
                    │                                                     ↓             │
                    │  UIActionRouter ←── RPC cc.ui.action ←───────────────────────────── App 点按钮/手势
                    │    ├─ 确定性处理器（刷新巴士、勾购物清单、删定时任务…）→ updateDataModel │
                    │    ├─ 确认票据校验（③）→ 放行 / 拒绝                                   │
                    │    └─ 其余 → 转成一条带结构的用户消息 → 模型                            │
                    └──────────────────────────────────────────────────────────────────────┘
```

### 4.1 bot 侧：卡片从哪来

两个入口，一个合成器。

**入口 A：回复里的标签**（只给「回复末尾问用户」这一种用，延续 `<ask-user>` 的习惯）

```
<ask-form>{"q":"这周先做哪几个？","type":"multi","min":1,
  "options":[{"label":"选项卡","full":"先做升级版选项卡"},{"label":"确认卡","full":"先做操作确认卡"},
             {"label":"看板","full":"先做后台助手看板"}]}</ask-form>
```

BotCore 在跟 `<ask-user>` 同一个统一出口剥掉它（新写 `closecrab/utils/ask_form.py`，同样「全仓库只一份解析」），
交给模板 `ask_form` 生成 surface。JSON 比自创语法好解析，模型写 JSON 也稳。

**入口 B：脚本 `scripts/ui-card.py`**（其余一切：看板、确认卡、讲课卡、报告、生活卡）

```bash
ui-card.py push --template cron-list                 # 模板：数据由模板自己去取
ui-card.py push --template bus-eta --data '{"stop":"…","routes":["…"]}'
ui-card.py push --express report.a2ui --title "两套方案对比" --fallback report.md   # Express
ui-card.py update <surfaceId> --data '{"/rows/3/status":"done"}'
ui-card.py close <surfaceId>
```

- 脚本经**本机 Unix socket**（`~/.claude/closecrab/<bot>/ui.sock`，bot 进程持有）把请求交给 BotCore，
  不走 Firestore、不触发 turn。后台子 agent、`cron-tool` 任务、`watch-task` 盯梢都能调。
- **Express 在脚本里当场编译和校验**（`a2ui-agent-sdk` 的 `parse_response`），错了把错误打印给模型，
  模型改了再推 —— 重试环在这一轮里闭合，不用 BotCore 事后猜。
- 这跟 `feishu-notify.py`「只通知、零 turn」是同一个思路，只是传输换成本地 socket。

**合成器 `closecrab/ui/`（新目录）**

| 模块 | 职责 |
|---|---|
| `catalog/closecrab_v1.json` | CloseCrab 清单：Basic 的子集 ＋ 自定义组件（§4.5） |
| `templates/*.py` | 每种固定卡一个函数：`(数据) -> (A2UI 消息, 文字版)`。文字版给老 App、飞书、聊天影子、日志 |
| `express.py` | 包一层 `a2ui-agent-sdk`：用裁剪后的清单编译 Express；**禁止出现确认类组件**（§7） |
| `store.py` | 每个 surface 的当前快照（v1.0 单条 `createSurface` 带组件和数据），落影子；`seq` 单调递增 |
| `actions.py` | `UIActionRouter`：按 `action.name` 分到确定性处理器 / 确认票据 / 模型 |

### 4.2 Express 怎么教给模型（冷启动成本）

Express 的提示词片段（SDK 从清单生成）有几千 token，**不放进 system prompt**。
用 `SkillGenerator` 从 CloseCrab 清单生成一个 skill（按 `skill-creator` 的规矩落地），只有要做报告 / 对比表时才加载。
system prompt 里只加两三行：`<ask-form>` 怎么写、`ui-card.py` 存在、结论照样念。估计 +150 token 左右，
落地后用 `scripts/prompt-audit.py` 实测记账。

### 4.3 LiveKit 上怎么走（照契约文档的风格）

| 名字 | 类型 | 方向 | 形状 / 规则 |
|---|---|---|---|
| `cc.ui` | **文本流**，topic `cc.ui`，`<房间名>-speaker` 发，发给所有 App（同步补发时只发给调用方） | bot → App | 正文 ＝ A2UI v1.0 消息数组（JSON）。attributes：`cc.sid`（surfaceId）、`cc.seq`（这个 surface 的序号，App 丢掉比已有小的）、`cc.place`（`inline` 聊天流里 / `pinned` 置顶区 / `sheet` 弹出层）、`cc.line`（对应聊天行的段 id，`cck-<sid>`）。用文本流而不是数据消息：一张 30 行的表轻松超过 15 KiB |
| `cc.ui.action` | **RPC**，注册在 `<房间名>-speaker` | App → bot | 入参 ＝ A2UI `action` 消息 ＋ 可选 `a2uiRendererDataModel` ＋ `{gesture?}`（手势触发时）＋ `{ticket?}`（确认卡）。回 `{ok, result?: "applied"\|"sent_to_model"\|"rejected", reason?, seq?}`。**按钮是动作，要回执**（契约文档判据），App 拿 `ok=false` 显示「没成功：原因」，不会「按了没反应」 |
| `cc.ui.sync` | RPC | App → bot | `{sids?: [], since_seq?: {}}`；回 `{ok, n}`，然后服务端把这些 surface 的**当前完整快照**经 `cc.ui` 只推给调用方。断线重连、翻历史时用。快照不塞进 RPC 回包（14 KB 上限） |
| `cc.caps` 加 `"a2ui"` | 能力位 | bot → App | 有它 App 才注册 `cc.ui` 处理器、显示卡片 |
| 参与者属性 `cc.ui.caps` | 属性，**App 自己写在自己身上** | App → bot | `{"1.0":{"supportedCatalogIds":[…]}}`，即 A2UI 的 `a2uiRendererCapabilities`。bot 推卡前看房间里有没有 App 支持对应清单，没有就只发文字版 |
| 聊天行 `cck-<sid>` | `lk.transcription` 新前缀 | bot → App | 卡片的**文字版**，紧跟在 `cc.ui` 之后发。新 App 看到 `cck-` 且有这个 sid 的 surface ⇒ 画卡片代替气泡；老 App 直接显示文字。影子 side `bot`、`kind: ui`，另存 `ui_sid` |

**为什么不新造 RPC 来下发卡片**：卡片是一对多的推送（手机和 Mac 都要收），RPC 是一对一请求-回执；
现有的回复文字、附件也都是「推送走流、拉取走 RPC」。

**顺序**：A2UI 要求同一个 surface 的消息按序到达。同一 surface 的多次推送在服务端串行发，
`cc.seq` 兜底，App 发现跳号就 `cc.ui.sync` 那一个 sid。

**影子与历史**：每个 surface 的最新快照存进聊天影子那一行（上限 64 KB，超了只存文字版 ＋ `ui_trunc: true`），
`cc.history` 只回文字版和 `ui_sid`，App 看到 `ui_sid` 再按需 `cc.ui.sync`。

### 4.4 App 侧

| 新东西 | 职责 |
|---|---|
| SwiftPM 依赖 | `a2ui-project/a2ui` 精确 `0.14.0`，产品 `A2UISwiftCore`、`A2UISwiftUI`、`BasicCatalogSwiftUI` |
| `CCUISurfaceStore`（每个房间一个） | 持一个 `MessageProcessor`，注册 `cc.ui` 文本流处理器，按 `cc.seq` 去重 / 补拉；本地缓存最近 50 个 surface；写 `cc.ui.caps` 属性 |
| `CCCatalog` | CloseCrab 清单的 SwiftUI 实现：Basic 子集 ＋ 自定义组件（§4.5），用 `.a2uiCatalog(_:)` 在根视图注入 |
| 聊天流里画卡片 | `CCChatFeed` 遇到 `cck-` 行且 store 里有这个 sid ⇒ `Surface(viewModel:)` 代替气泡（iPhone 和 Mac 列表都要改） |
| 置顶区 | `place=pinned`（后台助手看板、讲课卡）画在聊天页顶部可折叠的一条，Mac 放侧栏 |
| 弹出层 | `place=sheet`（操作确认卡）全屏 sheet ＋ 触感反馈，见 §7 |
| 动作回传 | `onAction` → RPC `cc.ui.action`，按回执显示「已提交 / 没成功」；提交中按钮置灰防连点 |
| 手势 | `HeadGestureAnswerArmer` 增加一种武装目标「卡片」，见 §5.2 |

**两端一起做**：iPhone 和 Mac 同时改、同时装（App 的既定规矩）。锁屏实时活动、手表**不画卡片**，
继续用 `cc.bot.state` 的 `wait` / `opts`。

### 4.5 CloseCrab 清单（`closecrab/v1`）

v1.0 允许一张卡混用多个清单（组件上写 `@catalogId`）。默认清单用 Basic，自定义组件放 CloseCrab 清单。

**从 Basic 里允许的**：`Text Icon Image Row Column List Card Tabs Modal Divider Button TextField CheckBox ChoicePicker Slider DateTimeInput`；
函数允许校验类、格式化类和 `openUrl`（只放行 `https://`，由 App 再查一次）。
**不允许**：`Video`、`AudioPlayer`（声音只走现有播放器，免得两套播放打架）。

**自定义组件**（App 写 SwiftUI 实现，服务端清单里写 schema）：

| 组件 | 用在 | 要点 |
|---|---|---|
| `Table` | ⑤、①、⑥ | 列定义（标题、对齐、类型 text/number/badge）＋ 行数据绑定；**点列头在 App 本地排序**，不回 bot；行可带 action |
| `Section` | ⑤ | 可折叠小节，标题 ＋ 默认展开与否；本地状态 |
| `Countdown` | ⑥巴士 | 绑一个截止时间（epoch 毫秒），App 每秒本地算「3 分 20 秒」，到点显示「已到站」；服务端只在刷新时改截止时间 |
| `Badge` | ①⑥ | 小标签（Private / 已完成 / 第 3 轮），三种语义色 |
| `ConfirmPanel` | ③ | 操作确认专用，**只有模板能产出**、带服务端签发的票据，App 用系统级样式画（§7） |
| `CCImage` | ④ | 图片，`src` 支持 `cc-file://<att id>`（走现有 `cc.file` / `CCFileStore` 拿缩略图）和 `https://` |

### 4.6 语音和卡片怎么并存

- **结论念、细节看**。模板生成的文字版只进聊天影子 / 飞书 / 老 App，**不进 TTS**；
  模型的正式回复照常念，只是不再把表格念出来。system prompt 里那两三行就写这条。
- 卡片和语音不抢焦点：卡片到达不打断正在播的语音，也不自动滚屏抢走用户正在看的位置（只有 `sheet` 会弹）。
- 语音常开 / 头部控制模式下，用户可能没看屏幕：凡是**等用户回答**的卡（②③），bot 的语音里要把问题和推荐项说出来
  （跟现在 `<ask-user>` 一样），手势能选推荐项。

### 4.7 与 `<ask-user>` 的兼容和迁移

- **`<ask-user>` 不动、不废**。简单单选（2–4 个按钮）继续用它：快捷回复条、锁屏、通知、手表、飞书按钮卡、
  头部手势都靠它，全链路已经跑熟。
- **`<ask-form>` 只管 `<ask-user>` 表达不了的**：多选、单选 ＋ 补充输入、滑杆、日期时间、带说明的风险确认。
- `<ask-form>` 同样把 `agent_state.waiting_for` 置成 `q`（锁屏和通知照常提醒「等你回话」）；
  如果表单有一个明确的推荐答案（`"default"`），同时填进 `opts[0]`，让快捷回复条和手势在没打开卡片时也能一键选推荐。
- 一条回复里两个都写 ⇒ 以 `<ask-form>` 为准，`<ask-user>` 只取摘要。
- 没有 A2UI 能力的端（老 App、飞书、Discord、钉钉）收到表单的**文字版**：问题 ＋ 编号选项，
  用户打字回答；飞书第二期再考虑映射成飞书表单卡。

---

## 5. 六个场景

工作量按 AI 开发速度估（写代码 ＋ 单测）；编译、装机、真机试用这类要人参与的耗时另列。
都假设底座（§6 第 0 步）已经做好。

### 5.1 ① 后台助手看板

**用户故事**：后台同时跑着好几个助手（写书的、做调研的、做评审的），我想一眼看到每个负责哪块、
做到第几轮、产出的文档到第几版、是不是 Private，然后直接点「看日报」「续一棒」「停掉」，而不是问一句听一大段。

```
┌ 后台助手 · 5 个在跑 · 2 个今天收官 ─────────────────── [刷新] ┐
│ 写书·第三棒     第二章     第 12 轮   v23   [Private]  ● 在跑  │
│   最新：在写第二章的实验部分           [看日报] [续一棒] [停掉] │
│ 调研助手        竞品对比   第 4 轮    v5    [Private]  ● 在跑  │
│   最新：核对三个来源的数字             [看日报] [续一棒] [停掉] │
│ 评审助手        全书通读   23 轮收官  v25   [Public]   ✓ 完成  │
│                                       [看日报] [续一棒]        │
└───────────────────────────────────────────────────────────────┘
```

- **组件**：`Card` `Column` `Row` `Text` `Badge` `Button`（行多时换成 `Table`，`place=pinned` 置顶）。
- **数据从哪来**：
  - 实时部分（在不在跑、调了几次工具、最新一步）已经有：`AgentState` 的 `tasks[]`（`bg` / `n` / `last`，见 `bot-state-protocol.md`）。
    但它**只有本进程、本轮**，重启就没了。
  - 「负责哪块 / 第几轮 / 版本 / 是否 Private / 日报在哪」需要**跨轮、跨重启的登记表**。
    这正是 [`bg-task-resume-design.md`](bg-task-resume-design.md)（设计稿，未实现）的 `bots/{name}/bg_tasks`：
    身份段（`slug` / `description`）、自动段（`status` / `tool_uses` / `last_step`）、自报段（`phase` / `checkpoint` / `artifacts`）。
    看板要再加三个自报字段：`round`（第几轮）、`version`（产出文档版本）、`visibility`（`private` / `public`），
    以及 `report`（日报路径）。由子 agent 每轮结束时调 `bg-task.py update` 写。
  - 那份设计稿 §7.2 早就留了 App 进度卡的接口草案（`cc.bg.list` / `cc.bg.update`），
    **改成走 A2UI 后不再需要专门的 RPC**：BotCore 在登记表状态迁移或阶段变化时 `ui-card.py update bg-board`。
- **事件回到 bot**：
  - 「看日报」→ 确定性处理器：把 `report` 文件用现有 `<send-file>` 通道推给 App（或打开链接），不经模型。
  - 「续一棒」→ 转成用户消息交给模型：`[卡片] 续一棒：<slug>（第 12 轮，checkpoint：…）`，由模型照它平时的方式派下一棒。
  - 「停掉」→ **先弹③确认卡**（不可撤回：后台 agent 停了上下文就没了），确认后由 BotCore 停任务并在登记表记 `abandoned`。
- **生成方式**：模板 `bg_board`。
- **工作量**：登记表本身（`bg-task-resume-design.md` 的第一阶段：BotCore 自动登记 ＋ `bg-task.py`）约 2–3 小时；
  看板模板 ＋ 三个处理器约 1 小时；App 侧 `Badge` / `Table` 若已在⑤或⑥做好则约 30 分钟，否则加 1 小时。
  人：编译装机 ＋ 跑一天真实后台任务试用。
- **风险**：登记表依赖子 agent 自觉调 `bg-task.py update` —— 设计稿的三层兜底（BotCore 自动段不依赖子 agent）
  保证至少「在不在跑」是准的；「第几轮 / 版本」靠自报，可能落后，卡上显示「更新于 N 分钟前」。

### 5.2 ② 升级版选项卡

**用户故事**：bot 问我「这周先做哪几个」我想勾三个；问「要不要压高度、压到多少」我想拖滑杆；
问「什么时候提醒你」我想直接选时间；选了「先修 A」还想补一句「但别动 B」。

```
┌ 这周先做哪几个？（至少选 1 个）────────────┐    ┌ 压到多高？──────────────────┐
│ [x] 升级版选项卡                          │    │ 0 ────●────────── 100  45%  │
│ [x] 操作确认卡                            │    │ 推荐 40–50%                 │
│ [ ] 后台助手看板                          │    │          [就这样] [不压了]  │
│ 补充（可不填）[ 先别动锁屏那块________ ]  │    └─────────────────────────────┘
│                      [提交]  [都先不做]   │
└───────────────────────────────────────────┘
┌ 要删掉测试用的三台机器 ───────────────────┐
│ ⚠️ 删了数据不能恢复；正在跑的作业会中断      │   ← type=risk：带说明的风险确认（软确认）
│                     [确认删除]  [先不删]    │
└───────────────────────────────────────────┘
```

- **`<ask-form>` 的类型**：`single`（单选 ＋ 可选补充输入 `"note": true`）、`multi`（`min` / `max`）、
  `slider`（`min` `max` `step` `unit` `default`）、`datetime`（`mode`: date / time / both，`default`）、
  `risk`（说明 ＋ 两个按钮）。
- **组件**：`ChoicePicker`（`mutuallyExclusive` / `multipleSelection`）、`TextField`、`Slider`、`DateTimeInput`、`Button`、`Text`；
  全部 Basic，**不需要自定义组件**。surface 设 `sendDataModel: true`。
- **数据从哪来**：模型回复里的 `<ask-form>` JSON。
- **事件回到 bot**：提交 → `cc.ui.action`（`name: "ask.submit"`，带整份 data model）→ 模板把它还原成**一句完整的人话**
  （「先做升级版选项卡和操作确认卡；补充：先别动锁屏那块」）＋ 一行结构化附注，作为用户消息交给模型。
  聊天流里右边气泡显示那句人话；卡片收起成只读「✅ 已选：…」。服务端校验选项在范围内、数值在区间内，不合法回 `ok:false`。
- **头部手势映射**（分支当前的「头部控制」档）：
  - 卡片到达且是最新一张等回答的卡 ⇒ 武装 10 秒（跟现在快捷回复同一套 `HeadGestureAnswerArmer`）。
  - **摆头 ＝ 点卡上的推荐按钮**（`<ask-form>` 的 `default`；`multi` 是「按推荐勾选提交」，`slider` 是「用推荐值提交」）。
    回传时带 `gesture: "wobble"`，服务端照旧念「好，<短标签>」。
  - 点头、摇头、画圈保持原意（开始说话 / 跳过音频 / 重播），**不挪作卡片用**——否则同一个动作在有卡没卡时意思不同，容易误触。
  - 没有 `default` 的卡（开放式、需要输入的）不武装手势。`risk` 类型**不武装**，必须用手点。
- **生成方式**：模板 `ask_form`（入口 A）。
- **工作量**：服务端 `ask_form.py` 解析 ＋ 模板 ＋ 还原成人话 ＋ 校验 ＋ 提示词约 1.5 小时；
  App 侧（底座之上）表单提交态、只读态、手势武装约 1.5 小时。人：编译装机 ＋ 用几天真实对话试。
- **风险**：模型滥用（简单单选也写 `<ask-form>`）——提示词写清「两到四个按钮的单选继续用 `<ask-user>`」，
  BotCore 遇到「single、无 note、≤4 项」的 `<ask-form>` 直接降级成 `<ask-user>` 处理。

### 5.3 ③ 操作确认卡

**用户故事**：bot 要装 App、重启自己、替我对外发东西、删云上资源之前，弹一张卡写清楚做什么、
影响哪台设备、能不能撤回，我点「确认」才做；在语音里说「确认」也行，但卡片不能被网页里的一段文字伪造出来。

```
╔═ 🔒 需要你确认 ── CloseCrab ═══════════════════╗
║ 重启 bot                                       ║
║ 做什么：重启 bot 进程以加载新代码               ║
║ 影响：主机 A 上的这个 bot；后台 2 个助手会被打断 ║
║ 能撤回吗：不能（打断的助手要重新派）             ║
║ 有效期：5 分钟                                 ║
║                       [ 确认 ]    [ 取消 ]      ║
╚════════════════════════════════════════════════╝
```

- **组件**：`ConfirmPanel`（自定义）：字段固定 —— `title` `what` `impact` `reversible` `expires_at`，
  ＋ 服务端签发的 `ticket`。App 用**只有它才有的系统样式**画（锁形图标、固定配色、「CloseCrab」页眉、`sheet` 弹出 ＋ 触感），
  Express 和 `<ask-form>` 都**产不出**这个组件（§7）。
- **数据从哪来**：调用方（模型或脚本）跑 `ui-card.py confirm --kind restart_bot --target <bot名> --what … --impact … --reversible no`。
  `kind` 来自固定白名单：`install_app` `restart_bot` `send_external` `delete_resource`（以后按需加）；
  `impact` 里能自动算的由模板自己算（例如重启前列出在跑的后台任务，复用 `self-restart.py` 已有的「先列在跑的」）。
- **事件回到 bot**：
  - 「确认」→ `cc.ui.action` 带 `ticket` → BotCore 校验：票据存在、未用过、未过期、绑定的 `kind/target` 一致、
    来自房间主人的 App identity → 标记「已确认」，回 `ok`；然后给模型一条系统消息「用户已确认 <ticket>：重启 bot」。
  - 「取消」/ 过期 → 标记作废，告诉模型「用户取消了」。
  - **执行侧二次校验**（硬确认）：真正动手的脚本在动手前查一次票据
    （`ui-card.py ticket-check <ticket> --kind restart_bot`），没确认就拒绝执行。
    第一期先接 `self-restart.py` 和装 App 的流程，其余 `kind` 先只做软确认（模型等确认再动手），逐个补硬校验。
  - 语音说「确认」：只在**卡片正显示着、10 秒内**由 App 端识别为确认意图时，App 代为发 `cc.ui.action`（等同于点按钮）；
    服务端不从普通聊天文字里认「确认」两个字放行硬确认。手势**不能**确认这种卡。
- **生成方式**：模板 `confirm`（只此一个模板能产出 `ConfirmPanel`）。
- **工作量**：服务端票据表（内存 ＋ 落影子，单次、5 分钟过期）、`confirm` 模板、`ticket-check`、接 `self-restart.py` 约 1.5–2 小时；
  App 侧 `ConfirmPanel` ＋ sheet ＋ 触感约 1 小时。人：编译装机 ＋ 实际重启一次、装一次 App 验证。
- **风险**：确认卡太多会让人「看都不看就点」——只给白名单里不可逆或对外的动作用；可撤回的小操作用卡内二次点击（⑥删除定时任务那种）。

### 5.4 ④ 讲课模式

**用户故事**：bot 一节一节给我讲课，屏幕上始终有一张课程卡：现在第几节、这一节的主线是什么、配图缩略图；
我点「下一节」「重听」或「追问」。追问时卡片把这一节作为上下文一起发回去，bot 答完还要把答疑回填进讲义。
另外每天的「新知」讲完给我一张卡，带出处链接，能点开原文。

```
┌ 📖 第 3 节 / 共 9 节 · 注意力怎么省显存 ───────── place=pinned ┐
│ 主线：KV 缓存为什么会爆 → 分组共享 → 再压一维               │
│ [图1 缩略图] [图2 缩略图] [图3 缩略图]                       │
│                [下一节]  [重听]  [追问…]                     │
└──────────────────────────────────────────────────────────────┘
追问 → Modal：[ 为什么分组数取 8 不取 4？_______ ] [发送]

┌ 🌱 今日新知 · 12-29 ──────────────────────────────┐
│ 标题一句话                                        │
│ 三行摘要……                                        │
│ 出处：[论文标题 ↗]  [作者博客 ↗]                   │
│                        [展开讲讲]  [记下来了]      │
└───────────────────────────────────────────────────┘
```

- **组件**：`Card` `Column` `Row` `Text` `CCImage` `Button` `Modal` `TextField`；新知卡加 `openUrl`。
- **数据从哪来**：讲义本身（每节标题、主线、配图）和讲课进度文件（讲到第几节）。
  模板 `lesson` 读这两样；配图先用 `<send-file>` 那条路推缩略图，拿到 att id，`CCImage` 用 `cc-file://<id>` 引用。
  新知卡的数据来自后台调研助手每轮追加的「可讲条目」文件（标题、摘要、出处 URL）。
- **事件回到 bot**：
  - 「下一节」「重听」→ 转成用户消息（`[讲课] 下一节` / `[讲课] 重听第 3 节`）交给模型。
    「重听」若这一节有录音，直接走现有重播（`cc.playback.replay` 对应段），不经模型。
  - 「追问」→ Modal 里输入问题 → `cc.ui.action`（`name: "lesson.ask"`，`context`: 节号、节标题、主线、问题）→
    BotCore 拼成 `[讲课追问] 第 3 节《注意力怎么省显存》主线：… 问题：…` 交给模型；
    同时在讲课进度文件里记一条「待回填」，由模型按「讲一段、攒一两个追问就派后台助手回填」的既有规矩处理。
  - 新知卡「展开讲讲」→ 转成用户消息；「记下来了」→ 确定性处理器在进度文件里标已读。出处链接 App 本地打开。
- **生成方式**：课程卡模板 `lesson`；新知卡模板 `daily_note`（固定骨架），正文摘要由模型写好放进数据，不用 Express。
- **工作量**：两个模板 ＋ 进度文件读写 ＋ 追问拼装约 2 小时；App 侧 `CCImage`（`cc-file://` 解析接 `CCFileStore`）＋ 置顶区约 1.5 小时。
  人：编译装机 ＋ 实际讲一两节课试用（这个场景最依赖真实使用来调样子）。
- **风险**：讲义格式不统一，模板取「本节主线」可能取错 —— 要求讲义每节开头有固定的「主线」一行，取不到就不显示这一栏。
  语音和卡片节号不同步 —— 卡片只在模型确认开讲某一节时由模型调 `ui-card.py update lesson` 更新，不自己猜。

**已落地的形态（12-29，讲课投屏）**：没有做自定义 `CCImage`（「只用官方 Basic 组件」已定），也没有改 `lesson`，
另开了一个模板 **`show`**：一张卡只放一个可视元素（`Image` / `Video` / 表格网格）＋ 标题（图号 · 节名）＋ 图注第一句 ＋「放大看」（`Modal` 里再画一份大的）。
- 产出靠工具不靠模型：`scripts/lecture-show.py <书.html> <元素 id>`（`--list` 列出可投的图 / 表 / 动画）。
  图用本机无头 Chromium 截 2× 白底 PNG（不出网），表解析成 columns ＋ rows（≤ 12 × 6，截断注明），动画解出内联 mp4。
  输出 `<send-file id="ls…">路径</send-file>` ＋ `<ui-card>{"template":"show",…,"src":"cc-file://ls…"}</ui-card>`，jarvis 原样贴进回复，口头带一句「我给你弹了张××图」。
- 媒体**只**走私有通道：`<send-file>` 新加 `id` 属性，服务端用它登记附件，卡片 `src` 只收 `cc-file://<att id>`（任何 https 都当不可用）——
  书是机密内容，不生成任何公开地址。
- App 侧：官方 `sanitizeMediaURL` 不放行 `cc-file://`，要在 App 里把它解析到 `CCFileStore` 本地文件（`a2ui-app-handoff.md` §13）。
  在这之前卡上那块是占位，但同一条回复的 `<send-file>` 照样把图作为普通附件发进聊天 —— 兜底不依赖 App 改动。
- 跨端接口：`livekit-cross-end-contract.md` §5g-3。

### 5.5 ⑤ 报告和对比表

> **12-29 第三轮落地（先走模板，不接 Express）**：`<ui-card>` 模板 `table`，只用官方组件拼网格
> （`Column` ＋ 每行一个 `Row`、每格 `Text` 等宽、`Divider`），表头加粗、推荐行 ⭐ 加粗、表下一句说明 ＋ 最多 2 个按钮，
> 卡上最多 12 行 × 6 列（超了截断并提示「完整表见文字版」），文字版是 markdown 表格。**没有本地排序和可折叠小节**
> （Basic 清单没有 Table / Section，不写自定义组件）。实现 `closecrab/ui/cards.py`，契约 `docs/livekit-cross-end-contract.md` §5g-2，
> App 对接 `docs/a2ui-app-handoff.md` §12。下面是原方案，排序 / 折叠留待以后。

**用户故事**：我问「这三个方案哪个好」，bot 语音只说结论「第二个，延迟最低、成本中等」，
屏幕上给一张能排序的对比表和几段可折叠的细节，我想看哪段点开哪段。

```
┌ 三个方案对比 ──────────────────────────────────────────┐
│ 方案 ▲     │ 延迟 ▼  │ 成本   │ 风险  │ 推荐        │
│ A 直连      │ 120 ms  │ 低     │ 中    │             │
│ B 网关      │  80 ms  │ 中     │ 低    │ ★           │
│ C 自建      │  95 ms  │ 高     │ 高    │             │
│ ▸ 测法和数据来源                                       │
│ ▸ 为什么不选 C                                         │
│ ▸ 没测到的                                             │
│                                 [按 B 往下做] [再比比] │
└────────────────────────────────────────────────────────┘
```

- **组件**：`Table`（列头点击本地排序）、`Section`（可折叠）、`Text`、`Button`；需要时 `Tabs`。
- **数据从哪来**：模型自己的分析结果。这是唯一「样子不固定」的场景。
- **生成方式**：**Express**。模型按 skill 写 `.a2ui` 文件（Express 语法）＋ 一份 Markdown 文字版，
  跑 `ui-card.py push --express`；编译失败把错误给模型重写（最多两次），再失败只发文字版。
  长报告仍然优先走现有的 CC Pages / 文件发送，卡片只放「一屏看得完」的对比和要点。
- **事件回到 bot**：排序、折叠都在 App 本地，不回传。底部按钮 → 转成用户消息（`[卡片] 按 B 往下做`）。
- **工作量**：Express 接入（装 `a2ui-agent-sdk`、裁剪清单、生成 skill、`ui-card.py --express` 校验重试）约 2 小时；
  `Table` / `Section` 的清单 schema 约 30 分钟；App 侧 `Table`（排序、宽表横向滚动、Mac 与 iPhone 两种布局）＋ `Section` 约 2–3 小时。
  人：编译装机 ＋ 看几份真实报告在手机窄屏上的样子。
- **风险**：
  - Express 规范在仓库里还放在 `specification/proposals/express/`，SDK 版本也在快速迭代 —— Python 侧同样钉版本。
  - 模型把结论只放卡片里、语音不念 —— 提示词和 skill 都写死「结论必须在正文」；文字版不进 TTS 这一点正好逼着正文写结论。
  - 手机窄屏放不下宽表 —— `Table` 超过 4 列横向滚动，首列固定。

### 5.6 ⑥ 生活类小卡

**用户故事**：问「几点有车」给我一张倒计时卡、能刷新；问天气给我一张小卡；
说「看看购物清单」给我能勾的清单；问「我设了哪些定时任务 / 盯梢」给我列表，每行能删。

```
┌ 🚌 某某站 ──────────── [刷新] ┐  ┌ ☁ 香港 · 今天 ────────────┐
│ 1A   3 分 20 秒 · 8 分        │  │ 19–23°C  多云 · 降雨 20%   │
│ 2B   已到站   · 12 分         │  │ 明天 18–22°C 有雨          │
│ 更新于 12:01:05               │  └────────────────────────────┘
└───────────────────────────────┘
┌ 🛒 购物清单 ──────────────────┐  ┌ ⏰ 定时任务（3）──────────────────────┐
│ [x] 牛奶                      │  │ 每天 09:00  讲今日新知        [删除] │
│ [ ] 鸡蛋                      │  │ 12:30       主线交叉核对       [删除] │
│ [ ] 洗衣液                    │  │ 盯梢：训练作业 · 每 10 分钟    [停掉] │
│ [ 加一样…___ ] [加]           │  └──────────────────────────────────────┘
└───────────────────────────────┘
```

| 卡 | 组件 | 数据从哪来 | 事件 | 生成 |
|---|---|---|---|---|
| 巴士到站 | `Countdown` `Table`/`Row` `Button` | 现有 `hk-bus` skill 的查询脚本（实时到站） | 「刷新」→ **确定性处理器**直接重查、`updateDataModel` 改截止时间，不经模型，秒回 | 模板 `bus_eta` |
| 天气 | `Text` `Icon` `Row` | 现有 `weather-forecast` skill（香港走天文台公开 API） | 无（只读）；点卡 → 转成用户消息「讲讲明天」 | 模板 `weather` |
| 购物清单 | `CheckBox` `TextField` `Button` `List` | bot 现在保存购物清单的那个文件 | 勾选 / 加一样 → **确定性处理器**改文件、回推最新数据；不经模型 | 模板 `shopping` |
| 定时任务 / 盯梢 | `Table` `Button` | Firestore `scheduled_jobs`（`cron-tool.py list`）、`watch_tasks`（`watch-task.py list`） | 「删除 / 停掉」→ 卡内二次点击（按钮变「再点一次确认」3 秒）→ 确定性处理器调 `cron-tool.py remove` / `watch-task.py stop` → 刷新列表 | 模板 `jobs` |

- **工作量**：四个模板 ＋ 三个确定性处理器约 2 小时；App 侧 `Countdown` 约 30 分钟（`Table` 若⑤已做则复用）。
  人：编译装机 ＋ 日常用几天（巴士卡要在真实通勤时段试）。
- **风险**：巴士倒计时依赖手机本地时钟 —— 截止时间用服务端算好的绝对时刻，App 显示「更新于」让人知道数据多旧；
  超过 2 分钟没刷新的卡变灰。确定性处理器绕过了模型，**每个处理器都要自己校验入参**（§7）。

---

## 6. 分期建议

### 第 0 步：底座（跟第一批一起做）

| 侧 | 内容 | AI 估时 |
|---|---|---|
| 服务端 | `closecrab/ui/`（清单、`store`、`actions` 骨架）、`cc.ui` 文本流、`cc.ui.action` / `cc.ui.sync` RPC、`cc.caps` 加 `a2ui`、读 App 的 `cc.ui.caps`、`cck-` 聊天行与影子持久化、`ui-card.py` ＋ 本地 socket、契约文档登记 | 3–4 小时 |
| App | 加 SwiftPM 依赖并钉版本、`CCUISurfaceStore`、`CCCatalog`（Basic 子集）、聊天流里画卡、`cc.ui.action` 回传与回执、`cc.ui.caps` | 3–4 小时 |
| App 备选 | 若官方包装不上：自写最小渲染器（四种消息、约 15 个组件、无表达式） | 再加 4–6 小时 |
| 人 | 第一次加依赖后的编译（含受管控 Mac 上的签名与运行）、iPhone 和 Mac 装机 | 视编译机情况，半天以内 |

### 第一批：② 升级版选项卡 ＋ ③ 操作确认卡

**理由**：

1. **两个都只用 Basic 组件**（③的 `ConfirmPanel` 是 Basic 组件的组合加系统样式），不用先写表格之类的大组件，
   App 侧最快能见到东西。
2. **两条回传路径各验证一条**：②是「点了 → 还原成人话 → 交给模型」，③是「点了 → 服务端校验票据 → 放行」。
   后面所有场景的事件都是这两条路之一（外加确定性处理器，③的校验逻辑就是它的雏形）。
3. **安全底座先立起来**：①的「停掉」、⑥的删除都要用到确认机制；先做③，后面直接用。
4. **频率高、马上有用**：②替换的是每天都在用的选项卡，③覆盖重启、装 App 这类每天都有的动作。
5. **头部手势顺带接上**：②把手势从「快捷回复」推广到「卡片」，验证手势和卡片的映射规则。

**验收标准**：

- 新 App：bot 写 `<ask-form>`（multi / single＋补充 / slider / datetime / risk 各一次）都画成卡，提交后模型收到完整的人话，
  卡片变只读「✅ 已选」；越界值被服务端拒绝且 App 显示原因。
- 头部控制档：有 `default` 的卡摆头能选推荐，`risk` 卡摆头无反应。
- 老 App / 飞书：同一条回复显示文字版，能打字回答，不出现裸标签，TTS 不念标签。
- 重启 bot 前弹确认卡；不点确认，`self-restart.py` 拒绝执行；过期票据、重复使用票据、伪造票据都被拒（各有单测）。
- 手机和 Mac 同时在线：一端提交，另一端的卡同步变只读。
- 断线重连后 `cc.ui.sync` 能补回卡片当前状态。

### 后续顺序（建议，每个开工前再定）

1. **⑥ 生活类小卡** —— 数据源全都现成、全是模板、确定性处理器多（练手「不经模型的回传」），日常感知强。
   顺手把 `Countdown`、`Table`（只读版）做出来。
2. **① 后台助手看板** —— 价值最高，但依赖 `bg-task-resume-design.md` 的登记表；登记表本身还解决「重启后续跑」，一举两得。
   `Table` 已在⑥做好，「停掉」用③。
3. **⑤ 报告和对比表** —— 唯一要接 Express 的；`Table` 排序、`Section` 折叠在这里补齐。
4. **④ 讲课模式** —— 最依赖真实使用来调样子，放在底座和组件都稳定之后；`CCImage` 在这里做。

---

## 7. 安全

**原则：卡片是数据，不是代码；按钮是请求，不是命令。**

1. **只画清单里的组件。** App 的 `MessageProcessor` 只注册 CloseCrab 清单（Basic 子集 ＋ 自定义组件）；
   清单外的组件、属性一律拒绝并回 `error`。A2UI 本身就不传可执行代码：函数也只能调清单里声明的
   （协议文档：「Functions are catalog-defined abstractions that avoid sending raw executable code across the wire」）。
   不允许 WebView 类组件；`openUrl` 只放行 `https://`，并且按规范只能由用户手势触发。
2. **服务端二次校验每一个动作。** `cc.ui.action` 进来先查：调用方是房间主人的 App identity（同 `lk.chat` 的 `_APP_IDENTITY_RE`）、
   `surfaceId` 是本 bot 发过且仍有效的、`action.name` 在这个 surface 声明过、`context` 里的值在服务端记录的允许范围内
   （选项 id、数值区间、列表行 id）。**不信任 App 回传的 data model 里任何服务端没给过的值。**
3. **确定性处理器不接受自由参数。** 例如「删除定时任务」只接受 surface 里列出过的 job id，处理器再从 Firestore 读一次确认它存在、属于这个 bot。
4. **高风险确认卡不能被伪造。**
   - `ConfirmPanel` 只能由 `confirm` 模板产出；Express 编译器的清单里**没有**这个组件，`<ask-form>` 也产不出。
     即使模型被网页、文件里注入的内容诱导写出一个长得像确认卡的东西，它也只能是普通 `Card`，没有系统样式、没有票据。
   - 票据由 BotCore 随机生成，绑定 `kind` / `target` / 过期时间，单次有效，只存服务端。
   - App 对 `ConfirmPanel` 用独占的系统样式（`sheet` 弹出、锁形图标、固定页眉），普通卡片不允许出现同样的样式和图标，
     用户能一眼分清「系统确认」和「bot 画的卡」。
   - 执行侧再查一次票据（硬确认），不靠模型自觉。
   - **Express 卡和 `<ask-form>` 卡上的点击，永远不能当作高风险动作的确认**：它们回到模型时带 `origin: express` / `origin: ask_form` 标记，
     提示词写明「高风险动作只认确认票据」。
5. **内容注入。** 卡片里显示的外部文本（网页标题、报告摘要）只当纯文本渲染（`Text` 的 Markdown 只开行内样式，不开链接自动跳转）；
   链接只能是显式的 `openUrl` 按钮，点开前 App 显示完整域名。
6. **体积与频率。** 单个 surface 快照上限 64 KB、组件节点上限沿用 SDK 的 `maxExpandedNodes`；
   同一 surface 推送限频（倒计时这类由 App 本地算，服务端不每秒推）。
7. **隐私。** 卡片内容跟聊天行一样进 Firestore 影子（保留 30 天、最多 2000 条的既有规则），不新增存储位置。

---

## 8. 待定的事

1. **第一批做哪两个**：本方案推荐 ②＋③，备选是 ②＋⑥（更快见到「生活里用得上」的东西，但安全底座后置）。
2. **渲染器**：用官方 SwiftUI 包（钉 0.14.0）还是一开始就自写最小渲染器？本方案推荐官方包，装不上再退。
3. **头部手势**：卡片上只让「摆头 ＝ 选推荐」生效、其余手势保持原意，这个映射是否可以？`risk` 和确认卡不响应手势是否可以？
4. **语音确认**：确认卡显示时，语音说「确认」算不算点了确认（由 App 识别、10 秒窗口）？还是必须手点？
5. **硬确认的范围**：第一期接 `self-restart.py` 和装 App；对外发东西、删资源哪个先补？
6. **后台助手看板的登记表**：是否同意按 `bg-task-resume-design.md` 先落登记表（它本身还解决重启续跑），再做看板？
   看板要加的 `round` / `version` / `visibility` / `report` 四个字段是否够用？
7. **飞书**：`<ask-form>` 和各种卡在飞书上，第一期只给文字版是否可以？要不要排期映射成飞书卡片？
8. **契约文档里头部手势那一行**：分支合进主干时一起改成新映射，还是现在就先标注「以分支为准」？

---

## 附：出处

- A2UI 仓库：`github.com/a2ui-project/a2ui`（原 `google/A2UI`），本文核对的是 2026-12-28 的 `main`。
  `specification/versions.json`、`specification/v1_0/docs/a2ui_protocol.md`、`catalogs/basic/v1/catalog.json`、
  `catalogs/foundation/README.md`、`swift/README.md`、`swift/CHANGELOG.md`、`swift/swiftui/README.md`、
  `specification/proposals/express/a2ui_express.md`、根 `Package.swift`。
- Swift SDK 发布：GitHub releases `v0.10.0+swift`（2026-11-09）至 `v0.14.0+swift`（2026-12-21）。
- 客户端集成指南：`https://a2ui.org/guides/client-integration`
- Agent 集成指南：`https://a2ui.org/guides/agent-integration`
- Express 与受控生成：`https://developers.googleblog.com/fast-reliable-a2ui`（2026-10-27）
- Python Agent SDK：PyPI `a2ui-agent-sdk`（核对时最新 0.15.0）
- CloseCrab 现状：本仓库 `docs/livekit-cross-end-contract.md`、`docs/bot-state-protocol.md`、
  `docs/bg-task-resume-design.md`，以及文中点名的源文件；App 侧读的是 `feat/head-gesture-proto` 分支。
