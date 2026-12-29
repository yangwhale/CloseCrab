# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""包一层 A2UI 官方 Python SDK（`a2ui-agent-sdk` 的 builder ＋ `a2ui-core` 的消息模型和校验）。

- 协议版本 **v1.0**：App 用的官方 Swift 渲染器 0.14.0 支持 v0.9 / v0.9.1 / v1.0（其 CHANGELOG 0.10.0 条）。
- 默认清单：Basic v1（`https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json`），**只用它**。
- 组件用 `a2ui.builder.v1_0` 拼树、`ComponentTree(...).flatten()` 拍平；消息用 `a2ui.core.schema.v1_0`
  的 `CreateSurfaceMessage` / `DeleteSurfaceMessage` 构造 —— 不手搓 JSON。
- 每次下发前用 `a2ui.core.MessageProcessor`（STRICT 校验 ＋ 官方 Basic 清单）在本进程里「渲染」一遍：
  清单外的组件、悬空的孩子、孤儿组件、缺 root 都会在这里被拦下，不会发到 App 上才报错。

SDK 没装（`ImportError`）⇒ `available()` 为假，调用方退回文字版，不抛。
⚠️ 只用到 builder 和 core，**不需要** SDK 的 Express 解析器（它要 antlr4 4.13，会跟本机别的包打架），
所以 `requirements/voice.lock` 用 `--no-deps` 装、不带 antlr4。
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("closecrab.ui.a2ui")

PROTOCOL_VERSION = "1.0"
BASIC_CATALOG_ID = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"

_IMPORT_ERROR: str | None = None
try:  # noqa: SIM105
    from a2ui.builder import v1_0 as _b  # type: ignore
    from a2ui.core.schema import v1_0 as _s  # type: ignore
except Exception as e:  # noqa: BLE001 —— 没装 / 版本不对：整块功能降级成文字版
    _b = None  # type: ignore
    _s = None  # type: ignore
    _IMPORT_ERROR = f"{type(e).__name__}: {e}"


def available() -> bool:
    """官方 SDK 能用吗。不能用时卡片一律退回文字版。"""
    return _b is not None and _s is not None


def import_error() -> str | None:
    return _IMPORT_ERROR


class _Nodes:
    """builder 组件的薄工厂：统一省掉 `@catalogId`（surface 已经用 Basic 作默认清单）。"""

    def __getattr__(self, name: str):  # noqa: ANN204
        cls = getattr(_b, name)

        def make(**kw: Any):  # noqa: ANN202
            if hasattr(cls, "model_fields") and name not in ("ChoicePickerOption", "Action", "ActionEvent",
                                                              "DataBinding", "CheckRule"):
                kw.setdefault("catalog_id", None)
            return cls(**kw)
        return make


N = _Nodes()


def bind(path: str):  # noqa: ANN201
    """`{"@path": path}`。"""
    return _b.DataBinding(path=path)


def event_action(name: str, context: dict[str, Any] | None = None):  # noqa: ANN201
    """按钮的 `action.event`。`context` 的值可以是字面量或 `bind(...)`，渲染器点击时求值。"""
    if context:
        return _b.Action(event=_b.ActionEvent(name=name, context=context))
    return _b.Action(event=_b.ActionEvent(name=name))


def surface_messages(surface_id: str, root, data_model: dict | None = None) -> list[dict]:  # noqa: ANN001
    """一张卡的**完整快照**：`[deleteSurface, createSurface(带组件和数据)]`。

    先删后建：协议规定删一个不存在的 surface 是无操作、不报错；重建同 id 前必须先删
    （v1.0 `createSurface` / `deleteSurface` 两节）。这样首发、状态变化、断线补拉都是同一种包，
    App 只管按序 `processMessages`。
    """
    components = _b.ComponentTree(root=root).flatten()
    create = _s.CreateSurfaceMessage(create_surface=_s.CreateSurface(
        surface_id=surface_id, catalog_id=BASIC_CATALOG_ID, components=components,
        data_model=data_model or {}))
    delete = _s.DeleteSurfaceMessage(delete_surface=_s.DeleteSurface(surface_id=surface_id))
    return [_dump(delete), _dump(create)]


def _dump(model) -> dict:  # noqa: ANN001
    return model.model_dump(by_alias=True, exclude_none=True, mode="json")


def validate(messages: list[dict]) -> str | None:
    """用官方 `a2ui.core.MessageProcessor`（STRICT ＋ Basic v1.0 清单）处理一遍。合格返回 None，否则返回错误文字。"""
    try:
        from a2ui.core import MessageProcessor, MessageProcessorOptions, STRICT_VALIDATION
        from a2ui.core.basic_catalog import BasicCatalog
    except Exception as e:  # noqa: BLE001
        return f"a2ui-core 不可用: {e}"
    try:
        p = MessageProcessor(catalogs=[BasicCatalog(PROTOCOL_VERSION)],
                             options=MessageProcessorOptions(validation_config=STRICT_VALIDATION))
        p.process_messages(messages)
    except Exception as e:  # noqa: BLE001 —— 校验失败就是返回值，不是异常
        return f"{type(e).__name__}: {e}"
    return None
