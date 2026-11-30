"""读取并选择当前Workspace的Thread；只读协议查询，不持有Controller状态。"""

from __future__ import annotations

from typing import Final
from uuid import UUID

from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.projection import ProductViewState
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.protocol.contracts import ThreadView

# 界面一次最多载入的会话数；工作区里更多时拒绝载入。
MAX_PRODUCT_THREADS: Final = 1000


def _ordered_threads(threads: tuple[ThreadView, ...]) -> tuple[ThreadView, ...]:
    return tuple(
        sorted(threads, key=lambda item: (item.updated_at, str(item.thread_id)), reverse=True)
    )


async def _read_all_threads(session: RecoverableAgentSession) -> tuple[ThreadView, ...]:
    """分页读出当前工作区全部未归档的Thread，最近更新的排在前面。

    Raises:
        ProductUIError: `controller_thread_limit`——会话数超过`MAX_PRODUCT_THREADS`；
            `controller_pagination_stalled`——服务端重复给出同一个游标。
    """
    cursor: str | None = None
    seen_cursors: set[str] = set()
    values: list[ThreadView] = []
    while True:
        page = await session.list_threads_page(cursor=cursor, limit=200)
        values.extend(page.threads)
        if len(values) > MAX_PRODUCT_THREADS:
            raise ProductUIError("controller_thread_limit", "Workspace会话数量超过客户端上限")
        cursor = page.next_cursor
        if cursor is None:
            return _ordered_threads(tuple(values))
        if cursor in seen_cursors:
            raise ProductUIError("controller_pagination_stalled", "会话列表分页未推进")
        seen_cursors.add(cursor)


async def _select_thread(
    session: RecoverableAgentSession,
    available: tuple[ThreadView, ...],
    thread_id: UUID,
) -> ProductViewState:
    """选中一个Thread：先让服务端继续它未结束的Turn，再把它的视图读全。

    Raises:
        ProductUIError: `controller_thread_missing`——它不在当前工作区的会话列表里。
    """
    if thread_id not in {thread.thread_id for thread in available}:
        raise ProductUIError("controller_thread_missing", "所选会话不属于当前Workspace")
    await session.resume_thread(thread_id)
    return await session.hydrate_thread(thread_id)


async def _select_optional_thread(
    session: RecoverableAgentSession,
    available: tuple[ThreadView, ...],
    thread_id: UUID | None,
) -> ProductViewState | None:
    return None if thread_id is None else await _select_thread(session, available, thread_id)


async def _open_threads(
    session: RecoverableAgentSession, resume_thread_id: UUID | None
) -> tuple[int, tuple[ThreadView, ...], UUID | None, ProductViewState | None]:
    """建立新连接、列举Thread并恢复显式或上次选中的Thread；返回连接代际、列表、选择与投影。"""

    connection = await session.connect()
    threads = await _read_all_threads(session)
    selected = resume_thread_id or session.client_state().selected_thread_id
    if selected is not None and selected not in {thread.thread_id for thread in threads}:
        if resume_thread_id is not None:
            raise ProductUIError("controller_thread_missing", "恢复会话不属于当前Workspace")
        session.clear_selected_thread()
        selected = None
    view = await _select_optional_thread(session, threads, selected)
    return connection.generation, threads, selected, view
