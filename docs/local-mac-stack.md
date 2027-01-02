# 本地一键版 CloseCrab（MacBook）· 使用文档

> **状态（2027-01-01）**：已实测通过。
> - **Mac**：整套在 MacBook 上跑通，Mac 版 App 本机发现到本地 bot，对话正常。
> - **Linux VM**：端到端实测通过（发现 → 取票 → 进房 → 文字问答 → 按住说话的语音进、语音出 → `down` 再 `up` 数据还在）。
>
> 个别细节还没单独验证过，在正文里就地标了「待实测」（App 沙箱读密钥文件、ATS 是否需要放开本地网络、非 ASCII 的 `--name`）。

## 一句话

在自己的 MacBook 上敲一条命令，本机就跑起一整套 CloseCrab：LiveKit SFU、Firestore 模拟器、签票服务、一个 bot。
Mac 版 CloseCrab App 探测到本机签票服务，聊天列表里就多出一个 bot，名字是启动时起的那个。
这套东西**不连云端 Firestore，也不连线上 SFU**，跟别的 bot 没有任何交互。

## 快速上手：自己从命令行端到端跑一遍

前提：这台 Mac 上已经有 `~/CloseCrab`、Java 21、livekit-server（装法见下一节「第一次准备」）。
**同一时间只能跑一套**，端口是固定的。如果别人已经在这台机器上起了一套，先 `scripts/local-stack.sh status` 看一眼，
要么直接用那套，要么 `scripts/local-stack.sh down` 停掉再起自己的。

```bash
cd ~/CloseCrab && git pull --ff-only          # 要 6646630 或更新
scripts/local-stack.sh --check                # 期望：12 个 ✅，第 13 项（App 版本）固定 ⚠️；有 ❌ 照提示修
scripts/local-stack.sh setup                  # 只有第一次：下载并校验 Firestore 模拟器 jar
scripts/local-stack.sh up --name xiaozhu --display-name 小助   # 一键拉起（推荐英文编号 ＋ 中文显示名；直接 --name 小助 也支持）
scripts/local-stack.sh status                 # 各组件 pid、端口、发现接口的返回
python3 scripts/local-stack-probe.py --say "你好，你叫什么"   # 照 App 的流程：发现 → 取票 → 进房 → 说一句 → 等回答
```

看到 probe 打印出 bot 的回答（比如「我叫小助」），整条链路就通了。接着：

1. **在 App 里用**：Mac 版 App（带「本机发现」的版本）启动后，聊天列表里多出「小助」，点进去发文字、按住说话都行。
2. **看日志**：`scripts/local-stack.sh logs bot`（或 `sfu` / `firestore` / `token`）；bot 的完整日志在 `~/.claude/closecrab/<编号>/bot.log`。
3. **验证数据会保存**：`scripts/local-stack.sh down`，再 `scripts/local-stack.sh up`（不用再带 `--name`），聊天记录还在。
4. **收工**：`scripts/local-stack.sh down`。

常见问题：

| 现象 | 原因和办法 |
|---|---|
| `--check` 第 8 或第 10 项 ❌，进程被杀（退出码 137） | 应用白名单拦了 java 或 livekit-server，走正规渠道放行，不要绕过 |
| 第 12 项端口被占 | `lsof -i :7880`（或 8080、17880）看是谁占着；多半是另一套没停，`down` 掉 |
| 第 3、4 项 ❌ | `gcloud auth application-default login`，再 `gcloud auth application-default set-quota-project <项目>` |
| 第 2 项 ❌ | `agy login` |
| probe 取票报 403 | 密钥对不上：多半是换过名字，`status` 看当前是哪一套 |
| App 里看不到本地 bot | App 版本太旧，或签票端口不是 17880（App 只认这个端口） |

## 第一次准备（macOS）

