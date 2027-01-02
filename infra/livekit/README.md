# `infra/livekit/` — LiveKit 部署模板与代码

> **2027-01-02：浏览器 `/voice` 的部署工具已归档**（tag `archive/live2d-web-voice-tools-20270102`，
> 见 `docs/ARCHIVED.md`「浏览器语音部署工具 ＋ Live2D 素材」）：`install-livekit.sh` 只剩 `sfu` / `caddy`
> 两个组件，`frontend` / `agent` 两个组件和前端的两个安装模板（`livekit-frontend.service.tmpl`、
> `frontend-env.local.tmpl`）移出主树。**`frontend/`、`agent/` 两个目录和 agent 的 unit 模板没动**：
> `frontend/` 里的 token / rooms / 验签是 App 签票服务（`infra/native-token/`）照抄的原型，有测试在对拍；
> `agent/` 是 App「语音常开」那个 Gemini Live 助手（12-09 起停着，本体另有仓库）。下文讲装法的段落
> 凡是提到 `--component frontend` / `agent` 的，都是归档前的做法，要用先从 tag 取回脚本。

**现在只有一套。** 常开的网页语音入口：固定域名、匿名派发、`agent/agent.py`
里那个 Gemini Live 端到端 agent 接电话。飞书 `/voice` 不再另起炉灶，
它只是**发一条指向同一个入口的链接**（`?room=<bot 名>`）。

> **历史（2026-09-13 前）**：曾经并存过第二套 —— bot 进程内
> `closecrab/voice/livekit_io.py` 的 STT→LLM→TTS 三段式，按 agent 名
> `closecrab-voice-{bot}` **显式派发**，链接带 `?bot=&openId=&sig=` HMAC 签名。
> 那套已停用，`livekit_io.py` 2027-01-02 连同 Discord 语音一起归档（见 `docs/ARCHIVED.md`）；
> Firestore 里 `bots/*.livekit.hmac_secret` 那份配置留着，没人读。
>
> 它是怎么坏的值得记一笔：`/voice` 发老参数、前端只认 `?room=`，
> **三个进程谁都不报错** —— 缺 room 就退回随机房间名，agent 那边
> `_SAFE_ROOM` 正则不匹配就落到默认人格。于是不管从哪个 bot 点进去，
> 接电话的都是同一个默认助手，而三边日志全是绿的。
> ⇒ **URL 只能有一个拼装者。** 当时归 `livekit_io.make_join_url()` 独家所有（已归档）。

> **生产上的 SFU 和 App 签票服务不走这里**（2026-12-30 起）：它们在 LiveKit 专机上，由
> [`infra/lk-hk/install.sh`](../lk-hk/install.sh) 在**那台机器本机**装。密钥启动时由本机服务账号从
> Secret Manager 现拉、渲染到 `/run`（tmpfs），`/etc` 下没有明文密钥，也不再需要别的机器读密钥再推过去。
> 新机器复用只需两步：给它的服务账号开 `livekit-api-secret` / `livekit-native-secret` 的
> `roles/secretmanager.secretAccessor`，再在本机跑安装脚本。详见 [`infra/lk-hk/README.md`](../lk-hk/README.md)
> 「自给自足」一节。下面的 `install-livekit.sh` 流程（`config.yaml` 里写明文 `keys:`）只适用于自建的单机实验环境。

`scripts/install-livekit.sh --component <list>` 按组件装，现在只有 `sfu` / `caddy` 两个
（归档前还有 `frontend` / `agent`，四个可以分散在不同机器上）。

> Caddy 那一步装的是 **drop-in 片段**（`/etc/caddy/sites/closecrab-livekit.caddy`），
> **不碰主 Caddyfile**。同一地址出现两个站点块会让 Caddy 拒绝加载整份配置、
> 把那台机器上所有站点一起弄下线 —— 所以主 Caddyfile 里已有同名站点时脚本默认拒装，
> 要覆盖得显式 `--force-caddy`。

## 文件清单

### 基础设施

| 文件 | 渲染目的地 | 说明 |
|---|---|---|
| `livekit-server.service.tmpl` | `/etc/systemd/system/livekit-server.service` | SFU systemd unit |
| `livekit-server-config.yaml.tmpl` | `/etc/livekit/config.yaml`（root:root 0600） | SFU 配置，**明文含 API key/secret，不进 git** |
| ~~`livekit-frontend.service.tmpl`~~ | `/etc/systemd/system/livekit-frontend.service` | Next.js frontend systemd unit（2027-01-02 归档） |
| ~~`frontend-env.local.tmpl`~~ | `~/livekit-frontend/.env.local` | Frontend env（2027-01-02 归档） |
| `Caddyfile-gclb-iap.tmpl` | `/etc/caddy/sites/closecrab-livekit.caddy` | 单域名，前面由 GCLB + IAP 鉴权（`--caddy-mode gclb-iap`，默认） |
| `Caddyfile.tmpl` | 同上 | 双域名、Caddy 自签证书直接对公网（`--caddy-mode direct`） |

### agent 与前端

