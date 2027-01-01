"""兼容壳：旧路径，只给各机器上还没重新 deploy 的 skill 副本用。新代码用 closecrab.infra.gcp_env。
删除条件见 docs/architecture.md 5.2。"""
import sys

from closecrab.infra import gcp_env as _m

sys.modules[__name__] = _m
