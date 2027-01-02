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

整块接回（文件 ＋ 全部调用点）最省事的是在 main 上 `git revert` 该项的移除提交（提交标题见各项，
`git log --grep 'archive(zello)'` 这样找）；冲突多了再退回上面按文件取、手工接调用点的做法。

长期分支怎么用：
- 分支建的时候就是移除前的 main，**是 main 的祖先**，所以直接 `git merge archive/<功能>` 什么都不会发生 ——
  要整块接回用上面的 revert。
- 以后要在归档功能上继续开发：在分支上提交，回到 main 时 revert 移除提交、再 `git cherry-pick` 分支上的新提交
  （或者把分支 rebase 到 revert 之后的 main 上再合）。
- 2027-01-02 这批的分支和 tag 先只在本地建，审完再推：
  `git push origin archive/zello archive/discord-voice`，
  `git push origin archive/zello-20270102 archive/discord-voice-20270102 archive/web-voice-call-20270102 archive/avatar-20270102 archive/live2d-web-voice-tools-20270102`。

---

## Gemini Live 语音桥（Discord 侧）

| 项 | 内容 |
|---|---|
| 是什么 | 把 Discord 语音频道里解密后的 PCM 直接喂给 Gemini Live（双向流），让 Gemini 在 Discord 里实时对话、调工具、必要时经 inbox 把活转给 bot 本体；交付过程写 `/tmp/gemini-live-delivery-<bot>.log` |
| 为什么归档 | 2026-12-09 语音架构收拾后 Gemini 语音助手整体归档；所有 bot 的 Discord 语音开关（`channels.discord.voice_sidecar`）都是关的；它发 inbox 用的 `<bot>-voice` 发件人 2027-01-01 起已不再被信任 |
| 最后可用的提交 / tag | `ca6a304` → `archive/gemini-live-bridge-20270102` |
| 移除的文件 | `closecrab/voice/gemini_live_bridge.py`、`closecrab/voice/personas/`、`scripts/live-bridge-toolcheck.py`、`scripts/voice-latency-report.py`；测试 `test_gemini_live_config_reload.py`、`test_voice_silent_completion.py`（这两个需在合并时删除） |
| 恢复时还要做 | **先恢复下面的「Discord 语音通道」和「浏览器 `/voice` 语音通话」**（2027-01-02 起这三处调用点本身也归档了）。然后接回三处调用：`discord_voice_sidecar` 的 STT sink `write()` 里 `feed_discord_pcm(mono)`、`maybe_start_discord_voice_sidecar` 里预热 `get_bridge()`；`livekit_io.CloseCrabLLM` 里三处 `_log_delivery`（可选，只是交付日志） |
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

## Discord 语音通道

