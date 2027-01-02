# CloseCrab

<p align="right">
  <a href="README.md"><img src="https://img.shields.io/badge/lang-中文-DE2910?style=flat-square" alt="中文"/></a>
  <a href="README.en.md"><img src="https://img.shields.io/badge/lang-English-1A73E8?style=flat-square" alt="English"/></a>
  <a href="https://github.com/yangwhale/CloseCrab/actions/workflows/ci.yml"><img src="https://github.com/yangwhale/CloseCrab/actions/workflows/ci.yml/badge.svg" alt="CI"/></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-5F6368?style=flat-square" alt="License"/></a>
</p>

<p align="center">
  <img src="crab-with-claude-code-inside.png" alt="CloseCrab" width="520"/>
</p>

<p align="center"><b>Turn agent CLIs like Claude Code into always-on assistants:<br/>
message them in Lark/Feishu, Discord or DingTalk, or hold-to-talk in your own iPhone / Mac app — and they actually get work done on your machine.</b></p>

<!-- screenshot: hero-app-and-feishu -->

CloseCrab does not re-implement an agent. It drives the official CLI processes (Claude Code, Gemini CLI, Antigravity CLI,
OpenClaw, Kilo Code, DeepSeek Harness, …) and only handles how messages come in, how results go back, and how bots work together.
Every upstream skill, MCP server and plugin works as-is, and CLI upgrades arrive for free.

> The detailed docs ([Quick Start](docs/quick-start.md), [Features](docs/features.md), …) are currently in Chinese.

---

## What it does

