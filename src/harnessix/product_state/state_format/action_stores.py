"""Action相关Store的旧格式判定：Action审计库、执行计划库、Workspace事务库与Process租约库。

每个Store有一张元数据表记下存储版本。当前版本会按需把版本前移（例如事务库保存第一条带父目录历史的
记录时从"2"升到"3"），这些都是当前格式；下表只列已经停写的旧版本与旧记录形状（ADR 0200，变更设计
`docs/changes/beta-drops-old-data-compatibility.md`列出每一项的停写提交）：

- `action-audit.db`：存储版本"1"（没有Owner代次与Operation表）；
- `execution-plans.db`：`spec_version`为`harnessix.execution-plan/v1`的计划；
- `workspace-transactions/transactions.db`：存储版本"1"；整条内联的第1版记录；`stored-record/v2`壳；
  装着领域第3版记录的`stored-record/v4`壳；
- `process-owner/process-leases.db`：存储版本"1"。

比当前更新的版本不在这里判定，Store打开时以各自的`*_store_version`错误拒绝。
记录形状的检查对每行做一次JSON字段提取，不经过pydantic解析；耗时随记录数线性增长，但远小于启动恢复
扫描对同样这些记录的完整解析。
"""

from __future__ import annotations

import sqlite3
from typing import Final

# 执行计划第1版的`spec_version`；首个公开版本之前停写。
_EXECUTION_PLAN_V1: Final = "harnessix.execution-plan/v1"
# Workspace事务账本行里整条内联的第1版领域记录的`spec_version`。
_INLINE_TRANSACTION_RECORD_V1: Final = "harnessix.workspace-transaction-record/v1"
# 装领域第1版记录的第2版物理壳。
_STORED_RECORD_V2: Final = "harnessix.workspace-stored-record/v2"
# 第4版物理壳；装领域第4版时是当前格式，装领域第3版（`_TRANSACTION_RECORD_V3`）时是旧格式。
_STORED_RECORD_V4: Final = "harnessix.workspace-stored-record/v4"
# 领域第3版事务记录：只由第1版规划器在遇到非 0644/0755 权限时产生，产品从未写过。
_TRANSACTION_RECORD_V3: Final = "harnessix.workspace-transaction-record/v3"
# 判断一行事务账本是否为旧形状的SQL条件；`payload`是行里的JSON文本。
_OLD_TRANSACTION_PAYLOAD: Final = (
    "json_extract(payload, '$.spec_version') IN (?, ?) "
    "OR (json_extract(payload, '$.spec_version') = ? "
    "AND json_extract(payload, '$.domain_spec_version') = ?)"
)
# 与`_OLD_TRANSACTION_PAYLOAD`的四个占位符依次对应的参数。
_OLD_TRANSACTION_PARAMETERS: Final = (
    _INLINE_TRANSACTION_RECORD_V1,
    _STORED_RECORD_V2,
    _STORED_RECORD_V4,
    _TRANSACTION_RECORD_V3,
)


def old_action_audit_format(database: sqlite3.Connection) -> str | None:
    """判断`action-audit.db`是否由旧版本写成：存储版本为"1"。

    Args:
        database: 只读连接。

    Returns:
        判定依据；是当前格式、比当前更新或没有元数据表时为None。

    Raises:
        sqlite3.Error: 查询失败，由调用方当作“无法断定”处理。
    """
    if _schema_version(database, "action_audit_metadata") == "1":
        return "Action审计库的存储版本是 1"
    return None


def old_execution_plan_format(database: sqlite3.Connection) -> str | None:
    """判断`execution-plans.db`是否由旧版本写成：含有第1版执行计划。

    Args:
        database: 只读连接。

    Returns:
        判定依据；没有第1版计划，或库里没有计划表时为None。

    Raises:
        sqlite3.Error: 查询失败，由调用方当作“无法断定”处理。
    """
    if not _has_table(database, "execution_plans"):
        return None
    row = database.execute(
        "SELECT 1 FROM execution_plans WHERE json_extract(payload, '$.spec_version') = ? LIMIT 1",
        (_EXECUTION_PLAN_V1,),
    ).fetchone()
    return None if row is None else "含有第 1 版执行计划"


def old_workspace_transaction_version(database: sqlite3.Connection) -> str | None:
    """判断Workspace事务库的存储版本是否为旧版本"1"。

    Args:
        database: 只读连接。

    Returns:
        判定依据；是当前格式、比当前更新或没有元数据表时为None。

    Raises:
        sqlite3.Error: 查询失败，由调用方当作“无法断定”处理。
    """
    if _schema_version(database, "delivery_metadata") == "1":
        return "Workspace事务库的存储版本是 1"
    return None


def old_workspace_transaction_records(database: sqlite3.Connection) -> str | None:
    """判断Workspace事务库里是否有旧形状的记录。

    依次检查`workspace_transactions`（每笔事务的当前记录）与`workspace_transaction_events`（每次状态
    迁移的记录），两张表的行用同一种编码。

    Args:
        database: 只读连接。

    Returns:
        判定依据；没有旧形状的行，或库里没有这两张表时为None。

    Raises:
        sqlite3.Error: 查询失败，由调用方当作“无法断定”处理。
    """
    for table in ("workspace_transactions", "workspace_transaction_events"):
        if not _has_table(database, table):
            continue
        row = database.execute(
            f"SELECT 1 FROM {table} WHERE {_OLD_TRANSACTION_PAYLOAD} LIMIT 1",
            _OLD_TRANSACTION_PARAMETERS,
        ).fetchone()
        if row is not None:
            return "含有旧形状的Workspace事务记录"
    return None


def old_process_lease_format(database: sqlite3.Connection) -> str | None:
    """判断`process-owner/process-leases.db`是否由旧版本写成：存储版本为"1"。

    Args:
        database: 只读连接。

    Returns:
        判定依据；是当前格式、比当前更新或没有元数据表时为None。

    Raises:
        sqlite3.Error: 查询失败，由调用方当作“无法断定”处理。
    """
    if _schema_version(database, "process_store_metadata") == "1":
        return "Process租约库的存储版本是 1"
    return None


def _schema_version(database: sqlite3.Connection, metadata_table: str) -> str | None:
    """读出元数据表里记录的存储版本。

    Args:
        database: 只读连接。
        metadata_table: 元数据表名，由本模块的常量给出，不来自用户输入。

    Returns:
        `schema_version`键的值；表不存在或没有这一行时为None。
    """
    if not _has_table(database, metadata_table):
        return None
    row = database.execute(
        f"SELECT value FROM {metadata_table} WHERE key = 'schema_version'"
    ).fetchone()
    return None if row is None else str(row[0])


def _has_table(database: sqlite3.Connection, table: str) -> bool:
    """判断库里是否有名为`table`的表。

    Args:
        database: 只读连接。
        table: 表名。

    Returns:
        有这张表时为True。
    """
    row = database.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    return row is not None
