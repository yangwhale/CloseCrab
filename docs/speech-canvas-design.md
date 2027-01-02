# 边讲边展示（Speech Canvas）设计

> 状态：**设计稿，待审批，未实现**。下文的 topic / RPC / 字段都是拟议，
> 实现前不进 `livekit-cross-end-contract.md`。
> 标注约定：**【已核实】** 附出处或文件行号；**【推断】** 是推导或判断，未经实测。

## 0. 结论

1. **协议：内容层采用 A2UI v1.0，时序层自己定。**
   - 表格、卡片、结构图的内容都编译成标准 A2UI 消息（`createSurface` / `updateComponents` / `updateDataModel` / `deleteSurface`）。
   - 表格和结构图用自定义 catalog 里的 `Table`、`Diagram` 两个组件。
   - 「什么时候显示、什么时候高亮」A2UI 里没有，由 CloseCrab 自己的信封 `cc.visual` 承载，按回复音频的秒数触发。
2. **模型不直接写 A2UI JSON。** Claude 在回复里写紧凑的 `<visual>` 块：表格写 markdown，结构图写受限 Mermaid。服务端编译成 A2UI，并用官方 Python SDK 校验。
3. **触发放在客户端。** App 在本地播放和直播两种模式下都拿得到「当前在放哪段、放到第几秒」，但**没有「这一句开始播」的事件**。所以服务端算出每个 cue 在该段音频里的秒数，App 按播放位置触发。
4. **「TTS 按句生成」不准确，是按批生成。** 开头逐句，之后一批 40～300 字、含多句（`discord_voice_sidecar._plan_tts_batches`）。句级同步要在 cue 处强制切批，见 §6。
5. **SwiftUI 渲染器先做技术验证再定。** 官方渲染器存在且许可合适。但它带一个构建期插件，在受 应用白名单 管控的 Mac 上能不能编过没验证。验证不过就自写同一子集的渲染器，协议不变。

## 1. 目标与非目标

**目标**
- bot 回答对比、流程、架构、数字类问题时，把表格 / 卡片 / 结构图推到 App 展示区。
- 语音模式下画面跟讲稿句级同步：先出图再讲，讲到哪句亮哪格 / 哪个节点。
- 文字模式（App 打字不念、飞书）一次性全显示；飞书有可读的降级。
- 聊天记录里能回看，断线补拉能恢复。

**非目标（第一版不做）**
- 自由手绘、白板笔迹、逐笔动画。
- 交互式模拟、表单、按钮回传（A2UI 的 action 通路不接）。
- 词级同步：Gemini TTS 不返回时间戳（见研究笔记），不做强制对齐。
- 图表（折线 / 柱状）：放到第三阶段评估。
- 网页渲染（WKWebView）。

## 2. 用户体验

### 2.1 出图规则（可直接写进 system prompt）

```
## <visual> 展示区（CloseCrab App）
App 有一块展示区，回复里可以放表格、卡片或结构图，边讲边显示。
画：三项以上的对比；有先后的流程、组件之间的关系；一组要并排看的数字；用户说"列个表""画一下"。
不画：闲聊、单个事实、一两句能说清的事、用户正在开车或明说只听不看。
探索性讨论（方案还没定）先问一句"要不要我画出来"，别直接画。
一条回复最多 3 个块，块写在讲稿前面。块里的内容不要再念一遍：
讲结论和看点，例如"第二行最快，但内存翻倍"，不要逐格念。
讲到某处要显示或高亮时，在那句话开头插 cue：⟦show:t1⟧、⟦hl:t1.r2⟧、⟦hl:d1.B⟧。
没写 show 的块在讲稿开头自动显示。
```

【推断】大约 180 个汉字，冷启动多付约 250 token。只在 LiveKit 开着的 bot 上注入（§10 待定 #6）。

### 2.2 时序

- **默认先出图再讲。** 第一个块在讲稿开头显示，讲稿第一句从「看表」开始。
  - 回复文字到服务端时立刻发内容；显示条件是「这段音频的 0 秒」。
  - 首批 TTS 首包中位约 660 ms【已核实：`discord_voice_sidecar.py` `_MIN_SOLO_SPEAKABLE` 上方注释，12-04 实测】，所以画面比声音早半秒到一秒。
  - 前一段回复还在播时，新块等到自己那段开播才显示。这正是触发要放客户端的原因。
- **逐句高亮**：`⟦hl:t1.r2⟧` 所在那句开播时，第 2 行加底色；下一个 hl 出现时上一个熄灭。
- **讲稿配合**：
  - 表格不逐格念，只念「看第几行 / 哪个最大 / 差多少」。
  - 结构图按箭头方向讲，每讲一个节点前插 hl。
  - TTS 层本来就丢弃 markdown 表格段【已核实：`core/speech.py` `keep_tagged_paragraphs_for_tts`、`speech/gemini_tts.py` `_clean_text_for_tts` 的 `_RE_TABLE_ROW`】，块内容不会被误念。

### 2.3 打断、重播、回看

| 场景 | 展示区行为 |
|---|---|
| 用户插话 / 按住说话打断（服务端发 `cc.reply.stop`） | 当前画面**冻结保留**，没触发的 cue 丢掉，高亮熄灭 |
| 暂停 | 画面停在当前状态；继续播放后从当前位置接着触发 |
| 拖动 / ±10 秒 / 重播 | 状态是播放位置的纯函数：重算「位置之前的所有 cue」叠加后的结果，直接跳到那个状态 |
| 新回复带新块 | 新块到 0 秒时替换展示区；旧块收进历史（iPhone 左右滑、Mac 列表切换） |
| 聊天记录回看 | 回复气泡下面有一行「📊 标题」卡片，点开在展示区看**最终状态**（不带高亮） |
| 文字模式 / 不念 | 收到即显示全部块，多个块按顺序叠放 |

