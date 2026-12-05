# 汇报经理（manager.py）使用说明

主 bot 派出很多子线时，子线不直接向主 bot 汇报，而是写进经理的收件箱；经理（一条 watch-task 探针）
定期醒来，按通用规范和自己的档案过滤、合并，值得说的才交给主 bot 念给老板听。
为什么这样做、硬规矩从哪来，见 [manager-pattern-design.md](manager-pattern-design.md)。

## 命令

```bash
M="python3 ~/CloseCrab/scripts/manager.py"

# 任命：建 ~/.closecrab/managers/<name>/，生成档案，起 watch-task（sonnet，60 s 一次，24 h 到期）
$M hire laowang --boss-bot jarvis --display-name 老王 [--style "稳重，少说形容词"] [--interval 60] [--model sonnet]

# 子线汇报（写进派活说明里，代替 SendMessage 给主 bot）
$M report laowang <来源> info|decision|urgent "<正文>"

# 主 bot 记一笔：已亲口告诉老板 / 老板已拍板（经理看到就不再报同一件事）
$M mark laowang told|decided "<一句话>"

# 老板纠正了汇报方式：写进档案「经验」一节（自动加日期）
$M learn laowang "<老板原话 + 怎么改>"

$M list                 # 所有经理及其 watch-task 状态
$M status laowang       # watch-task 状态、收件箱行数、cursor、最近几条已报
$M fire laowang         # 停 watch-task，目录保留
$M rehire laowang       # 按 config.json 重建 watch-task；上次违约被停会先把原因写进经验
```

## 文件

| 位置 | 内容 |
|---|---|
| `closecrab/managers/TEMPLATE.md` | 通用行为规范（进 git）：定位、口吻、三档分级、输出契约、标记约定、已报记录 |
| `~/.closecrab/managers/<name>/profile.md` | 档案：身份、性格、服务对象偏好、经验（不进 git） |
| `~/.closecrab/managers/<name>/inbox.jsonl` | 收件箱，一行一条 `{t, src, lvl, msg}`，`t` 是香港时间 |
| `~/.closecrab/managers/<name>/cursor` / `reported.md` | 经理处理到第几行 / 已报过的事 |
| `~/.closecrab/managers/<name>/config.json` | hire 参数，rehire 用 |

## 要点

- 经理的回复只能是 `SKIP`，汇报一律走 `inbox-send` 交给主 bot。回复里写别的，连续三次会被 watch-task 停掉。
- `status` / `list` 发现 watch-task 已停（到期、违约、出错）会给出 `rehire` 命令。到期是正常的（max-age 24 h），续建即可。
- 经理每轮都只回 `SKIP`，所以 `hire` 把 watch-task 的停滞检测关掉了（`--stall-after` 设成到不了的值），不会往飞书贴「可能卡住了」。
- 省钱：`hire` 默认给 watch-task 带 `--skip-if-unchanged <inbox.jsonl> --skip-max-idle 600`。收件箱的 mtime＋大小
  跟上次探针跑时一样就不起模型、直接记 SKIP；只在有新汇报时花钱。经理决定「先攒着」时会 `touch` 收件箱让下一轮再醒；
  万一它忘了，最多 10 分钟也会被强制叫醒一次。`--no-skip-if-unchanged` 关掉这条。
- `status` 里 `unchanged_skips` 是省下的探针次数。
