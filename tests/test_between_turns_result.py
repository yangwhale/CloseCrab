#!/usr/bin/env python3
"""CLI 两轮之间自己开的那一轮（后台任务通知触发）没跑完时来了新消息：先到的 result 归那一轮（2026-12-14）。

起因（Chris 12-14 16:04）：「第二批还是没有及时弹出来，被第一批卡住了。第二批弹出来以后，也没有
sub agent 的那个按钮」。

jarvis bot.log ＋ session jsonl（UTC，+8 ＝ HKT）：
  08:03:16.946  第一轮回复「好，又派了三个子助手」（一二三号在后台跑）
  08:03:27.146  三号跑完 → CLI 发 system/task_notification → system/init，开始一轮自己的（汇报三号）
  08:03:28.491  App「好，再启动下一批」→ send() 发出 prompt（CLI 排进队列）
  08:03:30.373  通知那一轮说「三号先跑完了，还在等另外两个。」→ result
                ⇒ 旧代码 send() 把它当成这条消息的回复交出去（FwE01Iqcn3tyd5oy8rxH，steps=1，1.93s）
  08:03:30.385  CLI 取出「再启动下一批」，system/init，派甲乙丙
  08:03:42.795  「第二批三个子助手派出去了，甲、乙、丙。」→ result
                ⇒ 旧代码：send() 已经返回，这个 result 走后台出口（Background result delivered 218c）：
                  不带这一轮的日志 id（App 不挂步骤图标）；甲乙丙的步骤「找不到派它的那一轮，不记」

两轮之间那一轮的事件顺序是拿真 CLI 实测的（stream-json，不开 --replay-user-messages，没有 user 回显）：
  result(started) … system/task_notification → system/init → [这时发新消息] → assistant(NOTIFIED)
  → result(NOTIFIED) → system/init → assistant(USER2) → result(USER2)

跑法：`python3 -m pytest -q test_between_turns_result.py`
"""
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest  # noqa: E402

from closecrab.workers.claude_code import ClaudeCodeWorker  # noqa: E402


class _Proc:
    def poll(self):
        return None


class _Sock:
    def __init__(self):
        self.sent = []

    def sendall(self, b):
        self.sent.append(b)


def _worker():
    w = ClaudeCodeWorker(claude_bin="/bin/true", timeout=5)
    w.proc = _Proc()
    w.sock_in = _Sock()
    w._SUPPRESS_GRACE_S = 0.2
    w.bg_results = []
    w.bg_steps = []

    async def _bg(text):
        w.bg_results.append(text)

    w.set_bg_result_callback(_bg)
    w.set_bg_step_callback(lambda d: w.bg_steps.append(d))
    return w


def _feed(w, d):
    """跟 `_reader_loop` 分发普通事件一样：send() 在等就入队，不然走两轮之间那条路。"""
    if w._waiting:
        w._event_queue.put_nowait(d)
    else:
        w._handle_background_event(d)


def init():
    return {"type": "system", "subtype": "init", "session_id": "44cfcc10"}


def text(t, parent=None):
    return {"type": "assistant", "parent_tool_use_id": parent,
            "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": t}]}}


def agent(tu):
    return {"type": "assistant", "parent_tool_use_id": None,
            "message": {"model": "claude-opus-5-5",
                        "content": [{"type": "tool_use", "id": tu, "name": "Agent",
                                     "input": {"description": tu, "run_in_background": True}}]}}


def result(t):
    return {"type": "result", "subtype": "success", "result": t, "session_id": "44cfcc10"}


def notification(tu):
    return {"type": "system", "subtype": "task_notification", "task_id": "t-" + tu[-6:],
            "tool_use_id": tu, "status": "completed", "summary": "done"}


R1 = ("[cheerfully] 好，又派了三个子助手：一号大约半分钟，二号一分钟左右，三号最慢，接近两分钟。")
NOTE3 = "三号先跑完了，还在等另外两个。"
R2 = "[cheerfully] 第二批三个子助手派出去了，甲、乙、丙。"
FIRST = ["toolu_vrtx_01LSypjo4i4af7LCBLECcBvY", "toolu_vrtx_01NXiWtejFKprqZVVeQvM4rG",
         "toolu_vrtx_01SNwfcMw5xFCqvukWbw67ob"]
SECOND = ["toolu_vrtx_01JGoViGLYQT92XB8SjECL8Q", "toolu_vrtx_01NvcjHxGCbTLq2HWgW5NRjo",
          "toolu_vrtx_017Z6dKw1xx2bjATDUFvyDmV"]


