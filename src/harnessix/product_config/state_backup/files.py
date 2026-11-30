"""完整备份的私有文件端口：FD/原生Handle验权、有界读写和不可覆盖目录发布。"""

from __future__ import annotations

import ctypes
import hashlib
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from harnessix.domain.errors import KernelError
from harnessix.product_config.state_backup.contracts import MAX_STATE_FILE_BYTES, MAX_STATE_FILES
from harnessix.session.maintenance_io import MaintenanceIOControl


def file_error() -> KernelError:
    """构造私有文件端口的统一错误（`product_backup_files_invalid`），不说明具体原因。

    Returns:
        错误码为`product_backup_files_invalid`的`KernelError`，由调用方抛出。
    """
    return KernelError("product_backup_files_invalid", "产品备份文件权限、身份或容量无效")


def absolute_address(path: Path) -> Path:
    """把`path`转成绝对路径：只解析父目录的符号链接，叶名保持原样。

    叶对象不经`resolve`：若叶是符号链接，`resolve`会把它换成链接指向的另一个对象，
    后续的授权检查就落在错误的对象上。

    Args:
        path: 用户给出的状态目录或备份路径，可以是相对路径。

    Returns:
        父目录已解析为真实路径、叶名不变的绝对路径。

    Raises:
        KernelError: `product_backup_files_invalid`，路径没有叶名（例如根目录）或是以两个反斜杠
            开头的UNC路径。
        OSError: 父目录不存在（`resolve(strict=True)`失败）。
    """
    candidate = Path(os.path.abspath(path))
    if not candidate.name or str(candidate).startswith("\\\\"):
        raise file_error()
    return candidate.parent.resolve(strict=True) / candidate.name


def _parts(relative: str) -> tuple[str, ...]:
    """把树内相对路径拆成各段；空路径、`.`、`..`、反斜杠、冒号和非规范写法一律拒绝。

    拒绝这些写法是为了保证路径只能指向树内的对象：`..`与绝对路径会跳出树根，反斜杠与冒号
    在Windows上分别是分隔符与盘符/备用数据流语法。

    Args:
        relative: 相对树根的POSIX路径，例如`sessions.db`或`session-auth/key`。

    Returns:
        各级路径段，至少一段。

    Raises:
        KernelError: `product_backup_files_invalid`，路径写法不符合上述要求。
    """
    parts = PurePosixPath(relative).parts
    if (
        not parts
        or str(PurePosixPath(relative)) != relative
        or any(part in {".", "..", "/"} or "\\" in part or ":" in part for part in parts)
    ):
        raise file_error()
    return parts


