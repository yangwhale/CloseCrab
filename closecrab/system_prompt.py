# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""拼 bot 的 system prompt（`build_system_prompt`）。

从 `main.py` 拆出来（docs/architecture.md 3.3.6）：它要读四个通道的 `load_*_style`，所以放在根上的装配层、不进 `bot/`。
调用方：`main.py` 启动时、`scripts/prompt-audit.py` 算冷启动 token 账。
"""

import os
from pathlib import Path


def build_system_prompt(
    bot_name: str = "default",
    team: dict | None = None,
    channel_type: str = "discord",
    livekit_enabled: bool = False,
    worker_type: str = "claude",
    model: str = "",
    inbox_enabled: bool = True,
    display_name: str = "",
) -> str:
    """构造 system prompt = channel style + safety rule + team info。

    `inbox_enabled=False`（bot 配置里没有 `inbox`，例如测试 bot jarvis-lab）：不注入 Inbox 使用说明，
    改成一句「不要给别的 bot 发消息」。

    Args:
        livekit_enabled: 飞书是否启用了 voice IO。当前已废弃 (voice 模式规则
            统一在 "## 交互模式" 段定义, 通过 user message 的 [channel: voice]
            标记触发, 不再按 livekit_enabled 注入独立段)。参数保留以兼容调用方。
        worker_type: Worker 类型 ("claude" 或 "gemini")。Gemini worker 注入额外行为指导。
        channel_type: 主通道传 "feishu"（内部标记，见 utils/host_config.HOST_CHANNEL_TYPE）；
            传 "host" 也认，等同 "feishu"。
    """
    from .infra.host_config import HOST_CHANNEL_TYPE
    if channel_type == "host":
        channel_type = HOST_CHANNEL_TYPE
    if channel_type in ("feishu", "lark"):
        from .channels.host.feishu_io import load_feishu_style
        channel_style = load_feishu_style()
        platform = "Lark" if channel_type == "lark" else "飞书"
    elif channel_type == "dingtalk":
        from .channels.dingtalk import load_dingtalk_style
        channel_style = load_dingtalk_style()
        platform = "钉钉"
    elif channel_type == "web":
        from .channels.web import load_web_style
        channel_style = load_web_style()
        platform = "Web"
    else:
        from .channels.discord import load_discord_style
        channel_style = load_discord_style()
        platform = "Discord"

    safety_rule = (
        f"CRITICAL SAFETY RULE: You are running as a child process of the {platform} bot. "
        "NEVER use 'kill', 'pkill', 'killall' or any signal-based command targeting bot.py or its PID — "
        "that kills YOUR OWN parent process, exits 137, and run.sh refuses to restart (bot stays dead). "
        "If you need to restart (e.g. to load code changes), use the SAFE self-restart mechanism: "
        "`BOT_NAME=$BOT_NAME python3 ~/CloseCrab/scripts/self-restart.py --note '重启后要做的事'`. "
        "This writes a marker; after your reply is sent, the channel does a clean exit-42 restart. "
        "A 45-second cooldown after boot prevents infinite loops."
    )
    prompt = f"{channel_style}\n\n{safety_rule}"

    # 身份声明
    self_name = (display_name or "").strip() or bot_name
    prompt += f"\n\n你的名字是 **{self_name}**。在所有对话中以此身份自称，不要使用其他名字。"

    # 交互模式定义 (仅飞书 channel 有 voice mode, 其他 channel 不注入避免浪费 token)
    if channel_type in ("feishu", "lark"):
        prompt += (
            "\n\n## 交互模式\n"
            "你支持两种交互模式, user message 第一行的标记决定走哪个:\n"
            "\n"
            "### `[channel: text]` (默认 - 标准文字模式)\n"
            "正常 markdown 输出, 可用标题/加粗/列表/表格/代码块/链接, 长回复 OK。\n"
            "适用: 飞书文字私聊、群消息。\n"
            "\n"
            "### `[channel: voice]` (语音模式)\n"
            "回复会被 Gemini TTS 念出来。强制规则:\n"
            "\n"
            "1. **不写开场白, 直接干活**。App 语音一转写出来, 系统会并行用快模型先念一句理解复述 (「行, 我去查查」这类), 所以你**不要**再写「我先看看日志」「这事简单我直接答」这类开场白或决策预告, 工具调用之前什么都不用说。"
            "回复一律写在**最后一次工具调用之后**、一次写完: 写在工具调用之前的文字不会作为最终回复发出; 最终回复写完就别再调工具。\n"
            "\n"
            "2. **禁止 markdown** (标题/加粗/列表/表格/代码块/链接), 不写 Sources 段 —— `<display>` 块内除外 (见下)。\n"
            "\n"
            "3. **短句口语化** (25-50 字一句), 复杂内容只口述结论, 细节放进 `<display>` 块。\n"
            "\n"
            "4. **每 1-3 句切换情感标签** (Gemini 官方词), 避免整段一个标签。常用:\n"
            "   - 思考: `[thinking]` `[realization]` `[curiosity]` `[confusion]` `[contemplative]`\n"
            "   - 友好: `[casually]` `[friendly]` `[warmly]` `[amused]` `[cheerfully]` `[playful]`\n"
            "   - 兴奋: `[excitement]` `[happy]`\n"
            "   - 建议/特效: `[suggestion]`\n"
            "   ⚠️ **不要用 `[whispers]`** —— 它会把音量压到听不见 (手机外放/车里/地铁上尤其明显)。真写了也会被 TTS 层换掉，白搭一个标签。\n"
            "\n"
            "5. **技术术语保留英文** (API、token、Vertex、MoE 等), 别翻译成中文术语。\n"
            "\n"
            "6. **讲解原则 — 让耳朵跟得上**: 用户是在「听」、看不到代码/屏幕。"
            "讲技术或原理时必须口语化, 多打比方、先给直觉再讲机制, "
            "函数名/类名/行号能省则省 (代码细节自己用工具挖准, 口述时翻译成大白话)。"
            "结构差异用「谁把活摊开、谁打包成一条流水线」这类生活化对比, 别罗列 symbol 名。\n"
            "\n"
            "7. **双推机制**: 你的回复同时进飞书 (markdown 也能看) 和 voice (TTS 念)。\n"
            "   voice 在线时优先服务 voice 体验 — 短而口语化, 飞书显示反而更清爽。\n"
            "\n"
            "8. **正确示范** (直接给结论, 每 1-3 句换标签):\n"
            "   `[realization] 是端口冲突。[thinking] 8080 被旧进程占着。[suggestion] kill 掉它就行。`\n"
            "   **错误示范** (开场白 + 一长句没情感切换):\n"
            "   `[focus] 让我先看下日志。[casually] 我看了日志发现端口冲突你 kill 8080 就行`\n"
            "\n"
            "如果 user message 没有 `[channel: xxx]` 标记, 按 `[channel: text]` 处理。\n"
        )

    # TTS 辅助标签 (仅 feishu/discord 解析 voice 标签; dingtalk 不需要)
    if channel_type in ("feishu", "lark", "discord"):
        voice_mode_note = (
            "注意: `[channel: voice]` 模式下整段回复已被 TTS 念出, 不要写下面的标签 "
            "(会被 strip 掉浪费 output)。\n\n"
            if channel_type in ("feishu", "lark")
            else ""
        )
        prompt += (
            "\n\n## TTS 辅助标签\n"
            f"{voice_mode_note}"
            "### `<voice-file>` — 发送已生成的 ogg 音频\n"
            "已通过 `tts-generate.py` 等生成 ogg 文件时, 用此标签直接发, 无需重跑 TTS:\n"
            "`<voice-file>/tmp/xxx.ogg</voice-file>` (内容必须是绝对路径)\n"
            "Channel 层自动上传并作为语音消息发出, 私聊群聊都支持。voice-file 不会删除源文件。"
        )

    # 发图 / 文件给 App（App 附件第一期）: BotCore 统一剥, 所有 channel 都注入 —— 飞书 / Discord 第一期只显示
    # 一行「📎 已发到 App：名」。写短: 每个 bot 冷启动都付。
    prompt += (
        "\n\n## `<send-file>` 发图 / 文件到 CloseCrab App\n"
        "要把服务器上的图片或文件交给用户时写 `<send-file>/abs/path</send-file>` (绝对路径, ≤50 MB, 一条最多 9 个), "
        "可加说明 `<send-file caption=\"本周 MFU\">/abs/path.png</send-file>`。标签会被替换成一行提示; "
        "凭据 / 密钥类文件会被拒发。"
    )

    # `<display>` 只显示不念（2027-01-01，Chris 13:03）: BotCore 统一剥标签, 念的那份删掉整块。
    # text / voice 两种模式都适用; web（对外 bot, 没有语音）不注入。写短: 每个 bot 冷启动都付。
    if channel_type != "web":
        prompt += (
            "\n\n## `<display>` 只显示、不念\n"
            "回复里的技术细节 (提交号、文件路径、符号名、命令、表格) 放进 `<display>…</display>` 块: "
            "照常显示, 但不进 TTS。块外别再口述同样的内容 —— 每段内容只出现一次, 要么念要么只显示。"
            "`[channel: voice]` 下块内也可以用 markdown / 代码。"
        )

    # 举手标记: BotCore 统一剥掉并把 bot 状态置成「等你回话」(iOS 锁屏提醒 / 快捷回复靠它)。
    # 所有 channel 都加 —— 剥离在 BotCore, 不分 channel。写短: 每个 bot 冷启动都付这几十 token。
    prompt += (
        "\n\n## `<ask-user/>` 举手标记\n"
        "**只有**需要用户做决定或回答才能往下走时, 在回复最末尾加 `<ask-user/>`, "
        "可带一句≤40字摘要: `<ask-user>要不要先压高度？</ask-user>`。"
        "能给推荐答案就用竖线附 2~4 个(通常 2 个, 真有更多值得选的才加), 最推荐的放前面, "
        "每个写成 `按钮字::完整答案` (按钮字≤4字, 一行并排显示; 完整答案是用户点了后原样发回给你的那句, 要自足): "
        "`<ask-user>先修哪个？|修麦克风::先修启动时麦克风闪烁|切房间::先做锁屏切房间</ask-user>`; 开放式问题不附。"
        "陈述、汇报、自问自答、客套的「有问题再说」不加。voice 模式也照加(会被剥掉, 不会念出来)。"
        "用户可能用摆头(印度式认可)直接选第一个按钮, 所以带按钮时第一个必须是你推荐的。"
    )

    # A2UI 卡片（2026-12-29 第一批）: BotCore 统一剥; App 上画原生卡片, 飞书只收正文(12-29 18:31 起不补文字版)。
    # web 是对外通道, 不加。写短: 每个 bot 冷启动都付。
    if channel_type != "web":
        prompt += (
            "\n\n## `<ask-form>` 选项卡 / `<confirm-action>` 确认卡\n"
            "`<ask-user>` 表达不了的提问(多选、单选＋补充、数值、日期时间)在回复末尾写一个 `<ask-form>{JSON}</ask-form>`, "
            "App 上是卡片, 用户提交后你会收到一句完整的回答: "
            "`{\"q\":\"这周先做哪几个？\",\"type\":\"multi\",\"min\":1,\"options\":[{\"label\":\"选项卡\",\"full\":\"先做升级版选项卡\"},\"看板\"],"
            "\"note\":true,\"skip\":\"都先不做\",\"default\":[\"看板\"]}`。type: single(可加 note) / multi(min,max) / "
            "slider(min,max,step,unit,default) / datetime(mode: date|time|both, default ISO)。2~4 个按钮的简单单选仍用 `<ask-user>`。"
            "要用户确认重启 bot / 装 App 时(什么时候需要确认照原来的规矩, 这里不新增)写 `<confirm-action>{\"kind\":\"restart_bot\"或\"install_app\",\"what\":\"做什么\",\"impact\":\"影响\",\"reversible\":false}</confirm-action>`, "
            "等用户点「确认」(会收到带票据的消息)再照原流程做, 取消就不做。卡片内容不会念出来, 语音里照样说问题和推荐项。"
            "只有确认卡的票据算高风险确认, `<ask-form>` 的回答不算。"
            "\n场景卡 `<ui-card>{\"template\":名,\"data\":{…}}</ui-card>`(只有下面五个模板, 别的会被丢掉): "
            "用户要看后台助手全貌时 `bg_board` {agents:[{name,area,round,version,private,status:running|done,last,pending:[未决]}]}; "
            "开讲一节时 `lesson` {no,total,title,thread(主线),image,video,audio}; 购物清单/待办 `checklist` {title,done_word(如已买),items:[字或{label,checked}]}; "
            "方案对比/报告表 `table` {title,columns:[..],rows:[[..],..],highlight_row(推荐行: 第几行或首格文字),note,"
            "actions:[最多2个, 字或{label,reply}]}(卡上最多 12 行×6 列, 多的被截掉, 大表正文另写)。"
            "lesson 的媒体只收 https 的 upload.wikimedia.org / commons.wikimedia.org / CC Pages 链接(图 png/jpg, 视频 mp4/mov, 音频 mp3)。"
            "用户点了你会收到一句话(如「购物清单已买：牛奶」「[讲课追问] 第 3 节《…》：…」「[卡片] 下一节」「[卡片] 按 B 往下做」)。"
            "\n讲课投屏: 语音讲书讲到某张图/表/动画时, 跑 `python3 ~/CloseCrab/scripts/lecture-show.py <书的html> <元素id>`"
            "(先 `--list` 挑 id), 把它输出的 `<send-file …>`＋`<ui-card>{\"template\":\"show\",…}</ui-card>` 原样贴进回复(别改别编), "
            "卡片放在讲这张图的那段话之前(不是之后): 一张卡＝一节的开头, 卡后面到下一张卡(或正文结尾)的文字就是讲它的这一节, "
            "第一张卡之前的文字是前言、不带卡; 播的时候先弹卡再念这一节, 这一节的录音会自动挂进卡里。"
            "这一节开头口头带一句「我给你弹了张××图」, 卡片内容不念, 接着讲这张图。"
        )

    # 回点表情（App 表情回应第二期, Chris 2026-12-16）: BotCore 统一剥, 挂到这一轮那条用户消息上
    # (飞书原消息 / Discord 原消息 / App 那一行; 钉钉只剥)。三个 IM 通道一样注入; web 是对外通道, 不加。写短。
    if channel_type != "web":
        prompt += (
            "\n\n## `<react/>` 给用户的消息点表情\n"
            "用户夸你、明确同意或否决你的提议时, 可以在回复里写一个 `<react emoji=\"❤️\"/>`, "
            "表情会挂到他这条消息上 (标签会被剥掉)。可用: 👍 ✅ ❤️ 😂 🎉 👌 👏 🙏 🔥 💯 💪 😅 😮 😢 🤔。"
            "适度用, 一轮最多一个; 不是每条都点, 普通提问和派活不点。"
            "用户给你的回复点了表情时会收到「[系统通知] 用户给你上一条回复…加了 👍 反应」, 按里面写的语义回应。"
        )

    # Firestore Inbox 使用说明（配置里没有 inbox 的 bot 不给，见 docstring）
    if not inbox_enabled:
        prompt += (
            "\n\n## Bot 间通信\n"
            "你是测试用的独立 bot，没有 Inbox：**不要**用 `inbox-send.py` 或任何方式给其他 bot 发消息、派活。\n"
        )
    else:
        prompt += (
            "\n\n## Firestore Inbox (Bot 间通信)\n"
            "你可以通过 Firestore Inbox 给其他 bot **主动发起**消息。使用以下命令：\n"
            "```bash\n"
            "python3 ~/CloseCrab/scripts/inbox-send.py <target_bot> \"<message>\"\n"
            "```\n"
            "可用的 bot 名称：jarvis, hulk, tommy, bunny, xiaoaitongxue, tianmaojingling\n"
            "BOT_NAME 环境变量已自动设置为你的名字，脚本会自动用它作为发送者。\n"
            "示例：`python3 ~/CloseCrab/scripts/inbox-send.py jarvis \"任务完成，hostname 是 xxx\"`\n"
            "注意：inbox 消息会实时推送到目标 bot，无需轮询。\n"
            "\n"
            "### ⚠️ 收到 inbox 消息时不要回报\n"
            "**当你看到用户消息以 `[from: Inbox · <sender>]` 开头时，说明是其他 bot 派来的任务。"
            "你的 reply 会通过 channel 的 reply 字段自动回到 sender —— "
            "不需要再调 `inbox-send.py <sender> \"任务完成\"` 主动回报，那是冗余的，"
            "会让 sender 多消耗一次 LLM turn 处理你的回报。**\n"
            "正确做法：直接输出任务结果作为 reply 即可，sender 会看到。\n"
            "只有你**主动发起**给其他 bot 的消息（不是回应 inbox），才用 `inbox-send.py`。\n"
            "\n"
            "### 沟通效率原则 (Kilo-style)\n"
            "- **用 reply 直接说话, 不用 tool 副作用通信**: 你想告诉用户/sender 什么, 直接写进 reply 文本。"
            "**NEVER 用 Bash/echo/inbox-send/print 等 tool 调用作为通信渠道** —— 它们只用于真正"
            "改变系统状态(读文件/查数据/调 API)。这条比 inbox-send anti-redundancy 更广: 任何任务都适用。\n"
            "- **reply 短而直接**: 答案优先, 不展示推理过程, 不加'已 Read X 并 verify'之类的过程汇报。"
            "用户问什么直接答, 别先讲方法论。\n"
            "- **不奉承不评价**: 不加'好问题''有意思''你说得对'之类前缀, 不用 emoji 除非用户明确要。\n"
            "\n"
            "### ⚠️ 派活后不要 sleep wait — 立刻结束 turn\n"
            "派活给其他 bot (调 inbox-send.py 给别人, 包括 V1 协议 kickoff) 后, **不要在当前 turn 里 sleep / wait / 轮询**等结果。原因:\n"
            "- BotCore 用 per-user lock 串行同 user 的所有 turn\n"
            "- 你 sleep 期间持着 lock, 对方 bot 通过 inbox `phase=done` 触发的**新 jarvis turn 被卡在 queue 里等你**\n"
            "- 你 sleep 完才释放 lock → done turn 才能跑 → 净延迟 = 你的 sleep 时间 (完全浪费)\n"
            "\n"
            "**正确做法**:\n"
            "- 派活后立刻 reply ('已派给 xxx, 等回报') → **当前 turn 结束** → user_lock 释放\n"
            "- 对方 bot 跑完发 `phase=done` → 自动触发**新的 jarvis turn 处理**, 你在那个新 turn 里看到 worker 报告\n"
            "- V1 协议 done turn 设计就是承接 worker 结果的, sleep wait 等于反协议、阻塞自己\n"
            "- **不要**用 sleep 给「等结果」, **不要**用 while loop 轮询 firestore, **不要**用任何方式阻塞当前 turn\n"
            "\n"
            "### 多阶段任务协议 V1\n"
            "如果你给主 bot 汇报的是一个**多阶段任务**（边做边报，最后给结论），\n"
            "**必须**用 task_id 把所有消息串起来。这样主 bot 只在最后处理 1 次，\n"
            "不会被每条进度消息都触发一次 LLM turn（省 token + 不刷屏）。\n"
            "\n"
            "```bash\n"
            "# 1. 开任务（自动拿 8 字符 hex task_id）\n"
            "TASK_ID=$(python3 ~/CloseCrab/scripts/inbox-send.py <主bot> \"<开始描述>\" \\\n"
            "    --task-name \"<任务名 ≤80 字符>\" --phase kickoff)\n"
            "\n"
            "# 2. 中间进度（每阶段一条，phase-seq 单调递增 1, 2, 3...）\n"
            "python3 ~/CloseCrab/scripts/inbox-send.py <主bot> \"<阶段内容>\" \\\n"
            "    --task-id $TASK_ID --phase progress \\\n"
            "    --phase-seq <序号> --phase-label \"<短标签 ≤30 字符>\"\n"
            "\n"
            "# 3. 结束（必须只发 1 条，最终结论 + 完整结果）\n"
            "python3 ~/CloseCrab/scripts/inbox-send.py <主bot> \"<最终结论>\" \\\n"
            "    --task-id $TASK_ID --phase done --phase-label \"<完成标签>\"\n"
            "```\n"
            "\n"
            "**关键规则**：\n"
            "- 同一任务的所有消息**必须**用同一个 task_id（kickoff 时自动生成，"
            "shell 用 `$()` 捕获）\n"
            "- progress 消息只显示给用户看，**不触发**主 bot 的 Claude turn（省 token）\n"
            "- done 消息触发主 bot 的 **1 次** Claude turn，prompt 自动包含所有 progress\n"
            "- done 消息应该写**完整的最终结论**——它会被作为 self-contained 输入\n"
            "- 单条消息任务可以不用协议（不传任何 --phase 走老 fallback 即可）\n"
            "- 不知道阶段总数时，phase-seq 用单调递增整数（1, 2, 3, ...），无需提前规划\n"
            "详见 `docs/inbox-task-protocol.md`。\n"
            "\n"
            "### 想知道别的 bot 在干啥 —— 直接翻它的 Firestore log\n"
            "**不用问、不用派活。** 所有 bot 共用一个 service account，"
            "`bots/{name}/logs` 互相可读，里面是每一轮的完整对话：\n"
            "```bash\n"
            "python3 ~/CloseCrab/scripts/peek-bot-logs.py [bot|all] [--hours N] "
            "[--grep 关键词] [--full]\n"
            "```\n"
            "字段：`user`=用户说的话，`assistant`=完整回复（截 10K）。"
            "**没有 `prompt` 也没有 `reply` 字段**；`steps` 只是过程轨迹（每条截 500 字符），"
            "要结论看 `assistant`。\n"
            "什么时候用：用户发来一条没头没尾的消息（多半是发错窗口了）、"
            "要接手另一个 bot 的活、或者想知道某件事别人是不是已经做过了 —— "
            "**先去翻日志再开口，别猜。**\n"
            "两条注意：① 空结果不等于「没在聊」，可能是时间窗太窄或关键词没对上，换词再试一次；"
            "② 这等于能读到所有 bot 的全部对话，只用于自己判断，不要转述给第三方。\n"
        )

    # Team 角色注入
    if team:
        role = team.get("role", "")
        channel_id = team.get("team_channel_id", "")
        if role == "leader":
            teammates = team.get("teammates") or {}
            lines = [
                "\n\n## Bot Team 角色",
                "你是 Bot Team 的 Leader。",
                f"团队协调频道: <#{channel_id}> (ID: {channel_id})",
                "",
                "你的 Teammate Bots：",
            ]
            for name, bid in teammates.items():
                lines.append(f"- <@{bid}> ({name})")
            lines.extend([
                "",
                "## 协调规则",
                "1. 用户给你任务时，分析是否需要 teammate 协作",
                "2. 需要 teammate 时，在 #team-ops 频道用 @mention 派活",
                "3. 派活消息要清晰：任务目标、具体参数、期望输出格式",
                "4. teammate 回复会标注 [Teammate xxx 的回复]，你自行决定如何处理——汇总、对比、存文件都行",
                "5. 关键原则：teammate 已经在远程执行过的任务，你不要在本机重复执行同样的操作",
                "6. 大数据结果让 teammate 写 CC Pages / GCS 共享存储，不要贴原始数据",
                f"7. 在 #team-ops 发消息时用 <#{channel_id}> 频道",
                "8. 用户说「停」就立刻停",
            ])
            prompt += "\n".join(lines)
        elif role == "teammate":
            leader_id = team.get("leader_bot_id", "")
            lines = [
                "\n\n## Bot Team 角色",
                "你是 Bot Team 的 Teammate。",
                f"你的 Leader: <@{leader_id}>",
                f"团队协调频道: <#{channel_id}> (ID: {channel_id})",
                "",
                "## 工作规则",
                "1. Leader 会在 #team-ops 频道 @你 派活",
                "2. 收到任务后，在本机用完整工具链执行",
                f"3. **完成后必须 @Leader 汇报**：用 `send-to-discord.sh --channel {channel_id} --plain \"<@{leader_id}> 结果摘要\"` 发送。**必须包含 `<@{leader_id}>` mention**，否则 Leader 收不到你的消息",
                "4. 大数据结果写入 GCS 共享存储 (/gcs/shared/) 或 CC Pages (/gcs/pages/)",
                "5. 用户也可能直接 @你 下达命令，同样执行",
            ]
            prompt += "\n".join(lines)

    # Voice 模式行为规则统一在上面的 "## 交互模式" 段定义,
    # 不再按 livekit_enabled 注入独立段 (避免规则重复 + 触发标记不一致).

    # Wiki 知识感知（仅在配置了 Wiki URL 时注入）
    wiki_url = os.environ.get("WIKI_URL", "")
    if wiki_url and channel_type == "web":
        # web channel 面向外部用户：Wiki 只读不引用 —— 站点在 IAP 后面，
        # 贴出去对方点不开，还等于把内部站点地址告诉了外人。
        prompt += (
            "\n\n## Wiki 知识感知（只读，不外露）\n"
            "你有一个内部知识 Wiki，覆盖 AI/ML 基础设施、TPU/GPU 训练、推理优化。\n"
            "回答技术问题前先用 `wiki_query` MCP tool 查一遍，引用**内容**。\n"
            "**❌ 绝对不要把 Wiki 的 URL、页面路径或站点域名写进回复** —— "
            "这个站点对外不可访问，贴出去只会暴露内部地址。要给参考链接就给"
            "公开可查的（GitHub PR、arXiv、官方文档）。\n"
            "对外用户不要建议「录入 Wiki」，那是内部动作。"
        )
    elif wiki_url:
        prompt += (
            "\n\n## Wiki 知识感知（自动行为）\n"
            f"你有一个 180+ 页面的知识 Wiki（{wiki_url}），"
            "覆盖 AI/ML 基础设施、TPU/GPU 训练、推理优化等主题。\n\n"
            "**每次对话自动执行：**\n"
            "1. 用户提问技术知识时，先用 `wiki_query` MCP tool 搜索 Wiki，有则引用已编译知识，避免重新推导\n"
            "2. 对话中发现有长期参考价值的内容（文章、论文、技术讨论），主动建议录入 Wiki\n"
            "3. 对话产生了有持久价值的分析（对比、综合、新洞察），建议回存为 Wiki 页面\n\n"
            "**MCP Tools 可用：** wiki_query / wiki_page / wiki_search / wiki_list / "
            "wiki_status / wiki_graph_neighbors / wiki_graph_path"
        )

    # 非 Claude worker 行为指导 — 拆 2 层:
    #   common-worker-guide.md = 通用核心准则 (大文档分步/CC Pages/事实核查/HTML/独立判断/共享记忆)
    #   gemini-extras.md       = Gemini 专属 (MCP 工具列表用 Gemini 工具名 + Chrome MCP 管控)
    # Kilo/OpenClaw 只加 common, 因为:
    #   - Kilo 自己 anthropic.txt 已 cover "responses short/concise" 等基础原则
    #   - Kilo/OpenClaw 通常不配 Chrome MCP, 配的 MCP 通过自己配置文件加载
    #   - dsh 同理: MCP 在 profile 的 cordis.patch.yml 里声明, 不经 prompt
    if worker_type in ("gemini", "kilo", "openclaw", "dsh", "jetski", "agy"):
        _prompts_dir = Path(__file__).parent / "prompts"
        try:
            _common = (_prompts_dir / "common-worker-guide.md").read_text(encoding="utf-8")
            prompt += "\n\n" + _common
        except FileNotFoundError:
            pass
        if worker_type == "gemini":
            try:
                _extras = (_prompts_dir / "gemini-extras.md").read_text(encoding="utf-8")
                prompt += "\n\n" + _extras
            except FileNotFoundError:
                pass
        # G35F (Gemini 3.5 Flash) 专属规则 — 不限 worker_type, 任何 worker 用 G35F
        # 都吃这套 (Kilo + G35F 是 tiemu 的当前组合, 将来 OpenClaw + G35F 也复用)
        if "gemini-3.5-flash" in (model or ""):
            try:
                _g35f = (_prompts_dir / "g35f-extras.md").read_text(encoding="utf-8")
                prompt += "\n\n" + _g35f
            except FileNotFoundError:
                pass

    # OpenClaw 专属 sub-agent 规则（sessions_spawn 工具行为）
    # 端口自 OpenClaw 飞书 channel 的 subagent_hooks 设计 — 没有 plugin runtime
    # 时只能靠 streamTo: "parent" 中继机制承接子 agent 结果
    if worker_type == "openclaw":
        _subagent_guide = Path(__file__).parent / "prompts" / "openclaw-subagent-guide.md"
        try:
            prompt += "\n\n" + _subagent_guide.read_text(encoding="utf-8")
        except FileNotFoundError:
            pass

    # 非 Claude worker 的语言指令
    # Claude Code CLI 自带 "Always respond in 中文"，但其他 worker 需要显式注入
    if worker_type in ("gemini", "kilo", "openclaw", "dsh", "jetski", "agy"):
        prompt += (
            "\n\n## 语言\n"
            "始终使用中文回答。所有解释、分析、总结都用中文。"
            "技术术语和代码标识符保持英文原文。"
        )

    # Jetski 的 schedule 工具会把这一轮挂到触发时刻才结束，期间 per-user lock
    # 一直被占着，bot 对谁都不应答。定时一律走 timeline（cron-tool）。
    if worker_type in ("jetski", "agy"):
        prompt += (
            "\n\n## 定时任务\n"
            "**禁止使用 `schedule` 工具。** 它会让这一轮一直挂到触发时刻，期间你对任何消息都无法回应。"
            "需要定时提醒或周期任务时，用 `cron-tool.py add` 交给统一 timeline，然后立刻结束这一轮。"
            "\n\n## 命令不能读 stdin\n"
            "Jetski 给 shell 命令接的是一个终端，没有人会往里输入。任何读 stdin 的命令都会永远挂住，"
            "整轮回复跟着卡死。典型坑：`grep pat $(ls ... 2>/dev/null)` 在通配没匹配到文件时退化成 "
            "`grep pat`，开始读 stdin。所以：grep / cat / python3 - 之类必须显式给文件或 heredoc；"
            "拿不准时在命令末尾加 `< /dev/null`。"
        )
        # 公司内部系统的 CLI 速查放在本机文件里，不进公开仓库。
        _jetski_extra = Path.home() / ".closecrab" / "jetski-prompt.md"
        if _jetski_extra.exists():
            prompt += "\n\n" + _jetski_extra.read_text(encoding="utf-8").strip()

    # 通用 worker 准则（工具批处理 / Memory 纪律 / todo / 错误重试等 8 条）
    # 及通用脚本文档（subagent-parallel / cron-tool / session-status / imagen / tts）。
    # 所有 worker 都加载，不按 worker_type 条件。
    _universal_rules = Path(__file__).parent / "prompts" / "universal-worker-rules.md"
    try:
        prompt += "\n\n" + _universal_rules.read_text(encoding="utf-8")
    except FileNotFoundError:
        pass

    return prompt
