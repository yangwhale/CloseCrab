#!/usr/bin/env python3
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

"""CloseCrab entry point.

Usage:
  python -m closecrab --bot jarvis
  python -m closecrab --bot jarvis --daemon
  python -m closecrab --list
"""

import argparse
import logging
from logging.handlers import RotatingFileHandler
import os
import shutil
import signal
import sys
from pathlib import Path

from .constants import G, FIRESTORE_PROJECT, FIRESTORE_DATABASE
from .system_prompt import build_system_prompt

RESTART_EXIT_CODE = 42


#: 启动时读不到 Firestore 配置（网络没通、暂时 5xx / 超时 / 凭据还没就绪）的退出码。
#: 75 ＝ sysexits.h 的 EX_TEMPFAIL。run.sh 对它重启（计入连续失败，>10 次照样停），
#: 跟 1（真配置错误，不重启）分开 —— 开机 @reboot 时网络常常还没通，
#: 以前这里一律 exit 1，bot 就永远起不来。
EXIT_CONFIG_TEMPFAIL = 75

#: 进程内重试的间隔（秒）：首次失败后再试 len() 次，合计约 1 分钟，仍不行再交给 run.sh。
_CONFIG_READ_RETRY_DELAYS = (2, 4, 8, 16, 30)


def _is_transient_config_error(exc: BaseException) -> bool:
    """读 Firestore 配置失败时，这个异常是不是「暂时读不到」（值得重试）。

    暂时的：网络 / DNS / 超时、服务端 5xx / 429、gRPC 重试耗尽、拿 token 失败，
    以及 401 / 403（IAM 刚生效、元数据服务器的 token 还没就绪都是这个样子；
    真的是权限配错，run.sh 的连续失败上限会停下来）。
    `DefaultCredentialsError` 也算：GCE 上 ADC 靠探元数据服务器，开机早期探不到就报它。

    其余（KeyError / TypeError / ValueError…，多半是文档内容本身不对）不是暂时的，
    重试也一样，按配置错误处理。沿 `__cause__` / `__context__` 往里看（RetryError 把原因挂在 cause 上）。
    """
    import socket

    transient: list[type] = [ConnectionError, TimeoutError, socket.gaierror, socket.timeout]
    try:
        from google.api_core import exceptions as gexc
        transient += [
            gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.InternalServerError,
            gexc.BadGateway, gexc.GatewayTimeout, gexc.TooManyRequests,
            gexc.ResourceExhausted, gexc.Aborted, gexc.Unknown,
            gexc.PermissionDenied, gexc.Unauthenticated, gexc.RetryError,
        ]
    except ImportError:
        pass
    try:
        from google.auth import exceptions as aexc
        transient += [aexc.TransportError, aexc.RefreshError, aexc.DefaultCredentialsError]
    except ImportError:
        pass
    types = tuple(transient)

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        if isinstance(cur, types):
            return True
        seen.add(id(cur))
        cur = cur.__cause__ or cur.__context__
    return False


def _load_bot_config(bot_name: str, *, retry_delays=_CONFIG_READ_RETRY_DELAYS, sleep=None) -> dict:
    """从 Firestore 加载指定 bot 的配置。

    - bot 文档不存在、文档内容解析不了 → 配置错误，exit 1（run.sh 不重启）；
    - 暂时读不到（见 `_is_transient_config_error`）→ 进程内按 `retry_delays` 退避重试，
      仍不行 exit `EXIT_CONFIG_TEMPFAIL`，交给 run.sh 重启。
    """
    import time

    from .infra.config_store import load_bot_config_from_firestore

    sleep = sleep or time.sleep
    # 这时日志还没配好（日志文件路径在配置里），只能打到终端 / run.sh 的输出
    attempt = 0
    while True:
        try:
            cfg = load_bot_config_from_firestore(bot_name)
            break
        except Exception as e:
            what = f"{type(e).__name__}: {e}"
            if not _is_transient_config_error(e):
                print(f"Error: reading bot '{bot_name}' config from Firestore failed "
                      f"(config error, not retrying): {what}", file=sys.stderr)
                sys.exit(1)
            if attempt >= len(retry_delays):
                print(f"Error: bot '{bot_name}' config still unreadable after {attempt + 1} attempts: "
                      f"{what}; exit {EXIT_CONFIG_TEMPFAIL} so run.sh retries", file=sys.stderr)
                sys.exit(EXIT_CONFIG_TEMPFAIL)
            delay = retry_delays[attempt]
            attempt += 1
            print(f"Warning: bot '{bot_name}' config temporarily unreadable ({what}); "
                  f"retry {attempt}/{len(retry_delays)} in {delay}s", file=sys.stderr)
            sleep(delay)
    if not cfg:
        print(f"Error: bot '{bot_name}' not found in Firestore")
        sys.exit(1)
    return cfg


