"""以SQLite保存不可变配置快照、活动Profile CAS和连续Hash链审计。"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.product_config.contracts import (
    ConfigAuditEvent,
    ConfigAuditOperation,
    ConfigMigrationReceipt,
    ModelProfile,
    ProductConfigSnapshot,
    ProductConfigV2,
    ProviderFallbackDecision,
    config_audit_event_digest,
    provider_fallback_decision_digest,
)
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    readonly_database,
)

# 写入新库的存储版本（记在`product_config_metadata`表里）；库里记录的版本与它不同就拒绝打开，
# 报`product_config_store_version`。
_SCHEMA_VERSION = "1"


def _is_link_or_junction(path: Path) -> bool:
    """判断路径本身是否是符号链接，或Windows上的目录联接（junction）；只看最后一级，不跟随。

    Args:
        path: 要检查的路径；不存在时两项判断都为假。

    Returns:
        是符号链接或目录联接时为True；`Path`没有`is_junction`方法的Python版本上只判断符号链接。
    """
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


class SQLiteProductConfigStore:
    """保存不含Secret值的配置快照、激活事实与Fallback Hash链。

    一个SQLite文件里有三类数据：按内容摘要去重的配置快照；唯一的活动指针（活动配置加活动
    Profile）；两条只追加的Hash链（配置审计事件、Provider Fallback决策）。每个写方法是一个
    `BEGIN IMMEDIATE`事务，开头先重新读出并核对整条审计链，发现损坏即拒绝写入。

    实例持有一个同步连接，没有内部锁，不跨线程共享；用完调用`close`或放在`with`里。
    多个进程可以同时打开同一个库，写入由SQLite的写锁串行。只读模式不创建文件、不建表。

    表结构（全部是`STRICT`表）：
    - `product_config_snapshots`：配置快照，主键是配置内容摘要，另存源文件摘要与快照JSON；
    - `product_config_events`、`product_config_event_head`：配置审计链的事件与唯一链头；
    - `product_config_active`：唯一一行活动指针，外键指向快照表；
    - `provider_fallback_events`、`provider_fallback_head`：Fallback决策链的事件与唯一链头。

    Attributes:
        path: 数据库文件的绝对路径（构造时按当前工作目录绝对化，不解析链接）。
    """

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        """打开状态库；读写模式下必要时创建文件、表和存储版本记录。

        Args:
            path: 数据库文件路径。读写模式要求父目录与文件都不是链接，POSIX上还要求归当前用户
                所有且权限分别为0700与0600；父目录不存在时创建。
            read_only: 只读打开已有的库：不创建、不建表、不核对存储版本。

        Raises:
            KernelError: `product_config_store_permissions`，路径权限或身份不安全；
                `product_config_store_version`，库的存储版本不受支持。
            sqlite3.Error: 数据库无法打开或初始化。
        """
        self.path = Path(path).absolute()
        self._closed = False
        if read_only:
            self._db = readonly_database(self.path)
            return
        _prepare_path(self.path)
        self._db = open_private_database(self.path)
        try:
            self._initialize()
        except BaseException:
            self._db.close()
            self._closed = True
            raise

    def _initialize(self) -> None:
        """核对或写入存储版本，并创建尚不存在的六张表；已有的表与数据不变。

        Raises:
            KernelError: `product_config_store_version`，库里记录的存储版本不是`_SCHEMA_VERSION`。
            sqlite3.Error: 建表失败。
        """
        ensure_schema_version(
            self._db,
            metadata_table="product_config_metadata",
            current=_SCHEMA_VERSION,
            mismatch=KernelError("product_config_store_version", "产品配置存储版本不受支持"),
        )
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS product_config_snapshots (
                config_sha256 TEXT PRIMARY KEY,
                source_sha256 TEXT NOT NULL,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE TABLE IF NOT EXISTS product_config_events (
                sequence INTEGER PRIMARY KEY,
                digest TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE TABLE IF NOT EXISTS product_config_event_head (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                sequence INTEGER NOT NULL,
                digest TEXT NOT NULL
            ) STRICT;
            CREATE TABLE IF NOT EXISTS product_config_active (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                config_sha256 TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                FOREIGN KEY(config_sha256) REFERENCES product_config_snapshots(config_sha256)
            ) STRICT;
            CREATE TABLE IF NOT EXISTS provider_fallback_events (
                sequence INTEGER PRIMARY KEY,
                digest TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL
            ) STRICT;
            CREATE TABLE IF NOT EXISTS provider_fallback_head (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                sequence INTEGER NOT NULL,
                digest TEXT NOT NULL
            ) STRICT;
            """
        )

    def save_snapshot(self, snapshot: ProductConfigSnapshot) -> ProductConfigSnapshot:
        """保存一份配置快照；第一次保存时在审计链上追加一个`loaded`事件。

        幂等：同一内容摘要的快照已存在时不写入、不追加事件，返回库里已有的那份（它的
        `loaded_at`是首次保存的时间）。

        流程（在一个`BEGIN IMMEDIATE`事务里）：
        1. 读出并核对整条配置审计链；
        2. 按配置摘要查已有快照：有且内容相同则提交并返回它，内容不同则报损坏；
        3. 没有时插入快照并追加`loaded`事件，然后提交。
        任何异常都回滚整个事务，库保持原样。

        Args:
            snapshot: 要保存的配置快照；先经JSON往返按合同重新校验。

        Returns:
            库里的快照：已存在时是库里那份，新保存时是按合同重新校验后的快照副本。

        Raises:
            KernelError: `product_config_store_corrupt`，审计链损坏，或该摘要下已有内容不同的快照。
            pydantic.ValidationError: 传入的快照不满足合同。
            sqlite3.Error: 数据库读写失败（含等待写锁超时）。
        """
        checked = ProductConfigSnapshot.model_validate_json(snapshot.model_dump_json())
        try:
            self._db.execute("BEGIN IMMEDIATE")
            # 1. 读出并核对整条配置审计链（损坏即抛出）。
            self.config_events()
            row = self._db.execute(
                "SELECT source_sha256, payload FROM product_config_snapshots "
                "WHERE config_sha256 = ?",
                (checked.config_sha256,),
            ).fetchone()
            # 2. 同一摘要已有快照：内容相同则沿用库里那份，不追加事件。
            if row is not None:
                existing = self._snapshot_row(row, checked.config_sha256)
                if existing.config != checked.config:
                    raise KernelError("product_config_store_corrupt", "配置摘要碰撞或正文损坏")
                self._db.execute("COMMIT")
                return existing
            # 3. 新快照：插入并追加`loaded`事件，然后提交。
            self._insert_snapshot(checked)
            self._append_config_event(
                operation="loaded",
                config_sha256=checked.config_sha256,
            )
            self._db.execute("COMMIT")
            return checked.model_copy(deep=True)
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def record_migration(
        self, receipt: ConfigMigrationReceipt, snapshot: ProductConfigSnapshot
    ) -> ConfigAuditEvent:
        """把一次迁移记入审计链（`migrated`事件），并确保迁移后的配置快照已保存。

        不幂等：每次调用都追加一个事件。

        Args:
            receipt: 迁移收据；它的目标文件摘要必须等于快照的文件摘要。
            snapshot: 迁移后重新读入的配置快照。

        Returns:
            追加的`migrated`事件，其中记有迁移收据的摘要。

        Raises:
            KernelError: `product_config_migration_mismatch`，收据与快照不是同一个文件；
                `product_config_store_corrupt`，审计链或已有快照损坏。
            pydantic.ValidationError: 收据或快照不满足合同。
        """
        checked_receipt = ConfigMigrationReceipt.model_validate_json(receipt.model_dump_json())
        checked_snapshot = ProductConfigSnapshot.model_validate_json(snapshot.model_dump_json())
        if checked_receipt.target_sha256 != checked_snapshot.source_sha256:
            raise KernelError("product_config_migration_mismatch", "迁移收据与配置快照不匹配")
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self.config_events()
            row = self._db.execute(
                "SELECT source_sha256, payload FROM product_config_snapshots "
                "WHERE config_sha256 = ?",
                (checked_snapshot.config_sha256,),
            ).fetchone()
            if row is None:
                self._insert_snapshot(checked_snapshot)
            elif self._snapshot_row(row, checked_snapshot.config_sha256).config != (
                checked_snapshot.config
            ):
                raise KernelError("product_config_store_corrupt", "迁移配置快照损坏")
            event = self._append_config_event(
                operation="migrated",
                config_sha256=checked_snapshot.config_sha256,
                migration_receipt_sha256=checked_receipt.receipt_sha256,
            )
            self._db.execute("COMMIT")
            return event
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def activate(
        self,
        snapshot: ProductConfigSnapshot,
        profile_id: str,
        *,
        expected_active_sha256: str | None,
        expected_active_profile: str | None = None,
    ) -> ConfigAuditEvent | None:
        """把活动指针切换到给定的配置快照和Profile（比较并交换）。

        快照尚未保存时先保存（追加`loaded`事件）。目标与当前活动指针相同时什么都不做；
        否则当前指针必须等于调用方给出的期望值，切换后追加`activated`事件。

        Args:
            snapshot: 要激活的配置快照。
            profile_id: 要激活的Profile，必须存在于该配置且回退链有效。
            expected_active_sha256: 调用方认为的当前活动配置摘要；尚无活动配置时为None。
            expected_active_profile: 调用方认为的当前活动Profile；尚无活动配置时为None。

        Returns:
            追加的`activated`事件；目标已经是活动指针时为None。

        Raises:
            KernelError: `product_profile_not_found`，Profile不在该配置里；
                `product_config_conflict`，当前活动指针与期望不符；
                `product_config_store_corrupt`，审计链、快照或活动指针损坏。
        """
        # 事务之前先确认Profile存在且回退链可以展开，不合法时不碰数据库。
        checked = ProductConfigSnapshot.model_validate_json(snapshot.model_dump_json())
        try:
            checked.config.profile_chain(profile_id)
        except ValueError:
            raise KernelError("product_profile_not_found", "待激活Profile不存在") from None
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self.config_events()
            row = self._db.execute(
                "SELECT source_sha256, payload FROM product_config_snapshots "
                "WHERE config_sha256 = ?",
                (checked.config_sha256,),
            ).fetchone()
            if row is None:
                self._insert_snapshot(checked)
                self._append_config_event(
                    operation="loaded",
                    config_sha256=checked.config_sha256,
                )
            elif self._snapshot_row(row, checked.config_sha256).config != checked.config:
                raise KernelError("product_config_store_corrupt", "待激活配置快照损坏")
            # 比较并交换：目标已是活动指针时不做事；否则当前指针（尚无时按(None, None)）
            # 必须等于调用方的期望值。
            active = self._db.execute(
                "SELECT config_sha256, profile_id FROM product_config_active WHERE singleton = 1"
            ).fetchone()
            if active is not None:
                active = self._validated_active(active)
            if active is not None and active == (checked.config_sha256, profile_id):
                self._db.execute("COMMIT")
                return None
            current = (None, None) if active is None else active
            expected = (expected_active_sha256, expected_active_profile)
            if current != expected:
                raise KernelError("product_config_conflict", "活动配置摘要与切换前提不一致")
            self._db.execute(
                "INSERT INTO product_config_active VALUES (1, ?, ?) "
                "ON CONFLICT(singleton) DO UPDATE SET "
                "config_sha256=excluded.config_sha256, profile_id=excluded.profile_id",
                (checked.config_sha256, profile_id),
            )
            event = self._append_config_event(
                operation="activated",
                config_sha256=checked.config_sha256,
                profile_id=profile_id,
                previous_active_sha256=current[0],
                previous_active_profile=current[1],
            )
            self._db.execute("COMMIT")
            return event
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def active(self) -> tuple[str, str] | None:
        """读出当前的活动指针，并核对它指向的快照与Profile仍然有效。

        Returns:
            （配置摘要，Profile标识）；从未激活过时为None。

        Raises:
            KernelError: `product_config_store_corrupt`，指针指向的快照损坏或其中没有该Profile；
                `product_config_not_found`，指针指向的快照不存在。
        """
        row = self._db.execute(
            "SELECT config_sha256, profile_id FROM product_config_active WHERE singleton = 1"
        ).fetchone()
        if row is None:
            return None
        return self._validated_active(row)

    def load_snapshot(self, config_sha256: str) -> ProductConfigSnapshot:
        """按内容摘要读出一份配置快照。

        Args:
            config_sha256: 配置内容的规范摘要（快照表的主键）。

        Returns:
            还原并核对过两个摘要的配置快照。

        Raises:
            KernelError: `product_config_not_found`，没有这份快照；
                `product_config_store_corrupt`，快照正文损坏或与索引列不一致。
        """
        row = self._db.execute(
            "SELECT source_sha256, payload FROM product_config_snapshots WHERE config_sha256 = ?",
            (config_sha256,),
        ).fetchone()
        if row is None:
            raise KernelError("product_config_not_found", "产品配置快照不存在")
        return self._snapshot_row(row, config_sha256)

    def config_events(self) -> tuple[ConfigAuditEvent, ...]:
        """读出整条配置审计链，并核对序号连续、前后摘要相接、链头记录与最后一个事件一致。

        Returns:
            按序号从 1 开始排列的全部审计事件；链为空时为空元组。

        Raises:
            KernelError: `product_config_store_corrupt`，事件正文、链或链头损坏。
        """
        rows = self._db.execute(
            "SELECT sequence, digest, payload FROM product_config_events ORDER BY sequence"
        ).fetchall()
        head = self._db.execute(
            "SELECT sequence, digest FROM product_config_event_head WHERE singleton = 1"
        ).fetchone()
        try:
            events = tuple(ConfigAuditEvent.model_validate_json(row[2]) for row in rows)
        except (ValidationError, ValueError, TypeError):
            raise KernelError("product_config_store_corrupt", "配置事件正文损坏") from None
        self._verify_chain(rows, events, head)
        return events

    def record_fallback(
        self,
        *,
        config_sha256: str,
        thread_id: UUID,
        turn_id: UUID,
        step: int,
        from_profile: str,
        from_provider: str,
        to_profile: str,
        to_provider: str,
        failure_code: Literal["transport", "rate_limit", "provider_internal"],
    ) -> ProviderFallbackDecision:
        """在Fallback链上追加一条“从一个Profile改用另一个Profile”的决策。

        追加前核对两条链完好，并确认这次切换是该配置某条回退链上相邻的两项，
        且两个Provider分别是这两个Profile所属的Provider。

        Args:
            config_sha256: 决策所依据的配置快照摘要；快照必须已保存。
            thread_id: 发生切换的会话。
            turn_id: 发生切换的Turn。
            step: 该Turn里的第几步模型请求，从 1 开始。
            from_profile: 失败的候选Profile。
            from_provider: 失败候选所属的Provider。
            to_profile: 接下来要用的候选Profile。
            to_provider: 接下来候选所属的Provider。
            failure_code: 导致切换的失败种类：`transport`传输失败，`rate_limit`限流，
                `provider_internal`服务端内部错误。

        Returns:
            追加的Fallback决策；`response_exposed`与`tool_call_exposed`固定为False。

        Raises:
            KernelError: `product_config_not_found`，快照不存在；
                `product_config_fallback_invalid`，切换不属于该配置的回退图；
                `product_config_store_corrupt`，任一条链或快照损坏。
        """
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self.config_events()
            self.fallback_events()
            snapshot = self.load_snapshot(config_sha256)
            is_configured = _is_configured_fallback(
                snapshot.config,
                from_profile=from_profile,
                from_provider=from_provider,
                to_profile=to_profile,
                to_provider=to_provider,
            )
            if not is_configured:
                raise KernelError("product_config_fallback_invalid", "Fallback决策不属于配置图")
            # 先用全零占位摘要构造候选决策，再按候选内容求真实摘要并经合同校验。
            sequence, previous = _next_fallback_position(self._db)
            candidate = ProviderFallbackDecision.model_construct(
                _fields_set=None,
                sequence=sequence,
                config_sha256=config_sha256,
                thread_id=thread_id,
                turn_id=turn_id,
                step=step,
                from_profile=from_profile,
                from_provider=from_provider,
                to_profile=to_profile,
                to_provider=to_provider,
                failure_code=failure_code,
                response_exposed=False,
                tool_call_exposed=False,
                previous_digest=previous,
                occurred_at=utc_now(),
                digest="0" * 64,
            )
            event = ProviderFallbackDecision(
                **candidate.model_dump(exclude={"digest"}),
                digest=provider_fallback_decision_digest(candidate),
            )
            _insert_fallback_event(self._db, sequence, event)
            self._db.execute("COMMIT")
            return event
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise

    def fallback_events(self) -> tuple[ProviderFallbackDecision, ...]:
        """读出整条Fallback决策链，并按与配置审计链相同的规则核对。

        Returns:
            按序号从 1 开始排列的全部Fallback决策；链为空时为空元组。

        Raises:
            KernelError: `product_config_store_corrupt`，事件正文、链或链头损坏。
        """
        rows = self._db.execute(
            "SELECT sequence, digest, payload FROM provider_fallback_events ORDER BY sequence"
        ).fetchall()
        head = self._db.execute(
            "SELECT sequence, digest FROM provider_fallback_head WHERE singleton = 1"
        ).fetchone()
        try:
            events = tuple(ProviderFallbackDecision.model_validate_json(row[2]) for row in rows)
        except (ValidationError, ValueError, TypeError):
            raise KernelError("product_config_store_corrupt", "Fallback事件正文损坏") from None
        self._verify_chain(rows, events, head)
        return events

    def _insert_snapshot(self, snapshot: ProductConfigSnapshot) -> None:
        """在调用方已开启的事务里插入一行快照；不提交、不追加事件。

        Args:
            snapshot: 已校验的配置快照；按配置摘要、源文件摘要与快照JSON三列写入。

        Raises:
            sqlite3.IntegrityError: 同一配置摘要的快照已存在。
        """
        self._db.execute(
            "INSERT INTO product_config_snapshots VALUES (?, ?, ?)",
            (
                snapshot.config_sha256,
                snapshot.source_sha256,
                snapshot.model_dump_json(warnings="error"),
            ),
        )

    def _validated_active(self, row: tuple[object, ...]) -> tuple[str, str]:
        """核对活动指针的一行：指向的快照可读，且其中有这个Profile并能展开回退链。

        Args:
            row: `product_config_active`表的一行（配置摘要，Profile标识）。

        Returns:
            核对过的（配置摘要，Profile标识）。

        Raises:
            KernelError: `product_config_store_corrupt`，列数或列类型不对、快照损坏，或Profile
                不在快照里；`product_config_not_found`，指向的快照不存在。
        """
        if len(row) != 2 or not isinstance(row[0], str) or not isinstance(row[1], str):
            raise KernelError("product_config_store_corrupt", "活动配置索引损坏")
        snapshot = self.load_snapshot(row[0])
        try:
            snapshot.config.profile_chain(row[1])
        except ValueError:
            raise KernelError("product_config_store_corrupt", "活动Profile索引损坏") from None
        return row[0], row[1]

    def _snapshot_row(self, row: tuple[object, ...], config_sha256: str) -> ProductConfigSnapshot:
        """把快照表的一行还原成快照，并核对正文里的两个摘要与索引列一致。

        Args:
            row: 快照表的一行（源文件摘要，快照JSON）。
            config_sha256: 查询这一行所用的配置摘要（主键）。

        Returns:
            还原出的配置快照。

        Raises:
            KernelError: `product_config_store_corrupt`，列数或列类型不对、JSON不满足合同，或
                正文里的配置摘要、源文件摘要与索引列不一致。
        """
        if len(row) != 2 or not isinstance(row[0], str) or not isinstance(row[1], str):
            raise KernelError("product_config_store_corrupt", "配置快照列类型损坏")
        try:
            snapshot = ProductConfigSnapshot.model_validate_json(row[1])
        except (ValidationError, ValueError, TypeError):
            raise KernelError("product_config_store_corrupt", "配置快照正文损坏") from None
        if snapshot.config_sha256 != config_sha256 or snapshot.source_sha256 != row[0]:
            raise KernelError("product_config_store_corrupt", "配置快照索引与正文不一致")
        return snapshot

    def _append_config_event(
        self,
        *,
        operation: ConfigAuditOperation,
        config_sha256: str,
        profile_id: str | None = None,
        previous_active_sha256: str | None = None,
        previous_active_profile: str | None = None,
        migration_receipt_sha256: str | None = None,
    ) -> ConfigAuditEvent:
        """在调用方已开启的事务里追加一个审计事件并推进链头；不提交。

        新事件的序号是链头序号加 1（链为空时为 1），前驱摘要是链头摘要（链为空时为None）；
        先用全零占位摘要构造候选事件，再按候选内容求真实摘要并经合同校验。

        Args:
            operation: 事件种类：`loaded`、`activated`或`migrated`。
            config_sha256: 事件涉及的配置快照摘要。
            profile_id: `activated`事件激活的Profile；其他事件为None。
            previous_active_sha256: `activated`事件切换前的活动配置摘要；此前没有时为None。
            previous_active_profile: `activated`事件切换前的活动Profile；此前没有时为None。
            migration_receipt_sha256: `migrated`事件对应迁移收据的摘要；其他事件为None。

        Returns:
            已写入的审计事件。

        Raises:
            pydantic.ValidationError: 字段组合不满足`ConfigAuditEvent`合同。
            sqlite3.Error: 写入失败。
        """
        row = self._db.execute(
            "SELECT sequence, digest FROM product_config_event_head WHERE singleton = 1"
        ).fetchone()
        # 新事件的序号与前驱摘要取自链头；链为空时从 1 开始、没有前驱。
        sequence = 1 if row is None else row[0] + 1
        previous = None if row is None else row[1]
        # 先以全零摘要构造未校验的候选，再按候选内容求真实摘要并完整校验。
        candidate = ConfigAuditEvent.model_construct(
            _fields_set=None,
            sequence=sequence,
            operation=operation,
            config_sha256=config_sha256,
            profile_id=profile_id,
            previous_active_sha256=previous_active_sha256,
            previous_active_profile=previous_active_profile,
            migration_receipt_sha256=migration_receipt_sha256,
            previous_digest=previous,
            occurred_at=utc_now(),
            digest="0" * 64,
        )
        event = ConfigAuditEvent(
            **candidate.model_dump(exclude={"digest"}),
            digest=config_audit_event_digest(candidate),
        )
        self._db.execute(
            "INSERT INTO product_config_events VALUES (?, ?, ?)",
            (sequence, event.digest, event.model_dump_json(warnings="error")),
        )
        self._db.execute(
            "INSERT INTO product_config_event_head VALUES (1, ?, ?) "
            "ON CONFLICT(singleton) DO UPDATE SET sequence=excluded.sequence, "
            "digest=excluded.digest",
            (sequence, event.digest),
        )
        return event

    @staticmethod
    def _verify_chain(
        rows: Sequence[tuple[object, ...]],
        events: Sequence[ConfigAuditEvent | ProviderFallbackDecision],
        head: tuple[object, ...] | None,
    ) -> None:
        """核对一条Hash链完好，否则报`product_config_store_corrupt`。

        要求：行序号从1连续，索引列的摘要与正文一致，每个事件接在前一个之后，链头记录的
        序号与摘要就是最后一个事件的。

        Args:
            rows: 事件表按序号排列的全部行（序号，摘要，正文JSON）。
            events: 由`rows`正文逐行解析出的事件，与`rows`一一对应。
            head: 链头表的唯一一行（序号，摘要）；链头不存在时为None。

        Raises:
            KernelError: `product_config_store_corrupt`，任一条要求不满足。
            ValueError: `rows`与`events`长度不同（`zip(strict=True)`）。
        """
        previous: str | None = None
        for index, (row, event) in enumerate(zip(rows, events, strict=True), start=1):
            if (
                row[0] != index
                or row[1] != event.digest
                or event.sequence != index
                or event.previous_digest != previous
            ):
                raise KernelError("product_config_store_corrupt", "产品配置事件链损坏")
            previous = event.digest
        if (not events) != (head is None):
            raise KernelError("product_config_store_corrupt", "产品配置事件头缺失")
        if events and (head is None or head[0] != len(events) or head[1] != previous):
            raise KernelError("product_config_store_corrupt", "产品配置事件头与链不一致")

    def close(self) -> None:
        """关闭数据库连接；可重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> Self:
        """进入`with`块，返回实例本身；连接已在构造时打开。"""
        return self

    def __exit__(self, *_: object) -> None:
        """离开`with`块时关闭连接；不吞掉异常。"""
        self.close()


def _prepare_path(path: Path) -> None:
    """创建（如不存在）并核对状态库的父目录与文件，不安全时报`product_config_store_permissions`。

    父目录不能是链接，文件必须是没有硬链接的普通文件；POSIX上两者都须归当前用户所有，
    权限分别为0700与0600。文件以独占方式预先创建，之后SQLite打开的就是这个已核对的文件。

    Args:
        path: 状态库文件的绝对路径。

    Raises:
        KernelError: `product_config_store_permissions`，父目录或文件不满足上述要求，或创建失败。
    """
    try:
        _ensure_private_parent(path.parent)
        if not path.exists() and not _is_link_or_junction(path):
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags, 0o600)
            os.close(descriptor)
        _require_private_file(path)
    except OSError:
        raise KernelError(
            "product_config_store_permissions",
            "产品配置存储路径权限或身份不安全",
        ) from None


def _ensure_private_parent(parent: Path) -> None:
    """确保状态库的父目录存在且私有；不安全时抛出`OSError`，由调用方换成存储权限错误。

    父目录已存在（含悬空链接）时，必须是目录且不是符号链接或目录联接；不存在时按`0700`逐级创建。
    POSIX上父目录还须属于当前用户且权限恰为`0700`。已有目录的权限不会被修改。

    Args:
        parent: 状态库文件的父目录。

    Raises:
        OSError: 父目录不满足上述要求，或创建、读取属性失败。
    """
    if parent.exists() or _is_link_or_junction(parent):
        parent_stat = parent.lstat()
        if not stat.S_ISDIR(parent_stat.st_mode) or _is_link_or_junction(parent):
            raise OSError
    else:
        parent.mkdir(parents=True, mode=0o700)
        parent_stat = parent.lstat()
    if os.name == "posix" and (
        parent_stat.st_uid != os.getuid() or stat.S_IMODE(parent_stat.st_mode) != 0o700
    ):
        raise OSError


def _require_private_file(path: Path) -> None:
    """要求状态库文件本身（不跟随链接）是只有一个硬链接的普通文件，否则抛出`OSError`。

    POSIX上文件还须属于当前用户且权限恰为`0600`。

    Args:
        path: 状态库文件路径。

    Raises:
        OSError: 文件不满足上述要求，或读取属性失败（含文件不存在）。
    """
    file_stat = path.lstat()
    if (
        not stat.S_ISREG(file_stat.st_mode)
        or file_stat.st_nlink != 1
        or (
            os.name == "posix"
            and (file_stat.st_uid != os.getuid() or stat.S_IMODE(file_stat.st_mode) != 0o600)
        )
    ):
        raise OSError


def _is_configured_fallback(
    config: ProductConfigV2,
    *,
    from_profile: str,
    from_provider: str,
    to_profile: str,
    to_provider: str,
) -> bool:
    """判断“从`from_profile`改用`to_profile`”是否是配置回退图里的一次合法切换。

    要求：两个Profile都存在，各自属于给定的Provider；并且从某个Profile展开的回退链（`profile_chain`）
    里，`from_profile`后面紧跟着`to_profile`。按`config.profiles`的顺序逐条展开回退链，找到一条
    即停止。

    Args:
        config: 决策所依据的v2配置。
        from_profile: 失败的候选Profile。
        from_provider: 声称`from_profile`所属的Provider。
        to_profile: 接下来要用的候选Profile。
        to_provider: 声称`to_profile`所属的Provider。

    Returns:
        上述条件全部成立时为True，否则为False。
    """
    profiles = {item.profile_id: item for item in config.profiles}
    source = profiles.get(from_profile)
    target = profiles.get(to_profile)
    if (
        source is None
        or target is None
        or source.provider_id != from_provider
        or target.provider_id != to_provider
    ):
        return False
    chains = (config.profile_chain(profile.profile_id) for profile in config.profiles)
    return any(_is_adjacent_in_chain(chain, from_profile, to_profile) for chain in chains)


def _is_adjacent_in_chain(chain: tuple[ModelProfile, ...], first: str, second: str) -> bool:
    """判断回退链`chain`里是否有一处`first`后面紧跟着`second`。

    Args:
        chain: 一条展开后的回退链，按尝试顺序排列。
        first: 前一个Profile标识。
        second: 紧随其后的Profile标识。

    Returns:
        存在相邻的（`first`，`second`）时为True；链短于 2 项时为False。
    """
    return any(
        left.profile_id == first and right.profile_id == second for left, right in pairwise(chain)
    )


def _next_fallback_position(db: sqlite3.Connection) -> tuple[int, str | None]:
    """读出Fallback链头，返回下一个决策的序号与前驱摘要。

    Args:
        db: 已开启事务的数据库连接。

    Returns:
        （链头序号加 1，链头摘要）；链为空时为`(1, None)`。
    """
    row = db.execute(
        "SELECT sequence, digest FROM provider_fallback_head WHERE singleton = 1"
    ).fetchone()
    sequence = 1 if row is None else row[0] + 1
    previous = None if row is None else row[1]
    return sequence, previous


def _insert_fallback_event(
    db: sqlite3.Connection, sequence: int, event: ProviderFallbackDecision
) -> None:
    """在调用方已开启的事务里写入一条Fallback决策并把链头推进到它；不提交。

    Args:
        db: 已开启事务的数据库连接。
        sequence: 决策序号，必须等于`event.sequence`。
        event: 已校验的Fallback决策。

    Raises:
        sqlite3.Error: 写入失败（含序号或摘要重复）。
    """
    db.execute(
        "INSERT INTO provider_fallback_events VALUES (?, ?, ?)",
        (sequence, event.digest, event.model_dump_json(warnings="error")),
    )
    db.execute(
        "INSERT INTO provider_fallback_head VALUES (1, ?, ?) "
        "ON CONFLICT(singleton) DO UPDATE SET sequence=excluded.sequence, "
        "digest=excluded.digest",
        (sequence, event.digest),
    )
