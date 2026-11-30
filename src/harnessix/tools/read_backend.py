"""Coding只读后端装配：按原生平台选择文件与固定Git能力。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from harnessix.domain.errors import KernelError
from harnessix.processes.owner_protocol import OutputRedactionSource
from harnessix.tools import files, git
from harnessix.tools.workspace import ReadOperation, Workspace

if TYPE_CHECKING:
    from harnessix.tools.windows_read import WindowsReadRuntime


@dataclass(frozen=True, slots=True)
class _ReadBackend:
    """按平台选定的只读后端：`workspace`与`windows`恰有一个不为None。

    Attributes:
        workspace: POSIX上的工作区读取能力。
        windows: Windows上的工作区读取能力。
        implementation: 读取实现标识，进入Tool定义的规则摘要。
        git_runtime: Git只读端口；宿主未给出Git可执行文件时为None。
    """

    workspace: Workspace | None
    windows: WindowsReadRuntime | None
    implementation: str
    git_runtime: git.GitReadRuntime | None

    def read_complete_bytes(self, path: str, operation: ReadOperation) -> bytes | None:
        """用本平台的读根读取完整文件字节；超过扫描上限时POSIX返回None，Windows按limit_exceeded失败。

        Args:
            path: 文件相对工作区根的路径。
            operation: 本次读取的取消与时限。

        Returns:
            完整原始字节；POSIX 上文件超过 2 MiB 时为 None。
        """
        if self.workspace is not None:
            return files.read_complete_bytes(self.workspace, path, operation)
        assert self.windows is not None
        return self.windows.read_complete_bytes(path, operation)

    def file_mode(self, path: str, operation: ReadOperation) -> int:
        """普通文件的权限位：POSIX取真实权限，Windows按事务约定的0644；不是普通文件时失败。

        Args:
            path: 文件相对工作区根的路径。
            operation: 本次读取的取消与时限。

        Returns:
            权限位，如 0o644。
        """
        if self.workspace is not None:
            return files.file_permission_mode(self.workspace, path, operation)
        assert self.windows is not None
        return self.windows.file_mode(path, operation)


def build_read_backend(
    root: Path,
    denied_paths: tuple[str, ...],
    git_executable: Path | None,
    git_state_directory: Path | None,
    git_output_redaction: OutputRedactionSource | None,
) -> _ReadBackend:
    """先校验Git宿主绑定，再创建唯一文件读根；失败不遗留已开的根句柄。

    Args:
        root: 工作区根目录。
        denied_paths: 额外拒绝读取的相对路径前缀。
        git_executable: 受信的 Git 可执行文件；None 表示不提供 Git 工具。
        git_state_directory: Git 读取端口的宿主私有状态目录；None 表示不提供。
        git_output_redaction: Git 输出的脱敏来源；None 表示不做脱敏。

    Returns:
        Windows 上为 `coding-read/windows-v1` 后端，具备 `O_NOFOLLOW` 的 POSIX 上为
        `coding-read/v1` 后端。

    Raises:
        KernelError: `product_tools_platform_unsupported`（其他平台），以及 Git 端口或 Windows
            根构造失败的错误码。
        OSError: POSIX 上工作区根无法打开。
    """
    # Git宿主参数先校验，失败时尚未持有Coding只读根句柄。
    git_runtime = (
        git.GitReadRuntime(
            root,
            git_executable,
            state_directory=git_state_directory,
            output_redaction=git_output_redaction,
        )
        if git_executable is not None
        else None
    )
    if os.name == "nt":
        from harnessix.tools.windows_read import WindowsReadRuntime

        return _ReadBackend(
            workspace=None,
            windows=WindowsReadRuntime(root, denied_paths=denied_paths),
            implementation="coding-read/windows-v1",
            git_runtime=git_runtime,
        )
    if os.name == "posix" and hasattr(os, "O_NOFOLLOW"):
        return _ReadBackend(
            workspace=Workspace(root, denied_paths=denied_paths),
            windows=None,
            implementation="coding-read/v1",
            git_runtime=git_runtime,
        )
    raise KernelError(
        "product_tools_platform_unsupported",
        "内置只读Coding Tool Runtime不支持该宿主平台",
    )