## 3. 总体架构

```
Claude 回复（一次完整的 result）
   │
   ▼ BotCore 统一剥离点（bot.py 现有 parse_ask_user → dispatch_send_files → dispatch_react 之后）
 dispatch_visuals(result, msg)            ← 新增
   ├─ 解析 <visual> 块 → 编译 A2UI（表格 / 卡片；结构图先算布局）→ SDK 校验
   ├─ 显示用文字：块换成「📊 标题」行；飞书另拼 markdown 表格
   ├─ 念用文字：块删掉，保留 ⟦cue⟧ → msg.metadata["visual_speech"]
   └─ 场景列表 → msg.metadata["visuals"]
   │
   ├──────────── speak_reply / speak_text（念）─────────────┐
   │   按 cue 切成若干段 → say_route(segments)               │
   │   → SynthJob 按段规划批次，记下每段起点字节数            │
   │   → 起点秒数一确定就发 cc.visual {op:"cues"}            │
   │                                                       ▼
   │                                       LiveKit 文本流 topic cc.visual
   ├──────────── 不念（文字模式）→ cc.visual {op:"scene", show:"now"}
   │
   └─ 影子行带 vis:[sid]；场景内容写 Firestore visuals/{sid}
                                                           ▼
App：CCVisualFeed（nonisolated 处理器 → MainActor）
   ├─ 场景缓存：sid → A2UI 消息（交给 MessageProcessor）
   ├─ CCVisualClock：当前 fid ＋ 播放位置（本地播放器 / CCPlaySync）
   └─ CCVisualRules.state(cues, pos) → 展示区（iPhone 顶部面板 / Mac 右栏）
```

## 4. A2UI 核实结果与决策

### 4.1 已核实

数据来自 2026-12-24 的 `a2ui-project/a2ui` 主干（commit `dcc9f18`），以及 a2ui.org 官网。

| 问题 | 结论 | 出处 |
|---|---|---|
| 当前版本 | v1.0 current，v0.9.1 / v0.9 previous，v0.8 deprecated | `specification/versions.json`；a2ui.org/roadmap |
| 有没有官方 SwiftUI 渲染器 | 有。roadmap 写明「Official renderers for React, Lit, Angular, Flutter, SwiftUI, and Jetpack Compose」，代码在主仓 `swift/` | a2ui.org/roadmap；`swift/README.md` |
| 版本与成熟度 | Swift 包 0.14.0，每个小版本都有 BREAKING CHANGE，还没到 1.0 | `swift/CHANGELOG.md` |
| 最低系统 | iOS / iPadOS 17、macOS 14；swift-tools 6.1 | 根 `Package.swift` |
| 许可证 | Apache 2.0；Swift Package Index 收录（`A2UISwiftCore` v0.14.0+swift） | `LICENSE`；swiftpackageindex.com/a2ui-project/a2ui |
| 内置组件 | Text、Image、Icon、Video、AudioPlayer、Row、Column、List、Card、Tabs、Divider、Modal、Button、CheckBox、TextField、DateTimeInput、ChoicePicker、Slider。**没有表格、没有图** | v1.0 `a2ui_protocol.md` §Basic Component Catalog；`swift/swiftui/Sources/BasicCatalog/` |
| Text 的 markdown | 只认标题、列表、代码块、引用、段落，**不认表格** | `MarkdownBlockView.swift` 的 `case` 列表 |
| 自定义组件 | 支持：`ComponentImplementation(api:){ node in … }` 注册进 `Catalog`，交给 `Surface` 或 `.a2uiCatalog(_:)` | `swift/swiftui/README.md` §3 |
| 流式增量 | 协议是 JSONL 流，`updateComponents` 允许先引用后定义（渐进渲染）；`MessageProcessor.process(message:)` 逐条处理 | v1.0 spec §updateComponents；`MessageProcessor.swift:621` |
| 线程模型 | `MessageProcessor` 是 `@MainActor final class … ObservableObject` | `MessageProcessor.swift:23-24` |
| 构建依赖 | 依赖 swift-json-schema、Yams；**带一个 build-tool 插件 `A2UISchemaGeneratorPlugin`**（构建时编译并运行 `A2UISchemaGenerator`） | 根 `Package.swift` |
| 传输 | 协议与传输无关，只要求有序、可靠、有分帧 | v1.0 spec §Transport decoupling |
| Python SDK 能否单独用 | **能。** `a2ui-agent-sdk` 0.15.0 只依赖 a2ui-core、antlr4 runtime、jsonschema、pydantic、pyyaml；A2A / ADK 是另外的包 `a2ui-a2a` / `a2ui-adk` | `python/a2ui_agent/pyproject.toml`；/tmp 虚拟环境实测 |
| SDK 校验实测 | `validate_payload([catalog], msgs)` 对内置 catalog 和自定义 catalog（`Catalog.from_json`）都能用；未知组件、`rows` 超过 `maxItems` 都能拒掉；12 行表格的 `createSurface` 约 0.8 KB | /tmp 实测脚本 |
| Gemini Enterprise | 支持注册 A2UI agent，**支持的版本是 v0.9 和 v0.8**，组件用内置样式 | docs.cloud.google.com/gemini/enterprise/docs/a2ui-agents/register-and-manage-an-a2ui-agent |

### 4.2 决策：采用 A2UI 消息格式，渲染器有条件采用

