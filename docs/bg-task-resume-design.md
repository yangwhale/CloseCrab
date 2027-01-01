# 后台任务登记 ＋ 重启后续跑 —— 设计稿

> 状态：**设计稿，未实现**（2026-12-16）。等 Chris 拍板文末三个点后再动代码。
> 范围：ClaudeCodeWorker（jarvis）。其他 worker 的接法放在 §10。

## 0. 一句话

**BotCore 从 stream-json 里自动登记每一个后台任务**（不靠 jarvis 记得登记），子 agent 按阶段
调一个小脚本补「阶段 / 检查点 / 产物」，全部落 Firestore `bots/{name}/bg_tasks`。bot 启动时把
上一次进程留下的 `running` 一律标 `interrupted`，连同各自的进度、产物、可续接方式，塞进一轮
「重启续接」交给 jarvis 逐个决定重派还是放弃。重启前 `self-restart.py` 先把在跑的列出来。

---

## 1. 问题与已定的边界

- 后台子 agent（`Agent` + `run_in_background`）和后台 Bash 都活在 **Claude CLI 进程里**。
  `self-restart.py` → exit 42 → run.sh 拉起，`worker.stop()` 杀掉 CLI，它们一起没了，
  而且不会再有 `task_notification`，jarvis 也不会被叫醒。12-16 丢过两次。
- Chris 问「完了没有」时没有一处能看全：App 的 `cc.bot.state.tasks[]` 只有**本进程内存**里的、
  而且只有工具次数和最后一步，没有「做到第几阶段、产物在哪」。

Chris 已定：

1. **不做**「等后台跑完再重启」。打不打断由 jarvis 当场判断。
2. **要做**：进度落盘、重启后能续、Chris 看得到进度。

---

## 2. 现有零件（这次只是把它们串起来）

| 零件 | 现在做什么 | 这次怎么用 |
|---|---|---|
| stream-json 任务事件 | `assistant tool_use name=Agent`（`input` 里有完整 `prompt` / `description` / `run_in_background`）→ `system/task_started`（CLI 2.1.280 起带 `tool_use_id` / `is_backgrounded` / `subagent_type`，后台 Bash 也发但不带 `subagent_type`）→ `task_progress`（带 `usage.tool_uses`）→ `task_notification`（`status` / `summary`） | **自动登记与自动更新的唯一数据源**。字段形状见 `closecrab/core/agent_state.py` 开头的实测记录和 `tests/test_agent_state.py` |
| `BotCore._on_step` / `_on_idle_sub_event` | 一轮内 / 两轮之间的子 agent 事件都已经接到 BotCore（`bot/botcore.py`） | 在这两处各加一个钩子喂登记表 |
| `agent_state.AgentState.tasks` | 给 App 大屏的实时任务快照（内存） | 不动；登记表是它的**持久化补充**，不是替代 |
| `turn_steps.note_task_started` | 记 agentId → 派它的 Agent 调用；已经处理了「**重启后** SendMessage 恢复子 agent」这种情况 | 说明「重启后 SendMessage 续接」这条路代码侧已有铺垫（§5.3） |
| CLI 会话目录 `~/.claude/projects/<cwd>/<session>/subagents/agent-<id>.jsonl` | 每个子 agent 的完整轨迹，**进程死了文件还在**；旁边 `agent-<id>.meta.json` 有 `toolUseId` / `description` / `requestShape:"background"`，新版 CLI 还有 `finished` | 子 agent 忘了上报时，从这里抠「最后几步」兜底（§7.1）。`finished` 字段只在部分 meta 里出现，**未见文档，不依赖** |
| `.self_restart` → `.restart_greet` → `_post_restart_greet` | 自重启留言在重启后注入一轮合成消息（`bot/self_restart.py`、`channels/feishu.py`） | 续接清单搭这条车（§5.2） |
| `.dirty_restart` | 崩溃重启后下一条消息加前缀 | 崩溃重启同样要续接清单（§5.2） |
| `watch-task.py` / `cron-tool.py` / `inbox-send.py --phase` / `feishu-notify.py` | 见 §8 分工 | 不重复造 |

