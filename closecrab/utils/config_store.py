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
    active_channel: str         # "discord" | "feishu" | "lark" | "dingtalk"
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
        feishu:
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

log = logging.getLogger(__name__)

def _resolve_claude_bin(configured: str) -> str:
    """Resolve Claude CLI path: verify configured path exists, fallback to shutil.which."""
    if configured:
        expanded = os.path.expanduser(configured)
        if os.path.isfile(expanded):
            return configured
    return shutil.which("claude") or "~/.local/bin/claude"


def load_bot_config_from_firestore(bot_name: str) -> dict | None:
    """Load bot config from Firestore, return None if not found.

    Returns a dict compatible with the format expected by _resolve_config():
    - active_channel is mapped to "channel"
    - channel-specific fields are flattened to top level
    - token/secret values are actual values (not env var names)
    """
    try:
        db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
        doc = db.collection("bots").document(bot_name).get()
    except Exception as e:
        log.warning(f"Firestore config read failed for '{bot_name}': {e}")
        return None

    if not doc.exists:
        log.info(f"Bot '{bot_name}' not found in Firestore")
        return None

    data = doc.to_dict() or {}
    active_channel = data.get("active_channel", "discord")
    channels = data.get("channels", {})
    channel_cfg = channels.get(active_channel, {})

    # Build config dict compatible with existing _resolve_config
    cfg = {
        "name": bot_name,
        "description": data.get("description", ""),
        "channel": active_channel,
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
        # {url, api_key, frontend_url, enabled}；api_secret 在 Secret Manager（utils/secrets.py）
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
    elif active_channel == "feishu":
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

    log.info(f"Loaded config for '{bot_name}' from Firestore (channel={active_channel})")
    return cfg