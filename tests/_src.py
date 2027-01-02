"""按模块名读源码，给「断言源码里有 / 没有某段文字」的测试用。不是测试文件（不以 test_ 开头）。

    from _src import source_of
    src = source_of("closecrab.channels.host")

传模块（`closecrab/x/y.py`）就读那个文件；传包（`closecrab/x/y/`）就把包下全部 `.py`
按相对路径排序后拼起来 —— 大文件拆成包以后，测试只改这里的参数，不会悄悄变成什么都没查。
按路径 / `__file__` 读源码的老写法在拆文件后会报错或查空，一律改用它（docs/architecture.md 3.2 规则 5）。
"""
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def source_path(modname: str) -> Path:
    """模块名 → 文件或包目录；都不存在就抛 FileNotFoundError（别让测试对着空串断言）。"""
    base = REPO_ROOT.joinpath(*modname.split("."))
    if base.is_dir():
        return base
    f = base.with_suffix(".py")
    if f.is_file():
        return f
    raise FileNotFoundError(f"没有模块 {modname}（找过 {f} 和 {base}/）")


def source_files(modname: str) -> list[Path]:
    p = source_path(modname)
    if p.is_dir():
        return sorted(p.rglob("*.py"), key=lambda x: x.relative_to(p).as_posix())
    return [p]


def source_of(*modnames: str) -> str:
    """一个或几个模块 / 包的源码拼在一起（一个文件拆成几个模块以后，原来查一个文件的断言传几个名字）。"""
    if not modnames:
        raise TypeError("source_of() 至少要一个模块名")
    return "\n".join(f.read_text(encoding="utf-8") for m in modnames for f in source_files(m))