---

## 3. 登记什么、存哪里

### 3.1 存 Firestore：`bots/{name}/bg_tasks/{task_id}`

| | Firestore（推荐） | 本地文件（`~/.claude/closecrab/{name}/bg_tasks.json`） |
|---|---|---|
| 换机器（`dispatch-bot.sh move`）| 跟着 bot 走 | 留在旧机器上 |
| 子 agent 上报 | 子 agent 的 Bash 里直接写，不经 bot 进程 | 也行，但多个子 agent 并发写同一个 JSON 要加锁 |
| App / 别的 bot / 手机上查 | 将来 RPC 直接读；`inbox` 那套已经是这个模式 | 只能经 bot 进程转 |
| 写延迟 | 一次几十 ms，进度写要节流（§4.3） | 几乎为零 |
| bot 起不来时排查 | `firestore-query.py` 随处可查 | 要登那台机器 |
| 备份 | 三层备份自动覆盖 | 无 |

跟 `watch_tasks` / `scheduled_jobs` / `messages` 一致，放 Firestore。放在 `bots/{name}` 子集合下而不是
顶层集合：天然按 bot 隔离（§9 多 bot），查询不用带 `bot ==` 条件。新集合，**不碰已有 schema**，
老版本 bot 不认识它也不受影响。

### 3.2 文档字段

```jsonc
// bots/jarvis/bg_tasks/{task_id}   task_id ＝ CLI 的 task_id（子 agent 是 agentId，Bash 是 b 开头那串）
{
  // ── 身份（BotCore 登记时写，之后不改）
  "task_id": "a7853defe265bc609",
  "slug": "llm-api-compare",          // 人和子 agent 用的短名，见 §4.1；没有就自动生成
  "kind": "agent",                    // agent | bash
  "subagent_type": "general-purpose",
  "description": "China LLM API comparison public HTML",
  "prompt": "<完整 prompt，Bash 则是 command>",   // 截 50K 字符，超了另存 GCS 并留路径
  "tool_use_id": "toolu_…",
  "session_id": "<CLI session>",      // 判断能不能 SendMessage 续接（§5.3）
  "user_key": "…", "chat_id": "…",    // 通知谁：派它那一轮的用户和会话
  "turn_log": "<派它那一轮的日志 id>",
  "host": "cc-tw", "boot_id": "<本次 bot 进程启动 id>",
  "started_at": <ts>,
  "attempt": 1,                       // 第几次跑（重派 +1）
  "resumed_from": "<上一次的 task_id>", // 重派出来的才有

  // ── 自动进度（BotCore 从事件流写）
  "status": "running",                // running | done | failed | interrupted | resumed | abandoned
  "tool_uses": 37,
  "last_step": "在读 bot.py",          // 80 字，同 agent_state 的 last
  "last_seen": <ts>,
  "finished_at": <ts>, "summary": "<task_notification.summary>",

  // ── 子 agent 自报（bg-task.py update 写）
  "phase": "3/5 写测试",
  "notes": [{"ts": <ts>, "phase": "…", "text": "…"}],   // 只留最近 20 条
  "checkpoint": "前三节已写完并 commit 9d710e9，第四节从 §4.2 开始",
  "artifacts": ["docs/foo.md", "branch:feat/x", "commit:9d710e9", "gs://…/out/"],

  // ── 收尾（jarvis 用 bg-task.py resolve 写）
  "resolution": "resumed_as:<新 task_id>" | "abandoned:<理由>",
  "expire_at": <ts>                   // 终态后 7 天，启动清扫时删
}
```

