# LiveKit 跨端接口对照表

**服务端提供了什么、客户端接了哪些 —— 一处看全。**

> 这份表是 2026-09-22 补的，起因很具体：播放控制的六个 RPC 在服务端
> **躺了很久没有任何调用方**，注释里明明写着「让 app 能遥控」。
> 能接上是因为 Chris 恰好问了一句「那五个按钮能不能接到 app 上」。
>
> ⚠️ **「做好了但没人用」在日志里是隐形的** —— 服务端永远不会打印
> 「没人调我」。缺的不是代码，是**一处两边都会看到的清单**。

> **App 聊天页消息流重写（2026-12-16 起，`feat/chat-pipeline`）**：消息编号、`cc.post` 回执、影子 `oseq` / `trev` / `rrev` / `state`、`cc.line.get`、`lk.transcription` 的 `cc.*` 属性等改动的设计与服务端改动清单见 [`app-chat-pipeline-design.md`](app-chat-pipeline-design.md)（§0.1、§5.1）。服务端第一批已落地（`pipeline2`）：`lk.transcription` 每行带属性 `cc.oseq` / `cc.trev` / `cc.rrev` / `cc.ts` / `cc.log?` / `cc.state?`（字符串），2027-01-01 起另带 `cc.source`（app / voice / feishu / inbox，同影子 `source`）和 `cc.spoken?`（`"1"` 这一行进了 TTS / `"0"` 没有，同影子 `spoken`，老行没有就不带）；影子行字段 `oseq`（第一次记下时的 seq，之后不变，**排序用它**）、`trev`（正文 / 状态版本）、`rrev`（表情版本，没点过 0）、`state`（用户行：received / submitted / failed …）；`seq` 仍是同步游标。服务端起的 id 主体统一成 `<毫秒 hex>-<8 位随机 hex>`。

相关仓库：服务端 `closecrab/livekit/room.py`（房间连接、bot → App）、`closecrab/channels/app/`（App → bot）；
语音助手 agent（独立仓库）；客户端 `agent-starter-swift`。

## 0. 版本与正本（2027-01-02 起，先读这一节）

**契约版本：`1.0`** ｜ 机器可读正本：[`contracts/app-livekit.v1.json`](../contracts/app-livekit.v1.json) ｜ 文末「接口总表」由它生成。

- **唯一正本是那份 JSON**：每个接口的名字、方向、字段类型、必填 / 可缺、引入版本、caps、废弃标记都在里面。
  本文其余部分是**说明**（为什么这样设计、时序、坑），跟正本说法冲突时以正本为准，并当场把说明改对。
- **两端各自对拍**：服务端 `tests/test_app_contract.py` 静态扫描代码里实际注册的 RPC、发出的属性 / 数据消息 / 流，
  跟正本逐项比，**代码有正本没有、正本有代码没有都失败**；App 端照 [`docs/app-contract-swift.md`](app-contract-swift.md) 读同一份 JSON 做对拍。
- **服务端宣告版本**：参与者属性 `cc.contract_version`（字符串，如 `"1.0"`），跟 `cc.caps` / `cc.boot` 同一次写。
  缺这个键 ＝ 契约化之前的老服务端；老 App 不认这个键，照旧工作。

**版本策略**（`MAJOR.MINOR`，文件名只带大版本：`app-livekit.v1.json`）：

| 改动 | 版本 | 例子 |
|---|---|---|
| 加字段（可缺）、加接口、已有枚举加取值、加 caps | **小版本** +1（1.0 → 1.1） | `cc.playback.skip` 加 `scope`；`cc.caps` 加 `live_stage` |
| 删接口 / 删字段、改名、改类型、可缺变必填、改语义、收窄取值 | **大版本** +1（1.x → 2.0），新开 `app-livekit.v2.json` | 把 `cc.playback.seek` 的 `delta` 删掉 |
| 废弃 | 小版本里先给条目（或字段）加 `deprecated {since, remove_in, replacement, note}`，至少保留一个小版本、两端都切走，才能在下一个大版本删 | 签票旧签法 `shared_hmac`（见正本 `http_auth`） |

- **客户端必须忽略不认识的字段和枚举取值**（这是「加 ＝ 小版本」成立的前提）；新能力靠 `cc.caps` 探测，不靠比版本号。
- 改接口的顺序：**先改 JSON（升版本号、写 `since` / `added`）→ 跑 `python3 scripts/contract-doc.py` 更新总表 → 改代码**，
  同时改 `closecrab/channels/app/protocol.py` 的 `CONTRACT_VERSION`。测试会拦住漏掉的任何一步。
- 条目上的 `since` 是契约版本，`added` 是实际上线日期；v1.0 把契约化之前已经上线的接口一次收了进来，所以它们的 `since` 都是 `1.0`。

---

## 1. RPC（要回执的**动作**）

注册在 **`<房间名>-speaker`** 这个参与者上
（identity 由 `f"{bot_name}-speaker"` 拼出，房间名 ＝ bot 名）。
全部返回 JSON `{"ok": bool, ...}`。

> ⚠️ **`cc.playback.*` 的 `error` 是中文人话，不是机器码**（2027-01-02 对拍时补记）：入参不对时回 `{ok:false, error:"sec 超出范围"}`、
> `"scope 只能是 turn 或 section"`、`"queue 必须是最多 16 个非空 fid 的数组"`、`"没有可重播的段"`、`"语音栈没起"` 这类句子（`app/playback_rpc.py` 的 `_register_playback_rpc`），
> 执行层判「现在做不了」时只回 `{ok:false}`。App 只看 `ok`，别按 `error` 分支。别的 RPC 的 `error` 才是下表列的机器码。

| 方法 | 入参 | 返回 | 客户端 |
|---|---|---|---|
| `cc.playback.pause` | `{fid?, reason?}` **`reason:"ptt"`（2026-12-22 加）＝ 按住说话自动停的**，不带 ＝ 用户手动停的（决定停着时来了新消息怎么办，见 `cc.playback.state` 的 `pause_by`）；多端以最后一次暂停为准，但 ptt 不会把手动的降级。`fid` 不传＝当前段；**带 fid（2026-12-14 晚）只在播放器正放着这段时才动播放器**，另记「这台 App 把这段停着」（轮到 App 本地播的段，`wait_local_done` 停着的时间不算超时）。**12-14 22:49 起暂停 ＝ 整个队列停**：播放器里没在放时（两段之间）记「下一段先停住」；点名的段服务端已不在管（App 晚了一拍）按不点名处理 | `{ok}`（带 fid 恒 true） | ✅ |
| `cc.playback.resume` | `{fid?, reason?}` **`fid` 是搁置的段（`shelved` 里有）⇒ 从停的位置接着放（2026-12-22）**，重播缓存没了 → `ok:false`；**`reason:"ptt"` 只放开按住说话停的**，别的设备已经手动停了 → `ok:false`、不动。其余同上，记「放开了」；12-14 22:49 起一律取消「下一段先停住」 | `{ok}`（带 fid 恒 true） | ✅ |
| `cc.playback.stop` | — | `{ok}` | ✅ |
| `cc.playback.skip` | `{fid?, scope?}` 不传＝当前段（**2026-12-14 22:49 加**）。这段结束（可重播），队列里的下一段立刻开播；暂停着按 ＝ 跳过＋继续；**后面没段（最后一段）也能跳 ＝ 直接播完、状态回 idle，不重播不跳别处**（12-21 13:49）；两段之间暂停着按 ＝ 取消「下一段先停住」。**`scope`（2027-01-01 加，Live Lecture Stage）**：`"turn"`（默认，老行为：进行中的讲课分段回合里跳过当前段并静音同一回合剩余段）或 `"section"`（仅跳过当前 1 节、`_finish_cards(..., stop=False)`，立刻放出并开播下一节）。注意：**历史队列连播（`replay {queue:[...]}`）期间**按 `skip`（不论默认 `"turn"` 还是 `"section"`）均只跳过当前重播段并接着播队列里的下一段；`cc.playback.stop` 同样只停当前段（队列下一段仍会续播），目前没有停整队的接口，App 需暂停整队请调 `cc.playback.pause` | `{ok}`（没有可跳的段 / `scope` 非法 false） | ✅（`scope` ⏳ App 待接） |
| `cc.playback.replay` | `{fid?, queue?}` 不传 `fid` ＝当前段。**2026-12-15 起改服务端播放状态**：这段排到播放队列最前面、当前段让路，房间里每台设备一起放（见 `docs/voice-playback-state.md`）；是当前段就倒回 0 秒。服务端重播缓存（7 天）没了 → `ok:false`。**`queue`（2027-01-01 加，Live Lecture Stage）**：可选后续段 fid 数组（≤16），紧跟在 `fid` 后顺序入队实现历史回合多端/锁屏连续回播（若首项 `fid` 或中间项已过期/缺失，自动跳过坏项续播下一个有效段，全部不可用才回 `ok:false`；连播中按 `skip` 跳至队内下一段，`cc.playback.stop` 只停当前段、暂不提供停整队接口，暂停整队用 `cc.playback.pause`；老服务端忽略） | `{ok}` | ✅（`queue` ⏳ App 待接） |
| `cc.playback.seek` | `{delta}` **比例** −1…1；或 `{sec}` 秒数（**2026-12-15 加**，±3600 以内，新 App 用） | `{ok}` | ✅ |
| `cc.playback.state` | `{}`（**2026-12-15 加**）。拉一次服务端播放状态；调过的 App 记为「认服务端状态」（`choose_mode` 才敢让多台各自本地放）。也是校时样本：回包 `now` 当成落在发出 / 收到的中点 | `{ok, state, now}`，`state` 同数据包 `cc.playback.state` | ✅（`CCPlaySyncDriver`）|
| `cc.playback.progress` | — | `{ok, active, paused?, played?, total?, fid?, queued}`（**没有当前段时只回 `{ok:true, active:false, queued}`**，`paused` 也不带 —— 2027-01-02 对拍时补记）（`queued` ＝ 排在当前段后面还没轮到的正式回复段数，12-14 22:49 加；12-21 起 App 的 ⏭ **不再**据此置灰，有当前段就能按） | ✅ |
| `cc.history` | `{since_seq?, limit?}`；或 `{mode:"latest", limit?, before_oseq?, before_id?}`（`pipeline2`，按 `oseq` 从新往旧翻页） | `{ok, lines[], more, last_seq, head_seq}`；latest：`{ok, lines[]（页内升序）, more, head_seq, oldest_oseq?, oldest_id?}`，下一页带 `before_oseq=oldest_oseq, before_id=oldest_id`，翻完从 `head_seq` 起 `since_seq` 增量。行多出 `oseq` / `trev` / `rrev` / `state?`（见 §5） | ✅（`CCChatSync`，2026-12-10）；latest 待新 App |
| `cc.line.cancel` | `{id}`（行 id，`cca-` / `ccv-`） | `{ok:true, status:"cancelled"\|"running"\|"done"\|"unknown"}` / `{ok:false, error:"bad_request"}` | ✅ App 取消一条还在排队的消息（12-17 加，`core/app_queue`）。cancelled ＝ 摘掉、**不交给 bot**，影子状态 `cancelled` 并推 `cc.line.state`；running ＝ 正在处理（App 提示长按「处理中」卡片停）；done ＝ 已处理完；unknown ＝ 这个进程没收过（太老 / 重启过）。取消和「拿到锁开跑」在同一把锁里判，不会两头都成 |
| `cc.line.resubmit` | `{id}`（已取消的那条，`cca-` / `ccv-`） | `{ok:true, status:"resubmitted"\|"queued"\|"running"\|"done"\|"unknown"}` / `{ok:false, error:"bad_request"\|"not_ready"}` | ✅ App「已取消 · 重发」（12-17 加，`core/app_queue.requeue`）。服务端记着最近 200 条怎么交给 bot，原样**用同一个编号**再交一遍（行位置不变），影子状态改回 `received` 并推 `cc.line.state`，之后照常 queued / submitted；unknown ＝ 进程重启过或太老，App 提示重新发。caps `resubmit` 有才出入口 |
| `cc.turn.stop` | `{}`（可带 `log`，目前不看） | `{ok:true, stopped}`（`stopped=false` ＝ 当时没有在跑的一轮）/ `{ok:false, error:"bad_request"\|"not_ready"\|"timeout"\|"failed"}` | ✅ App 长按「处理中」卡片（12-17 加）。走跟打字急停同一个出口 `BotCore.interrupt_worker`：**只停当前前台这一轮，后台子 agent / 后台任务不动**（worker 软中断默认放过它们），不往聊天里写「停」；卡片靠随后的 `cc.status` 变空闲消失 |
| `cc.loc` | `{name, tz}`：粗略地名（手机反向地理编码，≤60 字）＋ IANA 时区名 | `{ok:true}` / `{ok:false, error:"bad_request"}` | ⏳ App 待接（12-23 加）。位置变了（移动几百米 / 隔半小时 / 换时区）才调；服务端记下，**下一条**交给 bot 的消息在 `[当前时间]` 下插 `[位置: 地名 · 时区 tz]`（非港澳台/内地时区补当地时间），插完即清。不收坐标；精确位置走加号「发送位置」直接发文字 |
| `cc.diag.upload`（服务端→App 的 RPC） | `{minutes}` | App 回 `{ok, bytes?}` | ⏳ App 待接（12-24 加）。服务端 `scripts/app-diag-pull.sh [分钟]` 写 REQUEST，频道 5 秒内对房间里的 App 调此 RPC；App 把最近 N 分钟 diag 日志用**字节流 topic `cc.diag`** 传上来（attributes 可带 `cc.device`=设备名，name=文件名，≤30 MiB），服务端落盘 `~/.closecrab/app-diag/<设备>/<HKT时间>-<文件名>`。App 也可定时主动上传同一字节流 |
| `cc.line.get` | `{id}` | `{ok, status:"pending"}`（`cc.post` 还在处理；`ccv-<clip>` 那段语音流在收 / 在转写，12-17）/ `{ok, status:"line", line}` / `{ok, status:"unknown"}`（影子没加载完）/ `{ok, status:"gone"}` | 待新 App（`pipeline2`，2026-12-16 晚加）|
| `cc.audio` | `{kind: "voice"\|"reply", ref}` | `{ok, kind, ref, mime, bytes}`；取不到 `{ok:false, kind, ref, error:"expired"}`；**这段回复从来没合成成功** `{ok:false, kind:"reply", ref, error:"not_synthesized", can_regen}`（2026-12-16，老 App 当「没取到」）；参数不对 `error:"bad_request"` | ✅（`CCHistoryAudio`，2026-12-10；`not_synthesized` 2026-12-16）|
| `cc.audio.regen` | `{kind: "reply", ref}` | 让服务端拿记下的原文现合成一次：`{ok:true, kind, ref, pending:true}`，合成完整后用字节流 `cc.audio` 发给调用方（同 `cc.audio`），合成不全不发；重播缓存本来就在 → 等同 `cc.audio`；不知道原文 `error:"expired"`；`kind` 不是 reply `bad_request` | ✅（`CCHistoryAudio.regenerate`，2026-12-16）|
| `cc.reply.got` | `{fid}`；或 `{fids:[…≤100], sync:true}`（**2026-12-15 加**：新 App 每次连上报一遍本机有哪些段，`sync` ＝ 认服务端状态） | `{ok}`；fid 都不合法 / 不是 App 调的 `{ok:false, error:"bad_request"}` | ✅（`CCReplyQueue` / `CCPlaySyncDriver`）|
| `cc.reply.done` | `{fid}` | 同上 | ✅（`CCReplyQueue`，2026-12-14）|
| `cc.turn.steps` | `{log, since?}` | `{ok, log, src, status, total, steps[], more, next}` ＋ 可选 `started` / `duration` / `ctx_pct` / `turn_no` / `worker` / `model` / `task` / `title` / `omitted` / `subs[]` / `spawns[]`；找不到 `{ok:false, log, error:"not_found"}`；没给 log `error:"bad_request"` | ✅（步骤详情页 `CCTurnSteps`，2026-12-14）|
| `cc.turn.step.detail` | `{log, n, r?, off?}` | `{ok, log, n, line, src, full, has_out, cmd_len, out_len, off, next, more, cmd_part, out_part}` ＋ 可选 `tool` / `pending` / `lines` / `omitted` / `err` / `note`；找不到 `error:"not_found"`；`n` 越界 `"bad_index"`；那一行不是工具调用 / 结果 `"not_tool"`；没给 log 或 n `"bad_request"` | ✅（步骤页点一行展开，2026-12-15）|
| `cc.post` | `{cid, text?, atts:[att id…], quote?}`（atts ≤ 9，text ≤ 2000 字；text / atts 两样至少有一样；`quote` 见 **§5d**，2026-12-15 加，不合法只忽略引用、正文照发） | `{ok:true, id:"cca-<cid>", oseq, trev, ts, state}`（`oseq` / `trev` / `ts` / `state` 2026-12-16 晚加，`pipeline2`；老 App 只读 ok / id）；附件没到齐 `{ok:false, error:"missing", ids:[…]}`；`error:"too_many"` / `"not_ready"`（bot 主通道没就绪）/ `"bad_request"`（参数不对、不是 App 调的） | ✅（App 附件第一期，2026-12-14；带引用的纯文字也走它，App 引用第一期 2026-12-15）|
| `cc.file.get` | `{id, variant:"thumb"\|"full"}` | `{ok:true, id, variant, mime, bytes}`；过期 / 没有 `{ok:false, id, variant, error:"expired"}`；参数不对、文件要缩略图 `error:"bad_request"` | ✅（App 附件第一期，2026-12-14）|
| `cc.react` | `{v:1, id, emoji, on}`（**2026-12-16 加**，App 表情回应第一期，见 **§5e**）。`id` ＝ bot 那一行的段 id（影子里 side=bot），`emoji` 在白名单里（常用 7 个 ＋ 更多 12 个，`app_react.ALLOWED`；带不带 U+FE0F 都认；第二期 ✅ 从更多挪进常用、更多补 💪），`on` 缺省 true，false ＝ 撤回。**第二期（12-16 16:02）**：常用排 7 个点了会让 bot 开一轮（语义表 `core/reactions.py`，同一条 2 秒内连点合并、撤回不触发），回包不变 | `{ok:true, id, reactions:{emoji: ts}, rrev}`（整份状态；`rrev` ＝ 影子行的表情版本，2027-01-02 对拍时补记）；`error:"bad_request"`（参数不对、表情不在白名单、不是 App 调的）/ `"not_found"`（影子里没有这行）/ `"not_bot"`（不是 bot 的行）/ `"not_ready"`（没有影子） | ✅（App 表情回应第一期，2026-12-16）|
| `cc.attention` | `{}`（**2026-12-19 加**，App 闲置休眠的全局联动，`app/attention.py`）。App 有用户操作时发给当前房间 bot 的嘴：Mac 看本 App 的键鼠事件、iPhone / iPad 前台时，**App 端节流 60 秒一次**。服务端记「用户最后活跃时刻」（服务端钟毫秒），写进属性 `cc.attention`（§2）。只认 App 用户调 | `{ok:true, t}`（t ＝ 记下的毫秒时刻）/ `{ok:false, error:"not_app"}`。老服务端回 1400（方法不存在），App 忽略 | ✅（`CCAttention`，2026-12-19）|
| `cc.profile.set` | `{v:1, avatar?, display_name?, voice?, lecture_media?, if_unset?}`（**2026-12-20 加**，bot 名片，见 **§5f**，`app/profile.py`；**`voice` 12-31 加**；**`lecture_media` 2027-01-01 加**）。键不出现 ＝ 不改，`""` / `null` ＝ 清掉；`avatar` 是一个 emoji（≤16 码位），`display_name` ≤32 字；`voice` 必须是 `speech/voices.py` 那 18 个名字之一（区分大小写，女声 Achernar Aoede Despina Erinome Gacrux Kore Leda Sulafat Zephyr，男声 Achird Alnilam Charon Fenrir Orus Rasalgethi Sadachbia Schedar Zubenelgenubi），写主库 `bots/{bot}.tts.voice`（merge，不动 `tts.model`），bot **下一句话**就换声音、不用重启；清掉 ＝ 删 `tts.voice`，退回旧字段 `channels.discord.tts_voice` / 全局 `config/global.tts.voice`；`lecture_media` 为严格布尔（`true` ＝ 多媒体讲课模式，`false` ＝ 普通纯语音模式，缺省 `true`），写主库 `bots/{bot}.lecture_media`、抄入 `rooms/{room}`、立刻更新参与者属性 `cc.lecture_media` 并通知 `BotCore` 下一轮生效；`if_unset:true` ＝ 迁移用，服务端已有对应字段就不改（先到先得）。服务端 `cc.caps` 有 `voice` / `lecture_mode` 才发对应键 | `{ok:true, applied, profile:{rev, lecture_media, display_name?, avatar?, voice?}}`（`applied:false` ＝ if_unset 时服务端已有，App 改用回包里的值；`voice` ＝ **当前生效值**，`tts.voice` 没有就退回旧字段，**可能不在 18 个名单里**，例如 bunny 的 `Puck`）；`error:"bad_request"`（含 `voice` 不在名单 / `lecture_media` 非 bool / 不是字符串）/ `"not_app"` / `"not_ready"`（主库读不出，不敢判有没有，App 下次再推）。老 bot 回 1400 方法不存在；没有对应能力的老 bot 收到新键会忽略它（只改认识的键；只带不认识的键回 `bad_request`） | ✅（App 改头像 ＋ 升级后迁移本机 emoji，2026-12-20；App 暂不改显示名）；`voice` ⏳ App 在做（12-31）；`lecture_media` ⏳ App 待接（2027-01-01）|
| `cc.ui.action` | `{"message": <A2UI v1.0 renderer→agent 消息>, "gesture"?: "wobble"}`（**2026-12-29 加**，A2UI 卡片第一批，见 **§5g**）。`message` 就是官方 Swift 渲染器 `outboundListener` 给的那条 `{"version":"1.0","action":{name, surfaceId, sourceComponentId, timestamp, context}}` 原样 JSON；也可以是 `{"version":"1.0","error":{…}}`（渲染出错报上来，服务端只记日志）。`gesture` 只在头部手势触发时带，确认卡一律拒。入参上限 8 KB | `{ok, result, sid?, line?, reason?, detail?}`（`line` ＝ 这张卡在影子里的行 id `cck-…`）：`result` ∈ `sent_to_model`（收下，已交给 bot）/ `logged`（error 已记）/ `ignored`（重复点击，见下）/ `rejected`；**防重（12-29 第三轮）**：同一张卡、同一个 `name` ＋ `sourceComponentId`、同样的 `context`，在第一次被收下后 **5 秒内**再来 ⇒ `{ok: true, result: "ignored", reason: "duplicate"}`，不交给 bot、不改卡、不推 `cc.ui`（App 当成功处理即可，别提示失败）；讲课追问每次问题不同，不受影响；`reason` ∈ `duplicate` `bad_request` `bad_version` `unknown_surface` `already_answered` `bad_action` `bad_value` `gesture_not_allowed` `bad_ticket` `unknown_ticket` `wrong_surface` `expired` `already_used` `failed`；`detail` 是给人看的中文原因（`ok:false` 时 App 显示「没成功：detail」）。成功后服务端改影子里卡片那一行（新 seq / trev，oseq 不变）并把新快照经 `cc.ui` 推给**所有** App | ⏳ App 待接（Mac 先做）|

