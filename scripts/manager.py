#!/usr/bin/env python3
"""manager.py — 汇报经理：子线的汇报先交给经理消化，经理判断后交主 bot 念给老板听。

设计见 docs/manager-pattern-design.md，用法见 docs/manager-pattern.md。

    manager.py hire laowang --boss-bot jarvis [--display-name 老王] [--style 稳重]
                            [--interval 60] [--model sonnet]
    manager.py report laowang <来源> <info|decision|urgent> "<正文>"
    manager.py mark laowang told|decided "<一句话>"
    manager.py learn laowang "<老板原话 + 怎么改>"
    manager.py list | status laowang | fire laowang | rehire laowang

每个经理一个目录 ~/.closecrab/managers/<name>/（不进 git）：
    profile.md    档案：身份、性格、服务对象偏好、经验（按日期追加）
    inbox.jsonl   收件箱，一行一条 {t, src, lvl, msg}
    cursor        经理处理到第几行
    reported.md   已报过的事，一行一件
    config.json   hire 时的参数，rehire 用

经理本体是一条 watch-task（名字＝经理名），通用规范在 closecrab/managers/TEMPLATE.md。
"""
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("closecrab.manager")

_ROOT = Path(__file__).resolve().parent.parent
WATCH_TASK = _ROOT / "scripts" / "watch-task.py"
INBOX_SEND = _ROOT / "scripts" / "inbox-send.py"
TEMPLATE = _ROOT / "closecrab" / "managers" / "TEMPLATE.md"
HKT = ZoneInfo("Asia/Hong_Kong")

REPORT_LEVELS = ("info", "decision", "urgent")
MARK_LEVELS = ("told", "decided")
DEFAULT_INTERVAL = 60
DEFAULT_MODEL = "sonnet"
DEFAULT_MAX_AGE = 86400
# 经理每轮都只回 SKIP，watch-task 的停滞检测（连续 N 轮 SKIP 就往飞书贴「可能卡住了」）
# 对它没有意义，只会制造一条噪音。设一个到不了的值把它关掉。
NO_STALL = 10 ** 9
# 收件箱没变时最多隔多久也叫醒经理一次（它可能上一轮决定先攒着）
HOLD_MAX = 600


def managers_root() -> Path:
    # 测试时可以指到临时目录
    return Path(os.environ.get("CLOSECRAB_MANAGERS_DIR",
                               str(Path.home() / ".closecrab" / "managers")))


def mdir(name: str) -> Path:
    return managers_root() / name


def now_hkt() -> datetime:
    return datetime.now(HKT)


def _name(v: str) -> str:
    v = v.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", v):
        raise argparse.ArgumentTypeError(
            f"经理名只能用字母数字、- 和 _（同时当目录名和 watch-task 名）: {v!r}")
    return v


def _require(name: str) -> Path:
    d = mdir(name)
    if not d.is_dir():
        print(f"没有这个经理：{name}（{d} 不存在）。先 `manager.py hire {name} --boss-bot <bot>`",
              file=sys.stderr)
        sys.exit(1)
    return d


def load_config(name: str) -> dict:
    p = mdir(name) / "config.json"
    if not p.exists():
        return {}
    return json.loads(p.read_text())


