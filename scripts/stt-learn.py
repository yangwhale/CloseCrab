#!/usr/bin/env python3
# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
"""从最近的语音转写里找出 Chirp 3 认错的词，喂回学习词表（热加载，不用重启 bot）。

    python3 scripts/stt-learn.py                 # 扫最近 24 小时，写学习词表
    python3 scripts/stt-learn.py --dry-run       # 只打印，不写任何文件
    python3 scripts/stt-learn.py --hours 72 --bots jarvis,tommy
    python3 scripts/stt-learn.py --rollback ~/.closecrab/stt_learn_changelog/20261217-040000.json

流程：
1. 取语料。Firestore `bots/{bot}/logs` 里最近 N 小时、**确定是 Chirp 3 转出来的**那些轮次：
   `user` 头里带「按住说话」（App），或正文开头对得上本机 bot.log 里某行
   `Chirp 3 transcribed: …`（飞书语音消息，日志里只有前 100 字，所以按前缀对）。
   同一条的 `assistant` 截一段一起给模型 —— bot 当时怎么理解的，是判断原意最好的证据。
2. 让便宜的模型（默认 gemini-3-flash-preview）逐条找「错写 → 原词」，输出 JSON。
3. 汇总、按规则分流：
   - **进学习词表（立即生效）**：同一个错写累计 ≥ `--min-count` 次（默认 2，跨天累计），
     或者模型判为专有名词且置信度 ≥ 0.8。
   - **进候选区（不生效）**：其余的。候选区跨天累计次数，够数了下次自动转正。
   - 原词已经在内置词表里的不重复加，记进 `builtin_misses` 给人看（多半是 boost 不够）。
4. 写文件用临时文件 + rename，`utils/stt.py` 按 mtime 热加载时不会读到半截。
   每次改动都在 changelog 目录留一份（含改之前的完整内容），`--rollback` 一键还原。

确定性替换（`stt.normalize_transcript` 里的 `_TRANSCRIPT_FIXES`）**不自动加**：那是改用户
原话，只能人看过再改代码。脚本会把「错写永远只对应一个原词、且出现很多次」的列进
changelog 的 `fix_suggestions`，供人工判断。

建议触发（cron-tool，每天 HKT 04:10，在 bot 空闲时段）::

    python3 scripts/cron-tool.py add --target jarvis --cron "10 4 * * *" \\
      --message "跑 python3 ~/CloseCrab/scripts/stt-learn.py，把新增词和候选区摘要记进日报，不用通知我"
"""

from __future__ import annotations

import argparse
import glob
import importlib.util
import json
import logging
import os
import re
import sys
import tempfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

log = logging.getLogger("closecrab.scripts.stt_learn")

DEFAULT_MODEL = os.environ.get("STT_LEARN_MODEL", "gemini-3-flash-preview")
CHANGELOG_DIR = os.path.expanduser(os.environ.get(
    "CLOSECRAB_STT_LEARN_LOG", "~/.closecrab/stt_learn_changelog"))
PROPER_NOUN_BOOST = 16.0
PROPER_NOUN_MIN_CONF = 0.9
BATCH = 40
_CHIRP_LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ .*Chirp 3 transcribed: (.+?)(?:\.\.\.)?$")


