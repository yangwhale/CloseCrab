"""交互式工具回调（ExitPlanMode / AskUserQuestion 等用户回答）的取消语义。

- 等的那个 future 被取消（/stop、新消息顶掉）＝ 没有回答 → 回调返回 None（老行为）。
- 等的那一方**自己的任务**被取消（worker 关停）→ CancelledError 必须往上抛，
  以前被吞成「返回 None」，worker 以为用户没答、接着往下跑。
"""
import asyncio

import pytest

from closecrab.channels import discord as D
from closecrab.channels import host as H


class _Chan:
    async def send(self, text):
        pass


def _discord_cb():
    dc = D.DiscordChannel.__new__(D.DiscordChannel)
    dc._pending_input = {}
    return dc, dc._make_input_callback(_Chan(), "u1")


def _host_cb():
    hc = H.HostChannel.__new__(H.HostChannel)
    hc._pending_input = {}
    hc._last_interactive_card = {}

    async def _send(chat_id, text):
        pass
    hc._async_send_text = _send
    return hc, hc._make_input_callback("oc_1", "u1")


INFO = {"tool": "SomeTool", "input": {}}


@pytest.mark.parametrize("make", [_discord_cb, _host_cb])
def test_future_cancelled_means_no_answer(make):
    async def go():
        ch, cb = make()
        t = asyncio.create_task(cb(INFO))
        await asyncio.sleep(0.01)
        ch._pending_input["u1"].cancel()
        return await t
    assert asyncio.run(go()) is None


@pytest.mark.parametrize("make", [_discord_cb, _host_cb])
def test_own_task_cancelled_propagates(make):
    async def go():
        ch, cb = make()
        t = asyncio.create_task(cb(INFO))
        await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert t.cancelled()
        assert ch._pending_input == {}
    asyncio.run(go())


@pytest.mark.parametrize("make", [_discord_cb, _host_cb])
def test_answer_returned(make):
    async def go():
        ch, cb = make()
        t = asyncio.create_task(cb(INFO))
        await asyncio.sleep(0.01)
        ch._pending_input["u1"].set_result("好")
        return await t
    assert asyncio.run(go()) == "好"
