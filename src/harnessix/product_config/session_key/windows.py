"""Windows用户DPAPI与原生文件身份生命周期；旧库无Key不生成替代身份。"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.file_lock import acquire_exclusive_file_lock
from harnessix.product_config.session_key.codec import (
    WINDOWS_MAGIC,
    create_payload,
    decode_payload,
    unavailable,
)
from harnessix.product_config.session_key.dpapi import transform
from harnessix.product_config.session_key.windows_files import WindowsKeyFiles
from harnessix.workspace.windows import WindowsWorkspaceRoot


def _exists(path: Path) -> bool:
    """判断路径上是否有目录项（不跟随符号链接）。

    Args:
        path: 要检查的路径。

    Returns:
        目录项存在（包括悬空的符号链接）时为真。
    """
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _decode(body: bytes) -> bytes:
    """核对Windows密钥文件的封装并解除DPAPI保护，返回载荷原文。

    返回前先试解析一次载荷（解析出的副本随即清零），保证交出的一定是合法载荷。

    文件格式：`WINDOWS_MAGIC`（5 字节）+ 4 字节小端长度 + 经DPAPI保护的载荷；长度必须等于
    文件总长减 9。

    Args:
        body: 密钥文件的全部字节。

    Returns:
        解除保护后的载荷原文。

    Raises:
        KernelError: `publication_key_unavailable`，魔数或长度不符、解除保护失败或载荷格式错误。
    """
    if (
        not body.startswith(WINDOWS_MAGIC)
        or len(body) < 10
        or int.from_bytes(body[5:9], "little") != len(body) - 9
    ):
        raise unavailable()
    payload = transform(body[9:], unprotect=True)
    decode_payload(payload).close()
    return payload


def _load_locked(files: WindowsKeyFiles, root: Path, fault: Callable[[str], None]) -> bytes:
    """持有`.lock`独占锁期间读取密钥，必要时先创建它或完成上次未结束的发布。

    没有`key.v1`时：目录里已有Session库则拒绝（不为旧库生成新的身份）；否则沿用上次留下的
    `key.v1.pending`或新写一个，再以不可覆盖的改名发布为`key.v1`。`key.v1`与候选并存不是
    本流程能产生的状态，不自动删除，直接拒绝。

    Args:
        files: 严格的密钥文件端口。
        root: 产品状态目录。
        fault: 故障注入钩子；依次以`key.after_pending`、`key.after_publish`、
            `key.before_return`调用。

    Returns:
        载荷原文。

    Raises:
        BlockingIOError: 另一个进程正持有`.lock`。
        KernelError: `publication_key_unavailable`，已有Session库却没有密钥、`key.v1`与候选并存，
            或文件内容不合法。
    """
    folder = root / "session-auth"
    key, pending = folder / "key.v1", folder / "key.v1.pending"
    descriptor = files.lock(folder / ".lock")
    try:
        acquire_exclusive_file_lock(descriptor)
        if not _exists(key):
            if any(
                _exists(root / name)
                for name in ("sessions.db", "sessions.db-wal", "sessions.db-shm")
            ):
                raise unavailable()
            if _exists(pending):
                _decode(files.read(pending))
            else:
                sealed = transform(create_payload(), unprotect=False)
                files.write_new(pending, WINDOWS_MAGIC + len(sealed).to_bytes(4, "little") + sealed)
            fault("key.after_pending")
            files.publish(pending, key)
            fault("key.after_publish")
        elif _exists(pending):
            # 成功重命名后原候选应不存在，陌生并存文件不自动删除。
            raise unavailable()
        payload = _decode(files.read(key))
        fault("key.before_return")
        return payload
    finally:
        os.close(descriptor)


def load_windows_key(path: Path, fault: Callable[[str], None]) -> bytes:
    """复用逐段句柄链；私有子目录不接受继承、其他Owner或扩张ACL。

    读取（必要时首次创建）`path`下`session-auth/key.v1`里的密钥载荷。UNC路径不受支持。

    Args:
        path: 产品状态目录。
        fault: 故障注入钩子，仅测试使用。

    Returns:
        载荷原文（不可变`bytes`），交给`decode_payload`解析。

    Raises:
        KernelError: `publication_key_busy`，另一个进程正持有初始化锁；其余任何失败都是
            `publication_key_unavailable`。
    """
    if os.name != "nt" or str(path).startswith("\\\\"):
        raise unavailable()
    root, files = None, None
    handles: list[int] = []  # 状态目录到`session-auth`的原生句柄链，退出时关闭
    private: int | None = None  # `session-auth`目录句柄，用于返回前复核安全描述符
    try:
        root = WindowsWorkspaceRoot(path)
        files = WindowsKeyFiles(root)
        folder = path / "session-auth"
        files.create_directory(folder)
        handles, _ = root._open_chain("session-auth", data=False)
        private = files.open(folder, directory=True)
        payload = _load_locked(files, path, fault)
        files.security.verify(private)
        return payload
    except BlockingIOError:
        raise KernelError("publication_key_busy", "Session密钥初始化正在进行") from None
    except KernelError as error:
        if error.code in {"publication_key_unavailable", "publication_key_busy"}:
            raise
        raise unavailable() from None
    except OSError:
        raise unavailable() from None
    finally:
        if files is not None:
            if private is not None:
                files.kernel.CloseHandle(private)
            files.close()
        if root is not None:
            root._close_all(handles)
            root.close()
