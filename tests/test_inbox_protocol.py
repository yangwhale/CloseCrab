#!/usr/bin/env python3
"""Mock 测试: inbox 多阶段任务协议 V1 (无 Firestore).

模拟 1 kickoff + 5 progress + 1 done 走完整 dispatch 链路, 断言:
  T1. 只 _execute_task 调用 1 次 (即只触发 1 次 Claude turn)
  T2. _execute_task 的 summary 参数 (= 组装的 done prompt) 包含全部 5 阶段
  T3. progress 阶段 _send_long 调用 5 次 (用户看得到进度)
  T4. progress 阶段 patch 聚合卡 5 次，done 撤掉主卡 (V19)
  T5. inbox mark_done 对 kickoff + 5 progress + 1 done 共 7 条都调用
  T6. progress 乱序到达 (seq 3, 1, 4, 2, 5) 仍按 1-5 顺序出现在 done prompt
  T7. 老 inbox handler (无 phase) 走 fallback 路径
  T8. 孤立 progress (没收到 kickoff) 走 fallback

跑法:
    python3 -m pytest tests/test_inbox_protocol.py     (原 scripts/test-inbox-protocol.py)
    python3 tests/test_inbox_protocol.py               脚本跑法照旧，逐条打印
"""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from closecrab.channels.host import HostChannel  # noqa: E402
from closecrab.channels.host.tasks import _TaskState  # noqa: E402
from closecrab.channels.host.debouncer import InboundDebouncer  # noqa: E402


# ---------------------------------------------------------------------
# 公共 fixture: 造一个不连 Firestore / lark 的 HostChannel 实例
# ---------------------------------------------------------------------
def make_channel() -> HostChannel:
    """直接 __new__ 跳过 __init__, 手工填 attributes (避开 lark.Client 初始化)."""
    ch = HostChannel.__new__(HostChannel)
    # 必备 attributes (按 _on_inbox_message + handlers 访问的字段)
    ch._bot_name = "jarvis"
    ch._inbox = MagicMock()  # 同步 API, 我们关心 mark_done 是否被调
    ch._inbox.mark_done = MagicMock()
    ch._user_chats = {"oc_user1": "oc_chat_main"}  # 提供一个 user chat
    ch._task_registry = {}
    ch._restart_requested = False
    ch._loop = None
    ch._core = None  # inbox 回合的 `_fanout`（扇给 App 等其他通道）：没有 BotCore 就不扇
    # 这些方法我们 mock 掉, 不真连飞书
    ch._send_long = AsyncMock(return_value=None)  # 老 fallback / 兜底
    ch._execute_task = AsyncMock(return_value=None)
    # V1.1: 聚合卡片 API
    ch._async_send_card_with_id = AsyncMock(return_value="msg_fake_card_id")
    ch._async_update_card = AsyncMock(return_value=True)
    ch._async_delete_message = AsyncMock(return_value=True)  # V19: done 到了撤主卡
    ch._build_reply_card = MagicMock(return_value={"fake": "card_json"})
    # 2026-08-08 起 `_on_inbox_message` 先过防抖（`__init__` 里建的 `_inbox_debouncer`），
    # 真正的协议处理在 `_on_inbox_message_impl`。这里走同一条入口，但窗口设 0：
    # 每条立即 flush，协议顺序不受计时影响。合并本身由 test_inbox_debounce.py 测。
    ch._inbox_debouncer = InboundDebouncer(
        debounce_s=0,
        build_key=ch._inbox_debounce_key,
        on_flush=ch._on_inbox_debounced_flush,
    )
    return ch


# ---------------------------------------------------------------------
# 跑一遍 1 kickoff + 5 progress + 1 done 流程
# ---------------------------------------------------------------------
async def scenario_happy_path(out_of_order: bool = False) -> dict:
    """5 阶段任务. out_of_order=True 时 progress 顺序 3,1,4,2,5."""
    ch = make_channel()
    task_id = "abcd1234"
    task_name = "测试 GPU 训练 Qwen3.5"
    worker = "xiaoaitongxue"

    # Kickoff
    await ch._on_inbox_message(
        from_bot=worker, instruction="开始 5 阶段测试",
        record_id="rec_kick", task_id=task_id, task_name=task_name,
        phase="kickoff",
    )

    # 5 progress
    progress_specs = [
        (1, "GPU 检测", "GPU 8x H100 detected"),
        (2, "TPU 初始化", "TPU v7x ready"),
        (3, "数据加载", "1.2TB dataset loaded"),
        (4, "模型 forward", "forward pass 350ms"),
        (5, "模型 backward", "backward pass 480ms"),
    ]
    if out_of_order:
        # 乱序送达 - 但 seq 数字本身不变
        order = [progress_specs[i] for i in (2, 0, 3, 1, 4)]
    else:
        order = progress_specs

    for seq, label, content in order:
        await ch._on_inbox_message(
            from_bot=worker, instruction=content,
            record_id=f"rec_p{seq}", task_id=task_id,
            phase="progress", phase_seq=seq, phase_label=label,
        )

    # Done
    await ch._on_inbox_message(
        from_bot=worker, instruction="全部通过, GSM8K 93.93%, P128 peak 2097 tok/s",
        record_id="rec_done", task_id=task_id,
        phase="done", phase_seq=6, phase_label="测试完成",
    )

    return {
        "channel": ch,
        "send_long_calls": ch._send_long.call_args_list,
        "send_card_calls": ch._async_send_card_with_id.call_args_list,
        "update_card_calls": ch._async_update_card.call_args_list,
        "delete_calls": ch._async_delete_message.call_args_list,
        "execute_task_calls": ch._execute_task.call_args_list,
        "mark_done_calls": ch._inbox.mark_done.call_args_list,
    }