def _revision(info: os.stat_result) -> tuple[int, ...]:
    """提取文件的身份与修订（设备、inode、权限、大小、链接数、时间戳），用来发现替换或改动。

    Args:
        info: `fstat`或`lstat`的结果。

    Returns:
        七元组（`st_dev`, `st_ino`, `st_mode`, `st_size`, `st_nlink`, `st_mtime_ns`,
        `st_ctime_ns`）；两次结果不同说明文件被替换或改动过。
    """
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_nlink,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class PrivateStateTree:
    """只持有自有私有目录；关闭后才能发布目录，尤其不能遗留Windows共享句柄。

    代表一棵打开的私有目录树（状态目录、备份目录或锚点目录）。树内对象一律用相对`path`的
    POSIX路径指名，每次访问都重新核对树根没有被替换、各级目录与文件仍然私有。实例持有树根
    的描述符（Windows上是原生句柄）直到`close()`，应作为上下文管理器使用。

    核对不通过时抛出`KernelError`：本模块自己的检查用`product_backup_files_invalid`，POSIX上
    复用密钥文件校验的部分用`publication_key_unavailable`；系统调用失败时是`OSError`。
    实例不是线程安全的，由单个维护操作独占使用。

    Attributes:
        path: 树根目录的路径；树内相对路径都相对于它。
    """

    def __init__(self, path: Path) -> None:
        """打开并核对树根`path`；它必须已存在且是当前用户的私有目录。

        Args:
            path: 树根目录，调用方应先用`absolute_address`规范化。

        Raises:
            KernelError: 平台不受支持或树根核对不通过（见类说明的错误码）。
            OSError: 打开树根失败，例如目录不存在。
        """
        self.path = path
        self._resources = ExitStack()
        self._windows: Any = None
        self._windows_keys: Any = None
        self._windows_root_handle = self._root_fd = -1
        self._identity = (0, 0)
        _initialize_tree(self)

    def checkpoint(self) -> None:
        """复核树根仍是打开时的那个目录并保持私有；每次文件操作前后都会调用。"""
        info = self.path.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != self._identity:
            raise file_error()
        if os.name == "posix":
            from harnessix.product_config.session_key.posix import _private, _private_acl

            _private(info, directory=True)
            _private_acl(self._root_fd)
        elif os.name == "nt":
            self._windows.security.verify_root(self._windows_root_handle)

    def _windows_port(self, relative: str) -> Any:
        """选择Windows上访问`relative`所用的文件端口。

        `session-auth`目录（会话密钥）下的对象始终走严格的密钥端口：不允许共享读写，安全描述符
        按密钥文件的要求核对，不能按普通状态文件继承来的权限形态接受。其余对象走允许共享读写的
        状态端口，以便SQLite保留原连接与锁时仍能访问。

        Args:
            relative: 树内相对路径。

        Returns:
            第一段是`session-auth`（不区分大小写）时为密钥端口，否则为状态端口。
        """
        return (
            self._windows_keys
            if _parts(relative)[0].casefold() == "session-auth"
            else self._windows
        )

    def directory(self, relative: str) -> None:
        """确保`relative`及其各级父目录存在且私有：缺失的逐级创建，已有的只核对、不改权限。

        Args:
            relative: 树内目录的相对路径。

        Raises:
            KernelError: 路径写法无效、树根被替换或某级目录不私有（错误码见类说明）。
            OSError: 创建或打开目录失败。
        """
        parts = _parts(relative)
        self.checkpoint()
        if os.name == "posix":
            with _posix_directory(self, parts, create=True):
                pass
        else:
            current = self.path
            for part in parts:
                current /= part
                files = self._windows_port(current.relative_to(self.path).as_posix())
                files.create_directory(current)
                handle = files.open(current, directory=True)
                files.kernel.CloseHandle(handle)

    def open_file(
        self,
        relative: str,
        *,
        create: bool = False,
        writable: bool = False,
        metadata_only: bool = False,
    ) -> AbstractContextManager[int]:
        """原句柄验权及关闭后复核；创建只允许自有新文件，不覆盖原对象。

        Args:
            relative: 树内相对路径。
            create: 新建文件（已存在则失败），缺失的父目录一并创建。
            writable: 以读写方式打开已有文件。
            metadata_only: 只观察属性、不读正文（Windows上可与别人的独占句柄并存）；
                不能与`create`或`writable`同用。

        Returns:
            上下文管理器，交出文件描述符；退出时再次核对文件未被替换且仍然私有，然后
            关闭描述符。
        """
        return _open_private_file(
            self, relative, create=create, writable=writable, metadata_only=metadata_only
        )

    def files(
        self,
        control: MaintenanceIOControl,
        *,
        directories: Callable[[str], bool] | None = None,
        transient: Callable[[str], bool] | None = None,
    ) -> tuple[str, ...]:
        """有界列举受管事实；只容忍已知生命周期文件消失，拒绝其他漂移。

        Args:
            control: 期限与取消的检查点。
            directories: 判断一个子目录是否允许出现；None表示不限制。
            transient: 判断一个文件是否可以在列举途中消失（例如SQLite的WAL文件）。

        Returns:
            全部普通文件的树内相对路径，已排序。遇到既非目录也非普通文件的条目、不允许
            的子目录，或条目数超过上限时失败。
        """
        return _tree_files(self, control, directories=directories, transient=transient)

    def close(self) -> None:
        """关闭本树持有的全部描述符与句柄；可重复调用。"""
        self._resources.close()

    def __enter__(self) -> PrivateStateTree:
        """进入上下文，返回本实例。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭全部描述符与句柄，不吞掉异常。"""
        self.close()


def create_private_tree(path: Path) -> None:
    """只在已存在、受信父目录创建自有叶目录；不修复宽权限存量目录。

    POSIX上以`0700`创建并同步父目录；Windows上按私有状态目录的安全描述符创建。

    Args:
        path: 要创建的目录，必须尚不存在；父目录必须已存在且受信。

    Raises:
        FileExistsError: `path`已经存在。
        OSError: 父目录不受信或创建失败。
        KernelError: 平台不受支持，或权限、ACL核对失败。
    """
    if os.name == "posix":
        from harnessix.product_config.state_owner.posix import _trusted_parent

        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _trusted_parent(descriptor)
            os.mkdir(path.name, 0o700, dir_fd=descriptor)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    elif os.name == "nt":
        from harnessix.product_config.session_key.windows_files import WindowsKeyFiles
        from harnessix.workspace.windows import WindowsWorkspaceRoot
        from harnessix.workspace.windows_private_security import PrivateStateSecurity

        root = WindowsWorkspaceRoot(path.parent)
        files = WindowsKeyFiles(root, security_factory=PrivateStateSecurity)
        try:
            if os.path.lexists(path):
                raise FileExistsError
            files.create_directory(path)
        finally:
            files.close()
            root.close()
    else:
        raise file_error()