**字段归属是硬规矩**：身份段只在登记时写；自动段只有 BotCore 写；自报段只有脚本写；
收尾段只有 jarvis 写。全部用 `update()` 按字段路径写，不 `set()` 整篇覆盖 ——
这样并发写不用事务也不会互相冲掉。唯一要事务的是状态迁移（§5.1）。

---

## 4. 进度怎么写进去

### 4.1 三层，越往下越不依赖谁记得

| 层 | 谁写 | 写什么 | 失效时 |
|---|---|---|---|
| ① 自动 | BotCore 钩子（`_on_step` / `_on_idle_sub_event`） | 登记、`tool_uses`、`last_step`、`status`、`summary` | 这一层不靠任何人自觉，是底线 |
| ② 自报 | 子 agent 跑 `scripts/bg-task.py update` | `phase` / `notes` / `checkpoint` / `artifacts` | 子 agent 忘了 ⇒ 退回 ①＋③ |
| ③ 事后抠 | 启动清扫时读 `subagents/agent-<id>.jsonl` 尾部 | 最后 N 个工具调用、最后一段话、写过哪些文件 | 文件没了（session 被清）⇒ 只剩 ① |

**不选「由 jarvis 汇总」**：jarvis 是主 agent，后台任务跑的时候它可能在干别的或者在睡；
让它去汇总等于又多一处要人记得。jarvis 只负责派活时在 prompt 里放模板，和收尾时 `resolve`。

### 4.2 子 agent 怎么知道自己是谁：prompt 里放 slug

CLI 的 agentId 是派出去之后才有的，子 agent 自己拿不到。所以 jarvis 派后台活时在 prompt
**第一行**写 `[bg-task: <slug>]`（kebab-case，≤ 32 字符）。BotCore 登记时从 `input.prompt` 里正则抠出来当 `slug`。

- 没写 slug ⇒ 照样登记（自动生成 `bg-<task_id 前 6 位>`），只是子 agent 无法自报，只有 ①③。
- slug 跟一个**仍在 running** 的同名任务撞了 ⇒ BotCore 照登，`bg-task.py update <slug>`
  按「同 slug 里最新的 running」解析。重派沿用原 slug（§5.3），旧的那条已是 `resumed`，不冲突。

### 4.3 节流

`task_progress` 和子 agent 的每个工具调用都会触发 ①。每个任务**最多 30 秒写一次**自动段
（内存里攒着，到点或状态变化时落盘）；状态迁移（登记 / done / failed）立即写。
⇒ 一个跑 20 分钟的子 agent 约 40 次写，Firestore 成本可忽略。

### 4.4 `scripts/bg-task.py`（新脚本，接口草案）

```
bg-task.py list [--all] [--json]            # 默认只列 running / interrupted；--all 含近 7 天终态
bg-task.py show <slug|task_id> [--json]     # 一条的全部字段 + 最近 notes
bg-task.py update <slug> [--phase P] [--note N] [--artifact A ...] [--checkpoint C]
bg-task.py resolve <slug|task_id> --resumed-as <new_slug|task_id> | --abandon "<理由>"
bg-task.py brief                            # 给人看的多行汇总（§6 短期方案用）
```

- 身份只认 `BOT_NAME` 或 `--bot`，**没有默认值**（同 `feishu-notify.py` 的教训：兜底默认值会借别人的身份写）。
  子 agent 的 Bash 从 CLI 继承 `BOT_NAME`（`main.py` 设的）。
- `update` 失败（网络 / 找不到 slug）只打一行 stderr、退出 0 —— **上报失败绝不能让子 agent 的活停下**。
- 不写 Firestore 之外的任何地方；不触发 turn、不发消息。

### 4.5 子 agent prompt 模板（jarvis 派后台活时贴在 prompt 开头）

