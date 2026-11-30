"""把SQLite及文件系统故障映射为不泄漏内部细节的稳定Session错误。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from harnessix.domain.errors import KernelError


@contextmanager
def storage_errors() -> Iterator[None]:
    """把驱动与文件系统失败收敛为稳定的`KernelError`，不向上暴露路径、SQL或原始异常文本。

    映射规则：`sqlite3.Error`按扩展错误码的低8位分类——`SQLITE_BUSY`、
    `SQLITE_LOCKED`为`storage_busy`（可重试，提示按原请求ID重试）；`SQLITE_FULL`为`storage_full`；
    `SQLITE_CORRUPT`、`SQLITE_NOTADB`为`database_corrupt`；其余为`storage_unavailable`。
    `OSError`一律为`storage_unavailable`。`KernelError`等其他异常原样穿过。

    Yields:
        无值；只包住一段访问存储的代码。

    Raises:
        KernelError: 上述映射后的错误；原异常不作为`__cause__`保留。
    """
    try:
        yield
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
            failure = KernelError(
                "storage_busy", "Session 存储忙，请按原请求 ID 重试", retryable=True
            )
        elif code == sqlite3.SQLITE_FULL:
            failure = KernelError("storage_full", "Session 存储空间不足")
        elif code in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}:
            failure = KernelError("database_corrupt", "Session 数据库损坏或格式错误")
        else:
            failure = KernelError("storage_unavailable", "Session 存储操作失败")
        raise failure from None
    except OSError:
        raise KernelError("storage_unavailable", "Session 文件系统操作失败") from None
