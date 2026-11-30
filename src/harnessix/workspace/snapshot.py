"""Workspace身份与租约：冻结已校验输入及其内容摘要。

第1代Workspace快照的捕获与复核，以及两代快照共用的原生观察：

- 原生根（POSIX的`_PosixRoot`，Windows的`WindowsWorkspaceRoot`）从固定的根目录出发逐段打开路径，
  不跟随符号链接或Reparse Point，只接受普通文件与目录；一次观察给出种类、身份、内容与目录成员。
- `capture_workspace_snapshot`把计划涉及的根、cwd与选定资源冻结成`WorkspaceSnapshot`；
  `verify_workspace_snapshot`在执行前重新捕获，要求与之完全相同。
- `SecureWorkspaceReader`把同一条无跟随的句柄链提供给只读扩展。

快照只证明“复核时这些资源与捕获时相同”。它不是沙箱，不阻止宿主上的其他进程在复核之后改动
文件；写入、租约（`leases.py`）与第2代快照的父目录历史（`snapshot_v2.py`）都不在本模块。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Literal, Protocol, Self

from harnessix.domain.errors import KernelError
from harnessix.tools.contracts import READ_TIMEOUT_SECONDS, ReadToolError
from harnessix.tools.workspace import ReadOperation, Workspace, revision_state
from harnessix.workspace.contracts import (
    ExternalRoot,
    PlatformKind,
    ResourceAccess,
    WorkspaceResourceObservation,
    WorkspaceResourceRequest,
    WorkspaceSnapshot,
)
from harnessix.workspace.native_observation_io import (
    NativeReadOperation,
    UpstreamCheckpointError,
    observe_directory,
)
from harnessix.workspace.paths import normalize_workspace_path, path_comparison_key

# 单个文件可进入快照的字节上限；更大的文件拒绝观察。
MAX_SNAPSHOT_FILE_BYTES = 8 * 1024 * 1024
# 一次快照里全部观察内容（文件正文与目录成员编码）的总字节上限。
MAX_SNAPSHOT_TOTAL_BYTES = 32 * 1024 * 1024
# 单个目录可被观察的成员数上限。
MAX_SNAPSHOT_DIRECTORY_ENTRIES = 10_000
# 一次快照可绑定的资源项数上限（含自动补入的cwd），与`WorkspaceSnapshot.resources`的`max_length`
# 相同。
_MAX_SNAPSHOT_RESOURCE_COUNT = 256
# 一次快照可声明的外部根个数上限，与`WorkspaceSnapshot.external_roots`的`max_length`相同。
_MAX_SNAPSHOT_EXTERNAL_ROOT_COUNT = 16
# Workspace根授予全部三种访问方式；外部根只授予`external_roots`配置里为该根列出的访问方式。
_WORKSPACE_ROOT_ACCESS = frozenset({"read", "write", "execute"})
# 外部根访问方式的规范顺序。
_ACCESS_ORDER = {"read": 0, "write": 1, "execute": 2}


def _digest(value: object) -> str:
    """值的规范JSON（键排序、紧凑分隔符）的SHA-256。"""
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


class _NativeObservation(Protocol):
    """一次原生观察的结果。

    Attributes:
        kind: 资源种类。
        identity: 观察身份，用来判断两次观察看到的是否同一状态；目录的观察身份含成员列表的摘要。
        binding: 计划快照所绑定的身份；目录只认对象与权限，不含成员。
        content: 文件正文，或目录成员列表的规范编码；缺失资源与未读正文时为`None`。
        size: 文件字节数，或目录成员数；缺失资源为0。
        entries: 目录成员的名称与类型，按名称排序；不是目录时为`None`。
    """

    kind: Literal["file", "directory", "missing"]
    identity: tuple[object, ...]
    binding: tuple[object, ...]
    content: bytes | None
    size: int
    entries: tuple[tuple[str, Literal["file", "directory", "symlink", "special"]], ...] | None


class _NativeRoot(Protocol):
    """一个已经绑定的原生根目录：持有根的句柄，提供不跟随链接的资源观察。

    Attributes:
        path: 根目录的绝对路径。
        root_identity: 根目录对象的身份（POSIX是设备号与inode，Windows是卷序列号与File Index）。
    """

    path: Path
    root_identity: tuple[object, ...]

    def observe(
        self,
        path: str,
        *,
        access: ResourceAccess,
        checkpoint: Callable[[], None] | None = None,
    ) -> _NativeObservation:
        """观察根下的一条逻辑相对路径；路径上任一段是链接或不受支持的类型时拒绝。"""
        ...

    def close(self) -> None:
        """释放根句柄；之后不得再观察。"""
        ...


class _Observed:
    """`_NativeObservation`在POSIX上的载体；`binding`缺省等于`identity`。"""

    def __init__(
        self,
        kind: Literal["file", "directory", "missing"],
        identity: tuple[object, ...],
        content: bytes | None,
        size: int,
        entries: tuple[tuple[str, Literal["file", "directory", "symlink", "special"]], ...]
        | None = None,
        *,
        binding: tuple[object, ...] | None = None,
    ) -> None:
        self.kind = kind
        self.identity = identity
        # 计划快照绑定的身份（ADR 0143）：目录只认是哪个目录及其权限，不含成员；其余与观察身份相同。
        self.binding = identity if binding is None else binding
        self.content = content
        self.size = size
        self.entries = entries


def _read_operation(
    checkpoint: Callable[[], None] | None, timeout_seconds: int | float
) -> ReadOperation:
    """局部读取操作；有上游检查点时先消费上游。默认时限下的构造方式与原来完全一致。"""

    if timeout_seconds == READ_TIMEOUT_SECONDS:
        return ReadOperation() if checkpoint is None else NativeReadOperation(checkpoint)
    if checkpoint is None:
        return ReadOperation(timeout_seconds=timeout_seconds)
    return NativeReadOperation(checkpoint, timeout_seconds=timeout_seconds)


class _PosixRoot:
    """POSIX原生根：经`tools.workspace.Workspace`的no-follow描述符链观察资源。

    构造时解析并固定根目录，记下根的设备号与inode。观察时路径的每一段都以不跟随链接的方式打开，
    且必须与根在同一设备上；符号链接、有多个硬链接的文件与非普通文件一律拒绝。
    """

    root_identity: tuple[object, ...]

    def __init__(self, path: Path, *, patch_targets: bool = False) -> None:
        """绑定根目录；`patch_targets`为真时路径按补丁写目标的策略校验（ADR 0172）。

        Raises:
            KernelError: `workspace_binding_invalid`。
        """
        try:
            self._workspace = Workspace(
                path, path_max_bytes=4096, path_max_parts=128, patch_targets=patch_targets
            )
            self.path = self._workspace.root
            with self._workspace.open(".", ReadOperation(), directory=True) as descriptor:
                info = os.fstat(descriptor)
                self.root_identity = (info.st_dev, info.st_ino)
                self._root_device = info.st_dev
        except (OSError, ReadToolError, ValueError):
            raise KernelError("workspace_binding_invalid", "POSIX Workspace根绑定失败") from None

    def observe(
        self,
        path: str,
        *,
        access: ResourceAccess,
        checkpoint: Callable[[], None] | None = None,
        read_timeout_seconds: int | float = READ_TIMEOUT_SECONDS,
    ) -> _Observed:
        """观察一条逻辑路径，返回它的种类、身份与内容。

        先在父目录的描述符下以不跟随链接的方式检查末段：不存在时返回“缺失”观察；是符号链接，
        或既不是普通文件也不是目录时拒绝。`access`为execute时，文件必须带可执行位。

        Args:
            path: 相对根的逻辑路径；`.`表示根本身。
            access: 计划对该资源的使用方式。
            checkpoint: 上游检查点，在读取的各个步骤之间调用；它抛出的异常原样传播。
            read_timeout_seconds: 本次观察自身的读取时限。

        Raises:
            KernelError: `workspace_path_denied`、`workspace_execute_denied`、
                `workspace_parent_missing`（父目录不存在）、`workspace_snapshot_limit`、
                `workspace_observation_failed`，以及`workspace_`加读取层错误码（如
                `workspace_timeout`、`workspace_workspace_changed`）。
        """
        parts = self._workspace.parts(path)
        operation = _read_operation(checkpoint, read_timeout_seconds)
        # 读取层与操作系统抛出的异常在这里统一翻译成`workspace_`前缀的错误码；
        # `KernelError`原样上抛。
        try:
            return self._observe_path_parts(path, parts, operation, access)
        except UpstreamCheckpointError as error:
            raise error.error from None
        except KernelError:
            raise
        except FileNotFoundError:
            raise KernelError("workspace_parent_missing", "缺失资源的父目录不存在") from None
        except ReadToolError as error:
            raise KernelError(f"workspace_{error.code}", "Workspace资源观察失败") from None
        except OSError:
            raise KernelError("workspace_observation_failed", "Workspace资源观察失败") from None

    def _observe_path_parts(
        self, path: str, parts: Sequence[str], operation: ReadOperation, access: ResourceAccess
    ) -> _Observed:
        """执行`observe`的主体：在父目录描述符下检查末段的类型，再读出已存在的资源。

        末段不存在时返回缺失观察；末段是符号链接或既不是普通文件也不是目录时抛出
        `workspace_path_denied`。读取层异常不在这里翻译，由`observe`统一翻译。
        """
        parent = "/".join(parts[:-1]) or "."
        name = parts[-1] if parts else None
        if name is None:
            return self._observe_existing(".", operation, directory=True, access=access)
        with self._workspace.open(
            parent,
            operation,
            directory=True,
            same_device=self._root_device,
        ) as parent_fd:
            parent_info = os.fstat(parent_fd)
            try:
                before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return _missing_below(parent_info, name)
            if stat.S_ISLNK(before.st_mode):
                raise KernelError("workspace_path_denied", "Workspace资源不能是符号链接")
            directory = stat.S_ISDIR(before.st_mode)
            if not directory and not stat.S_ISREG(before.st_mode):
                raise KernelError("workspace_path_denied", "Workspace资源类型不受支持")
        return self._observe_existing(path, operation, directory=directory, access=access)

    def _observe_existing(
        self, path: str, operation: ReadOperation, *, directory: bool, access: ResourceAccess
    ) -> _Observed:
        """打开已存在的文件或目录并读出内容：目录编码其成员列表，文件读出全部字节且不得超过上限。"""
        with self._workspace.open(
            path,
            operation,
            directory=directory,
            same_device=self._root_device,
        ) as descriptor:
            info = os.fstat(descriptor)
            if access == "execute" and not directory and info.st_mode & 0o111 == 0:
                raise KernelError("workspace_execute_denied", "Workspace文件不可执行")
            if directory:
                body, count, exposed = observe_directory(
                    descriptor,
                    max_entries=MAX_SNAPSHOT_DIRECTORY_ENTRIES,
                    checkpoint=operation.checkpoint
                    if isinstance(operation, NativeReadOperation)
                    else None,
                )
                return _Observed(
                    "directory",
                    (*self._stable_directory_identity(info), hashlib.sha256(body).hexdigest()),
                    body,
                    count,
                    exposed,
                    binding=_directory_binding(info),
                )
            if info.st_size > MAX_SNAPSHOT_FILE_BYTES:
                raise KernelError("workspace_snapshot_limit", "Workspace文件超过快照上限")
            content = bytearray()
            while True:
                operation.checkpoint()
                chunk = os.read(descriptor, min(65536, MAX_SNAPSHOT_FILE_BYTES + 1 - len(content)))
                if not chunk:
                    break
                content.extend(chunk)
                if len(content) > MAX_SNAPSHOT_FILE_BYTES:
                    raise KernelError("workspace_snapshot_limit", "Workspace文件超过快照上限")
            return _Observed("file", revision_state(info), bytes(content), info.st_size)

    @staticmethod
    def _stable_directory_identity(info: os.stat_result) -> tuple[int, ...]:
        """目录跨观察身份只绑定执行相关元数据；成员变化由成员对象摘要绑定。"""

        return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid, info.st_gid)

    def close(self) -> None:
        """关闭根描述符。"""
        self._workspace.close()


def _directory_binding(info: os.stat_result) -> tuple[int, ...]:
    """计划对目录的绑定：对象与权限。成员数（APFS把它计入链接数）和成员列表不在其中（ADR 0143）。"""
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)


def _missing_below(parent: os.stat_result, name: str) -> _Observed:
    """父目录存在而名称不存在：观察身份与计划绑定都由父目录的身份加名称构成。"""
    return _Observed(
        "missing",
        (*_PosixRoot._stable_directory_identity(parent), name),
        None,
        0,
        binding=(*_directory_binding(parent), name),
    )


def bound_size(observed: _NativeObservation) -> int:
    """计划快照记录的大小：目录的大小是成员数，不绑定（ADR 0143）。"""
    return 0 if observed.kind == "directory" else observed.size


def _native_platform() -> PlatformKind:
    """当前宿主的平台；既不是POSIX也不是Windows时按`workspace_platform_unsupported`失败。"""
    if os.name == "posix":
        return "posix"
    if os.name == "nt":
        return "windows"
    raise KernelError("workspace_platform_unsupported", "当前Workspace平台不受支持")


def _open_native(path: Path, platform: PlatformKind, *, patch_targets: bool = False) -> _NativeRoot:
    """patch_targets只由补丁与回滚传True：POSIX根用写目标策略（ADR 0172）。"""
    if platform == "posix" and os.name == "posix":
        return _PosixRoot(path, patch_targets=patch_targets)
    if platform == "windows" and os.name == "nt":
        from harnessix.workspace.windows import WindowsWorkspaceRoot

        return WindowsWorkspaceRoot(path)
    raise KernelError("workspace_platform_unsupported", "请求平台与当前宿主不一致")


def creatable_resource_keys(
    requests: Sequence[WorkspaceResourceRequest], platform: PlatformKind
) -> frozenset[tuple[str, str]]:
    """写目标及其全部祖先的比较键：只有它们可以位于尚不存在的父目录之下（ADR 0137）。

    读取与执行请求仍要求父目录存在；祖先需要一并放行，否则缺失目录下的写目标无法绑定父目录历史。
    """
    keys: set[tuple[str, str]] = set()
    for request in requests:
        if request.access != "write":
            continue
        parts = normalize_workspace_path(request.path, platform).split("/")
        keys.update(
            (request.location, path_comparison_key("/".join(parts[:end]), platform))
            for end in range(1, len(parts) + 1)
        )
    return frozenset(keys)


def creates_missing_parents(native: object) -> bool:
    """该根的事务端口发布时是否补建新建文件缺失的父目录。

    POSIX自ADR 0137，Windows自其第2版（Beta Issue #16）。
    """
    if isinstance(native, _PosixRoot):
        return True
    if os.name != "nt":
        return False
    from harnessix.workspace.windows import WindowsWorkspaceRoot

    return isinstance(native, WindowsWorkspaceRoot)


def observe_creatable_resource(
    native: _NativeRoot,
    request: WorkspaceResourceRequest,
    rejection: KernelError,
    requests: Sequence[WorkspaceResourceRequest],
    platform: PlatformKind,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> _NativeObservation:
    """“父目录不存在”的拒绝只对本次快照可新建的资源改为缺失观察，其余原样抛出。

    POSIX与Windows的事务端口都会在发布时补建父目录（Windows自ADR 0137第2版，Beta Issue #16）。
    """
    key = (request.location, path_comparison_key(request.path, platform))
    if (
        rejection.code != "workspace_parent_missing"
        or not creates_missing_parents(native)
        or key not in creatable_resource_keys(requests, platform)
    ):
        raise rejection
    return _observe_below_missing_parent(native, request.path, platform, checkpoint)


def _observe_below_missing_parent(
    native: _NativeRoot,
    path: str,
    platform: PlatformKind,
    checkpoint: Callable[[], None] | None,
) -> _Observed:
    """把父目录缺失的资源观察为缺失；身份绑定最近的已有目录及其下自首个缺失段起的路径。

    每个祖先仍经observe的同一条no-follow链，已有路径段是符号链接或非目录时照旧拒绝，不会被当作缺失。
    """
    parts = (
        native._workspace.parts(path)
        if isinstance(native, _PosixRoot)
        else normalize_workspace_path(path, platform).split("/")
    )
    for depth in range(len(parts) - 1, 0, -1):
        try:
            ancestor = native.observe("/".join(parts[:depth]), access="read", checkpoint=checkpoint)
        except KernelError as error:
            if error.code != "workspace_parent_missing":
                raise
            continue
        if ancestor.kind == "missing":
            rest = parts[depth:]
            return _Observed(
                "missing", (*ancestor.identity, *rest), None, 0, binding=(*ancestor.binding, *rest)
            )
        break
    # 刚才还缺失的祖先此刻已经存在：观察期间有并发创建，不猜测其结果。
    raise KernelError("workspace_changed", "Workspace资源在观察期间变化")


def _observe_request(
    native: _NativeRoot,
    request: WorkspaceResourceRequest,
    requests: Sequence[WorkspaceResourceRequest],
    platform: PlatformKind,
) -> _NativeObservation:
    """第1代快照的逐项观察：原调用形状不变，只在父目录缺失时转入可新建资源的判定。"""
    try:
        return native.observe(request.path, access=request.access)
    except KernelError as error:
        return observe_creatable_resource(native, request, error, requests, platform)


@dataclass(frozen=True, slots=True)
class SecureDirectoryEntry:
    """目录的一个成员：名称与类型。类型取自不跟随链接的检查，符号链接如实报告为`symlink`。"""

    name: str
    kind: Literal["file", "directory", "symlink", "special"]


class SecureWorkspaceReader:
    """复用Workspace句柄链，为只读扩展提供跨平台、无跟随的根能力。"""

    def __init__(self, root: str | Path, *, platform: PlatformKind | None = None) -> None:
        """打开并固定根目录；调用方负责`close`，或把本对象用作上下文管理器。

        Args:
            root: 根目录。
            platform: 路径语义所属的平台，必须与当前宿主一致；缺省取当前宿主的平台。

        Raises:
            KernelError: `workspace_binding_invalid`、`workspace_platform_unsupported`。
        """
        self.platform = platform or _native_platform()
        self._root = _open_native(Path(root), self.platform)
        self.path = self._root.path
        self.root_identity = self._root.root_identity

    def read_file(self, path: str, *, max_bytes: int) -> bytes:
        """读取根下一个普通文件的全部内容。

        路径先经规范化，再逐段以不跟随链接的方式打开；目标必须是普通文件且不超过`max_bytes`。

        Args:
            path: 相对根的逻辑路径（以`/`分隔）。
            max_bytes: 可接受的最大字节数，1到`MAX_SNAPSHOT_FILE_BYTES`。

        Raises:
            ValueError: `max_bytes`不合法。
            KernelError: `workspace_path_denied`（路径不合法、含链接，或目标不存在、不是普通
                文件）、`workspace_snapshot_limit`（超过上限）、`workspace_parent_missing`，
                以及其他观察失败的错误码。
        """
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_SNAPSHOT_FILE_BYTES:
            raise ValueError("安全读取上限无效")
        normalized = normalize_workspace_path(path, self.platform)
        observed = self._root.observe(normalized, access="read")
        if observed.kind != "file" or observed.content is None:
            raise KernelError("workspace_path_denied", "安全读取目标不是普通文件")
        if observed.size > max_bytes or len(observed.content) > max_bytes:
            raise KernelError("workspace_snapshot_limit", "安全读取目标超过字节上限")
        return bytes(observed.content)

    def list_directory(
        self, path: str = ".", *, max_entries: int = MAX_SNAPSHOT_DIRECTORY_ENTRIES
    ) -> tuple[SecureDirectoryEntry, ...]:
        """列出根下一个目录的成员，按名称排序；不进入子目录，也不跟随成员里的链接。

        前后各观察一次并要求两次结果相同，列举期间目录有变化时失败，不返回可能不一致的列表。

        Raises:
            ValueError: `max_entries`不合法。
            KernelError: `workspace_path_denied`（目标不是目录）、`workspace_snapshot_limit`
                （成员数超过上限）、`workspace_changed`，以及其他观察失败的错误码。
        """
        if type(max_entries) is not int or not 1 <= max_entries <= MAX_SNAPSHOT_DIRECTORY_ENTRIES:
            raise ValueError("目录条目上限无效")
        normalized = normalize_workspace_path(path, self.platform)
        before = self._root.observe(normalized, access="read")
        if before.kind != "directory" or before.entries is None:
            raise KernelError("workspace_path_denied", "安全读取目标不是目录")
        if len(before.entries) > max_entries:
            raise KernelError("workspace_snapshot_limit", "安全目录读取超过条目上限")
        after = self._root.observe(normalized, access="read")
        if (
            before.identity != after.identity
            or before.content != after.content
            or before.size != after.size
            or before.entries != after.entries
        ):
            raise KernelError("workspace_changed", "目录在安全读取期间发生变化")
        return tuple(SecureDirectoryEntry(name=name, kind=kind) for name, kind in before.entries)

    def close(self) -> None:
        """释放根句柄。"""
        self._root.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def _build_snapshot_requests(
    resources: Sequence[WorkspaceResourceRequest], cwd: str, platform: PlatformKind
) -> list[WorkspaceResourceRequest]:
    """保留原请求顺序，补齐cwd/read并在逐叶观察前检查完整资源额度。"""
    requested = list(resources)
    cwd_key = ("workspace", path_comparison_key(cwd, platform), "read")
    keys = {
        (item.location, path_comparison_key(item.path, platform), item.access) for item in requested
    }
    if cwd_key not in keys:
        requested.append(WorkspaceResourceRequest(location="workspace", path=cwd, access="read"))
    if len(requested) > _MAX_SNAPSHOT_RESOURCE_COUNT:
        raise KernelError("workspace_snapshot_limit", "Workspace快照资源超过上限")
    return requested


def capture_workspace_snapshot(
    root: str | Path,
    *,
    cwd: str = ".",
    resources: Sequence[WorkspaceResourceRequest] = (),
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    platform: PlatformKind | None = None,
    patch_targets: bool = False,
) -> WorkspaceSnapshot:
    """对计划涉及的根、cwd和资源生成有界内容快照；patch_targets见_open_native。

    步骤如下；任一步失败都抛出`KernelError`，已打开的根全部关闭，不返回快照：

    1. 规范化cwd，检查资源项数（至多 256 项）与外部根个数（至多 16 个）。
    2. 打开Workspace根；按名称顺序校验并打开每个外部根，记下外部根的路径摘要与根身份摘要。
    3. 确认cwd是目录，并把cwd作为一项read资源补进请求。
    4. 逐项观察资源（查重、确认根存在且授予所需访问方式、累计内容不超过总量上限），观察记录
       按根、路径比较键与访问方式排序。
    5. 组装快照：Workspace标识由平台、根路径摘要与根身份摘要派生，`revision`是全部内容的摘要。

    Args:
        root: Workspace根目录。
        cwd: 相对根的工作目录，必须是目录；它总是作为一项read资源进入快照。
        resources: 计划要绑定的资源，最多256项，不得重复。
        external_roots: 外部根，名称到（根路径，授予的访问方式）的映射，最多16个；访问方式不得
            重复，并按read、write、execute排列。
        platform: 路径语义所属的平台，必须与当前宿主一致；缺省取当前宿主的平台。

    Returns:
        通过自身校验的快照；资源按根、路径比较键与访问方式排序。

    Raises:
        KernelError: `workspace_snapshot_limit`、`workspace_snapshot_duplicate`、
            `workspace_external_root_invalid`、`workspace_access_denied`、`workspace_cwd_invalid`、
            `workspace_binding_invalid`、`workspace_platform_unsupported`，以及逐项观察的错误码。
    """
    selected_platform = platform or _native_platform()
    normalized_cwd = normalize_workspace_path(cwd, selected_platform)
    declared_external_roots = external_roots or {}
    has_too_many_resources = len(resources) > _MAX_SNAPSHOT_RESOURCE_COUNT
    if has_too_many_resources or len(declared_external_roots) > _MAX_SNAPSHOT_EXTERNAL_ROOT_COUNT:
        raise KernelError("workspace_snapshot_limit", "Workspace快照资源超过上限")
    with ExitStack() as stack:
        workspace_root = _open_native(Path(root), selected_platform, patch_targets=patch_targets)
        stack.callback(workspace_root.close)
        roots_by_location: dict[str, _NativeRoot] = {"workspace": workspace_root}
        # 外部根按名称顺序逐个校验并打开；每打开一个根就登记关闭回调，之后任一步失败时
        # `ExitStack`关闭全部已打开的根。
        external_contracts: list[ExternalRoot] = []
        for location, (path, access) in sorted(declared_external_roots.items()):
            _require_valid_external_root(location, access)
            external_root = _open_native(Path(path), selected_platform)
            roots_by_location[location] = external_root
            stack.callback(external_root.close)
            external_contracts.append(
                _build_external_root_contract(location, external_root, access, selected_platform)
            )
        cwd_observation = workspace_root.observe(normalized_cwd, access="read")
        if cwd_observation.kind != "directory":
            raise KernelError("workspace_cwd_invalid", "Workspace cwd不是目录")
        requested = _build_snapshot_requests(resources, normalized_cwd, selected_platform)
        observations = _observe_snapshot_resources(
            requested, roots_by_location, external_contracts, selected_platform
        )
        return _assemble_snapshot(
            workspace_root, selected_platform, normalized_cwd, external_contracts, observations
        )


def _require_valid_external_root(location: str, access: tuple[ResourceAccess, ...]) -> None:
    """要求外部根的配置合法：名称不是`workspace`；访问方式非空、不重复、只含read、write、execute，
    且按这个顺序排列。

    Raises:
        KernelError: `workspace_external_root_invalid`。
    """
    if (
        location == "workspace"
        or not access
        or len(set(access)) != len(access)
        or any(item not in _ACCESS_ORDER for item in access)
        or tuple(sorted(access, key=_ACCESS_ORDER.__getitem__)) != access
    ):
        raise KernelError("workspace_external_root_invalid", "外部Workspace根配置无效")


def _build_external_root_contract(
    location: str,
    external: _NativeRoot,
    access: tuple[ResourceAccess, ...],
    platform: PlatformKind,
) -> ExternalRoot:
    """构造已打开的外部根在快照里的记录：根路径与根身份只以摘要出现，不记录明文路径。"""
    return ExternalRoot(
        location=location,
        path_digest=_digest(_root_path_key(external.path, platform)),
        identity=_digest(external.root_identity),
        access=access,
    )


def _observe_snapshot_resources(
    requested: Sequence[WorkspaceResourceRequest],
    roots: Mapping[str, _NativeRoot],
    external_contracts: Sequence[ExternalRoot],
    platform: PlatformKind,
) -> list[WorkspaceResourceObservation]:
    """按请求顺序逐项观察资源，返回按根、路径比较键与访问方式排序的观察记录。

    每一项先查重，再确认所在的根存在且授予了所需访问方式，然后才观察。观察内容的字节数逐项
    累计，累计值超过`MAX_SNAPSHOT_TOTAL_BYTES`时立即抛出`workspace_snapshot_limit`。

    Raises:
        KernelError: `workspace_snapshot_duplicate`、`workspace_external_root_invalid`（资源引用
            未知的根）、`workspace_access_denied`、`workspace_snapshot_limit`，以及逐项观察的错误码。
    """
    observations: list[WorkspaceResourceObservation] = []
    total_bytes = 0
    seen: set[tuple[str, str, str]] = set()
    for request in requested:
        path = normalize_workspace_path(request.path, platform)
        key = (request.location, path_comparison_key(path, platform), request.access)
        if key in seen:
            raise KernelError("workspace_snapshot_duplicate", "Workspace快照资源重复")
        seen.add(key)
        native = roots.get(request.location)
        if native is None:
            raise KernelError("workspace_external_root_invalid", "资源引用未知外部根")
        if request.access not in _find_granted_access(request.location, external_contracts):
            raise KernelError("workspace_access_denied", "外部根未授予所需访问模式")
        observed = _observe_request(native, request, requested, platform)
        total_bytes += len(observed.content or b"")
        if total_bytes > MAX_SNAPSHOT_TOTAL_BYTES:
            raise KernelError("workspace_snapshot_limit", "Workspace快照总量超过上限")
        observations.append(_build_resource_observation(request, path, observed))
    observations.sort(
        key=lambda item: (
            item.location,
            path_comparison_key(item.path, platform),
            item.access,
        )
    )
    return observations


def _find_granted_access(
    location: str, external_contracts: Sequence[ExternalRoot]
) -> frozenset[str]:
    """查出`location`这个根授予的访问方式。

    调用方已确认`location`对应的根已打开，所以外部根一定有一条`external_contracts`记录。
    """
    if location == "workspace":
        return _WORKSPACE_ROOT_ACCESS
    return frozenset(next(root.access for root in external_contracts if root.location == location))


def _build_resource_observation(
    request: WorkspaceResourceRequest, path: str, observed: _NativeObservation
) -> WorkspaceResourceObservation:
    """构造一项资源在快照里的记录：身份只记计划绑定身份的摘要；只有读到正文的文件才有内容摘要。"""
    content_sha256 = (
        hashlib.sha256(observed.content).hexdigest()
        if observed.kind == "file" and observed.content is not None
        else None
    )
    return WorkspaceResourceObservation(
        location=request.location,
        path=path,
        access=request.access,
        kind=observed.kind,
        identity=_digest(observed.binding),
        content_sha256=content_sha256,
        size=bound_size(observed),
    )


def _assemble_snapshot(
    workspace: _NativeRoot,
    platform: PlatformKind,
    cwd: str,
    external_contracts: Sequence[ExternalRoot],
    observations: Sequence[WorkspaceResourceObservation],
) -> WorkspaceSnapshot:
    """把根、cwd、外部根与资源观察组装成快照。

    `workspace_id`是平台、根路径摘要与根身份摘要的摘要；`revision`是`payload`（算法名、平台、
    Workspace标识、根路径摘要、根身份摘要、cwd、外部根与资源）的规范JSON摘要。
    """
    root_path_digest = _digest(_root_path_key(workspace.path, platform))
    root_identity = _digest(workspace.root_identity)
    workspace_id = _digest(
        {
            "platform": platform,
            "root_path_digest": root_path_digest,
            "root_identity": root_identity,
        }
    )
    payload = {
        "algorithm": "selected-resources-sha256/v1",
        "platform": platform,
        "workspace_id": workspace_id,
        "root_path_digest": root_path_digest,
        "root_identity": root_identity,
        "cwd": cwd,
        "external_roots": [item.model_dump(mode="json") for item in external_contracts],
        "resources": [item.model_dump(mode="json") for item in observations],
    }
    return WorkspaceSnapshot(
        platform=platform,
        workspace_id=workspace_id,
        root_path_digest=root_path_digest,
        root_identity=root_identity,
        cwd=cwd,
        external_roots=tuple(external_contracts),
        resources=tuple(observations),
        revision=_digest(payload),
    )


def verify_workspace_snapshot(
    expected: WorkspaceSnapshot,
    root: str | Path,
    *,
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    patch_targets: bool = False,
) -> WorkspaceSnapshot:
    """按`expected`记录的cwd与资源重新捕获快照，并要求结果与`expected`完全相同。

    `external_roots`与`patch_targets`须与当初捕获时一致。

    Returns:
        重新捕获的快照，等于`expected`。

    Raises:
        KernelError: `execution_plan_stale`——根、cwd或任一资源自捕获以来有变化；以及捕获本身
            的错误码。
    """
    requests = tuple(
        WorkspaceResourceRequest(location=item.location, path=item.path, access=item.access)
        for item in expected.resources
        if not (
            item.location == "workspace" and item.path == expected.cwd and item.access == "read"
        )
    )
    current = capture_workspace_snapshot(
        root,
        cwd=expected.cwd,
        resources=requests,
        external_roots=external_roots,
        platform=expected.platform,
        patch_targets=patch_targets,
    )
    if current != expected:
        raise KernelError("execution_plan_stale", "Workspace Snapshot已变化")
    return current


def _root_path_key(path: Path, platform: PlatformKind) -> str:
    """根路径参与摘要时的比较形式：Windows按大小写折叠，POSIX原样。"""
    value = str(path)
    return value.casefold() if platform == "windows" else value