def copy_file(
    source: PrivateStateTree,
    target: PrivateStateTree,
    relative: str,
    control: MaintenanceIOControl,
) -> None:
    """把`source`树里的一个文件按字节复制成`target`树里的同名新文件，并落盘。

    目标必须不存在。按 1 MiB 一块复制并在每块调用检查点；文件超过`MAX_STATE_FILE_BYTES`，
    或源文件在复制期间被改动时失败。

    Args:
        source: 源树。
        target: 目标树。
        relative: 文件在两棵树里的相对路径。
        control: 期限与取消的检查点；超时或取消时由它抛出错误。

    Raises:
        KernelError: `product_backup_files_invalid`，超限、源文件被改动或私有性核对不通过。
        OSError: 读写失败，或目标文件已存在（`FileExistsError`）。
    """
    with source.open_file(relative) as reader, target.open_file(relative, create=True) as writer:
        before = os.fstat(reader)
        total = 0
        while chunk := os.read(reader, 1024**2):
            control.checkpoint()
            total += len(chunk)
            if total > MAX_STATE_FILE_BYTES:
                raise file_error()
            write_all(writer, chunk)
        if total != before.st_size or _revision(before) != _revision(os.fstat(reader)):
            raise file_error()
        os.fsync(writer)


def write_all(descriptor: int, body: bytes) -> None:
    """把`body`全部写入描述符，自行处理短写；写不进去时失败。

    Args:
        descriptor: 以可写方式打开的文件描述符。
        body: 要写入的全部字节。

    Raises:
        KernelError: `product_backup_files_invalid`，某次`os.write`返回 0 或负数。
        OSError: 写入的系统调用失败。
    """
    offset = 0
    while offset < len(body):
        written = os.write(descriptor, body[offset:])
        if written <= 0:
            raise file_error()
        offset += written


def file_digest(
    tree: PrivateStateTree, relative: str, control: MaintenanceIOControl
) -> tuple[int, str]:
    """计算树内一个文件的字节数与SHA-256；文件超限或在读取期间被改动时失败。

    Args:
        tree: 文件所在的树。
        relative: 文件的树内相对路径。
        control: 期限与取消的检查点，每读 1 MiB 调用一次。

    Returns:
        二元组：文件字节数，SHA-256的小写十六进制摘要。

    Raises:
        KernelError: `product_backup_files_invalid`，超过`MAX_STATE_FILE_BYTES`、读到的字节数
            与开始时的大小不同，或读取前后`_revision`不同。
    """
    with tree.open_file(relative) as descriptor:
        before = os.fstat(descriptor)
        digest, total = hashlib.sha256(), 0
        while chunk := os.read(descriptor, 1024**2):
            control.checkpoint()
            total += len(chunk)
            if total > MAX_STATE_FILE_BYTES:
                raise file_error()
            digest.update(chunk)
        if total != before.st_size or _revision(before) != _revision(os.fstat(descriptor)):
            raise file_error()
        return total, digest.hexdigest()


def file_revisions(
    tree: PrivateStateTree, paths: tuple[str, ...], control: MaintenanceIOControl
) -> dict[str, tuple[int, ...]]:
    """记下每个文件此刻的`_revision`，供复制结束后比对原文件有没有被改动。

    只比较复制前后的路径集合发现不了“文件还在、内容已变”的漂移，所以要固定每个文件的修订。

    Args:
        tree: 文件所在的树。
        paths: 要记录的树内相对路径。
        control: 期限与取消的检查点，每个文件调用一次。

    Returns:
        路径到`_revision`七元组的映射。
    """
    revisions = {}
    for path in paths:
        control.checkpoint()
        with tree.open_file(path) as descriptor:
            revisions[path] = _revision(os.fstat(descriptor))
    return revisions


def read_small(tree: PrivateStateTree, relative: str, limit: int) -> bytes:
    """一次读出一个小文件的全部内容；超过`limit`字节或在读取期间被改动时失败。

    Args:
        tree: 文件所在的树。
        relative: 文件的树内相对路径。
        limit: 允许的最大字节数。

    Returns:
        文件的全部字节。

    Raises:
        KernelError: `product_backup_files_invalid`，文件超过`limit`、一次没有读完，或读取
            前后`_revision`不同。
    """
    with tree.open_file(relative) as descriptor:
        before = os.fstat(descriptor)
        body = os.read(descriptor, limit + 1)
        if len(body) > limit or len(body) != before.st_size:
            raise file_error()
        if _revision(before) != _revision(os.fstat(descriptor)):
            raise file_error()
        return body


