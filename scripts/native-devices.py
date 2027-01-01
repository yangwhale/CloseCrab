#!/usr/bin/env python3
"""App 取票的设备表管理（按设备签发，2027-01-01）。

设备表是 Secret Manager 里的一个 secret（缺省 ``livekit-native-devices``），签票服务
（``infra/native-token/token_server.py``）按它验 ``X-CC-Device`` 请求。每次改动都**加一个新版本**，
旧版本原样保留（不 disable、不 destroy），要回滚就 ``rollback <版本号>``。

    python3 scripts/native-devices.py list
    python3 scripts/native-devices.py add [<id>] [--note "Chris iPhone"] [--rooms jarvis,hulk]
    python3 scripts/native-devices.py disable <id>
    python3 scripts/native-devices.py enable <id>
    python3 scripts/native-devices.py rotate <id>            # 追加一把新密钥，新旧并存
    python3 scripts/native-devices.py rotate <id> --finish   # 设备换好后，删掉旧的只留最新那把
    python3 scripts/native-devices.py set-rooms <id> <csv|*>
    python3 scripts/native-devices.py show-secret <id>       # 打印密钥和配对链接（装进设备用）
    python3 scripts/native-devices.py history                # 列 secret 的版本
    python3 scripts/native-devices.py rollback <版本号>       # 把某个旧版本的内容再写成新版本

改完要让签票服务重读：在签票服务那台机器上 ``sudo systemctl reload cc-native-token``
（从 Secret Manager 重新渲染设备表再 SIGHUP，不断连）。停用后新请求立刻 403；已签出的
LiveKit token 最多还能用 15 分钟、已连上的会话不断，要立刻踢就在那台机器上跑
``token_server.py kick <id>``（见 infra/lk-hk/README.md「按设备签发」）。

选项：
  --project P   Secret Manager 所在项目（缺省 CLOSECRAB_SECRETS_PROJECT / FIRESTORE_PROJECT，同 infra/secrets.py）
  --secret S    secret 名（缺省 CLOSECRAB_LIVEKIT_DEVICES_SECRET_NAME 或 livekit-native-devices）
  --file F      不碰 Secret Manager，直接读写本地 JSON 文件（本地一键版 / 测试用；文件 0600）

权限：读要 secretAccessor，写要 ``roles/secretmanager.secretVersionAdder``（secret 级）。
**密钥只在 show-secret 时打印**，别经飞书 / 聊天记录传，设备上存 Keychain（ThisDeviceOnly）。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import secrets
import sys
import urllib.parse

DEFAULT_SECRET = "livekit-native-devices"
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ROOM_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_secret() -> str:
    return secrets.token_hex(32)


def new_device_id() -> str:
    return "d_" + secrets.token_hex(4)


# ── 纯函数：对设备表（dict）做改动，方便单测 ────────────────────────────────

def empty_table() -> dict:
    return {"version": 1, "devices": {}}


def validate(table: dict) -> None:
    """跟签票服务的 parse_devices 同规则。写之前校验，别把签票服务弄得起不来。"""
    if not isinstance(table, dict) or not isinstance(table.get("devices"), dict):
        raise ValueError('设备表顶层要是 {"devices": {...}}')
    for dev_id, d in table["devices"].items():
        if not DEVICE_ID_RE.match(dev_id):
            raise ValueError(f"设备 id 不合法：{dev_id!r}")
        sec = d.get("secrets")
        if not isinstance(sec, list) or not sec or not all(isinstance(x, str) and x.strip() for x in sec):
            raise ValueError(f"设备 {dev_id} 的 secrets 要是非空字符串列表")
        rooms = d.get("rooms")
        if rooms is not None and (not isinstance(rooms, list) or not all(isinstance(r, str) and r for r in rooms)):
            raise ValueError(f"设备 {dev_id} 的 rooms 要是字符串列表")


def parse_rooms(csv: str | None) -> list | None:
    if csv is None:
        return None
    rooms = [r.strip() for r in csv.split(",") if r.strip()]
    if not rooms or "*" in rooms:
        return None
    bad = [r for r in rooms if not ROOM_RE.match(r)]
    if bad:
        raise ValueError(f"房间名不合法：{bad}")
    return rooms


def _get(table: dict, dev_id: str) -> dict:
    d = table["devices"].get(dev_id)
    if d is None:
        raise KeyError(f"没有这台设备：{dev_id}")
    return d


def op_add(table: dict, dev_id: str | None, note: str = "", rooms: list | None = None) -> str:
    dev_id = dev_id or new_device_id()
    if not DEVICE_ID_RE.match(dev_id):
        raise ValueError(f"设备 id 不合法：{dev_id!r}（只能 [A-Za-z0-9_-]，1–64 位）")
    if dev_id in table["devices"]:
        raise ValueError(f"设备 {dev_id} 已存在（要换密钥用 rotate）")
    d = {"secrets": [new_secret()], "enabled": True, "note": note, "created": now_iso()}
    if rooms is not None:
        d["rooms"] = rooms
    table["devices"][dev_id] = d
    return dev_id


def op_set_enabled(table: dict, dev_id: str, enabled: bool) -> None:
    d = _get(table, dev_id)
    d["enabled"] = enabled
    d["disabled_at" if not enabled else "enabled_at"] = now_iso()


def op_rotate(table: dict, dev_id: str, finish: bool = False) -> None:
    d = _get(table, dev_id)
    if finish:
        if len(d["secrets"]) < 2:
            raise ValueError(f"设备 {dev_id} 只有一把密钥，没有可删的旧密钥")
        d["secrets"] = d["secrets"][:1]
        d["rotation_finished"] = now_iso()
    else:
        d["secrets"] = [new_secret()] + d["secrets"][:1]   # 最多并存两把：新的 + 上一把
        d["rotated"] = now_iso()


def op_set_rooms(table: dict, dev_id: str, rooms: list | None) -> None:
    d = _get(table, dev_id)
    if rooms is None:
        d.pop("rooms", None)
    else:
        d["rooms"] = rooms


def pair_link(dev_id: str, secret: str) -> str:
    return "closecrab://pair?" + urllib.parse.urlencode({"device": dev_id, "secret": secret})


def summarize(table: dict) -> str:
    rows = []
    for dev_id, d in sorted(table["devices"].items()):
        rows.append("  ".join([
            f"{dev_id:<14}",
            "启用" if d.get("enabled") is True else "停用",
            f"密钥×{len(d.get('secrets') or [])}",
            "房间=" + (",".join(d["rooms"]) if d.get("rooms") else "*"),
            f"建于 {d.get('created', '?')}",
            d.get("note") or "",
        ]))
    return "\n".join(rows) or "（空）"


# ── 存储：Secret Manager / 本地文件 ──────────────────────────────────────────

class FileStore:
    def __init__(self, path: str):
        self.path = path

    def load(self) -> tuple[dict, str | None]:
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f), None
        except FileNotFoundError:
            return empty_table(), None

    def save(self, table: dict, expect: str | None) -> str:
        tmp = f"{self.path}.tmp.{os.getpid()}"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(table, f, ensure_ascii=False, indent=1)
            f.write("\n")
        os.replace(tmp, self.path)
        return self.path

    def history(self) -> list:
        return [f"本地文件 {self.path}（没有版本历史）"]

    def load_version(self, version: str) -> dict:
        raise SystemExit("本地文件模式没有版本历史")


class SecretStore:
    def __init__(self, project: str, name: str):
        from google.cloud import secretmanager
        self.client = secretmanager.SecretManagerServiceClient()
        self.parent = f"projects/{project}/secrets/{name}"

    def _access(self, version: str):
        return self.client.access_secret_version(request={"name": f"{self.parent}/versions/{version}"})

    def load(self) -> tuple[dict, str | None]:
        from google.api_core import exceptions as gexc
        try:
            resp = self._access("latest")
        except gexc.NotFound:
            # secret 建了但一个版本都没有：从空表开始（secret 本身不存在的话写的时候会报）
            return empty_table(), None
        return json.loads(resp.payload.data.decode("utf-8")), resp.name

    def save(self, table: dict, expect: str | None) -> str:
        # 简单的并发保护：写之前再看一眼 latest，跟读的时候不一样就不写
        from google.api_core import exceptions as gexc
        try:
            cur = self._access("latest").name
        except gexc.NotFound:
            cur = None
        if cur != expect:
            raise SystemExit(f"读完之后 secret 被别人改过（{expect} → {cur}），没写，重跑一次")
        data = json.dumps(table, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        v = self.client.add_secret_version(request={"parent": self.parent, "payload": {"data": data}})
        return v.name

    def history(self) -> list:
        out = []
        for v in self.client.list_secret_versions(request={"parent": self.parent}):
            out.append(f"{v.name.rsplit('/', 1)[-1]:>4}  {v.state.name:<9}  {v.create_time}")
        return out

    def load_version(self, version: str) -> dict:
        return json.loads(self._access(version).payload.data.decode("utf-8"))


def default_project() -> str:
    return os.environ.get("CLOSECRAB_SECRETS_PROJECT") or os.environ.get("FIRESTORE_PROJECT") or ""


def make_store(args) -> FileStore | SecretStore:
    if args.file:
        return FileStore(os.path.expanduser(args.file))
    project = args.project or default_project()
    if not project:
        raise SystemExit("不知道 Secret Manager 项目：给 --project 或设 CLOSECRAB_SECRETS_PROJECT")
    return SecretStore(project, args.secret)


RELOAD_HINT = ("让签票服务重读：在签票服务那台机器上 sudo systemctl reload cc-native-token")


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="App 取票的设备表管理（Secret Manager）")
    ap.add_argument("--project")
    ap.add_argument("--secret", default=os.environ.get("CLOSECRAB_LIVEKIT_DEVICES_SECRET_NAME") or DEFAULT_SECRET)
    ap.add_argument("--file", help="读写本地 JSON 文件，不碰 Secret Manager")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p = sub.add_parser("add")
    p.add_argument("id", nargs="?", help="设备 id；不给就生成 d_<8 位 hex>。别用真名，备注写进 --note")
    p.add_argument("--note", default="")
    p.add_argument("--rooms", help="逗号分隔的房间白名单；不给 / * = 全部房间")
    for c in ("disable", "enable", "show-secret"):
        sub.add_parser(c).add_argument("id")
    p = sub.add_parser("rotate")
    p.add_argument("id")
    p.add_argument("--finish", action="store_true", help="删掉旧密钥，只留最新那把")
    p = sub.add_parser("set-rooms")
    p.add_argument("id")
    p.add_argument("rooms", help="逗号分隔；* = 全部房间")
    sub.add_parser("history")
    sub.add_parser("rollback").add_argument("version")
    args = ap.parse_args(argv)

    store = make_store(args)
    if args.cmd == "history":
        print("\n".join(store.history()))
        return 0

    table, ver = store.load()
    validate(table)

    if args.cmd == "list":
        print(summarize(table))
        return 0
    if args.cmd == "show-secret":
        d = _get(table, args.id)
        print(f"⚠️ 下面是设备 {args.id} 的密钥，只用来装进这台设备；别转发、别贴进聊天。", file=sys.stderr)
        print(f"device: {args.id}\nsecret: {d['secrets'][0]}\npair:   {pair_link(args.id, d['secrets'][0])}")
        if len(d["secrets"]) > 1:
            print("（轮换期：设备换成上面这把后跑 rotate --finish 删旧的）", file=sys.stderr)
        return 0

    try:
        if args.cmd == "add":
            dev_id = op_add(table, args.id, args.note, parse_rooms(args.rooms))
            msg = f"已登记设备 {dev_id}。装进设备：python3 scripts/native-devices.py show-secret {dev_id}"
        elif args.cmd == "disable":
            op_set_enabled(table, args.id, False)
            msg = (f"已停用 {args.id}。{RELOAD_HINT} 之后新请求立刻 403；已签出的 token 最多还能用 15 分钟，"
                   f"要立刻踢：sudo ... token_server.py kick {args.id}")
        elif args.cmd == "enable":
            op_set_enabled(table, args.id, True)
            msg = f"已启用 {args.id}"
        elif args.cmd == "rotate":
            op_rotate(table, args.id, args.finish)
            msg = (f"{args.id} 已只留最新那把密钥" if args.finish else
                   f"{args.id} 已追加新密钥（新旧并存）。show-secret 装进设备，签票日志里它的 key=0 后再 rotate --finish")
        elif args.cmd == "set-rooms":
            op_set_rooms(table, args.id, parse_rooms(args.rooms))
            msg = f"{args.id} 房间白名单已改"
        elif args.cmd == "rollback":
            table = store.load_version(args.version)
            msg = f"已把版本 {args.version} 的内容写成新版本"
        else:  # pragma: no cover
            raise SystemExit(f"未知命令 {args.cmd}")
    except (KeyError, ValueError) as e:
        raise SystemExit(str(e).strip("'\""))

    validate(table)
    where = store.save(table, ver)
    print(f"{msg}\n写入：{where}")
    if not args.file:
        print(RELOAD_HINT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
