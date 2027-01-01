#!/usr/bin/env python3
"""提交前扫描：挡住凭据和私密内容进公开仓库。

默认扫 `git diff --cached` 里**新增**的行；`--all-files` 扫所有受跟踪文件（工作树版本）。
命中阻断型规则 → 退出码 1，打印「文件:行  规则  打码后的命中」；只有告警型命中 → 退出码 0。

两类规则：
  a. 通用规则（写在本文件里）：常见凭据格式、服务账号邮箱、内网 IP、
     IM 标识格式、高熵长串；门牌地址样式只告警不阻断。
  b. 私有词表（客户名、项目 ID、内部域名/路径、同事名……）——这些词本身
     不能进公开仓库，所以从本机私有文件读：
       $CLOSECRAB_PRECOMMIT_DENYLIST，缺省 ~/private-skills/precommit-denylist.txt
     每行一个正则，不区分大小写；# 开头是注释。文件不存在时只跑 a 类。

放行：
  - 行尾带 `# precommit: allow`（或 `// precommit: allow`、`<!-- precommit: allow -->`）的行跳过
  - 整体跳过用 `git commit --no-verify`——慎用，跳过的是全部检查

用法：
  scripts/precommit-scan.py                 # 扫暂存区（pre-commit 钩子调这个）
  scripts/precommit-scan.py --all-files     # 扫整个仓库
  scripts/precommit-scan.py --denylist PATH # 指定私有词表
"""

from __future__ import annotations

import argparse
import math
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DENYLIST = Path.home() / "private-skills" / "precommit-denylist.txt"
DENYLIST_ENV = "CLOSECRAB_PRECOMMIT_DENYLIST"

ALLOW_RE = re.compile(r"(?:#|//|<!--|--|;)\s*precommit:\s*allow\b\s*(?:-->|\*/)?\s*$")

# 扫描时跳过的文件（二进制或第三方生成物）。按路径后缀 / 文件名判断。
SKIP_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".mp3", ".mp4",
    ".m4a", ".wav", ".ogg", ".opus", ".webm", ".zip", ".gz", ".tgz", ".skill",
    ".woff", ".woff2", ".ttf", ".otf", ".moc3", ".pyc", ".so", ".dylib",
    ".sig",  # 第三方 skill 的签名文件，整段 base64
)
SKIP_NAMES = ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock",
              "poetry.lock", "Cargo.lock", "Package.resolved")
# 私有词表文件本身绝不允许进仓库（按文件名拦）
FORBIDDEN_FILENAMES = ("precommit-denylist.txt",)


@dataclass(frozen=True)
class Rule:
    name: str
    regex: re.Pattern
    block: bool = True  # False = 只告警


_OCT = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"

PUBLIC_RULES: list[Rule] = [
    Rule("google-api-key", re.compile(r"AIza[0-9A-Za-z_\-]{35}")),
    Rule("sk-api-key", re.compile(r"(?<![A-Za-z0-9])sk-(?:ant-|proj-|live-)?[A-Za-z0-9_\-]{20,}")),
    Rule("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    Rule("slack-token", re.compile(r"\bxox[bap]-[A-Za-z0-9\-]{10,}")),
    Rule("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    Rule("private-key-block", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")),
    Rule("sa-json-private-key", re.compile(r"\"private_key\"\s*:")),
    Rule("jina-api-key", re.compile(r"\bjina_[A-Za-z0-9_\-]{20,}")),
    # 真实服务账号邮箱全小写；PROJECT_NUMBER 这类大写占位符不算
    Rule("gcp-service-account", re.compile(r"(?<![A-Za-z0-9_\-])[a-z0-9\-]+@[a-z0-9\-]+\.iam\.gserviceaccount\.com")),
    # 10.0.0.x 当文档示例段放行（仓库里的真实内网地址已统一换成它）
    Rule("private-ip", re.compile(
        r"(?<![\d.])(?:10\.(?!0\.0\.){o}\.{o}\.{o}|172\.(?:1[6-9]|2\d|3[01])\.{o}\.{o}|192\.168\.{o}\.{o})(?![\d.]*\d)"
        .format(o=_OCT))),
    Rule("feishu-open-id", re.compile(r"\bou_[0-9a-f]{32}\b")),
    Rule("feishu-app-id", re.compile(r"\bcli_[0-9a-f]{16}\b")),
    # 门牌地址样式：误报多，只告警
    Rule("street-address-zh", re.compile(r"[一-鿿]{1,8}(?:道|路|街|里)\s*\d+\s*(?:号|號)"), block=False),
    Rule("street-address-en", re.compile(
        r"\b\d{1,5}[A-Za-z]?,?\s+(?:[A-Z][a-z]+\s+){1,3}(?:Rd|Road|St|Street|Ave|Avenue|Lane|Ln)\b"
        r"|\b(?:[A-Z][a-z]+\s+){1,3}(?:Rd|Road|Street)\.?\s+\d{1,5}\b"), block=False),
]