def write_new(tree: PrivateStateTree, relative: str, body: bytes) -> None:
    """在树里新建文件、写入`body`并落盘；文件已存在时失败，不覆盖。

    Args:
        tree: 目标树。
        relative: 新文件的树内相对路径；缺失的父目录会被创建。
        body: 文件内容。

    Raises:
        KernelError: `product_backup_files_invalid`，路径写法无效或私有性核对不通过。
        OSError: 文件已存在（`FileExistsError`）或写入失败。
    """
    with tree.open_file(relative, create=True) as descriptor:
        write_all(descriptor, body)
        os.fsync(descriptor)


def publish_tree(source: Path, target: Path) -> None:
    """平台原生不可覆盖目录Rename；不以exists检查加普通rename替代原子排他发布。

    把`source`原子地改名为`target`；`target`已存在时失败，不会覆盖。对象可以是目录，也可以
    是单个文件。调用方保证两者在同一个父目录下（Windows上会核对）；POSIX上随后同步父目录。

    Args:
        source: 已写好的临时目录或文件。
        target: 发布后的名字，必须尚不存在。

    Raises:
        OSError: POSIX上改名失败（包括目标已存在）。
        KernelError: `product_backup_files_invalid`，Windows上改名或权限核对失败。
    """
    if os.name == "nt":
        from harnessix.product_config.state_backup.windows import publish_private_object

        publish_private_object(source, target)
        return
    library = ctypes.CDLL(None, use_errno=True)
    # Darwin用`renamex_np`加`RENAME_EXCL`（0x4），Linux用`renameat2`加`RENAME_NOREPLACE`（1）：
    # 目标已存在时内核拒绝改名，检查与改名之间没有竞争窗口。
    if sys.platform == "darwin":
        rename = library.renamex_np
        rename.argtypes, rename.restype = (
            [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint],
            ctypes.c_int,
        )
        result = rename(os.fsencode(source), os.fsencode(target), 0x4)
    else:
        rename = library.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        # -100 是`AT_FDCWD`：两个路径都按当前工作目录解析（调用方传入绝对路径）。
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    if result != 0:
        raise OSError(ctypes.get_errno(), "private directory publication failed")
    descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def _posix_directory(
    tree: PrivateStateTree, parts: tuple[str, ...], *, create: bool = False
) -> Iterator[int]:
    """从树根起逐级打开目录并核对每一级私有，交出最末一级的描述符。

    `create`时缺失的层级按0700创建。途中打开的描述符在退出上下文时全部关闭。每级都用
    `O_NOFOLLOW`打开，任何一级被换成符号链接都会使打开失败。

    Args:
        tree: 起点树。
        parts: 树根以下的各级目录名；空元组表示树根本身。
        create: 为真时创建缺失的层级；已存在的层级不改权限。

    Yields:
        最末一级目录的描述符，退出上下文后失效。

    Raises:
        KernelError: 某级目录不私有（`publication_key_unavailable`）。
        OSError: 打开或创建失败，包括某级是符号链接或不存在。
    """
    from harnessix.product_config.session_key.posix import _private, _private_acl

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as resources:
        descriptor = os.open(tree.path, flags)
        resources.callback(os.close, descriptor)
        _private(os.fstat(descriptor), directory=True)
        _private_acl(descriptor)
        for name in parts:
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=descriptor)
                    os.fsync(descriptor)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=descriptor)
            resources.callback(os.close, child)
            _private(os.fstat(child), directory=True)
            _private_acl(child)
            descriptor = child
        yield descriptor


