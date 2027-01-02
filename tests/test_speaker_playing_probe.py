#!/usr/bin/env python3
"""LiveKit 音轨的「播放器还在播吗」探针（第 9 批 9c，消掉 R10：`livekit.speaker → playback.output`）。

要钉住的：
  1. `speaker._still_playing()` 只问探针：没挂 → 假；挂了返回真 → 真；探针抛异常 → 按假（不让轨一直开着）
  2. `output.get_player()` 建播放器时把 `output.player_sounding` 挂上去
  3. `player_sounding` 的判据：播放器有段在播才算，暂停不算
  4. livekit.speaker 不再 import playback：单独 import 它、调 `_still_playing()`，`sys.modules` 里没有 `closecrab.playback.*`

跑法：`python3 -m pytest -q tests/test_speaker_playing_probe.py`。不起 LiveKit。
"""
import subprocess
import sys

import pytest

from closecrab.livekit import speaker as S


@pytest.fixture(autouse=True)
def _restore_probe():
    saved = S._playing_probe
    yield
    S.set_playing_probe(saved)


def test_no_probe_means_not_playing():
    S.set_playing_probe(None)
    assert S._still_playing() is False


def test_probe_true_and_false():
    S.set_playing_probe(lambda: True)
    assert S._still_playing() is True
    S.set_playing_probe(lambda: 0)
    assert S._still_playing() is False


def test_probe_raising_counts_as_not_playing():
    def boom():
        raise RuntimeError("播放器坏了")
    S.set_playing_probe(boom)
    assert S._still_playing() is False


def test_get_player_installs_probe(monkeypatch):
    from closecrab.playback import output as P
    made = []

    class FakePlayer:
        is_paused = False

        def __init__(self, sinks, on_progress=None):
            made.append(self)
            self.pr = None

        def start(self):
            pass

        def progress(self):
            return self.pr

    monkeypatch.setattr(P, "UnifiedPlayer", FakePlayer)
    monkeypatch.setattr(P, "_player", None)
    S.set_playing_probe(None)
    pl = P.get_player()
    assert made == [pl]
    assert S._playing_probe is P.player_sounding
    assert S._still_playing() is False, "播放器里没段"
    pl.pr = (1.0, 5.0, True, "f1")
    assert S._still_playing() is True, "有段在播"
    pl.is_paused = True
    assert S._still_playing() is False, "暂停算不在播"
    P.get_player()
    assert made == [pl], "单例只建一次"


def test_speaker_does_not_import_playback():
    code = ("import sys; from closecrab.livekit import speaker; speaker._still_playing(); "
            "bad = sorted(m for m in sys.modules if m.startswith('closecrab.playback')); "
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
