"""Windows原生只读工具门面：保持既有Tool Runtime调用合同。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from harnessix.tools import search
from harnessix.tools.contracts import (
    ListFilesInput,
    ListFilesOutput,
    ReadContract,
    ReadFileInput,
    ReadFileOutput,
    ReadFileSnapshotOutput,
)
from harnessix.tools.search_contracts import GlobInput, GlobOutput, GrepInput, GrepOutput
from harnessix.tools.windows_file_read import (
    list_files,
    read_complete_bytes,
    read_file,
    read_file_snapshot,
    regular_file_mode,
)
from harnessix.tools.windows_read_port import (
    WindowsReadPort,
    WindowsRoot,
    directory_scope,
    session_workspace_root,
)
from harnessix.tools.windows_search import glob_files, grep_files
from harnessix.tools.workspace import ReadOperation


class WindowsReadRuntime:
    """持有Windows根Handle，把四种只读调用委派给独立实现。

    是`Workspace`在Windows上的对应物：`root`与`scope`的含义相同，读取函数同样是同步的，在
    `run_read_operation`的工作线程中执行。根Handle在`close()`之前一直持有。
    """

    def __init__(
        self,
        root: Path,
        *,
        denied_paths: tuple[str, ...] = (),
        root_factory: Callable[[Path], WindowsRoot] = session_workspace_root,
    ) -> None:
        """打开工作区根Handle。

        Args:
            root: 工作区根目录。
            denied_paths: 额外拒绝读取的相对路径前缀。
            root_factory: 打开根的工厂；测试可以换成替身。

        Raises:
            KernelError: 根无法打开或不是安全的目录（错误码由`workspace.windows`给出）。
        """
        self._port = WindowsReadPort(
            root,
            denied_paths=denied_paths,
            root_factory=root_factory,
        )
        self._root = self._port.root_handle
        self.root = self._port.root
        self.scope = self._port.scope

    def inspect(self, operation: ReadOperation) -> str:
        """确认工作区根仍是可访问的目录并返回`scope`。"""
        return self._port.inspect(operation)

    def execute(
        self,
        args: ListFilesInput | ReadFileInput | GlobInput | GrepInput,
        operation: ReadOperation,
        *,
        capture: search.SearchCapture | None = None,
    ) -> ReadContract:
        """按输入类型执行一次读取工具调用；本次操作内复用已核对的目录句柄。

        read_file一律走带完整摘要的快照读取，与POSIX的分派相同。
        """
        with directory_scope(self._port, operation):
            if isinstance(args, ListFilesInput):
                return self.list_files(args, operation)
            if isinstance(args, GlobInput):
                return self.glob(args, operation, capture=capture)
            if isinstance(args, GrepInput):
                return self.grep(args, operation, capture=capture)
            return self.read_file_snapshot(args, operation)

    def list_files(self, args: ListFilesInput, operation: ReadOperation) -> ListFilesOutput:
        """列出一个目录的一页条目，见`windows_file_read.list_files`。"""
        return list_files(self._port, args, operation)

    def read_file(self, args: ReadFileInput, operation: ReadOperation) -> ReadFileOutput:
        """读取文本文件的一页，不带完整摘要；供上下文读取使用。"""
        return read_file(self._port, args, operation)

    def read_file_snapshot(
        self, args: ReadFileInput, operation: ReadOperation
    ) -> ReadFileSnapshotOutput:
        """读取文本文件的一页并附带完整文件摘要。"""
        return read_file_snapshot(self._port, args, operation)

    def read_complete_bytes(self, path: str, operation: ReadOperation) -> bytes:
        """读取文件的完整原始字节；超过扫描上限报`limit_exceeded`（POSIX版返回None）。"""
        return read_complete_bytes(self._port, path, operation)

    def file_mode(self, path: str, operation: ReadOperation) -> int:
        """普通文件的权限位，Windows上固定为0o644。"""
        return regular_file_mode(self._port, path, operation)

    def glob(
        self,
        args: GlobInput,
        operation: ReadOperation,
        *,
        capture: search.SearchCapture | None,
    ) -> GlobOutput:
        """执行glob，见`windows_search.glob_files`。"""
        return glob_files(self._port, args, operation, capture=capture)

    def grep(
        self,
        args: GrepInput,
        operation: ReadOperation,
        *,
        capture: search.SearchCapture | None,
    ) -> GrepOutput:
        """执行grep，见`windows_search.grep_files`。"""
        return grep_files(self._port, args, operation, capture=capture)

    def close(self) -> None:
        """释放根Handle；可重复调用。"""
        self._port.close()