async def _send(w, prompt, events, *, before_feed=None):
    """起 send()，等它把 prompt 发出去，再按顺序喂 CLI 的事件。返回 (回复, on_step 收到的, on_text_chunk 收到的)。"""
    steps, chunks = [], []

    async def on_step(d):
        steps.append(d)

    async def on_chunk(delta, acc):
        chunks.append(delta)

    task = asyncio.create_task(w.send(prompt, on_step=on_step, on_text_chunk=on_chunk))
    for _ in range(50):
        await asyncio.sleep(0)
        if w._waiting:
            break
    assert w._waiting, "send() 没进入等待"
    for d in events:
        _feed(w, d)
        await asyncio.sleep(0)
    reply = await asyncio.wait_for(task, 3)
    await asyncio.sleep(0)  # 让后台出口的 create_task 跑完
    return reply, steps, chunks


def _tool_ids(steps):
    return [b["id"] for d in steps if d.get("type") == "assistant"
            for b in d["message"]["content"] if b.get("type") == "tool_use"]


# ── 1. 12-14 16:03 真实时间线 ───────────────────────────────────────────────

def test_1603_second_batch_gets_its_own_reply_and_steps():
    async def go():
        w = _worker()
        # 第一轮：派一二三号
        r1, steps1, _ = await _send(w, "您再给我启动几个 sub agent 我看看效果。",
                                    [init()] + [agent(t) for t in FIRST] + [text(R1), result(R1)])
        assert r1 == R1
        assert _tool_ids(steps1) == FIRST
        # 两轮之间：三号跑完，CLI 自己开一轮汇报
        _feed(w, notification(FIRST[2]))
        _feed(w, init())
        # 第二轮：Chris「再启动下一批」—— 这时通知那一轮还没出 result
        r2, steps2, chunks2 = await _send(
            w, "好,再启动下一批 sub agent ,我看两批能不能共存。",
            [text(NOTE3), result(NOTE3), init()] + [agent(t) for t in SECOND] + [text(R2), result(R2)])
        return w, r2, steps2, chunks2

    w, r2, steps2, chunks2 = asyncio.run(go())
    assert r2 == R2, f"第二轮拿到的回复不对：{r2!r}"
    assert w.bg_results == [NOTE3], "通知那一轮的汇报应当走后台出口"
    assert _tool_ids(steps2) == SECOND, "甲乙丙三个 Agent 调用应当记进第二轮"
    assert NOTE3 not in chunks2, "通知那一轮说的话不能流进第二轮的回复"


def test_1622_second_turn_gets_its_own_reply_and_steps():
    """16:21 / 16:22 再现（jarvis 已加载 a044883 + a6b817f）：一号、二号的通知轮在新消息前就跑完了（正常走后台），
    三号的通知轮 08:22:17.372 开始、08:22:18.366 发出「好,你再启动第二个几个 service」、08:22:20.069 通知轮出 result
    ⇒ 旧代码把「这一批三个子助手都跑完了…」当成第二轮的回复（pQ90xyTPFg1qdRa4y9s0，steps=2，1.72s），
    真回复 08:22:30.988 成了后台回复（影子行 log=''，App 不挂图标），甲乙丙「找不到派它的那一轮」。"""
    first = ["toolu_vrtx_01PN7GErmA1b2c3d4e5f6g", "toolu_vrtx_019imzddaA1b2c3d4e5f", "toolu_vrtx_01TvMARRWA1b2c3d4e5f"]
    second = ["toolu_vrtx_01AbCdEfGhYAi7Zrza41TA", "toolu_vrtx_01AbCdEfGhqoZZ2QCvMsEe", "toolu_vrtx_01AbCdEfGhd6QPgqYS3e2x"]
    r1 = "[cheerfully] 好，又派了三个子助手：一号查机器状态，最后一条故意报错；二号看 App 最近的提交；三号看服务端最近的提交。"
    n1, n2 = "一号跑完了，二号和三号还在跑。", "二号也跑完了，只剩三号。"
    n3 = "这一批三个子助手都跑完了，这条回复下面的角标应该已经消失了。查第二批问题和调字体的两个后台助手还在跑，修好了我再告诉你。"
    r2 = "[cheerfully] 好，第二批三个子助手派出去了。甲查 bot 日志，乙看磁盘和文档目录，最后一条故意报错，丙看两个仓库的测试，每个二三十秒。"

    async def go():
        w = _worker()
        out1, _, _ = await _send(w, "你再启动几个300帧,他给我看看。",
                                 [init()] + [agent(t) for t in first] + [text(r1), result(r1)])
        for tu, n in ((first[0], n1), (first[1], n2)):          # 08:22:09 / 08:22:14：在新消息之前就跑完
            for d in (notification(tu), init(), text(n), result(n)):
                _feed(w, d)
            await asyncio.sleep(0)
        _feed(w, notification(first[2]))                        # 08:22:17.372 三号的通知轮开始
        _feed(w, init())
        out2, steps2, chunks2 = await _send(                     # 08:22:18.366 第二轮
            w, "好,你再启动第二个几个 service 给我看看。",
            [text(n3), result(n3), init()] + [agent(t) for t in second] + [text(r2), result(r2)])
        return w, out1, out2, steps2, chunks2

    w, out1, out2, steps2, chunks2 = asyncio.run(go())
    assert out1 == r1
    assert out2 == r2, f"第二轮拿到的回复不对：{out2!r}"
    assert w.bg_results == [n1, n2, n3]
    assert _tool_ids(steps2) == second
    assert n3 not in chunks2


