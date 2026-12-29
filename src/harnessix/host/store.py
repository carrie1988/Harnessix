"""会话与各轮对话的存储，表的定义见 `schema.sql`。执行期间的附属内容见 `records`。"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple
from uuid import UUID

from agentweft.storage.database import Database
from psycopg.types.json import Jsonb

from harnessix.domain.errors import KernelError
from harnessix.host.retention import HAS_CONTEXT

type Row = Mapping[str, Any]

# 建表脚本，可以重复执行。
_SCHEMA = Path(__file__).with_name("schema.sql")


class Activation(NamedTuple):
    """一次启动使用的配置。

    Attributes:
        config_sha256: 产品配置的摘要。
        profile_id: 选用的模型配置。
        action_sha256: 执行配置的摘要。
    """

    config_sha256: str | None = None
    profile_id: str | None = None
    action_sha256: str | None = None


async def activate(database: Database, used: Activation, expected: Activation) -> None:
    """记录本次启动使用的配置。

    Args:
        database: 已经打开的连接池。
        used: 本次使用的配置。
        expected: 调用方认为当前正在使用的配置；为 None 的项目不核对。

    Raises:
        KernelError: 当前配置与调用方认为的不同，说明其他人刚刚更换了配置。
    """
    rows = await database.call(
        "SELECT config_sha256, profile_id, action_sha256 FROM harnessix.activations"
        " ORDER BY position DESC LIMIT 1"
    )
    current = Activation(**rows[0]) if rows else Activation()
    if any(want not in (None, now) for want, now in zip(expected, current, strict=True)):
        raise KernelError("product_config_activation_conflict", "活动配置已被其他操作更换")
    if used != current:
        await database.call(
            "INSERT INTO harnessix.activations (config_sha256, profile_id, action_sha256)"
            " VALUES (%s, %s, %s)",
            *used,
        )


class Store:
    """本机全部会话。同一会话的写操作由调用方逐个执行。"""

    def __init__(self, database: Database) -> None:
        """指定数据库。

        Args:
            database: 已经打开的连接池。
        """
        self.database = database

    async def prepare(self) -> None:
        """创建表，已经存在时不做改动；接管上次没有执行完的任务。"""
        async with self.database.session() as conn:
            # 含有多条语句的脚本不能作为预编译语句执行。
            await conn.execute(_SCHEMA.read_bytes(), prepare=False)
            # 数据库只有本进程使用，此时仍在执行的任务都属于已经退出的进程，立即接管。
            await conn.execute(
                "UPDATE agentweft.runs SET lease_until = clock_timestamp() WHERE state = 'running'"
            )

    async def create(self, thread_id: UUID, workspace: str) -> None:
        """创建会话。

        Args:
            thread_id: 会话。
            workspace: 工作区。
        """
        await self.database.call(
            "INSERT INTO harnessix.threads (thread_id, workspace) VALUES (%s, %s)"
            " ON CONFLICT DO NOTHING",
            *(thread_id, workspace),
        )

    async def fork(self, source: UUID, target: UUID, turns: int) -> None:
        """从一个会话分出新的会话，两者共用此前的对话。

        Args:
            source: 来源会话。
            target: 新会话。
            turns: 保留前几轮。
        """
        await self.database.call(
            "WITH created AS (INSERT INTO harnessix.threads (thread_id, workspace, forked_from)"
            " SELECT %s, workspace, thread_id FROM harnessix.threads WHERE thread_id = %s"
            " ON CONFLICT DO NOTHING RETURNING thread_id)"
            " INSERT INTO harnessix.turns SELECT created.thread_id, position, turn_id, run_id,"
            " first_cursor, request_id, retry_of, prompt, limits, created_at, sealed,"
            " context_dropped FROM created, harnessix.turns t"
            " WHERE t.thread_id = %s AND position <= %s",
            *(target, source, source, turns),
        )

    async def archive(self, thread_id: UUID, reason: str | None) -> None:
        """归档会话。

        Args:
            thread_id: 会话。
            reason: 原因。
        """
        await self.database.call(
            "UPDATE harnessix.threads SET archived_at = clock_timestamp(), archive_reason = %s"
            " WHERE thread_id = %s AND archived_at IS NULL",
            *(reason, thread_id),
        )

    async def thread(self, thread_id: UUID) -> dict[str, Any] | None:
        """读取会话。

        Args:
            thread_id: 会话。

        Returns:
            会话的一行；不存在时为 None。
        """
        rows = await self.database.call(
            "SELECT * FROM harnessix.threads WHERE thread_id = %s", thread_id
        )
        return rows[0] if rows else None

    async def page(
        self, after: UUID | None, archived: bool | None, limit: int
    ) -> list[dict[str, Any]]:
        """按编号顺序列出会话。

        Args:
            after: 从哪个会话之后开始。
            archived: 只列出已归档或未归档的；None 表示全部。
            limit: 最多几个。

        Returns:
            会话。
        """
        return await self.database.call(
            "SELECT * FROM harnessix.threads WHERE (%s::uuid IS NULL OR thread_id > %s)"
            " AND (%s::boolean IS NULL OR (archived_at IS NOT NULL) = %s)"
            " ORDER BY thread_id LIMIT %s",
            *(after, after, archived, archived, limit),
        )

    async def turns(self, thread_id: UUID, after: int) -> list[dict[str, Any]]:
        """读取一个游标之后的事件所属的各轮，不含执行情况。

        Args:
            thread_id: 会话。
            after: 游标。

        Returns:
            按顺序排列的各轮，第一轮可能只有后半部分在游标之后。
        """
        return await self.database.call(
            "SELECT * FROM harnessix.turns WHERE thread_id = %s AND position >= coalesce("
            " (SELECT max(position) FROM harnessix.turns WHERE thread_id = %s"
            " AND first_cursor <= %s), 1) ORDER BY position",
            *(thread_id, thread_id, after),
        )

    async def latest(self, thread_id: UUID) -> dict[str, Any] | None:
        """读取会话的最后一轮与它的执行情况。

        Args:
            thread_id: 会话。

        Returns:
            最后一轮；还没有对话时为 None。
        """
        rows = await self.database.call(
            "SELECT * FROM harnessix.turn_views WHERE thread_id = %s"
            " AND position = (SELECT max(position) FROM harnessix.turns WHERE thread_id = %s)",
            *(thread_id, thread_id),
        )
        return rows[0] if rows else None

    async def turn(self, thread_id: UUID, turn_id: UUID) -> dict[str, Any] | None:
        """读取一轮与它的执行情况。

        Args:
            thread_id: 会话。
            turn_id: 一轮对话。

        Returns:
            这一轮；不存在时为 None。
        """
        rows = await self.database.call(
            "SELECT * FROM harnessix.turn_views WHERE thread_id = %s AND turn_id = %s",
            *(thread_id, turn_id),
        )
        return rows[0] if rows else None

    async def add_turn(self, turn: Row) -> None:
        """登记新的一轮。

        Args:
            turn: 各列的值，见 `schema.sql`。
        """
        await self.database.call(
            "INSERT INTO harnessix.turns (thread_id, position, turn_id, first_cursor, request_id,"
            " retry_of, prompt, limits) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            *(turn["thread_id"], turn["position"], turn["turn_id"], turn["first_cursor"]),
            *(turn["request_id"], turn["retry_of"], turn["prompt"], Jsonb(turn["limits"])),
        )

    async def assign(self, turn_id: UUID, run_id: UUID) -> None:
        """记下执行一轮对话的任务。

        Args:
            turn_id: 一轮对话。
            run_id: 任务。
        """
        await self.database.call(
            "UPDATE harnessix.turns SET run_id = %s WHERE turn_id = %s", *(run_id, turn_id)
        )

    async def unassigned(self) -> list[dict[str, Any]]:
        """找出已经登记但还没有交给任务执行的各轮，只在进程意外退出后才会出现。

        Returns:
            各轮。
        """
        return await self.database.call("SELECT * FROM harnessix.turns WHERE run_id IS NULL")

    async def unfinished(self) -> list[dict[str, Any]]:
        """列出没有结束的各轮。

        Returns:
            各轮与它们的执行情况。
        """
        return await self.database.call(
            "SELECT * FROM harnessix.turn_views WHERE finished_at IS NULL AND run_id IS NOT NULL"
        )

    async def resumable(self, thread_id: UUID) -> dict[str, Any] | None:
        """找到会话中最近保存了上下文的一轮。启动前就取消的一轮没有上下文。

        Args:
            thread_id: 会话。

        Returns:
            这一轮与它的执行情况；会话还没有上下文时为 None。
        """
        rows = await self.database.call(
            f"SELECT * FROM harnessix.turn_views t WHERE thread_id = %s AND {HAS_CONTEXT}"
            " ORDER BY position DESC LIMIT 1",
            thread_id,
        )
        return rows[0] if rows else None
