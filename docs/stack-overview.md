# 全栈总览 —— 几个仓库怎么拼在一起

这一页是入口：在用的有哪几个仓库、谁负责什么、谁依赖谁、各自怎么跑测试。
**要改某一块之前先看这里，别猜它住在哪。** 部署步骤见 [`stack-deploy.md`](stack-deploy.md)。

> **2027-01-02 更新**：在用的只剩 3 个仓库。实时语音助手（livekit-gemini-agent）、数字人（liveavatar-gateway、LiveAvatar fork）、
> 网页版语音界面都已归档，登记在 [`ARCHIVED.md`](ARCHIVED.md) 的「配套仓库与服务」一节。下文只写在用的部分。

---

## 一、在用的仓库

| 仓库 | 可见性 | 管什么 |
|---|---|---|
| **CloseCrab**（本仓库） | public | Bot 框架：7 种 worker；飞书 / Discord 文字 / 钉钉 / web 通道；App 通道；STT / TTS；定时与盯梢；bot 间收件箱；LiveKit 签票服务（`infra/native-token/`） |
| **[agent-starter-swift](https://github.com/yangwhale/agent-starter-swift)** | public（fork） | iOS / macOS 客户端，fork 自 `livekit-examples/agent-starter-swift`。聊天页消息流的设计正本在本仓库 [`docs/app-chat-pipeline-design.md`](app-chat-pipeline-design.md)，跨端接口见 [`livekit-cross-end-contract.md`](livekit-cross-end-contract.md) |
| **[gpu-tpu-pedia](https://github.com/yangwhale/gpu-tpu-pedia)** | public | 调研、实测、优化实录。**只放知识，不放可部署代码**，不参与运行 |

### 为什么这么拆

- **App 是 fork**：上游示例会更新，我们的改动要能跟着合。塞进本仓库就再也跟不上上游了。
- **`livekit-agents`（Python 库）不 fork**，纯依赖，直接升版本号。

---

## 二、依赖关系

```
   ┌──────────────────────┐          ┌──────────────────────┐
   │ agent-starter-swift  │          │ 签票服务              │
   │ （iOS / macOS App）  │── 取票 ──▶│ infra/native-token/   │
   └──────────┬───────────┘          └──────────┬───────────┘
              │ WebRTC                          │ 只读房间名单
   ┌──────────▼───────────┐          ┌──────────▼───────────┐
   │ LiveKit SFU（自建）   │          │ Firestore 库 livekit  │
   └──────────▲───────────┘          └──────────▲───────────┘
              │ 进房（App 通道 ＋ 语音输出）         │ 启动登记 ＋ 心跳
   ┌──────────┴─────────────────────────────────────┴───────────┐
   │ CloseCrab bots（一个 bot 一个房间，房间名 ＝ bot 名）          │
   └───────────────────────────┬────────────────────────────────┘
                               │ 配置 · 日志 · 收件箱 · 定时任务
                     ┌─────────▼─────────┐
                     │ Firestore 主库     │
                     └───────────────────┘

   gpu-tpu-pedia ── 只放实测与实录，不参与运行
```

- App 和 bot 都只跟 LiveKit SFU 打交道，彼此不直连。
- 签票服务只读独立的 `livekit` 库，**碰不到主库**（主库里有渠道令牌和部署密钥）。
- bot 签进房 JWT 用的密钥从 Secret Manager 读（`livekit-api-secret`），读不到这一路就不起，不回退别处。

---

## 三、现有功能覆盖

| 功能 | 在哪 | 备注 |
|---|---|---|
| 多平台聊天 bot | CloseCrab | 飞书 / Lark、Discord 文字、钉钉、web；每个 bot 一个 active 通道 |
| 7 种 worker | CloseCrab | claude / gemini / agy / jetski / openclaw / kilo / dsh，按 `worker_type` 切，重启生效 |
| Bot 间协作 | CloseCrab | Firestore 收件箱 ＋ 多阶段任务协议 ＋ 汇报经理 |
| 定时与盯梢 | CloseCrab | `cron-tool.py` / `watch-task.py`，共用一条 timeline |
| 语音输入（STT） | CloseCrab | 聊天平台的语音消息、App 的按住说话 |
| 语音输出（TTS） | CloseCrab | 飞书语音模式整段合成；App 里朗读回复、可暂停 / 快进 / 重播 |
| iOS / macOS 客户端 | agent-starter-swift | 多房间、按住说话、回复回放、图片文件、A2UI 卡片、三档语音模式 |
| 本地一键版 | CloseCrab | Mac 上一条命令起 SFU ＋ Firestore 模拟器 ＋ 签票 ＋ bot，见 [`local-mac-stack.md`](local-mac-stack.md) |

**已经没有的**：App 里的「语音通话」实时助手、数字人、网页版语音界面、Zello 对讲、Discord 语音频道 —— 见 [`ARCHIVED.md`](ARCHIVED.md)。

---

## 四、每个仓库怎么跑测试

**各家不一样，这一条经常被忽略。**

| 仓库 | 命令 | 备注 |
|---|---|---|
| CloseCrab | `python3 -m pytest -q`（仓库根；快速子集加 `-m "not slow"`）；部署后体检 `scripts/closecrab-smoke-test.sh <bot> --json --actions` | 标记和 xfail 清单见 [`testing.md`](testing.md)，CI 见 [`ci.md`](ci.md) |
| agent-starter-swift | `python3 tools/run-offline-tests.py`（离线纯逻辑测试；Linux 上走 Docker 里的 Swift 工具链） | 要编译 App 本体得用 Xcode，见该仓库 README |

跨端接口两边各有一份对拍：本仓库 `tests/test_app_contract.py` 扫描服务端实际注册 / 发出的接口，跟正本 `contracts/app-livekit.v1.json` 逐项比；
App 端怎么读同一份正本见 [`app-contract-swift.md`](app-contract-swift.md)。

---

## 五、改动边界

| 想改什么 | 去哪个仓库 | 注意 |
|---|---|---|
| bot 行为、通道、worker、语音 | CloseCrab | |
| App 和服务端之间的接口 | 先改 CloseCrab 的 `contracts/app-livekit.v1.json`，再两边实现 | 加字段 ＝ 小版本，改 / 删 ＝ 大版本，流程见契约文档第 0 节 |
| App 界面 / 交互 | agent-starter-swift | 保留 upstream remote，别让 fork 漂太远 |
| 签票服务 | CloseCrab `infra/native-token/` | 改完要在 SFU 那台机器上重装 |
| 实测数据、调研结论 | gpu-tpu-pedia | 不放可部署代码 |

全栈状态巡检脚本：`scripts/stack-check.sh`（注意：它目前还会检查已归档的仓库和服务，那几项报缺是预期的）。
