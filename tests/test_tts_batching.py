#!/usr/bin/env python3
"""TTS 分批 / 直播重播 / 进度显示 —— 2026-09-17 那条播报丢了 125 秒的回归。

## 那天发生了什么（三个 bug 串成一条链）

一条 827 字的语音播报，用户只听到前 16 秒，后面全没了。日志复盘：

    TTS 分批: 827c → 6 批 (首批 27c)
    批 #1  27c  1780ms → 3.5s 音频
    批 #2  27c  1945ms → 3.6s
    批 #3  45c  3108ms → 8.8s          ← 到这里一共 15.9s
    批 #4 299c 13689ms → 53.6s         ← 生成要 13.7s，而余量只有 ~10.9s
    ...
    [voice-progress] patch note='15/16s'          ← 看着像播完了
    Card action: voice_replay                     ← 用户按了重播
    [voice-progress] 播放结束退出 15.9/15.9199375  ← 整条只剩 16 秒

1. **分批一步从 45 跳到 299** → 生成追不上播放，第 16 秒起卡住干等。
2. **进度条拿「已落盘」当总长** → 显示 `15/16s`，看着就是播完了。
3. **`replay()` 无条件把目标重建成定长轨** → 写句柄被关、`live` 翻假，
   后续 `feed()` 第一行就 return，**剩下的音频连磁盘都没写进去**。

三条单独看都像小毛病，串起来是「整段回复静默消失，日志无一行报错」。

⚠️ 这份测试不导入 `discord_voice_sidecar` / `player`（它们拖 discord、genai
   和一条播放线程），直接从源码抠纯函数 exec —— 被测的都没有外部依赖。
"""
import io
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Callable

import pytest

ok = fail = 0


def check(name, cond, detail=""):
    global ok, fail
    if cond:
        ok += 1
        print("  ✅", name)
    else:
        fail += 1
        print("  ❌", name, f"— {detail}" if detail else "")
        _failed.append(f"{name} — {detail}" if detail else name)


_failed: list = []


def _done():
    """一个 test_ 里所有 check 跑完再判：失败的条目一起列出来。"""
    bad = list(_failed)
    _failed.clear()
    assert not bad, "失败：\n" + "\n".join(bad)


# ── 把分批那几个纯函数抠出来 ──────────────────────────────────────────
SRC_DVS = "closecrab/voice/discord_voice_sidecar.py"
SRC_PL = "closecrab/voice/player.py"
src = ns = plan = cap_for = None
GEN_FIXED = GEN_PC = AUDIO_PC = MAXB = MINB = None


@pytest.fixture(scope="module", autouse=True)
def _extract_batching():
    """导入时不抠源码（找不到函数算用例失败，不是收集报错）。"""
    global src, ns, plan, cap_for, GEN_FIXED, GEN_PC, AUDIO_PC, MAXB, MINB
    src = io.open(SRC_DVS, encoding="utf-8").read()
    ns = {"re": re}
    for _name in ("_SENT_SPLIT_RE", "_SOLO_UNTIL_CHARS", "_MAX_BATCH_CHARS",
                  "_MIN_BATCH_CHARS", "_GEN_FIXED_S", "_GEN_PER_CHAR_S",
                  "_AUDIO_PER_CHAR_S", "_LEAD_SAFETY", "_MIN_SOLO_SPEAKABLE", "_NON_SPEAKABLE_RE"):
        _m = re.search(rf"^{_name} = ([^\n#]+)", src, re.M)
        assert _m, f"{_name} 不见了 —— 是不是被改名了？"
        exec(f"{_name} = {_m.group(1).strip()}", ns)
    for _fn in ("_speakable_len", "_batch_cap_for_lead", "_plan_tts_batches"):
        _m = re.search(rf"^def {_fn}\(.*?\n(?=\S)", src, re.M | re.S)
        assert _m, f"{_fn} 不见了"
        exec(_m.group(0), ns)

    plan = ns["_plan_tts_batches"]
    cap_for = ns["_batch_cap_for_lead"]
    GEN_FIXED, GEN_PC = ns["_GEN_FIXED_S"], ns["_GEN_PER_CHAR_S"]
    AUDIO_PC, MAXB, MINB = ns["_AUDIO_PER_CHAR_S"], ns["_MAX_BATCH_CHARS"], ns["_MIN_BATCH_CHARS"]


