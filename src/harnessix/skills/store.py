"""以SQLite保存Skill目录快照和连续Hash链访问事件，不保存资源正文。

三张表：`skill_catalogs`（每个目录标识每一代一行，只插入不修改）、`skill_access_events`（访问
事件，按目录标识形成Hash链）、`skill_access_heads`（每条链的链尾序号与摘要）。保存目录、追加事件
各在一个事务内完成，返回时已经提交并落盘。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.execution.contracts import canonical_digest
from harnessix.skills.contracts import (
    SkillAccessEvent,
    SkillAccessOperation,
    SkillAccessOutcome,
    SkillCatalogSnapshot,
    build_skill_access_event,
)
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    prepare_private_parent,
)

# 本Store的存储版本；库里记的是其他版本时拒绝打开。
_SCHEMA_VERSION = "1"


class SQLiteSkillStore:
    """保存无正文Skill目录与Hash链访问事实。

    本对象持有一个SQLite连接，只在创建它的线程上使用；用完须`close`，或用作上下文管理器。
    由产品组装（`product_actions.skill_composition`、`skill_diagnostics`）在临时目录里创建，
    交给`SkillRegistry`读写；目录快照只插入不修改，访问事件只追加。
    """

    def __init__(self, path: str | Path) -> None:
        """打开（必要时创建）库并建表；存储版本不受支持时按`skill_store_version`失败。

        流程：
        1. 创建父目录（POSIX上权限收为`0700`）；
        2. 以私有权限打开数据库连接；
        3. 核对存储版本并建表；这一步的任何失败（含被取消）都先关闭连接再向上抛出，
           对象标记为已关闭。

        Args:
            path: SQLite数据库文件的路径，父目录不存在时创建。

        Raises:
            KernelError: 库中记录的存储版本不是`_SCHEMA_VERSION`时为`skill_store_version`。
            sqlite3.Error: 打开数据库或建表失败时由SQLite抛出。
        """
        self._path = Path(path)
        self._closed = False
        prepare_private_parent(self._path)
        self._db = open_private_database(self._path)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def _initialize(self) -> None:
        """核对存储版本，并以`IF NOT EXISTS`建立三张表。

        `skill_catalogs`以（目录标识，代次）为主键保存目录快照JSON；`skill_access_events`以
        （目录标识，序号）为主键保存访问事件JSON，摘要全局唯一；`skill_access_heads`为每个目录
        标识记一行链尾序号与摘要。

        Raises:
            KernelError: 存储版本不受支持时为`skill_store_version`。
        """
        ensure_schema_version(
            self._db,
            metadata_table="skill_metadata",
            current=_SCHEMA_VERSION,
            mismatch=KernelError("skill_store_version", "Skill存储版本不受支持"),
        )
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS skill_catalogs (
                catalog_id TEXT NOT NULL,
                generation INTEGER NOT NULL,
                digest TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(catalog_id, generation)
            ) STRICT;
            CREATE TABLE IF NOT EXISTS skill_access_events (
                catalog_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                digest TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(catalog_id, sequence),
                UNIQUE(digest)
            ) STRICT;
            CREATE TABLE IF NOT EXISTS skill_access_heads (
                catalog_id TEXT PRIMARY KEY,
                sequence INTEGER NOT NULL,
                digest TEXT NOT NULL
            ) STRICT;
            """
        )

    def next_generation(self, catalog_id: str) -> int:
        """该目录标识下一份快照应使用的代次：已保存的最大代次加一，从1起。

        Args:
            catalog_id: 目录标识。

        Returns:
            下一代代次；还没有保存过快照时为 1。

        Raises:
            KernelError: 查询结果不是整数时为`skill_store_corrupt`。
        """
        row = self._db.execute(
            "SELECT COALESCE(MAX(generation), 0) FROM skill_catalogs WHERE catalog_id = ?",
            (catalog_id,),
        ).fetchone()
        if row is None or type(row[0]) is not int:
            raise KernelError("skill_store_corrupt", "Skill目录代次索引损坏")
        return row[0] + 1

    def save_catalog(self, catalog: SkillCatalogSnapshot) -> SkillCatalogSnapshot:
        """保存一份新一代的目录快照，返回所保存内容的副本。

        快照先重新校验；它的代次必须正好是下一代。已保存的快照不会被改写。

        流程：
        1. 把快照序列化后按合同重新校验，得到独立副本；
        2. 以`BEGIN IMMEDIATE`开始写事务（立即取得写锁，使“查下一代、插入”不被其他连接插队）；
        3. 代次不是下一代时抛错，事务回滚；
        4. 插入一行并提交。任一步失败（含`BaseException`）时回滚并原样抛出。

        Args:
            catalog: 要保存的目录快照，代次应来自`next_generation`。

        Returns:
            所保存快照的深拷贝。

        Raises:
            KernelError: `skill_catalog_conflict`——代次不是下一代（通常是别的发现抢先保存了）；
                `skill_store_corrupt`——代次索引损坏。
            pydantic.ValidationError: 快照不满足合同校验时抛出。
        """
        checked = SkillCatalogSnapshot.model_validate_json(catalog.model_dump_json())
        try:
            self._db.execute("BEGIN IMMEDIATE")
            expected = self.next_generation(checked.catalog_id)
            if checked.generation != expected:
                raise KernelError("skill_catalog_conflict", "Skill目录代次冲突")
            self._db.execute(
                "INSERT INTO skill_catalogs VALUES (?, ?, ?, ?)",
                (
                    checked.catalog_id,
                    checked.generation,
                    checked.catalog_sha256,
                    checked.model_dump_json(warnings="error"),
                ),
            )
            self._db.execute("COMMIT")
            return checked.model_copy(deep=True)
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def load_catalog(
        self,
        catalog_id: str,
        *,
        generation: int | None = None,
        digest: str | None = None,
    ) -> SkillCatalogSnapshot:
        """读取一份目录快照。

        Args:
            catalog_id: 目录标识。
            generation: 指定代次；与`digest`同时给出时两者都必须匹配。
            digest: 指定目录摘要；有多代摘要相同时取最新的一代。两者都不给时取最新一代。

        Returns:
            校验通过的目录快照，且它的目录标识、代次、摘要与索引列一致。

        Raises:
            KernelError: `skill_catalog_not_found`、`skill_store_corrupt`（正文损坏，或与索引的
                标识、代次、摘要不符）。
        """
        if generation is not None and digest is not None:
            row = self._db.execute(
                "SELECT generation, digest, payload FROM skill_catalogs "
                "WHERE catalog_id = ? AND generation = ? AND digest = ?",
                (catalog_id, generation, digest),
            ).fetchone()
        elif generation is not None:
            row = self._db.execute(
                "SELECT generation, digest, payload FROM skill_catalogs "
                "WHERE catalog_id = ? AND generation = ?",
                (catalog_id, generation),
            ).fetchone()
        elif digest is not None:
            row = self._db.execute(
                "SELECT generation, digest, payload FROM skill_catalogs "
                "WHERE catalog_id = ? AND digest = ? ORDER BY generation DESC LIMIT 1",
                (catalog_id, digest),
            ).fetchone()
        else:
            row = self._db.execute(
                "SELECT generation, digest, payload FROM skill_catalogs "
                "WHERE catalog_id = ? ORDER BY generation DESC LIMIT 1",
                (catalog_id,),
            ).fetchone()
        if row is None:
            raise KernelError("skill_catalog_not_found", "Skill目录不存在")
        try:
            catalog = SkillCatalogSnapshot.model_validate_json(row[2])
        except (ValidationError, ValueError, TypeError):
            raise KernelError("skill_store_corrupt", "Skill目录正文损坏") from None
        if (
            catalog.catalog_id != catalog_id
            or catalog.generation != row[0]
            or catalog.catalog_sha256 != row[1]
        ):
            raise KernelError("skill_store_corrupt", "Skill目录索引与正文不一致")
        return catalog

    def record_access(
        self,
        *,
        catalog: SkillCatalogSnapshot,
        operation: SkillAccessOperation,
        manifest_sha256: str,
        resource_path: str | None,
        outcome: SkillAccessOutcome,
        result_sha256: str | None = None,
        error_code: str | None = None,
    ) -> SkillAccessEvent:
        """为一次Skill访问追加一条审计事件并返回它。

        事件接在该目录标识的Hash链尾，与链头的更新在同一事务内提交。`catalog`必须与库中同代次、
        同摘要的快照完全相同。资源路径只记摘要；成功须给出`result_sha256`，失败须给出
        `error_code`。

        流程：
        1. 以`BEGIN IMMEDIATE`开始写事务；
        2. 按代次与摘要读回库中的目录快照，要求与`catalog`完全相同，防止事件绑定到库中不存在
           或已被改动的目录；
        3. 读链头得到下一序号与前序摘要，构造事件；
        4. 写入事件并移动链头，提交。任一步失败时回滚并原样抛出，链不变。

        Args:
            catalog: 访问绑定的目录快照。
            operation: 访问种类，`load`或`read_resource`。
            manifest_sha256: 访问绑定的清单摘要。
            resource_path: `read_resource`时为资源相对路径（只存摘要）；`load`时为`None`。
            outcome: 访问结果，`succeeded`或`failed`。
            result_sha256: 成功时的结果摘要；失败时为`None`。
            error_code: 失败时的错误码（以`skill_`开头）；成功时为`None`。

        Returns:
            已提交的访问事件。

        Raises:
            KernelError: `skill_catalog_not_found`、`skill_store_corrupt`。
            pydantic.ValidationError: 各参数的搭配不满足访问事件的合同。
        """
        try:
            self._db.execute("BEGIN IMMEDIATE")
            stored = self.load_catalog(
                catalog.catalog_id,
                generation=catalog.generation,
                digest=catalog.catalog_sha256,
            )
            if stored != catalog:
                raise KernelError("skill_store_corrupt", "Skill访问绑定目录不一致")
            sequence, previous = _next_access_position(self._db, catalog.catalog_id)
            event = build_skill_access_event(
                catalog_id=catalog.catalog_id,
                sequence=sequence,
                generation=catalog.generation,
                catalog_sha256=catalog.catalog_sha256,
                operation=operation,
                manifest_sha256=manifest_sha256,
                resource_path_sha256=(
                    canonical_digest(resource_path) if resource_path is not None else None
                ),
                outcome=outcome,
                result_sha256=result_sha256,
                error_code=error_code,
                occurred_at=utc_now(),
                previous_digest=previous,
            )
            _append_access_event(self._db, catalog.catalog_id, sequence, event)
            self._db.execute("COMMIT")
            return event
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def events(self, catalog_id: str) -> tuple[SkillAccessEvent, ...]:
        """返回该目录标识的全部访问事件，按序号升序；没有事件时为空元组。

        返回前核对整条链：序号连续、每条的前序摘要指向上一条，且链尾与链头记录一致。

        Args:
            catalog_id: 目录标识。

        Returns:
            全部访问事件，按序号升序；没有事件时为空元组。

        Raises:
            KernelError: 事件正文损坏、链断裂、有事件却没有链头（或反之）、链头与链尾不一致时为
                `skill_store_corrupt`。
        """
        rows = self._db.execute(
            "SELECT sequence, digest, payload FROM skill_access_events "
            "WHERE catalog_id = ? ORDER BY sequence",
            (catalog_id,),
        ).fetchall()
        head = self._db.execute(
            "SELECT sequence, digest FROM skill_access_heads WHERE catalog_id = ?",
            (catalog_id,),
        ).fetchone()
        try:
            events = tuple(SkillAccessEvent.model_validate_json(row[2]) for row in rows)
        except (ValidationError, ValueError, TypeError):
            raise KernelError("skill_store_corrupt", "Skill访问事件正文损坏") from None
        tail_digest = _require_linked_chain(rows, events, catalog_id)
        if (not events) != (head is None):
            raise KernelError("skill_store_corrupt", "Skill访问事件头缺失")
        if events and (head[0] != len(events) or head[1] != tail_digest):
            raise KernelError("skill_store_corrupt", "Skill访问事件头与链不一致")
        return events

    def close(self) -> None:
        """关闭数据库连接；可重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteSkillStore:
        """进入上下文，返回本对象。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭连接，不吞掉异常。"""
        self.close()


def _next_access_position(database: sqlite3.Connection, catalog_id: str) -> tuple[int, str | None]:
    """读出目录标识的访问链头，返回下一条事件的序号与它的前序摘要。

    还没有链头时从序号1开始，前序摘要为None；否则序号是链头序号加1，前序摘要是链头摘要。

    Args:
        database: 处在写事务中的连接。
        catalog_id: 目录标识。

    Returns:
        二元组（下一条事件的序号，前序摘要或`None`）。

    Raises:
        KernelError: `skill_store_corrupt`——链头的序号不是整数或摘要不是字符串。
    """
    row = database.execute(
        "SELECT sequence, digest FROM skill_access_heads WHERE catalog_id = ?",
        (catalog_id,),
    ).fetchone()
    sequence = 1 if row is None else row[0] + 1
    previous = None if row is None else row[1]
    if type(sequence) is not int or (previous is not None and not isinstance(previous, str)):
        raise KernelError("skill_store_corrupt", "Skill访问事件头损坏")
    return sequence, previous


def _append_access_event(
    database: sqlite3.Connection, catalog_id: str, sequence: int, event: SkillAccessEvent
) -> None:
    """在调用方的写事务内写入第`sequence`条访问事件，并把`catalog_id`的链头移到这条事件上；不提交。

    Args:
        database: 处在写事务中的连接，由调用方提交或回滚。
        catalog_id: 目录标识。
        sequence: 事件序号，等于事件的`sequence`。
        event: 已构造好的访问事件。

    Raises:
        sqlite3.IntegrityError: 同一序号或同一摘要已存在时由SQLite抛出。
    """
    database.execute(
        "INSERT INTO skill_access_events VALUES (?, ?, ?, ?)",
        (
            catalog_id,
            sequence,
            event.digest,
            event.model_dump_json(warnings="error"),
        ),
    )
    database.execute(
        "INSERT INTO skill_access_heads VALUES (?, ?, ?) "
        "ON CONFLICT(catalog_id) DO UPDATE SET sequence=excluded.sequence, "
        "digest=excluded.digest",
        (catalog_id, sequence, event.digest),
    )


def _require_linked_chain(
    rows: list[Any], events: tuple[SkillAccessEvent, ...], catalog_id: str
) -> str | None:
    """要求访问事件组成一条完整的Hash链，返回链尾事件的摘要（没有事件时为None）。

    第`i`条（从1起）的行序号与事件序号都必须是`i`，行记录的摘要等于事件摘要，事件属于
    `catalog_id`，且事件的前序摘要等于上一条的摘要（第1条为None）。

    Args:
        rows: 按序号升序读出的行，每行是（序号，摘要，正文）。
        events: 由`rows`的正文逐行解析出的事件，与`rows`一一对应。
        catalog_id: 期望的目录标识。

    Returns:
        链尾事件的摘要；没有事件时为`None`。

    Raises:
        KernelError: `skill_store_corrupt`。
    """
    previous: str | None = None
    for index, (row, event) in enumerate(zip(rows, events, strict=True), start=1):
        if (
            row[0] != index
            or row[1] != event.digest
            or event.catalog_id != catalog_id
            or event.sequence != index
            or event.previous_digest != previous
        ):
            raise KernelError("skill_store_corrupt", "Skill访问事件链损坏")
        previous = event.digest
    return previous