```bash
brew install openjdk@21 livekit ffmpeg   # Java 要能跑（受管控的 Mac 走正规渠道放行，不要绕过应用白名单）
# Antigravity CLI：按官方安装脚本装到 ~/.local/bin/agy，然后 agy login
gcloud auth application-default login
gcloud config set project <你的项目>
gcloud auth application-default set-quota-project <你的项目>
cd ~/CloseCrab && ./deploy.sh --bot      # Python 依赖（已经是 bot 机器就不用）
scripts/local-stack.sh setup             # 下载 Firestore 模拟器 jar（约 130 MB，校验 sha256）
```

为什么是 Java 21 ＋ 模拟器 v1.22.0：firebase-tools 16.x 带的模拟器 v1.23.0 起要求 Java 25+，
受管控的 Mac 上放行的是 Homebrew 的 openjdk@21。所以钉死 **v1.22.0**（= firebase-tools@15.40.0 那一版），
脚本直接 `java -jar` 跑 jar，**不需要装 firebase CLI**，也少一个 Node 进程。
jar 放在 `~/.cache/firebase/emulators/`（跟 firebase CLI 同一个缓存目录，装过的话不用重下）。

## 命令

```bash
scripts/local-stack.sh --check            # 只检查环境（13 项），什么都不启动
scripts/local-stack.sh setup              # 下载模拟器 jar
scripts/local-stack.sh up --name xiaozhu --display-name 小助   # 一键拉起（先跑一遍 --check，有 ❌ 就不启动；--no-check 跳过）
scripts/local-stack.sh status             # 各组件在不在、端口、发现接口的返回、最近一次存档时间
scripts/local-stack.sh down               # 全部停掉（先存档再停模拟器）
scripts/local-stack.sh logs [组件]         # sfu / firestore / token / bot / saver / seed / cron；不带参数看各家最后 20 行
scripts/local-stack.sh secret             # 打印 App 取票用的共享密钥（App 读不了文件时手动粘）
python3 scripts/local-stack-probe.py [--say "一句话"]   # 照 App 的做法走一遍发现 → 取票 → 进房 →（说一句）
```

`--name` 只在第一次 `up` 时需要，之后记在 `~/.closecrab-local/current`，不传就沿用；`--display-name` 可单独指定 App 里显示的名字（记在 `stack.env`），推荐内部编号用英文（如 `--name damai --display-name 大麦`），直接把中文传给 `--name` 也支持、不会出错。
同一时间只跑一套（端口是固定的）；要换名字先 `down`。
名字不能以点开头、不能含 `/` 和空白；也不能跟本机已有的 bot 重名（`--check` 会查）。

## 跑起来之后是什么样

```
MacBook（全部只监听 127.0.0.1）
├─ LiveKit SFU        tcp 7880（信令）＋ udp 7882（媒体）   --dev 模式，但密钥是随机生成的（见下）
├─ Firestore 模拟器    tcp 8080    project demo-closecrab-local，所有数据都在 (default) 库
├─ 签票服务            tcp 17880   跟线上同一份代码（infra/native-token/token_server.py），本地模式
├─ 定时存档            每 60 秒把模拟器导出到数据目录
└─ bot「小助」         worker = Antigravity（agy），主通道 livekit（不监听任何端口）
      ↑
CloseCrab App（Mac 版）探测 http://127.0.0.1:17880/api/local/info → 通了就在聊天列表里加「小助」
```

- 说话和听写照常，跟云端版本一样：听写走 Chirp 3（Cloud Speech-to-Text v2），Gemini 听写兜底；
  朗读走 Vertex 上的 `gemini-3.8-flash-tts`。都用本机 ADC 和 gcloud 默认项目（第一次 `up` 时记进 `stack.env`）。
- bot 用 `run.sh` 起，跟普通 bot 一样自带重启循环；它的 cron-daemon 是本套自己的一份（pid 文件在本套目录里），
  不会跟同一台机器上别的 bot 的 daemon 互相当成对方。

### 数据目录

