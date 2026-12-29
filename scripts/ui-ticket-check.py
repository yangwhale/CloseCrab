#!/usr/bin/env python3
"""执行侧核对确认卡票据（A2UI ③ 操作确认卡的「硬确认」那一半）。

用户在 CloseCrab App 的确认卡上点「确认」后，bot 收到的消息里带一张票据（`t_…`）。
真正动手的流程想硬校验时，动手前调本脚本：

    python3 ~/CloseCrab/scripts/ui-ticket-check.py t_xxx --kind restart_bot [--target <bot名>]

- 放行条件：票据存在、kind（和 target，给了的话）对得上、用户点过「确认」、点完 10 分钟内、没用过。
- **放行即作废**（单次有效），同一张票据第二次核对会被拒（`already_used`）。
- 退出码：0 放行；1 拒绝（stdout 打印原因）；2 用法错误。
- 只读本机票据表 `~/.claude/closecrab/<BOT_NAME>/ui/tickets.json`；bot 名取 `--bot` 或环境变量 `BOT_NAME`，
  **没有默认值**（认错 bot 等于拿别人的票据放行，宁可失败）。

第一期它只是个工具：`self-restart.py` 和装 App 的流程**还没有**强制调用它，要不要接由人定。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from closecrab.ui.confirm import KINDS, TicketStore, default_ticket_path  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="核对并作废一张确认卡票据")
    ap.add_argument("ticket")
    ap.add_argument("--kind", required=True, choices=sorted(KINDS))
    ap.add_argument("--target", default=None, help="要求票据绑定的目标（restart_bot 是 bot 名）")
    ap.add_argument("--bot", default=os.environ.get("BOT_NAME") or "")
    a = ap.parse_args(argv)
    if not a.bot:
        print("没有 bot 名：传 --bot 或设 BOT_NAME", file=sys.stderr)
        return 2
    ok, reason = TicketStore(default_ticket_path(a.bot)).consume(a.ticket, a.kind, a.target)
    print("ok" if ok else f"rejected: {reason}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
