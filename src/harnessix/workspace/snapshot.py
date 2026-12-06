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

# 单个文件可进入快照的字节上限：8 MiB。文件的`st_size`超过它、或读出的字节数超过它时，
# 观察抛出`workspace_snapshot_limit`，不截断。`SecureWorkspaceReader.read_file`的`max_bytes`
# 也不得超过它。
MAX_SNAPSHOT_FILE_BYTES = 8 * 1024 * 1024
# 一次快照里全部观察内容（文件正文与目录成员列表的编码）的累计字节上限：32 MiB；
# 累计值超过它时`_observe_snapshot_resources`抛出`workspace_snapshot_limit`。
MAX_SNAPSHOT_TOTAL_BYTES = 32 * 1024 * 1024
# 单个目录可被观察的成员数上限：10,000 个；超过时目录观察抛出`workspace_snapshot_limit`（ADR
# 0143 保留了这一限制，因为计划快照仍然枚举目录）。
MAX_SNAPSHOT_DIRECTORY_ENTRIES = 10_000
# 一次快照可绑定的资源项数上限（含自动补入的cwd），与`WorkspaceSnapshot.resources`的`max_length`
# 相同。
_MAX_SNAPSHOT_RESOURCE_COUNT = 256
# 一次快照可声明的外部根个数上限，与`WorkspaceSnapshot.external_roots`的`max_length`相同。
_MAX_SNAPSHOT_EXTERNAL_ROOT_COUNT = 16
# Workspace根授予全部三种访问方式；外部根只授予`external_roots`配置里为该根列出的访问方式。
_WORKSPACE_ROOT_ACCESS = frozenset({"read", "write", "execute"})
# 外部根访问方式的规范顺序：键是访问方式，值是排序位置。`_require_valid_external_root`
# 用它检查配置只含这三种访问方式且按 read、write、execute 的顺序排列。
_ACCESS_ORDER = {"read": 0, "write": 1, "execute": 2}


def _digest(value: object) -> str:
    """计算一个值的规范JSON摘要。

    规范JSON的写法：键排序、紧凑分隔符（`,`与`:`）、保留非ASCII字符、拒绝NaN与无穷大；
    同一个值总是得到同一串字节，因此摘要可以跨进程、跨版本比较。

    Args:
        value: 可被`json.dumps`编码的值（字典、列表、元组、字符串、数字、布尔、`None`）。

    Returns:
        规范JSON的UTF-8编码的SHA-256，64 位小写十六进制。

    Raises:
        TypeError: `value`含不能编码为JSON的对象。
        ValueError: `value`含NaN或无穷大。
    """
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
        """观察根下的一条逻辑相对路径；路径上任一段是链接或不受支持的类型时拒绝。

        Args:
            path: 相对根的逻辑路径，以`/`分隔；`.`表示根本身。调用方已用`normalize_workspace_path`
                规范化。
            access: 计划对该资源的使用方式：`read`、`write`或`execute`；`execute`要求文件可执行。
            checkpoint: 上游检查点，在读取的各个步骤之间调用，它抛出的异常原样传播；`None`
                表示只按本次观察自身的时限检查。

        Returns:
            本次观察的结果：末段不存在时种类为`missing`，否则为`file`或`directory`。

        Raises:
            KernelError: 路径被拒绝、类型不受支持、超过快照上限或观察失败，错误码以`workspace_`
                开头。
        """
        ...

    def close(self) -> None:
        """释放根句柄；之后不得再调用`observe`。"""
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
        """保存一次观察的各项结果，字段含义见`_NativeObservation`。

        Args:
            kind: 资源种类：`file`、`directory`或`missing`。
            identity: 观察身份，用来判断两次观察看到的是否同一状态。
            content: 文件正文，或目录成员列表的规范编码；缺失资源为`None`。
            size: 文件字节数，或目录成员数；缺失资源为 0。
            entries: 目录成员的（名称，类型）列表，按名称排序；不是目录时为`None`。
            binding: 计划快照绑定的身份；`None`表示与`identity`相同（文件与缺失资源的情形）。
        """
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
    """为一次观察创建局部读取操作，有上游检查点时让每个检查点先消费上游。

    `timeout_seconds`等于默认时限`READ_TIMEOUT_SECONDS`时不显式传入时限，与显式传入默认值等价。

    Args:
        checkpoint: 上游检查点；`None`表示没有上游，只按本操作自身的取消与时限检查。
        timeout_seconds: 本次观察自身的读取时限，单位秒，必须是有限正数。

    Returns:
        没有上游检查点时返回`ReadOperation`；有上游检查点时返回`NativeReadOperation`，
        它的每个检查点先调用上游检查点，上游抛出的异常包成`UpstreamCheckpointError`传出。

    Raises:
        ValueError: `timeout_seconds`不是有限正数（由`ReadOperation`的构造抛出）。
    """

    if timeout_seconds == READ_TIMEOUT_SECONDS:
        return ReadOperation() if checkpoint is None else NativeReadOperation(checkpoint)
    if checkpoint is None:
        return ReadOperation(timeout_seconds=timeout_seconds)
    return NativeReadOperation(checkpoint, timeout_seconds=timeout_seconds)


