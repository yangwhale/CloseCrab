# Bot 状态协议 —— bot 不说话的时候，它在干什么

**一句话**：把「这一轮 bot 在忙什么」从 CloseCrab 推到 LiveKit 房间里，
客户端拿去显示。服务端在这个仓库，客户端在 `agent-starter-swift`。

> **这份文档是那个 JSON 的单一来源。** 在它存在之前，契约只以注释的形式
> 散在两个仓库的两个文件里 —— 改一边忘另一边，症状是「屏幕上显示的和
> 实际不符」，而那种错看起来永远很合理。

## 一、为什么要有

语音 bot 有一段天然的沉默期：你说完了，它在干活，还没开口。这段可能是
三秒，也可能是三分钟。期间用户唯一能做的判断是「它是不是死了」。

更要命的是其中一种沉默**需要你动手** —— 它在等你批准方案、等你回答问题、
等你点允许某个工具。这种沉默和「它在忙」长得一模一样，而代价完全不同：
前者你不动它就永远不动。

所以这块屏要回答的不是「它在干什么」，是**「我要不要管它」**。

## 二、两条通道，性质不同

| | 走哪 | 为什么 |
|---|---|---|
| 当下状态 | 参与者属性 `cc.bot.state` | **有持久性**。客户端中途进房，立刻看到现况 |
| 滚动流水 | 数据包 `cc.bot.step`（不可靠档） | 过期就没用，丢了无所谓，频率高 |

**判据只有一句：客户端晚来一秒，还需要它吗。**

需要 → 属性。属性是覆盖语义、有持久性，新参与者一进房就能读到当前值。
代价是每改一次走一趟信令，房间里每个人都要收。

不需要 → 数据包。走不可靠档，不重传。「刚才读了哪个文件」晚到一秒就是
废信息，为它重传是在浪费带宽。

服务端实现：`closecrab/livekit/room.py` 的 `publish_state()` /
`publish_step()`。

### ⚠️ 限频只拦中间态

属性最快 0.5 秒发一次（`_STATE_MIN_INTERVAL`），**但这个限频只作用在
`on=true` 的中间态上**：

```python
if payload.get("on") and now - _last_state_at < _STATE_MIN_INTERVAL:
    return
```

turn 结束那一下必须立刻出去。被限掉的话屏幕会停在「还在跑」，
直到下一次状态变化 —— 而那可能是几分钟后的下一轮。
**停在「还在跑」比不显示更糟**，它是一条确定的假信息。

同理，`bot.py` 的 `finally` 块里**无论怎么结束都强制发一次**。正常路径靠
`result` 事件收尾，但被打断、抛异常、或者某个 worker 压根不发 `result`
的时候就到不了。

## 三、`cc.bot.state` 字段全表

一个 JSON 对象，由 `closecrab/core/agent_state.py` 的 `snapshot()` 产出。
**字段名都很短，因为要塞进参与者属性。**

| 字段 | 类型 | 含义 |
|---|---|---|
| `v` | int | 协议版本，当前 `1` |
| `on` | bool | 主 turn 在不在跑 |
| `wait` | string | **在等人**。值就是等什么；空串＝没在等 |
| `act` | string | 主 agent 此刻在调哪个工具（**过程，不是任务**） |
| `task` | string | 这一轮**被派去干什么** —— 用户原话，截 80 |
| `sum` | string | 这一轮**做成了什么** —— 回复第一句，截 80。干完才有 |
| `sec` | float | 这个 turn 跑了多少秒；结束后冻住 |
| `subs` | `{run,done,wait?}` | 子 agent：几个在跑、几个完了；`wait` ＝ 在等人点名的 swarm 成员（两边都不算，有才带） |
| `bg` | `{run,done}` | 后台命令：同上，**跟子 agent 分开数** |
| `tasks` | array | 每条任务的明细，见下表 |
| `unlinked` | int | 挂不到任何任务上的动作数。**不藏** |
| `log` | string | 这一轮的日志 id（Firestore `bots/{bot}/logs/{id}`；没开库时是只在内存里的 `mem-…`）。App 拿它调 `cc.turn.steps` 拉完整步骤；空串＝不知道（后台回复那份快照）。2026-12-14 加 |
| `title` | string | 这一轮的**概括式短标题**（中文 4–10 个字，动宾，如「装 App 73992c3」「修语音暂停 bug」），App 步骤页 / sidebar tab 顶上那行。一轮开始时服务端后台调 Haiku 4.5 生成（`core/turn_title.py`，超时 5 秒），**不等它**：回来后补推一份快照；空串＝还没生成好 / 生成失败 / 老服务端（键不在），App 用自己的截断规则兜底（`CCTurnTitle.short`）。后台汇报轮（`<task-notification>`）不调模型，直接「后台汇报」。同时写进 Firestore `logs/{id}.title` 和 `cc.turn.steps` 回包。2026-12-14 晚加 |

