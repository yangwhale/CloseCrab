#!/usr/bin/env python3
"""一次性清理：App 聊天影子里已经写进去的服务器路径（App 附件第一期，拍板第 10 条：要清）。

12-14 之前，飞书私聊里主人发的图同步进 App 时，`[Attached file: 名 (saved at /tmp/feishu_xxx.jpg)]`
原样进了影子 `bots/{bot}/app_chat/{room}/lines/{id}.text`。现在服务端已经堵上（只写「[图片] 名」＋ atts），
这个脚本把老行里的标记换成同样的写法（`app_files.scrub_markers`，跟线上兜底同一个函数）。

**只改 `text` 一个字段**；默认 dry-run，列出会改哪些文档、改前改后。真改要加 `--apply`。
改动可逆：主库开着 PITR（7 天）。

    python3 scripts/app-chat-scrub-paths.py                 # dry-run，全部 bot
    python3 scripts/app-chat-scrub-paths.py --bot jarvis    # 只看一个 bot
    python3 scripts/app-chat-scrub-paths.py --apply         # 真改（先确认 dry-run 的结果）

另外会列出 `text` 里还出现 `/tmp/` 但**不是附件标记**的行（不改，给人看要不要另处理）。

⚠️ 跑完 `--apply` 后要重启相关 bot：在跑的进程启动时已把最近 2000 行读进内存，
`cc.history` 回的是内存那份，不重启的话老文字还会被补拉出去。
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.voice.app_files import scrub_markers  # noqa: E402


def _db():
    from google.cloud import firestore
    from closecrab.constants import FIRESTORE_PROJECT, FIRESTORE_DATABASE
    return firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)


def scan(db, bots: list[str] | None):
    """逐行扫。yield (doc ref, 原文, 新文, 换了几处)；新文 None ＝ 不改但含 /tmp/ 的。"""
    bot_refs = [db.collection("bots").document(b) for b in bots] if bots else \
        list(db.collection("bots").list_documents())
    for bref in bot_refs:
        for rref in bref.collection("app_chat").list_documents():
            for d in rref.collection("lines").stream():
                text = (d.to_dict() or {}).get("text") or ""
                if not isinstance(text, str):
                    continue
                new, n = scrub_markers(text)
                if n:
                    yield d.reference, text, new, n
                elif "/tmp/" in text:
                    yield d.reference, text, None, 0


def _short(s: str, n: int = 160) -> str:
    s = s.replace("\n", "⏎")
    return s if len(s) <= n else s[:n] + "…"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bot", action="append", help="只扫这个 bot（可重复）；缺省全部")
    ap.add_argument("--apply", action="store_true", help="真改（默认只列出来）")
    args = ap.parse_args()

    db = _db()
    change, other = [], []
    for ref, old, new, n in scan(db, args.bot):
        (change if new is not None else other).append((ref, old, new, n))

    print(f"{'== 将修改' if not args.apply else '== 修改'}（{len(change)} 行，只改 text）")
    for ref, old, new, n in change:
        print(f"- {ref.path}  [{n} 处]")
        print(f"    改前: {_short(old)}")
        print(f"    改后: {_short(new)}")
    print(f"\n== 含 /tmp/ 但不是附件标记、不改（{len(other)} 行）")
    for ref, old, _new, _n in other:
        print(f"- {ref.path}: {_short(old)}")

    if not args.apply:
        print("\n(dry-run，没写库。确认后加 --apply)")
        return 0
    batch, k, done = db.batch(), 0, 0
    for ref, _old, new, _n in change:
        batch.update(ref, {"text": new})
        k += 1
        if k >= 400:
            batch.commit()
            done += k
            batch, k = db.batch(), 0
    if k:
        batch.commit()
        done += k
    print(f"\n已改 {done} 行。记得重启相关 bot（见脚本开头说明）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
