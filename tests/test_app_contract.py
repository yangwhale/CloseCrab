"""App ↔ 服务端跨端契约：代码里实际注册 / 发出的接口 与 契约正本 `contracts/app-livekit.v1.json` 逐项对拍。

- 代码有、契约没有 ⇒ 失败（「做好了但没人知道」）；契约有、代码没有 ⇒ 失败（「文档说有，其实没了」）。
- 名字静态扫出来（`tests/_contract_scan.py`，不 import 业务模块）；扫不出来的调用也算失败，
  逼新代码把 topic / RPC 名写成扫得到的样子（模块常量、字面量、同模块调用点能追到的参数）。
- 白名单类字段（附件 / 引用预览 / 卡片行 / caps）直接跟代码里的常量比；影子行字段用真的 AppChatShadow 跑一遍。
- 文档里的接口总表由正本生成（`scripts/contract-doc.py`），这里核对没过期。

改接口时：先改 JSON（照文档「版本策略」升版本号），再跑 `python3 scripts/contract-doc.py`，最后改代码。
"""
import importlib.util
import json
import re
from pathlib import Path

import pytest

from _contract_scan import EXCLUDE, REPO_ROOT, collect, scan

CONTRACT_PATH = REPO_ROOT / "contracts" / "app-livekit.v1.json"
DOC_PATH = REPO_ROOT / "docs" / "livekit-cross-end-contract.md"
TYPES = {"string", "integer", "number", "boolean", "object", "array", "any"}
VERSION_RE = re.compile(r"^(\d+)\.(\d+)$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@pytest.fixture(scope="module")
def contract():
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def scanned():
    return collect(scan())


def _ver(s):
    m = VERSION_RE.match(s)
    assert m, f"版本号要是 MAJOR.MINOR：{s!r}"
    return int(m.group(1)), int(m.group(2))


def _entries(c):
    """(分组, 名字键, 条目)"""
    for e in c["rpcs"]:
        yield "rpcs", e["name"], e
    for e in c["participant_attributes"]:
        yield "participant_attributes", e["name"], e
    for grp in ("data_messages", "text_streams", "byte_streams"):
        for e in c[grp]:
            yield grp, e["topic"], e
    for grp in ("http_endpoints", "http_auth"):
        for e in c[grp]:
            yield grp, e["name"], e


def _field_maps(e):
    for key in ("request", "response", "fields", "attributes"):
        if isinstance(e.get(key), dict):
            yield key, e[key]


# ── 正本自身的格式 ─────────────────────────────────────────────────────────

def test_contract_file_is_wellformed(contract):
    c = contract
    assert c["contract"] == "closecrab-app-livekit"
    cur = _ver(c["version"])
    major_in_name = int(re.search(r"\.v(\d+)\.json$", CONTRACT_PATH.name).group(1))
    assert cur[0] == major_in_name, "文件名里的大版本要跟 version 一致（大版本升级时新开 app-livekit.v2.json）"
    for k in ("minor", "major", "deprecation"):
        assert c["version_policy"][k]
    cap_names = [x["name"] for x in c["caps"]]
    assert len(cap_names) == len(set(cap_names))
    seen = set()
    for grp, name, e in _entries(c):
        assert (grp, name) not in seen, f"重复条目 {grp}:{name}"
        seen.add((grp, name))
        assert e.get("doc"), f"{name} 缺 doc"
        assert _ver(e["since"]) <= cur, f"{name} since={e['since']} 比契约版本还新"
        if "added" in e:
            assert DATE_RE.match(e["added"]), f"{name} added 要是日期"
        if e.get("caps"):
            assert e["caps"] in cap_names, f"{name} 引用了不存在的 caps {e['caps']}"
        if "client" in e:
            assert e["client"] in ("done", "pending", "n/a"), name
        if "direction" in e:
            assert e["direction"] in ("app_to_server", "server_to_app"), name
        d = e.get("deprecated")
        if d:
            assert {"since", "remove_in", "replacement"} <= set(d), f"{name} 的 deprecated 要写 since / remove_in / replacement"
            assert _ver(d["remove_in"])[0] > _ver(d["since"])[0], f"{name}：删除只能发生在下一个大版本"
        for where, fields in _field_maps(e):
            for fname, f in fields.items():
                assert f.get("type") in TYPES, f"{name}.{where}.{fname} 类型不对：{f.get('type')}"
                assert isinstance(f.get("required"), bool), f"{name}.{where}.{fname} 要写 required"
                if f.get("caps"):
                    assert f["caps"] in cap_names, f"{name}.{fname} 引用了不存在的 caps"
                if "added" in f:
                    assert DATE_RE.match(f["added"]), f"{name}.{fname} added 要是日期"
    for e in c["rpcs"]:
        assert "ok" in e["response"] and e["response"]["ok"]["required"], f"{e['name']}：RPC 回包恒有 ok"


def test_contract_version_constant_matches(contract):
    from closecrab.channels.app import protocol
    assert protocol.CONTRACT_VERSION == contract["version"], \
        "protocol.CONTRACT_VERSION（写进参与者属性 cc.contract_version）要跟契约正本的 version 一致"
    names = {e["name"] for e in contract["participant_attributes"]}
    assert protocol.CONTRACT_VERSION_ATTR in names


# ── 代码 ↔ 契约：接口名 ───────────────────────────────────────────────────

def _code_set(scanned, kind, direction=None):
    return {name for (k, d, name) in scanned if k == kind and (direction is None or d == direction)}


def _contract_set(c, grp, direction=None):
    key = "name" if grp in ("rpcs", "participant_attributes") else "topic"
    out = set()
    for e in c[grp]:
        if grp == "participant_attributes" and e["writer"] != "server":
            continue            # 语音助手 agent / 签票服务写的，不在本仓库服务端代码里
        if direction is None or e.get("direction") == direction:
            out.add(e[key])
    return out


def test_scanner_resolved_every_call(scanned):
    bad = [f"{k[1]}: {k[2]}" for k in scanned if k[0] == "unresolved"]
    assert not bad, ("这些 LiveKit 调用的接口名静态算不出来 —— 写成模块常量 / 字面量，"
                     "或者让参数能追到同模块的调用点：\n" + "\n".join(bad))


@pytest.mark.parametrize("grp,kind,direction", [
    ("rpcs", "rpc", "app_to_server"),
    ("rpcs", "rpc", "server_to_app"),
    ("participant_attributes", "attribute", None),
    ("data_messages", "data", "server_to_app"),
    ("data_messages", "data", "app_to_server"),
    ("text_streams", "text_stream", "app_to_server"),
    ("text_streams", "text_stream", "server_to_app"),
    ("byte_streams", "byte_stream", "app_to_server"),
    ("byte_streams", "byte_stream", "server_to_app"),
])
def test_code_and_contract_list_the_same_interfaces(contract, scanned, grp, kind, direction):
    code = _code_set(scanned, kind, direction)
    want = _contract_set(contract, grp, direction)
    where = {name: sorted(set(v)) for (k, d, name), v in scanned.items() if k == kind}
    only_code = sorted(code - want)
    only_contract = sorted(want - code)
    msg = []
    if only_code:
        msg.append("代码里有、契约没有（去 contracts/app-livekit.v1.json 登记，升小版本）：\n  "
                   + "\n  ".join(f"{n}  ← {', '.join(where.get(n, []))}" for n in only_code))
    if only_contract:
        msg.append("契约里有、代码里找不到（删接口 ＝ 大版本；先走废弃流程）：\n  " + "\n  ".join(only_contract))
    assert not msg, f"[{grp} / {direction or '-'}]\n" + "\n".join(msg)


# ── 代码 ↔ 契约：流的 attributes ──────────────────────────────────────────

def _outbound_attr_keys():
    """服务端发出的文本流 / 字节流，每个 topic 实际带的 attributes 键（所有调用点的并集）。"""
    import ast
    from _contract_scan import Scanner, Unresolved
    sc = Scanner()
    got, bad = {}, []
    for m in sc.mods.values():
        if m.rel in EXCLUDE:
            continue
        for n in ast.walk(m.tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("send_text", "stream_text", "stream_bytes", "send_file")):
                continue
            kws = {k.arg: k.value for k in n.keywords if k.arg}
            if "topic" not in kws:
                continue
            try:
                topics = sc.eval(m, kws["topic"], n)
                keys = sc._dict_keys(m, kws["attributes"], n, 0) if "attributes" in kws else set()
            except Unresolved as e:
                bad.append(f"{m.rel}:{n.lineno} {e}")
                continue
            for t in topics:
                got.setdefault(t, set()).update(keys)
    return got, bad


def test_outbound_stream_attributes_match(contract):
    got, bad = _outbound_attr_keys()
    assert not bad, "attributes 算不出来：\n" + "\n".join(bad)
    problems = []
    for grp in ("text_streams", "byte_streams"):
        for e in contract[grp]:
            if e["direction"] != "server_to_app":
                continue
            want = set(e.get("attributes") or {})
            have = got.get(e["topic"], set())
            if have - want:
                problems.append(f"{e['topic']}：代码带了契约没写的 attributes {sorted(have - want)}")
            if want - have:
                problems.append(f"{e['topic']}：契约写了代码没发的 attributes {sorted(want - have)}")
    assert not problems, "\n".join(problems)


def _app_source():
    parts = []
    for p in sorted((REPO_ROOT / "closecrab").rglob("*.py")):
        rel = p.relative_to(REPO_ROOT).as_posix()
        if rel not in EXCLUDE:
            parts.append(p.read_text(encoding="utf-8"))
    return "\n".join(parts)


def test_inbound_stream_attributes_are_read(contract):
    """App 发来的流：契约写的 attributes 键在服务端源码里都有（`server_ignores` 标着的除外 —— 那几个服务端确实不读）。"""
    src = _app_source()
    missing = []
    for grp in ("text_streams", "byte_streams"):
        for e in contract[grp]:
            if e["direction"] != "app_to_server":
                continue
            for k, f in (e.get("attributes") or {}).items():
                present = f'"{k}"' in src
                if f.get("server_ignores"):
                    continue
                if not present:
                    missing.append(f"{e['topic']}.{k}")
    assert not missing, "契约里 App→服务端的 attributes，服务端源码里找不到：" + ", ".join(missing)


def test_declared_error_codes_exist_in_code(contract):
    src = _app_source()
    missing = [f"{e['name']}:{code}" for e in contract["rpcs"] for code in e.get("errors", []) if f'"{code}"' not in src]
    ui = next(e for e in contract["rpcs"] if e["name"] == "cc.ui.action")
    missing += [f"cc.ui.action reason:{r}" for r in ui["response"]["reason"]["enum"] if f'"{r}"' not in src]
    assert not missing, "契约写的错误码在代码里找不到：" + ", ".join(missing)


# ── 代码 ↔ 契约：白名单常量 ───────────────────────────────────────────────

def test_caps_match(contract):
    from closecrab.app import quote as app_quote
    assert list(app_quote.CAPS) == [x["name"] for x in contract["caps"]], \
        "cc.caps 的取值（app/quote.py CAPS）跟契约 caps 对不上（顺序也要一致，加能力往末尾加）"


def test_att_quote_ui_whitelists_match(contract):
    from closecrab.app import chat_shadow, quote as app_quote
    assert list(chat_shadow.ATT_KEYS) == list(contract["types"]["att"]), "附件元数据键（ATT_KEYS）"
    assert list(app_quote.PREVIEW_KEYS) == list(contract["types"]["quote_preview"]), "引用预览键（PREVIEW_KEYS）"
    ui_keys = contract["shadow_line"]["fields"]["ui"]["keys"]
    assert set(ui_keys) - set(chat_shadow.UI_KEYS) == {"ui_trimmed"}, "卡片行 ui 键（UI_KEYS ＋ 回包专用 ui_trimmed）"
    assert set(chat_shadow.UI_KEYS) <= set(ui_keys)
    assert '"ui_trimmed"' in (REPO_ROOT / "closecrab/app/chat_shadow.py").read_text(encoding="utf-8")
    shadow = contract["shadow_line"]["fields"]
    assert list(chat_shadow.SIDES) == shadow["side"]["enum"]
    assert list(chat_shadow.SOURCES) == shadow["source"]["enum"]
    assert list(chat_shadow.STATES) == shadow["state"]["enum"]


def test_segment_prefixes_match(contract):
    from closecrab.channels.app import publish
    want = {e["prefix"]: e["side"] for e in contract["segment_prefixes"] if e["prefix"] != "cct"}
    assert publish._SIDE_BY_PREFIX == want, "段 id 前缀 → side（publish._SIDE_BY_PREFIX）"


def test_shadow_line_fields_match(contract):
    """用真的 AppChatShadow 把每种行都记一遍，cc.history 回包里出现的键 ＝ 契约里的影子行字段。"""
    from closecrab.app import chat_shadow as S
    sh = S.AppChatShadow("jarvis", "jarvis", db_factory=lambda: None, start_thread=False)
    sh._loaded.set()
    sh.record("ccr-f1", "bot", "voice", "回复", log="log-1", spoken=True)
    sh.record("cca-c1", "user", "app", "[图片] a.png 看看", state="received",
              atts=[{"id": "a1", "kind": "image", "name": "a.png", "mime": "image/png", "size": 3, "w": 1, "h": 1}],
              quote={"id": "ccr-f1", "from": "bot", "name": "Jarvis", "kind": "text", "text": "回复"})
    sh.record("ccv-k1", "user", "voice", "转写", voice_ref="k1")
    sh.record("cck-u1", "bot", "app", "卡片文字版",
              ui={"v": 1, "sid": "ccui_x", "kind": "ask_form", "state": "open", "place": "inline", "msgs": []})
    sh.set_reaction("ccr-f1", "👍", True)
    lines = sh.since(0, 50)["lines"]
    assert len(lines) == 4
    seen = set().union(*[set(r) for r in lines])
    fields = contract["shadow_line"]["fields"]
    assert seen - set(fields) == set(), f"影子行有契约没写的字段：{sorted(seen - set(fields))}"
    rpc_only = {"cut"}
    assert set(fields) - seen - rpc_only == set(), f"契约写了影子行没出现的字段：{sorted(set(fields) - seen - rpc_only)}"
    required = {k for k, f in fields.items() if f["required"]}
    for r in lines:
        assert required <= set(r), f"{r['id']} 缺必填字段 {sorted(required - set(r))}"


def test_http_endpoints_exist(contract):
    src = (REPO_ROOT / "infra/native-token/token_server.py").read_text(encoding="utf-8")
    for e in contract["http_endpoints"]:
        path = e["name"].split()[-1]
        assert path in src, f"签票服务里找不到 {path}"
    for e in contract["http_auth"]:
        for h in e["headers"]:
            assert h in src, f"签票服务里找不到请求头 {h}"


# ── 正本 ↔ 文档 ────────────────────────────────────────────────────────────

def _load_doc_tool():
    spec = importlib.util.spec_from_file_location("contract_doc", REPO_ROOT / "scripts" / "contract-doc.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_generated_index_in_doc_is_current(contract):
    tool = _load_doc_tool()
    doc = DOC_PATH.read_text(encoding="utf-8")
    assert tool.splice(doc, tool.render(contract)) == doc, \
        "docs/livekit-cross-end-contract.md 的接口总表过期了：跑 python3 scripts/contract-doc.py"


def test_doc_header_states_version(contract):
    head = DOC_PATH.read_text(encoding="utf-8")[:4000]
    assert f"契约版本：`{contract['version']}`" in head, "文档开头要写当前契约版本"
    for word in ("加字段", "大版本", "废弃"):
        assert word in head, f"文档开头的版本策略缺「{word}」"


def test_doc_prose_tables_name_only_contract_interfaces(contract):
    """手写说明里 §1–§3c 表格第一列出现的接口名，都要在正本里（说明文字和正本不各说各的）。"""
    doc = DOC_PATH.read_text(encoding="utf-8")
    prose = doc.split("<!-- BEGIN GENERATED", 1)[0] + doc.split("<!-- END GENERATED: contract-index -->", 1)[-1]
    known = {name for _, name, _ in _entries(contract)}
    names = set()
    for line in prose.splitlines():
        m = re.match(r"^\| `((?:cc|lk)\.[a-z0-9_.\-]+)`", line)
        if m:
            names.add(m.group(1))
    unknown = sorted(n for n in names if n not in known)
    assert not unknown, f"文档表格里写了正本没有的接口：{unknown}"
    assert names, "没从文档表格里读到接口名 —— 表格格式变了？"