| 项 | 内容 |
|---|---|
| 是什么 | Bot 常驻 Discord 语音频道：py-cord 连接与心跳、DAVE/MLS 端到端加密（davey / dave.py 两套后端）、SSRC 推断与换号、RTCP / Opus 丢包账本、收音 STT sink ＋ AgentSession（复用 `livekit_io.CloseCrabLLM` 全双工）、FunASR A/B、逐句语料落盘、`/discordon` `/discordoff`；统一播放器里的 discord 出口（持久 source、追帧垫、暂停补静音防 idle 自停）；Discord 文字通道里进语音频道念一段的 `/say` 和 `/leave` |
| 为什么归档 | 所有 bot 的 `channels.discord.voice_sidecar` 都是 false 或没设；归档前（2027-01-02）查本机各 bot 最近 7 天日志，没有任何 DAVE / SSRC / 收音 / 连语音频道的记录，「TTS 出口」日志一直是 `discord=False`。语音只走 LiveKit（App） |
| 长期分支 / tag | 分支 **`archive/discord-voice`**（优先）；tag `archive/discord-voice-20270102`（冗余）。两者都指向 `a64b940`（移除前的 main，Zello 也还在） |
| 移除提交 | main 上标题为 `archive(discord-voice): ...` 的那个提交 |
| 移除的代码 | `closecrab/voice/discord_voice_sidecar.py` 的 Discord 部分（约 3490 行：上面「是什么」列的全部，外加已经没人调用的 `_vc` / `pause_stream` / `resume_stream` / `replay_file` / `rewind_file` / `forward_file`）。**文件本身没删**：前半是所有出口共用的语音线程（TTS 分批与合成、说话队列、重播 / 暂停 / 跳过、进度），LiveKit / App 全靠它，文件名和 logger 名 `closecrab.discord_voice_sidecar` 暂时照旧，拆分改名是 architecture.md 第 8 批的事；`channels/discord.py` 的 `/say` `/leave`；脚本 `scripts/voice-watchdog-check.sh`、`scripts/.seg-probe.sh`（只 grep Discord 收音日志）；测试 `test_opus_toc`、`test_rtcp_ledger`、`test_ssrc_rotation`、`test_voice_loss_position`、`test_voice_zero_frames`、`test_voice_dave_rejoin`、`test_voice_watchdog_survives`、`test_voice_corpus`、`test_voice_boot_verify`、`test_voice_ghost_state` |
| 删掉的依赖 | `requirements/base.in` 的 `PyNaCl`、`davey`、`dave.py`，`base.lock` 同步去掉 `pynacl` / `davey` / `dave.py`（`cffi` / `pycparser` 还被 `cryptography` 用，留着）；`deploy.sh` 无锁兜底清单里的 `PyNaCl` `davey`。`py-cord` 留着（Discord 文字通道） |
| 改掉的调用点 | `playback/output.py`：discord sink、`_discord_online` / `_discord_write` / `_discord_clear`、`ensure_discord_playing`（`begin` / `resume` / `replay` 里各一次）、追帧垫，`outlets()` 只剩 `"livekit"`；sidecar 共用部分：`_get_persistent_source()` 的 6 处唤醒删掉，`stream_speak_text` 和 IPC 入口的闸门从「Discord 或 LiveKit」变成只看 LiveKit，「TTS 出口」日志变成 `livekit=`；`bot/voice_client.py`：`start` 里的 `maybe_start_discord_voice_sidecar`、`enable` / `disable("discord")`，`live_listeners()` 去掉 `"discord"` 键；`core/speech.heard_live` 去掉 `discord_connected`；`channels/host/`：`/discordon` `/discordoff`（`core/text_commands.py` 一并删）；`voice/livekit_io.py` 里往 Discord 语音房文字频道的回显 |
| 没动的 | `set_feishu_bridge`：名字像 Discord 的，其实共用部分拿它发飞书语音进度卡，留着（注释改了）；`channels.discord.tts_voice`：TTS 音色的旧字段，`speech/tts_config.py` 还兼容读；`scripts/voice-corpus-push.py` 和它的测试：飞书语音消息 / App 按住说话的语料（`speech/stt.archive_voice_corpus`）还靠它推，去掉了 `archived_feature` 标记；`BotVoiceClient` 的 `VoiceConfig.channel_type` 字段没人读了，留着免得改 main.py |
| 恢复时还要做 | 最省事是 revert 移除提交（依赖、测试、调用点一起回来）。按文件恢复的话：从分支取回 sidecar 的 Discord 部分要跟现在的共用部分合并（这次只删不搬，共用部分只摘了对 Discord 的调用，`git diff a64b940 -- closecrab/voice/discord_voice_sidecar.py` 就是全部改动），再接回上一格的调用点、装回 `PyNaCl` / `davey` / `dave.py` 并重新生成 base.lock。**Python 3.13+** 还要 `audioop-lts`。开机自启读 `channels.discord.voice_sidecar`，`voice_channel_id` 必填 |
| 依赖的配置 | Firestore `bots/{name}.channels.discord.{token, guild_id, voice_sidecar, voice_channel_id}`（**字段都没删**，`voice_sidecar` 留在 Firestore 里无人读）；环境变量 `DAVE_*`（`DAVE_PY_BACKEND` 等）、`VOICE_RX_DEBUG`、`VOICE_BOOT_VERIFY_*`、`VOICE_DEAF_GRACE_S`、语料 `VOICE_CORPUS*`（`DISCORD_TTS_BACKEND` 名字像但管的是共用 TTS 后端，还在）；本机 libopus |

---

## 浏览器 `/voice` 语音通话（`livekit_io`）＋ 即时应答词库