| 文件 | 目的地 | 说明 |
|---|---|---|
| `agent/agent.py` | `~/lk-gemini-agent/agent.py` | Gemini Live agent 本体。工具 6 个通用的（`search_web` / `read_url` / `run_bash` / `read_file` / `write_file` / 内置 `GoogleSearch`），**有人格的房间再加一个 `ask_<bot>`** 把活派给本体 |
| `agent/personas/*.md` | `~/lk-gemini-agent/personas/` | 一个房间一份人格（声音 + instructions），见下面「一个 bot 一个房间」 |
| `agent/requirements.txt` | — | 直接依赖，实跑验证过的版本 |
| `agent/env.tmpl` | `~/lk-gemini-agent/.env`（0600） | **含 secret，不进 git** |
| `agent/ensure_rooms.py` | `~/lk-gemini-agent/ensure_rooms.py` | 建常驻房间 + 显式派 agent。**用系统 python3 跑**（要 `google.cloud.firestore`，agent 的 venv 里没有） |
| `agent/speak_into_room.py` | `~/lk-gemini-agent/speak_into_room.py` | 往房间里推一段现成音频（bot 主动说话那条路） |
| `agent/tee.py` | `~/lk-gemini-agent/tee.py` | 把你说的话在交给 Gemini 那一帧劈一路出来，按句推飞书，见下面「旁听」 |
| `agent/dbg.py` | `~/lk-gemini-agent/dbg.py` | 调试日志层，`LK_DEBUG` 一个开关管三层，见下面「高密度 debug」 |
| `lk-gemini-agent.service.d/debug.conf` | `/etc/systemd/system/lk-gemini-agent.service.d/debug.conf` | 配套的 journald 限流放宽。**debug 阶段专用**，稳定后删 |
| `agent/tests/two_devices_test.py` | — | 端到端回归：两台「设备」进同一个房间，一台先走 |
| `agent/tests/lk_probe.py` | — | 真 chromium 驱动生产前端，验 20 秒握手死线不误杀 |
| `agent/tests/lk_probe2.py` | — | 同上，多一层 `setTimeout` 钩子，抓定时器上弦点 |
| `lk-gemini-agent.service.tmpl` | `/etc/systemd/system/lk-gemini-agent.service` | agent systemd unit |
| `frontend/**` | `~/livekit-frontend/**` | 对上游 `agent-starter-react` 的五处改动 |

`frontend/` 下那几个文件按上游仓库的目录结构摆放，直接 `cp` 覆盖即可（原来 `--component frontend` 替你做，2027-01-02 随前端组件归档）：

| 文件 | 是什么 |
|---|---|
| `app/api/token/route.ts` | 上游原版在 `NODE_ENV=production` 下直接 throw；改成必须显式开开关。另加 `?room=` 白名单 + identity 换成 UUID |
| `app/page.tsx` | 把网址上的 `?room=` 读出来往下传（Next 15 的 `searchParams` 是 Promise，必须 await） |
| `components/app/app.tsx` | 把房间名拼进 token 端点的查询串 |
| `app/admin/page.tsx` | 房间管理台（谁在房间里 / 静音 / 踢人 / 关房间）—— 自建 OSS **不带**任何管理界面，官方 dashboard 是 Cloud 的产品 |
| `app/api/admin/rooms/route.ts` | 上面那个页面的后端，包了 RoomService RPC。**自己不做正面鉴权**（靠 IAP），只加了一条「非 IAP 入口一律 404」的拒绝，见下面「原生 app 入口」 |
| `app/api/rooms/route.ts` | 房间目录。名单来自 `ALLOWED_ROOMS`（跟换 token 同一份），在线状态查 SFU。查不到 SFU 时返回 `null` 而不是 `false` —— 「不知道」和「离线」在客户端要画成不同颜色 |
| `lib/native-auth.ts` | 原生入口的 HMAC 验签。两个 API 共用一份，签名格式分叉一个字符就是一个说不清的 403 |
| `@livekit__components-react@2.9.20.patch` | **库补丁**，不是应用代码。放到 `~/livekit-frontend/patches/` 下，`package.json` 的 `pnpm.patchedDependencies` 引它，`pnpm install` 时自动打。修的是 `useAgent` 不回读参与者当前属性 —— 见下面「常驻 agent 会粘状态」。**改完要 `pnpm build` 再重启 unit**，跑的是 `next start` 不是 dev server |

## 一个 bot 一个房间（2026-09-12）

`https://<前端域名>/?room=bunny` —— 房间名就是 bot 名。手机和笔记本带同一个
`?room=` 就落在**同一个房间**里，各自是一个参与者，共用同一个 agent、同一个
Gemini session、同一份对话历史。不带 `?room=` 时保持上游的随机房间行为。

四个部件，缺一不可：

| 部件 | 在哪 | 干什么 |
|---|---|---|
| 房间名白名单 | `.env.local` 的 `ALLOWED_ROOMS` | 决定 `?room=` 能进哪些房间 |
| 人格文件 | `agent/personas/<房间名>.md` | 第一行 `voice: <名字>`，空行后是 instructions |
| 具名派发 | `WorkerOptions(agent_name="gemini-live")` + `ensure_rooms.py` | **一个 worker 伺候所有房间** —— job 自己读 `ctx.room.name` 挑人格，六个 bot **不需要**六个 systemd unit。为什么从匿名改成具名，见下面「房间常驻」 |
| 混音输入 | `MixedRoomAudioInput` | 见下 |

### 派活给本体，以及答案怎么回来（`ask_<bot>`，2026-09-14）

房间名 == bot 名还有第二个用处：助手据此知道**自己是谁的助手**，从而拿到
一个 `ask_<bot>` 工具，把「写代码 / 连着查半小时 / 跨天记得住」这类活转给本体。
没有这条通道的话，助手只能说「这个你去飞书跟它说」—— 等于把人从语音里赶出去，
整条语音链路就白搭了。

