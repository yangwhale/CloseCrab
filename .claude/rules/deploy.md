---
globs: deploy.sh, run.sh, scripts/*.sh, scripts/*.py
---

# 部署和运维脚本规则

## deploy.sh
约 1500 行，共 **12 步**，自动化安装 Claude Code + Skills + Bot Python 依赖 +
Gemini CLI + OpenClaw + Kilo CLI。

| Flag | 作用 |
|---|---|
| `--cc-only` | 只装 CC 环境 |
| `--bot` | 补装 Bot 依赖 |
| `--npm` | 用 npm 代替官方 installer |
| `--voice` | 装语音栈 |
| `--nvidia-skills` | 额外部署 `skills-nvidia/` |
| `--voice-frontend-domain <d>` / `--voice-signaling-domain <d>` / `--voice-email <e>` | 语音域名与证书邮箱 |

产物：`.env`、`~/.claude/settings.json`、`~/.claude/skills/`（**拷贝，不是 symlink**，
详见 rules/skills.md）、`~/.gemini/`、`~/.openclaw/`。

修改 deploy.sh 后**必须**在至少一台 VM 上测试 `./deploy.sh --cc-only` 通过。

## run.sh
- 自动重启 wrapper，检测退出码决定是否重启
- 连续崩溃 >10 次自动停止（dirty restart 保护）
- 不要改退出码约定（42=restart, **0=异常**, 130/137/143=不重启, 1=不重启）。
  `0` 反直觉但是故意的：bot 正常运行时不该自己退出，所以 exit 0 被当作异常，
  会 touch `.dirty_restart` 并计入连续失败（`run.sh:120-125`）
- **`75` = 启动时暂时读不到 Firestore 配置**（EX_TEMPFAIL，2027-01-02 起）：`main._load_bot_config` 先在进程内
  按 2/4/8/16/30 秒退避重试，仍读不到（网络 / DNS / 超时 / 5xx / 429 / 401·403 / 拿 token 失败）才 exit 75；
  run.sh 等 30 秒重启、计入连续失败（>10 次照样停），不打 `.dirty_restart`。bot 文档不存在、文档内容解析不了仍是 `1`。
  为的是开机 @reboot 网络还没通时 bot 不至于永远起不来（`tests/test_startup_config_retry.py`）
- **启动 bot 的唯一入口**：run.sh 开头那段环境设置（source `.zshenv`、nvm/npm-global 的
  PATH、`KILO_SERVER_PASSWORD`、TTS 后端）是 bot 能正常工作的前提。`launcher.sh` 现在
  直接调它，**不要再另抄一份重启循环** —— 抄漏环境平时看不出来（交互 shell 会继承），
  只在 cron 空环境下发作，正好就是 @reboot 那一刻，而 kilo worker 会直接坏掉
- **`launcher.sh stop` 发 SIGTERM，不是 SIGINT**：launcher 以后台任务起 run.sh，进来时 SIGINT 就被忽略
  （nohup 再忽略 SIGHUP），发 INT 等于没发。SIGTERM → main.py `sys.exit(143)` 优雅关闭，143 按约定不重启；
  launcher 等整组退出最多 15 秒再 `kill -9`（`test_launcher_cgroup.py::test_launcher_stop_is_graceful`）

## boot-autostart.sh
- 开机自启入口，三台机器的 `@reboot` 都调它。顺序：补 cron 最小环境 → 等 DNS →
  gcsfuse → OpenClaw Gateway → `launcher.sh start all`（cron-daemon 由 run.sh 单例拉起，不在这里）
- **幂等**：已在跑的一律跳过，所以随时可以手动执行验证，不必真重启在服役的机器
- 改完必须用 cron 的最小环境实测，别只看那行写对了没有：
  ```
  env -i HOME=$HOME LOGNAME=$USER USER=$USER SHELL=/bin/sh PATH=/usr/bin:/bin \
    $HOME/CloseCrab/scripts/boot-autostart.sh
  ```
  跑完要**数进程**（每个 bot 仍是 1 个），确认没起出重复实例

## scripts/ 目录
- `config-manage.py` — Bot CRUD（Firestore），修改时注意向后兼容 Firestore schema
- `inbox-send.py` — Bot 间消息，依赖 `BOT_NAME` 环境变量
- `dispatch-bot.sh` — 多 bot 调度（deploy/recall/move/check）
- `send-to-discord.sh` — 直接发 Discord 消息（webhook）
- `sync-memory.sh` — 记忆同步（本地 ↔ private repo）
- `install-wiki-mcp.sh` — 装 Wiki MCP（幂等，`--check` 只体检）。
  冒烟测试**真调用每个 tool**（`wiki-mcp-smoke.py`），任一失败就不注册 ——
  「9 个 tool 都定义着」不代表它们能跑，接口契约见 docs/wiki-deploy.md
- `firestore-backup-cron.sh` — 周度备份，系统 crontab（纯 gcloud/git，不调 LLM）。
  **PATH 必须含 `/snap/bin`** —— 本机 gcloud 是 snap 装的，cron 默认 PATH 没有
- `prompt-audit.py` / `memory-audit.py` — 周一 cron 体检。
  prompt-audit 有**两个调用方**：cron（写趋势历史）和 `main.py` 启动时
  （必须 `--no-save`，否则每次重启都往历史里灌噪音）

## Gemini CLI 部署
deploy.sh 第 9 步自动安装 Gemini CLI 并配置：
- 安装/更新：`npm install -g @google/gemini-cli@latest`
- 配置 `~/.gemini/settings.json`（Vertex AI 认证）
- 配置 `~/.gemini/.env`（project + region + API key）
- 注入 MCP servers（jina-ai、chrome-devtools-mcp、wiki）到 settings.json
- 链接 Skills：遍历 `skills/` 目录执行 `gemini skills link`（跳过 Claude 专属 skill）
- 新增 MCP 时同步更新 deploy.sh 的 Gemini MCP 注入段（Python inline 脚本）

## OpenClaw 部署
deploy.sh 第 11 步自动配置 OpenClaw（如已安装）：
- 检测 `openclaw` 命令是否可用（`command -v` 或 `~/.npm-global/bin/openclaw`）
- 用 `envsubst` 从 `config/openclaw.json` 模板生成 `~/.openclaw/openclaw.json`（含 Gateway、MCP、模型配置）
- 用 `envsubst` 从 `config/openclaw-models.json` 模板生成 `~/.openclaw/agents/main/agent/models.json`
- 已有配置不覆盖（与 Gemini CLI 行为一致）
- 模板中 `${GEMINI_API_KEY}` 和 `${ANTHROPIC_VERTEX_PROJECT_ID}` 由 envsubst 替换
- 新增 MCP：编辑 `config/openclaw.json`，支持 stdio 类型（command+args）和 SSE 类型（url-based）。原来那套 SSE 聚合代理 mcp-proxy 已于 2026-08-14 退役，别再往模板里加指向它的 url

## Kilo CLI 部署
deploy.sh 第 12 步（`deploy.sh:1192-1232`）安装配置 Kilo CLI：
- `install_npm_bin` 装 Kilo，失败则整步跳过（不阻断部署）
- Kilo `serve` 强制 HTTP Basic auth，密码取 `$KILO_SERVER_PASSWORD` —— 由 run.sh 设置
- **真实 MCP 配置在 `~/.config/kilo/kilo.json`**，不是 worker 生成的
  `work_dir/.kilo/kilo.jsonc`。排查 Kilo MCP 问题要看前者

## 注意
- 所有脚本都假设在 CloseCrab 根目录执行或通过绝对路径调用
- 不要删除 `config/env.sh`，deploy.sh 依赖它
- 修改 Firestore schema 时考虑已部署 bot 的兼容性