`tasks[]` 每一条：

| 字段 | 类型 | 含义 |
|---|---|---|
| `id` | string | 任务号前 8 位 |
| `sub` | bool | `true`＝真子 agent，`false`＝后台命令 |
| `kind` | string | 子 agent 类型（`general-purpose` 之类）；后台命令为空 |
| `what` | string | 派它去干什么，截 60 字符 |
| `act` | string | 它此刻在干啥 |
| `st` | string | `running` / `completed` / `failed` / `stopped` / `unknown` / `waiting`（swarm 成员空闲、等人点名，2026-12-30 加） |
| `sec` | float | 跑了多久 |
| `sum` | string | 干完那句摘要，截 120 字符 |
| `tu` | string | 派它的 Agent 调用 id 的短钥匙（**后** 12 位，见下）。跟 `cc.bot.step.sub` 同一把，App 靠它把步骤挂到卡片上。后台命令是那条 Bash 的 id 或空 |
| `bg` | bool | 后台跑的（`task_started.is_backgrounded`，没有就看 `run_in_background`） |
| `n` | int | 已调几次工具（自己数 ＋ `task_progress.usage.tool_uses` 校准，取大的） |
| `last` | string | 最新一步，原样那行（`🔍 Grep: /Nav…/`），截 80 |
| `par` | string | 父 agent 的 `tu`（孙 agent 才有，主 agent 派的为空） |
| `log` | string | 这个子 agent 的步骤记在哪一轮（日志 id，`TurnStepStore.owner_of`）。App 本机没见过那一轮（重装 / 重开过）时拿它调 `cc.turn.steps {log}`，再选 `tu` 那个 tab；空串＝不知道（后台命令，或服务端内存里没有那一轮，比如 bot 重启过）。Jetski 被重新点名的子 agent / swarm 成员会改挂到点名它的那一轮，`log` 跟着变。2026-12-30 加 |

`tu` / `bg` / `n` / `last` / `par` 2026-12-14 加（步骤详情页分层导航，设计稿 ⑧）。

`cc.bot.step` 数据包：

| 字段 | 类型 | 含义 |
|---|---|---|
| `v` | int | `1` |
| `sub` | string | 哪个子 agent 发的（`parent_tool_use_id` **后** 12 位，见下），空＝主 agent |
| `lines` | string[] | 几行文字，每行截 180 字符。流式 worker（gemini / jetski / agy / kilo / openclaw）的话先在 BotCore 攒成一段（`step_format.TextRun`），遇到下一个工具行或一轮结束才作为**一行** `💬` 发出（2026-12-14 起；协议没有「原地更新」，所以不边攒边发） |
| `log` | string | 这一轮的日志 id（同 `cc.bot.state.log`）。2026-12-14 加 |
| `n` | int | 本包第一行是这一轮的第几行（从 0 起，主 agent 和子 agent 的行混在一个序列里）。App 发现序号跳了就知道丢了行，一轮结束用 `cc.turn.steps` 补齐。2026-12-14 加 |
| `spawn` | array? | 这一包里派出的子 agent，每条 `{sub, desc, bg, kind, par, n}`：`sub` 是子 agent 的短钥匙、`desc` 派活描述（80 字）、`kind` subagent_type、`par` 派它的那个 agent 的短钥匙（主 agent 派的为空）、`n` 派活那一行的序号。没派就没有这个键。App 收到就先立卡片，不等它的第一条步骤；可靠性仍以 `cc.bot.state.tasks[]` 为准（这一包丢了下一份快照会补）。2026-12-14 加 |