@contextmanager
def _open_private_file(
    tree: PrivateStateTree,
    relative: str,
    *,
    create: bool = False,
    writable: bool = False,
    metadata_only: bool = False,
) -> Iterator[int]:
    """`PrivateStateTree.open_file`的实现：打开树内一个私有文件，交出描述符，退出时复核。

    参数含义见`PrivateStateTree.open_file`；`tree`是文件所在的树。

    步骤：
    1. `metadata_only`与`create`或`writable`同时为真时抛出`ValueError`，此时还没有访问任何文件；
    2. 校验`relative`的写法并复核树根；`create`时先逐级创建缺失的父目录；
    3. POSIX上经逐级目录描述符以`O_NOFOLLOW`打开叶文件并核对私有；Windows上经原生句柄链打开，
       核对父目录链身份后把句柄转成CRT描述符；
    4. 交出描述符，由调用方读写；
    5. 调用方正常退出后，再复核树根，并确认描述符与路径仍指向同一个未被改动的私有文件（POSIX上
       比较`_revision`，Windows上比较原生修订身份）；POSIX上新建的文件还会同步父目录。
    调用方在第 4 步抛出异常时不做第 5 步的复核，描述符与句柄照常关闭。逐级打开与退出复核防止
    其他进程在打开前后把文件或某一级目录换成符号链接、硬链接或别人的文件。

    Args:
        tree: 文件所在的树。
        relative: 树内相对路径。
        create: 新建文件，已存在则失败。
        writable: 以读写方式打开已有文件。
        metadata_only: 只观察属性、不读正文。

    Yields:
        文件描述符；退出上下文时关闭。

    Raises:
        ValueError: 第 1 步的参数组合无效。
        KernelError: 路径写法无效、树根被替换或核对不通过（`product_backup_files_invalid`；POSIX上
            私有性检查失败时为`publication_key_unavailable`）。
        OSError: 打开、创建或查询文件的系统调用失败；POSIX上`create`而文件已存在时为
            `FileExistsError`。
    """
    if metadata_only and (create or writable):
        raise ValueError("元数据观察不能创建或修改文件")
    # 第 2 步：校验路径写法、复核树根，`create`时先建好父目录。
    parts = _parts(relative)
    tree.checkpoint()
    if create and len(parts) > 1:
        tree.directory("/".join(parts[:-1]))
    # 第 3 步：按平台打开叶文件；描述符与句柄登记到`resources`，退出时关闭。
    with ExitStack() as resources:
        if os.name == "posix":
            parent, descriptor = _open_posix_file(
                tree, parts, resources, create=create, writable=writable
            )
        else:
            descriptor, handle = _open_windows_file(
                tree,
                relative,
                parts,
                resources,
                create=create,
                writable=writable,
                metadata_only=metadata_only,
            )
        # 第 4 步：交给调用方读写。
        yield descriptor
        # 第 5 步：调用方正常退出后复核树根与文件身份。
        tree.checkpoint()
        if os.name == "posix":
            _verify_posix_file(tree, relative, descriptor, parent, created=create)
        else:
            _verify_windows_file(tree, relative, handle)


def _open_posix_file(
    tree: PrivateStateTree,
    parts: tuple[str, ...],
    resources: ExitStack,
    *,
    create: bool,
    writable: bool,
) -> tuple[int, int]:
    """经逐级目录描述符打开（`create`时独占新建）叶文件，不跟随符号链接，并核对文件私有。

    私有的含义见`session_key.posix._private`：文件属于当前用户、权限恰为`0600`、只有一个硬链接；
    Darwin上还要求没有扩展ACL。父目录与文件两个描述符都登记到`resources`，随上下文一起关闭。

    Args:
        tree: 文件所在的树。
        parts: 已校验的树内路径各段，最后一段是文件名。
        resources: 调用方的资源栈，负责关闭本函数打开的描述符。
        create: 为真时以`O_CREAT|O_EXCL`独占新建，权限`0600`。
        writable: 为真时以读写方式打开；`create`为真时也以读写方式打开。

    Returns:
        父目录描述符与文件描述符。
    """
    from harnessix.product_config.session_key.posix import _private, _private_acl

    parent = resources.enter_context(_posix_directory(tree, parts[:-1]))
    flags = os.O_RDWR if create or writable else os.O_RDONLY
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    descriptor = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
    resources.callback(os.close, descriptor)
    _private(os.fstat(descriptor))
    _private_acl(descriptor)
    return parent, descriptor


def _verify_posix_file(
    tree: PrivateStateTree, relative: str, descriptor: int, parent: int, *, created: bool
) -> None:
    """退出前复核POSIX文件：描述符与路径仍是同一个未被改动的私有文件。

    比较描述符的`fstat`与路径的`lstat`得到的`_revision`（设备、inode、权限、大小、链接数、时间戳），
    不同则抛出`product_backup_files_invalid`；然后再核对一次私有性。`created`为真时同步父目录，
    让新建的目录项落盘。

    Args:
        tree: 文件所在的树。
        relative: 文件的树内相对路径。
        descriptor: 打开时得到的文件描述符。
        parent: 父目录描述符，用于同步。
        created: 文件是否由本次打开新建。

    Raises:
        KernelError: 修订不一致（`product_backup_files_invalid`）或不再私有
            （`publication_key_unavailable`）。
    """
    from harnessix.product_config.session_key.posix import _private, _private_acl

    if _revision(os.fstat(descriptor)) != _revision((tree.path / relative).lstat()):
        raise file_error()
    _private(os.fstat(descriptor))
    _private_acl(descriptor)
    if created:
        os.fsync(parent)


