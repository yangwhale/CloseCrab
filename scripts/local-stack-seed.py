#!/usr/bin/env python3
"""本地一键版的种子数据：往 Firestore **模拟器**里写一个 bot 跑起来所需的最少文档。幂等。

由 `scripts/local-stack.sh up` 调用，也可以手动跑：

    FIRESTORE_EMULATOR_HOST=127.0.0.1:8080 FIRESTORE_PROJECT=demo-closecrab-local \\
        python3 scripts/local-stack-seed.py --name 小助 --livekit-url ws://127.0.0.1:7880 --api-key <key>

写四份（全在 `(default)` 库）：

- `bots/<名字>`：worker_type=agy、`active_channel: host`＋`channels.host`（主通道，跟其他 bot 同一套共用流程，
  `feishu_link: off` 不连飞书；飞书凭据只是占位）、`channels.livekit.enabled=true`、TTS 音色、听写引擎。
  **不拷任何凭据**，也没有 discord 段；`feishu_link: off` 兜底。
  主通道原名 feishu（2027-01-01 改名）：按旧名种过的本地 bot（`active_channel: feishu`＋`channels.feishu`）
  会被改成 host，`channels.feishu` 整段复制到 `channels.host`（旧段不删，运行中改过的语音模式名单等原样带过去）。
- `config/livekit`：url / api_key / allowed_rooms（api_secret 不在这里，走环境变量）。
- `config/global`：bot 真会读的几项（TTS 默认音色、Vertex 项目）。
- `rooms/<名字>`：房间名单（线上在独立库 `livekit`，本地放进 `(default)`，集合名不冲突）。
  先登记成 enabled，签票服务和 App 在 bot 起来之前就能看到它；bot 起来后自己会覆盖 connected / 心跳。

幂等的意思：**已有的字段不改**（用户在 App 里改过的名字、头像、音色都保留），
只补缺的；`config/livekit` 的 url / api_key 每次按参数覆盖（端口或密钥换了要跟上）。

安全：没设 `FIRESTORE_EMULATOR_HOST`、或 project 不是 `demo-` 前缀，直接退出 —— 这个脚本绝不写线上。
"""

from __future__ import annotations
from pathlib import Path

import argparse
import logging
import os
import sys

log = logging.getLogger("closecrab.local_stack_seed")

ROOMS_COLLECTION = "rooms"


def _guard() -> tuple[str, str]:
    host = os.environ.get("FIRESTORE_EMULATOR_HOST", "").strip()
    project = os.environ.get("FIRESTORE_PROJECT", "").strip()
    if not host:
        sys.exit("FIRESTORE_EMULATOR_HOST 没设：本脚本只写模拟器，拒绝执行")
    if not project.startswith("demo-"):
        sys.exit(f"FIRESTORE_PROJECT={project!r} 不是 demo- 前缀：拒绝执行")
    return host, project


def _fill_missing(current: dict, defaults: dict) -> dict:
    """返回 defaults 里 current 没有的部分（递归到 dict）。"""
    out = {}
    for k, v in defaults.items():
        if k not in current:
            out[k] = v
        elif isinstance(v, dict) and isinstance(current.get(k), dict):
            sub = _fill_missing(current[k], v)
            if sub:
                out[k] = sub
    return out


LOCAL_OWNER = "ou_local_owner"      # 本地主人的占位身份（飞书白名单、语音模式名单、user_chats 都用它）
LOCAL_OWNER_CHAT = "oc_local_owner"  # 占位私聊 chat_id：host_turn 找得到主人会话才接 App 的消息


def bot_doc(name: str, *, display_name: str, model: str, voice: str) -> dict:
    return {
        "description": f"{name} - 本地一键版（local-stack.sh），只开 LiveKit",
        "display_name": display_name,
        "avatar": "🦀",
        "local": True,
        "worker_type": "agy",
        "model": model,
        # 跟其他 bot 一样走主通道（host，原名 feishu）那套共用处理流程（Chris 2027-01-01 17:50：别人啥样它就啥样）。
        # feishu_link=off ⇒ 不连飞书、飞书出站全跳过；App 进来的消息经 host_turn 走同一条处理路径，
        # 打字也按 voice_mode_users 回语音。app_id / app_secret 只是占位，本地从不调飞书。
        "active_channel": "host",
        "channels": {
            "livekit": {"enabled": True},
            "host": {
                "app_id": "cli_local_placeholder",
                "app_secret": "local-placeholder",
                "allowed_open_ids": [LOCAL_OWNER],
                "voice_mode_users": [LOCAL_OWNER],
                "log_chat_id": "",
                "auto_respond_chats": [],
            },
        },
        # Discord 白名单；本地 bot 没有 Discord，空 ＝ 拒绝一切（App 那一路不看它）
        "allowed_user_ids": [],
        "work_dir": "~/",
        "timeout": 1800,
        "stt_engine": "chirp3",
        "livekit": {"stt_provider": "chirp3_stream"},
        "tts": {"voice": voice},
        "feishu_link": "off",
        "gbrain_index": {"enabled": False},
    }


