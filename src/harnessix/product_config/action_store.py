"""在产品配置SQLite事务中保存独立Action配置、活动CAS与恢复报告。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.action_contracts import (
    ProductActionConfigAuditEvent,
    ProductActionConfigOperation,
    ProductActionConfigSnapshot,
    ProductActionStartupRecoveryReport,
    product_action_config_audit_event_digest,
)
from harnessix.product_config.contracts import ConfigAuditEvent, ProductConfigSnapshot
from harnessix.product_config.store import SQLiteProductConfigStore
from harnessix.trusted_actions.recovery_contracts import ActionRecoveryScanReport


class SQLiteProductRuntimeConfigStore(SQLiteProductConfigStore):
    """协调模型配置与Action配置，使两个活动指针在同一事务中切换。

    在父类的库里再加一组Action表：按摘要去重的Action配置快照、活动Action配置指针、Action
    配置审计链，以及启动恢复报告与恢复扫描报告。连接、线程与关闭的约定同父类。
    """

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        """打开状态库并（读写模式下）建立Action表；参数与错误同父类，建表失败时连接已关闭。

        Args:
            path: 状态库文件路径，含义同父类`SQLiteProductConfigStore`。
            read_only: 为真时以只读方式打开，不建表；为假（默认）时缺失的Action表在此创建。

        Raises:
            KernelError: 父类打开数据库时的错误。
            sqlite3.Error: 建表失败时抛出；抛出前已关闭连接。
        """
        super().__init__(path, read_only=read_only)
        if read_only:
            return
        try:
            _initialize_action_store(self._db)
        except BaseException:
            self.close()
            raise

    def save_action_snapshot(
        self, snapshot: ProductActionConfigSnapshot
    ) -> ProductActionConfigSnapshot:
        """保存一份Action配置快照；第一次保存时在Action审计链上追加`loaded`事件。

        幂等：同一摘要的快照已存在时不写入，返回库里已有的那份。

        Args:
            snapshot: 要保存的Action配置快照，会经JSON往返重新校验。

        Returns:
            已存在时返回库里那份（`loaded_at`等字段保持第一次保存时的值）；新写入时返回校验后
            快照的深拷贝。

        Raises:
            KernelError: `product_action_config_store_corrupt`，审计链损坏，或该摘要下已有
                内容不同的快照。
        """
        return _save_action_snapshot(self._db, snapshot)

    def active_action(self) -> str | None:
        """当前活动Action配置的摘要；从未激活过时为None。

        Returns:
            活动Action配置的摘要；从未激活过时返回`None`。返回前已确认它指向的快照可以读出。

        Raises:
            KernelError: `product_action_config_store_corrupt`，指针或它指向的快照损坏；
                `product_action_config_not_found`，指向的快照不存在。
        """
        return _active_action(self._db)

    def load_action_snapshot(self, config_sha256: str) -> ProductActionConfigSnapshot:
        """按内容摘要读出一份Action配置快照。

        Args:
            config_sha256: Action配置的规范摘要。

        Returns:
            该摘要对应的快照。

        Raises:
            KernelError: `product_action_config_not_found`，没有这份快照；
                `product_action_config_store_corrupt`，快照正文损坏或与索引列不一致。
        """
        return _load_action_snapshot(self._db, config_sha256)

    def action_config_events(self) -> tuple[ProductActionConfigAuditEvent, ...]:
        """读出整条Action配置审计链，并按与配置审计链相同的规则核对。

        Returns:
            按序号排列的全部审计事件；从未保存过快照时为空元组。

        Raises:
            KernelError: `product_action_config_store_corrupt`，事件正文、链或链头损坏。
        """
        return _action_config_events(self._db)

    def save_action_recovery_report(
        self, report: ProductActionStartupRecoveryReport
    ) -> ProductActionStartupRecoveryReport:
        """保存一次启动恢复的汇总报告；按报告摘要去重，重复保存同一份报告不产生新行。

        Args:
            report: 要保存的启动恢复报告，会经JSON往返重新校验。

        Returns:
            校验后报告的深拷贝。

        Raises:
            KernelError: `product_action_config_store_corrupt`，该摘要下已有内容不同的报告。
        """
        return _save_recovery_report(self._db, report)

    def action_recovery_reports(self) -> tuple[ProductActionStartupRecoveryReport, ...]:
        """按首次保存的先后读出全部启动恢复报告，并核对每份报告的摘要与索引列一致。

        Returns:
            全部启动恢复报告；没有时为空元组。

        Raises:
            KernelError: `product_action_config_store_corrupt`，某份报告正文无法解析或摘要与
                索引列不一致。
        """
        return _recovery_reports(self._db)

    def save_action_recovery_scan(
        self, report: ActionRecoveryScanReport
    ) -> ActionRecoveryScanReport:
        """保存一次启动恢复扫描的完整性汇总；去重与错误同`save_action_recovery_report`。

        Args:
            report: 要保存的恢复扫描报告，会经JSON往返重新校验。

        Returns:
            校验后报告的深拷贝。

        Raises:
            KernelError: `product_action_config_store_corrupt`，该摘要下已有内容不同的报告。
        """
        return _save_recovery_scan(self._db, report)

    def action_recovery_scans(self) -> tuple[ActionRecoveryScanReport, ...]:
        """按首次保存的先后读出全部恢复扫描报告，并核对每份报告的摘要与索引列一致。

        Returns:
            全部恢复扫描报告；没有时为空元组。

        Raises:
            KernelError: `product_action_config_store_corrupt`，某份报告正文无法解析或摘要与
                索引列不一致。
        """
        return _recovery_scans(self._db)

    def activate_runtime(
        self,
        snapshot: ProductConfigSnapshot,
        profile_id: str,
        action_snapshot: ProductActionConfigSnapshot,
        *,
        expected_active_sha256: str | None,
        expected_active_profile: str | None = None,
        expected_active_action_sha256: str | None = None,
    ) -> tuple[ConfigAuditEvent | None, ProductActionConfigAuditEvent | None]:
        """在一个事务里把模型配置与Action配置两个活动指针一起切换（比较并交换）。

        两份快照尚未保存时先保存。只有确实要变的指针才核对期望值、才切换并追加`activated`
        事件；任一核对失败则两个指针都不变。

        Args:
            snapshot: 要激活的模型配置快照。
            profile_id: 要激活的Profile。
            action_snapshot: 要激活的Action配置快照。
            expected_active_sha256: 调用方认为的当前活动模型配置摘要；尚无时为None。
            expected_active_profile: 调用方认为的当前活动Profile；尚无时为None。
            expected_active_action_sha256: 调用方认为的当前活动Action配置摘要；尚无时为None。

        Returns:
            （模型配置的激活事件，Action配置的激活事件）；对应指针没有变化时该项为None。

        Raises:
            KernelError: `product_profile_not_found`，Profile不在该配置里；
                `product_config_conflict`，模型配置的活动指针与期望不符；
                `product_action_config_conflict`，Action配置的活动指针与期望不符；
                `product_config_store_corrupt`或`product_action_config_store_corrupt`，
                链、快照或指针损坏。
        """
        return _activate_runtime(
            self,
            snapshot,
            profile_id,
            action_snapshot,
            expected_product=(expected_active_sha256, expected_active_profile),
            expected_action=expected_active_action_sha256,
        )


def _initialize_action_store(database: sqlite3.Connection) -> None:
    """建立Action相关的表（已存在则跳过），全部为`STRICT`表。

    各表：
    - `product_action_config_snapshots`：以配置摘要为主键的配置快照，另存来源摘要与快照JSON；
    - `product_action_config_events`：审计链，序号为主键，事件摘要唯一，正文为事件JSON；
    - `product_action_config_event_head`：单行（`singleton = 1`）链头，记最后一个事件的序号与摘要；
    - `product_action_config_active`：单行活动指针，外键指向快照表；
    - `product_action_recovery_reports`与`product_action_recovery_scans`：以报告摘要为主键的
      启动恢复报告与恢复扫描报告JSON。

    Args:
        database: 状态库的读写连接。

    Raises:
        sqlite3.Error: 建表失败。
    """
    database.executescript(
        """
        CREATE TABLE IF NOT EXISTS product_action_config_snapshots (
            config_sha256 TEXT PRIMARY KEY,
            source_sha256 TEXT NOT NULL,
            payload TEXT NOT NULL
        ) STRICT;
        CREATE TABLE IF NOT EXISTS product_action_config_events (
            sequence INTEGER PRIMARY KEY,
            digest TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL
        ) STRICT;
        CREATE TABLE IF NOT EXISTS product_action_config_event_head (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            sequence INTEGER NOT NULL,
            digest TEXT NOT NULL
        ) STRICT;
        CREATE TABLE IF NOT EXISTS product_action_config_active (
            singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
            config_sha256 TEXT NOT NULL,
            FOREIGN KEY(config_sha256) REFERENCES product_action_config_snapshots(config_sha256)
        ) STRICT;
        CREATE TABLE IF NOT EXISTS product_action_recovery_reports (
            report_sha256 TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        ) STRICT;
        CREATE TABLE IF NOT EXISTS product_action_recovery_scans (
            report_sha256 TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        ) STRICT;
        """
    )


def _save_action_snapshot(
    database: sqlite3.Connection,
    snapshot: ProductActionConfigSnapshot,
) -> ProductActionConfigSnapshot:
    """`save_action_snapshot`的实现：在一个`BEGIN IMMEDIATE`事务里幂等地保存快照。

    流程：
    1. 经JSON往返重新校验快照；
    2. 开启写事务（立即取得写锁），核对整条审计链；
    3. 同一摘要的快照已存在：配置内容相同则提交并返回已有的那份，不同则报损坏；
    4. 不存在：写入快照并追加`loaded`事件，提交。
    任一步抛出异常（含取消等`BaseException`）时回滚事务，库保持原状。

    Args:
        database: 状态库的读写连接，调用前不能处于事务中。
        snapshot: 要保存的Action配置快照。

    Returns:
        已存在的快照，或新写入快照的深拷贝。

    Raises:
        KernelError: `product_action_config_store_corrupt`，审计链损坏或摘要碰撞。
    """
    checked = ProductActionConfigSnapshot.model_validate_json(snapshot.model_dump_json())
    try:
        database.execute("BEGIN IMMEDIATE")
        _action_config_events(database)
        existing = _load_optional_action_snapshot(database, checked.config_sha256)
        if existing is not None:
            if existing.config != checked.config:
                raise KernelError(
                    "product_action_config_store_corrupt", "Action配置摘要碰撞或正文损坏"
                )
            database.execute("COMMIT")
            return existing
        _ensure_action_snapshot(database, checked)
        database.execute("COMMIT")
        return checked.model_copy(deep=True)
    except BaseException:
        _rollback(database)
        raise


def _ensure_action_snapshot(
    database: sqlite3.Connection,
    snapshot: ProductActionConfigSnapshot,
) -> None:
    """在调用方的事务里保证快照已存在：没有就写入并追加`loaded`事件，内容不同则报损坏。

    本函数不开启也不提交事务。

    Args:
        database: 处于写事务中的状态库连接。
        snapshot: 已校验的Action配置快照。

    Raises:
        KernelError: `product_action_config_store_corrupt`，已有同摘要快照但配置内容不同，或
            已有快照的列与正文损坏。
    """
    existing = _load_optional_action_snapshot(database, snapshot.config_sha256)
    if existing is None:
        database.execute(
            "INSERT INTO product_action_config_snapshots VALUES (?, ?, ?)",
            (
                snapshot.config_sha256,
                snapshot.source_sha256,
                snapshot.model_dump_json(warnings="error"),
            ),
        )
        _append_action_event(database, operation="loaded", config_sha256=snapshot.config_sha256)
    elif existing.config != snapshot.config:
        raise KernelError("product_action_config_store_corrupt", "待激活Action配置快照损坏")


def _active_action(database: sqlite3.Connection) -> str | None:
    """读出活动Action配置指针，并确认它指向的快照可以读出。

    Args:
        database: 状态库连接。

    Returns:
        活动Action配置的摘要；指针行不存在（从未激活）时返回`None`。

    Raises:
        KernelError: `product_action_config_store_corrupt`，指针列类型不对或快照损坏；
            `product_action_config_not_found`，指向的快照不存在。
    """
    row = database.execute(
        "SELECT config_sha256 FROM product_action_config_active WHERE singleton = 1"
    ).fetchone()
    if row is None:
        return None
    if len(row) != 1 or not isinstance(row[0], str):
        raise KernelError("product_action_config_store_corrupt", "活动Action配置索引损坏")
    _load_action_snapshot(database, row[0])
    return row[0]


def _load_action_snapshot(
    database: sqlite3.Connection,
    config_sha256: str,
) -> ProductActionConfigSnapshot:
    """按摘要读出一份必须存在的Action配置快照。

    Args:
        database: 状态库连接。
        config_sha256: Action配置的规范摘要。

    Returns:
        该摘要对应的快照。

    Raises:
        KernelError: `product_action_config_not_found`，没有这份快照；以及
            `_load_optional_action_snapshot`的损坏错误。
    """
    snapshot = _load_optional_action_snapshot(database, config_sha256)
    if snapshot is None:
        raise KernelError("product_action_config_not_found", "Product Action配置快照不存在")
    return snapshot


def _load_optional_action_snapshot(
    database: sqlite3.Connection,
    config_sha256: str,
) -> ProductActionConfigSnapshot | None:
    """按摘要读出一份Action配置快照，并核对正文与索引列一致。

    Args:
        database: 状态库连接。
        config_sha256: Action配置的规范摘要。

    Returns:
        该摘要对应的快照；没有这一行时返回`None`。

    Raises:
        KernelError: `product_action_config_store_corrupt`，列类型不对、正文无法解析，或正文里的
            配置摘要、来源摘要与索引列不一致。
    """
    row = database.execute(
        "SELECT source_sha256, payload FROM product_action_config_snapshots "
        "WHERE config_sha256 = ?",
        (config_sha256,),
    ).fetchone()
    if row is None:
        return None
    if len(row) != 2 or not isinstance(row[0], str) or not isinstance(row[1], str):
        raise KernelError("product_action_config_store_corrupt", "Action配置快照列类型损坏")
    try:
        snapshot = ProductActionConfigSnapshot.model_validate_json(row[1])
    except (ValidationError, ValueError, TypeError):
        raise KernelError("product_action_config_store_corrupt", "Action配置快照正文损坏") from None
    if snapshot.config_sha256 != config_sha256 or snapshot.source_sha256 != row[0]:
        raise KernelError("product_action_config_store_corrupt", "Action配置快照索引与正文不一致")
    return snapshot


def _action_config_events(
    database: sqlite3.Connection,
) -> tuple[ProductActionConfigAuditEvent, ...]:
    """读出整条Action配置审计链并核对链的连续性与链头。

    Args:
        database: 状态库连接。

    Returns:
        按序号排列的全部审计事件；没有事件时为空元组。

    Raises:
        KernelError: `product_action_config_store_corrupt`，事件正文无法解析，或链、链头不一致
            （见`_verify_action_chain`）。
    """
    rows = database.execute(
        "SELECT sequence, digest, payload FROM product_action_config_events ORDER BY sequence"
    ).fetchall()
    head = database.execute(
        "SELECT sequence, digest FROM product_action_config_event_head WHERE singleton = 1"
    ).fetchone()
    try:
        events = tuple(ProductActionConfigAuditEvent.model_validate_json(row[2]) for row in rows)
    except (ValidationError, ValueError, TypeError):
        raise KernelError("product_action_config_store_corrupt", "Action配置事件正文损坏") from None
    _verify_action_chain(rows, events, head)
    return events


def _append_action_event(
    database: sqlite3.Connection,
    *,
    operation: ProductActionConfigOperation,
    config_sha256: str,
    previous_active_sha256: str | None = None,
) -> ProductActionConfigAuditEvent:
    """在调用方已开启的事务里追加一个Action审计事件并推进链头；不提交。

    新事件的序号是链头序号加 1（没有链头时为 1），前驱摘要是链头摘要（没有链头时为`None`）。

    Args:
        database: 处于写事务中的状态库连接。
        operation: 事件种类，`loaded`或`activated`。
        config_sha256: 被加载或被激活的配置摘要。
        previous_active_sha256: 仅`activated`事件使用，切换前的活动配置摘要；`None`表示此前
            没有活动配置。

    Returns:
        已写入的审计事件。

    Raises:
        pydantic.ValidationError: 事件不满足合同（例如`loaded`事件带了切换前的活动配置）。
        sqlite3.Error: 写入失败（例如事件摘要重复）。
    """
    row = database.execute(
        "SELECT sequence, digest FROM product_action_config_event_head WHERE singleton = 1"
    ).fetchone()
    # 新事件在链中的位置与它的前驱摘要，都取自当前链头。
    sequence = 1 if row is None else row[0] + 1
    previous = None if row is None else row[1]
    candidate = ProductActionConfigAuditEvent.model_construct(
        _fields_set=None,
        sequence=sequence,
        operation=operation,
        config_sha256=config_sha256,
        previous_active_sha256=previous_active_sha256,
        previous_digest=previous,
        occurred_at=utc_now(),
        digest="0" * 64,
    )
    event = ProductActionConfigAuditEvent(
        **candidate.model_dump(exclude={"digest"}),
        digest=product_action_config_audit_event_digest(candidate),
    )
    database.execute(
        "INSERT INTO product_action_config_events VALUES (?, ?, ?)",
        (sequence, event.digest, event.model_dump_json(warnings="error")),
    )
    database.execute(
        "INSERT INTO product_action_config_event_head VALUES (1, ?, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET sequence=excluded.sequence, "
        "digest=excluded.digest",
        (sequence, event.digest),
    )
    return event


def _verify_action_chain(
    rows: Sequence[tuple[object, ...]],
    events: Sequence[ProductActionConfigAuditEvent],
    head: tuple[object, ...] | None,
) -> None:
    """核对审计链：序号从 1 连续、每个事件的前驱摘要等于上一个事件的摘要、链头指向最后一个事件。

    防止事件被删除、插入、改写或链头与链脱节；任何一处不符都视为状态库损坏。

    Args:
        rows: 按序号排列的（序号，摘要，正文）行。
        events: 与`rows`一一对应、已解析的事件。
        head: 链头行（序号，摘要）；`None`表示没有链头。

    Raises:
        KernelError: `product_action_config_store_corrupt`，序号、索引摘要、前驱摘要不连续，
            有事件却没有链头（或反之），或链头与最后一个事件不一致。
    """
    # 上一个事件的摘要；第 1 个事件的前驱必须是`None`。
    previous: str | None = None
    for index, (row, event) in enumerate(zip(rows, events, strict=True), start=1):
        if (
            row[0] != index
            or row[1] != event.digest
            or event.sequence != index
            or event.previous_digest != previous
        ):
            raise KernelError("product_action_config_store_corrupt", "Action配置事件链损坏")
        previous = event.digest
    if (not events) != (head is None):
        raise KernelError("product_action_config_store_corrupt", "Action配置事件头缺失")
    if events and (head is None or head[0] != len(events) or head[1] != previous):
        raise KernelError("product_action_config_store_corrupt", "Action配置事件头与链不一致")


def _save_recovery_report(
    database: sqlite3.Connection,
    report: ProductActionStartupRecoveryReport,
) -> ProductActionStartupRecoveryReport:
    """`save_action_recovery_report`的实现：在一个写事务里按摘要幂等地保存报告。

    同一摘要的行已存在且正文相同时不写入；正文不同时报损坏。抛出任何异常时回滚事务。

    Args:
        database: 状态库的读写连接，调用前不能处于事务中。
        report: 要保存的启动恢复报告。

    Returns:
        校验后报告的深拷贝。

    Raises:
        KernelError: `product_action_config_store_corrupt`，摘要碰撞或已有正文损坏。
    """
    checked = ProductActionStartupRecoveryReport.model_validate_json(report.model_dump_json())
    payload = checked.model_dump_json(warnings="error")
    try:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT payload FROM product_action_recovery_reports WHERE report_sha256 = ?",
            (checked.report_sha256,),
        ).fetchone()
        if row is None:
            database.execute(
                "INSERT INTO product_action_recovery_reports VALUES (?, ?)",
                (checked.report_sha256, payload),
            )
        elif len(row) != 1 or row[0] != payload:
            raise KernelError(
                "product_action_config_store_corrupt", "Action恢复报告摘要碰撞或正文损坏"
            )
        database.execute("COMMIT")
        return checked.model_copy(deep=True)
    except BaseException:
        _rollback(database)
        raise


def _recovery_reports(
    database: sqlite3.Connection,
) -> tuple[ProductActionStartupRecoveryReport, ...]:
    """按插入顺序（`rowid`）读出全部启动恢复报告，并核对摘要与索引列一致。

    Args:
        database: 状态库连接。

    Returns:
        全部报告；没有时为空元组。

    Raises:
        KernelError: `product_action_config_store_corrupt`，某份报告无法解析或摘要不一致。
    """
    rows = database.execute(
        "SELECT report_sha256, payload FROM product_action_recovery_reports ORDER BY rowid"
    ).fetchall()
    reports: list[ProductActionStartupRecoveryReport] = []
    try:
        for digest, payload in rows:
            report = ProductActionStartupRecoveryReport.model_validate_json(payload)
            if report.report_sha256 != digest:
                raise ValueError
            reports.append(report)
    except (ValidationError, ValueError, TypeError):
        raise KernelError("product_action_config_store_corrupt", "Action恢复报告正文损坏") from None
    return tuple(reports)


def _save_recovery_scan(
    database: sqlite3.Connection,
    report: ActionRecoveryScanReport,
) -> ActionRecoveryScanReport:
    """`save_action_recovery_scan`的实现：在一个写事务里按摘要幂等地保存扫描报告。

    同一摘要的行已存在且正文相同时不写入；正文不同时报损坏。抛出任何异常时回滚事务。

    Args:
        database: 状态库的读写连接，调用前不能处于事务中。
        report: 要保存的恢复扫描报告。

    Returns:
        校验后报告的深拷贝。

    Raises:
        KernelError: `product_action_config_store_corrupt`，摘要碰撞或已有正文损坏。
    """
    checked = ActionRecoveryScanReport.model_validate_json(report.model_dump_json())
    payload = checked.model_dump_json(warnings="error")
    try:
        database.execute("BEGIN IMMEDIATE")
        row = database.execute(
            "SELECT payload FROM product_action_recovery_scans WHERE report_sha256 = ?",
            (checked.report_sha256,),
        ).fetchone()
        if row is None:
            database.execute(
                "INSERT INTO product_action_recovery_scans VALUES (?, ?)",
                (checked.report_sha256, payload),
            )
        elif len(row) != 1 or row[0] != payload:
            raise KernelError(
                "product_action_config_store_corrupt",
                "Action恢复扫描摘要碰撞或正文损坏",
            )
        database.execute("COMMIT")
        return checked.model_copy(deep=True)
    except BaseException:
        _rollback(database)
        raise


def _recovery_scans(database: sqlite3.Connection) -> tuple[ActionRecoveryScanReport, ...]:
    """按插入顺序（`rowid`）读出全部恢复扫描报告，并核对摘要与索引列一致。

    Args:
        database: 状态库连接。

    Returns:
        全部扫描报告；没有时为空元组。

    Raises:
        KernelError: `product_action_config_store_corrupt`，某份报告无法解析或摘要不一致。
    """
    rows = database.execute(
        "SELECT report_sha256, payload FROM product_action_recovery_scans ORDER BY rowid"
    ).fetchall()
    reports: list[ActionRecoveryScanReport] = []
    try:
        for digest, payload in rows:
            report = ActionRecoveryScanReport.model_validate_json(payload)
            if report.report_sha256 != digest:
                raise ValueError
            reports.append(report)
    except (ValidationError, ValueError, TypeError):
        raise KernelError(
            "product_action_config_store_corrupt",
            "Action恢复扫描正文损坏",
        ) from None
    return tuple(reports)


def _activate_runtime(
    store: SQLiteProductRuntimeConfigStore,
    snapshot: ProductConfigSnapshot,
    profile_id: str,
    action_snapshot: ProductActionConfigSnapshot,
    *,
    expected_product: tuple[str | None, str | None],
    expected_action: str | None,
) -> tuple[ConfigAuditEvent | None, ProductActionConfigAuditEvent | None]:
    """`activate_runtime`的实现：一个`BEGIN IMMEDIATE`事务内核对两条链、两个期望值并切换。

    流程：
    1. 校验两份快照，并确认Profile在模型配置里（事务外）；
    2. 开启写事务，核对模型配置与Action配置两条审计链；
    3. 两份快照尚未保存时保存（各追加`loaded`事件）；
    4. 读出两个当前活动指针，判断各自是否需要切换；
    5. 只对需要切换的指针核对期望值（比较并交换）；
    6. 切换需要切换的指针并各追加`activated`事件，提交。
    任一步抛出异常时回滚整个事务：两个指针、两条链与快照表都保持原状。

    Args:
        store: 状态库对象，提供模型配置部分的私有读写方法。
        snapshot: 要激活的模型配置快照。
        profile_id: 要激活的Profile。
        action_snapshot: 要激活的Action配置快照。
        expected_product: 调用方认为的（活动模型配置摘要，活动Profile）；尚无时为`None`。
        expected_action: 调用方认为的活动Action配置摘要；尚无时为`None`。

    Returns:
        （模型配置的激活事件，Action配置的激活事件）；对应指针没有变化时该项为`None`。

    Raises:
        KernelError: 见`SQLiteProductRuntimeConfigStore.activate_runtime`。
    """
    checked, checked_action = _validate_inputs(snapshot, profile_id, action_snapshot)
    try:
        store._db.execute("BEGIN IMMEDIATE")
        # 第 2 步：两条链都完整才继续。
        store.config_events()
        _action_config_events(store._db)
        # 第 3 步：保证快照存在。
        _ensure_product_snapshot(store, checked)
        _ensure_action_snapshot(store._db, checked_action)
        # 第 4、5 步：只有确实要变的指针才核对期望值。
        current_product = _current_product(store)
        current_action = _active_action(store._db)
        product_changed = current_product != (checked.config_sha256, profile_id)
        action_changed = current_action != checked_action.config_sha256
        _validate_cas(
            current_product,
            current_action,
            product_changed=product_changed,
            action_changed=action_changed,
            expected_product=expected_product,
            expected_action=expected_action,
        )
        # 第 6 步：切换并记录。
        product_event = _activate_product(
            store, checked, profile_id, current_product, changed=product_changed
        )
        action_event = (
            _activate_action(store._db, checked_action, current_action) if action_changed else None
        )
        store._db.execute("COMMIT")
        return product_event, action_event
    except BaseException:
        _rollback(store._db)
        raise


def _validate_inputs(
    snapshot: ProductConfigSnapshot,
    profile_id: str,
    action_snapshot: ProductActionConfigSnapshot,
) -> tuple[ProductConfigSnapshot, ProductActionConfigSnapshot]:
    """经JSON往返重新校验两份快照，并确认Profile在模型配置里。

    Args:
        snapshot: 要激活的模型配置快照。
        profile_id: 要激活的Profile。
        action_snapshot: 要激活的Action配置快照。

    Returns:
        （校验后的模型配置快照，校验后的Action配置快照）。

    Raises:
        pydantic.ValidationError: 快照不满足合同。
        KernelError: `product_profile_not_found`，模型配置里取不到该Profile的回退链。
    """
    checked = ProductConfigSnapshot.model_validate_json(snapshot.model_dump_json())
    checked_action = ProductActionConfigSnapshot.model_validate_json(
        action_snapshot.model_dump_json()
    )
    try:
        checked.config.profile_chain(profile_id)
    except ValueError:
        raise KernelError("product_profile_not_found", "待激活Profile不存在") from None
    return checked, checked_action


def _current_product(
    store: SQLiteProductRuntimeConfigStore,
) -> tuple[str | None, str | None]:
    """读出当前活动的模型配置指针。

    Args:
        store: 状态库对象。

    Returns:
        （活动模型配置摘要，活动Profile）；从未激活时为（`None`，`None`）。

    Raises:
        KernelError: 指针行损坏时由父类的`_validated_active`抛出。
    """
    row = store._db.execute(
        "SELECT config_sha256, profile_id FROM product_config_active WHERE singleton = 1"
    ).fetchone()
    return (None, None) if row is None else store._validated_active(row)


def _validate_cas(
    current_product: tuple[str | None, str | None],
    current_action: str | None,
    *,
    product_changed: bool,
    action_changed: bool,
    expected_product: tuple[str | None, str | None],
    expected_action: str | None,
) -> None:
    """只对将要变化的指针核对期望值：指针不变时，调用方给的期望值是否过时无关紧要。

    Args:
        current_product: 当前（活动模型配置摘要，活动Profile）。
        current_action: 当前活动Action配置摘要；`None`表示从未激活。
        product_changed: 模型配置指针是否要切换。
        action_changed: Action配置指针是否要切换。
        expected_product: 调用方期望的当前模型配置指针。
        expected_action: 调用方期望的当前Action配置指针。

    Raises:
        KernelError: `product_config_conflict`，模型配置指针要切换而当前值与期望不符；
            `product_action_config_conflict`，Action配置指针要切换而当前值与期望不符。
    """
    if product_changed and current_product != expected_product:
        raise KernelError("product_config_conflict", "活动配置摘要与切换前提不一致")
    if action_changed and current_action != expected_action:
        raise KernelError("product_action_config_conflict", "活动Action配置摘要与切换前提不一致")


def _activate_product(
    store: SQLiteProductRuntimeConfigStore,
    snapshot: ProductConfigSnapshot,
    profile_id: str,
    current: tuple[str | None, str | None],
    *,
    changed: bool,
) -> ConfigAuditEvent | None:
    """在调用方的事务里切换模型配置活动指针，并在模型配置审计链上追加`activated`事件。

    Args:
        store: 状态库对象。
        snapshot: 要激活的模型配置快照（已保存）。
        profile_id: 要激活的Profile。
        current: 切换前的（活动模型配置摘要，活动Profile），记入事件。
        changed: 为假时什么都不做。

    Returns:
        追加的审计事件；`changed`为假时返回`None`。
    """
    if not changed:
        return None
    store._db.execute(
        "INSERT INTO product_config_active VALUES (1, ?, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET "
        "config_sha256=excluded.config_sha256, profile_id=excluded.profile_id",
        (snapshot.config_sha256, profile_id),
    )
    return store._append_config_event(
        operation="activated",
        config_sha256=snapshot.config_sha256,
        profile_id=profile_id,
        previous_active_sha256=current[0],
        previous_active_profile=current[1],
    )


def _activate_action(
    database: sqlite3.Connection,
    snapshot: ProductActionConfigSnapshot,
    current: str | None,
) -> ProductActionConfigAuditEvent:
    """在调用方的事务里切换Action配置活动指针，并追加`activated`事件。

    Args:
        database: 处于写事务中的状态库连接。
        snapshot: 要激活的Action配置快照（已保存）。
        current: 切换前的活动Action配置摘要；`None`表示此前没有，记入事件。

    Returns:
        追加的审计事件。
    """
    database.execute(
        "INSERT INTO product_action_config_active VALUES (1, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET config_sha256=excluded.config_sha256",
        (snapshot.config_sha256,),
    )
    return _append_action_event(
        database,
        operation="activated",
        config_sha256=snapshot.config_sha256,
        previous_active_sha256=current,
    )


def _ensure_product_snapshot(
    store: SQLiteProductRuntimeConfigStore,
    snapshot: ProductConfigSnapshot,
) -> None:
    """在调用方的事务里保证模型配置快照已存在：没有就写入并追加`loaded`事件。

    Args:
        store: 状态库对象。
        snapshot: 已校验的模型配置快照。

    Raises:
        KernelError: `product_config_store_corrupt`，已有同摘要快照但配置内容不同；以及父类
            读取快照行时的损坏错误。
    """
    row = store._db.execute(
        "SELECT source_sha256, payload FROM product_config_snapshots WHERE config_sha256 = ?",
        (snapshot.config_sha256,),
    ).fetchone()
    if row is None:
        store._insert_snapshot(snapshot)
        store._append_config_event(operation="loaded", config_sha256=snapshot.config_sha256)
    elif store._snapshot_row(row, snapshot.config_sha256).config != snapshot.config:
        raise KernelError("product_config_store_corrupt", "待激活配置快照损坏")


def _rollback(database: sqlite3.Connection) -> None:
    """连接处于事务中时回滚；不在事务中时什么都不做（例如`BEGIN`本身失败）。

    Args:
        database: 状态库连接。
    """
    if database.in_transaction:
        database.execute("ROLLBACK")