```
iOS 房间 bunny ──ask_bunny──► Firestore inbox ──► bunny 本体（飞书那条进程）
      ▲                                                    │
      └────────── livekit_out：bunny-speaker ◄──────────────┘
                  （常驻音轨，只说不听）
```

去程和回程是**两个进程、两条独立的路**，各自会单独坏掉，所以分开记：

| 这一头 | 在哪 | 坏了的表现 |
|---|---|---|
| 去程 | `agent.py` 的 `_make_ask_tool()` | 助手说「已经交给它了」，Firestore 里没有那条消息 |
| sender 后缀 | `BOT_NAME=<bot>-voice` | 2027-01-01 起本体**不再认**这个后缀（inbox 的 from 可冒充）：按普通 bot 派活处理，回复只显示不念、不能急停。要恢复语音转交得先做发件人签名 |
| 回程开关 | `bots/<bot>.channels.livekit.enabled` | 活派出去了，答案永远回不来（`/lkon` 打开） |
| App 房间名单 | 独立库 `livekit` 的 `rooms/<room>.enabled`（bot 起语音客户端时自己登记） | App 列表里没这个房间、签不出票。bot 重启一次就会补登记 |
| 回程音轨 | `closecrab/voice/livekit_out.py` | 同上，日志里搜 `LiveKit 输出已连上房间` |

三个容易被漏掉的点：

- **助手听不见本体那条轨**（混音池按 kind 过滤掉 agent）。这是故意的 ——
  否则本体一停嘴助手就接话，用户听见两个 bot 互相捧哏。代价是助手不知道本体
  刚说了什么，用户追问「刚那第二条再讲讲」它是真不知道。
- **没有人格文件的房间一个 ask 工具都不给。** 随机房间名（不带 `?room=`）走的
  就是这条。给一个指向不存在的 bot 的工具比没有更糟：它会派出去、Firestore
  里留一条永远没人收的消息，而用户听到的是「已经交给它了」。
- **`<bot>-speaker` 是常驻音轨，房间空着它也连着。** 所以「轨在线」不能当成
  「有人在听」—— 判据是 `livekit_out.has_listener()`（数房间里的非 agent 参与者）。
  混了会让飞书那条 ogg 兜底被永久静音，而日志里一切正常。

## 房间常驻（2026-09-13）

六个房间**永不销毁**，一人一间挂在那里。代价是几个空房间的记账，换来的是
**零启动延迟** —— 进房就能说话，不用等 SFU 建房 + 派发 + agent 连 Gemini。

三处配合改动：

| 改动 | 为什么 |
|---|---|
| `empty_timeout` / `departure_timeout` 设 `_FOREVER`（10 年秒数） | **不能填 0**。LiveKit 把 0 解释成「用默认值」（300 / 20），不是「永不超时」 |
| 派发从匿名改成具名 + `ensure_rooms.py` 显式派 | 自动派发**只在房间被创建那一刻触发**。房间永不销毁 ⇒ 那一刻一辈子只有一次 ⇒ worker 一重启，六个房间全成空房 |
| Gemini 会话按「有没有人」建/放 | 房间常驻 ≠ Gemini 连接常驻。空房间挂着一条 Live 连接毫无意义，而且它每 170 秒自己断一次刷一条 error |

`ensure_rooms.py --reclaim` 是重启自愈的关键，systemd `ExecStartPost` 调它。
判据只能用**参与者列表**不能用派发记录（worker 一重启 job 就没了，记录还在），
而且要先踢掉旧 agent 的尸体 —— SFU 的参与者列表在重启后十几秒内都还挂着死掉的 job。

### ⚠️ 常驻 agent 会「粘状态」，这是一个前端死循环的源头

**症状**：每次进房，页面显示 `Agent is listening, ask it a question`，
**第 20 秒**却弹 `Session ended / Agent joined the room but did not complete
initializing`。服务端日志全绿 —— 会话在人进房的同一毫秒建好，
`lk.agent.state: initializing → listening` 用了 0.17 秒。

**成因是两个东西凑在一起**：

1. `AgentSession` 只管往参与者属性上写 `lk.agent.state`，**散场不负责擦**。
   于是空房间里的常驻 agent 一直挂着 `listening`，明明连接早就放掉了。
   下一个人进来、新会话起来，框架再写一次 `listening` —— **值没变，SDK 就不发
   `AttributesChanged`**。
2. `@livekit/components-react` 的 `useAgent` 只在**组件挂载那一刻**
   seed 一次属性（`useAgent.ts:551`，那时还没连上房间，seed 的是 `{}`），
   之后**纯靠事件学，从不回读参与者当前属性**。事件永远不来 ⇒ 它认定对方还在
   `connecting` ⇒ 20 秒握手死线判死。

同一个页面上的 `useVoiceAssistant` 是直接读 `participant.attributes` 活对象的，
所以 UI 显示「在听」而握手失败 —— **一个页面两套读法**，这个自相矛盾的画面
就是最强的线索。

**两边都修，缺一不可**：

| 位置 | 改动 | 单独修它治不了什么 |
|---|---|---|
| `agent/agent.py` `_clear_agent_state()` | 会话放掉时把 `lk.agent.state` 置空（空串 = 服务端删 key） | 治不了「grace 期内重连」—— 那时属性还粘着 |
| `frontend/@livekit__components-react@2.9.20.patch` | 订阅 `AttributesChanged` 前先回读一次当前属性 | 治不了「空闲 agent 对外撒谎说自己 ready」 |

