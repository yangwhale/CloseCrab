# 汇报经理（Manager）设计：让主 bot 带团队，而不是当传声筒

> 状态：Chris 已批（2026-12-05）。第一、二步已实现（`scripts/manager.py`、`closecrab/managers/TEMPLATE.md`、watch-task `--skip-if-unchanged`），用法见 [manager-pattern.md](manager-pattern.md)；第三、四步待做。
> 待拍板项的结论：档案等放 `~/.closecrab/managers/<name>/`、不进 git；静默＝去掉空白后为空或正文只有 `<silent/>`（第三步）；先只在 jarvis 上用。
> 来源：2026-12-05 flash 项目实战。当天 jarvis 派出 8 条子线并行干活，子线的进度几乎一分钟一条推到 Chris 飞书，他听不过来。下午到晚上，Chris 一步步教出了一个汇报经理「老王」。这份文档把临时拼出来的那套做成 CloseCrab 的正式能力。

## 1. 要解决的问题

主 bot 一派活，就有三股消息涌向用户：

| 来源 | 现在怎么到用户那里 | 问题 |
|---|---|---|
| 子线主动汇报（SendMessage / inbox） | 每条触发主 bot 一个 turn，turn 的回复推到飞书 | 刷屏；主 bot 忍不住逐条转述 |
| 子线 turn 结束的自动通知（task-notification） | 同上 | 同一件事报两遍；没内容时主 bot 回一个「·」，变成一串空消息 |
| watch-task 的 REPORT | feishu-notify 直发文字 | 用户在听语音时听不到，等于没报 |

用户要的是：**下属照常汇报，但先交给一个经理消化；经理决定什么时候、用什么话报给老板；要拍板的、影响交付的、要人动手的马上报；频率不限，只要是经理判断过的。**

## 2. 当天的临时实现（已验证可用）

```
子线 ──report.sh──► ~/managers/laowang/inbox.jsonl
                          │（每 60 s）
                   watch-task「laowang」（sonnet）
                     读档案 laowang.md + 已报记录 reported.md
                          │ 值得说 / 要拍板
                   inbox-send ──► jarvis ──口播──► Chris
```

踩出来的硬规矩（都写进了老王的档案）：

1. 经理的回复第一行只能是 `SKIP`，汇报一律通过命令发出。否则 watch-task 判定违约，连续 3 次就停掉（当天停过两次）。
2. 汇报要交给主 bot 念出来，不能走纯文字旁路：用户靠语音听，文字等于没报。
3. 经理无状态、每分钟醒一次，记不住报过什么，所以要有「已报」记录。
4. 主 bot 亲口跟用户说过、或已经拍板的事，要在收件箱里留标记（`lvl=told` / `decided`），经理看到就不再报。否则同一件「需拍板」会被报两三遍。
5. 经理的档案分两层：行为规范（通用），以及按日期追加的「经验」（老板每纠正一次就补一条）。经验写在文件里，不靠模型记忆，所以越教越老练。

## 3. 做进 CloseCrab 的方案

### 3.1 目录与文件

| 位置 | 内容 | 进不进 git |
|---|---|---|
| `closecrab/managers/TEMPLATE.md` | 通用行为规范：定位、口吻、三档分级（马上说 / 合并说 / 不说）、输出契约、标记约定 | 进 |
| `~/.closecrab/managers/<name>/profile.md` | 这个经理的名字、性格、服务对象的偏好，以及「经验」一节 | 不进（每个用户私有） |
| `~/.closecrab/managers/<name>/inbox.jsonl` | 收件箱，一行一条 `{t, src, lvl, msg}` | 不进 |
| `~/.closecrab/managers/<name>/cursor`、`reported.md` | 读到哪一行、已报过的事 | 不进 |

经验文件放在用户目录下，经理换机器时用 `sync-memory.sh` 一并同步。

### 3.2 命令