`cc.history`（断线补拉聊天记录，详见下面 **§5 聊天影子**）：`since_seq` > 0 给 seq 比它大的、升序；
不传 / ≤ 0 给**最近** `limit` 条（App 本地空 / 新装）。`limit` 默认 200、上限 500。
回包按 **14 KB** 截（LiveKit RPC 回包上限 15 KiB）：`more = true` 就拿 `last_seq` 当 `since_seq` 再调；
单独一行就超的，文字截短到放得下并带 `cut: true`。服务端没开影子时 `{ok:false, error:"没有聊天影子", lines:[], more:false, last_seq:0, head_seq:0}`（`error` 是中文人话）。

`cc.turn.steps`（步骤详情页按日志 id 拉一轮的全部步骤，服务端 `closecrab/core/turn_steps.py`，2026-12-14）：
`log` 是 `cc.bot.state.log` / `cc.bot.step.log` 给的那个 id。**先读内存**（最近 30 轮，`src: "mem"`），
没有再读 Firestore `bots/{bot}/logs/{log}`（`src: "db"`，读回来缓存 10 轮）。
回包按 **14 KB** 截：`more = true` 就拿 `next` 当 `since` 再调；`total` 是总行数。
`status`：`running` / `done` / `error` / `interrupted`（老日志只有前三种）。字段缺省就不发，App 那一格不画。
`subs[]` 跟 `steps[]` 一一对应（每行是哪个子 agent 的，短钥匙，空串＝主 agent），只在内存那份、而且这一轮
有子 agent 的行时才带；`spawns[]` 只在第一页带，每条 `{sub, desc, bg, kind, par, at}`，`at` 是派活那一行在
`steps[]` 里的下标（落在被省掉的那段为 null）。中间被省掉的行是一行 `⋯ 省略 N 行 ⋯`（头 50 ＋ 尾 150，
Firestore 那份同一个规则）。`title` 是这一轮的概括式短标题（同 `cc.bot.state.title`，Firestore 那份读 `logs/{id}.title`；
还没生成好 / 老日志就不带，App 用截断兜底）。不鉴权（同 `cc.history`）。

`cc.turn.step.detail`（步骤页点一行工具调用、原地展开完整命令和结果，服务端同上，2026-12-15）：
`n` 是 `cc.turn.steps` 回包 `steps[]` 的下标（App 的 `Row.idx`），可以是工具调用那一行，也可以是一行配不上工具的结果；
`r` 是 App 自己配到这个工具底下的那行结果的下标（可缺）—— 服务端**按 tool_use id 配上的优先**，配不上才用 `r`。
完整版**只在内存**（Firestore 日志不变）：每个调用存完整参数（Bash 完整命令，超过 16000 字头尾切；Read/Edit/Write 路径和
关键参数，Edit 的 old/new、Write 的内容各 ≤ 3 KB 头尾切；Agent 的描述和 prompt 前 2000 字；别的工具「键: 值」），
每个结果存**头 40 ＋ 尾 20 行、≤ 8 KB**，中间一行 `… 省略 N 行 …`（单行巨长再按字节切 `… 省略 N 字 …`），ANSI 已剥。
**记的时候就脱敏**（token / key= / password / Bearer / Basic / 私钥块 / URL 里的密码 / `--token` 这类参数 /
sk- ghp_ AKIA AIza ya29. xox- JWT 等格式，换成 `[已脱敏]`），内存里不存原文。
内存上限：单轮 2 MiB（超了丢这一轮最早的详情）、全进程 16 MiB（超了从最旧的一轮起整轮丢，正在记的那一轮不动），
行被挤出内存时详情一起丢。
**分页**：`cmd` ＋ `out` 当一串按 Unicode 码点从 `off` 起切，每页 JSON ≤ 14 KB：`cmd_part` / `out_part` 是这一页落在两截里的部分，
App 分别接起来；`more = true` 就拿 `next` 当 `off` 再调；各页的 `cmd_len` / `out_len` 变了（结果刚到、被淘汰）就从 0 重拉。
`full: false` ＝ 至少一半只剩截断版（bot 重启过、这一轮从 Firestore 读回来，或被淘汰了），这时 `cmd` / `out` 是那行摘要去掉
图标的文字，`note` 是给人看的一句「完整内容已不可用…」，App 照抄。`pending: true` ＝ 工具还没回结果。不鉴权（同 `cc.turn.steps`）。
**为什么另开一个 RPC、不在 `cc.turn.steps` 里加开关**：详情是按行按需取的，一轮几百行 × 每行最多 ~24 KB，
跟着整轮一起拉会把翻页数放大几十倍，而用户一次只点开一两行；`cc.turn.steps` 的分页按行，详情的分页按字，两套切法混不到一起。

`cc.audio`（历史行的音频按需取回，详见下面 **§5b**）：RPC **只回执**，音频本身随后用字节流（topic `cc.audio`）发给调用方 ——
RPC 回包 15 KiB 装不下音频。`kind=voice` 的 `ref` 是 clip id（影子行的 `voice_ref`），`kind=reply` 的 `ref` 是 fid（`ccr-<fid>`）。

`cc.post` / `cc.file.get`（App 收发图片和文件，详见下面 **§5c**）：`cc.post` 是「这几个附件 ＋ 这段字是一条消息」的提交点 ——
附件先各自走字节流 `cc.file.up` 传上来，再调它；服务端**最多等 30 秒**附件到齐（App 侧 RPC 超时设 40 秒），合成**一条**交给 BotCore。已经明确失败的附件（ack 回过 `too_big` / `failed`）不等满、直接回 `missing`。**同一个 cid 重试是幂等的**：成功过的原样回 ok、不交第二遍；`missing` 不记账，App 补传后用同一个 cid 再发。`cc.file.get` 照 `cc.audio`：RPC **只回执**，内容随后用字节流 `cc.file` 只发给调用方，**可能比回执先到**。

⚠️ **2026-12-15 起服务端维护播放状态**（`cc.playback.state`，设计见 `docs/voice-playback-state.md`）：上面这些 `cc.playback.*`
改的都是那份状态，状态一变就广播，房间里每台设备跟着对齐 —— Mac 上点重播，戴着耳机的手机一起响。新 App 跟状态走时只发 RPC、本地
不先动；老服务端（拉 `cc.playback.state` 回 1400）照下面 12-14 的规则。

**这六个改状态的方法（pause / resume / stop / skip / replay / seek）服务端只有一个执行入口 `BotVoiceClient.rpc`**（2026-12-15，
Chris 11:50「飞书那几个按钮做得跟 App 一样，用同样的 API 调同样的接口」）。飞书卡片按钮、语音 / 文字口令不会读状态，
由 `BotVoiceClient.intent` 按 App 同一套规则（`playstate.command_for` ＝ App 的 `CCPlaySync.command`）换算成**同一条** RPC
再进 `rpc`。改 App 那张换算表时，`playstate.command_for` 和 `tests/test_voice_playback_entrypoints.py` 的对照表一起改。

`cc.reply.got` / `cc.reply.done`（回复语音本地按序播放，2026-12-14，设计见 `docs/voice-reply-pipeline.md`）：
App 把提前推来的完整音频（`cc.reply-audio` 带 `pre="1"`）写完盘回 `got`；服务端轮到这段时，房间里**每台** App 都回过 got
才发 `cc.reply.turn mode=local`（否则 live 照旧推流）。App 本地播完 / 放弃这段回 `done`，服务端才轮下一段
（等不到的上限 ＝ 音频时长 ＋ 15 秒）。只认 App identity。**老 App 不回 got ⇒ 永远 live，跟原来一样。**

⚠️ **这六个现在有三个消费者，不是一个**（2026-09-22 23:39 加第二个，2026-11-30 加第三个）：

| 消费者 | 长什么样 | 谁触发 |
|---|---|---|
| `CCPlaybackBar` | app 里那条浮出来的控制栏 | 手指点 |
| **`CCNowPlaying`** | **系统的锁屏卡片 / 控制中心 / 车机** | **捏 AirPods、按方向盘** |
| **语音助手（传话员，jarvis 房间）** | `lk-gemini-agent` 的 `Relay` | **嘴上说「暂停」「后退」**（2026-11-30 加） |

第三个消费者打的是 `pause` / `resume` / `replay` / `seek(±0.1)`，「停」「继续」这类
歧义词先打 `progress` 看 `active` 再决定。RPC 打不通时它改发标准口令文字给 bot，
由 `closecrab/bot/playback_commands.py` 在进模型之前截住 —— 两条路效果一样。

后者是 Chris 要的：「用 AirPods 耳机上面的那个按钮来控制开始和暂停」。
它不是新接口，是**同一批 RPC 的第二个调用方** —— 所以改这六个方法的语义时，
要想到有一路调用来自**屏幕关着的时候**。

具体一条：`toggle` 那种「要先读状态才知道该做什么」的动作，
**不能信客户端缓存的进度** —— 锁屏时进度轮询是停的（省电闸门），
缓存一定是旧的。客户端已经改成按键当下先 `progress` 再决定。

⚠️ 三条容易写错的约定：

- **`active` 和 `paused` 是两位独立的信息**，不要用一位推另一位：
  `active=T,paused=F` 正在出声 ／ `active=T,paused=T` 停住了随时能继续 ／
  `active=F` 空了。只发 `active` 的话客户端分不出前两种 ——
  2026-09-22 的「暂停后图标不变」就是这么来的。
  **播完之后 `active` 翻假但 `fid` 保留**，客户端要靠它显示「重播」。

- **`ok: false` 不是错误**，是「这个动作现在做不了」（例：播完了还按暂停）。
  客户端要如实反映，但别当故障。
- **`total` 可以是 `null`** —— 音频还在生成、总长未知。
  **不许编一个分母**；客户端此时不画进度条，只报已播时长。

⚠️ 这一层**不做鉴权**：能进房间就说明已经拿到房间 token，
而 token 是 bot 自己签给指定用户的。在这儿再判一次 identity
只会多一处会跟签发逻辑跑偏的地方。

## 2. 参与者属性（**状态**，谁改了所有人都看得见）

| 键 | 谁写 | 谁读 | 含义 |
|---|---|---|---|
| `cc.bot.state` | `<房间名>-speaker` | 客户端 | bot 在忙什么（任务/步骤/耗时）；`wait` ＝在等你回话的那句、`opts` ＝ bot 推荐的 0~4 个答案（点了原样发回）、`optl` ＝ 与之一一对应的按钮短标签（均 2026-10-06 加，客户端缺省当空）；`log` ＝这一轮的日志 id、`tasks[]` 加 `tu` / `bg` / `n` / `last` / `par`（2026-12-14，步骤详情页，字段表见 `bot-state-protocol.md`）、`tasks[].log` ＝该子 agent 的步骤记在哪一轮（2026-12-30，App 本机没有那一轮时用它拉 `cc.turn.steps`）；`title` ＝这一轮的概括式短标题（Haiku 后台生成，晚到 1 秒左右、可能没有；空串 / 缺键 App 用截断兜底，2026-12-14 晚加） |
| `cc.status` | `<房间名>-speaker` | 客户端（聊天页底部那行小灰字） | 跟飞书进度卡片底部那行同一份信息，JSON `{"busy": bool, "started_at": epoch秒\|null, "ctx_pct": int, "turns": int, "worker": "CC", "model": "Opus 5.5"}`。**谁写什么时候写**：LiveKit 通道挂上时一份空闲的（没连上先记下，连上补发）；BotCore 每一轮开始写 `busy=true` ＋ `started_at`，过程中 ctx / 轮次变了再写（3 秒限频），结束（含异常 / 打断）写 `busy=false`、`started_at=null`。**耗时不发**，客户端拿 `started_at` 本地每秒算。`worker` / `model` 是服务端缩好的简称（`shorten_worker_name` / `shorten_model_name`）。老服务端没有这个键，客户端整行不显示（2026-12-13 加） |
| `cc.caps` | `<房间名>-speaker`（`AppChannel._register`，每次连上房间写一次） | 客户端（App 引用第一期） | **LiveKit 参与者属性（Participant Attributes）**，宣告服务端支持的能力（JSON 数组，仅宣告能力不存运行时开关值），现在是 `["quote","react","pipeline2","stop","cancel","voiceack","resubmit","voiceatts","a2ui","voice","lecture_mode","live_stage"]`（`live_stage` 2027-01-01 加：`show` 卡在聊天影子 `row.ui["stage"]` 与文本流 topic `cc.ui` 的消息 `attributes` 上带 `cc.log`/`cc.fid`/`cc.stage_idx`/`cc.stage_total`，并支持 `cc.playback.skip(scope:"section")` 与 `cc.playback.replay(queue:[…])`，见 **§5g**）（`lecture_mode` 2027-01-01 加：多媒体讲课模式开关，`cc.profile.set` 收 `lecture_media`、`/api/rooms` 带 `lecture_media`、LiveKit 参与者属性 `cc.lecture_media`，见 **§5f**）（`voice` 12-31 加：`cc.profile.set` 收 `voice` 键、`/api/rooms` 每项带 `voice`，App 看到它才出「换声音」入口，见 **§5f**）（`a2ui` 12-29 加：有 `cc.ui` 卡片流和 `cc.ui.action`，卡片是影子里的 `cck-` 行、`cc.history` 带回，见 **§5g**）（`voiceatts` 12-21 加：`cc.voice` 认 attributes `cc.atts` / `cc.text`，新 App 看到它才把输入框里的附件和字随按住说话那段一起带上，见下面 `cc.voice` 那行；没有它就跟原来一样，语音单独发、托盘留在输入框里；`resubmit` 12-17 15 点加：有 `cc.line.resubmit`，App 才给已取消的那条出「重发」（同一个编号原样再交给 bot）；`voiceack` 12-17 下午加：语音流在收 / 在转写、影子里还没那一行时 `cc.line.get ccv-<clip>` 回 `pending`，App 凭它把「服务端在处理」和「根本没收到」分开，过 15 秒还是 `gone` 才标「没有送达」；`cancel` 12-17 加：有 `cc.line.cancel`，App 才给排队中的气泡出「取消发送」；`stop` 12-17 加：有 `cc.turn.stop`，App 长按「处理中」卡片才出「停止这一轮」；`react` 2026-12-16 加：有它 App 才出「表情回应」入口；`pipeline2` 同日晚加：行带 `oseq`/`trev`/`rrev`、`cc.history` latest、`cc.line.get`、`cc.post` 回执带序号、`lk.transcription` 带 `cc.*` 属性，新 App 见不到它就只读）。**新 App 发引用前先看它**：有 `quote` 才走 `cc.post.quote` / `cc.voice` 的 `cc.quote`；没有（老服务端会悄悄忽略不认识的字段，bot 就答非所问）就把引用折进正文，用 `[引用消息 · …]\n> …\n\n正文` 的格式。以后加能力往数组里加（2026-12-15 加） |
| `cc.lecture_media` | `<房间名>-speaker`（`bot_profile.register` 连上房间写一次，`cc.profile.set` 或 `/lecture` 切换时立刻补写） | 客户端（⏳ 待接，2027-01-01 加） | **LiveKit 参与者属性（Participant Attributes）**，跟随 bot 状态的多媒体讲课模式开关实时值：`"1"` ＝ 多媒体讲课模式（默认），`"0"` ＝ 普通纯语音模式。让在线多端（iPhone / Mac）开关状态秒级同步；离线端回来由 `/api/rooms` 的 `lecture_media` 兜底。注意勿与文本流 topic `cc.ui` 的消息 `attributes` 混淆。老 App 忽略 |
| `cc.boot` | `<房间名>-speaker`（`AppChannel._publish_caps`，跟 `cc.caps` 同一次写） | 客户端（⏳ 待接，12-30 加） | **启动批次号**：bot 进程启动时的毫秒时刻（字符串），进程活着就不变。App 记住上一次看到的值，**变了 ＝ 服务端重启过** → 自己做一次重连会做的事：`cc.history` 补拉 ＋ 重新确认各接收处理器。起因：12-30 服务端重启后新进程以同一 identity 秒进房，App 看不到 bot 离开，「bot 进房间」补拉不触发，Mac 不重连就看不到新消息。缺这个键（老服务端）⇒ 照旧只靠「bot 进房间」 |
| `cc.attention` | `<房间名>-speaker`（`app_attention`，2026-12-19 加） | 客户端（手机闲置休眠 `CCIdleSleep`，经 `CCBotStatus` → `CCAttention`） | **用户最后活跃时刻**：`{"t": <毫秒，服务端钟>}`。收到 RPC `cc.attention`，以及 `lk.chat` / `cc.voice` / `cc.post` / `cc.react` / `cc.turn.stop` / `cc.playback.*`（这些本身就是用户动作）时更新；**写入限频 20 秒**（窗口内的只抬高值，到点补写最后那份）；每次连上房间补写。手机把闲置计时起点取成 max(本机最后互动, t)（t 晚于本机现在按现在算）。**跨房间不做服务端共享**：手机同时连着全部勾选的房间、计时是全局一份，任何一个房间的 t 都复位它；Mac 上操作的房间手机没连时收不到。**手机已经休眠（房间断开）时收不到，叫不醒它**（没有推送），只能等用户把手机 App 拿回前台。老 App 不读，忽略 |
| `lk.agent.state` | 语音助手 agent | 客户端 | `listening` / `thinking` / `speaking` |