> **可迁移的教训**：把一个「用完即走」的组件改成常驻，要逐条检查它**对外宣告的
> 状态谁负责擦**。生命周期一变，原本靠「进程消失」隐式清理的状态就全都留在了原地，
> 而下游往往只订阅变化、不读当前值 —— 于是一个永不变化的错误值比一个错误的变化
> 更难发现。

复现手法见 `agent/tests/lk_probe.py`（真 chromium 驱动生产前端，
把 token 响应里的 `serverUrl` 改写成 SFU 内网地址绕过 IAP）。
`lk_probe2.py` 多包一层 `setTimeout`/`clearTimeout` 钩子，用来抓「那个 20 秒
定时器是谁在什么时候上的弦」。**决定性的回归用例是「断开后立刻重连」** ——
那一轮不会有任何属性变更事件，能过才说明前端补丁真生效了。

### 为什么要自己写混音，框架那套不够用

框架自带的 `RoomIO` 只听**一个**参与者（`participant_identity`，默认第一个进来的）。
在一对一场景没问题，在聊天室里是错的 —— 手机说话笔记本被无视，谁先进来听谁的。

真正的约束**不在 LiveKit 而在 Gemini Live**：那条 websocket 只收**一条**音频流。
所以不能「把两路都送上去」，只能在本地混成一路。`MixedRoomAudioInput` 用
`rtc.AudioMixer` 把房间里所有人的麦克风加起来喂给模型，代价是**模型听不出谁是谁**
（要分说话人得上 diarization，那是另一件事）。

⚠️ 声学提醒：两台设备摆在同一张桌子上时，A 的扬声器会被 B 的麦克风收进去，
agent 会听见自己刚说的话。戴耳机或静音其中一台。

三个已经踩过的实现坑，改这块代码前先看：

1. **不要用 `asyncio.wait_for` 做节拍。** 超时取消 `__anext__()` 会跟「帧刚好送达」
   抢跑，丢帧。要把 pending task 留到下一轮（`_paced()` 就是这么写的）。
2. **不要 `aclose()` 那个包装生成器。** mixer 可能正 await 着它的 `__anext__`，
   这时候关会抛 `asynchronous generator is already running`。只关底层 `AudioStream`。
3. **关流的 task 要留强引用。** `asyncio` 只持弱引用，不留会被 GC 掉。

另外两条配置上的坑：

- `RoomInputOptions` / `RoomOutputOptions` **已弃用**，换 `RoomOptions`。但它
  **没从 `livekit.agents` 顶层导出**（直接 import 会 ImportError 并且提示你用那个
  已弃用的），要 `from livekit.agents.voice.room_io import RoomOptions`。
  字段名也变了：`audio_enabled` → `audio_input`。
- `close_on_disconnect` 默认 `True` = 「跟 agent 绑定的那个参与者一走就关 job」。
  共享房间里这是错的 —— 手机退出会把笔记本的会话一起收走。设 `False`，
  由 SFU 的 `empty_timeout` 兜底。

### identity 必须是 UUID，不能是随机数

上游用 `Math.random() * 10_000` 生成参与者 identity。以前每个窗口都是自己的随机
房间，撞车没人看得见；现在大家进同一个房间，**撞 identity 就是事故** ——
LiveKit 规定一个房间里同一个 identity 只能有一个连接，手机一进来就把笔记本踢下线，
而且表现得像「随机掉线」。1/10000 在两台设备上不算小。已换 `crypto.randomUUID()`。

## 原生 app 入口（`/native/*`，2026-09-13）

iOS app（`yangwhale/agent-starter-swift`）跟浏览器**用同一套后端、不同一条入口**。

### 为什么必须另开一条

IAP 的登录凭据是**浏览器 cookie**，按主机名发。原生 app 没有浏览器，
所以对它来说 IAP 不是「多一道门」而是「永远进不去」：取 token 的 POST 被 302
到 Google 登录页，WebSocket 升级同样被 302，而客户端不会跟着重定向做握手。

信令本来就是设计成公开的 —— 真正的门是那张 15 分钟的 JWT。所以只有**发 JWT 的
那个端点**真正需要保护，把它从 IAP 换成 HMAC 验签，安全性没有降级。

### 三层各干什么

| 层 | 干的事 |
|---|---|
| GCLB url-map | `/native/*` 这条 pathRule 指到**不开 IAP** 的 backend service，其余仍走 IAP 那个 |
| Caddy | `/native/*` 上**覆盖**写入 `X-CC-Entry: native`，浏览器那两条路上**显式 unset**；并把 `/native` 前缀剥掉 |
| Next.js | 看到 `X-CC-Entry: native` 就要求 HMAC 验签（`lib/native-auth.ts`），并回 `LIVEKIT_NATIVE_URL` 而不是 `LIVEKIT_URL` |

那个 unset **不是洁癖**：少了它，任何人从浏览器那条路带一个自己写的
`X-CC-Entry: native` 进来，就既过了 IAP 又骗过下游的入口判断，验签直接被跳过。
Caddy 是唯一入口，所以「从哪条路进来的」只能由它说了算。

### ⚠️ `handle_path` 剥前缀 = 把整棵路由树再暴露一遍