# `WindowsKeyFiles.open`的`create`参数取值（Win32 `CreateFileW`的创建方式）：
# `1`只新建，文件已存在时失败；`3`只打开已有文件。
_WINDOWS_CREATE_NEW = 1  # `CREATE_NEW`
_WINDOWS_OPEN_EXISTING = 3  # `OPEN_EXISTING`


def _open_windows_file(
    tree: PrivateStateTree,
    relative: str,
    parts: tuple[str, ...],
    resources: ExitStack,
    *,
    create: bool,
    writable: bool,
    metadata_only: bool,
) -> tuple[int, int]:
    """经原生句柄链打开（`create`时新建）叶文件，核对父目录链身份后把句柄转成CRT描述符。

    `create`或`writable`为真时以独占方式打开。父目录句柄链与CRT描述符登记到`resources`；
    CRT描述符关闭时底层句柄随之释放；`open_osfhandle`转换失败时在本函数里关闭句柄后重新抛出。

    Args:
        tree: 文件所在的树。
        relative: 文件的树内相对路径，用来选择文件端口。
        parts: 已校验的树内路径各段。
        resources: 调用方的资源栈，负责关闭父目录句柄链与CRT描述符。
        create: 为真时只新建（`_WINDOWS_CREATE_NEW`），否则只打开已有文件。
        writable: 为真时以读写方式打开。
        metadata_only: 为真时只取属性访问权，不读正文。

    Returns:
        CRT文件描述符与它所拥有的原生句柄（退出前复核要用）。
    """
    import msvcrt

    chain, _ = tree._windows.root._open_chain("/".join(parts[:-1]) or ".", data=False)
    resources.callback(tree._windows.root._close_all, chain)
    _verify_windows_parent_chain(tree, parts, chain, resources)
    files = tree._windows_port(relative)
    handle = files.open(
        tree.path / relative,
        create=_WINDOWS_CREATE_NEW if create else _WINDOWS_OPEN_EXISTING,
        writable=create or writable,
        exclusive=create or writable,
        metadata_only=metadata_only,
    )
    try:
        descriptor = int(
            msvcrt.open_osfhandle(  # type: ignore[attr-defined]
                handle,
                getattr(os, "O_BINARY", 0) | (os.O_RDWR if create or writable else os.O_RDONLY),
            )
        )
    except BaseException:
        tree._windows.kernel.CloseHandle(handle)
        raise
    resources.callback(os.close, descriptor)
    return descriptor, handle


def _verify_windows_file(tree: PrivateStateTree, relative: str, handle: int) -> None:
    """退出前复核Windows文件：原句柄与路径仍指向同一个未被改动的私有文件。

    Windows上`fstat`与`lstat`的时间字段语义不同，不能像POSIX那样直接比较；这里比较原生的
    修订身份（对象身份、属性、链接数、大小、写入时间，再加创建时间）：原句柄先读一次、按路径
    另开元数据句柄读一次、原句柄再读一次，三者必须相同，然后核对原句柄的安全描述符。

    Args:
        tree: 文件所在的树。
        relative: 文件的树内相对路径。
        handle: 打开文件时得到的原生句柄。

    Raises:
        KernelError: `product_backup_files_invalid`，修订身份不一致或安全描述符不符合要求。
    """
    files = tree._windows_port(relative)
    native = files.root

    def revision(value: Any) -> tuple[object, ...]:
        """从原生文件信息提取修订身份与创建时间，组成可比较的元组。

        Args:
            value: `native._information`返回的原生文件信息。

        Returns:
            原生修订身份各项加创建时间的高、低 32 位。
        """
        return (
            *native._revision_identity(value),
            value.creation_time.high,
            value.creation_time.low,
        )

    before = revision(native._information(handle))
    # 仅READ_CONTROL/READ_ATTRIBUTES，兼容原排他写Handle；不共享DELETE、不读取正文。
    checked = files.open(tree.path / relative, metadata_only=True)
    try:
        observed = revision(native._information(checked))
        after = revision(native._information(handle))
        if before != observed or before != after:
            raise file_error()
        files.security.verify(handle)
    finally:
        files.kernel.CloseHandle(checked)


