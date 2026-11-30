"""Windows受管文件的共享原生IO：Win32写入/Flush与NT同目录句柄Rename。"""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.workspace.windows import _INVALID_HANDLE, _api_path, _last_error

# 访问权限`DELETE`：允许删除或改名该对象；改名与按句柄删除都需要它。
_DELETE = 0x00010000
# 访问权限`READ_CONTROL`：读取对象的安全描述符（所有者与ACL）。
_READ_CONTROL = 0x00020000
# 访问权限`FILE_READ_DATA`：读取文件正文。
_READ_DATA = 0x1
# 访问权限`FILE_READ_ATTRIBUTES`：读取属性与文件信息。
_READ_ATTRIBUTES = 0x80
# 访问权限`GENERIC_READ`：通用读权限，用于新建的临时文件。
_GENERIC_READ = 0x80000000
# 访问权限`GENERIC_WRITE`：通用写权限，用于新建的临时文件。
_GENERIC_WRITE = 0x40000000
# 创建方式`OPEN_EXISTING`：只打开已存在的对象，不存在时失败。
_OPEN_EXISTING = 3
# 创建方式`CREATE_NEW`：只在名称不存在时新建，名称上已有任何对象（含链接）都失败，因此新建是排他的。
_CREATE_NEW = 1
# 打开标志`FILE_FLAG_OPEN_REPARSE_POINT`：打开Reparse Point本身而不跟随到目标。
_OPEN_REPARSE_POINT = 0x00200000
# 打开标志`FILE_FLAG_BACKUP_SEMANTICS`：允许打开目录句柄。
_BACKUP_SEMANTICS = 0x02000000
# `NtSetInformationFile`的信息类`FileRenameInformationEx`（值 65）：带标志位的改名。
_FILE_RENAME_INFORMATION_EX = 65
# `SetFileInformationByHandle`的信息类`FileDispositionInfoEx`（值 21）：带标志位的删除处置。
_FILE_DISPOSITION_INFO_EX = 21
# 改名标志`FILE_RENAME_REPLACE_IF_EXISTS`：目标名称已存在时替换它。
_REPLACE_IF_EXISTS = 0x1
# 标志值 0x2：在改名中是`FILE_RENAME_POSIX_SEMANTICS`，在删除处置中是
# `FILE_DISPOSITION_FLAG_POSIX_SEMANTICS`；两者数值相同。使用POSIX语义时，
# 被替换或被删除的对象仍有其他句柄打开着，操作也不会因此失败，名称照样从目录中移除。
_POSIX_SEMANTICS = 0x2


class _RenameInfo(ctypes.Structure):
    """NT的`FILE_RENAME_INFORMATION`头部；名称的UTF-16码元从`name`字段起紧随其后。"""

    # `flags`：改名标志；`root`：根目录句柄，为 0 时`name`只能是叶名称，
    # 表示在原目录内改名；`name_bytes`：名称的UTF-16编码字节数，不含终止字符；`name`：
    # 名称首个码元的占位，其余码元紧随其后。
    _fields_ = [
        ("flags", ctypes.c_uint32),
        ("root", ctypes.c_void_p),
        ("name_bytes", ctypes.c_uint32),
        ("name", ctypes.c_uint16 * 1),
    ]


class _IoStatus(ctypes.Union):
    """`IO_STATUS_BLOCK`里状态码与指针共用的联合。"""

    # `status`：NTSTATUS完成状态；`pointer`：与状态共用存储的指针，本模块不使用。
    _fields_ = [("status", ctypes.c_int32), ("pointer", ctypes.c_void_p)]


class _IoStatusBlock(ctypes.Structure):
    """NT的`IO_STATUS_BLOCK`：一次IO的完成状态。"""

    # `result`：完成状态；`information`：与请求相关的附加信息（例如传输的字节数），本模块不使用。
    _fields_ = [("result", _IoStatus), ("information", ctypes.c_size_t)]