def test_cli_recorded_sequence():
    """拿真 CLI 录到的顺序（haiku，后台 sleep 6 → 10.2s 时发第二条）。"""
    async def go():
        w = _worker()
        r1, _, _ = await _send(w, "start bg", [init(), text("started"), result("started")])
        _feed(w, {"type": "system", "subtype": "background_tasks_changed"})
        _feed(w, {"type": "system", "subtype": "task_updated", "task_id": "btq0ysoop"})
        _feed(w, {"type": "system", "subtype": "task_notification", "task_id": "btq0ysoop",
                  "status": "completed"})
        _feed(w, init())
        r2, _, _ = await _send(w, "Reply exactly 'USER2'.",
                               [text("NOTIFIED"), result("NOTIFIED"), init(), text("USER2"), result("USER2")])
        return w, r1, r2

    w, r1, r2 = asyncio.run(go())
    assert (r1, r2) == ("started", "USER2")
    assert w.bg_results == ["NOTIFIED"]


# ── 2. 别的情形不受影响 ─────────────────────────────────────────────────────

def test_bg_turn_finished_before_send_is_normal():
    """通知那一轮在新消息来之前就出了 result：照常走后台出口，下一条消息第一个 result 就是它的回复。"""
    async def go():
        w = _worker()
        _feed(w, notification(FIRST[0]))
        _feed(w, init())
        _feed(w, text(NOTE3))
        _feed(w, result(NOTE3))
        await asyncio.sleep(0)
        assert not w._bg_turn_open()
        r, _, _ = await _send(w, "hi", [init(), text("A"), result("A")])
        return w, r

    w, r = asyncio.run(go())
    assert r == "A"
    assert w.bg_results == [NOTE3]


def test_no_bg_turn_first_result_is_reply():
    async def go():
        w = _worker()
        return await _send(w, "hi", [init(), text("A"), result("A")])

    r, _, _ = asyncio.run(go())
    assert r == "A"


def test_merged_into_bg_turn_after_grace():
    """CLI 把新消息并进了正在跑的那一轮、只出一个 result：宽限期过后它就是这条消息的回复，不丢、不卡到超时。"""
    async def go():
        w = _worker()
        _feed(w, init())
        t0 = time.monotonic()
        r, _, _ = await _send(w, "hi", [text("merged"), result("merged")])
        return w, r, time.monotonic() - t0

    w, r, dt = asyncio.run(go())
    assert r == "merged"
    assert w.bg_results == []
    assert dt < 2


def test_stale_bg_turn_ignored():
    """两轮之间那一轮开了 10 分钟还没 result（CLI 出错）：不再信它，新消息照常。"""
    async def go():
        w = _worker()
        _feed(w, init())
        w._bg_turn_since = time.monotonic() - 601
        return w, await _send(w, "hi", [init(), text("A"), result("A")])

    w, (r, steps, chunks) = asyncio.run(go())
    assert r == "A"
    assert w.bg_results == []
    assert chunks == ["A"], "这一轮自己的话应当照常流出去（不能被当成两轮之间那一轮的）"


