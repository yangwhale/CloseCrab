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

"""Load bot configuration from Firestore.

Firestore database: configured via FIRESTORE_PROJECT / FIRESTORE_DATABASE
Collection: bots/{bot_name}

Document structure:
    active_channel: str         # "discord" | "host" | "feishu"（host 旧名）| "lark" | "dingtalk" | "web"
    model: str
    claude_bin: str
    work_dir: str
    timeout: int
    stt_engine: str
    guild_id: str
    allowed_user_ids: list[int]
    channels:
        discord:
            token: str
            auto_respond_channels: list[str]
            log_channel_id: str
        host:                   # 主通道（原名 feishu，2027-01-01 改名）
            app_id: str
            app_secret: str
            allowed_open_ids, voice_mode_users, auto_respond_chats, log_chat_id ...
        feishu:                 # 旧名。没有 channels.host 时读这一段（见 infra/host_config.py）
            app_id: str
            app_secret: str
        lark:
            app_id: str
            app_secret: str
        dingtalk:
            client_id: str
            client_secret: str
    email:
        smtp_host, smtp_port, imap_host, imap_port, user, pass
    team:
        role, team_channel_id, teammates / leader_bot_id / other_bot_ids
    inbox:
        project, database
"""

import logging
import os
import shutil

from google.cloud import firestore

from ..constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
from .host_config import HOST_CHANNEL_TYPE, host_config_section, is_host_channel

log = logging.getLogger("closecrab.utils.config_store")  # logger 名沿用搬家前的，见 docs/architecture.md 2.3

def _resolve_claude_bin(configured: str) -> str:
    """Resolve Claude CLI path: verify configured path exists, fallback to shutil.which."""
    if configured:
        expanded = os.path.expanduser(configured)
        if os.path.isfile(expanded):
            return configured
    return shutil.which("claude") or "~/.local/bin/claude"