class _PosixRoot:
    """POSIX原生根：经`tools.workspace.Workspace`的no-follow描述符链观察资源。

    构造时解析并固定根目录，记下根的设备号与inode。观察时路径的每一段都以不跟随链接的方式打开，
    且必须与根在同一设备上；符号链接、有多个硬链接的文件与非普通文件一律拒绝。

    安全边界：路径上任一段被换成符号链接时，按名字`lstat`与`O_NOFOLLOW`打开都会发现并拒绝，
    因此观察不会读到根以外的文件；硬链接文件被拒绝，防止同一对象在根外另有名字（Workspace
    外的别名）；`same_device`要求每一段与根在同一设备上，阻止经挂载点跳到另一个文件系统。
    `Workspace.open`在读取结束后复核每一段的名字仍指向当时打开的对象，检查与使用之间被替换时抛出
    `workspace_changed`。本类不是沙箱，不限制同一进程经其他途径访问文件。

    由`_open_native`在 POSIX 宿主上创建，调用方用完后调用`close`；同一实例不在多个线程间并发使用。
    """

    # 根目录的身份`(st_dev, st_ino)`，构造时从已打开的根描述符读出；快照记录它的摘要，
    # 根被换成另一个目录时摘要不同。
    root_identity: tuple[object, ...]

    def __init__(self, path: Path, *, patch_targets: bool = False) -> None:
        """绑定根目录并记下根的设备号与inode。

        `patch_targets`为真时路径按补丁写目标的策略校验（ADR 0172：
        密钥与证书后缀的文件可以作为写目标）；为假时按读取策略校验，`.pem`、`.key`、`.p12`、`.pfx`
        结尾的路径被拒绝。

        Args:
            path: 根目录，必须已存在；其中的符号链接在构造时解析一次，之后固定为解析结果。
            patch_targets: 只由补丁与回滚传真，见上文。

        Raises:
            KernelError: `workspace_binding_invalid`，根目录不存在、无法打开、不是目录，
                或当前系统不支持`O_NOFOLLOW`。
        """
        try:
            # 单个相对路径至多 4096 个UTF-8字节、128 段；超过时路径按`path_denied`拒绝。
            self._workspace = Workspace(
                path, path_max_bytes=4096, path_max_parts=128, patch_targets=patch_targets
            )
            self.path = self._workspace.root
            with self._workspace.open(".", ReadOperation(), directory=True) as descriptor:
                info = os.fstat(descriptor)
                self.root_identity = (info.st_dev, info.st_ino)
                # 根所在的设备号；每次观察都要求路径的每一段位于这个设备上，不跨越挂载点。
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

        流程：
        1. 按读取策略或补丁写目标策略校验路径并拆成路径段（这一步在异常翻译之外，见Raises）；
        2. 创建本次观察的读取操作（`_read_operation`）；
        3. 在父目录的描述符下以不跟随链接的方式检查末段：不存在时返回“缺失”观察；是符号链接，
           或既不是普通文件也不是目录时拒绝；
        4. 打开并读出已存在的资源；`access`为`execute`时，文件必须带可执行位。
        第3、4步的异常统一翻译成`workspace_`前缀的错误码，`KernelError`原样上抛。

        Args:
            path: 相对根的逻辑路径；`.`表示根本身。
            access: 计划对该资源的使用方式：`read`、`write`或`execute`。
            checkpoint: 上游检查点，在读取的各个步骤之间调用；它抛出的异常原样传播
                （先包成`UpstreamCheckpointError`，在这里解包）。`None`表示没有上游检查点。
            read_timeout_seconds: 本次观察自身的读取时限，单位秒，缺省`READ_TIMEOUT_SECONDS`
                （5 秒）。

        Returns:
            文件：种类`file`，观察身份是修订状态（设备号、inode、模式、链接数、大小、
            修改与变更时间），内容是全部字节。目录：种类`directory`，
            观察身份是稳定目录身份加成员编码的SHA-256，计划绑定身份只含对象与权限（ADR 0143），
            内容是成员编码，大小是成员数。末段不存在：
            种类`missing`，身份是父目录的稳定身份加末段名称。

        Raises:
            ReadToolError: `path_denied`，第1步路径语法不合法或命中敏感名称、拒绝后缀；
                这一步不在翻译范围内，以原始异常传出。
            ValueError: `read_timeout_seconds`不是有限正数。
            KernelError: `workspace_path_denied`（末段是符号链接或类型不受支持，
                或读取层报`path_denied`时为`workspace_path_denied`）、`workspace_execute_denied`
                （要求执行而文件没有可执行位）、`workspace_parent_missing`
                （父目录不存在）、`workspace_snapshot_limit`（超过文件或目录上限）、
                `workspace_observation_failed`（其他操作系统错误），以及`workspace_`
                加读取层错误码（如`workspace_timeout`、`workspace_workspace_changed`、
                `workspace_wrong_file_type`）。
            TurnCancelled: 本次读取操作被取消。
            BaseException: 上游检查点抛出的任何异常，原样传出。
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

        流程：
        1. 路径段为空（观察根本身）时直接按目录读出根；
        2. 以不跟随链接的方式打开父目录（同设备要求），在父目录描述符下`lstat`末段；
        3. 末段不存在时返回缺失观察；是符号链接或既不是普通文件也不是目录时抛错；
        4. 关闭父目录描述符后，从根重新逐段打开完整路径并读出内容（`_observe_existing`）。
        读取层异常不在这里翻译，由`observe`统一翻译。

        Args:
            path: 相对根的逻辑路径，与`parts`对应。
            parts: `path`经策略校验后的路径段；空元组表示根本身。
            operation: 本次观察的读取操作，提供取消与时限检查。
            access: 计划对该资源的使用方式，原样交给`_observe_existing`。

        Returns:
            末段不存在时是缺失观察，否则是`_observe_existing`读出的文件或目录观察。

        Raises:
            KernelError: `workspace_path_denied`，末段是符号链接或类型不受支持；
                以及`_observe_existing`抛出的错误码。
            ReadToolError: 读取层拒绝路径或检测到变化。
            FileNotFoundError: 父目录不存在。
            OSError: 其他操作系统错误。
        """
        # 第1步：路径段为空表示观察根本身。
        parent = "/".join(parts[:-1]) or "."
        name = parts[-1] if parts else None
        if name is None:
            return self._observe_existing(".", operation, directory=True, access=access)
        # 第2、3步：在父目录描述符下按名字`lstat`末段，不跟随链接。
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
        # 第4步：父目录描述符已关闭，从根重新逐段打开完整路径并读出内容。
        return self._observe_existing(path, operation, directory=directory, access=access)

    def _observe_existing(
        self, path: str, operation: ReadOperation, *, directory: bool, access: ResourceAccess
    ) -> _Observed:
        """打开已存在的文件或目录并读出内容：目录编码其成员列表，文件读出全部字节且不得超过上限。

        流程：
        1. 从根逐段打开目标（同设备要求）；
        2. 要求执行而文件没有任何可执行位时拒绝；
        3. 目录：枚举成员（不跟随成员里的链接），身份取稳定目录身份加成员编码的摘要；
        4. 文件：`st_size`超过上限时拒绝；否则每次至多读 64 KiB，每次读之前检查取消与时限，
           累计超过上限时拒绝（防止读取期间文件被追加到超过上限）。
        `with`块正常结束时`Workspace.open`复核文件修订状态与整条路径，
        内容在读取期间变化时抛`workspace_changed`。

        Args:
            path: 相对根的逻辑路径；`.`表示根本身。
            operation: 本次观察的读取操作。
            directory: 目标应为目录（真）还是普通文件（假），由调用方按`lstat`结果给出。
            access: 计划对该资源的使用方式；只有`execute`会额外检查可执行位。

        Returns:
            目录或文件的观察，内容与身份见`observe`的Returns。

        Raises:
            KernelError: `workspace_execute_denied`、`workspace_snapshot_limit`。
            ReadToolError: 读取层拒绝路径、类型不符、检测到变化或超时。
            OSError: 打开或读取失败。
        """
        with self._workspace.open(
            path,
            operation,
            directory=directory,
            same_device=self._root_device,
        ) as descriptor:
            info = os.fstat(descriptor)
            if access == "execute" and not directory and info.st_mode & 0o111 == 0:
                raise KernelError("workspace_execute_denied", "Workspace文件不可执行")
            # 目录：枚举成员；检查点只在操作带上游检查点时传入，成员枚举的每一项之前调用。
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
            # 文件：逐块读出；每块至多 64 KiB，且至多读到上限加 1 字节，以便发现超限。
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
        """返回目录跨观察的稳定身份：只含与执行相关的元数据，成员变化由成员编码的摘要另行绑定。

        Args:
            info: 目录描述符的`fstat`结果。

        Returns:
            （设备号，inode，模式，链接数，属主，属组）。链接数在APFS上随成员数变化，
            因此这个身份只用于观察身份，计划绑定身份改用不含链接数的`_directory_binding`。
        """

        return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid, info.st_gid)

    def close(self) -> None:
        """关闭根描述符。"""
        self._workspace.close()


def _directory_binding(info: os.stat_result) -> tuple[int, ...]:
    """返回计划快照对目录的绑定身份：对象与权限（ADR 0143）。

    成员数（APFS把它计入链接数）与成员列表不在其中，审批期间目录里出现或消失无关文件不会使计划过期；
    目录被换成另一个目录、或权限与属主变化时绑定身份不同。

    Args:
        info: 目录描述符的`fstat`结果。

    Returns:
        （设备号，inode，模式，属主，属组）。
    """
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid)


def _missing_below(parent: os.stat_result, name: str) -> _Observed:
    """构造“父目录存在而名称不存在”的缺失观察。

    Args:
        parent: 父目录描述符的`fstat`结果。
        name: 不存在的末段名称。

    Returns:
        种类为`missing`的观察：观察身份是父目录的稳定身份加名称，
        计划绑定身份是父目录的绑定身份加名称，内容为`None`，大小为 0。
        父目录被替换时两种身份都会变化。
    """
    return _Observed(
        "missing",
        (*_PosixRoot._stable_directory_identity(parent), name),
        None,
        0,
        binding=(*_directory_binding(parent), name),
    )


def bound_size(observed: _NativeObservation) -> int:
    """返回计划快照为一次观察记录的大小。

    Args:
        observed: 一次原生观察。

    Returns:
        目录返回 0（成员数不绑定，ADR 0143）；文件返回字节数；缺失资源返回 0。
    """
    return 0 if observed.kind == "directory" else observed.size


def _native_platform() -> PlatformKind:
    """返回当前宿主的平台。

    Returns:
        `os.name`为`posix`时返回`posix`，为`nt`时返回`windows`。

    Raises:
        KernelError: `workspace_platform_unsupported`，宿主既不是POSIX也不是Windows。
    """
    if os.name == "posix":
        return "posix"
    if os.name == "nt":
        return "windows"
    raise KernelError("workspace_platform_unsupported", "当前Workspace平台不受支持")


def _open_native(path: Path, platform: PlatformKind, *, patch_targets: bool = False) -> _NativeRoot:
    """按平台打开原生根。

    Args:
        path: 根目录。
        platform: 路径语义所属的平台，必须与当前宿主一致。
        patch_targets: 只由补丁与回滚传真：POSIX根改用补丁写目标策略（ADR 0172）；Windows
            根不使用这个参数。

    Returns:
        POSIX宿主上的`_PosixRoot`，或Windows宿主上的`WindowsWorkspaceRoot`。

    Raises:
        KernelError: `workspace_platform_unsupported`，请求平台与当前宿主不一致；
            `workspace_binding_invalid`，根目录绑定失败。
    """
    if platform == "posix" and os.name == "posix":
        return _PosixRoot(path, patch_targets=patch_targets)
    if platform == "windows" and os.name == "nt":
        from harnessix.workspace.windows import WindowsWorkspaceRoot

        return WindowsWorkspaceRoot(path)
    raise KernelError("workspace_platform_unsupported", "请求平台与当前宿主不一致")


def creatable_resource_keys(
    requests: Sequence[WorkspaceResourceRequest], platform: PlatformKind
) -> frozenset[tuple[str, str]]:
    """返回本次快照里可以位于尚不存在的父目录之下的资源比较键：写目标及其全部祖先（ADR 0137）。

    读取与执行请求仍要求父目录存在；祖先需要一并放行，否则缺失目录下的写目标无法绑定父目录历史。

    Args:
        requests: 本次快照的全部资源请求；只有`access`为`write`的请求参与计算。
        platform: 路径比较键所属的平台（Windows不区分大小写）。

    Returns:
        （根名称，路径比较键）的集合，包含每个写目标的路径及其从第一段起的全部前缀；
        没有写请求时为空。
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
    """判断该根的事务端口发布新建文件时是否补建缺失的父目录。

    POSIX自ADR 0137起补建，Windows自ADR 0137第2版起补建。

    Args:
        native: 已打开的原生根。

    Returns:
        是`_PosixRoot`，或在Windows宿主上是`WindowsWorkspaceRoot`时返回真；其他对象返回假。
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
    """把“父目录不存在”的拒绝改为缺失观察，但只对本次快照可新建的资源这样做，其余情况原样抛出。

    改为缺失观察的三个条件同时成立：拒绝的错误码是`workspace_parent_missing`；
    该根的事务端口在发布时补建父目录（`creates_missing_parents`）；资源是写目标或写目标的祖先
    （`creatable_resource_keys`）。这样读取与执行请求不会因为父目录缺失而被当成“可新建”。

    Args:
        native: 资源所在的已打开原生根。
        request: 被拒绝的资源请求。
        rejection: 观察该请求时抛出的`KernelError`。
        requests: 本次快照的全部资源请求，用来计算可新建的资源。
        platform: 路径语义所属的平台。
        checkpoint: 上游检查点，交给逐级观察祖先时使用；`None`表示没有上游。

    Returns:
        缺失观察，身份绑定最近的已有祖先目录及其下自首个缺失段起的路径。

    Raises:
        KernelError: 三个条件任一不成立时原样抛出`rejection`；以及`_observe_below_missing_parent`
            抛出的错误码。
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

    流程：
    1. 把路径拆成路径段（POSIX经读取策略校验，Windows经路径规范化）；
    2. 从直接父目录起逐级向上观察祖先：报`workspace_parent_missing`的祖先跳过，继续向上；
    3. 第一个不报父目录缺失的祖先若观察为缺失（它的父目录存在而它不存在），
       返回由它的身份加其下剩余路径段构成的缺失观察；
    4. 若该祖先存在（是文件或目录），说明刚才还缺失的路径此刻已经出现，抛出`workspace_changed`。

    每个祖先仍经`observe`的同一条no-follow链，已有路径段是符号链接或非目录时照旧拒绝，
    不会被当作缺失。

    Args:
        native: 资源所在的已打开原生根。
        path: 资源的逻辑路径。
        platform: 路径语义所属的平台。
        checkpoint: 上游检查点；`None`表示没有上游。

    Returns:
        种类为`missing`的观察，观察身份与计划绑定身份分别是祖先的对应身份加剩余路径段。

    Raises:
        KernelError: `workspace_changed`，观察期间有并发创建；以及观察祖先时的其他错误码。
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
    """观察第1代快照的一项资源请求；父目录缺失时转入可新建资源的判定。

    Args:
        native: 资源所在的已打开原生根。
        request: 要观察的资源请求。
        requests: 本次快照的全部资源请求。
        platform: 路径语义所属的平台。

    Returns:
        资源的观察；父目录缺失而资源可新建时是缺失观察。

    Raises:
        KernelError: 观察失败，且不属于可改为缺失观察的情形。
    """
    try:
        return native.observe(request.path, access=request.access)
    except KernelError as error:
        return observe_creatable_resource(native, request, error, requests, platform)