def gbrain_index_enabled(gbrain_cfg) -> bool:
    """GBrain 索引要不要注入 system prompt：只有显式 `enabled: true` 才注入，缺省 / 其他值一律不注入。"""
    return isinstance(gbrain_cfg, dict) and gbrain_cfg.get("enabled") is True


def auth_summary(channel_type: str, cfg: dict) -> str:
    """启动日志里的白名单摘要：按当前主通道报对的那份名单，Discord 那份另列。

    主通道（host / lark）和钉钉的白名单在 `allowed_open_ids`，Discord 的在 `allowed_user_ids`；
    以前一律打 `allowed_user_ids` 的人数，主通道 bot 上永远是 0，看着像没配白名单。
    """
    discord_n = len(cfg.get("allowed_user_ids") or ())
    open_n = len(cfg.get("allowed_open_ids") or ())
    if channel_type in ("feishu", "lark"):
        parts = [f"host {open_n} open_ids"]
    elif channel_type == "dingtalk":
        parts = [f"dingtalk {open_n} staff_ids"]
    elif channel_type == "web":
        parts = ["web bearer token"]
    else:
        parts = [f"discord {discord_n} users"]
    if channel_type != "discord" and discord_n:
        parts.append(f"discord {discord_n} users")
    if cfg.get("allow_all") is True:
        parts.append("allow_all")
    return "; ".join(parts)


def _resolve_config(bot_name: str) -> dict:
    """解析最终配置，从 Firestore 读取。"""
    cfg = _load_bot_config(bot_name)
    channel_type = cfg.get("channel", "discord")

    # state_dir: 每个 bot 独立
    state_dir = Path.home() / f".claude/closecrab/{cfg['name']}"

    allowed = cfg.get("allowed_user_ids", [])
    auto_channels = cfg.get("auto_respond_channels", [])

    # Team 配置：提取 known_team_bots
    team = cfg.get("team")
    known_team_bots = set()
    if team:
        role = team.get("role", "")
        _conv = str if channel_type in ("feishu", "lark") else int
        def _safe_conv(val):
            try:
                return _conv(val)
            except (ValueError, TypeError):
                return None
        if role == "leader":
            for bot_id in (team.get("teammates") or {}).values():
                v = _safe_conv(bot_id)
                if v is not None:
                    known_team_bots.add(v)
        elif role == "teammate":
            leader_id = team.get("leader_bot_id")
            if leader_id:
                v = _safe_conv(leader_id)
                if v is not None:
                    known_team_bots.add(v)
            for bot_id in (team.get("other_bot_ids") or {}).values():
                v = _safe_conv(bot_id)
                if v is not None:
                    known_team_bots.add(v)

    return {
        "name": cfg["name"],
        "display_name": str(cfg.get("display_name") or "").strip(),
        "description": cfg.get("description", ""),
        "channel": channel_type,
        "token": cfg.get("token", ""),
        "model": cfg.get("model", ""),
        "claude_bin": os.path.expanduser(cfg.get("claude_bin", shutil.which("claude") or "~/.local/bin/claude")),
        "work_dir": os.path.expanduser(cfg.get("work_dir", "~/")),
        "timeout": int(cfg.get("timeout", 600)),
        "stt_engine": cfg.get("stt_engine", "gemini"),
        "allowed_user_ids": set(int(x) for x in allowed) if allowed else set(),
        "auto_respond_channels": set(int(x) for x in auto_channels) if auto_channels else set(),
        "state_dir": str(state_dir),
        "log_file": state_dir / "bot.log",
        "team": team,
        "known_team_bots": known_team_bots,
        "log_channel_id": int(cfg["log_channel_id"]) if cfg.get("log_channel_id") else None,
        "inbox": cfg.get("inbox"),
        "email": cfg.get("email"),
        # Lark 专属
        "_lark_app_id": cfg.get("_lark_app_id", ""),
        "_lark_app_secret": cfg.get("_lark_app_secret", ""),
        # 主通道（host，原名 feishu）专属
        "app_id": cfg.get("app_id", ""),
        "app_secret": cfg.get("app_secret", ""),
        "allowed_open_ids": set(str(x) for x in cfg.get("allowed_open_ids", [])),
        "allow_all": cfg.get("allow_all") is True,
        "auto_respond_chats": set(str(x) for x in cfg.get("auto_respond_chats", [])),
        "log_chat_id": cfg.get("log_chat_id", ""),
        "accelerator_override": cfg.get("accelerator_override", ""),
        "worker_type": cfg.get("worker_type", "claude"),
        # ⛔ 加字段要同时改 config_store.py 的 cfg 和这里 —— 这个 return 是
        #    手工列举的白名单，漏了不报错，只是那个字段永远读不到。
        "effort_level": cfg.get("effort_level", ""),
        # web channel 专属
        "web_host": cfg.get("web_host", "127.0.0.1"),
        "web_port": int(cfg.get("web_port", 8800)),
        "web_auth_token_env": cfg.get("web_auth_token_env", ""),
        "claude_proxy_url": cfg.get("claude_proxy_url"),
        # LiveKit voice IO 配置 (仅飞书 channel 用): {url, api_key, frontend_url, enabled}；api_secret 在 Secret Manager
        "livekit": cfg.get("livekit") or {},
        # GBrain index injection 配置: {list_limit, salience_days, base_url, creds_path, timeout, enabled}
        "gbrain_index": cfg.get("gbrain_index") or {},
        # 飞书收发开关（缺省 on）。见 channels/feishu_link.py
        "feishu_link": cfg.get("feishu_link"),
        # 主通道配置读自 channels.host 还是旧的 channels.feishu（infra/host_config.py）；
        # HostChannel 运行中回写（voice_mode_users）写回同一段
        "host_section": cfg.get("host_section"),
    }