| 项 | 内容 |
|---|---|
| 是什么 | `closecrab/voice/livekit_io.py`（1452 行）：`LiveKitVoiceIO`，主通道在顶层 `livekit.enabled` 开着时起一个 LiveKit agents worker，飞书里发 `/voice` 拿一条链接、浏览器打开就是双向实时对话（Silero VAD → Chirp / Gemini STT → `CloseCrabLLM` 转给飞书 worker → Gemini TTS）；还有「broadcast page」收音机（文字 voice mode 的回复推一份到浏览器念）。`closecrab/voice/instant_ack.py`（114 行）：模型还在想时先应一声的词库。`closecrab/voice/web/index.html`（247 行）：自带的网页语音端 |
| 为什么归档 | 所有 bot 的顶层 `livekit.enabled` 都没开（有三个 bot 的顶层 `livekit` 里只剩一个 `stt_provider`）；本机近 7 天日志没有 `livekit_io` 的记录。2026-09 起房间 ＋ 网页前端那套就停了，`livekit_io` 当时留着只因为 Discord 语音的 AgentSession 复用 `CloseCrabLLM`，Discord 语音同日归档后再无调用方 |
| tag | `archive/web-voice-call-20270102` → `a64b940`（只打 tag，不留长期分支） |
| 移除提交 | main 上标题为 `archive(web-voice-call): ...` 的那个提交 |
| 移除的文件 | `closecrab/voice/livekit_io.py`、`closecrab/voice/instant_ack.py`、`closecrab/voice/web/index.html` |
| 改掉的调用点 | `channels/host/channel.py`：构造参数 `livekit_config`、`_voice_io`、启动时起 `LiveKitVoiceIO`（含 HMAC secret 回写 Firestore）和退出时收它；`main.py` 不再传 `livekit_config`（`livekit_enabled` 还算，只喂给 `build_system_prompt` 那个早作废的参数）；`channels/host/app_hooks.on_bot_speech` 里推 broadcast page 的两处；sidecar 的 `set_broadcast_reply` / `_broadcast_reply_in_flight`（`hint_allowed` 少一条「LiveKit broadcast 在播」）；`channels/host/commands.py` 的 `_handle_voice_command`。**`/voice` 命令保留，只回一句「浏览器语音通话已停用，语音请用 CloseCrab App」**：从命令表里删掉的话，`/voice` 会落进 `turn.py` 的「语音模式」开关判断、悄悄切语音模式 |
| 挪走的 | `strip_voice_summary_and_file`（4 个 a2ui / ask_user / 表情测试在用）从 `livekit_io` 挪到 `closecrab/ui/tags.py`（没放 `core/speech.py`：它要调 `ui.tags.strip_ui_tags`，core 不能依赖 ui，分层检查会挡） |
| 没动的 | `speech/chirp_stt.py`、`gemini_stt.py`、`gemini_tts.py`（agents SDK 的 STT / TTS 插件，脚本 `voice-corpus-push.py`、`local-stack-voicecheck.py` 还在用）；`bot/tool_voice_phrases.py`（BotCore 的工具提示在用）；`infra/livekit/`（SFU / Next.js 前端 / Gemini Live agent 的安装模板，SFU 还是 App 的传输）；部署工具（`set-livekit`、`install-livekit.sh` 的 frontend / agent 组件、`voice-healthcheck.sh`、quickstart 的浏览器部分）当时没动，**同日在下面「浏览器语音部署工具 ＋ Live2D 素材」一项归档**；依赖 `livekit-agents`、`livekit-plugins-silero`（`speech/stt.py` 用 Silero 判人声、上面几个插件和数字人还在用） |
| 恢复时还要做 | 取回三个文件；`HostChannel` 接回 `livekit_config` 参数、启动 / 退出两段和 `_voice_io`，`main.py` 传回去；`on_bot_speech` 接回 broadcast page 两处和 `set_broadcast_reply` 举旗（**必须 try/finally**，漏落旗会把中间播报永久静音）；`/voice` 接回 `_handle_voice_command`；`livekit_io` 里 `strip_voice_summary_and_file` 改成从 `ui.tags` 导入。浏览器端还要把 `infra/livekit/` 的 SFU ＋ 前端装起来并 `config-manage.py set-livekit <bot> --enable` |
| 依赖的配置 | Firestore `bots/{name}.livekit`（`enabled`、`url`、`api_key`、`frontend_url`、`hmac_secret`、`vertex_*`、`stt_provider`、`stt_phrase_boost`，**都没删**）；Secret Manager `livekit-api-secret` |

---

## 数字人（本人播报那一路）＋ Live2D 网页文件

