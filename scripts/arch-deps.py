#!/usr/bin/env python3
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

"""closecrab 包内的 import 依赖分析 ＋ 分层校验。

只用标准库（ast），不 import 被分析的代码，所以不用装依赖、不会有副作用。
设计与分层规则见 docs/architecture.md。

每条依赖按写法分三种：
  top   模块顶层 import（含顶层 try/if 里的）—— 加载本模块就会加载对方，循环会真的炸
  lazy  函数体里的 import —— 用到才加载，常被拿来绕循环
  type  `if TYPE_CHECKING:` 里的 —— 运行时不加载

用法：
  python3 scripts/arch-deps.py                   # 包级依赖矩阵 ＋ 循环 ＋ 分层违规（默认全部）
  python3 scripts/arch-deps.py packages          # 只看包级矩阵
  python3 scripts/arch-deps.py modules [前缀]    # 模块级依赖边（可按模块名前缀过滤）
  python3 scripts/arch-deps.py cycles            # 模块级强连通分量（top 边 / 全部边各一份）
  python3 scripts/arch-deps.py layers [--strict] # 按目标分层校验，列违规；--strict 有违规退 1
      [--baseline F]                             # 只报不在基线文件 F 里的新违规（接 CI 用）
      [--write-baseline F]                       # 把当前违规写成基线
  python3 scripts/arch-deps.py consumers 目录... # 列出仓库外 / 其他目录里 import closecrab 的地方
  python3 scripts/arch-deps.py check-imports [目录/文件...]
                                                 # 静态核对每条 import（含 lazy）和「模块.属性」都指得到；
                                                 # 额外给的目录（tests scripts skills …）只核对其中 import closecrab 的行。搬家每批必跑

  --planned 文件   先按搬迁表（每行「旧模块<TAB>新模块」，# 开头是注释）把现有模块改名再分析，
                   用来在搬家前预演目标结构的违规。搬完之后不再需要这个参数。
  --root 目录      仓库根（默认是本脚本的上一级）
  --json           机器可读输出（layers / cycles / modules）

退出码：0 正常；layers --strict 有违规（不在分层表里的模块只列出、不算）/ check-imports 有指不到的时 1；参数错 2。
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

PKG = "closecrab"

# ── 目标分层（docs/architecture.md 第二节）──────────────────────────────
# 数字越小越底层。上层可以依赖下层，同层之间按 SAME_LAYER_OK 决定，下层依赖上层算违规。
# 键是包名前缀（最长匹配）。没列到的模块归到 "?"，会单独报出来。
LAYERS: dict[str, int] = {
    f"{PKG}.constants": 0,
    f"{PKG}.infra": 0,          # 外部服务接入：Firestore 配置 / 密钥 / GCP 环境 / 登记 / 收件箱 / 会话索引
    f"{PKG}.core": 1,           # 领域模型与纯逻辑：消息类型、会话、步骤、标签、权限、口令匹配
    f"{PKG}.ui": 2,             # A2UI 卡片
    f"{PKG}.speech": 2,         # STT / TTS 引擎与配置
    f"{PKG}.workers": 3,        # CLI worker
    f"{PKG}.livekit": 3,        # LiveKit 传输：连房间、出声、App 身份、房间登记（不含业务）
    f"{PKG}.playback": 4,       # 说话：分批、合成、说话队列、统一播放器、重播缓存
    f"{PKG}.app": 5,            # App 专用功能：聊天影子、文件、引用、表情、卡片推送、状态、本地播放同步
    f"{PKG}.bot": 6,            # BotCore ＋ 说话门面 BotVoiceClient ＋ system prompt
    f"{PKG}.channels": 7,       # 平台适配：host / app / discord / dingtalk / web（＋待归档的语音通道）
    f"{PKG}.main": 8,           # 装配
    f"{PKG}.system_prompt": 8,  # 拼 system prompt（从 main.py 拆出来；要读各通道的风格文件，所以在装配层）
    f"{PKG}.__main__": 8,
    f"{PKG}": 8,                # 包本身的 __init__
}
# 同层之间允许的方向（a 前缀 → b 前缀）。不在表里的同层依赖算违规；同一个包内部随意。
SAME_LAYER_OK: set[tuple[str, str]] = {
    (f"{PKG}.constants", f"{PKG}.infra.gcp_env"),   # constants 顶层用 gcp_env 解析项目 / 库名
    (f"{PKG}.infra", f"{PKG}.constants"),
    (f"{PKG}.__main__", f"{PKG}.main"),
    (f"{PKG}.main", f"{PKG}.system_prompt"),   # main 启动时拼 system prompt（从 main 拆出来的同层文件）
}


def _match(mod: str, prefix: str) -> bool:
    return mod == prefix or mod.startswith(prefix + ".")
# 明确禁止、哪怕层级上允许的依赖（a 前缀 → b 前缀）
FORBIDDEN: list[tuple[str, str, str]] = [
    (f"{PKG}.workers", f"{PKG}.livekit", "worker 只管 CLI，不碰语音 / App"),
    (f"{PKG}.livekit", f"{PKG}.workers", "传输层不碰 worker"),
    (f"{PKG}.playback", f"{PKG}.workers", "播放不碰 worker"),
    (f"{PKG}.app", f"{PKG}.workers", "App 功能不碰 worker"),
]


# ── 解析 ──────────────────────────────────────────────────────────────

def module_name(path: Path, root: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve(cur: str, is_pkg: bool, level: int, mod: str | None) -> str:
    if level == 0:
        return mod or ""
    base = cur.split(".") if is_pkg else cur.split(".")[:-1]
    if level > 1:
        base = base[: len(base) - (level - 1)]
    return ".".join(base + ([mod] if mod else []))


class _Collector(ast.NodeVisitor):
    def __init__(self, cur: str, is_pkg: bool):
        self.cur, self.is_pkg = cur, is_pkg
        self.depth = 0          # 函数嵌套深度
        self.tc = 0             # TYPE_CHECKING 块嵌套
        self.out: list[tuple[str, str, int, list[str]]] = []  # (target, kind, lineno, names)

    def _kind(self) -> str:
        if self.tc:
            return "type"
        return "lazy" if self.depth else "top"

    def visit_FunctionDef(self, node):
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef

    def visit_If(self, node):
        t = node.test
        is_tc = (isinstance(t, ast.Name) and t.id == "TYPE_CHECKING") or (
            isinstance(t, ast.Attribute) and t.attr == "TYPE_CHECKING")
        if is_tc:
            self.tc += 1
            for n in node.body:
                self.visit(n)
            self.tc -= 1
            for n in node.orelse:
                self.visit(n)
        else:
            self.generic_visit(node)

    def visit_Import(self, node):
        for a in node.names:
            self.out.append((a.name, self._kind(), node.lineno, []))

    def visit_ImportFrom(self, node):
        base = _resolve(self.cur, self.is_pkg, node.level, node.module)
        names = [a.name for a in node.names]
        self.out.append((base, self._kind(), node.lineno, names))


def _top_symbols(tree) -> list[tuple[int, int, list[str]]]:
    """顶层语句的 (起行, 止行, 定义的名字)。用来把一行代码归到它所在的顶层符号。"""
    out = []
    for st in tree.body:
        names = []
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [st.name]
        elif isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tgts = st.targets if isinstance(st, ast.Assign) else [st.target]
            for t in tgts:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        names.append(n.id)
        out.append((st.lineno, getattr(st, "end_lineno", st.lineno), names))
    return out


def _sym_at(spans, line: int) -> str:
    for a, b, names in spans:
        if a <= line <= b:
            return names[0] if names else ""
    return ""


def _kind_at(tree, line: int) -> str:
    """一行是否在函数体里（粗判：落在任意 def 的行范围内）。"""
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            if n.lineno < line <= getattr(n, "end_lineno", n.lineno):
                return "lazy"
    return "top"


def scan(root: Path) -> tuple[dict[str, Path], list[dict]]:
    """返回 (模块名 → 路径, 边列表)。边只保留指向 closecrab 内部模块的。

    每条边带 src_sym（import 所在的顶层符号）、dst_sym（用到对方的哪个名字，能看出来时）：
    搬迁表里写了 `旧模块:符号` 的行时，按符号把边分到拆出来的新文件上（见 load_moves）。
    另外生成「模块内部」边（顶层符号之间互相引用，src == dst），只在拆文件预演时有意义。
    """
    files = {module_name(p, root): p for p in sorted((root / PKG).rglob("*.py"))}
    mods = set(files)
    edges = []
    for cur, path in files.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError as e:
            print(f"[warn] 解析失败 {path}: {e}", file=sys.stderr)
            continue
        spans = _top_symbols(tree)
        c = _Collector(cur, path.name == "__init__.py")
        c.visit(tree)
        aliases: dict[str, str] = {}      # 本文件里指向 closecrab 模块的别名 → 模块
        for target, kind, line, names in c.out:
            if not (target == PKG or target.startswith(PKG + ".")):
                continue
            src_sym = _sym_at(spans, line)
            # `from closecrab.voice import player` → 指向子模块 closecrab.voice.player
            sub = [n for n in names if f"{target}.{n}" in mods]
            for n in sub:
                aliases[n] = f"{target}.{n}"
                if f"{target}.{n}" != cur:
                    edges.append({"src": cur, "dst": f"{target}.{n}", "kind": kind, "line": line,
                                  "src_sym": src_sym, "dst_sym": ""})
            rest = [n for n in names if n not in sub]
            if rest or not names:
                t = target
                while t and t not in mods:
                    t = t.rsplit(".", 1)[0] if "." in t else ""
                if t and t != cur:
                    for n in (rest or [""]):
                        edges.append({"src": cur, "dst": t, "kind": kind, "line": line,
                                      "src_sym": src_sym, "dst_sym": n if n != "*" else ""})
        # 别名上的属性访问：`livekit_out.publish_reply_text(...)` → dst_sym
        for n in ast.walk(tree):
            if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                    and n.value.id in aliases and aliases[n.value.id] != cur):
                edges.append({"src": cur, "dst": aliases[n.value.id], "kind": _kind_at(tree, n.lineno),
                              "line": n.lineno, "src_sym": _sym_at(spans, n.lineno),
                              "dst_sym": n.attr, "attr": True})
        # 模块内部：顶层符号之间的引用
        # log / _log 拆文件后每个新文件各有一份（同一个 logger 名），不算依赖
        top_names = {nm for _, _, names in spans for nm in names} - {"log", "_log"}
        for a, b, names in spans:
            if not names:
                continue
            seen = set()
            for st in tree.body:
                if st.lineno == a:
                    for n in ast.walk(st):
                        if isinstance(n, ast.Name) and n.id in top_names and n.id not in names:
                            if n.id in seen:
                                continue
                            seen.add(n.id)
                            edges.append({"src": cur, "dst": cur, "kind": _kind_at(tree, n.lineno),
                                          "line": n.lineno, "src_sym": names[0], "dst_sym": n.id,
                                          "intra": True})
                    break
    return files, edges


def load_moves(path: Path) -> dict[str, str]:
    moves = {}
    for ln in path.read_text(encoding="utf-8").splitlines():
        ln = ln.split("#", 1)[0].strip()
        if not ln:
            continue
        parts = ln.split("\t") if "\t" in ln else ln.split()
        if len(parts) < 2:
            continue
        old, new = parts[0].strip(), parts[1].strip()
        moves[old] = old if new == "=" else new
    return moves


def apply_moves(files, edges, moves):
    """按搬迁表改名。`旧模块:符号` 的行优先（拆文件），其次整模块的行。表里漏掉的模块报出来。"""
    missing = sorted(m for m in files if m not in moves)
    for m in missing:
        print(f"[warn] 搬迁表里没有 {m}（按不动处理）", file=sys.stderr)

    def ren(mod: str, sym: str) -> str:
        if sym and f"{mod}:{sym}" in moves:
            return moves[f"{mod}:{sym}"]
        return moves.get(mod, mod)

    files2 = {}
    for m, p in files.items():
        files2[moves.get(m, m)] = p
    for k, v in moves.items():
        if ":" in k:
            files2.setdefault(v, files.get(k.split(":", 1)[0]))
    edges2, seen = [], set()
    for e in edges:
        s, d = ren(e["src"], e.get("src_sym", "")), ren(e["dst"], e.get("dst_sym", ""))
        if s == d:
            continue
        key = (s, d, e["kind"], e["line"])
        if key in seen:
            continue
        seen.add(key)
        edges2.append({**e, "src": s, "dst": d})
    return files2, edges2


# ── 分析 ──────────────────────────────────────────────────────────────

def package_of(mod: str) -> str:
    parts = mod.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else mod


def layer_key(mod: str) -> str | None:
    best = None
    for k in LAYERS:
        if k == PKG and mod != PKG:      # 包本身那一项只认 closecrab/__init__.py
            continue
        if mod == k or mod.startswith(k + "."):
            if best is None or len(k) > len(best):
                best = k
    return best


def sccs(nodes, adj):
    """Tarjan，返回大小 > 1 的强连通分量。"""
    idx, low, on, st, out = {}, {}, set(), [], []
    counter = [0]
    sys.setrecursionlimit(10000)

    def strong(v):
        idx[v] = low[v] = counter[0]
        counter[0] += 1
        st.append(v)
        on.add(v)
        for w in adj.get(v, ()):
            if w not in idx:
                strong(w)
                low[v] = min(low[v], low[w])
            elif w in on:
                low[v] = min(low[v], idx[w])
        if low[v] == idx[v]:
            comp = []
            while True:
                w = st.pop()
                on.discard(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                out.append(sorted(comp))

    for v in sorted(nodes):
        if v not in idx:
            strong(v)
    return sorted(out, key=lambda c: (-len(c), c))


def layer_violations(edges):
    viol = []
    for e in edges:
        sk, dk = layer_key(e["src"]), layer_key(e["dst"])
        if sk is None or dk is None:
            continue                      # 由 unlayered() 单独列

        if e["kind"] == "type":
            continue
        reason = None
        if sk == dk:
            pass
        elif LAYERS[dk] > LAYERS[sk]:
            reason = f"下层依赖上层（{sk}[{LAYERS[sk]}] → {dk}[{LAYERS[dk]}]）"
        elif LAYERS[dk] == LAYERS[sk] and not any(
                _match(e["src"], a) and _match(e["dst"], b) for a, b in SAME_LAYER_OK):
            reason = f"同层互相依赖未登记（{sk} → {dk}）"
        for a, b, why in FORBIDDEN:
            if _match(e["src"], a) and _match(e["dst"], b):
                reason = f"禁止：{why}"
        if reason:
            viol.append({**e, "why": reason, "src_layer": sk, "dst_layer": dk})
    return viol


def unlayered(files) -> list[str]:
    return sorted(m for m in files if layer_key(m) is None)


# ── 输出 ──────────────────────────────────────────────────────────────

def cmd_packages(files, edges):
    cnt = defaultdict(lambda: defaultdict(int))
    for e in edges:
        sp, dp = package_of(e["src"]), package_of(e["dst"])
        if sp != dp:
            cnt[(sp, dp)][e["kind"]] += 1
    print("## 包级依赖（src → dst：top/lazy/type 条数）")
    for (sp, dp), k in sorted(cnt.items()):
        print(f"  {sp:28s} → {dp:28s} top={k['top']:<3d} lazy={k['lazy']:<3d} type={k['type']}")
    pk = {package_of(m) for m in files}
    adj = defaultdict(set)
    for (sp, dp), k in cnt.items():
        if k["top"] or k["lazy"]:
            adj[sp].add(dp)
    comps = sccs(pk, adj)
    print("\n## 包级循环（top＋lazy）")
    for c in comps:
        print("  " + " ⇄ ".join(c))
    if not comps:
        print("  （无）")


def cmd_modules(files, edges, prefix, as_json):
    sel = [e for e in edges if not prefix or e["src"].startswith(prefix)]
    if as_json:
        print(json.dumps(sel, ensure_ascii=False, indent=1))
        return
    for e in sorted(sel, key=lambda e: (e["src"], e["dst"], e["line"])):
        print(f"  {e['src']} → {e['dst']}  [{e['kind']}] L{e['line']}")


def cmd_cycles(files, edges, as_json):
    res = {}
    for label, kinds in (("top", {"top"}), ("top+lazy", {"top", "lazy"})):
        adj = defaultdict(set)
        for e in edges:
            if e["kind"] in kinds:
                adj[e["src"]].add(e["dst"])
        res[label] = sccs(files, adj)
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return
    for label, comps in res.items():
        print(f"## 模块级循环（只算 {label} 边）：{len(comps)} 组")
        for c in comps:
            short = [m.removeprefix(PKG + ".") for m in c]
            print(f"  [{len(c)}] " + ", ".join(short))
        if not comps:
            print("  （无）")


def _edge_key(v) -> str:
    return f"{v['src']} -> {v['dst']}"


def cmd_layers(files, edges, as_json, strict, baseline=None, write_baseline=None):
    viol = layer_violations(edges)
    loose = unlayered(files)
    if write_baseline:
        keys = sorted({_edge_key(v) for v in viol})
        Path(write_baseline).write_text(
            "# arch-deps.py 分层违规基线：这些是已知违规（各有整改计划，见 docs/architecture.md），\n"
            "# layers --baseline 只报不在这里的新违规。整改掉一条就删一行。\n" + "\n".join(keys) + "\n",
            encoding="utf-8")
        print(f"已写基线 {write_baseline}：{len(keys)} 条（模块对）", file=sys.stderr)
    if baseline:
        known = {ln.strip() for ln in Path(baseline).read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.startswith("#")}
        total = len(viol)
        viol = [v for v in viol if _edge_key(v) not in known]
        if not as_json:
            print(f"（基线 {baseline} 挡掉 {total - len(viol)} 条已知违规）")
    if as_json:
        print(json.dumps({"violations": viol, "unlayered": loose}, ensure_ascii=False, indent=1))
    else:
        if loose:
            print(f"## 不在分层表里的模块：{len(loose)} 个（它们的依赖不参与校验；搬家前用 --planned 预演）")
            for m in loose:
                print(f"  {m}")
            print()
        print(f"## 分层违规：{len(viol)} 条（type 边不算）")
        by = defaultdict(list)
        for v in viol:
            by[v["why"]].append(v)
        for why in sorted(by):
            print(f"\n### {why}")
            for v in sorted(by[why], key=lambda v: (v["src"], v["dst"])):
                print(f"  {v['src']} → {v['dst']}  [{v['kind']}] L{v['line']}")
    return 1 if (strict and viol) else 0   # 不在分层表里的模块（如兼容壳）只列出、不算失败


_STR_RE = re.compile(r"""closecrab\.[a-z_]+(?:\.[a-z_0-9]+)*""")


def cmd_consumers(dirs):
    """列出目录里引用 closecrab 模块的位置：import 语句 ＋ 字符串里的模块路径（python -m / importlib / mock.patch）。"""
    for d in dirs:
        base = Path(d).expanduser()
        if not base.exists():
            print(f"[skip] {d} 不存在")
            continue
        paths = [base] if base.is_file() else [
            p for p in base.rglob("*") if p.is_file() and p.suffix in
            {".py", ".sh", ".md", ".service", ".toml", ".yaml", ".yml", ".json", ".txt", ""}
            and ".git" not in p.parts and "node_modules" not in p.parts]
        for p in sorted(paths):
            try:
                text = p.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for i, ln in enumerate(text.splitlines(), 1):
                if "closecrab." in ln or re.search(r"\bfrom closecrab\b|\bimport closecrab\b", ln):
                    hits = sorted(set(_STR_RE.findall(ln))) or ["closecrab"]
                    print(f"{p}:{i}: {', '.join(hits)}")


def _defined_names(tree) -> tuple[set[str], bool]:
    """模块顶层能被 import 到的名字（def / class / 赋值 / import / for / with / try 里的），以及有没有模块级 __getattr__。"""
    names: set[str] = set()
    dyn = False

    def take(nodes):
        nonlocal dyn
        for st in nodes:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(st.name)
                dyn = dyn or st.name == "__getattr__"
            elif isinstance(st, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.For, ast.With)):
                tgts = (st.targets if isinstance(st, ast.Assign) else
                        [st.target] if not isinstance(st, ast.With) else
                        [i.optional_vars for i in st.items if i.optional_vars])
                for t in tgts:
                    for n in ast.walk(t):
                        if isinstance(n, ast.Name):
                            names.add(n.id)
                if isinstance(st, (ast.For, ast.With)):
                    take(st.body)
            elif isinstance(st, (ast.Import, ast.ImportFrom)):
                for a in st.names:
                    if a.name == "*":
                        dyn = True           # 星号导入：不追，放过
                    else:
                        names.add((a.asname or a.name).split(".")[0])
            elif isinstance(st, ast.If):
                take(st.body)
                take(st.orelse)
            elif isinstance(st, ast.Try):
                take(st.body)
                for h in st.handlers:
                    take(h.body)
                take(st.orelse)
                take(st.finalbody)
    take(tree.body)
    return names, dyn


def cmd_check_imports(root: Path, extra: list[str] | None = None) -> int:
    """静态核对包内每一条 import（含函数里的 lazy import）和「模块别名.属性」都指得到东西。

    测试覆盖不到的 lazy import 在搬家后最容易悄悄断 —— 只在那条路第一次跑到时 ImportError。
    这里不执行代码：目标模块要存在，import 的名字要是目标的子模块或顶层定义的名字。
    """
    files = {module_name(p, root): p for p in sorted((root / PKG).rglob("*.py"))}
    trees, defs = {}, {}
    for m, p in files.items():
        try:
            trees[m] = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        except SyntaxError as e:
            print(f"[warn] 解析失败 {p}: {e}", file=sys.stderr)
            continue
        defs[m] = _defined_names(trees[m])
    # 包外的调用方（tests/、scripts/、skills/ …）：只核对它们 import closecrab 的那几行
    ext_files: dict[str, Path] = {}
    for d in extra or []:
        base = Path(d).expanduser()
        cand = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for p in cand:
            if ".git" in p.parts or p.suffix != ".py":
                continue
            try:
                t = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
            except (SyntaxError, UnicodeDecodeError) as e:
                print(f"[warn] 解析失败 {p}: {e}", file=sys.stderr)
                continue
            key = f"<ext>{p}"
            trees[key], ext_files[key] = t, p
    bad = []

    def own_nodes(scope):
        """scope 自己这一层的节点（不进嵌套函数 / 类）。"""
        stack = list(ast.iter_child_nodes(scope))
        while stack:
            n = stack.pop()
            yield n
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                stack.extend(ast.iter_child_nodes(n))

    for cur, tree in trees.items():
        is_pkg = cur in files and files[cur].name == "__init__.py"
        mod_aliases: dict[str, str] = {}
        scopes = [tree] + [n for n in ast.walk(tree)
                           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for scope in scopes:
            aliases = dict(mod_aliases) if scope is not tree else {}
            rebound = set()
            nodes = list(own_nodes(scope))
            for n in nodes:
                if isinstance(n, ast.ImportFrom):
                    base = _resolve(cur, is_pkg, n.level, n.module)
                    if not (base == PKG or base.startswith(PKG + ".")):
                        continue
                    if base not in files:
                        bad.append((cur, n.lineno, f"模块不存在：{base}"))
                        continue
                    names, dyn = defs.get(base, (set(), True))
                    for al in n.names:
                        sub = f"{base}.{al.name}"
                        if sub in files:
                            aliases[al.asname or al.name] = sub
                        elif al.name != "*" and al.name not in names and not dyn:
                            bad.append((cur, n.lineno, f"{base} 里没有 {al.name}"))
                elif isinstance(n, ast.Import):
                    for al in n.names:
                        if al.name.startswith(PKG + ".") and al.name not in files:
                            bad.append((cur, n.lineno, f"模块不存在：{al.name}"))
                        elif al.asname and al.name in files:
                            aliases[al.asname] = al.name
                elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    rebound.add(n.id)          # 同一层里别名又被赋成别的东西：不追
            if scope is tree:
                mod_aliases = {k: v for k, v in aliases.items() if k not in rebound}
                aliases = mod_aliases
            for n in nodes:
                if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                        and n.value.id in aliases and n.value.id not in rebound
                        and isinstance(n.ctx, ast.Load)):
                    tgt = aliases[n.value.id]
                    names, dyn = defs.get(tgt, (set(), True))
                    if (n.attr not in names and f"{tgt}.{n.attr}" not in files and not dyn
                            and not n.attr.startswith("__")):
                        bad.append((cur, n.lineno, f"{tgt} 里没有 {n.attr}（{n.value.id}.{n.attr}）"))
    def where(cur):
        p = files.get(cur) or ext_files[cur]
        try:
            return p.resolve().relative_to(root)
        except ValueError:
            return p
    for cur, line, why in sorted(set(bad)):
        print(f"  {where(cur)}:{line}: {why}")
    print(f"## import 核对：{len(set(bad))} 处指不到", file=sys.stderr)
    return 1 if bad else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="all",
                    choices=["all", "packages", "modules", "cycles", "layers", "consumers", "check-imports"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    ap.add_argument("--planned")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--baseline", help="已知违规清单，只报新违规")
    ap.add_argument("--write-baseline", help="把当前违规写成基线文件")
    a = ap.parse_args(argv)

    if a.cmd == "consumers":
        if not a.args:
            ap.error("consumers 需要至少一个目录")
        cmd_consumers(a.args)
        return 0

    root = Path(a.root).resolve()
    if a.cmd == "check-imports":
        return cmd_check_imports(root, a.args)
    files, edges = scan(root)
    if a.planned:
        files, edges = apply_moves(files, edges, load_moves(Path(a.planned)))
    else:
        edges = [e for e in edges if not e.get("intra") and not e.get("attr")]
    # 同一行同一对模块只留一条（import 一行带多个名字时会拆出多条）
    uniq, seen = [], set()
    for e in edges:
        k = (e["src"], e["dst"], e["kind"], e["line"])
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    edges = uniq

    if a.cmd == "packages":
        cmd_packages(files, edges)
    elif a.cmd == "modules":
        cmd_modules(files, edges, a.args[0] if a.args else "", a.json)
    elif a.cmd == "cycles":
        cmd_cycles(files, edges, a.json)
    elif a.cmd == "layers":
        return cmd_layers(files, edges, a.json, a.strict, a.baseline, a.write_baseline)
    else:
        cmd_packages(files, edges)
        print()
        cmd_cycles(files, edges, False)
        print()
        return cmd_layers(files, edges, False, a.strict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
