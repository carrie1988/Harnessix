"""Context读取门面：复用POSIX FD或Windows Handle只读能力，不增加文件权限。"""

from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType
from typing import Self

from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.tools import files
from harnessix.tools.contracts import (
    ListFilesInput,
    ListFilesOutput,
    ReadFileInput,
    ReadFileOutput,
    ReadToolError,
)
from harnessix.tools.windows_read import WindowsReadRuntime
from harnessix.tools.workspace import ReadOperation, Workspace, WorkspaceReadPolicy, revision_state


def _open_reader(root: Path, denied_paths: tuple[str, ...]) -> Workspace | WindowsReadRuntime:
    """只选择本机安全端口；Windows失败不得退回普通Path读取。

    Args:
        root: Workspace根路径。
        denied_paths: 不允许读取的相对路径，交给读取后端的策略。

    Returns:
        Windows上为`WindowsReadRuntime`（基于Handle），其他平台为`Workspace`（基于POSIX文件描述符）。

    Raises:
        ReadToolError: `path_denied`，Windows后端打开根目录失败（原`KernelError`不外传）。
        OSError: POSIX后端打开根目录失败，例如根不存在，或打开期间根路径上出现符号链接。
    """
    if os.name == "nt":
        try:
            return WindowsReadRuntime(root, denied_paths=denied_paths)
        except KernelError:
            raise ReadToolError("path_denied") from None
    return Workspace(root, denied_paths=denied_paths)


class ContextReadWorkspace:
    """为动态Context提供共享逻辑路径、分页、revision及受控资源生命周期。

    `context.sources`在读取线程里为每次观测创建一个实例，并用`with`语句保证退出时关闭底层根目录
    描述符或Handle；实例不跨线程、不跨观测复用。只读，不增加任何文件权限。

    Attributes:
        scope: Workspace范围摘要，取自读取后端（读取策略、真实根路径与根目录身份）。
    """

    def __init__(self, root: Path, *, denied_paths: tuple[str, ...] = ()) -> None:
        """打开读取后端并取得范围摘要。

        Args:
            root: Workspace根路径。
            denied_paths: 不允许读取的相对路径；同一份清单用于路径校验与读取后端。

        Raises:
            ReadToolError: `path_denied`，Windows后端打开失败，或拒绝清单不合规。
            OSError: POSIX后端打开根目录失败。
        """
        self._policy = WorkspaceReadPolicy(denied_paths)
        self._reader = _open_reader(root, denied_paths)
        self.scope = self._reader.scope

    def parts(self, path: str) -> tuple[str, ...]:
        """保持与Coding只读工具一致的敏感名称和越界路径拒绝规则。

        只校验路径文本，不访问文件系统。

        Args:
            path: 相对Workspace根的路径，`.`表示根。

        Returns:
            路径段（保留原大小写）；指向根本身时为空元组。

        Raises:
            ReadToolError: `path_denied`，路径越界、含敏感名称或命中拒绝清单。
        """
        return self._policy.parts(path)

    def directory_revision(self, path: str, operation: ReadOperation) -> str:
        """POSIX保持历史revision；Windows复用完整稳定目录观察而非路径stat。

        Args:
            path: 相对Workspace根的目录路径。
            operation: 本次读取的取消与时限状态。

        Returns:
            目录修订摘要：POSIX上是（范围, 路径, 目录的`revision_state`）的摘要，目录条目增删或
            元数据变化时改变；Windows上是列出1个条目时目录页的`revision`。

        Raises:
            ReadToolError: 路径被拒绝、不是目录、超时或读取失败。
            OSError: POSIX上打开目录时的操作系统错误。
        """
        if isinstance(self._reader, Workspace):
            with self._reader.open(path, operation, directory=True) as descriptor:
                return digest((self.scope, path, revision_state(os.fstat(descriptor))))
        return self._reader.list_files(ListFilesInput(path=path, limit=1), operation).revision

    def list_files(self, args: ListFilesInput, operation: ReadOperation) -> ListFilesOutput:
        """有界目录页读取；后续页仍须携带既有revision。

        Args:
            args: 目录、条目上限与可选的期望修订。
            operation: 本次读取的取消与时限状态。

        Returns:
            一页目录条目及其修订。

        Raises:
            ReadToolError: 路径被拒绝、目录过大、期望修订不符（`page_changed`）、超时或读取失败。
        """
        if isinstance(self._reader, Workspace):
            return files.list_files(self._reader, args, operation)
        return self._reader.list_files(args, operation)

    def read_file(self, args: ReadFileInput, operation: ReadOperation) -> ReadFileOutput:
        """保持分页合同，仅把Windows明确缺失统一为项目指令候选缺失。

        Args:
            args: 文件路径、起始行、行数上限与可选的期望修订。
            operation: 本次读取的取消与时限状态。

        Returns:
            文件的一页文本、修订、UTF-8字节数与是否还有下一页。

        Raises:
            FileNotFoundError: 文件不存在（POSIX上由打开文件抛出；Windows上由`not_found`转换）。
            ReadToolError: 路径被拒绝、不是文本文件、超限、期望修订不符、超时或读取失败。
        """
        if isinstance(self._reader, Workspace):
            return files.read_file(self._reader, args, operation)
        try:
            return self._reader.read_file(args, operation)
        except ReadToolError as error:
            if error.code == "not_found":
                raise FileNotFoundError from None
            raise

    def __enter__(self) -> Self:
        """进入`with`语句，返回本实例。"""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出`with`语句时关闭读取后端；不吞掉异常。

        Args:
            exc_type: `with`块内异常的类型；正常退出时为None。
            exc: `with`块内的异常；正常退出时为None。
            traceback: 异常的回溯；正常退出时为None。
        """
        self._reader.close()