**为什么内容层用 A2UI，而不是自定义小协议**
- 我们要的三样（卡片、表格、图）里，卡片可以直接用内置组件拼（Card + Column + Text + Divider）。表格和图本来就要自定义，A2UI 的自定义 catalog 正好装得下，不比自定义协议多写多少。
- 高亮可以用 A2UI 自己的数据绑定：组件的 `highlight` 绑定 `{"@path":"/hl"}`，高亮就是一条 `updateDataModel`，不用另造操作【已核实：自定义 catalog 里用 `DynamicStringList` 绑定，SDK 校验通过】。
- 服务端有现成的校验器，坏块在服务端就拒掉，不会到 App 才崩。
- 展示价值：A2UI 是 Gemini Enterprise 官方支持的协议，同一套内容 IR 可以改出 v0.9 版本拿去演示。这一条**只是加分项**：GE 不认我们的 `Table` / `Diagram`，不能作为采用的主要理由。

**为什么时序层不用 A2UI**
- A2UI 没有「在音频第几秒执行」的概念。所以 `cc.visual` 信封带 `fid` 和 cue 秒数，A2UI 消息放在信封里面。

**为什么渲染器是有条件采用**
- 好处：Card / Column / Text 的布局、无障碍、动态类型都现成。
- 风险 1：构建期插件要在本机编译并运行一个可执行文件。受管控的 Mac 上 应用白名单 会不会拦，**没验证**。已知 应用白名单 连模拟器都杀，真机构建靠的是哈希被批过。
- 风险 2：0.x 版本每版都有破坏性改动，必须钉死版本。
- 风险 3：`ObservableObject` 和 App 现在用的 Observation 混用，要在 Swift 6 严格并发下编过。
- ⇒ 第一阶段第一步就是技术验证（§9 阶段 0），过了就用官方渲染器加两个自定义组件；不过就自写一个只认 Card / Column / Row / Text / Divider / Table / Diagram 的小渲染器（估计几百行），**协议和服务端都不变**。

**版本选 v1.0，不选 v0.9.1**：v1.0 是现行版，Swift 渲染器和 Python SDK 的主线都在 v1.0；v1.0 的组件 ID 要求是 UAX #31 标识符，正好约束我们的 ID 规则。服务端从自己的 IR 编译，要出 v0.9.1 只改编译器（§10 待定 #2）。

## 5. 协议（拟议）

### 5.1 通道选择

| 用途 | 通道 | 理由 |
|---|---|---|
| 场景内容、cue 表 | **文本流 topic `cc.visual`**，服务端 → App，发给所有 App identity | 可靠、按块切；接收方默认上限 5 GB【已核实：LiveKit 文档 Sending text】。数据包可靠模式每包只有 15 KiB【已核实：LiveKit 文档 Data packets】，一张大表就超 |
| 回看取内容 | **RPC `cc.visual.get`** 只回执，内容走 `cc.visual` 文本流只发给调用方 | RPC 载荷上限 15 KiB【已核实：LiveKit 文档 RPC】；照抄 `cc.audio` / `cc.file.get` 的「RPC 回执 ＋ 流送内容」模式 |
| 服务端能力 | `cc.caps` 加 `"visual1"` | 现有机制（`AppChannel._publish_caps`） |

文本流不留存、断线重连会丢掉还没收完的流【已核实：LiveKit 文档 No message persistence】，所以丢了靠影子补拉（§8.2）。

### 5.2 消息

每个流是一个 JSON 对象，`v` 恒为 1，`op` 区分类型。

**`scene`：场景内容（先发，App 缓存，不立即显示）**

| 字段 | 必填 | 说明 |
|---|---|---|
| `sid` | ✅ | 场景 id，`vis-<毫秒 hex>-<8 位随机 hex>`（跟服务端现有 id 主体同一格式） |
| `fid` | — | 绑定哪段回复音频；`""` 或缺 ＝ 不跟语音走 |
| `seg` | — | 聊天行 id（`ccr-<fid>` / `ccm-…`），气泡下面挂「📊」卡片用 |
| `log` | — | 这一轮的日志 id（同 `cc.reply.meta.log`） |
| `n` | ✅ | 这条回复里的第几个块（0 起），决定叠放顺序 |
| `kind` | ✅ | `table` / `card` / `diagram` |
| `title` | ✅ | ≤ 40 字，也用作「📊」卡片的文字 |
| `show` | — | `"now"` ＝ 收到就显示（文字模式、回看）；缺 ＝ 等 cue |
| `a2ui` | ✅ | A2UI v1.0 消息数组，第一条必须是 `createSurface`，`surfaceId == sid` |

**`cues`：时序表（全量，可以重复发，后到的覆盖）**

| 字段 | 说明 |
|---|---|
| `fid` | 哪段音频 |
| `cues` | `[{t, op, sid, target?}]`，按 `t` 升序。`t` ＝ 这段音频里的秒数（3 位小数）；`op` ∈ `show` / `hl` / `unhl`；`target` 是高亮目标（`r2`、`B`） |
| `final` | `true` ＝ 这段合成完了，不会再有新 cue |

**`stop`：`{fid}`**，打断时丢掉这段剩余的 cue。也可以直接复用现有的 `cc.reply.stop`（§10 待定 #5）。

### 5.3 ID 与大小限制

- `sid` 全局唯一；块的本地 id（`t1`、`d1`）只在一条回复里有效，服务端映射成 `sid`。
- A2UI 组件 id、结构图节点 id：`[A-Za-z][A-Za-z0-9_]{0,31}`（满足 UAX #31）。
- 高亮目标：表格 `r<行号>`（1 起，不含表头）、`c<列号>`；结构图用节点 id。
- 限制（服务端超限就降级成纯文字，不截断）：

