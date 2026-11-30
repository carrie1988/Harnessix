"""POSIX私有目录FD中的密钥发布；单链文件、不可覆盖提交和原候选恢复。"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.session_key.codec import (
    MAX_KEY_FILE_BYTES,
    POSIX_MAGIC,
    create_payload,
    decode_payload,
    unavailable,
)

# 每次打开都附带：不让子进程继承描述符，不跟随末段的符号链接。
_FLAGS = os.O_CLOEXEC | os.O_NOFOLLOW if os.name == "posix" else 0


def _identity(info: os.stat_result) -> tuple[int, ...]:
    """文件的身份与修订：设备、inode、权限、属主、链接数、大小和两个时间戳。

    两次取值相同，说明是同一个文件且其间没有被改动。

    Args:
        info: `fstat`或`stat`的结果。

    Returns:
        八元组（`st_dev`, `st_ino`, `st_mode`, `st_uid`, `st_nlink`, `st_size`, `st_mtime_ns`,
        `st_ctime_ns`）。
    """
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_uid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _directory_identity(info: os.stat_result) -> tuple[int, ...]:
    """提取目录的安全身份：设备、inode、权限位与属主，不含条目、大小或时间。

    目录里增删条目会改变大小与时间，这些变化不代表目录被替换；权限与ACL另行复核。

    Args:
        info: 目录的`fstat`或`lstat`结果。

    Returns:
        四元组（`st_dev`, `st_ino`, `st_mode`, `st_uid`）。
    """

    return info.st_dev, info.st_ino, info.st_mode, info.st_uid


def _private(info: os.stat_result, *, directory: bool = False, links: int = 1) -> None:
    """要求对象属于当前用户、类型相符、权限恰为0600（目录0700），文件的硬链接数恰为`links`。

    不符合时直接拒绝，不尝试修正权限。其他用户可读写的密钥会让Session签名可被伪造，多个硬链接
    会让同一份密钥出现在受管目录之外。

    Args:
        info: 对象的`fstat`或`stat`结果。
        directory: 为真时按目录检查（权限`0700`，不检查链接数）。
        links: 文件要求的硬链接数；发布过程中两个名字指向同一inode时为 2。

    Raises:
        KernelError: `publication_key_unavailable`，任一项不符合。
    """
    if (
        info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != links)
    ):
        raise unavailable()


@cache
def _darwin_acl_library() -> ctypes.CDLL:
    """加载并缓存Darwin上查询扩展ACL用的libc函数原型。

    只缓存固定的系统函数签名；不缓存描述符、ACL、权限结果或任何密钥与Owner事实。

    Returns:
        已设置好`acl_get_fd_np`与`acl_free`参数与返回类型的libc句柄。
    """
    library = ctypes.CDLL(None, use_errno=True)
    library.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    library.acl_get_fd_np.restype = ctypes.c_void_p
    library.acl_free.argtypes = [ctypes.c_void_p]
    library.acl_free.restype = ctypes.c_int
    return library


def _private_acl(descriptor: int) -> None:
    """要求描述符指向的对象在Darwin上没有扩展ACL；其他平台直接返回。

    扩展ACL可以在`0600`/`0700`之外再授权给其他用户，所以必须为空。每次调用都重新查询，
    不复用先前的结果。`acl_get_fd_np`的类型参数`0x100`是`ACL_TYPE_EXTENDED`。

    Args:
        descriptor: 文件或目录的描述符。

    Raises:
        KernelError: `publication_key_unavailable`，对象带有扩展ACL，或查询以`ENOENT`、
            `ENOATTR`之外的错误失败。
    """
    if sys.platform != "darwin":
        return
    library = _darwin_acl_library()
    ctypes.set_errno(0)
    acl = library.acl_get_fd_np(descriptor, 0x100)
    if acl:
        try:
            raise unavailable()
        finally:
            library.acl_free(acl)
    if ctypes.get_errno() not in {errno.ENOENT, errno.ENOATTR}:
        raise unavailable()


def _open_file(parent: int, name: str, *, create: bool = False) -> int:
    """在目录描述符`parent`下打开（可创建）一个私有文件，返回描述符，由调用方关闭。

    打开后核对权限与ACL，并确认描述符与目录项指向同一个对象；失败时描述符已关闭。

    Args:
        parent: 父目录的描述符。
        name: 文件名（单段，不含路径分隔符）。
        create: 为真时文件不存在就以`0600`创建。

    Returns:
        以读写方式打开的文件描述符。

    Raises:
        KernelError: `publication_key_unavailable`，文件不私有、带扩展ACL或目录项已换成别的对象。
        OSError: 打开失败，包括末段是符号链接、文件不存在且`create`为假。
    """
    flags = os.O_RDWR | _FLAGS | (os.O_CREAT if create else 0)
    descriptor = os.open(name, flags, 0o600, dir_fd=parent)
    try:
        opened = os.fstat(descriptor)
        _private(opened)
        _private_acl(descriptor)
        if _identity(opened) != _identity(os.stat(name, dir_fd=parent, follow_symlinks=False)):
            raise unavailable()
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _read(parent: int, name: str) -> bytes:
    """读出一个密钥文件的全部字节（含`POSIX_MAGIC`），并确认它完整、合法且读取期间未变。

    载荷只试解析一次用来校验，解析出的副本随即清零。

    Args:
        parent: `session-auth`目录的描述符。
        name: 密钥文件名：`key.v1`或`key.v1.pending`。

    Returns:
        文件的全部字节，以`POSIX_MAGIC`开头。

    Raises:
        KernelError: `publication_key_unavailable`，超过`MAX_KEY_FILE_BYTES`、读取不完整、读取期间
            被改动、魔数不符或载荷格式错误。
    """
    descriptor = _open_file(parent, name)
    try:
        before = os.fstat(descriptor)
        body = os.read(descriptor, MAX_KEY_FILE_BYTES + 1)
        if (
            len(body) > MAX_KEY_FILE_BYTES
            or len(body) != before.st_size
            or _identity(before) != _identity(os.fstat(descriptor))
            or _identity(before) != _identity(os.stat(name, dir_fd=parent, follow_symlinks=False))
        ):
            raise unavailable()
        if not body.startswith(POSIX_MAGIC):
            raise unavailable()
        decode_payload(body[len(POSIX_MAGIC) :]).close()
        return body
    finally:
        os.close(descriptor)


def _exists(parent: int, name: str) -> bool:
    """判断目录描述符`parent`下是否有名为`name`的目录项（不跟随符号链接）。

    Args:
        parent: 目录描述符。
        name: 目录项名。

    Returns:
        目录项存在（包括悬空的符号链接）时为真。
    """
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _settle_published(parent: int) -> None:
    """删除发布后留下的候选名`key.v1.pending`。

    硬链接发布之后、删除候选之前中断，会留下两个名字指向同一个inode；只有确认是这种状态
    才删除候选，其他情况拒绝。

    Args:
        parent: `session-auth`目录的描述符。

    Raises:
        KernelError: `publication_key_unavailable`，两个名字不是同一个私有文件，或链接数不是 2。
    """
    if not _exists(parent, "key.v1.pending"):
        return
    key = os.stat("key.v1", dir_fd=parent, follow_symlinks=False)
    pending = os.stat("key.v1.pending", dir_fd=parent, follow_symlinks=False)
    _private(key, links=2)
    _private(pending, links=2)
    if _identity(key) != _identity(pending):
        raise unavailable()
    os.unlink("key.v1.pending", dir_fd=parent)
    os.fsync(parent)


def _publish(root: int, parent: int, fault: Callable[[str], None]) -> None:
    """首次创建密钥并发布为`key.v1`。

    状态目录里已有Session库却没有密钥时拒绝：不为旧库生成新的身份。候选先写入
    `key.v1.pending`并落盘（上次中断留下的候选校验后沿用），再用硬链接发布，最后删除候选名。
    硬链接在目标已存在时失败，所以不会覆盖已有的密钥。

    Args:
        root: 状态目录的描述符，用来检查是否已有Session库。
        parent: `session-auth`目录的描述符。
        fault: 故障注入钩子；依次以`key.after_pending`、`key.after_publish`调用。

    Raises:
        KernelError: `publication_key_unavailable`，已有Session库却没有密钥、候选文件不合法，
            或写入不完整。
        OSError: 创建、写入或链接失败。
    """
    if any(_exists(root, name) for name in ("sessions.db", "sessions.db-wal", "sessions.db-shm")):
        raise unavailable()
    if _exists(parent, "key.v1.pending"):
        _read(parent, "key.v1.pending")
    else:
        body = POSIX_MAGIC + create_payload()
        descriptor = os.open(
            "key.v1.pending", os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=parent
        )
        try:
            _private(os.fstat(descriptor))
            _private_acl(descriptor)
            view = memoryview(body)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise unavailable()
                view = view[written:]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(parent)
    fault("key.after_pending")
    # 硬链接发布不覆盖任何既有Key；退出留下同inode双名字可在锁内结算。
    os.link("key.v1.pending", "key.v1", src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
    os.fsync(parent)
    fault("key.after_publish")
    _settle_published(parent)


def _load_locked(root: int, parent: int, fault: Callable[[str], None]) -> bytes:
    """持有`.lock`独占锁期间读取密钥，必要时先创建或完成上次未结束的发布；返回载荷原文。

    锁是非阻塞的：另一个进程持有时立即以`BlockingIOError`失败，由`load_posix_key`转成
    `publication_key_busy`。

    Args:
        root: 状态目录的描述符。
        parent: `session-auth`目录的描述符。
        fault: 故障注入钩子；返回前以`key.before_return`调用。

    Returns:
        去掉`POSIX_MAGIC`后的载荷原文。

    Raises:
        BlockingIOError: 另一个进程正持有`.lock`。
        KernelError: `publication_key_unavailable`，锁文件、候选或密钥文件不合法。
    """
    descriptor = _open_file(parent, ".lock", create=True)
    try:
        acquire_exclusive_file_lock(descriptor)
        if _exists(parent, "key.v1"):
            _settle_published(parent)
        else:
            _publish(root, parent, fault)
        body = _read(parent, "key.v1")
        fault("key.before_return")
        return body[len(POSIX_MAGIC) :]
    finally:
        os.close(descriptor)


def load_posix_key(path: Path, fault: Callable[[str], None]) -> bytes:
    """全部操作锚定私有目录FD；危险权限不静默chmod修复。

    读取（必要时首次创建）`path/session-auth/key.v1`里的密钥载荷。状态目录、`session-auth`
    与密钥文件都必须属于当前用户且权限恰为0700/0600（macOS上还不能带扩展ACL）；读取前后
    各核对一次，期间目录被替换或权限变化都会拒绝。

    Args:
        path: 产品状态目录，必须已存在。
        fault: 故障注入钩子，仅测试使用。

    Returns:
        载荷原文（不可变`bytes`），交给`decode_payload`解析。

    Raises:
        KernelError: `publication_key_busy`，另一个进程正持有初始化锁；其余任何失败都是
            `publication_key_unavailable`。
    """
    root = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _FLAGS)
    parent: int | None = None  # `session-auth`目录的描述符；打开之前为None
    try:
        root_info = os.fstat(root)
        _private(root_info, directory=True)
        _private_acl(root)
        if _directory_identity(root_info) != _directory_identity(path.lstat()):
            raise unavailable()
        if not _exists(root, "session-auth"):
            os.mkdir("session-auth", 0o700, dir_fd=root)
            os.fsync(root)
        parent = os.open("session-auth", os.O_RDONLY | os.O_DIRECTORY | _FLAGS, dir_fd=root)
        parent_info = os.fstat(parent)
        _private(parent_info, directory=True)
        _private_acl(parent)
        body = _load_locked(root, parent, fault)
        # 已读取Key仍不能越过期间发生的目录权限或ACL变化。
        _private(os.fstat(root), directory=True)
        _private_acl(root)
        _private(os.fstat(parent), directory=True)
        _private_acl(parent)
        current = os.stat("session-auth", dir_fd=root, follow_symlinks=False)
        if _directory_identity(parent_info) != _directory_identity(current) or (
            _directory_identity(root_info) != _directory_identity(path.lstat())
        ):
            raise unavailable()
        return body
    except BlockingIOError:
        raise KernelError("publication_key_busy", "Session密钥初始化正在进行") from None
    except OSError:
        raise unavailable() from None
    finally:
        if parent is not None:
            os.close(parent)
        os.close(root)
