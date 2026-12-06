"""本机SQLite状态库的连接入口：等锁时间、日志模式、落盘级别和文件权限在这里统一。

各Store只在这里取得同步连接，自己负责表结构与查询。集中的原因是一致性：连接设置曾在每个Store里
各写一份，改动其中一份（例如等锁时间）时其余的不会跟着变。

本模块不负责：表结构迁移、事务边界、行与领域对象的转换，也不负责`sessions.db`的异步连接
（见`session/sqlite.py`）；后者只从这里取共用的等锁上限。
"""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Collection
from pathlib import Path
from typing import Final

from harnessix.domain.errors import KernelError

# 另一个连接持有写锁时，本连接最多等这么久再报“数据库忙”。
STORE_LOCK_WAIT_SECONDS: Final = 5.0
# sessions.db由Session Store与协议命令账本共用，每次操作各开一个连接；磁盘繁忙时一次提交可以拖到
# 十几秒，所以这个库上的连接等得更久（ADR 0183）。两处都从这里取值，保证同库的连接等锁上限相同。
SESSION_LOCK_WAIT_MILLISECONDS = 60_000

# 元数据表名允许的形状：小写字母开头，只含小写字母、数字与下划线。表名要拼进SQL语句，
# 这项检查防止拼接出注入的SQL。
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_]*")


def readonly_database(path: Path) -> sqlite3.Connection:
    """以只读方式打开一个已有的状态库；不创建数据库、不迁移、不补写任何内容。

    `mode=ro`与`query_only`同时生效，领域Writer的写入在两层都被拒绝；读取仍能看到WAL里已提交的
    内容。等锁只等0.1秒：只读核对不应阻塞在别人的提交后面。

    Args:
        path: 数据库文件路径，必须已经存在。

    Returns:
        已设置好的只读连接，由调用方关闭。

    Raises:
        sqlite3.Error: 文件不存在或无法打开；失败时连接已关闭。
    """
    database = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        database.execute("PRAGMA query_only = ON")
        database.execute("PRAGMA foreign_keys = ON")
        return database
    except BaseException:
        database.close()
        raise


def inspection_database(path: Path) -> sqlite3.Connection:
    """以只读方式打开一个已有的状态库供预检读取，尽量不在状态目录里留下任何新文件。

    `readonly_database`打开WAL模式的库时，SQLite会在库旁创建`-wal`与`-shm`两个辅助文件，关闭后也
    不删除。预检要保证用户的状态目录原样不动，所以按库旁是否已有辅助文件选择打开方式：

    1. 库旁没有`-wal`也没有`-shm`：没有进程正以WAL模式打开这个库，库文件本身就是全部已提交的内容；
       加`immutable=1`打开，SQLite不加锁、不创建任何辅助文件。
    2. 库旁已有其中之一：可能有进程正在使用这个库，或上次退出时留下了未合并的WAL；用`mode=ro`
       打开，读取能看到WAL里已提交的内容，SQLite可能更新已有的`-shm`共享内存索引，库文件与`-wal`
       的内容不变。

    两种方式下`query_only`都开启，任何写入都被拒绝。等锁只等 0.1 秒。

    Args:
        path: 数据库文件路径，必须已经存在。

    Returns:
        已设置好的只读连接，由调用方关闭。

    Raises:
        sqlite3.Error: 文件不存在或无法打开；失败时连接已关闭。
    """
    absolute = path.absolute()
    has_side_files = any(
        absolute.with_name(absolute.name + suffix).exists() for suffix in ("-wal", "-shm")
    )
    options = "?mode=ro" if has_side_files else "?mode=ro&immutable=1"
    database = sqlite3.connect(absolute.as_uri() + options, uri=True, timeout=0.1)
    try:
        database.execute("PRAGMA query_only = ON")
        return database
    except BaseException:
        database.close()
        raise


def open_private_database(path: Path, *, foreign_keys: bool = True) -> sqlite3.Connection:
    """以读写方式打开（必要时创建）一个私有状态库，并应用全部Store共用的连接设置。

    设置依次为：自动提交模式（事务由Store显式`BEGIN`）、等锁上限`STORE_LOCK_WAIT_SECONDS`、
    外键约束、WAL日志、`synchronous=FULL`（提交返回即已落盘）；POSIX上把文件权限收为0600。

    Args:
        path: 数据库文件路径；父目录须已存在且权限已由调用方收紧。
        foreign_keys: 是否开启外键约束。没有外键的库可以关闭，其余保持默认。

    Returns:
        已设置好的连接，由调用方关闭。

    Raises:
        sqlite3.Error: 打开或设置失败。
        OSError: 无法收紧文件权限。
        任一失败时连接已关闭，不留下打开的句柄。
    """
    database = sqlite3.connect(path, isolation_level=None, timeout=STORE_LOCK_WAIT_SECONDS)
    try:
        database.execute(f"PRAGMA busy_timeout = {int(STORE_LOCK_WAIT_SECONDS * 1000)}")
        if foreign_keys:
            database.execute("PRAGMA foreign_keys = ON")
        database.execute("PRAGMA journal_mode = WAL")
        database.execute("PRAGMA synchronous = FULL")
        if os.name == "posix":
            path.chmod(0o600)
        return database
    except BaseException:
        database.close()
        raise


def prepare_private_parent(path: Path) -> None:
    """创建数据库文件的父目录；POSIX上把它的权限收为0700。

    只做创建与收紧，不核对目录的所有者或是否为符号链接；需要这些核对的Store使用各自更严格的准备步骤。

    Args:
        path: 数据库文件路径；创建的是它的父目录（含缺失的上级目录），已存在时只收紧权限。

    Raises:
        OSError: 无法创建目录或修改权限时抛出。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        path.parent.chmod(0o700)


def ensure_schema_version(
    database: sqlite3.Connection,
    *,
    metadata_table: str,
    current: str,
    accepted: Collection[str] = (),
    mismatch: KernelError,
) -> str | None:
    """建立Store的元数据表并核对存储版本。

    新库写入`current`；已有的库其版本必须是`current`或`accepted`之一，否则拒绝打开——
    不认识的版本可能来自更新的程序，继续读写会破坏数据。

    Args:
        database: 读写连接。
        metadata_table: 元数据表名，只允许小写字母、数字和下划线。
        current: 本程序写入新库的版本。
        accepted: 除`current`外仍然可以打开的旧版本。
        mismatch: 版本不被接受时抛出的错误。

    Returns:
        库里原有的版本；新库返回`None`。

    Raises:
        KernelError: 即`mismatch`，版本不被接受。
        ValueError: `metadata_table`不是合法标识符。
    """
    if _IDENTIFIER.fullmatch(metadata_table) is None:
        raise ValueError("元数据表名不合法")
    database.execute(
        f"CREATE TABLE IF NOT EXISTS {metadata_table} "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT"
    )
    row = database.execute(
        f"SELECT value FROM {metadata_table} WHERE key = 'schema_version'"
    ).fetchone()
    if row is None:
        database.execute(f"INSERT INTO {metadata_table} VALUES ('schema_version', ?)", (current,))
        return None
    if row[0] != current and row[0] not in accepted:
        raise mismatch
    return str(row[0])