```
[bg-task: <slug>]
这是一个后台任务，bot 可能中途重启。请照做：
1. 开工前跑 `python3 ~/CloseCrab/scripts/bg-task.py show <slug>`。如果里面有 checkpoint / artifacts，
   说明上一次做到一半被打断了 —— 从 checkpoint 接着做，已完成的阶段不要重做，先核对产物还在不在。
2. 每完成一个阶段跑一次：
   `python3 ~/CloseCrab/scripts/bg-task.py update <slug> --phase "<第几/共几 阶段名>" --note "<一句话结果>" [--artifact <文件|branch:x|commit:y>] [--checkpoint "<下一步从哪开始>"]`
3. 产物尽早落盘（写文件、commit），别只留在上下文里 —— 上下文在重启时会丢。
```

这几句写进 `main.py` 的 system prompt（跟 self-restart 那段放一起），并告诉 jarvis：
**预计超过 3 分钟的后台活才套模板**，短活不用（自动层 ① 已经够）。

---

## 5. 重启后怎么续

### 5.1 启动清扫（BotCore 初始化、channel 起来之前）

```
for doc in bots/{me}/bg_tasks where status == "running":
    if doc.boot_id != 本进程 boot_id:          # 上一个进程留下的
        事务: status running → interrupted, interrupted_at = now
        附上 ③ 事后抠的「最后几步」（存进 last_step / notes，标 source=transcript）
删除 expire_at < now 的终态文档
```

判据用 **`boot_id` 不等于本进程**，不用「进程还在不在」：后台子 agent 活在 CLI 进程里，
bot 进程一换，CLI 必然是新的，旧任务**一定**已经死了。不看 host —— 一个 bot 同一时刻只有一个进程，
换了机器旧任务同样已死。

后台 Bash 是例外：如果命令自己 `setsid` / `nohup` 了，它可能还活着。CLI 不在事件里给 Bash 的 pid，
所以清扫只能标 `interrupted` 并附上它输出文件的末尾（输出在 CLI 的临时任务目录里，具体路径以
`task_started` 事件为准，**待实测确认字段名**），由 jarvis 自己判断要不要 `ps` 一下。

### 5.2 把清单交给 jarvis：搭 `.restart_greet` 的车

清扫有 interrupted 时，生成一段「续接清单」，按启动方式分三种送法：

| 怎么重启的 | 现有机制 | 续接清单怎么送 |
|---|---|---|
| 自重启（有 note） | `_post_restart_greet` 跑一轮合成消息 | 清单**拼在 note 后面**，同一轮 |
| `/restart`（无 note） | 同上，报到轮 | 拼在报到文字后面，报到轮变续接轮 |
| 崩溃 / run.sh 拉起 / 机器重启（无 marker） | 只有 `.dirty_restart` 前缀，**没有主动轮** | 清扫时**自己写一个 `.restart_greet`**（目标用 `_self_restart_target` 的回退顺序），走同一条路 |

清单文字长这样（每条 3～5 行，最多列 10 条，多了给条数和 `bg-task.py list` 提示）：

```
[系统事件] 这次重启打断了 2 个后台任务。逐个决定：重派（从检查点接着做）还是放弃，
决定完用 bg-task.py resolve 记下来。没决定的下次重启还会再提醒。

1. llm-api-compare（agent，第 1 次，跑了 14 分钟，37 次工具调用）
   阶段：3/5 写对比表 ｜ 检查点：前三家已写进 docs/foo.md 并 commit 9d710e9
   产物：docs/foo.md, commit:9d710e9 ｜ 最后一步：在读 pricing 页
   可 SendMessage 续接：是（同一 session，轨迹文件在）
2. bg-b6tmk1ek1（bash）命令：python3 run_bench.py … ｜ 输出末尾：step 812/2000
```

**Discord / 钉钉**没有 boot 续接轮（见 `self_restart.py` 的注释），清单只能作为一条提示发出去，
等用户下一句话时 jarvis 再处理 —— 跟自重启留言在这两个通道的现状一致。

### 5.3 重派：两条路，优先第一条