def _phrases_mod():
    path = ROOT / "closecrab" / "voice" / "chirp_phrases.py"
    spec = importlib.util.spec_from_file_location("_cc_chirp_phrases", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _body(user: str) -> str:
    return "\n".join(l for l in (user or "").split("\n") if not l.startswith("[")).strip()


def _norm(s: str) -> str:
    return re.sub(r"[\s,，。.?？!！、]", "", s or "")


# --- 1. 语料 -------------------------------------------------------------------

def chirp_prefixes(bot: str, since: datetime) -> set[str]:
    """本机 bot.log* 里 since 之后的 Chirp 3 转写（前 100 字，归一化后取前 20 字当键）。"""
    out = set()
    for f in glob.glob(os.path.expanduser(f"~/.claude/closecrab/{bot}/bot.log*")):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "Chirp 3 transcribed" not in line:
                        continue
                    m = _CHIRP_LINE.match(line.rstrip("\n"))
                    if not m or m.group(2).startswith("<"):
                        continue
                    # bot.log 时间戳是本机时区
                    ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").astimezone()
                    if ts >= since:
                        out.add(_norm(m.group(2))[:20])
        except OSError as e:
            log.warning("read %s: %s", f, e)
    return out


def collect(bots: list[str] | None, hours: float) -> list[dict]:
    from google.cloud import firestore

    from closecrab.constants import FIRESTORE_DATABASE, FIRESTORE_PROJECT
    db = firestore.Client(project=FIRESTORE_PROJECT, database=FIRESTORE_DATABASE)
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    names = bots or [d.id for d in db.collection("bots").list_documents()]
    items = []
    for bot in names:
        prefixes = chirp_prefixes(bot, since)
        q = (db.collection("bots").document(bot).collection("logs")
             .where(filter=firestore.FieldFilter("timestamp", ">=", since))
             .select(["timestamp", "user", "assistant"]))
        for d in q.stream():
            x = d.to_dict()
            user = x.get("user") or ""
            body = _body(user)
            if not body or "Inbox ·" in user:
                continue
            is_app = "按住说话" in user
            is_chirp = is_app or (_norm(body)[:20] in prefixes if prefixes else False)
            if not is_chirp:
                continue
            items.append({"bot": bot, "id": d.id, "ts": str(x.get("timestamp"))[:16],
                          "text": body[:1500], "assistant": (x.get("assistant") or "")[:600]})
    items.sort(key=lambda i: i["ts"])
    return items


# --- 2. 模型找错写 ---------------------------------------------------------------

_PROMPT = """下面是用户对 AI 助手说话的语音转写（Chirp 3 中文识别），每条附助手当时的回复片段。
用户是做 TPU/GPU 大模型训练与推理的工程师，常提的专有名词示例：{vocab}

任务：找出转写里**识别错的词**（同音/近音字、英文术语被拆错、人名写错），给出用户的原意。
只报你有把握的；口语重复、语气词、语法不通顺都不算错。原词照用户平时的写法（英文术语保留英文）。
- wrong 和 right 都只写**出错的那一个词**，不带前后文；一句里错了两个词就报两条。
- right 必须跟 wrong 读音相同或相近，只改字不改语序、不补词。

只输出 JSON 数组，每个元素：
{{"idx": 条目编号, "wrong": "转写里的错写（原样）", "right": "原词",
  "kind": "proper_noun" | "term" | "common", "confidence": 0~1}}
没有错就输出 []。

{items}"""


def find_errors(items: list[dict], vocab: list[str], model: str) -> list[dict]:
    from google import genai
    from google.genai import types

    from closecrab.utils.genai_gateway import gateway_client, gateway_enabled
    if gateway_enabled():
        client = gateway_client()
    else:
        from closecrab.constants import G
        client = genai.Client(vertexai=True, location="global",
                              project=os.environ.get("GOOGLE_CLOUD_PROJECT", G.GCP_PROJECT))
    out = []
    for start in range(0, len(items), BATCH):
        chunk = items[start:start + BATCH]
        lines = "\n".join(
            f"[{start + i}] 用户：{it['text']}\n    助手：{it['assistant'][:300]}"
            for i, it in enumerate(chunk))
        prompt = _PROMPT.format(vocab="、".join(vocab[:150]), items=lines)
        try:
            resp = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", temperature=0.0,
                    thinking_config=types.ThinkingConfig(thinking_level="LOW")))
            rows = json.loads(resp.text or "[]")
        except Exception as e:
            log.warning("batch %d failed: %s", start, e)
            continue
        log.info("batch %d-%d: %d rows", start, start + len(chunk) - 1,
                 len(rows) if isinstance(rows, list) else 0)
        for r in rows if isinstance(rows, list) else []:
            try:
                idx = int(r["idx"])
                wrong, right = str(r["wrong"]).strip(), str(r["right"]).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if (len(wrong.replace(" ", "")) < 2 or not right or wrong.lower() == right.lower()
                    or not (0 <= idx < len(items))):
                continue                         # 单个字母/字太容易错配；只差大小写不算错
            if wrong not in items[idx]["text"]:      # 模型编出来的错写不要
                continue
            out.append({"idx": idx, "wrong": wrong, "right": right,
                        "kind": r.get("kind", "term"),
                        "confidence": float(r.get("confidence") or 0)})
    return out


# --- 3. 汇总、分流 ---------------------------------------------------------------

