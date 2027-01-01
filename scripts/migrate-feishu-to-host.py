#!/usr/bin/env python3
"""把 bot 配置从旧名 feishu 迁到主通道新名 host（2027-01-01）。默认 dry-run。

主通道（`closecrab/channels/host.py`）原名 feishu。新代码两种写法都认（`infra/host_config.py`），
所以迁不迁都能跑；迁完之后配置里的名字跟代码对得上。对每个 `bots/{name}`：

  1. `active_channel: "feishu"` → `"host"`（其他值不动）；
  2. `channels.feishu` 整段**复制**到 `channels.host`。**旧段不删**，留作回滚。
     - `channels.host` 已有且跟旧段一样 → 跳过；
     - `channels.host` 已有但不一样 → **不覆盖**，打印出来让人决定。

两处改动在同一次 `update()` 里写（单文档原子）。只写这两个字段路径，不碰文档其它字段。

写之前把每个要改的 bot 的原文档备份成 JSON（默认 `~/my-private/security/feishu-to-host-<时间>/<bot>.json`）。
**凭据打码后再存**：键名含 secret / token / pass / key / credential / cookie / auth 的值一律换成
`<redacted:长度>`，只留结构和非敏感值 —— 所以这份备份**不能用来还原凭据**；要还原整份文档用
Firestore PITR / 托管备份（见 CLAUDE.md「Firestore 备份」）。旧的 `channels.feishu` 段本身就是回滚用的原件。

上线顺序：先合并新代码并重启所有 bot（新代码读旧段，行为不变），再跑本脚本 --apply，
**紧接着再重启一次**（重启后才改读 channels.host；在那之前运行中的回写仍落在 channels.feishu）。
⚠️ 反过来不行：老代码不认 `active_channel: host`，会落到 Discord 分支起不来。

用法：
  python3 scripts/migrate-feishu-to-host.py                    # dry-run，全部 bot
  python3 scripts/migrate-feishu-to-host.py --bot jarvis       # dry-run，只看一个
  python3 scripts/migrate-feishu-to-host.py --apply            # 真写（先备份）
  python3 scripts/migrate-feishu-to-host.py --apply --bot jarvis
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_BACKUP_ROOT = "~/my-private/security"

#: 键名里含这些片段的值一律打码（大小写不敏感）
SENSITIVE_KEY_PARTS = ("secret", "token", "pass", "key", "credential", "cookie", "auth")


def _is_sensitive(key) -> bool:
    k = str(key).lower()
    return any(p in k for p in SENSITIVE_KEY_PARTS)


def redact(obj):
    """递归打码：敏感键的值换成 `<redacted:长度>`（非字符串写类型名），其余原样。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _is_sensitive(k) and not isinstance(v, dict):
                if v in (None, ""):
                    out[k] = v
                elif isinstance(v, str):
                    out[k] = f"<redacted:{len(v)}>"
                else:
                    out[k] = f"<redacted:{type(v).__name__}>"
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


def plan_bot(data: dict) -> tuple[dict, list[str]]:
    """→ (要写的 update 字段, 说明行)。update 为空＝不用改。纯函数，测试直接调。"""
    updates: dict = {}
    notes: list[str] = []
    active = data.get("active_channel")
    channels = data.get("channels") or {}
    old = channels.get("feishu")
    new = channels.get("host")

    if active == "feishu":
        updates["active_channel"] = "host"
        notes.append("active_channel feishu→host")
    elif active == "host":
        notes.append("active_channel 已是 host")
    else:
        notes.append(f"active_channel={active!r} 不动")

    if isinstance(old, dict) and old:
        if not (isinstance(new, dict) and new):
            updates["channels.host"] = copy.deepcopy(old)
            notes.append(f"复制 channels.feishu→channels.host（{len(old)} 个键，旧段保留）")
        elif new == old:
            notes.append("channels.host 已有且与旧段一致")
        else:
            only_old = sorted(set(old) - set(new))
            only_new = sorted(set(new) - set(old))
            diff = sorted(k for k in set(old) & set(new) if old[k] != new[k])
            notes.append("!! channels.host 已有但与旧段不同，未覆盖"
                         f"（仅旧段有 {only_old}，仅 host 有 {only_new}，值不同 {diff}）")
    elif isinstance(new, dict) and new:
        notes.append("只有 channels.host")
    else:
        notes.append("没有 channels.feishu 段")
    return updates, notes


def main() -> int:
    from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE

    ap = argparse.ArgumentParser(description="bots/*：active_channel feishu→host，channels.feishu 复制到 channels.host")
    ap.add_argument("--project", default=FIRESTORE_PROJECT)
    ap.add_argument("--database", default=FIRESTORE_DATABASE)
    ap.add_argument("--bot", default="", help="只处理这一个 bot")
    ap.add_argument("--apply", action="store_true", help="真写（默认只打印）")
    ap.add_argument("--backup-root", default=DEFAULT_BACKUP_ROOT,
                    help=f"备份根目录（默认 {DEFAULT_BACKUP_ROOT}），每次运行建一个带时间的子目录")
    args = ap.parse_args()

    from google.cloud import firestore
    db = firestore.Client(project=args.project, database=args.database)
    col = db.collection("bots")
    tag = "" if args.apply else "[dry-run] "

    if args.bot:
        snap = col.document(args.bot).get()
        if not snap.exists:
            print(f"bot {args.bot!r} 不存在", file=sys.stderr)
            return 1
        snaps = [snap]
    else:
        snaps = sorted(col.stream(), key=lambda s: s.id)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = Path(os.path.expanduser(args.backup_root)) / f"feishu-to-host-{stamp}"
    print(f"{tag}库 {args.project}/{args.database}，{len(snaps)} 个 bot"
          + (f"，备份到 {backup_dir}" if args.apply else ""))

    todo = 0
    conflicts = 0
    for snap in snaps:
        data = snap.to_dict() or {}
        updates, notes = plan_bot(data)
        mark = "+" if updates else "="
        if any(n.startswith("!!") for n in notes):
            conflicts += 1
            mark = "!" if not updates else mark
        print(f"{tag}{mark} {snap.id:22s} " + "；".join(notes))
        if not updates:
            continue
        todo += 1
        if not args.apply:
            continue
        backup_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(backup_dir, 0o700)
        except OSError:
            pass
        (backup_dir / f"{snap.id}.json").write_text(
            json.dumps({"bot": snap.id, "backed_up_at": stamp, "redacted": True,
                        "doc": redact(data)}, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8")
        col.document(snap.id).update(updates)
        print(f"    已写 {sorted(updates)}")

    verb = "已改" if args.apply else "要改"
    print(f"{tag}{verb} {todo} 个 bot" + (f"；{conflicts} 个有冲突未覆盖（见 ! / !! 行）" if conflicts else ""))
    if not args.apply and todo:
        print("加 --apply 真写。顺序：先合并新代码并重启 → 再 --apply → 紧接着再重启一次。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