| 项 | 上限 |
|---|---|
| 每条回复的块数 | 3 |
| 表格 | 30 行 × 8 列，单元格 ≤ 60 字 |
| 卡片 | 8 个字段 |
| 结构图 | 20 个节点、40 条边，标签 ≤ 24 字 |
| 编译后单个 `scene` | 32 KB |
| 每段音频的 cue 数 | 16 |

### 5.4 示例

**表格（文字模式，立即显示）**

```json
{"v":1,"op":"scene","sid":"vis-19b5f2a3c10-7e21a0f3","fid":"","seg":"ccm-19b5f2a3c0f-55aa01bc",
 "n":0,"kind":"table","title":"三种切分方案对比","show":"now",
 "a2ui":[{"version":"1.0","createSurface":{"surfaceId":"vis-19b5f2a3c10-7e21a0f3",
   "catalogId":"https://github.com/yangwhale/CloseCrab/a2ui/canvas/v1",
   "components":[{"id":"root","component":"Table","title":"三种切分方案对比",
     "columns":["方案","MFU","显存","结论"],
     "rows":[["纯 FSDP","38%","72 GiB","基线"],["FSDP+EP","44%","81 GiB","推荐"],["PP4","41%","60 GiB","气泡大"]],
     "highlight":{"@path":"/hl"}}],
   "dataModel":{"hl":[]}}}]}
```

**结构图（语音模式，开头显示，讲到 B 时高亮）**

```json
{"v":1,"op":"scene","sid":"vis-19b5f2b0001-0c4d9e11","fid":"19b5f2affe0-3a9b7c55","n":0,
 "kind":"diagram","title":"语音回复链路",
 "a2ui":[{"version":"1.0","createSurface":{"surfaceId":"vis-19b5f2b0001-0c4d9e11",
   "catalogId":"https://github.com/yangwhale/CloseCrab/a2ui/canvas/v1",
   "components":[{"id":"root","component":"Diagram","dir":"LR",
     "nodes":[{"id":"A","label":"Claude","x":0,"y":0,"w":120,"h":40},
              {"id":"B","label":"BotCore","x":180,"y":0,"w":120,"h":40},
              {"id":"C","label":"TTS","x":360,"y":-50,"w":120,"h":40},
              {"id":"D","label":"App","x":360,"y":50,"w":120,"h":40}],
     "edges":[{"from":"A","to":"B"},{"from":"B","to":"C","label":"讲稿"},{"from":"B","to":"D","label":"cc.visual"}],
     "highlight":{"@path":"/hl"}}],
   "dataModel":{"hl":[]}}}]}
{"v":1,"op":"cues","fid":"19b5f2affe0-3a9b7c55","final":true,
 "cues":[{"t":0,"op":"show","sid":"vis-19b5f2b0001-0c4d9e11"},
         {"t":4.82,"op":"hl","sid":"vis-19b5f2b0001-0c4d9e11","target":"B"},
         {"t":11.36,"op":"hl","sid":"vis-19b5f2b0001-0c4d9e11","target":"D"}]}
```

`hl` 在 App 里执行成一条 `updateDataModel {surfaceId, path:"/hl", value:["B"]}`，交给 `MessageProcessor`。

## 6. 模型输出格式与服务端实现

### 6.1 语法

```
<visual id="t1" kind="table" title="三种切分方案对比">
| 方案 | MFU | 显存 | 结论 |
|---|---|---|---|
| 纯 FSDP | 38% | 72 GiB | 基线 |
| FSDP+EP | 44% | 81 GiB | 推荐 |
</visual>
<visual id="d1" kind="diagram" title="语音回复链路">
flowchart LR
  A[Claude] --> B[BotCore]
  B -->|讲稿| C[TTS]
  B -->|cc.visual| D[App]
</visual>
[warmly] 看表，⟦hl:t1.r2⟧[thinking] 第二行 MFU 最高，但显存多了 9 个 G。
```

卡片：`kind="card"`，每行 `键: 值`，第一行可以写 `# 标题`。

**为什么这样选**
- 块用 `<visual …>…</visual>`：跟现有的 `<ask-user>` / `<send-file>` / `<react/>` 名字不撞，现有三个正则都是按名字匹配的【已核实：`core/ask_user.py:41-43`、`core/send_file.py:39-44`、`core/reactions.py:119-123`】。
- cue 用 `⟦…⟧`（U+27E6 / U+27E7）：
  - 情感标签是 ASCII 方括号；TTS 层判断「能不能念」的正则只认 `\[[A-Za-z][A-Za-z _-]*\]`【已核实：`discord_voice_sidecar.py` `_NON_SPEAKABLE_RE`】，`app.reply_text._reply_line` 也只剥 ASCII 方括号标签。
  - 正文里几乎不会自然出现 ⟦⟧，误伤概率最低。
  - 【推断】Claude 能稳定写出这两个字符，阶段 1 要统计格式错误率。
- 结构图用受限 Mermaid，不用节点 JSON：
  - Mermaid 是模型熟悉的写法，比 JSON 省 token、少引号转义错。
  - 只认 `flowchart LR|TD`、`id[标签]`、`-->`、`-->|标签|` 四样，服务端约 80 行正则解析；不认的语法整块拒掉。
  - 没找到维护良好的 Python Mermaid 解析库，所以自写子集。

### 6.2 解析放在哪

新模块 `closecrab/core/visuals.py`，接口照 `core/send_file.py`：`parse(text) -> Parsed`、`strip(text)`。

1. **统一剥离点**：`BotCore._handle_message_locked` 里，在 `dispatch_react` 之后加 `result = self.dispatch_visuals(result, msg)`【已核实：剥离点在 `bot.py:1080-1094`，注释写明「所有 channel 的最终回复都从这里返回」】。`dispatch_visuals` 负责：
   - 解析并编译每个块。失败的块原样换成文字（表格保留 markdown，结构图保留代码块），记 warning。
   - `msg.metadata["visuals"]` ＝ 编译好的场景列表；`msg.metadata["visual_speech"]` ＝ 删掉块、保留 cue 的那份。
   - 返回给各通道显示的文字：块换成一行「📊 标题」，cue 全部剥掉。所以飞书、Firestore 日志、session 索引都是干净的。
