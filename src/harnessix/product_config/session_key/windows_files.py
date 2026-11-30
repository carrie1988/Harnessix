"""Windows密钥原生文件句柄：私有ACL、有限读写与不可覆盖重命名。"""

from __future__ import annotations

import ctypes
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

from harnessix.domain.errors import KernelError
from harnessix.product_config.session_key.codec import MAX_KEY_FILE_BYTES, unavailable
from harnessix.product_config.session_key.windows_security import PrivateKeySecurity
from harnessix.workspace.windows import WindowsWorkspaceRoot, _api_path
from harnessix.workspace.windows_private_security import PrivateWindowsSecurity


def _raise_open_failure(error: int, *, metadata_only: bool, exclusive: bool) -> NoReturn:
    """仅观察性缺失返回类型化错误，保留密钥正文及权限、共享冲突的原拒绝。"""
    if metadata_only and error in {2, 3}:
        raise FileNotFoundError("私有元数据目标不存在")
    if exclusive and error in {32, 33}:
        raise KernelError("publication_key_busy", "Session密钥初始化正在进行")
    raise unavailable()


class WindowsKeyFiles:
    """借用既有Workspace句柄身份端口，不复刻另一套路径和Reparse解析器。

    在一个已绑定的`WindowsWorkspaceRoot`之下，用原生Win32调用创建、打开、读写和发布私有文件。
    每个打开的对象都要通过身份与权限核对（见`open`）。密钥文件用默认的`PrivateKeySecurity`；
    状态备份与状态锁复用本类时换成各自的安全策略。

    归属：`root`是借用的，本类不关闭它；`open`返回的句柄归调用方，用`kernel.CloseHandle`关闭；
    `close()`只释放安全描述符。
    """

    def __init__(
        self,
        root: WindowsWorkspaceRoot,
        *,
        security_factory: Callable[[Any, Any], PrivateWindowsSecurity] = PrivateKeySecurity,
        shared_reads: bool = False,
    ) -> None:
        """绑定到`root`并建立安全策略对象。

        Args:
            root: 已打开的Workspace根，提供kernel32句柄与对象身份查询。
            security_factory: 创建Owner与DACL校验策略的工厂。
            shared_reads: 非独占打开时是否允许其他句柄同时写（共享读写）；默认只共享读。
        """
        self.root = root
        self.kernel = root._kernel32
        self._read_share = 3 if shared_reads else 1
        self._configure()
        advapi = ctypes.__dict__["WinDLL"]("advapi32", use_last_error=True)
        self.security = security_factory(advapi, self.kernel)

    def _configure(self) -> None:
        """声明本类额外用到的kernel32函数签名。"""
        p, u, b = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
        signatures: dict[str, tuple[list[Any], Any]] = {
            "CreateDirectoryW": ([ctypes.c_wchar_p, p], b),
            "WriteFile": ([p, p, u, ctypes.POINTER(u), p], b),
            "FlushFileBuffers": ([p], b),
            "MoveFileExW": ([ctypes.c_wchar_p, ctypes.c_wchar_p, u], b),
        }
        for name, (arguments, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = arguments, result

    def create_directory(self, path: Path) -> None:
        """以私有安全描述符创建目录；目录已存在时不报错，也不修改它的权限。

        已存在的目录是否可信由调用方随后用`open(..., directory=True)`核对。

        Raises:
            KernelError: `publication_key_unavailable`，创建失败且原因不是“已存在”。
        """
        if not self.kernel.CreateDirectoryW(
            _api_path(path), ctypes.byref(self.security.attributes)
        ):
            if ctypes.__dict__["get_last_error"]() != 183:
                raise unavailable()

    def open(
        self,
        path: Path,
        *,
        create: int = 3,
        writable: bool = False,
        directory: bool = False,
        exclusive: bool = False,
        metadata_only: bool = False,
    ) -> int:
        """打开（或按`create`创建）一个私有文件或目录，核对后返回原生句柄。

        句柄归调用方，必须用`kernel.CloseHandle`关闭。打开时不跟随Reparse Point；打开后
        拒绝Reparse Point、类型与`directory`不符的对象和硬链接数不为1的文件，并按安全策略
        核对Owner与DACL。核对失败时句柄已关闭。

        Args:
            path: 目标的绝对路径。
            create: Win32创建方式：1只新建（已存在则失败），3只打开已有，4打开或新建。
            writable: 是否请求写权限。
            directory: 目标是否为目录。
            exclusive: 是否独占（不与任何其他句柄共享）。
            metadata_only: 只请求读取属性与安全信息的权限，不读正文；只能用于已有的普通
                文件，且可以与别人的独占读写句柄并存。

        Raises:
            ValueError: `metadata_only`与创建、写、目录或独占同时使用。
            FileNotFoundError: `metadata_only`打开时目标不存在。
            KernelError: `publication_key_busy`，独占打开遇到共享冲突；其余失败都是
                `publication_key_unavailable`。
        """
        if metadata_only and (create, writable, directory, exclusive) != (3, False, False, False):
            raise ValueError("元数据句柄只能观察既有文件")
        access = 0x20000 | (0x80 if directory or metadata_only else 0x80000000)
        if writable:
            access |= 0x40000000
        handle = self.kernel.CreateFileW(
            _api_path(path),
            access,
            0 if exclusive else (3 if metadata_only else self._read_share),
            ctypes.byref(self.security.attributes) if create != 3 else None,
            create,
            0x00200000 | (0x02000000 if directory else 0),
            None,
        )
        if handle is None or handle == ctypes.c_void_p(-1).value:
            # 只为元数据观察保留真实缺失类型，供备份盘点处理已识别的SQLite生命周期文件。
            # 普通密钥读取、权限不足和共享冲突仍按原固定错误拒绝，不能当作安全删除。
            _raise_open_failure(
                ctypes.__dict__["get_last_error"](),
                metadata_only=metadata_only,
                exclusive=exclusive,
            )
        owned = int(handle)
        try:
            info = self.root._information(owned)
            if (
                info.attributes & 0x400
                or bool(info.attributes & 0x10) != directory
                or (not directory and info.links != 1)
            ):
                raise unavailable()
            self.security.verify(owned)
            return owned
        except BaseException:
            self.kernel.CloseHandle(owned)
            raise

    def read(self, path: Path) -> bytes:
        """读出一个私有文件的全部内容（不超过`MAX_KEY_FILE_BYTES`）。

        读取前后的大小与修订身份必须一致，否则视为被并发改动而拒绝。
        """
        return _read_key_file(self, path)

    def write_new(self, path: Path, body: bytes) -> None:
        """独占地新建文件并写入`body`，落盘后返回；目标已存在时失败，不覆盖。"""
        _write_new_key_file(self, path, body)

    def lock(self, path: Path) -> int:
        """独占打开（不存在则创建）锁文件，返回拥有该句柄的CRT文件描述符。

        调用方用`os.close`关闭描述符，底层句柄随之释放。另一个进程持有时抛出
        `KernelError("publication_key_busy")`。
        """
        return _lock_key_file(self, path)

    def publish(self, temporary: Path, target: Path) -> None:
        """把`temporary`改名为`target`并落盘；`target`已存在或不在同一卷时失败。"""
        # 不设置REPLACE_EXISTING或COPY_ALLOWED；只允许同卷不可覆盖提交。
        if not self.kernel.MoveFileExW(_api_path(temporary), _api_path(target), 0x8):
            raise unavailable()

    def close(self) -> None:
        """释放安全策略对象持有的系统资源；不关闭`root`和已交出的句柄。"""
        self.security.close()


def _read_key_file(files: WindowsKeyFiles, path: Path) -> bytes:
    """`WindowsKeyFiles.read`的实现：一次读完，并核对大小、修订身份与权限在读取前后一致。"""
    handle = files.open(path)
    try:
        before = files.root._information(handle)
        if before.size_high or before.size_low > MAX_KEY_FILE_BYTES:
            raise unavailable()
        body = ctypes.create_string_buffer(MAX_KEY_FILE_BYTES + 1)
        size = ctypes.c_uint32()
        if not files.kernel.ReadFile(handle, body, len(body), ctypes.byref(size), None):
            raise unavailable()
        after = files.root._information(handle)
        if size.value != before.size_low or files.root._revision_identity(
            before
        ) != files.root._revision_identity(after):
            raise unavailable()
        files.security.verify(handle)
        return body.raw[: size.value]
    finally:
        files.kernel.CloseHandle(handle)


def _write_new_key_file(files: WindowsKeyFiles, path: Path, body: bytes) -> None:
    """`WindowsKeyFiles.write_new`的实现：只新建、独占，写完全部字节后刷新到磁盘。"""
    if not 1 <= len(body) <= MAX_KEY_FILE_BYTES:
        raise unavailable()
    handle = files.open(path, create=1, writable=True, exclusive=True)
    try:
        buffer, offset = ctypes.create_string_buffer(body, len(body)), 0
        while offset < len(body):
            written = ctypes.c_uint32()
            if (
                not files.kernel.WriteFile(
                    handle,
                    ctypes.byref(buffer, offset),
                    len(body) - offset,
                    ctypes.byref(written),
                    None,
                )
                or not 0 < written.value <= len(body) - offset
            ):
                raise unavailable()
            offset += written.value
        if not files.kernel.FlushFileBuffers(handle):
            raise unavailable()
    finally:
        files.kernel.CloseHandle(handle)


def _lock_key_file(files: WindowsKeyFiles, path: Path) -> int:
    """`WindowsKeyFiles.lock`的实现：独占打开锁文件，并把句柄转成CRT描述符交给调用方。"""
    import msvcrt

    handle = files.open(path, create=4, writable=True, exclusive=True)
    try:
        # 成功后所有权交给CRT描述符，os.close会同时释放底层原生句柄。
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY)  # type: ignore[attr-defined]
    except BaseException:
        files.kernel.CloseHandle(handle)
        raise
    return int(descriptor)