def merge(state: dict, errors: list[dict], items: list[dict], builtin: set[str],
          min_count: int, today: str, budget: int) -> dict:
    """把本次结果并进 state（学习词表文件内容），返回本次变更摘要。state 原地修改。"""
    phrases = {p["value"]: p for p in state.setdefault("phrases", [])}
    cands = {c["right"]: c for c in state.setdefault("candidates", [])}
    change = {"added": [], "candidates_updated": [], "builtin_misses": [], "fix_suggestions": []}

    rank = {"common": 0, "term": 1, "proper_noun": 2}
    by_right: dict[str, dict] = defaultdict(lambda: {"wrongs": defaultdict(int), "kind": "common",
                                                     "conf": 0.0, "examples": []})
    for e in errors:
        g = by_right[e["right"]]
        g["wrongs"][e["wrong"]] += 1
        g["conf"] = max(g["conf"], e["confidence"])
        if rank.get(e["kind"], 1) > rank[g["kind"]]:
            g["kind"] = e["kind"] if e["kind"] in rank else "term"
        if len(g["examples"]) < 3:
            g["examples"].append(items[e["idx"]]["text"][:120])

    for right, g in sorted(by_right.items()):
        if len(right) > 30 or re.search(r"[、，,；;/]", right):
            continue                     # 一条里塞了几个词，不收
        # 「[REDACTED] 仓库」这种：内置词表里已有其中的词，算内置词漏识别，不另起一条
        inner = next((b for b in builtin if b != right and len(b) >= 2 and b in right
                      and right.replace(b, "").strip() and " " in right), None)
        if inner:
            right = inner
        if right in builtin:
            change["builtin_misses"].append({"right": right, "wrong": dict(g["wrongs"]),
                                             "example": g["examples"][0]})
            continue
        prev = cands.get(right, {"right": right, "wrong": {}, "kind": g["kind"],
                                 "first_seen": today, "examples": []})
        for w, n in g["wrongs"].items():
            prev["wrong"][w] = prev["wrong"].get(w, 0) + n
        prev["kind"] = "proper_noun" if "proper_noun" in (prev.get("kind"), g["kind"]) else g["kind"]
        prev["confidence"] = max(prev.get("confidence", 0.0), g["conf"])
        prev["last_seen"] = today
        prev["examples"] = (prev.get("examples", []) + g["examples"])[-3:]
        top = max(prev["wrong"].values())
        promote = top >= min_count or (prev["kind"] == "proper_noun"
                                       and prev["confidence"] >= PROPER_NOUN_MIN_CONF)
        if right in phrases:
            p = phrases[right]
            p["count"] = p.get("count", 0) + sum(g["wrongs"].values())
            p["wrong"] = sorted(set(p.get("wrong", [])) | set(g["wrongs"]))
            continue
        if promote and budget > 0:
            p = {"value": right, "wrong": sorted(prev["wrong"]), "count": sum(prev["wrong"].values()),
                 "kind": prev["kind"], "added": today, "example": prev["examples"][-1]}
            if prev["kind"] == "proper_noun":
                p["boost"] = PROPER_NOUN_BOOST
            phrases[right] = p
            cands.pop(right, None)
            budget -= 1
            change["added"].append(p)
        else:
            cands[right] = prev
            change["candidates_updated"].append({"right": right, "wrong": prev["wrong"]})
        if len(prev["wrong"]) == 1 and top >= 3:
            change["fix_suggestions"].append({"wrong": next(iter(prev["wrong"])), "right": right,
                                              "count": top})

    state["phrases"] = sorted(phrases.values(), key=lambda p: p.get("added", ""))
    state["candidates"] = sorted(cands.values(), key=lambda c: -sum(c["wrong"].values()))[:300]
    state["version"] = 1
    state["updated"] = today
    return change


# --- 4. 文件读写 ----------------------------------------------------------------

def read_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}


def atomic_write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def rollback(changelog: str, path: str) -> None:
    with open(changelog, encoding="utf-8") as f:
        entry = json.load(f)
    before = entry.get("before")
    if before is None:
        raise SystemExit(f"{changelog} 里没有 before，无法还原")
    atomic_write(path, before)
    print(f"已还原 {path} 到 {entry.get('time')} 之前的状态")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--bots", help="逗号分隔；默认 Firestore 里全部 bot")
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--min-count", type=int, default=2)
    ap.add_argument("--path", help="学习词表路径（默认 chirp_phrases.learned_path()）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--rollback", metavar="CHANGELOG")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    mod = _phrases_mod()
    path = args.path or mod.learned_path()
    if args.rollback:
        rollback(args.rollback, path)
        return 0

    log.info("collecting voice transcripts ...")
    items = collect(args.bots.split(",") if args.bots else None, args.hours)
    print(f"语料：{len(items)} 条 Chirp 3 转写（最近 {args.hours:g} 小时）")
    if not items:
        return 0
    builtin = {v for v, _ in mod.default_phrases()}
    vocab = [v for v, b in mod.default_phrases() if b is not None]
    errors = find_errors(items, vocab, args.model)
    print(f"模型报出 {len(errors)} 处错写")

    before = read_state(path)
    state = json.loads(json.dumps(before))
    learned_now = len(state.get("phrases", []))
    budget = mod.MAX_PHRASES - len(builtin) - learned_now
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    change = merge(state, errors, items, builtin, args.min_count, today, budget)

    for p in change["added"]:
        print(f"  + {p['value']}  ← {'/'.join(p['wrong'])}  ×{p['count']}"
              f"{'  boost ' + str(p['boost']) if 'boost' in p else ''}")
    for c in change["candidates_updated"]:
        print(f"  ? {c['right']}  ← {c['wrong']}")
    for m in change["builtin_misses"]:
        print(f"  = {m['right']}（已在内置词表）← {m['wrong']}")
    for s in change["fix_suggestions"]:
        print(f"  ! 可考虑确定性替换：{s['wrong']} → {s['right']}（×{s['count']}）")

    if args.dry_run:
        print("--dry-run：未写文件")
        return 0
    if not (change["added"] or change["candidates_updated"] or change["builtin_misses"]):
        print("无变化")
        return 0
    stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d-%H%M%S")
    atomic_write(os.path.join(CHANGELOG_DIR, f"{stamp}.json"), {
        "time": stamp, "hours": args.hours, "items": len(items), "model": args.model,
        **change, "before": before})
    atomic_write(path, state)
    print(f"已写 {path}（学习词表 {len(state['phrases'])} 条，候选 {len(state['candidates'])} 条）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