1. **SendMessage 恢复原子 agent**（同一 `session_id`、轨迹文件还在时）。子 agent 带着自己的全部上下文接着干，
   最省。`turn_steps.note_task_started` 已经处理了「重启后被 SendMessage 恢复」的归属问题，说明这条路
   以前走通过；但**「进程被杀时正跑到一半的子 agent」能不能被 SendMessage 干净恢复，还没实测**，
   实现前先做一次：派一个数到 200 的后台 agent → 数到一半自重启 → SendMessage 让它继续，看它从哪接着数。
2. **重新派一个 Agent**（session 被重置过、轨迹没了、或第 1 条失败）。prompt ＝ 原 prompt（登记表里有完整的）
   ＋ 一段续接头：
   ```
   [bg-task: <同一个 slug>]
   【续跑，第 N 次】上一次在「<phase>」被 bot 重启打断。已有产物：<artifacts>。
   检查点：<checkpoint>。先核对这些产物还在且完整，然后从检查点接着做，不要重做已完成的阶段。
   ```
   BotCore 登记新任务时，发现 slug 跟一条 `interrupted` 的同名，就自动填 `attempt = 旧+1`、`resumed_from`，
   并把旧的那条翻成 `resumed`（jarvis 忘了 `resolve` 也不会重复提醒）。

放弃：`bg-task.py resolve <slug> --abandon "<理由>"`。

---

## 6. 重启前：`self-restart.py` 先列在跑的

`self-restart.py` 写 marker 之前查 `bg_tasks where status == running`：

- 没有 ⇒ 跟现在一样。
- 有 ⇒ 打印清单（slug / 阶段 / 跑了多久 / 有没有检查点），然后**拒绝写 marker、退出 2**，
  提示「确认要打断就加 `--interrupt-bg`」。jarvis 看到清单自己决定：加参数重来，或者先等。

这正好是 Chris 要的「jarvis 动态判断」：不自动等，但打断必须是一个**看过清单之后的显式动作**。
12-16 那两次丢任务，缺的就是「重启前看一眼」这一步。（这是拍板点 1，见文末。）

加了 `--interrupt-bg` 时，清单自动拼进 note 尾部（「重启前在跑：…」），重启后续接轮里 jarvis 一眼看到，
不用再靠清扫那份。

---

## 7. Chris 怎么看进度

### 7.1 短期：零 App 改动

| 方式 | 怎么做 | 改动 |
|---|---|---|
| **问 jarvis** | system prompt 加一句：被问「完了没有 / 进度怎样 / 后台在干嘛」时先跑 `bg-task.py brief` 再答，不要凭记忆 | 只改 prompt |
| **`/bg` 命令** | 飞书 / Discord / 钉钉的文本命令表加 `/bg`，回 `bg-task.py brief` 的内容（飞书用卡片） | 三个 channel 各几行（遵守三平台一致性） |
| 命令行 | `bg-task.py list` / `brief` | 新脚本本身 |

**不主动推进度。** 「后台小步骤不播报」是 Chris 定过的规矩：阶段变化只写登记表，不发飞书。
完成 / 失败本来就有 CLI 的 `task_notification` → 后台汇报轮，不再加一条。只有「被重启打断」
走 §5.2 的续接轮，那一轮 jarvis 的回复就是给 Chris 的通知。

### 7.2 长期：App 进度卡（**接口草案，App 功能冻结中，解冻后再做**）

照 `docs/livekit-cross-end-contract.md` 的风格。**本轮不改那张表** —— 落地时再登记进去。

