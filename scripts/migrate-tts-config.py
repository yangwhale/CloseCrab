#!/usr/bin/env python3
"""把 TTS 模型 / 音色迁到 Firestore 的 `tts` 字段（幂等，2026-12-31）。

做两件事：
  1. config/global.tts.model ← --model（默认取本机 ~/.closecrab/tts_model 第一行；
     文件不在就必须显式给 --model）。已有值且相同 → 跳过；已有值但不同 → 不覆盖，
     报出来让人决定（加 --force-global 才覆盖）。
  2. 每个有 channels.discord.tts_voice 的 bot：bots/{name}.tts.voice ← 该值。
     旧字段保留不动。bots/{name}.tts.voice 已有值 → 跳过（不管是否相同，按 bot 覆盖优先）。

只用 update() 写点路径字段（tts.model / tts.voice），不碰文档里其它字段。

用法：
  python3 scripts/migrate-tts-config.py --dry-run                         # 主库，只打印
  python3 scripts/migrate-tts-config.py                                   # 主库，真写
  python3 scripts/migrate-tts-config.py --database closecrab-public --dry-run
  python3 scripts/migrate-tts-config.py --model gemini-3.1-flash-tts-preview --dry-run
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def _file_model() -> str:
    try:
        with open(os.path.expanduser("~/.closecrab/tts_model"), encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def main() -> int:
    from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE

    ap = argparse.ArgumentParser(description="迁移 TTS 模型/音色到 Firestore tts 字段")
    ap.add_argument("--project", default=FIRESTORE_PROJECT)
    ap.add_argument("--database", default=FIRESTORE_DATABASE,
                    help=f"默认 {FIRESTORE_DATABASE}；对外库用 closecrab-public")
    ap.add_argument("--model", default="", help="写进 config/global.tts.model；默认取 ~/.closecrab/tts_model")
    ap.add_argument("--force-global", action="store_true",
                    help="config/global.tts.model 已有不同值时也覆盖")
    ap.add_argument("--dry-run", action="store_true", help="只打印改动，不写")
    args = ap.parse_args()

    model = args.model.strip() or _file_model()
    if not model:
        print("❌ 没有 --model，且 ~/.closecrab/tts_model 不存在或为空", file=sys.stderr)
        return 1

    from google.cloud import firestore
    db = firestore.Client(project=args.project, database=args.database)
    tag = "[dry-run] " if args.dry_run else ""
    print(f"{tag}库 {args.project}/{args.database}，目标全局模型 {model}")
    changes = 0

    # 1) config/global.tts.model
    gref = db.collection("config").document("global")
    gsnap = gref.get()
    gdata = (gsnap.to_dict() or {}) if gsnap.exists else {}
    cur = str(((gdata.get("tts") or {}) if isinstance(gdata.get("tts"), dict) else {}).get("model") or "")
    if cur == model:
        print(f"  = config/global.tts.model 已是 {model}，跳过")
    elif cur and not args.force_global:
        print(f"  ! config/global.tts.model 已有不同值 {cur!r}（目标 {model!r}），未覆盖；要覆盖加 --force-global")
    else:
        print(f"  + config/global.tts.model: {cur or '(无)'} → {model}"
              + ("" if gsnap.exists else "（config/global 文档不存在，将创建）"))
        changes += 1
        if not args.dry_run:
            if gsnap.exists:
                gref.update({"tts.model": model})
            else:
                gref.set({"tts": {"model": model}}, merge=True)

    # 2) bots/{name}.tts.voice ← channels.discord.tts_voice
    for snap in db.collection("bots").stream():
        data = snap.to_dict() or {}
        legacy = str((((data.get("channels") or {}).get("discord") or {}).get("tts_voice")) or "").strip()
        tts = data.get("tts") if isinstance(data.get("tts"), dict) else {}
        cur_v = str(tts.get("voice") or "").strip()
        if not legacy:
            print(f"  · bots/{snap.id}: 无 channels.discord.tts_voice"
                  + (f"（tts.voice={cur_v}）" if cur_v else "") + "，跳过")
            continue
        if cur_v == legacy:
            print(f"  = bots/{snap.id}.tts.voice 已是 {legacy}，跳过")
            continue
        if cur_v:
            print(f"  ! bots/{snap.id}.tts.voice={cur_v!r} 与旧字段 {legacy!r} 不同，保留 tts.voice 不动")
            continue
        print(f"  + bots/{snap.id}.tts.voice: (无) → {legacy}（旧字段保留）")
        changes += 1
        if not args.dry_run:
            snap.reference.update({"tts.voice": legacy})

    print(f"{tag}共 {changes} 处改动" + ("（未写入）" if args.dry_run else "（已写入）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
