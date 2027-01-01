# 本地一键版 CloseCrab（MacBook）· 使用文档

> **状态：设计稿，脚本还没写。** 先把用法和效果定下来。Firestore 本地模拟器在受管控 Mac 上的可行性
>（两个库并存、实时监听、事务、存档恢复）正在验证，结论出来后回填到「已知限制」。

## 一句话

在自己的 MacBook 上敲一条命令，本机就跑起一整套 CloseCrab：LiveKit SFU、签票服务、一个 bot。
Mac 版 CloseCrab App 会自动发现它，聊天列表里多出一个 bot，名字是启动时起的那个。
这套东西**不连云端 Firestore，也不连 lk-hk**，跟别的 bot 没有任何交互。

## 命令

```bash
scripts/local-stack.sh --check            # 只检查环境，什么都不启动
scripts/local-stack.sh up --name 小助      # 一键拉起（默认先跑一遍 --check，过了才启动）
scripts/local-stack.sh status             # 各组件在不在、端口、数据目录
scripts/local-stack.sh down               # 全部停掉（先把 Firestore 数据存档再退）
scripts/local-stack.sh logs [组件]         # 看日志：sfu / firestore / token / bot
```

`--name` 只在第一次 `up` 时需要，之后记在数据目录里，不传就沿用。

## 跑起来之后是什么样

```
MacBook
├─ LiveKit SFU        127.0.0.1:7880   开发模式，自带开发密钥，不用证书
├─ Firestore 模拟器    127.0.0.1:8080   代替云端 Firestore（bot 配置、日志、聊天影子、房间名单）
├─ 签票服务            127.0.0.1:<端口>  跟 lk-hk 上的同一份代码，指向本机 SFU 和模拟器
└─ bot「小助」         worker = Antigravity（agy），大脑走 Antigravity
      ↑
CloseCrab App（Mac 版）启动时探测本机签票端口 → 通了就在聊天列表里加「小助」
```

- 数据放在 `~/.closecrab-local/<名字>/`：模拟器存档、bot 日志、聊天记录。`down` 时存档，`up` 时读回来。
- 说话和听写照常，跟云端版本一样：听写走 Chirp 3（Cloud Speech-to-Text v2），Gemini 听写兜底；
  朗读走 Vertex 上的 `gemini-3.8-flash-tts`。

## `--check` 查什么

每一项打印 ✅ / ❌ / ⚠️，❌ 会附上怎么修。有 ❌ 时退出码非零，`up` 不会启动。

| # | 检查项 | 怎么判 | 没过怎么办 |
|---|---|---|---|
| 1 | Antigravity 装了 | `agy` 在 PATH 或 `~/.local/bin/agy` | 按 Antigravity CLI 官方安装脚本装 |
| 2 | Antigravity 登录了 | 登录凭据文件在，并且真发一句最短的提问能回来 | `agy login` |
| 3 | ADC 登录了 | `gcloud auth application-default print-access-token` 能拿到 token | `gcloud auth application-default login` |
| 4 | 指定了计费项目 | `gcloud config get project` 有值，ADC 的 quota project 跟它一致 | `gcloud config set project <项目>`，再 `gcloud auth application-default set-quota-project <项目>` |
| 5 | 两个 API 开了 | 项目里 `aiplatform.googleapis.com`、`speech.googleapis.com` 都是 enabled | `gcloud services enable …`（要有项目权限） |
| 6 | 朗读能用 | **真调一次** `gemini-3.8-flash-tts` 念一个词，拿到音频 | 看报错：权限、区域、模型名 |
| 7 | 听写能用 | **真调一次** Chirp 3，识别脚本自带的一秒录音；再真调一次 Gemini 听写兜底 | 同上；Chirp 3 部分语言只在指定区域有 |
| 8 | Java 能跑 | `java -version` 正常返回（受管控 Mac 上 [REDACTED] 可能直接杀掉） | 走正规渠道放行或安装，**不绕过 [REDACTED]** |
| 9 | 模拟器工具在 | `firebase --version` 能跑，模拟器 jar 已下载 | `npm i -g firebase-tools` |
| 10 | LiveKit 在 | `livekit-server --version` 能跑 | `brew install livekit` |
| 11 | Python 依赖齐 | 能 import `google.cloud.firestore`、`livekit` 等 CloseCrab 依赖 | `pip install -r requirements…` |
| 12 | 端口空着 | 7880/7881（SFU）、8080（模拟器）、签票端口都没被占 | 关掉占用的进程，或者换端口 |
| 13 | App 版本够新 | Mac 版 App 支持本机发现（版本号待定） | 更新 App |

第 6、7 项故意**真调一次**，而不是去查 IAM 角色。权限、API 开没开、区域对不对、模型名对不对、配额够不够，
这些问题一次真调全能暴露；只看角色的话，会漏掉组织策略、区域、配额这一类毛病。
每次 `--check` 的花费约等于念一个词再听一秒录音，可以忽略。

## 已知限制

- **只有这台 Mac 能用。** 服务都绑在 127.0.0.1 上，iPhone 看不到 Mac 的 localhost。
  以后真要让手机连，得另外做局域网发现，这一版不做。
- **不是完全离线。** 断开的只是 Firestore 和 lk-hk；听写、朗读要调 Vertex，Antigravity 本身也要联网。
- **跟其他 bot 隔离。** 本地 bot 收不到也发不出收件箱消息（模拟器里只有它自己），cron、watch-task 只在本机生效。
- 模拟器数据默认在内存里。`down` 会存档，脚本运行时也会定时存档；但强杀、断电会丢掉最后一次存档之后的数据。
- Firestore 模拟器的可行性（两个库并存、实时监听、事务、存档恢复）还在验证，结论出来前本文其余部分都可能改。