| 位置 | 内容 |
|---|---|
| `~/.closecrab-local/current` | 当前这套的名字 |
| `~/.closecrab-local/<名字>/stack.env` | 端口、project、LiveKit 的 key / secret（0600） |
| `~/.closecrab-local/<名字>/native_secret` | App 取票的共享密钥（0600，随机 32 字节十六进制） |
| `~/.closecrab-local/<名字>/bot.env`、`token.env` | bot、签票服务的环境（0600，每次 `up` 按 stack.env 重写） |
| `~/.closecrab-local/<名字>/firestore-export/` | 模拟器存档（`up` 时读回） |
| `~/.closecrab-local/<名字>/logs/` | sfu / firestore / token / saver / seed / cron-daemon 的日志，以及 run.sh 的输出 |
| `~/.closecrab-local/<名字>/run/` | pid 文件 |
| `~/.claude/closecrab/<名字>/` | bot 自己的状态目录和 `bot.log`（跟普通 bot 同一个位置；里面的 `.local-stack` 是记号） |

改端口：第一次 `up` 前设 `LOCAL_STACK_SFU_PORT` / `LOCAL_STACK_SFU_UDP_PORT` / `LOCAL_STACK_FS_PORT` /
`LOCAL_STACK_TOKEN_PORT`；已经 up 过的，`down` 后改 `stack.env` 再 `up`。
**签票端口改了 App 就探测不到**（App 只认 17880），除非 App 那边也能配。

## `--check` 查什么

每一项打印 ✅ / ❌ / ⚠️，❌ 会附上怎么修。有 ❌ 时退出码非零，`up` 不会启动。

| # | 检查项 | 怎么判 | 没过怎么办 |
|---|---|---|---|
| 1 | Antigravity 装了 | `agy` 在 PATH 或 `~/.local/bin/agy`（`AGY_BIN` 可指定） | 按 Antigravity CLI 官方安装脚本装 |
| 2 | Antigravity 登录了 | `~/.gemini/antigravity*/` 下有登录凭据，并且在临时目录里真发一句 `agy -p` 最短的提问，回来的是 OK | `agy login` |
| 3 | ADC 登录了 | `gcloud auth application-default print-access-token` 能拿到 token | `gcloud auth application-default login` |
| 4 | 指定了计费项目 | `gcloud config get project` 有值，ADC 的 quota project 跟它一致（ADC 是服务账号时不看；没设 quota project 只 ⚠️） | `gcloud config set project <项目>`，再 `gcloud auth application-default set-quota-project <项目>` |
| 5 | 两个 API 开了 | 项目里 `aiplatform.googleapis.com`、`speech.googleapis.com` 都是 enabled（列不出来只 ⚠️，以 6、7 为准） | `gcloud services enable …`（要有项目权限） |
| 6 | 朗读能用 | **真调一次** `gemini-3.8-flash-tts` 念「你好，测试一下。」，拿到音频 | 看报错：权限、区域、模型名 |
| 7 | 听写能用 | 拿第 6 项念出来的那段，**真调一次** Chirp 3、再真调一次 Gemini 听写兜底，都要认出「你好 / 测试」（走 bot 同一份代码 `STTEngine`） | 同上；Chirp 3 区域默认 `us`（`CHIRP3_LOCATION`） |
| 8 | Java 能跑 | `java -version` 正常返回、版本 ≥ 11（优先用 Homebrew 的 openjdk@21；`LOCAL_STACK_JAVA` 可指定）。受管控 Mac 上应用白名单可能直接杀掉 | 走正规渠道放行或安装，**不绕过应用白名单** |
| 9 | 模拟器 jar 在 | `~/.cache/firebase/emulators/cloud-firestore-emulator-v1.22.0.jar` 存在且 sha256 对 | `scripts/local-stack.sh setup` |
| 10 | LiveKit 在 | `livekit-server --version` 能跑（`LOCAL_STACK_LIVEKIT` 可指定） | `brew install livekit` |
| 11 | Python 依赖齐 | 能 import `google.cloud.firestore`、`google.cloud.speech_v2`、`google.genai`、`livekit.rtc/api/agents`、`aiohttp`，并且有 `ffmpeg` | `./deploy.sh --bot`；`brew install ffmpeg` |
| 12 | 端口空着 | tcp 7880、udp 7882（SFU）、tcp 8080（模拟器）、tcp 17880（签票）都没被占；本套自己在跑时占着算 ✅ | 关掉占用的进程（`lsof -i :<端口>`），或换端口（见上） |
| 13 | App 版本够新 | 脚本判断不了，固定打 ⚠️ 提醒：要支持「本机发现」的 Mac 版 App | 更新 App |

