"""scripts/precommit-scan.py 的单测。

假凭据一律拼出来，免得这份测试文件自己被扫描拦下。
"""

import importlib.util
import io
import subprocess
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "precommit_scan", Path(__file__).parent.parent / "scripts" / "precommit-scan.py")
PS = importlib.util.module_from_spec(_SPEC)
sys.modules["precommit_scan"] = PS
_SPEC.loader.exec_module(PS)

FAKE_GOOGLE_KEY = "AI" + "za" + "Sy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r"  # precommit: allow
FAKE_GH = "gh" + "p_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jL5"  # precommit: allow
FAKE_PEM = "-----BEGIN " + "RSA PRIVATE KEY-----"
FAKE_IP = ".".join(["10", "128", "0", "7"])
PRIVATE_WORD = "acme" + "-secret-project"


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "t")
    (r / "base.txt").write_text("hello\n")
    _git(r, "add", "base.txt")
    _git(r, "commit", "-qm", "base")
    return r


@pytest.fixture
def denylist(tmp_path):
    p = tmp_path / "deny.txt"
    p.write_text("# 注释行\n\n" + r"\bacme-secret-project\b" + "\n")
    return p


def _stage(repo, name, text):
    (repo / name).write_text(text)
    _git(repo, "add", name)


def _run(repo, deny, all_files=False):
    out = io.StringIO()
    rc = PS.run(all_files, deny, cwd=str(repo), out=out)
    return rc, out.getvalue()


@pytest.mark.parametrize("secret,rule", [
    (FAKE_GOOGLE_KEY, "google-api-key"),
    (FAKE_GH, "github-token"),
    (FAKE_PEM, "private-key-block"),
    (FAKE_IP, "private-ip"),
])
def test_credential_blocks(repo, denylist, secret, rule):
    _stage(repo, "a.py", f'x = "{secret}"\n')
    rc, out = _run(repo, denylist)
    assert rc == 1
    assert f"a.py:1  [{rule}]" in out
    assert secret not in out  # 命中内容必须打码


def test_only_added_lines_are_scanned(repo, denylist):
    # 已经在 HEAD 里的旧内容不算，新增的干净行不拦
    (repo / "base.txt").write_text("hello\nworld\n")
    _git(repo, "add", "base.txt")
    rc, out = _run(repo, denylist)
    assert rc == 0, out


def test_line_number_points_at_added_line(repo, denylist):
    _stage(repo, "b.md", "one\ntwo\n" + PRIVATE_WORD + "\n")
    rc, out = _run(repo, denylist)
    assert rc == 1
    assert "b.md:3  [denylist:3]" in out
    assert PRIVATE_WORD not in out


def test_denylist_is_case_insensitive(repo, denylist):
    _stage(repo, "c.md", PRIVATE_WORD.upper() + "\n")
    rc, _ = _run(repo, denylist)
    assert rc == 1


def test_allow_comment_skips_line(repo, denylist):
    _stage(repo, "d.py", f'x = "{FAKE_GH}"  # precommit: allow\n'
                         f"<!-- {PRIVATE_WORD} -->  <!-- precommit: allow -->\n")
    rc, out = _run(repo, denylist)
    assert rc == 0, out


def test_missing_denylist_degrades_to_public_rules(repo, tmp_path, capsys):
    missing = tmp_path / "nope.txt"
    _stage(repo, "e.md", PRIVATE_WORD + "\n")
    rc, _ = _run(repo, missing)
    assert rc == 0  # 私有词没词表可查，放过
    assert "私有词表不存在" in capsys.readouterr().err

    _stage(repo, "f.py", f'k = "{FAKE_GOOGLE_KEY}"\n')
    rc, out = _run(repo, missing)
    assert rc == 1  # 通用规则照跑
    assert "google-api-key" in out


def test_address_only_warns(repo, denylist):
    _stage(repo, "g.md", "住在 示例道 12 号\nLives at 221 Baker Street\n")  # precommit: allow
    rc, out = _run(repo, denylist)
    assert rc == 0
    assert "WARN" in out and "street-address-zh" in out and "street-address-en" in out


def test_denylist_file_itself_is_forbidden(repo, denylist):
    _stage(repo, "precommit-denylist.txt", "# empty\n")
    rc, out = _run(repo, denylist)
    assert rc == 1
    assert "forbidden-file" in out


def test_all_files_mode_scans_tracked_content(repo, denylist):
    (repo / "h.md").write_text("ok\n" + PRIVATE_WORD + "\n")
    _git(repo, "add", "h.md")
    _git(repo, "commit", "-qm", "h", "--no-verify")
    rc, out = _run(repo, denylist, all_files=True)
    assert rc == 1
    assert "h.md:2" in out


def test_high_entropy_vs_identifiers():
    assert PS.high_entropy_tokens("t = " + "Zk8Qw2Lp" + "X9vR4mTb" + "N6cY1hJd" + "F3sG7aE5")
    assert not PS.high_entropy_tokens("class P2ImMessageReceiveV1Handler: pass")
    assert not PS.high_entropy_tokens("$TPU_PRIVATE_KNOWLEDGE_DIR/06-memory.md")
    assert not PS.high_entropy_tokens('id = "toolu_vrtx_01' + 'LSypjo4i4af7LCBLECcBvY"')


def test_placeholders_not_flagged():
    line = "serviceAccount:service-PROJECT_NUMBER@gcp-sa-x.iam.gserviceaccount.com 10.0.0.11"
    assert PS.scan_line("x", 1, line, PS.PUBLIC_RULES) == []
