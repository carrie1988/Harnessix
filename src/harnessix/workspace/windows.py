"""Workspace身份与租约：使用Windows句柄链拒绝Reparse Point与路径逃逸。

`WindowsWorkspaceRoot`是Windows上的原生根：持有根目录的句柄，观察资源时从根逐段打开且不跟随
Reparse Point，任何一段是符号链接或Junction即拒绝，并核对末端对象的最终路径仍在根之下。
句柄打开期间不共享删除，被观察的对象在观察期间不能被改名、删除或替换。

本模块只读。写入与改名在`windows_file_io.py`，私有目录与安全描述符在`windows_private_*.py`，
一次读取操作内的目录句柄复用在`windows_directory_cache.py`。只能在Windows上使用。
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import ResourceAccess
from harnessix.workspace.paths import normalize_workspace_path
from harnessix.workspace.snapshot import (
    MAX_SNAPSHOT_DIRECTORY_ENTRIES,
    MAX_SNAPSHOT_FILE_BYTES,
)

_INVALID_HANDLE = ctypes.c_void_p(-1).value
_FILE_READ_DATA = 0x0001
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_READ = 0x00000001
# 长期持有的根句柄（会话读工具的工作区根、服务端的状态目录）共享读写、不共享删除：用户的编辑器
# 与构建工具仍可在根目录内新建、改名文件（只共享读时整个会话期间根目录内改名一律WinError 32，
# 2026-11-11实机），根本身仍不能被改名、删除或换成Junction。交付事务等短时固定仍只共享读，期间
# 禁止根目录内改名；文件句柄只共享读。
_DIRECTORY_SHARE = _FILE_SHARE_READ | 0x00000002
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_READONLY = 0x00000001
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3


def _last_error() -> int:
    return int(ctypes.__dict__["get_last_error"]())


class _FileTime(ctypes.Structure):
    """Win32的`FILETIME`。"""

    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


class _ByHandleFileInformation(ctypes.Structure):
    """Win32的`BY_HANDLE_FILE_INFORMATION`；字段的顺序与宽度须与系统结构一致。"""

    _fields_ = [
        ("attributes", ctypes.c_uint32),
        ("creation_time", _FileTime),
        ("access_time", _FileTime),
        ("write_time", _FileTime),
        ("volume_serial", ctypes.c_uint32),
        ("size_high", ctypes.c_uint32),
        ("size_low", ctypes.c_uint32),
        ("links", ctypes.c_uint32),
        ("file_index_high", ctypes.c_uint32),
        ("file_index_low", ctypes.c_uint32),
    ]


class _Observed:
    """原生观察结果在Windows上的载体，与`snapshot._Observed`同形；`binding`缺省等于`identity`。"""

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
        # 计划快照绑定的身份（ADR 0143）：目录不含成员列表；其余与观察身份相同。
        self.binding = identity if binding is None else binding
        self.content = content
        self.size = size
        self.entries = entries


def _api_path(path: Path) -> str:
    """转成带扩展长度前缀的绝对路径（UNC路径用其UNC形式），不受MAX_PATH限制。"""
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return value
    if value.startswith("\\\\"):
        return "\\\\?\\UNC\\" + value[2:]
    return "\\\\?\\" + value


def _directory_body(
    path: Path,
    *,
    checkpoint: Callable[[], None] | None,
) -> tuple[
    bytes,
    int,
    tuple[tuple[str, Literal["file", "directory", "symlink", "special"]], ...],
]:
    """枚举目录成员，返回（规范正文，成员数，对外的成员名称与类型）。

    不跟随成员里的链接；成员名按大小写折叠后重复时拒绝。正文只含成员的折叠名、类型与对象身份。
    """
    entries: list[tuple[str, int, int, int]] = []
    exposed: list[tuple[str, Literal["file", "directory", "symlink", "special"]]] = []
    seen: set[str] = set()
    with os.scandir(_api_path(path)) as iterator:
        for entry in iterator:
            if checkpoint is not None:
                checkpoint()
            if len(entries) >= MAX_SNAPSHOT_DIRECTORY_ENTRIES:
                raise KernelError("workspace_snapshot_limit", "Windows目录观察超过条目上限")
            # DirEntry.stat可能复用枚举缓存；显式stat才能绑定当前File Index。
            info = os.stat(entry.path, follow_symlinks=False)
            attributes = int(getattr(info, "st_file_attributes", 0))
            if attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
                kind = _FILE_ATTRIBUTE_REPARSE_POINT
                exposed_kind: Literal["file", "directory", "symlink", "special"] = "symlink"
            elif stat.S_ISDIR(info.st_mode):
                kind = _FILE_ATTRIBUTE_DIRECTORY
                exposed_kind = "directory"
            else:
                kind = 0
                exposed_kind = "file" if stat.S_ISREG(info.st_mode) else "special"
            folded = entry.name.casefold()
            if folded in seen:
                raise KernelError("workspace_path_denied", "Windows目录包含大小写折叠冲突")
            seen.add(folded)
            # 目录只绑定成员名称、类型和对象身份；文件内容由后续Handle观察单独绑定。
            entries.append((folded, kind, info.st_dev, info.st_ino))
            exposed.append((entry.name, exposed_kind))
    entries.sort()
    exposed.sort(key=lambda item: item[0].casefold())
    return (
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode(),
        len(entries),
        tuple(exposed),
    )


def _read_all(
    kernel32: Any,
    handle: int,
    *,
    max_bytes: int,
    checkpoint: Callable[[], None] | None,
) -> bytes:
    """从句柄读到文件结束；超过`max_bytes`时按`workspace_snapshot_limit`失败。"""
    body = bytearray()
    while True:
        if checkpoint is not None:
            checkpoint()
        remaining = max_bytes - len(body)
        buffer = ctypes.create_string_buffer(min(65536, remaining + 1))
        read = ctypes.c_uint32()
        if not kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(read), None):
            error = _last_error()
            raise OSError(error, os.strerror(error))
        if read.value == 0:
            return bytes(body)
        body.extend(buffer.raw[: read.value])
        if len(body) > max_bytes:
            raise KernelError("workspace_snapshot_limit", "Windows文件超过快照上限")


def _observe_missing(
    root: WindowsWorkspaceRoot,
    normalized: str,
    checkpoint: Callable[[], None] | None,
) -> _Observed:
    """路径不存在时打开它的父目录链，返回由父目录身份加名称构成的“缺失”观察。

    父目录也不存在时按`workspace_parent_missing`失败。
    """
    parent, _, name = normalized.rpartition("/")
    try:
        handles, final_path = root._open_chain(parent or ".", checkpoint=checkpoint)
    except OSError:
        raise KernelError("workspace_parent_missing", "Windows缺失资源的父目录不存在") from None
    try:
        root._assert_under_root(final_path)
        parent_info = root._information(handles[-1])
        if parent_info.attributes & _FILE_ATTRIBUTE_DIRECTORY == 0:
            # 与POSIX相同：已有的父级是文件时如实拒绝，不当作可以在其下新建（ADR 0137第2.7节）。
            raise KernelError("workspace_wrong_file_type", "Windows路径中已有的父级不是目录")
        return _Observed(
            "missing",
            (*root._stable_identity(parent_info, directory=True), name or normalized),
            None,
            0,
        )
    finally:
        root._close_all(handles)


def _observe_file(
    root: WindowsWorkspaceRoot,
    handle: int,
    before: _ByHandleFileInformation,
    *,
    include_content: bool,
    max_bytes: int,
    checkpoint: Callable[[], None] | None,
) -> _Observed:
    """观察一个已打开的文件。

    读取前后的修订身份必须相同，读到的长度必须等于记录的大小，否则按`workspace_changed`失败。
    """
    size = (before.size_high << 32) | before.size_low
    if not include_content:
        after = root._information(handle)
        if root._revision_identity(before) != root._revision_identity(after):
            raise KernelError("workspace_changed", "Windows文件在观察期间变化")
        return _Observed("file", root._stable_identity(before, directory=False), None, size)
    if size > max_bytes:
        raise KernelError("workspace_snapshot_limit", "Windows文件超过快照上限")
    content = _read_all(root._kernel32, handle, max_bytes=max_bytes, checkpoint=checkpoint)
    after = root._information(handle)
    if root._revision_identity(before) != root._revision_identity(after) or len(content) != size:
        raise KernelError("workspace_changed", "Windows文件在观察期间变化")
    return _Observed("file", root._stable_identity(before, directory=False), content, size)


def _observe_opened(
    root: WindowsWorkspaceRoot,
    handles: list[int],
    final_path: str,
    normalized: str,
    *,
    include_content: bool,
    max_bytes: int,
    checkpoint: Callable[[], None] | None,
) -> _Observed:
    """观察句柄链末端已打开的对象。

    先核对最终路径在根之下、文件只有一个硬链接，再按文件或目录读出内容；目录在枚举前后的修订
    身份必须相同。
    """
    root._assert_under_root(final_path)
    handle = handles[-1]
    before = root._information(handle)
    directory = bool(before.attributes & _FILE_ATTRIBUTE_DIRECTORY)
    if not directory and before.links != 1:
        raise KernelError("workspace_path_denied", "Windows文件具有多个硬链接")
    if not directory:
        return _observe_file(
            root,
            handle,
            before,
            include_content=include_content,
            max_bytes=max_bytes,
            checkpoint=checkpoint,
        )
    body, count, entries = _directory_body(
        root.path / Path(*normalized.split("/")),
        checkpoint=checkpoint,
    )
    after = root._information(handle)
    if root._revision_identity(before) != root._revision_identity(after):
        raise KernelError("workspace_changed", "Windows目录在观察期间变化")
    stable = root._stable_identity(before, directory=True)
    return _Observed(
        "directory",
        (*stable, hashlib.sha256(body).hexdigest()),
        body,
        count,
        entries,
        binding=stable,
    )


def _ancestors(path: Path) -> list[Path]:
    """从盘符到path自身的每一级目录。"""
    anchor = type(path)(path.anchor)
    return [anchor.joinpath(*path.parts[1:end]) for end in range(1, len(path.parts) + 1)]


def _chain_paths(root: Path, normalized: str, *, start_at_root: bool) -> tuple[list[Path], int]:
    """列出句柄链要逐段打开的路径，以及根目录在列表里的下标。

    `start_at_root`为真（根已绑定）时列表从根目录开始；为假（构造期间）时从盘符开始，逐级列出
    根的每一级祖先。根之后依次是`normalized`的每一段；`normalized`为`.`时列表在根处结束。

    根已绑定时不再打开根之上的祖先（Beta Issue #21）：根之上的段若被替换，`_open_chain`对根的
    身份核对会发现。
    """
    paths = [root] if start_at_root else _ancestors(root)
    root_index, current = len(paths) - 1, paths[-1]
    if normalized != ".":
        for part in normalized.split("/"):
            current /= part
            paths.append(current)
    return paths, root_index


def _require_plain_segment(info: _ByHandleFileInformation, *, is_last: bool) -> None:
    """要求句柄链上的一段不是Reparse Point；不是末段时还必须是目录。

    拒绝Reparse Point（含Junction与符号链接）使句柄链不会被重定向到根之外的对象。

    Raises:
        KernelError: `workspace_path_denied`（Reparse Point）、`workspace_wrong_file_type`
            （中间段不是目录）。
    """
    if info.attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise KernelError("workspace_path_denied", "Windows路径包含Reparse Point或Junction")
    if not is_last and info.attributes & _FILE_ATTRIBUTE_DIRECTORY == 0:
        raise KernelError("workspace_wrong_file_type", "Windows路径父段不是目录")


class WindowsWorkspaceRoot:
    """Windows句柄链端口；逐段拒绝Reparse Point并禁止检查后重命名。"""

    def __init__(self, path: Path, *, allow_renames_inside: bool = False) -> None:
        """打开并固定根目录：从盘符起逐级核对没有Reparse Point，记下根的对象身份与最终路径。

        根句柄一直持有到`close`，由创建者负责关闭。

        Args:
            path: 根目录路径。
            allow_renames_inside: 为真时根以共享读写的方式打开，长期持有期间其他程序仍可在根目录
                内新建、改名文件；缺省只共享读。

        Raises:
            KernelError: `workspace_platform_unsupported`（不在Windows上）、
                `workspace_binding_invalid`。
        """
        self._allow_renames_inside = allow_renames_inside
        if os.name != "nt":
            raise KernelError("workspace_platform_unsupported", "Windows端口只能在Windows运行")
        self._kernel32 = ctypes.__dict__["WinDLL"]("kernel32", use_last_error=True)
        self._configure_api()
        self.path = Path(os.path.abspath(path))
        self._root_handle: int | None = None
        try:
            handles, final_path = self._open_chain(".")
        except (OSError, KernelError):
            raise KernelError("workspace_binding_invalid", "Windows Workspace根绑定失败") from None
        try:
            info = self._information(handles[-1])
            if info.attributes & _FILE_ATTRIBUTE_DIRECTORY == 0:
                raise KernelError("workspace_binding_invalid", "Windows Workspace根不是目录")
            self.root_identity = self._object_identity(info)
            self._final_root = self._final_path(handles[-1]).casefold().rstrip("\\")
            if final_path.casefold().rstrip("\\") != self._final_root:
                raise KernelError("workspace_binding_invalid", "Windows Workspace根身份不一致")
            self._root_handle = handles.pop()
        except BaseException:
            self._close_all(handles)
            raise
        self._close_all(handles)

    def _configure_api(self) -> None:
        """声明所用Win32函数的参数与返回类型；不声明时ctypes按int处理，会截断句柄与指针。"""
        pointer = ctypes.c_void_p
        self._kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            pointer,
            ctypes.c_uint32,
            ctypes.c_uint32,
            pointer,
        ]
        self._kernel32.CreateFileW.restype = pointer
        self._kernel32.GetFileInformationByHandle.argtypes = [
            pointer,
            ctypes.POINTER(_ByHandleFileInformation),
        ]
        self._kernel32.GetFileInformationByHandle.restype = ctypes.c_int
        self._kernel32.GetFinalPathNameByHandleW.argtypes = [
            pointer,
            ctypes.POINTER(ctypes.c_wchar),
            ctypes.c_uint32,
            ctypes.c_uint32,
        ]
        self._kernel32.GetFinalPathNameByHandleW.restype = ctypes.c_uint32
        self._kernel32.ReadFile.argtypes = [
            pointer,
            pointer,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            pointer,
        ]
        self._kernel32.ReadFile.restype = ctypes.c_int
        self._kernel32.CloseHandle.argtypes = [pointer]
        self._kernel32.CloseHandle.restype = ctypes.c_int

    def _open(self, path: Path, *, data: bool, directory: bool = False) -> int:
        """按路径打开一个已存在对象的句柄：不跟随Reparse Point，不共享删除。

        `data`为真时带读数据的权限；`directory`为真时改用共享读写。打不开时抛`OSError`。
        """
        access = _FILE_READ_ATTRIBUTES | (_FILE_READ_DATA if data else 0)
        handle = self._kernel32.CreateFileW(
            _api_path(path),
            access,
            _DIRECTORY_SHARE if directory else _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE or handle is None:
            error = _last_error()
            raise OSError(error, os.strerror(error), str(path))
        return int(handle)

    def _open_chain(
        self,
        logical_path: str,
        *,
        data: bool = True,
        checkpoint: Callable[[], None] | None = None,
    ) -> tuple[list[int], str]:
        """从根逐段打开到`logical_path`，返回各段的句柄与末端对象的最终路径。

        根尚未绑定时（构造期间）从盘符开始。每一段都不得是Reparse Point，中间段必须是目录；
        根已绑定时还核对按路径打开的根仍是当初绑定的对象。成功时句柄由调用方用`_close_all`
        关闭，失败时这里已经全部关闭。路径上有不存在的段时抛`OSError`。
        """
        normalized = normalize_workspace_path(logical_path, "windows")
        is_root_bound = self._root_handle is not None
        paths, root_index = _chain_paths(self.path, normalized, start_at_root=is_root_bound)
        last_index = len(paths) - 1
        handles: list[int] = []
        try:
            for index, candidate in enumerate(paths):
                if checkpoint is not None:
                    checkpoint()
                handle = self._open(
                    candidate,
                    data=data and index == last_index,
                    directory=self._allow_renames_inside and normalized == ".",
                )
                handles.append(handle)
                info = self._information(handle)
                _require_plain_segment(info, is_last=index == last_index)
                # 按路径重新打开的根必须仍是构造时绑定的那个对象：身份与最终路径都要相同。
                if is_root_bound and index == root_index:
                    if (
                        self._object_identity(info) != self.root_identity
                        or self._final_path(handle).casefold().rstrip("\\") != self._final_root
                    ):
                        raise KernelError("workspace_changed", "Windows Workspace根已经变化")
            final = self._final_path(handles[-1])
            return handles, final
        except BaseException:
            self._close_all(handles)
            raise

    def observe(
        self,
        path: str,
        *,
        access: ResourceAccess,
        include_content: bool = True,
        max_bytes: int = MAX_SNAPSHOT_FILE_BYTES,
        checkpoint: Callable[[], None] | None = None,
    ) -> _Observed:
        """观察根下的一条逻辑路径，返回它的种类、身份与内容。

        Args:
            path: 相对根的逻辑路径；`.`表示根本身。
            access: 计划对该资源的使用方式；本实现不据此做额外检查。
            include_content: 为假时不读文件正文，只给出身份与大小。
            max_bytes: 文件正文的字节上限，1到`MAX_SNAPSHOT_FILE_BYTES`。
            checkpoint: 可选的检查点，在逐段打开、逐块读取与逐项枚举之间调用。

        Raises:
            ValueError: `max_bytes`不合法。
            KernelError: `workspace_path_denied`（含Reparse Point、多个硬链接、最终对象在根外）、
                `workspace_wrong_file_type`、`workspace_parent_missing`、`workspace_changed`、
                `workspace_snapshot_limit`、`workspace_observation_failed`。
        """
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_SNAPSHOT_FILE_BYTES:
            raise ValueError("Windows读取上限无效")
        normalized = normalize_workspace_path(path, "windows")
        try:
            handles, final_path = self._open_chain(
                normalized,
                data=include_content,
                checkpoint=checkpoint,
            )
        except OSError as error:
            if (
                error.errno not in {_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND}
                or normalized == "."
            ):
                raise KernelError("workspace_observation_failed", "Windows资源观察失败") from None
            return _observe_missing(self, normalized, checkpoint)
        try:
            return _observe_opened(
                self,
                handles,
                final_path,
                normalized,
                include_content=include_content,
                max_bytes=max_bytes,
                checkpoint=checkpoint,
            )
        except KernelError:
            raise
        except OSError:
            raise KernelError("workspace_observation_failed", "Windows资源观察失败") from None
        finally:
            self._close_all(handles)

    def _information(self, handle: int) -> _ByHandleFileInformation:
        """读取句柄所指对象的`BY_HANDLE_FILE_INFORMATION`；失败时抛`OSError`。"""
        info = _ByHandleFileInformation()
        if not self._kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            error = _last_error()
            raise OSError(error, os.strerror(error))
        return info

    @staticmethod
    def _object_identity(info: _ByHandleFileInformation) -> tuple[object, ...]:
        """对象身份：卷序列号与File Index；改名不改变它，替换成另一个对象则不同。"""
        return (info.volume_serial, info.file_index_high, info.file_index_low)

    @classmethod
    def _revision_identity(cls, info: _ByHandleFileInformation) -> tuple[object, ...]:
        """对象身份加属性、链接数、大小与写入时间；在一次观察的前后比较，用来发现期间的改动。"""
        return (
            *cls._object_identity(info),
            info.attributes,
            info.links,
            info.size_high,
            info.size_low,
            info.write_time.high,
            info.write_time.low,
        )

    @classmethod
    def _stable_identity(
        cls, info: _ByHandleFileInformation, *, directory: bool
    ) -> tuple[object, ...]:
        """返回可跨观察比较的语义身份，不持久化Windows易变时间元数据。"""

        identity: tuple[object, ...] = (
            *cls._object_identity(info),
            info.attributes & _FILE_ATTRIBUTE_READONLY,
            info.links,
        )
        if directory:
            return identity
        return (*identity, info.size_high, info.size_low)

    def _final_path(self, handle: int) -> str:
        """句柄所指对象经系统解析后的最终路径（`GetFinalPathNameByHandleW`）。"""
        size = self._kernel32.GetFinalPathNameByHandleW(handle, None, 0, 0)
        if not size:
            error = _last_error()
            raise OSError(error, os.strerror(error))
        buffer = ctypes.create_unicode_buffer(size + 1)
        written = self._kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not written or written >= len(buffer):
            raise OSError("GetFinalPathNameByHandleW返回无效长度")
        return buffer.value

    def _assert_under_root(self, final_path: str) -> None:
        """最终路径必须是根本身或在根之下（按大小写折叠比较），否则按`workspace_path_denied`失败。"""
        candidate = final_path.casefold().rstrip("\\")
        if candidate != self._final_root and not candidate.startswith(self._final_root + "\\"):
            raise KernelError("workspace_path_denied", "Windows最终对象位于Workspace外")

    def _close_all(self, handles: list[int]) -> None:
        for handle in reversed(handles):
            self._kernel32.CloseHandle(handle)

    def close(self) -> None:
        """关闭根句柄；可重复调用。"""
        if self._root_handle is not None:
            self._kernel32.CloseHandle(self._root_handle)
            self._root_handle = None


def windows_port_source_digest() -> str:
    """提供稳定实现标识，供能力证据绑定，不包含宿主路径。"""

    return hashlib.sha256(b"harnessix-windows-workspace/v1").hexdigest()