| 项 | 内容 |
|---|---|
| 是什么 | `closecrab/voice/avatar_link.py`（662 行）：读 App 的数字人开关属性 → 探数字人网关 → 派 `cc-avatar-principal` 进房，并把 bot 的 TTS 音频改道给它（`livekit_out._set_sink`）；`closecrab/voice/avatar_policy.py`（83 行）：转发外部契约包 `closecrab_avatar` 的判定和 `AvatarAudioSink`。`closecrab/voice/web/live2d-demo.html`、`live2d-emotion.js`（466 行）：Live2D 表情模块和 Demo |
| 为什么归档 | 数字人整条线 2026-12-09 停了（网关、GPU worker 都没在跑）。但 `avatar_link` **没有开关**：每次连房间都 attach，装了契约包的机器每次房间属性变化都去探网关。本机近 7 天日志没有任何 `avatar_link` 记录 |
| tag | `archive/avatar-20270102` → `a64b940`（只打 tag，不留长期分支） |
| 移除提交 | main 上标题为 `archive(avatar): ...` 的那个提交 |
| 移除的文件 | 上面三组文件；测试 `test_avatar_link`、`test_avatar_policy`、`test_avatar_ready_gate`、`test_avatar_sink_rotation` |
| 改掉的调用点 | `voice/livekit_out.py`（LiveKit 出声热路径）：`_sink` 全局和 `_set_sink`、`clear()` 里的 `_sink.interrupt()`、`_pump` 里说完一句的 `_sink.end_utterance()` 和「有 sink 就改道」（现在恒发本地音轨，跟原来 `_sink is None` 时逐行等价）、断线 / 卡死时的 `_set_sink(None)`、`local_ready` 里 `choose_mode(avatar=_sink is not None)`（不传 ＝ 默认 False，跟原来一样）、`_session` 里的 `avatar_link.attach(...)` 和收尾的 `avatar_link.reset()`；`scripts/app-livekit-e2e.py` 里桩掉 `attach` 那行；`run.sh` 里 source `~/.closecrab-liveavatar` 那段（只导出数字人网关的环境变量）；`tests/test_livekit_out_gate.py` 的数字人用例 |
| 没动的 | `playback/playstate.choose_mode` 的 `avatar` 参数（共用播放状态接口，动得越少越好；没人传了，恒 False）；token 里的 `can_update_own_metadata`（最早为 `cc.avatar.state` 开，现在 `cc.bot.state` / `cc.status` 也靠它）；外部契约包 `closecrab_avatar`、网关 / 模型仓库（另外的仓库，stack-overview 里已标归档）；`assets/live2d/`（模型资源）、`scripts/download-live2d-models.sh`、`docs/live2d-emotion-system.md`（设计文档）当时没动，**同日在下面「浏览器语音部署工具 ＋ Live2D 素材」一项归档** |
| 恢复时还要做 | 取回 `avatar_link.py`、`avatar_policy.py` 和四个测试；`livekit_out` 接回 `from . import avatar_link`、`_sink` / `_set_sink`、`clear` / `_pump` / 断线三处、`local_ready` 的 `avatar=`、`_session` 里的 `attach` / `reset`（照 tag 里的 `livekit_out.py` 对着改，改动都在这几个函数里）；`run.sh` 接回 source 那段；机器上装契约包 `closecrab_avatar`、配 `~/.closecrab-liveavatar`（`LIVEAVATAR_GATEWAY_URL` / `LIVEAVATAR_KEY_ID` / `LIVEAVATAR_SECRET`）；网关和 GPU worker 起起来。Live2D 文件直接取回即可，没有调用方 |
| 依赖的配置 | 环境变量 `LIVEAVATAR_*`（`~/.closecrab-liveavatar`）；App 写的房间属性（数字人开关）；`config/livekit` 的 url / api_key 和 Secret Manager `livekit-api-secret`（给数字人签 token） |

---

## 浏览器语音部署工具 ＋ Live2D 素材