### ⚠️ `sub` 从前 12 位改成后 12 位（2026-12-14）

Vertex 上的 tool_use id 长这样：`toolu_vrtx_013qSNEGm3siYVuQ4p1mKPYT`。**前 12 位全是
`toolu_vrtx_0`** —— 所有子 agent 撞成同一个 `sub`（查 bot.log 里 8 个不同的
`parent_tool_use_id` 确认过）。原来没出事是因为 App 解了 `sub` 但没用。现在三处
（`cc.bot.step.sub`、`spawn[].sub`、`tasks[].tu`）统一用 `step_format.short_tu()` 取后 12 位。

### 步骤详情页（2026-12-14）

App 点「处理中」卡片或回复下面的「N 步 · 耗时 ›」进步骤详情页。数据三路：

1. 实时：`cc.bot.step`（带 `log` / `n` / `spawn`），按 `sub` 分到主 agent 页和各子 agent 页；
2. 状态：`cc.bot.state`（`log` 认这一轮，`tasks[]` 的 `tu` 对上子 agent 卡片的状态 / 步数 / 耗时 / 摘要）；
3. 完整版：RPC `cc.turn.steps {log, since?}`（见 `livekit-cross-end-contract.md` §1），
   先读内存里最近 30 轮、没有再读 Firestore `logs/{log}`，14 KB 分页。内存那份带 `subs`
   （每行是谁的）和 `spawns`（派了哪些子 agent、派活那一行在哪），一轮结束替换之后仍能分层；
   Firestore 那份是纯字符串数组，不带这两样。

服务端：`closecrab/core/step_format.py`（一条事件 → 几行、短钥匙、头尾截断）、
`closecrab/core/turn_steps.py`（内存 ＋ RPC）、`bot.py` 的 `_on_step` ＋ 收尾。

**日志收尾多写的字段**（`bots/{bot}/logs/{id}`，老读者不受影响，缺的不写）：
`ctx_pct`（int）、`turn_no`（会话轮次，同底部状态行的 `turns`）、`model`（简称，同 `cc.status`）、
`worker`（简称）；`status` 多一种 `interrupted`（被「停」打断，原来跟出错混在 `error` 里）。

**`steps` 上限改头尾**：原来 `steps[:200]` 留头丢尾，长任务的结论段进不了日志、过了 200 行
实时更新也不再变。现在保留开头 50 行 ＋ 最后 150 行，中间一行 `⋯ 省略 N 行 ⋯`
（`step_format.cap_steps`）。Firestore 日志、飞书进度卡片（只画最后 20 行，不受影响）、
Control Board（省略行画成灰色分隔条）吃的是同一份。

**语音提示只播主 agent 的**：子 agent 的工具调用 / 文字带 `parent_tool_use_id`，
`_on_step` 不再交给语音钩子（6 路并行时会连着播一串「在执行命令」）。

### 主 turn 也有任务和摘要（2026-09-20 补）

Chris 的原话：「这个主 agent 为什么不能拥有 Task 和 Summary？后面总是跟着
一句『在跑命令』之类的，那也看不出来这个任务到底在干啥。」

**不是做不到，是之前没送。** 子 agent 的这两样来自派活描述和回报摘要，
主 turn 的对应物一直都在手上：

    任务 = 用户原话（去掉 `[channel:...]` `[当前时间:...]` 那些前缀）
    摘要 = 回复的第一句（**不做二次总结** —— 那要再调一次模型，
           为一行状态不值；第一句通常就是结论）

