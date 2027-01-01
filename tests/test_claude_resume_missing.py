#!/usr/bin/env python3
"""会话转写被 CLI 定期清理后，ClaudeCodeWorker 不再 --resume 一个不存在的会话。"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from closecrab.workers import claude_code as C  # noqa: E402


def test_transcript_check():
    with tempfile.TemporaryDirectory() as d:
        old = os.environ.get("CLAUDE_CONFIG_DIR")
        os.environ["CLAUDE_CONFIG_DIR"] = d
        try:
            assert C._session_transcript_exists("abc")          # 没有 projects 目录：拿不准，当作有
            os.makedirs(os.path.join(d, "projects", "-home-x"))
            assert not C._session_transcript_exists("abc")
            open(os.path.join(d, "projects", "-home-x", "abc.jsonl"), "w").close()
            assert C._session_transcript_exists("abc")
        finally:
            if old is None:
                os.environ.pop("CLAUDE_CONFIG_DIR", None)
            else:
                os.environ["CLAUDE_CONFIG_DIR"] = old


if __name__ == "__main__":
    test_transcript_check()
    print("ok")
