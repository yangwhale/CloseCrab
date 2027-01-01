#!/usr/bin/env python3
"""本地一键版（scripts/local-stack.sh + local-stack-seed.py + display_name）单测。"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys

sys.path.insert(0, ".")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STACK_SH = os.path.join(ROOT, "scripts", "local-stack.sh")
SEED_PY = os.path.join(ROOT, "scripts", "local-stack-seed.py")


def _load_seed():
    spec = importlib.util.spec_from_file_location("local_stack_seed", SEED_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _bash_helper(tmp_path, snippet: str) -> subprocess.CompletedProcess:
    # 去掉脚本末尾的命令分发入口，仅加载函数定义以便隔离测试 init_stack / sh_quote / valid_name
    lines = open(STACK_SH, encoding="utf-8").read().splitlines()
    cut = next(i for i, ln in enumerate(lines) if ln.startswith("# ── 入口"))
    lib = tmp_path / "local-stack-lib.sh"
    lib.write_text("\n".join(lines[:cut]) + "\n", encoding="utf-8")
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["CLOSECRAB_LOCAL_HOME"] = str(tmp_path / ".closecrab-local")
    env["GOOGLE_CLOUD_PROJECT"] = "demo-test-proj"
    return subprocess.run(
        ["/bin/bash", "-c", f'source "{lib}"\n{snippet}'],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def test_local_stack_bash_syntax_and_help():
    subprocess.run(["/bin/bash", "-n", STACK_SH], check=True)
    res = subprocess.run(["/bin/bash", STACK_SH, "--help"], capture_output=True, text=True, check=True)
    assert "--display-name" in res.stdout


def test_init_stack_english_id_with_chinese_display_name(tmp_path):
    res = _bash_helper(tmp_path, """
set_paths damai
init_stack "大麦"
printf 'FIRST:%s|%s|%s\\n' "$NAME" "$ROOM" "$DISPLAY_NAME"
# 模拟后续不带参数重新加载 stack.env
NAME=""; ROOM=""; DISPLAY_NAME=""
set_paths damai
init_stack ""
printf 'SECOND:%s|%s|%s\\n' "$NAME" "$ROOM" "$DISPLAY_NAME"
""")
    assert "FIRST:damai|damai|大麦" in res.stdout
    assert "SECOND:damai|damai|大麦" in res.stdout


def test_init_stack_display_name_with_spaces_and_apostrophe(tmp_path):
    res = _bash_helper(tmp_path, """
set_paths bot1
init_stack "Bob's Bot"
NAME=""; ROOM=""; DISPLAY_NAME=""
load_stack_env
printf 'GOT:%s|%s\\n' "$NAME" "$DISPLAY_NAME"
""")
    assert "GOT:bot1|Bob's Bot" in res.stdout


def test_init_stack_direct_chinese_name_still_works(tmp_path):
    res = _bash_helper(tmp_path, """
valid_name "中文助手" || exit 9
set_paths "中文助手"
init_stack ""
NAME=""; ROOM=""; DISPLAY_NAME=""
load_stack_env
printf 'CN:%s|%s|%s\\n' "$NAME" "$ROOM" "$DISPLAY_NAME"
""")
    assert "CN:中文助手|中文助手|中文助手" in res.stdout


class _FakeSnap:
    def __init__(self, data):
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class _FakeDoc:
    def __init__(self, store, key):
        self._store = store
        self._key = key

    def get(self):
        return _FakeSnap(self._store.get(self._key))

    def set(self, data, merge=False):
        if merge and self._key in self._store:
            cur = dict(self._store[self._key])
            for k, v in data.items():
                if isinstance(v, dict) and isinstance(cur.get(k), dict):
                    cur[k] = {**cur[k], **v}
                else:
                    cur[k] = v
            self._store[self._key] = cur
        else:
            self._store[self._key] = dict(data)

    def update(self, data):
        cur = dict(self._store.get(self._key) or {})
        for k, v in data.items():
            if "." in k:
                a, b = k.split(".", 1)
                cur.setdefault(a, {})[b] = v
            else:
                cur[k] = v
        self._store[self._key] = cur


class _FakeCol:
    def __init__(self, store, col):
        self._store = store
        self._col = col

    def document(self, doc_id):
        return _FakeDoc(self._store, f"{self._col}/{doc_id}")


class _FakeDB:
    def __init__(self):
        self.store: dict[str, dict] = {}

    def collection(self, col):
        return _FakeCol(self.store, col)


def test_seed_english_id_and_direct_chinese_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    seed_mod = _load_seed()

    db1 = _FakeDB()
    seed_mod.seed(
        db1, name="damai", room="damai", display_name="大麦",
        model="auto", voice="Orus",
        livekit_url="ws://127.0.0.1:7880", api_key="lk-local", vertex_project="demo-p",
    )
    assert db1.store["bots/damai"]["display_name"] == "大麦"
    assert db1.store["rooms/damai"]["room"] == "damai"
    assert db1.store["rooms/damai"]["bot"] == "damai"
    assert db1.store["rooms/damai"]["display_name"] == "大麦"
    assert (tmp_path / ".claude/closecrab/damai/user_chats.json").is_file()

    db2 = _FakeDB()
    seed_mod.seed(
        db2, name="中文助手", room="中文助手", display_name="中文助手",
        model="auto", voice="Orus",
        livekit_url="ws://127.0.0.1:7880", api_key="lk-local", vertex_project="demo-p",
    )
    assert db2.store["bots/中文助手"]["display_name"] == "中文助手"
    assert db2.store["rooms/中文助手"]["room"] == "中文助手"
    assert (tmp_path / ".claude/closecrab/中文助手/user_chats.json").is_file()


def test_build_system_prompt_prefers_display_name():
    from closecrab.system_prompt import build_system_prompt
    p1 = build_system_prompt("damai", channel_type="feishu", display_name="大麦")
    assert "你的名字是 **大麦**。" in p1
    p2 = build_system_prompt("damai", channel_type="feishu")
    assert "你的名字是 **damai**。" in p2
