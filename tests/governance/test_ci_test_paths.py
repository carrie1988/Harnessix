"""CI 工作流与 Makefile 引用的测试路径必须真实存在，并且含有测试文件。

删除或搬走测试目录后，若工作流仍列着旧路径：pytest 在没有 xdist 时以退出码 4（路径不存在）失败，
在 `-n auto` 下以退出码 5（没有运行任何测试）失败，整个任务因此失败或静默少跑测试。本测试在合入前
发现这类遗留路径。只剩 `__pycache__` 的目录不算存在：它们是本机旧运行的残留，CI 的检出里没有。
"""

from __future__ import annotations

import re
from pathlib import Path

# 仓库根目录。
ROOT = Path(__file__).parents[2]
# 需要检查的文件：全部 GitHub 工作流与 Makefile。
CHECKED_FILES = (*sorted((ROOT / ".github" / "workflows").glob("*.yml")), ROOT / "Makefile")
# 文件中的测试路径：以 `tests/` 开头，由字母、数字和 `_./-` 组成；`::` 之后的用例名不属于路径。
TEST_PATH = re.compile(r"tests/[A-Za-z0-9_./\-]+")


def _has_test_files(path: Path) -> bool:
    """判断测试路径是否指向存在的 `.py` 文件，或含有 `.py` 文件（`__pycache__` 除外）的目录。

    Args:
        path: 仓库内的测试文件或测试目录路径。

    Returns:
        是文件时，存在即为真；是目录时，目录树里至少有一个不在 `__pycache__` 下的 `.py` 文件才为真。
    """
    if path.is_file():
        return True
    if not path.is_dir():
        return False
    return any("__pycache__" not in found.parts for found in path.rglob("*.py"))


def test_every_referenced_test_path_exists() -> None:
    missing = []
    for checked in CHECKED_FILES:
        for number, line in enumerate(checked.read_text(encoding="utf-8").splitlines(), 1):
            for raw in TEST_PATH.findall(line):
                relative = raw.rstrip(".,;:")
                if not _has_test_files(ROOT / relative):
                    missing.append(f"{checked.relative_to(ROOT)}:{number} {relative}")

    assert missing == []
