"""Session共库容量扫描：只输出计数、时间和字节水位。

`sessions.db`里同住三类持久事实：Session（事件与Thread投影）、协议请求账本、Artifact。这里在调用方
给出的连接上逐类全量扫描，顺带核对每一行的完整性，任何一行不成立即整体失败。

本模块只读：不开启或提交事务、不回收、不修复，也不把业务身份或正文带进结果。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import aiosqlite
from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.session.capacity_contracts import (
    StoreCapacityReport,
    StoreCapacitySnapshot,
)
from harnessix.session.sqlite_publication import verify_snapshot, verify_store
from harnessix.session.store_publication import MAX_PROJECTION_BYTES, SessionPublicationBinding
from harnessix.thread.models import Item, Thread

# 尚未结算为终态的状态：Item的效果、动作或路由状态取这些值时，所在Thread计入“有不确定效果”。
_UNCERTAIN_EFFECT_STATES = frozenset(
    {
        "pending_approval",
        "ready",
        "leased",
        "running",
        "unknown",
        "reconciling",
        "manual_intervention",
    }
)


@dataclass(frozen=True, slots=True)
class ThreadFact:
    """一个通过完整性核对的Thread投影：事件数与最大序号都等于投影序号、行内摘要与原文一致、
    结构可解析且身份与行一致；认证Store另验过原投影Seal后才解析。

    由`load_thread_facts`创建，供容量扫描与状态备份校验（`product_config.state_backup.validation`）
    使用；不可变。

    Attributes:
        thread: 解析出的Thread投影。
        snapshot_sha256: 投影行记录的原文SHA-256，64位小写十六进制。
    """

    thread: Thread
    snapshot_sha256: str


@dataclass(frozen=True, slots=True)
class RequestFact:
    """一条协议请求记录通过完整性核对后保留的两项事实：状态与创建时间。由`_request_fact`创建，
    只在本模块内统计用；不可变。

    Attributes:
        state: 记录状态：`accepted`、`completed`或`failed`。
        created_at: 记录的创建时间（带时区）。
    """

    state: str
    created_at: datetime


def _parse_time(value: object, *, code: str) -> datetime:
    """解析持久记录里的ISO 8601时间（接受`Z`后缀）。

    Args:
        value: 数据库列的原值。
        code: 解析失败时使用的错误码，例如`request_corrupt`、`artifact_corrupt`。

    Returns:
        带时区的时间。

    Raises:
        KernelError: 错误码为`code`——值不是字符串、无法解析或没有时区。
    """
    if not isinstance(value, str):
        raise KernelError(code, "持久记录时间字段损坏")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise KernelError(code, "持久记录时间字段损坏") from None
    if parsed.tzinfo is None:
        raise KernelError(code, "持久记录时间缺少时区")
    return parsed


def _item_has_uncertain_effect(item: Item) -> bool:
    """判断一个Item的效果是否尚未确定：内容的`outcome`为`unknown`，或其`effect.status`、
    `action_status`、`route_state`取`_UNCERTAIN_EFFECT_STATES`里的值。

    按属性名探测而不按内容类型分支：各类内容只带其中一部分字段，没有该属性时视为不适用。

    Args:
        item: 要检查的Item。

    Returns:
        上述任一条件成立时返回真；否则返回假。
    """
    content = item.content
    if getattr(content, "outcome", None) == "unknown":
        return True
    effect = getattr(content, "effect", None)
    status = getattr(effect, "status", None)
    if status is not None and str(status) in _UNCERTAIN_EFFECT_STATES:
        return True
    for name in ("action_status", "route_state"):
        value = getattr(content, name, None)
        if value is not None and str(value) in _UNCERTAIN_EFFECT_STATES:
            return True
    return False


def thread_has_uncertain_effect(thread: Thread) -> bool:
    """判断Thread自有的或经Fork继承的Item里，是否有结果未知或效果尚未结算为终态的。

    Args:
        thread: 已核对的Thread投影。

    Returns:
        Fork快照继承的Item或任一Turn的Item满足`_item_has_uncertain_effect`时返回真；否则返回假。
    """
    inherited = thread.fork_snapshot.items if thread.fork_snapshot is not None else ()
    return any(
        _item_has_uncertain_effect(item)
        for item in (*inherited, *(item for turn in thread.turns for item in turn.items))
    )


async def load_thread_facts(
    database: aiosqlite.Connection, publication: SessionPublicationBinding | None = None
) -> tuple[ThreadFact, ...]:
    """核对并返回库中全部Thread的投影，按Thread身份升序。

    流程：
    1. 核对库的认证状态与`publication`相符；
    2. 有事件却没有投影行的Thread存在时整体失败；
    3. 一条SQL取出每个投影行及其事件条数与最大序号（认证Store的投影原文截断在`MAX_PROJECTION_BYTES`
       加一个字符）；
    4. 逐行：认证Store按签名检查点认证原字节；行内摘要与原文一致、事件条数与最大序号都等于投影序号；
       解析投影并核对身份与序号。
    任何一项不成立即整体失败，不返回部分结果。本函数不开启事务也不写入，
    读取的一致性由调用方的读事务保证。注意本函数直接解析最新合同，不按投影版本做内容核对。

    Args:
        database: Session库的连接，行工厂为`aiosqlite.Row`。
        publication: 认证Store的Binding；`None`表示库未启用来源认证。

    Returns:
        全部Thread的核对结果，按Thread身份文本升序；库里没有Thread时为空元组。

    Raises:
        KernelError: `projection_corrupt`（包括有事件却没有投影）；
            认证不成立时为`publication_history_unproven`或`publication_key_unavailable`。
    """
    await verify_store(database, publication)
    # 第2步：先排除有事件却没有投影的Thread，下面的查询从投影表出发，否则会漏掉它们。
    orphans = await database.execute(
        "SELECT 1 FROM agent_events e LEFT JOIN agent_threads t ON e.thread_id=t.thread_id "
        "WHERE t.thread_id IS NULL LIMIT 1"
    )
    if await orphans.fetchone() is not None:
        raise KernelError("projection_corrupt", "Session容量扫描发现事件缺少投影")
    cursor = await database.execute(
        "SELECT t.thread_id,t.sequence,"
        + (
            f"substr(t.snapshot_json,1,{MAX_PROJECTION_BYTES + 1}) AS snapshot_json,"
            if publication is not None
            else "t.snapshot_json,"
        )
        + "t.snapshot_sha256,t.projection_version,"
        "COUNT(e.sequence) AS event_count,COALESCE(MAX(e.sequence),0) AS event_last "
        "FROM agent_threads t LEFT JOIN agent_events e ON e.thread_id=t.thread_id "
        "GROUP BY t.thread_id,t.sequence,t.snapshot_json,t.snapshot_sha256,t.projection_version "
        "ORDER BY t.thread_id"
    )
    # 第4步：逐行认证与核对；任何一行不成立即整体失败。
    facts: list[ThreadFact] = []
    async for row in cursor:
        try:
            identity = UUID(row["thread_id"])
        except (ValueError, TypeError):
            raise KernelError("projection_corrupt", "Session容量扫描发现投影身份不一致") from None
        await verify_snapshot(database, publication, identity, row)
        encoded = row["snapshot_json"]
        if (
            not isinstance(encoded, str)
            or hashlib.sha256(encoded.encode()).hexdigest() != row["snapshot_sha256"]
            or row["event_count"] != row["sequence"]
            or row["event_last"] != row["sequence"]
        ):
            raise KernelError("projection_corrupt", "Session容量扫描发现投影与事件不一致")
        try:
            thread = Thread.model_validate_json(encoded)
        except ValidationError:
            raise KernelError("projection_corrupt", "Session容量扫描发现投影结构损坏") from None
        if str(thread.thread_id) != row["thread_id"] or thread.sequence != row["sequence"]:
            raise KernelError("projection_corrupt", "Session容量扫描发现投影身份不一致")
        facts.append(ThreadFact(thread=thread, snapshot_sha256=row["snapshot_sha256"]))
    return tuple(facts)


def _time_bounds(values: list[datetime]) -> tuple[datetime | None, datetime | None]:
    """返回时间列表的（最早，最晚）。

    Args:
        values: 创建时间列表，可以为空。

    Returns:
        （最早时间，最晚时间）；列表为空时返回（`None`，`None`）。
    """
    return (min(values), max(values)) if values else (None, None)


def _physical_sizes(path: Path) -> tuple[int, int]:
    """读取主库文件与`-wal`文件各自的字节数；在线程池里调用，不在读事务的快照之内。

    Args:
        path: 主库文件路径。

    Returns:
        （主库文件字节数，WAL文件字节数）；文件不存在时计0。

    Raises:
        OSError: 文件存在但无法读取其大小。
    """
    wal_path = Path(str(path) + "-wal")
    return (
        path.stat().st_size if path.exists() else 0,
        wal_path.stat().st_size if wal_path.exists() else 0,
    )


async def _schema_version(database: aiosqlite.Connection) -> int:
    """返回已应用迁移的最高版本号。

    Args:
        database: Session库的连接。

    Returns:
        `agent_migrations`里最大的版本号，至少为1。

    Raises:
        KernelError: `invalid_migration`——一个迁移都没有，或版本号不是整数。
    """
    cursor = await database.execute("SELECT COALESCE(MAX(version),0) FROM agent_migrations")
    row = await cursor.fetchone()
    assert row is not None
    version = row[0]
    if type(version) is not int or version < 1:
        raise KernelError("invalid_migration", "Session Migration版本无效")
    return version


async def _session_capacity(
    database: aiosqlite.Connection, publication: SessionPublicationBinding | None
) -> StoreCapacitySnapshot:
    """统计Session（事件与Thread投影）的容量。

    `active_rows`是有活动Turn的Thread数，`terminal_rows`是已归档的Thread数，
    `unknown_rows`是含不确定效果的Thread数（同一Thread可同时计入多项）；
    `logical_rows_by_kind`给出Thread数与事件数；时间范围取Thread的创建时间。

    Args:
        database: 处于读事务中的Session库连接。
        publication: 认证Store的Binding；`None`表示库未启用来源认证。

    Returns:
        `store_kind`为`session`的容量快照。

    Raises:
        KernelError: 见`load_thread_facts`。
    """
    threads = await load_thread_facts(database, publication)
    cursor = await database.execute("SELECT COUNT(*) FROM agent_events")
    row = await cursor.fetchone()
    assert row is not None
    oldest, newest = _time_bounds([fact.thread.created_at for fact in threads])
    return StoreCapacitySnapshot(
        store_kind="session",
        logical_rows_by_kind={"threads": len(threads), "events": row[0]},
        oldest_created_at=oldest,
        newest_created_at=newest,
        active_rows=sum(fact.thread.active_turn_id is not None for fact in threads),
        terminal_rows=sum(fact.thread.archive is not None for fact in threads),
        unknown_rows=sum(thread_has_uncertain_effect(fact.thread) for fact in threads),
    )


def _request_fact(row: aiosqlite.Row) -> RequestFact:
    """核对一条协议请求行后提取事实；任何不一致都按`request_corrupt`失败。

    核对内容：`client_instance_id`是UUID、身份字段的类型与长度、状态取值、未决请求不得带结果、
    终态请求的结果是合法JSON且与所记摘要一致、更新时间不早于创建时间。

    Args:
        row: `protocol_requests`表的一行。

    Returns:
        该行的状态与创建时间。

    Raises:
        KernelError: `request_corrupt`——任一项核对不成立。
    """
    state = row["state"]
    outcome = row["outcome_json"]
    outcome_sha256 = row["outcome_sha256"]
    try:
        UUID(row["client_instance_id"])
        if not _has_valid_request_identity(row) or state not in {"accepted", "completed", "failed"}:
            raise ValueError("请求身份无效")
        _validate_request_outcome(state, outcome, outcome_sha256)
    except (ValueError, TypeError, json.JSONDecodeError, RecursionError):
        raise KernelError("request_corrupt", "协议请求容量扫描发现记录损坏") from None
    created_at = _parse_time(row["created_at"], code="request_corrupt")
    updated_at = _parse_time(row["updated_at"], code="request_corrupt")
    if updated_at < created_at:
        raise KernelError("request_corrupt", "协议请求更新时间早于创建时间")
    return RequestFact(state=state, created_at=created_at)


def _has_valid_request_identity(row: aiosqlite.Row) -> bool:
    """判断请求行的身份字段是否合法：`request_id`为1到256个字符的字符串，
    `method`为1到128个字符的字符串，`params_sha256`为64个字符的字符串。

    Args:
        row: `protocol_requests`表的一行。

    Returns:
        三项都合法时返回真；否则返回假。
    """
    return (
        isinstance(row["request_id"], str)
        and 1 <= len(row["request_id"]) <= 256
        and isinstance(row["method"], str)
        and 1 <= len(row["method"]) <= 128
        and isinstance(row["params_sha256"], str)
        and len(row["params_sha256"]) == 64
    )


def _validate_request_outcome(state: str, outcome: object, outcome_sha256: object) -> None:
    """校验请求行的结果与状态相符。

    未决请求（`accepted`）不得带结果或结果摘要；终态请求的结果与摘要都必须是字符串，
    结果的SHA-256等于所记摘要，且结果是合法JSON。

    Args:
        state: 行的状态，调用方已确认是`accepted`、`completed`或`failed`。
        outcome: `outcome_json`列的原值。
        outcome_sha256: `outcome_sha256`列的原值。

    Raises:
        ValueError: 不相符，或结果不是合法JSON（`json.JSONDecodeError`）。
        RecursionError: 结果JSON嵌套过深。
    """
    if state == "accepted":
        if outcome is not None or outcome_sha256 is not None:
            raise ValueError("未决请求包含结果")
        return
    if (
        not isinstance(outcome, str)
        or not isinstance(outcome_sha256, str)
        or hashlib.sha256(outcome.encode()).hexdigest() != outcome_sha256
    ):
        raise ValueError("终态请求结果损坏")
    json.loads(outcome)


async def _protocol_capacity(database: aiosqlite.Connection) -> StoreCapacitySnapshot:
    """统计协议请求账本的容量：`active_rows`是尚无结果的请求（`accepted`），
    `terminal_rows`是已完成或已失败的，`unknown_rows`固定为0。

    每一行都先经`_request_fact`核对，账本有任何损坏即整体失败。状态备份校验也复用本函数。

    Args:
        database: 处于读事务中的Session库连接。

    Returns:
        `store_kind`为`protocol_request`的容量快照；
        `logical_rows_by_kind`给出总数与三种状态各自的数目。

    Raises:
        KernelError: `request_corrupt`。
    """
    cursor = await database.execute("SELECT * FROM protocol_requests ORDER BY created_at")
    requests = [_request_fact(row) for row in await cursor.fetchall()]
    oldest, newest = _time_bounds([request.created_at for request in requests])
    return StoreCapacitySnapshot(
        store_kind="protocol_request",
        logical_rows_by_kind={
            "requests": len(requests),
            "accepted": sum(request.state == "accepted" for request in requests),
            "completed": sum(request.state == "completed" for request in requests),
            "failed": sum(request.state == "failed" for request in requests),
        },
        oldest_created_at=oldest,
        newest_created_at=newest,
        active_rows=sum(request.state == "accepted" for request in requests),
        terminal_rows=sum(request.state != "accepted" for request in requests),
        unknown_rows=0,
    )


async def _artifact_capacity(database: aiosqlite.Connection) -> StoreCapacitySnapshot:
    """统计Artifact的容量：`active_rows`是正文仍在的（`published`），
    `terminal_rows`是已过期的（`expired`），`unknown_rows`固定为0；另计正文总字节数。

    Args:
        database: 处于读事务中的Session库连接。

    Returns:
        `store_kind`为`artifact`的容量快照；
        `artifact_body_bytes`是全部行`body`字节数之和（`body`为NULL的行计0）。

    Raises:
        KernelError: `artifact_corrupt`——某行的创建时间无法解析或没有时区。
    """
    cursor = await database.execute(
        "SELECT state,created_at,length(body) AS body_bytes FROM agent_artifacts "
        "ORDER BY created_at"
    )
    rows = list(await cursor.fetchall())
    oldest, newest = _time_bounds(
        [_parse_time(row["created_at"], code="artifact_corrupt") for row in rows]
    )
    return StoreCapacitySnapshot(
        store_kind="artifact",
        logical_rows_by_kind={
            "manifests": len(rows),
            "published": sum(row["state"] == "published" for row in rows),
            "expired": sum(row["state"] == "expired" for row in rows),
        },
        oldest_created_at=oldest,
        newest_created_at=newest,
        active_rows=sum(row["state"] == "published" for row in rows),
        terminal_rows=sum(row["state"] == "expired" for row in rows),
        unknown_rows=0,
        artifact_body_bytes=sum(row["body_bytes"] or 0 for row in rows),
    )


async def capacity_report(
    database: aiosqlite.Connection,
    path: Path,
    *,
    captured_at: datetime | None = None,
    publication: SessionPublicationBinding | None = None,
) -> StoreCapacityReport:
    """在调用方的读事务内重算三类Store的逻辑容量，并读取库文件的物理大小。

    流程：
    1. 读取已应用迁移的最高版本；
    2. 依次扫描Session、协议请求账本与Artifact，三者共用调用方的读事务，结果来自同一读版本；
    3. 在线程池里读取主库与WAL文件的字节数（不在读事务的快照之内）；
    4. 组装报告。任一步失败即整体失败，不返回部分报告。

    Args:
        database: 已在读事务中的Session库连接；三类扫描共用它，结果因此来自同一读版本。
        path: 库文件路径，只用于读取主库与WAL文件的物理大小。
        captured_at: 写入报告的采集时刻；`None`时取当前UTC时间。
        publication: 认证Store的Binding；`None`表示库未启用来源认证。

    Returns:
        固定按session、protocol_request、artifact顺序包含三类快照的容量报告。

    Raises:
        KernelError: 任一类事实损坏时的`projection_corrupt`、`request_corrupt`、`artifact_corrupt`、
            `invalid_migration`，或认证不成立的错误码。
        OSError: 读取文件大小失败。
    """

    schema_version = await _schema_version(database)
    session = await _session_capacity(database, publication)
    protocol = await _protocol_capacity(database)
    artifacts = await _artifact_capacity(database)
    database_bytes, wal_bytes = await asyncio.to_thread(_physical_sizes, path)
    return StoreCapacityReport(
        schema_version=schema_version,
        database_bytes=database_bytes,
        wal_bytes=wal_bytes,
        captured_at=captured_at or datetime.now(UTC),
        stores=(session, protocol, artifacts),
    )