## 3. 数据消息（**单向广播**，不要回执）

| topic | 谁发 | 谁收 | 含义 |
|---|---|---|---|
| `cc.bot.step` | `<房间名>-speaker` | 客户端 | 一条一条的过程轨迹。`{v, sub, lines}`，2026-12-14 加 `log`（这一轮的日志 id）、`n`（本包第一行在这一轮的序号，App 靠它发现丢行）、`spawn`（这一包派出的子 agent）；`sub` 改成 Agent 调用 id 的**后** 12 位。**子 agent 的包 `log` 是派它的那一轮**，不一定是正在跑的这一轮：后台子 agent 在那一轮结束后、或下一轮里接着发的步骤，`log` 仍指派它的那一轮、`n` 接着那一轮往下数（2026-12-14 晚起；以前这些步骤一律丢掉）。字段表见 `bot-state-protocol.md` |
| `cc.reply.meta` | `<房间名>-speaker`（`app.reply_text.publish_reply_text`，紧挨在那条 `lk.transcription` **之前**发，reliable，发给所有人） | 客户端（`CCBotStatus` → `CCReplyMeta`） | 一条 bot 回复（`ccr-<fid>`）的附加信息：`{"v":1, "fid", "queued", "log"?}`。`log` ＝ 这条回复属于哪一轮（日志 id，同 `cc.bot.state.log`）；**`""` ＝ 明说不属于任何一轮**（后台子 agent 跑完的回报、提示），**缺键 ＝ 服务端不知道**（老调用方）。`queued: true` ＝ 声音还在播放器里排队。App 拿 `log` 把回复挂到那一轮的「步骤」图标上（不再按到达先后猜），拿 `queued` 先画「待播」。另发一包是因为 App 的 SDK 读不到 `lk.transcription` 的 attributes（2026-12-14 加，见下面 ⚠️ 文字不等语音） |
| `cc.reply.turn` | `<房间名>-speaker`（`app/playsync.py` 的 `publish_reply_turn`，`playback/speak_queue.py` 的 `_play_job` 轮到一段正式回复时发，reliable） | 客户端（`CCReplyQueue` → `CCReplyQueueRules`） | `{"v":1, "fid", "seq", "mode"}`。`mode`：`local` ＝ 每台 App 都有完整音频了，服务端这一路**不推流**，App 播本地文件、播完回 RPC `cc.reply.done`；`live` ＝ 照旧听直播流（这段还在合成 / 有老 App）；`none` ＝ 合成失败没有语音，跳过（App 撤掉「待播」）；`skip` ＝ 这段不播了（用户跳过、或手动暂停着发了新消息，12-14 22:49 加）：App 撤掉「待播」、本地放着 / 停着的就是它就停掉，整段音频还在可重播。另可带 `"paused": true` ＝ 用户暂停着，这段装好先停在 0 秒。老 App 不认 `skip` / `paused`，忽略。`seq` 从服务端启动时的毫秒时间起跳、只增不减，App 按它排先后（2026-12-14 加） |
| `cc.playback.state` | `<房间名>-speaker`（`app/playsync.py` 的 `publish_play_state`，`playstate.STATE` 每变一次发一次；有 App 进房间、bot 连上房间时各补发一次；reliable，发给所有人） | 客户端（`CCPlaySyncDriver` → `CCPlaySync`） | **服务端播放状态，所有设备跟它走**（2026-12-15，Chris 11:10，设计见 `docs/voice-playback-state.md`）：`{"v":1, "ver", "now", "fid", "seq", "st":"playing"\|"paused"\|"idle", "pos", "at", "dur"\|null, "mode":"local"\|"live"\|"", "hold", "q":[fid…≤20], "queued", "pause_by":""\|"ptt"\|"manual", "shelved":{fid: 停的秒数}, "op"}`（`pause_by`/`shelved` 2026-12-22 加，`op` 2026-12-27 加，老 App 忽略）。**`op` ＝ 这次变化是谁触发的**：`start` `pause` `resume` `seek` `end` `hold` `pause_by` `shelve` `unshelve` `queue` 是显式操作；`reanchor`（直播段播放器真实位置跟钟差 ≥0.5s 重新对表）和 `dur`（直播段合成完定总长）是服务端自己对表。App 放本地缓存文件时只跟显式操作，`reanchor`/`dur` 不拉本地播放头。位置 ＝ `pos` ＋（服务端现在 − `at`）（在放时），`now` / `at` 是服务端毫秒时间；`ver` 只增不减（起点是启动时的毫秒时间），只收更大的。`mode=local` ＝ 每台 App 播本地文件（服务端这一路不推流），`live` ＝ 听服务端直播流。老 App 不认，忽略 |
| `cc.line.state` | `<房间名>-speaker`（`app/reply_text.py` 的 `publish_line_state`，状态变了时，reliable，发给所有 App） | 客户端（新聊天页 `CCChatFeed`） | `{"v":1, "id", "state", "trev"}`：App 一行的状态——`queued`（收下 1 秒还没开跑）/ `submitted`（交给 bot）/ `cancelled`（排队时被取消）/ **`received`（`cc.line.resubmit` 把已取消的改回，2027-01-02 对拍时补记：以前这里漏了，App 的枚举要收它）**。按 `trev` 判新旧；老 App 没有这个 topic 的处理器，直接丢（12-17 加） |
| `cc.reply.stop` | `<房间名>-speaker`（`app/playsync.py` 的 `publish_reply_stop`，打断 / 「停」时，`speak_queue._cancel_reply_jobs`） | 客户端（`CCReplyQueue`） | `{"v":1, "seq"}`：服务端取消了所有没合成完的段、清了队列；App 停掉本地队列正在放的那段、丢掉排着的（2026-12-14 加） |
| `cc.voice.transcript` | `<房间名>-speaker`（只发给那段 `cc.voice` 的发送方，reliable） | 客户端（`CCVoiceNote`） | 按住说话那段的转写结果：`{"id": <App 发 cc.voice 时的字节流 id>, "status": "ok"\|"no_voice"\|"failed", "text": "..."}`。App 按 id 把文字挂到聊天框里对应的语音气泡下面；`no_voice` 显示「没听到声音」（2026-12-07 加） |
| `cc.file.ack` | `<房间名>-speaker`（`AppChannel._deliver_file_up`，读完一个 `cc.file.up` 后，只发给发送方，reliable） | 客户端（App 附件上传队列） | `{"v":1, "id":<att id>, "status":"ok"\|"too_big"\|"bad_sender"\|"failed", "size"?}`（`size` 只在 ok 时带）。同一个 id 已经收过 ⇒ 直接 ok（重传幂等）。App 等不到回执照样发 `cc.post`，由服务端判（2026-12-14 加） |
| `cc.line.atts` | `<房间名>-speaker`（`app_files.publish_atts_line`，紧挨在对应那条 `lk.transcription` **之前**发，reliable；发给在线 App —— `cca-` 那行不回给发送方） | 客户端 | 一行聊天带的附件：`{"v":1, "id":<段 id>, "atts":[{id, kind, name, mime, size, w?, h?, cap?}]}`。**没有服务器路径**；`kind` ＝ `image` / `file`；`w` / `h` 只有图片有；`cap` 是 bot `<send-file caption=…>` 的说明。之后每张图的缩略图走字节流 `cc.file`（`variant=thumb`）。9 个附件约 2 KB，单包放得下（2026-12-14 加） |
| `cc.line.quote` | `<房间名>-speaker`（`channels/app/publish._publish_line_quote`，紧挨在对应那条 `lk.transcription`（和 `cc.line.atts`）**之前**发，reliable；发给除发送方以外的在线 App） | 客户端（App 引用第一期） | 一行聊天带的引用：`{"v":1, "id":<段 id，cca-<cid> / ccv-<clip>>, "quote":{id, from, name, kind, part?, text?, att?}}`，字段同影子 `quote`（§5d，text ≤ 200 字预览、无服务器路径）。老 App 没这个 topic 的处理器，直接丢，只是看不到引用块（2026-12-15 加） |
| `cc.line.react` | `<房间名>-speaker`（`channels/app/rpcs.py` `_rpc_react`，`cc.react` 成功后发，reliable；**发给所有在线 App，包括点的那台**） | 客户端（App 表情回应第一期） | 一行 bot 回复上的表情：`{"v":1, "id":<段 id>, "reactions":{emoji: ts}, "rrev"?}`（`rrev` ＝ 影子行表情版本，有就带，新 App 按它判新旧 —— 2027-01-02 对拍时补记），**整份状态**（不是增量），收两遍无妨；`{}` ＝ 全撤了。老 App 没这个 topic 的处理器，直接丢（2026-12-16 加）。**第二期同日**：bot 回点用户的消息也走它，多两个键 `"by":"bot"`、`"hint":<那行正文前 40 字>`，`id` 是用户那行（`cca-` / `ccv-` / `ccu-`），发送方 `BotCore.dispatch_react` → `AppChannel.react_to_user`；本机打字那行是 SDK 的 UUID、对不上 `cca-<流 id>`，App 按 `hint` 找自己那一侧最近一行。老 App 把它当 bot 行处理，本地找不到这个 id 就丢 |

## 3b. 文本流（LiveKit data stream，带 topic）

| topic | 谁发 | 谁收 | 含义 |
|---|---|---|---|
| `lk.chat` | 客户端（聊天框、锁屏实时活动快捷回复，都是 `session.send(text:)`） | **`<房间名>-speaker`（bot 本体）**；语音助手**不接** | app 发给 bot 的文字 |
| `lk.chat` attributes `cc.gesture` / `cc.optl` | 客户端（AirPods 头部手势回答，2026-12-22 22:47） | `<房间名>-speaker` | 可缺。bot 在等回话（`cc.bot.state` 有 `wait` 和 ≥2 个 `opts`）时 App 武装 10 秒：点头发 `opts[0]`、摇头发 `opts[1]`，`cc.gesture`=`nod`/`shake`/`wobble`（12-23 加摆头：三选项时点头＝左、摆头＝中、摇头＝右；两选项时摇头＝右），`cc.optl`=对应按钮短标签；服务端照常交给 bot，并按中间提示那一档念「好，<短标签>」（`livekit._say_gesture_confirm`）。不带 ⇒ 跟原来一样 |
| `cc.ui` | `<房间名>-speaker`（`voice/app_ui.publish_card`：新卡排在这一轮回复之后记进影子再推；**讲课投屏分段：语音模式下 `show` 卡在前一段播完时才记影子并推**（§5g，开关 `ui_card_sync`）；卡片状态变了立刻改那一行再推），发给所有 App | 客户端（A2UI 卡片，**⏳ 待接**） | **2026-12-29 加**，见 **§5g**。**一张卡 ＝ 聊天影子里的一行**（段 id `cck-…`，side=bot）。正文 ＝ JSON 数组，这张卡当前的完整快照 `[deleteSurface, createSurface]`（A2UI v1.0，`createSurface` 带 `components` 和 `dataModel`），跟影子行 `ui.msgs` 一模一样，直接交给渲染器。attributes（全是字符串）：`lk.segment_id`（行 id，`cck-…`）＋ 跟 `lk.transcription` 同一套的 `cc.oseq` / `cc.trev` / `cc.ts`（实际是整套 `line_attrs`：另有 `cc.rrev` / `cc.source` / `cc.spoken`，以及卡片行有 log 时的 `cc.log` —— 2027-01-02 对拍时补记）（**排序用 `cc.oseq`，跟普通消息同一个键**；同一行 `cc.trev` 比手上小的丢掉）＋ `cc.sid` surfaceId、`cc.kind` `ask_form`/`confirm`/`ui_card`、`cc.state`（ask_form: `open`/`answered`/`skipped`；confirm: `pending`/`confirmed`/`cancelled`/`expired`；ui_card: `open`/`advanced`（lesson 点了下一节）/`submitted`（checklist 提交了）/`picked`（table 点了按钮））、`cc.template`（只有 ui_card 有：`bg_board`/`lesson`/`checklist`/`table`/`show`，12-29 第二、三批及讲课投屏，§5g）、`cc.place` `inline`（聊天流里）/`sheet`（弹出层，确认卡）。**没有另外的 `lk.transcription` 行**，断线补拉走 `cc.history`（行里带 `ui`），不另设补拉接口 |
| `lk.transcription` | `<房间名>-speaker`（`app.reply_text.publish_reply_text`，一条完整回复**被播放器收下时**调（2026-12-14 前是开播时）；`channels/app/` 的 `_publish_line`，别的通道同步过来的行），发给房间里所有人 | 客户端（`session.messages` → 聊天框；画在哪边看段 id 前缀，见下表） | bot 的回复文字（剥掉情感标签）。**`ccr-` 行是完整回复，不是念的那份**（2026-12-21 起，Chris 12-21 22:34「那一行也没显示出来」）：跟飞书卡片同一份文字（剥 `<voice-file>`、`<voice-summary>` 换成 `> 🔊 …` 引用块），代码块 / 表格 / 链接 / 「⚠️ 没发」警告行都在（2026-12-30 起 App 显示去掉「📎 已发到 App：…」成功提示行，直接看附件气泡或卡片）；TTS 只念过滤后的那份（`keep_tagged_paragraphs_for_tts` / `markdown_to_speech`）。所以**文字和声音不再逐字对应**，App 别拿文字去对齐音频进度（目前也没这么做）。代码块里的方括号、缩进、空行原样不动，链接 `[文字](url)` / `[ ]` `[x]` 复选框 / 行内代码不当标签剥（`app.reply_text._reply_line`）。影子行 `text` 同一份。attributes `lk.segment_id = "ccr-<fid>"`、`lk.transcription_final = "true"`，知道属于哪一轮时另带 `cc.log`（App 目前读不到，同一信息走 `cc.reply.meta`）；另带影子那一套 `cc.*`，其中 `cc.source`、`cc.spoken`（2027-01-01）：`ccr-` 行播放器收下的是 `"1"`，BotCore 自己跑那一轮没念、只发文字的是 `"0"`。**`<display>…</display>` 块（2027-01-01，Chris 13:03「念」和「显示」分开）**：bot 回复里的技术细节放进这个块，块内内容留在这一行文字里（标签本身剥掉，不显示），但不进 TTS —— 所以这一行照样是 `cc.spoken="1"`（块外念了）；整段回复都是块时不念，按没进播放器那条路发 `ccr-`，`cc.spoken="0"`。**`ccr-` 后面的 fid 是 App 气泡认段的钥匙**：对上服务端播放器里的段（`cc.playback.*` 带 fid）和 `cc.reply-audio` 的文件名。工具提示音不发（2026-12-07 加）。另：不带 clip id 的老版 App 发的 `cc.voice`，转写也经这里回显一行 |

`lk.transcription` 的段 id（`lk.segment_id`）前缀 ＝ App 的画法（`ChatView.swift`），**也是影子里的 `id`**：

| 前缀 | 谁发 | App 画法 | 影子 side |
|---|---|---|---|
| `ccr-<fid>` | 播放器收下（`publish_reply_text`）；BotCore 自己跑 App 打字那轮的回复 | 左边气泡，挂播放控制（fid 认段） | bot |
| `ccm-` | 别的通道那轮没念出来的回复（`show_bot_reply`：飞书私聊、**inbox 回合**）。**别的 bot 经收件箱派来的那一轮，最终回复一律只显示不念**（2027-01-01，`speech.is_inbox_turn`：消息头 `[from: Inbox…]`，或 metadata source=inbox；语音助手转交的照常念。inbox 里没有真人：发件人叫 chris 也照 bot 算），所以总是走这一行，影子 source=inbox、`spoken=false` | 左边气泡 | bot |
| `ccu-` | 主人在别的通道说的（`show_user_message`：飞书私聊「💬 飞书：」、语音助手转交「🎙️」。inbox 来的一律 `ccn-`，发件人叫 chris 也不算主人） | 右边气泡 | user |
| `ccn-` | 提示行（`show_notice`，2026-12-10）：**bot 重启状态**「🔄 准备重启…」「✅ 重启完成（断开 N 秒，版本 …）」（2026-12-22，有意重启才有，飞书同一行；另各念一句「我要重启了，稍等。」「重启好了。」，正式回复在念 / 暂停着不念）、**别的 bot 经 inbox 发来的指令「📨 tommy：…」**、回执「📬 … 回报」、多阶段任务的开始 / 进度 / 完成、inbox 急停、**`scripts/feishu-notify.py` 的通知**（12-10 起 bot 在跑时交给 bot 零 turn 显示，见 `infra/feishu_notify.py`） | 居中小灰字（跟「用时 · 步数」一个样子） | notice |
| `ccv-<clip id>` | 主人在**另一台设备**上按住说话的转写（`🎤 …`，发给除发送方以外的 App，12-10）；老版 App（不带 clip id）的语音转写回显 | 右边 | — |
| `cca-<字节流 id>` | 主人在**另一台设备**上打的字，发给除发送方以外的 App（12-10，手机和 Mac 同步） | 右边 | — |
| `cca-<cid>` | 主人在一台设备上发的**带附件的消息**（`cc.post`），发给除发送方以外的 App（先 `cc.line.atts`，后缩略图）；App 本机发送时就用这个 id 记了一行 | 右边，附件气泡 | user |
| `ccf-` | **bot 发的图 / 文件**（回复里的 `<send-file>`，`AppChannel.send_files`），发给所有 App；文字是「[图片] 名」「[文件] 名」每个一行，有说明另起一行 | 左边，附件气泡 | bot |
| `cck-` | **A2UI 卡片**（bot 回复里的 `<ask-form>` / `<confirm-action>` / `<ui-card>`，2026-12-29，§5g）：不走 `lk.transcription`，走文本流 `cc.ui`（attributes 带同一个段 id）；影子行带 `ui` | 按 `ui.msgs` 画原生卡片（`place=sheet` 弹出） | bot |

App 自己发的东西进影子，并经 `lk.transcription` 同步给**除发送方以外**的其他 App（`_publish_to_other_devices`），发送方自己不收：打字 `cca-<字节流 id>`（side user，source app），
按住说话的转写 `ccv-<clip id>`（side user，source voice，`voice_ref` ＝ clip id）。

**inbox 回合对所有通道对等显示（2026-12-10）。** bot 之间的 Firestore inbox 现在仍由主通道收
（主通道 host `_on_inbox_message_impl`、Discord `_on_inbox_message`），但每一处「往主通道显示」的地方都同时调
`BotCore.broadcast_external(kind, text, source, …)`，由 BotCore 扇给会话挂着的其他通道
（`Channel.show_external`；LiveKit 覆盖它、把 origin 带进影子）：收到的指令 → `incoming`，
最终回复 → `reply`（播放器收下的由 `ccr-` 推，不重复；**2027-01-01 起别的 bot 派来的那一轮不再进播放器**，回复总是这样发一行 `ccm-`），进度 / 回执 → `notice`。
长期结构是 inbox 由 BotCore 持有、通道只管显示；到时调用点挪进 BotCore，扇出那一处不用变。

⚠️ **2026-10-05 起：文字给 bot，语音给语音助手。** 之前 `lk.chat` 是语音助手接的
（livekit-agents 的 RoomIO 默认 `text_input` 开着）；现在语音助手那边
`RoomOptions(text_input=False)` 关掉了，由 bot 进程里的 **LiveKit 通道**
（`closecrab/channels/app/`，挂在 `closecrab/livekit/room.py` 那条房间连接上）接收，交给 BotCore，
落到**主人的会话**（头部 `[from: CloseCrab App]`）。BotCore 先同步给其他通道显示
（飞书私聊里一行 `📱 CloseCrab：…`），主通道 host 在时由它照私聊流程跑这一轮（`host_turn`；
回复卡片、语音双推，跟 12-09 之前逐字一样）。
2026-12-09 起不再借飞书：主通道不是 host（或主人还没跟 bot 私聊过）时 BotCore 自己跑，回复经 `lk.transcription` 回到 App。