2. **开场白**：工具调用前推 TTS 的那段（`bot.py:927-939`）也加 `strip_visuals`。块只允许出现在最终回复里，开场白里出现就截掉。
3. **后台回复** `_send_bg_result`（`bot.py:1491` 起）：只剥不发，第一版不支持。
4. **念**：`speak_reply` 优先用 `msg.metadata["visual_speech"]`，没有才用 `result`；再走 `pick_reply_speech` → `speak_text` → `keep_tagged_paragraphs_for_tts`。cue 是行内字符，这一层的过滤不会动它。
5. **切段**：在 `speak_text` 里、`say_route` 之前，`visuals.split_cues(text)` 返回 `segments: list[str]` 和 `cue_at: list[list[Cue]]`。第 k 段开头挂着哪些 cue；块没写 show 的，补一个挂在第 0 段的 show。

### 6.3 半截块

- 最终回复是一次拿到整段的，主路径上没有半截问题【已核实：`speak_reply` 拿的是整轮 `result`】。
- 结尾有没闭合的 `<visual`：整块丢掉，正文保留，记 warning。
- 流式开场白（ACP worker 碎片拼成 `pending_raw`）：遇到 `<visual` 就截断开场白。
- 以后要做「回复边生成边念」时再写增量状态机。`visuals.Parser.feed()` 先留接口，`is_in_block()` 照 A2UI Python SDK `ResponseStream.is_in_block` 的语义。

### 6.4 结构图布局：grandalf

- **选 grandalf 0.8**（纯 Python，Sugiyama 分层布局）。
  - 【已核实，/tmp 虚拟环境】7 个节点、7 条边，含一条回边，布局耗时 0.6 ms。
  - 回边自动处理，输出每个节点的 `(x, y)`，节点宽高由我们按标签字数给。
- 备选 Graphviz `dot -Tjson`：本机有 `/usr/bin/dot` 2.43【已核实】。但这多了一个系统依赖和子进程，别的部署机不一定装了。
- 风险：grandalf 最后一次发版较早，维护不活跃【推断】。用到的 API 很少，出问题可以换 `dot` 或自写简单分层布局。
- 坐标在服务端算好，App 只画，不在手机上算布局。节点 id 就是 Mermaid 里的 id，后面高亮用。

### 6.5 编译与校验

- IR（`visuals.Table` / `Card` / `Diagram`）→ A2UI v1.0。
  - 卡片 → `Card > Column > [Text(# 标题), Row[Text 键, Text 值]…]`。
  - 表格、结构图 → 自定义组件（catalog 见附录 A）。
- 校验用 `a2ui.utils.renderer_state.validate_payload([canvas_catalog, BasicCatalog()], msgs)`。
- 依赖：`a2ui-agent-sdk` 要求 pydantic ≥ 2.12、jsonschema ≥ 4。bot 环境现有 pydantic 2.12.5、jsonschema 4.26【已核实】，新增 antlr4 runtime 和 grandalf，要改 `deploy.sh`。
- **SDK 当作可选依赖**：导入失败就只用我们自己的 jsonschema 校验（catalog 本身就是 JSON Schema），功能不受影响。

### 6.6 cue 秒数：按段切批

**现状【已核实】**
- 切批函数 `_plan_tts_batches`（`discord_voice_sidecar.py:1343`）：
  - 先逐句单播，累计到 30 字；
  - 之后按播放余量自适应打包，每批 40～300 字（`_MIN_BATCH_CHARS` / `_MAX_BATCH_CHARS`）。
- 切批结果通过 `tts_pipeline.plan(batches)` 报给合成流水线（`discord_voice_sidecar.py:1706-1712`）。
- 每批交完调 `tts_pipeline.piece_done(i)`。`SynthJob.piece_done` 记下 `done_nbytes`（`tts_pipeline.py:160-165`）。
- 音频格式是 48 kHz 立体声 s16，每秒 192000 字节（`_acc` 里的 `pcm_len / 4 / 48000`）。

**改法**
1. `SynthJob` 加 `segments: list[str] | None`、`seg_first_batch: list[int]`、`cue_t: dict[int, float]`。
2. `_gemini_tts_stream` 收到多段时，**每段各自** `_clean_text_for_tts` ＋ `_plan_tts_batches`，再把批次拼起来交给 `plan()`，同时记下每段的第一批是第几批。
   - 段边界一定是批边界，所以段起点的秒数精确到采样。
   - 不在文本里塞哨兵字符，避免被清洗正则吃掉。
3. 第 j 批开始合成前，如果它是某段的第一批：`t = done_nbytes / 192000`，写进 `cue_t`，回调 `publish_visual_cues(fid, …)`（放在 `closecrab/app/` 下，跟 `reply_text` / `reply_audio` 并列） 发全量 `cues`。
   - 合成大约 3 倍实时【已核实：`_GEN_PER_CHAR_S` 上方的拟合注释】，秒数通常比播放早几十秒算出来。
   - 来不及也没关系：App 收到时位置已经过了 `t`，就立刻执行。
