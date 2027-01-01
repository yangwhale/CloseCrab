"""ClaudeCodeWorker.send()：等用户回答（AskUserQuestion）时本轮被取消，要把取消抛出去。

回调自己被取消（等回答的 future 被撤）仍按「没拿到回答」回 None 接着跑；只有 send() 所在的
任务自己在被取消时才往上抛 —— 以前一律吞掉，取消方要等到这一轮自然结束。
"""
import asyncio
import json

import pytest

from closecrab.workers.claude_code import ClaudeCodeWorker


class _Proc:
    pid = 1

    def poll(self):
        return None


class _Sock:
    def __init__(self):
        self.sent = []

    def sendall(self, b):
        self.sent.append(b)


def _ask_event():
    return {"type": "control_request", "request_id": "r1",
            "request": {"subtype": "can_use_tool", "tool_name": "AskUserQuestion",
                        "input": {"questions": []}, "tool_use_id": "tu1"}}


def _worker():
    w = ClaudeCodeWorker(claude_bin="/bin/true", timeout=3)
    w.proc = _Proc()
    w.sock_in = _Sock()
    return w


def test_send_cancelled_while_waiting_for_user_propagates():
    async def go():
        w = _worker()
        w._event_queue.put_nowait(_ask_event())

        async def ask(ctrl):
            asyncio.current_task().cancel()      # 本轮被外面取消
            await asyncio.sleep(5)
            return "不该到这"

        t = asyncio.create_task(w.send("hi", on_input_needed=ask))
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t, timeout=2)
    asyncio.run(go())


def test_callback_own_cancel_still_answers_none():
    async def go():
        w = _worker()
        w._event_queue.put_nowait(_ask_event())

        async def ask(ctrl):
            fut = asyncio.get_running_loop().create_future()
            fut.cancel()
            return await fut                     # 回调自己的等待被撤

        t = asyncio.create_task(w.send("hi", on_input_needed=ask))
        for _ in range(100):
            if any(b"control_response" in x for x in w.sock_in.sent):
                break
            await asyncio.sleep(0.01)
        resp = [json.loads(x) for x in w.sock_in.sent if b"control_response" in x]
        assert resp, "回调被撤也要回 control_response，不然 CLI 卡死"
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(go())
