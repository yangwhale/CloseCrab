#!/usr/bin/env python3
"""Manage bot configurations in Firestore.

Usage:
    config-manage.py list
    config-manage.py show <bot_name>
    config-manage.py create <bot_name> --channel <type> [channel options]
    config-manage.py add-channel <bot_name> <channel_type> [channel options]
    config-manage.py set-channel <bot_name> <channel_type>
    config-manage.py set-model <bot_name> <preset>     (claude-opus-4.6|claude-opus-4.7|claude-sonnet-4.6|gemini-3-flash|gemini-3.1-pro)
    config-manage.py set-worker-type <bot_name> <claude|gemini|kilo|openclaw|dsh>
    config-manage.py set-feishu-link <bot_name> <on|off>
    config-manage.py set <bot_name> <field> <value>
    config-manage.py delete <bot_name>

Channel options:
    Discord:   --token TOKEN [--log-channel-id ID] [--auto-respond-channels "ID1,ID2"]
    Host:      --app-id ID --app-secret SECRET [--log-chat-id ID]   （主通道；原名 feishu，仍兼容）
    Lark:      --app-id ID --app-secret SECRET
    DingTalk:  --client-id ID --client-secret SECRET

Examples:
    config-manage.py create newbot --channel discord --token "MTxx..."
    config-manage.py add-channel jarvis host --app-id "cli_xxx" --app-secret "xxx"
    config-manage.py set-channel jarvis discord
    config-manage.py set-worker-type tiemu gemini
    config-manage.py set jarvis model claude-sonnet-4-6@default

主通道（host）：原名 feishu，2027-01-01 改名。`active_channel` 写 host 或 feishu 都行；
配置段 channels.host 优先、没有再读 channels.feishu（closecrab/utils/host_config.py）。
老 bot 迁移用 scripts/migrate-feishu-to-host.py。
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
from closecrab.utils.host_config import HOST_CHANNEL_NAMES, host_config_section, is_host_channel
from google.cloud import firestore

def _detect_claude_bin() -> str:
    """Auto-detect claude binary path."""
    import shutil
    return shutil.which("claude") or "~/.local/bin/claude"

DEFAULT_CONFIG = {
    "claude_bin": _detect_claude_bin(),
    "work_dir": "~/",
    "timeout": 600,
    "stt_engine": "gemini",
    "allowed_user_ids": [],
    "inbox": {
        "backend": "firestore",
        "project": FIRESTORE_PROJECT,
        "database": FIRESTORE_DATABASE,
    },
}


def get_db():
    return firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)


def cmd_list(args):
    db = get_db()
    docs = list(db.collection("bots").stream())
    print(f"Available bots ({len(docs)}):")
    for doc in sorted(docs, key=lambda d: d.id):
        data = doc.to_dict()
        active = data.get("active_channel", "?")
        model = data.get("model", "?")
        channels = list(data.get("channels", {}).keys())
        worker = data.get("worker_type", "claude")
        desc = data.get("description", "")
        worker_tag = f"  worker={worker}" if worker != "claude" else ""
        print(f"  {doc.id:20s}  active={active:8s}  channels={channels}  model={model[:30]}{worker_tag}  {desc}")


def cmd_show(args):
    db = get_db()
    doc = db.collection("bots").document(args.bot_name).get()
    if not doc.exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)
    data = doc.to_dict()
    # Mask secrets for display
    masked = _mask_secrets(data)
    print(json.dumps(masked, indent=2, ensure_ascii=False, default=str))


def _mask_secrets(data: dict) -> dict:
    """Mask sensitive fields for display."""
    import copy
    d = copy.deepcopy(data)
    for ch_name, ch_cfg in d.get("channels", {}).items():
        for key in ("token", "app_secret", "client_secret"):
            if ch_cfg.get(key):
                val = ch_cfg[key]
                ch_cfg[key] = val[:8] + "..." + val[-4:] if len(val) > 16 else "***"
    email = d.get("email", {})
    if email.get("pass"):
        email["pass"] = "***"
    return d


def _parse_channel_args(channel_type: str, args) -> dict:
    """Build channel config dict from CLI args."""
    if channel_type == "discord":
        if not args.token:
            print("Error: --token is required for Discord channel")
            sys.exit(1)
        cfg = {"token": args.token}
        if args.log_channel_id:
            cfg["log_channel_id"] = args.log_channel_id
        if args.auto_respond_channels:
            cfg["auto_respond_channels"] = [s.strip() for s in args.auto_respond_channels.split(",")]
        return cfg
    elif is_host_channel(channel_type) or channel_type == "lark":
        if not args.app_id or not args.app_secret:
            print(f"Error: --app-id and --app-secret are required for {channel_type} channel")
            sys.exit(1)
        cfg = {"app_id": args.app_id, "app_secret": args.app_secret}
        if args.log_chat_id:
            cfg["log_chat_id"] = args.log_chat_id
        if args.allowed_open_ids:
            cfg["allowed_open_ids"] = [s.strip() for s in args.allowed_open_ids.split(",")]
        if args.auto_respond_chats:
            cfg["auto_respond_chats"] = [s.strip() for s in args.auto_respond_chats.split(",")]
        return cfg
    elif channel_type == "dingtalk":
        if not args.client_id or not args.client_secret:
            print("Error: --client-id and --client-secret are required for DingTalk channel")
            sys.exit(1)
        return {"client_id": args.client_id, "client_secret": args.client_secret}
    elif channel_type == "web":
        # web channel 自建 HTTP server，无平台凭据
        return {"host": args.web_host or "127.0.0.1", "port": int(args.web_port or 8800)}
    else:
        print(f"Error: unknown channel type '{channel_type}'")
        sys.exit(1)


def cmd_create(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    if doc_ref.get().exists:
        print(f"Bot '{args.bot_name}' already exists. Use 'add-channel' or 'set' to modify.")
        sys.exit(1)

    channel_cfg = _parse_channel_args(args.channel, args)

    worker_type = getattr(args, "worker_type", None) or "claude"
    if worker_type not in VALID_WORKER_TYPES:
        print(f"Error: --worker-type must be one of {VALID_WORKER_TYPES}, got '{worker_type}'")
        sys.exit(1)

    doc = {
        **DEFAULT_CONFIG,
        "active_channel": args.channel,
        "description": args.description or "",
        "guild_id": args.guild_id or "",
        "worker_type": worker_type,
        "channels": {args.channel: channel_cfg},
    }

    doc_ref.set(doc)
    print(f"Created bot '{args.bot_name}' with {args.channel} channel")
    print(json.dumps(_mask_secrets(doc), indent=2, ensure_ascii=False, default=str))


def cmd_add_channel(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    doc = doc_ref.get()
    if not doc.exists:
        print(f"Bot '{args.bot_name}' not found. Use 'create' first.")
        sys.exit(1)

    channel_cfg = _parse_channel_args(args.channel_type, args)

    section = args.channel_type
    if is_host_channel(section):
        # 主通道：写进实际会被读的那一段 —— 明确要 host，或已经有 channels.host，就写 host；
        # 否则（老 bot 只有 feishu 段、又写的 feishu）照旧写 feishu。避免写了一段、读的是另一段。
        existing = (doc.to_dict() or {}).get("channels") or {}
        section = "host" if section == "host" else host_config_section(existing)
    doc_ref.update({f"channels.{section}": channel_cfg})
    print(f"Added {args.channel_type} channel to '{args.bot_name}' (channels.{section})")


def cmd_set_channel(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    doc = doc_ref.get()
    if not doc.exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)

    data = doc.to_dict()
    configured = data.get("channels", {})
    # host / feishu 是同一个主通道，哪一段有配置都算配过
    has_cfg = (any(n in configured for n in HOST_CHANNEL_NAMES) if is_host_channel(args.channel_type)
               else args.channel_type in configured)
    if not has_cfg:
        available = list(data.get("channels", {}).keys())
        print(f"Error: channel '{args.channel_type}' not configured. Available: {available}")
        sys.exit(1)

    doc_ref.update({"active_channel": args.channel_type})
    print(f"Switched '{args.bot_name}' to {args.channel_type}")


def cmd_set(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    if not doc_ref.get().exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)

    # 防呆: 直接 set 整个 livekit 字段会抹掉 bot 启动时回写的 hmac_secret,
    # 导致 frontend 验签失败. 强制走 set-livekit 子命令.
    if args.field == "livekit":
        print("ERROR: 不要用 'set livekit' 整体覆盖 livekit 字段 (会抹掉 bot 回写的 hmac_secret).")
        print("       改用 'set-livekit' 子命令, 它会保留 hmac_secret. 例:")
        print("       python3 scripts/config-manage.py set-livekit", args.bot_name,
              "--auto-detect --frontend-url https://... --vertex-project ... --enable")
        sys.exit(1)

    # Try to parse as JSON for complex values, otherwise use as string
    try:
        value = json.loads(args.value)
    except (json.JSONDecodeError, TypeError):
        value = args.value

    # 主通道配置段整段选一处（channels.host 非空就用它，否则 channels.feishu）。
    if args.field.startswith("channels.feishu.") or args.field.startswith("channels.host."):
        target = args.field.split(".")[1]
        in_use = host_config_section((doc_ref.get().to_dict() or {}).get("channels") or {})
        if target == "host" and in_use == "feishu":
            # 往空的 host 段写一个字段 ＝ host 段变非空、整段切过去，app_id 等全丢，bot 起不来
            print("ERROR: 这个 bot 还没有 channels.host 段（读的是 channels.feishu）。"
                  "单写一个 channels.host.* 字段会让主通道整段改读 host、其余字段全丢。\n"
                  f"       先迁移：python3 scripts/migrate-feishu-to-host.py --bot {args.bot_name} --apply，"
                  f"或改写 channels.feishu.{args.field.split('.', 2)[2]}", file=sys.stderr)
            sys.exit(1)
        if target != in_use:
            print(f"WARNING: 主通道当前读的是 channels.{in_use}，写 channels.{target} 不会生效"
                  f"（旧段只留作回滚）", file=sys.stderr)

    doc_ref.update({args.field: value})
    print(f"Set {args.field}={value} for '{args.bot_name}'")


def cmd_set_livekit(args):
    """Write bots/{bot_name}.livekit field for voice IO.

    **不再往 bot 文档里抄 api_secret**（2026-12-30 起）：它只在 Secret Manager
    （`livekit-api-secret`），bot 启动时由 `closecrab/utils/secrets.py` 现读。
    这里只写 url / api_key / frontend_url 等不敏感项。

    api_key 两种来源:
      1. --auto-detect: read from Firestore `config/livekit`（install-livekit.sh 的 sfu
         组件生成 key 后发布上去，全机器共享的唯一真相）
      2. --api-key: explicit value

    注意 --auto-detect **不读本机文件**。早期版本读 ~/livekit-server/.api_key，
    那是「每台机器各有一份」的旧模型 —— 在不跑 SFU 的机器上那个文件根本不存在，
    而 frontend / agent / bot 恰恰常常不和 SFU 同机。install-livekit.sh 改成
    发布到 Firestore 后就再也不写那两个文件了。

    HMAC secret is NOT set here — bot generates it on first start and writes back to Firestore.
    """
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    if not doc_ref.get().exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)

    shared = db.collection("config").document("livekit").get().to_dict() or {}

    if args.api_secret:
        print("--api-secret 已废弃: api_secret 只放 Secret Manager（livekit-api-secret），"
              "不再写进 bot 文档。换密钥走 install-livekit.sh --rotate-keys。")
        sys.exit(1)

    # 拿 API key（secret 不经过这里）
    if args.auto_detect:
        api_key = (shared.get("api_key") or "").strip()
        if not api_key:
            print("--auto-detect 失败: Firestore config/livekit 里没有 api_key")
            print("先在跑 SFU 的那台机器上执行:")
            print("  ./scripts/install-livekit.sh --component sfu")
            print("（它生成 key 并发布到 config/livekit，之后所有机器共用这一份）")
            sys.exit(1)
        # 不打印 api_key 全文 (会进 shell history / SSH 日志). 显示前 8 字符即可.
        print(f"从 Firestore config/livekit 读到 API key: {api_key[:8]}...")
    else:
        if not args.api_key:
            print("必须指定 --auto-detect 或 --api-key")
            sys.exit(1)
        api_key = args.api_key

    # url (signaling): --url > config/livekit.url > 本机 SFU 默认口
    url = args.url or (shared.get("url") or "").strip() or "ws://127.0.0.1:7880"
    if not args.url and shared.get("url"):
        print(f"signaling url 取自 config/livekit: {url}")

    livekit_cfg = {
        "url": url,
        "api_key": api_key,
        "frontend_url": args.frontend_url,
        "enabled": args.enable,
    }
    if args.vertex_project:
        livekit_cfg["vertex_project"] = args.vertex_project
    if args.vertex_location:
        livekit_cfg["vertex_location"] = args.vertex_location
    if args.stt_provider:
        livekit_cfg["stt_provider"] = args.stt_provider

    # merge — 不覆盖已存在的 hmac_secret (bot 启动时生成的, 不要踩)
    existing = doc_ref.get().to_dict().get("livekit", {}) or {}
    if "hmac_secret" in existing:
        livekit_cfg["hmac_secret"] = existing["hmac_secret"]
        print(f"保留已有 hmac_secret (前 8 字符: {existing['hmac_secret'][:8]}...)")

    # stt_phrase_boost: 三态 (on/off/不传). 不传时保留已有值, 避免 set-livekit 重跑
    # 把用户手动开过的词表 boost 静默关掉。
    if args.stt_phrase_boost == "on":
        livekit_cfg["stt_phrase_boost"] = True
    elif args.stt_phrase_boost == "off":
        livekit_cfg["stt_phrase_boost"] = False
    elif "stt_phrase_boost" in existing:
        livekit_cfg["stt_phrase_boost"] = existing["stt_phrase_boost"]

    doc_ref.update({"livekit": livekit_cfg})

    print(f"\n已写入 bots/{args.bot_name}.livekit:")
    # 显式 mask 敏感字段 (不能用 'in k' 判断: api_key 不含 "secret" 但同样敏感)
    SENSITIVE_FIELDS = {"api_key", "api_secret", "hmac_secret"}
    masked = {k: ("***" if k in SENSITIVE_FIELDS else v) for k, v in livekit_cfg.items()}
    print(json.dumps(masked, indent=2, ensure_ascii=False))
    if args.enable:
        print(f"\nVoice 已启用. 重启 bot 后, 在飞书私聊发 /voice 验证.")
        if "hmac_secret" not in livekit_cfg:
            print(f"(首次启动时 bot 会自动生成 hmac_secret 并回写 Firestore)")


VALID_WORKER_TYPES = ("claude", "gemini", "kilo", "openclaw", "dsh", "jetski", "agy")

# Model presets: friendly name → worker-specific model string
# Each preset maps worker_type to the exact model ID that worker expects.
MODEL_PRESETS = {
    # dsh routes through the LiteLLM gateway declared in its cordis profile, so
    # its ids are plain gateway aliases -- no provider prefix, no @default.
    "claude-opus-5-5": {
        "claude": "claude-opus-5-5@default",
        "kilo":   "google-vertex-anthropic/claude-opus-5-5@default",
        "gemini": None,
        "dsh":    "claude-opus-5-5",
    },
    "claude-opus-5": {
        "claude": "claude-opus-5@default",
        "kilo":   "google-vertex-anthropic/claude-opus-5@default",
        "gemini": None,
        "dsh":    "claude-opus-5",
    },
    "claude-sonnet-5": {
        "claude": "claude-sonnet-5@default",
        "kilo":   "google-vertex-anthropic/claude-sonnet-5@default",
        "gemini": None,
        "dsh":    "claude-sonnet-5",
    },
    "gemini-3.8-flash": {
        "claude": None,
        "kilo":   "google-vertex/gemini-3.8-flash",
        "gemini": "gemini-3.8-flash",
        "dsh":    "gemini-3.8-flash",
    },
    "gemini-3.7-flash": {
        "claude": None,
        "kilo":   "google-vertex/gemini-3.7-flash",
        "gemini": "gemini-3.7-flash",
        "dsh":    "gemini-3.7-flash",
    },
    "claude-opus-4.6": {
        "claude": "claude-opus-4-6@default",
        "kilo":   "google-vertex-anthropic/claude-opus-4-6@default",
        "gemini": None,  # Gemini CLI can't call Claude models
    },
    "claude-opus-4.7": {
        "claude": "claude-opus-4-7@default",
        "kilo":   "google-vertex-anthropic/claude-opus-4-7@default",
        "gemini": None,
    },
    "claude-sonnet-4.6": {
        "claude": "claude-sonnet-4-6@default",
        "kilo":   "google-vertex-anthropic/claude-sonnet-4-6@default",
        "gemini": None,
    },
    "gemini-3-flash": {
        "claude": None,  # Claude Code can't call Gemini models
        "kilo":   "google-vertex/gemini-3-flash-preview",
        "gemini": "gemini-3-flash-preview",
    },
    "gemini-3.1-pro": {
        "claude": None,
        "kilo":   "google-vertex/gemini-3.1-pro-preview",
        "gemini": "gemini-3.1-pro-preview",
    },
    "gemini-3.1-flash-lite": {
        "claude": None,
        "kilo":   "google-vertex/gemini-3.1-flash-lite",
        "gemini": "gemini-3.1-flash-lite",
    },
}


def cmd_set_model(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    doc = doc_ref.get()
    if not doc.exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)

    cfg = doc.to_dict() or {}
    worker_type = cfg.get("worker_type", "claude")
    preset_name = args.model_preset

    if preset_name not in MODEL_PRESETS:
        print(f"Error: unknown model preset '{preset_name}'")
        print(f"Available presets: {', '.join(MODEL_PRESETS.keys())}")
        sys.exit(1)

    preset = MODEL_PRESETS[preset_name]
    model_str = preset.get(worker_type)

    if model_str is None:
        print(f"Error: '{preset_name}' is not compatible with worker_type='{worker_type}'")
        compatible = [wt for wt, v in preset.items() if v is not None]
        print(f"  Compatible workers: {', '.join(compatible)}")
        print(f"  Switch worker first: config-manage.py set-worker-type {args.bot_name} <{'/'.join(compatible)}>")
        sys.exit(1)

    doc_ref.update({"model": model_str})
    print(f"Set model for '{args.bot_name}': {preset_name}")
    print(f"  worker_type: {worker_type}")
    print(f"  model string: {model_str}")
    print(f"  重启 bot 生效: 飞书发 /restart 或 kill run.sh PID")


# OpenClaw uses bare model IDs like "anthropic-vertex/claude-opus-4-7".
# Kilo uses "google-vertex-anthropic/claude-opus-4-7@default".
# Claude Code uses "claude-opus-4-7@default".
# These translate via MODEL_PRESETS, but we also need to map OPENCLAW's bare
# format because it isn't listed in MODEL_PRESETS (it's the gateway default).
_OPENCLAW_TO_PRESET = {
    "anthropic-vertex/claude-opus-4-7": "claude-opus-4.7",
    "anthropic-vertex/claude-opus-4-6": "claude-opus-4.6",
    "anthropic-vertex/claude-sonnet-4-6": "claude-sonnet-4.6",
}


# Substring fingerprints used as a fallback when exact match fails.
# Catches misconfigured bots that have an OpenClaw-style model string saved
# even though their worker is claude/kilo.
_PRESET_FINGERPRINTS = [
    ("claude-opus-4-7", "claude-opus-4.7"),
    ("claude-opus-4-6", "claude-opus-4.6"),
    ("claude-sonnet-4-6", "claude-sonnet-4.6"),
    ("gemini-3.1-pro", "gemini-3.1-pro"),
    ("gemini-3.1-flash-lite", "gemini-3.1-flash-lite"),
    ("gemini-3-flash", "gemini-3-flash"),
]


def _detect_preset(current_model: str, current_worker: str) -> Optional[str]:
    """Return the MODEL_PRESETS key matching the given model+worker.

    Tries exact match first (worker-specific), then OpenClaw bare format,
    then a substring fingerprint match as a fallback for misconfigured bots.
    """
    if not current_model:
        return None
    if current_worker == "openclaw":
        hit = _OPENCLAW_TO_PRESET.get(current_model)
        if hit:
            return hit
    for preset_name, mapping in MODEL_PRESETS.items():
        if mapping.get(current_worker) == current_model:
            return preset_name
    # Fallback: substring fingerprint (handles cross-worker misconfigurations).
    for needle, preset_name in _PRESET_FINGERPRINTS:
        if needle in current_model:
            return preset_name
    return None


def _model_for_worker(preset_name: str, target_worker: str) -> Optional[str]:
    """Return the model string to use for target_worker given a preset name."""
    if target_worker == "openclaw":
        # OpenClaw goes via Gateway agents.list which uses bare IDs.
        # Reverse the _OPENCLAW_TO_PRESET map.
        for bare, preset in _OPENCLAW_TO_PRESET.items():
            if preset == preset_name:
                return bare
        return None
    return MODEL_PRESETS.get(preset_name, {}).get(target_worker)


def cmd_set_feishu_link(args):
    """bots/{name}.feishu_link = "on" | "off"。off：不连飞书 WebSocket、飞书出站全部跳过，其余照常。
    缺省（没有这个字段）＝ on。凭证不动。重启 bot 生效。"""
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    snap = doc_ref.get()
    if not snap.exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)
    old = (snap.to_dict() or {}).get("feishu_link")
    doc_ref.update({"feishu_link": args.state})
    print(f"Set feishu_link={args.state} for '{args.bot_name}' (was: {old if old is not None else 'unset = on'})")
    print("  Restart bot to take effect.")


def cmd_set_worker_type(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    if not doc_ref.get().exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)

    wt = args.worker_type
    if wt not in VALID_WORKER_TYPES:
        print(f"Error: worker_type must be one of {VALID_WORKER_TYPES}, got '{wt}'")
        sys.exit(1)

    doc = doc_ref.get().to_dict() or {}
    old_wt = doc.get("worker_type", "claude")
    old_model = doc.get("model")

    updates = {"worker_type": wt}
    notes = []

    if wt == "gemini":
        # Gemini path: drop Claude-specific fields, no model carry-over.
        if "claude_proxy_url" in doc:
            updates["claude_proxy_url"] = firestore.DELETE_FIELD
            notes.append("cleaned claude_proxy_url")
        if "model" in doc:
            updates["model"] = firestore.DELETE_FIELD
            notes.append("cleaned model (Gemini CLI auto-picks)")
        doc_ref.update(updates)
        print(f"Set worker_type={wt} for '{args.bot_name}'")
        for n in notes:
            print(f"  {n}")
        print("  Install Gemini CLI: npm i -g @anthropic-ai/gemini-cli")
        print("  Restart bot to take effect.")
        return

    # claude / kilo / openclaw: translate model format if possible.
    if old_model and old_wt != wt:
        preset = _detect_preset(old_model, old_wt)
        if preset:
            new_model = _model_for_worker(preset, wt)
            if new_model and new_model != old_model:
                updates["model"] = new_model
                notes.append(
                    f"translated model: {old_model} -> {new_model} (preset={preset})"
                )
            elif new_model is None:
                notes.append(
                    f"WARN: preset '{preset}' has no {wt}-compatible model; "
                    f"bot will fail to start until you run set-model"
                )
        else:
            notes.append(
                f"WARN: could not identify preset for model='{old_model}' "
                f"under worker={old_wt}; consider running set-model after switch"
            )

    doc_ref.update(updates)
    print(f"Set worker_type={wt} for '{args.bot_name}'")
    for n in notes:
        print(f"  {n}")
    print("  Restart bot to take effect (launcher.sh restart <bot> or feishu /restart).")


def cmd_delete(args):
    db = get_db()
    doc_ref = db.collection("bots").document(args.bot_name)
    if not doc_ref.get().exists:
        print(f"Bot '{args.bot_name}' not found")
        sys.exit(1)

    if not args.yes:
        confirm = input(f"Delete bot '{args.bot_name}'? (yes/no): ")
        if confirm.lower() != "yes":
            print("Cancelled")
            return

    doc_ref.delete()
    print(f"Deleted bot '{args.bot_name}'")


def main():
    parser = argparse.ArgumentParser(description="Manage bot configs in Firestore")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # list
    subparsers.add_parser("list", help="List all bots")

    # show
    p_show = subparsers.add_parser("show", help="Show bot config")
    p_show.add_argument("bot_name")

    # create
    p_create = subparsers.add_parser("create", help="Create a new bot")
    p_create.add_argument("bot_name")
    p_create.add_argument("--channel", required=True, choices=["discord", "host", "feishu", "lark", "dingtalk", "web"])
    p_create.add_argument("--description", default="")
    p_create.add_argument("--guild-id", default="")
    p_create.add_argument("--worker-type", default="claude", choices=list(VALID_WORKER_TYPES),
                          help="Worker backend: claude (Claude Code CLI), gemini (Gemini CLI ACP), or kilo (Kilo Code CLI)")
    # Channel-specific args (shared across create/add-channel)
    for p in [p_create]:
        _add_channel_args(p)

    # add-channel
    p_add = subparsers.add_parser("add-channel", help="Add a channel to existing bot")
    p_add.add_argument("bot_name")
    p_add.add_argument("channel_type", choices=["discord", "host", "feishu", "lark", "dingtalk", "web"])
    _add_channel_args(p_add)

    # set-channel
    p_switch = subparsers.add_parser("set-channel", help="Switch active channel")
    p_switch.add_argument("bot_name")
    p_switch.add_argument("channel_type")

    # set-model
    p_model = subparsers.add_parser("set-model", help="Set model from predefined presets (auto-formats for worker type)")
    p_model.add_argument("bot_name")
    p_model.add_argument("model_preset", choices=list(MODEL_PRESETS.keys()),
                         help="Model preset name")

    # set-worker-type
    p_wt = subparsers.add_parser("set-worker-type", help="Switch worker backend (claude or gemini)")
    p_wt.add_argument("bot_name")
    p_wt.add_argument("worker_type", choices=list(VALID_WORKER_TYPES))

    # set-feishu-link
    p_fl = subparsers.add_parser(
        "set-feishu-link",
        help="Feishu link on/off — off: no Feishu WebSocket, Feishu outbound skipped (rest unchanged)")
    p_fl.add_argument("bot_name")
    p_fl.add_argument("state", choices=["on", "off"])

    # set
    p_set = subparsers.add_parser("set", help="Set a config field")
    p_set.add_argument("bot_name")
    p_set.add_argument("field")
    p_set.add_argument("value")

    # set-livekit (voice IO 配置)
    p_lk = subparsers.add_parser(
        "set-livekit",
        help="Configure voice IO (LiveKit) for a bot — writes bots/{name}.livekit"
    )
    p_lk.add_argument("bot_name")
    p_lk.add_argument("--frontend-url", required=True,
                      help="Frontend URL, e.g. https://live.example.com (用户飞书 /voice 命令拿到的链接 host)")
    p_lk.add_argument("--auto-detect", action="store_true",
                      help="从 Firestore config/livekit 读凭据 (推荐; install-livekit.sh 的 "
                           "sfu 组件发布到那里, 全机器共享)")
    p_lk.add_argument("--api-key", help="LiveKit API key (--auto-detect 时不用)")
    p_lk.add_argument("--api-secret", help="已废弃: api_secret 只放 Secret Manager, 传了直接报错")
    p_lk.add_argument("--url", default="",
                      help="Server signaling URL; 不传则用 config/livekit.url, "
                           "再没有才退 ws://127.0.0.1:7880 (bot 与 SFU 同机时够用)")
    p_lk.add_argument("--vertex-project", default="",
                      help="GCP Vertex AI project (Gemini STT/TTS 用), 默认从 GOOGLE_CLOUD_PROJECT 推")
    p_lk.add_argument("--vertex-location", default="",
                      help="Vertex region, 默认 global")
    p_lk.add_argument("--stt-provider", choices=["gemini", "chirp3", "chirp3_stream"], default="",
                      help="STT 模型: gemini (默认, Gemini 3 Flash 多模态) / transcribe1 (Gemini Transcribe 1 + 热词, Chirp 3 兜底) / chirp3 "
                           "(Cloud Speech v2 Chirp 3 batch) / chirp3_stream "
                           "(官方 livekit-plugins-google 真流式 + server endpointing)")
    p_lk.add_argument("--stt-phrase-boost", choices=["on", "off"], default="",
                      help="仅 chirp3 生效: on=开内置词表 (Gemini/Claude/Higcp/粤海街道 等) "
                           "降低专有名词识别错误率, off=关. 不传则保留 Firestore 现有值")
    p_lk.add_argument("--enable", action="store_true",
                      help="启用 voice IO (bot 启动时会拉起 LiveKit worker)")

    # delete
    p_del = subparsers.add_parser("delete", help="Delete a bot")
    p_del.add_argument("bot_name")
    p_del.add_argument("--yes", action="store_true", help="Skip confirmation")

    args = parser.parse_args()

    commands = {
        "list": cmd_list,
        "show": cmd_show,
        "create": cmd_create,
        "add-channel": cmd_add_channel,
        "set-channel": cmd_set_channel,
        "set": cmd_set,
        "set-model": cmd_set_model,
        "set-worker-type": cmd_set_worker_type,
        "set-feishu-link": cmd_set_feishu_link,
        "set-livekit": cmd_set_livekit,
        "delete": cmd_delete,
    }
    commands[args.command](args)


def _add_channel_args(parser):
    """Add channel-specific arguments to a parser."""
    parser.add_argument("--token", help="Discord bot token")
    parser.add_argument("--app-id", help="Feishu/Lark App ID")
    parser.add_argument("--app-secret", help="Feishu/Lark App Secret")
    parser.add_argument("--client-id", help="DingTalk Client ID")
    parser.add_argument("--client-secret", help="DingTalk Client Secret")
    parser.add_argument("--log-channel-id", help="Discord log channel ID")
    parser.add_argument("--log-chat-id", help="Feishu/Lark log chat ID")
    parser.add_argument("--auto-respond-channels", help="Discord auto-respond channel IDs (comma-separated)")
    parser.add_argument("--auto-respond-chats", help="Feishu auto-respond chat IDs (comma-separated)")
    parser.add_argument("--allowed-open-ids", help="Feishu/Lark allowed open IDs (comma-separated)")
    parser.add_argument("--web-host", help="Web channel listen host (default 127.0.0.1)")
    parser.add_argument("--web-port", help="Web channel listen port (default 8800)")


if __name__ == "__main__":
    main()
