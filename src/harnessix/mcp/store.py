"""以SQLite保存不可变MCP目录、连接快照和Hash链连接事件。

三张表：`mcp_catalog_snapshots`（每个服务端每一代目录一行，只插入不修改）、
`mcp_connection_events`（连接状态的每次迁移，按服务端形成Hash链）、`mcp_connection_snapshots`
（每个服务端当前状态的投影）。一次状态迁移在一个事务里写入事件、更新投影，需要时一并写入新目录；
返回时已经提交并落盘。读取时投影、最后一条事件与所引用的目录相互核对，不一致即报存储损坏。

本模块不连接服务端，也不判断Tool是否可信。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.mcp.contracts import (
    McpCatalogSnapshot,
    McpConnectionEvent,
    McpConnectionSnapshot,
    McpConnectionState,
    build_mcp_connection_event,
)
from harnessix.sqlite_database import (
    ensure_schema_version,
    open_private_database,
    prepare_private_parent,
)

# 本Store的存储版本；库里记的是其他版本时拒绝打开。
_SCHEMA_VERSION = "1"


class SQLiteMcpStore:
    """MCP目录不可变快照、连接投影和Hash链事件。

    本对象持有一个SQLite连接，只在创建它的线程上使用；用完须`close`，或用作上下文管理器。

    连接状态机（每次迁移追加一条事件，并在同一事务里更新投影）：
    - 无记录 → `connecting`：`begin_connect`首次连接；
    - `failed`、`closed`、`schema_changed` → `connecting`：`begin_connect`重新连接；
    - `connecting` → `connected`：`connected`，同时写入新一代目录；
    - `connected` → `schema_changed`：`schema_changed`，同时写入服务端的新目录，错误码为
      `mcp_tool_schema_changed`；
    - `connecting`、`connected`、`schema_changed`、`failed` → `failed`：`failed`；
      `recover_interrupted`用它把旧进程遗留的`connecting`与`connected`记为失败；
    - `connected`、`schema_changed`、`failed` → `closed`：`closed`。

    其余迁移都以`mcp_connection_state_conflict`拒绝，例如正在连接或已经连接的服务端不能再次
    开始连接，已经关闭的连接不能记为失败。
    """

    def __init__(self, path: str | Path) -> None:
        """打开（必要时创建）库并建表；存储版本不受支持时按`mcp_store_version`失败。

        流程：
        1. 创建父目录（POSIX上权限收为`0700`）；
        2. 以私有权限打开数据库连接；
        3. 核对存储版本并建表；这一步的任何失败（含被取消）都先关闭连接再向上抛出。

        Args:
            path: SQLite数据库文件的路径，父目录不存在时创建。

        Raises:
            KernelError: 库中记录的存储版本不是`_SCHEMA_VERSION`时为`mcp_store_version`。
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

        `mcp_catalog_snapshots`以（服务端标识，代次）为主键保存目录JSON；
        `mcp_connection_snapshots`每个服务端一行当前投影；`mcp_connection_events`以（服务端标识，
        序号）为主键保存事件JSON，事件摘要全局唯一。

        Raises:
            KernelError: 存储版本不受支持时为`mcp_store_version`。
        """
        ensure_schema_version(
            self._db,
            metadata_table="mcp_metadata",
            current=_SCHEMA_VERSION,
            mismatch=KernelError("mcp_store_version", "MCP存储版本不受支持"),
        )
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS mcp_catalog_snapshots (
                server_id TEXT NOT NULL,
                generation INTEGER NOT NULL,
                catalog_digest TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(server_id, generation)
            ) STRICT;
            CREATE TABLE IF NOT EXISTS mcp_connection_snapshots (
                server_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                generation INTEGER NOT NULL,
                catalog_digest TEXT,
                last_event_digest TEXT NOT NULL,
                error_code TEXT,
                updated_at TEXT NOT NULL
            ) STRICT;
            CREATE TABLE IF NOT EXISTS mcp_connection_events (
                server_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                digest TEXT NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(server_id, sequence),
                UNIQUE(digest)
            ) STRICT;
            """
        )

    def begin_connect(self, server_id: str) -> McpConnectionSnapshot:
        """把服务端记为connecting，返回新的连接投影。

        首次出现的服务端直接建立记录；已有记录时只能从failed、closed或schema_changed重新连接。

        Args:
            server_id: 服务端标识。

        Returns:
            迁移之后的连接投影，状态为connecting，仍引用上一次的目录（首次连接时没有目录）。

        Raises:
            KernelError: `mcp_connection_state_conflict`——该服务端正在连接或已经连接。
        """
        current = self._load_optional(server_id)
        if current is None:
            return self._transition(
                server_id,
                expected=(),
                target="connecting",
                catalog=None,
                error_code=None,
            )
        return self._transition(
            server_id,
            expected={"failed", "closed", "schema_changed"},
            target="connecting",
            catalog=None,
            error_code=None,
        )

    def next_generation(self, server_id: str) -> int:
        """该服务端下一份目录应使用的代次：已入库的最大代次加一，从1起。

        Args:
            server_id: 服务端标识。

        Returns:
            下一代代次；还没有目录时为 1。

        Raises:
            KernelError: 查询结果不是整数时为`mcp_store_corrupt`。
        """
        row = self._db.execute(
            "SELECT COALESCE(MAX(generation), 0) FROM mcp_catalog_snapshots WHERE server_id = ?",
            (server_id,),
        ).fetchone()
        if row is None or type(row[0]) is not int:
            raise KernelError("mcp_store_corrupt", "MCP目录代次索引损坏")
        return row[0] + 1

    def connected(self, catalog: McpCatalogSnapshot) -> McpConnectionSnapshot:
        """把connecting的连接记为connected，并在同一事务里把`catalog`保存为新一代目录。

        Args:
            catalog: 连接建立时捕获的目录，代次必须是`next_generation`的值。

        Returns:
            迁移之后的连接投影，引用这份目录。

        Raises:
            KernelError: `mcp_connection_state_conflict`、`mcp_catalog_conflict`（目录的代次不是
                下一代，或与并发写入冲突）。
        """
        return self._transition(
            catalog.server.server_id,
            expected={"connecting"},
            target="connected",
            catalog=catalog,
            error_code=None,
        )

    def schema_changed(self, catalog: McpCatalogSnapshot) -> McpConnectionSnapshot:
        """把connected的连接记为schema_changed，并把服务端的新目录保存为新一代。

        错误码固定为`mcp_tool_schema_changed`；可能的失败与`connected`相同。

        Args:
            catalog: 调用前刷新时捕获的新目录，代次必须是`next_generation`的值。

        Returns:
            迁移之后的连接投影，引用新目录。

        Raises:
            KernelError: 连接不是connected时为`mcp_connection_state_conflict`；代次冲突时为
                `mcp_catalog_conflict`。
        """
        return self._transition(
            catalog.server.server_id,
            expected={"connected"},
            target="schema_changed",
            catalog=catalog,
            error_code="mcp_tool_schema_changed",
        )

    def failed(self, server_id: str, error_code: str) -> McpConnectionSnapshot:
        """把连接记为failed并记下错误码；投影继续引用最近一份目录。

        已经是failed时再追加一条failed事件；closed的连接不能记为failed
        （`mcp_connection_state_conflict`）。

        Args:
            server_id: 服务端标识。
            error_code: 失败原因的错误码，小写字母开头，只含小写字母、数字与下划线，最长 128
                个字符。

        Returns:
            迁移之后的连接投影。

        Raises:
            KernelError: 服务端没有记录或当前是closed时为`mcp_connection_state_conflict`。
            pydantic.ValidationError: 错误码格式不符合事件合同时抛出。
        """
        return self._transition(
            server_id,
            expected={"connecting", "connected", "schema_changed", "failed"},
            target="failed",
            catalog=None,
            error_code=error_code,
        )

    def closed(self, server_id: str) -> McpConnectionSnapshot:
        """把连接记为closed；只能从connected、schema_changed或failed关闭。

        Args:
            server_id: 服务端标识。

        Returns:
            迁移之后的连接投影。

        Raises:
            KernelError: 当前状态是connecting或closed、或没有记录时为
                `mcp_connection_state_conflict`。
        """
        return self._transition(
            server_id,
            expected={"connected", "schema_changed", "failed"},
            target="closed",
            catalog=None,
            error_code=None,
        )

    def recover_interrupted(self) -> tuple[str, ...]:
        """把库里仍是connecting或connected的连接全部记为failed，返回这些服务端的标识。

        供宿主重新打开一个旧库时使用：这些状态属于已经不存在的进程，错误码记为
        `mcp_host_interrupted`。每个服务端各在自己的事务里迁移；中途失败时，已迁移的服务端保持
        failed，其余不变。

        Returns:
            被记为failed的服务端标识，按标识升序；没有需要恢复的连接时为空元组。

        Raises:
            KernelError: 投影索引中的服务端标识不是字符串时为`mcp_store_corrupt`；单个迁移失败时为
                `failed`的错误码。
        """
        rows = self._db.execute(
            "SELECT server_id FROM mcp_connection_snapshots "
            "WHERE state IN ('connecting', 'connected') ORDER BY server_id"
        ).fetchall()
        recovered: list[str] = []
        for row in rows:
            if not isinstance(row[0], str):
                raise KernelError("mcp_store_corrupt", "MCP连接索引损坏")
            self.failed(row[0], "mcp_host_interrupted")
            recovered.append(row[0])
        return tuple(recovered)

    def load(self, server_id: str) -> McpConnectionSnapshot:
        """返回服务端当前的连接投影，已与最后一条事件和所引用的目录交叉核对。

        Args:
            server_id: 服务端标识。

        Returns:
            服务端当前的连接投影。

        Raises:
            KernelError: `mcp_connection_not_found`、`mcp_store_corrupt`。
        """
        snapshot = self._load_optional(server_id)
        if snapshot is None:
            raise KernelError("mcp_connection_not_found", "MCP连接不存在")
        return snapshot

    def catalog(self, server_id: str, generation: int | None = None) -> McpCatalogSnapshot:
        """返回服务端的一份目录快照；`generation`缺省取连接当前引用的那一代。

        Args:
            server_id: 服务端标识。
            generation: 目录代次；为`None`时取连接投影当前引用的代次。

        Returns:
            校验通过的目录快照，且它的服务端、代次、摘要与索引列一致。

        Raises:
            KernelError: `mcp_catalog_not_found`、`mcp_connection_not_found`、`mcp_store_corrupt`
                （正文损坏，或与索引的服务端、代次、摘要不符）。
        """
        selected = generation
        if selected is None:
            current = self.load(server_id)
            if current.generation == 0:
                raise KernelError("mcp_catalog_not_found", "MCP连接尚无目录快照")
            selected = current.generation
        row = self._db.execute(
            "SELECT catalog_digest, payload FROM mcp_catalog_snapshots "
            "WHERE server_id = ? AND generation = ?",
            (server_id, selected),
        ).fetchone()
        if row is None:
            raise KernelError("mcp_catalog_not_found", "MCP目录快照不存在")
        try:
            catalog = McpCatalogSnapshot.model_validate_json(row[1])
        except (ValidationError, ValueError, TypeError):
            raise KernelError("mcp_store_corrupt", "MCP目录快照损坏") from None
        if (
            catalog.server.server_id != server_id
            or catalog.generation != selected
            or catalog.catalog_sha256 != row[0]
        ):
            raise KernelError("mcp_store_corrupt", "MCP目录索引与正文不一致")
        return catalog

    def events(self, server_id: str) -> tuple[McpConnectionEvent, ...]:
        """返回服务端的全部连接事件，按序号升序。

        返回前核对整条链：序号连续、每条的前序摘要与起始状态衔接上一条，且链尾与当前投影一致。

        Args:
            server_id: 服务端标识。

        Returns:
            全部连接事件，按序号升序。

        Raises:
            KernelError: `mcp_connection_not_found`、`mcp_store_corrupt`。
        """
        current = self.load(server_id)
        rows = self._db.execute(
            "SELECT sequence, digest, payload FROM mcp_connection_events "
            "WHERE server_id = ? ORDER BY sequence",
            (server_id,),
        ).fetchall()
        events = _decode_events(rows)
        last_digest, last_state = _verify_event_chain(server_id, rows, events)
        if (
            len(events) != current.sequence
            or last_digest != current.last_event_digest
            or last_state != current.state
        ):
            raise KernelError("mcp_store_corrupt", "MCP连接事件链与投影不一致")
        return events

    def _load_optional(self, server_id: str) -> McpConnectionSnapshot | None:
        """读取连接投影并核对它与最后一条事件、所引用的目录一致；服务端没有记录时返回`None`。

        核对防止投影被单独改写（例如手工改库把failed改回connected）后被当作可信状态使用。

        Args:
            server_id: 服务端标识。

        Returns:
            核对通过的连接投影；服务端没有记录时为`None`。

        Raises:
            KernelError: 投影行无法解析、找不到最后一条事件、投影与该事件不一致、或引用的目录摘要
                不一致时为`mcp_store_corrupt`；引用的目录缺失时为`mcp_catalog_not_found`。
        """
        row = self._db.execute(
            "SELECT state, sequence, generation, catalog_digest, last_event_digest, "
            "error_code, updated_at FROM mcp_connection_snapshots WHERE server_id = ?",
            (server_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            snapshot = _snapshot_from_row(server_id, row)
            event_row = self._db.execute(
                "SELECT digest, payload FROM mcp_connection_events "
                "WHERE server_id = ? AND sequence = ?",
                (server_id, snapshot.sequence),
            ).fetchone()
            if event_row is None:
                raise ValueError
            event = McpConnectionEvent.model_validate_json(event_row[1])
        except (ValidationError, ValueError, TypeError):
            raise KernelError("mcp_store_corrupt", "MCP连接投影损坏") from None
        if not _projection_matches_event(snapshot, event_row[0], event):
            raise KernelError("mcp_store_corrupt", "MCP连接投影与事件不一致")
        if snapshot.generation:
            catalog = self.catalog(server_id, snapshot.generation)
            if catalog.catalog_sha256 != snapshot.catalog_sha256:
                raise KernelError("mcp_store_corrupt", "MCP连接目录绑定不一致")
        return snapshot

    def _transition(
        self,
        server_id: str,
        *,
        expected: Collection[McpConnectionState],
        target: McpConnectionState,
        catalog: McpCatalogSnapshot | None,
        error_code: str | None,
    ) -> McpConnectionSnapshot:
        """在一个`BEGIN IMMEDIATE`事务里完成一次状态迁移，返回新的投影。

        当前状态必须在`expected`之内；`expected`为空表示服务端还没有记录，此时只能迁移到
        connecting。给出`catalog`时它的代次必须正好是下一代，并与事件、投影一起写入。投影按原序号
        与原事件摘要做条件更新，被别的连接抢先更新时整体回滚。

        步骤（全部在同一个事务里）：
        1. `BEGIN IMMEDIATE`取得写锁，读取并核对当前投影（`_load_optional`）。
        2. 确认迁移允许，得到新事件在链上的位置（`_next_link`）。
        3. 给出`catalog`时写入新一代目录（`_insert_catalog`），投影改为引用它。
        4. 构造新事件，写入新投影（`_write_projection`）与事件行，然后提交。

        任何一步失败都回滚整个事务，库里不留下部分写入：`sqlite3.IntegrityError`（目录代次或
        事件摘要与已有行冲突）转成`mcp_catalog_conflict`，其他异常原样抛出。

        Args:
            server_id: 服务端标识。
            expected: 允许的当前状态集合；为空表示要求服务端还没有记录。
            target: 迁移后的状态。
            catalog: 随迁移写入的新一代目录；为`None`时投影沿用上一条事件引用的目录。
            error_code: 新事件与投影记下的错误码；只有`failed`与`schema_changed`可以非`None`。

        Returns:
            提交之后重新读取并核对的连接投影。

        Raises:
            KernelError: `mcp_connection_state_conflict`、`mcp_catalog_conflict`、
                `mcp_store_corrupt`。
        """
        try:
            self._db.execute("BEGIN IMMEDIATE")
            current = self._load_optional(server_id)
            link = _next_link(current, expected=expected, target=target)
            generation, catalog_digest = link.generation, link.catalog_digest
            if catalog is not None:
                self._insert_catalog(server_id, catalog)
                generation, catalog_digest = catalog.generation, catalog.catalog_sha256
            now = utc_now()
            event = build_mcp_connection_event(
                server_id=server_id,
                sequence=link.sequence,
                from_state=link.from_state,
                to_state=target,
                previous_digest=link.previous_digest,
                occurred_at=now,
                catalog_sha256=catalog_digest,
                error_code=error_code,
            )
            projection = (
                target,
                link.sequence,
                generation,
                catalog_digest,
                event.digest,
                error_code,
                now.isoformat(),
            )
            _write_projection(self._db, server_id, current, projection)
            self._db.execute(
                "INSERT INTO mcp_connection_events VALUES (?, ?, ?, ?)",
                (server_id, link.sequence, event.digest, event.model_dump_json(warnings="error")),
            )
            self._db.execute("COMMIT")
        except sqlite3.IntegrityError:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise KernelError("mcp_catalog_conflict", "MCP目录或连接事件发生冲突") from None
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return self.load(server_id)

    def _insert_catalog(self, server_id: str, catalog: McpCatalogSnapshot) -> None:
        """在当前事务里写入新一代目录；目录不属于该服务端或代次不是下一代时失败。

        Args:
            server_id: 服务端标识。
            catalog: 要写入的目录快照。

        Raises:
            KernelError: `mcp_catalog_conflict`。
        """
        if catalog.server.server_id != server_id or catalog.generation != self.next_generation(
            server_id
        ):
            raise KernelError("mcp_catalog_conflict", "MCP目录代次与连接不一致")
        self._db.execute(
            "INSERT INTO mcp_catalog_snapshots VALUES (?, ?, ?, ?)",
            (
                server_id,
                catalog.generation,
                catalog.catalog_sha256,
                catalog.model_dump_json(warnings="error"),
            ),
        )

    def close(self) -> None:
        """关闭数据库连接；可重复调用。"""
        if not self._closed:
            self._db.close()
            self._closed = True

    def __enter__(self) -> SQLiteMcpStore:
        """进入上下文，返回本对象。"""
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文时关闭连接，不吞掉异常。"""
        self.close()


@dataclass(frozen=True)
class _EventLink:
    """下一条连接事件在服务端事件链上的位置，以及它从上一条事件继承的目录绑定。

    Attributes:
        sequence: 下一条事件的序号；第一条事件为1。
        previous_digest: 上一条事件的摘要；第一条事件为None。
        from_state: 迁移前的状态；第一条事件为None。
        generation: 上一条事件引用的目录代次；还没有目录时为0。
        catalog_digest: 上一条事件引用的目录摘要；还没有目录时为None。
    """

    sequence: int
    previous_digest: str | None
    from_state: McpConnectionState | None
    generation: int
    catalog_digest: str | None


def _next_link(
    current: McpConnectionSnapshot | None,
    *,
    expected: Collection[McpConnectionState],
    target: McpConnectionState,
) -> _EventLink:
    """确认迁移是允许的，返回下一条事件在链上的位置。

    服务端还没有记录时（`current`为None），只有`expected`为空且`target`为`connecting`才允许；
    已有记录时，当前状态必须在`expected`之内。

    Args:
        current: 当前连接投影；服务端没有记录时为`None`。
        expected: 允许的当前状态集合；为空表示要求服务端还没有记录。
        target: 迁移后的状态。

    Returns:
        下一条事件的位置与继承的目录绑定。

    Raises:
        KernelError: `mcp_connection_state_conflict`，迁移不被允许。
    """
    if current is None:
        if expected or target != "connecting":
            raise KernelError("mcp_connection_state_conflict", "MCP连接状态冲突")
        return _EventLink(
            sequence=1, previous_digest=None, from_state=None, generation=0, catalog_digest=None
        )
    if current.state not in expected:
        raise KernelError("mcp_connection_state_conflict", "MCP连接状态冲突")
    return _EventLink(
        sequence=current.sequence + 1,
        previous_digest=current.last_event_digest,
        from_state=current.state,
        generation=current.generation,
        catalog_digest=current.catalog_sha256,
    )


def _write_projection(
    db: sqlite3.Connection,
    server_id: str,
    current: McpConnectionSnapshot | None,
    projection: tuple[object, ...],
) -> None:
    """在当前事务里写入服务端的新投影：第一次插入，之后按原序号与原事件摘要做条件更新。

    条件更新保证读到`current`之后没有别的连接改过这一行；更新到的行数不是1时说明被抢先
    更新，抛出异常，由调用方回滚整个事务。

    Args:
        db: 处在写事务中的连接，由调用方提交或回滚。
        server_id: 服务端标识。
        current: 事务开始时读到的投影；为`None`时插入新行，否则按它的序号与事件摘要做条件更新。
        projection: 按列顺序排列的新投影：状态、序号、目录代次、目录摘要、最后事件摘要、
            错误码、更新时间。

    Raises:
        KernelError: `mcp_connection_state_conflict`，投影已被并发更新。
    """
    if current is None:
        db.execute(
            "INSERT INTO mcp_connection_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (server_id, *projection),
        )
        return
    changed = db.execute(
        "UPDATE mcp_connection_snapshots SET state = ?, sequence = ?, "
        "generation = ?, catalog_digest = ?, last_event_digest = ?, error_code = ?, "
        "updated_at = ? WHERE server_id = ? AND sequence = ? AND last_event_digest = ?",
        (*projection, server_id, current.sequence, current.last_event_digest),
    )
    if changed.rowcount != 1:
        raise KernelError("mcp_connection_state_conflict", "MCP连接并发更新冲突")


def _snapshot_from_row(server_id: str, row: Any) -> McpConnectionSnapshot:
    """把`mcp_connection_snapshots`的一行（不含`server_id`列）解析成连接投影。

    Args:
        server_id: 服务端标识。
        row: 按（状态，序号，代次，目录摘要，最后事件摘要，错误码，更新时间）顺序的列值。

    Returns:
        校验通过的连接投影。

    Raises:
        ValidationError: 列值不符合`McpConnectionSnapshot`。
        TypeError: `updated_at`不是字符串。
        ValueError: `updated_at`不是ISO 8601时间。
    """
    return McpConnectionSnapshot(
        server_id=server_id,
        state=row[0],
        sequence=row[1],
        generation=row[2],
        catalog_sha256=row[3],
        last_event_digest=row[4],
        error_code=row[5],
        updated_at=datetime.fromisoformat(row[6]),
    )


def _projection_matches_event(
    snapshot: McpConnectionSnapshot, stored_digest: object, event: McpConnectionEvent
) -> bool:
    """判断投影与它的最后一条事件一致：摘要、目标状态、序号和目录摘要都相同。

    `stored_digest`是事件行`digest`列的值，它也必须等于投影记下的最后事件摘要。

    Args:
        snapshot: 连接投影。
        stored_digest: 事件行`digest`列的值。
        event: 由该事件行`payload`解析出的事件。

    Returns:
        五项全部相同时返回True，否则返回False。
    """
    return (
        stored_digest == snapshot.last_event_digest
        and event.digest == snapshot.last_event_digest
        and event.to_state == snapshot.state
        and event.sequence == snapshot.sequence
        and event.catalog_sha256 == snapshot.catalog_sha256
    )


def _decode_events(rows: list[Any]) -> tuple[McpConnectionEvent, ...]:
    """解析事件行的`payload`列；任何一行无法解析时按`mcp_store_corrupt`失败。

    Args:
        rows: 按序号升序读出的事件行，每行是（序号，摘要，正文）。

    Returns:
        与`rows`一一对应的事件；没有行时为空元组。

    Raises:
        KernelError: 任何一行无法解析时为`mcp_store_corrupt`。
    """
    try:
        return tuple(McpConnectionEvent.model_validate_json(row[2]) for row in rows)
    except (ValidationError, ValueError, TypeError):
        raise KernelError("mcp_store_corrupt", "MCP连接事件损坏") from None


def _verify_event_chain(
    server_id: str, rows: list[Any], events: tuple[McpConnectionEvent, ...]
) -> tuple[str | None, McpConnectionState | None]:
    """核对事件链的每一环，返回链尾事件的摘要与目标状态；没有事件时两者都是None。

    第`n`条事件（从1开始）必须满足：行的序号列与事件的序号都是`n`，行的摘要列等于事件摘要，
    事件属于`server_id`，事件的前序摘要等于上一条事件的摘要、起始状态等于上一条事件的目标
    状态（第一条事件两者都是None）。

    Args:
        server_id: 期望的服务端标识。
        rows: 按序号升序读出的事件行。
        events: 由`rows`逐行解析出的事件。

    Returns:
        二元组（链尾事件摘要，链尾事件的目标状态）；没有事件时两者都是`None`。

    Raises:
        KernelError: `mcp_store_corrupt`，任何一环不满足。
    """
    previous_digest: str | None = None
    state: McpConnectionState | None = None
    for index, (row, event) in enumerate(zip(rows, events, strict=True), start=1):
        if (
            row[0] != index
            or row[1] != event.digest
            or event.server_id != server_id
            or event.sequence != index
            or event.previous_digest != previous_digest
            or event.from_state != state
        ):
            raise KernelError("mcp_store_corrupt", "MCP连接事件链损坏")
        previous_digest = event.digest
        state = event.to_state
    return previous_digest, state
