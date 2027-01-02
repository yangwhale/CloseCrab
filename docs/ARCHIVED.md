# 归档功能登记

停用但将来可能恢复的功能，从主代码树移除后在这里登记。每一项都有一个 git tag
（`archive/<功能>-<日期>`）指向**移除前**的提交，恢复时从那个 tag 取文件。
以后可能还要用的（Zello、Discord 语音）另有一个长期分支 `archive/<功能>`，**优先从分支恢复**，
tag 只是冗余指针（两者指向同一个提交）。

恢复的通用做法：

```bash
# 有长期分支的（优先）
git fetch origin archive/<功能>
git checkout origin/archive/<功能> -- <下面列的文件>
# 只有 tag 的
git fetch --tags
git checkout archive/<功能>-<日期> -- <下面列的文件>
# 再按该项「恢复时还要做」一节把调用点接回去、补配置，跑它自带的测试
```

整块接回（文件 ＋ 全部调用点）最省事的是在 main 上 `git revert` 该项的移除提交（提交标题见各项）；
冲突多了再退回上面按文件取、手工接调用点的做法。

---

## Gemini Live 语音桥（Discord 侧）

| 项 | 内容 |
|---|---|
| 是什么 | 把 Discord 语音频道里解密后的 PCM 直接喂给 Gemini Live（双向流），让 Gemini 在 Discord 里实时对话、调工具、必要时经 inbox 把活转给 bot 本体；交付过程写 `/tmp/gemini-live-delivery-<bot>.log` |
| 为什么归档 | 2026-12-09 语音架构收拾后 Gemini 语音助手整体归档；所有 bot 的 Discord 语音开关（`channels.discord.voice_sidecar`）都是关的；它发 inbox 用的 `<bot>-voice` 发件人 2027-01-01 起已不再被信任 |
| 最后可用的提交 / tag | `ca6a304` → `archive/gemini-live-bridge-20270102` |
| 移除的文件 | `closecrab/voice/gemini_live_bridge.py`、`closecrab/voice/personas/`、`scripts/live-bridge-toolcheck.py`、`scripts/voice-latency-report.py`；测试 `test_gemini_live_config_reload.py`、`test_voice_silent_completion.py`（这两个需在合并时删除） |
| 恢复时还要做 | 接回三处调用：`discord_voice_sidecar` 的 STT sink `write()` 里 `feed_discord_pcm(mono)`、`maybe_start_discord_voice_sidecar` 里预热 `get_bridge()`；`livekit_io.CloseCrabLLM` 里三处 `_log_delivery`（可选，只是交付日志） |
| 依赖的配置 | 环境变量 `GEMINI_API_KEY`（或 `GOOGLE_GENAI_API_KEY` / `GOOGLE_API_KEY`，必须是 `AIza` 开头的 API key）；运行时热切换文件 `/tmp/gemini-live-{model,thinking,vocab,voice}.txt`；人格文件 `~/.closecrab/voice-persona/<bot>.md`（没有则用仓库里的 `personas/`）；前提是 Discord 语音 sidecar 已开（`/discordon`） |

> 跟 `infra/livekit/agent/`（LiveKit 房间里的 Gemini 语音助手）不是一个东西，那个不在本次移除范围。
> Discord 语音自己的 STT → `CloseCrabLLM` → TTS 那条路不依赖本桥，仍在。

---

## Zello 对讲 ＋ HLS 直播