开这个口子的**第一版就破了一次**，值得写下来：

`/native/*` 看起来是一条很窄的新路径，但 `handle_path` 会把前缀剥掉，所以
`/native/api/admin/rooms` 打到 Next.js 眼里就是 `/api/admin/rooms` ——
那个管理台路由**自己不带任何鉴权**（它一直靠 IAP 挡着），于是公网上凭空多了一个
不用签名的 `deleteRoom` / `removeParticipant` 接口，裸奔约一小时才被发现。

现在两道都挡：Caddy 对 `/native/admin*` 和 `/native/api/admin/*` 直接 404，
路由自己再用 `isNativeEntry()` 拒一次。两道都留着 —— 反代的路由顺序是会被人改的，
代码里那条不会。

**教训不是「别开豁免」，是开之前把「前缀剥掉之后能打到哪些路由」一条条数一遍。**

### 验签

`HMAC-SHA256(CC_NATIVE_SECRET, "<scope>:<unix 秒>")`，十六进制小写，±300 秒时窗。
scope 对 `/api/token` 是**房间名**、对 `/api/rooms` 是字面量 `rooms`。

把 scope 签进去是为了让一张签名只能用在它申请的那个房间上 —— 否则抓到一次
`?room=bunny` 的请求，改成 `?room=jarvis` 就能重放。

密钥没配 = **整条路关掉**（503），不是放行。一个忘了配的部署应该表现成
「手机连不上」，而不是「公网上多了个谁都能调的 token 接口」。

### 改完怎么验

url-map 是**逐台 GFE** 生效的，改完几分钟内同一个 URL 两次请求会打到新旧两套配置
上，看起来像「时灵时不灵」。**别去 debug 逻辑**，轮询到连续几轮结果一致再判断。

跑完这几条才算通（2026-09-13 实测全过）：

| 用例 | 期望 |
|---|---|
| `/native/api/rooms` 无签名 | 401 |
| `/native/api/rooms` 正确签名 | 200 + 房间 JSON |
| `/native/api/token?room=<bot>` 正确签名 | 200 |
| 同一签名改成别的房间重放 | 403 |
| `?room=` 不在白名单 | 400 |
| `/native/api/admin/rooms` 无论签不签 | 404 |
| 裸 `/api/rooms` + 伪造 `X-CC-Entry: native` | IAP 登录页 |
| `/native/lk/rtc/validate?access_token=<jwt>` | 200 `success` |
| 裸 `/lk/rtc/validate?access_token=<jwt>` | IAP 登录页 |

## 占位符约定

模板里所有 `__XXX__` 都由 `scripts/install-livekit.sh` 的 `render()` 替换，
**没有一个需要手工填**。下表是归档前（2027-01-02）的全量清单；现在 `install-livekit.sh` 只渲染 SFU 和 Caddy
两类模板，用到的是 `__CONFIG_PATH__`、`__API_KEY__` / `__API_SECRET__`、`__FRONTEND_DOMAIN__` / `__SIGNALING_DOMAIN__`、
`__ADMIN_EMAIL__`、`__FRONTEND_UPSTREAM__` / `__SFU_UPSTREAM__`（`grep -o '__[A-Z_]*__' infra/livekit/*.tmpl` 可复核）。
`__CC_NATIVE_SECRET__` 那一行说的密钥现在由 `sfu` 组件确保（没有就生成、有就复用，`--rotate-native-secret` 才换）。

| 占位符 | 含义 | 值从哪来 |
|---|---|---|
| `__USER__` / `__HOME__` | systemd 跑哪个用户、家目录 | `$USER` / `$HOME` |
| `__CONFIG_PATH__` | SFU 配置文件路径 | 脚本默认 `/etc/livekit/config.yaml`（`SFU_CONFIG` 可覆盖） |
| `__API_KEY__` / `__API_SECRET__` | LiveKit API 凭据 | 首次 `openssl rand -hex` 生成并发布：key → Firestore `config/livekit.api_key`，secret → Secret Manager `livekit-api-secret`；之后复用 |
| `__SFU_URL__` | frontend / agent 连 SFU 的**内网** ws 地址 | `--sfu-url`，不给就读 Firestore `config/livekit.url` |
| `__PUBLIC_WSS_URL__` | 浏览器侧 signaling URL | `--public-wss-url`（gclb-iap 形态下是 `wss://<域名>/lk`） |
| `__ALLOWED_ROOMS__` | 允许用 `?room=` 进的房间白名单 | `--allowed-rooms`；**每一项 == bot 名 == persona 文件名** |
| `__DEFAULT_AGENT_NAME__` | 显式派发的 agent 名 | `--agent-name`。**现役部署留空** —— Gemini Live agent 匿名注册走自动派发，填了名字两边都不报错、谁也等不到谁 |
| `__LIVEKIT_ADMIN_URL__` | `/admin` 调 RoomService 用的内网 http 地址 | `--admin-url` |
| `__ALLOW_INSECURE_TOKEN__` | 是否开放无鉴权 token 端点 | `--allow-insecure-token`；**前面必须有 IAP / basicauth 挡着** |
| `__CC_NATIVE_SECRET__` | 原生 app 验签用的共享密钥 | 首次 `openssl rand -hex 32` 生成并发布到 Secret Manager `livekit-native-secret`；之后复用。**不随 `--rotate-keys` 轮换** —— 换它要走到每台手机上重填，用 `--rotate-native-secret` 显式说 |
| `__LIVEKIT_NATIVE_URL__` | 回给原生 app 的 signaling 地址 | 从 `--public-wss-url` 推（`…/lk` → `…/native/lk`），`--native-wss-url` 可覆盖。`direct` 形态下留空（那套整站不过 IAP，不需要这条路） |
| `__FRONTEND_DIR__` / `__AGENT_DIR__` | 前端、agent 的安装目录 | 脚本默认 `$HOME/livekit-frontend`、`$HOME/lk-gemini-agent`（同名环境变量可覆盖） |
| `__PNPM_BIN__` / `__PNPM_BIN_DIR__` / `__NODE_BIN_DIR__` | systemd unit 里要写死的绝对路径 | `command -v pnpm` / `command -v node` 推导 —— **systemd 不继承登录 shell 的 PATH，nvm 装的 node 必须写全路径** |
| `__FRONTEND_DOMAIN__` / `__SIGNALING_DOMAIN__` | Caddy 站点域名 | `--frontend-domain` / `--signaling-domain`（后者只有 `direct` 模式要） |
| `__ADMIN_EMAIL__` | Let's Encrypt 邮箱 | `--admin-email`（只有 `direct` 模式要） |
| `__FRONTEND_UPSTREAM__` / `__SFU_UPSTREAM__` | Caddy 回源地址 | `--frontend-upstream` / `--sfu-upstream`，默认 `127.0.0.1:3000` / `127.0.0.1:7880` |

