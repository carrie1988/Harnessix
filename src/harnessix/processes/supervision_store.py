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
# 各迁移的触发者：prepared→starting/failed由Supervisor启动流程写入（Run目录创建失败记failed），
# prepared→failed也由`reconcile`写入（Owner从未启动）；starting之后的迁移按Owner回执投影；
# running→stopping由`stop`写入；starting、running、stopping→unknown由Supervisor在Owner已退出而回执
# 缺失或不是终态、或恢复时等不到终态回执时写入（表里也允许prepared→unknown）。拒绝表外迁移，防止
# 终态被改写或跳过starting直接声称在运行。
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
        # `close`已调用过（或初始化失败后已关闭连接）。
        self._closed = False
        if read_only:
            self._db = readonly_database(self._path)
            return
        # 读写方式：父目录权限收为0700，库文件权限收为0600，WAL与`synchronous=FULL`。
        prepare_private_parent(self._path)
        self._db = open_private_database(self._path)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def _initialize(self) -> None:
        """核对存储版本并建表。

        流程：
        1. 建立元数据表`process_store_metadata`；新库写入版本`_SCHEMA_VERSION`，已有库的版本必须
           等于它；
        2. 建立两张表与状态索引（已存在时跳过）：`process_leases`每个进程一行当前Lease，索引列
           `plan_id`、`plan_fingerprint`、`state`、`sequence`与正文`payload`（Lease的JSON）冗余存放，
           读取时互相核对；`process_lease_events`以（Process ID, 序号）为主键保存每份快照，只追加。

        Raises:
            KernelError: `process_store_version`，已有库的存储版本不受支持。
            sqlite3.Error: 建表失败。
        """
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

        流程：
        1. 经JSON往返重新校验，要求`prepared`、序号0；
        2. 开启`BEGIN IMMEDIATE`事务（立即取得写锁，等锁上限见`open_private_database`）；
        3. 没有该Process ID的记录时插入当前记录与第0号事件；已有记录且索引列与正文完全相同时
           什么都不写；否则报冲突；
        4. 提交。任一步异常（含`BaseException`）都回滚，库不变。

        Args:
            lease: `prepare_process_lease`给出的新Lease。

        Raises:
            KernelError: `process_lease_invalid`，Lease不满足合同或不是prepared/0；
                `process_lease_conflict`，该Process ID已有内容不同的记录（包括已被推进过的同一
                份Lease）。
            sqlite3.Error: 等锁超时或写入失败。
        """
        checked = _validate(lease)
        if checked.state != "prepared" or checked.sequence != 0:
            raise KernelError("process_lease_invalid", "新Process Lease必须从prepared/0开始")
        payload = checked.model_dump_json(warnings="error")
        try:
            # 写锁在事务开始时取得，并发的`create`与`transition`在这里互相排队。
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

        流程：
        1. 两份Lease都经JSON往返重新校验；
        2. 不访问库先核对：不可变字段（`process_lease_binding`）相同、序号加 1、迁移在
           `_TRANSITIONS`内；
        3. 开启`BEGIN IMMEDIATE`事务，读出当前记录；不存在报`process_lease_not_found`；状态、序号、
           正文三者与`current`不完全相同报`process_lease_stale`（CAS比较）；
        4. 以“序号仍等于旧序号”为条件更新当前记录，再插入新序号的事件；事件主键冲突
           （`sqlite3.IntegrityError`）回滚并报`process_lease_stale`；
        5. 提交。任一步异常都回滚，库不变。

        Args:
            current: 调用方持有的当前Lease快照，必须与库里的当前记录完全相同。
            updated: 迁移后的Lease。

        Raises:
            KernelError: `process_lease_invalid`；`process_transition_invalid`，前三项前提之一不
                满足；`process_lease_not_found`；`process_lease_stale`，库里的记录已被别人推进。
            sqlite3.Error: 等锁超时或写入失败（主键冲突以外）。
        """
        # 1～2. 合同与迁移规则核对，不需要访问库。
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
            # 3. 在写锁下做CAS比较：库里的记录必须正是调用方看到的那一份。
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
            # 4. 更新当前记录并追加事件，两者在同一事务里。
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

        Args:
            process_id: 要读取的进程的Process ID。

        Returns:
            通过合同校验与三方核对的当前Lease。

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

        Returns:
            状态为`prepared`、`starting`、`running`或`stopping`的Lease；没有时是空元组。

        Raises:
            KernelError: `process_store_corrupt`，任一份记录损坏。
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
        """解析一行当前记录，并要求索引列等于正文里的值、最新事件等于当前正文。

        三方核对能发现只改了一处的篡改或写坏：索引列与正文不一致，或当前记录与同序号的事件不一致。

        Args:
            row: `process_leases`的一行，依次是`process_id`、`plan_id`、`plan_fingerprint`、
                `state`、`sequence`、`payload`。

        Returns:
            正文解析出的Lease。

        Raises:
            KernelError: `process_store_corrupt`，行形状不对、正文无法解析、索引列与正文不一致，
                或同序号的事件不存在、与当前记录不同。
        """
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
        """按`ProcessLease`合同解析一份存储正文。

        Args:
            payload: 库里保存的Lease JSON。

        Returns:
            解析并通过合同校验的Lease。

        Raises:
            KernelError: `process_store_corrupt`，正文无法解析或不满足合同。
        """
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
        """返回存储本身；连接已在构造时打开。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭连接；不吞掉上下文里的异常。"""
        self.close()


def _validate(lease: ProcessLease) -> ProcessLease:
    """经JSON往返重新校验Lease；不满足合同时抛出`process_lease_invalid`。

    往返让调用方用`model_construct`或`model_copy`绕过校验得到的对象也必须满足合同。

    Args:
        lease: 待写入或待比较的Lease。

    Returns:
        重新校验得到的新Lease对象。

    Raises:
        KernelError: `process_lease_invalid`，不满足合同。
    """
    try:
        return ProcessLease.model_validate_json(lease.model_dump_json(warnings="error"))
    except (ValidationError, ValueError, TypeError):
        raise KernelError("process_lease_invalid", "Process Lease不符合持久化契约") from None