界面上的规则跟子 agent 那几行**完全一致**：
跑着看 `task`，干完看 `sum`，`act` 只在两者都空时兜底。

### `act` 说的是人话，不是工具名

`describe_tool()` 把一次工具调用翻成一句话：「在读 `xxx.py`」「在跑
`<命令>`」「在搜 `<词>`」「在派活」「在查 wiki」。

**不认识的工具如实说「在用 `<工具名>`」，不给它编一个动词。**
屏幕上编出来的动词看着比工具名自然，但它是假的。

## 四、三条必须知道的设计判断

### 1. `task_started` 不只发给子 agent

后台 Bash 也发。判别依据是事件里带不带 `subagent_type`：真子 agent 带，
后台任务不带。

> **这条是实测抓出来的，不是约定。** 上线第一分钟屏幕就显示「1 个子 agent
> 已完成」，而那其实是一条后台命令。混在一起的话，随手跑条后台命令，
> 屏幕上就多一个假的子 agent。

所以 `subs` 和 `bg` 是两组数，界面上也分开显示。

### 2. `unknown` 不等于 `completed`

turn 都结束了还挂着 `running` 的任务，说明我们**漏收了收尾事件**。
这时候标 `unknown`，不标 `completed`。

界面照着显示 —— 问号，不是绿勾。实测两条后台任务里就有一条是
`unknown`，**这不是罕见情况**。

**例外：后台子 agent（和它派的孙 agent）结束时不标 `unknown`，保持 `running`**（2026-12-14 晚）。
它们本来就会在那一轮结束后接着跑。两轮之间 CLI 发来的 `system/task_notification` /
`task_progress` 和它们自己的工具调用由**那一轮的状态机**接着收（`AgentState.on_idle_event`），
变了就重发那一轮的快照（`on` 仍是 `false`、`log` 仍指那一轮）：`st` 变成 `completed` / `failed`、
`n` / `last` / `sec` 跟着走。下一轮开始时还在跑的会被接进新一轮的 `tasks`（`adopt_background`），
`tu` 不变 —— 客户端按 `tu` 认它是哪一轮的哪个子 agent，不要按快照的 `log` 认。
原来这里一律标 `unknown`、之后再没人更新：App 上三个后台子助手早跑完了，卡片还写着「后台继续中 · 1 步」。

### 3. `unlinked` 不能藏

2026-09-20 实测时 `task_started` **没有** tool_use_id，`user` 事件
**没有** task_id —— 只能靠「`Agent` 工具调用之后紧跟的那条
`task_started` 就是它」这个顺序假设。**CLI 2.1.280（2026-12-14）起 `task_started`
带 `tool_use_id` / `is_backgrounded` / `spawn_depth`**，状态机有 id 就对 id
（后台 Bash 的 `task_started` 带的是它自己那条 Bash 的 id，不再抢 Agent 的配对），
没有才退回顺序假设。

**这个假设我们自己盯着**：连不上就 `unlinked += 1`，不假装连上了。

这个数不为 0，就说明 `tasks[]` 那份列表是不完整的。藏起来的话屏幕会
安静地少一块，而看的人完全不知道少了。

## 五、事件是怎么来的

2026-09-20 实测抓的原始流，不是推的。派一个子 agent，CLI 依次吐出：

```
assistant   tool_use name=Agent          id=toolu_xxx
system      subtype=task_started         task_id=af70… subagent_type=general-purpose
user        parent_tool_use_id=toolu_xxx subagent_type=… task_description=…
system      subtype=task_updated         task_id=af70…
system      subtype=task_notification    task_id=af70… status=completed summary=…
result      subtype=success              num_turns=2
```

**有专门的任务生命周期事件**，不用从 `parent_tool_use_id` 硬推。

## 六、代码在哪