> **主通道改名（2027-01-01）**：所有 bot 共用的那套主处理流程原名 feishu（`channels/feishu.py` / `FeishuChannel`），
> 现名 **host**（`channels/host/` / `HostChannel`，中文「主通道」）。`active_channel: feishu` 和旧配置段
> `channels.feishu` 仍兼容（`channels.host` 优先，见 `infra/host_config.py`）；真正连飞书那部分仍由 `feishu_link` 开关管。
> 本文里「飞书私聊 / 飞书卡片 / 飞书回显」说的是飞书这个平台本身，不是主通道。

- 只收 token 服务给人签的 identity `voice_assistant_user_<小写 UUID>`
  （`livekit-frontend` 的 `app/api/token/route.ts`）。**那边改规则这边 `_APP_IDENTITY_RE`
  必须跟着改**，否则 app 的字全被丢（bot.log 里有 warning）。
- 去空白后 1–2000 字，超了整条丢（不截断）；按 stream id 10 分钟去重。
- bot 主通道还没就绪 ⇒ 记 warning 丢弃。**客户端拿不到失败回执**（文本流是单向的）——
  需要回执的话得改成 RPC。
- 两边都开着（语音助手没重启、还在接 `lk.chat`）时，**同一句话会被两边各处理一次**。
  部署顺序：先重启语音助手关掉它那边，再重启 bot。

⚠️ **2026-12-14 起：文字不等语音。** 回复文字在播放器**收下**那一段的那一刻就发
（`playback/speak_queue.py` 的 `stream_speak_text` → `_publish_reply_text_now`），声音照旧单 consumer 串行排队念。
原来是 `_do_speak` 轮到它开播时才发 —— 12-14 15:30:31（HKT）那段第 2 批 Gemini TTS 连回 0 字节、Qwen3 兜底
120 秒连不上，一段卡了 258 秒，后面五轮回复的文字在队里压了 4 分多钟，App 里一条都没有
（Chris：「声音归声音，文字归文字，不能因为还没轮到它发声，就连文字也不推」）。

- App 侧：气泡先到，播放控制位先画「⏳ 待播」（`CCReplyMeta.isPending`：服务端说排着、本地没完整音频、
  此刻在放的不是它、比它后排的也还没轮到、排了不到 10 分钟）；轮到它（`cc.playback.progress.fid` 对上）
  或整段音频到了（`cc.reply-audio`）换回四颗按钮。
- 回复属于哪一轮：服务端 `BotCore._handle_message_locked` 把日志 id 记进 `msg.metadata["turn_log"]`，
  `speak_text` → `say_route(turn_log=)` → `stream_speak_text(turn_log=)` → `publish_reply_text(log=)`；
  BotCore 自己跑 App 那轮的回复经 `AppChannel._make_msg` 的闭包带上。
  App 有明说的就按它挂（`CCTurnSteps.assign(explicit:)`），没有的（老服务端、老行）才按先后猜。

## 3c. 字节流（LiveKit byte stream，带 topic）

| topic | 谁发 | 谁收 | 含义 | 客户端 |
|---|---|---|---|---|
| `cc.voice` | 客户端「按住说话」条（`CCTalkBar` → `CCVoiceNote`），以及 Apple Watch 大按钮（手表自己录 → WatchConnectivity 先走 `sendMessage` 带数据的快通道、短重试，不行才退 `transferFile` → 手机 `CCWatchLink.relayVoice` 按 clip id 去重后转发）；`destinationIdentities = [<房间名>-speaker]` | **`<房间名>-speaker`（bot 本体）** | 按住录的一段语音（AAC 单声道 `audio/mp4`，`.m4a`；手机录 48 kHz / 64 kbps，手表录 16 kHz / 24 kbps 好塞进快通道）。字节流 id ＝ App 的 clip id，`cc.voice.transcript` 按它回结果。**可缺 attribute `cc.quote`**（2026-12-15，App 引用第一期）：值是 `quote` 对象（§5d）的 JSON 字符串，转写成功时跟 `cc.post.quote` 一样拼进交给 bot 的内容；转写失败 / 没人声时引用一起作废。**可缺 attributes `cc.atts` ＋ `cc.text`**（2026-12-21，按住说话带上输入框里的附件和字，Chris 12-21 13:08；服务端 `cc.caps` 有 `voiceatts` 时新 App 才带）：`cc.atts` ＝ 托盘里附件 att id 的 JSON 数组（附件本身照旧各走 `cc.file.up`，这里只是引用，≤ 9 个），`cc.text` ＝ 输入框里打的字（≤ 2000 字，可缺）。服务端转写的同时等附件到齐（最多 30 秒，同 `cc.post`；`too_big` / `bad_sender` 不等满，`failed` 接着等 App 重传），合成**一条**交给 bot：`[channel: voice]` / `[from: CloseCrab App · 按住说话 · 图片 N 张]` → （引用块）→ 转写 → 输入框的字 → 每个附件一行 `[Attached …]`。**附件没到齐不吞语音**：照发，正文末尾一句 `[另有 N 个附件没收到（上传失败或超时），这条只带了收到的部分]`，App 聊天里出一行 `ccn-` 提示。**没人声 / 转写失败但带了附件或字**：附件和字照 `cc.post` 的格式（`[channel: text]`）作为一条交出去，转写失败时末尾加 `[另有一段语音没识别出来]`；什么都没带到才按原来的「没听到声音」处理。影子行仍是 `ccv-<clip>`，带 `atts`，正文用 `cc.post` 同一种兜底写法（`[图片] 名 转写`）；别的设备收 `cc.line.atts` → `lk.transcription` → 缩略图。不合法的 id 丢掉、字超长不带，都不拒整段语音。**可缺 attribute `cc.extmic`**（2026-12-22，外接麦模式的即时应答，Chris 12-22 12:00 / 12:03）：iOS App 外接麦模式、或只戴 AirPods 的耳机静音手势模式（`CCHeadsetMute`，12-22）开着时值为 `1`（Mac 永远不带）。服务端判出有人声就立刻（12-22 17:23 起在转写**之前**，按说话时长挑；拿不准的等转出文字）从 `voice/instant_ack.py` 的 `APP_ACKS` 挑一句（「嗯，我想一下啊。」这类 40 句，按人声时长分三档、轮着用，不用模型）用统一播放器念出去 —— **中间提示那一档**（不带 fid、不落盘、不进进度条）：正式回复在播 / 在排队时直接不念，排在队里还没念的会被随后入队的正式回复清掉，不会反过来挡住正式回复。没人声念「没听到声音，再说一遍？」、应过了但转写是空的念「没听清，再说一遍？」（同一档，12-22 17:11 起，只在外接麦模式）；转写失败不念应答，照旧念「没识别出来」；日志一行「即时应答（外接麦）: …」。不带这个键跟原来一样；老服务端不认，忽略 | ✅ |
| `cc.reply-audio` | `<房间名>-speaker`（`app.reply_audio.publish_reply_audio`，`_do_speak` 在整段 PCM 落盘写完后调）；`destinationIdentities` ＝ 房间里所有 app identity | 客户端（`CCReplyAudioStore`） | 一段 bot 回复的**完整音频**（**无损 ALAC**，采样率 / 声道 / 位深照落盘 PCM 原样 ＝ 48 kHz 立体声 16 bit，约 43 KB/s；`audio/mp4`，名字 `<fid>.m4a`，moov 前置）。attributes：`fid`（＝ `lk.transcription` 里 `lk.segment_id` 去掉 `ccr-` 的那个）、`duration`（秒，字符串）；2026-12-14 起另带 `seq`（同 `cc.reply.turn.seq`；**只有提前推那条路带**，播放器轮到后推的整段音频只有 `fid` / `duration` —— 2027-01-02 对拍时补记）、`pre`（`"1"` ＝ 合成流水线一合成完就提前推的，还没轮到播 —— `app.reply_audio.publish_reply_audio_pcm`；新 App 写完盘回 RPC `cc.reply.got`）。被截断但补完了的段在补完后推完整版；合成截断还没补的、补也补不全的**都不推**（2026-12-15 09:08 起，App 上没框＝这段有问题）。fac406f 那一版服务端补不全时曾推一份带 `incomplete=1` 的半截音频，新 App（agent-starter-swift 撤掉 7545ce2 之后）收到这种直接丢掉，不写盘、不回 got、不加框。老 App 不认新键，照样存 | ✅ |

| `cc.audio` | `<房间名>-speaker`（`app_audio.register_audio_rpc` 里，`cc.audio` RPC 回执 ok 之后）；`destinationIdentities = [调用方]` | 客户端（`CCHistoryAudio`） | 历史行的一段音频（2026-12-10）。名字 `<ref><后缀>`；attributes `kind`（voice / reply）、`ref`、`mime`。voice ＝ App 录的原件原样（多为 `audio/mp4` AAC）；reply ＝ 从播放器重播缓存现编的 ALAC m4a（跟 `cc.reply-audio` 同一个编码）。**可能比 RPC 回执先到**，客户端收到就落盘，回执后看文件在不在 | ✅ |
| `cc.file.up` | 客户端（App 附件：相册 / 拍照 / 粘贴 / 拖拽 / 选文件）；`destinationIdentities = [<房间名>-speaker]` | **`<房间名>-speaker`（bot 本体）** | 一个附件（2026-12-14）。**流 id ＝ att id**（`[0-9a-zA-Z_-]{1,64}`）；`name` ＝ 文件名；`mimeType`；attributes `kind`（`image` / `file`）、`w` / `h`（图片，可缺）、`orig`（`0` / `1`）—— **服务端只读 `kind`**：`w` / `h` 自己从图里算，`orig` 不看（2027-01-02 对拍时补记；App 照发无妨）。上限**图片 20 MB、文件 50 MB**（服务端按 MiB 判；App 按 10^6 判，只会更严），超了**读完再丢**、回 `too_big`。只收 App identity（同 `lk.chat`）。收完回数据包 `cc.file.ack` | ✅ |
| `cc.file` | `<房间名>-speaker`：缩略图**主动推**给在线 App（`cc.line.atts` 之后）；原件只在 `cc.file.get` 要的时候发给调用方一个人 | 客户端（`CCFileStore`） | 附件内容（2026-12-14）。`name` ＝ 原文件名（缩略图是 `<id>-thumb.jpg`）；`mimeType`；attributes `id`、`variant`（`thumb` / `full`）。缩略图：长边 512 的 JPEG、≤ 50 KB，**只有图片有** | ✅ |
| `cc.diag` | 客户端（响应 RPC `cc.diag.upload`，或定时主动传）；`destinationIdentities = [<房间名>-speaker]` | **`<房间名>-speaker`（bot 本体）** | App 最近 N 分钟的诊断日志（2026-12-24；≤ 30 MiB）。`name` ＝ 文件名；attributes 可带 `cc.device`（设备名，落盘目录名，缺了用发送方 identity）。服务端落盘 `~/.closecrab/app-diag/<设备>/<HKT时间>-<文件名>`，不回执（2027-01-02 对拍时补进这张表：以前只在 `cc.diag.upload` 那行提了一句） | ⏳ |

⚠️ **2026-12-09 起：气泡上的播放控制「本地有文件走本地，没有走 RPC」**（Chris 12-09）。
App 收到 `cc.reply-audio` 存进 `Application Support/CCReplyAudio/<房间>/<fid>.m4a`，只留最近 20 段。
点某个气泡的重播 / ±10 秒 / 暂停：本地有该 fid → `CCLocalReplyPlayer` 本地播；没有 → 照旧 `cc.playback.*`。
正在直播那段若已收到完整文件，点按钮时先 `progress` 拿 `played`（远程在出声再加 RPC 往返的一半），
从那里本地接着播，**远程音轨在 App 本端 `volume = 0`**（不发 pause/stop，不干预服务器推流）。
文件到了**不自动切**，只在人点了才切。

⚠️ **2026-12-14 晚改（Chris 21:51：直播途中完整音频到了、切到本地以后暂停不住）**：暂停 / 继续 / ±10 秒**要同步给服务端** ——
远程还推着同一段时，App 只停本地、把远程那路还回去，等于没停。现在 App 按 `CCPlaybackRules` 决定：本地在放且服务端也在管这段
（推着它，或者 `cc.reply.turn local` 轮到 App 本地播它）→ 停本地 ＋ `cc.playback.pause {fid}`（远程那路保持静音到服务端停了再还）；
远程在出声 → 先停服务端再装到本地停在同一位置。服务端 `wait_playout` 暂停时**不再放行下一条**（原来放行后下一段立刻开播、
把停着的段顶掉），新一轮输入 barge-in 照样打断。

