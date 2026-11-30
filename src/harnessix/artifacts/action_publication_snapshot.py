"""Action Artifact发布时的Session快照：调用方观察之后只允许同一Turn的Steering插入。

职责：在发布事务内取当前Thread，并核对调用方快照之后追加的事件全部是该Turn的用户补充输入。
非职责：调用归属、审批与配额校验（由各发布函数在返回的当前Thread上完成）。
"""

from __future__ import annotations

from uuid import UUID

import aiosqlite

from harnessix.domain.errors import KernelError
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import AgentEvent, ItemFinished, ItemStarted, TextContent, Thread


def _is_steering(event: AgentEvent, turn_id: UUID) -> bool:
    """判断事件是否属于该Turn的用户补充输入（user_message文本项的开始或结束）。

    Args:
        event: 调用方快照之后追加的事件。
        turn_id: 正在发布的Turn。

    Returns:
        是同一Turn的`user_message`文本项开始或结束事件时为True。
    """
    payload = event.payload
    return (
        event.turn_id == turn_id
        and isinstance(payload, ItemStarted | ItemFinished)
        and isinstance(payload.content, TextContent)
        and payload.content.kind == "user_message"
    )


async def action_publication_snapshot(
    session: SQLiteSessionStore,
    database: aiosqlite.Connection,
    thread_id: UUID,
    turn_id: UUID,
    expected_sequence: int,
    *,
    subject: str,
) -> Thread:
    """返回事务内的当前Thread；调用方快照之后出现Steering以外的事件时按sequence_conflict拒绝。

    Steering可以在工具规划与执行期间提交，当前Tool Result先完成，补充输入进入下一模型步骤
    （ADR 0072第8条）；因此它不使正在发布的审批材料或命令输出作废。

    Args:
        session: Session Store。
        database: 发布事务的连接（已`BEGIN IMMEDIATE`）。
        thread_id: 调用所属的Thread。
        turn_id: 调用所属的Turn。
        expected_sequence: 调用方读到的Thread序号。
        subject: 写进错误消息的发布对象名称，例如`Action Review`。

    Returns:
        事务内的当前Thread快照。

    Raises:
        KernelError: `sequence_conflict`，Thread不存在、序号小于`expected_sequence`，或之后追加了
            Steering以外的事件。
    """
    conflict = KernelError("sequence_conflict", f"{subject}发布时会话已变化")
    thread = await session._snapshot(database, thread_id)
    if thread is None or thread.sequence < expected_sequence:
        raise conflict
    if thread.sequence > expected_sequence:
        appended = await session._events(database, thread_id, expected_sequence)
        if not all(_is_steering(event, turn_id) for event in appended):
            raise conflict
    return thread