def _rename_buffer(parent: int, name: str, *, replace: bool) -> ctypes.Array[ctypes.c_char]:
    """按NT ABI编码`FILE_RENAME_INFORMATION`结构及尾部的名称空间；名称字节长度不含终止字符。

    缓冲区大小是结构头部加名称的UTF-16编码字节数再加 2 字节（终止字符的位置），名称从`name`
    字段的偏移处写入。

    Args:
        parent: 根目录句柄；本模块总是传 0，表示名称相对于对象当前所在的目录。
        name: 新的叶名称。
        replace: 为真时设置“目标存在即替换”与POSIX语义两个标志；为假时目标存在即失败。

    Returns:
        已填好的可变字节缓冲区。
    """

    body = name.encode("utf-16-le")
    offset = _RenameInfo.name.offset
    buffer = ctypes.create_string_buffer(ctypes.sizeof(_RenameInfo) + len(body) + 2)
    header = _RenameInfo.from_buffer(buffer)
    header.flags = (_REPLACE_IF_EXISTS | _POSIX_SEMANTICS) if replace else 0
    header.root = parent
    header.name_bytes = len(body)
    ctypes.memmove(ctypes.addressof(buffer) + offset, body, len(body))
    return buffer


def _native_rename_api() -> Any:
    """加载`ntdll`并声明改名所用两个函数的签名。

    只配置有安全访问检查的用户态NT Rename（`NtSetInformationFile`），不使用绕过访问检查的信息类
    （`FileRenameInformationBypassAccessCheck`），因此改名仍受对象ACL约束。

    Returns:
        已声明`NtSetInformationFile`与`RtlNtStatusToDosError`签名的`ntdll`库对象。
    """

    native = ctypes.__dict__["WinDLL"]("ntdll", use_last_error=True)
    native.NtSetInformationFile.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_IoStatusBlock),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    native.NtSetInformationFile.restype = ctypes.c_int32
    native.RtlNtStatusToDosError.argtypes = [ctypes.c_int32]
    native.RtlNtStatusToDosError.restype = ctypes.c_uint32
    return native


def _rename_same_directory(native: Any, handle: int, name: str, *, replace: bool) -> None:
    r"""按句柄把对象改名为同一目录下的另一个叶名称。

    只允许叶名称：名称为空、是`.`或`..`、或含`/`、`\`、`:`、NUL时拒绝，
    因此改名不能把对象移到别的目录或流（`:`是NTFS备用数据流的分隔符）。返回值与IO
    完成状态都必须确认成功：完成状态预置为`STATUS_PENDING`（0x103），
    调用返回后仍未被系统改写即视为未完成；未决效果不降级重试，交给调用方的事务观察去结算。

    Args:
        native: `_native_rename_api`返回的`ntdll`。
        handle: 要改名的对象的句柄，须带`DELETE`权限。
        name: 新的叶名称。
        replace: 为真时目标名称已存在即替换。

    Raises:
        ValueError: 名称不是叶名称。
        OSError: 调用失败或完成状态不是成功，`errno`是由NTSTATUS换算的Win32错误码。
    """

    if not name or name in {".", ".."} or any(char in name for char in "/\\:\x00"):
        raise ValueError("Windows同目录Rename只接受叶名称")
    buffer = _rename_buffer(0, name, replace=replace)
    completion = _IoStatusBlock()
    completion.result.status = 0x103
    status = int(
        native.NtSetInformationFile(
            handle, ctypes.byref(completion), buffer, len(buffer), _FILE_RENAME_INFORMATION_EX
        )
    )
    # 同步文件句柄必须确认完成；PENDING或完成状态失败都交给原事务观察结算。
    failure = status or completion.result.status
    if failure:
        error = int(native.RtlNtStatusToDosError(failure))
        raise OSError(error, "Windows同目录句柄Rename失败")


def _raise_io_error() -> None:
    """以当前线程最近一次Win32错误码抛出`OSError`。

    Raises:
        OSError: 总是抛出，`errno`是Win32错误码。
    """
    error = _last_error()
    raise OSError(error, "Windows文件事务IO失败")


