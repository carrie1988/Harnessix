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

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _trusted_parent(descriptor: int) -> None:
    """状态目录的父目录必须属于当前用户，组与其他人不可写，macOS上不带扩展ACL。"""
    info = os.fstat(descriptor)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError
    _private_acl(descriptor)


@contextmanager
def open_state_owner(state_root: Path, anchor: Path) -> Iterator[tuple[int, Callable[[], None]]]:
    """保持父目录、私有锚点和单链锁的原FD；ACL或地址漂移固定拒绝。

    创建（如缺失）并打开锚点目录与其中的`.lock`，但不加锁——加锁由调用方完成。

    Yields:
        锁文件的描述符，以及一个复核函数：重新核对父目录、锚点与锁文件的权限、ACL，并确认
        三者仍是打开时的同一批对象，不符时抛出`OSError`。退出上下文时关闭全部描述符。
    """
    with ExitStack() as resources:
        parent = os.open(state_root.parent, _DIRECTORY_FLAGS)
        resources.callback(os.close, parent)
        _trusted_parent(parent)
        parent_identity = _directory_identity(os.fstat(parent))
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
        descriptor = _open_file(directory, ".lock", create=True)
        resources.callback(os.close, descriptor)
        os.fsync(directory)

        def checkpoint() -> None:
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

        checkpoint()
        yield descriptor, checkpoint
