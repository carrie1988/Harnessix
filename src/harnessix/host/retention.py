"""清理不再需要的内容，使占用的磁盘空间不会一直增长。对话记录始终保留。"""

from datetime import timedelta
from uuid import UUID

from agentweft.storage.database import Database
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

# 较早各轮的上下文与文件修改保留多久，供分叉与撤销使用。
KEEP = timedelta(days=7)
# 判断 `harnessix.turns t` 中的一轮是否保存了上下文。
HAS_CONTEXT = (
    "EXISTS (SELECT 1 FROM agentweft_checkpoint.checkpoints c WHERE c.thread_id = t.run_id::text)"
)


async def clean_up(database: Database, saved: Database) -> None:
    """删除过期的差异、文件修改与上下文。每个会话最近一轮的上下文始终保留，会话可以随时继续。

    Args:
        database: 会话所在的数据库。
        saved: 同一数据库，默认使用检查点的表。
    """
    await database.call(
        "DELETE FROM harnessix.artifacts"
        " WHERE (reference ->> 'expiresAt')::timestamptz < clock_timestamp()"
    )
    await database.call(
        "DELETE FROM harnessix.edits WHERE turn_id IN (SELECT turn_id"
        " FROM harnessix.turns WHERE created_at < clock_timestamp() - %s::interval)",
        KEEP,
    )
    rows = await database.call(
        "WITH needed AS (SELECT DISTINCT ON (thread_id) run_id FROM harnessix.turns t"
        f"  WHERE {HAS_CONTEXT} ORDER BY thread_id, position DESC)"
        " UPDATE harnessix.turns t SET context_dropped = true FROM agentweft.runs r"
        " WHERE r.run_id = t.run_id AND r.finished_at < clock_timestamp() - %s::interval"
        f" AND {HAS_CONTEXT} AND t.run_id NOT IN (SELECT run_id FROM needed)"
        " RETURNING t.run_id",
        KEEP,
    )
    # 先登记再删除。中途退出时，下次启动会再次找到它们。
    unneeded = list({str(row["run_id"]) for row in rows})
    await AsyncPostgresSaver(saved.pool).aprune(unneeded, strategy="delete")


async def context_dropped(database: Database, thread_id: UUID, position: int) -> bool:
    """判断到指定的一轮为止的上下文是否已经清理。

    Args:
        database: 会话所在的数据库。
        thread_id: 会话。
        position: 这一轮的序号。

    Returns:
        已经清理为 True；这些轮次本来就没有上下文时为 False。
    """
    rows = await database.call(
        "SELECT context_dropped FROM harnessix.turns t WHERE thread_id = %s AND position <= %s"
        f" AND (context_dropped OR {HAS_CONTEXT}) ORDER BY position DESC LIMIT 1",
        *(thread_id, position),
    )
    return bool(rows and rows[0]["context_dropped"])
