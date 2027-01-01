#!/usr/bin/env python3
"""本地一键版的种子数据：往 Firestore **模拟器**里写一个 bot 跑起来所需的最少文档。幂等。

由 `scripts/local-stack.sh up` 调用，也可以手动跑：

    FIRESTORE_EMULATOR_HOST=127.0.0.1:8080 FIRESTORE_PROJECT=demo-closecrab-local \\
        python3 scripts/local-stack-seed.py --name 小助 --livekit-url ws://127.0.0.1:7880 --api-key <key>

写四份（全在 `(default)` 库）：

- `bots/<名字>`：worker_type=agy、`active_channel: livekit`（主通道不监听、不要凭据，
  见 `closecrab/channels/headless.py`）、`channels.livekit.enabled=true`、TTS 音色、听写引擎。
  **不拷任何凭据**，也没有 feishu / discord 段；`feishu_link: off` 兜底。
- `config/livekit`：url / api_key / allowed_rooms（api_secret 不在这里，走环境变量）。
- `config/global`：bot 真会读的几项（TTS 默认音色、Vertex 项目）。
- `rooms/<名字>`：房间名单（线上在独立库 `livekit`，本地放进 `(default)`，集合名不冲突）。
  先登记成 enabled，签票服务和 App 在 bot 起来之前就能看到它；bot 起来后自己会覆盖 connected / 心跳。

幂等的意思：**已有的字段不改**（用户在 App 里改过的名字、头像、音色都保留），
只补缺的；`config/livekit` 的 url / api_key 每次按参数覆盖（端口或密钥换了要跟上）。

安全：没设 `FIRESTORE_EMULATOR_HOST`、或 project 不是 `demo-` 前缀，直接退出 —— 这个脚本绝不写线上。
"""

from __future__ import annotations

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


def bot_doc(name: str, *, display_name: str, model: str, voice: str) -> dict:
    return {
        "description": f"{name} - 本地一键版（local-stack.sh），只开 LiveKit",
        "display_name": display_name,
        "avatar": "🦀",
        "local": True,
        "worker_type": "agy",
        "model": model,
        "active_channel": "livekit",
        "channels": {"livekit": {"enabled": True}},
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
