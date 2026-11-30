"""过期Artifact正文的有界回收事务：清空正文、保留Tombstone，活动或无法核对的行保留。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

import aiosqlite

from harnessix.artifacts.contracts import ArtifactRef, CollectionReport
from harnessix.artifacts.persistence import ARTIFACT_READ_SELECT
from harnessix.domain.errors import KernelError
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import Thread


async def collect_expired(
    session: SQLiteSessionStore,
    reference: Callable[[aiosqlite.Row, Thread], ArtifactRef],
    fault: Callable[[str], None],
    *,
    now: datetime,
    limit: int,
    after: UUID | None,
) -> CollectionReport:
    """按Artifact ID扫描一批到期Published行，在同一写事务里回收可回收的行。

    Args:
        session: Artifact所在的Session库。
        reference: 核对一行的Manifest与Session引用的函数；它失败的行保留不动。
        fault: 故障注入钩子，提交前以`artifact.before_collect_commit`调用。
        now: 判定过期所用的时刻。
        limit: 本批最多扫描的行数。
        after: 只扫描标识大于它的行；`None`从头开始。

    Returns:
        本批的扫描、回收与保留计数；本批取满时`next_after`是最后一行的标识，否则为`None`。
    """
    # 本批已回收与保留的行数。
    expired = protected = 0
    # 一个写事务完成整批：任一结构损坏或故障都回滚本批全部状态修改，可重试。
    async with session._connection() as database:
        await database.execute("BEGIN IMMEDIATE")
        cursor = await database.execute(
            ARTIFACT_READ_SELECT + " WHERE state = 'published' AND expires_at <= ? "
            "AND artifact_id > ? ORDER BY artifact_id LIMIT ?",
            (now.isoformat(), str(after) if after else "", limit),
        )
        rows = list(await cursor.fetchall())
        # 同一批里同一Thread的快照只读取一次。
        threads: dict[str, Thread | None] = {}
        for row in rows:
            owner = row["thread_id"]
            if owner not in threads:
                threads[owner] = await session._snapshot(database, UUID(owner))
            thread = threads[owner]
            if not _reclaimable(row, thread, reference):
                protected += 1
                continue
            await database.execute(
                "UPDATE agent_artifacts SET state = 'expired', body = NULL WHERE artifact_id = ?",
                (row["artifact_id"],),
            )
            expired += 1
        fault("artifact.before_collect_commit")
        await database.commit()
    return CollectionReport(
        len(rows),
        expired,
        protected,
        now,
        UUID(rows[-1]["artifact_id"]) if len(rows) == limit else None,
    )


def _reclaimable(
    row: aiosqlite.Row,
    thread: Thread | None,
    reference: Callable[[aiosqlite.Row, Thread], ArtifactRef],
) -> bool:
    """所属Thread有活跃Turn时保护；归属或Manifest无法核对的行保守保留，不中止整批（ADR 0164）。

    尚未被Session引用（`artifact_unreferenced`）的Action行也可以回收：它的正文从未可读。

    Args:
        row: 到期的Published行。
        thread: 所属Thread的快照；None表示Thread不存在。
        reference: 核对Manifest与Session引用的函数。

    Returns:
        可以回收时为True；Thread不存在、引用核对失败（`artifact_unreferenced`除外）或Thread有
        活跃Turn时为False。
    """
    if thread is None:
        return False
    try:
        reference(row, thread)
    except KernelError as error:
        if error.code != "artifact_unreferenced":
            return False
    return thread.active_turn_id is None