另外：`--name` 跟本机已有的 bot 重名（`~/.claude/closecrab/<名字>/` 存在但不是本脚本建的）也是 ❌。

第 2、6、7 项故意**真调一次**，而不是去查 IAM 角色。权限、API 开没开、区域对不对、模型名对不对、配额够不够，
这些问题一次真调全能暴露；只看角色的话，会漏掉组织策略、区域、配额这一类毛病。
每次 `--check` 的花费约等于一次最短的 agy 提问、念一句话、识别两遍两秒录音，可以忽略。整套约 15 秒。

## 怎么保证不碰线上

| 防线 | 做法 |
|---|---|
| 指向模拟器 | bot 和签票服务都带 `FIRESTORE_EMULATOR_HOST=127.0.0.1:8080`；google-cloud-firestore 见到它就只连本机 |
| 假项目 | `FIRESTORE_PROJECT=demo-closecrab-local`。`demo-` 前缀的项目在 Google 侧不存在，哪条路漏了模拟器也写不进任何真实资源 |
| 硬检查 | `CLOSECRAB_LOCAL_MODE=1` 时，`closecrab/constants.py`（每个进程都会 import）和 `gcp_env.firestore_client()` 核对上面两条，不满足**直接抛异常、拒绝启动** |
| 盖住 `~/.zshenv` | `run.sh` 每轮都 source `~/.zshenv`（那里常有真实的 `FIRESTORE_PROJECT`），所以它接着 source `CLOSECRAB_LOCAL_ENV_FILE` 指向的 `bot.env`，把本地配置盖回来 |
| 密钥 | LiveKit 两把密钥在本地模式下取环境变量（`LIVEKIT_API_SECRET` / `CC_NATIVE_SECRET`），不碰 Secret Manager；**只在 `CLOSECRAB_LOCAL_MODE=1` 时认**，线上机器环境里多出同名变量也不会顶掉 Secret Manager |
| 只听回环 | SFU `--bind 127.0.0.1`、媒体 UDP 只绑 127.0.0.1；签票服务本地模式下监听地址不是回环就拒绝启动，并且只收 Host 为回环地址的请求（挡 DNS rebinding） |

### 为什么不用 `livekit-server --dev` 自带的 devkey / secret

那对密钥人人都知道。谁拿到都能自己签一张票，而浏览器里的任何网页都能连 `ws://127.0.0.1:7880` ——
等于任何网页都能进房间给 bot（带工具执行权限的 agent）下指令。所以 SFU 仍用 `--dev`（开发日志、回环），
但 key 是 `lk-local`、secret 是第一次 `up` 时随机生成的 48 位十六进制，经环境变量 `LIVEKIT_KEYS` 传进去（不上命令行）。

同理，SFU 的 ICE-TCP 端口（7881）关掉了：它的监听器不认绑定地址、一开就是全部网卡。回环上 UDP 不会被挡，不需要 TCP 兜底。

### 为什么 bot 的主通道是 host（`feishu_link: off`）而不是 `web`

早先有只开 LiveKit 的线上 bot 借 `web` 当主通道，代价是多开一个 HTTP 端口（监听回环时默认不要求令牌）。
放在无浏览器的 VM 上无所谓，放到笔记本上，任何网页都能往 `127.0.0.1:<端口>/api/chat` POST 指令。
**2027-01-01 17:50 起改回跟其他 bot 一样**：主通道用共用处理流程（host，原名 feishu，2027-01-01 改名；`active_channel: feishu` 仍兼容），`feishu_link: off` 不连飞书也不发飞书；App 的消息经 `host_turn` 走同一条路，所以打字也按语音模式名单回语音，跟老 bot 行为一致。当初另造的 headless 主通道（`active_channel: livekit`）已删除，`main.py` 遇到它会报错退出并提示迁移。