## 装法

> 下面这段是**归档前**的四组件装法，留作恢复参考。现在能跑的只有 SFU ＋ 反代：
> `./scripts/install-livekit.sh --component sfu,caddy --frontend-domain <域名>`，
> 见 `docs/voice-deploy-quickstart.md`。

一台机器上跑哪几个组件，就在那台机器上装哪几个。脚本幂等，可以反复跑。

```bash
# SFU 那台
./scripts/install-livekit.sh --component sfu

# agent 那台（建 venv、装 ~634 MB 依赖、拷 agent.py + personas、写 .env + unit）
GEMINI_API_KEY=... ./scripts/install-livekit.sh --component agent \
    --sfu-url ws://<SFU 内网 IP>:7880

# 前端 + 反代那台
./scripts/install-livekit.sh --component frontend,caddy \
    --frontend-domain voice.example.com \
    --sfu-url ws://<SFU 内网 IP>:7880 \
    --sfu-upstream <SFU 内网 IP>:7880 \
    --allowed-rooms bunny,jarvis,hulk \
    --allow-insecure-token          # 前面有 IAP 挡着才可以开
```

也可以从 CloseCrab 根目录走 `deploy.sh --voice --voice-component <list>`，
它把常用旗标转发给这个脚本；**没转发的一律走 `--voice-arg` 逃生口原样透传**
（带值的写两次：`--voice-arg --sfu-upstream --voice-arg 10.0.0.1:7880`）。
参数齐不齐由 `install-livekit.sh` 自己判，deploy.sh 不重复一遍校验。

**目标机器上不需要有这个仓库的完整 checkout**，但需要 `scripts/install-livekit.sh`
和 `infra/livekit/` 这两份 —— 没有 git 的机器（比如只做反代的跳板）直接
`scp`/`rsync` 过去即可。

**agent 和 SFU 可以不同机，而且有时候必须不同机** —— Gemini Developer API
按调用方出口 IP 做地域限制，理由和取舍写在 `agent/env.tmpl` 里。

### 三个一错就静默失败的地方

1. **房间名就是 bot 名**，贯穿三个进程：前端拿 `?room=` 查 `ALLOWED_ROOMS` 白名单
   并签 token，agent 按同一个名字读 `personas/<房间名>.md` 决定人格和音色。
   对不上不报错，只是全都用默认人格。
2. **`--agent-name` 必须留空。** `agent/agent.py` 匿名注册走自动派发；填了名字
   就变显式派发，对不上时 SFU 打 `not dispatching agent job since no worker is
   available`、浏览器一直转圈，**两边都不打错误日志**。
3. **Caddy 用 drop-in，不整份覆盖。** 理由见开头那条。

### 验证到哪一步才算装好

「服务起来了」不算。四个递进的判据：

1. `journalctl -u lk-gemini-agent` 里有 `registered worker id=... url=ws://...`
   —— 只证明连上了 SFU。
2. 浏览器进房间后，`/admin` 里能看到一个 `isAgent` 的参与者。
3. 说一句需要查东西的话，日志里出现 `模型发起工具调用: [...]`
   —— 到这一步才证明工具真的挂上了（工具在 session 建立时冻结，
   `mutable_tools=False`；加了新工具**既要重启 worker 也要重新进房间**）。
4. 两个窗口带同一个 `?room=` 进来，日志里两条 `混音池 +1`（`共 2 路`），
   关掉其中一个只掉到 `共 1 路`、**agent 不退出**。
   同时确认这两条**负例**：`AudioMixer: stream ... timeout` 必须是 0 条
   （有就是 `_paced()` 的节拍坏了），弃用警告也必须是 0 条。

第 4 条可以不开浏览器，用 `agent/tests/two_devices_test.py` 跑
（它用 Python SDK 冒充两台设备，各推一个不同频率的正弦波）：