#: 单个 bot.log 的上限与保留份数。64 MiB × (1 ＋ 3) ＝ 每个 bot 最多 256 MiB。
#: ⛔ 2026-09-20 加的。在这之前这里是裸的 FileHandler，**全 fleet 一个轮转都没有**：
#:   jarvis 557 MiB、bunny 230、xiaoaitongxue 137、tianmaojingling 88 —— 快 1 GiB。
#:   ⭐ 判据：**任何只增不减的文件都要有上限。** 「平时也没多大」不是上限，
#:     它只是说明还没遇上会刷屏的那条日志（这次就是 sidecar 那条每 3 秒一行的诊断）。
_LOG_MAX_BYTES = 64 * 1024 * 1024
_LOG_BACKUPS = 3


def _setup_logging(log_file: Path, bot_name: str):
    """配置日志，每个 bot 独立 log 文件，带大小轮转。"""
    log_file = Path(log_file)
    log_file.parent.mkdir(parents=True, exist_ok=True)

    fmt = f"%(asctime)s [{bot_name}] [%(levelname)s] %(name)s: %(message)s"

    root = logging.getLogger()
    root.handlers.clear()

    logging.basicConfig(
        level=logging.INFO,
        format=fmt,
        handlers=[
            logging.StreamHandler(),
            RotatingFileHandler(
                log_file, maxBytes=_LOG_MAX_BYTES,
                backupCount=_LOG_BACKUPS, encoding="utf-8",
            ),
        ],
    )