def _configure(kernel: Any) -> None:
    """声明所用kernel32函数的参数与返回类型；不声明时ctypes按int处理，会截断句柄与指针。

    Args:
        kernel: 已加载、开启了`use_last_error`的kernel32库对象；本函数原地修改它的函数签名。
    """
    # 句柄与指针声明为`c_void_p`，`DWORD`声明为`c_uint32`，`BOOL`声明为`c_int`。
    pointer, unsigned, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    signatures = {
        "WriteFile": ([pointer, pointer, unsigned, ctypes.POINTER(unsigned), pointer], boolean),
        "CreateDirectoryW": ([ctypes.c_wchar_p, pointer], boolean),
        "FlushFileBuffers": ([pointer], boolean),
        "SetFilePointerEx": ([pointer, ctypes.c_int64, pointer, unsigned], boolean),
        "SetFileInformationByHandle": ([pointer, boolean, pointer, unsigned], boolean),
        "GetFileInformationByHandleEx": ([pointer, boolean, pointer, unsigned], boolean),
        "GetFileType": ([pointer], unsigned),
        "GetDriveTypeW": ([ctypes.c_wchar_p], unsigned),
        "GetVolumeInformationByHandleW": (
            [
                pointer,
                ctypes.c_wchar_p,
                unsigned,
                pointer,
                pointer,
                pointer,
                ctypes.c_wchar_p,
                unsigned,
            ],
            boolean,
        ),
        "LocalFree": ([pointer], pointer),
    }
    for name, (arguments, result) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes, function.restype = arguments, result