```bash
# LK_URL 必须是 SFU 的**内网** ws 地址。写公网那个会被 IAP 挡成
# 401 Invalid IAP credentials —— 脚本不是浏览器，没有 IAP cookie。
LK_URL=ws://<SFU 内网 IP>:7880 python3 agent/tests/two_devices_test.py
```

## 旁听（`agent/tee.py`，2026-09-13）

要 debug 的是**上行**：手机说话经常咯楞咯楞的。所以只录你说的那一路 ——
模型吐出来的语音质量一直很稳，不录。

做法是在 agent 进程内、音频交给 Gemini 的**那一帧**就地劈一路出来，按句切开、
存盘、再作为飞书语音消息推过去。

```bash
# systemd drop-in：/etc/systemd/system/lk-gemini-agent.service.d/tee.conf
Environment=LK_TEE=1
```

改完 `systemctl daemon-reload && systemctl restart lk-gemini-agent`。落盘在
`~/lk-tee/<房间>/<时间戳>/`，一句一个 `NNN.wav` 加一个同名 `.json`。

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `LK_TEE` | 关 | 总开关。关着的时候热路上一个字节都不碰 |
| `LK_TEE_PUSH` | `1` | 关掉就只存盘不推飞书（调门限时用） |
| `LK_TEE_DIR` | `~/lk-tee` | 落盘目录 |
| `LK_TEE_THRESH` | `180` | int16 平均绝对值，超过算在说话 |
| `LK_TEE_HANG` | `1.0` | 静这么久算一句说完（对齐 Discord 的 `_UTT_GAP`） |
| `LK_TEE_PRE` | `0.35` | 前摇，不留会每句缺字头 |
| `LK_TEE_MIN` | `0.4` | **有声部分**短于这个就当噪声扔掉 |
| `LK_TEE_MAX` | `60` | 一句最长切到这 |

### 为什么不再派一个参与者进房间录

第一版（`record_room.py`，已从本仓库移除，git 历史里还有）是拿 AGENT kind 的
身份进房、订阅所有人的音轨、自己混一遍。能跑，但它是**另一条链路** ——
混出来的东西只是「跟 Gemini 听到的很像」，不是同一份。麦克风换了、某条轨订阅
晚了、混音参数差一点，你听到的就不是模型听到的，而这种偏差恰恰落在你最想看清楚
的地方。它还得自己处理 AGENT kind、自带死期、混音对齐这一堆只为「进得去房间」
而存在的复杂度。

现在劈在 `MixedRoomAudioInput.__anext__`：所有人混完、重采样完，逐帧交给
Gemini websocket 的**那一帧**。这是唯一的隘口，拿到的字节跟模型吃进去的
一个 bit 都不差。

### 句子边界：抄 Discord 那套，但判据必须换

`closecrab/voice/discord_voice_sidecar.py` 的 `_utterance_feed` /
`_utterance_flush_loop` / `_utterance_write`（2027-01-02 随 Discord 语音归档，在分支 `archive/discord-voice`）早就在做这件事，做得很好。这边照搬
了它的形状：一句一个 wav、旁边配一个同名 json 记时间戳、太短的判杂音扔掉、
重活甩到后台不挡收音。那份代码在 bot 进程、用的是另一个 venv，**import 不到**，
所以是抄不是复用。

**唯一必须换掉的是判据。** Discord 侧数的是「多久没来数据」：

```python
idle = _t.monotonic() - _utt_last_ts
if idle >= _UTT_GAP:  # 1.0 秒 —— 这句说完了
```

它成立是因为 Opus DTX：没人说话就真的不发包。LiveKit 这边不成立 ——
`_paced()` 在真帧没按时到的时候会**补一帧静音**塞进混音池（不补的话 mixer
每秒刷十条 warning）。帧永远不断，idle 永远攒不起来。所以这边只能看能量。

从它那儿直接拿过来的另外两条经验：要留前摇（门限触发时字头已经过去了），
以及太短的不要（咳嗽、键盘、桌子磕一下都能顶过门限）。门限判的是**有声部分**
有多长不是整段多长 —— 整段带着前摇和尾巴，0.2 秒的一声脆响也能凑够 `MIN_SEC`。
离线测试里这条是被反例逼出来的。

### `filled_ms` 就是咯楞的直接读数

上一节那个「补一帧静音」的行为，反过来正好是想要的度量：`_paced()` 补的帧是
**字面的全零**，而真麦克风有底噪、不可能给出精确的零。所以一句话里出现多少个
整块全零，就是真帧迟到了多少 —— 不用另外埋点。

每句的 json 和飞书 caption 里都带着它：

```json
{"seq": 2, "dur_sec": 2.95, "sample_rate": 24000, "filled_ms": 300,
 "wall": "2026-09-13 16:20:33", "epoch": 1789316433.97}
```

只数**第一个和最后一个有声块之间**的。前摇和尾巴本来就是静音，算进去的话每句
都虚报半秒多，一个永远不为零的指标没人会看。`wall` / `epoch` 是为了跟 agent
日志按时间对齐（也是 Discord 那边的做法）。

### 推送

走 `scripts/feishu-notify.py --voice <ogg>`（**零 LLM turn**）。收句发生在任何
一次对话之外，所以不能用回复里的 `<voice-file>` 标签。上传路径跟
`channels/host/voice.py` 的 `_send_voice_file` 是同一条（`file_type("opus")` →
`file_key` → `msg_type("audio")`），两处各写一遍是因为那个脚本不进 bot 进程，
**改一边记得看另一边**。飞书只有 30MB 文件大小限制，没有公开的时长上限
（60 秒那条是语音*识别*接口的限制，不是发送）。

