"""受监督进程：以CAS持久化Process Lease状态转换。

一个SQLite库里有两张表：`process_leases`保存每个进程的当前Lease，`process_lease_events`按序号保存
它经历过的每一份完整快照，只追加。每次迁移在一个`BEGIN IMMEDIATE`事务里把库中的当前记录与调用方
手里的旧Lease逐项比较，完全相同才写入，所以同时推进同一份Lease的两方只有一方成功。

本模块只负责存储和迁移的合法性；由谁推进、依据什么推进见`supervisor.py`。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.processes.supervision_contracts import (
    ProcessLease,
    ProcessLeaseState,
    process_lease_binding,
)
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    prepare_private_parent,
    readonly_database,
)

# 存储版本。库里记录的版本与它不同即拒绝打开，没有迁移路径。
_SCHEMA_VERSION = "2"
# 允许的状态迁移。running→running与stopping→stopping是只更新输出进度的迁移；三个终态没有出边。
_TRANSITIONS: dict[ProcessLeaseState, frozenset[ProcessLeaseState]] = {
    "prepared": frozenset({"starting", "failed", "unknown"}),
    "starting": frozenset({"running", "exited", "failed", "unknown"}),
    "running": frozenset({"running", "stopping", "exited", "unknown"}),
    "stopping": frozenset({"stopping", "exited", "unknown"}),
    "exited": frozenset(),
    "failed": frozenset(),
    "unknown": frozenset(),
}


class SQLiteProcessLeaseStore:
    """以完整快照事件持久化Process Lease；不以数字PID作为恢复权限。

    实例持有一个同步SQLite连接，只在创建它的线程里使用；用完调用`close`，或用作上下文管理器。
    多个实例（包括不同进程里的）可以打开同一个库，写入之间靠事务与CAS比较互斥。
    """

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        """打开Lease库；默认读写，必要时创建库文件、父目录和表。

        Args:
            path: 库文件路径。
            read_only: 为真时以只读方式打开已有的库，不建表，也不核对存储版本。

        Raises:
            KernelError: `process_store_version`，库的存储版本不受支持。
            sqlite3.Error: 库无法打开；只读方式下库不存在。
        """
        self._path = Path(path)
        self._closed = False
        if read_only:
            self._db = readonly_database(self._path)
            return
        prepare_private_parent(self._path)
        self._db = open_private_database(self._path)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def _initialize(self) -> None:
        ensure_schema_version(
            self._db,
            metadata_table="process_store_metadata",
            current=_SCHEMA_VERSION,
            mismatch=KernelError("process_store_version", "Process Lease存储版本不受支持"),
        )
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS process_leases (
                process_id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL,
                plan_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE INDEX IF NOT EXISTS process_leases_state ON process_leases(state);
            CREATE TABLE IF NOT EXISTS process_lease_events (
                process_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                state TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(process_id, sequence),
                FOREIGN KEY(process_id) REFERENCES process_leases(process_id)
            ) STRICT;
            """
        )

    def create(self, lease: ProcessLease) -> None:
        """写入一份新Lease及其第0号事件；Lease必须是prepared状态、序号为0。

        幂等：库里已有内容完全相同的记录时不做任何事。

        Raises:
            KernelError: `process_lease_invalid`，Lease不满足合同或不是prepared/0；
                `process_lease_conflict`，该Process ID已有内容不同的记录（包括已被推进过的同一
                份Lease）。
        """
        checked = _validate(lease)
        if checked.state != "prepared" or checked.sequence != 0:
            raise KernelError("process_lease_invalid", "新Process Lease必须从prepared/0开始")
        payload = checked.model_dump_json(warnings="error")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT plan_id, plan_fingerprint, state, sequence, payload "
                "FROM process_leases WHERE process_id = ?",
                (str(checked.process_id),),
            ).fetchone()
            if row is None:
                self._db.execute(
                    "INSERT INTO process_leases VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        str(checked.process_id),
                        str(checked.plan_id),
                        checked.plan_fingerprint,
                        checked.state,
                        checked.sequence,
                        payload,
                    ),
                )
                self._db.execute(
                    "INSERT INTO process_lease_events VALUES (?, ?, ?, ?)",
                    (str(checked.process_id), checked.sequence, checked.state, payload),
                )
            elif row != (
                str(checked.plan_id),
                checked.plan_fingerprint,
                checked.state,
                checked.sequence,
                payload,
            ):
                raise KernelError("process_lease_conflict", "Process ID已经绑定其他Lease")
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def transition(self, current: ProcessLease, updated: ProcessLease) -> None:
        """把Lease从`current`推进到`updated`：在同一事务里更新当前记录并追加一条事件。

        前提是两份Lease的不可变字段相同、序号恰好加1、状态迁移在允许表内，并且库里的当前记录与
        `current`完全相同。失败时库不变。

        Raises:
            KernelError: `process_lease_invalid`；`process_transition_invalid`，前三项前提之一不
                满足；`process_lease_not_found`；`process_lease_stale`，库里的记录已被别人推进。
        """
        before = _validate(current)
        after = _validate(updated)
        if (
            process_lease_binding(before) != process_lease_binding(after)
            or after.sequence != before.sequence + 1
            or after.state not in _TRANSITIONS[before.state]
        ):
            raise KernelError("process_transition_invalid", "Process Lease状态迁移无效")
        payload = after.model_dump_json(warnings="error")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT state, sequence, payload FROM process_leases WHERE process_id = ?",
                (str(before.process_id),),
            ).fetchone()
            if row is None:
                raise KernelError("process_lease_not_found", "Process Lease不存在")
            if row != (
                before.state,
                before.sequence,
                before.model_dump_json(warnings="error"),
            ):
                raise KernelError("process_lease_stale", "Process Lease已被其他owner推进")
            self._db.execute(
                "UPDATE process_leases SET state = ?, sequence = ?, payload = ? "
                "WHERE process_id = ? AND sequence = ?",
                (
                    after.state,
                    after.sequence,
                    payload,
                    str(after.process_id),
                    before.sequence,
                ),
            )
            self._db.execute(
                "INSERT INTO process_lease_events VALUES (?, ?, ?, ?)",
                (str(after.process_id), after.sequence, after.state, payload),
            )
            self._db.execute("COMMIT")
        except sqlite3.IntegrityError:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise KernelError("process_lease_stale", "Process Lease事件序号冲突") from None
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def load(self, process_id: UUID) -> ProcessLease:
        """读取一个进程的当前Lease，并核对索引列、正文与最新事件三者一致。

        Raises:
            KernelError: `process_lease_not_found`；`process_store_corrupt`，记录无法解析或三者
                不一致。
        """
        row = self._db.execute(
            "SELECT process_id, plan_id, plan_fingerprint, state, sequence, payload "
            "FROM process_leases WHERE process_id = ?",
            (str(process_id),),
        ).fetchone()
        if row is None:
            raise KernelError("process_lease_not_found", "Process Lease不存在")
        return self._decode_current(row)

    def active(self) -> tuple[ProcessLease, ...]:
        """返回全部未到终态的Lease，按Process ID排序。

        库里的每一份Lease（包括已到终态的）都会被读取并做与`load`相同的核对，任何一份损坏都
        以`process_store_corrupt`失败。
        """
        rows = self._db.execute(
            "SELECT process_id, plan_id, plan_fingerprint, state, sequence, payload "
            "FROM process_leases ORDER BY process_id"
        ).fetchall()
        leases = tuple(self._decode_current(row) for row in rows)
        return tuple(
            lease for lease in leases if lease.state not in {"exited", "failed", "unknown"}
        )

    def _decode_current(self, row: tuple[object, ...]) -> ProcessLease:
        """解析一行当前记录，并要求索引列等于正文里的值、最新事件等于当前正文。"""
        if len(row) != 6 or not isinstance(row[5], str):
            raise KernelError("process_store_corrupt", "Process Lease当前记录损坏")
        lease = self._decode(row[5])
        expected = (
            str(lease.process_id),
            str(lease.plan_id),
            lease.plan_fingerprint,
            lease.state,
            lease.sequence,
        )
        if row[:5] != expected:
            raise KernelError("process_store_corrupt", "Process Lease索引与正文不一致")
        event = self._db.execute(
            "SELECT state, payload FROM process_lease_events WHERE process_id = ? AND sequence = ?",
            (str(lease.process_id), lease.sequence),
        ).fetchone()
        if event != (lease.state, row[5]):
            raise KernelError("process_store_corrupt", "Process Lease最新事件与当前记录不一致")
        return lease

    @staticmethod
    def _decode(payload: str) -> ProcessLease:
        try:
            return ProcessLease.model_validate_json(payload)
        except (ValidationError, ValueError, TypeError):
            raise KernelError("process_store_corrupt", "Process Lease存储记录损坏") from None

    def close(self) -> None:
        """关闭数据库连接；可重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteProcessLeaseStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def _validate(lease: ProcessLease) -> ProcessLease:
    """经JSON往返重新校验Lease；不满足合同时抛出`process_lease_invalid`。"""
    try:
        return ProcessLease.model_validate_json(lease.model_dump_json(warnings="error"))
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_lease_invalid", "Process Lease不符合持久化契约") from None