| 项 | 内容 |
|---|---|
| 是什么 | 上面「浏览器 `/voice` 语音通话」和「数字人」两项归档后留下的**部署工具和素材**：`scripts/config-manage.py set-livekit`（写 `bots/{name}.livekit`：url / api_key / `frontend_url` / `enabled` / vertex / `stt_provider` / `stt_phrase_boost`，并保留 `hmac_secret`），连同 `set livekit` 整体覆盖的防呆（理由是保护 `hmac_secret`）；`scripts/install-livekit.sh` 的 `frontend`（clone `agent-starter-react` ＋ 盖 `infra/livekit/frontend/` 补丁 ＋ `.env.local` ＋ unit）和 `agent`（Gemini Live agent 的 venv ＋ `agent.py` ＋ personas ＋ `.env` ＋ unit）两个组件；`scripts/voice-healthcheck.sh`（查 livekit-frontend、`:3000`、HMAC key 文件、`livekit.enabled` 的 bot）；`docs/voice-deploy-quickstart.md` 里「从零部署带 `/voice` 的飞书 bot」那部分；`assets/live2d/`（Natori 模型资源，25 个文件）、`scripts/download-live2d-models.sh`、`docs/live2d-emotion-system.md` |
| 为什么归档 | 代码那头已经没有读顶层 `bots/{name}.livekit` 的了（A3 之后只剩 `main.py` 算一个早作废的 `livekit_enabled` 传给 `build_system_prompt`），`set-livekit` 写进去没人读；`livekit-frontend` 和 `lk-gemini-agent` 两个服务 2026-12-09 起 disable，App 取票改由签票服务（`infra/native-token/`）提供；Live2D 没有调用方（网页文件 A4 已归档，线上 Demo 在 CC Pages，不靠仓库里这份）。Chris 2027-01-02 拍板归档 |
| tag | `archive/live2d-web-voice-tools-20270102` → `a64b940`（移除前的 main，只打 tag，不留长期分支；本地，待推） |
| 移除提交 | 标题为 `archive(web-voice-tools): ...` 的那个提交 |
| 移除的文件 | `assets/live2d/`、`scripts/download-live2d-models.sh`、`docs/live2d-emotion-system.md`、`scripts/voice-healthcheck.sh`、`infra/livekit/frontend-env.local.tmpl`、`infra/livekit/livekit-frontend.service.tmpl` |
| 改掉的 | `scripts/config-manage.py`：删 `set-livekit` 子命令和 `cmd_set` 里 `set livekit` 的防呆；`scripts/install-livekit.sh`：删 `frontend` / `agent` 组件（安装、刷新、轮换、体检、卸载五处）、`need_keys`、房间白名单（`--allowed-rooms` 和回写 `config/livekit.allowed_rooms`），以及只给前端用的旗标 `--public-wss-url` `--agent-name` `--admin-url` `--native-wss-url` `--allow-insecure-token`，传 `--component frontend` / `agent` 直接报「已归档」；`deploy.sh`：删 `--voice-public-wss-url` `--voice-allowed-rooms`，帮助和示例改成 `sfu,caddy`；`docs/voice-deploy-quickstart.md` 改写成只讲 SFU ＋ 反代；README / README.en / `infra/livekit/README.md` 的装法段落跟着改 |
| 挪了位置的 | App 签票用的 native 共享密钥（Secret Manager `livekit-native-secret`）原来由 frontend 组件确保（没有就生成、有就复用、`--rotate-native-secret` 才换），**改挂到 `sfu` 组件上**，三条规则不变；`--rotate-native-secret` 不带 `sfu` 组件时报错 |
| 没动的（App 链路 / 分不清的先留） | `install-livekit.sh` 的 `sfu` / `caddy` 组件和 `--rotate-keys`、`--check`、`--uninstall`；Caddy 两个模板（gclb-iap 那份挂着 App 的 `/native/*` 路由；direct 那份同时回源前端和 SFU，分不开，整份留）和 `--frontend-domain` / `--frontend-upstream`（是 Caddy 站点名和回源地址，名字像前端）；`infra/lk-hk/`、`infra/native-token/`、LiveKit 服务器模板；**`infra/livekit/frontend/`**（token / rooms 路由和 `lib/native-auth.ts` 是签票服务逐项照抄的原型，`tests/test_app_chat.py` 对拍它的 identity 规则）；**`infra/livekit/agent/`、`lk-gemini-agent.service.tmpl`、`lk-gemini-agent.service.d/`**（Gemini Live 助手，App「语音常开」接的就是它，12-09 起停着、本体另有仓库 `~/lk-gemini-agent`；只摘了安装脚本里装它的组件）；`scripts/cleanup-livekit-poc.sh`；`main.py` / `infra/config_store.py` 里透传 `bots/{name}.livekit` 的代码（`livekit_enabled` 参数删不删见 architecture.md 第八节第 4 条）；`requirements/voice.*` |
| 恢复时还要做 | 最省事是 revert 移除提交。按文件恢复：从 tag 取回上面的文件，`install-livekit.sh` 和 `config-manage.py` 直接整份取 tag 里的版本（改动都是删段落，tag 里那份就是完整的旧版，但 native 密钥会回到只由 frontend 组件确保），`deploy.sh` 接回两个旗标的转发。浏览器 `/voice` 本身还要先按上面那项恢复 `livekit_io` |
| 依赖的配置 | Firestore `bots/{name}.livekit`（**都没删**，无人读）、`config/livekit.allowed_rooms`（签票服务 12-12 起按房间登记表推名单，只在一次都没读成功时用 env 里的 `ALLOWED_ROOMS` 兜底，不读这个字段）；agent 组件要 `GEMINI_API_KEY`（Developer API） |

