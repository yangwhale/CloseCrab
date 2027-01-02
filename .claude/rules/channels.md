---
globs: closecrab/channels/*.py
---

# Channel 开发规则

## 三平台一致性
修改任何一个 channel 的逻辑时，必须检查另外两个是否需要同步：
- `discord.py` — py-cord, 消息限 2000 字符
- `host/` — 主通道（`HostChannel`，包：`channel.py` 组合类 ＋ 按职责拆开的 mixin，见 `docs/architecture.md` 3.3.1），所有 bot 共用的主处理流程；飞书那一端走 lark-oapi，支持富文本卡片

### 主通道 host（原名 feishu，2027-01-01 改名）
`host/` / `HostChannel` 原名 `feishu.py` / `FeishuChannel`（2027-01-02 从单文件 `host.py` 拆成包）。它早就不只是「飞书适配器」：收消息、防抖、
语音模式名单、主人会话 `user_chats`、收件箱、斜杠命令、看门狗、接 App 消息的 `host_turn` 都在这里，
所有 bot 共用；真正连飞书的部分由 `feishu_link=off` 关掉（`feishu_link.py`）。

- **兼容**：`closecrab/channels/feishu.py` 是兼容壳（`FeishuChannel = HostChannel`，其余名字转发到 host 包里定义它的子模块）。
  新代码一律 import `closecrab.channels.host`（包只导出 `HostChannel`）；别的名字从定义它的子模块取：
  急停词 / 模型简写 / 抢话判据在 `host/rules.py`，卡片信封和进度动画在 `host/feishu_cards.py`，任务数据类在 `host/tasks.py`，
  飞书收发和 `load_feishu_style` 在 `host/feishu_io.py`。**monkeypatch 要打在用到那个名字的子模块上**，打在包或壳上都看不到。
  给类打补丁（`HostChannel._xxx = …`）照样生效。
- **配置**：`active_channel: host` 和 `active_channel: feishu` 走同一条路；配置段 `channels.host` 优先，
  没有（或是空的）再读 `channels.feishu`，**整段选一处**，运行中回写（`voice_mode_users`）写回同一段
  （`infra/host_config.py`）。老 bot 迁移：`scripts/migrate-feishu-to-host.py`（默认 dry-run）。
- **这次只改了名**：进程内的 channel 标记仍是 `"feishu"`（`cfg["channel"]`、`UnifiedMessage.channel_type`、
  日志 / 影子的 `source`），`feishu_link`、飞书卡片 / lark 调用 / `_create_feishu_card_envelope` 这类
  飞书平台本身的名字都没动 —— 把飞书拆成插件是下一步。判断标准：讲「共用主流程」的叫 host，讲「飞书这个平台」的叫 feishu。
- `dingtalk.py` — dingtalk-stream, 纯文本为主

## _format_interactive_prompt()
每个 channel 都有这个函数，处理 Claude 的控制请求：
- `ExitPlanMode` — **必须**从 `inp.get("plan", "")` 提取 plan 内容并展示给用户。绝不能只发"方案已就绪"而不展示内容
- `AskUserQuestion` — 展示 `inp.get("questions", [])` 列表
- 新增控制类型时，三个 channel 都要加

### AskUserQuestion.multiSelect 行为
工具协议层每个 question 支持 `multiSelect: bool`（缺省 false）。各 channel 的处理：

| Channel | multiSelect=False (单选) | multiSelect=True (多选) |
|---|---|---|
| feishu | 渲染按钮 (`tag: action`)，点一个 resolve future | **不渲染按钮**，把选项列成 `1. label — desc` 文本，hint 提示「请用文字回复，例如 `1,3,4`」，用户文字消息走 `_pending_input` 路径（`channels/host/` 里搜 `_pending_input`，别记行号 —— 它漂过一次了） |
| discord | 渲染按钮（未实现 multi） | 未实现，目前跟单选一样 |
| dingtalk | 纯文本列出 | 未实现 |

**为什么飞书多选走文字回复**：飞书卡片没有「checkbox + 独立提交按钮」的简洁原生组件，要做得在 `tag: form` 容器里嵌 `tag: checker`，复杂度高。而 `_pending_input` 早已承接文字消息，多选直接复用文字路径只需 ~15 行改动。文字消息比 form 提交更灵活（LLM 能理解 `234` / `1,3,4` / `A、C、D` / `第一个和第三个`）。

**测试**：`tests/test_feishu_card.py` 覆盖 single/multi/mixed/empty/default 5+ 个场景。改动 `_build_ask_question_card` 前先跑一遍，改完再跑一遍。

## Channel 基类
继承 `closecrab/channels/base.py` 的 `Channel` ABC，必须实现：
- `start()` — 连接平台，开始监听
- `stop()` — 优雅断开
- `send_message(target, text)` — 发送到指定频道/群
- `send_to_user(user_key, text)` — 私信用户

## 消息转换
所有平台消息必须转为 `UnifiedMessage`（定义在 `closecrab/core/types.py`）再交给 BotCore：
```python
UnifiedMessage(channel_type="discord", user_id=str(uid), content=text, reply=callback, metadata={})
```

## 急停（打字 vs inbox）
- 打字急停：各 channel 的 `_STOP_KEYWORDS` + `_extract_stop_and_rest()`，三份要一样（`tests/test_stop_commands.py` 会查）。
  「停一下」「先停一下」**不进**急停表 —— 那是暂停播放（口令表在 `core/playback_intent.py`，执行在 `bot/playback_commands.py`）。
- inbox **不能急停**（2027-01-01 起）：inbox 的 `from` 是写入方自填的，以前认的 `<bot>-voice`
  谁都能冒充，已删。任何发件人（chris、`-voice`、别的 bot）的 inbox 消息一律按 bot 派活处理：
  贴 `[from: Inbox · <sender>]` 来源头、走 `BotCore.handle_message`（host `_execute_task`、discord `_on_inbox_message`
  同一个写法），回复只显示不念（`speech.is_inbox_turn`）。急停词表 `core/stop_commands.py` 跟 `~/lk-gemini-agent/agent.py` 对拍。
- 老式回执（`✅ 任务完成:` 开头）**只显示、不开轮**：展示给用户 ＋ `broadcast_external` 扇出到 App、mark_done，
  不碰 worker（host、discord 同一个写法；2027-01-01 前 discord 直接 `worker.send`，绕过 BotCore 的每用户排队锁，
  会跟正在跑的那一轮抢同一个 worker，`tests/test_discord_inbox_receipt.py`）。
- App 通道（`channels/app/` / `AppChannel`，原名 `channels/livekit.py` / `LiveKitChannel`，2027-01-02 拆成包、改名：对端是 App，LiveKit 只是传输）。
  模块级名字按子模块分：协议常量和纯函数在 `protocol.py`，发行在 `publish.py`（mixin 一律写 `publish._publish_line(...)`、`publish.is_app_identity(...)`，补丁打在 `publish` 上），
  收语音 `voice_in.py`、收附件 `files_in.py`、RPC `rpcs.py`、诊断 `diag.py`。日志 logger 仍是 `closecrab.channels.livekit`。
- App 进来的消息开头带 `[channel: …][当前时间: …][from: …]` 头。判急停 / `/命令` / 退出词
  **先 `core/step_format.split_channel_header()` 剥头再看正文**（host `_handle_message_async`）；
  没有通道接、BotCore 自己跑 App 那一轮时，急停词和 `/stop` 由 `BotCore._try_app_stop` 在拿 lock 前拦
  （`tests/test_app_typed_control.py`）。

## 语音消息
语音在 Channel 层完成 STT 转换（调用 `closecrab/speech/stt.py` 的 `STTEngine`），转成文字后再构造 `UnifiedMessage`。BotCore 不处理音频。

## Discord 特有
- `_LogBuffer` 类：5 秒批量合并日志输出，避免 rate limit
- slash commands 注册在 `DiscordChannel.start()` 里
- 进度 emoji 映射（📖 reading, ✏️ writing, ⚡ running 等）
- 紧急停止关键词（"停", "stop", "取消"）在消息处理层拦截

## 飞书特有（host 里连飞书的那部分，`feishu_link=off` 时都不跑）
- WebSocket 长连接（lark_ws），不是 webhook
- 卡片消息用 interactive message card JSON
- 动画进度 header（螃蟹动画 + AI 段子）
- 日志频道（log_chat_id）单独输出

## Web channel（`web.py`）—— 跟另外三个不是一类

前三个 channel 是**平台适配器**：SDK 建长连接、平台推消息进来。
`web` 没有平台 —— 它自己 `aiohttp` 起一个 HTTP server，交互是**请求–响应**：
前端 POST 一条消息，`handle_message` 跑完才返回。给 tpuguru 这类
「只有网页、没有 IM」的对外 bot 用。

改它之前记住三条差异：

1. **没有主动推送。** `send_message()` 只能把文本塞进 `_history` 等前端轮询
   （`GET /api/progress` / `/api/history`）。别指望像飞书那样随时 push 卡片。
2. **交互式工具一律 auto-continue。** 网页上没有按钮，也没有「挂着等用户点」
   的长连接。`_make_input_callback` 把 plan / 问题作为普通消息落进 history，
   然后按默认项返回（ExitPlanMode → `approved`，AskUserQuestion → 第一个选项）。
   **不这么做控制请求会一直挂到 BotCore 的 user lock 超时** —— 跟 dingtalk 那个
   `is_inbox` fast-path 是同一个病因。
3. **出站文本必须走 `_emit()`**，它调 `sanitize_outbound()`。理由见下。

### 为什么清洗放在 channel 层而不是只写进 prompt

这个 channel 面向**外部用户**，跟另外三个的受众根本不同：

- `★ Insight` 那种装饰块是 `explanatory-output-style` plugin 的 session-start
  hook 注入的，**跟 system prompt 是两个来源**。实测在 style.md 里明令禁止后
  仍然三问漏一 —— prompt 压不住另一个 prompt。
- 内部地址泄露是事故级的，不能只靠模型自觉。system prompt 里同时还有
  「引用 Wiki」这类**方向相反**的指令（已按 channel 分叉，见 `system_prompt.py`
  的 Wiki 知识感知段），但配置一改就可能又冲突。

所以 `sanitize_outbound()` 做确定性删除：insight 块、内网域名、`go/` 链接、
工单号、`/home/...` 与 `~/...` 本机路径。**新增对外 channel 时复用这个函数。**

### 配置

Firestore `bots/{name}.channels.web = {host, port, auth_token_env?}`，`active_channel = "web"`。

**鉴权（2027-01-01 起）**：`host` 不是回环地址（127.0.0.1 / ::1 / localhost）又没配令牌 ⇒ 拒绝启动（exit 1）。
令牌 = `auth_token_env` 指的环境变量（Firestore 里只存变量名），没配就读 `CLOSECRAB_WEB_TOKEN`；
配了令牌 ⇒ 所有请求（含静态页）要 `Authorization: Bearer <令牌>`，由反代注入。回环监听另查 `Host` 头
只能是回环地址（挡 DNS rebinding）—— 反代要把 Host 改写成回环（nginx 默认就是，Caddy 默认**透传**原 Host，
要 `header_up Host {upstream_hostport}`）。测试 `tests/test_web_auth.py`。
`config-manage.py create <bot> --channel web --web-port <p>`。
风格指南在 `channels/web_static/style.md`，前端单文件 `web_static/index.html`。
