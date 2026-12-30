"""`uv.lock` 中允许的依赖来源：官方 PyPI，以及固定到提交的 GitHub 仓库。"""

from __future__ import annotations

import re
from urllib.parse import unquote

# 官方 PyPI 来源在 `uv.lock` 中的写法。
PYPI = {"registry": "https://pypi.org/simple"}
# 固定到提交的 GitHub 来源，写法由 uv 生成；问号后的参数已经按这个顺序排列。
_PINNED_GITHUB = re.compile(
    r"https://github\.com/(?P<repository>[\w.-]+/[\w.-]+)"
    r"\?subdirectory=(?P<directory>[\w.%-]+)&rev=(?P<commit>[0-9a-f]{40})#(?P=commit)"
)


def pinned_github(source: object) -> dict[str, str] | None:
    """识别固定到提交的 GitHub 来源；提交编号本身就能确定内容。

    Args:
        source: 锁文件中一个包的 `source`。

    Returns:
        `repository`（所有者/仓库）、`directory`（包所在目录）与 `commit`；不是这种来源时为 None。
    """
    if not isinstance(source, dict) or set(source) != {"git"}:
        return None
    found = _PINNED_GITHUB.fullmatch(str(source["git"]))
    return found and {**found.groupdict(), "directory": unquote(found["directory"])}