| | Capability | In one line |
|---|---|---|
| 💬 | **Chat bots on several platforms** | Lark/Feishu (most complete), Discord text channels, DingTalk, plus a self-hosted HTTP entry. Streaming progress cards, plan-approval cards, emoji reactions as quick answers, `/status` `/sessions` and more, and a single "stop" halts the current turn |
| 📱 | **Talk from the iPhone / Mac app** | The companion iOS / macOS app ([agent-starter-swift](https://github.com/yangwhale/agent-starter-swift)): type or hold-to-talk, listen to replies with pause / seek / replay, one room per bot, images and files both ways |
| 🎙️ | **Voice in, voice out** | Voice messages on chat platforms are transcribed before reaching the agent, and replies can come back as voice; the app uses LiveKit real-time audio |
| 🤝 | **Bots working together** | Leader / Teammate roles and @-mention dispatch in a team group; bot-to-bot messages through a Firestore inbox with real-time delivery; a multi-phase task protocol that separates progress updates from the final hand-off, so you don't pay for extra turns |
| ⏰ | **Schedules and watchers** | `cron-tool` wakes a bot at a given time; `watch-task` periodically sends a small model to check a long-running job — silent when nothing changed, reports on progress, hands off when done |
| 🔄 | **7 swappable workers** | `claude` `gemini` `agy` `jetski` `openclaw` `kilo` `dsh` — change one config field and restart to swap the "brain"; channels, identity and team role stay the same |

---

## Architecture

```mermaid
flowchart LR
    subgraph ENTRY["Entry points"]
        FS_CHAT["Lark / Feishu"]
        DC["Discord text"]
        DT["DingTalk"]
        WEB["web (HTTP)"]
        APP["iOS / Mac app"]
    end

    APP <-->|"text · hold-to-talk · reply audio"| SFU["LiveKit SFU"]

    subgraph BOT["One bot = one process (supervised by run.sh)"]
        CH["Channel adapters<br/>UnifiedMessage"]
        APPCH["App channel<br/>+ voice output"]
        CORE["BotCore<br/>routing · sessions · logs · stop"]
        SPEECH["STT / TTS"]
        WK["Worker"]
    end

    FS_CHAT --> CH
    DC --> CH
    DT --> CH
    WEB --> CH
    SFU <--> APPCH
    CH --> CORE
    APPCH --> CORE
    CORE <--> SPEECH
    CORE --> WK
    WK <-->|"stdio / socketpair / HTTP"| CLI["Agent CLI<br/>Claude Code · Gemini CLI · agy · ..."]
    CLI --> TOOLS["Skills · MCP · Shell"]

    CORE <--> DB[("Firestore<br/>config · logs · inbox · schedules")]
    CRON["cron-daemon<br/>schedules · watchers"] --> DB
    OTHER["Other bots"] <--> DB
```

- **One process per bot**, restarted by `run.sh` according to the exit code (42 = `/restart`, 1 = config error, no restart, …).
- **All config lives in Firestore.** The local `.env` holds only `FIRESTORE_PROJECT` and `FIRESTORE_DATABASE`; platform credentials, model, allowlist and team role live in the `bots/{name}` document, edited with `scripts/config-manage.py`.
- **Pluggable workers.** Claude Code over stream-JSON on a Unix socketpair; Gemini CLI / agy / jetski / OpenClaw over ACP (JSON-RPC over NDJSON); Kilo over HTTP + SSE; DeepSeek Harness over stdio JSON-RPC.

---

## Quick start

Shortest path: a GCP project (Vertex AI + Firestore) → `./deploy.sh` → a Lark or Discord app → `config-manage.py create` → `launcher.sh start`.

```bash
git clone https://github.com/yangwhale/CloseCrab.git && cd CloseCrab
cp .env.example .env            # set FIRESTORE_PROJECT / FIRESTORE_DATABASE
./deploy.sh                     # interactive; it takes over this machine's Claude Code setup — read the Quick Start first
python3 scripts/config-manage.py create mybot --channel host \
    --app-id cli_xxx --app-secret xxx --allowed-open-ids ou_xxx
scripts/launcher.sh start mybot
```

Prerequisites, every flag and troubleshooting: **[docs/quick-start.md](docs/quick-start.md)**.
To try the app on a Mac without cloud Firestore, see the [local one-command stack](docs/local-mac-stack.md).

---

## Strengths

- **Wraps agents instead of rebuilding them.** Official CLIs, zero adaptation for skills / MCP / plugins; channels, teams and schedules work across all 7 workers.
- **Built to stay on.** Process supervision with exit-code rules, start on boot (Linux `@reboot` / macOS LaunchAgent), back-off when Firestore is briefly unreachable at startup, a post-deploy smoke test.
- **Token cost is a first-class concern.** Notify-only messages never trigger a turn; watchers use a small model and stay silent when nothing changed; multi-phase tasks make the main bot reason only once, at the end.
- **One control plane for many bots on many machines.** No ssh-ing around to edit files; `/status`, `session-status.py` and `prompt-audit.py` show each bot's model, usage and cold-start token budget.
- **Engineering guard rails.** pytest + ruff in CI, fully pinned dependencies, a pre-commit scan for credentials and internal data, and a versioned app ↔ server contract checked by tests.

## Known limitations

Please read before deploying:

- **Tied to Google Cloud.** Firestore is a hard dependency (config, logs, inbox and schedules all live there); there is no other storage backend.
  The Claude Code config written by `deploy.sh` uses **Vertex AI** (`CLAUDE_CODE_USE_VERTEX=1`); to use the Anthropic API directly you edit `~/.claude/settings.json` yourself.
  Speech recognition and synthesis use Google Cloud Speech / Gemini. The local stack uses the Firestore emulator, but voice still needs gcloud credentials.
- **Bound by the upstream CLIs.** CloseCrab can only do what the CLI it drives can do; protocol changes or regressions upstream mean the worker has to follow. Try CLI upgrades on a non-critical bot first.
- **Real-time voice is LiveKit + our own app only.** Chat platforms get "send a clip, get a clip back", not live calls.
  The app has to be built and signed with Xcode (not on the App Store), and the server side needs a self-hosted LiveKit SFU and token service; only the author's own deployment notes exist so far — **a generic self-hosting guide is not written yet**.
- **`deploy.sh` takes over the machine's Claude Code environment.** It overwrites `~/.claude/settings.json`, symlinks the repo's `CLAUDE.md` to `~/.claude/CLAUDE.md`, installs skills and several CLIs, adds a start-on-boot entry, and runs `sudo apt-get`. Use a **dedicated Linux user or machine**.
- **No sandbox; multi-user is not multi-tenant.** The agent has the permissions of the system user running it; users of one bot share its filesystem. Anyone who can write to Firestore can send instructions to any bot.
- **Chinese- and Lark-first.** Code comments, logs and most docs are in Chinese; Lark has the richest features, DingTalk is text only; `cron-tool` supports only the `Asia/Hong_Kong` and `UTC` time zones.
- **Single maintainer, fast-moving.** Config fields and commands change (e.g. the main channel was renamed from `feishu` to `host` on 2027-01-01, the old name still works); workers are not feature-equal; switching workers needs a restart; an app-only bot still needs placeholder Lark credentials.

## Security

**In essence this project turns chat messages into shell commands on your machine.**

- An empty allowlist **rejects everyone**; opening a bot to everyone requires an explicit `allow_all: true`. Lark / DingTalk use `channels.<channel>.allowed_open_ids`, Discord uses the top-level `allowed_user_ids`.
- The agent reads web pages, PDFs and messages from others, any of which may carry instructions (prompt injection). Don't let it process untrusted input on a machine that can reach production credentials.
- Platform tokens are stored in Firestore, never in git; lock Firestore down with IAM.
- To report a vulnerability, see [SECURITY.md](SECURITY.md).

---

## Documentation

| Topic | Doc |
|---|---|
| Set up a bot from scratch | [Quick Start](docs/quick-start.md) |
| Feature tour | [Features](docs/features.md) |
| Whole stack on one Mac, no cloud Firestore | [Local stack](docs/local-mac-stack.md) |
| How the repos fit together, how each runs its tests | [Stack overview](docs/stack-overview.md) |
| Full-stack deployment (bot + LiveKit SFU + token service + app) | [Stack deployment](docs/stack-deploy.md) |
| Config reference, platforms, troubleshooting | [Full reference](docs/full-reference.md) |
| Code structure and layering | [Architecture](docs/architecture.md) |
| App ↔ server interface | [LiveKit contract](docs/livekit-cross-end-contract.md) (source of truth: [`contracts/app-livekit.v1.json`](contracts/app-livekit.v1.json)) |
| Schedules and watchers | [Timeline design](docs/task-scheduler-design.md) |
| Multi-phase bot-to-bot tasks | [Inbox task protocol](docs/inbox-task-protocol.md) · [Manager pattern](docs/manager-pattern.md) |
| Worker deployment | [OpenClaw](docs/openclaw-deploy-quickstart.md) · [DeepSeek Harness](docs/dsh-worker-deploy.md) · [Kilo design](docs/kilo-worker-design.md) |
| Self-hosted LiveKit SFU | [SFU quick start](docs/voice-deploy-quickstart.md) |
| Tests and CI | [Testing](docs/testing.md) · [CI](docs/ci.md) |
| Retired features (Zello, Discord voice, browser voice calls, digital human, Live2D) | [Archive register](docs/ARCHIVED.md) |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

Copyright 2025-2026 Chris Yang (yangwhale). [Apache License 2.0](LICENSE).
The companion app lives in a separate repository under its own license (a few of its files come from third-party work under a non-commercial license — see that repo's README).
