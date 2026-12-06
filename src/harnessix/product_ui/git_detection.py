"""用户入口的Git探测：未显式指定时找到可运行的git，探测失败按未配置处理。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.product_runtime.preflight.environment import validate_windows_git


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
    except (OSError, subprocess.TimeoutExpired):
        return False


def bindable_windows_git(found: Path, bindable: Callable[[Path], object]) -> Path | None:
    """Windows上PATH里的git换成同一安装中能通过产品绑定校验的git.exe。

    Git for Windows默认安装里，PATH上的cmd\\git.exe与git-lfs.exe、mingw64\\bin\\git.exe与
    git-upload-pack.exe等互为硬链接；产品Git绑定拒绝多硬链接EXE，用户装好就无法启动
    （2026-11-11 Windows 11实机，Git 2.53）。同一安装里的bin\\git.exe是单链接启动器，可正常使用。

    依次尝试：PATH上找到的git本身，安装根（向上两级与三级）下的`bin\\git.exe`，再是
    `mingw64\\bin\\git.exe`；取第一个通过`bindable`的。

    Args:
        found: PATH上找到的git路径。
        bindable: 产品Git绑定校验函数，不通过时抛出`KernelError`。

    Returns:
        第一个通过校验的路径；都不通过时为None。
    """

    roots = (found.parent.parent, found.parent.parent.parent)
    candidates = (found, *(root / "bin" / "git.exe" for root in roots))
    candidates += tuple(root / "mingw64" / "bin" / "git.exe" for root in roots)
    for candidate in dict.fromkeys(candidates):
        try:
            bindable(candidate)
        except KernelError:
            continue
        return candidate
    return None


def detected_git_executable(explicit: str | None, workspace: Path) -> str | None:
    """确定要绑定的git：显式路径优先；否则工作区在Git仓库内时用PATH上可运行的git。

    流程：
    1. 显式给出时原样返回，不做任何检查（由预检与Server校验）；
    2. 工作区及其各级父目录都没有`.git`时返回None；
    3. 取PATH上的git；Windows上换成同一安装中能通过绑定校验的git.exe；
    4. 确认它能运行。探测失败一律按未配置处理，不报错。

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
    if found is not None and os.name == "nt":
        chosen = bindable_windows_git(Path(found), validate_windows_git)
        found = None if chosen is None else found if chosen == Path(found) else str(chosen)
    return found if found is not None and _git_runs(found) else None
