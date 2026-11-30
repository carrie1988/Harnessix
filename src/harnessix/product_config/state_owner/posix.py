"""POSIX全状态锁端口：复用私有Key文件校验，根外目录FD绑定不随Root替换漂移。"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from harnessix.product_config.session_key.posix import (
    _directory_identity,
    _identity,
    _open_file,
    _private,
    _private_acl,
)

# 打开目录的标志：只读、必须是目录、不跟随符号链接（末段是链接时打开失败）、子进程不继承。
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _trusted_parent(descriptor: int) -> None:
    """要求状态目录的父目录属于当前用户，组与其他人不可写，macOS上不带扩展ACL。

    父目录可写的其他用户能把状态目录或锚点换成自己的对象，所以父目录必须受信。

    Args:
        descriptor: 父目录的描述符。

    Raises:
        OSError: 不是目录、属主不是当前用户，或权限位含组写或其他人写（`0o022`）。
        KernelError: 带扩展ACL（`publication_key_unavailable`，由`_private_acl`抛出）。
    """
    info = os.fstat(descriptor)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError
    _private_acl(descriptor)


@contextmanager
def open_state_owner(state_root: Path, anchor: Path) -> Iterator[tuple[int, Callable[[], None]]]:
    """保持父目录、私有锚点和单链锁的原FD；ACL或地址漂移固定拒绝。

    创建（如缺失）并打开锚点目录与其中的`.lock`，但不加锁——加锁由调用方完成。

    Args:
        state_root: 规范化的状态目录地址；只使用它的父目录。
        anchor: 锚点目录，必须与`state_root`同一父目录。

    Yields:
        锁文件的描述符，以及一个复核函数：重新核对父目录、锚点与锁文件的权限、ACL，并确认
        三者仍是打开时的同一批对象，不符时抛出`OSError`。退出上下文时关闭全部描述符。
    """
    with ExitStack() as resources:
        # 1. 打开并核对父目录，记下它的身份。
        parent = os.open(state_root.parent, _DIRECTORY_FLAGS)
        resources.callback(os.close, parent)
        _trusted_parent(parent)
        parent_identity = _directory_identity(os.fstat(parent))
        # 2. 在父目录里创建（如缺失）并打开私有锚点目录。
        try:
            os.mkdir(anchor.name, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
        directory = os.open(anchor.name, _DIRECTORY_FLAGS, dir_fd=parent)
        resources.callback(os.close, directory)
        _private(os.fstat(directory), directory=True)
        _private_acl(directory)
        directory_identity = _directory_identity(os.fstat(directory))
        # 3. 在锚点里打开（如缺失则创建）私有锁文件。
        descriptor = _open_file(directory, ".lock", create=True)
        resources.callback(os.close, descriptor)
        os.fsync(directory)

        def checkpoint() -> None:
            """复核父目录、锚点与锁文件的权限与ACL，并确认三者仍是打开时的对象。

            Raises:
                OSError: 权限不符，或某个路径现在指向另一个对象。
                KernelError: 私有性或ACL检查失败（`publication_key_unavailable`）。
            """
            _trusted_parent(parent)
            _private(os.fstat(directory), directory=True)
            _private_acl(directory)
            _private(os.fstat(descriptor))
            _private_acl(descriptor)
            if (
                parent_identity != _directory_identity(state_root.parent.lstat())
                or directory_identity
                != _directory_identity(os.stat(anchor.name, dir_fd=parent, follow_symlinks=False))
                or _identity(os.fstat(descriptor))
                != _identity(os.stat(".lock", dir_fd=directory, follow_symlinks=False))
            ):
                raise OSError

        # 4. 交出前先复核一次。
        checkpoint()
        yield descriptor, checkpoint