def seed(db, *, name: str, room: str, display_name: str, model: str, voice: str,
         livekit_url: str, api_key: str, vertex_project: str) -> list[str]:
    from google.cloud import firestore
    done = []

    ref = db.collection("bots").document(name)
    snap = ref.get()
    want = bot_doc(name, display_name=display_name, model=model, voice=voice)
    if snap.exists:
        # 按旧名种过的本地 bot：先把 channels.feishu 整段复制到 channels.host（旧段不删），
        # 再补缺 —— 否则 _fill_missing 会塞一段占位的 host，把运行中改过的语音模式名单等盖掉
        cur = snap.to_dict() or {}
        chs = cur.get("channels") or {}
        if cur.get("local") and isinstance(chs.get("feishu"), dict) and chs["feishu"] and not chs.get("host"):
            ref.update({"channels.host": chs["feishu"]})
            done.append(f"bots/{name}: channels.feishu → channels.host（复制，旧段保留）")
            snap = ref.get()
    if not snap.exists:
        ref.set(want)
        done.append(f"bots/{name}: 新建")
    else:
        missing = _fill_missing(snap.to_dict() or {}, want)
        if missing:
            ref.set(missing, merge=True)
            done.append(f"bots/{name}: 补字段 {sorted(missing)}")
        else:
            done.append(f"bots/{name}: 已齐")
    # 老的本地 bot 迁到主通道：主通道曾是 headless livekit，或按旧名写的 feishu。
    # _fill_missing 不改已有字段，这里显式改一次
    cur = (ref.get().to_dict() or {})
    if cur.get("local") and cur.get("active_channel") in ("livekit", "feishu"):
        ref.update({"active_channel": "host"})
        done.append(f"bots/{name}: active_channel {cur.get('active_channel')} → host")
    # 主人会话（主通道从 bot 状态目录读 user_chats.json）
    import json, os
    state = Path(os.path.expanduser(f"~/.claude/closecrab/{name}"))
    state.mkdir(parents=True, exist_ok=True)
    uc = state / "user_chats.json"
    chats = {}
    if uc.exists():
        try:
            chats = json.loads(uc.read_text()) or {}
        except Exception:
            chats = {}
    if chats.get(LOCAL_OWNER) != LOCAL_OWNER_CHAT:
        chats[LOCAL_OWNER] = LOCAL_OWNER_CHAT
        uc.write_text(json.dumps(chats))
        done.append(f"{uc}: 写主人会话")

    db.collection("config").document("livekit").set({
        "url": livekit_url, "api_key": api_key, "allowed_rooms": room,
    }, merge=True)
    done.append("config/livekit: 已写 url / api_key / allowed_rooms")

    gref = db.collection("config").document("global")
    gsnap = gref.get()
    gwant = {"tts": {"voice": voice}, "local": True}
    if vertex_project:
        gwant["gcp_project"] = vertex_project
    missing = _fill_missing(gsnap.to_dict() or {} if gsnap.exists else {}, gwant)
    if missing:
        gref.set(missing, merge=True)
        done.append(f"config/global: 补字段 {sorted(missing)}")
    else:
        done.append("config/global: 已齐")

    rref = db.collection(ROOMS_COLLECTION).document(room)
    rsnap = rref.get()
    if not rsnap.exists:
        rref.set({"bot": name, "room": room, "enabled": True, "connected": False,
                  "host": "local", "display_name": display_name, "avatar": "🦀",
                  "voice": voice, "last_seen": firestore.SERVER_TIMESTAMP})
        done.append(f"{ROOMS_COLLECTION}/{room}: 新建（enabled）")
    elif not (rsnap.to_dict() or {}).get("enabled"):
        rref.set({"enabled": True}, merge=True)
        done.append(f"{ROOMS_COLLECTION}/{room}: 重新打开 enabled")
    else:
        done.append(f"{ROOMS_COLLECTION}/{room}: 已在")
    return done


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--name", required=True)
    ap.add_argument("--room", default="", help="房间名，默认等于 --name")
    ap.add_argument("--display-name", default="")
    ap.add_argument("--model", default=os.environ.get("LOCAL_STACK_MODEL", "auto"),
                    help="agy 模型 id（`agy models` 列出的），默认 auto")
    ap.add_argument("--voice", default=os.environ.get("LOCAL_STACK_VOICE", "Orus"))
    ap.add_argument("--livekit-url", required=True)
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--vertex-project", default=os.environ.get("GOOGLE_CLOUD_PROJECT", ""))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    _, project = _guard()
    from google.cloud import firestore
    db = firestore.Client(project=project, database="(default)")
    for line in seed(db, name=args.name, room=args.room or args.name,
                     display_name=args.display_name or args.name, model=args.model,
                     voice=args.voice, livekit_url=args.livekit_url, api_key=args.api_key,
                     vertex_project=args.vertex_project):
        log.info("  %s", line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