def main():
    parser = argparse.ArgumentParser(description="CloseCrab Bot")
    parser.add_argument("--bot", type=str, default=None,
                        help="Bot name (e.g., jarvis, tommy)")
    parser.add_argument("--daemon", action="store_true",
                        help="Run in background (daemon mode)")
    parser.add_argument("--list", action="store_true",
                        help="List available bots from Firestore")
    args, _ = parser.parse_known_args()

    if not args.list and not args.bot:
        parser.error("--bot is required (or use --list)")

    # --list: 列出可用 bot
    if args.list:
        from google.cloud import firestore
        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        docs = db.collection("bots").stream()
        bots = [(doc.id, doc.to_dict() or {}) for doc in docs]
        print(f"Available bots ({len(bots)}):")
        for name, cfg in sorted(bots):
            channel = cfg.get("active_channel", "?")
            model = cfg.get("model", "?")
            desc = cfg.get("description", "")
            print(f"  {name:20s}  channel={channel:8s}  model={model:30s}  {desc}")
        sys.exit(0)

    # 解析配置
    cfg = _resolve_config(args.bot)
    bot_name = cfg["name"]

    # 日志
    _setup_logging(cfg["log_file"], bot_name)
    log = logging.getLogger("closecrab.main")

    # Daemon 模式
    if args.daemon:
        pid = os.fork()
        if pid > 0:
            print(f"Bot '{bot_name}' started in background (PID: {pid})")
            print(f"Log: {cfg['log_file']}")
            sys.exit(0)
        os.setsid()

    # 同一个 bot 只许一个实例（daemon fork 之后拿，锁跟着真正干活的那个进程）。
    from .infra import instance_lock
    instance_lock.acquire(cfg["state_dir"], bot_name)

    log.info(f"Starting CloseCrab '{bot_name}'...")
    log.info(f"  model: {cfg['model']}")
    log.info(f"  state_dir: {cfg['state_dir']}")

    # 信号处理
    def _signal_handler(signum, frame):
        log.warning(f"Received signal {signum} ({signal.Signals(signum).name}), exiting...")
        sys.exit(128 + signum)
    signal.signal(signal.SIGHUP, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    channel_type = cfg["channel"]

    # 设置 BOT_NAME 环境变量，供 scripts/inbox-send.py 使用
    os.environ["BOT_NAME"] = bot_name
    # 语音合成走 Vertex：GOOGLE_CLOUD_PROJECT 没设的机器，用全局配置
    # config/global.gcp_project 兜底。
    # 不设的话 gemini_tts 会退回 GEMINI_API_KEY，而那把 key 已经调不了 Gemini（API_KEY_INVALID）。
    # 放在 Python 里而不是 run.sh：run.sh 的 wrapper 一跑好几天，自重启不会重读它。
    # 设了 GOOGLE_GEMINI_BASE_URL（Gemini 走兼容网关、api key 模式）就不兜底：
    # 兜上 GOOGLE_CLOUD_PROJECT 会让 gemini_tts / tts-generate 这类「有项目就先试 Vertex」的代码绕回 Vertex。
    if not os.environ.get("GOOGLE_CLOUD_PROJECT") and not os.environ.get("GOOGLE_GEMINI_BASE_URL"):
        try:
            from .constants import get as _gcfg
            _proj = _gcfg("gcp_project", "")
            if _proj:
                os.environ["GOOGLE_CLOUD_PROJECT"] = _proj
        except Exception as e:  # noqa: BLE001
            logging.getLogger("closecrab.main").warning("读 gcp_project 兜底失败: %s", e)

    # 解析 STT 引擎名和参数
    stt_raw = cfg["stt_engine"]
    stt_engine_name = stt_raw.split(":")[0] if ":" in stt_raw else stt_raw
    whisper_model = stt_raw.split(":")[1] if ":" in stt_raw else os.environ.get("WHISPER_MODEL", "medium")

    # 组装组件
    from .core.auth import Auth
    from .core.session import SessionManager
    from .bot.botcore import BotCore
    from .speech.stt import STTEngine

    # 这份是 Discord 的名单：只有 Discord 通道拿它鉴权，别的通道名单空着是正常的，不打「全部拒绝」警告
    auth = Auth(allowed_user_ids=cfg["allowed_user_ids"], allow_all=cfg.get("allow_all", False),
                warn_if_empty=(channel_type == "discord"))
    session_mgr = SessionManager(state_dir=cfg["state_dir"])

    # Channel 切换检测：如果 channel 变了，清掉所有 active session 防止跨 channel resume 崩溃
    _channel_file = Path(cfg["state_dir"]) / "last_channel"
    _prev_channel = _channel_file.read_text().strip() if _channel_file.exists() else None
    if _prev_channel and _prev_channel != channel_type:
        log.info(f"Channel switched: {_prev_channel} → {channel_type}, clearing active sessions")
        data = session_mgr.load()
        for user_key in data:
            if data[user_key].get("active"):
                session_mgr.archive(user_key, data[user_key]["active"])
        log.info(f"Archived {len(data)} active sessions")
    _channel_file.write_text(channel_type)

    # 顶层 `livekit` 配置原来给浏览器 /voice 通话（2027-01-02 归档）；现在只剩喂给
    # build_system_prompt 那个早就作废的 `livekit_enabled` 参数（删不删见 architecture.md 第八节）。
    livekit_cfg = cfg.get("livekit") or {}
    livekit_enabled = bool(livekit_cfg.get("enabled")) and channel_type in ("feishu", "lark")
    worker_type = cfg.get("worker_type", "claude")
    system_prompt = build_system_prompt(
        bot_name,
        team=cfg.get("team"),
        channel_type=channel_type,
        livekit_enabled=livekit_enabled,
        worker_type=worker_type,
        model=cfg.get("model", ""),
        inbox_enabled=bool(cfg.get("inbox")),
        display_name=cfg.get("display_name", ""),
    )

    stt = STTEngine(
        engine=stt_engine_name,
        project=os.environ.get("GOOGLE_CLOUD_PROJECT", G.GCP_PROJECT),
        location=os.environ.get("CHIRP2_LOCATION", "us-central1"),
        whisper_model=whisper_model,
    )

    # Firestore client（对话日志用）
    from google.cloud import firestore as _firestore
    db = _firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)

    # Non-Claude workers: inject MEMORY.md into system prompt
    # (Claude Code loads memory automatically; the others do not)
    #
    # dsh is deliberately NOT here. It has the same mechanism Claude Code does:
    # dsh-agent-instructions reads $DSH_HOME/AGENTS.md (and CLAUDE.md by name)
    # and renders it as a budgeted <system-reminder>. DSHWorker publishes the
    # index there on every start, so injecting it again would put the same 20K
    # in front of the model twice.
    if worker_type in ("gemini", "openclaw", "jetski", "agy"):
        project_name = os.path.expanduser("~").replace("/", "-")
        memory_dir = Path.home() / ".claude" / "projects" / project_name / "memory"
        memory_index = memory_dir / "MEMORY.md"
        _mem_read_tool, _mem_write_tool = "`read_file`", "`write_file` 或 `edit_file`"
        if memory_index.exists():
            try:
                memory_content = memory_index.read_text(encoding="utf-8")
                # 这行标题是 jetski_acp._MEMORY_MARKER 的切分点（规则段 / 记忆段分开算哈希），改了两边一起改
                system_prompt += (
                    f"\n\n## Auto Memory（与其他 bot 共享）\n"
                    f"以下是持久化记忆索引，由所有 bot 共同维护。\n\n"
                    f"**读取记忆**：用你的文件读取工具"
                    f"（{_mem_read_tool}）读取 `{memory_dir}/` 下的具体文件。"
                    f"其中 `shared/` 子目录通过 GCS 在所有 bot 间实时共享。\n\n"
                    f"**写入记忆**：如果对话中产生了值得跨 session 保留的经验，"
                    f"可以用 {_mem_write_tool} 写入 `{memory_dir}/shared/` 目录。"
                    f"文件格式与现有 topic 文件一致（纯 markdown，无 frontmatter）。"
                    f"写完后在 `{memory_index}` 的对应 section 里加一行索引。\n\n"
                    f"{memory_content}"
                )
                log.info(f"  Injected MEMORY.md ({len(memory_content)} chars) into {worker_type} system prompt")
            except Exception as e:
                log.warning(f"  Failed to read MEMORY.md: {e}")

    # Phase E: inject GBrain index for ALL worker types (always-in-context)
    # 要显式 opt-in：Firestore bots/{name}.gbrain_index.enabled 必须是 true（2027-01-02 起缺省关）。
    # GBrain 装的是私人记忆的副本，以前缺省开，没写这个字段的 bot（包括对外网页 bot）
    # 会把它注入 system prompt，外部用户能套出来。
    gbrain_cfg = cfg.get("gbrain_index") or {}
    if gbrain_index_enabled(gbrain_cfg):
        import asyncio as _asyncio_for_gbrain
        from closecrab.infra.gbrain_index import fetch_gbrain_index
        try:
            gbrain_md = _asyncio_for_gbrain.run(fetch_gbrain_index(
                creds_path=gbrain_cfg.get("creds_path", "~/.gbrain/cc-tw-claude-creds.json"),
                base_url=gbrain_cfg.get("base_url", "http://localhost:3131"),
                list_limit=int(gbrain_cfg.get("list_limit", 30)),
                salience_days=int(gbrain_cfg.get("salience_days", 14)),
                timeout=float(gbrain_cfg.get("timeout", 5.0)),
            ))
            if gbrain_md:
                system_prompt += f"\n\n{gbrain_md}"
                log.info(f"  Injected GBrain index ({len(gbrain_md)} chars) into system prompt")
        except Exception as e:
            log.warning(f"  GBrain index injection skipped: {e}")
    claude_proxy_url = cfg.get("claude_proxy_url")
    log.info(f"  worker_type: {worker_type}"
             f"{f', claude_proxy: {claude_proxy_url}' if claude_proxy_url else ''}")

    core = BotCore(
        auth=auth,
        session_mgr=session_mgr,
        claude_bin=cfg["claude_bin"],
        work_dir=cfg["work_dir"],
        timeout=cfg["timeout"],
        system_prompt=system_prompt,
        stt_engine_name=stt_engine_name,
        backbone_model=cfg["model"],
        effort_level=cfg.get("effort_level", ""),
        bot_name=bot_name,
        state_dir=cfg["state_dir"],
        db=db,
        worker_type=worker_type,
        claude_proxy_url=claude_proxy_url,
    )

    # 根据 channel 类型实例化 Channel
    if channel_type in ("feishu", "lark"):
        # 主通道（host，原名 feishu）。active_channel 写 "host" 或 "feishu" 都到这里
        # （config_store 把两者统一成内部标记 "feishu"）
        from .channels.host import HostChannel
        from .channels.feishu_link import parse as _parse_feishu_link
        import lark_oapi as _lark

        if channel_type == "lark":
            app_id = cfg["_lark_app_id"]
            app_secret = cfg["_lark_app_secret"]
            domain = _lark.LARK_DOMAIN
        else:
            app_id = cfg["app_id"]
            app_secret = cfg["app_secret"]
            domain = _lark.FEISHU_DOMAIN

        if not app_id or not app_secret:
            log.error(f"{channel_type} app_id/app_secret not set for '{bot_name}'! Check Firestore config.")
            sys.exit(1)

        channel = HostChannel(
            app_id=app_id,
            app_secret=app_secret,
            core=core,
            auto_respond_chats=cfg.get("auto_respond_chats", set()),
            stt_engine=stt,
            bot_name=bot_name,
            known_team_bots=cfg.get("known_team_bots", set()),
            team_config=cfg.get("team"),
            log_chat_id=cfg.get("log_chat_id", ""),
            allowed_open_ids=cfg.get("allowed_open_ids", set()),
            allow_all=cfg.get("allow_all", False),
            inbox_config=cfg.get("inbox"),
            state_dir=cfg["state_dir"],
            domain=domain,
            feishu_link=_parse_feishu_link(cfg.get("feishu_link")),
            # lark 沿用旧行为：回写落在 channels.feishu
            config_section=cfg.get("host_section") or "feishu",
        )
    elif channel_type == "dingtalk":
        from .channels.dingtalk import DingTalkChannel

        client_id = cfg["app_id"]
        client_secret = cfg["app_secret"]
        if not client_id or not client_secret:
            log.error(f"DingTalk client_id/client_secret not set for '{bot_name}'! Check Firestore config.")
            sys.exit(1)

        channel = DingTalkChannel(
            client_id=client_id,
            client_secret=client_secret,
            core=core,
            stt_engine=stt,
            bot_name=bot_name,
            allowed_staff_ids=cfg.get("allowed_open_ids", set()),
            allow_all=cfg.get("allow_all", False),
            state_dir=cfg["state_dir"],
        )
    elif channel_type == "web":
        from .channels.web import WebChannel, check_listen_config, resolve_auth_token

        web_host = cfg.get("web_host", "127.0.0.1")
        try:
            web_token = resolve_auth_token(cfg.get("web_auth_token_env", ""))
            check_listen_config(web_host, web_token)
        except ValueError as e:
            log.error(f"web channel 拒绝启动: {e}")
            sys.exit(1)
        channel = WebChannel(
            core=core,
            bot_name=bot_name,
            host=web_host,
            port=cfg.get("web_port", 8800),
            state_dir=cfg["state_dir"],
            auth_token=web_token,
        )
    elif channel_type == "livekit":
        # 2027-01-01 取消：只开 App 的 bot 也走主通道（active_channel=host ＋ feishu_link=off），
        # 跟其他 bot 一条路。本地套件 `local-stack.sh up` 会自动迁移。
        log.error(f"'{bot_name}' 的 active_channel=livekit 已取消：改成 host（旧名 feishu 也行）并设 feishu_link=off"
                  "（本地套件跑一次 scripts/local-stack.sh up 会自动迁移）")
        sys.exit(1)
    else:
        from .channels.discord import DiscordChannel

        token = cfg["token"]
        if not token:
            log.error(f"Discord token not set for '{bot_name}'! Check Firestore config.")
            sys.exit(1)

        channel = DiscordChannel(
            bot_token=token,
            core=core,
            auto_respond_channels=cfg["auto_respond_channels"],
            stt_engine=stt,
            bot_name=bot_name,
            known_team_bots=cfg.get("known_team_bots", set()),
            team_config=cfg.get("team"),
            log_channel_id=cfg.get("log_channel_id"),
            inbox_config=cfg.get("inbox"),
        )

    team_info = ""
    if cfg.get("team"):
        role = cfg["team"].get("role", "")
        team_info = f", team_role={role}, known_bots={cfg['known_team_bots']}"
    model_display = cfg['model'] or f"(default {worker_type})"
    log.info(f"Components assembled: bot={bot_name}, channel={channel_type}, "
             f"auth={auth_summary(channel_type, cfg)}, worker={worker_type}, "
             f"model={model_display}, stt={stt_engine_name}{team_info}")

    if worker_type == "jetski":
        try:
            from .workers.jetski_cert_watch import ensure_watch
            from .workers.jetski_acp import _resolve_jetski_bin
            ensure_watch(bot_name, _resolve_jetski_bin())
        except Exception as e:
            log.warning(f"Jetski 证书检查失败 (non-fatal): {e}")

    # 映射 email 配置到通用环境变量
    email_cfg = cfg.get("email") or {}
    if email_cfg.get("user"):
        os.environ["FEISHU_SMTP_USER"] = email_cfg["user"]
        os.environ["FEISHU_SMTP_PASS"] = email_cfg.get("pass", "")
        os.environ["FEISHU_SMTP_HOST"] = email_cfg.get("smtp_host", "smtp.feishu.cn")
        os.environ["FEISHU_SMTP_PORT"] = str(email_cfg.get("smtp_port", 465))

    # 自注册到 Firestore registry
    try:
        from .infra.registry import register_bot
        register_bot(bot_name, {**cfg, "channel": channel_type})
    except Exception as e:
        log.warning(f"Registry self-registration failed (non-fatal): {e}")

    # Vertex Usage Policy fallback warmup: surface config errors (bad
    # model id, wrong region, schema mismatch, expired creds) in
    # startup log. R3 (2026-05-21 speed evo): changed from sync to
    # background thread — old sync warmup added 2-5s to startup which
    # speed-evo R2 identified as 42% of Layer 1 cold-start latency
    # (2.98s of 7.15s). Background fire keeps config-error visibility
    # in log (just async) at 0 blocking cost. warmup() is stateless smoke
    # test — try_fallback() works without prior warmup, so first refusal
    # is unaffected even if warmup is still in flight or fails.
    def _warmup_bg():
        try:
            import asyncio as _asyncio
            from .bot.usage_policy_fallback import warmup as _fb_warmup
            _asyncio.run(_fb_warmup(timeout_s=10))
        except Exception as e:
            log.warning(
                "usage_policy_fallback warmup (bg) crashed (non-fatal): %s", e
            )
    import threading as _threading
    _threading.Thread(
        target=_warmup_bg, daemon=True, name="fb-warmup-bg",
    ).start()

    # Cold-start prompt audit (background, non-blocking) — Chris 2026-05-21
    # 需求"增强可观测性, 启动时看上下文里有什么垃圾". 跑 prompt-audit.py
    # 拿 9 大段 token breakdown, 写到 bot.log. 不主动推用户 (避免每次
    # restart 都刷屏); user 想看可飞书发 /context 看完整 breakdown 卡片.
    def _audit_bg():
        try:
            import subprocess
            audit_script = (
                Path(__file__).resolve().parent.parent / "scripts" / "prompt-audit.py"
            )
            if not audit_script.exists():
                return
            # --no-save: 启动这次**不写趋势历史**。它的目的是往 bot.log 里
            # 留一份当下快照给人看，不是记录趋势。少了这个参数，一台机器
            # 5 个 bot 每次重启就往 prompt-audit-history.jsonl 写 5 条，
            # 周一那次定时体检的「上次」会变成几分钟前某个 bot 重启时的记录 ——
            # 环比退化成跟噪音比，趋势被淹掉。(2026-08-10)
            result = subprocess.run(
                ["python3", str(audit_script), "--bot", bot_name, "--no-save"],
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode == 0:
                log.info("Cold-start prompt audit:\n%s", result.stdout)
            else:
                log.warning(
                    "prompt-audit returned %d, stderr=%s",
                    result.returncode, result.stderr[:200],
                )
        except Exception as e:
            log.warning("prompt-audit (bg) crashed (non-fatal): %s", e)
    _threading.Thread(
        target=_audit_bg, daemon=True, name="prompt-audit-bg",
    ).start()

    # App（CloseCrab App，LiveKit 房间里的 `lk.chat` 文字 / `cc.voice` 按住说话）→ bot：
    # 一个独立的 LiveKit 通道，跟主通道平级，收下的消息交给 BotCore（不再借飞书）。
    # BotCore 把它同步给会话挂着的其他通道显示（飞书里那行「📱 CloseCrab：…」），再决定谁跑这一轮。
    # 它不自己连房间：挂在 `livekit/room.py` 那条唯一的房间连接上，所以要在语音 client 连房间之前挂好。
    #
    # 先做 App 的装配（第 9 批 9d，docs/architecture.md 3.5.9）：房间插件（App 的 RPC、连上后补发状态、名片登记）
    # 和播放状态广播的监听。下层不再自己 import App，这里是唯一接上的地方；漏了的话房间连接起来时记 WARNING。
    # 所有主通道（host / web / dingtalk / discord）和本机一键版都走到这里。
    try:
        from .app import wiring as app_wiring
        app_wiring.install()
    except Exception as e:
        log.warning(f"App 装配失败 (non-fatal): {e}")
    try:
        from .channels.app import AppChannel
        _lk_channel = AppChannel(core, stt=stt, bot_name=bot_name)
        core.attach_channel(_lk_channel)
        _lk_channel.attach()
    except Exception as e:
        log.warning(f"LiveKit 通道（App）挂接失败 (non-fatal): {e}")

    # bot 说话那一整段（TTS 音色、语音线程、LiveKit 输出）交给
    # BotVoiceClient 起。顺序和各路的开关判断照旧，见 BotVoiceClient.start。
    # 上面那个 LiveKit 通道是反方向（App → bot），不归它管。
    try:
        from .bot.voice_client import VoiceConfig, init_client
        init_client(bot_name, VoiceConfig(channel_type=channel_type)).start()
    except Exception as e:
        log.warning(f"语音 client 启动失败 (non-fatal): {e}")

    # 启动 Channel
    # Why os._exit instead of sys.exit / return: LiveKit Rust SDK spawns
    # native OS threads (tokio-rt-worker, AudioDevice, AudioSourceCapt,
    # network_thread, signaling_thread) that Python's interpreter cannot
    # join during normal shutdown. Without os._exit, the process hangs
    # indefinitely after channel.run() returns — the bot becomes a zombie
    # that holds Firestore `status=online` but ignores all incoming events.
    # LiveKit room won't disconnect gracefully (server reaps via heartbeat
    # timeout ~30s), but that's acceptable vs a hung bot.
    exit_code = 0
    try:
        log.info(f"Starting {channel_type} channel for '{bot_name}'...")
        channel.run(core)
    except KeyboardInterrupt:
        log.info(f"Bot '{bot_name}' stopped by KeyboardInterrupt")
        exit_code = 130
    except SystemExit as e:
        log.warning(f"Bot '{bot_name}' stopped by SystemExit: {e}")
        exit_code = e.code if isinstance(e.code, int) else 1
    except Exception as e:
        if channel.restart_requested:
            log.info(f"Restart shutdown (ignored error: {e})")
        else:
            log.error(f"Bot '{bot_name}' crashed: {e}", exc_info=True)
            exit_code = 1

    if channel.restart_requested:
        log.info(f"Restart requested for '{bot_name}', exiting with code 42")
        exit_code = RESTART_EXIT_CODE
    else:
        # 非自重启的退出（SIGTERM / 关机 / 崩溃）：registry 标 offline，否则会一直显示 online。
        # 自重启（42）几秒后就会重新 register，不标，免得 status 闪一下。
        try:
            from .infra.registry import mark_offline
            mark_offline(bot_name)
        except Exception as e:  # noqa: BLE001
            log.warning(f"mark_offline 调用失败 (non-fatal): {e}")

    os._exit(exit_code)


if __name__ == "__main__":
    main()