| 名字 | 类型 | 方向 | 形状 |
|---|---|---|---|
| `cc.bg.list` | RPC | App → bot | 请求 `{all?: bool}`；回 `{ok, tasks[], more}`，按 14 KB 截（同 `cc.history`）。`tasks[]` 每条 `{id, slug, kind, desc, status, phase, n, last, started, finished?, attempt, artifacts[]}`（`n` ＝ 工具次数，`last` ＝ 最后一步 80 字，同 `cc.bot.state.tasks[]` 的字段名） |
| `cc.bg.get` | RPC | App → bot | 请求 `{id}`；回一条的全部字段＋最近 20 条 `notes`；不传 prompt 全文（太长，给前 500 字） |
| `cc.bg.update` | 数据消息，topic 同 `cc.bot.state`（`<房间名>-speaker`），reliable | bot → App | `{v:1, id, slug, status, phase, n, last}`；只在**状态迁移或阶段变化**时发，不随每个工具调用发（那个已经有 `cc.bot.step`） |
| `cc.caps` 加 `bg` | 能力位 | — | App 据此决定显示不显示进度卡入口 |

跟现有 `cc.bot.state.tasks[]` 的关系：那是**本轮**的实时大屏（含前台子 agent），进度卡是**跨轮、跨重启**的后台清单。
App 可以用 `tu` / `id` 把两边对上。

---

## 8. 跟现有机制的分工

| 机制 | 管什么 | 活在哪 | 重启后 |
|---|---|---|---|
| CLI 自带 task-notification | 后台任务跑完叫醒主 agent | CLI 进程内 | 丢 |
| **bg_tasks（本设计）** | 给 CLI 内的后台任务**记账**：在跑什么、做到哪、产物在哪；重启后列出来交给 jarvis | Firestore | 留着，触发续接轮 |
| `watch-task.py` | 盯一个**进程外**的长跑任务（训练、`setsid` 起的脚本），有进展播报、完了 inbox 交接 | Firestore ＋ cron-daemon | 不受 bot 重启影响 |
| `cron-tool.py` | 按时间触发一轮 | Firestore ＋ cron-daemon | 不受影响 |
| `inbox-send.py --phase` | **bot 之间**的多阶段任务 | Firestore `messages` | 不受影响 |
| `feishu-notify.py` | 零 turn 发一条通知 | — | — |

**选型规则**（写进 system prompt）：

- 几分钟到一小时、要用模型干活（读代码、写文档、调研）⇒ 后台 Agent ＋ bg_tasks 模板。
- 超过一小时、或者是跑一个程序等结果（训练、benchmark、编译）⇒ **不要放 CLI 后台**，`setsid` 起进程 ＋
  `watch-task.py` 盯，天然不怕 bot 重启。bg_tasks 不接管这类。
- bg_tasks 不发通知、不触发 turn（唯一例外是启动时的续接轮），不跟 task-notification 抢活。

---

## 9. 失败模式

| 情况 | 后果 | 怎么兜 |
|---|---|---|
| 子 agent 忘了 `update` / prompt 没套模板 | 没有 phase / checkpoint | 自动层 ① 照样有状态和最后一步；清扫时 ③ 从轨迹文件抠最后几步和写过的文件。续接清单里标「无检查点」，jarvis 重派时让子 agent 先自己盘点产物 |
| `update` 写失败 | 少一条进度 | 脚本退 0 不阻断；下次 update 照写 |
| 登记表残留 `running`（bot 被 kill -9、机器掉电） | 看起来永远在跑 | 下次启动清扫按 `boot_id` 翻成 interrupted；bot 一直不起来时 `list` 显示 `last_seen` 多久以前，人能看出来 |
| interrupted 一直没人 resolve | 每次重启都提醒 | 连续提醒 2 次或超过 24 小时 ⇒ 自动 `abandoned:stale`，清单里不再列 |
| 重复重派（jarvis 派了两次、或续接轮跑了两遍） | 两个子 agent 干同一件事 | 同 slug 已有 running 时，BotCore 登记照做但在这一轮的工具结果后面追加一行提示「slug X 已有一个在跑」（**只提示不拦**，拦截要动 CLI，不值得）；`.restart_greet` 先删后读，不会重复触发 |
| 续跑又被打断（重启循环） | attempt 一直涨 | `attempt ≥ 3` ⇒ 续接清单里该条标「已连续被打断 3 次，建议改走 setsid ＋ watch-task」，不再建议原样重派 |
| 两条同 slug 的 running（撞名） | `update` 写到哪条 | 按「同 slug 最新的 running」；`list` 里会看到两条，jarvis 可 resolve 掉一条 |
| 多个 bot | — | 各写各的 `bots/{name}/bg_tasks`，脚本身份只认 `BOT_NAME`；同机多 bot 互不可见。bot 派给别的 bot 的活走 inbox，不进 bg_tasks |
| 同一个 bot 起了两个进程（重复实例 bug） | 后起的会把先起的那个的任务标 interrupted | 本来就是要修的故障（Troubleshooting 里有）；清扫日志打出被翻的条数，便于发现 |
| session 被重置（`/end`、上下文溢出换 session） | CLI 换了，任务同样死了 | 走同一套：worker 重建时也跑一次清扫（只清本 user 的、`session_id` 不等于新 session 的）；这种只能走「重新派」，SendMessage 不可用 |
| prompt 很长 / 含敏感内容 | 文档超限；备份快照带上 prompt | 截 50K；`firestore-backup-cron.sh` 的 JSON 快照跳过 `bg_tasks` 的 `prompt` 字段（快照进的是私有仓库，但没必要备份它） |
| Firestore 不可用 | 登记写不进去 | 全部 log + 跳过，**绝不影响回答和子 agent**；内存里攒的下次再写 |