# 高熵长串：按 _ / - 切段后，某一段 ≥24 字符、大小写字母＋数字混排、香农熵够高。
# 切段是为了不把 ENV_VAR_NAME/06-memory.md 这种拼接当成密钥。
_ENTROPY_TOKEN = re.compile(r"[A-Za-z0-9+/_\-]{24,}={0,2}")
_ENTROPY_SEGMENT = re.compile(r"[A-Za-z0-9+]{24,}")
_ENTROPY_SKIP_LINE = re.compile(r"sha(?:1|256|384|512)-|data:[a-z]+/[a-z0-9.+\-]+;base64,|integrity=", re.I)
# 不是凭据的已知 ID 格式（Claude tool_use id 等）
_ENTROPY_SKIP_TOKEN = re.compile(r"^(?:toolu_|srvtoolu_|msg_|req_)")
ENTROPY_MIN = 4.0


def shannon(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def looks_like_identifier(seg: str) -> bool:
    """CamelCase 类名 / 单词拼接：3 个以上小写连写段覆盖过半 → 不是随机串。"""
    runs = re.findall(r"[a-z]{3,}", seg)
    return sum(map(len, runs)) * 2 >= len(seg)


def high_entropy_tokens(line: str) -> list[str]:
    if _ENTROPY_SKIP_LINE.search(line):
        return []
    out = []
    for m in _ENTROPY_TOKEN.finditer(line):
        tok = m.group(0)
        if _ENTROPY_SKIP_TOKEN.match(tok):
            continue
        for seg in _ENTROPY_SEGMENT.findall(tok):
            if looks_like_identifier(seg):
                continue
            if (re.search(r"[a-z]", seg) and re.search(r"[A-Z]", seg) and re.search(r"\d", seg)
                    and shannon(seg) >= ENTROPY_MIN):
                out.append(tok)
                break
    return out


def load_denylist(path: Path) -> list[Rule] | None:
    """读私有词表；文件不存在返回 None。写错的正则跳过并提示。"""
    if not path.is_file():
        return None
    rules = []
    for i, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            rules.append(Rule(f"denylist:{i}", re.compile(line, re.I)))
        except re.error as e:
            print(f"precommit-scan: 私有词表第 {i} 行正则无效，已跳过（{e}）", file=sys.stderr)
    return rules


def mask(s: str, keep: int = 4) -> str:
    s = s.strip()
    return f"{s[:keep]}…({len(s)})" if len(s) > keep else f"{s[:1]}…({len(s)})"


@dataclass
class Hit:
    path: str
    lineno: int
    rule: str
    text: str
    block: bool


def scan_line(path: str, lineno: int, line: str, rules: list[Rule]) -> list[Hit]:
    if ALLOW_RE.search(line):
        return []
    hits = []
    for r in rules:
        m = r.regex.search(line)
        if m:
            hits.append(Hit(path, lineno, r.name, m.group(0), r.block))
    for tok in high_entropy_tokens(line):
        hits.append(Hit(path, lineno, "high-entropy-string", tok, True))
    return hits


def skip_path(path: str) -> bool:
    name = os.path.basename(path)
    return name in SKIP_NAMES or path.lower().endswith(SKIP_SUFFIXES)


def git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True, encoding="utf-8", errors="replace").stdout