def _track_ns(psrc):
    """从 player.py 抠出 `_Track` dataclass（replay / 抢占告警两节都要用）。"""
    _m = re.search(r"^@dataclass\nclass _Track:.*?\n(?=\n*(?:@|class |def ))", psrc, re.M | re.S)
    assert _m, "_Track 不见了"
    pns: dict = {"dataclass": dataclass, "field": field, "threading": threading,
                 "Callable": Callable, "os": os}
    exec("from dataclasses import dataclass, field\nimport threading, os\n" + _m.group(0), pns)
    return pns


def underrun_seconds(sizes):
    """按经验模型模拟播放，返回累计欠载秒数。

    这就是那天出事的判据本身：生成第 k+1 批耗时若超过当前余量，中间那段
    时间播放器没东西可放 —— 用户听到的是「说着说着没声了」。
    """
    lead = total_under = 0.0
    for i, n in enumerate(sizes):
        gen, audio = GEN_FIXED + n * GEN_PC, n * AUDIO_PC
        if i == 0:
            lead = audio          # 第一批生成完才起播，不消耗余量
            continue
        if gen > lead:
            total_under += gen - lead
        lead = max(0.0, lead - gen) + audio
    return total_under




def test_batch_real_incident():
    _failed.clear()
    print("\n── 分批：真实事故文本不再欠载 ──")

    # 那天那条播报的形状：一段情绪标签开头的短句 + 一串长段落。
    REAL = (
        "[cheerfully] 四条全修完了，已经提交推送。\n\n"
        "[thinking] 最值钱的收获是我差点写反的那条。查完 Apple 文档才发现，"
        "自定义字体那条路是会跟系统字号缩放的，反而系统字体那条不跟。\n\n"
        "[realization] 所以那个手写体开关，其实偷偷改变了整个界面跟不跟用户的字号设置。"
        "关着的时候用户把字调大我们纹丝不动，开着的时候字会长但方块是写死的五十四点，"
        "名字直接被截掉。两头都错，方向还相反。\n\n"
        "[casually] 现在两条路统一关掉字体自带的缩放，改成方块和字用同一个系数一起长。"
        "方块行本来就能横滑，长出去可以滚，所以不用卡上限。\n\n"
        "[focus] 减弱动态效果那条，原来十二个文件里只有极光一个真做了。"
        "我加了一层统一拦截，替换了二十个调用点。\n\n"
        "[contemplative] 这里有个讲究，不能一刀切全关。那个开关针对的是头晕，"
        "淡入淡出不在其列，直接不动反而会让切换变成硬跳，看着像卡了。"
        "所以分成两档，状态切换退化成淡出，纯装饰的转圈流光才彻底停。\n\n"
        "[amused] 转圈那个还得单独处理，停下来看着像死机，我给它换成了呼吸。"
        "音量柱保留，因为柱子的抖动本身就是内容，删了等于把信息删了。\n\n"
        "[seriously] VoiceOver 那条问题最实在。双击静音和长按换图标这两个手势被"
        "VoiceOver 自己接管了，根本传不到我们代码里。也就是说这两个功能对他们是缺失的，"
        "而界面上看不出任何异样。补了两个命名动作。\n\n"
        "[thinking] 验证做了三层。四十九个文件语法全过；给新加的动画修饰符建了个"
        "最小类型桩做真类型检查；判定逻辑抽成纯函数，五十六条测试，变异全杀。"
    )

    sizes = [len(b) for b in plan(REAL)]
    u_new = underrun_seconds(sizes)
    u_old = underrun_seconds([27, 27, 45, 299, 290, 119])   # 日志里实际那次
    print(f"     新分批 {sizes}")
    check("真实事故文本零欠载", u_new == 0, f"欠载 {u_new:.1f}s")
    check("旧分批在同一模型下确实会欠载（说明这个判据有分辨力）", u_old > 1,
          f"旧只欠载 {u_old:.1f}s，判据可能失效")

    print("\n── 分批：不变量 ──")

    check("不丢字", "".join(plan(REAL)) == "".join(
        s for s in ns["_SENT_SPLIT_RE"].split(REAL) if s and s.strip()))
    check("没有空批", all(b.strip() for b in plan(REAL)))
    check("首批足够小（首字延迟）", len(plan(REAL)[0]) <= ns["_SOLO_UNTIL_CHARS"] + 20,
          f"首批 {len(plan(REAL)[0])}c")

    # 长度递增：余量滚雪球，批就该越来越大（最后一批是收尾，不参与）
    mid = sizes[:-1]
    check("批长单调不减（余量滚雪球）", all(a <= b for a, b in zip(mid, mid[1:])),
          f"{mid}")
    _done()


