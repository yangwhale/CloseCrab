#!/usr/bin/env python3
"""「没合成出来」的回复记录（`playback/unsynth.py`，第 9 批 9b 从 `app/history_audio.py` 挪下来）。

要钉住的：
  1. 挪完以后磁盘目录、logger 名跟挪之前一样（新旧代码读写同一份数据，回滚不用迁移）
  2. `app/history_audio` 上的旧名字跟 playback 里是同一个对象（`cc.audio` / `cc.audio.regen` 照旧用）
  3. 播放这一层自己就能写、清这份记录：说话队列记一笔、重播缓存写好以后清掉，
     整个过程不 import 任何 `closecrab.app.*`（子进程里跑，跟别的测试隔离）
  4. 记录的读写语义：过期、非法 fid、重复清

跑法：`python3 -m pytest -q tests/test_unsynth.py`。
"""
import os
import subprocess
import sys
import textwrap
import time

from closecrab.playback import unsynth as U


def test_disk_dir_and_logger_unchanged():
    assert U.UNSYNTH_DIR == os.path.expanduser("~/.closecrab/reply-unsynth")
    assert U.UNSYNTH_KEEP_DAYS == 7 and U.UNSYNTH_KEEP_MAX == 500
    assert U.log.name == "closecrab.voice.app_audio"


def test_history_audio_reexports_same_objects():
    from closecrab.app import history_audio as A
    for name in ("note_unsynthesized", "unsynthesized", "clear_unsynthesized"):
        assert getattr(A, name) is getattr(U, name), name


def test_note_read_clear_and_expiry(tmp_path):
    root = str(tmp_path)
    assert U.note_unsynthesized("f1", "原文", "补不全", root=root)
    rec = U.unsynthesized("f1", root=root)
    assert rec["text"] == "原文" and rec["why"] == "补不全"
    assert U.unsynthesized("f1", root=root, now=time.time() + 8 * 86400) is None, "过了 7 天按过期"
    U.clear_unsynthesized("f1", root=root)
    assert U.unsynthesized("f1", root=root) is None
    U.clear_unsynthesized("f1", root=root)   # 再清一次不抛


def test_bad_fid_never_touches_disk(tmp_path):
    assert U.note_unsynthesized("../x", "t", root=str(tmp_path)) is False
    assert U.unsynthesized("../x", root=str(tmp_path)) is None
    assert os.listdir(tmp_path) == []


def test_prune_keeps_newest_max(tmp_path, monkeypatch):
    monkeypatch.setattr(U, "UNSYNTH_KEEP_MAX", 2)
    for i in range(4):
        U.note_unsynthesized(f"p{i}", "t", root=str(tmp_path))
        os.utime(tmp_path / f"p{i}.json", (1000 + i, time.time() - 100 + i))
    U._prune_unsynth(str(tmp_path))
    assert sorted(os.listdir(tmp_path)) == ["p2.json", "p3.json"]


def test_playback_writes_and_clears_without_app(tmp_path):
    code = textwrap.dedent(f"""
        import sys
        from closecrab.playback import replay_buf, speak_queue, unsynth
        unsynth.UNSYNTH_DIR = {str(tmp_path / "unsynth")!r}
        replay_buf._BUF_DIR = {str(tmp_path / "buf")!r}
        speak_queue._note_unsynthesized("fq1", "[thinking] 能起。", "合成失败：测试")
        assert unsynth.unsynthesized("fq1")["text"] == "[thinking] 能起。", "说话队列记下了"
        replay_buf._write_buf_file("fq1", b"\\x02" * 400)
        assert unsynth.unsynthesized("fq1") is None, "有完整音频了就不再是「没合成」"
        bad = sorted(m for m in sys.modules if m.startswith("closecrab.app"))
        assert not bad, bad
        print("ok")
    """)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip().endswith("ok"), r.stdout + r.stderr
