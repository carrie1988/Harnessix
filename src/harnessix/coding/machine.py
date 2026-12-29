"""本机执行环境：文件与命令都使用 deepagents 的实现，这里只限定能读写什么、命令在哪里执行。"""

import os
import shlex
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.local_shell import LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileUploadResponse,
    GrepResult,
    WriteResult,
)

from harnessix.coding.powershell import Script
from harnessix.coding.tool_paths import from_tool_path
from harnessix.sandbox.confinement import (
    SANDBOX_RETRIES,
    Boundary,
    Confine,
    host_environment,
    never_started,
)

# 命令由 bash 解释；管道中任何一段失败，整条命令都算失败。
SHELL = ("/bin/bash", "-o", "pipefail", "-c")
# deepagents 表示超时的退出码。
_TIMED_OUT = 124


class Machine(LocalShellBackend):
    """工作区所在的本机。`execute` 在沙箱中执行，文件工具遵守同样的读写范围。

    Attributes:
        boundary: 读写范围。
    """

    def __init__(
        self,
        boundary: Boundary,
        confine: Confine | None,
        *,
        timeout_s: int,
        output_bytes: int,
        shell: Sequence[str],
    ) -> None:
        """指定读写范围与沙箱。

        Args:
            boundary: 读写范围。
            confine: 把命令放进沙箱的方法；None 表示本机没有沙箱，命令直接执行，由审批把关。
            timeout_s: 模型没有指定时长时，一条命令最多执行多久。
            output_bytes: 一条命令最多保留多少输出；其中较长的由 dcode 存成文件，只把首尾给模型。
            shell: 解释命令的程序与参数。
        """
        environment = boundary.environment() if confine else host_environment(boundary)
        super().__init__(
            boundary.workspace,
            virtual_mode=False,
            timeout=timeout_s,
            max_output_bytes=output_bytes,
            env=environment,
        )
        self.boundary = boundary
        self._confine = confine
        self._shell = shell
        self._editing = _Editing(boundary)

    @property
    def confined(self) -> bool:
        """命令是否在沙箱中执行。"""
        return self._confine is not None

    def prepare(self) -> None:
        """创建命令要用的私有目录。"""
        for name in ("tmp", "cache", "output"):
            (self.boundary.private / name).mkdir(mode=0o700, parents=True, exist_ok=True)

    def wrap(self, command: Sequence[str]) -> list[str]:
        """把一条命令放进沙箱。

        Args:
            command: 程序与参数。

        Returns:
            实际执行的程序与参数；没有沙箱时与传入的相同。
        """
        if self._confine is None:
            return list(command)
        return list(self._confine(self.boundary, self.cwd, command))

    def _execute(self, command: str, **options: Any) -> ExecuteResponse:
        """在沙箱中执行命令，沙箱本身启动失败时重试。

        上游的 execute 与 aexecute 都经过这里；覆盖 execute 会使 aexecute 失去取消能力。

        Args:
            command: 命令。
            options: 见上游。

        Returns:
            输出与退出码。
        """
        if os.name == "nt":
            return self._powershell(command, **options)
        confined = shlex.join(self.wrap([*self._shell, command]))
        done = super()._execute(confined, **options)
        for _ in range(SANDBOX_RETRIES):
            if not never_started(done.output):
                break
            done = super()._execute(confined, **options)
        return done

    def _powershell(self, command: str, **options: Any) -> ExecuteResponse:
        """用 PowerShell 执行命令，超时或取消时结束它启动的全部进程。

        Args:
            command: 命令。
            options: 见上游。

        Returns:
            输出与退出码。
        """
        script = Script(self._shell, command, self.boundary.private / "tmp")
        done: ExecuteResponse | None = None
        try:
            done = super()._execute(script.line, **options)
            return done
        finally:
            if done is None or done.exit_code == _TIMED_OUT:
                script.stop()
            script.discard()

    def _resolve_path(self, key: str) -> Path:
        """解析并检查一个路径。全部文件操作都先经过这里，上游把 OSError 作为错误文字返回给模型。

        Args:
            key: 模型给出的路径。

        Returns:
            路径。

        Raises:
            PermissionError: 不能读取。
        """
        path = super()._resolve_path(from_tool_path(key))
        _refuse(self.boundary.refuses_reading(path.resolve()))
        return path

    def writable_path(self, key: str) -> Path:
        """检查一个文件能否修改。

        Args:
            key: 模型给出的路径。

        Returns:
            解析过符号链接的路径。

        Raises:
            PermissionError: 不能修改。
        """
        return self._editing.resolved(key)

    def grep(self, *args: Any, **options: Any) -> GrepResult:
        """搜索文件内容，去掉不能提供给模型的文件。

        Args:
            args: 见上游。
            options: 见上游。

        Returns:
            匹配的行，或错误说明。
        """
        found = super().grep(*args, **options)
        if found.matches:
            refused = {
                path: self.boundary.refuses_reading(Path(path).resolve())
                for path in {item["path"] for item in found.matches}
            }
            found.matches = [item for item in found.matches if not refused[item["path"]]]
        return found

    def write(self, file_path: str, content: str) -> WriteResult:
        """写入文件。

        Args:
            file_path: 模型给出的路径。
            content: 完整的内容。

        Returns:
            写入的路径，或错误说明。
        """
        return self._editing.write(file_path, content)

    def edit(self, file_path: str, *args: Any, **options: Any) -> EditResult:
        """替换文件中的文字。

        Args:
            file_path: 模型给出的路径。
            args: 见上游。
            options: 见上游。

        Returns:
            替换了几处，或错误说明。
        """
        return self._editing.edit(file_path, *args, **options)

    def delete(self, file_path: str) -> DeleteResult:
        """删除文件或目录。

        Args:
            file_path: 模型给出的路径。

        Returns:
            删除的路径，或错误说明。
        """
        return self._editing.delete(file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        """写入一组文件。

        Args:
            files: 路径与内容。

        Returns:
            每个文件的结果。
        """
        return self._editing.upload_files(files)


class _Editing(FilesystemBackend):
    """修改文件的操作，只接受可写范围内的路径。"""

    def __init__(self, boundary: Boundary) -> None:
        """指定读写范围。

        Args:
            boundary: 读写范围。
        """
        super().__init__(boundary.workspace, virtual_mode=False)
        self.boundary = boundary

    def _resolve_path(self, key: str) -> Path:
        """解析并检查一个路径，见 `Machine._resolve_path`。

        Args:
            key: 模型给出的路径。

        Returns:
            路径。

        Raises:
            PermissionError: 不能修改。
        """
        path = super()._resolve_path(from_tool_path(key))
        _refuse(self.boundary.refuses_writing(path.resolve()))
        return path

    def resolved(self, key: str) -> Path:
        """解析并检查一个路径，见 `Machine.writable_path`。

        Args:
            key: 模型给出的路径。

        Returns:
            解析过符号链接的路径。

        Raises:
            PermissionError: 不能修改。
        """
        return self._resolve_path(key).resolve()


def _refuse(reason: str | None) -> None:
    """有原因时拒绝访问。

    Args:
        reason: 拒绝的原因。

    Raises:
        PermissionError: 原因不为 None。
    """
    if reason:
        raise PermissionError(reason)
