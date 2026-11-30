"""Workspace数据库的格式准入与存储版本提升；不编解码或重写领域记录。"""

from __future__ import annotations

import sqlite3

from harnessix.domain.errors import KernelError

# 存储版本。新库是"2"；保存第一条带父目录历史的记录时升到"3"，保存第一条保留权限代际的记录时
# 升到"4"。版本只升不降：只认识较低版本的程序打开这样的库时拒绝，而不是误读新记录。
_SCHEMA_VERSION = "2"
# 本程序能打开的存储版本："2"～"4"，含义见上。0.10.0b1之前的"1"不再接受，打开时以
# `delivery_store_version`拒绝（ADR 0200）。
SUPPORTED_SCHEMA_VERSIONS = frozenset({_SCHEMA_VERSION, "3", "4"})


def initialize_workspace_store(database: sqlite3.Connection) -> None:
    """初始化存储版本为"2"的新库，或核对已有库的版本；不重写任何已有记录。

    流程：
    1. 建元数据表（已存在则保留）。
    2. 没有版本行时写入"2"；版本不在`SUPPORTED_SCHEMA_VERSIONS`里时拒绝，此时还没有建业务表。
    3. 建两张业务表与状态索引（已存在则保留）：`workspace_transactions`每笔事务一行当前记录，
       `request_id`唯一；`workspace_transaction_events`以`(transaction_id, sequence)`为主键，
       外键指向当前记录。

    Args:
        database: 可写的私有连接，处于自动提交模式。

    Raises:
        KernelError: `delivery_store_version`，存储版本不受支持。
        sqlite3.Error: 建表失败。
    """
    database.execute(
        "CREATE TABLE IF NOT EXISTS delivery_metadata "
        "(key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT"
    )
    row = database.execute(
        "SELECT value FROM delivery_metadata WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        database.execute(
            "INSERT INTO delivery_metadata VALUES ('schema_version', ?)",
            (_SCHEMA_VERSION,),
        )
    elif row[0] not in SUPPORTED_SCHEMA_VERSIONS:
        raise KernelError("delivery_store_version", "Workspace事务存储版本不受支持")
    database.executescript(
        """
        CREATE TABLE IF NOT EXISTS workspace_transactions (
            transaction_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL UNIQUE,
            plan_fingerprint TEXT NOT NULL,
            state TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            payload TEXT NOT NULL
        ) STRICT;
        CREATE INDEX IF NOT EXISTS workspace_transactions_state
            ON workspace_transactions(state);
        CREATE TABLE IF NOT EXISTS workspace_transaction_events (
            transaction_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            state TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY(transaction_id, sequence),
            FOREIGN KEY(transaction_id) REFERENCES workspace_transactions(transaction_id)
        ) STRICT;
        """
    )


def check_workspace_store_schema(database: sqlite3.Connection) -> None:
    """只读打开也验证版本，不能等待载入首条记录才发现未知数据库。

    Args:
        database: 只读或可写连接。

    Raises:
        KernelError: `delivery_store_version`，没有元数据表、没有版本行或版本不受支持。
    """
    try:
        row = database.execute(
            "SELECT value FROM delivery_metadata WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.Error:
        raise KernelError("delivery_store_version", "Workspace事务存储版本不受支持") from None
    if row is None or row[0] not in SUPPORTED_SCHEMA_VERSIONS:
        raise KernelError("delivery_store_version", "Workspace事务存储版本不受支持")


def admit_workspace_record_v2(database: sqlite3.Connection) -> None:
    """仅在原业务 SQL 事务内提升至 Schema3；失败随当前记录和事件一起回滚。

    版本已是"3"或"4"时不变。

    Args:
        database: 处于业务事务中的可写连接。

    Raises:
        RuntimeError: 连接不在事务中（编程错误）。
        KernelError: `delivery_store_version`，当前版本不受支持。
    """
    if not database.in_transaction:
        raise RuntimeError("Workspace领域v2准入必须位于原业务事务内")
    check_workspace_store_schema(database)
    database.execute(
        "UPDATE delivery_metadata SET value='3' WHERE key='schema_version' AND value = '2'"
    )


def admit_workspace_record_preserved_modes(database: sqlite3.Connection) -> None:
    """保留权限代际（ADR 0068第2版）仅在原业务SQL事务内提升至Schema4。

    只认识Schema2～3的程序打开含新代际记录的账本时失败关闭，不会把0664等权限误读为0644。
    版本已是"4"时不变。

    Args:
        database: 处于业务事务中的可写连接。

    Raises:
        RuntimeError: 连接不在事务中（编程错误）。
        KernelError: `delivery_store_version`，当前版本不受支持。
    """
    if not database.in_transaction:
        raise RuntimeError("Workspace保留权限代际准入必须位于原业务事务内")
    check_workspace_store_schema(database)
    database.execute(
        "UPDATE delivery_metadata SET value='4' WHERE key='schema_version' AND value IN ('2', '3')"
    )