4. **短段合并**：能念的字少于 12（`_MIN_SOLO_SPEAKABLE`）的段并进下一段，cue 跟着挪到合并后的起点。原因是太短的批 Gemini 会回 0 字节（同一处注释的统计）。
5. 代价：每多一个 cue 多一个批边界，多约 0.6 s 生成开销（`_GEN_FIXED_S`）。前几批之后余量会滚起来盖住它【推断】，阶段 1 看日志里的「TTS 余量」核实。
6. Cloud TTS 后端（`_tts_pcm_stream` 的 `cloud_tts` 分支）整段一批：所有 cue 退化成 `t=0` 一起显示，记 info。
7. `cc.audio.regen` 现合成：音频变了就重算，重新发 `cues`。

## 7. App 侧

### 7.1 核实结果

查的是远端分支 `feat/head-gesture-proto`（最新提交 172da74，2026-12-25，`feat/chat-pipeline` 是它的祖先），没有 checkout。

| 问题 | 结论 | 出处 |
|---|---|---|
| 部署目标 | iOS / macOS / watchOS / visionOS 全是 26.0；工程里有 Swift 5 和 Swift 6 两种 target | `VoiceAgent.xcodeproj/project.pbxproj` |
| 文本流接收 | `room.registerTextStreamHandler(for:"lk.transcription")`。处理器是 `nonisolated static`，读完再 `MainActor.run` 按房间名查 registry，注释写明「处理器必须 nonisolated 构造，不能捕获 MainActor 对象」 | `CCChatFeed.swift:74`、`:110-118` |
| 数据包接收 | `RoomDelegate.room(_:participant:didReceiveData:forTopic:)` 按 topic 分发 | `CCChatFeed.swift:138-160`、`CCAttachSender.swift:92-126` |
| 本地播放进度 | `CCLocalReplyPlayer`（`@MainActor`）有 `fid`、`isPlaying`、`currentPosition`（现读 `AVAudioPlayer.currentTime`）；出声时 100 ms 一拍 | `CCLocalReplyPlayer.swift:49-59`、`:188`、`:288-317` |
| 直播进度 | `CCPlaySync.position(state, serverNow)` ＝ `pos ＋（服务端现在 − at）`，带 RTT 最小样本校时；状态里有 `fid`、`st`、`mode` | `CCPlaySync.swift:18-20`、`:114`、`:133-152` |
| 段开播事件 | 有 `cc.reply.turn`（轮到某个 fid）和 `CCPlaySync.isSegmentStart`；**没有任何句级事件** | `CCPlaySync.swift:229`；跨端表 §3 |
| 聊天页结构 | iOS 是 UIKit 列表 `CCChatTimelineView`（输入栏由列表托管），Mac 是 SwiftUI 列表 `CCChatListMac`，外面包 `CCChatPage` | `CCChatPage.swift` |
| Mac 侧栏 | 已有步骤详情 inspector：宽度够「聊天 360 ＋ inspector 320」就并排，不够就盖在上面，带回差 | `CCMacColumns.swift`（`inspectorInline`） |
| iPhone 半屏 | 已有 `.sheet` ＋ `.presentationDetents([.medium, .large])` 的用法 | `CCActiveTurnsButton.swift:117-118` 等 |
| 气泡 markdown | 只认行内语法和围栏代码块，**不认表格** | `CCMarkdownBlocks.swift` 头注释 |

**结论：触发放客户端。**
- App 两种模式下都能拿到「当前 fid ＋ 秒数」，精度约 0.1～0.2 s。本地播放读 `AVAudioPlayer`；直播靠服务端状态推算，误差取决于校时【推断】。
- 服务端触发也做得到，但暂停、拖动、重播、多台设备各自本地播放时都要重新推一遍，App 本来就有位置，没必要。

### 7.2 新增模块（拟）

| 模块 | 职责 |
|---|---|
| `CCVisualRules`（nonisolated、纯逻辑、离线可测） | 解析 `cc.visual`；`state(scenes, cues, fid, pos) -> CanvasState`，状态是位置的纯函数（叠加 `t ≤ pos` 的全部 cue）；打断时丢 cue |
| `CCVisualFeed`（`@MainActor`，每房间一份） | 照 `CCChatFeed` 的写法：`nonisolated static makeHandler` → registry → MainActor；缓存场景（每房间最近 20 个）、cue 表；回看时调 `cc.visual.get` |
| `CCVisualClock` | 本地播放器装着这段就读 `currentPosition`，否则读 `CCPlaySync.position`；只在有未执行的 cue 时跑 100 ms 定时器 |
| `CCCanvasView` | iPhone 顶部面板 / Mac 右栏；里面放 A2UI `Surface` ＋ 自定义 `Table` / `Diagram` 组件 |
| `CCTableView` / `CCDiagramView` | SwiftUI `Grid` 画表、`Canvas` 画图；`highlight` 来自数据模型 `/hl` |

### 7.3 展示区放哪

- **iPhone：聊天页顶部可折叠面板**，不用 sheet。
  - sheet 会盖住聊天和按住说话条，用户边听边插话的路径被挡住。
  - 展开时约占屏幕 40%，可以收成一条「📊 标题」胶囊；点一下全屏看，可缩放。
  - 新块到来时自动展开；用户手动收起后，这一轮不再自动展开。
- **Mac：右栏，跟步骤详情 inspector 共用那一栏**，顶上分「展示 ｜ 步骤」两个标签，并排还是盖住沿用 `CCMacColumns.inspectorInline` 的规则（§10 待定 #4）。
- **聊天流里**：回复气泡下面一行「📊 标题」卡片，点开在展示区显示。

### 7.4 已知坑

- 文本流处理器不能捕获 MainActor 对象，照 `CCChatFeed.makeHandler` 的写法（已核实，见上表）。
- `MessageProcessor` 是 `ObservableObject`。外层用 `@StateObject` / `@ObservedObject` 持有，别塞进 `@Observable` 类里当普通属性，否则 SwiftUI 不刷新【推断】。
- App 改动 iPhone 和 Mac 两端一起做、一起装；装机只覆盖，不卸载。
- 老 App 没有 `cc.visual` 处理器，流会被丢掉，只看到「📊 标题」那行字，不影响别的功能【推断，SDK 对没注册 topic 的文本流的行为待阶段 0 确认】。