## 种子数据（`scripts/local-stack-seed.py`，幂等）

`up` 每次都跑，**只补缺的字段、不改已有的**（用户在 App 里改过的名字、头像、音色都保留）：

| 文档 | 内容 |
|---|---|
| `bots/<名字>` | `worker_type: agy`、`model: auto`（`LOCAL_STACK_MODEL` 可改）、`active_channel: host`（跟其他 bot 同一套共用处理流程，`feishu_link: off` 不连飞书；按旧名 `feishu` 种过的会被改成 host、`channels.feishu` 复制到 `channels.host`）、`channels: {livekit: {enabled: true}, host: {占位 app_id/app_secret, allowed_open_ids/voice_mode_users: [ou_local_owner]}}`，另在 bot 状态目录写 `user_chats.json` 的主人会话占位、`stt_engine: chirp3`、`livekit.stt_provider: chirp3_stream`、`tts.voice: Orus`（`LOCAL_STACK_VOICE`）、`display_name`、`avatar`、`feishu_link: off`、`gbrain_index.enabled: false`、`allowed_user_ids: []`。**没有任何凭据** |
| `config/livekit` | `url: ws://127.0.0.1:7880`、`api_key: lk-local`、`allowed_rooms: <名字>`（每次按 stack.env 覆盖） |
| `config/global` | `tts.voice`、`gcp_project`（Vertex 项目） |
| `rooms/<名字>` | 房间名单，先登记成 `enabled: true`，所以 bot 还没起来时 App 也能看到它（离线）、签票服务也肯签票 |

线上房间名单在独立的 `livekit` 库；本地放进 `(default)`，因为**模拟器的官方导出只导 `(default)` 库**，
命名库的数据存不下来。`rooms` 集合名跟主库集合不冲突。库名由环境变量 `LIVEKIT_ROOMS_DATABASE` 决定
（bot 的 `livekit/registry.py` 和签票服务认同一个变量，线上不设、默认 `livekit`）。

## 本地模式的环境变量

| 变量 | 谁认 | 本地值 |
|---|---|---|
| `CLOSECRAB_LOCAL_MODE` | constants / gcp_env / secrets / 签票服务 | `1` |
| `FIRESTORE_EMULATOR_HOST` | google-cloud-firestore、签票服务 | `127.0.0.1:8080` |
| `FIRESTORE_PROJECT` / `FIRESTORE_DATABASE` | constants / gcp_env | `demo-closecrab-local` / `(default)` |
| `LIVEKIT_ROOMS_DATABASE` | livekit_registry、签票服务 | `(default)` |
| `LIVEKIT_API_SECRET` / `CC_NATIVE_SECRET` | secrets.py（仅本地模式）、签票服务 | 随机生成 |
| `GOOGLE_CLOUD_PROJECT` | 听写 / 朗读 | gcloud 默认项目 |
| `CLOSECRAB_LOCAL_ENV_FILE` | run.sh | `~/.closecrab-local/<名字>/bot.env` |
| `CLOSECRAB_CRON_PID_FILE` / `CLOSECRAB_CRON_LOG` | run.sh、cron-daemon.py | 本套目录里 |
| `LOCAL_NAME` / `LOCAL_ROOM` / `LOCAL_SECRET_FILE` | 签票服务（发现接口） | 名字 / 房间 / 密钥文件路径 |
| `LOCAL_STACK_*` | local-stack.sh | 端口、模型、音色、java / livekit 路径、存档间隔（`LOCAL_STACK_SAVE_INTERVAL`，秒） |

---

## 给 App 的接口（Mac 版 CloseCrab App 照这一节做）