def test_batch_edge_inputs():
    _failed.clear()
    print("\n── 分批：边界输入 ──")
    check("空串 → 空列表", plan("") == [])
    check("纯空白 → 空列表", plan("   \n  ") == [])
    check("单句不切", len(plan("就一句话。")) == 1)
    long_one = "啊" * 900 + "。"      # 一个句子就超上限：不能死循环，也不能丢
    out = plan(long_one)
    check("超长单句不死循环且不丢字", "".join(out) == long_one, f"{[len(b) for b in out]}")
    no_punct = "没有任何句末标点的一长串文字" * 40
    check("完全没有标点也能出批", len(plan(no_punct)) >= 1)
    _done()


def test_cap_clamped():
    _failed.clear()
    print("\n── cap：夹在上下限之间 ──")
    check("余量为 0 时取下限（不切碎）", cap_for(0.0) == MINB)
    check("余量为负也取下限", cap_for(-5.0) == MINB)
    check("余量极大时封顶", cap_for(10_000.0) == MAXB)
    check("cap 对余量单调不减", all(
        cap_for(x) <= cap_for(x + 1) for x in range(0, 200, 7)))

    # ── replay：正在生成的那一段只能倒带 ────────────────────────────────
    _done()


def test_replay_rewinds_live():
    _failed.clear()
    print("\n── replay：直播段倒带而不是冻结 ──")

    psrc = io.open(SRC_PL, encoding="utf-8").read()

    pns = _track_ns(psrc)

    _m = re.search(r"^    def replay\(self, fid: str\) -> bool:.*?\n(?=    def )", psrc, re.M | re.S)
    assert _m, "replay 不见了"

    PLAYING, IDLE = "playing", "idle"


    class _FakePlayer:
        """只搭 replay 摸得到的那几个成员。"""

        def __init__(self, track, tmpdir):
            self._track = track
            self._lock = threading.RLock()
            self._state = PLAYING
            self._tmpdir = tmpdir
            self.closed_handles = False
            self.reported = 0

        def _buf_path(self, fid):
            return os.path.join(self._tmpdir, f"{fid}.pcm")

        def _close_handles(self):
            self.closed_handles = True
            t = self._track
            for h in (t.fh, t._w):
                if h is not None:
                    h.close()
            t.fh = t._w = None

        def _report(self):
            self.reported += 1


    _log_stub = type("L", (), {"info": staticmethod(lambda *a, **k: None),
                               "warning": staticmethod(lambda *a, **k: None)})()
    exec("class _P:\n" + _m.group(0),
         {"_Track": pns["_Track"], "os": os, "log": _log_stub,
          "PLAYING": PLAYING, "IDLE": IDLE}, pns)
    _FakePlayer.replay = pns["_P"].replay

    with tempfile.TemporaryDirectory() as td:
        fid = "abc123"
        path = os.path.join(td, f"{fid}.pcm")
        with open(path, "wb") as f:
            f.write(b"\x01" * 4000)

        # 场景一：重播**正在生成**的这一段
        w = open(path, "r+b")
        w.seek(0, os.SEEK_END)
        r = open(path, "rb")
        r.read(2000)                      # 已经播了一半
        live = pns["_Track"](fid=fid, path=path, pos=2000, live=True, total=4000, fh=r, _w=w)
        p = _FakePlayer(live, td)
        res = p.replay(fid)

        check("直播段重播返回 True", res is True)
        check("⭐ live 保持为真（不冻结）", p._track.live is True,
              "翻成 False 后续 feed() 会静默丢弃全部音频")
        check("⭐ 写句柄还活着", p._track._w is not None and not p._track._w.closed,
              "写句柄被关 → 剩下的音频连磁盘都写不进去")
        check("⭐ 没有走 _close_handles", p.closed_handles is False)
        check("位置倒回开头", p._track.pos == 0)
        check("读句柄也倒回开头", p._track.fh.tell() == 0)
        check("total 未被文件当前大小覆盖", p._track.total == 4000)
        check("上报了一次进度", p.reported == 1)
        w.close(); r.close()

        # 场景二：重播一段**已经生成完**的旧录音 —— 旧行为必须原样保留
        old = pns["_Track"](fid="other", path=os.path.join(td, "other.pcm"),
                            live=False, total=0, fh=None, _w=None)
        with open(os.path.join(td, "other.pcm"), "wb") as f:
            f.write(b"\x02" * 800)
        p2 = _FakePlayer(old, td)
        check("定长段重播返回 True", p2.replay(fid) is True)
        check("定长段重建为非 live", p2._track.live is False)
        check("定长段 total 取文件大小", p2._track.total == 4000)
        check("定长段位置归零", p2._track.pos == 0)

        # 场景三：文件不存在
        p3 = _FakePlayer(pns["_Track"](), td)
        check("不存在的 fid 返回 False", p3.replay("nope") is False)

    # ── 进度显示：总长未知时不许编分母 ──────────────────────────────────
    _done()