## 8. 降级与持久化

### 8.1 文字模式与飞书

- **不念的回复**（`speak_reply` 返回空，或者走的不是统一播放器）：每个场景发 `scene` 并带 `show:"now"`，按 `n` 顺序叠放。
- **飞书**：
  - 表格：`dispatch_visuals` 给飞书的显示文字里，把块换成 markdown 表格。飞书通道本来就把 markdown 表格转成 `column_set` 卡片【已核实：`channels/feishu.py:1399`、`:1479`】。
  - 卡片：换成「**键**：值」列表。
  - 结构图：阶段 1 换成 Mermaid 代码块；阶段 2 用 `dot -Tpng` 出图，走现有的发图路径。
- **Discord / 钉钉**：同飞书的文字降级，不出图。

### 8.2 持久化与回看

- **影子行**：bot 回复行（`ccr-` / `ccm-`）加可选字段 `vis: [sid…]`；`cc.history` 原样带出。只是引用，不占 14 KB 分页。
- **场景内容**：写 Firestore `bots/{bot}/app_chat/{room}/visuals/{sid}`，内容是 `{ts, kind, title, a2ui, cues, fid, seg}`。保留期跟影子行一样 30 天，同一个清扫器清。
- **`cc.visual.get {sid}`**：回 `{ok}`；内容随后用 `cc.visual` 文本流只发给调用方，带 `show:"now"`、不带 cue，App 显示最终状态。取不到回 `{ok:false, error:"expired"}`。
- **补拉恢复**：`cc.history` 拿到带 `vis` 的行只画「📊」卡片，**不自动打开展示区**，点了才取，避免回到前台时展示区乱跳。

## 9. 分阶段计划

AI 编码时间单独列。编译装机和人测试是另一回事，单独列。

### 阶段 0：渲染器技术验证（约 30 分钟编码 ＋ 一次装机）

- App：分支上加 A2UI 包（钉 `exact: 0.14.0`），一个调试页渲染附录里的示例 JSON（卡片 ＋ 自定义 `Table`）。
- 验收（任一不过 → 改用自写渲染器，阶段 1 App 部分多约 1 小时）：
  1. Mac 和 iPhone 真机都能编过，应用白名单 不拦构建期插件；
  2. Swift 6 target 没有新的并发报错；
  3. App 体积增量 ＜ 5 MB【推断阈值】；
  4. 没注册 topic 的文本流不会让老代码出错。

**阶段 0 中途结果（2026-12-26，tommy 核实；Chris 10:54 指示暂缓，有空再继续）：**
- 验收 1 不过：官方 A2UI Swift 包（0.14.0）的构建期程序 `a2ui-manifest` 和传递依赖 `swift-json-schema-manifest` 都被 应用白名单 拦了，后面还排着 Yams 和构建插件 `A2UISchemaGenerator`。按 §10 第 1 条，**倾向改走 B：自写小渲染器**，协议不变。
- 验收 4 通过：LiveKit Swift SDK 收到没注册 topic 的文本流会安全丢弃，只在第一次记一条 warning，不抛错、不断连（`IncomingStreamManager.swift:157-164/258/289`）。老 App 收到 `cc.visual` 不会出问题。
- 验收 2、3 没测。App 仓库已恢复干净，切回 `feat/head-gesture-proto`。

### 阶段 1：表格 ＋ 卡片 ＋ 句级 show（服务端约 2～3 小时、App 约 3～4 小时）

- 服务端：
  - `core/visuals.py`（解析、编译、校验、`split_cues`）；
  - `BotCore.dispatch_visuals`，以及 `speak_reply` / `speak_text` 接入；
  - `SynthJob` 分段与 `cue_t`，`_gemini_tts_stream` 分段规划；
  - `closecrab/app/` 下的 `publish_visual_scene` / `publish_visual_cues`；
  - 影子 `vis` 字段、Firestore `visuals`、`cc.visual.get`，`cc.caps` 加 `visual1`；
  - `main.py build_system_prompt` 注入 §2.1；飞书表格降级；`deploy.sh` 加依赖。
- App：`CCVisualRules` / `CCVisualFeed` / `CCVisualClock`、iPhone 顶部面板、Mac 右栏、`CCTableView`、聊天流「📊」卡片、回看。
- 测试：
  - 服务端单测：解析（正常 / 半截 / 超限 / 坏表）、cue 切段与短段合并、编译产物过 SDK 校验、显示文字和念的文字各自干净。
  - 切批回归：同一段文字有没有 cue，总批数差别 ≤ cue 数。
  - App 离线单测：`CCVisualRules.state` 在播放、暂停、拖动、重播、打断、乱序到达下的结果。
- 验收：
  1. 语音问「三种方案对比一下」，表格比第一个字早出现，后面的 show 跟对应那句开头对齐，误差 ≤ 0.5 s（拿 App 诊断日志的时间戳对音频位置量）；
  2. 打断后画面冻结、不再变化；
  3. 重播时画面回到 0 秒状态再按序出现；
  4. 杀掉 App 再打开，补拉后能点开回看；
  5. 飞书里同一条回复显示成表格卡片；
  6. 连续 20 轮带表格的回复，块格式错误 ≤ 1 次。
- 编译装机：两端各一次，约 30～60 分钟；Chris 真机试用另算。

### 阶段 2：结构图 ＋ 高亮（服务端约 2 小时、App 约 2～3 小时）