| 这一半 | 仓库 | 文件 |
|---|---|---|
| 攒状态（纯逻辑，无 IO） | CloseCrab | `closecrab/core/agent_state.py` |
| 测试（19 例，杀 5 个变异体） | CloseCrab | `tests/test_agent_state.py` |
| 步骤详情页服务端测试（17 例，7 条变异全杀） | CloseCrab | `tests/test_turn_steps.py` |
| 一条事件 → 几行 / 短钥匙 / 头尾截断 | CloseCrab | `closecrab/core/step_format.py` |
| 最近几轮的步骤 ＋ `cc.turn.steps` | CloseCrab | `closecrab/core/turn_steps.py` |
| 发出去 | CloseCrab | `closecrab/livekit/room.py` |
| 接进事件流 | CloseCrab | `closecrab/bot/botcore.py` 的 `_on_step` ＋ `finally` |
| 收 | agent-starter-swift | `VoiceAgent/CloseCrab/CCBotStatus.swift` |
| 画 | agent-starter-swift | `VoiceAgent/CloseCrab/CCBotStatusStrip.swift` |

**状态机单独一个模块、不 import 任何 IO**，所以能在开发机上直接跑测试。
状态机错一格的后果是「屏幕上显示的和实际不符」—— 那种错只能靠测试拦，
靠真机看是看不出来的。

## 七、客户端侧三个坑（都踩过）

改 Swift 那半边之前先看这三条，省一轮编译：

1. **计时必须客户端自己驱动。** `sec` 是服务端发那一刻的值，属性限频 0.5 秒
   而且没变就不发 —— 一条跑三分钟的命令期间一条都不会来。不本地补时的话，
   计时会停在那儿，**而那正是你最想知道「它卡了多久」的时候**。

2. **`struct Task` 会遮蔽 `_Concurrency.Task`。** 同文件里的
   `Task { @MainActor in … }` 会被解析成「构造一个 Codable 的 Task」，
   报错写的是「trailing closure passed to parameter of type 'any Decoder'」，
   **完全不提重名**。结构体改名叫 `Job`。

3. **`SWIFT_DEFAULT_ACTOR_ISOLATION = MainActor` 下，裸 enum 也是隔离的。**
   属性名常量要**逐个**标 `nonisolated`，光从 `@MainActor` 类里搬出来不够 ——
   `RoomDelegate` 的回调是 `nonisolated`，读不到被隔离的常量。

## 八、要改协议的时候

两个仓库都要动，而且**服务端先上、客户端后上**：旧客户端遇到多出来的字段
会忽略（`JSONDecoder` 默认行为），遇到少掉的字段会整条解不出来。

客户端解不出来时**保持上一份，不清空** —— 屏幕闪一下变空比停在旧值更糟，
旧值至少是真的发生过的。

字段语义变了（不是新增）就把 `v` 加一。

## 附：底部状态行 `cc.status`（2026-12-13 加）

跟 `cc.bot.state` **分开一个键**：那份讲「这一轮在干什么」，一轮结束就没有新内容；
这份是 App 聊天页输入栏下面那行小灰字，内容同飞书进度卡片底部那行
（`⏱ 45s · 📊 ctx 74% · 🔄 T40 · 👷 CC · 🧠 Opus 5.5`），**空闲时也要在**。

| 字段 | 类型 | 含义 |
|---|---|---|
| `busy` | bool | 这一轮在不在跑 |
| `started_at` | float \| null | 这一轮开始的 epoch 秒；空闲时 null。**客户端用它本地算耗时**，服务端不每秒推 |
| `ctx_pct` | int | 上下文占用百分比（worker 的 `usage_pct` 四舍五入） |
| `turns` | int | 会话轮次（`turns`） |
| `worker` | string | worker 简称：CC / OC / KL / GM / JS / AG，其余取前两字母大写 |
| `model` | string | 模型简称（`shorten_model_name`，优先 worker 实际在用的 `session_model`） |

产出：`closecrab/core/app_status.py`；发送：`app/status.py` 的 `publish_status_line()`（去重；同一轮内
3 秒限频，`busy` 翻转不限频；没连上先记下、连上补发）。

