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

# Win32的`INVALID_HANDLE_VALUE`（值为 -1 的句柄）按无符号指针解释后的整数值；`CreateFileW`
# 失败时返回它。
_INVALID_HANDLE = ctypes.c_void_p(-1).value
# 访问权限`FILE_READ_DATA`：读取文件正文（对目录是列出成员）。只有需要读正文的末段才申请它。
_FILE_READ_DATA = 0x0001
# 访问权限`FILE_READ_ATTRIBUTES`：读取属性；句柄链上的每一段都只需要它来取得身份与属性。
_FILE_READ_ATTRIBUTES = 0x0080
# 共享模式`FILE_SHARE_READ`：其他程序只能以读方式同时打开。不共享写与删除，
# 因此本端口的句柄打开期间，其他程序不能写入、改名、删除或替换被观察的对象；
# 对象已被别人以写或删除权限打开时，本端口的打开以共享冲突失败。
_FILE_SHARE_READ = 0x00000001
# 长期持有的根句柄（会话读工具的工作区根、服务端的状态目录）共享读写、不共享删除：用户的编辑器
# 与构建工具仍可在根目录内新建、改名文件（只共享读时整个会话期间根目录内改名一律WinError 32，
# 2026-11-11实机），根本身仍不能被改名、删除或换成Junction。交付事务等短时固定仍只共享读，期间
# 禁止根目录内改名；文件句柄只共享读。
_DIRECTORY_SHARE = _FILE_SHARE_READ | 0x00000002
# 创建方式`OPEN_EXISTING`：只打开已存在的对象，不存在时失败，绝不新建。
_OPEN_EXISTING = 3
# 属性位`FILE_ATTRIBUTE_READONLY`：只读文件；进入稳定身份，只读位变化使计划过期。
_FILE_ATTRIBUTE_READONLY = 0x00000001
# 属性位`FILE_ATTRIBUTE_DIRECTORY`：对象是目录。
_FILE_ATTRIBUTE_DIRECTORY = 0x00000010
# 属性位`FILE_ATTRIBUTE_REPARSE_POINT`：对象是Reparse Point（符号链接、Junction、挂载点、
# 云盘占位等）；句柄链上任何一段带这个位都拒绝。
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
# 打开标志`FILE_FLAG_BACKUP_SEMANTICS`：打开目录句柄必须带这个标志。
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
# 打开标志`FILE_FLAG_OPEN_REPARSE_POINT`：打开Reparse Point本身而不跟随到它的目标，
# 这样才能读出属性并拒绝它，而不会被重定向到根外的对象。
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
# Win32错误码`ERROR_FILE_NOT_FOUND`：末段不存在。
_ERROR_FILE_NOT_FOUND = 2
# Win32错误码`ERROR_PATH_NOT_FOUND`：路径中的某一级目录不存在。
_ERROR_PATH_NOT_FOUND = 3


def _last_error() -> int:
    """返回当前线程最近一次Win32调用的错误码（`ctypes.get_last_error`，需以`use_last_error=True`
    加载DLL）。

    Returns:
        Win32错误码，例如 2 表示`ERROR_FILE_NOT_FOUND`。
    """
    return int(ctypes.__dict__["get_last_error"]())


class _FileTime(ctypes.Structure):
    """Win32的`FILETIME`：自 1601-01-01 UTC 起的 100 纳秒间隔数，拆成高低两个 32 位无符号整数。"""

    # `low`是低 32 位，`high`是高 32 位；顺序与宽度与系统结构一致。
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


class _ByHandleFileInformation(ctypes.Structure):
    """Win32的`BY_HANDLE_FILE_INFORMATION`；字段的顺序与宽度须与系统结构一致。"""

    # `attributes`：`FILE_ATTRIBUTE_*`属性位；`creation_time`、`access_time`、`write_time`：创建、
    # 访问、最后写入时间；`volume_serial`：卷序列号；`size_high`、`size_low`：文件字节数的高低
    # 32 位；`links`：硬链接数；`file_index_high`、`file_index_low`：卷内唯一的文件编号的高低
    # 32 位。卷序列号加文件编号唯一确定一个对象。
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
        """保存一次观察的各项结果，字段含义见`snapshot._NativeObservation`。

        Args:
            kind: 资源种类：`file`、`directory`或`missing`。
            identity: 观察身份，用来判断两次观察看到的是否同一状态。
            content: 文件正文，或目录成员列表的规范编码；缺失资源与不读正文的文件为`None`。
            size: 文件字节数，或目录成员数；缺失资源为 0。
            entries: 目录成员的（名称，类型）列表，按大小写折叠后的名称排序；不是目录时为`None`。
            binding: 计划快照绑定的身份；`None`表示与`identity`相同（文件与缺失资源的情形）。
        """
        self.kind = kind
        self.identity = identity
        # 计划快照绑定的身份（ADR 0143）：目录不含成员列表；其余与观察身份相同。
        self.binding = identity if binding is None else binding
        self.content = content
        self.size = size
        self.entries = entries