- 服务端：受限 Mermaid 解析、grandalf 布局、`Diagram` 编译、`hl` / `unhl` cue；飞书用 `dot -Tpng` 出图。
- App：`CCDiagramView`（Canvas 画节点、折线边、箭头；高亮改填充色并轻微放大），表格行高亮。
- 测试：解析子集的正反例；布局不重叠（节点框两两不相交）；高亮状态随位置正确切换。
- 验收：讲「语音回复链路」时，节点按讲稿逐个亮起，误差 ≤ 0.5 s；20 个节点的图在 iPhone 竖屏上缩放后可读。

### 阶段 3（另行评估）

图表组件（折线 / 柱状，Swift Charts）、A2UI v0.9.1 输出用于 Gemini Enterprise 演示、增量解析配合边生成边念。

## 10. 风险与待定问题（2026-12-26 00:09 Chris 拍板：九条全按推荐）

| # | 问题 | 选项 | 推荐 |
|---|---|---|---|
| 1 | 渲染器 | A 官方 SwiftUI 渲染器 ＋ 自定义组件 ／ B 自写小渲染器 | **A，有条件**：阶段 0 四条验收全过才用，否则 B。协议不变 |
| 2 | A2UI 版本 | v1.0 ／ v0.9.1（GE 支持） | **v1.0**；要给 GE 演示时编译器加 v0.9.1 输出 |
| 3 | 句级同步做法 | A 在 cue 处强制切批（精确，多一点合成开销）／ B 不改切批，按批内字数比例插值（不改 TTS，误差可能有好几秒） | **A**；短段合并兜住 0 字节问题 |
| 4 | Mac 展示区 | A 跟步骤 inspector 共用右栏、分标签 ／ B 单开第四栏 | **A**；窄窗口不会再挤一栏 |
| 5 | 打断信号 | A 复用 `cc.reply.stop` ／ B `cc.visual` 自己发 `stop` | **A**；App 已经在处理它，少一个协议点 |
| 6 | prompt 注入范围 | A 只给开了 LiveKit 的 bot ／ B 所有 bot | **A**；其他 bot 没有展示区，省冷启动 token |
| 7 | 何时出图的主动性 | A 规则内直接画、探索时先问 ／ B 一律先问 ／ C 只在被要求时画 | **A**；阶段 1 后看日志调 |
| 8 | 打断后的画面 | A 冻结保留 ／ B 清空 | **A**；用户常常是看着图插话追问 |
| 9 | 依赖进 bot 环境 | A `a2ui-agent-sdk` ＋ grandalf 进 `deploy.sh` ／ B 只用 jsonschema 自己校验 | **A，可选导入**：装不上自动退回 B |

**其他风险**
- **格式错误率**：⟦⟧ 和 Mermaid 子集是新写法，模型可能写歪。服务端失败时一律降级成文字，不丢信息；错误率记进日志。
- **余量**：cue 多的长回复，多出来的批边界可能让开头几批欠载。看日志里的「TTS 欠载」，必要时限制前 30 个字内不切。
- **多端一致**：每台设备按自己的位置触发，跟现有的服务端播放状态对齐方式一样【推断】；直播模式的误差取决于校时质量。
- **SDK 变动**：Python SDK 和 Swift 包都在 0.x，都钉死版本，升级单独做。

## 附录 A：自定义 catalog（服务端校验用，已在 /tmp 用 SDK 跑通）

```json
{"$schema":"https://json-schema.org/draft/2020-12/schema",
 "catalogId":"https://github.com/yangwhale/CloseCrab/a2ui/canvas/v1","protocolVersion":"1.0","title":"CloseCrab canvas",
 "components":{
  "Table":{"type":"object","required":["component","columns","rows"],"properties":{
    "component":{"const":"Table"},"title":{"type":"string"},
    "columns":{"type":"array","items":{"type":"string"},"maxItems":8},
    "rows":{"type":"array","items":{"type":"array","items":{"type":"string"}},"maxItems":30},
    "highlight":{"$ref":"common_types.json#/$defs/DynamicStringList"}}},
  "Diagram":{"type":"object","required":["component","nodes","edges"],"properties":{
    "component":{"const":"Diagram"},"dir":{"enum":["LR","TD"]},
    "nodes":{"type":"array","maxItems":20,"items":{"type":"object","required":["id","label","x","y"],
      "properties":{"id":{"type":"string"},"label":{"type":"string"},"x":{"type":"number"},"y":{"type":"number"},
                    "w":{"type":"number"},"h":{"type":"number"}}}},
    "edges":{"type":"array","maxItems":40,"items":{"type":"object","required":["from","to"],
      "properties":{"from":{"type":"string"},"to":{"type":"string"},"label":{"type":"string"}}}},
    "highlight":{"$ref":"common_types.json#/$defs/DynamicStringList"}}}},
 "functions":{}}
```

`catalogId` 只是标识串，不需要能访问【已核实：v1.0 spec §createSurface「not a resolvable URI」】。实测时没写 `dir`，加上后要重跑校验。

## 附录 B：参考

- A2UI 协议 v1.0：https://a2ui.org/specification/v1.0-a2ui/
- A2UI 路线图与版本：https://a2ui.org/roadmap
- A2UI 源码（含 Swift / Python）：https://github.com/a2ui-project/a2ui
- LiveKit 文本流 / 数据包 / RPC：https://docs.livekit.io/home/client/data/
- Gemini Enterprise 的 A2UI 支持：https://docs.cloud.google.com/gemini/enterprise/docs/a2ui-agents/register-and-manage-an-a2ui-agent
- VoCa（讲稿字符位置挂画面动作）：arXiv 2610.04706
- grandalf：https://github.com/bdcht/grandalf