async def scenario_old_fallback() -> dict:
    """老 inbox 用法 (无 phase/task_id) 走 fallback 路径."""
    ch = make_channel()
    await ch._on_inbox_message(
        from_bot="hulk", instruction="GPU 状态正常",
        record_id="rec_old",
        # 不传 phase, task_id="" -> 老 fallback
    )
    return {
        "send_long_calls": ch._send_long.call_args_list,
        "send_card_calls": ch._async_send_card_with_id.call_args_list,
        "execute_task_calls": ch._execute_task.call_args_list,
    }


async def scenario_orphan_progress() -> dict:
    """没收到 kickoff 就来 progress -> 走 fallback 独立处理."""
    ch = make_channel()
    await ch._on_inbox_message(
        from_bot="bunny", instruction="孤立的进度",
        record_id="rec_orphan", task_id="ffff0000",
        phase="progress", phase_seq=1, phase_label="孤儿",
    )
    return {
        "send_long_calls": ch._send_long.call_args_list,
        "send_card_calls": ch._async_send_card_with_id.call_args_list,
        "execute_task_calls": ch._execute_task.call_args_list,
    }


# ---------------------------------------------------------------------
# 断言 helpers
# ---------------------------------------------------------------------
def _check(label: str, cond: bool, detail: str = "") -> bool:
    status = "✓" if cond else "✗"
    suffix = f" — {detail}" if detail else ""
    print(f"  {status} {label}{suffix}")
    return cond


