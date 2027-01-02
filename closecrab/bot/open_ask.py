"""Chris 还没回答的举手（App 上的按钮），落盘版。

`BotCore._open_ask` 原来只在进程内存里：exit-42 自重启后新进程拿到空 dict，
App 上没点的选项卡随之消失（2027-01-02 18:38 Chris 报）。这里是一个 dict 子类，
每次改动同步写一份 JSON，启动时读回来。

值的形状跟原来一样：user_key -> (摘要, 推荐答案列表, 按钮字列表)。
写盘失败只记日志，不影响这一轮。
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("closecrab.bot.open_ask")

_Entry = tuple[str, list[str], list[str]]


class OpenAskStore(dict):
    """改动即落盘的 `dict[str, _Entry]`。只覆盖本仓库实际用到的写法：`[]=`、`pop`、`del`、`clear`。"""

    def __init__(self, path: Path | None):
        super().__init__()
        self._path = path
        if path is None:
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception:
            log.warning("读不了未回答举手的存档 %s，当作空的", path, exc_info=True)
            return
        for k, v in (raw or {}).items():
            try:
                ask, opts, labels = v
                super().__setitem__(str(k), (str(ask), [str(o) for o in opts], [str(x) for x in labels]))
            except Exception:
                log.warning("未回答举手存档里有一条格式不对，跳过: %r", k)
        if self:
            log.info("读回 %d 个未回答的举手（重启前留下的）", len(self))

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps({k: list(v) for k, v in self.items()}, ensure_ascii=False),
                           encoding="utf-8")
            os.replace(tmp, self._path)
        except Exception:
            log.warning("写未回答举手存档失败 %s", self._path, exc_info=True)

    def __setitem__(self, key: str, value: _Entry) -> None:
        super().__setitem__(key, value)
        self._save()

    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        self._save()

    _MISSING = object()

    def pop(self, key, default=_MISSING):
        had = key in self
        v = super().pop(key) if default is OpenAskStore._MISSING else super().pop(key, default)
        if had:
            self._save()
        return v

    def clear(self) -> None:
        had = bool(self)
        super().clear()
        if had:
            self._save()