def test_progress_text_no_fake_total():
    _failed.clear()
    print("\n── 进度文案：生成中不显示假分母 ──")

    fsrc = io.open("closecrab/channels/host.py", encoding="utf-8").read()
    _m = re.search(r"^    def _fmt_progress_note\(.*?\n(?=    (?:@|def |async def ))",
                   fsrc, re.M | re.S)
    assert _m, "_fmt_progress_note 不见了"
    fns: dict = {}
    exec("class _C:\n" + _m.group(0).replace("    @staticmethod\n", ""), fns)
    fmt = fns["_C"]._fmt_progress_note
    if not callable(fmt):
        fmt = fmt.__func__

    check("⭐ 总长未知时不出现斜杠（那是假分母）", "/" not in fmt(15.0, 0.0, True),
          f"得到 {fmt(15.0, 0.0, True)!r}")
    check("总长未知但仍显示已播秒数", "15" in fmt(15.0, 0.0, True))
    check("刚开始（不足 1 秒）也不报假分母", "/" not in fmt(0.2, 0.0, True))
    check("总长已知时照旧显示分数", fmt(15.0, 141.0, True) == "15/141s")
    check("播完显示相等分数", fmt(141.0, 141.0, False) == "141/141s")

    # ── _report 侧：live 时上报 total=0 ─────────────────────────────────
    _done()


def test_report_live_total_zero():
    _failed.clear()
    psrc = io.open(SRC_PL, encoding="utf-8").read()
    print("\n── _report：live 阶段上报 total=0 ──")
    _m = re.search(r"total = 0 if t\.live else t\.total", psrc)
    check("⭐ _report 里 live 时把 total 归零", _m is not None,
          "没有这一行，卡片又会显示「已落盘长度」当总长")


    # ── 欠载观测：每条 yield 路径都必须记账 ────────────────────────────
    _done()