def load_bot_config_from_firestore(bot_name: str) -> dict | None:
    """Load bot config from Firestore, return None if not found.

    Raises if Firestore itself can't be read (credentials, network, IAM) —
    that is not the same as "no such bot" and must not be reported as one.

    Returns a dict compatible with the format expected by _resolve_config():
    - active_channel is mapped to "channel"
    - channel-specific fields are flattened to top level
    - token/secret values are actual values (not env var names)
    """
    try:
        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        doc = db.collection("bots").document(bot_name).get()
    except Exception:
        log.error(f"Firestore config read failed for '{bot_name}'", exc_info=True)
        raise

    if not doc.exists:
        log.info(f"Bot '{bot_name}' not found in Firestore")
        return None

    data = doc.to_dict() or {}
    active_channel = data.get("active_channel", "discord")
    channels = data.get("channels", {})
    # 主通道：active_channel 认 "host" 和旧名 "feishu"，走同一条路；配置段 channels.host 优先、
    # 没有再读 channels.feishu（整段选一处，回写也写这一段）。内部 channel 标记仍是 "feishu"，
    # 见 utils/host_config.HOST_CHANNEL_TYPE。
    host_section = None
    channel = active_channel
    if is_host_channel(active_channel):
        host_section = host_config_section(channels)
        channel = HOST_CHANNEL_TYPE
        channel_cfg = channels.get(host_section, {})
    else:
        channel_cfg = channels.get(active_channel, {})

    # Build config dict compatible with existing _resolve_config
    cfg = {
        "name": bot_name,
        "display_name": str(data.get("display_name") or "").strip(),
        "description": data.get("description", ""),
        "channel": channel,
        # 原样的 active_channel（"host" / "feishu" / …），只给日志和排障看
        "active_channel": active_channel,
        # 主通道配置读自哪一段："host" / "feishu"；非主通道为 None。HostChannel 回写用它
        "host_section": host_section,
        "model": data.get("model", "claude-opus-4-7@default"),
        "claude_bin": _resolve_claude_bin(data.get("claude_bin", "")),
        "work_dir": data.get("work_dir", "~/"),
        "timeout": data.get("timeout", 600),
        "stt_engine": data.get("stt_engine", "gemini"),
        "guild_id": data.get("guild_id", ""),
        "allowed_user_ids": data.get("allowed_user_ids", []),
        "team": data.get("team"),
        "inbox": data.get("inbox"),
        "email": data.get("email"),
        "accelerator_override": data.get("accelerator_override", ""),
        "worker_type": data.get("worker_type", "claude"),
        # 覆盖 _MODEL_DEFAULT_EFFORT 里那个按模型定的档（low/medium/high/xhigh）。
        # 留空＝跟模型默认走，这是绝大多数 bot 该有的状态。
        "effort_level": data.get("effort_level", ""),
        "claude_proxy_url": data.get("claude_proxy_url"),
        # LiveKit voice IO 配置 (顶层, 跟 channel 解耦):
        # {url, api_key, frontend_url, enabled}；api_secret 在 Secret Manager（infra/secrets.py）
        "livekit": data.get("livekit") or {},
        # GBrain index injection 配置: {list_limit, salience_days, base_url, creds_path, timeout, enabled}
        "gbrain_index": data.get("gbrain_index") or {},
        # 飞书收发开关 "on" / "off"（缺省 on ＝ 老行为）。off 只切飞书 WebSocket 和飞书出站，
        # 其余照常。原值透传，解析在 channels/feishu_link.parse。
        "feishu_link": data.get("feishu_link"),
        # 白名单为空一律拒绝；要对所有人开放必须显式写 allow_all: true
        # （bot 顶层或 channels.<active>.allow_all 任一处，只认布尔 true）。
        "allow_all": data.get("allow_all") is True or channel_cfg.get("allow_all") is True,
    }

    # Flatten channel-specific config to top level
    if active_channel == "discord":
        cfg["token"] = channel_cfg.get("token", "")
        cfg["auto_respond_channels"] = channel_cfg.get("auto_respond_channels", [])
        cfg["log_channel_id"] = channel_cfg.get("log_channel_id", "")
    elif is_host_channel(active_channel):
        cfg["app_id"] = channel_cfg.get("app_id", "")
        cfg["app_secret"] = channel_cfg.get("app_secret", "")
        cfg["allowed_open_ids"] = channel_cfg.get("allowed_open_ids", [])
        cfg["auto_respond_chats"] = channel_cfg.get("auto_respond_chats", [])
        cfg["log_chat_id"] = channel_cfg.get("log_chat_id", "")
    elif active_channel == "lark":
        cfg["_lark_app_id"] = channel_cfg.get("app_id", "")
        cfg["_lark_app_secret"] = channel_cfg.get("app_secret", "")
        cfg["allowed_open_ids"] = channel_cfg.get("allowed_open_ids", [])
        cfg["auto_respond_chats"] = channel_cfg.get("auto_respond_chats", [])
        cfg["log_chat_id"] = channel_cfg.get("log_chat_id", "")
    elif active_channel == "dingtalk":
        cfg["app_id"] = channel_cfg.get("client_id", "")
        cfg["app_secret"] = channel_cfg.get("client_secret", "")
        # 钉钉白名单（staff id）。字段名优先 allowed_staff_ids，兼容 allowed_open_ids；
        # main.py 统一以 allowed_open_ids 传给 DingTalkChannel。
        cfg["allowed_open_ids"] = (channel_cfg.get("allowed_staff_ids")
                                   or channel_cfg.get("allowed_open_ids") or [])
    elif active_channel == "web":
        # web channel 自己起 HTTP server，没有平台凭据，只有监听地址
        cfg["web_host"] = channel_cfg.get("host", "127.0.0.1")
        cfg["web_port"] = channel_cfg.get("port", 8800)
        # 鉴权令牌所在的**环境变量名**（不存令牌本身）；没配就读 CLOSECRAB_WEB_TOKEN。见 channels/web.py
        cfg["web_auth_token_env"] = channel_cfg.get("auth_token_env", "")

    if host_section:
        log.info(f"Loaded config for '{bot_name}' from Firestore "
                 f"(active_channel={active_channel}, host section=channels.{host_section})")
    else:
        log.info(f"Loaded config for '{bot_name}' from Firestore (channel={active_channel})")
    return cfg