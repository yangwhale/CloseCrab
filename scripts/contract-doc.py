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

"""从契约正本 `contracts/app-livekit.v1.json` 生成跨端接口文档里的「接口总表」。

总表写在 `docs/livekit-cross-end-contract.md` 的两行标记之间（标记外的说明文字不动）：

    <!-- BEGIN GENERATED: contract-index（scripts/contract-doc.py 生成，别手改） -->
    …
    <!-- END GENERATED: contract-index -->

用法：
    python3 scripts/contract-doc.py           # 重新生成，写回文档
    python3 scripts/contract-doc.py --check   # 只核对，不一致退出码 1（tests/test_app_contract.py 也查）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONTRACT = REPO / "contracts" / "app-livekit.v1.json"
DOC = REPO / "docs" / "livekit-cross-end-contract.md"
BEGIN = "<!-- BEGIN GENERATED: contract-index（scripts/contract-doc.py 生成，别手改） -->"
END = "<!-- END GENERATED: contract-index -->"

DIR = {"app_to_server": "App → 服务端", "server_to_app": "服务端 → App"}
CLIENT = {"done": "✅", "pending": "⏳", "n/a": "—"}


def _cell(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def _type(f: dict) -> str:
    t = f.get("type", "any")
    if f.get("enum"):
        t = " \\| ".join(f'`{json.dumps(v, ensure_ascii=False)}`' for v in f["enum"])
    elif "const" in f:
        t = f'`{json.dumps(f["const"], ensure_ascii=False)}`'
    elif t == "array" and f.get("items"):
        t = f"{f['items']}[]"
    if f.get("nullable"):
        t += " \\| null"
    return t


def _fields(fields: dict) -> str:
    if not fields:
        return "—"
    out = []
    for name, f in fields.items():
        tag = "" if f.get("required") else "?"
        extra = []
        if f.get("caps"):
            extra.append(f"caps:{f['caps']}")
        if f.get("added"):
            extra.append(f["added"])
        if f.get("server_ignores"):
            extra.append("服务端不读")
        if f.get("deprecated"):
            extra.append("废弃")
        ext = f" ({', '.join(extra)})" if extra else ""
        out.append(f"`{name}{tag}`: {_type(f)}{ext}")
    return "<br>".join(out)


def _name(e: dict, key: str) -> str:
    n = f"`{e[key]}`"
    if e.get("deprecated"):
        d = e["deprecated"]
        n = f"~~{n}~~（{d['since']} 废弃，{d['remove_in']} 删除，改用 `{d['replacement']}`）"
    return n


def _meta(e: dict) -> str:
    bits = [e.get("since", "")]
    if e.get("added"):
        bits.append(e["added"])
    return " / ".join(b for b in bits if b)


def render(c: dict) -> str:
    L = [BEGIN, "",
         f"**契约版本 `{c['version']}`**（正本：`contracts/app-livekit.v1.json`，发布 {c['released']}）。"
         "下面这张总表由正本生成；字段后面带 `?` ＝ 可缺，括号里是 caps / 引入日期。"
         "「引入」一栏是 `契约版本 / 实际上线日期`（v1.0 把契约化之前已经上线的接口一次收进来）。", ""]

    L += ["### 总表 · RPC", "",
          "| 方法 | 方向 | 引入 | 客户端 | 鉴权 | 入参 | 回包 | 错误码 |", "|---|---|---|---|---|---|---|---|"]
    for e in c["rpcs"]:
        errs = ", ".join(f"`{x}`" for x in e.get("errors", [])) or "—"
        if e.get("caps"):
            errs += f"<br>caps:`{e['caps']}`"
        L.append(f"| {_name(e, 'name')} | {DIR[e['direction']]} | {_meta(e)} | {CLIENT[e['client']]} | {e['auth']} | "
                 f"{_fields(e['request'])} | {_fields(e['response'])} | {errs} |")

    L += ["", "### 总表 · 参与者属性", "", "| 键 | 谁写 | 编码 | 引入 | 客户端 | 内容 |", "|---|---|---|---|---|---|"]
    for e in c["participant_attributes"]:
        body = _fields(e["fields"]) if e.get("fields") else (
            " \\| ".join(f"`{v}`" for v in e["values"]) if e.get("values") else _cell(e["doc"]))
        L.append(f"| {_name(e, 'name')} | {e['writer']} | {e['encoding']} | {_meta(e)} | {CLIENT[e['client']]} | {body} |")

    L += ["", "### 总表 · 数据消息", "", "| topic | 发给谁 | reliable | 引入 | 客户端 | 载荷 |", "|---|---|---|---|---|---|"]
    for e in c["data_messages"]:
        L.append(f"| {_name(e, 'topic')} | {e['delivery']} | {'是' if e['reliable'] else '否'} | {_meta(e)} | "
                 f"{CLIENT[e['client']]} | {_fields(e['fields'])} |")

    for key, title in (("text_streams", "文本流"), ("byte_streams", "字节流")):
        L += ["", f"### 总表 · {title}", "", "| topic | 方向 | 引入 | 客户端 | attributes |", "|---|---|---|---|---|"]
        for e in c[key]:
            L.append(f"| {_name(e, 'topic')} | {DIR[e['direction']]} | {_meta(e)} | {CLIENT[e['client']]} | "
                     f"{_fields(e.get('attributes') or {})} |")

    L += ["", "### 总表 · 聊天影子一行（`cc.history` / `cc.line.get`）", "", _fields(c["shadow_line"]["fields"]), ""]
    L += ["### 总表 · 共用类型", ""]
    for tname, fields in c["types"].items():
        L.append(f"- `types.{tname}`：{_fields(fields).replace('<br>', '；')}")
    L += ["", "### 总表 · caps", "", "、".join(f"`{x['name']}`（{x['added']}）" for x in c["caps"]), ""]
    L += ["### 总表 · 段 id 前缀", "", "| 前缀 | 影子 side | 说明 |", "|---|---|---|"]
    for e in c["segment_prefixes"]:
        L.append(f"| `{e['prefix']}-` | {e['side']} | {_cell(e['doc'])} |")
    L += ["", "### 总表 · 签票服务（HTTP）", "", "| 接口 / 签法 | 说明 |", "|---|---|"]
    for e in c["http_endpoints"]:
        L.append(f"| `{e['name']}` | {_cell(e['doc'])} |")
    for e in c["http_auth"]:
        L.append(f"| {_name(e, 'name')}（{', '.join(e['headers'])}） | {_cell(e['doc'])} |")
    L += ["", END]
    return "\n".join(L)


def splice(doc: str, block: str) -> str:
    if BEGIN not in doc or END not in doc:
        raise SystemExit(f"{DOC} 里没有生成区标记")
    head, rest = doc.split(BEGIN, 1)
    _, tail = rest.split(END, 1)
    return head + block + tail


def main(argv=None) -> int:  # noqa: ANN001
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true", help="只核对，不写")
    args = ap.parse_args(argv)
    c = json.loads(CONTRACT.read_text(encoding="utf-8"))
    doc = DOC.read_text(encoding="utf-8")
    new = splice(doc, render(c))
    if args.check:
        if new != doc:
            print("文档里的接口总表跟 contracts/app-livekit.v1.json 对不上：跑 python3 scripts/contract-doc.py 重新生成",
                  file=sys.stderr)
            return 1
        return 0
    if new != doc:
        DOC.write_text(new, encoding="utf-8")
        print(f"已更新 {DOC.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