def _verify_windows_parent_chain(
    tree: PrivateStateTree, parts: tuple[str, ...], chain: list[int], resources: ExitStack
) -> None:
    """核对打开文件时经过的各级父目录仍私有，且就是句柄链里的那些目录。

    句柄链里的元数据句柄不能读DACL，所以为每个受管父段按路径另开一个带`READ_CONTROL`的
    目录句柄（打开时由端口核对权限），并要求它与链中对应句柄的对象身份相同。新开的句柄登记到
    `resources`。

    Args:
        tree: 文件所在的树。
        parts: 已校验的树内路径各段，最后一段是文件名。
        chain: 从卷根到父目录的原生句柄链。
        resources: 调用方的资源栈，负责关闭新开的句柄。

    Raises:
        KernelError: `product_backup_files_invalid`，某级目录的对象身份与链中句柄不同。
    """
    root = tree._windows.root
    for index, directory in enumerate(chain[-len(parts) :]):
        files = tree._windows_port("/".join(parts[:index])) if index else tree._windows
        checked = files.open(tree.path.joinpath(*parts[:index]), directory=True)
        resources.callback(files.kernel.CloseHandle, checked)
        if root._object_identity(root._information(checked)) != root._object_identity(
            root._information(directory)
        ):
            raise file_error()


def _tree_files(
    tree: PrivateStateTree,
    control: MaintenanceIOControl,
    *,
    directories: Callable[[str], bool] | None = None,
    transient: Callable[[str], bool] | None = None,
) -> tuple[str, ...]:
    """`PrivateStateTree.files`的实现：迭代遍历整棵树，逐个目录、逐个文件验权。

    用显式栈做深度优先遍历（不递归，深树不会耗尽调用栈）：
    1. 弹出一个目录，先经受管端口打开一次，核对它仍然私有；
    2. 按名字排序列出它的目录项，每一项计数，超过`_MAX_LISTED_ENTRY_COUNT`即失败（列举有界）；
    3. 子目录须被`directories`允许，压栈待访问；普通文件经受管端口打开一次验权后记入结果；
       既非目录也非普通文件的项（包括符号链接）一律拒绝。
    只有`transient`认可的文件可以在途中消失；最后结果数不超过`MAX_STATE_FILES`，并再复核一次树根。

    Args:
        tree: 要列举的树。
        control: 期限与取消的检查点，每处理一个目录调用一次。
        directories: 判断子目录是否允许出现；None表示不限制。
        transient: 判断文件是否允许在途中消失；None表示都不允许。

    Returns:
        全部普通文件的树内相对路径，按字符串升序排列。

    Raises:
        KernelError: `product_backup_files_invalid`，出现非目录非普通文件的项、不允许的子目录、
            路径写法无效或超过上限；或私有性核对不通过。
        OSError: 列举或打开失败，包括非`transient`文件途中消失（`FileNotFoundError`）。
    """
    output: list[str] = []
    pending = [""]  # 待访问的目录栈，空字符串代表树根
    count = 0  # 已处理的目录项个数，与`_MAX_LISTED_ENTRY_COUNT`比较
    while pending:
        control.checkpoint()
        prefix = pending.pop()
        if prefix:
            _verify_directory(tree, prefix)
        for name in sorted(os.listdir(tree.path / prefix)):
            count += 1
            if count > _MAX_LISTED_ENTRY_COUNT:
                raise file_error()
            relative = f"{prefix}/{name}" if prefix else name
            _parts(relative)
            entry_stat = _read_entry_stat(tree, relative, transient)
            if entry_stat is None:
                continue
            if stat.S_ISDIR(entry_stat.st_mode):
                _require_allowed_directory(directories, relative)
                pending.append(relative)
            elif stat.S_ISREG(entry_stat.st_mode):
                if _is_present_and_private(tree, relative, transient):
                    output.append(relative)
            else:
                raise file_error()
    if len(output) > MAX_STATE_FILES:
        raise file_error()
    tree.checkpoint()
    return tuple(sorted(output))


# `_tree_files`一次遍历最多处理的目录项个数（文件、目录与途中消失的项都计入），
# 取普通文件上限`MAX_STATE_FILES`的两倍。
_MAX_LISTED_ENTRY_COUNT = MAX_STATE_FILES * 2


def _verify_directory(tree: PrivateStateTree, prefix: str) -> None:
    """经受管端口打开一次树内子目录`prefix`，核对该目录及途经的各级目录私有，随即关闭。

    Args:
        tree: 目录所在的树。
        prefix: 子目录的树内相对路径。

    Raises:
        KernelError: 某级目录不私有或路径写法无效。
        OSError: 打开失败。
    """
    if os.name == "posix":
        with _posix_directory(tree, _parts(prefix)):
            pass
    else:
        files = tree._windows_port(prefix)
        handle = files.open(tree.path / prefix, directory=True)
        files.kernel.CloseHandle(handle)