@dataclass(frozen=True, slots=True)
class SecureDirectoryEntry:
    """目录的一个成员：名称与类型。类型取自不跟随链接的检查，符号链接如实报告为`symlink`。

    由`SecureWorkspaceReader.list_directory`创建并返回给只读扩展（产品配置读取、预检）；不可变。

    Attributes:
        name: 成员在目录里的名称（单段，不含分隔符）。
        kind: `file`普通文件，`directory`目录，`symlink`符号链接（不跟随，不报告目标），`special`
            其他类型（设备、FIFO、套接字等）。
    """

    name: str
    kind: Literal["file", "directory", "symlink", "special"]


class SecureWorkspaceReader:
    """复用Workspace句柄链，为只读扩展提供跨平台、无跟随的根能力。

    使用者是产品配置的读取（`product_config.codec`）与预检
    （`product_runtime.preflight.environment`）。构造时打开并固定根目录；
    之后的每次读取都从这个根出发逐段以不跟随链接的方式打开，路径中的符号链接、Reparse Point、
    硬链接文件与非普通文件都被拒绝，因此只读扩展不会被链接引到根外。调用方负责`close`，
    或把本对象用作上下文管理器；同一实例不在多个线程间并发使用。

    Attributes:
        platform: 路径语义所属的平台，`posix`或`windows`。
        path: 根目录的绝对路径（POSIX上是解析符号链接后的路径）。
        root_identity: 根目录对象的身份，见`_NativeRoot.root_identity`。
    """

    def __init__(self, root: str | Path, *, platform: PlatformKind | None = None) -> None:
        """打开并固定根目录；调用方负责`close`，或把本对象用作上下文管理器。

        Args:
            root: 根目录，必须已存在。
            platform: 路径语义所属的平台，必须与当前宿主一致；`None`表示取当前宿主的平台。

        Raises:
            KernelError: `workspace_binding_invalid`，根目录绑定失败；
                `workspace_platform_unsupported`，宿主平台不受支持或与`platform`不一致。
        """
        self.platform = platform or _native_platform()
        self._root = _open_native(Path(root), self.platform)
        self.path = self._root.path
        self.root_identity = self._root.root_identity

    def read_file(self, path: str, *, max_bytes: int) -> bytes:
        """读取根下一个普通文件的全部内容。

        流程：
        1. 检查`max_bytes`；
        2. 规范化路径，再逐段以不跟随链接的方式打开并读出（单个文件至多`MAX_SNAPSHOT_FILE_BYTES`）；
        3. 目标不是普通文件、或大小超过`max_bytes`时拒绝。

        Args:
            path: 相对根的逻辑路径（以`/`分隔）。
            max_bytes: 可接受的最大字节数，必须是`int`，取值 1 到`MAX_SNAPSHOT_FILE_BYTES`
                （8 MiB）。

        Returns:
            文件的全部字节。

        Raises:
            ValueError: `max_bytes`不是`int`或超出范围。
            KernelError: `workspace_path_denied`（路径不合法、含链接，或目标不存在、
                不是普通文件）、`workspace_snapshot_limit`（超过上限）、
                `workspace_parent_missing`，以及其他观察失败的错误码。
            ReadToolError: POSIX上路径命中读取策略的敏感名称或拒绝后缀时为`path_denied`，不翻译
                （见`_PosixRoot.observe`）。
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

        Args:
            path: 相对根的逻辑路径，缺省`.`表示根本身。
            max_entries: 可接受的最多成员数，必须是`int`，取值 1 到
                `MAX_SNAPSHOT_DIRECTORY_ENTRIES`（10,000）。

        Returns:
            目录成员，按名称排序；空目录返回空元组。

        Raises:
            ValueError: `max_entries`不是`int`或超出范围。
            KernelError: `workspace_path_denied`（目标不是目录）、`workspace_snapshot_limit`
                （成员数超过上限）、`workspace_changed`，以及其他观察失败的错误码。
            ReadToolError: POSIX上路径命中读取策略的拒绝规则时为`path_denied`，不翻译。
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
        """释放根句柄；之后不得再读取。"""
        self._root.close()

    def __enter__(self) -> Self:
        """进入上下文，返回本对象；根在构造时已打开。"""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """退出上下文时释放根句柄；不吞掉块内抛出的异常。"""
        self.close()


def _build_snapshot_requests(
    resources: Sequence[WorkspaceResourceRequest], cwd: str, platform: PlatformKind
) -> list[WorkspaceResourceRequest]:
    """保留原请求顺序，补入cwd的read请求，并在逐项观察前检查完整的资源项数。

    Args:
        resources: 调用方计划绑定的资源请求。
        cwd: 已规范化的工作目录（相对Workspace根）。
        platform: 路径比较键所属的平台。

    Returns:
        原请求按原顺序，若其中没有（`workspace`，cwd，`read`）这一项，则在末尾补上。

    Raises:
        KernelError: `workspace_snapshot_limit`，补入cwd后资源项数超过 256。
    """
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
    """对计划涉及的根、cwd和资源生成有界内容快照（第1代，算法`selected-resources-sha256/v1`）。

    步骤如下；任一步失败都抛出`KernelError`，已打开的根全部关闭，不返回快照：

    1. 规范化cwd，检查资源项数（至多 256 项）与外部根个数（至多 16 个）。
    2. 打开Workspace根；按名称顺序校验并打开每个外部根，记下外部根的路径摘要与根身份摘要。
    3. 确认cwd是目录，并把cwd作为一项read资源补进请求。
    4. 逐项观察资源（查重、确认根存在且授予所需访问方式、累计内容不超过总量上限），观察记录按根、
       路径比较键与访问方式排序。
    5. 组装快照：Workspace标识由平台、根路径摘要与根身份摘要派生，`revision`是全部内容的摘要。

    Args:
        root: Workspace根目录。
        cwd: 相对根的工作目录，必须是目录；它总是作为一项read资源进入快照。
        resources: 计划要绑定的资源，最多256项，不得重复。
        external_roots: 外部根，名称到（根路径，授予的访问方式）的映射，最多16个；
            访问方式不得重复，并按read、write、execute排列。`None`表示没有外部根。
        platform: 路径语义所属的平台，必须与当前宿主一致；`None`表示取当前宿主的平台。
        patch_targets: 只由补丁与回滚传真：Workspace根改用补丁写目标策略（ADR 0172），
            外部根不受影响。

    Returns:
        通过自身校验的快照；资源按根、路径比较键与访问方式排序。

    Raises:
        KernelError: `workspace_snapshot_limit`、`workspace_snapshot_duplicate`、
            `workspace_external_root_invalid`、`workspace_access_denied`、`workspace_cwd_invalid`、
            `workspace_binding_invalid`、`workspace_platform_unsupported`，以及逐项观察的错误码。
        ReadToolError: POSIX上某条路径命中读取策略的拒绝规则时为`path_denied`，不翻译
            （见`_PosixRoot.observe`）。
    """
    selected_platform = platform or _native_platform()
    normalized_cwd = normalize_workspace_path(cwd, selected_platform)
    declared_external_roots = external_roots or {}
    has_too_many_resources = len(resources) > _MAX_SNAPSHOT_RESOURCE_COUNT
    if has_too_many_resources or len(declared_external_roots) > _MAX_SNAPSHOT_EXTERNAL_ROOT_COUNT:
        raise KernelError("workspace_snapshot_limit", "Workspace快照资源超过上限")
    # 第2步：打开Workspace根；`ExitStack`保证之后任一步失败时关闭已打开的全部根。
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
        # 第3步：cwd必须是目录。
        cwd_observation = workspace_root.observe(normalized_cwd, access="read")
        if cwd_observation.kind != "directory":
            raise KernelError("workspace_cwd_invalid", "Workspace cwd不是目录")
        requested = _build_snapshot_requests(resources, normalized_cwd, selected_platform)
        # 第4、5步：逐项观察并组装快照。
        observations = _observe_snapshot_resources(
            requested, roots_by_location, external_contracts, selected_platform
        )
        return _assemble_snapshot(
            workspace_root, selected_platform, normalized_cwd, external_contracts, observations
        )


def _require_valid_external_root(location: str, access: tuple[ResourceAccess, ...]) -> None:
    """要求外部根的配置合法。

    合法的条件：名称不是`workspace`（避免与Workspace根混淆）；访问方式非空、不重复、只含
    read、write、execute，且按这个顺序排列（规范顺序保证同一配置得到同一快照摘要）。

    Args:
        location: 外部根的名称。
        access: 为该外部根配置的访问方式。

    Raises:
        KernelError: `workspace_external_root_invalid`，任一条件不成立。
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
    """构造已打开的外部根在快照里的记录：根路径与根身份只以摘要出现，不记录明文路径。

    Args:
        location: 外部根的名称。
        external: 已打开的外部根。
        access: 为该外部根配置的访问方式，已通过`_require_valid_external_root`。
        platform: 根路径摘要所用的平台（Windows按大小写折叠后摘要）。

    Returns:
        外部根记录：名称、根路径摘要、根身份摘要与访问方式。
    """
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

    每一项依次：
    1. 规范化路径并查重（根、路径比较键、访问方式三者相同即为重复）；
    2. 确认所在的根已打开，且该根授予了所需访问方式；
    3. 观察资源，父目录缺失而资源可新建时记为缺失观察；
    4. 累计观察内容的字节数，累计值超过`MAX_SNAPSHOT_TOTAL_BYTES`
       时立即抛出`workspace_snapshot_limit`。

    Args:
        requested: 已补入cwd的全部资源请求。
        roots: 根名称到已打开原生根的映射，含`workspace`。
        external_contracts: 外部根记录，提供每个外部根授予的访问方式。
        platform: 路径语义所属的平台。

    Returns:
        每个请求一条观察记录，按根名称、路径比较键与访问方式排序。

    Raises:
        KernelError: `workspace_snapshot_duplicate`、`workspace_external_root_invalid`
            （资源引用未知的根）、`workspace_access_denied`、`workspace_snapshot_limit`，
            以及逐项观察的错误码。
    """
    observations: list[WorkspaceResourceObservation] = []
    # 已观察内容的累计字节数（文件正文与目录成员编码）；缺失资源不计。
    total_bytes = 0
    # 已出现的（根名称，路径比较键，访问方式），用于查重。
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

    Args:
        location: 根名称；`workspace`表示Workspace根。
        external_contracts: 已打开的外部根记录。

    Returns:
        Workspace根返回read、write、execute三种；外部根返回其配置的访问方式。
    """
    if location == "workspace":
        return _WORKSPACE_ROOT_ACCESS
    return frozenset(next(root.access for root in external_contracts if root.location == location))


