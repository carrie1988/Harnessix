"""用户入口的Git探测：未显式指定时找到可运行的git，探测失败按未配置处理。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path


def _git_runs(path: str) -> bool:
    """确认git可运行；未装命令行工具的macOS上/usr/bin/git是会弹安装窗口的占位程序，先排除。

    每次探测最多等5秒。

    Args:
        path: git可执行文件路径。

    Returns:
        `git --version`退出0时为True；macOS上`xcode-select -p`失败（没有命令行工具）、启动失败
        或超时为False。
    """

    try:
        if sys.platform == "darwin" and path == "/usr/bin/git":
            probe = subprocess.run(
                ["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=5, check=False
            )
            if probe.returncode != 0:
                return False
        return (
            subprocess.run([path, "--version"], capture_output=True, timeout=5, check=False)
        ).returncode == 0
    except OSError, subprocess.TimeoutExpired:
        return False


def detected_git_executable(explicit: str | None, workspace: Path) -> str | None:
    """确定要绑定的git：显式路径优先；否则工作区在Git仓库内时用PATH上可运行的git。

    流程：
    1. 显式给出时原样返回，不做任何检查（由预检与Server校验）；
    2. 工作区及其各级父目录都没有`.git`时返回None；
    3. 取PATH上的git，确认它能运行。探测失败一律按未配置处理，不报错。

    Args:
        explicit: `--git-executable`的值；None表示没有给出。
        workspace: 工作区路径。

    Returns:
        git可执行文件的路径文本；工作区不在Git仓库内或找不到可用的git时为None。
    """

    if explicit is not None:
        return explicit
    if not any((path / ".git").exists() for path in (workspace, *workspace.parents)):
        return None
    found = shutil.which("git")
    return found if found is not None and _git_runs(found) else None