| 项 | 内容 |
|---|---|
| 是什么 | `closecrab/voice/zello_voice_sidecar.py`（1532 行）：Zello Channel API 收发语音（收：Opus → STT → 注入主通道；发：复用 TTS → Opus → Zello），同一文件里还有 HLS 直播（ffmpeg 推 HLS 分片，`/hlson` `/hlsoff`） |
| 为什么归档 | 所有 bot 的 `channels.zello.enabled` 都是 false 或没设，`hls_enabled` 没有一个是 true；归档前（2027-01-02）查本机各 bot 最近 7 天日志，Zello 只有启动时「未配置」两行，TTS 出口日志一直是 `zello=False` |
| 长期分支 / tag | 分支 **`archive/zello`**（优先）；tag `archive/zello-20270102`（冗余）。两者都指向 `a64b940`（移除前的 main） |
| 移除提交 | main 上标题为 `archive(zello): ...` 的那个提交 |
| 移除的文件 | `closecrab/voice/zello_voice_sidecar.py` |
| 改掉的调用点 | `playback/output.py`：zello sink、`_zsv` / `_zello_online` / `_zello_write`、`_on_progress` 里播完时的 `zello_signal_done_threadsafe` 和它用的 `_last_active`，`outlets()` 去掉 `"zello"` 键（sidecar 两处「TTS 出口」日志跟着改，**日志格式从 `discord= zello= livekit=` 变成 `discord= livekit=`**）；`bot/voice_client.py`：`start` / `stop` 里的 Zello、`enable` / `disable` 的 `"zello"` `"hls"`、`say` / `say_route` 的 `zello_fallback` 参数和返回值 `"zello"`；`core/speech.heard_live` 的 `zello_took`；`bot/speaking.py`、`bot/self_restart.py`、`channels/app/protocol.py` 的调用；`channels/host/`：`/zelloon` `/zellooff` `/hlson` `/hlsoff` 四个命令（`core/text_commands.py` 一并删）、Zello 桥注册；`inject_synthetic_text(source=)` 默认值从 `"zello-stt"` 改成 `""`（合成 id 变成 `injected-<…>`） |
| 恢复时还要做 | 把上一格的调用点接回去（最省事是 revert 移除提交）。**排他闸门不能丢**：全网只有一个 Zello 账号，同账号双登会互踢、被踢的一方重连，2026 年 6～7 月实测峰值 12396 次/天；`start_sidecar` 里先查 Firestore 有没有别的 bot 占着那段必须跟着回来。开发者 token 由本地私钥每次登录现签，不要写死 |
| 依赖的配置 | Firestore `config/zello`（username / password / channel / network）、`bots/{name}.channels.zello.enabled`、`bots/{name}.hls_enabled`（**这几个字段都没删**，留在 Firestore 里无人读）；本机 ffmpeg、libopus（ctypes 直接调，不走 pip 包）；HLS 还依赖 CC Pages 的挂载目录和反代把 `/assets/live/*` 转到本机端口 |
| 没动的 | `tools/cc_api_live.py`（CC Pages API 里 serve HLS 分片和 SSE 的路由）：它是另一个服务的一部分，还带 SSE 事件，这次不碰；没有 ffmpeg 往里写，路由只会返回 404 |

---

## 待归档（还没动，原因见下）

下面这项按方向应当归档，但它们跟统一播放器 / LiveKit 共用的代码缠在一起，**这次没移除**。
要做需要改共用代码，建议白天单独做、带着实机 LiveKit 语音回归。
完整改法（含网页 `/voice` 通话、数字人两项）、风险和跟搬家的先后顺序见 [`architecture.md`](architecture.md) 第四节。

### Discord 语音通道专用代码

- 是什么：`discord_voice_sidecar.py` 里只为 Discord 语音服务的部分：py-cord 连接与心跳、
  DAVE/MLS 解密与自愈、SSRC 推断、RTCP / Opus 丢包账本、STT sink 与 AgentSession、
  FunASR A/B、语音语料落盘、`/discordon` `/discordoff`。大致是文件后半（「语音接收」以后）。
- 现状：所有 bot `channels.discord.voice_sidecar` 为 false / 未设。
- 为什么这次没移除：文件名有误导——前半是**所有出口共用**的 TTS 分批、回复合成流水线、
  说话队列、重播 / 暂停 / 跳过、播放进度，LiveKit 和 App 全靠它。要归档得先把共用部分拆到
  独立模块（例如 `voice/speak_pipeline.py`），再把 Discord 专用的后半整体移走；`playback.py`
  的 discord sink、`bot_voice_client` 的 `_dvs()` 调用、`livekit_io`（`CloseCrabLLM` 只被
  Discord 语音用）也要跟着处理。约 20 个测试直接 import 这个模块，拆分时要一起改。
  这是一次重构，不适合在「行为零变化」的清理里顺手做。

---

## 直接删除（确定不用，不打 tag）

| 删了什么 | 为什么 |
|---|---|
| `closecrab/workers/gemini_cli.py` | 早已不被 import，`_create_worker` 没有分支；ACP 版 `gemini_acp.py` 取代。测试 `test_gemini_worker.py` 需在合并时删除 |
| `closecrab/channels/feishu_streaming_card.py` | 流式卡片 PoC 第一阶段，从没接进主通道，零引用 |
| `closecrab/voice/discord_stt_receive.py.disabled` | 已封存的旧 Discord 收音实现，不可 import |
| `scripts/gbrain-usage-monitor.py`、`scripts/gbrain-injection-audit.py`，deploy.sh 的 `install_gbrain_monitor` | 统计 `mcp__gbrain__*` 调用；GBrain MCP 2026-08 已摘掉，结果恒为 0 |
| `scripts/stt-ab-report.py`，sidecar 里 `_stt_ab_save_utterance` 等 | 落盘函数没有调用方，报告脚本解析的日志行再也不会出现 |

以上文件都能从 `ca6a304` 取回。