def staged_added_lines(cwd: str | None = None):
    """从 `git diff --cached -U0` 解析出 (文件, 新行号, 内容)。"""
    diff = git("diff", "--cached", "-U0", "--no-color", "--no-ext-diff",
               "--diff-filter=ACMR", cwd=cwd)
    path, lineno = None, 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            p = line[4:]
            path = p[2:] if p.startswith("b/") else None
            continue
        if line.startswith("@@"):
            m = re.match(r"@@ -\S+ \+(\d+)(?:,\d+)? @@", line)
            lineno = int(m.group(1)) if m else 0
            continue
        if path is None:
            continue
        if line.startswith("+"):
            yield path, lineno, line[1:]
            lineno += 1


def staged_paths(cwd: str | None = None) -> list[str]:
    out = git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z", cwd=cwd)
    return [p for p in out.split("\0") if p]


def all_file_lines(cwd: str | None = None):
    top = git("rev-parse", "--show-toplevel", cwd=cwd).strip()
    for path in git("ls-files", "-z", cwd=cwd).split("\0"):
        if not path or skip_path(path):
            continue
        full = Path(top) / path
        if not full.is_file() or full.is_symlink():
            continue
        data = full.read_bytes()
        if b"\0" in data[:8192]:
            continue  # 二进制
        for i, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            yield path, i, line


def run(all_files: bool, denylist_path: Path, cwd: str | None = None, out=sys.stdout) -> int:
    rules = list(PUBLIC_RULES)
    deny = load_denylist(denylist_path)
    if deny is None:
        print(f"precommit-scan: 私有词表不存在（{denylist_path}），只跑通用规则", file=sys.stderr)
    else:
        rules += deny

    hits: list[Hit] = []
    paths = git("ls-files", "-z", cwd=cwd).split("\0") if all_files else staged_paths(cwd)
    for p in paths:
        if os.path.basename(p) in FORBIDDEN_FILENAMES:
            hits.append(Hit(p, 0, "forbidden-file", os.path.basename(p), True))

    source = all_file_lines(cwd) if all_files else staged_added_lines(cwd)
    for path, lineno, line in source:
        if skip_path(path):
            continue
        hits.extend(scan_line(path, lineno, line, rules))

    blocking = [h for h in hits if h.block]
    warnings = [h for h in hits if not h.block]
    for h in blocking:
        print(f"BLOCK  {h.path}:{h.lineno}  [{h.rule}]  {mask(h.text)}", file=out)
    for h in warnings:
        print(f"WARN   {h.path}:{h.lineno}  [{h.rule}]  {mask(h.text)}", file=out)

    if blocking:
        print(
            f"\nprecommit-scan: {len(blocking)} 处命中，提交已阻止。\n"
            "  - 把私密内容改成环境变量 / 占位符，或挪进私有 skill 目录\n"
            "  - 确认是误报：在该行行尾加 `# precommit: allow`\n"
            "  - 整体跳过：git commit --no-verify（慎用，会跳过全部检查）",
            file=out,
        )
        return 1
    if warnings:
        print(f"\nprecommit-scan: {len(warnings)} 处告警（不阻止提交），请确认不是真实地址。", file=out)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="提交前扫描凭据和私密内容")
    ap.add_argument("--all-files", action="store_true", help="扫描所有受跟踪文件，而不只是暂存区新增行")
    ap.add_argument("--denylist", type=Path, default=None,
                    help=f"私有词表路径（默认 ${DENYLIST_ENV} 或 {DEFAULT_DENYLIST}）")
    args = ap.parse_args(argv)
    path = args.denylist or Path(os.environ.get(DENYLIST_ENV) or DEFAULT_DENYLIST).expanduser()
    try:
        return run(args.all_files, path)
    except subprocess.CalledProcessError as e:
        print(f"precommit-scan: git 调用失败：{e.stderr.strip() if e.stderr else e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
