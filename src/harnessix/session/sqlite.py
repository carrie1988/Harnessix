"""Session事件存储：以SQLite事务实现对应持久化端口。

`SQLiteSessionStore`实现`session/ports.py`的`SessionStore`，并提供认证历史的读取入口。本模块负责：

- 连接的建立与收敛：打开、回滚、关闭都等到驱动线程结算才返回，取消不会留下打开的文件句柄；
- Schema迁移与库身份核对、WAL模式、单Runtime宿主锁；
- 事务边界：读方法在一个读事务里核对投影与事件日志，写方法以`BEGIN IMMEDIATE`串行化，
  事件、投影及其来源证明在同一事务内提交，提交之后才通知订阅者。

持久性：连接一律`synchronous=FULL`，写方法返回即已落盘；事务中途失败或进程退出时整体回滚。

本模块不负责：事件归约（`agent/reducer.py`）、追加的幂等与CAS判定（`sqlite_append.py`）、来源认证的
签发与验真（`sqlite_publication.py`、`store_publication.py`），以及同库的Artifact与协议请求表。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from importlib.resources import files
from pathlib import Path
from uuid import UUID

import aiosqlite
from pydantic import ValidationError

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.file_lock import acquire_exclusive_file_lock
from harnessix.session import sqlite_history
from harnessix.session.append_signal import AppendSignal
from harnessix.session.errors import storage_errors
from harnessix.session.parsed_projection_cache import ParsedProjectionCache, parse_projection
from harnessix.session.sqlite_append import (
    append_in_transaction,
    freeze_batch,
    parse_event_row,
)
from harnessix.session.sqlite_publication import (
    authenticated_events,
    save_projection,
    verify_snapshot,
    verify_store,
)
from harnessix.session.store_publication import SessionPublicationBinding
from harnessix.session.verified_prefix_cache import VerifiedPrefixCache
from harnessix.sqlite_database import SESSION_LOCK_WAIT_MILLISECONDS
from harnessix.thread.lifecycle import validate_fork_snapshot
from harnessix.thread.models import AgentEvent, EventDraft, Thread, ThreadForked
from harnessix.thread.reducer import replay

# 写入SQLite文件头`application_id`的固定标识（ASCII“HXSK”），据此拒绝在其他应用的库里初始化。
_APPLICATION_ID = 0x4858534B
# 切换WAL模式遇到锁冲突时，重试的总时限。
_WAL_TIMEOUT_SECONDS = 5.0


async def _settle_connection_task(task: asyncio.Task[object]) -> bool:
    """等待SQLite资源任务结算，并返回等待期间是否再次收到取消。"""

    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
            continue
    task.result()
    return cancelled


@asynccontextmanager
async def _session_connection(
    path: Path, *, read_only: bool = False
) -> AsyncIterator[aiosqlite.Connection]:
    """连接建立和释放均完成后才退出，以便Windows可以立即清理状态目录。"""

    with storage_errors():
        database = (
            aiosqlite.connect(path.as_uri() + "?mode=ro", uri=True)
            if read_only
            else aiosqlite.connect(path)
        )
        opening = asyncio.create_task(database.__aenter__())
        try:
            await asyncio.shield(opening)
        except asyncio.CancelledError:
            # 连接线程可能已创建文件句柄；不能让取消跳过连接完成和关闭。
            try:
                await _settle_connection_task(opening)
            finally:
                await _settle_connection_task(asyncio.create_task(database.close()))
            raise
        try:
            database.row_factory = aiosqlite.Row
            await database.execute("PRAGMA foreign_keys = ON")
            await database.execute(f"PRAGMA busy_timeout = {SESSION_LOCK_WAIT_MILLISECONDS}")
            await database.execute("PRAGMA synchronous = FULL")
            if read_only:
                await database.execute("PRAGMA query_only = ON")
            try:
                yield database
            except BaseException:
                if await _settle_connection_task(asyncio.create_task(database.rollback())):
                    raise asyncio.CancelledError from None
                raise
        finally:
            if await _settle_connection_task(asyncio.create_task(database.close())):
                raise asyncio.CancelledError


def _open_runtime_owner_lock(path: Path) -> int:
    """打开`<库路径>.runtime.lock`并非阻塞地取得独占锁，返回持锁的文件描述符。

    关闭描述符即释放锁，进程退出时由操作系统释放。锁已被占用时抛`runtime_busy`，其他失败抛
    `storage_unavailable`；失败时描述符已关闭。
    """
    with storage_errors():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(
            str(path) + ".runtime.lock",
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    try:
        acquire_exclusive_file_lock(descriptor)
    except BlockingIOError as exc:
        _close_runtime_owner_lock(descriptor)
        raise KernelError("runtime_busy", "该 Session 数据库已有活跃 Runtime 宿主") from exc
    except OSError:
        _close_runtime_owner_lock(descriptor)
        raise KernelError("storage_unavailable", "Session 宿主锁获取失败") from None
    return descriptor


def _close_runtime_owner_lock(descriptor: int) -> None:
    with storage_errors():
        os.close(descriptor)


def _validated_snapshot(
    thread_id: UUID,
    row: sqlite3.Row | None,
    last_sequence: int,
    event_count: int,
    *,
    snapshot_sha256: str | None = None,
    parsed: ParsedProjectionCache | None = None,
) -> Thread | None:
    """逐项校验投影与权威事件序列，供单条读取和批量恢复共用；snapshot_sha256是认证读取对同一份原字节
    算出并已与签名检查点比对过的摘要，给出时直接与行内摘要比对、不重算（ADR 0168 D2）。"""

    if last_sequence != event_count:
        raise KernelError("event_corrupt", "事件日志存在序号缺口")
    if row is None:
        if last_sequence:
            raise KernelError("projection_missing", "投影缺失，请从事件日志重建")
        return None
    encoded: str = row["snapshot_json"]
    if row["projection_version"] not in range(1, 23):
        raise KernelError("projection_too_new", "Session 投影版本高于当前程序支持版本")
    digest = snapshot_sha256 or hashlib.sha256(encoded.encode()).hexdigest()
    if digest != row["snapshot_sha256"]:
        raise KernelError("projection_corrupt", "快照校验失败，请重建投影")
    try:
        thread = parse_projection(parsed, thread_id, encoded, digest, row["projection_version"])
    except ValidationError:
        raise KernelError("projection_corrupt", "快照结构损坏，请重建投影") from None
    if (
        thread.thread_id != thread_id
        or thread.sequence != row["sequence"]
        or thread.sequence != last_sequence
    ):
        raise KernelError("projection_corrupt", "投影序号与事件日志不一致")
    return thread


async def _scan_recovery_threads(
    database: aiosqlite.Connection, publication: SessionPublicationBinding | None
) -> tuple[Thread, ...]:
    """批量读取完整身份全集，沿用单条快照的失败关闭校验。"""

    cursor = await database.execute(
        "WITH ids AS ("
        "SELECT thread_id FROM agent_events UNION SELECT thread_id FROM agent_threads"
        "), event_stats AS ("
        "SELECT thread_id, MAX(sequence) AS last_sequence, COUNT(*) AS event_count "
        "FROM agent_events GROUP BY thread_id"
        ") SELECT ids.thread_id AS indexed_thread_id, "
        "agent_threads.thread_id AS projection_thread_id, "
        "agent_threads.sequence, "
        + (
            "substr(agent_threads.snapshot_json,1,67108865) AS snapshot_json, "
            if publication is not None
            else "agent_threads.snapshot_json, "
        )
        + "agent_threads.snapshot_sha256, agent_threads.projection_version, "
        "COALESCE(event_stats.last_sequence, 0) AS last_sequence, "
        "COALESCE(event_stats.event_count, 0) AS event_count "
        "FROM ids LEFT JOIN agent_threads ON agent_threads.thread_id = ids.thread_id "
        "LEFT JOIN event_stats ON event_stats.thread_id = ids.thread_id "
        "ORDER BY ids.thread_id"
    )
    active: list[Thread] = []
    async for row in cursor:
        try:
            thread_id = UUID(row["indexed_thread_id"])
        except ValueError:
            raise KernelError("event_corrupt", "Thread 索引包含无效标识") from None
        projection = row if row["projection_thread_id"] is not None else None
        digest = await verify_snapshot(database, publication, thread_id, projection)
        thread = _validated_snapshot(
            thread_id,
            projection,
            row["last_sequence"],
            row["event_count"],
            snapshot_sha256=digest,
        )
        if thread is not None and thread.active_turn_id is not None:
            active.append(thread)
    return tuple(active)


def _require_thread_page_arguments(after: UUID | None, archived: bool | None, limit: int) -> None:
    """校验`list_thread_page`的参数：页大小是 1 到 200 的整数，游标是UUID，归档筛选是布尔值。

    Raises:
        KernelError: `invalid_limit`、`invalid_cursor`、`invalid_filter`。
    """
    if type(limit) is not int or not 1 <= limit <= 200:
        raise KernelError("invalid_limit", "Thread列表页大小无效")
    if after is not None and not isinstance(after, UUID):
        raise KernelError("invalid_cursor", "Thread列表游标无效")
    if archived is not None and type(archived) is not bool:
        raise KernelError("invalid_filter", "Thread归档筛选无效")


def _thread_page_filter(after: UUID | None, archived: bool | None) -> tuple[str, list[str | int]]:
    """构造Thread列表查询的`WHERE`子句与参数；两个筛选都没有给出时子句为空串。

    `after`只取标识大于它的Thread；`archived`按快照JSON里`archive`字段是否为非null筛选。
    """
    clauses: list[str] = []
    parameters: list[str | int] = []
    if after is not None:
        clauses.append("thread_id > ?")
        parameters.append(str(after))
    if archived is not None:
        clauses.append("COALESCE(json_type(snapshot_json, '$.archive') NOT IN ('null'), 0) = ?")
        parameters.append(int(archived))
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    return where, parameters


def _create_database_file(path: Path) -> None:
    """库文件不存在时以`0o600`独占创建一个空文件；文件已存在时什么都不做。"""
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(descriptor)


async def _claim_application_id(database: aiosqlite.Connection) -> None:
    """在调用方的写事务内把库标记为Harnessix Session库。

    `application_id`为本程序的值时库已经属于本程序；为0时库是新的，但只有在没有任何非系统表时
    才认领，避免把别的应用的SQLite库改成Session库。

    Raises:
        KernelError: `wrong_database`——`application_id`属于其他应用，或0号库里已有表。
    """
    cursor = await database.execute("PRAGMA application_id")
    row = await cursor.fetchone()
    assert row is not None
    app_id = row[0]
    if app_id not in (0, _APPLICATION_ID):
        raise KernelError("wrong_database", "该文件不是 Harnessix Session 数据库")
    if app_id == 0:
        cursor = await database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
        if await cursor.fetchone() is not None:
            raise KernelError("wrong_database", "不能在其他应用数据库中初始化 Session")
    await database.execute(f"PRAGMA application_id = {_APPLICATION_ID}")


async def _apply_migrations(database: aiosqlite.Connection) -> None:
    """在调用方的写事务内按版本号顺序应用`harnessix.session.migrations`里尚未应用的迁移。

    迁移文件名形如`<版本号>_<说明>.sql`，按文件名排序后依次处理。`agent_migrations`表记下每个
    已应用版本的SQL文本SHA-256；已应用的版本只核对摘要，未应用的版本执行后登记摘要。

    Raises:
        KernelError: `schema_too_new`——库里有本程序不认识的版本；`invalid_migration`——已应用的
            版本不是从1起的连续整数；`migration_changed`——已应用版本的SQL内容变了。
    """
    await database.execute(
        "CREATE TABLE IF NOT EXISTS agent_migrations "
        "(version INTEGER PRIMARY KEY, checksum TEXT NOT NULL)"
    )
    cursor = await database.execute("SELECT version, checksum FROM agent_migrations")
    applied = {row["version"]: row["checksum"] for row in await cursor.fetchall()}
    root = files("harnessix.session.migrations")
    migrations = sorted(
        (m for m in root.iterdir() if m.name.endswith(".sql")), key=lambda m: m.name
    )
    versions = {int(m.name.split("_", 1)[0]) for m in migrations}
    if set(applied) - versions:
        raise KernelError("schema_too_new", "Session Schema 高于当前程序支持版本")
    if list(sorted(applied)) != list(range(1, len(applied) + 1)):
        raise KernelError("invalid_migration", "Session Migration 历史存在缺口")
    for migration in migrations:
        version = int(migration.name.split("_", 1)[0])
        sql = migration.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode()).hexdigest()
        if version in applied:
            if applied[version] != checksum:
                raise KernelError("migration_changed", "已应用的 Migration 内容发生变化")
            continue
        await _execute_migration(database, sql)
        await database.execute("INSERT INTO agent_migrations VALUES (?, ?)", (version, checksum))


async def _execute_migration(database: aiosqlite.Connection, sql: str) -> None:
    """按`;`切分迁移SQL，逐条执行非空语句。

    迁移资源只允许普通DDL；不用`executescript`，因为它会先隐式提交当前事务，破坏迁移的原子性。
    """
    for statement in sql.split(";"):
        if statement.strip():
            await database.execute(statement)


async def _require_quick_check(database: aiosqlite.Connection) -> None:
    """运行`PRAGMA quick_check`，结果不是`ok`时抛出`database_corrupt`。"""
    cursor = await database.execute("PRAGMA quick_check")
    row = await cursor.fetchone()
    assert row is not None
    if row[0] != "ok":
        raise KernelError("database_corrupt", "Session 数据库完整性检查失败")


class SQLiteSessionStore:
    """事件与聚合投影原子提交；多连接 CAS，单 Runtime 宿主。

    实例不持有连接：每次调用各开一个连接并在返回前关闭，因此可被同一事件循环上的多个协程并发
    使用，也可与其他进程同时读写同一个库；并发写入由期望序号（CAS）发现冲突。
    给出`publication`时是认证Store：每条事件与每个投影都带Seal，读取只交付认证通过的内容。
    驱动与文件系统故障统一映射为稳定的`KernelError`（见`session/errors.py`）。

    Attributes:
        path: 库文件的绝对路径。
        appends: 追加提交后的进程内通知。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        fault: Callable[[str], None] | None = None,
        publication: SessionPublicationBinding | None = None,
    ) -> None:
        """只记录配置，不触碰磁盘；建库与迁移在`initialize`。

        Args:
            path: 库文件路径。
            fault: 故障注入钩子，在提交各阶段以阶段名（如`session.after_commit`）被调用；
                只供崩溃恢复测试使用，缺省不做任何事。
            publication: 来源认证的Binding。给出时本Store只接受已登记为认证库或全空的库；
                它的生命周期归调用方，本Store不关闭它。
        """
        self.path = Path(path).resolve()
        self._publication = publication
        self._verified_prefixes = VerifiedPrefixCache()  # ADR 0126
        self._parsed_projections = ParsedProjectionCache()  # ADR 0133
        self.appends = AppendSignal()  # ADR 0168
        self._fault = fault or (lambda _: None)
        self._runtime_owner_token: object | None = None

    @asynccontextmanager
    async def _connection(
        self, *, authenticate: bool = True, read_only: bool = False
    ) -> AsyncIterator[aiosqlite.Connection]:
        """打开本次调用专用的连接；`authenticate`为真时先核对库的认证状态与本Store的Binding相符。"""
        async with _session_connection(self.path, read_only=read_only) as database:
            if authenticate:
                await verify_store(database, self._publication)
            yield database

    async def initialize(self) -> None:
        """创建或升级库到当前Schema，并确认它是本Store可以使用的Session库；可重复调用。

        目录与库文件在POSIX上收为0700/0600。库身份核对、全部待应用的迁移、完整性检查和认证
        登记在同一个事务里提交，中途失败不留下半迁移的库；提交后再切换到WAL模式。
        认证Store首次初始化一个全空的库时写入Store身份Seal；库里已有未认证的事实时拒绝登记。

        Raises:
            KernelError: `wrong_database`（文件属于其他应用）、`schema_too_new`、
                `invalid_migration`、`migration_changed`、`database_corrupt`、
                `publication_history_unproven`、`publication_key_unavailable`，以及
                `storage_busy`、`storage_full`、`storage_unavailable`。
        """
        with storage_errors():
            await self._initialize()

    async def _initialize(self) -> None:
        """`initialize`的主体；驱动与文件系统故障由`initialize`统一映射。

        步骤（第2到第5步在同一个`BEGIN IMMEDIATE`写事务里，任一步失败时事务回滚，库保持原样）：

        1. 创建私有目录；库文件不存在时以`0o600`独占创建。
        2. 认领库：`application_id`必须为0（新库）或本程序的值，新库还必须没有任何表。
        3. 依次应用尚未应用的迁移，并核对已应用的迁移内容没有变化。
        4. 运行`PRAGMA quick_check`。
        5. 核对并登记认证状态（`verify_store(enroll=True)`），提交，再把库文件权限收为`0o600`。
        6. 释放迁移连接后切换到WAL日志模式。
        """
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _create_database_file(self.path)
        async with self._connection(authenticate=False) as database:
            await database.execute("BEGIN IMMEDIATE")
            await _claim_application_id(database)
            await _apply_migrations(database)
            await _require_quick_check(database)
            await verify_store(database, self._publication, enroll=True)
            await database.commit()
            self.path.chmod(0o600)
        # 先释放迁移连接的全部游标/锁，避免与另一初始化连接的模式切换形成锁升级冲突。
        await self._enable_wal()

    async def _enable_wal(self) -> None:
        """把库切换到WAL日志模式；遇到锁冲突在`_WAL_TIMEOUT_SECONDS`内重试，仍不成功则失败。"""
        async with self._connection() as database:
            # 模式切换遇到锁升级冲突时 SQLite 可跳过 busy handler；只重试这一幂等操作。
            await database.execute("PRAGMA busy_timeout = 0")
            loop = asyncio.get_running_loop()
            deadline = loop.time() + _WAL_TIMEOUT_SECONDS
            while True:
                try:
                    cursor = await database.execute("PRAGMA journal_mode = WAL")
                    try:
                        row = await cursor.fetchone()
                    finally:
                        await cursor.close()
                    if row is None or row[0] != "wal":
                        raise KernelError("storage_unavailable", "Session 无法启用 WAL 模式")
                    return
                except sqlite3.OperationalError as error:
                    remaining = deadline - loop.time()
                    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                    if code != sqlite3.SQLITE_BUSY or remaining <= 0:
                        raise
                    await asyncio.sleep(min(0.05, remaining))

    @asynccontextmanager
    async def runtime_owner(self) -> AsyncIterator[None]:
        """本地跨平台宿主锁；进程退出由OS释放，禁止第二宿主接管活跃Turn。"""

        descriptor = _open_runtime_owner_lock(self.path)
        try:
            # 进程内的宿主代次标记：Artifact发布在开始时记下它、提交前再比对，宿主已更换则放弃提交。
            owner = object()
            self._runtime_owner_token = owner
            try:
                yield
            finally:
                if self._runtime_owner_token is owner:
                    self._runtime_owner_token = None
        finally:
            _close_runtime_owner_lock(descriptor)

    async def _snapshot(self, database: aiosqlite.Connection, thread_id: UUID) -> Thread | None:
        """在调用方的事务内读取并核对Thread的投影；Thread没有任何事件与投影时返回`None`。

        核对内容见`_validated_snapshot`；认证Store另按签名检查点认证投影原字节，读取时把原文
        截断在上限加一个字符，超限的行不会被整段载入内存。
        """
        fields = (
            (
                "thread_id,sequence,substr(snapshot_json,1,67108865) AS snapshot_json,"
                "snapshot_sha256,projection_version"
            )
            if self._publication is not None
            else "*"
        )
        cursor = await database.execute(
            "SELECT " + fields + " FROM agent_threads WHERE thread_id = ?", (str(thread_id),)
        )
        row = await cursor.fetchone()
        cursor = await database.execute(
            "SELECT COALESCE(MAX(sequence), 0), COUNT(*) FROM agent_events WHERE thread_id = ?",
            (str(thread_id),),
        )
        last_row = await cursor.fetchone()
        assert last_row is not None
        cache = self._parsed_projections
        digest = await verify_snapshot(database, self._publication, thread_id, row, parsed=cache)
        return _validated_snapshot(thread_id, row, *last_row, snapshot_sha256=digest, parsed=cache)

    async def get_thread(self, thread_id: UUID) -> Thread:
        """返回Thread当前已提交的投影；投影与事件日志在同一个读事务里核对。

        Raises:
            KernelError: `thread_not_found`；`event_corrupt`（事件序号有缺口）、
                `projection_missing`、`projection_too_new`、`projection_corrupt`；
                认证不成立时为`publication_history_unproven`；以及`storage_*`。
        """
        async with self._connection() as database:
            await database.execute("BEGIN")
            thread = await self._snapshot(database, thread_id)
            if thread is None:
                raise KernelError("thread_not_found", "Thread 不存在")
            return thread

    async def committed_sequence(self, thread_id: UUID) -> int:
        """投影行记录的序号，只作追加的期望序号：不核对投影，追加事务内仍完整认证并比对（ADR 0168
        D4）。没有投影行或序号不是整数时改走get_thread，给出与它相同的结果或错误。"""
        async with self._connection() as database:
            cursor = await database.execute(
                "SELECT sequence FROM agent_threads WHERE thread_id = ?", (str(thread_id),)
            )
            row = await cursor.fetchone()
        if row is None or type(row[0]) is not int:
            return (await self.get_thread(thread_id)).sequence
        return row[0]

    async def authenticated_thread_history(
        self,
        thread_id: UUID,
        *,
        cancel: CancelToken,
        deadline: float,
        checkpoint: Callable[[], None] | None = None,
    ) -> sqlite_history.AuthenticatedThreadHistory:
        """同读版本取得认证投影及完整事件；历史元数据不授Root或执行权。"""
        return await sqlite_history.read_authenticated_thread_history(
            self, thread_id, cancel=cancel, deadline=deadline, checkpoint=checkpoint
        )

    async def thread_ids(self) -> list[UUID]:
        """返回有事件或投影的全部Thread标识，按标识文本升序。

        认证Store先在同一读事务里校验全库每个Thread，任何一个不成立即失败，不返回部分列表；
        无认证Store只读索引、不核对投影。

        Raises:
            KernelError: `event_corrupt`（索引里有无效标识），以及认证Store的校验错误码。
        """
        async with self._connection() as database:
            await database.execute("BEGIN")
            if self._publication is not None:
                await _scan_recovery_threads(database, self._publication)
            cursor = await database.execute(
                "SELECT thread_id FROM agent_events UNION "
                "SELECT thread_id FROM agent_threads ORDER BY thread_id"
            )
            try:
                return [UUID(row[0]) for row in await cursor.fetchall()]
            except ValueError:
                raise KernelError("event_corrupt", "Thread 索引包含无效标识") from None

    async def recovery_threads(self) -> tuple[Thread, ...]:
        """一个读事务验证全库Thread，只返回需要恢复的活跃快照。"""

        async with self._connection() as database:
            await database.execute("BEGIN")
            return await _scan_recovery_threads(database, self._publication)

    async def list_thread_page(
        self, *, after: UUID | None, archived: bool | None, limit: int
    ) -> tuple[tuple[Thread, ...], bool]:
        """先按归档与游标筛选，再在同一事务中校验并读取有界一页。

        在一个读事务内：按Thread标识升序取出至多`limit + 1`个标识（多取的一个只用来判断后面是否
        还有），再逐个读取并校验前`limit`个Thread的快照；快照缺失或归档状态与索引筛选不符时
        抛出`projection_corrupt`。

        Returns:
            （这一页的Thread，后面是否还有更多Thread）。

        Raises:
            KernelError: `invalid_limit`（不是 1 到 200 的整数）、`invalid_cursor`、
                `invalid_filter`、`event_corrupt`（索引里有无效标识）、`projection_corrupt`，
                以及读取快照时的错误码。
        """
        _require_thread_page_arguments(after, archived, limit)
        where, parameters = _thread_page_filter(after, archived)
        async with self._connection() as database:
            await database.execute("BEGIN")
            cursor = await database.execute(
                "SELECT thread_id FROM agent_threads" + where + " ORDER BY thread_id LIMIT ?",
                (*parameters, limit + 1),
            )
            rows = await cursor.fetchall()
            try:
                ids = tuple(UUID(row["thread_id"]) for row in rows)
            except ValueError:
                raise KernelError("event_corrupt", "Thread 索引包含无效标识") from None
            selected: list[Thread] = []
            for thread_id in ids[:limit]:
                thread = await self._snapshot(database, thread_id)
                if thread is None or (
                    archived is not None and (thread.archive is not None) is not archived
                ):
                    raise KernelError("projection_corrupt", "Thread列表投影与索引不一致")
                selected.append(thread)
            return tuple(selected), len(ids) > limit

    async def _save(
        self,
        database: aiosqlite.Connection,
        thread: Thread,
        *,
        prefix: str | None = None,
        history_bytes: int | None = None,
    ) -> None:
        """在调用方的写事务内写入投影及其签名检查点，并暂存写入结果供提交成功后预填解析缓存。"""
        written = await save_projection(database, self._publication, thread, prefix, history_bytes)
        self._parsed_projections.stage_written(thread, written)

    async def append(
        self,
        thread_id: UUID,
        drafts: Sequence[EventDraft],
        *,
        expected_sequence: int,
    ) -> Thread:
        """实现`SessionStore.append`：一个`BEGIN IMMEDIATE`事务内完成CAS、归约、写事件与投影。

        返回时事务已提交并落盘。确有新事件写入时，提交后依次预填解析缓存、通知`appends`的
        订阅者；幂等重放（整批事件早已原样存在）不写入也不通知，返回的是当前投影，可能已包含
        这批之后的事件。任何失败都回滚整批。

        Raises:
            KernelError: `invalid_batch`、`thread_fork_requires_cas`（批内含Fork创建事件）、
                `sequence_conflict`、`event_conflict`、`publication_history_limit`、归约与
                事件保护拒绝该事件时的错误码，以及`storage_*`。
        """
        batch = self._freeze_batch(drafts)
        if any(isinstance(draft.payload, ThreadForked) for draft in batch):
            raise KernelError("thread_fork_requires_cas", "Fork必须同时校验来源Thread")
        async with self._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            thread, changed = await self._append_in_transaction(
                database, thread_id, batch, expected_sequence=expected_sequence
            )
            return await self._commit(database, thread, changed)

    async def _commit(self, database: aiosqlite.Connection, thread: Thread, new: bool) -> Thread:
        """提交事务；确有新事件（new）时用写入的投影预填解析缓存（ADR 0168 D1），再过故障注入点、
        通知订阅者重读。"""
        await database.commit()
        if new:
            self._parsed_projections.confirm_written(thread)
            self._fault("session.after_commit")
            self.appends.notify(thread)
        return thread

    async def fork(
        self,
        source_thread_id: UUID,
        destination_thread_id: UUID,
        draft: EventDraft,
        *,
        expected_source_sequence: int,
    ) -> Thread:
        """实现`SessionStore.fork`：在一个写事务内核对来源并写入新Thread的首个事件。

        目标Thread已存在时不再核对来源，直接按追加的幂等规则处理：同一创建事件返回现有投影，
        否则冲突。目标不存在时要求来源序号等于期望值、Workspace不变、Fork快照能由来源确定性
        重建；认证Store还先完整认证来源的事件历史。

        Raises:
            KernelError: `thread_fork_invalid`、`thread_not_found`（来源不存在）、
                `sequence_conflict`、`event_conflict`，以及`append`的其余错误码。
        """
        batch = self._freeze_batch((draft,))
        payload = batch[0].payload
        if (
            not isinstance(payload, ThreadForked)
            or batch[0].turn_id is not None
            or source_thread_id == destination_thread_id
            or payload.snapshot.source_thread_id != source_thread_id
        ):
            raise KernelError("thread_fork_invalid", "Fork创建事件或Thread身份不合法")
        async with self._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            destination = await self._snapshot(database, destination_thread_id)
            if destination is not None:
                thread, changed = await self._append_in_transaction(
                    database, destination_thread_id, batch, expected_sequence=0
                )
                return await self._commit(database, thread, changed)
            source = await self._snapshot(database, source_thread_id)
            if source is None:
                raise KernelError("thread_not_found", "Fork来源Thread不存在")
            if source.sequence != expected_source_sequence:
                raise KernelError("sequence_conflict", "Fork来源Thread已更新")
            if self._publication is not None:
                await authenticated_events(
                    database, self._publication, source_thread_id, source.sequence
                )
            if payload.workspace != source.workspace:
                raise KernelError("thread_fork_invalid", "Fork不能改变来源Workspace")
            validate_fork_snapshot(source, payload.snapshot)
            self._fault("session.fork.after_source")
            thread, changed = await self._append_in_transaction(
                database, destination_thread_id, batch, expected_sequence=0
            )
            return await self._commit(database, thread, changed)

    _freeze_batch = staticmethod(freeze_batch)

    async def _append_in_transaction(
        self,
        database: aiosqlite.Connection,
        thread_id: UUID,
        batch: tuple[EventDraft, ...],
        *,
        expected_sequence: int,
    ) -> tuple[Thread, bool]:
        """接收私有冻结批次；调用方负责 BEGIN、COMMIT 和回滚。"""
        return await append_in_transaction(self, database, thread_id, batch, expected_sequence)

    async def _events(
        self, database: aiosqlite.Connection, thread_id: UUID, after: int
    ) -> list[AgentEvent]:
        """在调用方的事务内读取序号大于`after`的事件。

        认证Store交付前验证每条事件的Seal并核对事件链与签名检查点；无认证Store只解析事件行并
        核对返回区间内序号连续。
        """
        if self._publication is not None:
            verified = self._verified_prefixes
            return await authenticated_events(
                database, self._publication, thread_id, after, verified_prefixes=verified
            )
        cursor = await database.execute(
            "SELECT * FROM agent_events WHERE thread_id = ? AND sequence > ? ORDER BY sequence",
            (str(thread_id), after),
        )
        events = []
        for expected, row in enumerate(await cursor.fetchall(), after + 1):
            event = parse_event_row(row)
            if row["sequence"] != expected:
                raise KernelError("event_corrupt", "事件日志存在序号缺口")
            events.append(event)
        return events

    async def events(self, thread_id: UUID, *, after: int = 0) -> list[AgentEvent]:
        """返回Thread中序号大于`after`的事件，按序号升序；Thread不存在时为空列表。

        Raises:
            KernelError: `invalid_cursor`（`after`为负）、`event_corrupt`；认证Store另有
                `publication_history_unproven`、`publication_history_limit`、
                `publication_history_timeout`。
        """
        if after < 0:
            raise KernelError("invalid_cursor", "事件游标不能为负数")
        async with self._connection() as database:
            # Checkpoint、原事件及Seal必须来自同一读版本，不能混入并发CAS的新前缀。
            await database.execute("BEGIN")
            return await self._events(database, thread_id, after)

    async def rebuild(self, thread_id: UUID) -> Thread:
        """从事件日志重放出Thread，覆盖写回投影并提交，返回重建结果。

        只改写投影，不改动事件。Thread经Fork得来时沿来源链逐级重放并核对每一级的Fork快照。
        认证Store以已认证的事件链重新签发检查点，因此原检查点必须存在。不通知`appends`的订阅者。

        Raises:
            KernelError: `thread_fork_invalid`（来源链成环或来源前缀缺失）、`sequence_conflict`、
                事件损坏或认证不成立的错误码，以及归约无法重放时的错误码。
        """
        async with self._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            thread = await self._validated_replay(database, thread_id, None, frozenset())
            await self._save(database, thread)
            await database.commit()
            return thread

    async def _validated_replay(
        self,
        database: aiosqlite.Connection,
        thread_id: UUID,
        through_sequence: int | None,
        ancestors: frozenset[UUID],
    ) -> Thread:
        """重放Thread的事件（可只取前`through_sequence`个），并递归核对它的Fork来源。

        `ancestors`是当前递归路径上的Thread，用来发现成环的来源链。来源按Fork快照记录的序号
        重放，重放结果必须能确定性地重建出该快照。
        """
        if thread_id in ancestors:
            raise KernelError("thread_fork_invalid", "Fork来源链存在循环")
        events = await self._events(database, thread_id, 0)
        if through_sequence is not None:
            if len(events) < through_sequence:
                raise KernelError("thread_fork_invalid", "Fork来源事件前缀缺失")
            events = events[:through_sequence]
        thread = replay(events)
        snapshot = thread.fork_snapshot
        if snapshot is not None:
            source = await self._validated_replay(
                database,
                snapshot.source_thread_id,
                snapshot.source_sequence,
                ancestors | {thread_id},
            )
            validate_fork_snapshot(source, snapshot)
        return thread
