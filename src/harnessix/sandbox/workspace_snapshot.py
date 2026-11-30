"""工作区一次性可写快照的复制与授权；供快照模式的沙箱容器启动使用。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def copy_tree(source: Path, target: Path) -> None:
    """复制工作区：优先用文件系统克隆（XFS/Btrfs reflink、APFS clonefile），
    不支持时退化为普通复制。

    macOS上用`cp -c`克隆，失败时删掉半成品，改为逐文件复制（符号链接按链接本身复制）。
    其他平台先建权限0700的目标目录，再用`cp -a --reflink=auto`复制，不支持reflink时由cp自行退化。
    每条cp命令最多运行600秒。符号链接都按链接本身复制，不跟随到工作区以外。

    Args:
        source: 要复制的目录。
        target: 目标路径，调用前不应存在。

    Raises:
        OSError: 目标无法创建、cp无法启动，或逐文件复制失败。
        subprocess.SubprocessError: cp超时；非macOS平台上cp以非零状态退出。
    """

    if sys.platform == "darwin":
        completed = subprocess.run(
            ["/bin/cp", "-c", "-R", "-p", str(source), str(target)],
            capture_output=True,
            timeout=600,
            check=False,
        )
        if completed.returncode == 0:
            return
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(source, target, symlinks=True)
        return
    target.mkdir(mode=0o700)
    subprocess.run(
        ["cp", "-a", "--reflink=auto", f"{source}/.", str(target)],
        capture_output=True,
        timeout=600,
        check=True,
    )


def grant_sandbox_write(target: Path, run_as: str) -> None:
    """以root运行时把副本交给沙箱用户；否则只能放宽副本自身的权限（父目录不可列举）。

    非root时执行的是`chmod -R a+rwX`：副本对本机所有用户可读写，隔离只靠父目录不可列举。

    Args:
        target: 工作区副本。
        run_as: 容器内进程的`uid:gid`；只在以root运行时使用。

    Raises:
        subprocess.SubprocessError: chown或chmod失败，或超过600秒。
        OSError: 命令无法启动。
    """

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        subprocess.run(
            ["chown", "-R", "--no-dereference", run_as, str(target)]
            if sys.platform != "darwin"
            else ["chown", "-R", "-h", run_as, str(target)],
            capture_output=True,
            timeout=600,
            check=True,
        )
        return
    subprocess.run(
        ["chmod", "-R", "a+rwX", str(target)], capture_output=True, timeout=600, check=True
    )
