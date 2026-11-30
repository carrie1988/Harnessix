"""原 Workspace CAS 的完整文件 IO；由 Store 先验证摘要、写权限和固定私有路径。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable
from pathlib import Path

from harnessix.delivery.contracts import MAX_TRANSACTION_FILE_BYTES
from harnessix.domain.errors import KernelError

# 每次`os.read`最多读取的字节数（64 KiB）。
_READ_CHUNK_BYTES = 65_536


def read_blob_body(path: Path, digest: str) -> bytes:
    """完整回读原私有普通文件并核对 SHA；调用者已验证固定摘要地址。

    流程：以`O_NOFOLLOW`打开（符号链接打开失败）；`fstat`确认是私有普通文件（见
    `_require_private_blob_file`）；最多读到上限加1字节；读到的字节数必须等于打开时的大小、
    SHA-256必须等于`digest`。描述符在任何情况下都会关闭。

    Args:
        path: Blob文件路径，即CAS目录下以摘要命名的文件。
        digest: 期望的SHA-256，调用方已确认格式合法。

    Returns:
        Blob的完整正文。

    Raises:
        KernelError: `delivery_blob_corrupt`，文件不存在、是符号链接、不是私有普通文件、
            超过上限、读取期间大小变化或内容与摘要不符（任何`OSError`都归入这一类）。
    """

    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags)
        info = os.fstat(descriptor)
        _require_private_blob_file(info)
        result = _read_at_most_limit(descriptor)
        # 读到的字节数必须等于打开时的文件大小，内容摘要必须等于文件名里的摘要。
        if len(result) != info.st_size or hashlib.sha256(result).hexdigest() != digest:
            raise OSError
        return result
    except OSError:
        raise KernelError("delivery_blob_corrupt", "Workspace事务Blob损坏或缺失") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _require_private_blob_file(info: os.stat_result) -> None:
    """要求打开的Blob是大小不超过单文件上限的普通文件；POSIX上还必须属于当前用户、权限是0600。

    Store只以0600权限创建Blob；别的用户放进CAS目录的文件或权限被放宽的文件都不被当作Blob。
    符号链接已由打开时的`O_NOFOLLOW`拒绝。

    Args:
        info: 已打开Blob的`fstat`结果。

    Raises:
        OSError: 任一条件不成立，由调用方转换为`delivery_blob_corrupt`。
    """
    if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= MAX_TRANSACTION_FILE_BYTES:
        raise OSError
    if os.name == "posix" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600):
        raise OSError


def _read_at_most_limit(descriptor: int) -> bytes:
    """读到文件末尾，但总量最多比单文件上限多1字节。

    多读的这1字节让调用方发现文件在打开后变大：读到的字节数会与打开时的大小不等。

    Args:
        descriptor: 已打开的Blob描述符。

    Returns:
        读到的字节，最多`MAX_TRANSACTION_FILE_BYTES + 1`字节。

    Raises:
        OSError: 读取失败。
    """
    body = bytearray()
    while len(body) <= MAX_TRANSACTION_FILE_BYTES:
        chunk = os.read(
            descriptor, min(_READ_CHUNK_BYTES, MAX_TRANSACTION_FILE_BYTES + 1 - len(body))
        )
        if not chunk:
            break
        body.extend(chunk)
    return bytes(body)


def confirm_blob_durable(
    path: Path,
    body: bytes,
    read_body: Callable[[], bytes],
    sync_directory: Callable[[Path], None],
) -> None:
    """确认已有完整正文的文件与原目录耐久；不替换、授权或删除业务对象。

    流程：以读写方式、不跟随符号链接打开文件（Windows的`FlushFileBuffers`需要写权限）；
    确认是普通文件且大小等于`len(body)`；`fsync`文件；同步父目录；最后经`read_body`完整回读，
    必须与`body`相同。不写入任何字节。

    Args:
        path: 要确认的Blob文件路径。
        body: 期望的完整正文。
        read_body: 完整回读该Blob的函数（Store的严格读取，带检查点）。
        sync_directory: 同步目录项的函数，传入`path.parent`。

    Raises:
        KernelError: `delivery_storage_unavailable`，打开、类型或大小不符、刷盘失败，或回读内容
            不同（`OSError`都归入这一类）；`read_body`抛出的非`OSError`异常原样传出。
    """

    descriptor: int | None = None
    try:
        descriptor = os.open(
            path,
            os.O_RDWR
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
        # Windows FlushFileBuffers 需要写权限；路径仍为原固定摘要和私有 CAS。
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size != len(body):
            raise OSError
        os.fsync(descriptor)
        sync_directory(path.parent)
        if read_body() != body:
            raise OSError
    except OSError:
        raise KernelError("delivery_storage_unavailable", "Workspace事务Blob耐久确认失败") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