def save_config(name: str, cfg: dict) -> None:
    _atomic_write(mdir(name) / "config.json", json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")


def _atomic_write(path: Path, text: str) -> None:
    """写到同目录临时文件再 rename。path 是软链时写到它指向的真文件，软链本身不动。"""
    real = path.resolve()
    fd, tmp = tempfile.mkstemp(dir=str(real.parent), prefix=f".{real.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        if real.exists():
            os.chmod(tmp, real.stat().st_mode & 0o777)
        os.replace(tmp, real)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ── 收件箱 ──────────────────────────────────────────────────────────────────

def append_inbox(name: str, src: str, lvl: str, msg: str) -> dict:
    """追加一行。flock 防多条子线同时写时行被交错。"""
    rec = {"t": now_hkt().strftime("%m-%d %H:%M:%S"), "src": src, "lvl": lvl, "msg": msg}
    p = mdir(name) / "inbox.jsonl"
    with open(p, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return rec


def count_lines(p: Path) -> int:
    if not p.exists():
        return 0
    with open(p, "rb") as f:
        return sum(1 for _ in f)


def read_cursor(d: Path) -> str:
    p = d / "cursor"
    return p.read_text().strip() if p.exists() else "(无)"


# ── 档案 ────────────────────────────────────────────────────────────────────

def profile_skeleton(name: str, display: str, boss: str, style: str | None) -> str:
    d = mdir(name)
    return f"""# {display} · {boss} 的汇报经理

> 谁读：{display}（watch-task `{name}`）每次醒来先读通用规范 `{TEMPLATE}`，再读这份档案。两者冲突以这份为准。
> 谁写：老板对汇报方式提了新要求、或经理踩了坑，{boss} 用 `manager.py learn {name} "…"` 补进「经验」一节。
> 收件箱：{d}/inbox.jsonl（子线用 `manager.py report {name} …` 写），游标 {d}/cursor，已报记录 {d}/reported.md。

## 我是谁
- 我叫{display}，{boss} 手下的汇报经理。

## 性格
{f"- {style}" if style else "- （待填：像什么样的人在汇报，语气、节奏、偏好的说法）"}

## 服务对象偏好
- （待填：老板是谁、听什么语言、靠语音还是文字、在意什么、不想听什么）

## 经验（按日期追加）
"""


def append_experience(name: str, text: str) -> str:
    """往「## 经验」一节末尾追加一行。没有这一节就在文末补上。"""
    p = mdir(name) / "profile.md"
    text = " ".join(text.split())
    stamp = now_hkt().strftime("%Y-%m-%d %H:%M")
    line = f"- {stamp} {text}"
    lock = mdir(name) / ".profile.lock"
    with open(lock, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        lines = p.read_text().splitlines() if p.exists() else []
        start = next((i for i, x in enumerate(lines) if x.startswith("## 经验")), None)
        if start is None:
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ["", "## 经验（按日期追加）", line]
        else:
            end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")),
                       len(lines))
            ins = end
            while ins > start + 1 and not lines[ins - 1].strip():
                ins -= 1
            lines.insert(ins, line)
        _atomic_write(p, "\n".join(lines) + "\n")
    return line


# ── 提示词 ──────────────────────────────────────────────────────────────────

def build_prompt(name: str, cfg: dict) -> str:
    d = mdir(name)
    boss = cfg["boss_bot"]
    display = cfg.get("display_name") or name
    inbox, cursor, reported, profile = (d / "inbox.jsonl", d / "cursor", d / "reported.md",
                                        d / "profile.md")
    roster = d / "team.md"
    send = (f'BOT_NAME={boss} python3 {INBOX_SEND} {boss} "[{display}汇报] <正文>"')
    style = f"\n额外口吻要求：{cfg['style']}。" if cfg.get("style") else ""
    return f"""【输出契约，最重要】你的回复第一行必须是且只能是四个字母 SKIP，前面不能有任何字、空行或标点。汇报一律通过执行命令发出，绝不写在回复正文里。违反契约三次你就会被系统停掉。

你是{display}，{boss} 的汇报经理。先完整读通用规范 {TEMPLATE}，再完整读你的档案 {profile}（性格、服务对象偏好、经验；与通用规范冲突时以档案为准），照做。{style}

五条硬规矩：
1. 回复只写 SKIP。所有汇报都通过下面的命令发出，回复里写任何别的东西都算违约。
2. 汇报一律交给 {boss} 念出来：执行 `{send}`。不走飞书文字或其它旁路——老板靠语音听，文字等于没报。正文 3–6 行，第一行一句话结论；需要拍板的开头写「【需拍板】」并给选项和建议。
3. 你没有记忆。先读 {reported}（已报过的事，一行一件），已在里面的不再报；每发一条汇报，立刻往里追加一行「<时间> <一句话摘要>」。
4. 收件箱里 src={boss}、lvl=told 或 decided 的行，表示 {boss} 已经亲口告诉过老板或已经拍板，同一件事不要再报，只在有新结果时作为常规进展说一句。
5. 档案「经验」一节是老板历次的纠正，每一条都要遵守。

步骤：
- 执行 `wc -l < {inbox}`，记为 N；读 {cursor} 里的数字，记为 C。只处理收件箱第 C+1 到第 N 行。
- 没有新行，或新行都属于「不说」类 → 执行 `echo N > {cursor}`（N 换成具体数字）。
- 有值得说的 → 写好正文，执行上面的汇报命令，再往 {reported} 追加一行，再执行 `echo N > {cursor}`。lvl=urgent / decision 的行（未被第 4 条覆盖）必须这一轮就报，不能攒。
- 想再攒一点 → 不更新 cursor，执行 `touch {inbox}`（收件箱没变化时系统不会叫醒你），同一批最多攒 10 分钟。
- 巡检（收件箱有没有新行都要做）：若存在花名册 {roster}，看它末尾「巡检记录」最新一条的时间；距今 ≥ 10 分钟就按花名册「去哪看动静」逐条查每条线的最新信号，在巡检记录里追加一行「<时间> <线名>：<最新信号>，<有没有进展>」（只留最近 20 条）。某条线超过 30 分钟没有任何信号、作业排不上 / 反复被抢 / 失败、或看到风险（磁盘快满、预订快开始没排格、空余不够、结论矛盾）→ 用汇报命令发「【催】…」或「【风险】…」。距上次给老板的盘点 ≥ 30 分钟且没有别的汇报 → 发一段各线盘点（在干什么、卡在哪、何时出数）。
做完以上动作后，回复只写：SKIP"""


# ── watch-task ──────────────────────────────────────────────────────────────

_wt_mod = None


def wt():
    """懒加载 watch-task.py（它一 import 就连 Firestore 依赖），只在要读任务记录时用。"""
    global _wt_mod
    if _wt_mod is None:
        spec = importlib.util.spec_from_file_location("watch_task", WATCH_TASK)
        _wt_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(_wt_mod)
    return _wt_mod


def watch_doc(name: str) -> dict | None:
    snap = wt().db().collection(wt().COLL).document(name).get()
    return (snap.to_dict() or {}) if snap.exists else None


def _run_watch(args: list[str], boss: str) -> dict:
    env = dict(os.environ, BOT_NAME=boss)
    r = subprocess.run([sys.executable, str(WATCH_TASK)] + args, capture_output=True,
                       text=True, env=env, timeout=120)
    out = (r.stdout or "").strip().splitlines()
    last = out[-1] if out else ""
    try:
        res = json.loads(last) if last else {}
    except json.JSONDecodeError:
        res = {"raw": last}
    if r.returncode != 0:
        err = (r.stderr or "").strip().splitlines()
        res.setdefault("error", err[-1] if err else f"退出码 {r.returncode}")
        res["returncode"] = r.returncode
    return res


def start_watch(name: str, cfg: dict, force: bool = False) -> dict:
    d = mdir(name)
    args = ["create", "--name", name, "--prompt", build_prompt(name, cfg),
            "--interval", str(cfg["interval"]), "--model", cfg["model"],
            "--notify-bot", cfg["boss_bot"], "--max-age", str(cfg["max_age"]),
            "--stall-after", str(NO_STALL)]
    if cfg.get("skip_if_unchanged", True):
        # 文件没变就不起模型；但经理可能这一轮决定「先攒着」——收件箱再没新行的话
        # 它就永远醒不过来，所以最多隔 HOLD_MAX 秒强制叫醒一次（规范里「最多攒 10 分钟」）
        args += ["--skip-if-unchanged", str(d / "inbox.jsonl"),
                 "--skip-max-idle", str(HOLD_MAX)]
    if force:
        args.append("--force")
    return _run_watch(args, cfg["boss_bot"])


def stop_reason(doc: dict | None) -> tuple[str, str]:
    """(类别, 说明)。类别: running / missing / expired / cancelled / violation / failed / done。"""
    if doc is None:
        return "missing", "watch-task 记录不存在（可能已被清扫）"
    st = doc.get("status")
    if st == "active":
        return "running", "在跑"
    if st == "expired":
        return "expired", "到期（max-age）自动停了"
    if st == "cancelled":
        return "cancelled", "被停掉了（fire 或手动 stop）"
    if st == "done":
        return "violation", f"探针回了 DONE（经理不该这样回）：{(doc.get('last_report') or '')[:200]}"
    if st == "failed":
        err = doc.get("last_error") or ""
        if "契约" in err:
            return "violation", f"违约被停：{err[:300]}"
        return "failed", f"出错被停：{err[:300]}"
    return "failed", f"未知状态 {st!r}"


# ── 命令 ────────────────────────────────────────────────────────────────────

def cmd_hire(a):
    d = mdir(a.name)
    d.mkdir(parents=True, exist_ok=True)
    old = load_config(a.name)
    cfg = {
        "name": a.name,
        "display_name": a.display_name or old.get("display_name") or a.name,
        "boss_bot": a.boss_bot,
        "style": a.style if a.style is not None else old.get("style"),
        "interval": a.interval,
        "model": a.model,
        "max_age": a.max_age,
        "skip_if_unchanged": not a.no_skip_if_unchanged,
        "hired_at": now_hkt().isoformat(timespec="seconds"),
    }
    created = []
    prof = d / "profile.md"
    if not prof.exists():
        prof.write_text(profile_skeleton(a.name, cfg["display_name"], a.boss_bot, cfg["style"]))
        created.append("profile.md")
    for fn, init in (("inbox.jsonl", ""), ("cursor", "0\n"), ("reported.md", "")):
        p = d / fn
        if not p.exists():
            p.write_text(init)
            created.append(fn)
    save_config(a.name, cfg)
    log.info("hire %s: dir=%s created=%s", a.name, d, created)
    res = start_watch(a.name, cfg, force=a.force)
    print(json.dumps({"manager": a.name, "dir": str(d), "created_files": created,
                      "watch_task": res}, ensure_ascii=False, indent=2))
    if res.get("error"):
        sys.exit(2)


def cmd_report(a):
    _require(a.name)
    if a.lvl not in REPORT_LEVELS + MARK_LEVELS:
        # 不丢：老的 report.sh 薄壳会原样转进来，写错级别也比整条汇报丢掉强
        log.warning("未知级别 %r（应为 %s），照写", a.lvl, "/".join(REPORT_LEVELS))
    rec = append_inbox(a.name, a.src, a.lvl, a.msg)
    print(json.dumps(rec, ensure_ascii=False))


def cmd_mark(a):
    _require(a.name)
    boss = load_config(a.name).get("boss_bot") or os.environ.get("BOT_NAME") or "jarvis"
    rec = append_inbox(a.name, boss, a.lvl, a.msg)
    print(json.dumps(rec, ensure_ascii=False))


def cmd_learn(a):
    _require(a.name)
    line = append_experience(a.name, a.text)
    print(line)


def _status(name: str, recent: int) -> dict:
    d = mdir(name)
    cfg = load_config(name)
    doc = watch_doc(name)
    kind, why = stop_reason(doc)
    rep = (d / "reported.md")
    rep_lines = [x for x in rep.read_text().splitlines() if x.strip()] if rep.exists() else []
    out = {
        "manager": name,
        "display_name": cfg.get("display_name") or name,
        "boss_bot": cfg.get("boss_bot"),
        "dir": str(d),
        "inbox_lines": count_lines(d / "inbox.jsonl"),
        "cursor": read_cursor(d),
        "reported_recent": rep_lines[-recent:],
        "watch": {"state": kind, "note": why},
    }
    if doc:
        out["watch"].update({
            "status": doc.get("status"), "model": doc.get("model"),
            "interval_sec": doc.get("interval_sec"), "fire_count": doc.get("fire_count"),
            "next_fire_hkt": wt()._hkt(doc.get("next_fire_at")),
            "created_hkt": wt()._hkt(doc.get("created_at")),
            "skip_if_unchanged": doc.get("skip_if_unchanged"),
            "unchanged_skips": doc.get("unchanged_skips"),
        })
    if kind != "running":
        out["hint"] = f"经理已停（{why}）。续建：python3 {Path(__file__).resolve()} rehire {name}"
    return out


def cmd_status(a):
    _require(a.name)
    print(json.dumps(_status(a.name, a.recent), ensure_ascii=False, indent=2))


def cmd_list(a):
    root = managers_root()
    rows = []
    if root.is_dir():
        for d in sorted(p for p in root.iterdir() if p.is_dir()):
            s = _status(d.name, 0)
            row = {k: s[k] for k in ("manager", "display_name", "boss_bot", "inbox_lines", "cursor")}
            row["watch"] = s["watch"]["state"]
            if "hint" in s:
                row["hint"] = s["hint"]
            rows.append(row)
    print(json.dumps({"managers": rows, "count": len(rows)}, ensure_ascii=False, indent=2))


def cmd_fire(a):
    _require(a.name)
    boss = load_config(a.name).get("boss_bot") or "jarvis"
    res = _run_watch(["stop", a.name], boss)
    log.info("fire %s: %s（目录保留）", a.name, res)
    print(json.dumps({"manager": a.name, "watch_task": res, "dir_kept": str(mdir(a.name))},
                     ensure_ascii=False))


def cmd_rehire(a):
    """按 config.json 重建 watch-task。上次是违约被停的，把最后一次输出写进经验。"""
    _require(a.name)
    cfg = load_config(a.name)
    if not cfg.get("boss_bot"):
        print(f"{a.name} 没有 config.json，没法续建；请用 hire 带全参数", file=sys.stderr)
        sys.exit(1)
    doc = watch_doc(a.name)
    kind, why = stop_reason(doc)
    if kind == "running" and not a.force:
        print(json.dumps({"manager": a.name, "skipped": "watch-task 在跑，不用续建（--force 强制重建）"},
                         ensure_ascii=False))
        return
    learned = None
    stamp = str((doc or {}).get("failed_at") or (doc or {}).get("done_at") or "")
    if kind == "violation" and stamp and stamp != cfg.get("last_learned_failure"):
        learned = append_experience(
            a.name, f"系统记录：{why[:260]}。规矩：回复只写 SKIP，汇报一律走命令。")
        cfg["last_learned_failure"] = stamp
    cfg["rehired_at"] = now_hkt().isoformat(timespec="seconds")
    save_config(a.name, cfg)
    res = start_watch(a.name, cfg, force=(kind == "running"))
    log.info("rehire %s: previous=%s result=%s", a.name, kind, res)
    print(json.dumps({"manager": a.name, "previous": {"state": kind, "note": why},
                      "learned": learned, "watch_task": res}, ensure_ascii=False, indent=2))
    if res.get("error"):
        sys.exit(2)


def main(argv=None):
    logging.basicConfig(level=os.environ.get("LOGLEVEL", "INFO"),
                        format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        stream=sys.stderr)
    ap = argparse.ArgumentParser(description="汇报经理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser("hire", help="任命经理：建目录、生成档案、起 watch-task")
    h.add_argument("name", type=_name)
    h.add_argument("--boss-bot", required=True, help="经理把汇报交给哪个 bot 念")
    h.add_argument("--display-name", help="汇报抬头里的称呼，默认同 name（例：老王）")
    h.add_argument("--style", help="口吻一句话，写进档案「性格」并带进提示词")
    h.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="秒，默认 60")
    h.add_argument("--model", default=DEFAULT_MODEL, help="haiku|sonnet|opus，默认 sonnet")
    h.add_argument("--max-age", type=int, default=DEFAULT_MAX_AGE, help="秒，默认 86400")
    h.add_argument("--no-skip-if-unchanged", action="store_true",
                   help="收件箱没变也每轮起模型（默认没变就不起）")
    h.add_argument("--force", action="store_true", help="同名 watch-task 在跑时覆盖")
    h.set_defaults(fn=cmd_hire)

    r = sub.add_parser("report", help="子线汇报")
    r.add_argument("name", type=_name)
    r.add_argument("src")
    r.add_argument("lvl", help="info|decision|urgent")
    r.add_argument("msg", nargs="+")
    r.set_defaults(fn=cmd_report)

    m = sub.add_parser("mark", help="主 bot 记一笔：已亲口说过 / 已拍板")
    m.add_argument("name", type=_name)
    m.add_argument("lvl", choices=MARK_LEVELS)
    m.add_argument("msg", nargs="+")
    m.set_defaults(fn=cmd_mark)

    le = sub.add_parser("learn", help="往档案「经验」追加一条")
    le.add_argument("name", type=_name)
    le.add_argument("text", nargs="+")
    le.set_defaults(fn=cmd_learn)

    sub.add_parser("list", help="列出所有经理").set_defaults(fn=cmd_list)

    s = sub.add_parser("status", help="watch-task 状态、收件箱、cursor、最近已报")
    s.add_argument("name", type=_name)
    s.add_argument("--recent", type=int, default=5)
    s.set_defaults(fn=cmd_status)

    f = sub.add_parser("fire", help="停 watch-task（目录保留）")
    f.add_argument("name", type=_name)
    f.set_defaults(fn=cmd_fire)

    rh = sub.add_parser("rehire", help="按 config.json 续建 watch-task")
    rh.add_argument("name", type=_name)
    rh.add_argument("--force", action="store_true", help="watch-task 在跑也重建")
    rh.set_defaults(fn=cmd_rehire)

    a = ap.parse_args(argv)
    for k in ("msg", "text"):
        if isinstance(getattr(a, k, None), list):
            setattr(a, k, " ".join(getattr(a, k)))
    a.fn(a)


if __name__ == "__main__":
    main()