> ⚠️ **调它必须用系统 `/usr/bin/python3`，不能用 `sys.executable`。**
> agent 跑在自己的 venv 里，那里面没有 `google-cloud-firestore`。第一版旁录
> 就栽在这：四段录音全部落盘、一段都没推出去，日志里是一路 ImportError。

## 高密度 debug（`agent/dbg.py`，2026-09-14）

**现在是开着的（`LK_DEBUG` 默认 `1`）。** 等这条链路稳定了，把 `dbg.py` 顶上那行
默认值改成 `"0"`，并删掉 `lk-gemini-agent.service.d/debug.conf`。

探针集中在一个文件里而不是把 `logger.info` 撒进 `agent.py`，是因为这批东西是
**临时**的：写进业务代码以后就分不清哪行是逻辑、哪行是当初为了查某个 bug 加的。

三层，各管各的：

| 层 | 是什么 | 日志前缀 |
|---|---|---|
| 1 | plugin 自带的**报文 dump**（`realtime_api.py` 的 `lk_google_debug`）。收到的每条 `LiveServerMessage`、发出去的每条非音频 client event，音频已替换成 `<audio>` | `<<< received response` / `>>> sent ...` |
| 2 | plugin 内部状态机翻译成人话：generation 起止、tool call 下发/**撤销**、input speech 起止 | `[gen]` `[srv]` `[tool]` `[vad]` `[ctx]` |
| 3 | 我们自己的工具协程：谁在跑、跑了多久、是正常结束还是**被撤了之后还在跑** | `工具开跑` / `工具结束` |

第 3 层是 2026-09-14 那次卡死的盲区所在 —— 服务端撤了 tool call，本地协程毫不知情
继续跑完。所以 `[tool] 服务端撤销` 那行会把**此刻还在跑的本地协程**一并打出来，
两边对得上才说得清。

补丁全是**包一层再调原函数**，不改行为；挂不上就打 `error` 然后放过。
`_patch()` 那句 `log.error` 是故意的：上游哪天把私有方法改了名，要**当场喊出来**，
而不是安安静静地什么都不做。

### 两个都会让日志「看着一切正常」的坑

**一、DEBUG 被过滤两次，两次在不同进程里。**
`arm_logging()` 必须在 **worker 主进程**里调（`cli.run_app` 之前），只在
`entrypoint` 里调不够：

1. job 子进程照**自己**的 logger 级别决定发不发；
2. 记录 pickle 回主进程之后，`LogQueueListener.handle()` 拿 `record.name`
   **再查一次主进程的 logger**（`ipc/log_queue.py:49`），级别不够当场丢。

只过第 1 关的话，日志里干干净净，看着像 dump 压根没打开。在主进程里设还顺手
办了第 1 关 —— job 启动时会把主进程所有 logger 的级别快照带过去
（`ipc/job_proc_executor.py:96-101`）。
`install()` 里那句「报文 dump 自检」就是为这个留的：**它在不在，等价于 dump 通没通**。

**二、journald 默认每 30 秒每服务只收 10000 条，超出的静默丢弃。**
报文 dump 会给每个音频帧打一行，一通电话轻松冲破。出事那一刻正好被截掉，
翻上去看到一段空白，会被读成「那会儿什么都没发生」。所以配套的 drop-in 把
`LogRateLimitBurst` 抬到 200 万。**写大数字而不是 0**：这两项没设时
`systemctl show` 也显示 0，两种情况看起来一模一样，没法确认改动生效没有。

## 哪些不进 git

- 渲染后的 `/etc/livekit/config.yaml`、`~/livekit-frontend/.env.local`、
  `~/lk-gemini-agent/.env`、`/etc/caddy/sites/closecrab-livekit.caddy`
  都含明文 secret，**不要 commit**
- `~/.closecrab-voice-hmac-{bot_name}.key` 由 bot 启动时自动生成
  （`closecrab/voice/livekit_io.py`），首次生成后回写 Firestore
  `bots/{name}.livekit.hmac_secret` 持久化。
  **现在没人验它了** —— 签名是旧那套 `?bot=&openId=&sig=` 链接用的，
  留着是为了不让 Firestore 里那份配置变孤儿

## 日常维护

```bash
# 体检：只看不改，退出码 0=全绿。不带 --component 就全查（sfu,caddy）
scripts/install-livekit.sh --check

# 模板改了：只重渲染配置和 unit，不重装二进制、不动 key
scripts/install-livekit.sh --component sfu,caddy --refresh-templates --frontend-domain <域名>

# 换 API key/secret：生成新的并发布（key → Firestore config/livekit，secret → Secret Manager）
scripts/install-livekit.sh --component sfu --rotate-keys
# 之后要重启所有连这台 SFU 的 bot（启动时重新拉 key 和 secret）

# 换原生 app 的共享密钥：**会让所有已装的 iOS app 立刻 401**，
# 必须挨台设备在「设置 → 共享密钥」里重填。所以它不跟 --rotate-keys 走。
# （归档前挂在 frontend 组件上，2027-01-02 起挂到 sfu 组件上）
scripts/install-livekit.sh --component sfu --rotate-native-secret

# 卸载某个组件：停服务 + 删 unit + 删本组件装的二进制
scripts/install-livekit.sh --component caddy --uninstall
```
