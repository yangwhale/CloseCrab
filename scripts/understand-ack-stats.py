#!/usr/bin/env python3
"""理解复述统计：读 ~/.closecrab/understand_ack.jsonl（closecrab/voice/understand_ack.py 每次写一行）。

报：总次数、主选（Sonnet 5.6）超时上限的次数与那几次的真实耗时、两边耗时中位 / 90 分位、各自用了几次。
加 --pairs 逐条列出两边原文，人工比质量。
用法：python3 scripts/understand-ack-stats.py [--log PATH] [--pairs] [--since 2026-12-22]
"""
import argparse
import json
import os
import statistics


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))] if xs else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=os.path.expanduser("~/.closecrab/understand_ack.jsonl"))
    ap.add_argument("--pairs", action="store_true")
    ap.add_argument("--since", default="")
    a = ap.parse_args()
    recs = [json.loads(l) for l in open(a.log, encoding="utf-8") if l.strip()]
    recs = [r for r in recs if r.get("ts", "") >= a.since]
    if not recs:
        print("没有记录")
        return
    n = len(recs)
    used = {k: sum(1 for r in recs if r.get("used") == k) for k in ("primary", "backup", None)}
    print(f"共 {n} 次：用主选 {used['primary']}、用备选 {used['backup']}、都没念 {used[None]}")
    for side in ("primary", "backup"):
        rs = [r.get(side) or {} for r in recs]
        secs = [x["secs"] for x in rs if x.get("secs") is not None and x.get("status") == "ok"]
        model = next((x.get("model") for x in rs if x.get("model")), side)
        bad = sum(1 for x in rs if x.get("status") != "ok")
        if secs:
            print(f"{side} {model}: 成功 {len(secs)} 次，中位 {statistics.median(secs):.2f}s，"
                  f"P90 {pct(secs, .9):.2f}s，最慢 {max(secs):.2f}s；失败/空 {bad} 次")
    late = [r for r in recs if (r.get("primary") or {}).get("secs") is not None
            and r["primary"]["secs"] > r.get("limit_s", 3.0)]
    print(f"主选超过上限 {len(late)} 次" + (f"，真实耗时：{', '.join(f'{r['primary']['secs']:.2f}s' for r in late)}" if late else ""))
    if a.pairs:
        for r in recs:
            p, b = r.get("primary") or {}, r.get("backup") or {}
            print(f"\n[{r['ts']}] 用 {r.get('used')}  输入：{r['input'][:60]}")
            print(f"  主 {p.get('secs')}s {p.get('status')}: {p.get('raw', '')[:80]}")
            print(f"  备 {b.get('secs')}s {b.get('status')}: {b.get('raw', '')[:80]}")


if __name__ == "__main__":
    main()
