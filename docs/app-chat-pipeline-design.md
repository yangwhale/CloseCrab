# App 聊天页消息流整体设计

2026-12-16 晚起草，同日按 Chris 18:57 / 18:58 的要求加固，经多轮独立评审（附录 A）。
**正本在 CloseCrab 仓库**（`docs/app-chat-pipeline-design.md`）：要改服务端，跨端契约也在这边维护（`docs/livekit-cross-end-contract.md`）。
App 仓库 `agent-starter-swift/docs/chat-pipeline-design.md` 只留一个链接。
路径约定：`.swift` 文件都在 App 仓库（[agent-starter-swift](https://github.com/yangwhale/agent-starter-swift)）；`channels/`、`voice/`、`core/` 开头的都在本仓库 `closecrab/` 下；`Tests/` 指 App 仓库的离线测试。

起因是 Chris 12-16 18:29 – 18:42 连着报的三个现象：

- 18:29：切出去再回来，聊天区整块黑，半天出不来（App 11c3f8d 已修量字那一半，见 §2.6）；
- 18:38：「消息上屏以后先往下蹲一下、自己消失了，之后再跟着你的回复一块冒出来」；
- 18:41：iPhone 上发完一条，键盘自己收回去了。

18:42：「不应该一点一点地 debug 和修，应该从头就把它设计好，完整地写正确。」
18:57：「你这也太草台班子了，得好好设计设计，免得一会儿修一个 bug，又触发另一个 bug。」「这怎么能靠猜呢……必须设计成稳定的，按编号来，把编号都对齐了。」「UI 是用户体验的关键，你得把它做稳定了，别一会儿上下漂，一会儿又看不见。」
19:09：「别人的消息，每发一条就得把全部重新计算一遍，那多费电？……一条就是一条，你刷以前的消息干什么？」

后两个现象的补丁**没有提交**，统一收进重写；11c3f8d 保留，在 R9 里收编。
三条铁律在 §0，推荐清单在 §5，服务端改动在 §5.1，实施步骤在 §6，拍板情况在 §9，评审记录在附录 A，实施记录在附录 B。

---

## 0. 三条铁律（先于一切）

下面所有设计都服从这三条。任何一个提交违反其中一条，评审直接打回。

### 0.1 铁律一：编号对齐

> Chris 12-16 18:57：「这怎么能靠猜呢，开玩笑呢。必须设计成稳定的，按编号来，把编号都对齐了。」

**规则**

1. 列表里出现的每一行，**从创建那一刻起**就有一个全局唯一、永不改变、永不复用的 id。
2. 这个 id 在 App 本地、服务端（影子、`cc.post` 回包、`cc.history`、`cc.line.*`、`lk.transcription`、飞书回显）、所有设备之间**是同一个字符串**，不换名、不加工。
3. 任何地方——App 和服务端都算——**不允许按文字、时间窗、前 N 个字、到达先后、「最后一条」去匹配**两条消息，或者把一个附属物挂到某一行上。
4. 一份数据引用的 id 本机还没有：先按 id 存着（「待挂」，§4.9），等那一行到了再挂上；**不挂到「最像的那一行」上**。
5. 同一行的多份数据（实时、补拉、旁路包）谁新谁旧，**只看服务端给的版本号**（按字段分组：正文 `trev`、表情 `rrev`；附件 / 引用 / 轮次 / 首次时间只写一次，§4.7），不看到达先后。
6. 显示顺序只看服务端给的不变序号 `oseq`（同号再比 id，§4.6），不看任何时钟。

**每种行的 id**

| 行 | id | 谁起 | 什么时候起 | 主体格式 |
|---|---|---|---|---|
| 我打的字（含带引用、带附件） | `cca-<cid>` | **App** | 按下发送那一刻 | `cid` ＝ 小写 UUIDv4（`CCAttachSender.newID`，已是） |
| 我按住说话 | `ccv-<clip>` | **App** | 松手发送那一刻（`CCVoiceNote.swift:461`） | `clip` ＝ 小写 UUIDv4（现在是大写 `UUID().uuidString`；新的改小写，老的原样保留） |
| bot 念出来的回复（每一段） | `ccr-<fid>` | 服务端 | 交给播放器 / 发给 App 之前 | `fid` ＝ `new_line_body()`：`<毫秒 hex>-<8 位随机 hex>`（S1） |
| bot 不念的回复 | `ccm-<b>` | 服务端 | 发出前 | 同上 |
| 提示行（别的 bot 的指令 / 回执 / 进度） | `ccn-<b>` | 服务端 | 发出前 | 同上 |
| 主人在飞书 / 语音助手 / inbox 说的话 | `ccu-<b>` | 服务端 | 发出前 | 同上 |
| bot 发的文件 | `ccf-<b>` | 服务端 | 发出前 | 同上 |

现在服务端起 id 的地方有七处，格式不一，有的同一毫秒会撞（fid 没有计数器；`_seg_id` 的计数器重启归零；还有一处拿 Python 对象地址兜底）：`channels/livekit.py:306`（`_seg_id`）、`:752`（`_reply` 的 fid）、`:289`（`ccv-{clip_id or id(line)}`）、`core/bot.py:466`、`voice/livekit_io.py:574`、`voice/zello_voice_sidecar.py:947`、`channels/feishu.py:1813`（转交飞书那一轮的合成消息 id）。全部收成一个 `new_line_body()`，并加守护测试禁止再出现 `int(time.time() * 1000):x` 这种写法（S1）。
字符集一律 `[A-Za-z0-9_-]`、总长 ≤ 64（`app_files.valid_id`），新格式最长 40 个字符。

**不是行、但挂在行上的东西**

| 东西 | 怎么挂 |
|---|---|
| 表情（我点的 / bot 回点的） | 行字段，按**行 id** 挂；带表情版本 `rrev`，旧的不覆盖新的 |
| 引用 | `CCQuoteRef.id` ＝ 被引那一行的 id；跳转只按 id 找（§4.9） |
| 步骤入口（「N 步 ›」） | 行字段 `turnLog` ＝ 服务端日志 id，随行一起到（`lk.transcription` 属性 `cc.log` / 影子 `log`）；没有就不画，**不按时间窗推** |
| 附件 | 行字段 `atts`，每个附件自己的 id，元数据带宽高（S2 要求占位一开始就是最终尺寸） |
| 回复音频、播放状态、播放控制 | 用 `fid`；行 id ＝ `"ccr-" + fid`，App 里只允许 `CCLineID.reply(fid:)` / `CCLineID.fid(of:)` 这一对函数换算。**没有 fid 的行不画播放控制**（不再把「最后一条 bot 行」当成正在播的那条） |
| 时间分隔行、同一人连发的合并、头像显隐 | 不是行：由上下邻居算出的「邻居描述」（照 Telegram [t14][t15]），存在行模型上；只有邻居变了的那一行重算（插入一条最多影响它下面那一行）；不作为滚动目标 |
| 「处理中」卡片 | 不是行：固定高度，放在滚动内容之外（输入栏上方），不进列表 |

**同一条消息在各处叫什么（id 流转）**

```
我在 iPhone 上打「hi」
  App（iPhone）  按下发送，生成 cid = 3f6c…（小写 UUID）
                 本机行 id（待发尾段）......................... cca-3f6c…
  ─ cc.post {cid: 3f6c…, text} ─────────────────────────────▶
  服务端         影子行，交 BotCore 之前同步写 Firestore（S8）.. cca-3f6c…（oseq / trev / ts，状态 received → submitted）
                 段 id（channels/livekit.py:1117）............. cca-3f6c…
                 BotCore msg.metadata["app_line"] ............ cca-3f6c…
                 Firestore 文档 bots/<bot>/app_chat/<房间>/lines/<文档 id> ... cca-3f6c…
  ◀─ 回包 {ok, id: cca-3f6c…, oseq, trev, ts}（S2）────────
  Mac / iPad     lk.transcription segment_id ＋ 属性 cc.oseq / cc.trev / cc.ts ... cca-3f6c…
  任意设备补拉   cc.history 行 id ............................ cca-3f6c…
  bot 回点表情   cc.line.react {id: cca-3f6c…, rrev} ........... cca-3f6c…
  别人引用它     CCQuoteRef.id ............................... cca-3f6c…

bot 回了一段（念出来）
  服务端         fid = 19c2a7b4e10-8d03f1aa（S1）
                 影子 / lk.transcription segment_id .......... ccr-19c2a7b4e10-8d03f1aa
                 lk.transcription 属性 cc.oseq / cc.trev / cc.ts / cc.log（S7）
                 cc.reply-audio / 播放状态 / 重播 ............. fid（＝ 行 id 去掉 ccr-）
  所有 App       行 id ....................................... ccr-19c2a7b4e10-8d03f1aa
```

**现有代码里所有「猜」，逐条删**

| # | 在哪 | 猜什么 | 怎么删 |
|---|---|---|---|
| G1 | App `CCChatSyncRules.swift:24, 148-152`（`appEchoWindow`） | 补拉行与本机行「同文 600 秒」视为同一条 | 打字走 `cc.post`（本机 id ＝ 服务端 id）后整段删；补拉按 id 合并 |
| G2 | App `CCReactionRules.swift:85-91`（`resolveMine`）、`CCBotReactionBook.swift:8, 29-32`、`CCChatSyncRules.swift:98-103`（`botReactionsOnMine` 取正文前 40 字）、`CCAttachSender.swift:100` | bot 回点表情按正文开头找本机那行 | 删 `resolveMine` 和 hint 参数；表情按 id 写进行，本机没有就进待挂 |
| G2s | 服务端 `channels/livekit.py:622`、`voice/app_react.py:25` | 给 App 发 `hint` 供它猜 | 新 App 不读；服务端在老 App 全部退场前**继续发**（老 App 本机打字是 UUID，没有 hint 就挂不上表情），退场后删（S4） |
| G3 | App `CCQuoteRules.swift:324-332`（`matchPrefix` 兜底） | 跳回原消息时按引用正文前 40 字找 | 只按 id；本机没有 ⇒ 小页显示引用快照，可选「去服务端取」（S5），取回的只在小页里显示 |
| G4 | App `CCTurnSteps.swift:498-527`（`assign` 的时间窗、`replyGrace`） | 回复属于哪一轮：窗口里最后一条 | 删时间窗，只认随行到达的 `turnLog` |
| G5 | App `ChatView.swift:97`、`CCChatHistory.swift:224` | 按 `date` 排序（三种时钟混用） | 按 `oseq`（§4.6） |
| G6 | App `ChatView.swift:47-98`：本机语音 `c-<clip>` 与服务端 `ccv-<clip>` 两个名字，靠 `CCHistoryAudioRules.isRemoteVoice` 过滤 | 同一段语音两个 id | 本机语音行 id 直接用 `ccv-<clip>`，删过滤 |
| G7 | SDK `Session.swift:336` 起 UUID ↔ 服务端 `cca-<流 id>`（`channels/livekit.py:791`） | 打字两个 id | 不再用 `Session.send` 发聊天；不再用 SDK 默认的 `TranscriptionStreamReceiver`（§4.7） |
| G8 | App `ChatView.swift:956-984`、`CCPlaySync.swift:278-280` | 没有 fid 的 bot 行，「最后一条」就当成正在播的那条 | 只有带 fid 的行画播放控制 |
| G9 | App `CCChatSync.swift:70-71` | 正在补拉时新的触发直接丢弃（等于赌「刚才那次够了」） | 合并成「跑完再补跑一次」 |

删完以后由守护测试（R15）扫源码，下列符号出现即失败：`resolveMine`、`appEchoWindow`、`matchPrefix`、`replyGrace`、`isRemoteVoice`、`botReactionsOnMine`，以及 App 里挂在行数上的 `.ccAnimation(…rows.count)`。

**老数据怎么办**

迁移前本机存下的打字行是 SDK 的 UUID，服务端影子里同一条叫 `cca-<流 id>`，两者之间**没有任何确定的对应关系**——要合并只能靠猜，这条路不走。做法（R11，跟仓库一起在第 3 步上，**不破坏老数据**）：

1. 新仓库写进**新文件**（`chat-v2/<房间>.json`），老的 `chat-history/<房间>.json` 一个字节不动——开关切回老界面就是原样，随时可以回退；
2. 第一次进房间，用 `cc.history {mode: "latest"}` 按 `oseq` 往回翻页（S9）拉最近 200 条，**拉全了**（够 200 条或翻到头）才把新仓库标成可用；拉不全（离线、服务端老）就继续显示老记录、只读，稍后重试；
3. 本机待发 / 发送失败的行、没发出去的录音、影子里没有的录音，从老文件和发件箱带进新仓库的待发尾段（§4.6）；
4. 新仓库的补拉游标从第 2 步那次拉取的 `head_seq` 开始（S9），老游标不用；
5. 指向老 UUID 的引用永远跳不回原消息，点了只显示引用快照。

代价（拍板点 7）：影子是 12-10 才建的（CloseCrab 54a2e94），**12-10 之前、只存在本机的记录在新界面里看不到**（老文件还在，切回老界面能看）；老引用跳不回去。

### 0.2 铁律二：界面稳定性验收标准

> Chris 12-16 18:57：「UI 是用户体验的关键，你得把它做稳定了，别一会儿上下漂，一会儿又看不见。」

每一条都硬性、可测，都在 §7.2 有对应用例。重写完成的定义：**新代码上全部条款通过；U1、U2、U5、U11 在 11c3f8d 之前的旧代码（73eb623）上能稳定失败**（证明测得到问题）。

术语：**贴底**——离底 ≤ 1pt；**往上翻着**——其余情况。**锚定行**——贴底时是最后一行（看它的底边），往上翻着时是视口里最上面那一行（看它的顶边）。**静止期**——没有手指在屏幕上、没有惯性滚动、没有程序发起的跳转。

| 条 | 标准（量化） | 用例 |
|---|---|---|
| **S1 不漂** | 静止期内（以及静止期里发生的单个事件期间），锚定行的屏幕位置帧间变化 ≤ 0.5pt；已上屏的任何一行都不允许离开视口再回来；新行出现时，贴底状态下其余行只允许整体上移。容器尺寸变化（键盘弹收、引用条 / 附件托盘 / 输入框行数变化、转屏、拖窗口）单列：贴底时最后一行底边始终贴着输入栏顶边，过程无空白帧 | U1、U2、U3、U14 |
| **S2 行高只随内容变** | 行高只在这三种情况下变：文字变长（`trev` 变大）、表情胶囊出现 / 消失、附件从无到有（占位按元数据宽高一开始就是最终尺寸）。发送中 → 已送达 → 未确认 → 失败、播放 / 暂停 / 待播、选中 / 取消选中，行高变化 = 0pt。播放控制那一排固定高度；时间分隔只在邻居真的变了时出现 / 消失 | U3、U4 |
| **S3 不做整区动画** | 快照一律 `animatingDifferences: false`；SwiftUI 里没有挂在行数或整组数据上的隐式动画；新行直接出现。只允许局部动画：表情胶囊缩放、跟随键盘的平移 | R15 守护 ＋ U1 |
| **S4 不黑** | 进房间、切标签页、切房间、退后台再回来：从触发到「视口与已渲染行相交、且锚定行在应在位置」的那一帧 ≤ 150 ms（量字缓存热）/ ≤ 300 ms（冷启动后第一次），真机 iPhone 15 级别、200 条本地记录；任何时刻视口都与内容相交 | U5、U6 |
| **S5 不跳** | 往上翻着时：新消息到达、回复变长、回执到达，锚定行位置变化 ≤ 1pt，并出现「↓ N 条新消息」；只有本来贴底才自动贴底。自己发送例外：一律回到底部、切回贴底状态 | U7、U8 |
| **S6 中间插入不跳** | 断线后补拉把行插到中间：往上翻着时锚定行变化 ≤ 1pt；贴底时最后一行底边不动 | U9a、U9b |
| **S7 跳回原消息** | 点引用块：原消息 400 ms 内滚到视口中间并闪一下，之后状态是「往上翻着」（下一条新消息不把人拽走）；本机没有就弹小页，列表不动 | U10 |
| **S8 键盘不收** | 发送后输入框仍是第一响应者；引用条、附件托盘、失败提示出现或消失时，输入框是同一个视图实例、光标位置不变、已打的字不丢 | U11、U12 |
| **S9 键盘只在人要收时收** | 往下拖列表就收（一拖即收，不跟手，见 §4.5）；点聊天区背景（不是气泡、头像、按钮）收；程序滚动不收 | U13 |
| **S10 发送即上屏** | 回车 / 发送键的处理函数里**同步**把行写进仓库并清空输入框；新行出现在紧接着的那一次渲染提交里 | U1 |
| **S11 一条就是一条**（铁律三） | 200 条时收到 1 条新消息：被创建或重新配置的格子 ≤ 2（新行、邻居描述变了的那一行），被重新求值的行视图 ≤ 2、量字缓存未命中 ≤ 1（G8 删掉之后不再有「最新一条」这种随新消息转移的全局标记）；一行的状态变化 / 表情 / 文字变长：被重新求值的行 = 1、其余 0。主线程上处理这一条消息的 CPU 时间 ≤ 4 ms（真机）。计数由 App 内探针读，不用 `XCTOSSignpostMetric`（它只量区间时长） | U15 |

### 0.3 铁律三：增量更新，一条就是一条

> Chris 12-16 19:09：「别人的消息，每发一条就得把全部重新计算一遍，那多费电？没有这么干的。一条就是一条，你刷以前的消息干什么？」

现状（`ChatView.swift:47-98`）每次 `body` 求值都把七个来源现拼一遍、整列排序，任何一处变化（新消息、回执、播放进度、表情）都让 200 行全部重新求值。这是重写要删掉的**头号对象**。

1. **数据层**：`CCChatStore` 按 id 增量插入 / 更新，对外只暴露两样东西：有序的 id 数组（只在插入时变）和每行一个独立的可观察对象（`@Observable final class CCRowModel`）。改一行只改那个对象，id 数组不动；不做整份数组替换。
2. **视图层**：列表快照里只有行 id（§4.3），每个格子的 `UIHostingConfiguration` 装行视图；已有行变化只重新配置那一格（§4.3 两层模型）。注意 Element X 只提供了结构上的先例——它每次更新会把全部条目重建一遍、给每个已有行重新赋值，所有已建出来的格子都会收到通知（`TimelineViewModel.swift:908-971`），**不能当「≤ 2 行」的先例**；我们的「≤ 2」来自 Telegram 的邻居描述 [t14]。光写「行只读自己的模型」挡不住整列重算——现在每一行都是 `ChatView` 的方法、带闭包参数（`ChatView.swift:633-646`），还直接读全局可观察状态（`slot.attach.state` `:478`、`slot.playback` `:639`、`CCBotReactionBook.shared` `:664`），`CCBubbleText` 也存闭包（`CCBubbleText.swift:255-258`）；闭包不能比较，id 数组一变，所有已建出来的行都会被当成参数变了。所以硬性约束（R15 守护测试检查）：
   - `CCRowView` 的入参只允许三样：控制器提交的显示状态 `CCRowLook`（**不是**仓库里的 `CCRowModel`——直接观察数据模型的话数据一变格子就自己重绘，绕过控制器的批次和锚点补偿）、可比较的纯值（宽度上限、字号、是否宽屏）、放在环境里的一个身份稳定的动作对象（引用、表情、重发、播放都经它，参数是行 id）；
   - 行的子树里禁止读 `@Environment(CCRoomSlot.self)` 和任何 `.shared` 单例；「正在播哪段」「选中了谁」做成行模型字段，由仓库只在变化的那一两行上改（播放切换不是新消息，不计入 S11 的「来一条」）；
   - 仓库里按 id 找行模型的字典标 `@ObservationIgnored`；「↓ N 条」、贴底判定放在列表控制器里，不进行视图。
3. **测量**：量字缓存键 ＝（行 id，`trev`，样式键，提议宽）——样式键保留 11c3f8d 的字号 / 行距 / markdown（提示行和引用块用另一套样式量同一段字，不能撞键）；「重新量」的口径是**缓存未命中**，不是 `sizeThatFits` 被调的次数（一次布局里它会按好几个提议宽被调）。
4. **耗电**：一条消息到达只做 O(1) 的字典更新 ＋ 一次二分插入，不排序、不遍历；本地落盘合并成至多每秒一次 ＋ 退后台时一次（现在每次变化都整份编码写盘，`CCChatHistory.swift:224-233`）；不在后台刷新界面。
5. **验收**：S11。测试构建里行视图 `body` 和量字器缓存未命中各一个计数器，由 App 内探针汇总，UI 测试读结论断言；真机用 Instruments 的 Time Profiler 和 Energy Log 看一条消息到达的 CPU 时间和能耗等级，记进实施记录。

### 0.4 冻结

重写期间（`feat/chat-pipeline` 合回 main 之前）App 冻结新功能：新需求记进附录 B 的待办，不往 main 上加。只有线上事故级修复例外，且同步合进 feature 分支。

---

## 1. 一句话

**每房间一个消息仓库（`CCChatStore`），所有入口——本机发送、服务端实时推送、断线补拉、旁路数据包——都写进它，界面只读它。
每条消息从生到死只有一个 id（§0.1）：本机发的由本机起，服务端原样用；列表按这个 id 原地更新，从不先删再插；已上屏的行之间先后永不改变（§4.6）；来一条只动一行（§0.3）。**

列表和输入框在这个前提下各自收紧成一套明确的规则（§4.3、§4.5），配一套能反复跑的界面回归（§7）。

---

## 2. 现状

### 2.1 一条消息现在要经过哪些地方

```
             本机                                              服务端（CloseCrab channels/livekit.py）
 ┌───────────────────────────────┐
 │ 打字（不带引用/附件）          │── lk.chat 字节流 ────────────▶ seg = cca-<流 id>（:791） → 影子 app_chat
 │   Session.send → SDK 起 UUID   │      （没有回包）                → 发给「除发送方外」的设备（:351-372）
 │   写完后本地回环一条（UUID）   │
 ├───────────────────────────────┤
 │ 打字带引用 / 带附件            │── cc.post RPC（cid）─────────▶ seg = cca-<cid>（:1117），回包 {ok,id}
 │   CCAttachSender 先记一行      │
 │   cca-<cid>（:329-333）        │
 ├───────────────────────────────┤
 │ 按住说话                       │── cc.voice 字节流（clip id）──▶ seg = ccv-<clip id>，转写回 cc.voice.transcript
 │   CCVoiceClips 本机一条 c-<id> │
 └───────────────────────────────┘
                                   ◀── lk.transcription ─────── bot 回复 ccr-<fid>（流式）、提示 ccn-、
                                                                 飞书同步 ccu-、别的设备 cca-/ccv-、文件 ccf-
                                   ◀── cc.line.atts / cc.line.quote / cc.line.react / cc.reply.meta（旁路数据包，按段 id 挂）
                                   ◀── cc.history RPC（按 seq 补拉影子行）
```

本机这边，这些东西落在**七个**地方：

| 存放处 | 装什么 | 可观察 | 文件 |
|---|---|---|---|
| `Session.messages`（LiveKit SDK） | 本次连接收到的 `lk.transcription` ＋ 本机打字的回环 | 是（ObservableObject） | SDK `Agent/Session.swift:98-99` |
| `CCChatHistory` | 本地 JSON，每房间留 200 条 | **否** | `CCChatHistory.swift:163, 198-235` |
| `CCChatSync` | 补拉（`cc.history`），并进 `CCChatHistory`，靠 `revision` 计数通知 | 计数 | `CCChatSync.swift` |
| `CCAttachSender` | 带附件 / 带引用的发件箱和发送状态 | 计数 | `CCAttachSender.swift:312-337` |
| `CCVoiceClips` | 本机录的语音 | 是 | `CCVoiceClips.swift` |
| `CCFileStore.lineAtts` / `CCQuoteBook` / `CCBotReactionBook` | 三张旁表：附件元数据、引用、bot 回点的表情 | 各自 | `CCFileStore.swift:34-59`、`CCQuoteBook.swift:24`、`CCBotReactionBook.swift:29` |
| `CCBotStatus` | 「处理中」卡片、每轮的步骤引用 | 是 | `CCBotStatus.swift` |

界面在 `ChatView.body` 里**每次重算都现拼一遍**（`ChatView.swift:47-98`）：
`Session.messages` 转成行 → 盖到 `CCChatHistory` 上 → 补上三张旁表的字段 → 滤掉本机已有语音的转写 → 跟本机语音混在一起 → 按 `date` 排序。
同时 `onChange(of: recordKey)` 又把实时行写回 `CCChatHistory`（`ChatView.swift:223`）。

### 2.2 问题一：本机打的字有两个 id

打字不带引用时走 `Session.send(text:)`。SDK 给它起一个 UUID（SDK `Session.swift:336`），本地回环那条用这个 UUID（SDK `TextMessageSender.swift:43-51`）。
服务端收到的是字节流，拿**流 id** 起段 id `cca-<流 id>`（`channels/livekit.py:791`），记进影子。两边对不上。

现在靠两处「猜」把它们对上：

- 补拉时：影子里 `source == app` 的一行，只要本地 600 秒内有一句**文字相同**的「我」说的话，就当成同一条跳过（`CCChatSyncRules.swift:24, 148-152`）；
- bot 回点表情（`<react/>`）挂在 `cca-<流 id>` 上，本机按正文前 40 个字去找自己那行（`CCBotReactionBook.swift:8`、`CCChatSync.swift` 里 `botReactionsOnMine`）。

Chris 18:38 正在连发「hi」测试——十分钟内几条同样的「hi」，按文字根本分不清谁是谁。另一台设备同时段发的同一句会被当成本机的吞掉。

带引用 / 带附件 / 按住说话三条路已经是本机起 id、服务端原样用（`cca-<cid>`、`ccv-<clip id>`），只有最常用的这条不是。

### 2.3 问题二：本机打字没有回执，也没有发送状态

`lk.chat` 是单向字节流，服务端不回包。气泡要等 `sendText` 把字写完才出现（SDK `TextMessageSender.swift:41-51`）——不是按下就出现。
写失败只设 `session.error`，气泡上看不出来；带附件那条路有「发送中转圈 / 红色感叹号重发」，打字没有。

### 2.4 问题三：三种时钟混着排

排序键是 `date`（`ChatView.swift:97`、`CCChatHistory.swift:229`）：

- 本机发的：设备时钟（SDK `Session.swift:336`、`CCAttachSender.swift:324`）；
- 实时推来的：服务端写进流头的时间戳（SDK `TranscriptionStreamReceiver.swift:157`）；
- 补拉来的：影子的 `ts`。

设备时钟跟服务端差几秒，本机一条和 bot 的回复就可能换位置；补拉进来的同一条（另一个 id）又按另一个时间插。影子本身有一个单调的 `seq`（`app_chat_shadow.py:39-40`），实时那条路拿不到。

### 2.5 问题四：列表的位置有三方在抢

`ChatView.swift:129-220`：

1. `.defaultScrollAnchor(.bottom)`——内容变高时保持离底距离；
2. `onChange(of: rows.last?.id)` 里**当场** `scrollTo(最后一行)`——那一刻新行还没被 `LazyVStack` 建出来，位置和高度是估的；
3. 整个聊天区挂着 `.ccAnimation(.default, value: rows.count)`——行数一变，上面两件事连同 LazyVStack 按估计挪内容，全都包进同一段默认动画。

再叠上发送时收键盘（§2.7）：聊天区底边跟着键盘一起往下走。18:38 的「先蹲一下、消失、跟回复一起冒出来」最可能就是这几样叠在一起：
新气泡被滚到视口外面（输入栏后面），直到下一次 `rows.last` 变——bot 回复到了——才重新滚回来。
这一点在 Linux 上验证不了，**只是根据代码推的**；§7 的回归脚本第一条就是录它。

### 2.6 问题五：行高在布局里同步量

气泡正文是 `UITextView` / `NSTextView`（`CCBubbleText.swift`），尺寸在 SwiftUI 布局时同步排版量出来。
11c3f8d 之前每个气泡自己一份缓存，探最窄还真按 1pt 排（每个字一行）：jarvis 最近 200 条全建一遍要排约 7.2 万个行片段（`Tests/CCTextMeasureBench.swift`），这是 18:29 黑屏的主要嫌疑。
11c3f8d 改成全 app 一个量字器、按「原文 ＋ 样式 ＋ 提议宽」缓存，第二次进来不再排版。
剩下的问题：列表到底建多少行、每行估多高，仍然交给 LazyVStack 自己估，我们控制不了。

### 2.7 问题六：发送时主动收键盘

iPhone / iPad 的四条发送路径最后都调 `setTyping(false)`（`ChatInputView.swift:286, 298, 309, 315`），把输入框的焦点和 UIKit 第一响应者一起撤掉。
这一行是 LiveKit 模板代码里带来的（9cf6dd1 时就有 `keyboardFocus = false`），后来加附件、加引用时照抄了。
聊天列表上也没有「往下拖收键盘」（没有 `.scrollDismissesKeyboard`）；收键盘只剩「点聊天区空白」一处（`AppView.swift:128-131`）。
Mac 的输入框（`CCMacChatLayout.swift:658-673`）发送时不撤焦点，没有这个问题。

### 2.8 问题七：没有界面级回归

工程里没有 UI 测试 target（`project.pbxproj` 里没有 XCTest）。42 个离线测试文件全是纯逻辑。
列表滚动、键盘、气泡出现消失这类问题，每次只能靠 Chris 用手机碰出来。

---

## 3. 借鉴开源聊天客户端

> Chris 12-16：「别闭门造车。」「Telegram 是做得最好的。」——研究以 Telegram-iOS 为主要参照、挖最深；Signal-iOS、Element X iOS（Matrix Rust SDK 的 timeline）、Mattermost mobile、Stream Chat、exyte/Chat 只做对照，挑 Telegram 没覆盖的点或更简单的做法。
> **Telegram-iOS 是 GPL：只学设计，不抄代码。** 下面只描述机制，实现全部自己写。

读的版本（路径从各仓库根算起，Telegram 省略 `submodules/` 前缀）：Telegram-iOS `4334a025`、Signal-iOS `6303e7f2`、element-x-ios `a3d05648`、matrix-rust-sdk `63450823`、mattermost-mobile `efb21cf3`、stream-chat-swiftui `0ee4ebfd`、stream-chat-swift `5693c103`、exyte/Chat `a1191692`。

一个先说清的事实：Telegram 这个版本的聊天列表已经默认换成一个从零写的 UIKit 虚拟列表（CoreList，`CoreVirtualListView`），老的 `Display/ListView` 只在部分非倒置列表上保留；两者都按消息的 `stableId` 做键 [t0]。

### 3.1 Telegram-iOS（主参照）

**消息编号与同步**

- **两层身份**：发送时消息先进本地命名空间（`Local=1`，服务端是 `Cloud=0`），带一个客户端生成的 64 位 `randomId` [t1]；Postbox 另给每条消息一个自增的 `stableId`，消息内容或 id 变化（包括 Local → Cloud）时**沿用同一个 `stableId`、只把 `stableVersion` 加 1**，界面按 `stableId` 做 diff，所以换 id 表现为原地更新 [t2]。
- **回执**：服务端回 `updateMessageID(id, randomId)`，按 `randomId` 找到本地那条，改写成服务端 id 和服务端时间 [t3]；如果这个会话的序号还没追到这次发送之前，就**先保留本地 id 和原位置**，等缺口补齐再换（`DeferredCloudIdMessageAttribute`）[t4]。
- **排序与本地回显位置**：排序键是（时间戳，命名空间，id）[t5]；本地回显的时间戳取 `max(服务端时间, 本会话最新一条云端消息的时间)`，保证待发消息在底部 [t6]；回执改了时间戳后，把它后面还没发出去的消息一起推到这个时间，保住自己几条之间的先后 [t7]——相对别人的消息，这一行仍可能挪位（由 `stableId` 保证是移动不是重建）。
- **缺口检测与补拉**：每条更新带一个序号区间 `(end, count)`，三种判断：本地已到 `end` ⇒ 已应用、丢弃（去重就在这一步）；正好接上 ⇒ 应用；否则是缺口，后面同类更新排队 [t8]；有缺口先等 2 秒（这期间到的推送可能把洞补上），超时就 `getDifference` 补拉 [t9]，补拉结果在一个数据库事务里重放 [t10]。
- **被杀后重发**：未发送消息的 id 持久化在 `unsentTable`，启动时自动交给发送管理器重发，用同一个 `randomId`，服务端去重 [t11]。

**列表增量更新**

- **数据流**：一次数据变化 → 按 `stableId` 算 delete / insert / update 三组 → 转成列表事务 [t12]；事务**串行**，同一时刻只执行一个 [t13]。
- **来一条新消息动几行**：新建一个节点；邻居只有在它们看到的「邻居描述」（日期头 id、气泡合并指纹）变了时才重新布局——源码注释写明这套机制取代了旧的「插入 / 删除邻接扫描」[t14]；气泡合并、日期头、头像位置都由上下邻居算出 [t15]。宽度变了所有可见节点重排 [t14]。
- **高度**：在后台队列异步算布局、回主线程应用 [t16]；高度存在节点自己身上，没有单独的高度表 [t17]；文字排版有缓存，约束尺寸、字符串等参数全相同才复用 [t18]；没建出来的行用估高 [t19]。
- **锚点保持**：视口**上方**的行变高，就把它上面的行往上推，屏幕上看到的内容不动 [t20]；补历史时「钉住一行」：记下它原来的位置，事务后把所有行平移回去 [t21]；正在变长的消息「朝顶边长、屏幕不动」[t22]。
- **在底部 vs 往上翻**：偏移 ≤ 0 算在底部；只有在底部才自动标已读；离底 ≥ 40pt 显示「新消息」按钮，未读数节流 0.2 秒 [t23]。

**键盘与输入框**

- 键盘高度对倒置列表是 top inset；inset 变化时先把内容平移「新 inset − 旧 inset」，再用**跟键盘同一条曲线**做动画；手指正在拖列表时不做这个补偿，避免位移翻倍 [t24]。
- 输入框长高：合并成一次整页布局，列表 inset 跟着同一次布局走 [t25]。
- **发送不收键盘**：清空输入框不是立刻做的，而是等**包含这条新消息的列表事务**到达时一起做——清空文字、重新布局、列表插入在同一个事务里 [t26]。唯一例外是跟 AI agent 的对话，发完收键盘（注释：回答很长，把屏幕让给回答）[t26]。

**省电**

- 只有前台、本页可见、没被别的页面盖住时才标已读；页面消失时停止 [t27]；
- 预加载区平时很小，转场结束后才扩大 [t28]；
- 列表的显示链路只在有动画时运行 [t29]；每个节点有可见度，不可见就停掉贴纸等动画 [t30]；
- 数据库每个事务只给每个视图发一次更新 [t31]，计数类上报攒 1 秒批量处理 [t32]。

### 3.2 其他几家：只挑 Telegram 没覆盖的、或更简单的

| 家 | 值得拿的点 | 出处 |
|---|---|---|
| **Element X iOS**（SwiftUI 应用，最接近我们） | **SwiftUI 应用里的消息列表用的是 `UITableView` ＋ diffable data source，格子用 `UIHostingConfiguration` 装 SwiftUI 视图**，不是 SwiftUI List / LazyVStack；快照里只放稳定 id，已有行复用同一个可观察的行状态对象、就地改属性；只有新增 id 才插行。但它每次更新都重建全部条目、给每个已有行重新赋值，**不是逐行增量** | [e1] |
| Element X | 稳定 id：SDK 给每个时间线条目一个永不复用的 `TimelineUniqueId`，本地回显变成服务端事件时**沿用同一个 id** | [e2] |
| Element X | 实时时间线上用户正在拖动时**暂缓应用快照**（只记一个「有待更新」标记），停下来一次性应用——注释原话是拖动中插入会让往回翻页跳动；非实时时间线连惯性滚动也暂缓 | [e3] |
| Element X | 输入框放在 SwiftUI 的 `.safeAreaInset(edge: .bottom)` 里，列表 frame 跟着变；刻意不用 `UITableViewController`（它自带的键盘处理和 SwiftUI 冲突）；`keyboardDismissMode = .onDrag` | [e4] |
| Element X | SDK 把变化打成批次推给 UI（无延迟、有多少收多少一起打包）；iOS 端 FIFO、同时只处理一批，diff 在主线程之外算 | [e5] |
| **Signal-iOS** | 唯一的**正向**列表：`UICollectionView` ＋ 自定义布局；排序键是本机插入时的行号，**已显示的行永远不因服务端确认而挪位** | [s1][s2] |
| Signal | 正向列表的锚点：补历史时记下可见行，更新前后同一行的 y 差经 `contentOffsetAdjustment` 补回；输入框 / 键盘：`contentInset.bottom` ＝ 底栏高度，原来在底部就回到底部，不在底部就按 inset 变化量平移，用户正在拖时不干预 | [s3][s4] |
| Signal | 合并更新：数据库变化只排一个加载请求，防抖、同一时间只跑一个，期间的请求并进下一次；键盘动画、格子动画、右键菜单进行中先不落地 | [s5] |
| **Mattermost** | 本地回显：临时 id `用户id:时间戳`，**回执后删旧行、按真 id 新建**（列表 key 变、重新挂载）——这正是我们要避免的做法 | [m1] |
| Mattermost | 可靠 websocket 带 `seq`，对不上就重连；重连后用「上次全量同步时间」做 `since` 补拉；后台 15 秒后断开所有连接 | [m2][m3] |
| **Stream** | UIKit 版：高度缓存 `[消息 id: 高度]` 只作为**估高**用（真实高度自适应）；页面不在窗口里时跳过动画直接重载；新消息在用户看不见底部时先攒着不插 | [st1][st2] |
| Stream | SwiftUI 版：`ForEach` ＋ 整组替换，消息每多 200 条换一次列表 id、整列重建——**反例**，说明纯 SwiftUI 列表在他们手里也没做到增量 | [st3] |
| **exyte** | 后台算 diff，内容变但高度不变的行用 `reconfigureRows`，高度会变的用 `reloadRows` | [x1] |

### 3.3 对照表：每家怎么做、我们抄哪种、为什么

| 问题 | Telegram | Signal | Element X | Mattermost | Stream / exyte | **我们** | 为什么 |
|---|---|---|---|---|---|---|---|
| 本地 id → 服务端 id | 双层：`randomId` ＋ `stableId`，换 id 不换界面身份 | 客户端 UUID 一直用 | `TimelineUniqueId` 沿用 | 删旧建新（key 变） | 客户端 UUID 一直用 | **客户端 cid 就是最终 id**（`cca-<cid>`），服务端原样用 | 服务端是我们自己的，直接让服务端用客户端 id，比 Telegram 的「双层 + 换号」少一层；效果等同 `stableId` 不变 |
| 序号 / 补拉 | pts 区间、缺口等 2 秒再 `getDifference` | — | sync token ＋ 事件缓存去重、缺口标记 | websocket `seq` ＋ `since` 时间 | — | **影子 `seq` 当游标，重连 / 回前台 / bot 进房间时补拉；`oseq` 排序** | 单服务端、单房间，一个递增 seq 够用；Telegram 那套为上亿会话、多数据中心设计（规则文档 2866 行），不需要 |
| 本地回显位置 | 时间戳 `max(服务端时间, 最新云端)`，回执后可能挪 | 插入行号，永不挪 | 本地区在最后，远端回显到了可能跳 | 回执后按服务端时间重排 | 回执后可能挪 | **待发尾段压底；回执后若已有更新的行在下面就留在原处（不挪）** | Chris 的硬要求是「不漂」，取 Signal 的「已显示永不挪」，比 Telegram 更严 |
| 列表组件 | 自研 UIKit 虚拟列表 | `UICollectionView` | `UITableView` ＋ diffable ＋ `UIHostingConfiguration` | FlatList（倒置） | UIKit `UITableView` / SwiftUI `ForEach` | **`UICollectionView` ＋ diffable ＋ `UIHostingConfiguration`（Element X 的结构），正向（Signal 的方向）** | 原稿的方案 A（纯 SwiftUI `LazyVStack`）三轮评审都卡在「锚点靠 SwiftUI 未写明的行为」；五家里没有一家用 SwiftUI 懒列表做稳定的消息时间线，连 SwiftUI 应用 Element X 都退回 UIKit 列表。正向不倒置：12-16 才因为倒置导致长按预览颠倒换成正向（App 仓库 `docs/quote-design.md` §11） |
| 来一条动几行 | 新节点 ＋ 邻居描述变了的邻居 | 新行 ＋ 分组变了的邻居（`reloadItems`） | 新行；但每次全部条目重新赋值（O(n)） | 新行 ＋ 相邻（memo 依赖前后条） | 新行 ＋ 手动刷上一行 | **新行 ＋ 邻居描述变了的那一行，≤ 2**；变了的行只 `reconfigureItems` 那一格 | Telegram 的「邻居描述」最精确；`reconfigure` 不重建格子（exyte 的分流 [x1]） |
| 高度缓存 | 节点上 ＋ 文字排版缓存（参数全同才复用） | 每次加载后台重量 | 自适应，无缓存 | 自适应，无缓存 | Stream：按 id 存估高 | **11c3f8d 的排版缓存（原文 ＋ 样式 ＋ 宽度）＋ 按 id 存估高** | 排版缓存＝ Telegram 的思路；估高按 id ＝ Stream，用来让没建出来的行位置更准 |
| 补历史 / 上方变高 | 钉住一行、上方变高往上推 | `contentOffsetAdjustment` | 倒置天然不跳；正向时记录再修正 | `maintainVisibleContentPosition` | exyte：记录可见行再改偏移 | **Signal 的 `contentOffsetAdjustment`：事务前记下锚定行，事务后按差值补，同一次布局内完成** | UIKit 给了同一帧内补偏移的手段，SwiftUI 没有——这是换 UIKit 列表的主因 |
| 键盘 inset | 平移 ＋ 键盘同款曲线，拖动中不补 | 底栏钉键盘、`contentInset.bottom` 联动，拖动中不补 | SwiftUI 安全区挤列表 frame（倒置列表才行） | `keyboard-controller` 驱动 | 约束 / 安全区 | **Signal 的做法：列表铺满，`contentInset.bottom` ＝ 键盘 ＋ 输入栏，同一个动画块（键盘的曲线）里改 inset 和偏移，拖动中不补** | Element X 靠倒置列表天然贴底，我们是正向的，只能照 Signal 改 inset |
| 发送后键盘 | 不收；清空输入框和列表插入同一事务 | 不收 | 不收 | 不收 | 不收 | **不收；同步写仓库 ＋ 清空输入框，与插入在同一个主线程回合** | 跟 Telegram 同一个思路；我们的回显是本机同步生成的，天然在同一回合 |
| 收键盘 | 系统 | `.interactive`（底栏钉 `keyboardLayoutGuide`） | `.onDrag` | 库驱动 | — | **`.onDrag`** | 与 Element X 同：SwiftUI 宿主里 interactive 要把输入栏改 UIKit，超出范围 |
| 省电 | 显示链路只在动画时跑；不可见停动画；事务合并 | 防抖加载；动画中不落地 | 拖动中暂缓快照（实时时间线）；批处理 | 后台 15 秒断连 | 不在窗口里不做动画 | **仓库更新按主线程回合合并；拖动 / 惯性中只记「有待更新」，停下一次应用（Element X）；页面不可见只更新数据、不应用快照，回来时无动画应用一次（Stream）；无动画时不跑任何显示链路 / 计时器（Telegram）** | 都是成熟做法，组合起来覆盖「后台」「不可见」「滚动中」三种情形 |

### 3.4 跟 Telegram 不一样的地方，为什么不照抄

- **不做 pts / getDifference 那套同步**：我们一个 bot 一个房间、一个服务端进程，影子的递增 seq ＋ 重连补拉就够；Telegram 的同步规则文档两千多行，为多数据中心和上亿会话设计。
- **不做「本地 id → 服务端 id」换号**：服务端是我们自己的，直接用客户端 id，省掉 `randomId` 映射和 `DeferredCloudId` 状态。
- **不倒置列表**：Telegram、Element X、Stream、exyte 都倒置；我们 12-16 刚因为倒置让系统长按预览、浮层坐标颠倒而换成正向。正向的锚点问题按 Signal 的办法解决。
- **不自研虚拟列表**：Telegram 的列表在 AsyncDisplayKit 体系下自己管节点高度、显示链路和图层变换；我们规模小、界面是 SwiftUI，用系统的 `UICollectionView` ＋ `UIHostingConfiguration`（Element X 的组合）就能拿到同一帧内补偏移的能力。
- **回执后不挪位**：Telegram 回执后按服务端时间排、相对别人的消息可能挪；Chris 要求「不漂」，取 Signal 的做法（已显示永不挪）。
- **不在后台线程算布局**：Telegram 后台算布局；我们的量字器是 TextKit 1、单线程用，加上 11c3f8d 的缓存，主线程每条消息只量一行，先不引入多线程（第 0 步实测再定）。

出处（本节）：

- [t0] Telegram `TelegramUI/Sources/CLAUDE.md:11-23`；`docs/chat/corelist-chat-history-backend.md:9-15`
- [t1] `TelegramCore/Sources/SyncCore/SyncCore_Namespaces.swift:6-7`；`TelegramCore/Sources/PendingMessages/EnqueueMessage.swift:1044-1056, 1206`
- [t2] `Postbox/Sources/MessageHistoryTable.swift:1341, 2106-2110`；`TelegramUI/Sources/ChatHistoryEntry.swift:71, 154-162`
- [t3] `TelegramCore/Sources/State/ApplyUpdateMessage.swift:174-188, 211-239`
- [t4] `ApplyUpdateMessage.swift:435-446`；`docs/state-sync.md:2366-2375`
- [t5] `Postbox/Sources/Message.swift:236-250`
- [t6] `EnqueueMessage.swift:1011-1016`
- [t7] `ApplyUpdateMessage.swift:238-239`；`MessageHistoryTable.swift:1164-1179`
- [t8] `TelegramCore/Sources/State/Sync/SyncSequencing.swift:39-50, 72-136`；`UpdateGroup.swift:174, 196`
- [t9] `TelegramCore/Sources/State/AccountStateManager.swift:86-88`；`AccountStateManager+GapWait.swift:13-26`；`AccountStateManager+ProcessBatch.swift:55-64`；频道：`Sync/UpdateInterpreter+Channels.swift:151-181`、`Sync/ChannelPolling.swift:420`
- [t10] `TelegramCore/Sources/State/CLAUDE.md:7-10`
- [t11] `TelegramCore/Sources/Account/Account.swift:1561-1562`；`PendingMessages/PendingMessageManager.swift:437, 502, 621`
- [t12] `TelegramUI/Sources/PreparedChatHistoryViewTransition.swift:56-63, 143-156`；`ChatHistoryListNode.swift:2824-2858`
- [t13] `ChatHistoryListNode.swift:4461-4540`；`Display/Source/ListViewTransactionQueue.swift:14-66`
- [t14] `Display/Source/ListView.swift:2046, 2232-2265`；`Display/Source/ListViewItemNeighbors.swift:8-17`
- [t15] `ChatMessageItemImpl.swift:43-52, 449-505`
- [t16] `ChatMessageItemImpl.swift:395-431, 540-575`；`ListView.swift:1855-1866`
- [t17] `Display/Source/ListViewItemNode.swift:244-322`
- [t18] `Display/Source/TextNode.swift:2951-2981`
- [t19] `Display/Source/ListViewItem.swift:101-103`
- [t20] `ListView.swift:3115-3122`
- [t21] `Display/Source/ListViewIntermediateState.swift:435-470`；`ListView.swift:2215-2217`
- [t22] `TelegramUI/Components/CoreList/CLAUDE.md:260-268`
- [t23] `ChatHistoryListNode.swift:1393-1417, 2870-2900, 5425-5426`；`ChatControllerLoadDisplayNode.swift:5047-5059, 5374-5410`
- [t24] `ListView.swift:3361-3373, 3412-3435`；`Display/Source/WindowContent.swift:813-826`；`docs/chat/corelist-chat-history-backend.md:435-460`
- [t25] `ChatTextInputPanelNode.swift:5624-5643`；`ChatControllerNode.swift:1240-1253`
- [t26] `ChatControllerNode.swift:5954-5983`；`ChatControllerLoadDisplayNode.swift:904-940`；`ChatHistoryListNode.swift:5205-5233`
- [t27] `TelegramUI/Sources/ChatController.swift:6887-6899, 8221-8240`
- [t28] `ChatHistoryListNode.swift:1335`；`ChatController.swift:8150-8166`；`ListView.swift:310-313`
- [t29] `ListView.swift:694-705`
- [t30] `ListView.swift:4434-4460`；`ChatMessageBubbleItemNode.swift:939-947`
- [t31] `Postbox/Sources/ViewTracker.swift:269-286`
- [t32] `ChatMessageThrottledProcessingManager.swift:6-60`
- [e1] element-x-ios `ElementX/Sources/Screens/Timeline/TimelineTableViewController.swift:46-49, 162, 205-206, 282-377`；`ElementX/Sources/Screens/Timeline/TimelineViewModel.swift:908-971`
- [e2] matrix-rust-sdk `crates/matrix-sdk-ui/src/timeline/item.rs:20-53`；`timeline/controller/metadata.rs:105-114, 245-264`；`timeline/event_handler.rs:1395-1446`
- [e3] element-x-ios `TimelineTableViewController.swift:51-97, 371-382, 655-686`
- [e4] element-x-ios `ElementX/Sources/Screens/RoomScreen/View/RoomScreen.swift:115-133`；`TimelineTableViewController.swift:44-45, 202, 271-279`
- [e5] matrix-rust-sdk `crates/matrix-sdk-ui/src/timeline/subscriber.rs:58-104`、`timeline/mod.rs:370-385`；element-x-ios `ElementX/Sources/Services/Timeline/TimelineItemProvider.swift:18-21, 61-158`
- [s1] Signal `Signal/ConversationView/ConversationViewLayout.swift:79`
- [s2] Signal `SignalServiceKit/Messages/Interactions/TSInteraction.swift:33-54`
- [s3] Signal `ConversationViewLayout.swift:805-958, 992-1018`
- [s4] Signal `Signal/ConversationView/ConversationViewController+BottomBar.swift:250-264`；`ConversationViewController+OWS.swift:98-151`
- [s5] Signal `Signal/ConversationView/Loading/CVLoadCoordinator.swift:506-537, 594-640, 664-672`
- [m1] mattermost-mobile `app/actions/remote/post.ts:90-196`；`app/database/operator/server_data_operator/handlers/post.ts:512-517, 615-618`；`app/components/post_list/post_list.tsx:84`
- [m2] mattermost-mobile `app/client/websocket/index.ts:123-125, 325-366`；`app/actions/websocket/index.ts:79-86, 135`
- [m3] mattermost-mobile `app/managers/websocket_manager.ts:26, 312-352`
- [st1] stream-chat-swift `Sources/StreamChatUI/ChatMessageList/ChatMessageListVC.swift:211-214, 868-881, 1367-1387`
- [st2] stream-chat-swift `Sources/StreamChatUI/Utils/Extensions/DifferenceKit+Stream.swift:81-84`
- [st3] stream-chat-swiftui `Sources/StreamChatSwiftUI/ChatChannel/ChatChannelViewModel.swift:18-19, 77-83, 725-731`
- [x1] exyte `Sources/ExyteChat/Views/UIList+OperationsSplit.swift:88-97`；`Views/UIList.swift:286-358, 430-433`

---

## 4. 新设计

### 4.1 消息模型

```swift
// 仓库对外：有序 id 数组（只在插入时变）＋ 每行一个可观察的行模型（铁律三）
@Observable final class CCRowModel: Identifiable {
    let id: String              // 唯一身份（§0.1），永不改
    var kind: Kind              // text / voice / attachments / notice / reply / file
    var side: Side              // mine / bot / system
    var text: String            // 只会变长或变完整（§4.7）
    var cut: Bool               // 正文是不是截短版
    var atts: [CCAttachMeta]?   // 原来在 CCFileStore.lineAtts；带宽高
    var quote: CCQuoteRef?      // 原来在 CCQuoteBook
    var reactions: [String]?    // 我点的
    var botReactions: [String]? // bot 回点的；原来在 CCBotReactionBook（按 hint 猜），现在按 id
    var voiceRef: String?
    var turnLog: String?        // 属于哪一轮（步骤入口），只随行到达
    var send: SendState         // 本机发的：待发 / 已送达 / 未确认 / 失败（§4.7）
    var oseq: Int?              // 服务端不变序号；待发行为 nil
    var trev: Int               // 正文版本
    var rrev: Int               // 表情版本
    var neighbors: NeighborLook // 邻居描述：上方要不要画时间、是否与上一条合并；只在邻居变了时重算
    var ts: Date                // 只用来显示
    var playback: PlaybackLook  // 同上：只有正在播的那条和刚停的那条会变
}
```

旁表（附件、引用、表情）全部并成字段：数据到了就按 id 改那一个行模型，不再在 `body` 里现拼；行视图只读控制器提交给它的显示状态 `CCRowLook`（§4.3），所以别的行不会重新求值。

### 4.2 身份：落实铁律一

每种行的 id、谁起、格式见 §0.1。

**关键改动：本机打字不再走 `Session.send(text:)`，一律走 `cc.post`**（18:58 已定）。本机先起 cid、同步上屏一条 `cca-<cid>`，再调 RPC。
服务端 `parse_post` 本来就接受「只有字没有附件」（`channels/livekit.py:1047-1051`），同一个 cid 重发是幂等的（`_rpc_post` 文档串，S8 再把去重持久化）。
好处：**有回包 ＝ 有回执**，打字也有「待发 / 失败重发」。

初稿留过一个兜底：老服务端没有 `cc.post` 时走 `lk.chat` 并用 `StreamTextOptions(id: cid)` 指定流 id（SDK `DataStream/StreamOptions.swift:36-65` 支持）。第一轮评审指出这条路没有回执、气泡会一直转圈（附录 A），而服务端反正要先升级，所以**删掉兜底**：上线顺序先服务端后 App，新 App 见到不认识 `pipeline2` 的服务端就只读显示并提示升级。

不再依赖 SDK 的本地回环，也不再用 SDK 默认的 `TranscriptionStreamReceiver`（R16，§4.7）。有了单一 id，§0.1 表里 G1–G9 全部可以删掉（R3）。

### 4.3 列表

**改用 UIKit 列表**（§3.3 的结论）：iPhone / iPad 上消息列表是一个 `UICollectionView`，包在 `UIViewControllerRepresentable` 里，格子用 `UIHostingConfiguration` 装现有的 SwiftUI 气泡——这是 Element X 的结构 [e1]；方向**正向**，锚点按 Signal 的办法显式补偿 [s3][s4]；增量和锚点的原则照 Telegram [t14][t20][t21][t24]。

原稿的方案 A（纯 SwiftUI `ScrollView ＋ LazyVStack`，靠 `defaultScrollAnchor` / `ScrollPosition`）三轮评审都卡在同一处：锚点能不能稳，取决于 SwiftUI 没有写进文档的行为（切换锚的时机、`scrollPosition(id:)` 的保持语义、LazyVStack 估高修正），只能靠试；而五家成熟实现里没有一家用 SwiftUI 懒列表做消息时间线（附录 A 第 1–3 轮、§3.3）。这改变了 18:58「先做 A」的拍板，按 Chris「不要坚持原稿，按更成熟的做法改」处理，列为拍板点 2。

**数据到列表**

- diffable data source，快照里**只放行 id**；仓库的变化按主线程回合合并成一批（§4.8）；
- **自定义布局、高度自己算**（Signal 的做法 [s3]）：一个 `UICollectionViewLayout` 子类，每行高度由控制器在提交时同步算好（量字器 ＋ 固定的行内尺寸常量 `CCRowMetrics`：内边距、播放控制那一排、表情胶囊、按元数据宽高的附件、引用块），**不用自适应高度**——自适应高度时新行在视口外只有估高，补偿后量出真实高度又会挪一次（第 5 轮评审 B2）。SwiftUI 行视图用同一套 `CCRowMetrics` 画固定尺寸，测试构建里断言「渲染出来的高 ＝ 算出来的高」；锚点补偿用布局失效上下文的 `contentOffsetAdjustment`，在同一次布局里完成；
- **两层模型**：仓库里是数据（`CCRowModel`）；每个格子显示的是控制器手里的一份「已提交」显示状态（`CCRowLook`），行视图只读它。数据变了先进控制器的待提交批，由控制器决定什么时候提交到显示状态——这样拖动中能真的暂缓，格子改高也一定发生在我们的批次里；
  - 新行 ⇒ 快照插入（位置见 §4.6）；
  - **会改高度**的变化（正文 `trev`、表情 `rrev`、附件、邻居描述）⇒ 控制器先算新高度（量字缓存未命中 ≤ 1），在 `UIView.performWithoutAnimation` 里更新那一格的显示状态、`snapshot.reconfigureItems([id])`、用带 `contentOffsetAdjustment` 的失效上下文更新布局——一次布局完成；格子不自己发起改高（不用自适应高度，所以也不存在「改高默认带动画、由集合视图择时执行」的问题）；
  - **不改高度**的变化（发送状态标记、播放状态、选中）⇒ 直接改显示状态，格子固定尺寸的那一块自己刷新；
- 格子注册一次、按 id 复用；行视图约束见 §0.3。

**状态：贴底 / 往上翻着**

- 贴底 ＝ 离底 ≤ 1pt；松手时离底 ≤ 40pt 顺手吸到底；其余是往上翻着；
- 状态由我们显式维护：用户手势结束时按位置判；程序滚动自己定状态（自己发送 ⇒ 贴底；跳回原消息 ⇒ 往上翻着；进房间 / 切回来 ⇒ 贴底）。

**锚点：每一批更新都在同一次布局里补偿**（Signal [s3]、Telegram [t20][t21]）

1. 应用一批更新前，记下锚定行（贴底时 ＝ 最后一行；往上翻着时 ＝ 视口里最上面那一行）的 id 和它在屏幕上的位置；
2. 应用（`apply(snapshot, animatingDifferences: false)` 或改行模型）并 `layoutIfNeeded()`；
3. 贴底 ⇒ 偏移设到底；往上翻着 ⇒ 找到同一个 id 的行，按位置差修正 `contentOffset`；
4. 三步在同一个主线程回合里完成，屏幕上没有中间帧。

UIKit 让第 3 步能在同一次布局里做完，SwiftUI 没有对应手段——这是换 UIKit 的主因。

- **用户正在拖动 / 惯性滚动**：不提交会改高度的变化，只记「有待更新」，停下来一次提交（Element X 在实时时间线上拖动时这样做 [e3]，我们把惯性滚动也包括进来）；不改高度的变化照常提交；
- **页面结构**：`AppView.chatStack` 现在是 `VStack(ChatView, 快捷回复 / 播放条, ChatInputView)`，列表碰不到安全区底边；改成 ZStack——列表铺满整页，输入栏、快捷回复条、播放条叠在上面；列表 `contentInsetAdjustmentBehavior = .never`，底部 inset 由控制器统一算：键盘遮住的高度（或底部安全区）＋ 输入栏 ＋ 快捷回复条 / 播放条（「处理中」卡片放进输入栏上方这一组，一并计入）；
- **键盘和输入栏：照 Signal 改 inset，不改 frame**（第 4 轮评审 B2）：控制器监听键盘通知，`contentInset.bottom` ＝ 键盘遮住的高度 ＋ 输入栏高度（输入栏高度由 SwiftUI 量出来交给控制器），在**同一个动画块、用键盘通知给的时长和曲线**里同时改 inset 和偏移：贴底 ⇒ 偏移跟着到底；往上翻着 ⇒ 偏移按 inset 变化量平移；手指正在拖时不补（Signal [s4]、Telegram [t24]）。输入栏行数、引用条、附件托盘变化：在量到新高度的那个回调里**同步、不带动画**改 inset 和偏移（SwiftUI 当帧就把输入栏改高了，带动画会有几帧最后一行被盖住）。弹收键盘时输入栏走 SwiftUI 的键盘避让动画、inset 走 UIKit 动画块，两个时钟能否逐帧对齐没有文档依据，第 0 步实测；对不齐就让输入栏也忽略键盘、由控制器按键盘通知统一摆位置。Element X 能靠安全区挤 frame，是因为它的列表是倒置的、最新一条天然贴底 [e4]，正向列表不能照搬；
- **「↓ N 条新消息」**：往上翻着时出现，点了回到底部；
- **进房间 / 切回来**：列表先不可见；所有行的高度在显示前由量字器同步算完（布局里没有估高，所以一次就定位准）→ 应用快照 → 偏移设到底 → 显示；不会出现视口落在内容外面（18:29 那个）。冷启动时要在主线程把 200 条全量一遍，能不能压在 S4 的 300 ms 内没量过，第 0 步用 U6 判；超了就先量最后一屏、显示后在空闲时补量其余（补量只改视口外的行，往上翻到那里之前一定量完）；
- **跳回原消息**：目标行可能还没建出来——先无动画把偏移设到估算位置、`layoutIfNeeded()` 让目标行建出来并量好，再按它的真实位置短动画（≤ 250 ms）滚到中间，闪一下（闪是行显示状态上的一个字段）；
- **没有整区动画**：`animatingDifferences: false`；新行直接出现。

**一键到底按钮与未读角标**（Chris 12-16 21:10）

- 样式照飞书：右下角白色圆形、轻阴影、双下箭头，右上角红色未读角标；UIKit 按钮钉在输入栏顶上，跟键盘一起动。
- **未读按服务端序号算**：未读 ＝ 序号比「看到过的最大序号」大的行数。「看到过的最大序号」＝ 视口里出现过的行的 `oseq` 最大值，只增不减；贴底时等于最新。按**行数**而不是拿序号相减：服务端 seq 从毫秒时间戳起步、不连续（`voice/app_chat_shadow.py:148-151`），相减得到的是毫秒差；两者只在序号连续时相等。本机待发行没有 `oseq`，不计入未读（自己发的不算未读）。
- **显示时机**：贴底时隐藏；往上翻离底超过一屏出现（Chris 定的一屏）。Telegram 的做法是离底 ≥ 40pt 就出现「新消息」按钮，锁定滚动目标时降到 0.5pt，未读数用 0.2 秒节流 [t23]；我们取一屏，翻一点点不打扰。
- **点击**：离底超过两屏先无动画瞬移到离底一屏处，再用 0.25 秒动画走完最后一屏，到底清零；不做长距离滚动。
- **往上翻着来新消息**：不跳、只加角标（与 S5 一致）；**自己发送**：回到底部（与 S5 例外一致）。
- 验收（加进 §0.2 S5 的用例）：往上翻时来 N 条 ⇒ 角标 ＋N、锚定行位移 ≤ 1pt、按钮显示；点击 ⇒ 400 ms 内到底、角标 0、按钮隐藏。Mac 本期不做（S5–S7 豁免），第二期随 `NSCollectionView` 补。

**格子里的 SwiftUI 功能**（长按全选、表情浮条、引用跳转、闪一下）

SwiftUI 的环境和命名坐标系过不了 UIKit 这一层（第 4 轮评审 B3）：

- 每个格子的 `UIHostingConfiguration` 里**显式注入**动作对象和浮层 host（Element X 也是每格重新注入环境 [e1]）；漏注入时现在的代码会静默退回系统 `.contextMenu`（`CCMessageMenu.swift:121`），R15 加一条守护：测试构建里格子拿到的 host 为空就断言失败；
- 浮层的锚点位置改由控制器提供：用 `layoutAttributesForItem` 换算到浮层坐标系，滚动和布局变化时推给 host（格子里的 SwiftUI 视图在 UIKit 滚动时位置不变，`onGeometryChange` 不会触发）；
- 「一滚动就关浮层、清选区」从 `onScrollPhaseChange` 改成 `UIScrollViewDelegate`；`flashRow` 变成行显示状态字段；格子关掉 `allowsSelection`；
- 第 0 步原型必须包含长按全选和表情浮条。

**高度**

- 量字器和 `CCTextFitRules` 保留（11c3f8d），缓存键 ＝（行 id，`trev`，样式键，提议宽）——相当于 Telegram 文字排版缓存的「参数全同才复用」[t18]；
- 「重新量」的口径是量字缓存未命中。

**Mac**

Mac 没有软键盘，Chris 报的三个现象都在 iPhone 上。Mac 这一期**保留 SwiftUI 列表**，换成同一个仓库、同一套行模型（铁律一、三照样满足），只用底部锚点；提交 `CCRowLook` 的是一个跟 iOS 列表控制器同接口的轻量提交器（没有锚点补偿，只负责把数据批量提交成显示状态）。SwiftUI 列表在往上翻着时挡不住内容上移（现有代码注释 `ChatView.swift:157-160` 也承认），所以**本期 Mac 明确豁免 S5、S6、S7**，只验 S1（贴底时）、S2、S3、S4、S10、S11：用例 U1、U3、U4、U5、U12、U15。第二期移植 `NSCollectionView` 后补齐（拍板点 13）。

### 4.4 本机消息的生命周期

见 §4.7「本机发送的状态」。

### 4.5 输入区：焦点和键盘

| 事件 | 键盘 / 焦点 |
|---|---|
| 点输入框 | 弹出 |
| **发送（回车 / 发送键）** | **保持**——回车在 `shouldChangeTextIn` 里、发送键在按钮动作里，都**同步**写仓库、清空文本框（S10；发送键现在走 `AsyncButton` 隔了一跳 Task，`ChatInputView.swift:263-292`，要改），焦点不动 |
| 引用条出现 / 消失、附件托盘出现 / 消失、发送失败提示 | 保持——都在输入框**外面**另排，输入框视图实例不变 |
| 用户拖聊天列表 | 收起，**一拖即收**（`UICollectionView.keyboardDismissMode = .onDrag`，同 Element X [e4]；往上拖往下拖都收，U13 按此断言） |
| 点聊天区**背景** | 收起（手势只挂在背景上，不挂在气泡、头像、按钮上；现在挂在整个聊天区，`AppView.swift:128`） |
| 程序滚动（贴底、跳回原消息） | 不收 |
| 点「＋」面板、点「在跑的任务」、切到语音模式 | 收起（要弹 sheet / 换输入方式，跟现在一样） |

- 删掉发送路径上的四处 `setTyping(false)`（`ChatInputView.swift:286, 298, 309, 315`）；
- **为什么不做「跟手收」（interactive）**：SwiftUI 里输入栏不跟键盘交互动画走，社区报告会留出空白（第一轮评审 B7）；要跟手就得把输入栏改成 UIKit 钉在 `keyboardLayoutGuide` 上（Signal [s4]），属于更大的改动，不在这次范围；Element X 也是 `.onDrag` [e4]；
- 清字：Telegram 把「清空输入框」和「列表插入这条消息」放进同一个事务 [t26]；我们的本机行是同步生成的，在回车 / 发送键的处理函数里**直接设 `textView.text = ""`**（只改绑定要等下一次 `updateUIView` 才写回，`CCPhoneTextView.swift:53`，不够同步），与仓库插入、列表快照在同一个主线程回合；撤销栈和输入法（拼音、手写）下的表现在第 0 步实测；
- 列表铺满、不随键盘改 frame，键盘和输入栏换算成列表的 `contentInset.bottom`（Signal [s4]），细节见 §4.3「键盘和输入栏」；
- iPad 外接键盘和 Mac：发送后输入框仍是第一响应者，回车接着打。Mac 的输入框是 `CCComposingTextView`（`CCMacChatLayout.swift`），现状已经不收焦点，保持。

### 4.6 排序

列表分两段：

- **已确认段**：服务端认识的行，按（`oseq`，id）升序（老行补的 `oseq` 只到毫秒，可能同号）。`oseq` 是影子第一次写入这一行时的 seq，之后改字、改表情都不变（S6），随行一起到（`lk.transcription` 属性、`cc.post` 回包、`cc.history`）。所有设备对同一批行排出同一个顺序；
- **待发尾段**：本机发出、还没回执的行（以及发送失败的），永远在已确认段下面，彼此按发送先后。补拉插进来的行一律在尾段上方（Telegram 待发压底同理）。

规则：

1. 实时行带着 `oseq` 到达，直接插进已确认段（二分查找位置）；补拉第一次见到的行同样按 `oseq` 插；
2. 本机已满 200 条时，补拉第一次见到、但 `oseq` 比本机最老一行还早的：**不插进列表**，只更新待挂表（防止「改表情把老行带回来」又立刻被上限裁掉）；没满 200 条时照常插（新装的设备第一次补拉不会被吞）；
2b. 200 条上限的裁剪只在贴底时、或退出房间 / 退后台时做，往上翻着时不裁（不裁掉视口里的行）；
3. 本机已有的 id 再来：只按版本号更新字段（§4.7），**位置不变**；
4. 待发行拿到回执（带 `oseq`）后移进已确认段。正常情况下它的 `oseq` 比所有已显示的确认行都大，位置不变；唯一例外是回执往返（约 100 ms）期间恰好到了一条 `oseq` 更大的别人的行——这时它**留在那条行下面**（排序键取 `max(oseq, 已显示确认行最大键 + 1)`），不往上挪、不把别人挤下去。这是本机顺序与服务端顺序唯一可能不同的情形，按 `oseq` 重建时自动一致（拍板点 8）；
5. 时间分隔和合并：每行的「邻居描述」由它和上一行算出（Telegram [t14][t15]）——插入一行时只重算新行和它下面那一行；200 条上限裁掉最老的一行时只重算新的第一行；中间插入同理。时间用服务端 `ts`，待发行用「设备时间 ＋ 最近一次回包估出的设备与服务端时差」，回执后若描述没变就不动；
6. 本机调整过的排序键（规则 4 那种）随本地记录持久化，启动时不重排；只有整份重建（重装、迁移）时按 `oseq` 重排。

老服务端（没有 `oseq`）：新 App 按 `cc.caps` 判断；没有新能力时用 `int(ts × 1000)` 顶替 `oseq` 并在设置页「连接」里标「服务端需升级」——只在过渡期存在。上线顺序固定：**先服务端、后 App**。

### 4.7 合并规则：补拉、重连、多设备、服务端重启

**版本号按字段分组**（S3）——一个整行版本号管不住「各路只带一部分字段」（第 2 轮评审 A3）：

| 字段 | 规则 |
|---|---|
| 正文、截短标记、语音状态（转写中 / 好了 / 没人声） | 跟 `trev`（最后一次改正文时的 seq）：大的赢；相同时没截短的赢（补拉的 `cut: true` 永远不覆盖完整正文） |
| 表情 | 跟 `rrev`（最后一次改表情时的 seq）：大的赢；`cc.line.react`、`cc.react` 回包、补拉行都带 |
| 附件、引用、`turnLog`、首次时间 `ts` | **只写一次**：服务端第一次写影子时定，之后重记同一个 id 合并保留（现在 `record()` 重记会整行重建、冲掉这些字段，`app_chat_shadow.py:174-189`，S3 一并改）；App 收到已有值就不再改 |
| `oseq` | 只写一次 |

- 每份数据只更新它带了的字段组，没带的组不动——离线期间点的表情不会被一份不带表情的实时正文「吃掉」；
- **自写接收器**：SDK 的 `MessageReceiver` 交出来的 `ReceivedMessage` 只有 id / 时间 / 正文 / isFinal，没有属性（SDK `Agent/Chat/Message.swift:19-37`），所以不走 `Session(receivers:)` 这条路。做法：建 `Session` 时传 `receivers: []`（不注册 SDK 默认的那个，否则重复注册会抛错），之后用公开的 `room.registerTextStreamHandler(for: "lk.transcription")`（SDK 只保留 `lk.rpc` 前缀，`Core/Room+DataStream.swift:48-53, 82`）注册自己的处理器：`readAll()` 读完整、读 `reader.info.attributes` 拿 `cc.oseq` / `cc.trev` / `cc.rrev` / `cc.ts` / `cc.log`（S7），直接写进仓库；流中途断了就丢弃这一份，等补拉。处理器之间不保证按到达顺序，按 `oseq` 排序后无所谓；
- 这样绕开了 SDK 默认接收器的两个问题：断流时把半截正文当 final 交上来（SDK `TranscriptionStreamReceiver.swift:98-112`）；服务端每条都标 `final`，超过一个分块的长文可能只剩最后一块（按 SDK 代码推断，spike 实测）；
- 补拉：合并成「跑完再补跑一次」，不丢触发（G9）；
- 多设备：另一台设备发的 `cca-<cid>` 经 `lk.transcription` 到这台，id 与影子一致；
- 重连：`Session.messages` 不再是数据源。

**本机发送的状态**

```
按下发送 ──▶ 待发 ──cc.post 回 ok（oseq / trev / ts）──▶ 已送达
              │  ├─回包超时 / 1502 / 1503──▶ 未确认 ──cc.line.get(id)──┬─ 整行 ──▶ 已送达
              │  │                                                    ├─ pending / unknown ──▶ 留在未确认，稍后再查
              │  │                                                    └─ gone / 行状态 abandoned / failed ──▶ 失败（红色感叹号）
              │  └─断线──▶ 未确认，重连后自动用同一个 cid 重发（服务端幂等）
              └──明确拒绝（bad_request / too_many）──▶ 失败
```

- 来自服务端的同 id 行按它带的状态（S3 的 `state`，实时行属性 `cc.state`，补拉行同名字段）改：`received` / `submitted` ⇒ 已送达；`abandoned` / `failed` / `rejected`（语音没听清）⇒ 失败，**正文保留、不收起**；`deleted`（墓碑行）⇒ 移除（只会发生在人点了「重发」之后，S8c）。状态跟正文同一组版本号（`trev`），晚到的旧数据改不回去；
- 「重发」失败的行 ＝ 一次调用 `cc.post {cid: 新, replaces: 旧}`（S8c）；断线引起的「未确认」仍用同一个 cid 自动重发；
- App 被杀：发件箱落盘（`CCAttachSender` 已有 `saveOutbox`）；**录音先进发件箱再上传**（现在上传完才进列表，`CCVoiceNote.swift:465-470`，上传途中被杀就丢了）；重启后待发 / 未确认的先查 `cc.line.get`，按上面状态机的规则改（整行 `received` / `submitted` ⇒ 已送达；`abandoned` / `failed` / `rejected` / gone ⇒ 失败、点了重发，18:58 已定），不自动重发；
- 重发用同一个 cid，服务端按影子行的状态去重（S8），重启也不会让 bot 收两遍、也不会把从没交给 bot 的消息误判成已交；
- 按住说话同一套：发送 ＝ `cc.voice` 字节流；服务端收完流就记影子行、给发送方回 `cc.voice.transcript {status: "received", oseq}`（语音的回执）、给其他设备推带 `oseq` 的占位行「转写中」；转写结果出来改正文（`trev` 变大）；没人声 / 转写失败是终态「没听清」，行留着、所有设备都看得到；字节流发完 10 秒没收到 `received` ⇒ 未确认，走同一套核对；
- 状态只体现在气泡左边固定尺寸的标记上，行高不变（S2）。

### 4.8 性能目标

数字要在真机上量，下面是目标不是现状：

| 场景（jarvis 最近 200 条，iPhone） | 目标 |
|---|---|
| 进房间，首个气泡可见 | ≤ 150 ms（量字缓存热）/ ≤ 300 ms（冷启动后第一次），同 S4 |
| 来 1 条新消息（200 条时） | 重新求值的行 ≤ 2、量字缓存未命中 ≤ 1，主线程 ≤ 4 ms（S11） |
| 耗电 | 一条消息只做字典更新 ＋ 二分插入；后台不渲染；Instruments Energy Log 一条消息到达不出现持续高能耗段 |
| 发送到气泡出现在底部 | 紧接着的那一次渲染提交（S10），不等网络 |
| 新消息插入、流式回复变长 | 不掉帧（主线程单次布局 ≤ 8 ms） |
| 往上翻着时补拉往中间插入 | 锚定行 ≤ 1pt（S6） |

**省电**（§3.3 最后一行的组合）：

- 仓库的变化按主线程回合合并成一批再交给列表（Element X / Matrix SDK 的批处理 [e5]、Telegram 一个事务一次更新 [t31]）；
- 用户拖动 / 惯性滚动中只记「有待更新」，停下一次应用（Element X [e3]）；键盘动画进行中同理（Signal [s5]）；
- 聊天页不可见（切到别的页、别的房间、退后台）：仓库照常更新数据，**不应用快照、不量字**；回来时无动画应用一次（Stream [st2]）；
- 没有动画时不跑任何显示链路和计时器（Telegram [t29]）；测试探针的 `CADisplayLink` 只在测试构建里；
- 本地落盘至多每秒一次 ＋ 退后台一次（§0.3）。

量法：§7.3 的 signpost。

### 4.9 待挂：附属物先到、行后到

表情（`cc.line.react`）、附件元数据（`cc.line.atts`）、引用（`cc.line.quote`）仍可能比行先到，本机也可能根本没有那一行（太老、已裁掉）。

- 仓库里一张「待挂」表，键 ＝ 行 id，值 ＝ 那几个字段组和它们的版本号（表情带 `rrev`；附件、引用只写一次，先到的那份就是最终值）；
- 行到了先查待挂表，按 §4.7 的字段规则合上再上屏——**行第一次上屏就是完整的**（S2）；
- 待挂表随本地记录持久化，30 天没等到就丢；
- 引用一条本机没有的消息：引用块照常显示引用自带的快照；点它弹小页「原消息不在本机」，可选「去服务端取」（`cc.line.get`，S5）。**取回的只在小页里显示，不插进列表**。服务端也没有了（影子已裁）⇒ 小页写「原消息已过期」。不按正文找相似的行。


### 4.10 停止这一轮、取消排队中的消息（Chris 12-17 00:58 / 01:00）

**停止这一轮**：长按（iOS）/ 右键（Mac）「处理中」卡片 → 系统菜单一项红色「停止这一轮」（菜单里写明「只停当前正在跑的这一轮，后台任务不受影响」）。点后卡片显示「正在停止这一轮…」，服务端确认后随 `cc.status` 变空闲消失；没在跑 / 失败给一行提示。RPC `cc.turn.stop` 走跟打字急停同一个出口 `BotCore.interrupt_worker`（worker 软中断默认放过后台子 agent / 后台任务），不往聊天里写「停」。caps `stop`。

**取消排队中的消息**：bot 跑一轮时主人连发的几条在每用户锁上排队。

- 状态机（服务端 `core/app_queue`，按行 id）：`queued ──开跑──▶ running ──跑完──▶ done`，`queued ──取消──▶ cancelled`。取消（livekit 线程的 RPC）和开跑（BotCore 拿到每用户锁）在同一把锁里判和改，只有一个结果。
- 登记：`cc.post` / `lk.chat` / `cc.voice` 收下即登记；1 秒后还没开跑**且 bot 在忙**才把影子状态改 `queued` 并推数据包 `cc.line.state`（马上开跑的不闪「排队中」；急停词 / 命令这类不进锁的不挂）。
- 开跑：`BotCore.handle_message` 拿到锁后先 `start(app_line)`；已取消就**完全静默**（返回空串：App 那条路不回复，飞书那条路删掉进度卡不发消息；jarvis 12-17 01:3x 定）、不交 worker；否则影子改 `submitted` 并推 `cc.line.state`。
- RPC `cc.line.cancel {id}` → `cancelled`（摘掉、不交 bot、影子 `cancelled`）/ `running`（App 提示去长按卡片停）/ `done` / `unknown`。caps `cancel`。
- App：排队中的自己的气泡左边一个「排队中」时钟（只在 bot 在忙时显示），点一下 / 长按 →「取消发送」（确认框写明正在跑的那一轮不受影响）；取消后气泡变灰、写「已取消，没有发给 bot」。可以连续取消几条。设计稿原写「长按菜单里加取消发送」，实际放在时钟上：气泡正文的长按已被「全选 ＋ 系统选择菜单」占用，再加一层长按会冲突。
- 服务端重启后排队表清空（可接受，jarvis 定）：老的排队消息取消回 `unknown`，App 提示「服务刚重启过，这条已经不在队列里」。

**没人声 / 没识别的语音**（Chris 12-17 01:02「没听到声音那一行钉在最底下」）：服务端这段语音原来不进影子，App 核对不到就一直留在待发尾段。现在服务端记 `ccv-<clip>`（状态 `rejected`、带 oseq）并同步给其他设备；App 对核对不到的本机行（gone / 老服务端 / 多次 pending）按本机时间落定（`CCChatStore.settleLocal`，排序键 max(时间, 已确认最大键＋1)），之后来的行排在它下面。守护测试：每个发往 App 的 `lk.transcription` 行都要带 `cc.*` 属性。

---

## 5. 推荐清单

| 编号 | 内容 | 改哪 |
|---|---|---|
| R1 | `CCChatStore`（每房间一个）：有序 id 数组 ＋ 每行一个 `@Observable` 行模型（铁律三）；`ChatView` 只渲染它 | 新文件 ＋ `ChatView` |
| R2 | 本机打字一律本机起 cid、同步上屏、走 `cc.post`（18:58 已定）。不再保留 `lk.chat` 兜底：新 App 要求新服务端（先服务端后 App） | `ChatInputView`、`CCPhoneTextView`、`CCMacChatLayout`、`CCAttachSender` |
| R3 | 删掉 §0.1 的 G1–G9 | 见 §0.1 |
| R4 | 三张旁表并进行字段；先到的进待挂（§4.9） | `CCFileStore`、`CCQuoteBook`、`CCBotReactionBook` |
| R5 | 发送状态机（§4.7），覆盖打字、引用、附件、语音四条路；状态不改行高 | `CCAttachSender`、`CCVoiceNote` 收编进 store |
| R6 | 两段排序（§4.6），邻居描述 | store |
| R7 | iPhone / iPad 列表换成 `UICollectionView` ＋ diffable ＋ `UIHostingConfiguration`、正向、同一次布局内补偿锚点（§4.3）；Mac 本期保留 SwiftUI 列表、接同一个仓库 | `ChatView`、新的列表控制器 |
| R8 | 不做整区动画（快照不带动画）；「处理中」卡片挪出滚动内容 | `ChatView`、`AppView` |
| R9 | 量字缓存键 ＝（行 id，`trev`，样式键，提议宽）；行高由自定义布局在提交时算好 | `CCBubbleText`、store、列表布局 |
| R10 | 输入区（§4.5） | `ChatInputView`、`CCPhoneTextView`、`AppView` |
| R11 | 老数据：新仓库写新文件、按服务端拉全再启用，老文件不动（§0.1） | store 持久化 |
| R12 | UI 测试 target ＋ 假服务端 ＋ App 内探针（§7.2） | 新 target、测试钩子 |
| R13 | 计数器与 signpost（S4 / S10 / S11） | store、行视图、量字器 |
| R14 | 服务端改动 S1–S12（§5.1） | CloseCrab |
| R15 | 守护测试：扫源码禁用符号（§0.1 表尾）、行视图入参约束（§0.3 第 2 条）、服务端禁 `int(time.time() * 1000):x` 起 id | 两边测试 |
| R16 | 自写 `lk.transcription` 处理器（`receivers: []` ＋ `room.registerTextStreamHandler`，读完整流 ＋ 属性），不用 SDK 默认接收器和 `Session.messages` | 新文件、`CCRooms.swift:92` 一带 |
| R17 | 已送达 / 未确认 / 失败 ＋ `cc.line.get` 自动核对 ＋ 断线后同 cid 自动重发；录音先进发件箱（§4.7） | store、`CCVoiceNote` |
| R18 | 本地落盘合并（至多每秒一次 ＋ 退后台） | store 持久化 |

### 5.1 服务端改动清单（CloseCrab `feat/chat-pipeline` 分支）

上线顺序：服务端先合、先重启（全部向后兼容老 App），App 后发。

| # | 改什么 | 在哪 | 为什么 | 对老 App |
|---|---|---|---|---|
| S1 | 统一 `new_line_body()` ＝ `<毫秒 hex>-<8 位随机 hex>`，七处起 id 的地方全换 | `channels/livekit.py:289, 306, 752`、`channels/feishu.py:1813`、`core/bot.py:466`、`voice/livekit_io.py:574`、`voice/zello_voice_sidecar.py:947` | 同一毫秒两段会撞，撞了影子按同 id 覆盖（`app_chat_shadow.py:190-192`），两条消息并成一条 | 只当字符串用，无影响 |
| S2 | `cc.post` 回包加 `oseq`、`trev`、`ts`（从影子行取，重发时也能给）；`id` 原样回 `cca-<客户端 cid>`（已是） | `channels/livekit.py:1060-1130` | 回执即确认，待发行拿到排序键 | 多出的键忽略 |
| S3 | 影子行加 `oseq`（第一次写入的 seq）、`trev`（改正文或状态时的 seq）、`rrev`（改表情时的 seq）、`state`（S8 的六种状态）；附件 / 引用 / `log` / 首次 `ts` 只写一次，重记同一个 id 时**合并**而不是整行重建（现在 `record()` 整行重建，`app_chat_shadow.py:174-189`）；`set_reaction()` 和 `load()` 读回白名单都带上新键；老行一次性补 `oseq = int(ts × 1000)`（只做这一次） | `voice/app_chat_shadow.py` | seq 是同步游标，改字 / 改表情都会变（`:189-192`、`:278`），不能当顺序；合并要按字段的版本号 | 老 App 仍用 `seq` 当游标 |
| S4 | `cc.line.react`、`cc.react` 回包加 `rrev`；`hint` **在老 App 退场前继续发**，退场后删 | `channels/livekit.py:564, 622`、`voice/app_react.py:102-110` | 新 App 按版本号合并；老 App 靠 hint 才挂得上表情 | 不受影响 |
| S5 | 新 RPC `cc.line.get {id}`：先等影子加载完（同 `cc.history`）；`_posts` 里在处理的 ⇒ `pending`；影子里有这一行 ⇒ 整行（带状态 `received` / `submitted` / `abandoned` / `failed` / `deleted`）；加载失败或处于 S8b 降级 ⇒ `unknown`（App 停在「未确认」，不判失败）；都没有 ⇒ `gone` | `channels/livekit.py`、`voice/app_chat_shadow.py:595` 一带 | 引用跳转、未确认核对、重启后核对；启动加载期间和 Firestore 故障时不能误判 `gone` | 新增 |
| S6 | seq 跨重启单调、且平时**不依赖 Firestore**：取号 ＝ max(当前毫秒, 上次取到的号 ＋ 1)，加锁（`record()` 会从多个线程调）；本机小文件（`~/.claude/closecrab/<bot>/shadow_seq`）按「高水位」预留（一次写 `last ＋ 10000`，用完再写），写临时文件再改名保证原子；文件不存在（换了机器）时，第一次取号先等加载拿到 Firestore 里的最大 seq（最多等 5 秒）；`record()` 平时不等 `load()`、不阻塞 BotCore 的 loop；`load()` 失败退避重试 | `voice/app_chat_shadow.py:134, 148-151, 316-360` | 现在 `_last_seq` 从 0 起、`record()` 不等 `load()`，时钟回拨或启动早期记的行 seq 会变小，App 游标跳过它们 | 只更严格 |
| S7 | 所有 `lk.transcription` 发行都带属性 `cc.oseq` / `cc.trev` / `cc.rrev` / `cc.ts` / `cc.log` / `cc.state`（`deleted` 发一条正文为空的墓碑行，只推给声明了 `pipeline2` 的设备）；覆盖全部发行路径：`_publish_line`、`publish_reply_text`、`_publish_to_other_devices`（`:351`）、`_publish_post_to_others`（`:1135`）、`app_files.publish_atts_line`（`:724`）、`send_files`、`_publish_transcript`（`cc.voice.transcript` 也带 id / oseq / ts） | `channels/livekit.py`、`voice/livekit_out.py`、`voice/app_files.py` | 实时行到达时就带齐元数据，不再靠旁路包 | 老 App 的 SDK 接收器忽略未知属性 |
| S8 | **用户行先落影子、再交 bot**（`cc.post`、`lk.chat`、`cc.voice` 三条路；三条路都先等影子加载完，最多等 2 秒，超时按 S8b 降级）：① 收到后写影子行，状态 `received`（带 `oseq`），经唯一的写队列落 Firestore 并等这一行写完（`run_in_executor` ＋ 超时，不阻塞 livekit 线程的 loop）；这一行**对所有设备照常可见**（同一个人的另一台设备不用等 bot 忙完才看到自己的话）；② 交 BotCore，`msg.metadata` 里带一个「已接收」回调；③ **所有出口都调这个回调**：拿到每用户锁之后、`worker.send` 之前；文字命令（`/restart`、`/model`…）、回答 bot 的提问（`_pending_input`）、急停词、播放口令、启动未就绪直接返回——每一处在继续之前调它，回调把行改成 `submitted`、**等写盘完成**才返回；`submit_from_channel` 返回时回调还没被调过 ⇒ 兜底标 **`failed`**（不是 `submitted`——飞书那条路在 `feishu.py:4488` 把所有异常接住、正常返回，兜底标已送达会把吞掉的消息报成送达）；每一个合法的「不进 worker」出口必须显式调回调，守护测试列出 `_handle_message_async` 里的每个 `return` 逐个核对。回调经飞书路径传递时，不能靠现在的旁表键 `f"{source}-{int(time*1000)}"`（`feishu.py:1813`，同一毫秒两条会串），合成消息 id 改用 `new_line_body()`，回调按它挂。状态（`received` / `submitted` / `abandoned` / `failed` / `rejected` / `deleted`）属于正文那一组版本号（`trev` ＋1），实时推送同步给**声明了 `pipeline2` 的设备**（App 用参与者属性声明；老 App 收到发回给自己的 `cca-` 行会当成另一台设备的话再画一个气泡）；`lk.chat` 来的行永远不回推给发送方。服务端重启后还停在 `received` 的行：**不自动重交**，改成 `abandoned`（拍板点 12）；重启前留下的 `received` 行再收到同 id 重发，回 `abandoned`、不重交。语音：收完字节流就记（正文占位「转写中」），给发送方回 `cc.voice.transcript {status: "received", id, oseq}`；没人声 / 转写失败是终态 `rejected`；去掉现在 `notify_session` 额外写的那行提示 | `channels/livekit.py:660-686, 782-794, 835-875, 913-920, 1072-1121`、`core/bot.py:259-294, 328, 571-615`、`channels/feishu.py:1977, 3864, 4058-4066` | 现在去重表都在内存、影子 2 秒才落盘：重启后重发会让 bot 收两遍；「排进队列」不等于 bot 开始处理，`/restart` 会丢；飞书接手的那一轮有好几个出口不经过 `handle_message` | 只更严格 |
| S8c | **重发 `abandoned` / `failed` 的行 ＝ 一次原子调用** `cc.post {cid: 新, replaces: 旧, text…}`：服务端做比较并交换——旧行状态是 `abandoned` / `failed` 才把它标 `deleted`（墓碑行，各设备移除）并收下新行；旧行已被替换过 ⇒ 回 `already_replaced` ＋ 新行 id（另一台设备同时点了重发也只会发出一条）；旧行是别的状态 ⇒ 拒绝。不另设删除 RPC。网络原因的「未确认」仍用同一个 cid 自动重发（幂等） | `channels/livekit.py` | 沿用旧 `oseq` 的话，隔天重发的消息会插回一天前的位置；两个独立调用不原子，被杀或两台设备同时点会留重复（第 4、5 轮评审） | 新增 |
| S8a | **影子只有一个写入者**：现在同步写与后台 `flush`（锁内快照、锁外整文档覆盖，`app_chat_shadow.py:367-383`）会互相写回旧值、把删掉的行写回来。改成单写队列，按 id 带版本号，同步路径 ＝「入队并等这个 id 写完」，删除（墓碑）也走同一个队列 | `voice/app_chat_shadow.py` | 两个写入者会让 S3 的字段合并被整文档覆盖冲掉 | 无影响 |
| S8b | **Firestore 不可用时降级**：写等待超时（2 秒）⇒ 退回内存去重、照常交 bot，回包标 `durable: false`；连续失败熔断 60 秒，熔断期间直接走降级不再试写；影子恢复后异步补写。App 收到 `durable: false` 照常当已送达，只在诊断页记一笔；`lk.chat`（老 App）任何情况都不静默拒收 | 同上 | 影子原来是旁路，不能因为它把聊天整体卡死 | 不受影响 |
| S9 | `cc.history` 的行带上 `oseq` / `trev` / `rrev` / `state`（墓碑行只在请求声明 `pipeline2` 时回，App 据此移除；老 App 拿不到墓碑，不会画空气泡）；加 `{mode: "latest", limit, before_oseq?}`：按 `oseq` 从新往旧翻页；第一页回 `head_seq`（快照时的最大 seq），翻完后客户端从 `head_seq` 开始增量 | `voice/app_chat_shadow.py:203-260` | 迁移要「按时间的最近 200 条、拉全」；回包 14 KB 上限一页装不下，现有 `more/last_seq` 按 seq 翻页用不上 | 新增参数 |
| S10 | `cc.caps` 加 `pipeline2` | `channels/livekit.py` | 先服务端后 App 的上线顺序要可判断 | 无影响 |
| S11 | `turn_log` 一路传到所有 bot 行：`show_bot_reply` / `show_external` / `_publish_line` / `record(log=)`、`send_message` 的 `_reply` | `channels/livekit.py:414, 454-472`、`core/bot.py:406` | 删掉 G4 时间窗以后，飞书 / inbox 接手那几轮的 `ccm-` 回复要靠它才有「N 步」入口 | 老 App 忽略 |
| S12 | 守护测试：禁 `int(time.time() * 1000):x` 起 id；三条用户入口都经 S8 | `tests/` | 防回退 | — |

服务端改完在 feature 分支上补测试，**不重启 bot、不合 main**；要上线验证时回报 jarvis，由 jarvis 合并和重启。App 从第 4 步起要连新服务端才能真用（新 App 遇到老服务端只读），所以**第 2 步做完就要有一个跑 feature 分支的测试 bot**（拍板点 9，硬阻塞）。

---

## 6. 实施计划

App 和 CloseCrab 各开 `feat/chat-pipeline` 分支，每一步一个提交（或一小串），每一步交 tommy 在 feature 分支上编、三台设备装、跑回归；全部过了 §0.2 再合回 main，合之前回报 jarvis。

**测试先行**：今天的四个问题先写成在旧代码（73eb623，11c3f8d 之前）上稳定失败的测试，新代码全过才算完成：

| 今天的问题 | 测试 | 旧代码上 |
|---|---|---|
| 18:29 切回来黑屏 | U5、U6 | 失败（超时 / 视口与内容不相交） |
| 18:38 发出去往下沉、消失 | U1 | 失败（锚定行帧间位移 > 0.5pt 或离开视口） |
| 18:41 发送后键盘收起 | U11 | 失败（发送后不是第一响应者） |
| 连发同样的「hi」 | 离线 `CCChatStoreTests`「同文连发」（对照旧 `CCChatSyncRules.lines` 复现被吞）＋ U2 | 失败 |

| 步 | 做什么 | 怎么验 | 回退 |
|---|---|---|---|
| 0 | **spike ＋ 测试钩子**：① 真机上 XCUITest 能不能跑（受管控 Mac 的 [REDACTED] 会杀模拟器，真机是唯一干净的路）；② App 内探针（§7.2）并校准：给 73eb623 写一个注入适配（直接往旧的 `CCChatHistory` / 回环里喂数据），断言写成「这一行出现之后帧间位移 > 0.5pt 或离开视口」，确认它因为 18:38 那个原因失败而不是「气泡没出来」；再往滚动层真实注入一帧 10pt 偏移，确认抓得到；③ UIKit 列表原型：真实气泡（`CCBubbleText` 装进 `UIHostingConfiguration`）＋ 真实长度分布的 200 条、自定义布局与「算出的高 ＝ 渲染的高」断言、两层模型与 `reconfigureItems` 提交、ZStack 页面结构、锚点补偿、拖动中暂缓、键盘 / 输入栏 inset 补偿、进房间收敛、长按全选和表情浮条、发送同步上屏和同步清字（拼音、手写）、长文分块接收、行模型 ＋ 计数器；④ Mac：同一仓库 ＋ SwiftUI 列表 | 判定原型通过：真机 iPhone 上 U1、U5、U7、U8、U9a、U9b、U10、U11、U14、U15 各跑 10 次全过；Mac 上 U1、U5、U15 各 10 次全过。XCUITest 跑不起来时用探针 JSON ＋ 录屏判。iPhone 不过 ⇒ 停下回报；Mac 不过 ⇒ 记下、按拍板点 13 进第二期 | 原型不进 main |
| 1 | R12 ＋ R15：UI 测试 target、假服务端、U1–U15；离线守护测试（禁用符号这一部分；「行视图入参约束」那部分随第 3 步的 `CCRowView` 一起加） | 上表四项在 73eb623 上各跑 5 次都失败，录屏存档 | 只加测试和测试钩子 |
| 2 | 服务端 S1–S12 ＋ 测试（CloseCrab 分支）；**测试 bot 就位**（拍板点 9） | 服务端单测；测试 bot 上跑通 | 分支不合 main |
| 3 | R1 ＋ R4 ＋ R16 ＋ R13 ＋ R11 ＋ R18：仓库、行模型、自写处理器、计数器、新文件与拉全启用；`ChatView` 改读仓库，排序 / 列表先照旧 | 离线：合并交换律（已确认行）、字段版本号、待挂、拉全 / 拉不全两种；U15（S11）开始有数 | 开关切回老界面（老文件没动过） |
| 4 | R2 ＋ R3 ＋ R5 ＋ R17：打字走 `cc.post`、删 G1–G9、发送状态机 | 离线：同文连发 N 条得 N 条、回执乱序、未确认核对、重发幂等；R15 全过；U2 过 | 分支内回退 |
| 5 | R6 ＋ R7 ＋ R8 ＋ R9：两段排序、UIKit 列表、去动画、行高缓存 | U1、U3–U10、U14 过；S4 达标 | 列表单独回退（开关切回老列表） |
| 6 | R10：输入区 | U11–U13 过；iPad 外接键盘、Mac | 小改 |
| 7 | 全量回归、Instruments 能耗记录；回报 jarvis 准备合 main | §0.2 全部条款过 | — |

**工作量**（含离线测试和 UI 用例，不含 tommy 真机时间；两轮评审都认为偏乐观，已上调）：

| 步 | 估计 |
|---|---|
| 0 | 2 天 |
| 1 | 2 天 |
| 2 | 2.5 天 |
| 3 | 2.5 天 |
| 4 | 1.5 天 |
| 5 | 3 天（iPhone / iPad UIKit 列表 ＋ Mac 接仓库）；Mac 第二期移植 `NSCollectionView` 另计 3–4 天 |
| 6 | 0.5 天 |
| 7 | 0.5 天 |
| 合计 | **约 15 天**（Mac 第二期另计 3–4 天），外加每步一轮 tommy |

### 风险

- **UIKit 列表里装 SwiftUI 气泡**：长按全选、表情浮条、引用跳转用的是 SwiftUI 坐标（`onGeometryChange` 在命名坐标系里报位置），放进 `UIHostingConfiguration` 后坐标换算要重接；Element X 是同一种组合、有长按菜单，说明可行，但工作量在第 0 步要量清；
- **真机 UI 测试能不能跑**：受管控 Mac 上模拟器被 [REDACTED] 拦，真机 XCUITest 也要先验；跑不了就退回 App 内探针自判 ＋ 固定手动脚本 ＋ 录屏；
- **服务端先上线**：S1–S12 要先合进 main 并重启（由 jarvis 做），之后才能发新 App；过渡期老 App 照常可用（全部向后兼容）；
- **测试 bot 是硬阻塞**：第 2 步之后没有它，tommy 只能验假服务端用例；
- **老数据**：12-10 之前只在本机的记录在新界面里看不到（老文件保留，拍板点 7）；
- 每一步都要 tommy 一轮。

---

## 7. 测试策略

### 7.1 纯逻辑（docker，`swift:6.2-noble`）

store 写成「事件进、状态出」的纯逻辑（不依赖 SwiftUI / LiveKit），放 `VoiceAgent/CloseCrab/`，跟现有 42 个离线测试同一套跑法：

- 合并：已确认行的同一份数据从实时、补拉、旁路以任意顺序到达，结果相同（交换律，枚举全排列）；各字段组版本号旧的不覆盖新的；只带部分字段的数据不动没带的组；正文只变长或变完整；
- 本机发送：连发 N 条同样的字，得到 N 条、顺序不变；回执乱序到达不改顺序；失败重发同 cid；
- 待挂：附属物先到、行后到，行第一次上屏就是完整的；
- 排序：设备时钟偏 ±1 小时，顺序不变；已上屏行的相对先后在任何事件序列下不变；
- 老数据：升级后按服务端影子整份重建，本机录音按 `ccv-<clip>` 重新挂上；
- 守护（R15）：App 源码里出现 `resolveMine` / `appEchoWindow` / `matchPrefix` / `replyGrace` / `isRemoteVoice` / `botReactionsOnMine`、或挂在行数上的动画即失败（服务端过渡期继续发 `hint`，App 不读）；
- 量字缓存：沿用 `CCTextFitRulesTests` ＋ `CCTextMeasureBench`。

### 7.2 界面回归（XCUITest ＋ App 内探针，tommy 在真机上跑）

加 `VoiceAgentUITests` target。App 带启动参数 `-ccUITestFixture <脚本名>` 时不连 LiveKit，仓库由一个**假服务端**按脚本喂事件（回执延迟、乱序、补拉、旁路包、服务端重启都可配）。不依赖网络和 bot，可以反复跑。

**量法：判定在 App 里做，测试只读结论。** XCUIElement 每取一次 frame 都要跨进程拍一次界面快照，几十毫秒起步，做不了每帧采样（第一轮评审 B5 / C9）。所以：

- **App 内探针**（只在测试构建里编进去）：iPhone / iPad 上列表是 `UICollectionView`，探针在 `CADisplayLink` 的同一个回调里读滚动位置和各行的布局位置（同一帧、同一来源）；**动画期间读表现层**（`layer.presentation()` 的 bounds 和输入栏的表现层 frame）——模型值在动画块里会立刻跳到终值，只读模型值会把键盘 / 跳转动画判成「瞬间完成、无空白帧」；Mac 的 SwiftUI 列表用 `onGeometryChange` ＋ `onScrollGeometryChange` 各自打帧号，只拿同一帧的数据相减。按 §0.2 的口径在 App 里直接判定——锚定行帧间位移、是否离开视口、视口是否与内容相交、行高变化、行视图 `body` 计数、量字缓存未命中——登记表是不可观察的普通类（不让探针自己触发重新求值、污染 S11 计数）；结论写进一个独立的 1pt UIKit 视图的无障碍值（`accessibilityIdentifier = "cc.probe"`，不放进聊天视图树），测试读它断言；明细同时写进 App 沙盒里的 JSON，失败时附进测试结果；
- **首屏时间**：从触发（进房间 / 切回来）到探针第一次判到「视口与已渲染行相交、且锚定行在应在位置」的那一帧，`os_signpost` 区间，真机上用 `XCTOSSignpostMetric` 读（它只量区间时长，正适合这一条；S11 的计数不用它）；模拟器上只看相对回归；
- **S10**：探针记录「回车处理函数返回」与「新行第一次出现在布局里」之间隔了几次渲染提交，必须是 1；
- **输入框身份**：测试构建给输入框（iOS `CCPasteTextView`，Mac `CCComposingTextView`）一个实例序号，挂在 accessibilityValue 里；
- **键盘**：模拟器固定关掉「连接硬件键盘」；断言看「输入框是否第一响应者」＋ 实例序号，不看软键盘在不在；
- **录屏**：测试 runner 里起不了 `simctl`，由宿主机上的脚本包住 `xcodebuild test`，真机用 QuickTime / `xcrun devicectl` 录，存档供人看。

| 用例 | 内容 | 条款 |
|---|---|---|
| U1 | 贴底时连发三条「hi」，回执晚 2 秒到 | S1、S3、S10 |
| U2 | 连发三条同样的「hi」后断线、补拉，再引用第二条、让 bot 回点第二条 | 铁律一、S1 |
| U3 | 待发 → 已送达 → 未确认 → 失败 → 重发，测行高 | S2 |
| U4 | 播放 / 暂停 / 待播、长按全选再取消，测行高 | S2 |
| U5 | 200 条记录，进房间 / 切房间 / 切设置 / 退后台再回来，各 5 次 | S4 |
| U6 | 冷启动后第一次进房间（量字缓存空） | S4 |
| U7 | 往上翻 3 屏，bot 来新消息、回复变长、回执到达；视口上方一行加表情、附件元数据晚到 | S5、S1 |
| U8 | 往上翻 3 屏，自己发一条 | S5 |
| U9a | 往上翻着时，补拉往中间插入 5 条 | S6 |
| U9b | 贴底时，补拉往中间插入 5 条 | S6 |
| U10 | 点引用块（本机有 / 本机没有 / 服务端也没有），之后再来一条新消息 | S7 |
| U11 | iPhone 连发三条，输入框全程是第一响应者 | S8 |
| U12 | 打一半字，挂上引用、选附件、再撤掉，输入框实例序号和光标不变 | S8 |
| U13 | 往下拖 / 往上拖列表都收键盘；点背景收；点气泡不收；新消息贴底时不收 | S9 |
| U14 | 贴底时弹 / 收键盘、挂 / 撤引用条、输入框三行变一行、「处理中」卡片出现消失 | S1（容器变化） |
| U15 | 200 条时来 1 条新消息；改 1 行的状态、加 1 个表情、回复变长 | S11 |

iPhone 跑全部；iPad 跑 U1、U5、U11–U14（外接键盘用 `typeText("\n")`）；Mac 本期跑 U1、U3、U4、U5、U12、U15（豁免 S5–S7，§4.3）。

**极端情况**（离线 `CCChatStoreTests` 为主，能上 UI 的上 UI）：断线重连（含发送中断线、回执丢失）、发送中被杀（服务端收到 / 没收到两种）、两台设备同时发（含同一个人 iPhone ＋ Mac 几乎同时发同样的字）、补拉与实时乱序、服务端重启（含 seq 时钟回拨）、回复中途重连（半截流）、引用被清掉的消息、时钟偏 ±1 小时、2000 条影子 ＋ 频繁改表情——每一种都有对应的事件序列，断言：同一 id 只有一行；已显示行的相对先后不变；正文只会变长或变完整；字段组版本号旧的不覆盖新的。

### 7.3 性能

仓库、行视图、量字器打 `os_signpost` 和计数器：进房间到首屏、发送到上屏、每条消息触发的行求值次数和量字次数。真机上 `XCTOSSignpostMetric` 断言 S4（只量区间时长），S11 的计数由探针断言（首次跑先记基线），Instruments（Time Profiler、Energy Log）看一条消息到达的 CPU 和能耗，记进附录 B。

---

## 8. 保留什么、重写什么

| 保留 | 重写 / 删除 |
|---|---|
| 气泡视图（`CCBubbleText`、长按全选、表情浮条、引用块） | `ChatView.rows` 的现拼和整列排序（铁律三的头号对象） |
| 11c3f8d 的量字器与 `CCTextFitRules` | §0.1 表里 G1–G9 全部猜测逻辑 |
| `CCChatSyncRules` 的 RPC 入参 / 回包解析 / seq 推进 | `CCChatSyncRules.lines(from:)` 的跳过规则（改按 id upsert） |
| `CCAttachSender` 的上传、补传、发件箱落盘 | `CCAttachSender` 自己记聊天行（改写进 store） |
| `CCVoiceClips` 录音与播放 | 三张旁表单独存（并进 item 字段） |
| 输入框 `CCPhoneTextView`、Mac `CCMacComposer` | 发送路径上的 `setTyping(false)` |
| | `Session.send(text:)`、SDK 默认 `TranscriptionStreamReceiver`、`Session.messages` 在聊天里的用途 |

---

## 9. 拍板情况

12-16 18:58 Chris 定了流程：设计稿正本放 CloseCrab，在 `feat/chat-pipeline` 分支上按步做，前六个拍板点**先按推荐做**，做下来行不通就停下来回报：

1. 打字走 `cc.post` —— 按推荐（评审后进一步：不再保留 `lk.chat` 兜底，新 App 要求新服务端）；
2. **列表：原定先做方案 A（纯 SwiftUI），研究后改成 iPhone / iPad 用 `UICollectionView` ＋ `UIHostingConfiguration`、正向、显式补偿锚点**（§3.3、§4.3）——三轮评审都卡在 SwiftUI 锚点的未写明行为，五家成熟实现没有一家用 SwiftUI 懒列表做时间线，连 SwiftUI 应用 Element X 都用 UIKit 列表。按 Chris「按更成熟的做法改」先这样做，请确认；
3. 服务端回包带 `seq` / `ts` —— 按推荐，扩成 S1–S12；
4. 新消息不加动画 —— 按推荐；
5. 加 UI 测试 target —— 按推荐，判定改在 App 内探针里做；
6. 重启后没发出去的标失败、点了重发 —— 按推荐，之前先用 `cc.line.get` 核对一次服务端是否已收到。

还要 Chris 确认的：

7. **老数据按服务端重建**：新界面只显示服务端影子里有的（12-10 影子建立之后的）；之前只在本机的记录在新界面里看不到，老文件保留、切回老界面能看；指向老记录的引用跳不回原消息，只显示快照。替代方案只有「按文字猜着合并」，违反铁律一。推荐重建。
8. **回执往返期间恰好来了别人的消息**（约 100 ms 窗口）：本机这条留在那条下面，跟服务端顺序不同，重建时自动一致。推荐接受——换来已显示的行永远不被挤下去。
9. **测试 bot（硬阻塞，第 2 步之前要定）**：新 App 遇到老服务端只读，第 4 步起 tommy 必须连跑 feature 分支的服务端；需要 jarvis 起一个测试 bot，或者允许服务端改动先合 main 并重启（全部向后兼容）。
10. **键盘「一拖即收」而不是「跟手收」**：跟手收要把输入栏改成 UIKit 钉在键盘上（Signal），超出这次范围；Element X 也是一拖即收。推荐先一拖即收。
11. **Firestore 出故障时**：推荐降级成「照常能发、回包标 `durable: false`、服务端重启后可能让 bot 收两遍」（S8b），而不是「发不出去」。
12. **服务端重启时还没真正交给 bot 的消息**：推荐「不自动重交、在所有设备上显示失败、人点了重发 ＝ 发一条新的（旧的删掉）」（至多一次），而不是自动重交（至少一次）——后者可能让 bot 把一件事做两遍（S8、S8c）。
13. **Mac 这一期豁免 S5–S7**：保留 SwiftUI 列表、接同一个仓库；往上翻着时新消息会让内容上移（现状也是这样）、补历史和跳转不保证锚点；第二期移植 `NSCollectionView`（3–4 天）后补齐。推荐先这样（三个现象都在 iPhone 上）。

---

## 10. 出处

开源实现的出处见 §3 末尾（[t*] Telegram、[e*] Element X / Matrix Rust SDK、[s*] Signal、[m*] Mattermost、[st*] Stream、[x*] exyte）。

- [a1] Apple `ScrollAnchorRole`。https://developer.apple.com/documentation/swiftui/scrollanchorrole
- [a2] Apple `ScrollPosition` / `scrollPosition(id:anchor:)`。https://developer.apple.com/documentation/swiftui/scrollposition

本仓库与服务端：

- LiveKit Swift SDK 2.17.0（`client-sdk-swift` `f07831a`）：`Sources/LiveKit/Agent/Session.swift:98-99, 335-346`；`Agent/Chat/Send/TextMessageSender.swift:41-51`；`Agent/Chat/Receive/TranscriptionStreamReceiver.swift:152-157`；`DataStream/StreamOptions.swift:36-65`
- CloseCrab `closecrab/channels/livekit.py`：`:351-372`（`_publish_to_other_devices` 不回给发送方）、`:755-797`（`lk.chat` → `cca-<流 id>`）、`:1030-1075`（`cc.post` 解析与幂等）；`closecrab/voice/app_chat_shadow.py:39-40`（seq 单调）

---

## 附录 A　评审记录

### 第 1 轮（12-16 晚，三个独立评审，只给设计稿和代码路径）

评审 A 看编号、排序、服务端；评审 B 看列表、界面稳定性、键盘、测试量法；评审 C 做故障模式推演。三份结论都是「还不能开工」。

| # | 发现 | 级别 | 改法（落在哪） |
|---|---|---|---|
| 1 | 排序：没拿到 `oseq` 的行冻结在「最大值 ＋ 1」，退后台回来先发一句、补拉晚到，离线期间的 bot 消息会永久排在这句下面；同一行从实时先到还是从补拉先到，两台设备排得不一样（A1、C1） | 高 | 改成「已确认段按 `oseq`、待发尾段压底」，实时行随属性带 `oseq` 到达（§4.6、S7） |
| 2 | 同一行再来时正文用哪一份没规定：重连时 SDK 把半截正文标成 final 交上来；补拉的截短版不能盖完整版；超过一个分块的长文可能只剩最后一块（A2、C2） | 高 | 版本号 `rev` / `trev` ＋ 正文优先级；自写接收器 `readAll()`，断流丢弃（§4.7、R16） |
| 3 | 待挂表、表情「后到覆盖先到」本身就是按到达先后（A3） | 高 | 所有数据带版本号，旧的不覆盖新的（第 2 轮再细化为按字段分组的 `trev` / `rrev`）（铁律一第 5 条、S3、S4） |
| 4 | 服务端重启：`_last_seq` 从 0 起、`record()` 不等 `load()`，seq 可能倒退；去重表全在内存、影子 2 秒才落盘，重发会让 bot 收两遍；语音路径不在去重范围（A5、A7、C3） | 高 | S6（seq 持久化单调）、S8（三条路交 BotCore 前同步写 Firestore「已收到」） |
| 5 | 兼容：去掉 `hint` 会让老 App 的表情挂不上；新 App 配老服务端没有退路（A10、C4） | 高 | 老 App 退场前继续发 hint；`cc.caps` 加 `pipeline2`，先服务端后 App（S4、S10、§4.6） |
| 6 | 迁移：影子 12-10 才建，丢的不只是「30 天以前」；先清后拉会在离线时看到空列表；待发 / 失败 / 未发出的录音没有去处；补拉游标要清零；老引用跳不回去；R11 与可回退的步骤捆在一起（A8、C5） | 高 | 先拉全再原子替换、拉不到保持只读；待发尾段带过去；游标清零；R11 单独最后一步；拍板点 7 改口径（§0.1「老数据」） |
| 7 | 列表 A：同时保留全局底锚和按 id 定位，往上翻时底锚仍生效，S5 必挂；`scrollPosition(id:)` 的保持语义被读过头（Apple 只列了重排、尺寸变化、初次布局）；锚切换本身会吸附跳动（B1） | 高 | 一个位置绑定、只按状态切 `sizeChanges` 锚；中间插入单独事务 ＋ 补偏移；**第 0 步真机 spike 判 A**（§4.3、§6） |
| 8 | 程序滚动后状态不切换会出错（自己发完仍是「往上翻」、跳回原消息后被下一条拽走）（B2） | 高 | idle 时一律按几何重判；发送后 ＝ 贴底，跳转后 ＝ 往上翻着（§4.3） |
| 9 | S1 字面写成「y 不许增大」，人拖动、容器变化、卡片淡出、中间插入都违规，测不了（B3、A9） | 高 | 改成「静止期锚定行帧间位移」，容器变化单列；卡片挪出滚动内容（§0.2、§4.3） |
| 10 | 进房间只靠 `initialOffset` 等于退回 18:29 的老路（B4） | 高 | 布局完成后再显式贴底一次（§4.3） |
| 11 | 量法做不出：XCUIElement 取 frame 几十毫秒起步，16 ms 采样不现实；`onAppear` 不等于看得见；runner 里起不了 simctl；Mac 输入框类名写错（B5、C9） | 高 | App 内探针自判、测试只读结论；首屏以「视口与已渲染行相交」那一帧计；宿主机脚本录屏（§7.2） |
| 12 | 行高还会被状态改：时间分隔行按相邻时间现算、播放控制那一排有无随「最新一条」变、附件缩略图加载后变高（B6、C7） | 中 | `stamp` 冻结字段；播放控制固定高度；附件占位按元数据宽高（§0.1、§0.2 S2） |
| 13 | 键盘跟手收在 SwiftUI 里大概率做不到；点空白手势挂在整个聊天区（B7） | 中 | 一拖即收；手势只挂背景（§4.5，拍板点 10） |
| 14 | 发送路径隔了一跳异步，S10 不保证（B8） | 中 | `shouldChangeTextIn` 里同步写仓库、清字（§4.5） |
| 15 | 回执丢失（1502 / 1503）会误报失败（C6） | 中 | 加「未确认」态，`cc.line.get` 自动核对（§4.7、S5） |
| 16 | 引用取回的行插进列表会被 200 条上限立刻裁掉；改表情把老行「复活」（C8） | 中 | 取回的只在小页显示；比本机最老还早的补拉行不插列表（§4.6、§4.9） |
| 17 | 漏了两处 fid 生成（`livekit.py:752`、`zello_voice_sidecar.py:947`）；S7 漏了四条发行路径；「SDK 读不到属性」说法不准——自写接收器就读得到（A4、A6） | 中 | S1 覆盖五处；S7 覆盖全部发行路径；改用属性而不是旁路包（§5.1） |
| 18 | 还剩一处按位置猜：没有 fid 的「最后一条」当成正在播（A10）；补拉时新触发被直接丢弃（C11） | 中 | G8、G9 |
| 19 | 测试先行要先有注入点；「旧代码」指哪版没定；模拟器在受管控 Mac 上可能整套跑不起来；各步不能独立上真机验；工作量偏乐观（C9、C10） | 中 | 第 0 步放测试钩子和真机 XCUITest 验证；基线定为 73eb623；测试 bot（拍板点 9）；工作量上调到约 13 天（§6） |
| 20 | `lk.chat` 兜底没有回执，会一直转圈（A10） | 低 | 删兜底，先服务端后 App（§4.2） |
| 21 | 引用的行号有两处不准（`CCChatHistory.swift` 排序在 :224）；语音 clip id 在发送时生成而不是开始录音时（A10） | 低 | 已改 |

### 第 2 轮（同晚，三个新的独立评审，加核铁律三）

结论仍是「还不能开工」，但问题从「模型站不住」收敛到「契约细节和边界」。数据层的乱序合并、半截流、引用被清、老 App 混跑、多房间内存被明确判为没有实质问题。

| # | 发现 | 级别 | 改法（落在哪） |
|---|---|---|---|
| 1 | 「先写已收到、再交 bot」：交 bot 前崩溃会让重发被判「已存在」、消息静默丢失；「已收到」与影子行不同步，重发拿不到 `oseq`（C1、A2） | 高 | 「已收到」就是影子行本身（`received` → `submitted`），交失败删掉，`received` 的重发重新交（S8） |
| 2 | Firestore 不可用时 S6 / S8 让聊天整体发不出去，老 App 的 `lk.chat` 静默丢（C2、A4） | 高 | 同步写 2 秒超时降级内存去重、照常交 bot、回包标 `durable:false`；`lk.chat` 不静默拒收（S8b，拍板点 11）；seq 改用本机小文件持久化，不依赖 Firestore（S6） |
| 3 | 语音行没人声 / 转写失败不记影子，永远拿不到 `oseq`、压在待发尾段；转写回传早于记影子（A1） | 高 | 收完字节流就记影子行（「转写中」），没人声也留行；转写回传挪到记影子之后（S8、§4.7） |
| 4 | `cc.line.get` 只查影子内存：附件最长等 30 秒期间、重启后 2 秒窗口里会误判 gone（C3、A2） | 高 | 先查 `_posts` 回 `pending`，再查影子行（S5）；断线时停在「未确认」、重连自动同 cid 重发（§4.7） |
| 5 | 规则 2 会吞掉新设备首次补拉的整段历史（C4） | 高 | 只在本机已满 200 条时生效（§4.6） |
| 6 | 往上翻着用顶锚，挡不住锚定行**上方**的变化（表情、附件晚到、估高修正）；先渲染再补偏移至少跳一帧（B1） | 高 | 按变化位置选锚：上方变化单独事务、临时底锚提交；估高修正列为 spike 专项（§4.3） |
| 7 | 程序滚动与「非 idle 按往上翻着」打架：贴底发送时 `scrollTo` 的动画期间锚被切走，重现 18:38；往上翻着发送滚不到底被判回往上翻着（B2） | 高 | 状态机显式维护：贴底发送不调 `scrollTo`、交给底锚；往上翻着发送在同一事务里先切贴底再无动画滚；跳转后状态优先（§4.3） |
| 8 | S11 缺落地约束：行是带闭包的 `ChatView` 方法、直接读 `slot` 和单例，id 数组一变所有已建行都重算（B4） | 高 | 行视图入参只许模型 ＋ 纯值 ＋ 环境动作对象，禁读 `slot` / 单例，加进守护测试；新回复到达允许 3 行（§0.3、S11） |
| 9 | 一个整行 `rev` 跟「各路只带部分字段」冲突；`record()` 重记会冲掉 `log` / `atts` / `quote` / `ts`（A3、C7） | 中 | 按字段分组版本号（`trev` / `rrev`），附件 / 引用 / `log` / 首次 `ts` 只写一次，重记合并（§4.7、S3） |
| 10 | 自写接收器按原话做不出来：`ReceivedMessage` 没有属性；默认接收器已注册同 topic，再注册会抛错（A5） | 中 | `receivers: []` ＋ 公开的 `room.registerTextStreamHandler`（§4.7、R16） |
| 11 | S9 一页装不下 200 条，现有翻页按 seq 用不上（C5、A6） | 中 | `before_oseq` 往回翻 ＋ `head_seq` 快照（S9） |
| 12 | `ccm-` 回复没有 `turn_log` 来源，删 G4 后飞书 / inbox 那几轮的「N 步」入口会消失（A7） | 中 | S11：`turn_log` 一路传到所有 bot 行 |
| 13 | 第 3–6 步新仓库要显示老数据，R11 在第 7 步才做，中间会重复 / 无规则；测试 bot 是硬阻塞（C6、A9） | 中 | 老数据重建挪到第 3 步，但写新文件、老文件不动，开关可回退（§0.1、§6）；拍板点 9 标为硬阻塞 |
| 14 | 往上翻着时 200 条上限会裁掉视口里的行（C8、A8） | 中 | 只在贴底或退出房间时裁（§4.6 规则 2b） |
| 15 | 量字缓存键丢了样式；「重新量」口径没定义（B5） | 中 | 键 ＝（id，`trev`，样式键，提议宽），口径 ＝ 缓存未命中（§0.3） |
| 16 | 探针帧对不齐会造假跳动；探针写进 SwiftUI 状态会污染计数；`XCTOSSignpostMetric` 读不出计数；判 A 前没校准（B6） | 中 | 内容坐标系 ＋ `onScrollGeometryChange` 同回调相减；登记表不可观察；结论放独立 UIKit 视图；先在 73eb623 上校准（§7.2、§6） |
| 17 | spike 标准不够：缺 U10 / U14 / U15、上方变化、Mac；要用真实气泡和真实长度（B7、C12） | 中 | 第 0 步判定标准扩充（§6） |
| 18 | 40pt 贴底区只换锚不吸附会留永久的缝（B3） | 中 | 贴底 ＝ 离底 ≤ 1pt；松手时 40pt 内顺手吸到底（§4.3） |
| 19 | 排序键会撞、重启会重排；待发行时间分隔受时钟偏差影响；本地整份写盘违背铁律三（C9–C11） | 低 | `(oseq, id)`；本机调整过的键持久化；时差估计；落盘合并（§4.6、§0.3、R18） |
| 20 | 漏一处起 id（`livekit.py:289`）；发送键走 `AsyncButton` 不同步；`.immediately` 不分方向；录音上传完才进列表（A10、B8） | 低 | S1 六处；发送键同步；U13 按两个方向断言；录音先进发件箱（§4.5、§4.7） |

### 第 3 轮（同晚，两个新的独立评审）

数据层：第 2 轮的大部分修复核对通过（规则 2、状态机、行视图约束、自写处理器、S9、S11–S15 等）；新问题集中在 S8 协议。界面层：第 2 轮「按变化位置选锚」被判不可行。

| # | 发现 | 级别 | 改法（落在哪） |
|---|---|---|---|
| 1 | S8 的「交成功」只是排进了内存队列，`/restart` 会丢，重发却回 ok；「写影子后、标 submitted 前」崩溃又会让 bot 收两遍——两个承诺不能同时成立（A1） | 高 | `submitted` 改在 BotCore 真正开始这一轮时打；重启后的 `received` 选「至多一次」：标 `abandoned` 推给 App、人点了才重交（S8，拍板点 12） |
| 2 | `received` 的行对外可见，删掉时没有墓碑（A2） | 高 | `received` 不进 `cc.history`、不进实时推送，`cc.line.get` 回 pending；删除走墓碑（S8） |
| 3 | 影子有两个写入者（同步写 ＋ 后台整文档覆盖），会写回旧值、把删掉的行写回来（A3） | 中 | 单写队列、按 id 带版本号（S8a） |
| 4 | 同步写 Firestore 会卡住 livekit 线程的 loop（A4） | 中 | `run_in_executor` ＋ 超时 ＋ 熔断（S8、S8b） |
| 5 | `cc.line.get` 在加载期 / Firestore 故障时误判 gone（A5） | 中 | 先等加载；加载失败或降级时回 `unknown`，App 留在未确认（S5、§4.7） |
| 6 | 语音没有回执、占位行别的设备实时看不到、没人声时一件事两行（A6） | 中 | `cc.voice.transcript {status:"received"}` 当回执、推占位行、终态 `rejected`、去掉重复提示（S8、§4.7） |
| 7 | 本机序号文件：多线程、原子写、换机器、重复进程（A7） | 低 | 加锁、高水位预留、临时文件改名、缺文件时等加载取最大 seq（S6） |
| 8 | 「上方变化单独事务、临时换底锚」：Apple 没写动态切锚的时机，同一回合的多次改动会合成一帧；容器变化、拖动中也会跳；线上拿不到锚定行（B1、B2） | 高 | **整个列表方案换掉**：研究开源实现后改用 `UICollectionView` ＋ `UIHostingConfiguration`、同一次布局内显式补偿（§3、§4.3）——锚定行就是集合视图里的一个 index path，补偿在同一次 `layoutIfNeeded()` 里完成 |
| 9 | spike 判定缺 U8、输入法清字、长文分块；只改绑定不会同步清字（B3） | 中 | 判定清单补齐；清字直接设 `textView.text`（§6、§4.5） |
| 10 | 探针在旧代码上的校准可能「因为气泡没出来而失败」；两个回调不能同帧相减（B4） | 中 | 旧代码写注入适配、断言限定为「出现之后」；UIKit 列表上同一个回调读偏移和布局属性（§6、§7.2） |
| 11 | S11 与 §4.8 数字不一致（B5） | 低 | 统一为 ≤ 2：删掉 G8 后不再有随新消息转移的「最新一条」标记（§0.2） |
| 12 | 冻结的时间分隔会在裁剪、中间插入后画错（B6） | 低 | 改用 Telegram 的「邻居描述」：只有邻居变了的那一行重算（§0.1、§4.6） |

### 研究开源实现后的修订（Chris：「别闭门造车」「Telegram 做得最好」）

§3 新增六家对照（Telegram 为主）。据此改掉的原稿内容：

| 原稿 | 改成 | 依据 |
|---|---|---|
| 列表用纯 SwiftUI（方案 A），B 只做备选 | iPhone / iPad 用 `UICollectionView` ＋ diffable ＋ `UIHostingConfiguration`，正向，同一次布局内补偿锚点；Mac 本期接同一仓库、保留 SwiftUI 列表 | Element X（SwiftUI 应用）、Signal、Telegram、exyte、Stream UIKit 都用 UIKit 列表；Stream 的 SwiftUI 版每 200 条整列重建 [e1][s3][t0][st3] |
| 时间分隔冻结在行上 | 邻居描述，只有邻居变了才重算 | Telegram [t14][t15] |
| 已有行内容变 → 快照里 reload | 不碰快照，只改行模型 | Element X [e1] |
| 拖动中照常插入 | 拖动 / 惯性中暂缓，停下一次应用 | Element X [e3]、Signal [s5] |
| 键盘收起用 `.scrollDismissesKeyboard(.immediately)` | `keyboardDismissMode = .onDrag`；输入栏在 `.safeAreaInset`；frame 变化按 Signal 规则补偿 | Element X [e4]、Signal [s4] |
| 清字靠改绑定 | 与插入在同一回合直接清 | Telegram [t26] |
| 省电只写了「后台不渲染」 | 回合合并、拖动中暂缓、不可见不应用快照、无动画不跑显示链路 | [e5][e3][st2][t29] |
| 估高交给系统 | 按 id 存上次高度做估高 | Stream [st1] |

### 第 4 轮（研究并入后，两个新的独立评审；含 §3 出处抽查）

§3 抽查 14 处出处，12 处准确，2 处说多了（已改）。

| # | 发现 | 级别 | 改法（落在哪） |
|---|---|---|---|
| 1 | 在 `submit_from_channel` 入口打 `submitted` 等于「排进队列就算交」；飞书接手的那一轮有好几个出口（文字命令、回答提问、急停、播放口令、启动未就绪）根本不经过 `handle_message`；`submitted` 没落盘就开跑，崩溃后会被当成没交（A1） | 高 | `msg.metadata` 带「已接收」回调，所有出口在继续前调它并等写盘；正常返回却没调过的兜底标 `submitted`；只有还停在 `received` 的才因异常标失败（S8） |
| 2 | 把 `received` 行藏起来会让补拉游标越过它或死循环，同一个人的另一台设备要等 bot 忙完才看到自己的话（A2）；语音又要求 `received` 时就可见，自相矛盾（A6） | 高 | **不再隐藏**：`received` 行照常对所有设备可见，状态（received / submitted / abandoned / failed / deleted）随正文版本号同步（S8） |
| 3 | `abandoned` 之后重发沿用老 `oseq`，隔天重发的消息会插回一天前（A3） | 中高 | 重发 ＝ 新 cid 发一条新的，旧行 `cc.line.drop` 删除（S8c） |
| 4 | App 合并规则把墓碑 / `abandoned` 也当成已送达；行状态不在任何版本号组里（A4） | 中 | 状态归入 `trev` 组；`abandoned` / `failed` 显示失败、正文保留；`deleted` 只在人点重发后移除（§4.7） |
| 5 | 服务端重启引起的断线自动重发，与「不自动重交」冲突；`cc.post` 没等影子加载（A5） | 中 | 三条入口都先等加载；重启前留下的 `received` 再收到重发回 `abandoned`（S8） |
| 6 | 已有行内容变时只改行模型、靠格子自适应改高：改高默认带动画、由集合视图择时执行，落在我们的补偿之外；拖动中也拦不住（B1） | 高 | 两层模型：控制器持有「已提交」显示状态；会改高度的变化在 `performWithoutAnimation` 里 `reconfigureItems` 提交再补偿；`selfSizingInvalidation = .disabled`（§4.3） |
| 7 | 键盘方案是 Element X（倒置、挤 frame）和 Signal（改 inset）各拿一半，正向列表挤 frame 补偿对不齐键盘曲线（B2） | 高 | 照 Signal：列表铺满，`contentInset.bottom` ＝ 键盘 ＋ 输入栏，同一动画块里改 inset 和偏移（§4.3） |
| 8 | 长按浮层、全选、表情浮条依赖 SwiftUI 环境和命名坐标系，放进 `UIHostingConfiguration` 会静默退回系统菜单；滚动时 `onGeometryChange` 不触发（B3） | 高 | 每格显式注入；锚点位置由控制器从布局属性换算后推送；滚动关浮层改用 `UIScrollViewDelegate`；守护测试；原型必须包含（§4.3、§6） |
| 9 | 进房间一次 `layoutIfNeeded` 收不住估高误差；跳转动画途中目标漂移（B4） | 中 | 进房间最多 3 次收敛后才显示；跳转先无动画建出目标行再短动画（§4.3） |
| 10 | Mac 只用底锚，设计上违反 S5，又把 U7 列进验收；三处用例清单不一致（B 的 Mac 部分） | 中 | 本期 Mac 明确豁免 S5–S7，用例统一为 U1、U3、U4、U5、U12、U15（§4.3、§6、§7.2，拍板点 13） |
| 11 | [e1] Element X 每次更新重建全部条目，不能当「≤ 2 行」先例；[e3] 实时时间线只在拖动时暂缓（出处抽查） | 低 | §3.2、§3.3、§0.3 改正说法 |

### 第 5 轮（两个新的独立评审，只看高 / 中）

| # | 发现 | 级别 | 改法（落在哪） |
|---|---|---|---|
| 1 | §0.3 让行视图读 `CCRowModel`，§4.3 又说格子显示控制器提交的 `CCRowLook`，两层模型实际没生效（B1） | 高 | 行视图只读 `CCRowLook`，§0.3 和 R15 一起改（§0.3） |
| 2 | 没定布局；自适应高度下新行在视口外只有估高，补偿后量出真实高度又会挪（B2） | 高 | 照 Signal 用自定义布局，行高在提交时由量字器 ＋ `CCRowMetrics` 同步算好，不用自适应高度；测试构建断言「算出的高 ＝ 渲染的高」（§4.3） |
| 3 | 现在的 `VStack` 页面结构下 `.ignoresSafeArea(.keyboard)` 不起作用；inset 没算快捷回复条 / 播放条 / 安全区；输入栏行数变化带动画会盖住最后一行；SwiftUI 键盘避让与 UIKit 动画块不是同一个时钟（B3） | 中 | 改 ZStack、`contentInsetAdjustmentBehavior = .never`、inset 统一由控制器算；行数变化同步改；时钟对齐在第 0 步实测，对不齐由控制器统一摆输入栏（§4.3） |
| 4 | 探针读模型值看不到动画过程，会假通过（B4） | 中 | 动画期间读表现层（§7.2） |
| 5 | 回调兜底标 `submitted`：飞书那条路把异常接住、正常返回，会把吞掉的消息报成已送达（A1） | 中高 | 兜底改标 `failed`；所有合法出口显式调回调；守护测试逐个核对 `return`（S8） |
| 6 | 行状态没有载体（S3 / S7 / S9 没加），`rejected` 没映射，§4.7 一处说法自相矛盾（A2） | 中 | `state` 进影子、`cc.state` 进实时属性、补拉行带上；墓碑行；§4.7 修正（S3、S7、S9、§4.7） |
| 7 | 状态推送会发回老 App 的发送方，被当成另一台设备的话多画一个气泡（A3） | 中 | App 用参与者属性声明 `pipeline2`，状态只推给声明了的设备；`lk.chat` 的行不回推发送方（S8） |
| 8 | 「新 cid 发一条 ＋ 删旧行」两个调用不原子：被杀会留重复、两台设备同时点会发两遍、删除没校验（A4） | 中 | 合成一次 `cc.post {cid, replaces}`，服务端比较并交换（S8c） |
| 9 | 回调在飞书路径上传不过去；旁表键按毫秒会串（A5） | 中 | 合成消息 id 用 `new_line_body()`，回调按它挂；S1 变七处（S1、S8） |

### 第 6 轮（收口检查，一个新的独立评审，只找高优先级）

结论：**没有新的高优先级问题**；第 5 轮的修复与代码对得上（`receivers: []`、飞书路径全程 `await`、合成 id 挂回调、seq 毫秒量纲均已核对）。剩下的残留和中等问题已在本版改掉：

- 自适应高度时代的两句残留（按 id 存估高、进房间最多 3 次收敛）删掉，改成「显示前全部行高同步算完、布局里没有估高」，冷启动首屏 U6 加进第 0 步判定；
- §4.1 旁注改成行视图读 `CCRowLook`；删掉 `isLatestReply` 字段和 U4 里「成为最新一条」；
- 墓碑行（实时、补拉）只发给声明了 `pipeline2` 的设备；
- 三条用户入口等影子加载最多 2 秒，超时按 S8b 降级；
- R6、R9、§7.1 守护名单的旧稿残留改正；Mac 由一个轻量提交器提交 `CCRowLook`；R15 的「行视图入参约束」随第 3 步加。

六轮下来，问题从「模型站不住」（第 1 轮）收敛到「契约细节」（第 2–5 轮）再到「没有新的高优先级问题」（第 6 轮）。界面层还有两处只能在真机上定的未知数，已写进第 0 步的判定：SwiftUI 键盘避让与 UIKit 动画块能否逐帧对齐；冷启动 200 条同步量完能否进 300 ms。


---

## 附录 B　实施记录

（每完成一步、或中途要停时写在这里，保证下一个人接得上。）

| 时间（HKT） | 步 | 分支 / 提交 | 状态 | 下一步 |
|---|---|---|---|---|
| 12-16 晚 | 设计稿 | CloseCrab main（正本）/ App main（只留链接） | 六轮独立评审收口（附录 A）；§3 并入六家开源实现的研究 | — |
| 12-16 晚 | 分支 | 两个仓库都建了 `feat/chat-pipeline`（从当时的 main 切出，尚无提交） | 已推到远端 | — |
| 12-16 晚 | 拍板 | — | Chris 20:01：列表改 UIKit 集合视图（2）、起测试 bot（9）、老记录只保留不合并（7），其余（8、10–13）按推荐 | — |
| 12-16 晚 | 测试 bot | CloseCrab `feat/chat-pipeline` ad871e7（配置里没有 inbox 的 bot 不注入 Inbox 说明）；worktree `~/CloseCrab-lab` | `jarvis-lab` 在 cc-tw 跑起来：主通道 web（127.0.0.1:8811）＋ LiveKit 房间 `jarvis-lab`，claude-sonnet-5，work_dir `~/jarvis-lab-work`（项目级 settings 禁 inbox-send），自称 jarvis-lab 已核对；cron-daemon 仍只有一个；Firestore 只新增 `bots/jarvis-lab`（`channels.discord` 里只放了 TTS 音色、无令牌——TTS 代码只从那里读音色） | 停：`pkill -TERM -f "closecrab --bot jarvis-lab"`（只停它） |
| 12-16 晚 | 第 0 步 | App `feat/chat-pipeline` da6de40；worktree `~/agent-starter-swift-pipeline` | 原型代码交 tommy：`CCChatListRules`（38 条离线测试过）＋ `Chat/Spike/`（UIKit 列表、探针、「自检」12 项）；启动参数 `-ccSpike YES` | 等 tommy：编译、iPhone 自检 ×3、iPad 自检、录屏、真机 XCUITest 能否跑。还欠：探针在 73eb623 上的校准（需要给旧代码写注入适配）、Mac 的接仓库原型 |
| 12-16 21:5x | 第 0 步 | App 93ef9be | **通过**（判定见下文「第 0 步判定」） | 进第 1 步 |
| 12-16 22:xx | 第 1 步 | App eab980b | 守护测试 R15 `Tests/CCChatGuardTests.swift` 写下（测试先行）：扫 `VoiceAgent/`（`Spike/` 与注释除外），在现有代码上 7 条全失败——`appEchoWindow`（CCChatSyncRules）、`resolveMine`（CCReactionRules / CCBotReactionBook）、`botReactionsOnMine`（CCChatSync / CCChatSyncRules）、`matchPrefix`（CCQuoteRules）、`replyGrace`（CCTurnSteps）、`isRemoteVoice`（CCHistoryAudioRules / ChatView）、挂在 `rows.count` 上的整区动画（ChatView）；第 4 步删完 G1–G9 必须 7/7。已要 tommy 把临时 UI 测试工程 `/tmp/SpikeUITest` 传到 `step1/uitest/`（不含签名材料） | 收到后入库成正式 UI 测试工程（只 iPhone、Mac 两项）；真 `CCChatStore` 的假服务端夹具随第 3 步一起来；旧代码对照不再每版跑（Chris 21:52） |
| 12-16 23:xx | 第 1 步 | App c8294f2；旧代码对照分支 `test/legacy-73eb623` 221a033（73eb623 ＋ 同一测试页） | UI 测试工程入库 `UITests/`（独立工程，零依赖零签名；只测 iPhone XCUITest ＋ Mac 命令行，跑法在 App `Tests/README.md`「界面回归」）；测试页 `Chat/UITest/CCUITestScreen`（`-ccUITest YES`，真 `ChatView` ＋ `ChatInputView`、200 条，App 内判定）：`testU5BlankIphone5Rounds`（U5/U6 黑屏）、`testU1U11SendIphone5Rounds`（U1 下沉 ＋ U11 收键盘，UI 测试真打字回车；旧发送路径不连房间时 SDK 不回环，测试页在输入框被清空时补一行模拟回环，第 4 步删）；离线 `Tests/CCSameTextTests.swift`「连发同样的 hi」在旧代码上 **4/5 失败**（docker 已跑，确定性，G1 吞同文）。U2 要假服务端，随第 3 步 | 等 tommy：A＝旧代码分支、B＝feat 各跑两条 ×5，结果 `step1/legacy-221a033/`、`step1/feat-c8294f2/` |
| 12-16 22:3x | 第 2 步（服务端第一批） | CloseCrab `feat/chat-pipeline` 6455709 | S1（`new_line_body`，七处全换 ＋ S12 守护）、S2（`cc.post` 回执带 oseq/trev/ts/state）、S3（影子 oseq/trev/rrev/state，重记合并、没变不拿新 seq、老行补 oseq）、S5（`cc.line.get`）、S7（`lk.transcription` 带 `cc.*` 属性，全部发行路径）、S9（`cc.history` latest 按 (oseq,id) 翻页）、S10（caps 加 `pipeline2`）；S8 只做了简化版（先记影子 received、交给 BotCore 后 submitted，未做「等写盘」和每个出口回调）；S6 / S8a / S8b / S8c / S11 未做。单测：新增 `test_app_chat_pipeline.py` 12 条全过，相关 311 条过（`test_app_status` 3 条在改动前就失败，与此无关）。**jarvis-lab 实测**（Python LiveKit 客户端以 App 身份进房）：caps＝`["quote","react","pipeline2"]`；连发三条 hi ⇒ 三个 `cca-<cid>`、三个不同 oseq；同 cid 重发回同一回执；`cc.line.get` line / gone 正确；latest 回 6 行顺序对、用户行已变 submitted；bot 三条回复的 `lk.transcription` 都带 cc.oseq/trev/rrev/ts/log | 进第 3–4 步（App 仓库） |
| 12-16 23:2x | 第 1 步结果 | 旧代码 A＝`test/legacy-73eb623` 221a033；B＝feat c8294f2 | **U1、U11 在旧代码上 5/5 稳定失败**（A：每轮第 1 条新行被输入栏盖住 18 帧、间距变化 76pt、最大下沉 66pt；三条发送后键盘全收，UI 测试侧也看到「收了/收了/收了」）。「连发同样的 hi」离线 4/5 失败。**U5/U6 在旧代码上 5/5 PASS（冷 132 ms / 300、热 97–111 ms / 150、空白 0 帧）——这条测试没复现 18:29 黑屏**，不是 11c3f8d 修的（A 就是修之前的代码）。判断：测试页只拆装聊天区、正文是合成文字，没走真实的「切标签页 / 退后台」和 jarvis 真实正文（markdown、代码块、超长行），复现条件不对；按「每轮测试要回答一个问题」，不再为它单开一轮，新列表上 U5 照样作为验收线量。B 的 U5 同样 5/5 PASS；B 的发送测试没跑起来（xcodebuild RC=65），B 也是旧代码，不补 | 第 1 步收尾，进第 3–4 步 |
| 12-16 23:5x | 第 3–4 步（压缩路线，Chris 22:23 定今晚目标） | App 4a3970b（仓库）、6d6d56a（接真数据 ＋ 删猜测）、d91e690（测试页改测新列表）；CloseCrab 07bf495（S4 rrev） | `CCChatStore`（只按 id 合并、按 oseq 排、待发尾段、待挂、字段组版本号；离线 23 条全过，同文连发 5/5 过）；`CCChatFeed`（自写 lk.transcription 处理器 ＋ cc.history latest 拉全 / 增量 ＋ cc.post 同步上屏 ＋ cc.line.get 核对）；iOS `CCChatList`（第 0 步原型那套 UIKit 列表接仓库，行高用同一个行视图离屏量——偏离 §4.3「固定尺寸常量」：为了今晚能复用全部现有气泡，代价是量高靠离屏 SwiftUI 排版，S4/S11 待实测）；Mac `CCChatListMac`（SwiftUI 列表接同一仓库，本期整列随 revision 重算，S11 在 Mac 上待第二期）；G1–G9 删完，**守护测试 7/7 转绿**；相关离线测试改新口径全过。已知缺口：长按浮层的表情浮条在格子里退回系统菜单（未注入 menuHost）；「处理中」卡片新界面里没有；老界面回退里本机录音过滤内联保留 | 等 tommy 编译（`step34/build-6d6d56a/`） |
| 12-16 23:1x | 第 3–4 步 r2 | App d6bce19（真机）；之后 340109f…758ed08 | **iOS、Mac 都编过**（r1 只有一个撞名错误）。测试页 U1 5/5 PASS（新行出现后与输入栏间距变化 0.0pt、没被盖住、没消失）；U11 App 内判 PASS 但 UI 测试侧 `app.keyboards` 三次都读「收了」——查日志：**点了输入框之后 `app.keyboards` 也一直查不到**、typeText 却能打字，即第三方输入法下这个读数无效（旧代码那轮「收了」同样不能当证据，旧代码 U11 失败的证据是 App 内第一响应者丢失）。已改：键盘收没收改看系统「键盘要收起」通知（758ed08 前的 9f9e9c6），并记录 App 是否在前台。U5 这轮挂在 `kAXErrorServerNotFound`（测试框架连不上 App）；真数据冒烟 NO_INPUT：截图显示**测试时 Chris 正在用手机上别的 App**，我们的 App 被切到后台，三条结论都不可信。截图含个人信息，已从桶里删除。真数据冒烟加了保护：App 不在前台立刻停、不点不打字不截屏。Mac 只交回一份空的 oslog，没有结论 | 需要手机空闲时再跑（要 jarvis 跟 Chris 协调时间）；Mac 真数据截图重交 |
| 12-16 23:3x | 第 3–4 步 r3（一次连续跑） | App 81c35aa（真机）；修复 805de9f、2d11907 | **真数据跑通**：jarvis-lab 历史出来（3 条老 hi ＋ 3 条 bot 回复）；连发三条 hi ⇒ 服务端影子 3 个不同 `cca-<cid>`、各自 oseq、state=submitted，App 截图里三条 hi 和 bot 两条回复的穿插顺序与影子 oseq 完全一致；冒烟里「HI_AFTER=2」只数了屏幕上的格子（集合视图屏外格子不在无障碍树里），往上翻的截图六条 hi 都在——**没丢**。键盘：发完三条后截图键盘一直在；App 内「收起通知 3 次」是第三方输入法回车后先收起再弹回，判定当时只认 1 秒内收起通知、没命中所以 PASS——口径改成「发送后 1 秒那一刻键盘露出高度 < 50pt 才算收了」并输出键盘高度轨迹。U1「最大下沉 45–67pt」：新行与输入栏间距变化 0.0pt，是整块跟着输入栏动（输入法高度变化），已单列输入栏位移。一键到底按钮：内容只有 12 行、离底不到一屏，按规则不出现，不是没接上。退后台回来 300 ms 截图有内容。**U5 / U6 超线**：冷 406 ms / 300、热 211–214 ms / 150（每次进来 200 行全量离屏排版），已改行高跨控制器缓存 ＋ 只同步量最后 30 行、其余估值后补量。Mac 两轮都没截到图（大概率录屏权限），加了 `-ccDumpChat YES` 把仓库行写成 JSON 代替 | r4 只问一件事：U5/U6 进限没有；Mac 用 JSON 核真数据 |
| 12-16 23:5x | 第 3–4 步 r4 | App 2d11907（真机）；修复 bb61f59 | U5 切回来 66–77 ms / 150 **过**（r3 211 ms，行高跨控制器缓存生效）；**U6 冷启动 615 ms / 300、空白 4 帧，比 r3 更差**——补量紧跟在首帧前面占住主线程、且第一遍布局时托管的输入栏高度还是 0，最后一行有几帧藏在输入栏后面；**U11 FAIL 成立**：键盘高度轨迹每条发送都掉到 0、约 1 秒后回到 378，输入栏跳 344pt，新行随之整体下移 42pt——就是 18:41 / 18:38 的现象，r3 归给输入法是错的。已改：输入栏只在快捷回复条变化时换根视图（怀疑发送时输入框被拆掉重建）、首屏按输入栏真实高度一次定位、补量推迟到首帧后且每回合 ≤ 6 ms；并给输入框加实例序号和「谁撤了焦点」记录，r5 若还掉能直接看到原因。Mac：`chat-dump-jarvis-lab.json` 12 行，id、顺序与服务端影子逐条一致；截屏失败是录屏权限，不再追 | r5 只问：键盘还掉不掉、冷启动还空不空白 |
| 12-17 00:0x | 第 3–4 步 r5 | App bb61f59（真机）；r6 对照 9f3e189 | **U6 冷启动 193 ms / 300、空白 0 帧，U5 68–84 ms，两项过**（r4 回归已修）；真数据冒烟一键到底按钮出现（TOBOTTOM_EXISTS=true）。**U11 仍 FAIL**：键盘高度序列与 r4 一模一样（发送瞬间到 0、+1.07 s 回 378）；焦点记录为空、布防后没新建输入框（共 6 个是 U5 拆装页面 6 次建的）——**没有人撤焦点、输入框也没被重建**，「换根视图」那个改法没打中。下一步对照：A 回车＋整段赋值清空（现状）、B 按钮发送、C 按编辑操作清空、A-sys 不许第三方键盘；每次键盘帧变化同时记输入框是否有焦点。旧代码 83a8684 发送路径本身就主动收键盘，拿来对照分不出输入法因素，不做 | r6 只问：键盘掉是发送方式、清空方式还是输入法 |
| 12-17 00:2x | 第 3–4 步 r6 | App 9f3e189（真机）；r7 二分 ae65bd3 | 键盘对照四组（A 回车＋整段赋值清空、B 按钮发送、C 按编辑操作清空、A-sys 禁用第三方键盘只用苹果键盘）**表现完全一样**：发送那一刻键盘到 0、约 1.1 s 弹回，输入框实例 1 个、焦点记录空——**发送方式、清空方式、输入法三个变量排除**（Chris 用的是微信输入法 `com.tencent.wetype.keyboard`）。B、A-sys 另见新行被输入栏盖住 1 帧（gap −44→8），属插入首帧补偿，键盘修完一并处理。r7：E（回车只清空、不写仓库不动列表）／F（只插行、不碰输入框）二分，加全局响应者探针（所有 UIResponder 的 become / resign / reloadInputViews 调用栈 ＋ 键盘通知时的第一响应者）和输入框属性前后对比 | r7 只问：输入栏侧还是列表侧、谁触发的 |
| 12-17 00:4x | 第 3–4 步 r7 | App ae65bd3（真机）；r8 验证 414616a | 二分结果：A（现状）、E（回车只清空、不动列表）**都**每次到 0、约 1.1 s 弹回；F（只插行、不碰输入框）键盘一次没动（高度一直 378、输入栏 0pt）。全局响应者探针：第一响应者自始至终是输入框，**没有任何 become / resign / reloadInputViews**；输入框属性前后一致（return=7 kb=0 accessory=nil inputView=nil）。A、E、B 与 F 的共同差别是 XCUITest `typeText`（真机上走模拟硬件键盘的事件，系统见硬件键盘输入会收起软键盘、停打约 1 s 再弹回——这是推断，网上只找到模拟器「Connect Hardware Keyboard」同类说法，真机未找到权威出处，由 r8 的 G / H 实测定）。F 的「盖住 1 帧、gap −44→8」：差 52pt ＝ 一行 40 ＋ 行距 12，与第 0 步 r1/r2 的探针读数问题同型（表现层偏移旧、行位置新），按第 0 步 r3 的规则跳过「已提交未渲染」帧并计数——**这是探针读法、不是合格线改动**，r8 输出跳过了几帧供核 | r8 只问：不用 typeText 时键盘还掉不掉 |
| 12-17 01:0x | 第 3–4 步 r8（验证） | App 414616a（真机）；README 记坑 | **键盘掉是 XCUITest `typeText` 造成的假象，坐实**：H（App 自己插字再发，微信输入法）、G（只许苹果键盘、逐个点 h / i / 发送键）三条发送键盘收起 0 次、输入栏位移 0pt、U1 / U11 全过；F（只插行）三条全过、盖帧 0（跳过「已提交未渲染」帧 3 帧）。U11 以后只用 G / H 测，坑写进 App `Tests/README.md`「测键盘不要用 typeText」。至此：U1、U5、U6、U11 真机过，真数据（jarvis-lab）iPhone 截图 ＋ Mac JSON 与服务端逐条一致。服务端 `feat/chat-pipeline` 已 rebase 到 main（5a4dbab / 6981110 / 8ef240a），相关测试 376 过、3 条 `test_app_status` 在 main 上同样失败（与本分支无关）；jarvis-lab 用 rebase 后代码重启，老 App 路径（`lk.chat` 发字、`cc.history since_seq`、收 `lk.transcription`）实测正常 | 合并材料交 jarvis，等拍板 |
| 12-17 00:2x | 上线后 | CloseCrab main 6c5782a；App main 1410097；UITests 5e7020e | Chris 00:15「只有 Jarvis 一个能用，其他房间都不让点」。核对：App 里**没有任何按 `pipeline2` 禁用房间的逻辑**（全仓 grep 无此判断），老服务端走兼容路径（行没 oseq 用 ts×1000、回执没序号用本机毫秒、`cc.line.get` 不存在时留在原状态），不会「不让点」。真正原因：Chris 用的是上线冒烟 `testRealSmokeG` 拉起来的 App 进程，测试带的启动参数（`-cc.rooms jarvis` 只留一个房间、`-ccUITestSystemKeyboard YES` 禁用第三方键盘）在进程活着期间一直生效。处置：让 tommy 结束该进程（不重编不重装），测试收尾改为自动关掉 App，规矩写进 `Tests/README.md` | 等 Chris 重开 App 确认各房间能用 |
| 12-17 00:3x | 上线后修正 | App main **885d390**（feat 快进合入）；iPhone 已装同一提交（日常版） | Chris 00:21：iPhone 长按「表情回应」弹竖排系统选单。改为在窗口上临时盖一层同一个浮层（横排 `CCReactionBar`，7 个常用、已点高亮），锚点按气泡在窗口里的位置；Mac 不变。房间列表 / 方块 / 设置页显示中文名。r9 的 `testReactionBarSmoke` 实际失败（按文字下标长按到错的消息、截图是同名旧图，tommy 回报漏写）——改为按行无障碍 id `cc.row.bot` 找最后一条可按的 bot 回复、截图目录先清空、失败给 LABEL=FAIL；**r10 PASS**：7 个常用表情同一行（y 457），截图核对浮条横排、浮在被按那条上方。r9 `testKeyboardVerify` H / F 仍过；Mac 编过（未装） | — |
| 12-17 00:3x | 上线后 · Mac | Mac 日常版 885d390（/Applications/CloseCrab.app，tommy 装） | Mac 连正式 jarvis 导出 254 行（ready=true）。与服务端 `cc.history latest` 拉回的 414 行逐条核对：254 个 id 全在服务端、无重复；相对顺序与服务端 (oseq,id) 顺序完全一致；Mac 这段范围内服务端没有一行是 Mac 缺的；正文前缀逐条一致 | — |
| 12-17 01:1x | 新需求：停止这一轮 ／ 取消排队 ／ 没听到声音钉底 | CloseCrab feat a5fe6c4、93a0845、9610f47（**未合 main**，等 jarvis 定时机重启）；App feat 2903c53、cf8e12e（未合） | 见 §4.10。jarvis-lab 上 Python 客户端实测：长任务在跑时连发 A/B/C，取消 B ⇒ `cancelled`、B 没交给 bot（日志无 B 的回复、影子 B 状态 cancelled）；对在跑的长任务 `cc.line.cancel` ⇒ `running`；`cc.turn.stop` ⇒ `stopped=true`，A、C 随后照常处理；第一版 `_submit_post` 跑完会把 cancelled 冲成 submitted，已修。离线：`test_app_chat_pipeline.py` 加排队状态机（200 次并发自洽）、取消后不进 worker、发往 App 的行都带 cc.* 属性；相关 400 条过（`test_app_status` 3 条 main 上同样失败）。App `CCChatStoreTests` 27 条过（新增「落定后之后的行排在它下面」） | tommy r11 跑 `testStopTurnSmoke` / `testQueueCancelSmoke`（jarvis-lab） |
| 12-17 01:3x | r11 | App cf8e12e | 两条 UI 测试都报 **LOCKED、没跑**（Chris 手机已锁、人睡了）。按约定 iPhone 真机验证挪到 Chris 起床后；jarvis-lab 已 SIGTERM 停掉、livekit 名单 `enabled=false`、`connected=false`，长任务触发脚本已停 | 早上：重新拉起 jarvis-lab 并临时 enable → r11 两条 → 过了再快进合 App main；服务端 a5fe6c4…9610f47 等 jarvis 定时机合 main 重启 |
| 12-17 12:1x | r12c（iPad 真机） | App 8489db9（iPad mini A17 Pro，tommy 装）；服务端 main 409dea0（jarvis-lab 同代码）；App main **快进到 8489db9** | Chris 手机受 MDM 管几分钟就锁、r11 / r12 都 LOCKED 没跑，Chris 12:10 同意改在 iPad 上跑。**testStopTurnSmoke PASS**、**testQueueCancelSmoke PASS**，App 已关。服务端日志核对：停止那一轮 `interrupt_worker` 走软中断 `spare_background=True`（会话保留），04:12:00 `cc.turn.stop → stopped=True`（这次 jarvis-lab 没有后台任务在跑，「不连带停后台」只能核到软中断带了放过后台的参数）；取消：连发 A / Bb / Cc，`cc.line.cancel` 取消 Bb ⇒ cancelled，拿到锁时日志「排队中被取消，不交给 bot」，影子 Bb 状态 cancelled，bot 只回了 A 和 Cc，**没有任何「已取消」回复**（完全静默生效）。「正在停止…」没被测试抓到：点下后服务端约 1 秒内就停了、卡片随即消失，测试 1.3 秒后才开始找这个中间态，截图里卡片已消失——停得太快，没有直接看到这个状态（代码路径：点下即置位、卡片消失时复位）。截图 `r12c/ipad/{testStopTurnSmoke,testQueueCancelSmoke}/shots/`。jarvis-lab 与长任务脚本已停，名单 `enabled=false` / `connected=false` | iPhone 真机有机会再补 |
| 12-17 14:xx | r13（iPad 真机，语音没有送达） | App feat 217d303（tommy 编、装 iPad，iOS 编译通过）；服务端 feat 442d69d（jarvis-lab 同代码，caps 带 `voiceack`） | Chris 13:54 两个 bug。**① 语音显示发出、服务端没收到**：jarvis 日志里那段连「读流」都没有，确实是本机发完、服务端没收到；原来 App 本机发完就当成功，核对时服务端说 gone 也按本机时间落定，看着跟送达一样。改为只认服务端确认（`cc.line.get` 拿到那一行 / 转写回传）；服务端新加「语音在收 / 在转写时回 pending」，App 15 秒还是 gone ⇒「没有送达」＋重发（同一 clip id，服务端按影子去重）＋删除；重连后重新核对。**② 排队中不见了**：服务端对语音也推 queued（jarvis-lab 实测：忙时发语音，发出后 2.9 秒收到 `cc.line.state queued`，日志「排队中已推给 App」）；毛病在 App：小时钟只画在打字气泡上，语音气泡根本没画 —— 补上。单测：App `CCChatStoreTests` 51 条（新增 20）7 变异 7 杀；服务端新增 1 条 3 变异 3 杀；jarvis-lab 探针：刚发完语音一路 pending 约 6 秒后变 line（老服务端这 6 秒会回 gone）、没发过的 id 回 gone。**真机 testVoiceUndeliveredSmoke：LOCKED（iPad 锁屏 120 秒，没跑）** | Chris 解锁 iPad 后重跑；通过后 App main 快进，服务端合并时机由 jarvis 定 |
| 12-17 14:3x | r13b / r13c（iPad 真机） | App 217d303（iPad，未重装）；UI 测试 5867e6a；服务端 feat（jarvis-lab）；App main **快进到 5867e6a**（217d303 之上只多一个 UITests 提交） | **r13b testVoiceUndeliveredSmoke PASS**：第一段被测试参数丢掉，服务端日志只收到重发那一段（06:32:31），15 秒内出重发键和「没有送达 · 删除」，重发后重发键消失。截图 v3（重发后 2 秒）里删除入口还在、没见转圈 ⇒ r13c 加一问「服务端确认后删除入口消失吗」：**PASS**，r13b 那行（果然好吃，环境声被录进去了）重开后已干净、没有删除入口；r13c 这行录到静音 ⇒ 服务端记「没听到声音」，保留删除入口是对的。服务端 feat rebase 到 main 后为 c63bc4b ＋ 551b833（对照表 caps 断言同步），相关测试全过，**未合**，等 jarvis 合并重启。jarvis-lab 已停、名单 `enabled=false` | 重发后到服务端确认之间那几秒显示的是删除入口而不是转圈（不影响结论，待查）；「没听到声音」行的入口文字仍是「没有送达 · 删除」，用词不准（8489db9 起就这样） |
| 12-17 15:2x | r14（iPad 真机） | App 58ad46d（App 代码 361d487，iPad）；服务端 feat 8bceaea ＋ 4cf7783（jarvis-lab）；App main **快进到 58ad46d**，已派 tommy 装 iPhone / Mac | Chris 14:55 / 14:56 反馈（他手机当时是 5867e6a）。**① 转写期间就冒「没有送达 · 删除」**：根因是转写完服务端推 `cc.line.state submitted`，本机那行还没序号就被改成已发出，删除入口又沿用「没序号且不在发送中」「超过 1 分钟没序号」两条老规则（r13b「重发后几秒显示删除不是转圈」同一个根因）。改：没序号的本机行收到状态推送照旧转圈并马上去拿那一行；删除入口只认明确失败；**只有服务端明确 gone 且发完超过 5 秒才判没有送达**，每秒问一次，pending / 问不到只转圈。**5 秒的依据**：历史日志里没有「App 发完」的时刻，统计不出分布，按 Chris 14:56 的兜底先定 5 秒；服务端流头一到就回 pending（比 App 发完还早），App 发完 5 秒还 gone ＝ 流头没到。服务端已开始记「流头到达的发送方时间差」和「读流用时」，本轮两段：+35 / +36 ms，读流 0.43 / 0.26 s（约 83 KB），攒够再按 P99 调。**② 取消的消息**：改成「已取消 · 重发 · 删除」，重发走新 RPC `cc.line.resubmit`（同一个编号原样再交，caps `resubmit`）；没听到声音的入口改「没听到声音 · 删除」。**三条全 PASS**：testVoiceNoEarlyUndelivered（15 秒内没出现「没有送达」，见过转圈，「没听到声音 · 删除」4.3 秒出现）；testVoiceUndeliveredSmoke（重发后不再出现没有送达；报的「松手到判定 1.3 秒」少算了权限弹窗那段最多 4 秒的等待，实际约 5 秒多）；testQueueCancelSmoke（「已取消 · 重发 · 删除」，没有「没有送达」，点重发后已取消消失）。**收尾查日志发现重发会处理两遍**：取消只是标记、原来那条还在锁上排队，重发改回 queued 后它照跑、重发又交一遍（cb9cb69 探针里「收到B」两次，当时漏看）→ 4cf7783：原来那条还在排就原地复活不再交，已经丢掉才重新交；jarvis-lab 两条路各实测一次，bot 都只回一次。App 不用改。jarvis-lab 已停、名单 `enabled=false` | **服务端 717e1d4 上线**（jarvis 合 cb9cb69 为 fd763af、cherry-pick 4cf7783 为 717e1d4 并重启，caps 带 resubmit；CloseCrab-lab feat 已对齐 main）；测试里「松手」计时点挪到按完立刻记；按流头延迟数据定阈值 |
| 12-17 16:0x | r15（Mac，读代码＋单测，未跑界面） | App feat 4b9bcc9（tommy 编 macOS 0 错、装进 Chris 的 Mac）；App main 仍是 58ad46d | Chris 15:46：Mac 上取消后半天不显示「已取消 · 重发 · 删除」、点重发没反应。**jarvis 日志**：Mac 发的 `cc.line.cancel` / `cc.line.resubmit` 全部成功（同一条取消点两次、重发点两次，第二次回 queued）⇒ 服务端和仓库都对，是 Mac 屏幕没重画。**定位**：Mac 用的就是 iOS 共用的 `CCChatRowView`（已取消 / 排队时钟 / 没有送达 / 没听到声音 / 重发都接着），取消入口是气泡旁「排队中」点击或右键 → 确认 → `cc.line.cancel`，重发接 `cc.line.resubmit`；问题在 Mac 列表 SwiftUI `LazyVStack` 的 ForEach 数据只有（下标, id），行内容在闭包里现取非 Observable 的仓库，只改状态时数据不变、懒容器内容闭包也不进依赖追踪（Apple 文档原话），SwiftUI 沿用旧行；iOS 是 UIKit 列表显式 reconfigure 所以没事。**改**：`CCChatStore.displayRows()` 产出（行的值 ＋ 时间行），Mac ForEach 直接吃它，行一变数据就变。单测 75 条全过（新增 6 条）。**未在 Mac 界面上实测**：Mac 界面测试会占 Chris 的屏幕，待约时间；或请 Chris 直接试一次取消 → 重发 | **Chris 15:53 在 Mac 上实测通过**（取消、重发界面马上变）；App main **快进到 4b9bcc9**。设备状态：Chris 的 iPhone 15:42 已由 tommy 装好 **58ad46d**（INSTALL_RC=0）；4b9bcc9 只改 Mac 专用代码和一个数据层函数，iPhone 不用重装；Mac 是 4b9bcc9。**待办**：「没有送达」阈值等服务端攒够流头延迟数据按 P99 调；UI 测试里「松手」计时点挪到按完立刻记（现在少算权限弹窗那段等待） |
| 12-17 16:3x | r16（未跑：iPad 两次离线，Chris 16:33 已回家，iPad 在公司） | App feat 2eeabf0 → a83b266（派 tommy 装 iPhone / Mac 日常版，不跑 UI 测试）；服务端 c3dd81d 合进 main 为 8c674ee，jarvis / hulk / cc-tw 其余 bot 已重启；App main 仍是 4b9bcc9 | **Chris 15:57 最后一行「重发 / 删除」被处理中卡片挡住**：按连接号判断是 iPhone（15:42 起同一连接）。根因：发送状态一变，气泡底下多出「已取消 · 重发 · 删除」/「没有送达 · 删除」，仓库却一律报 `height:false`，iOS 列表不重量，新行溢出格子落进底部留白、正好在输入栏（含卡片）底下。改：气泡底下那几行（`belowBubbleLines`）变了才报 height:true；小字入口撑布局到 `CCHitRules.minimum`（触屏 44 / 鼠标 28）；iOS 底部 inset 加 8pt 缝；Mac 列表 `.sizeChanges` 贴底、可视高度变化时重新贴底。新增界面测试 testWorkingStripLastRowHittable。**Chris 16:10 三个问题**：① 0.1″ / 0.2″ 气泡带「零点零分」和一大段 Coze 文字 —— App 没有本机识别，文字是服务端回传的转写；两段发到的是 **hulk** 房间（存档 0.21 / 0.13 秒），hulk 静音判定把 p10 = -120 dBFS 当有声、Gemini 编出这两段。改：App 丢 < 0.5 秒（推翻 12-07「多短都发」），服务端 < 0.5 秒不转写按没人声（c3dd81d）。② ③ 都发生在 hulk 房间：hulk 当时还是 6c5782a，没有排队状态 / 取消 / 停止 / 重发，App 按设计不出入口；hulk 已升级到 8c674ee。顺手：服务端不支持停止时卡片右键给一行灰字说明（原来空菜单，Mac 上像没反应）。单测：CCChatStoreTests 81（新增 6，3 变异 3 杀）、CCVoiceNoteRulesTests 101（新增 3）、服务端 test_app_voice 新增 1（变异 1 杀）。jarvis-lab 与长任务脚本已停、名单 `enabled=false` | Chris 手动验证（最后一条重发 / 删除点得到、Mac 排队每条有时钟、卡片右键能停止）后快进 App main 到 a83b266；r16b iPad 三条明天补 |

### 第 0 步收敛记录（iPhone 真机，App 内探针「自检」，每版 3 轮）

> Chris 12-16 20:43：「fail 就 fail 呗，只要是收敛，错误越来越少就行。」合格线一律按 §0.2 / §6，没有放宽过。

| 版 | 提交 | 挂的项数（共 14 项） | 挂的项：实测 / 合格线 | 判断与改法 |
|---|---|---|---|---|
| r1 | da6de40 | 5（1 轮） | U1 52pt / 0.5；上方加表情 30pt / 1；U9a 903pt / 1；U9b 903pt / 0.5；U14 间距变化 285.8pt / 1 | 列表四项的漂移恰好等于新增内容高度；U14 当时误用了锚定行位移口径（应按间距判） |
| r2 | 17884fa | 4、4、5（3 轮） | U1 52 / 0.5；上方加表情 30 / 1；U9a 903 / 1；U14 283.5–285.0 / 1；第 3 轮另有 U9b 903 / 0.5 | 加了诊断：提交后偏移从未被改走（0 次），跳动只出现在提交后第一帧——表现层偏移还是旧值、布局帧已是新值，**是探针读数问题**；同时新增两项探针校准（注入 10pt 量到 10.00；照旧写法插一条判出 127–201pt） |
| r3 | 0b04e34 | 1、1、1 | 只剩 U14：间距变化 277.6–283.2pt / 1 | 探针跳过「已提交未渲染」帧（每项 0–3 帧）后列表 9 项全部 0.00pt，两项校准照样抓得到；U14 是**原型真问题**：SwiftUI 输入栏与 UIKit 列表 inset 不同步（一帧输入栏 67pt、列表 9pt） |
| r4 | b425eda | **0、0、0（3 轮 PASS）** | 全部 14 项过；U14 间距变化 0.00pt / 1 | 输入栏挪进列表控制器、钉在 keyboardLayoutGuide 上，键盘弹收与 inset 同一个动画块（Signal 的做法）。合格线与 r3 相同（对比提交的判定代码无改动） |
| r5 | c42f414 | iPhone 0（10 轮全过）；Mac 1（10 轮都挂这一项）；旧代码校准旧口径 1/3 | Mac：U15 量字未命中 2 / 1（S11 不在 Mac 豁免范围，真问题）；iPhone U14 输入栏移动 327pt、间距采样 133–153 帧、间距变化 0.00pt | Mac：行视图按已用宽再问一次尺寸，缓存精确匹配宽度又排一遍。旧代码：明细里 A1（进房间后贴底来第一条）3 轮全抓到——新行先在输入栏下面 7–11 帧再浮上来，第 1 轮估高乱掉后整行消失 49 帧；旧口径只看键盘场景，漏算了 |
| r6 | f003bf8 | iPhone 0（10 轮全过）；Mac 0（10 轮全过）；旧代码 2 轮有效、均 CAUGHT | — | **Mac 从 0/10 到 10/10 是修了真问题，不是按豁免调判定**：挂的 U15「量字未命中」属于 S11，不在 Mac 的 S5–S7 豁免里；改法是量字缓存复用同折法的提议宽（第 2 次问尺寸不再排版），判定代码和合格线未动。旧代码第 1 轮 label 一直是 idle——UI 测试点「旧代码校准」没点上、自检没开始，不是 MISSED；有效的 2 轮里 A1（新行先在输入栏下面 12–15 帧再浮上来，最大 40–70pt）和键盘场景（被盖住 6–21 帧）都抓到 |
| r7 | 6758e1d | iPhone 1 轮挂 1 项（9/10）；Mac 0（10/10）；旧代码 3/3 CAUGHT | iPhone：一键到底② 「之后贴底」为否（到底 276 ms / 400、角标 0、按钮隐藏都对）；一键到底 ① 10/10：角标 ＋3、漂移 0.00pt；② 其余 9 轮 284–313 ms | 新功能这项是 r7 才加的，没有旧版可比，按「偶发也算问题」处理：状态被途中某个滚动回调改掉（只可能是松手 / 减速结束的回调）。改法：程序滚动进行中这两个回调不按几何改状态、程序滚动结束时再确认一次状态，并记录每次状态变化的来由。旧代码校准：UI 测试 10 秒未见结论又点了一次，两轮叠着跑——结论 3/3 仍有效，r8 加防重入后重跑确认 |
| r8 | 67ce76a | **iPhone / 旧代码：链路失败，不算数据**；Mac 0（10/10） | — | iPhone 锁屏（日志 "Unlock … to Continue"），测试运行器 6 分钟后没能启动，一轮都没跑；legacy/ 上传的 12 份全是手机里之前几轮留下的旧文件（时间早于开跑）。已要 tommy：开跑前确认解锁、只上传开跑后新产生的文件，同一提交重跑（r8b） |
| r8b | 67ce76a | iPhone 0（10/10，有效产物 10 份）；旧代码：链路失败，不算数据 | 一键到底② 288–316 ms / 400、贴底全为是；U10 281–335 ms / 400 | r7 那 1 次「一键到底后不是贴底」10 轮没再出现。旧代码段又是手机中途锁屏（"device was not, or could not be, unlocked"），App 没能启动。**选择修链路而不是拿 r7 的 3/3 顶替**：r7 那 3 轮里 UI 测试重点了一次，两轮自检叠着跑，证据不够干净。改法：自检页打开时关掉自动锁屏（1b4e47a），r9 先跑旧代码校准 |
| r9 | 93ef9be | 旧代码校准 3/3 CAUGHT（有效产物 3）；iPhone 回归 3/3 PASS | 旧代码 A1：新行被输入栏盖住 11–14 帧、最大下沉 39–69pt；键盘场景 3/3 抓到 | 关掉自动锁屏后链路正常 |

**第 0 步判定（12-16 21:5x）：通过。** 按 §6 第 0 步标准逐项：

- 真机 XCUITest 能跑（[REDACTED] 不拦真机；模拟器被拦，按约定不用）；
- 探针校准：每一轮都过「注入一帧 10pt 量到 10.00pt」「照旧写法插一条判出 106–201pt 漂移」；旧代码对照：**校准证据用 r7 的 3/3 CAUGHT**（Chris 21:52 拍板；当时探针为 f003bf8 / 6758e1d 版，旧代码校准页 CCSpikeLegacy.swift），r9 的 3/3（93ef9be，干净重跑）一并记上。**从此不再每版重跑旧代码对照**；探针判定逻辑有大改时再拿旧版补一次；
- iPhone：U1、U5、U6、U7、U8、U9a、U9b、U10、U11、U14、U15、视口上方加表情、一键到底两项，r8b 10/10 全过（r9 再 3/3）；
- Mac：U1、U5、U15，r6 / r7 / r8 各 10/10（S5–S7 按拍板点 13 豁免）；
- iPad：**待补**（不在身边，Chris 21:2x 同意跳过；模拟器被 [REDACTED] 拦）；
- 录屏：以 UI 测试的截屏序列代替（r5 46 张、r7 55 张），手动录屏待 Chris 方便时补。

以后 tommy 的单子只有 iPhone 和 Mac 两项。


r4 各项余量：U1 / 上方加表情 / U9a / U9b / U7 漂移 0.00pt（限 0.5 或 1）、每项跳过「已提交未渲染」帧 0–3 帧；U14 间距 0.00pt / 1；U6 冷启动首屏 121 ms / 300；U5 进房间 62–68 ms / 150；U10 跳转 287–359 ms / 400（余量最小的一项）；探针校准 A 10.00pt、B 152–187pt。

一直通过、留有余量的：U6 冷启动首屏 121–125 ms / 300；U5 进房间 55–82 ms / 150；U10 跳转 281–359 ms / 400；U15 来一条 / 加表情 / 变长 都只动 1 行（限 2 / 1 / 1）；U7、U8、U11 全过。

冻结期间记下的新需求：（暂无）

后续项（12-17 凌晨键盘调研后记下，今晚不做）：
- 输入栏底部 inset 改用 `UIKeyboardLayoutGuide` 驱动（照 Signal），不再按键盘通知自己算；iOS 26 需要先访问一次 layout guide 的绕法。好处：系统多发一次 willHide 时布局也不跳。
- 发送清空后切一下键盘类型再切回、两次 `reloadInputViews`，把键盘从数字 / 符号页切回字母页（照 Signal 的 `resetKeyboardLayout`、Element X 同款；只学设计）。要先在第三方输入法下确认不引入闪动。
- 已核对、无需改：输入框 traits 只在 `makeUIView` 设一次，`updateUIView` 只在文字真的变了时才赋值；气泡里的文本视图只在长按选字时才成为第一响应者（有意为之）。
