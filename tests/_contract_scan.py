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

"""静态扫描：服务端代码里**实际**注册 / 发出的 App 跨端接口（契约对拍用）。

不 import 任何业务模块，只读源码（ast）。找的是 LiveKit SDK 的几个「出入口」调用：

| 调用 | 接口种类 | 方向 |
|---|---|---|
| `register_rpc_method(name, fn)` | rpc | app_to_server |
| `perform_rpc(method=…)` | rpc | server_to_app |
| `register_text_stream_handler(topic, …)` | text_stream | app_to_server |
| `register_byte_stream_handler(topic, …)` | byte_stream | app_to_server |
| `publish_data(…, topic=…)` | data | server_to_app |
| `send_text(…, topic=…)` / `stream_text(…, topic=…)` | text_stream | server_to_app |
| `stream_bytes(…, topic=…)` / `send_file(…, topic=…)` | byte_stream | server_to_app |
| `set_attributes({键: …})` | attribute | server_to_app |

名字多半不是字面量（模块常量、跨模块 import、`for name, fn in ((A, f), (B, g))`、
`_RPC_PREFIX + name`、函数参数），所以带一个小求值器：能静态算出来的都算出来，
**算不出来的单独报出来**（`Finding.unresolved`）—— 契约测试把它当失败，逼着新代码写成扫得到的样子，
而不是悄悄漏掉一个接口。

用法：`python3 tests/_contract_scan.py` 打印扫描结果。不是测试文件（不以 test_ 开头）。
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_ROOT = REPO_ROOT / "closecrab"

#: 不扫的文件：不属于 App 契约的 LiveKit 用法（浏览器语音 / Zello / 数字人 —— 正在归档），
#: 或者是本扫描器自己。文件不存在也无妨。
EXCLUDE = {
    "tests/_contract_scan.py",
    "closecrab/voice/livekit_io.py",          # 浏览器 /voice 通话（语音助手 agent 的 lk.agent.state 在独立仓库）
    "closecrab/voice/zello_voice_sidecar.py",
    "closecrab/voice/avatar_link.py",
    "closecrab/voice/avatar_policy.py",
}

# 调用名 → (种类, 方向, 名字从哪取：("arg", i) / ("kw", name) / ("dictkeys", i))
SINKS = {
    "register_rpc_method": ("rpc", "app_to_server", (("arg", 0), ("kw", "method_name"))),
    "perform_rpc": ("rpc", "server_to_app", (("kw", "method"), ("arg", 1))),
    "register_text_stream_handler": ("text_stream", "app_to_server", (("arg", 0), ("kw", "topic"))),
    "register_byte_stream_handler": ("byte_stream", "app_to_server", (("arg", 0), ("kw", "topic"))),
    "publish_data": ("data", "server_to_app", (("kw", "topic"),)),
    "send_text": ("text_stream", "server_to_app", (("kw", "topic"),)),
    "stream_text": ("text_stream", "server_to_app", (("kw", "topic"),)),
    "stream_bytes": ("byte_stream", "server_to_app", (("kw", "topic"),)),
    "send_file": ("byte_stream", "server_to_app", (("kw", "topic"),)),
    "set_attributes": ("attribute", "server_to_app", (("dictkeys", 0),)),
}
#: 这几个名字在别处也有人用（飞书 send_text 等）：只有带了 topic 关键字才算 LiveKit 调用。
NEED_TOPIC_KW = {"publish_data", "send_text", "stream_text", "stream_bytes", "send_file"}


class Unresolved(Exception):
    pass


@dataclass
class Finding:
    kind: str
    direction: str
    names: frozenset
    where: str                      # "closecrab/x.py:123"
    unresolved: str = ""            # 非空 ＝ 算不出来，原因


@dataclass
class _Mod:
    path: Path
    rel: str
    modname: str
    tree: ast.Module
    consts: dict = field(default_factory=dict)      # NAME → [expr]
    imports: dict = field(default_factory=dict)     # alias → (modname, attr or None)
    parents: dict = field(default_factory=dict)     # node → parent


class Scanner:
    def __init__(self, root: Path = PKG_ROOT):
        self.root = root
        self.mods: dict = {}
        for p in sorted(root.rglob("*.py")):
            rel = p.relative_to(REPO_ROOT).as_posix()
            parts = list(p.relative_to(REPO_ROOT).with_suffix("").parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            modname = ".".join(parts)
            try:
                tree = ast.parse(p.read_text(encoding="utf-8"), filename=rel)
            except SyntaxError:
                continue
            m = _Mod(p, rel, modname, tree)
            self._index(m, is_pkg=p.name == "__init__.py")
            self.mods[modname] = m

    # ── 索引 ─────────────────────────────────────────────────────────────
    def _index(self, m: _Mod, is_pkg: bool) -> None:
        for node in ast.walk(m.tree):
            for ch in ast.iter_child_nodes(node):
                m.parents[ch] = node
        pkg = m.modname if is_pkg else m.modname.rpartition(".")[0]
        for node in m.tree.body:
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        m.consts.setdefault(t.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                m.consts.setdefault(node.target.id, []).append(node.value)
        for node in ast.walk(m.tree):
            if isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    up = pkg.split(".")
                    if node.level > 1:
                        up = up[: len(up) - (node.level - 1)]
                    base = ".".join([*up, base] if base else up)
                for a in node.names:
                    m.imports[a.asname or a.name] = (base, a.name)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    m.imports[a.asname or a.name.split(".")[0]] = (a.name if a.asname else a.name.split(".")[0], None)

    def _enclosing_funcs(self, m: _Mod, node) -> list:
        out = []
        cur = m.parents.get(node)
        while cur is not None:
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                out.append(cur)
            cur = m.parents.get(cur)
        return out

    def _module_of(self, modname: str) -> Optional[_Mod]:
        return self.mods.get(modname)

    # ── 求值 ─────────────────────────────────────────────────────────────
    def eval(self, m: _Mod, node, at, depth: int = 0) -> set:
        """node 求值成字符串集合；at ＝ node 所在位置（找外层函数用）。算不出来抛 Unresolved。"""
        if depth > 12:
            raise Unresolved("求值太深")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.JoinedStr):
            parts = [""]
            for v in node.values:
                if isinstance(v, ast.Constant):
                    parts = [p + str(v.value) for p in parts]
                elif isinstance(v, ast.FormattedValue):
                    vals = self.eval(m, v.value, at, depth + 1)
                    parts = [p + x for p in parts for x in vals]
                else:
                    raise Unresolved("f-string")
            return set(parts)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self.eval(m, node.left, at, depth + 1)
            right = self.eval(m, node.right, at, depth + 1)
            return {a + b for a in left for b in right}
        if isinstance(node, ast.Name):
            return self._eval_name(m, node.id, at, depth)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            alias = node.value.id
            target = self._resolve_module_alias(m, alias)
            if target is not None:
                return self._eval_const(target, node.attr, depth)
            raise Unresolved(f"{alias}.{node.attr}")
        raise Unresolved(ast.dump(node)[:80])

    def _resolve_module_alias(self, m: _Mod, alias: str) -> Optional[_Mod]:
        imp = m.imports.get(alias)
        if imp is None:
            return None
        base, attr = imp
        if attr is None:
            return self._module_of(base)
        sub = self._module_of(f"{base}.{attr}")
        return sub

    def _eval_const(self, m: _Mod, name: str, depth: int) -> set:
        if name in m.consts:
            out = set()
            for expr in m.consts[name]:
                out |= self.eval(m, expr, expr, depth + 1)
            return out
        if name in m.imports:
            base, attr = m.imports[name]
            if attr is not None:
                tm = self._module_of(base)
                if tm is not None:
                    return self._eval_const(tm, attr, depth + 1)
        raise Unresolved(f"{m.modname}.{name}")

    def _eval_name(self, m: _Mod, name: str, at, depth: int) -> set:
        for fn in self._enclosing_funcs(m, at):
            got = self._eval_in_function(m, fn, name, depth)
            if got is not None:
                return got
        return self._eval_const(m, name, depth)

    def _eval_in_function(self, m: _Mod, fn, name: str, depth: int) -> Optional[set]:
        """名字在这个函数里绑定过就求值（for 目标 / 赋值 / 参数），没绑定返回 None。"""
        found = False
        out: set = set()
        body_nodes = [n for n in ast.walk(fn) if self._owner_func(m, n) is fn]
        for n in body_nodes:
            if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)):
                idx = _target_index(n.target, name)
                if idx is not None:
                    found = True
                    out |= self._eval_iter(m, n.iter, idx, n, depth)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name) and t.id == name:
                        found = True
                        out |= self.eval(m, n.value, n, depth + 1)
            elif (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                  and n.target.id == name and n.value is not None):
                found = True
                out |= self.eval(m, n.value, n, depth + 1)
        if found:
            return out
        args = fn.args
        params = [a.arg for a in (*args.posonlyargs, *args.args)]
        kwonly = [a.arg for a in args.kwonlyargs]
        if name in params or name in kwonly:
            return self._eval_param(m, fn, name, params, depth)
        return None

    def _owner_func(self, m: _Mod, node):
        cur = m.parents.get(node)
        while cur is not None and not isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            cur = m.parents.get(cur)
        return cur

    def _eval_iter(self, m: _Mod, it, idx, at, depth: int) -> set:
        """for 目标的取值：字面量元组 / 列表，`d.items()` / `d.keys()` / `d`（d 是字典）。"""
        if isinstance(it, (ast.Tuple, ast.List, ast.Set)):
            out = set()
            for el in it.elts:
                out |= self._pick(m, el, idx, at, depth)
            return out
        if isinstance(it, ast.Call) and isinstance(it.func, ast.Attribute) and it.func.attr in ("items", "keys"):
            keys = self._dict_keys(m, it.func.value, at, depth)
            if it.func.attr == "keys" or idx == (0,):
                return keys
            raise Unresolved("for 目标取的是 items() 的值")
        if isinstance(it, ast.Name):
            try:
                return self._dict_keys(m, it, at, depth) if idx == () else self._iter_name(m, it, idx, at, depth)
            except Unresolved:
                return self._iter_name(m, it, idx, at, depth)
        raise Unresolved("for 的迭代对象")

    def _iter_name(self, m: _Mod, name_node, idx, at, depth: int) -> set:
        for expr, where in self._assignments(m, name_node.id, at):
            if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
                return self._eval_iter(m, expr, idx, where, depth + 1)
        raise Unresolved(f"迭代 {name_node.id}")

    def _pick(self, m: _Mod, el, idx, at, depth: int) -> set:
        for i in idx:
            if isinstance(el, (ast.Tuple, ast.List)):
                el = el.elts[i]
            else:
                raise Unresolved("for 目标解包")
        return self.eval(m, el, at, depth + 1)

    def _assignments(self, m: _Mod, name: str, at) -> Iterable:
        for fn in self._enclosing_funcs(m, at):
            hits = []
            for n in ast.walk(fn):
                if self._owner_func(m, n) is not fn:
                    continue
                if isinstance(n, ast.Assign):
                    for t in n.targets:
                        if isinstance(t, ast.Name) and t.id == name:
                            hits.append((n.value, n))
                elif (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                      and n.target.id == name and n.value is not None):
                    hits.append((n.value, n))
            if hits:
                return hits
        return [(e, e) for e in m.consts.get(name, [])]

    def _dict_keys(self, m: _Mod, node, at, depth: int) -> set:
        """字典的键集合：字面量 / 推导式 / 本函数里的 `d[k] = …`、`d.update({...})`。"""
        if isinstance(node, ast.Dict):
            out = set()
            for k, v in zip(node.keys, node.values):
                if k is None:                           # {**other}
                    out |= self._dict_keys(m, v, at, depth + 1)
                else:
                    out |= self.eval(m, k, at, depth + 1)
            return out
        if isinstance(node, ast.DictComp):
            out = set()
            for gen in node.generators:
                idx = _target_index(gen.target, node.key.id) if isinstance(node.key, ast.Name) else None
                if idx is None:
                    raise Unresolved("字典推导式的键")
                out |= self._eval_iter(m, gen.iter, idx, at, depth + 1)
            return out
        if isinstance(node, ast.Constant) and node.value is None:
            return set()
        if isinstance(node, ast.BoolOp):
            out = set()
            for v in node.values:
                out |= self._dict_keys(m, v, at, depth + 1)
            return out
        if isinstance(node, ast.IfExp):
            return self._dict_keys(m, node.body, at, depth + 1) | self._dict_keys(m, node.orelse, at, depth + 1)
        if isinstance(node, ast.Call) and not (isinstance(node.func, ast.Name) and node.func.id == "dict"):
            tm, fn = self._resolve_func(m, node.func)
            out = set()
            rets = [r for r in ast.walk(fn) if isinstance(r, ast.Return) and r.value is not None
                    and self._owner_func(tm, r) is fn]
            if not rets:
                raise Unresolved(f"函数 {fn.name} 没有 return")
            for r in rets:
                out |= self._dict_keys(tm, r.value, r, depth + 1)
            return out
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
            out = set()
            for kw in node.keywords:
                if kw.arg is None:
                    out |= self._dict_keys(m, kw.value, at, depth + 1)
                else:
                    out.add(kw.arg)
            if node.args:
                out |= self._dict_keys(m, node.args[0], at, depth + 1)
            return out
        if isinstance(node, ast.Name):
            assigns = list(self._assignments(m, node.id, at))
            if not assigns:
                return self._dict_param(m, node.id, at, depth)
            out = set()
            for expr, where in assigns:
                out |= self._dict_keys(m, expr, where, depth + 1)
            fn = self._owner_func(m, assigns[0][1])
            scope = fn if fn is not None else m.tree
            for n in ast.walk(scope):
                if isinstance(n, ast.Assign):
                    for t in n.targets:
                        if (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name)
                                and t.value.id == node.id):
                            out |= self.eval(m, t.slice, n, depth + 1)
                elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                      and n.func.attr == "update" and isinstance(n.func.value, ast.Name)
                      and n.func.value.id == node.id and n.args):
                    out |= self._dict_keys(m, n.args[0], n, depth + 1)
            return out
        raise Unresolved("字典")

    def _dict_param(self, m: _Mod, name: str, at, depth: int) -> set:
        """字典是函数参数：把同模块里各调用点的实参当字典求键（调用点没传 ＝ 用默认值）。"""
        for fn in self._enclosing_funcs(m, at):
            if isinstance(fn, ast.Lambda):
                continue
            args = fn.args
            params = [a.arg for a in (*args.posonlyargs, *args.args)]
            if name not in params and name not in [a.arg for a in args.kwonlyargs]:
                continue
            pos = params.index(name) if name in params else None
            is_method = bool(params) and params[0] in ("self", "cls")
            out: set = set()
            for n in ast.walk(m.tree):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                callee = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                if callee != fn.name:
                    continue
                arg = next((kw.value for kw in n.keywords if kw.arg == name), None)
                if arg is None and pos is not None:
                    p = pos - (1 if (is_method and isinstance(f, ast.Attribute)) else 0)
                    if 0 <= p < len(n.args):
                        arg = n.args[p]
                if arg is not None:
                    out |= self._dict_keys(m, arg, n, depth + 1)
            # 别的模块也可能调它（publish_atts_line 之类）：扫全部模块里 `alias.fn(..., name=...)` 的调用
            for om in self.mods.values():
                if om is m:
                    continue
                for n in ast.walk(om.tree):
                    if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                            and n.func.attr == fn.name and isinstance(n.func.value, ast.Name)
                            and self._resolve_module_alias(om, n.func.value.id) is m):
                        arg = next((kw.value for kw in n.keywords if kw.arg == name), None)
                        if arg is None and pos is not None and pos < len(n.args):
                            arg = n.args[pos]
                        if arg is not None:
                            out |= self._dict_keys(om, arg, n, depth + 1)
            return out
        raise Unresolved(f"字典 {name}")

    def _resolve_func(self, m: _Mod, func):
        """调用的函数 → (所在模块, FunctionDef)：本模块顶层函数、`from x import f`、`mod.f`。"""
        tm, name = None, None
        if isinstance(func, ast.Name):
            name = func.id
            if func.id in m.imports and m.imports[func.id][1] is not None:
                base, attr = m.imports[func.id]
                tm, name = self._module_of(base), attr
            else:
                tm = m
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            tm, name = self._resolve_module_alias(m, func.value.id), func.attr
        if tm is not None:
            for node in tm.tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
                    return tm, node
        raise Unresolved(f"调用 {ast.dump(func)[:60]}")

    def _calls_into(self, m: _Mod, fn_name: str):
        """`m` 里名叫 `fn_name` 的函数的调用点：(调用点所在模块, Call)。

        同模块里按名字找（含 `self.x(...)` 这类方法调用）；别的模块里只认经 import 调到 `m` 的那种 ——
        `别名.fn(...)`（别名指向 `m`）或 `from m import fn` 之后的 `fn(...)`。后者是大文件拆成几个模块以后
        才有的（第 7 批：`playsync` 经 `lk_room._publish_reliable(topic, …)` 发数据包）。"""
        for cm in self.mods.values():
            for n in ast.walk(cm.tree):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                if cm is m:
                    callee = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                    if callee == fn_name:
                        yield cm, n
                elif isinstance(f, ast.Attribute) and f.attr == fn_name and isinstance(f.value, ast.Name):
                    if self._resolve_module_alias(cm, f.value.id) is m:
                        yield cm, n
                elif isinstance(f, ast.Name) and cm.imports.get(f.id) == (m.modname, fn_name):
                    yield cm, n

    def _eval_param(self, m: _Mod, fn, name: str, params: list, depth: int) -> set:
        """函数参数：找这个函数的调用点（见 `_calls_into`），把对应实参在调用点那个模块里求值。"""
        if isinstance(fn, ast.Lambda):
            raise Unresolved("lambda 参数")
        out: set = set()
        found = False
        pos = params.index(name) if name in params else None
        is_method = bool(params) and params[0] in ("self", "cls")
        for cm, n in self._calls_into(m, fn.name):
            f = n.func
            arg = None
            for kw in n.keywords:
                if kw.arg == name:
                    arg = kw.value
            if arg is None and pos is not None:
                p = pos - (1 if (is_method and isinstance(f, ast.Attribute)) else 0)
                if 0 <= p < len(n.args) and not any(isinstance(a, ast.Starred) for a in n.args[: p + 1]):
                    arg = n.args[p]
            if arg is None:
                continue
            found = True
            out |= self.eval(cm, arg, n, depth + 1)
        if not found:
            raise Unresolved(f"参数 {fn.name}({name}) 找不到调用点")
        return out

    # ── 扫描 ─────────────────────────────────────────────────────────────
    def scan(self) -> list:
        out = []
        for m in self.mods.values():
            if m.rel in EXCLUDE:
                continue
            for n in ast.walk(m.tree):
                if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                    continue
                meth = n.func.attr
                if meth not in SINKS:
                    continue
                kws = {k.arg: k.value for k in n.keywords if k.arg}
                if meth in NEED_TOPIC_KW and "topic" not in kws:
                    continue
                kind, direction, sources = SINKS[meth]
                where = f"{m.rel}:{n.lineno}"
                try:
                    names = self._names_of(m, n, sources, kws)
                except Unresolved as e:
                    out.append(Finding(kind, direction, frozenset(), where, unresolved=str(e) or "?"))
                    continue
                out.append(Finding(kind, direction, frozenset(names), where))
        return out

    def _names_of(self, m: _Mod, call, sources, kws) -> set:
        for how, key in sources:
            if how == "kw" and key in kws:
                return self.eval(m, kws[key], call)
            if how == "arg" and len(call.args) > key:
                return self.eval(m, call.args[key], call)
            if how == "dictkeys" and len(call.args) > key:
                return self._dict_keys(m, call.args[key], call, 0)
        raise Unresolved("调用里没有名字参数")


def _target_index(target, name: str):
    """for 目标里 name 的位置：`name` → ()，`(name, fn)` → (0,)，`(a, (name, b))` → (1, 0)。"""
    if isinstance(target, ast.Name):
        return () if target.id == name else None
    if isinstance(target, (ast.Tuple, ast.List)):
        for i, el in enumerate(target.elts):
            sub = _target_index(el, name)
            if sub is not None:
                return (i, *sub)
    return None


def scan(root: Path = PKG_ROOT) -> list:
    return Scanner(root).scan()


def collect(findings: list) -> dict:
    """(kind, direction, name) → [出处…]；算不出来的另放在键 ("unresolved", where, reason)。"""
    table: dict = {}
    for f in findings:
        if f.unresolved:
            table.setdefault(("unresolved", f.where, f.unresolved), []).append(f.where)
            continue
        for name in f.names:
            table.setdefault((f.kind, f.direction, name), []).append(f.where)
    return table


def main(argv=None) -> int:  # noqa: ANN001
    table = collect(scan())
    for key in sorted(table, key=lambda k: tuple(map(str, k))):
        print("\t".join(map(str, key)), "\t", ", ".join(sorted(set(table[key]))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
