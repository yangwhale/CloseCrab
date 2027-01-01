"""兼容壳：旧路径，只给各机器上还没重新 deploy 的 skill 副本用。新代码用 closecrab.infra.gcp_env。
删除条件见 docs/architecture.md 5.2。"""
import sys

from closecrab.infra import gcp_env as _m

sys.modules[__name__] = _m

# `python3 -m closecrab.utils.gcp_env <key>`（旧 deploy 拷到 ~/.claude/scripts 的 gcp-env.sh 还这么调）：
# 上面替换 sys.modules 后真模块以 closecrab.infra.gcp_env 的名字导入，它自己的 __main__ 段不会跑，
# 不转调的话这里输出空串、退出码 0，调用方静默拿到空项目名。
if __name__ == "__main__":
    sys.exit(_m.main(sys.argv[1:]))