async def run_all() -> int:
    print("=" * 65)
    print("Test 1-6: Happy path (1 kickoff + 5 progress + 1 done, in order)")
    print("=" * 65)
    res = await scenario_happy_path(out_of_order=False)
    fail = 0

    # T1: _execute_task 调用 1 次
    if not _check(
        "T1. _execute_task 调用 1 次", len(res["execute_task_calls"]) == 1,
        f"实际 {len(res['execute_task_calls'])} 次",
    ):
        fail += 1

    # T2: done prompt 含全部 5 阶段标签
    prompt = ""
    if res["execute_task_calls"]:
        prompt = res["execute_task_calls"][0].kwargs.get("summary", "")
    labels = ["GPU 检测", "TPU 初始化", "数据加载", "模型 forward", "模型 backward"]
    contents = ["GPU 8x H100 detected", "TPU v7x ready", "1.2TB dataset loaded",
                "forward pass 350ms", "backward pass 480ms"]
    all_labels_in = all(lbl in prompt for lbl in labels)
    all_contents_in = all(c in prompt for c in contents)
    final_conclusion_in = "GSM8K 93.93%" in prompt
    if not _check(
        "T2. done prompt 包含全部 5 阶段标签 + content + 结论",
        all_labels_in and all_contents_in and final_conclusion_in,
        f"labels={all_labels_in} contents={all_contents_in} conclusion={final_conclusion_in}",
    ):
        fail += 1

    # T3+T4: V1.1 聚合卡片 — kickoff 1 次 send_card, 5 progress = 5 次 update_card。
    # V19（2026-05-23 c3fba26，Chris 拍板）起 done 不再 patch「✅ 完成」区域，而是直接撤掉主卡
    # （_handle_task_done → _async_delete_message）。原来这里写的是 6 次 patch，V19 之后没跟上。
    # _send_long 应该 0 次 (兜底没触发).
    send_card_count = len(res["send_card_calls"])
    update_card_count = len(res["update_card_calls"])
    send_long_count = len(res["send_long_calls"])
    if not _check(
        "T3. _async_send_card_with_id 调用 1 次 (kickoff 发主卡)",
        send_card_count == 1,
        f"实际 {send_card_count} 次",
    ):
        fail += 1
    if not _check(
        "T4. _async_update_card 调用 5 次 (5 progress patch；done 不 patch)",
        update_card_count == 5,
        f"实际 {update_card_count} 次",
    ):
        fail += 1
    delete_count = len(res["delete_calls"])
    if not _check(
        "T4a. done 撤掉主聚合卡 1 次 (V19)",
        delete_count == 1 and res["delete_calls"][0].args[0] == "msg_fake_card_id",
        f"实际 {delete_count} 次",
    ):
        fail += 1
    if not _check(
        "T4b. _send_long 兜底未触发 (聚合卡片成功, 不应走兜底)",
        send_long_count == 0,
        f"实际 {send_long_count} 次",
    ):
        fail += 1

    # T5: inbox mark_done 调用 7 次 (kickoff + 5 progress + 1 done-via-execute_task)
    # 注意: done 阶段的 mark_done 是由 _execute_task 内部调的 (本测试 _execute_task
    # 被 mock 了, 不会触发 inbox.mark_done), 所以这里只会有 6 次 (kickoff + 5 progress).
    mark_done_count = len(res["mark_done_calls"])
    if not _check(
        "T5. inbox.mark_done 调用 6 次 (kickoff + 5 progress, done 由 mocked _execute_task 接管)",
        mark_done_count == 6,
        f"实际 {mark_done_count} 次",
    ):
        fail += 1

    print()
    print("=" * 65)
    print("Test 6: Out-of-order progress (3, 1, 4, 2, 5) — assemble 按 seq 排序")
    print("=" * 65)
    res_oo = await scenario_happy_path(out_of_order=True)
    prompt_oo = res_oo["execute_task_calls"][0].kwargs.get("summary", "")
    # 检查 5 个标签按 seq 顺序排列
    indices = [prompt_oo.find(lbl) for lbl in labels]
    in_order = all(indices[i] < indices[i + 1] for i in range(len(indices) - 1))
    if not _check(
        "T6. 乱序到达仍按 seq 1-5 顺序出现在 done prompt",
        in_order and -1 not in indices,
        f"位置: {indices}",
    ):
        fail += 1

    print()
    print("=" * 65)
    print("Test 7: 老 fallback (无 phase, 无 task_id)")
    print("=" * 65)
    res_old = await scenario_old_fallback()
    if not _check(
        "T7. 老 inbox 消息走 fallback _execute_task 路径",
        len(res_old["execute_task_calls"]) == 1
        and len(res_old["send_long_calls"]) == 0,
        f"execute_task={len(res_old['execute_task_calls'])} "
        f"send_long={len(res_old['send_long_calls'])}",
    ):
        fail += 1

    print()
    print("=" * 65)
    print("Test 8: 孤立 progress (没收到 kickoff)")
    print("=" * 65)
    res_orphan = await scenario_orphan_progress()
    orphan_summary = ""
    if res_orphan["execute_task_calls"]:
        orphan_summary = res_orphan["execute_task_calls"][0].kwargs.get("summary", "")
    if not _check(
        "T8. 孤立 progress fallback 到 _execute_task, summary 含 [孤立进度]",
        len(res_orphan["execute_task_calls"]) == 1
        and "[孤立进度" in orphan_summary,
        f"execute_task={len(res_orphan['execute_task_calls'])} "
        f"summary_head={orphan_summary[:50]!r}",
    ):
        fail += 1

    print()
    print("=" * 65)
    print("Test 9: V1.1 聚合卡片 markdown — 乱序 progress 仍按 seq 排序展示")
    print("=" * 65)
    # 重跑乱序 scenario, 拿 _build_task_aggregation_markdown 的输入参数验证
    res_oo2 = await scenario_happy_path(out_of_order=True)
    # 取 task 对象从 registry, 用真 _build_task_aggregation_markdown 渲染
    from closecrab.channels.host import HostChannel
    ch = res_oo2["channel"]
    task = ch._task_registry.get("abcd1234")
    if task is None:
        _check("T9. task 应该在 registry 里", False, "registry 没找到 abcd1234")
        fail += 1
    else:
        md = HostChannel._build_task_aggregation_markdown(
            ch, task, done_text="测试结论", done_label="done",
        )
        # 5 个 label 应该按 1, 2, 3, 4, 5 顺序出现
        labels_oo = ["GPU 检测", "TPU 初始化", "数据加载", "模型 forward", "模型 backward"]
        positions = [md.find(lbl) for lbl in labels_oo]
        in_seq = all(positions[i] < positions[i + 1] for i in range(len(positions) - 1))
        all_found = -1 not in positions
        # 应该含 ✅ 完成区域
        has_done = "## ✅ 完成" in md and "测试结论" in md
        if not _check(
            "T9. markdown 含全部 5 label 按 seq 序 + ✅ 完成区域",
            in_seq and all_found and has_done,
            f"in_seq={in_seq} all_found={all_found} has_done={has_done}",
        ):
            fail += 1

    print()
    print("=" * 65)
    if fail == 0:
        print(f"✅ ALL PASS ({10} tests)")
        return 0
    print(f"❌ {fail} test(s) FAILED")
    return 1


def test_inbox_protocol_v1():
    assert asyncio.run(run_all()) == 0, "有断言失败，见上面 ✗ 行"


if __name__ == "__main__":
    sys.exit(asyncio.run(run_all()))
