"""一个工作区的状态目录同一时间只能由一个进程使用。"""

import hashlib
import os
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.private_directory import make_private_directories


def owner_lock_path(state_root: Path) -> Path:
    """得出锁文件的位置。它在状态目录之外，因此整个目录可以被替换或删除。

    Args:
        state_root: 状态目录。

    Returns:
        锁文件。
    """
    # 有的文件系统不区分大小写，同一目录的不同写法必须得到同一个锁。
    name = unicodedata.normalize("NFC", state_root.name).casefold()
    digest = hashlib.sha256(os.fsencode(name)).hexdigest()
    return state_root.parent / f".harnessix-state-owner-{digest}" / ".lock"


def pending_restore_path(state_root: Path) -> Path:
    """得出未完成的恢复的记录位置。

    Args:
        state_root: 状态目录。

    Returns:
        记录文件。它存在时，状态目录可能只替换了一半。
    """
    return owner_lock_path(state_root).parent / "restore-active.json"


@contextmanager
def product_state_owner(state_directory: Path) -> Iterator[Path]:
    """独占状态目录，不存在时创建。锁随进程退出自动释放。

    Args:
        state_directory: 状态目录。

    Yields:
        解析后的状态目录，只有当前用户能访问。

    Raises:
        KernelError: 其他进程正在使用，目录不可用，或上一次恢复没有完成。
    """
    with state_lock(state_directory) as root:
        if pending_restore_path(root).exists():
            raise KernelError(
                "product_state_restore_pending",
                "上一次恢复没有完成，请先用 harnessix state recover 继续或回退",
            )
        with _access_errors():
            _require_private(root)
        yield root


@contextmanager
def state_lock(state_directory: Path) -> Iterator[Path]:
    """只取得锁，不创建状态目录，也不检查恢复是否完成。

    Args:
        state_directory: 状态目录，可以不存在。

    Yields:
        解析后的状态目录。

    Raises:
        KernelError: 其他进程正在使用，状态目录是符号链接，或不能创建锁。
    """
    with _access_errors():
        if state_directory.is_symlink() or state_directory.is_junction():
            raise PermissionError(state_directory)
        root = state_directory.resolve()
        lock = owner_lock_path(root)
        _require_private(lock.parent)
        descriptor = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            acquire_exclusive_file_lock(descriptor)
        except BlockingIOError:
            raise KernelError("product_state_busy", "产品状态已有活跃宿主") from None
        yield root
    finally:
        os.close(descriptor)


@contextmanager
def _access_errors() -> Iterator[None]:
    """把文件错误转换成产品的错误。

    Yields:
        没有值，在其中访问状态目录。

    Raises:
        KernelError: 目录不能创建，或对其他用户开放。
    """
    try:
        yield
    except OSError:
        raise KernelError("product_state_invalid", "产品状态目录权限或身份无效") from None


def _require_private(path: Path) -> None:
    """要求目录只有当前用户能访问，不存在时创建。

    Args:
        path: 目录。

    Raises:
        PermissionError: 目录属于其他用户，或对其他用户开放。
    """
    make_private_directories(path)
    info = path.lstat()
    if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise PermissionError(path)