---

## 10. 其他 worker

- **Gemini ACP（jetski / agy）**：`acp_subagent.py` 已经把 `invoke_subagent` 翻成 Claude 那套事件
  （`Agent` tool_use ＋ `task_started` ＋ 结束时补 `task_notification`），自动层 ① 原样可用。
  但 ACP 不回传子 agent 内部步骤，`tool_uses` / `last_step` 会一直空；而且 `session/prompt` 会等子 agent
  跑完才返回 —— 它的子 agent 不是真正的「后台」，重启打断的语义跟 Claude 一样。
- **dsh**：`subagent` 工具默认后台。事件映射还没有翻成 `task_started` 那套，接入要另做，先不做。
- **kilo / openclaw**：没有已知的后台子 agent 事件，不接。

---

## 11. 落地顺序（拍板后）

1. `scripts/bg-task.py` ＋ BotCore 自动登记钩子 ＋ 启动清扫（不送续接轮，只标 interrupted）。先跑两天看登记准不准。
2. 续接清单接 `.restart_greet`（含崩溃重启自己写 marker）；system prompt 加模板和选型规则。
3. `self-restart.py` 的列清单 ＋ `--interrupt-bg`。
4. `/bg` 命令（三个 channel）。
5. 实测 §5.3 第 1 条（SendMessage 恢复被杀的子 agent），决定续接清单里默认推荐哪条路。
6. App 解冻后：§7.2 的三个接口 ＋ 登记进 `livekit-cross-end-contract.md`。

每一步都配单测（纯逻辑部分照 `agent_state.py` / `turn_steps.py` 的做法：不 import firestore，注入读写函数）。

---

## 12. 要 Chris 拍板的

1. **`self-restart.py` 有后台任务在跑时是「拒绝 + 要求 `--interrupt-bg`」还是「只打印清单照常重启」？**
   推荐**拒绝 + 显式参数**：不等于自动等，jarvis 加个参数就能过；但保证每次打断前都看过清单。
2. **启动续接轮：发现 interrupted 时是否一律起一轮 LLM（崩溃重启也起）？** 推荐**一律起**：
   崩溃恰恰是最没人记得后台任务的时候；成本是一轮 turn，只在真有 interrupted 时发生。
3. **续接默认走哪条：SendMessage 恢复原子 agent 还是重新派？** 推荐**先实测**（§11 第 5 步）：
   能干净恢复就默认 SendMessage（省 token、带上下文），否则默认重新派 ＋ 检查点续接头。
