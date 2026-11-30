"""Windows只读工具的安全观察端口与稳定错误映射。

`WindowsReadPort`把模型给出的相对路径先按读取策略与 8.3 短名称规则校验，再经原生句柄观察
（`workspace.windows`）取得类型、身份、大小、内容与目录成员；观察失败的 `workspace_*` 错误码在
这里统一映射为读工具错误码。`tools.windows_file_read` 与 `tools.windows_search` 只经本端口观察
工作区，不直接接触 Win32 句柄。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, Protocol, cast

from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.tools.contracts import MAX_SCAN_BYTES, ReadErrorCode, ReadToolError
from harnessix.tools.workspace import ReadOperation, WorkspaceReadPolicy
from harnessix.workspace.paths import has_windows_short_name
from harnessix.workspace.windows import WindowsWorkspaceRoot, windows_port_source_digest
from harnessix.workspace.windows_directory_cache import DirectoryHandles


class Observation(Protocol):
    """Windows资源一次稳定观察所需的最小内部结构。

    由 `WindowsRoot.observe` 或目录句柄缓存产生；一次观察内的各字段来自同一次稳定读取。

    Attributes:
        kind: 资源类型：`file`（普通文件）、`directory`（目录）或 `missing`（不存在）。
        identity: 对象身份元组，由原生实现给出；前后两次观察身份不同即说明对象被替换。
        content: 文件的完整内容；没有请求内容、或资源不是文件时为 None。
        size: 文件大小，单位字节；目录与缺失资源的取值由原生实现决定，本模块只比较不解释。
        entries: 目录成员 `(名称, 类型)` 的元组，类型为 `file`、`directory`、`symlink`
            （链接或 Reparse Point）或 `special`；资源不是目录时为 None。
    """

    kind: Literal["file", "directory", "missing"]
    identity: tuple[object, ...]
    content: bytes | None
    size: int
    entries: tuple[tuple[str, Literal["file", "directory", "symlink", "special"]], ...] | None


class WindowsRoot(Protocol):
    """可由真实Handle端口或测试替身实现的Windows根能力。

    生产实现是 `workspace.windows.WindowsWorkspaceRoot`；测试在所有平台用替身实现它。

    Attributes:
        path: 工作区根的绝对路径。
        root_identity: 打开根时记下的根目录身份，进入 `WindowsReadPort.scope`。
    """

    path: Path
    root_identity: tuple[object, ...]

    def observe(
        self,
        path: str,
        *,
        access: Literal["read", "write", "execute"],
        include_content: bool,
        max_bytes: int,
        checkpoint: Callable[[], None] | None,
    ) -> Observation:
        """观察工作区内的一个相对路径；失败以带`workspace_`错误码的`KernelError`表达。

        Args:
            path: 已规范的相对路径（“/”分隔，根为“.”）。
            access: 观察用途；本模块只传 `read`。
            include_content: 为 True 时读取文件的完整内容。
            max_bytes: 文件大小与内容的上限，单位字节；超过时失败。
            checkpoint: 取消与时限检查函数，观察的各步骤之间调用；None 表示不检查。

        Returns:
            一次稳定观察的结果。
        """
        ...

    def close(self) -> None:
        """释放根Handle。"""
        ...


def require_kind(observed: Observation, expected: Literal["file", "directory"]) -> None:
    """把缺失和类型不符映射为公共只读工具错误。

    Args:
        observed: 一次观察的结果。
        expected: 期望的资源类型。

    Raises:
        ReadToolError: `not_found`（资源不存在）、`wrong_file_type`（类型与期望不同）。
    """

    if observed.kind == "missing":
        raise ReadToolError("not_found")
    if observed.kind != expected:
        raise ReadToolError("wrong_file_type")


def same_observation(first: Observation, second: Observation) -> bool:
    """判断两次观察的全部合同字段是否相同。

    Windows 没有 POSIX 那样的“读后按路径复核”，读取实现用前后两次观察的比较代替：类型、身份、
    内容、大小与目录成员任一不同都说明资源在两次观察之间变化。

    Args:
        first: 先做的观察。
        second: 后做的观察。

    Returns:
        五项全部相等时为 True，否则为 False。
    """

    return (
        first.kind == second.kind
        and first.identity == second.identity
        and first.content == second.content
        and first.size == second.size
        and first.entries == second.entries
    )


def relative_path(path: str, root: str) -> str:
    """返回相对于搜索起点的逻辑路径，规则与 `patterns.relative_to_start` 相同。

    Args:
        path: 相对工作区根的路径，位于 `root` 之下或就是 `root`。
        root: 搜索起点，相对工作区根；“.”表示根。

    Returns:
        起点是根时原样返回；`path` 就是起点（起点是文件）时返回文件名；否则返回去掉
        “起点/”前缀后的部分。
    """

    if root == ".":
        return path
    if path == root:
        return path.rsplit("/", 1)[-1]
    return path[len(root) + 1 :]


def file_revision(port: WindowsReadPort, path: str, observed: Observation) -> str:
    """把范围、对象身份、大小与内容摘要绑定为文件revision。

    与 POSIX 用元数据计算修订号不同，Windows 修订号包含内容的 SHA-256：同一对象内容变了，
    修订号也变。

    Args:
        port: 提供工作区 `scope` 的读取端口。
        path: 文件相对工作区根的路径。
        observed: 带内容的文件观察。

    Returns:
        64 位十六进制的修订号。

    Raises:
        ReadToolError: `io_failed`，观察里没有内容。
    """

    if observed.content is None:
        raise ReadToolError("io_failed")
    return digest(
        (
            port.scope,
            path,
            observed.identity,
            observed.size,
            hashlib.sha256(observed.content).hexdigest(),
        )
    )


def _read_error(error: KernelError) -> ReadToolError:
    """把Windows工作区观察的错误码映射为读工具错误码；表外的一律为`io_failed`。

    映射：`workspace_path_denied`→`path_denied`，`workspace_wrong_file_type`→`wrong_file_type`，
    `workspace_parent_missing`→`not_found`，`workspace_snapshot_limit`→`limit_exceeded`，
    `workspace_changed`→`workspace_changed`。底层错误消息不进入结果。

    Args:
        error: Windows 工作区观察抛出的错误。

    Returns:
        对应的读工具错误（尚未抛出）。
    """
    code = {
        "workspace_path_denied": "path_denied",
        "workspace_wrong_file_type": "wrong_file_type",
        "workspace_parent_missing": "not_found",
        "workspace_snapshot_limit": "limit_exceeded",
        "workspace_changed": "workspace_changed",
    }.get(error.code, "io_failed")
    return ReadToolError(cast(ReadErrorCode, code))


@contextmanager
def directory_scope(port: WindowsReadPort, operation: ReadOperation) -> Iterator[None]:
    """一次读取操作内复用已核对的目录句柄；只用于真实的Windows根（ADR 0160 第 2 版）。

    整仓搜索每个文件原本都要从根走一遍句柄链；在这个范围内，`WindowsReadPort.observe` 先经缓存
    的目录句柄只打开文件本身。

    流程：
    1. 根不是真实的 `WindowsWorkspaceRoot`（测试替身），或本次操作已有缓存时，直接执行；
    2. 否则为本次操作建立目录句柄缓存并记在 `operation.windows_directories` 上，然后执行；
    3. 无论成功与否，结束时清除记录并关闭全部缓存句柄；
    4. 正常结束时再按路径核对一次根，根已变化则失败。执行过程抛出异常时不做这一步，原异常照常上抛。

    Args:
        port: 本次读取所用的端口。
        operation: 本次读取操作，缓存记在它上面。

    Yields:
        None；在 `with` 块内执行读取。

    Raises:
        ReadToolError: `workspace_changed`（结束时根已变化），或其他映射后的错误码。
    """

    root = port.root_handle
    if not isinstance(root, WindowsWorkspaceRoot) or operation.windows_directories is not None:
        yield
        return
    directories = DirectoryHandles(root)
    operation.windows_directories = directories
    try:
        yield
    finally:
        operation.windows_directories = None
        directories.close()
    try:
        directories.verify_root()
    except KernelError as error:
        raise _read_error(error) from None


def session_workspace_root(root: Path) -> WindowsWorkspaceRoot:
    """会话期间一直持有的工作区根：用户的编辑器与构建工具仍可在根目录内新建、改名文件。

    根句柄以 `allow_renames_inside=True` 打开：根目录内可以新建、改名，根本身仍不能被改名、
    删除或换成 Junction。若只共享读，编辑器“写临时文件再改名”会得到 WinError 32。

    Args:
        root: 工作区根的路径。

    Returns:
        已打开的 Windows 工作区根，由调用方在会话结束时关闭。
    """

    return WindowsWorkspaceRoot(root, allow_renames_inside=True)


class WindowsReadPort:
    """封装路径策略、Handle观察和跨观察一致性判断。

    `scope`覆盖策略版本、根路径（大小写折叠）、根身份、拒绝规则与Windows端口实现的源码摘要，
    实现一变`scope`即变。

    由 `WindowsReadRuntime` 在构造时创建，生命周期与之相同；`close()` 释放根句柄。

    Attributes:
        policy: 读取策略：路径语法、敏感名称与宿主拒绝前缀。
        root_handle: 会话期间持有的工作区根能力。
        root: 工作区根的绝对路径。
        scope: 工作区读取能力的摘要，进入 Tool 版本与每个读结果的 `revision`。
    """

    def __init__(
        self,
        root: Path,
        *,
        denied_paths: tuple[str, ...],
        root_factory: Callable[[Path], WindowsRoot] = session_workspace_root,
    ) -> None:
        """打开工作区根并计算`scope`；根Handle在`close()`之前一直持有。

        Args:
            root: 工作区根的路径。
            denied_paths: 宿主额外拒绝读取的相对路径前缀。
            root_factory: 打开根的函数；生产使用 `session_workspace_root`，测试传入替身。

        Raises:
            KernelError: 根无法打开或不是安全的目录（错误码由`root_factory`给出）。
            ReadToolError: `path_denied`，`denied_paths`中有不合法的条目。
        """
        self.policy = WorkspaceReadPolicy(denied_paths)
        self.root_handle = root_factory(root)
        self.root = self.root_handle.path
        self.scope = digest(
            {
                "policy": "windows-workspace-read/v1",
                "root": str(self.root).casefold(),
                "identity": self.root_handle.root_identity,
                **self.policy.scope_fields(),
                "windows_port_source_digest": windows_port_source_digest(),
            }
        )

    def path(self, path: str) -> str:
        """校验相对路径并返回规范写法（以“/”连接的路径段，根为“.”）。

        read_file、list_files、glob、grep 的路径参数都经过这里。遍历得到的条目名是长名称，
        所以逐条目过滤不再检查 8.3 短名称。

        Args:
            path: 模型给出的相对路径。

        Returns:
            以“/”连接的路径段；根为“.”。

        Raises:
            ReadToolError: `path_denied`，路径被读取策略拒绝或含8.3短名称。
        """
        parts = self.policy.parts(path)
        # 敏感名称按请求字符串拒绝；ENV~1等8.3短名称会被系统解析到.env，同样拒绝（ADR 0170）。
        if has_windows_short_name(path):
            raise ReadToolError("path_denied")
        return "/".join(parts) if parts else "."

    def observe(
        self,
        path: str,
        operation: ReadOperation,
        *,
        include_content: bool = True,
        max_bytes: int = MAX_SCAN_BYTES,
    ) -> Observation:
        """观察一个已规范的相对路径；本次操作缓存了目录句柄时先尝试复用，否则从根走完整句柄链。

        Args:
            path: 已经 `path()` 规范的相对路径，或遍历得到的相对路径。
            operation: 本次读取的取消与时限；观察前检查一次，并传给原生观察逐步检查。
            include_content: 为 True 时读取文件的完整内容。
            max_bytes: 文件大小与内容的上限，单位字节，默认 `MAX_SCAN_BYTES`（2 MiB）。

        Returns:
            一次稳定观察的结果；缓存不能复用时（返回 None）改走完整句柄链。

        Raises:
            ReadToolError: 由观察错误映射而来的错误码（`path_denied`、`wrong_file_type`、
                `not_found`、`limit_exceeded`、`workspace_changed`、`io_failed`），以及`timeout`。
            TurnCancelled: 调用方取消。
        """
        operation.checkpoint()
        directories = operation.windows_directories
        try:
            if directories is not None:
                observed = directories.observe(
                    path,
                    include_content=include_content,
                    max_bytes=max_bytes,
                    checkpoint=operation.checkpoint,
                )
                if observed is not None:
                    return observed
            return self.root_handle.observe(
                path,
                access="read",
                include_content=include_content,
                max_bytes=max_bytes,
                checkpoint=operation.checkpoint,
            )
        except KernelError as error:
            raise _read_error(error) from None

    def observe_candidate(
        self,
        path: str,
        operation: ReadOperation,
        *,
        content: bool,
        max_bytes: int,
    ) -> Observation:
        """再次观察遍历时见过的候选文件；它已消失、被拒绝或不再是文件都报`workspace_changed`。

        Args:
            path: 遍历时见过的文件路径，相对工作区根。
            operation: 本次读取的取消与时限。
            content: 为 True 时读取完整内容。
            max_bytes: 文件大小与内容的上限，单位字节。

        Returns:
            类型为 `file` 的观察。

        Raises:
            ReadToolError: `workspace_changed`（不存在、被拒绝或类型不是文件），以及其他映射后的
                错误码（如 `limit_exceeded`、`io_failed`、`timeout`）原样上抛。
            TurnCancelled: 调用方取消。
        """
        try:
            observed = self.observe(
                path,
                operation,
                include_content=content,
                max_bytes=max_bytes,
            )
            require_kind(observed, "file")
            return observed
        except ReadToolError as error:
            if error.code in {"not_found", "path_denied", "wrong_file_type"}:
                raise ReadToolError("workspace_changed") from None
            raise

    def inspect(self, operation: ReadOperation) -> str:
        """确认工作区根仍是可访问的目录并返回`scope`。

        Args:
            operation: 本次读取的取消与时限。

        Returns:
            工作区读取能力的 `scope` 摘要。

        Raises:
            ReadToolError: `not_found`、`wrong_file_type`，以及观察映射后的错误码。
        """
        observed = self.observe(".", operation, include_content=False)
        require_kind(observed, "directory")
        return self.scope

    def close(self) -> None:
        """释放根Handle。"""
        self.root_handle.close()