房间里的一切（RPC、参与者属性、`lk.chat` / `cc.voice` / `lk.transcription` 等数据流）跟线上**完全一样**，
见 [`livekit-cross-end-contract.md`](livekit-cross-end-contract.md)。本地版只多了「怎么发现、怎么取票」：

### 1. 发现：`GET http://127.0.0.1:17880/api/local/info`

不鉴权，只回不敏感的东西。连不上（connection refused）＝本机没有在跑的一套，不加 bot。

```json
{
  "local": true,
  "version": 1,
  "name": "小助",
  "room": "小助",
  "display_name": "小助",
  "avatar": "🦀",
  "registered": true,
  "online": true,
  "ready": true,
  "wsUrl": "ws://127.0.0.1:7880",
  "tokenBaseUrl": "http://127.0.0.1:17880",
  "secretFile": "~/.closecrab-local/小助/native_secret",
  "at": 1798790357665
}
```

| 键 | 含义 |
|---|---|
| `local` / `version` | 恒为 `true` / 当前 `1`。App 见到 `local: true` 才当本地套件处理 |
| `name` / `room` | bot 名 / 房间名（相同） |
| `display_name` / `avatar` | 名片，同 `/api/rooms` 里那两项 |
| `registered` | 房间名单里有没有它（种子数据就登记了，正常恒为 true） |
| `online` / `ready` | SFU 上房间在不在 / bot 本体（`<房间>-speaker`）在不在房间里。`null` ＝ 查不到 SFU |
| `wsUrl` | LiveKit 信令地址（取票返回的 `serverUrl` 也是它） |
| `tokenBaseUrl` | 取票和房间列表的根地址，下面两个接口拼在它后面 |
| `secretFile` | 共享密钥文件，`~` 开头，要用**真实的用户主目录**展开（见下） |

建议：App 启动、回前台、刷新房间列表时探测一次（超时 1 秒）；本地 bot 作为一个**独立的服务器条目**
加进聊天列表（根地址 `tokenBaseUrl`、密钥来自 `secretFile`），跟线上那一组互不影响。

### 2. 鉴权：HMAC，跟线上一字不差，只是密钥不同

- 密钥：`secretFile` 文件的内容去掉首尾空白（64 位十六进制字符串，**按 UTF-8 字节当 HMAC key**，跟线上一样，不要按十六进制解码）。
- 每个请求带 `X-CC-Ts`（秒级 Unix 时间）和 `X-CC-Sig = hex(HMAC-SHA256(密钥, "<scope>:<ts>"))`，
  scope 对取票是房间名、对房间列表是字面量 `rooms`。时间戳只收 ±300 秒。
  —— 就是现在 `CCEndpoint.signedHeaders(scope:)` 的算法，只把 `CCStore.sharedSecret` 换成本地那把。
- **不用**带 `X-CC-Entry`（本地没有 Caddy），带了也不影响。
- 为什么选「随机密钥 ＋ 0600 文件」而不是「回环免鉴权」：回环免鉴权等于本机任何进程（以及经 DNS rebinding
  的网页）都能拿到票进房间给 agent 下指令；文件权限 0600 把它限制在当前用户，而且 App 代码路径跟线上完全一样。

**Mac 沙箱里读这个文件**（App 开了 `ENABLE_APP_SANDBOX`，默认读不到沙箱外的文件）：

1. 首选：entitlements 加只读的临时例外，放开这一个目录
   ```xml
   <key>com.apple.security.temporary-exception.files.home-relative-path.read-only</key>
   <array><string>/.closecrab-local/</string></array>
   ```
   沙箱里 `NSHomeDirectory()` 返回的是容器目录，展开 `~` 要用真实主目录（`getpwuid(getuid())->pw_dir`）。
   entitlement 一变签名就变，受管控 Mac 上可能要重新放行。**这条待实测。**
2. 兜底：设置页里让用户粘贴 —— 终端跑 `scripts/local-stack.sh secret`（macOS 可以 `| pbcopy`）。

### 3. 房间列表：`GET {tokenBaseUrl}/api/rooms`