def test_underrun_observed_on_all_yields():
    _failed.clear()
    print("\n── 欠载观测：yield 路径全覆盖 ──")

    import ast

    tree = ast.parse(src)
    gen_fn = next((nd for nd in ast.walk(tree)
                   if isinstance(nd, (ast.AsyncFunctionDef, ast.FunctionDef))
                   and nd.name == "_gemini_tts_stream"), None)
    check("找得到 _gemini_tts_stream", gen_fn is not None)


    def _yield_stmts(node):
        """收集 (父语句列表, 下标) —— 只看语句级的 `yield X`。"""
        out = []
        for nd in ast.walk(node):
            body = getattr(nd, "body", None)
            for attr in ("body", "orelse", "finalbody"):
                seq = getattr(nd, attr, None)
                if not isinstance(seq, list):
                    continue
                for i, st in enumerate(seq):
                    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Yield):
                        out.append((seq, i, st.lineno))
        return out


    if gen_fn is not None:
        ys = _yield_stmts(gen_fn)
        check("至少找到 3 条 yield 路径", len(ys) >= 3, f"只找到 {len(ys)}")
        missing = []
        for seq, i, lineno in ys:
            prev = seq[i - 1] if i > 0 else None
            acced = (isinstance(prev, ast.Expr) and isinstance(prev.value, ast.Call)
                     and isinstance(prev.value.func, ast.Name)
                     and prev.value.func.id == "_acc")
            if not acced:
                missing.append(lineno)
        # ⭐ 漏一条 = 余量读数偏高 = 明明欠载了日志却说一切正常，
        #    比没有这个指标更坏（它会让人相信一个错的数）。
        check("⭐ 每条 yield 前面都有 _acc 记账", not missing,
              f"这些行的 yield 没记账: {missing}")

        logged = sum(1 for nd in ast.walk(gen_fn)
                     if isinstance(nd, ast.Call) and isinstance(nd.func, ast.Name)
                     and nd.func.id == "_log_lead")
        check("批边界有报余量", logged >= 2, f"只有 {logged} 处 _log_lead")

    check("欠载走 WARNING 而不是 INFO（要能被 grep / 告警抓到）",
          re.search(r'log\.warning\(\s*"TTS 欠载', src) is not None)


    # ── 自重启前必须等语音播完 ──────────────────────────────────────────
    _done()