def _build_resource_observation(
    request: WorkspaceResourceRequest, path: str, observed: _NativeObservation
) -> WorkspaceResourceObservation:
    """构造一项资源在快照里的记录：身份只记计划绑定身份的摘要；只有读到正文的文件才有内容摘要。

    Args:
        request: 资源请求，提供根名称与访问方式。
        path: 已规范化的资源路径。
        observed: 该资源的原生观察。

    Returns:
        观察记录：`identity`是计划绑定身份的规范JSON摘要；文件的`content_sha256`是正文的SHA-256，
        目录与缺失资源为`None`；`size`见`bound_size`。
    """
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

    `workspace_id`是平台、根路径摘要与根身份摘要的摘要；`revision`是`payload`（算法名、
    平台、Workspace标识、根路径摘要、根身份摘要、cwd、外部根与资源）的规范JSON摘要。

    Args:
        workspace: 已打开的Workspace根。
        platform: 路径语义所属的平台。
        cwd: 已规范化的工作目录。
        external_contracts: 外部根记录，按名称排序。
        observations: 已排序的资源观察记录。

    Returns:
        第1代快照；任一字段不同都会使`revision`不同。
    """
    # Workspace标识：平台、根路径摘要与根身份摘要三者的摘要。
    root_path_digest = _digest(_root_path_key(workspace.path, platform))
    root_identity = _digest(workspace.root_identity)
    workspace_id = _digest(
        {
            "platform": platform,
            "root_path_digest": root_path_digest,
            "root_identity": root_identity,
        }
    )
    # `revision`覆盖的内容：算法名与快照的全部字段。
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

    流程：
    1. 从`expected.resources`取出资源请求，去掉捕获时自动补入的cwd读取项（重新捕获会再补一次）；
    2. 用`expected`记录的cwd与平台重新捕获；
    3. 比较两份快照，任何字段不同都判定计划过期。

    Args:
        expected: 计划里保存的快照。
        root: Workspace根目录，应与捕获时是同一个目录。
        external_roots: 外部根配置，须与捕获时一致；`None`表示没有外部根。
        patch_targets: 须与捕获时一致；只由补丁与回滚传真。

    Returns:
        重新捕获的快照，等于`expected`。

    Raises:
        KernelError: `execution_plan_stale`——根、cwd或任一资源自捕获以来有变化；
            以及捕获本身的错误码。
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
    """返回根路径参与摘要时的比较形式。

    Args:
        path: 根目录的绝对路径。
        platform: 路径语义所属的平台。

    Returns:
        Windows按`str.casefold`折叠大小写后的路径（Windows路径不区分大小写）；POSIX原样返回。
    """
    value = str(path)
    return value.casefold() if platform == "windows" else value
