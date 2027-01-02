#!/usr/bin/env python3
"""附件标记抹路径和附件文件名（`core/attach_markers.py`，第 9 批 9a 从 `app/files.py` 挪下来）。

要钉住的：
  1. `scrub_markers`：飞书 `[Attached …(saved at /…)]` 换成「[图片] 名」/「[文件] 名」，路径不留；
     后面跟的 `[NOTE: …]` 一并吃掉；下载失败的图换成「[图片下载失败]」；返回值带换了几处
  2. `sanitize_name`：防路径穿越、去掉会搅乱标记的括号、保留名加前缀、截长
  3. `app_files` 上的旧名字跟 core 里是同一个对象（调用方 `app_files.scrub_markers` 不用改）
  4. core 这一层不反向依赖 app：单独 import 不会把 `closecrab.app.*` 带进来

跑法：`python3 -m pytest -q tests/test_attach_markers.py`。
"""
import subprocess
import sys

from closecrab.core import attach_markers as M


def test_scrub_replaces_markers_and_counts():
    t = "💬 飞书：看\n[Attached file: a.jpg (saved at /tmp/feishu_1.jpg)] [NOTE: x]\n[Attached file: b.mp4 (saved at /tmp/f.mp4)]"
    out, n = M.scrub_markers(t)
    assert n == 2 and out == "💬 飞书：看\n[图片] a.jpg\n[文件] b.mp4"


def test_scrub_image_word_and_failed_download():
    out, n = M.scrub_markers("[Attached image: 截图 (saved at /tmp/x)] [Failed to download image: boom]")
    assert out == "[图片] 截图 [图片下载失败]" and n == 2
    assert "/tmp" not in out


def test_scrub_plain_text_and_none_untouched():
    assert M.scrub_markers("没有标记 (saved at nothing)") == ("没有标记 (saved at nothing)", 0)
    assert M.scrub_markers(None) == ("", 0)


def test_sanitize_name_blocks_traversal_and_marker_breakers():
    assert M.sanitize_name("../../etc/passwd") == "passwd"
    assert M.sanitize_name("a (saved at x).png") == "a _saved at x_.png"
    assert M.sanitize_name("meta.json") == "_meta.json"
    assert M.sanitize_name("thumb.jpg") == "_thumb.jpg"
    assert M.sanitize_name("") == "file"
    assert M.sanitize_name("", fallback="image.jpg") == "image.jpg"
    assert len(M.sanitize_name("x" * 500 + ".pdf")) <= 120


def test_app_files_reexports_same_objects():
    from closecrab.app import files as AF
    for name in ("scrub_markers", "sanitize_name", "MARKER_RE", "_FAILED_IMG_RE", "IMAGE_EXTS", "_RESERVED",
                 "_META", "_THUMB", "_MODEL"):
        assert getattr(AF, name) is getattr(M, name), name


def test_core_module_does_not_pull_in_app():
    code = ("import sys; import closecrab.core.attach_markers; "
            "bad = [m for m in sys.modules if m.startswith('closecrab.app')]; "
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