签名 scope `rooms`。返回跟线上同一个形状：`{"rooms":[{name, online, ready, participants, avatar, voice, lecture_media, display_name?, profile_rev?}], "at": …}`。
本地只会有一个房间。

### 4. 取票：`POST {tokenBaseUrl}/api/token?room=<房间>`

签名 scope 是房间名，body 发 `{}`（空 body 会 500，同线上）。返回：

```json
{"serverUrl": "ws://127.0.0.1:7880", "roomName": "小助", "participantName": "user", "participantToken": "<JWT>"}
```

拿 `serverUrl` ＋ `participantToken` 连 LiveKit，之后一切同线上。票 15 分钟有效（只在建连时校验）。

### 5. 错误码（文案会原样出现在响应正文里）

| 码 | 正文 | 原因 |
|---|---|---|
| 401 | `缺少 X-CC-Ts / X-CC-Sig` / `时间戳超出 ±300 秒，检查设备时钟` | 没签名 / 时钟 |
| 403 | `签名不匹配` | 密钥不对（比如 `down` 后删过数据目录，密钥重新生成了） |
| 403 | `本地模式只接受回环地址的 Host` | 用了 127.0.0.1 / localhost / ::1 以外的主机名 |
| 400 | `room not allowed: …` | 房间名不是本地那个 |

### 6. 注意

- 地址都是明文 `http://` / `ws://` 回环。如果 ATS 拦了，Info.plist 加 `NSAppTransportSecurity → NSAllowsLocalNetworking = YES`（待实测是否需要）。
- iPhone 访问不到 Mac 的 127.0.0.1，这一版只有 Mac 版 App 能用。
- 自测：Mac 上 `python3 scripts/local-stack-probe.py --say "你好"` 走的就是上面 1–4 步加一句 `lk.chat`，App 行为应与它一致。

---

## 已知限制

- **只有这台 Mac 能用。** 服务都绑在 127.0.0.1 上，iPhone 看不到 Mac 的 localhost。
  以后真要让手机连，得另外做局域网发现和鉴权，这一版不做。
- **不是完全离线。** 断开的只是 Firestore 和线上 SFU；听写、朗读要调 Vertex，Antigravity 本身也要联网。
  bot 启动时的 Vertex 预热、会话起标题也照常走 Vertex。`~/.zshenv` 里如果有 CC Pages / GCS 桶的配置，
  本地 bot 发页面、传文件照样会用它们 —— 那是云端资源，不是 Firestore。
- **跟其他 bot 隔离。** 本地 bot 收不到也发不出收件箱消息（模拟器里只有它自己），cron、watch-task 只在本机生效。
- **存档有间隔。** 模拟器数据在内存里：`down` 会存档，运行时每 60 秒存档一次（写临时目录、再原子替换）；
  强杀（`kill -9`）、断电会丢掉最后一次存档之后的数据。
- **并发事务会锁超时。** 实测 5 个并发事务撞同一个文档时模拟器会锁超时；单机一个 bot 够用，
  别在本地套件上压 cron / inbox 这类竞争点。
- **模拟器吃内存。** Linux VM 上实测常驻约 375 MB（`-Xmx512m` 封顶）；Mac 上早先实测约 130 MB，以实际为准。
- **一次只跑一套**，端口固定；要并行多套得给每套换端口，而 App 只探测 17880。
- 非 ASCII 名字（比如「小助」）还没实测过，VM 上测的是 `localtest`。出问题先换成英文名。
- bot 和普通 bot 一样会把 `~/.claude/projects/.../memory/MEMORY.md` 注入 agy 的 system prompt。

## Linux 上测（开发用）

同一个脚本在 Linux 上也能跑：装 JDK 21（系统包或 Temurin tarball，`LOCAL_STACK_JAVA` 指过去）和
livekit-server 二进制（`LOCAL_STACK_LIVEKIT`），其余同上。**跟线上 bot 同机时**：名字别跟线上 bot 重名，
端口先 `ss -ltnu` 看一眼，线上进程一个都不会碰（本套只停自己 pid 文件里的进程）。