12-09 10:00 / 10:19 之后的规则（App 侧）：本地**暂停或播完把远程那路还回去**（远程推的是同一段时先等服务端停 / 丢掉时移里重复的那份）；
本地出声期间远程**换段不再打断本地**，新说的话进 App 的直播时移缓冲（`CCLiveTimeshift`），
本地停了先放积压、追上再还远程。细节见 App 仓库
[`docs/chat-redesign-and-local-replay-2026-12.md`](https://github.com/yangwhale/agent-starter-swift/blob/main/docs/chat-redesign-and-local-replay-2026-12.md) 第三、四节。

- 被 barge-in 打断的那段只写了半截，**不发** —— App 那段就退回 RPC。
- 房间里没有 app 不编码；编码 / 发送失败只记 warning（这一路是旁路）。编码后 > 64 MB 不发（约 25 分钟）。

⚠️ **2026-12-07 起：手机上的「按住说话」不再开麦给语音助手，改成录一段发给 bot。**
跟飞书里直接推一条语音消息一个意思：bot 进程里的 LiveKit 通道
（`channels/app/` 的 `_deliver_voice`）收下、落临时文件，在 BotCore 的 loop 里用
**飞书语音消息同一个 STT 引擎**（共用的 `speech/stt.py`，按 bot 配置的
`stt_engine`）转文字，交给 BotCore：飞书里回显一行 `📱🎤 CloseCrab 语音：…`，
飞书照 `inject_synthetic_text(..., voice=True)` 那条路跑这一轮，头部
`[channel: voice]` / `[当前时间: …]` / `[from: CloseCrab App · 按住说话]`。
`voice=True` 让飞书频道**强制按语音模式处理这一条**（不再套第二层 `[channel: text]` 头、
整段回复送 TTS），跟主人有没有开文字语音模式无关。回复的呈现跟 `lk.chat` 一样
（飞书文字 ＋ TTS 从这张嘴播回 App）。

- 发送方校验、按 stream id 10 分钟去重，跟 `lk.chat` 同一套（去重账本分开记）。
- < 512 字节当空录音丢；> 5 MB 整段丢、飞书里说一声。客户端多短都发（12-07 17:15 起不再丢 < 0.5 秒的），前台最长录 120 秒、后台 30 秒。
- **客户端不判静音**（手机自动增益让电平判不准），全靠服务端：`speech/stt.py` 先用 **Silero VAD**（2026-12-20 起，替掉原来的能量门）判一道 ——
  增益拉到 p95 = -20 dBFS（最多 +30 dB）后跑 `silero_vad.onnx`，进入门 0.35，检出语音合计 < 0.2 s 判无人声、不调转写；
  放过的再由转写模型（Transcribe 1，兜底 Chirp 3）对静音返回空。离线对照：转写为空 6/6、短按幻觉 4/4 拦下，误拦真内容 2/492。
  Silero 用不了（没装 onnxruntime / 模型文件）就不拦、照常送转写。无人声：飞书写一行、不念；真失败才念一句。
- **没有回执**（字节流单向；RPC 的 15 KiB 上限装不下录音）。所以**转写失败时服务端主动说出来**：
  飞书里一行文字 ＋ 从这张嘴念一句「刚才那段语音没识别出来」—— App 里听得见。
- topic 用 `cc.` 不用 `lk.`：`lk.*` 是 LiveKit 自家的命名空间。
- Apple Watch 大按钮同日也改成这条：手表本地录、经手机转发，服务端看到的跟手机说话条完全一样（同一个 app identity、同一个 topic）。
- 只有 Mac 全局热键**没改**，仍是开 / 闭麦（给语音助手）。

## 5. 聊天影子（服务端，2026-12-10）

**问题**：上面 `lk.transcription` 那一路是「在场才收得到」—— App 锁屏、切后台、没网那段时间里 bot 回的话、
别的 bot 发来的 inbox，回来以后聊天框里没有。

**做法**：服务端在**同一个出口**（`app.reply_text.publish_reply_text`、`channels/app/` 的 `_publish_line`，
以及 App 打字 / 语音转写的接收处）每发一行就记一份影子（`closecrab/app/chat_shadow.py`），
App 连上 / 回到前台时调 `cc.history` 要缺的行。**先记影子再判连没连上** —— 没连上时发不出去，影子照记。

| 字段 | 含义 |
|---|---|
| `id` | 段 id，跟 `lk.segment_id` 完全一样（App 按 id 覆盖合并，收两遍不重） |
| `ts` | unix 秒（float，3 位小数） |
| `side` | `user` 右 / `bot` 左 / `notice` 居中灰字 / `tally`（「用时 · 步数」，**预留，服务端目前不写** —— App 自己在忙→不忙时写 `cct-`） |
| `source` | `app`（App 打字）/ `voice`（App 按住说话的转写、播放器念的回复）/ `feishu`（飞书私聊同步）/ `inbox`（bot 间收件箱） |
| `text` | 截 10K 字符 |
| `voice_ref` | 语音只记 clip id，**音频不进 Firestore** |
| `spoken` | （2027-01-01 加，bool）这一行有没有真的进 TTS：只有播放器收下的 bot 回复（`ccr-`）是 `true`；收件箱轮的回复、整段 `<display>` 块、静默 / 无 TTS 回合、提示行、用户行都是 `false`。一段回复只有部分在 `<display>` 块里时仍是 `true`（块外念了）。随 `lk.transcription` 下发 `cc.spoken`（`"1"` / `"0"`），`cc.history` 的行里原样带。这之前记下的老行没有这个键（＝不知道），也不带 `cc.spoken` |
| `log` | （可缺）bot 回复行 `ccr-<fid>` 属于哪一轮，语义同 `cc.reply.meta.log`（`""` ＝ 不属于任何一轮）。App 补拉时记进同一本账（`CCChatSyncRules.replyLogs`），2026-12-14 加 |
| `atts` | （可缺）这一行带的附件，每项 `{id, kind, name, mime, size, w?, h?, cap?}`（同 `cc.line.atts`）。**只有元数据和引用：不存二进制、不存服务器路径**，内容按 id 用 `cc.file.get` 取。影子写入时只放行这几个键（`app_chat_shadow._clean_atts`），2026-12-14 加 |
| `seq` | 单调递增：毫秒时间戳起步，同一毫秒 / 时钟回拨就 +1；启动时从 Firestore 读回的最大值之上续，**跨重启也单调** |
| `quote` | （可缺）这一行引用了哪条（App 引用第一期，2026-12-15），`{id, from, name, kind, part?, text?, att?{id,kind,name}}`，**只存预览**（text ≤ 200 字）、不存服务器路径；`text` 字段本身只放正文、不拼引用。白名单 `app_chat_shadow._clean_quote`（→ `app_quote.preview`），详见 §5d |
| `reactions` | （可缺）bot 行上点的表情 `{emoji: ts}`（App 表情回应第一期，2026-12-16）；**user 行上的是 bot 回点的**（第二期 `<react/>`，同日），只留白名单里的表情（`app_react.clean`）。**改表情时这行拿新 seq、ts 不变**，所以别的设备增量补拉拿得到、显示位置不动；没有这个键 ＝ 没有表情。同 id 重记（文字变了）时保留。详见 §5e |
| `ui` | （可缺）**A2UI 卡片行**（`cck-`，2026-12-29，§5g）：`{v:1, sid, kind, state, place, msgs, template?}`（`template` 只有场景卡 `ui_card` 有），`msgs` 是这张卡**当前**的完整快照（同 `cc.ui` 正文），App 补拉时原样重建 Surface；卡片答了 / 确认 / 取消 / 过期 / 提交就整份换掉、拿新 `seq` ＋ `trev`（`oseq` 不变，位置不动）。这种行的 `text` 是卡片的文字版（预览 / 引用 / 老 App 兜底用）。序列化后超 64 KB 不存（只剩文字版；满额 bg_board 约 36 KB） |
| `cut` | 只出现在 RPC 回包里：这一行为塞进 15 KiB 被截短了 |

- **存哪**：Firestore `bots/{bot}/app_chat/{room}/lines/{id}`（room 默认 ＝ bot 名）。新加的子集合，
  不动 `bots/{bot}` 文档本身，老 bot 不受影响。client 照惯例显式带 `FIRESTORE_PROJECT`。
- **怎么写**：`record()` 只往内存加一行；后台线程每 2 秒攒一批 `batch.set`。**写失败只 log、行留着下一批重试**，
  从不挡显示。Firestore 长时间不可用时待写行封顶 2000 条（丢最老的）。
- **保留**：最近 **30 天且最多 2000 条**。**写时裁剪**：启动后第一批、之后每写满 200 行，删一次
  「按 seq 倒序 offset 2000」和「ts 早于 30 天」的（各最多 500 条）。内存那份每次 `record` 都裁。
- **RPC 只读内存**：内存里就是最近 2000 行（启动时从 Firestore 读回）。RPC 比启动加载早到时**最多等 5 秒** ——
  不等的话 App 先拿到重启后的新行、把 seq 推到最新，之后读回来的老行 seq 更小，永远补不出来。

**App 侧合并规则**（`CCChatSyncRules`，离线测试 `Tests/CCChatSyncRulesTests.swift`）：
- 本地见过的最大 seq 存 UserDefaults（每房间一个键）；**本地记录是空的就从 0 起**（要最近 200 条），不信存下的 seq；
- 触发：bot 那张嘴（`<房间>-speaker`）**出现在房间里的那一下**（连上 / 重连 / 服务端重启回来）、App 回到前台；
- 去重：`source == voice` 且本地有这个 `voice_ref` 的 clip → 不画（语音气泡里已有转写）；
  `source == app` 的 user 行本地 10 分钟内有同一句「我」说的话 → 不画（App 本地那条是 SDK 起的 UUID，id 对不上）；
- 本地没有的语音画成「🎤 文字」；`cut` 的末尾加「…」；notice → 居中灰字（`CCChatHistory.Line.kind = "notice"`）。

## 5b. 历史行的音频（服务端 `closecrab/app/history_audio.py`，2026-12-10）

**问题**：后上线的 App（新设备、重装）用 `cc.history` 补出来的语音行只有文字 —— 影子只记 clip id，音频不进 Firestore。

**做法**：点了才取。App 点历史行的播放键、本地没有 → `cc.audio {kind, ref}` → 服务端回执 ok 并用字节流发整段 →
App 存本地（之后离线也能播）。取不到回 `expired`，气泡上写「音频已过期」。

**没合成出来 ≠ 过期**（2026-12-16）：回复合成失败（例：Gemini 对太短的批回 0 字节、兜底也没救回来），按 12-15 的规矩
不推半截、重播缓存删掉 —— 以前 `cc.audio` 也回 `expired`，App 写「音频已过期」，误导。现在合成失败时服务端记一笔
（`~/.closecrab/reply-unsynth/<fid>.json`，带原文，留 7 天），`cc.audio` 回 `error: "not_synthesized"`（`can_regen` ＝
记着原文、能重新生成），App 写「语音没生成」并给「重新生成」：调 `cc.audio.regen {kind: "reply", ref}` → 服务端回
`pending` → 现合成（同正式回复的分批 / 并批 / 兜底）→ 完整了写回重播缓存、清记录 → 用 `cc.audio` 字节流发过来 →
App 照常落盘、播放。合成不全什么都不发，App 等超时后仍是「语音没生成」。老 App 不认 `not_synthesized`，按「没取到」处理，不崩。

| kind | 服务端从哪取 | 保留 |
|---|---|---|
| `voice` | App 按住说话的原件：`_voice_to_bot` 转写成功后按 clip id 存 `~/.closecrab/app-voice/<房间>/<clip id>.<后缀>`（**文件名就是索引**；不带 clip id 的老版 App 不存） | **30 天且最多 2000 段，另加总量 1 GiB 封顶**（谁先到按谁删最旧的，每存一段裁一次）。估算：64 kbps AAC ≈ 8 KB/s，一句 10 秒 ≈ 80 KB，2000 段 ≈ 160 MB；最坏每段 120 秒 ≈ 1 MB 时撞 1 GiB 那条 |
| `reply` | 播放器重播缓存 `/tmp/jarvis-tts-buf/<fid>.pcm`，取时现编 ALAC m4a | 跟重播缓存走：**7 天**（`playback/replay_buf.py` 的 `_maybe_gc_buf_dir`），`/tmp` 重启也会清 |

- 跟 `~/voice-regression/audio` 的 STT 复盘语料（只留 20 段、按序号命名）是两回事，互不影响。
- 不鉴权（同 `cc.playback.*`）；音频只发给调用方一个人。
- **App 侧**（`CCHistoryAudioRules`，离线测试 `Tests/CCHistoryAudioRulesTests.swift`）：
  - 语音行（影子 `source == voice` 带 `voice_ref`，或实时同步来的 `ccv-<clip id>`）、本机 `CCVoiceClips` 没这段 → 画成语音气泡（播放键 ＋ 转写）；
    取回存 `Application Support/CCHistoryAudio/<房间>/`；
  - 回复行（`ccr-<fid>`）**先走原来那条路**（本地有 → 本地放；没有 → `cc.playback.replay {fid}` 服务端重播），
    服务端重播回 `ok: false` 才用 `cc.audio` 取，取回放进 `CCReplyAudioStore` 的目录、走本地播放；
  - **本地两处缓存都只留最近 20 段，按最后取回 / 播放时间**（超出删最旧的，Chris 12-10）。


## 5c. 图片和文件（服务端 `closecrab/app/files.py` ＋ `channels/app/` ＋ `core/send_file.py`，2026-12-14）

设计文档（协议以它为准）：App 仓库 `docs/attachments-design.md`。两个方向都走 LiveKit 字节流，不经 GCS。

**App → bot**：每个附件 `cc.file.up` → 服务端边收边写盘、回 `cc.file.ack` → App 调 `cc.post {cid, text, atts}` →
服务端等齐后拼**一条**交给 BotCore，正文跟飞书**逐字一致**：

```
[channel: text]
[当前时间: 2026-12-14 18:00 HKT]
[from: CloseCrab App · 图片 2 张 · 文件 1 个]
帮我看看这个报错
[Attached image: IMG_1.jpg (saved at /…/app-files/<房间>/<att id>/IMG_1.jpg)]
[Attached file: log.txt (saved at /…)]
```

worker 用 Read 读那个绝对路径（所有 worker 在飞书上本来就这么吃图）。图片不是 JPEG / PNG / GIF / WebP 的另存一份 `model.jpg` 给模型、原件留着；
音视频文件在后端不吃原生音视频时照飞书追加那段 `[NOTE: …]`。给别的通道（飞书回显）、影子、`lk.transcription` 的只有人话兜底。

**兜底文字只用三种写法**：「[图片] ×N」「[图片] 名」「[文件] 名」（App 靠它们把标签从说明里去掉，设计文档 §8 第 6 条）。

**bot → App**：回复里写 `<send-file>/abs/path</send-file>`（可带 `caption="…"`；可带 `id="<att id>"` 指定附件 id，讲课投屏的卡片靠它用 `cc-file://` 引用，§5g-3；一条最多 9 个，≤ 50 MB）。
BotCore 在统一出口剥掉（同 `<ask-user/>`，**所有通道**：飞书 / Discord 对普通单独发文件照旧看到一行「📎 已发到 App：名」，被 `show` 卡片引用的 `<send-file id="…">` 成功时全端不印，App 聊天显示去掉全部「📎 已发到 App：…」成功提示行；失败 / 拦截警告「⚠️ 没发 名：原因」全端保留；两类提示行 TTS 都不念），
LiveKit 通道拷进附件仓库、记一行 `ccf-`、发 `cc.line.atts` ＋ `lk.transcription` ＋ 缩略图。App 不在线也照记影子，回来补拉。
这个 bot 没接 App（没开 LiveKit）⇒ 提示行写「没发：这个 bot 没接 App」。

**路径黑名单**（命中就拒发，回复里说明；原路径和软链解开后的真路径各判一次；排在「文件存不存在」之前）：
`~/.ssh/`、`~/.config/gcloud/`、`.env`、`*credentials*.json`、`*.pem`、`*.key`、`~/.claude.json`、`~/.claude/settings*.json`（设计文档那张），
另补 `~/.gnupg/`、`~/.aws/`、`~/.kube/`、`~/.docker/`、`.env.*`、`~/.netrc`、`~/.git-credentials`、`~/.closecrab-*`、
`id_rsa*` 等 SSH 私钥名、`*.p12` / `*.pfx`、`*service-account*.json`、`/etc/shadow`、`/proc`、`/sys`、`/dev`。

**飞书发来的图 → App**：`show_user_message` 把 `[Attached image|file: 名 (saved at /tmp/feishu_…)]` 登记进仓库（优先硬链接，/tmp 那份被清也不丢），
文字换成「[图片] 名」并带 `atts`。**服务器路径不出服务器**：影子写入时还有一道兜底（`app_chat_shadow.record` 遇到标记就抹）。
12-14 之前已经写进 Firestore 的老行用 `scripts/app-chat-scrub-paths.py` 清（默认 dry-run，`--apply` 才改，只改 `text`）。

**存储与保留**：`~/.closecrab/app-files/<房间>/<att id>/`（原件 ＋ `thumb.jpg` ＋ 可选 `model.jpg` ＋ `meta.json`，**目录名就是索引**）。
**30 天且总量 ≤ 5 GiB**（整个目录一起算，同机几个 bot 共用），谁先到按谁删最旧的；每存一个裁一次、LiveKit 通道连上时裁一次、
进程里后台线程每 6 小时裁一次（不进系统 crontab）；手动：`python3 -m closecrab.app.files`。过期 `cc.file.get` 回 `expired`。

**多设备**：`cca-<cid>` 那行发给除发送方以外的 App，`ccf-` 和飞书来的 `ccu-` 发给所有 App；不在线的回来用 `cc.history`（行上带 `atts`）补，
缩略图没推到的用 `cc.file.get {variant:"thumb"}` 取。

冒烟：`scripts/app-livekit-e2e.py`（独立测试房间，扮 App 走一遍上传 / 提交 / 下发 / 取回 / 补拉）。

## 5d. 引用（服务端 `closecrab/app/quote.py` ＋ `channels/app/`，2026-12-15）

设计稿（协议以它为准）：App 仓库 `docs/quote-design.md`（R1–R16，第一期）。**没有新 RPC**：`cc.post` 加字段 `quote`、
`cc.voice` 加 attribute `cc.quote`、影子行加字段 `quote`、新数据包 `cc.line.quote`、新属性 `cc.caps`。

**`quote` 对象**（App → 服务端）：

| 键 | 必填 | 说明 |
|---|---|---|
| `v` | ✅ | 恒为 1（别的值整条引用忽略） |
| `id` | ✅ | 被引用那行的段 id（`ccr-` / `cca-` / `ccv-` / `ccu-` / `ccm-` / `ccf-` / `ccn-`，或本机 UUID），`[0-9A-Za-z_.:-]{1,128}` |
| `from` | ✅ | `bot` / `me` / `notice` |
| `name` | ✅ | 显示名（服务端截 40 字），只用于显示 |
| `kind` | ✅ | `text` / `voice` / `image` / `file` |
| `part` | — | `true` ＝ 选中的一段，缺了当 `false` |
| `text` | text / voice 必填 | 原文或选中的一段（App 截 1500 字） |
| `att` | image / file 必填 | `{id, kind, name}`，id 满足附件 id 规则 |

**交给 bot 的格式**（跟飞书引用回复同一个套路，标题行多写「谁的什么」）：

```
[channel: text]
[当前时间: 2026-12-15 23:20 HKT]
[from: CloseCrab App]
[引用消息 · 你的回复]
> 方案 B 的显存估算是 92 GB，
> 其中 KV cache 占 31 GB ……

这个很好，再把表格加一列显存
```

- 标题行：`你的回复` / `你的回复中的一段` / `我说的` / `我说的（语音转写）` / `提示` / `你发的文件` / `你发的图片` / `我发的文件` / `我发的图片`。
- 引用文字：`part=false` 且影子里按 id 找得到、那行不带附件 ⇒ 用影子原文；否则用 App 给的。
- 截断：≤ 2000 字原样；超了留**前 1500 字 ＋ 后 400 字**，中间一行 `> ……（中间省略 N 字）……`。每行前加 `> `，空行写 `>`。
- 引用文件 / 图片：标题行下面一行 `[Attached file|image: 名 (saved at 绝对路径)]`（跟附件上行逐字一样、不加 `> `）；
  附件仓库里已经没了 ⇒ 只一行 `[引用消息 · 你发的文件 名（服务端已清理，内容拿不到了）]`。路径只进交给 bot 的那份。
- 附件和引用同时有：`[from: CloseCrab App · 图片 N 张]` → 引用块 → 空行 → 正文 → `[Attached …]`。
- 按住说话：`[from: CloseCrab App · 按住说话]` → 引用块 → 空行 → 转写。
- **R11 急停 / 命令只看正文**：正文整句是急停词、播放口令、`/命令`（飞书 `_TEXT_COMMANDS`）或退出词时，这一条**不带引用**交出去，跟没引用时逐字一样。
- `metadata["quote"]` 放预览（同影子），飞书回显在「📱 CloseCrab：正文」下面加一行 `「引用 Jarvis：…」`（截 60 字）。

**别的设备**：先 `cc.line.quote`，再（带附件时）`cc.line.atts`，再 `lk.transcription`（只有正文）。不在线的回来用 `cc.history` 补，行上带 `quote`。

**降级**：新 App 看 `cc.caps` 里没有 `quote` 就把引用折进正文（老服务端忽略 `quote`）；老 App 不认 `cc.line.quote` / 影子 `quote`，只画正文。

---

## 5e. 表情回应（服务端 `closecrab/app/react.py` ＋ `channels/app/`，2026-12-16）

设计稿：App 仓库 `docs/quote-design.md` §13（最小可用）。RPC `cc.react` → 改影子行 `reactions`（新 seq）→ 数据包
`cc.line.react`（整份状态）发给所有 App；不在线的靠 `cc.history` 补拉。属性 `cc.caps` 带 `react`。

- 只给 **bot 的行**（影子 side=bot：`ccr-` / `ccm-` / `ccf-`）点；一人可以点多个不同表情，再点撤回。
- 白名单两端同一张表：常用 `👍 ✅ ❤️ 😂 🎉 ❓ ❌` ＋ 更多 `🤔 👌 👏 🙏 🔥 💯 👀 😅 😮 😢 👎 💪`（第二期 ✅ 从更多挪进常用，网格补 💪）。
- 飞书原消息**不同步**用户在 App 上点的表情（理由见设计稿 §13.3：bot 身份加表情意思反了、App 段和飞书消息没有一一对应）。

**第二期（2026-12-16 16:02）：bot 会响应，也会回点**

| 表情 | 语义（交给 bot 的 `[系统通知]`，跟飞书 reaction 同一张表 `core/reactions.SEMANTICS`） |
|---|---|
| 👍 ✅ | 认可 / 做得对 / 照办 —— 在等拍板就按「批准」继续，否则简短确认 |
| ❌ | 否决 / 不要这么做 —— 停下或撤回，简短确认，必要时问怎么改 |
| ❓ | 没看懂 / 需要解释 —— 换个说法讲清楚 |
| ❤️ 🎉 😂 | 情绪，不是指令 —— 简短回应一句 |
| 网格里的 12 个 | 只记录，不开一轮 |

- 触发：`cc.react` 成功且 `on=true` 才排队；**同一条回复 2 秒（`app_react.DEBOUNCE_SEC`）内连点合并成一条**，
  窗口从最后一下算；窗口里撤回的去掉、撤光了不开；发之前按影子现状再过一遍（别的设备撤了的不算）。
- 交给 bot 的格式（头三行同打字，`[from: CloseCrab App · 表情回应]`）：
  `[系统通知] 用户给你上一条回复（「回复前 60 字」）加了 👍 反应。语义：……` —— 点的不是最新那条 bot 回复时写「之前的一条回复」；
  合并时 `加了 👍 ❤️ 反应。语义：👍 认可…；❤️ 情绪…`。飞书回显那行是「📱 CloseCrab：👍（表情回应）」。
- **bot 回点**：bot 回复里写 `<react emoji="❤️"/>`（白名单里的，一轮只认第一个），BotCore 统一出口剥掉（所有通道都剥，
  `core/reactions.parse`），挂到触发这一轮的用户消息上：App 那行（`metadata["app_line"]`，影子 user 行 `reactions` ＋
  `cc.line.react {by:"bot", hint}`）、飞书原消息（`om_…`，`_add_reaction`，表情换成官方 emoji_type `core/reactions.FEISHU_TYPE`）、
  Discord 原消息（`add_reaction`）。钉钉只剥。飞书私聊里说的话同步到 App 的那行（`ccu-`）两边都挂。

## 5f. bot 名片：显示名 ＋ 头像 emoji ＋ TTS 声音（服务端 `closecrab/app/profile.py` ＋ 签发服务 `/api/rooms`，2026-12-20；声音 12-31 加）

**问题**：中文显示名是 App 里写死的对照表，头像 emoji 存在每台设备的 UserDefaults —— 加一个 bot 要发版，
在一台设备上选的头像别的设备看不到（Chris 12-20 20:26「正常这东西应该注册在 Firestore 里」）。

**数据流**（**不做实时广播**，Chris 20:30：「别为这个再做一套通知和接收」）：

    主库 bots/{bot}.display_name / .avatar / .profile_rev        ← 真身（人工填 / RPC 写回）
         bots/{bot}.tts.voice（没有就看旧字段 channels.discord.tts_voice）   ← 声音（tts_config 实时监听，写进去下一句生效）
      → bot 启动登记 LiveKit 库 rooms/{room} 时一起抄过去          （livekit_registry.register(extra=…)）
      → 签发服务 /api/rooms 每项带上                               （lk-hk 只读 livekit 库，不碰主库）
      → App 启动 / 回前台 / 刷新房间列表时拉到，缓存在本机

| `/api/rooms` 每项新增的键 | 含义 |
|---|---|
| `display_name` | （可缺）显示名。没有 ⇒ App 退回房间名首字母大写 |
| `avatar` | **总是出现**，一个 emoji 或 `null`。键在不在用来分辨「新签发服务说没设头像」和「老签发服务不知道头像」—— 后者不能拿来清本机缓存 |
| `voice` | （12-31 加）**总是出现**，当前生效的 TTS 声音名或 `null`（`tts.voice`，没有就退回旧字段；不含 `config/global` 的全局默认）。可能不在 App 的 18 个名单里（例如 `Puck`），App 照常显示、只是不能选回它。键在不在同 `avatar`，用来分辨老签发服务 |
| `lecture_media` | （2027-01-01 加）**总是出现**，`true` / `false` 或 `null`（老 bot 尚未登记此字段时为 `null`，App 缺省按 `true` 处理）。在线多端另经参与者属性 `cc.lecture_media`（`"1"`/`"0"`）实时对齐 |
| `profile_rev` | （可缺）名片最后一次改的毫秒时间（改声音 / 改讲课模式也会递增） |

- **改**：App 给这个房间的嘴发 `cc.profile.set`（§1），bot 写回主库和 rooms；App 本机立刻显示新值，**别的设备下次拉名单时更新**。
  没连着的房间 App 先记成「待推」，连上后再发。
- **迁移**：App 升级后把本机设过的 emoji 用 `if_unset:true` 推一次；几台设备都有本地值时先到先得，之后以服务端为准、本机只做缓存。
- **声音**：App 发 `cc.profile.set {voice:"Kore"}`，bot 写主库 `tts.voice`（merge，`tts.model` 不动）并抄进 rooms 的 `voice`；
  `tts_config` 的 on_snapshot 收到后**下一句话**就用新声音，不用重启。可选的 18 个名字、性别、中文特征词在 `closecrab/speech/voices.py`
  （区分大小写；名单外回 `bad_request`）。`""` / `null` ＝ 删掉按 bot 的覆盖，退回旧字段 / 全局默认。
  服务端 `cc.caps` 有 `voice` 才发；在主库里直接改 `tts.voice`（不经 RPC）同样立刻生效，但 rooms 里的副本要等 bot 重启（或 App 改一次）才更新。
- **只有 emoji**：图片头像不同步（Chris 20:30），设过图片的设备上图片照旧盖在 emoji 上面；活脸（`CCFaceSkin`）也仍是每台设备各自的。
- 主库里没有的名片字段，登记时把 rooms 里的同名字段删掉；读主库失败时一个都不写（宁旧勿空）。改主库后要 bot 重启（或 App 改一次）才会抄到 rooms。

## 5g. A2UI 卡片：升级版选项卡 ＋ 操作确认卡 ＋ 场景卡（服务端 `closecrab/ui/` ＋ `app/card_push.py`，2026-12-29）

方案见 [`a2ui-proposal.md`](a2ui-proposal.md)（以开头「12-29 已定」为准：不做老 App 兼容、只用官方 Basic 清单、先 Mac）。
App 对接细节、怎么从历史行重建卡片、假数据见 [`a2ui-app-handoff.md`](a2ui-app-handoff.md)。

- **协议**：A2UI **v1.0**，默认清单 Basic v1（`https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json`），
  不用自定义组件。服务端用官方 Python SDK 拼组件和消息，下发前用官方 `a2ui-core`（STRICT）校验一遍。
- **来源**：bot 在回复里写 `<ask-form>{JSON}</ask-form>`（② 选项卡：single / multi / slider / datetime）或
  `<confirm-action>{JSON}</confirm-action>`（③ 确认卡：`restart_bot` / `install_app`）。BotCore 统一出口剥掉标签
  （TTS 不念），建卡；同时 `cc.bot.state.wait` 置成问题（锁屏 / 通知照常提醒）。
  简单单选（≤4 个、无补充、无跳过）直接降级成 `<ask-user>` 按钮，不出卡片。
  **飞书等没有卡片的端只收正文**（2026-12-29 18:31 起不再补发卡片文字版，飞书渲染不了；`<ask-user>` 的飞书原生按钮卡照旧，`<send-file>` 附件照旧）。
- **一张卡 ＝ 聊天影子里的一行**（Chris 12-29 11:36：卡片重启就没、在列表里沉底 —— 因为没进影子）：
  段 id `cck-<id 主体>`，side `bot`，source `app`，`text` 是文字版，字段 `ui` ＝ `{v:1, sid, kind, state, place, msgs}`。
  跟普通消息**同一套** `seq` / `oseq` / `trev` / `ts`：App 按 `oseq` 排序，卡片跟着别的消息一起往上走；
  `cc.history`（`since_seq` 增量 / `mode:"latest"` 翻页）原样带回，写进 Firestore、重启后照样在。**没有单独的补拉接口。**
- **排在这一轮回复后面**：建卡时这一轮的回复往往还没进影子（语音回复等播放器收下才记），所以服务端先挂着，
  等下一行 bot 的话进了影子、安静 0.8 秒再记卡片行并推 `cc.ui`；20 秒没等到（这一轮只有卡片）就直接记。
- **讲课投屏分段**（2026-12-29 晚，Chris 20:24「插了两张卡其实就是两节，拆开」；替换下午「按念到的字数推卡」那一版。开关见下）：
  这一轮整段念（`speech = voice`）且回复里有 `<ui-card>{"template":"show",…}` 时，**正文在每张 show 卡的位置切开**，
  N 张卡 ⇒ N+1 段，按顺序发成「段 1 ＋ 它的音频 → 卡 1 → 段 2 ＋ 它的音频 → 卡 2 → 段 3 …」：
  - **每段是一条独立的回复**：自己的 fid（`ccr-<fid>` 一行，自己的 `seq` / `oseq`）、自己的一段 TTS、自己的
    `cc.reply.meta` / `cc.reply.turn` / `cc.reply-audio` / 重播缓存 —— 重播、±10 秒、跳过都按段，跟普通回复一样走 fid。
    同一条回复的几段 `cc.reply.meta.log` 相同（同一轮）。
  - **时序**：几段同时交给播放器（马上都开始合成，后面的段在前面播的时候就合成好），但**文字只推第一段**；
    第 k 段**结束**（播完；App 本地播的等 `cc.reply.done`）时依次推：卡 k 配套的附件行 `ccf-`（`<send-file id=X>`，
    卡片 `src` 是 `cc-file://X`；文件早就拷进仓库，`cc.file.get` 随时取得到）→ 卡 k 的 `cc.ui` → 第 k+1 段的文字
    （`lk.transcription` `ccr-<fid>`，`cc.reply.meta.queued = true`）→ 播放器接着播第 k+1 段（`cc.reply.turn`）。
    每行第一次记影子时拿 `oseq`，所以影子 / `cc.history` 里天然是「段1、附件1、卡1、段2、附件2、卡2、段3」。
  - ⚠️ **音频可能先于文字到**：后面几段合成完就照常提前推 `cc.reply-audio`（`pre="1"`），这时它的 `ccr-` 气泡还没发 ——
    App 按 fid 先存着，气泡来了再挂上（见 `a2ui-app-handoff.md` §13.5）。
  - **跳过 / 停止 / 搁置 / 打断**：被跳过（或搁置、急停、barge-in）的那段一结束，同一条回复后面还排着的段**全部不再出声**
    （播放器标成「跳过」，App 收到各自的 `cc.reply.turn mode=skip`）；但它们的**文字、卡片、附件照样按顺序全部落影子、推给 App**，
    聊天记录完整。音频：跳过 / 搁置时后面几段照常合成完、推 `cc.reply-audio`、可重播（同「跳过本段」）；
    barge-in（清队列）时没合成完的段被取消，没有音频（同普通回复被打断）。
    例外：在 App 上点「重播」别的段让当前段让路（`重播别的段`）不算停 —— 卡片和下一段文字照常放出，重播完接着播下一段。
  - 不是 show 的卡（`ask-form` / `confirm-action` / 其它 `ui-card`）不参与切段，照旧按上一条的时机推。
    没有字可念的段（卡片在开头 / 结尾 / 两张卡挨着）不占 fid；卡片挂在它前面那段后面（在最前面的话一开始就推）。
  - **兜底，卡片不会丢**：播放器没收下第一段（没有语音出口在线）或这一轮不念 / 开关关 ⇒ 老行为（整段一个 `ccr-` 气泡，
    卡片排在它后面一次推完）；登记后 30 分钟还没放完 ⇒ 剩下的一次放完；60 秒没被念的路取走 ⇒ 卡片一次推完。
  - 飞书（文字通道）**不拆**：飞书卡片照旧是整条正文，卡片标签剥掉、不补文字版；飞书只挂一张语音播放控制卡（第一段的 fid）。
  - **一张卡 ＝ 一节的开头，卡里挂这一节的录音**（2026-12-29 21:34 Chris 拍板：讲这张图的那段话在卡片后面；
    回头翻聊天记录时看图和听讲解要在同一个地方）：
    - **切法约定**：jarvis 把卡写在讲它的那段话**之前**（system prompt ＋ `lecture-show.py` 的 stderr 提示都这么要求）。
      卡后面到下一张卡（或正文结尾）之间的文字 ＝ 这一节的讲解；第一张卡之前的文字 ＝ 前言段，不带卡。
      服务端的切法和发送顺序没变（上面那条），只是语义变了：影子 / `cc.history` 里是「前言、附件1、卡1、第1节、附件2、卡2、第2节」。
      前言为空（回复以卡开头）时，开头的卡在第一段交给播放器**之前**就推 —— 先出图，再开始讲。
    - **录音**：第 k 节（紧跟卡 k 的那一段，fid ＝ `F`）的 TTS 完整合成后（跟 `cc.reply-audio` 同一份 PCM、同一种 ALAC m4a 编码），
      服务端把它存进 App 附件仓库，att id ＝ **`au-<F>`**，名字 `<卡标题>-讲解.m4a`，走跟 `<send-file id=…>` 同一条私有通道
      （**不发 `ccf-` 附件行**，只被卡片引用，App 用 `cc.file.get {id, variant:"full"}` 取）。然后**原地更新这张卡**：
      同一个 `cc.sid`、同一行 `cck-`（`oseq` 不变，新 `seq` / `trev`），经 `cc.ui` 推一份新快照，多一个官方 **`AudioPlayer`**
      组件（id `aud`，`url: "cc-file://au-<F>"`，`description` ＝ 卡标题），放在图注后面、「放大看」前面。
      卡还没推（后面几节提前合成好了）⇒ 不额外推，卡推出来时就带着。快照照样过 STRICT 校验，不过就退回只有图。
    - 这一节自己的 `ccr-<F>` 气泡和它的播放控制**照旧保留**：卡里的录音和气泡重播是同一段音频，两边都能播。
    - **合成失败 / barge-in 取消了合成**：卡里只有图，不报错。被跳过、搁置、没播的节，只要音频合成完了照样挂进卡里。
    - 开关关 / 不念 / 没进播放器（老行为）⇒ 不挂录音。
  - **开关（两条正交语义）**：
    - **底层分段开关 `ui_card_sync`**：Firestore `bots/{name}.ui_card_sync`（bool，**缺省 ＝ 开**；BotCore 每 60 秒现读一次，直接改 Firestore 也生效）。
      聊天命令 `/cardsync on|off|status`（飞书私聊、App 打字都认，在 BotCore `handle_message` 最前面拦，不进模型、不出声），切换后写回 Firestore、重启后保持，回执同时报出 `ui_card_sync` 与 `lecture_media` 两个开关状态。**语义**：`ui_card_sync` 关 ＝ 根本不切段（回到「整段一个气泡、卡片一次推完」）。
    - **用户面多媒体讲课模式开关 `lecture_media`（2027-01-01 加，与 `ui_card_sync` 正交）**：Firestore `bots/{name}.lecture_media`（bool，**缺省 ＝ 开**），
      App 经 `cc.profile.set {lecture_media: bool}` 或聊天命令 `/lecture media|voice|status`（快捷别名 `/lon`、`/loff`、`/lstatus`，回执同报 `lecture_media` 与 `ui_card_sync` 状态，飞书与 App 均回文字、绝不进 TTS）切换，立刻更新 **LiveKit 参与者属性（Participant Attributes）** `cc.lecture_media`（`"1"`/`"0"`）并通知 BotCore 下一轮生效。`cc.caps` 仅宣告能力（`"lecture_mode"`），不承载运行时开关值。
      **语义**：`lecture_media` 关 ＝ 切段开关（`ui_card_sync`）照旧，只是不发媒体 `show` 卡，走双防线：① BotCore 在发往 worker 的本轮 `content` 前按语音轮 vs 文字轮区分注入约束（不改 `original_user_text` / 日志 / S1 召回，免重启生效）：语音轮要求纯口语讲课、不调 `lecture-show.py`、不发 `show` 卡、不口头说「弹了张图」（用户主动要文件/图片仍照常 `<send-file>`）；文字轮仅禁止 `lecture-show.py` 与 `show` 投屏卡，普通问答/代码/表格及用户明确要图或要文件照常输出，不要求纯口语；② `dispatch_ui` 与 `dispatch_send_files` 硬闸拦截全部 `template == "show"`（含超出单轮 8 张上限的卡）及其关联 `cc-file://` 附件，不误伤 `ask_form` / `confirm` / `bg_board` / `checklist` / `table` / 普通 `<send-file>`。
  - **动态讲课画板 `stage` 元数据与多端同步（2027-01-01 加，LiveKit 参与者属性 `cc.caps` 带 `"live_stage"`）**：
    - `BotCore._speak_segments`（及非分段降级路径）建 `show` 卡时即写入聊天影子 `row.ui["stage"]`（`app_chat_shadow.UI_KEYS` 新增 `"stage"`，持久化进 Firestore 并随 `cc.history` 原样返回）：
      `{deck, fid, idx, total, kind, title, section?, caption?, src?, table?, table_cut?}`；其中 `deck` ＝ 回合日志 id（同 `cc.reply.meta.log`）、`fid` ＝ 紧随此卡的讲解段 fid（建卡即绑定，不等 `au-<fid>` 合成完）、`idx`/`total` ＝ 1-based 节号与本轮总卡数、`table` ＝ 表格卡的全文结构（≤40 行 × 10 列、单格 ≤300 字，解决放大看 60 字截断）。
    - **64 KB 影子上限与 15 KiB RPC 回包保护（P0 硬预算降级）**：
      - 写入影子（`_clean_ui` 64,000 B 上限）或经 `cc.history` / `cc.line.get` 返回（LiveKit 15,360 B 硬限，单行按 14,000 B 预算截）时：若单行超预算，先截 `text`，仍超则优先裁掉 `stage.table` 并置 `stage["table_cut"] = true`（保住 `deck`/`fid`/`idx`/`total` 与卡片 `msgs` 本体）；若 `ui.msgs` 本体本身就超 14,000 B，则裁掉 `ui.msgs` 并置 `ui["ui_trimmed"] = true`（保留 `sid`/`kind`/`state`/`place`/`template`/`stage` 元数据与 markdown `text`，且在 `stage.table` 放得下时优先保留它，仍超再裁 `stage.table` 标 `table_cut = true`），绝不让单行超 15 KiB 卡死历史补拉。App 收到 `ui_trimmed: true`（不含 `msgs`）的行时，**不得用它覆盖本地已有的完整卡片**（仅本地缺卡时降级渲染 `text` / `stage`）。（超大表格全文改走 `cc.file.get` 字节流留作 P1 与 App 另行对齐。）
    - **文本流 topic `cc.ui` 的消息 `attributes`**（每张卡自带，非 LiveKit 参与者属性；老 App 忽略）同步附带 `cc.log`、`cc.fid`、`cc.stage_idx`、`cc.stage_total`，且 `app_ui.publish_card` 把 `log=deck` 记进卡片影子行。
    - 客户端（`agent-starter-swift` 的 `VoiceAgent/CloseCrab/CCAttachViews.swift` 升级动态画板）直接以 `cc.playback.state.fid` 为单一真相源投影当前幻灯片（`slide = deck.byFid(state.fid)`），无需独立翻页信号即实现 iPhone / Mac 多端音画同步；切下一节调 `cc.playback.skip {fid, scope:"section"}`，历史回看连播调 `cc.playback.replay {fid, queue:[...]}`。
  - 代码：`closecrab/ui/card_timing.py`（`Chain`：按顺序放步骤）、`BotCore._speak_segments`、
    `speak_queue._finish_cards`（每段结束都调；跳过时把同一条回复后面还在队列里的段标成跳过）。
- **一张卡的生命周期**：记行、推 `cc.ui`（`open` / `pending`）→ 用户在任一台设备提交 → `cc.ui.action` → 服务端校验 →
  **改同一行**（`ui.state` / `ui.msgs` 换成只读一行结论，新 `seq` ＋ `trev`，`oseq` 不变）、推 `cc.ui` 给所有 App
  （另一台设备同步变只读）→ 那句人话作为用户的一行（`cca-` 前缀，影子 side=user）用 `lk.transcription` 发给所有 App →
  交给 bot 开一轮。确认卡 5 分钟没点 ⇒ 服务端到点把那一行改成 `expired` 再推一次。

**action 的名字和来源组件**（服务端只认这几对，别的一律 `bad_action`）：

| 卡 | `action.name` | `sourceComponentId` | `context` |
|---|---|---|---|
| ask_form | `ask_submit` | `submit` | `choice`（选项值数组，`o1`…`oN`）或 `value`（slider 数 / datetime ISO 字符串），可带 `note`（补充） |
| ask_form | `ask_skip` | `skip` | `{}` |
| confirm | `confirm_approve` | `approve` | `{"ticket": "t_…"}` |
| confirm | `confirm_cancel` | `cancel` | `{"ticket": "t_…"}` |

| ui_card · bg_board | `bg_report`（看日报） | `rep_<行号>` | `{"agent": <行号>}` |
| ui_card · lesson | `lesson_next`（下一节） | `next` | `{}` |
| ui_card · lesson | `lesson_replay`（重听） | `replay` | `{}` |
| ui_card · lesson | `lesson_ask`（追问…→ 发送） | `ask_send` | `{"q": "问题"}` |
| ui_card · checklist | `list_submit`（提交） | `submit` | `{"i1": true, "i2": false, …}`（每项一个布尔） |
| ui_card · table | `table_pick`（表下的按钮） | `act_<序号>`（0 / 1） | `{"i": <序号>}` |

`context` 都是卡片里写好的绑定（`{"@path": "/choice"}` 等），**渲染器点击时自己求值**，App 不用拼。
场景卡里 `Modal` 的弹出按钮（bg_board「详情」、lesson「追问…」）的 action 是**本地纯函数** `functionCall`（Basic 清单的 `not`），
渲染器求值即丢、**不回传**；开关都在 App 本地。

**例子**（`cc.ui.action` 入参，多选卡提交）：

```json
{"message": {"version": "1.0", "action": {
  "name": "ask_submit", "surfaceId": "ccui_3f2a9c1d5e7b8a04", "sourceComponentId": "submit",
  "timestamp": "2026-12-29T03:24:32.417Z",
  "context": {"choice": ["o1", "o3"], "note": "先别动锁屏那块"}}}}
```

回包 `{"ok": true, "result": "sent_to_model", "sid": "ccui_3f2a9c1d5e7b8a04", "line": "cck-19b6a1f0c2d-1a2b3c4d"}`；
bot 收到的是「先做升级版选项卡；先做后台助手看板；补充：先别动锁屏那块」＋ 一行结构化附注。

**`cc.history` 里的卡片行**（节选；`msgs` 就是 `cc.ui` 正文）：

```json
{"id": "cck-19b6a1f0c2d-1a2b3c4d", "ts": 1767000000.123, "side": "bot", "source": "app",
 "text": "❓ 这周先做哪几个？（可多选，1–2 个）\n1. 选项卡 — 先做升级版选项卡（推荐）\n…", "voice_ref": "",
 "seq": 1767000000500, "oseq": 1767000000123, "trev": 1767000000500, "rrev": 0,
 "ui": {"v": 1, "sid": "ccui_3f2a9c1d5e7b8a04", "kind": "ask_form", "state": "answered", "place": "inline",
        "msgs": [{"version": "1.0", "deleteSurface": {"surfaceId": "ccui_3f2a9c1d5e7b8a04"}},
                 {"version": "1.0", "createSurface": {"surfaceId": "ccui_3f2a9c1d5e7b8a04", "…": "…"}}]}}
```

**确认卡的安全**：票据 128 位随机、只存服务端、绑定这张卡和 kind、单次有效、5 分钟过期；回传的票据跟卡上发出去的
对不上（伪造 / 串卡）⇒ `bad_ticket`；点过的再点 ⇒ `already_used`；过期 ⇒ `expired`；手势不能确认。
**放行只是告诉 bot「用户确认了」，服务端不执行任何动作**；执行侧想硬校验用 `scripts/ui-ticket-check.py`（放行即作废）。
票据在影子行里只出现在 `ui.msgs` 的按钮 `context` 里（App 点按钮要回传它）；卡片处理完后的快照不再带按钮和票据。

### 5g-2. 场景卡 `<ui-card>`（12-29 第二批：bg_board / lesson / checklist；第三批：table；讲课投屏：show）

bot 写 `<ui-card>{"template": "<名字>", "data": {…}}</ui-card>`；**组件树、按钮、动作名全由服务端模板拼**（`closecrab/ui/cards.py`），
模型只填 `data`，服务端只认列出的字段、截断超长、丢掉类型不对的。模板不在白名单的整张丢掉、写日志。卡片走同一套
`cc.ui` / `cc.ui.action` / 影子行，`cc.kind = ui_card`，`cc.place = inline`，另带 `cc.template`。

| 模板 | 场景 | 用到的 Basic 组件 | `data` | 回传后 bot 收到 | 卡片状态 |
|---|---|---|---|---|---|
| `bg_board` | 后台助手看板（方案 §5.1） | `Tabs`（在跑 / 已收官）、`Column` ＋ `Divider`、`Modal`（详情 ＝ 未决事项）、`Button` | `agents[≤12]: {name, area, round, version, private, status: running\|done, last, pending[≤8]}`，`title`、`updated` | 「[卡片] 看日报：<名字>」 | 一直 `open` |
| `lesson` | 讲课卡（§5.4） | `Image`（配图）、`Video`（动画）、`AudioPlayer`（录音）、`Modal` ＋ `TextField`（追问） | `no, total, title, thread（主线）, image, video, poster, audio, image_alt, audio_desc` | 「[卡片] 下一节」/「[卡片] 重听第 3 节《…》」/「[讲课追问] 第 3 节《…》：问题」 | 下一节 ⇒ `advanced`（没按钮、媒体还能放）；追问 ⇒ 仍 `open`、卡上显示「已追问 N 次」并清空输入框 |
| `checklist` | 购物清单 / 待办（§5.6） | `CheckBox`（每项一个）、`Column`、`Button` | `title, done_word（如「已买」）, submit, items[≤20]: 字 或 {label, checked}` | 「购物清单已买：牛奶、鸡蛋」（附注里有没勾的） | 提交 ⇒ `submitted`（只读 ✅/⬜） |
| `table` | 报告和对比表（§5.5） | `Column`（网格）＋ 每行一个 `Row`、每格一个 `Text`（`weight: 1` 等宽，表头加粗）、`Divider`、`Button`（≤2） | `title, columns[], rows[][], highlight_row（推荐行：1 起的行号，或首格文字）, note, actions[≤2]: 字 或 {label, reply, primary}`。卡上最多 **12 行 × 6 列**，超了截断并在表下注明「共 N 行 × M 列，卡上只显示前 12 行 × 6 列，完整表见文字版」；文字版（飞书 / 影子行 `text`）是 markdown 表格，最多 40 行 × 10 列 | 「[卡片] <reply，没写就是 label>」（如「[卡片] 按 B 往下做」） | 点按钮 ⇒ `picked`（按钮换成「已选：…」） |
| `show` | 讲课投屏：讲到哪弹哪张图 / 表 / 动画（§5g-3） | `Image` 或 `Video` 或表格网格（同 `table`）、`Text`（标题 / 节名 / 图注）、`Modal`（「放大看」：同一个元素再画一份，图用 `largeFeature`） | `kind: image\|video\|table, title, caption, section`；image / video 另有 `src`（**只收 `cc-file://<att id>`**）；table 另有 `columns, rows, note`（单元格 ≤ 60 字）；可缺 `audio`（**只收 `cc-file://`**，这一节的讲解录音，正常由服务端合成完补进来）＋ `audio_desc`（播放器说明，缺省用 title），有就多画一个 `AudioPlayer` | 没有回传（「放大看」是本地 Modal） | 一直 `open` |

**布局与按钮约定**（12-29 第三轮）：
- 模板**不用会自带滚动的容器**：官方 Swift 渲染器的竖向 `List` 是 `ScrollView ＋ LazyVStack`，嵌在聊天行里会吞掉滚轮、可能塌高，
  所以一律 `Column`（行间夹 `Divider`）。`Tabs` 的页签条本身是横向 `ScrollView`（只包页签按钮，内容区不滚），这是官方实现，保留。
- **同一行的按钮都是 `Button`，主次只靠 `variant`**：主按钮 `primary`，其余不写（＝ `default`），**不用 `borderless`**。
  `Modal` 的入口也是一个同样的 `Button`（action 是上面说的本地 `functionCall`）。ask_form 的「跳过」也从 `borderless` 改成了 default。
- **没有主题字段**：A2UI v1.0 删掉了 `createSurface.theme` 和 `primaryColor`（官方 v1.0 Evolution Guide），服务端的消息里不带任何颜色 / 字体，
  样式只能由 App 外壳定（Swift 渲染器的公开入口是 `.a2uiButtonStyle(...)` 等环境修饰符）。

**媒体 URL**（`image` / `video` / `poster` / `audio`）：只收 `https`、默认端口、无账号，域名在白名单里
（`upload.wikimedia.org`、`commons.wikimedia.org`、`config/global.cc_pages_url` 的域名），扩展名对得上
（图 png/jpg/jpeg/gif/webp；视频 mp4/mov/m4v；音频 mp3 —— 官方 Swift 渲染器走 AVFoundation，webm / ogg 放不了）。
不合格的那一块画成文字「（媒体不可用）」，URL 不下发。飞书只收正文（12-29 18:31 起不再补文字版；`text_version` 只用于影子行 `text` 和 App 降级），TTS 不念卡片。
（`show` 不走这条：它的媒体**只**收 `cc-file://`，任何 https 都当不合格，见 §5g-3。）

### 5g-3. 讲课投屏 `show` ＋ `cc-file://`（12-29）

jarvis 语音讲书时，讲到某张图 / 表 / 动画，跑 `scripts/lecture-show.py <书.html> <元素 id>`（`--list` 列出可投的元素），
把输出的两段原样贴进回复：

```
<send-file id="ls<24 位 hex>" caption="图 3 · 一、先算账">/home/…/.cache/closecrab/lecture-show/fig-at-cost.<hash>.png</send-file>
<ui-card>{"template":"show","data":{"kind":"image","title":"图 3 · 一、先算账","caption":"先看灰线…","section":"…","src":"cc-file://ls<同一个 id>"}}</ui-card>
```

- **书是机密内容，媒体只走私有通道**：图 / 动画由 `<send-file>` 走 §5c 那条字节流推给 App（不经 GCS、不生成任何 URL），
  卡片用 `cc-file://<att id>` 引用**同一份附件**。`<send-file>` 新加可缺属性 **`id`**（`[0-9a-zA-Z_-]{1,64}`）：指定附件 id，
  服务端用它登记进附件仓库（`app_files.import_file(att_id=…)`），所以卡片和附件对得上；不合法的 id 忽略、照常发。
  工具用内容哈希当 id ⇒ 同一张图再投一次不重拷，只是再发一行。
- 表格不出文件，只有 `<ui-card>`（data 里直接是 columns ＋ rows，超过 12 × 6 截断并在 `note` 里写明）。
- 截图用 playwright 自带的无头 Chromium（不碰桌面 Chrome），页面里非 `file:` / `data:` 的请求一律拦掉；产物在 `~/.cache/closecrab/lecture-show/`（0700）。

**App 侧（⏳ 待接，见 `a2ui-app-handoff.md` §13）**：官方渲染器 0.14.0 的 `BasicCatalog.sanitizeMediaURL` 只放行 `http(s)` / `data:` / 相对路径，
`cc-file://` 会画成占位图标。App 要把 `Image` / `Video` / `AudioPlayer` 的 `cc-file://<id>` 解析到 `CCFileStore` 的本地文件（没有就 `cc.file.get {id, variant:"full"}` 取）。

**兜底**：同一条回复里的 `<send-file>` 无论如何都会把图 / 动画作为普通附件发进聊天（`ccf-` 行 ＋ `cc.line.atts` ＋ 缩略图），
App 不认 `cc-file://` 时卡上那块是占位，但附件气泡照样看得到；被 `show` 卡片引用的 `<send-file id="…">` 成功时全端不印「📎 已发到 App：名」（校验失败或未接 App 仍保留「⚠️ 没发 …」）；没接 App 的通道（飞书）只收正文（12-29 18:31 起不补卡片文字版）。

**分段发**（12-29 晚，§5g「讲课投屏分段」）：模型把这两段贴在**讲这张图的那段话之前**（21:34 起；system prompt 已要求），
一张卡 ＝ 一节的开头；前一节播完时附件行 `ccf-` 和 `cc.ui` 前后脚到，接着是这一节的文字；附件文件早就在仓库里，卡片到了 `cc.file.get` 立刻取得到。
这一节合成完，卡片原地更新、多一个 `AudioPlayer`（`cc-file://au-<fid>`，这一节的讲解录音），见 §5g「一张卡 ＝ 一节的开头」。
工具输出的图注（12-29 晚修）：表格图注只取一句（有 `<caption>` 用它的第一句，没有就取表格前紧挨着的那一句），≤ 60 字，去掉 `[I…]` / `[P…]` 引用编号；
标题里的节名去掉 `h2` / `h3` 里的徽章 span（`badge` / `tag` / `num` …），不再出现「为什么为什么要投机解码」。

## 5h. 本地一键版：签票服务的发现接口（`infra/native-token/token_server.py` 本地模式，2027-01-01）

`scripts/local-stack.sh` 在用户自己的 Mac 上起一整套（SFU ＋ Firestore 模拟器 ＋ 签票服务 ＋ 一个 bot）。
房间里的 RPC / 属性 / 数据流跟线上**完全一样**，差别只在 App 怎么找到它、怎么取票：

| 接口 | 鉴权 | 用途 |
|---|---|---|
| `GET http://127.0.0.1:17880/api/local/info` | 无（只回不敏感字段） | App 探测本机有没有一套在跑；回 `name` / `room` / `display_name` / `avatar` / `registered` / `online` / `ready` / `wsUrl` / `tokenBaseUrl` / `secretFile` |
| `GET /api/rooms`、`POST /api/token?room=` | HMAC，同线上（`X-CC-Ts` ＋ `X-CC-Sig`）；**不要** `X-CC-Entry` | 跟线上同一份代码、同样的返回 |

共享密钥是 `local-stack.sh` 随机生成的，存在 `secretFile`（`~/.closecrab-local/<名字>/native_secret`，0600）。
完整对接说明（含 Mac 沙箱读文件的做法）见 [`docs/local-mac-stack.md`](local-mac-stack.md)「给 App 的接口」。
客户端：⏳ 待接（Mac 版 App，tommy）。

## 5i. 取票：按设备签发（签票服务 `infra/native-token/token_server.py`，2027-01-01）

**取票接口**（线上 `https://live.higcp.com/native/api/...`，本地一键版见 §5h）：

| 接口 | scope（签名串第一段） | 返回 |
|---|---|---|
| `POST /api/token?room=<房间>`，body `{}` | 房间名 | `{serverUrl, roomName, participantName, participantToken}` |
| `GET /api/rooms` | 字面量 `rooms` | `{rooms:[…], at}`（每项见 §5f） |

**以前**：所有设备共用一把密钥，`X-CC-Ts` ＋ `X-CC-Sig = hex(HMAC-SHA256(共享密钥, "<scope>:<ts>"))`。服务端分不出是哪台设备，也没法单独吊销。
**现在**：每台设备一把自己的密钥，多发一个头、签名串带上设备 id。**旧签法过渡期照常可用**（服务端日志每次记一条 legacy），
所有设备换完之后服务端会关掉它。

### 请求头（新签法）

| 头 | 值 |
|---|---|
| `X-CC-Device` | 设备 id，`[A-Za-z0-9_-]{1,64}`，如 `d_3fa9c2e1` |
| `X-CC-Ts` | Unix 秒（整数字符串），跟服务端差 ±300 秒以内 |
| `X-CC-Sig` | `hex(HMAC-SHA256(key = 设备密钥串的 UTF-8 字节, msg = "<scope>:<ts>:<设备 id>"))`，**小写**十六进制 |

- 密钥是 64 位十六进制字符串，**直接拿这个字符串的 UTF-8 字节当 HMAC key**（不要先 hex 解码成 32 字节）—— 跟旧签法一样。
- 例：房间 `jarvis`、ts `1767225600`、设备 `d_3fa9c2e1` ⇒ msg = `jarvis:1767225600:d_3fa9c2e1`；取房间列表时 msg = `rooms:1767225600:d_3fa9c2e1`。
- `X-CC-Entry` 由线上 Caddy 打，App 不用管。

### 错误码（App 要区分处理，文案是中文可直接显示）

| 状态 | 含义 | App 该怎么做 |
|---|---|---|
| 401 | 缺头 / 时间戳不是数字 / 超出 ±300 秒 | 提示检查设备时钟 |
| 403 `签名不匹配` | 密钥不对 | 提示重新配对，**不要自动重试** |
| 403 `设备未登记：…` / `设备已停用：…` | 设备被删 / 被停用 | 明确提示「这台设备已停用，请重新配对」，**不要自动重试** |
| 403 `该设备无权进入房间：…` | 该设备有房间白名单，这个房间不在里面 | 提示无权限（`/api/rooms` 本来就只列它能进的房间） |
| 403 `旧的共享密钥取票已停用…` | 服务端关了旧签法，而 App 还在用 | 引导去配对设备 |
| 400 `X-CC-Device 格式不对` | 设备 id 里有非法字符 | 配对时就该校验掉 |
| 503 `设备表未配置…` | 服务端还没上设备表 | 过渡期可退回旧签法重试一次 |

### 签出的 token

- identity 仍是 `voice_assistant_user_<小写 UUID>`，跟以前一样（bot 侧只认这个形状，没改）。
- 多一个参与者属性 `cc.device_id = <设备 id>`（JWT 顶层 `attributes`）。App 不要覆盖这个键（App 有 `canUpdateOwnMetadata`，技术上能改，
  所以服务端以自己的签票日志为准）。旧签法签出的票不带它。
- 有效期 15 分钟（`TOKEN_TTL`），只在进房时校验：**设备被停用后，已连着的会话不断**，下次进房 / 断线重连时取票才 403。
  服务端要立刻踢人另有管理命令（`token_server.py kick <设备 id>`，见 `infra/lk-hk/README.md`「按设备签发」）。

### 密钥从哪来、怎么存（App 端 —— iPhone 和 Mac 两端都要做）

1. **登记**（服务端，Chris 在 cc-tw 上）：`python3 scripts/native-devices.py add --note "Chris iPhone"` → 得到设备 id；
   `python3 scripts/native-devices.py show-secret <设备 id>` 打印三行：`device:` / `secret:` / `pair:`，
   其中 `pair:` 是配对链接 `closecrab://pair?device=<设备 id>&secret=<64 位 hex>`。**密钥不经飞书 / 聊天记录传**，只在终端显示。
2. **装进 App**（2027-01-01 22:00 起）：**iPhone 只用 App 设置里的「扫码配对」**——App 自己调摄像头扫
   `pair:` 那一串的二维码（终端里 `qrencode -t ansiutf8 '<pair 链接>'`），只在扫码器内部解析；
   **不再经系统相机 / URL scheme 跳转接收密钥**（自定义 scheme 任何 App 都能登记，有被截走的风险），
   App 收到 `closecrab://pair...` 链接一律不存密钥、提示改用扫码。Mac 用手填设备 id ＋ 密钥两个框（在本机跑 show-secret）。
   落盘前校验：设备 id 匹配 `^[A-Za-z0-9_-]{1,64}$`，密钥匹配 `^[0-9a-f]{64}$`。
3. **存储**：密钥存 Keychain，`kSecAttrAccessible = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly`（**ThisDeviceOnly**：
   不进 iCloud 钥匙串、不随备份迁到别的设备 —— 一台设备一把的前提）；`kSecAttrSynchronizable` 不设 / 设 false。
   设备 id 不是秘密，可放 UserDefaults（也可一起放 Keychain）。现有那把共享密钥的 Keychain 项目前是 `AfterFirstUnlock`，
   过渡期保留不动，配对成功后可以删掉。
4. **签名**（`CCEndpoint.signedHeaders`）：有设备 id ＋ 密钥 ⇒ 发 `X-CC-Device`，签 `"<scope>:<ts>:<设备 id>"`；
   没配对 ⇒ 照旧签（过渡期兼容，服务端关旧路径后会回 403「旧的共享密钥取票已停用」）。`/api/token` 和 `/api/rooms` 两处都改。
5. **错误处理**：按上面错误码表；403 停用 / 未登记 / 签名不匹配时停在「请重新配对」，别循环重试（Cloud Armor 按 IP 限速每分钟 300 次）。
6. **轮换**：服务端 `rotate <设备 id>` 后新旧两把都认；App 重新配对（用 `show-secret` 出的新链接覆盖 Keychain 里那把）即可，
   App 端不用知道有两把。服务端在日志里看到这台设备 `key=0`（新那把）后再删旧的。
7. **本地一键版（§5h）不变**：本机套件不启用设备表，继续用 `secretFile` 里的共享密钥、旧签法；别给本地模式发 `X-CC-Device`
   （会回 503「设备表未配置」）。

客户端：⏳ 待接（tommy，iPhone ＋ Mac）。

## 接口总表（由正本生成）

<!-- BEGIN GENERATED: contract-index（scripts/contract-doc.py 生成，别手改） -->

**契约版本 `1.0`**（正本：`contracts/app-livekit.v1.json`，发布 2027-01-02）。下面这张总表由正本生成；字段后面带 `?` ＝ 可缺，括号里是 caps / 引入日期。「引入」一栏是 `契约版本 / 实际上线日期`（v1.0 把契约化之前已经上线的接口一次收进来）。

### 总表 · RPC

| 方法 | 方向 | 引入 | 客户端 | 鉴权 | 入参 | 回包 | 错误码 |
|---|---|---|---|---|---|---|---|
| `cc.playback.pause` | App → 服务端 | 1.0 | ✅ | none | `fid?`: string<br>`reason?`: `"ptt"` (2026-12-22) | `ok`: boolean<br>`error?`: string | — |
| `cc.playback.resume` | App → 服务端 | 1.0 | ✅ | none | `fid?`: string<br>`reason?`: `"ptt"` (2026-12-22) | `ok`: boolean<br>`error?`: string | — |
| `cc.playback.stop` | App → 服务端 | 1.0 | ✅ | none | — | `ok`: boolean<br>`error?`: string | — |
| `cc.playback.skip` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | none | `fid?`: string<br>`scope?`: `"turn"` \| `"section"` (caps:live_stage, 2027-01-01) | `ok`: boolean<br>`error?`: string | — |
| `cc.playback.replay` | App → 服务端 | 1.0 | ✅ | none | `fid?`: string<br>`queue?`: string[] (caps:live_stage, 2027-01-01) | `ok`: boolean<br>`error?`: string | — |
| `cc.playback.seek` | App → 服务端 | 1.0 | ✅ | none | `delta?`: number<br>`sec?`: number (2026-12-15) | `ok`: boolean<br>`error?`: string | — |
| `cc.playback.state` | App → 服务端 | 1.0 / 2026-12-15 | ✅ | none | — | `ok`: boolean<br>`state`: object<br>`now`: integer | — |
| `cc.playback.progress` | App → 服务端 | 1.0 | ✅ | none | — | `ok`: boolean<br>`active`: boolean<br>`paused?`: boolean<br>`played?`: number<br>`total?`: number \| null<br>`fid?`: string<br>`queued`: integer (2026-12-14) | — |
| `cc.history` | App → 服务端 | 1.0 / 2026-12-10 | ✅ | none | `since_seq?`: integer<br>`limit?`: integer<br>`mode?`: `"latest"` (caps:pipeline2)<br>`before_oseq?`: integer<br>`before_id?`: string | `ok`: boolean<br>`lines`: shadow_line[]<br>`more`: boolean<br>`last_seq?`: integer<br>`head_seq`: integer<br>`oldest_oseq?`: integer<br>`oldest_id?`: string<br>`error?`: string | — |
| `cc.line.cancel` | App → 服务端 | 1.0 / 2026-12-17 | ✅ | app_only | `id`: string | `ok`: boolean<br>`status?`: `"cancelled"` \| `"running"` \| `"done"` \| `"unknown"` | `bad_request`<br>caps:`cancel` |
| `cc.line.resubmit` | App → 服务端 | 1.0 / 2026-12-17 | ✅ | app_only | `id`: string | `ok`: boolean<br>`status?`: `"resubmitted"` \| `"queued"` \| `"running"` \| `"done"` \| `"unknown"` | `bad_request`, `not_ready`<br>caps:`resubmit` |
| `cc.turn.stop` | App → 服务端 | 1.0 / 2026-12-17 | ✅ | app_only | `log?`: string | `ok`: boolean<br>`stopped?`: boolean | `bad_request`, `not_ready`, `timeout`, `failed`<br>caps:`stop` |
| `cc.loc` | App → 服务端 | 1.0 / 2026-12-23 | ⏳ | app_only | `name`: string<br>`tz`: string | `ok`: boolean | `bad_request` |
| `cc.diag.upload` | 服务端 → App | 1.0 / 2026-12-24 | ⏳ | none | `minutes`: integer | `ok`: boolean<br>`bytes?`: integer | — |
| `cc.line.get` | App → 服务端 | 1.0 / 2026-12-16 | ⏳ | none | `id`: string | `ok`: boolean<br>`status?`: `"pending"` \| `"line"` \| `"unknown"` \| `"gone"`<br>`line?`: object | `bad_request`<br>caps:`pipeline2` |
| `cc.audio` | App → 服务端 | 1.0 / 2026-12-10 | ✅ | none | `kind`: `"voice"` \| `"reply"`<br>`ref`: string | `ok`: boolean<br>`kind?`: string<br>`ref?`: string<br>`mime?`: string<br>`bytes?`: integer<br>`can_regen?`: boolean (2026-12-16) | `expired`, `not_synthesized`, `bad_request` |
| `cc.audio.regen` | App → 服务端 | 1.0 / 2026-12-16 | ✅ | none | `kind`: `"reply"`<br>`ref`: string | `ok`: boolean<br>`kind?`: string<br>`ref?`: string<br>`pending?`: boolean<br>`mime?`: string<br>`bytes?`: integer | `expired`, `bad_request` |
| `cc.reply.got` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | app_only | `fid?`: string<br>`fids?`: string[] (2026-12-15)<br>`sync?`: boolean (2026-12-15) | `ok`: boolean | `bad_request` |
| `cc.reply.done` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | app_only | `fid`: string | `ok`: boolean | `bad_request` |
| `cc.turn.steps` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | none | `log`: string<br>`since?`: integer | `ok`: boolean<br>`log`: string<br>`src?`: `"mem"` \| `"db"`<br>`status?`: `"running"` \| `"done"` \| `"error"` \| `"interrupted"`<br>`total?`: integer<br>`steps?`: string[]<br>`more?`: boolean<br>`next?`: integer<br>`started?`: any<br>`duration?`: number<br>`ctx_pct?`: integer<br>`turn_no?`: integer<br>`worker?`: string<br>`model?`: string<br>`task?`: string<br>`title?`: string<br>`omitted?`: any<br>`subs?`: string[]<br>`spawns?`: object[] | `not_found`, `bad_request` |
| `cc.turn.step.detail` | App → 服务端 | 1.0 / 2026-12-15 | ✅ | none | `log`: string<br>`n`: integer<br>`r?`: integer<br>`off?`: integer | `ok`: boolean<br>`log?`: string<br>`n?`: integer<br>`line?`: string<br>`src?`: string<br>`full?`: boolean<br>`has_out?`: boolean<br>`cmd_len?`: integer<br>`out_len?`: integer<br>`off?`: integer<br>`next?`: integer<br>`more?`: boolean<br>`cmd_part?`: string<br>`out_part?`: string<br>`tool?`: string<br>`pending?`: boolean<br>`lines?`: any<br>`omitted?`: any<br>`err?`: any<br>`note?`: string | `not_found`, `bad_index`, `not_tool`, `bad_request` |
| `cc.post` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | app_only | `cid`: string<br>`text?`: string<br>`atts`: string[]<br>`quote?`: object (caps:quote, 2026-12-15) | `ok`: boolean<br>`id?`: string<br>`oseq?`: integer (caps:pipeline2, 2026-12-16)<br>`trev?`: integer (2026-12-16)<br>`ts?`: number (2026-12-16)<br>`state?`: string (2026-12-16)<br>`ids?`: string[] | `missing`, `too_many`, `not_ready`, `bad_request` |
| `cc.file.get` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | none | `id`: string<br>`variant`: `"thumb"` \| `"full"` | `ok`: boolean<br>`id?`: string<br>`variant?`: string<br>`mime?`: string<br>`bytes?`: integer | `expired`, `bad_request` |
| `cc.react` | App → 服务端 | 1.0 / 2026-12-16 | ✅ | app_only | `v`: `1`<br>`id`: string<br>`emoji`: string<br>`on?`: boolean | `ok`: boolean<br>`id?`: string<br>`reactions?`: object<br>`rrev?`: integer | `bad_request`, `not_found`, `not_bot`, `not_ready`<br>caps:`react` |
| `cc.attention` | App → 服务端 | 1.0 / 2026-12-19 | ✅ | app_only | — | `ok`: boolean<br>`t?`: integer | `not_app` |
| `cc.profile.set` | App → 服务端 | 1.0 / 2026-12-20 | ✅ | app_only | `v`: `1`<br>`avatar?`: string \| null<br>`display_name?`: string \| null<br>`voice?`: string \| null (caps:voice, 2026-12-31)<br>`lecture_media?`: boolean (caps:lecture_mode, 2027-01-01)<br>`if_unset?`: boolean | `ok`: boolean<br>`applied?`: boolean<br>`profile?`: object | `bad_request`, `not_app`, `not_ready` |
| `cc.ui.action` | App → 服务端 | 1.0 / 2026-12-29 | ⏳ | none | `message`: object<br>`gesture?`: `"nod"` \| `"shake"` \| `"wobble"` | `ok`: boolean<br>`result`: `"sent_to_model"` \| `"logged"` \| `"ignored"` \| `"rejected"`<br>`sid?`: string<br>`line?`: string<br>`reason?`: `"duplicate"` \| `"bad_request"` \| `"bad_version"` \| `"unknown_surface"` \| `"already_answered"` \| `"bad_action"` \| `"bad_value"` \| `"gesture_not_allowed"` \| `"bad_ticket"` \| `"unknown_ticket"` \| `"wrong_surface"` \| `"expired"` \| `"already_used"` \| `"failed"`<br>`detail?`: string | —<br>caps:`a2ui` |

### 总表 · 参与者属性

| 键 | 谁写 | 编码 | 引入 | 客户端 | 内容 |
|---|---|---|---|---|---|
| `cc.bot.state` | server | json | 1.0 | ✅ | bot 在忙什么（任务 / 步骤 / 耗时 / wait / opts / optl / log / tasks[] / title）；字段表见 docs/bot-state-protocol.md |
| `cc.status` | server | json | 1.0 / 2026-12-13 | ✅ | `busy`: boolean<br>`started_at`: number \| null<br>`ctx_pct`: integer<br>`turns`: integer<br>`worker`: string<br>`model`: string |
| `cc.caps` | server | json | 1.0 / 2026-12-15 | ✅ | 服务端能力（JSON 字符串数组，取值见 caps） |
| `cc.boot` | server | string | 1.0 / 2026-12-30 | ⏳ | 启动批次号（进程启动毫秒时刻）；变了 ＝ 服务端重启过 |
| `cc.contract_version` | server | string | 1.0 / 2027-01-02 | ⏳ | 本契约版本号（如 "1.0"），跟 cc.caps 同一次写；缺这个键 ＝ 契约化之前的老服务端 |
| `cc.lecture_media` | server | string | 1.0 / 2027-01-01 | ⏳ | `1` \| `0` |
| `cc.attention` | server | json | 1.0 / 2026-12-19 | ✅ | `t`: integer |
| `cc.device_id` | token_server | string | 1.0 / 2027-01-01 | — | 签票服务写进 JWT 顶层 attributes 的设备 id；App 不要覆盖；旧签法签出的票不带 |
| `lk.agent.state` | voice_agent | string | 1.0 | ✅ | `listening` \| `thinking` \| `speaking` |

### 总表 · 数据消息

| topic | 发给谁 | reliable | 引入 | 客户端 | 载荷 |
|---|---|---|---|---|---|
| `cc.bot.step` | all | 否 | 1.0 | ✅ | `v`: integer<br>`sub?`: string<br>`lines`: string[]<br>`log?`: string (2026-12-14)<br>`n?`: integer (2026-12-14)<br>`spawn?`: any (2026-12-14) |
| `cc.reply.meta` | all | 是 | 1.0 / 2026-12-14 | ✅ | `v`: `1`<br>`fid`: string<br>`queued`: boolean<br>`log?`: string |
| `cc.reply.turn` | all | 是 | 1.0 / 2026-12-14 | ✅ | `v`: `1`<br>`fid`: string<br>`seq`: integer<br>`mode`: `"local"` \| `"live"` \| `"none"` \| `"skip"`<br>`paused?`: boolean |
| `cc.playback.state` | all | 是 | 1.0 / 2026-12-15 | ✅ | `v`: `1`<br>`ver`: integer<br>`now`: integer<br>`fid`: string<br>`seq`: integer<br>`st`: `"playing"` \| `"paused"` \| `"idle"`<br>`pos`: number<br>`at`: integer<br>`dur`: number \| null<br>`mode`: `"local"` \| `"live"` \| `""`<br>`hold`: boolean<br>`q`: string[]<br>`queued`: integer<br>`pause_by`: `""` \| `"ptt"` \| `"manual"` (2026-12-22)<br>`shelved`: object (2026-12-22)<br>`op`: `"start"` \| `"pause"` \| `"resume"` \| `"seek"` \| `"end"` \| `"hold"` \| `"pause_by"` \| `"shelve"` \| `"unshelve"` \| `"queue"` \| `"reanchor"` \| `"dur"` (2026-12-27) |
| `cc.line.state` | all | 是 | 1.0 / 2026-12-17 | ✅ | `v`: `1`<br>`id`: string<br>`state`: `"received"` \| `"queued"` \| `"submitted"` \| `"cancelled"`<br>`trev`: integer |
| `cc.reply.stop` | all | 是 | 1.0 / 2026-12-14 | ✅ | `v`: `1`<br>`seq`: integer |
| `cc.voice.transcript` | sender | 是 | 1.0 / 2026-12-07 | ✅ | `id`: string<br>`status`: `"ok"` \| `"no_voice"` \| `"failed"`<br>`text`: string |
| `cc.file.ack` | sender | 是 | 1.0 / 2026-12-14 | ✅ | `v`: `1`<br>`id`: string<br>`status`: `"ok"` \| `"too_big"` \| `"bad_sender"` \| `"failed"`<br>`size?`: integer |
| `cc.line.atts` | all_or_others | 是 | 1.0 / 2026-12-14 | ✅ | `v`: `1`<br>`id`: string<br>`atts`: types.att[] |
| `cc.line.quote` | others | 是 | 1.0 / 2026-12-15 | ✅ | `v`: `1`<br>`id`: string<br>`quote`: object |
| `cc.line.react` | all | 是 | 1.0 / 2026-12-16 | ✅ | `v`: `1`<br>`id`: string<br>`reactions`: object<br>`rrev?`: integer<br>`by?`: `"bot"`<br>`hint?`: string |

### 总表 · 文本流

| topic | 方向 | 引入 | 客户端 | attributes |
|---|---|---|---|---|
| `lk.chat` | App → 服务端 | 1.0 / 2026-10-05 | ✅ | `cc.gesture?`: `"nod"` \| `"shake"` \| `"wobble"` (2026-12-22)<br>`cc.optl?`: string (2026-12-22) |
| `lk.transcription` | 服务端 → App | 1.0 / 2026-12-07 | ✅ | `lk.segment_id`: string<br>`lk.transcription_final`: `"true"`<br>`cc.oseq?`: string (caps:pipeline2)<br>`cc.trev?`: string<br>`cc.rrev?`: string<br>`cc.ts?`: string<br>`cc.log?`: string<br>`cc.state?`: string<br>`cc.source?`: `"app"` \| `"voice"` \| `"feishu"` \| `"inbox"` (2027-01-01)<br>`cc.spoken?`: `"1"` \| `"0"` (2027-01-01) |
| `cc.ui` | 服务端 → App | 1.0 / 2026-12-29 | ⏳ | `lk.segment_id`: string<br>`cc.oseq?`: string (caps:pipeline2)<br>`cc.trev?`: string<br>`cc.rrev?`: string<br>`cc.ts?`: string<br>`cc.log?`: string<br>`cc.state`: string<br>`cc.source?`: `"app"` \| `"voice"` \| `"feishu"` \| `"inbox"` (2027-01-01)<br>`cc.spoken?`: `"1"` \| `"0"` (2027-01-01)<br>`cc.sid`: string<br>`cc.kind`: `"ask_form"` \| `"confirm"` \| `"ui_card"`<br>`cc.place`: `"inline"` \| `"sheet"`<br>`cc.template?`: `"bg_board"` \| `"lesson"` \| `"checklist"` \| `"table"` \| `"show"`<br>`cc.fid?`: string (caps:live_stage, 2027-01-01)<br>`cc.stage_idx?`: string (caps:live_stage, 2027-01-01)<br>`cc.stage_total?`: string (caps:live_stage, 2027-01-01) |

### 总表 · 字节流

| topic | 方向 | 引入 | 客户端 | attributes |
|---|---|---|---|---|
| `cc.voice` | App → 服务端 | 1.0 / 2026-12-07 | ✅ | `cc.quote?`: string (caps:quote, 2026-12-15)<br>`cc.atts?`: string (caps:voiceatts, 2026-12-21)<br>`cc.text?`: string (caps:voiceatts, 2026-12-21)<br>`cc.extmic?`: `"1"` (2026-12-22) |
| `cc.file.up` | App → 服务端 | 1.0 / 2026-12-14 | ✅ | `kind?`: `"image"` \| `"file"`<br>`w?`: string (服务端不读)<br>`h?`: string (服务端不读)<br>`orig?`: `"0"` \| `"1"` (服务端不读) |
| `cc.diag` | App → 服务端 | 1.0 / 2026-12-24 | ⏳ | `cc.device?`: string |
| `cc.reply-audio` | 服务端 → App | 1.0 / 2026-12-09 | ✅ | `fid`: string<br>`duration`: string<br>`seq?`: string (2026-12-14)<br>`pre?`: `"1"` (2026-12-14) |
| `cc.audio` | 服务端 → App | 1.0 / 2026-12-10 | ✅ | `kind`: `"voice"` \| `"reply"`<br>`ref`: string<br>`mime`: string |
| `cc.file` | 服务端 → App | 1.0 / 2026-12-14 | ✅ | `id`: string<br>`variant`: `"thumb"` \| `"full"` |

### 总表 · 聊天影子一行（`cc.history` / `cc.line.get`）

`id`: string<br>`ts`: number<br>`side`: `"user"` \| `"bot"` \| `"notice"` \| `"tally"`<br>`source`: `"app"` \| `"voice"` \| `"feishu"` \| `"inbox"`<br>`text`: string<br>`voice_ref`: string<br>`seq`: integer<br>`oseq`: integer (caps:pipeline2)<br>`trev`: integer<br>`rrev`: integer<br>`spoken?`: boolean (2027-01-01)<br>`state?`: `"received"` \| `"queued"` \| `"submitted"` \| `"abandoned"` \| `"failed"` \| `"rejected"` \| `"deleted"` \| `"cancelled"`<br>`log?`: string<br>`atts?`: types.att[]<br>`quote?`: object<br>`reactions?`: object<br>`ui?`: object<br>`cut?`: boolean

### 总表 · 共用类型

- `types.att`：`id`: string；`kind`: `"image"` \| `"file"`；`name`: string；`mime`: string；`size`: integer；`w?`: integer；`h?`: integer；`cap?`: string
- `types.quote`：`v`: `1`；`id`: string；`from`: `"bot"` \| `"me"` \| `"notice"`；`name`: string；`kind`: `"text"` \| `"voice"` \| `"image"` \| `"file"`；`part?`: boolean；`text?`: string；`att?`: object
- `types.quote_preview`：`id`: string；`from`: string；`name`: string；`kind`: string；`part?`: boolean；`text?`: string；`att?`: object

### 总表 · caps

`quote`（2026-12-15）、`react`（2026-12-16）、`pipeline2`（2026-12-16）、`stop`（2026-12-17）、`cancel`（2026-12-17）、`voiceack`（2026-12-17）、`resubmit`（2026-12-17）、`voiceatts`（2026-12-21）、`a2ui`（2026-12-29）、`voice`（2026-12-31）、`lecture_mode`（2027-01-01）、`live_stage`（2027-01-01）

### 总表 · 段 id 前缀

| 前缀 | 影子 side | 说明 |
|---|---|---|
| `ccr-` | bot | 播放器收下的回复 / BotCore 自己跑 App 那轮的回复；后缀是 fid |
| `ccm-` | bot | 别的通道那轮没念出来的回复（飞书私聊、inbox 回合） |
| `ccu-` | user | 主人在别的通道说的 |
| `ccn-` | notice | 提示行 |
| `ccv-` | user | 按住说话的转写（后缀 clip id） |
| `cca-` | user | App 打的字（后缀字节流 id）/ 带附件的消息（后缀 cid）/ 卡片回答 |
| `ccf-` | bot | bot 发的图 / 文件 |
| `cck-` | bot | A2UI 卡片（走 cc.ui，不走 lk.transcription） |
| `cct-` | tally | 「用时 · 步数」，App 自己写，服务端不发 |

### 总表 · 签票服务（HTTP）

| 接口 / 签法 | 说明 |
|---|---|
| `POST /api/token` | 取票：query room，body {}；回 {serverUrl, roomName, participantName, participantToken} |
| `GET /api/rooms` | 房间列表 {rooms:[…], at}；每项总带 avatar / voice / lecture_media（可为 null），可缺 display_name / profile_rev |
| `GET /api/local/info` | 本地一键版探测（无鉴权） |
| `device_hmac`（X-CC-Device, X-CC-Ts, X-CC-Sig） | X-CC-Sig = hex(HMAC-SHA256(设备密钥串的 UTF-8 字节, "<scope>:<ts>:<设备 id>"))，小写 |
| ~~`shared_hmac`~~（1.0 废弃，2.0 删除，改用 `device_hmac`）（X-CC-Ts, X-CC-Sig） | 旧签法：所有设备共用一把密钥，msg = "<scope>:<ts>"；本地一键版继续用 |

<!-- END GENERATED: contract-index -->

## 怎么选：RPC / 属性 / 数据消息

| | 用它当 | 判据 |
|---|---|---|
| **RPC** | 动作 | **调用方需要知道成没成** |
| **属性** | 状态 | 后来进房间的人也该看到当前值 |
| **数据消息** | 事件流 | 只对此刻在场的人有意义，丢了不要紧 |

⇒ 最容易选错的是**用数据消息做动作** —— 它是单向的，
「按了没反应」和「按了失败了」在那条路上长得一模一样。

## ⚠️ 信息在跨端边界上被丢掉 —— 一天之内三次，方向全是服务端 → 客户端

| # | 服务端有 | 客户端 | 后果 |
|---|---|---|---|
| 1 | 六个 `cc.playback.*` RPC | 一个没调 | 功能躺了很久，靠用户问一句才接上 |
| 2 | `progress` 里的暂停态 | 没读（当时还没这字段，用 `active` 推） | 暂停后图标不变，找不到「继续」 |
| 3 | 播完保留的 `fid` ＋ 位置 | 扔了 | 播完面板消失，**没法重播** |

三次都不是巧合，是**两侧缺一份共同的清单**：
服务端知道自己返回了什么，客户端只读当时需要的那几个字段，
**多出来的部分不会有人告诉客户端它存在**。

⇒ 所以上面每张表都有「客户端」那一栏，而且**请如实标 ❌**。
那一栏里的 ❌ 就是下次功能请求的现成答案 ——
「能不能做 X」十有八九已经有半条在服务端躺着了。

## 加新接口时请顺手做两件事

1. **回来改这张表**（哪怕客户端那栏先写 ❌）
2. 在代码注释里写清**预期的调用方是谁** ——
   「让 app 能遥控」这句话当初写对了，只是没人看见
