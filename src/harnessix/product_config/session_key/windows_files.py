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
from harnessix.workspace.windows import (
    _FILE_ATTRIBUTE_DIRECTORY,
    _FILE_ATTRIBUTE_REPARSE_POINT,
    _FILE_FLAG_BACKUP_SEMANTICS,
    _FILE_FLAG_OPEN_REPARSE_POINT,
    _FILE_READ_ATTRIBUTES,
    _INVALID_HANDLE,
    _OPEN_EXISTING,
    WindowsWorkspaceRoot,
    _api_path,
)
from harnessix.workspace.windows_private_security import PrivateWindowsSecurity

# `CreateFileW`的访问权限位：`READ_CONTROL`读取Owner与DACL（每个句柄都要核对权限）；
# `GENERIC_READ`读正文；`GENERIC_WRITE`写入。目录与只观察属性的句柄不读正文，用
# `FILE_READ_ATTRIBUTES`代替`GENERIC_READ`。
_READ_CONTROL = 0x00020000
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000


def _desired_access(*, writable: bool, directory: bool, metadata_only: bool) -> int:
    """返回`CreateFileW`的访问权限：总有`READ_CONTROL`，按对象种类加读权限，写入时加写权限。"""
    read_access = _FILE_READ_ATTRIBUTES if directory or metadata_only else _GENERIC_READ
    access = _READ_CONTROL | read_access
    if writable:
        access |= _GENERIC_WRITE
    return access


# `CreateFileW`的共享方式：只共享读（`FILE_SHARE_READ`）与共享读写（再加`FILE_SHARE_WRITE`）。
# 0 表示不共享（独占）。
_SHARE_READ = 1
_SHARE_READ_WRITE = 3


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
        self._read_share = _SHARE_READ_WRITE if shared_reads else _SHARE_READ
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
        create: int = _OPEN_EXISTING,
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
        only_observes_existing_file = (create, writable, directory, exclusive) == (
            _OPEN_EXISTING,
            False,
            False,
            False,
        )
        if metadata_only and not only_observes_existing_file:
            raise ValueError("元数据句柄只能观察既有文件")
        access = _desired_access(
            writable=writable, directory=directory, metadata_only=metadata_only
        )
        handle = self.kernel.CreateFileW(
            _api_path(path),
            access,
            self._share_mode(exclusive=exclusive, metadata_only=metadata_only),
            # `create`不是`_OPEN_EXISTING`时可能新建对象：附上私有安全描述符，新对象从创建起就私有。
            ctypes.byref(self.security.attributes) if create != _OPEN_EXISTING else None,
            create,
            # 不跟随Reparse Point（符号链接、Junction）；打开目录必须带BACKUP_SEMANTICS。
            _FILE_FLAG_OPEN_REPARSE_POINT | (_FILE_FLAG_BACKUP_SEMANTICS if directory else 0),
            None,
        )
        if handle is None or handle == _INVALID_HANDLE:
            # 只为元数据观察保留真实缺失类型，供备份盘点处理已识别的SQLite生命周期文件。
            # 普通密钥读取、权限不足和共享冲突仍按原固定错误拒绝，不能当作安全删除。
            _raise_open_failure(
                ctypes.__dict__["get_last_error"](),
                metadata_only=metadata_only,
                exclusive=exclusive,
            )
        owned = int(handle)
        try:
            self._verify_opened_object(owned, directory=directory)
            return owned
        except BaseException:
            self.kernel.CloseHandle(owned)
            raise

    def _share_mode(self, *, exclusive: bool, metadata_only: bool) -> int:
        """返回`CreateFileW`的共享方式。

        独占打开时不共享（0）；只观察属性的句柄共享读写（`_SHARE_READ_WRITE`）；其余按构造时的
        `shared_reads`只共享读或共享读写。
        """
        if exclusive:
            return 0
        if metadata_only:
            return _SHARE_READ_WRITE
        return self._read_share

    def _verify_opened_object(self, handle: int, *, directory: bool) -> None:
        """核对刚打开的句柄：不是Reparse Point，类型与`directory`相符，文件只有一个硬链接，
        Owner与DACL符合安全策略。

        拒绝Reparse Point，访问不会经链接落到受管目录之外；拒绝多硬链接的文件，避免借另一个
        名字绕开名称与权限检查（与ADR 0023读端口的规则相同）。前三项不成立时抛出
        `publication_key_unavailable`；Owner与DACL不符时由安全策略`self.security`抛出。
        """
        object_information = self.root._information(handle)
        if object_information.attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise unavailable()
        if bool(object_information.attributes & _FILE_ATTRIBUTE_DIRECTORY) != directory:
            raise unavailable()
        if not directory and object_information.links != 1:
            raise unavailable()
        self.security.verify(handle)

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