def test_bg_turn_sub_agent_events_go_to_idle_path():
    """通知那一轮期间子 agent 的事件（带 parent_tool_use_id）照旧交给两轮之间那条路，不算进新这一轮。"""
    async def go():
        w = _worker()
        _feed(w, init())
        sub = text("子 agent 在干活", parent=FIRST[1])
        r, steps, _ = await _send(w, "hi", [sub, text(NOTE3), result(NOTE3), init(), text("A"), result("A")])
        return w, r, steps, sub

    w, r, steps, sub = asyncio.run(go())
    assert r == "A"
    assert sub in w.bg_steps
    assert sub not in steps


def test_bg_result_closes_bg_turn():
    async def go():
        w = _worker()
        _feed(w, init())
        assert w._bg_turn_open()
        _feed(w, result("x"))
        await asyncio.sleep(0)
        return w

    w = asyncio.run(go())
    assert not w._bg_turn_open()
    assert w.bg_results == ["x"]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))


# ── 3. 2026-12-28 10:45：并进通知轮的回复后面紧跟子 agent 事件 ─────────────────

def test_1045_merged_reply_not_lost_to_sub_agent_events():
    """通知轮在跑时来了 App 消息，CLI 把它并进那一轮（只出一个 result），这一轮里还派了后台子 agent。
    旧代码：result 之后紧跟的是子 agent 的事件 ⇒ 认定「后面还有一轮」，把真回复交给后台出口，
    再去等一个永远不来的 result；子 agent 事件源源不断，连超时都到不了，卡 14 分钟。"""
    async def go():
        w = _worker()
        _feed(w, notification(FIRST[0]))
        _feed(w, init())
        reply = "大疆按钮这个功能现在还在摸底阶段。"
        sub = [text(f"子 agent 第 {i} 步", parent=SECOND[0]) for i in range(5)]
        progress = {"type": "system", "subtype": "task_started", "task_id": "x"}
        steps, chunks = [], []

        async def on_step(d):
            steps.append(d)

        task = asyncio.create_task(w.send("大疆按钮咋样了", on_step=on_step))
        for _ in range(50):
            await asyncio.sleep(0)
            if w._waiting:
                break
        for d in [agent(SECOND[0]), text(reply), result(reply)]:
            _feed(w, d)
            await asyncio.sleep(0)
        # 子 agent 一直在出事件，间隔比宽限期短
        for d in sub + [progress] * 3:
            _feed(w, d)
            await asyncio.sleep(0.05)
        r = await asyncio.wait_for(task, 3)
        await asyncio.sleep(0)
        return w, r, sub

    w, r, sub = asyncio.run(go())
    assert r == "大疆按钮这个功能现在还在摸底阶段。"
    assert w.bg_results == []
    assert all(s in w.bg_steps for s in sub)


def test_stop_ends_send_even_if_cli_has_no_turn():
    """send() 在等一个 CLI 根本没在跑的轮次：软中断没有回执，也要在几秒内结束这一轮。"""
    async def go():
        w = _worker()
        w._INTERRUPT_ACK_S = 0.2
        w._timeout = 30
        task = asyncio.create_task(w.send("hi"))
        for _ in range(50):
            await asyncio.sleep(0)
            if w._waiting:
                break
        assert await w.interrupt()
        t0 = time.monotonic()
        r = await asyncio.wait_for(task, 3)
        return w, r, time.monotonic() - t0

    w, r, dt = asyncio.run(go())
    assert r == ""
    assert dt < 1
    assert not w._interrupted


def test_stop_ack_from_cli_wins_and_fallback_is_noop():
    """CLI 按时回了中断 result：照旧消费掉；之后哨兵不会再塞进下一条消息。"""
    async def go():
        w = _worker()
        w._INTERRUPT_ACK_S = 0.2
        task = asyncio.create_task(w.send("hi"))
        for _ in range(50):
            await asyncio.sleep(0)
            if w._waiting:
                break
        await w.interrupt()
        _feed(w, {"type": "result", "subtype": "error_during_execution", "result": "", "session_id": "s"})
        r1 = await asyncio.wait_for(task, 3)
        await asyncio.sleep(0.3)  # 哨兵的时间过了
        r2, _, _ = await _send(w, "next", [init(), text("B"), result("B")])
        return r1, r2

    assert asyncio.run(go()) == ("", "B")


def test_interrupt_while_idle_does_not_eat_next_reply():
    """没有 send() 在等时发「停」：不能记上「被中断」，否则下一条消息的回复会被当成中断回执吞掉。"""
    async def go():
        w = _worker()
        await w.interrupt()
        assert not w._interrupted
        r, _, _ = await _send(w, "hi", [init(), text("A"), result("A")])
        return r

    assert asyncio.run(go()) == "A"
