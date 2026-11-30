"""Eval执行器共用的私有目录与单写者文件锁。"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.domain.file_lock import acquire_exclusive_file_lock


def ensure_private_directory(path: Path, *, error_code: str, label: str) -> None:
    """创建或验证0700目录，拒绝符号链接和权限漂移。

    目录不存在时连同缺失的父目录一起创建（本目录以 0700 创建）；已存在时只核对，不修改权限。

    Args:
        path: 要创建或核对的目录。
        error_code: 失败时`KernelError`使用的错误码，由调用方按用途指定。
        label: 写进错误消息的目录名称，例如“Suite私有运行目录”。

    Raises:
        KernelError: 路径是符号链接、无法创建、不是目录或权限位不是恰好 0700 时抛出，错误码为
            `error_code`，消息为“<label>缺失、权限错误或不安全”。
    """

    try:
        if path.is_symlink():
            raise OSError
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError
    except OSError:
        raise KernelError(error_code, f"{label}缺失、权限错误或不安全") from None


def path_present(path: Path) -> bool:
    """判断路径上是否已有任何文件系统对象，悬空符号链接也算存在。

    同时识别普通路径和悬空符号链接，供“已存在则核对、不存在则写入”的分支使用，防止把悬空链接当成
    不存在而写穿到链接目标。

    Args:
        path: 要检查的路径。

    Returns:
        路径存在或是符号链接（包括目标不存在的链接）时返回真，否则返回假。
    """

    return path.exists() or path.is_symlink()


@contextmanager
def exclusive_execution_lock(
    root: Path,
    filename: str,
    *,
    busy_code: str,
    invalid_code: str,
    label: str,
) -> Iterator[None]:
    """以0600普通文件取得跨平台非阻塞独占锁。

    保证同一目录同时只有一个执行宿主：锁文件不存在时以 0600 创建；打开时不跟随符号链接；锁在
    POSIX 与 Windows 上都以非阻塞方式获取，已被占用时立即失败而不等待。锁随描述符关闭而释放，
    即在`with`块结束或抛出异常时释放；宿主进程退出时操作系统也会释放它。

    Args:
        root: 被保护的目录，锁文件放在其中。
        filename: 锁文件名，例如`.suite.lock`。
        busy_code: 锁已被其他宿主持有时的错误码。
        invalid_code: 锁文件不可用时的错误码。
        label: 写进错误消息的执行者名称，例如“Suite”。

    Yields:
        `None`；持有锁期间执行`with`块。

    Raises:
        KernelError: 锁已被占用时错误码为`busy_code`，消息“<label>已有活跃执行宿主”；锁文件是符号
            链接、不是普通文件、权限不是恰好 0600 或无法打开时错误码为`invalid_code`，消息
            “<label>执行锁不可用”。`with`块内抛出的`OSError`同样被转换为`invalid_code`。
    """

    descriptor: int | None = None
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        lock_path = root / filename
        if lock_path.is_symlink():
            raise OSError
        descriptor = os.open(lock_path, flags, 0o600)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise OSError
        try:
            acquire_exclusive_file_lock(descriptor)
        except BlockingIOError:
            raise KernelError(busy_code, f"{label}已有活跃执行宿主") from None
        yield
    except KernelError:
        raise
    except OSError:
        raise KernelError(invalid_code, f"{label}执行锁不可用") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
