"""Windows本地NTFS文件成员端口；复用同一Workspace事务状态机和只观察恢复。

提供与POSIX端口（`filesystem.py`）对应的三件事：观察一个成员的当前版本，应用一个成员的修改，
回滚后清理空目录。操作期间持有父目录链上每一段的句柄，不跟随Junction等Reparse Point；替换文件
用同目录的临时文件加按句柄改名。只支持Windows 11起、本地固定NTFS卷上的Workspace；文件权限
一律按0644记录。

本模块不推进事务记录，也不判断成员该不该写：这些在`filesystem.py`的状态机里。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID, uuid4

from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILE_BYTES,
    WorkspaceFileVersion,
    WorkspaceMutation,
)
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.windows_io import WindowsFileOperations, windows_transaction_supported
from harnessix.delivery.windows_metadata import WindowsFileSecurity, check_regular_file
from harnessix.domain.errors import KernelError
from harnessix.execution.contracts import canonical_digest
from harnessix.workspace.contracts import WorkspaceSnapshot
from harnessix.workspace.paths import normalize_workspace_path
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2
from harnessix.workspace.windows import (
    _FILE_ATTRIBUTE_DIRECTORY,
    _FILE_ATTRIBUTE_REPARSE_POINT,
    WindowsWorkspaceRoot,
    _read_all,
)

# ERROR_FILE_NOT_FOUND、ERROR_PATH_NOT_FOUND：路径上有一段不存在。
_NOT_FOUND = frozenset({2, 3})


class _MissingParent(FileNotFoundError):
    """成员的父目录链上有缺失段，该成员必然不存在；与POSIX端口相同，只在本模块内使用。"""


@contextmanager
def _parent(
    root: Path,
    path: str,
    source: WorkspaceSnapshot | WorkspaceSnapshotV2 | None = None,
    *,
    create_missing: bool = False,
) -> Iterator[tuple[WindowsWorkspaceRoot, WindowsFileOperations, int, Path, str]]:
    """整个成员操作期间固定所有父段；不跟随Junction。

    create_missing只用于新建文件成员（ADR 0137第2版，Beta Issue #16）：自最深的已有目录起逐段补建，
    每段建好后重新打开并核对是目录、不是Reparse Point、仍在根下；
    块内失败时只删除本次补建且仍为空的目录。

    流程：
    1. 本机必须支持Windows事务端口（Windows 11起），路径不能是根。
    2. 打开Workspace根；给了来源快照时，根的平台、对象身份与路径摘要必须与快照相同，防止
       根目录在规划后被换成另一个目录（例如改名后在原路径新建同名目录）。
    3. 逐段打开并持有父目录链的句柄（`_open_parent_chain`），必要时补建缺失段。
    4. 把根、IO操作、父目录句柄、父目录路径与文件名交给调用方。
    5. 退出时先关闭全部父目录句柄；块内失败时再删除本次补建的空目录；最后关闭根。

    Args:
        root: Workspace根目录。
        path: 成员的相对路径（会按Windows规则规范化）。
        source: 计划的来源快照，用于核对根身份；`None`表示不核对（能力探测与回滚清理）。
        create_missing: 为真时补建缺失的父目录段（仅新建文件的成员）。

    Yields:
        `(根对象, IO操作, 父目录句柄, 父目录路径, 文件名)`；句柄由本函数关闭。

    Raises:
        KernelError: `delivery_platform_unsupported`本机不支持或卷不是本地NTFS；
            `delivery_path_denied`路径是根；`delivery_source_changed`根身份已变或补建的目录被替换；
            `workspace_path_denied`父对象不是目录或最终路径在根外。
        _MissingParent: `create_missing`为假且有父目录段不存在。
        OSError: Win32调用失败（不存在以外的原因）。
    """

    if not windows_transaction_supported():
        raise KernelError("delivery_platform_unsupported", "Windows事务要求Windows 11原生端口")
    normalized = normalize_workspace_path(path, "windows")
    if normalized == ".":
        raise KernelError("delivery_path_denied", "Windows事务不能写根目录")
    parent, _, name = normalized.rpartition("/")
    native = WindowsWorkspaceRoot(root)
    handles: list[int] = []
    created: list[tuple[Path, tuple[object, ...] | None]] = []
    failed = True
    operations: WindowsFileOperations | None = None
    try:
        operations = WindowsFileOperations(native._kernel32)
        if source is not None and (
            source.platform != "windows"
            or source.root_identity != canonical_digest(native.root_identity)
            or source.root_path_digest != canonical_digest(str(native.path).casefold())
        ):
            raise KernelError("delivery_source_changed", "Windows事务Workspace根身份已经变化")
        handles = _open_parent_chain(
            native, operations, parent, created if create_missing else None
        )
        yield native, operations, handles[-1], native.path / Path(parent), name
        failed = False
    finally:
        # 先关闭自己的句柄：它们不共享删除，持有时连本次补建的空目录也删不掉。
        native._close_all(handles)
        if failed and operations is not None:
            _remove_created_directories(native, operations, created)
        native.close()


def _open_parent_chain(
    native: WindowsWorkspaceRoot,
    operations: WindowsFileOperations,
    parent: str,
    created: list[tuple[Path, tuple[object, ...] | None]] | None,
) -> list[int]:
    """打开并核对父目录链；created为None时缺失段按_MissingParent报出，否则逐段补建并登记。

    步骤：
    1. 打开已存在的最深前缀（`_open_existing_prefix`）。
    2. 该前缀的最终路径必须仍在Workspace根下，且是目录。
    3. 确认所在卷是本地NTFS，然后才补建缺失的段（`_create_missing_directories`）：
       不支持的卷上不会留下任何目录。

    第2、3步失败时关闭第1步打开的全部句柄再抛出。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        parent: 父目录的规范相对路径；空串表示根。
        created: 补建目录的登记表；`None`表示不补建，缺失段报`_MissingParent`。

    Returns:
        从根到父目录逐段打开的句柄，最后一个是父目录本身。
    """

    parts = parent.split("/") if parent else []
    handles, final, depth = _open_existing_prefix(native, parts, may_create=created is not None)
    try:
        native._assert_under_root(final)
        if native._information(handles[-1]).attributes & _FILE_ATTRIBUTE_DIRECTORY == 0:
            raise KernelError("workspace_path_denied", "Windows事务父对象不是目录")
        # 先确认卷再补建：不支持的卷上不留下任何目录。
        operations.require_local_ntfs(handles[-1], native.path.anchor)
        _create_missing_directories(native, operations, parts, depth, handles, created)
        return handles
    except BaseException:
        native._close_all(handles)
        raise


def _open_existing_prefix(
    native: WindowsWorkspaceRoot, parts: list[str], *, may_create: bool
) -> tuple[list[int], str, int]:
    """从完整路径开始逐段缩短，打开父目录链里已存在的最深前缀。

    Args:
        native: 已打开的Workspace根。
        parts: 父目录的各段。
        may_create: 是否允许存在缺失段（调用方随后补建）。

    Returns:
        (逐段打开的句柄, 前缀的最终路径, 前缀的段数)。段数小于`len(parts)`时，其后的段都不存在。

    Raises:
        _MissingParent: 有段不存在而`may_create`为False。
        OSError: 打开失败的原因不是“不存在”，或连根都打不开。
    """
    depth = len(parts)
    while True:
        try:
            handles, final = native._open_chain("/".join(parts[:depth]) or ".", data=False)
            return handles, final, depth
        except OSError as error:
            if error.errno not in _NOT_FOUND or depth == 0:
                raise
            if not may_create:
                raise _MissingParent from None
            depth -= 1


def _create_missing_directories(
    native: WindowsWorkspaceRoot,
    operations: WindowsFileOperations,
    parts: list[str],
    depth: int,
    handles: list[int],
    created: list[tuple[Path, tuple[object, ...] | None]] | None,
) -> None:
    """逐段补建第`depth`段之后缺失的目录，把每个新目录的句柄追加到`handles`。

    每建一个目录先以“身份未知”（None）登记进`created`，打开并确认它是目录、不是重解析点（符号
    链接或挂载点）、最终路径仍在根下之后，再把登记换成它的对象身份。失败后的清理
    （`_remove_created_directories`）对已登记身份的目录要求身份仍相符才删除。

    `CreateDirectoryW`在名称上已有任何对象（含Junction）时失败，所以不会覆盖或跟随别人放置的对象。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        parts: 父目录的各段。
        depth: 已存在的段数；从第`depth`段（下标从0开始）起补建。
        handles: 已打开的句柄列表，新目录的句柄追加在末尾。
        created: 补建目录的登记表，不能为`None`。

    Raises:
        OSError: 创建或打开目录失败。
        KernelError: `workspace_path_denied`新目录的最终路径在根外；
            `delivery_source_changed`，新建的目录被替换成了重解析点或非目录。
    """
    for index in range(depth, len(parts)):
        directory = native.path / Path(*parts[: index + 1])
        assert created is not None
        operations.create_directory(directory)
        created.append((directory, None))
        handles.append(native._open(directory, data=False))
        info = native._information(handles[-1])
        if info.attributes & _FILE_ATTRIBUTE_REPARSE_POINT or not (
            info.attributes & _FILE_ATTRIBUTE_DIRECTORY
        ):
            raise KernelError("delivery_source_changed", "Windows事务补建的目录已被替换")
        native._assert_under_root(native._final_path(handles[-1]))
        created[-1] = (directory, native._object_identity(info))


def _remove_created_directories(
    native: WindowsWorkspaceRoot,
    operations: WindowsFileOperations,
    created: list[tuple[Path, tuple[object, ...] | None]],
) -> None:
    """由深到浅删除本次补建、仍为空的目录；已不是当初建的那个、非空或打不开时停止，保留原样。

    调用前父目录链的句柄必须已经关闭：这些句柄不共享删除，持有时连空目录也删不掉。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        created: 按创建顺序（由浅到深）登记的`(目录路径, 对象身份或None)`。
    """

    for directory, identity in reversed(created):
        if not _delete_empty_directory(native, operations, directory, identity):
            return


def _delete_empty_directory(
    native: WindowsWorkspaceRoot,
    operations: WindowsFileOperations,
    directory: Path,
    identity: tuple[object, ...] | None,
) -> bool:
    """按句柄删除一个空目录；非空目录的删除由文件系统拒绝。删掉时返回True。

    删除前核对：句柄指向的对象是目录、不是Reparse Point、身份等于登记的身份（给出时）、
    最终路径仍在根下。任何一项不成立或系统调用失败都不删除。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        directory: 目录的绝对路径。
        identity: 创建时登记的对象身份；`None`表示不核对身份。

    Returns:
        删除成功时为`True`；目录不存在、核对不通过、非空或调用失败时为`False`。
    """

    handle: int | None = None
    try:
        handle = operations.open_existing(directory, delete=True)
        if handle is None:
            return False
        info = native._information(handle)
        if (
            info.attributes & _FILE_ATTRIBUTE_REPARSE_POINT
            or not info.attributes & _FILE_ATTRIBUTE_DIRECTORY
            or (identity is not None and native._object_identity(info) != identity)
        ):
            return False
        native._assert_under_root(native._final_path(handle))
        operations.delete(handle)
        return True
    except (OSError, KernelError):
        return False
    finally:
        if handle is not None:
            operations.kernel.CloseHandle(handle)


def remove_empty_windows_directories(root: Path, directories: Sequence[str]) -> None:
    """回滚后由深到浅删除原Patch补建、仍为空的目录（ADR 0137第2.4节）；其余保留原样，不报错。

    Args:
        root: Workspace根目录。
        directories: 要尝试删除的目录的规范路径。
    """

    for directory in sorted(directories, reverse=True):
        try:
            with _parent(root, directory) as (native, operations, _, parent, name):
                _delete_empty_directory(native, operations, parent / name, None)
        except (OSError, KernelError):
            continue


def _version(
    native: WindowsWorkspaceRoot, operations: WindowsFileOperations, handle: int | None
) -> WorkspaceFileVersion:
    """同一叶句柄双观测内容与身份；Windows版本模式只表示普通文件0644。

    流程：读元数据并确认是不带额外元数据的普通文件（`check_regular_file`）；回到文件开头读出
    至多 8 MiB 正文；再读一次元数据，修订身份（对象身份、属性、链接数、大小、写入时间）必须
    不变且读到的字节数等于文件大小。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        handle: 成员文件的句柄；`None`表示文件不存在。

    Returns:
        `absent`版本，或正文SHA-256、大小与固定权限0o644的普通文件版本。

    Raises:
        KernelError: `delivery_source_changed`读取期间文件变化；`delivery_metadata_unsupported`
            文件带不支持的元数据（见`check_regular_file`）；超过 8 MiB 的错误见`_read_all`。
    """

    if handle is None:
        return WorkspaceFileVersion(presence="absent", size=0)
    before = native._information(handle)
    check_regular_file(operations.kernel, handle, before)
    operations.rewind(handle)
    body = _read_all(
        operations.kernel, handle, max_bytes=MAX_TRANSACTION_FILE_BYTES, checkpoint=None
    )
    after = native._information(handle)
    size = (after.size_high << 32) | after.size_low
    if native._revision_identity(before) != native._revision_identity(after) or len(body) != size:
        raise KernelError("delivery_source_changed", "Windows事务文件观察期间变化")
    return WorkspaceFileVersion(
        presence="file", sha256=hashlib.sha256(body).hexdigest(), size=len(body), mode=0o644
    )


def windows_workspace_transaction_supported(root: Path) -> bool:
    """无写入地探测根绑定与本地NTFS；不创建探针文件或放宽实际执行检查。

    以一个不存在的名字`.harnessix-capability-probe`走一遍`_parent`：能打开根、确认卷是本地
    固定NTFS即视为支持。

    Args:
        root: Workspace根目录。

    Returns:
        支持时为`True`；本机不支持、卷不符合或任何打开失败时为`False`。
    """

    if not windows_transaction_supported():
        return False
    try:
        with _parent(root, ".harnessix-capability-probe"):
            return True
    except (OSError, KernelError, AttributeError):
        return False


def observe_windows_file(
    root: Path, path: str, *, source: WorkspaceSnapshot | WorkspaceSnapshotV2 | None = None
) -> WorkspaceFileVersion:
    """只读查询成员事实，不发布文件，也不为观察创建临时文件。

    句柄只共享读，观察期间别的进程不能以写方式打开该文件。

    Args:
        root: Workspace根目录。
        path: 成员的相对路径。
        source: 计划的来源快照，用于核对根身份；`None`表示不核对。

    Returns:
        成员的当前版本；父目录或文件不存在时为`absent`。

    Raises:
        KernelError: `delivery_observation_failed`其他`OSError`或`ValueError`；
            `delivery_source_changed`、`workspace_path_denied`等核对失败见`_parent`与`_version`。
    """

    try:
        with _parent(root, path, source) as (native, operations, _, parent, name):
            handle = operations.open_existing(parent / name)
            try:
                if handle is not None:
                    native._assert_under_root(native._final_path(handle))
                return _version(native, operations, handle)
            finally:
                if handle is not None:
                    operations.kernel.CloseHandle(handle)
    except _MissingParent:
        # 父目录不存在的成员就是不存在（ADR 0137第2.2节），恢复与发布前复核据此照常判定。
        return WorkspaceFileVersion(presence="absent", size=0)
    except KernelError:
        raise
    except (OSError, ValueError):
        raise KernelError("delivery_observation_failed", "Windows事务文件观察失败") from None


def _discard_owned_temporary(
    native: WindowsWorkspaceRoot, operations: WindowsFileOperations, handle: int, path: Path
) -> None:
    """仅删除仍位于自有临时名称的句柄；确认丢失后绝不删除已发布目标。

    只有句柄的最终路径仍是本次临时文件名时才删除：改名请求可能已经生效、临时文件已成为成员
    文件，此时删除就会删掉已发布的内容。删除失败时保留临时文件，不报错。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        handle: 临时文件句柄。
        path: 临时文件的路径。
    """

    from harnessix.workspace.windows import _api_path

    try:
        if native._final_path(handle).casefold() == _api_path(path).casefold():
            operations.delete(handle)
    except (OSError, KernelError):
        # 临时残留保留为可诊断事实，不尝试路径GC或删除另一个对象。
        pass


def _replace_member(
    native: WindowsWorkspaceRoot,
    operations: WindowsFileOperations,
    parent: Path,
    name: str,
    before_handle: int | None,
    body: bytes,
    mutation: WorkspaceMutation,
    temporary: str,
    checkpoint: Callable[[str], None],
) -> None:
    """先排他写入与Flush，复核before和权限，再以句柄提交唯一名称效果。

    流程：
    1. 排他创建同目录临时文件（持有期间别人不能写或改名），确认它在根下。
    2. 写入正文并Flush。
    3. 复核成员名称仍解析到原对象且版本仍是前像（`_check_current_target`）。
    4. 替换现有文件时要求临时文件的安全描述与原文件相同，权限不因替换而改变。
    5. 以临时文件句柄发起同目录改名（替换时覆盖原名）。
    改名请求发出之前失败：删除临时文件。发出之后失败：不删除，因为临时文件可能已成为成员文件。
    检查点在第1、2步之后与改名之后调用，供崩溃边界测试注入故障。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        parent: 父目录的绝对路径。
        name: 成员文件名。
        before_handle: 原成员文件的句柄；新建时为`None`。
        body: 后像正文。
        mutation: 成员，提供前像。
        temporary: 临时文件名。
        checkpoint: 故障注入回调，参数是故障点名字。

    Raises:
        KernelError: `delivery_source_changed`替换前成员已变化；安全描述不同的错误见
            `WindowsFileSecurity.require_equal`。
        OSError: Win32调用失败。
    """

    path = parent / temporary
    handle = operations.create_temporary(path)
    # 改名请求是否已经发出；发出之后临时文件可能已成为成员文件，失败时不能再删除它。
    rename_requested = False
    try:
        native._assert_under_root(native._final_path(handle))
        checkpoint("windows_temporary_created")
        operations.write_and_flush(handle, body)
        checkpoint("windows_temporary_flushed")
        _check_current_target(native, operations, parent / name, before_handle, mutation.before)
        if before_handle is not None:
            WindowsFileSecurity(operations.kernel).require_equal(before_handle, handle)
        rename_requested = True
        operations.rename(handle, name, replace=before_handle is not None)
        checkpoint("windows_namespace_changed")
    finally:
        if not rename_requested:
            _discard_owned_temporary(native, operations, handle, path)
        operations.kernel.CloseHandle(handle)


def _check_current_target(
    native: WindowsWorkspaceRoot,
    operations: WindowsFileOperations,
    path: Path,
    before_handle: int | None,
    before: WorkspaceFileVersion,
) -> None:
    """名称仍须解析到原叶对象；持有旧句柄本身不能证明名称未被替换。

    Args:
        native: 已打开的Workspace根。
        operations: Win32文件操作。
        path: 成员文件的路径。
        before_handle: 提交前打开的原成员句柄；新建时为`None`。
        before: 成员的前像。

    Raises:
        KernelError: `delivery_source_changed`，名称的存在性与`before_handle`不一致、名称已指向
            另一个对象，或当前版本不等于前像。
    """

    current = operations.open_existing(path)
    try:
        if (current is None) != (before_handle is None):
            raise KernelError("delivery_source_changed", "Windows事务替换前已经漂移")
        if current is not None and before_handle is not None:
            if native._object_identity(native._information(current)) != native._object_identity(
                native._information(before_handle)
            ):
                raise KernelError("delivery_source_changed", "Windows事务目标对象已经变化")
        if _version(native, operations, current) != before:
            raise KernelError("delivery_source_changed", "Windows事务替换前已经漂移")
    finally:
        if current is not None:
            operations.kernel.CloseHandle(current)


def apply_windows_mutation(
    store: SQLiteWorkspaceTransactionStore,
    root: Path,
    transaction_id: UUID,
    index: int,
    mutation: WorkspaceMutation,
    *,
    source: WorkspaceSnapshot | WorkspaceSnapshotV2,
    checkpoint: Callable[[str], None],
) -> None:
    """最多应用一个成员；KernelError由上层按真实before/after结算，不重放未知效果。

    流程：
    1. 拒绝0755权限（Windows不模拟POSIX可执行位）。
    2. 固定父目录链并核对根身份；新建文件的成员补建缺失的父目录。
    3. 打开成员文件：删除时带删除权限，替换时共享删除；确认它在根下，版本必须等于前像。
    4. 后像为`absent`时按句柄删除；否则从Store读出正文，经`_replace_member`替换。
    失败时：改名前的失败删除临时文件与本次补建的空目录；改名请求之后的失败不清理，由上层核对。

    Args:
        store: 读取后像正文的Store。
        root: Workspace根目录。
        transaction_id: 事务ID，用于临时文件名。
        index: 成员下标，用于临时文件名。
        mutation: 要提交的成员。
        source: 计划的来源快照，用于核对根身份。
        checkpoint: 故障注入回调，生产中什么也不做。

    Raises:
        KernelError: `delivery_metadata_unsupported`0755权限；`delivery_source_changed`提交前成员
            已不是前像或删除来源已缺失；`delivery_record_invalid`后像缺少摘要；
            `delivery_storage_unavailable`其他`OSError`或`ValueError`；其余见`_parent`。
    """

    # 第1步：Windows不模拟POSIX可执行位。
    if any(version.mode == 0o755 for version in (mutation.before, mutation.after)):
        raise KernelError("delivery_metadata_unsupported", "Windows事务不模拟POSIX可执行模式")
    try:
        # 第2步：固定父目录链；只有新建文件的成员补建父目录，修改与删除的目标必然已有父目录。
        creates_file = mutation.before.presence == "absent"
        with _parent(root, mutation.path, source, create_missing=creates_file) as (
            native,
            operations,
            _,
            parent,
            name,
        ):
            # 第3步：打开成员文件并确认它仍是前像；句柄只共享读（替换时另共享删除），
            # 持有期间别的进程不能以写方式打开它。
            handle = operations.open_existing(
                parent / name,
                delete=mutation.after.presence == "absent",
                replace=mutation.after.presence == "file",
            )
            try:
                if handle is not None:
                    native._assert_under_root(native._final_path(handle))
                if _version(native, operations, handle) != mutation.before:
                    raise KernelError("delivery_source_changed", "Windows事务成员提交前已经漂移")
                # 第4步：删除或替换。
                if mutation.after.presence == "absent":
                    if handle is None:
                        raise KernelError("delivery_source_changed", "Windows事务删除来源已缺失")
                    operations.delete(handle)
                else:
                    if mutation.after.sha256 is None:
                        raise KernelError("delivery_record_invalid", "Windows事务目标版本不完整")
                    _replace_member(
                        native,
                        operations,
                        parent,
                        name,
                        handle,
                        store.blob(mutation.after.sha256),
                        mutation,
                        f".harnessix-{transaction_id.hex}-{index}-{uuid4().hex}.tmp",
                        checkpoint,
                    )
            finally:
                if handle is not None:
                    operations.kernel.CloseHandle(handle)
    except KernelError:
        raise
    except (OSError, ValueError):
        raise KernelError("delivery_storage_unavailable", "Windows事务成员写入失败") from None