class WindowsFileOperations:
    """仅作用于调用方已经固定的Workspace父目录的Windows文件原语，不降级到按路径的replace/unlink。

    由交付事务（`delivery.windows_io`）、进程回执（`processes.windows_receipt`）与状态备份
    （`product_config.state_backup.windows`）在持有`WindowsWorkspaceRoot`的前提下创建。
    所有写操作都按句柄进行（同目录改名、按句柄删除），因此在检查与写入之间，
    路径被替换成链接或其他对象也不会让写入落到别处。本类不做路径校验与身份核对，
    那些由调用方的句柄链负责。

    Attributes:
        kernel: 已声明函数签名的kernel32库对象。
    """

    def __init__(self, kernel: Any) -> None:
        """保存kernel32并补齐所用函数的签名，同时加载`ntdll`的改名函数。

        Args:
            kernel: 调用方已加载、开启了`use_last_error`的kernel32
                （通常是`WindowsWorkspaceRoot._kernel32`）。

        Raises:
            OSError: `ntdll`无法加载。
        """
        self.kernel = kernel
        _configure(kernel)
        self._native = _native_rename_api()

    def require_local_ntfs(self, parent: int, anchor: str) -> None:
        r"""要求父目录位于本地固定的NTFS卷；共享盘和其他文件系统失败关闭。

        首发写端口只在本地NTFS上验证过改名与删除的POSIX语义，其他卷不保证同样的行为。

        Args:
            parent: 父目录句柄。
            anchor: 父目录所在卷的根路径（例如`C:\`），交给`GetDriveTypeW`判断卷类型。

        Raises:
            KernelError: `delivery_platform_unsupported`，卷不是本地固定卷（`DRIVE_FIXED`，值 3）
                或文件系统不是NTFS。
            OSError: 查询卷信息失败。
        """

        if self.kernel.GetDriveTypeW(anchor) != 3:
            raise KernelError("delivery_platform_unsupported", "Windows事务要求本地固定NTFS卷")
        filesystem = ctypes.create_unicode_buffer(64)
        if not self.kernel.GetVolumeInformationByHandleW(
            parent, None, 0, None, None, None, filesystem, len(filesystem)
        ):
            _raise_io_error()
        if filesystem.value.upper() != "NTFS":
            raise KernelError("delivery_platform_unsupported", "Windows事务要求本地固定NTFS卷")

    def open_existing(
        self, path: Path, *, delete: bool = False, replace: bool = False
    ) -> int | None:
        """打开一个已存在的对象，供读取、核对与（可选的）删除或被替换。

        共享模式只共享读（`replace`为真时另共享删除）：句柄打开期间别人不能新增写句柄；
        替换时共享删除，是为了让内核在改名替换时移除旧名称。不跟随Reparse Point，不创建父目录。

        Args:
            path: 对象的宿主路径。
            delete: 为真时另申请`DELETE`权限（之后要按句柄删除）。
            replace: 为真时另共享删除（之后要被同目录改名替换）。

        Returns:
            句柄的整数值；对象不存在（Win32错误码 2）时返回`None`。

        Raises:
            OSError: 其他打开失败，包括父目录不存在（错误码 3）与共享冲突。
        """

        access = _READ_DATA | _READ_ATTRIBUTES | _READ_CONTROL | (_DELETE if delete else 0)
        handle = self.kernel.CreateFileW(
            _api_path(path),
            access,
            1 | (4 if replace else 0),
            None,
            _OPEN_EXISTING,
            _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS,
            None,
        )
        if handle == _INVALID_HANDLE or handle is None:
            if _last_error() == 2:
                return None
            _raise_io_error()
        return int(handle)

    def create_temporary(self, path: Path) -> int:
        """在同一父目录下排他创建临时文件；持有句柄期间不允许其他写入或改名。

        Args:
            path: 临时文件的宿主路径；名称上已有任何对象时失败。

        Returns:
            带读、写、删除与`READ_CONTROL`权限的句柄。

        Raises:
            OSError: 创建失败（名称已存在、无权限等）。
        """

        handle = self.kernel.CreateFileW(
            _api_path(path),
            _GENERIC_READ | _GENERIC_WRITE | _DELETE | _READ_CONTROL,
            1,
            None,
            _CREATE_NEW,
            _OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE or handle is None:
            _raise_io_error()
        return int(handle)

    def create_directory(self, path: Path) -> None:
        """在调用方固定的父目录下新建一个目录；名称上已有任何对象（含Junction）都失败，不覆盖也不跟随。

        Args:
            path: 新目录的宿主路径。

        Raises:
            OSError: 创建失败。
        """

        if not self.kernel.CreateDirectoryW(_api_path(path), None):
            _raise_io_error()

    def write_and_flush(self, handle: int, body: bytes) -> None:
        """写入全部正文并Flush到磁盘；处理部分写入。

        每次至多写 64 KiB，按实际写入的字节数推进；写入长度为 0 或超过请求长度时视为失败。Flush
        只保证系统缓冲写到磁盘，不等价于硬件掉电时的原子性。

        Args:
            handle: 带写权限的文件句柄。
            body: 要写入的全部字节。

        Raises:
            OSError: 写入或Flush失败，或写入长度无效。
        """

        offset = 0
        while offset < len(body):
            chunk = body[offset : offset + 65_536]
            buffer = ctypes.create_string_buffer(chunk)
            written = ctypes.c_uint32()
            if not self.kernel.WriteFile(handle, buffer, len(chunk), ctypes.byref(written), None):
                _raise_io_error()
            if not 0 < written.value <= len(chunk):
                raise OSError("Windows事务写入长度无效")
            offset += written.value
        if not self.kernel.FlushFileBuffers(handle):
            _raise_io_error()

    def rewind(self, handle: int) -> None:
        """把句柄的文件指针移回文件起点，使对同一句柄的二次内容观察从头开始。

        Args:
            handle: 文件句柄。

        Raises:
            OSError: 调用失败。
        """

        if not self.kernel.SetFilePointerEx(handle, 0, None, 0):
            _raise_io_error()

    def rename(self, handle: int, name: str, *, replace: bool) -> None:
        """按句柄把对象改名为同一目录下的叶名称；调用方须保持原父链与改名前的观察固定。

        Args:
            handle: 要改名的对象（通常是临时文件）的句柄，须带`DELETE`权限。
            name: 新的叶名称。
            replace: 为真时目标名称已存在即替换。

        Raises:
            ValueError: 名称不是叶名称。
            OSError: 改名失败或未确认完成。
        """

        _rename_same_directory(self._native, handle, name, replace=replace)

    def delete(self, handle: int) -> None:
        """按已有句柄标记POSIX式删除；不绕过只读属性，也不按路径删除路径上后来出现的对象。

        设置`FILE_DISPOSITION_FLAG_DELETE`与`FILE_DISPOSITION_FLAG_POSIX_SEMANTICS`：
        删除在本句柄关闭时生效，其他句柄仍打开着该对象也不阻止名称从目录中移除。

        Args:
            handle: 带`DELETE`权限的句柄。

        Raises:
            OSError: 设置失败（例如对象是只读文件）。
        """

        flags = ctypes.c_uint32(1 | _POSIX_SEMANTICS)
        if not self.kernel.SetFileInformationByHandle(
            handle, _FILE_DISPOSITION_INFO_EX, ctypes.byref(flags), ctypes.sizeof(flags)
        ):
            _raise_io_error()
