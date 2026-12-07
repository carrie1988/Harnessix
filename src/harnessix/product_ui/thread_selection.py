"""读取并选择当前Workspace的Thread；只读协议查询，不持有Controller状态。"""

from __future__ import annotations

from typing import Final, TypedDict
from uuid import UUID

from harnessix.product_ui.errors import ProductUIError
from harnessix.product_ui.projection import ProductViewState
from harnessix.product_ui.session import RecoverableAgentSession
from harnessix.protocol.contracts import SkippedMcpTool, ThreadView, UnavailableMcpServer

# 界面一次最多载入的会话数；工作区里更多时拒绝载入。
MAX_PRODUCT_THREADS: Final = 1000


def _ordered_threads(threads: tuple[ThreadView, ...]) -> tuple[ThreadView, ...]:
    """把会话按最近更新在前排序，更新时间相同时按Thread ID文本倒序，使顺序确定。

    Args:
        threads: 从各页读出的会话，顺序不限。

    Returns:
        排好序的新元组；输入为空时返回空元组。
    """
    return tuple(
        sorted(threads, key=lambda item: (item.updated_at, str(item.thread_id)), reverse=True)
    )


async def _read_all_threads(session: RecoverableAgentSession) -> tuple[ThreadView, ...]:
    """分页读出当前工作区全部未归档的Thread，最近更新的排在前面。

    流程：
    1. 从没有游标开始，每页最多读200个会话，累加到结果里；
    2. 累计数超过`MAX_PRODUCT_THREADS`时立即拒绝，不再读后续页；
    3. 服务端不再给出下一页游标时排序后返回；
    4. 游标与之前出现过的某个游标相同时视为分页停滞并拒绝，防止无限循环。

    Args:
        session: 已连接就绪的会话。

    Returns:
        按`_ordered_threads`排序的全部未归档会话；工作区没有会话时为空元组。

    Raises:
        ProductUIError: `controller_thread_limit`——会话数超过`MAX_PRODUCT_THREADS`；
            `controller_pagination_stalled`——服务端重复给出同一个游标；以及
            `list_threads_page`传出的`connection_not_ready`。
        AgentSDKError: 读取失败；连接类错误同时把会话连接记为BROKEN。
    """
    # 下一页的游标；None表示第一页。
    cursor: str | None = None
    # 已经用过的游标，用来发现服务端重复给出同一游标。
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

    流程：
    1. 确认它在当前工作区的会话列表里，否则拒绝且不发任何请求；
    2. 发送`thread/resume`，让服务端Runtime接着驱动它未结束的Turn（服务端保证可重复调用）；
    3. 经`hydrate_thread`读全视图，并把它记为客户端状态里的选中会话。

    Args:
        session: 已连接就绪的会话。
        available: 当前工作区的会话列表，即`ProductControllerState.threads`。
        thread_id: 要选中的Thread。

    Returns:
        读全之后的Thread视图。

    Raises:
        ProductUIError: `controller_thread_missing`——它不在当前工作区的会话列表里；以及恢复
            视图时的投影与状态存储错误。
        AgentSDKError: 恢复或读取失败。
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
    """在给出了Thread时按`_select_thread`选中它，否则什么也不做。

    Args:
        session: 已连接就绪的会话。
        available: 当前工作区的会话列表。
        thread_id: 要选中的Thread；None表示不选中任何会话。

    Returns:
        选中Thread的视图；`thread_id`为None时返回None。

    Raises:
        ProductUIError: 同`_select_thread`。
        AgentSDKError: 同`_select_thread`。
    """
    return None if thread_id is None else await _select_thread(session, available, thread_id)


class OpenedConnection(TypedDict):
    """`_open_threads`的结果：建立连接后要发布到Controller快照的字段，键名就是快照字段名。

    Attributes:
        connection_generation: 新连接代际。
        threads: 排好序的会话列表。
        selected_thread_id: 选中的Thread ID；None表示没有选中。
        thread_view: 选中Thread的视图；没有选中时为None。
        unavailable_mcp_servers: 握手结果里服务端启动时没连上的MCP Server。
        skipped_mcp_tools: 握手结果里连上的MCP Server跳过的工具。
    """

    connection_generation: int
    threads: tuple[ThreadView, ...]
    selected_thread_id: UUID | None
    thread_view: ProductViewState | None
    unavailable_mcp_servers: tuple[UnavailableMcpServer, ...]
    skipped_mcp_tools: tuple[SkippedMcpTool, ...]


async def _open_threads(
    session: RecoverableAgentSession, resume_thread_id: UUID | None
) -> OpenedConnection:
    """建立新连接、列举Thread并恢复显式或上次选中的Thread；返回要发布到Controller快照的字段。

    启动（`ProductController.start`）与重连（`ReconnectIntent`）共用这一步。

    流程：
    1. 经`session.connect`关闭旧连接并建立新一代连接；
    2. 读出全部未归档会话；
    3. 要选中的会话取显式给出的`resume_thread_id`，没有时取客户端状态里上次选中的会话；
    4. 要选中的会话不在列表里时：显式给出的拒绝；上次选中的只清除本地记录，不选中任何会话；
    5. 有要选中的会话时恢复服务端驱动并读全它的视图。
    任何一步失败时异常原样上抛，后续步骤不再执行。

    Args:
        session: 要（重新）连接的会话。
        resume_thread_id: 显式要恢复的Thread；None表示沿用上次的选择。

    Returns:
        新连接代际、会话列表、选中的Thread与它的视图，以及握手结果里没连上的MCP Server与跳过的
        MCP工具。

    Raises:
        ProductUIError: `controller_thread_missing`——显式要恢复的Thread不在当前工作区；以及
            连接、分页与投影错误。
        AgentSDKError: 握手或读取失败。
    """

    # 1～2. 新连接与会话列表。
    connection = await session.connect()
    threads = await _read_all_threads(session)
    # 3～4. 确定要选中的会话；失效的本地选择只清除，不报错。
    selected = resume_thread_id or session.client_state().selected_thread_id
    if selected is not None and selected not in {thread.thread_id for thread in threads}:
        if resume_thread_id is not None:
            raise ProductUIError("controller_thread_missing", "恢复会话不属于当前Workspace")
        session.clear_selected_thread()
        selected = None
    # 5. 恢复并读全选中的会话。
    view = await _select_optional_thread(session, threads, selected)
    initialized = connection.initialized
    return OpenedConnection(
        connection_generation=connection.generation,
        threads=threads,
        selected_thread_id=selected,
        thread_view=view,
        unavailable_mcp_servers=() if initialized is None else initialized.unavailable_mcp_servers,
        skipped_mcp_tools=() if initialized is None else initialized.skipped_mcp_tools,
    )