def test_self_restart_waits_voice():
    _failed.clear()
    print("\n── 自重启：exit-42 前等语音 ──")

    import asyncio

    _m = re.search(r"^async def wait_voice_idle\(.*?\n(?=\S)", src, re.M | re.S)
    check("wait_voice_idle 还在", _m is not None)

    if _m:
        wns: dict = {"asyncio": asyncio,
                     "log": type("L", (), {"info": staticmethod(lambda *a, **k: None),
                                           "debug": staticmethod(lambda *a, **k: None),
                                           "warning": staticmethod(lambda *a, **k: None)})()}
        # 可控的假状态：队列长度 / 是否在说 / 播放器进度
        state = {"q": 0, "task": None, "prog": None, "active": False, "paused": False}
        wns["_speak_queue"] = type("Q", (), {"qsize": staticmethod(lambda: state["q"])})()
        wns["is_paused_for_user"] = lambda: state["paused"]
        wns["get_playback_progress"] = lambda: state["prog"]
        # _current_speak_task / _tts_active 在函数里是读全局，靠 exec 的 ns 提供
        exec(_m.group(0), wns)
        widle = wns["wait_voice_idle"]

        def run(timeout=2.0):
            wns["_current_speak_task"] = state["task"]
            wns["_tts_active"] = state["active"]
            return asyncio.run(widle(timeout=timeout, poll=0.01))

        # 全闲 → 立刻返回（两次采样，约 0.02s）
        state.update(q=0, task=None, prog=None, active=False)
        t = run()
        check("全闲时几乎立刻返回", t < 0.5, f"等了 {t:.2f}s")

        # 队列里还压着 → 一直等到超时
        state.update(q=3, task=None, prog=None, active=False)
        t = run(timeout=0.3)
        check("⭐ 队列非空时不放行", t >= 0.28, f"只等了 {t:.2f}s")

        # 正在说 → 等
        state.update(q=0, task=object(), prog=None, active=False)
        t = run(timeout=0.3)
        check("⭐ _do_speak 在跑时不放行", t >= 0.28, f"只等了 {t:.2f}s")

        # 播放器还在放 → 等（prog = (played, total, active, fid)）
        state.update(q=0, task=None, prog=(5.0, 0.0, True, "abc"), active=False)
        t = run(timeout=0.3)
        check("⭐ 播放器 active 时不放行", t >= 0.28, f"只等了 {t:.2f}s")

        # 生成还没结束（_tts_active）→ 等。这一条单独测：
        # 队列空、任务 None、播放器空档，全都成立，**只有它**能挡住 ——
        # 正是「批间空隙」那一瞬间的样子，漏了就会在批与批之间退出。
        state.update(q=0, task=None, prog=None, active=True)
        t = run(timeout=0.3)
        check("⭐ 批间空隙（_tts_active）也不放行", t >= 0.28, f"只等了 {t:.2f}s")

        # 播放器已停 → 放行
        state.update(q=0, task=None, prog=(9.0, 9.0, False, "abc"), active=False)
        t = run()
        check("播放器 active=False 时放行", t < 0.5, f"等了 {t:.2f}s")

        # ⭐ 双采样：第一次看着闲、第二次又忙起来 —— 不能放行。
        #
        # 这正是 `_speak_queue.get()` 取出 item 到 `_current_speak_task` 赋值
        # 之间那个窗口的样子。只采样一次就会**正好从那个缝里穿过去**，
        # 而且这种 race 在生产上是偶发的，事后根本复现不了。
        # 静态假状态测不出它，必须让状态在采样之间真的翻一次。
        seq = [None, (5.0, 0.0, True, "x"), (5.0, 0.0, True, "x")]
        calls = {"n": 0}

        def _flaky():
            i = calls["n"]
            calls["n"] += 1
            return seq[i] if i < len(seq) else (5.0, 0.0, True, "x")

        wns["get_playback_progress"] = _flaky
        state.update(q=0, task=None, prog=None, active=False)
        t = run(timeout=0.3)
        check("⭐ 第一次采样闲、第二次转忙 → 不放行", t >= 0.28, f"只等了 {t:.2f}s")
        wns["get_playback_progress"] = lambda: state["prog"]   # 还原

        # ⭐ 用户暂停着：那段卡在 wait_playout 里（任务非空、播放器 active），但没在出声 → 放行

        # （2027-01-01 小爱同学：暂停后没人按继续，自重启白等满 180s 上限）

        state.update(q=1, task=object(), prog=(20.0, 30.0, True, "abc"), active=False, paused=True)

        t = run(timeout=0.3)

        check("⭐ 用户暂停着时立刻放行", t < 0.1, f"等了 {t:.2f}s")

        state.update(paused=False)


        # 超时必须返回，不能挂死
        state.update(q=1, task=None, prog=None, active=False)
        t = run(timeout=0.2)
        check("超时一定返回（不挂死）", 0.18 <= t < 1.0, f"{t:.2f}s")

    # 调用点也要钉住 —— 函数还在但没人调等于没修
    # 2026-12-15 起自重启逻辑收进 core/self_restart.py（三个主通道共用）：
    # 飞书 _check_self_restart → consume_marker → _wait_voice_idle → get_client().wait_idle。
    fsrc2 = io.open("closecrab/channels/host.py", encoding="utf-8").read()
    ssrc = io.open("closecrab/core/self_restart.py", encoding="utf-8").read()
    _m = re.search(r"def _check_self_restart\(.*?\n(?=    (?:async )?def )", fsrc2, re.S)
    check("⭐ _check_self_restart 交给 consume_marker",
          _m is not None and re.search(r"await\s+_sr\.consume_marker\s*\(", _m.group(0)),
          "飞书收尾没接上共用的消费逻辑")
    _w = re.search(r"async def _wait_voice_idle\(.*?\n(?=(?:async )?def )", ssrc, re.S)
    # ⚠️ 必须断言**真的 await 了**，不能只看名字出现过 ——
    # 把 `waited = await ...wait_idle(...)` 换成 `waited = 0.0` 之后 import 行还在，
    # 只查名字的断言会照样绿。
    check("⭐ _wait_voice_idle 里真的 await 了 wait_idle",
          _w is not None and re.search(r"await\s+get_client\(\)\.wait_idle\s*\(", _w.group(0)),
          "加了函数但没接上，等于没修")
    _c = re.search(r"async def consume_marker\(.*", ssrc, re.S)
    check("⭐ consume_marker 里真的 await 了 _wait_voice_idle",
          _c is not None and re.search(r"await\s+_wait_voice_idle\s*\(", _c.group(0)),
          "加了函数但没接上，等于没修")
    if _c and re.search(r"await\s+_wait_voice_idle\s*\(", _c.group(0)):
        body = _c.group(0)
        # 两边都取**最后一次出现** —— docstring 里也提到了这两个名字。
        check("⭐ 等待发生在 request_restart() 之前",
              body.rindex("await _wait_voice_idle(") < body.rindex("request_restart()"),
              "顺序反了 = 没等到")


    # ── 顶掉正在播的音频时必须留痕 ──────────────────────────────────────
    _done()