def _api_path(path: Path) -> str:
    r"""把路径转成带扩展长度前缀的绝对路径，使Win32调用不受`MAX_PATH`（260 个字符）限制。

    Args:
        path: 任意形式的路径；相对路径按当前工作目录转成绝对路径。

    Returns:
        已带`\\?\`前缀的路径原样返回；UNC路径`\\server\share\...`转成`\\?\UNC\server\share\...`；
        其他绝对路径前面加`\\?\`。
    """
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

    流程：
    1. 逐个枚举成员；每个成员之前先调用检查点，成员数达到上限时拒绝；
    2. 对每个成员显式`os.stat`（不跟随链接）取得当前的File Index：Reparse成员记为`symlink`，
       目录记为`directory`，普通文件记为`file`，其他记为`special`；
    3. 成员名按`str.casefold`折叠后重复时拒绝：Windows路径不区分大小写，
       折叠后重名的两个成员会让“路径指向哪个对象”产生歧义；
    4. 正文是（折叠名，类型码，设备号，File Index）列表排序后的紧凑JSON；文件内容不进入正文，
       由对文件本身的观察另行绑定。

    Args:
        path: 目录的宿主路径（根路径加逻辑路径）；调用方已用句柄链确认它不是Reparse Point且在根下。
        checkpoint: 每个成员之前调用的检查点；`None`表示不检查。

    Returns:
        （正文字节，成员数，按折叠名排序的（原名，类型）元组）。

    Raises:
        KernelError: `workspace_snapshot_limit`，成员数达到`MAX_SNAPSHOT_DIRECTORY_ENTRIES`
            后还有成员；`workspace_path_denied`，成员名大小写折叠后重复。
        OSError: 枚举或`stat`失败。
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
    """从句柄读到文件结束；超过`max_bytes`时按`workspace_snapshot_limit`失败。

    每次至多读 64 KiB，且至多读到上限加 1 字节，以便发现读取期间文件被追加到超过上限；
    每次读之前调用检查点。

    Args:
        kernel32: 已声明参数类型的`kernel32`库对象。
        handle: 带`FILE_READ_DATA`权限打开的文件句柄。
        max_bytes: 可接受的最大字节数。
        checkpoint: 每次读之前调用的检查点；`None`表示不检查。

    Returns:
        文件的全部字节（不超过`max_bytes`）。

    Raises:
        KernelError: `workspace_snapshot_limit`，读到的字节数超过`max_bytes`。
        OSError: `ReadFile`失败，`errno`是Win32错误码。
    """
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

    流程：
    1. 从根逐段打开父目录链（同样拒绝Reparse Point）；打不开时按父目录缺失失败；
    2. 核对父目录的最终路径在根下，且父目录确实是目录；
    3. 返回缺失观察；无论成功与否都关闭父目录链的句柄。

    Args:
        root: 已绑定的Windows根。
        normalized: 已规范化的逻辑路径，末段不存在。
        checkpoint: 逐段打开时调用的检查点；`None`表示不检查。

    Returns:
        种类为`missing`的观察：身份是父目录的稳定身份加末段名称（ADR 0143：父目录身份不含成员）。

    Raises:
        KernelError: `workspace_parent_missing`，父目录链打开时出现任何`OSError`
            （包括父目录不存在）；`workspace_path_denied`，父目录链含Reparse Point或最终路径在根外；
            `workspace_wrong_file_type`，已有的父级不是目录（与POSIX相同，ADR 0137第2版）。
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

    流程：
    1. `include_content`为假时只比较前后两次的修订身份，不读正文；
    2. 否则大小超过`max_bytes`时拒绝，读出全部正文，再比较前后两次的修订身份，
       并要求读到的长度等于读取前记录的大小。修订身份含写入时间与大小，读取期间的改动会被发现。

    Args:
        root: 已绑定的Windows根。
        handle: 文件句柄；`include_content`为真时必须带`FILE_READ_DATA`权限。
        before: 读取前取得的文件信息。
        include_content: 为假时不读正文。
        max_bytes: 正文的字节上限。
        checkpoint: 逐块读取之前调用的检查点；`None`表示不检查。

    Returns:
        种类为`file`的观察：身份是稳定身份（对象身份、只读位、链接数、大小），内容是正文或`None`，
        大小是字节数。

    Raises:
        KernelError: `workspace_changed`，前后修订身份不同或长度不符；`workspace_snapshot_limit`，
            大小或读到的字节数超过`max_bytes`。
        OSError: 读取或取信息失败。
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

    流程：
    1. 核对最终路径在根之下：句柄链拒绝了每一段Reparse Point，
       这一步再从系统解析结果确认对象没有被重定向到根外；
    2. 普通文件只允许一个硬链接：多个硬链接意味着同一对象在根外可能另有名字；
    3. 文件交给`_observe_file`；目录按宿主路径枚举成员，并要求目录句柄在枚举前后的修订身份相同。

    Args:
        root: 已绑定的Windows根。
        handles: 从根到末端的句柄链，由调用方关闭。
        final_path: 末端对象的最终路径（`GetFinalPathNameByHandleW`）。
        normalized: 已规范化的逻辑路径。
        include_content: 为假时文件不读正文；目录总是枚举成员。
        max_bytes: 文件正文的字节上限。
        checkpoint: 检查点；`None`表示不检查。

    Returns:
        文件观察，或目录观察：目录的观察身份是稳定身份加成员正文的SHA-256，
        计划绑定身份只含稳定身份（ADR 0143），内容是成员正文，大小是成员数。

    Raises:
        KernelError: `workspace_path_denied`（最终路径在根外、文件有多个硬链接、
            成员名折叠冲突）、`workspace_changed`、`workspace_snapshot_limit`。
        OSError: 取信息、读取或枚举失败。
    """
    # 第1步：根内证明。
    root._assert_under_root(final_path)
    handle = handles[-1]
    before = root._information(handle)
    directory = bool(before.attributes & _FILE_ATTRIBUTE_DIRECTORY)
    # 第2步：普通文件只允许一个硬链接。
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
    # 第3步：目录枚举成员，枚举前后比较修订身份。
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
    r"""列出从盘符（或UNC共享）到`path`自身的每一级目录。

    Args:
        path: 绝对路径。

    Returns:
        由短到长排列的路径列表，第一项是锚点（例如`C:\`），最后一项是`path`本身。
    """
    anchor = type(path)(path.anchor)
    return [anchor.joinpath(*path.parts[1:end]) for end in range(1, len(path.parts) + 1)]


def _chain_paths(root: Path, normalized: str, *, start_at_root: bool) -> tuple[list[Path], int]:
    """列出句柄链要逐段打开的路径，以及根目录在列表里的下标。

    `start_at_root`为真（根已绑定）时列表从根目录开始；为假（构造期间）时从盘符开始，
    逐级列出根的每一级祖先。根之后依次是`normalized`的每一段；`normalized`为`.`时列表在根处结束。

    根已绑定时不再打开根之上的祖先（Beta Issue #21）：根之上的段若被替换，`_open_chain`
    对根的身份核对会发现。

    Args:
        root: 根目录的绝对路径。
        normalized: 已规范化的逻辑路径；`.`表示根本身。
        start_at_root: 根是否已绑定。

    Returns:
        （要打开的路径列表，根在列表里的下标）。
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
    句柄以`FILE_FLAG_OPEN_REPARSE_POINT`打开，读到的是Reparse Point自身的属性，
    因此这一检查不会被链接的目标所蒙蔽。

    Args:
        info: 这一段句柄的文件信息。
        is_last: 这一段是否是链的末段；末段可以是文件。

    Raises:
        KernelError: `workspace_path_denied`（Reparse Point）、`workspace_wrong_file_type`
            （中间段不是目录）。
    """
    if info.attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        raise KernelError("workspace_path_denied", "Windows路径包含Reparse Point或Junction")
    if not is_last and info.attributes & _FILE_ATTRIBUTE_DIRECTORY == 0:
        raise KernelError("workspace_wrong_file_type", "Windows路径父段不是目录")


class WindowsWorkspaceRoot:
    """Windows句柄链端口；逐段拒绝Reparse Point并禁止检查后重命名。

    由快照捕获（`snapshot._open_native`）、Windows读工具（`tools.windows_read_port`，
    共享读写方式）与产品配置的状态目录、备份、私有目录等宿主组件创建；创建者负责`close`。

    安全边界：
    - 每一段都以`FILE_FLAG_OPEN_REPARSE_POINT`打开并拒绝Reparse Point，防止符号链接、Junction
      把路径重定向到根外；
    - 末端对象的最终路径必须是根本身或在根下，作为句柄链之外的第二道根内证明；
    - 普通文件只允许一个硬链接，防止根外的别名；
    - 每次观察都重新打开根并核对卷序列号、File Index与最终路径，根被换成另一个目录时失败；
    - 句柄不共享删除，观察期间对象不能被改名、删除或替换（检查后重命名）。

    Attributes:
        path: 根目录的绝对路径（未解析链接；绑定时已确认路径上没有Reparse Point）。
        root_identity: 根目录的对象身份（卷序列号，File Index高位，File Index低位）。
    """

    def __init__(self, path: Path, *, allow_renames_inside: bool = False) -> None:
        """打开并固定根目录：从盘符起逐级核对没有Reparse Point，记下根的对象身份与最终路径。

        流程：
        1. 不在Windows上时拒绝；加载`kernel32`并声明函数签名；
        2. 从盘符起逐段打开到根，每一段都不得是Reparse Point；
        3. 根必须是目录；记下对象身份与最终路径，并要求句柄链给出的最终路径与根句柄解析出的最终路径
           一致；
        4. 保留根句柄，关闭其余祖先句柄。第3步失败时关闭全部句柄后抛错。

        根句柄一直持有到`close`，由创建者负责关闭。

        Args:
            path: 根目录路径。
            allow_renames_inside: 为真时根以共享读写的方式打开，
                长期持有期间其他程序仍可在根目录内新建、改名文件；缺省只共享读。

        Raises:
            KernelError: `workspace_platform_unsupported`（不在Windows
                上）、`workspace_binding_invalid`。
        """
        self._allow_renames_inside = allow_renames_inside
        if os.name != "nt":
            raise KernelError("workspace_platform_unsupported", "Windows端口只能在Windows运行")
        self._kernel32 = ctypes.__dict__["WinDLL"]("kernel32", use_last_error=True)
        self._configure_api()
        self.path = Path(os.path.abspath(path))
        # 根句柄；`None`表示尚未绑定（构造期间）或已关闭。`_open_chain`据此决定从盘符还是从根开始。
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
            # 根的最终路径，大小写折叠并去掉末尾反斜杠；`_assert_under_root`据此判断对象是否在根下。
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
        # 句柄与指针一律声明为`c_void_p`，在 64 位进程上不被截断。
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

        Args:
            path: 要打开的宿主路径。
            data: 为真时同时申请读正文的权限；为假时只申请读属性。
            directory: 为真时改用共享读写（`_DIRECTORY_SHARE`），只用于长期持有的根；
                为假时只共享读。

        Returns:
            句柄的整数值，由调用方用`CloseHandle`关闭。

        Raises:
            OSError: `CreateFileW`失败（不存在、无权访问、共享冲突等），`errno`是Win32错误码。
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

        流程：
        1. 规范化路径，列出要打开的各段（根未绑定时从盘符开始，已绑定时从根开始）；
        2. 逐段打开：每段之前调用检查点；每段都不得是Reparse Point，中间段必须是目录；
        3. 根已绑定时，核对按路径重新打开的根仍是当初绑定的对象（对象身份与最终路径都相同）；
        4. 取末端对象的最终路径。
        任一步失败时这里关闭已打开的全部句柄再抛出；成功时句柄由调用方用`_close_all`关闭。

        Args:
            logical_path: 相对根的逻辑路径；`.`表示根本身。
            data: 为真时末段带读正文的权限。
            checkpoint: 每段之前调用的检查点；`None`表示不检查。

        Returns:
            （从第一段到末段的句柄列表，末端对象的最终路径）。

        Raises:
            OSError: 某一段不存在或打不开。
            KernelError: `workspace_path_denied`（Reparse Point）、`workspace_wrong_file_type`
                （中间段不是目录）、`workspace_changed`（根已被替换）。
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

        流程：
        1. 校验`max_bytes`并规范化路径；
        2. 从根逐段打开句柄链；末段或某一级目录不存在（Win32错误码 2 或 3）且不是观察根本身时，
           转为缺失观察；其他打开失败按`workspace_observation_failed`；
        3. 观察末端对象，`OSError`翻译为`workspace_observation_failed`；无论成功与否都关闭句柄链。

        Args:
            path: 相对根的逻辑路径；`.`表示根本身。
            access: 计划对该资源的使用方式；本实现不据此做额外检查（Windows不模拟POSIX执行位）。
            include_content: 为假时不读文件正文，只给出身份与大小。
            max_bytes: 文件正文的字节上限，1到`MAX_SNAPSHOT_FILE_BYTES`。
            checkpoint: 可选的检查点，在逐段打开、逐块读取与逐项枚举之间调用；`None`表示不检查。

        Returns:
            文件、目录或缺失观察；各自的身份见`_observe_file`、
            `_observe_opened`、`_observe_missing`。

        Raises:
            ValueError: `max_bytes`不合法。
            KernelError: `workspace_path_denied`（含Reparse Point、多个硬链接、最终对象在根外）、
                `workspace_wrong_file_type`、`workspace_parent_missing`、`workspace_changed`、
                `workspace_snapshot_limit`、`workspace_observation_failed`。
        """
        # 第1步：校验上限并规范化路径。
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_SNAPSHOT_FILE_BYTES:
            raise ValueError("Windows读取上限无效")
        normalized = normalize_workspace_path(path, "windows")
        # 第2步：打开句柄链；不存在的路径转为缺失观察。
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
        # 第3步：观察末端对象；无论结果如何都关闭句柄链。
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
        """读取句柄所指对象的`BY_HANDLE_FILE_INFORMATION`。

        Args:
            handle: 已打开的句柄。

        Returns:
            新建的文件信息结构。

        Raises:
            OSError: `GetFileInformationByHandle`失败，`errno`是Win32错误码。
        """
        info = _ByHandleFileInformation()
        if not self._kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            error = _last_error()
            raise OSError(error, os.strerror(error))
        return info

    @staticmethod
    def _object_identity(info: _ByHandleFileInformation) -> tuple[object, ...]:
        """返回对象身份：卷序列号与File Index；改名不改变它，替换成另一个对象则不同。

        Args:
            info: 对象的文件信息。

        Returns:
            （卷序列号，File Index高位，File Index低位）。
        """
        return (info.volume_serial, info.file_index_high, info.file_index_low)

    @classmethod
    def _revision_identity(cls, info: _ByHandleFileInformation) -> tuple[object, ...]:
        """返回对象身份加属性、链接数、大小与写入时间；在一次观察的前后比较，用来发现期间的改动。

        Args:
            info: 对象的文件信息。

        Returns:
            （对象身份三项，全部属性位，链接数，大小高位，大小低位，写入时间高位，写入时间低位）。
        """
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
        """返回可跨观察比较的语义身份；不含访问、写入等易变的时间元数据，因此只读取不会使它变化。

        Args:
            info: 对象的文件信息。
            directory: 为真时不含大小（目录的大小没有意义）。

        Returns:
            目录：（对象身份三项，只读位，链接数）；文件：再加大小高位与大小低位。
        """

        identity: tuple[object, ...] = (
            *cls._object_identity(info),
            info.attributes & _FILE_ATTRIBUTE_READONLY,
            info.links,
        )
        if directory:
            return identity
        return (*identity, info.size_high, info.size_low)

    def _final_path(self, handle: int) -> str:
        r"""返回句柄所指对象经系统解析后的最终路径（`GetFinalPathNameByHandleW`）。

        先以空缓冲区查询所需长度，再分配缓冲区取路径；两次调用之间路径变长时返回值不小于缓冲区长度，
        按失败处理。

        Args:
            handle: 已打开的句柄。

        Returns:
            带`\\?\`前缀的最终路径。

        Raises:
            OSError: 查询失败，或第二次调用返回的长度无效。
        """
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
        r"""要求最终路径是根本身或在根之下（按大小写折叠比较），否则按`workspace_path_denied`失败。

        比较带上分隔符（根加`\`作为前缀），因此根`C:\work`不会误把`C:\work2`当成根内路径。

        Args:
            final_path: 对象的最终路径。

        Raises:
            KernelError: `workspace_path_denied`，对象位于根外。
        """
        candidate = final_path.casefold().rstrip("\\")
        if candidate != self._final_root and not candidate.startswith(self._final_root + "\\"):
            raise KernelError("workspace_path_denied", "Windows最终对象位于Workspace外")

    def _close_all(self, handles: list[int]) -> None:
        """按打开的逆序关闭一组句柄；关闭失败不报告。

        Args:
            handles: 要关闭的句柄；调用后不得再使用。
        """
        for handle in reversed(handles):
            self._kernel32.CloseHandle(handle)

    def close(self) -> None:
        """关闭根句柄；可重复调用。"""
        if self._root_handle is not None:
            self._kernel32.CloseHandle(self._root_handle)
            self._root_handle = None


def windows_port_source_digest() -> str:
    """返回Windows端口的稳定实现标识，供能力证据绑定，不包含宿主路径。

    Returns:
        固定字符串`harnessix-windows-workspace/v1`的SHA-256，64 位小写十六进制。
    """

    return hashlib.sha256(b"harnessix-windows-workspace/v1").hexdigest()