```bash
# 任命一个经理：建目录、从模板生成 profile、起 watch-task
python3 scripts/manager.py hire laowang --boss-bot jarvis [--style 稳重] [--interval 60] [--model sonnet]

# 子线汇报（替代 SendMessage 给主 bot）
python3 scripts/manager.py report laowang <来源> <info|decision|urgent> "<正文>"

# 主 bot 记一笔「我已亲口说过 / 已拍板」
python3 scripts/manager.py mark laowang told|decided "<一句话>"

# 老板纠正了汇报方式：往经验里追加一条
python3 scripts/manager.py learn laowang "<日期 + 老板原话 + 怎么改>"

python3 scripts/manager.py list | status laowang | fire laowang
```

`hire` 内部调用 `watch-task.py create`，提示词由模板拼成，固定带上第 2 节的五条硬规矩；24 小时到期后由 `manager.py` 自动续建。

### 3.3 系统提示（`build_system_prompt`）

在 Team / Inbox 段后面加一段「汇报经理」，仅在本机有在任经理时注入，约 300 token：

- 你有经理 `<name>`。派子线（Agent 工具或 inbox 派活）时，在任务说明里写明：进度用 `manager.py report <name> …` 汇报，不要 SendMessage 给你；turn 结束的输出只写一行。
- 收到 `[<name>汇报]` 时原样口播，不加工成长文，也不再补充总结。
- 你亲口告诉用户、或请用户拍板过的事，用 `manager.py mark` 记一笔。
- 用户对汇报方式提要求时，用 `manager.py learn` 写进经理的经验。

### 3.4 bot 侧改动（`closecrab/bot/botcore.py`）

1. **后台回复静默**：`_deliver_bg_result` 现在只拦空字符串。加一条：去掉空白后为空，或正文只有约定的静默标记 `<silent/>`，就不发。子线完成通知没有新内容时，主 bot 回 `<silent/>`，用户不再看到「·」。
2. **（可选）完成通知节流**：同一个 task 在 N 秒内的重复完成通知，只交给主 bot 一次。先不做，看第 1 条够不够。

### 3.5 不改的部分

- watch-task 的三步协议（SKIP / REPORT / DONE）不改，经理只用 SKIP。
- Firestore inbox 协议不改，经理转给主 bot 时就是一条普通 inbox 消息。

## 4. 风险与取舍

| 风险 | 处理 |
|---|---|
| 经理每次醒来都是一次 sonnet 调用，每分钟一次，一天约 1440 次 | 收件箱没有新行时，在探针启动前就短路（watch-task 加 `--skip-if-unchanged <文件>`，文件没变就不起模型）；实际只在有新汇报时花钱。实现时补了 `--skip-max-idle 600`：经理某轮决定「先攒着」而之后没有新行时，最多 10 分钟也会被叫醒一次（上线当天实测撞到过） |
| 经理判断失误，把要紧的事压着不报 | `urgent` / `decision` 级别由写入方标注；经理对这两级只能「立刻转」，不能攒 |
| 主 bot 和经理重复报 | `mark told/decided` + `reported.md`；模板里写死「看到标记就不报」 |
| 经理被停（违约 / 到期）后没人发现 | `manager.py` 续建时检查上一次退出原因，违约就把最后一次输出写进经验，并告诉主 bot |
| 改动要重启 bot，会断掉正在跑的子线 | 选子线全部空闲时上线；`manager.py` 和模板不依赖重启，可以先上，系统提示和静默标记随下次重启生效 |

## 5. 分步上线

1. `manager.py` + 模板 + 文档（不改 bot 代码，不用重启）。把今天的老王迁过去，验证一天。
2. watch-task 加 `--skip-if-unchanged`，经理空转不再花钱。
3. `bot.py` 静默标记 + `build_system_prompt` 注入（需要重启，挑子线空闲时做）。
4. 写进 `CLAUDE.md` 的常用命令和 `docs/stack-overview.md`。

每一步单独 PR，commit 走 `-F`，不署名 AI。

## 6. 待拍板

1. 经理档案（性格、经验）放 `~/.closecrab/managers/`、不进 git，可以吗？还是要进一个私有仓库，方便多台机器共享？
2. 静默标记用 `<silent/>`，还是直接把「全空白」当静默就够了？
3. 第一步先只在 jarvis 上用，还是 hulk、tommy 一起上？