def test_preempt_warning():
    _failed.clear()
    psrc = io.open(SRC_PL, encoding="utf-8").read()
    pns = _track_ns(psrc)
    PLAYING, IDLE = "playing", "idle"
    print("\n── 抢占告警：被顶掉不能再是静默的 ──")

    _m = re.search(r"    def _warn_if_preempting\(self, new_fid: str\) -> None:.*?\n(?=    def )",
                   psrc, re.S)
    check("_warn_if_preempting 还在", _m is not None)

    if _m:
        warns: list = []
        wlog = type("L", (), {
            "warning": staticmethod(lambda *a: warns.append(a[0] % a[1:] if len(a) > 1 else a[0])),
            "info": staticmethod(lambda *a, **k: None),
            "debug": staticmethod(lambda *a, **k: None)})()

        wns = {"_Track": pns["_Track"], "os": os, "log": wlog,
               "PLAYING": PLAYING, "IDLE": IDLE, "_BYTES_PER_SEC": 192000}
        exec("class _W:\n" + _m.group(0), wns)

        # ⚠️ 阈值必须**从源码抽**，不能在这儿写死。
        # 第一版写了 `_PREEMPT_WARN_MIN_LEFT_S = 1.5` 常量字面量，于是把源码里的
        # 阈值改成 0 或 999（等于「刷屏」和「等于关掉」）测试照样全绿 ——
        # 测的是我抄过来的那份副本，不是被测代码。变异测试一跑就露馅。
        _mt = re.search(r"_PREEMPT_WARN_MIN_LEFT_S = ([\d.]+)", psrc)
        check("抽得到抢占告警阈值", _mt is not None)
        _THRESH = float(_mt.group(1)) if _mt else 1.5

        class _P2:
            _PREEMPT_WARN_MIN_LEFT_S = _THRESH
            _warn_if_preempting = wns["_W"]._warn_if_preempting
            # ⚠️ 不能恒返回 0。第一版这么写，于是「total 未知时回落磁盘大小」
            # 那条分支根本没被走到 —— 把它删掉测试照样绿（变异测试抓到的）。
            # 这里让磁盘上「有 40 秒」，才测得出回落是否真的发生。
            _DISK_S = 40
            @staticmethod
            def _disk_size(path):
                return 40 * 192000
            def __init__(self, track, state):
                self._track, self._state = track, state

        SEC = 192000

        def fire(track, state):
            warns.clear()
            _P2(track, state)._warn_if_preempting("newfid")
            return len(warns)

        # 正在播一段长回复，还剩 60 秒 → 必须报警
        t = pns["_Track"](fid="abc", path="/x", pos=10 * SEC, total=70 * SEC, live=True)
        check("⭐ 顶掉还剩 60s 的回复 → 报警", fire(t, PLAYING) == 1)
        # ⚠️ 这条必须紧跟上一句 —— `fire()` 每次都会清空 warns，
        # 中间插任何一次 fire，这里读到的就是空列表（第一版就这么炸的）。
        check("告警文本带得出剩余秒数", bool(warns) and "60.0s" in warns[0],
              warns[0] if warns else "warns 是空的")

        # 刚好跨过阈值两侧各取一点 —— 阈值被挪动（调大=形同关闭，调小=刷屏）就会红
        _above = int((_THRESH + 1.0) * SEC)
        _below = int(max(_THRESH - 0.5, 0.05) * SEC)
        t = pns["_Track"](fid="a", path="/x", pos=0, total=_above, live=True)
        check("⭐ 阈值之上必报（挡住「调大到形同关闭」）", fire(t, PLAYING) == 1,
              f"阈值 {_THRESH}s，剩 {_above/SEC:.2f}s")
        t = pns["_Track"](fid="a", path="/x", pos=0, total=_below, live=True)
        check("⭐ 阈值之下必不报（挡住「调小到刷屏」）", fire(t, PLAYING) == 0,
              f"阈值 {_THRESH}s，剩 {_below/SEC:.2f}s")
        # 只剩 0.5 秒 → 正常先后顺序，不刷屏
        t = pns["_Track"](fid="abc", path="/x", pos=int(69.5 * SEC), total=70 * SEC, live=True)
        check("只剩 0.5s 不报（那是正常排队）", fire(t, PLAYING) == 0)

        # 播放器空闲 → 没有谁被顶
        t = pns["_Track"](fid="abc", path="/x", pos=0, total=70 * SEC, live=True)
        check("IDLE 时不报", fire(t, IDLE) == 0)

        # 提示音（transient）被顶掉无所谓，它本来就是填空的
        # ⚠️ 要带 fid —— 不带的话 `not t.fid` 那一项就先把它挡了，
        # 等于根本没测到 `t.transient` 这个条件（把它删掉测试照样绿）。
        t = pns["_Track"](fid="hint1", path="/x", pos=0, total=50 * SEC,
                          live=True, transient=True)
        check("⭐ 提示音（transient）被顶不报", fire(t, PLAYING) == 0,
              "transient 这一项被删掉也该红")

        # 没有 fid 的轨（也是提示音那一档）
        t = pns["_Track"](fid="", path="/x", pos=0, total=70 * SEC, live=True)
        check("无 fid 不报", fire(t, PLAYING) == 0)

        # total 还没定（live 刚起步）→ 回落磁盘大小；这里磁盘为 0 → 剩余为负 → 不报
        # live 刚起步，t.total 还没定 → 必须回落到磁盘上已有的长度。
        # 不回落的话 total=0 → 剩余为负 → 静默不报，而这恰恰是**直播段最需要
        # 被保护的那一刻**（刚开始播、剩得最多）。
        t = pns["_Track"](fid="abc", path="/x", pos=0, total=0, live=True)
        check("⭐ total 未知时回落磁盘大小并照常报警", fire(t, PLAYING) == 1,
              "不回落 = 直播段刚开播被顶掉时一声不吭")
        # 磁盘上也快播完了 → 仍然不该报
        t = pns["_Track"](fid="abc", path="/x", pos=int(39.8 * SEC), total=0, live=True)
        check("回落后同样尊重阈值", fire(t, PLAYING) == 0)

        # ⚠️ 它只报警**不拦截** —— 真要拦，用户开口抢麦也会被拦住
        body = _m.group(0)
        check("⭐ 只报警不返回布尔（不在播放器层偷偷拦截）",
              "return True" not in body and "return False" not in body,
              "在这层拦截会让真正该打断的场景失灵")

    # 调用点：两个替换轨道的地方都要挂
    check("⭐ begin_live 两条分支都调了（提示音档 + 正式档）",
          psrc.count("self._warn_if_preempting(") == 2,
          f"只找到 {psrc.count('self._warn_if_preempting(')} 处")
    _done()


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main([__file__, "-q", "-s"]))
