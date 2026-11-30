"""Windows事务元数据边界：拒绝命名流及特殊文件，替换不静默改变Owner和DACL。"""

from __future__ import annotations

import ctypes
import hashlib
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.workspace.windows import _ByHandleFileInformation


def _unsupported() -> KernelError:
    """构造“元数据不受支持”的固定错误。

    Returns:
        错误码为`delivery_metadata_unsupported`的错误（未抛出，由调用方抛出）。
    """
    return KernelError(
        "delivery_metadata_unsupported",
        "Windows事务仅支持无附加流、非只读、无特殊属性且继承权限一致的普通文件",
    )


def check_regular_file(kernel: Any, handle: int, info: _ByHandleFileInformation) -> None:
    """禁止通过整体替换丢失ADS、EFS、压缩、隐藏等未纳入版本合同的元数据。

    事务以“临时文件改名覆盖”替换文件，原文件的附加数据流、加密、压缩、只读、隐藏等属性
    都不会带到新文件上；为了不静默丢失这些信息，只接受没有它们的普通文件。检查依次是：
    1. 链接数为1（多个硬链接时替换会使其他名字指向旧内容）；
    2. 不是Reparse Point（属性位0x400）；
    3. 属性只含ARCHIVE（0x20）或NORMAL（0x80），且`GetFileType`为磁盘文件（1）；
    4. 用`GetFileInformationByHandleEx(FileStreamInfo)`列出数据流：只能有一条且名字是`::$DATA`
       （没有命名的附加数据流）。

    Args:
        kernel: 已加载的`kernel32`。
        handle: 已打开的文件句柄。
        info: 该句柄的`BY_HANDLE_FILE_INFORMATION`。

    Raises:
        KernelError: `workspace_path_denied`多个硬链接或Reparse Point；
            `delivery_metadata_unsupported`其余任一条件不成立或查询失败。
    """

    if info.links != 1:
        raise KernelError("workspace_path_denied", "Windows事务文件具有多个硬链接")
    if info.attributes & 0x400:
        raise KernelError("workspace_path_denied", "Windows事务目标是Reparse Point")
    if info.attributes & ~0xA0 or kernel.GetFileType(handle) != 1:
        raise _unsupported()
    buffer = ctypes.create_string_buffer(16_384)
    if not kernel.GetFileInformationByHandleEx(handle, 7, buffer, len(buffer)):
        raise _unsupported()
    raw = buffer.raw
    next_offset = int.from_bytes(raw[:4], "little")
    name_bytes = int.from_bytes(raw[4:8], "little")
    if next_offset or name_bytes != len("::$DATA".encode("utf-16-le")):
        raise _unsupported()
    if raw[24 : 24 + name_bytes] != "::$DATA".encode("utf-16-le"):
        raise _unsupported()


class WindowsFileSecurity:
    """只观察权限，不提权、不修改ACL；不允许默认临时文件放宽既有文件权限。

    替换现有文件前比较原文件与临时文件的Owner、Group与DACL：不同则拒绝，防止替换后文件的
    访问权限被改成临时文件继承来的默认值。

    Attributes:
        kernel: 已加载的`kernel32`，用于释放安全描述符内存。
        api: 已加载的`advapi32`，已设置`GetSecurityInfo`与SDDL转换函数的参数类型。
    """

    def __init__(self, kernel: Any) -> None:
        """加载`advapi32`并声明两个函数的参数与返回类型。

        Args:
            kernel: 已加载的`kernel32`。
        """
        self.kernel = kernel
        self.api = ctypes.__dict__["WinDLL"]("advapi32", use_last_error=True)
        pointer, unsigned = ctypes.c_void_p, ctypes.c_uint32
        self.api.GetSecurityInfo.argtypes = [
            pointer,
            ctypes.c_int,
            unsigned,
            pointer,
            pointer,
            pointer,
            pointer,
            ctypes.POINTER(pointer),
        ]
        self.api.GetSecurityInfo.restype = unsigned
        self.api.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
            pointer,
            unsigned,
            unsigned,
            ctypes.POINTER(pointer),
            ctypes.POINTER(unsigned),
        ]
        self.api.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = ctypes.c_int

    def digest(self, handle: int) -> str:
        """短期比较Owner/Group/DACL及继承控制，不持久化SID或完整安全描述符。

        读取句柄的Owner、Group与DACL（安全信息掩码7），转成SDDL文本后计算SHA-256；文本最多
        65536个字符。

        Args:
            handle: 文件句柄。

        Returns:
            SDDL文本的SHA-256十六进制串，只在内存里比较。

        Raises:
            KernelError: `delivery_metadata_unsupported`，查询或转换失败。
        """

        descriptor, text = ctypes.c_void_p(), ctypes.c_void_p()
        if self.api.GetSecurityInfo(handle, 1, 7, None, None, None, None, ctypes.byref(descriptor)):
            raise _unsupported()
        try:
            size = ctypes.c_uint32()
            if (
                not self.api.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    descriptor, 1, 7, ctypes.byref(text), ctypes.byref(size)
                )
                or not text.value
                or not 0 < size.value <= 65_536
            ):
                raise _unsupported()
            value = ctypes.wstring_at(text.value, size.value - 1)
            return hashlib.sha256(value.encode("utf-8")).hexdigest()
        finally:
            if text.value:
                self.kernel.LocalFree(text)
            self.kernel.LocalFree(descriptor)

    def require_equal(self, before: int, temporary: int) -> None:
        """自定义Owner/ACL不被默认为普通权限；不支持时保留原对象并明确拒绝。

        Args:
            before: 原成员文件的句柄。
            temporary: 将要换入的临时文件的句柄。

        Raises:
            KernelError: `delivery_metadata_unsupported`，两者的安全描述不同或查询失败。
        """

        if self.digest(before) != self.digest(temporary):
            raise _unsupported()