---

## 配套仓库与服务（整仓 / 整个服务归档）

上面几项是 CloseCrab 主树里移出去的代码；这一节是**本仓库之外**、随语音架构收拾一起停掉的配套仓库和服务。
仓库本身都原样保留，没删。归档前 `docs/stack-overview.md` / `docs/stack-deploy.md` 里的完整说明（依赖图、部署步骤、测试方法、性能基线）
可以从历史里取：`git show 7bc8d2c:docs/stack-overview.md`、`git show 7bc8d2c:docs/stack-deploy.md`。

| 组件 | 是什么 | 归档时状态 | 何时 |
|---|---|---|---|
| [livekit-gemini-agent](https://github.com/yangwhale/livekit-gemini-agent)（private） | 跑在 LiveKit 房间里的 Gemini Live 实时语音助手，App 里「语音通话」接听的就是它 | systemd 服务和房间定时器已停并 disable；最后一版是「点语音通话才派、30 秒无人开麦离房」（该仓库 `7b375bd`） | 2026-12-09 |
| [liveavatar-gateway](https://github.com/yangwhale/liveavatar-gateway)（public） | 把数字人包成 `livekit-agents` 眼里的标准 avatar 供应商：CPU 控制面 ＋ N 台 GPU worker | 控制面 P0 完成（HTTP 契约、鉴权、调度、铸票，有单测和冒烟）；**worker 还是静帧假实现**，没接进 LiveKit | 2026-12-09 |
| [LiveAvatar](https://github.com/yangwhale/LiveAvatar/tree/b200-realtime)（fork，分支 `b200-realtime`） | 数字人模型，fork 自 `Alibaba-Quark/LiveAvatar`，加了性能补丁 | 单卡实时倍数约 1.36×（384×256）实测跑通，但**只能文件进文件出**；流式音频输入没做 | 2026-12-09 |
| 网页版语音界面（livekit-frontend，Next.js） | 浏览器里的语音对话页 | 服务已停并 disable，反代上网页相关路径回 410；App 取票改由本仓库 `infra/native-token/` 的签票服务提供 | 2026-12-09 |

恢复时要知道的几件事：

- **顺序**：数字人要先有语音链路。CloseCrab 侧先恢复上面的「数字人」一项（`voice/avatar_link.py` 等），再起 gateway 控制面、再起 GPU worker。
- **gateway 两个超时不能省**：`LA_IDLE_TIMEOUT_S`（客户端跑掉不调 terminate 时回收槽位，不设就永久泄漏）、`LA_MAX_SESSION_S`（不设一路会话能一直占着卡）。
- **LiveAvatar 环境**：装完依赖要 `uv pip uninstall deepspeed`，否则与 transformers 循环 import。详见该仓库 `PERF-B200.md`。
- **测试跑法各不相同**：livekit-gemini-agent 用 `./run-tests.sh`，**不要用 pytest**（测试函数叫 `t_*`，pytest 会「0 items 然后退出码 0」）；liveavatar-gateway 用 `pytest tests/ -q` 加 `python smoke.py`。
- **网页版**：重新 enable `livekit-frontend` 服务，并在反代机器上还原归档前备份的 Caddyfile（备份文件名带 `pre-web-archive-20261209`）。
- `scripts/stack-check.sh` 目前仍会检查这几个仓库和语音助手服务，归档期间那几项报缺是预期的。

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