def _require_allowed_directory(directories: Callable[[str], bool] | None, relative: str) -> None:
    """要求子目录`relative`被`directories`允许出现。

    `directories`为`None`时不限制；返回假时抛出`file_error()`（`product_backup_files_invalid`）。

    Args:
        directories: 允许出现的子目录的判定函数，参数是树内相对路径；None表示不限制。
        relative: 子目录的树内相对路径。

    Raises:
        KernelError: `product_backup_files_invalid`，子目录不被允许。
    """
    if directories is not None and not directories(relative):
        raise file_error()


def _is_transient(transient: Callable[[str], bool] | None, relative: str) -> bool:
    """判断`relative`是否属于允许在列举途中消失的文件。

    Args:
        transient: 允许消失的文件的判定函数；None表示一律不允许。
        relative: 文件的树内相对路径。

    Returns:
        `transient`不为None且对`relative`返回真时为真。
    """
    return transient is not None and transient(relative)


def _read_entry_stat(
    tree: PrivateStateTree, relative: str, transient: Callable[[str], bool] | None
) -> os.stat_result | None:
    """读取目录项本身（不跟随符号链接）的`lstat`结果。

    目录项已不存在且属于允许消失的文件时返回`None`；其他目录项不存在时照常抛出
    `FileNotFoundError`。

    Args:
        tree: 目录项所在的树。
        relative: 目录项的树内相对路径。
        transient: 允许消失的文件的判定函数；None表示一律不允许。

    Returns:
        目录项的`lstat`结果；目录项已合法消失时为None。

    Raises:
        FileNotFoundError: 目录项不存在且不属于允许消失的文件。
    """
    try:
        return (tree.path / relative).lstat()
    except FileNotFoundError:
        if _is_transient(transient, relative):
            return None
        raise


def _is_present_and_private(
    tree: PrivateStateTree, relative: str, transient: Callable[[str], bool] | None
) -> bool:
    """经受管端口打开一次普通文件来验权，返回它是否仍在且验权通过。

    返回False只表示它是`transient`认可、途中合法消失的文件，不计入结果；验权失败或其他文件
    消失照常抛出。Windows上只以元数据方式打开，可与SQLite的排他句柄并存。

    Args:
        tree: 文件所在的树。
        relative: 文件的树内相对路径。
        transient: 允许消失的文件的判定函数；None表示一律不允许。

    Returns:
        文件仍在且验权通过时为真；文件已合法消失时为假。

    Raises:
        KernelError: 私有性或身份核对不通过。
        FileNotFoundError: 不属于允许消失的文件却不存在。
    """
    try:
        # 列举不读取正文；元数据Handle可在原排他锁存活时逐对象验权。
        with tree.open_file(relative, metadata_only=os.name == "nt"):
            pass
    except FileNotFoundError:
        # 已识别的SQLite生命周期文件可由最后一个只读连接合法移除。
        # 仅容忍不存在；链接、宽权限、ACL和其他身份错误仍拒绝。
        if _is_transient(transient, relative):
            return False
        raise
    return True


def _initialize_tree(tree: PrivateStateTree) -> None:
    """打开并核对树根，记下它的设备号与inode；失败时释放已经取得的资源。

    POSIX上持有树根的目录描述符；Windows上建立状态端口与密钥端口并持有树根句柄、核对根的
    安全描述符。

    Args:
        tree: 正在构造的树对象，本函数填充它的描述符、端口与`_identity`。

    Raises:
        KernelError: 平台既非POSIX也非Windows（`product_backup_files_invalid`），或树根核对
            不通过。
        OSError: 打开树根失败。
    """
    try:
        if os.name == "posix":
            tree._root_fd = tree._resources.enter_context(_posix_directory(tree, ()))
        elif os.name == "nt":
            from harnessix.product_config.session_key.windows_files import WindowsKeyFiles
            from harnessix.workspace.windows import WindowsWorkspaceRoot
            from harnessix.workspace.windows_private_security import PrivateStateSecurity

            root = WindowsWorkspaceRoot(tree.path)
            tree._resources.callback(root.close)
            # SQLite保留原连接与锁时允许读写共享，但不允许DELETE共享或替换原对象。
            tree._windows = WindowsKeyFiles(
                root, security_factory=PrivateStateSecurity, shared_reads=True
            )
            tree._resources.callback(tree._windows.close)
            tree._windows_keys = WindowsKeyFiles(root)
            tree._resources.callback(tree._windows_keys.close)
            handle = tree._windows.open(tree.path, directory=True)
            tree._windows_root_handle = handle
            tree._resources.callback(tree._windows.kernel.CloseHandle, handle)
            tree._windows.security.verify_root(handle)
        else:
            raise file_error()
        info = tree.path.lstat()
        tree._identity = (info.st_dev, info.st_ino)
    except BaseException:
        tree.close()
        raise
