"""撤销 Agent 自己对一个文件做过的修改。"""

import asyncio
from typing import Annotated
from uuid import UUID

from langchain_core.tools import BaseTool, StructuredTool, ToolException
from pydantic import Field

from harnessix.coding.edits import content_of
from harnessix.coding.machine import Machine
from harnessix.coding.records import Records, SavedEdit
from harnessix.protocol.tool_names import UNDO


async def undoing(machine: Machine, records: Records, thread_id: UUID, file_path: str) -> SavedEdit:
    """找出要撤销的修改。

    Args:
        machine: 本机环境。
        records: 保存着修改前后的内容。
        thread_id: 会话，只能撤销同一个会话中的修改。
        file_path: 模型给出的路径。

    Returns:
        对这个文件最近一次、还没有撤销的修改。

    Raises:
        ToolException: 不能修改这个文件、没有可以撤销的修改，或文件后来又有变化。
    """
    try:
        path = machine.writable_path(file_path)
        current = await asyncio.to_thread(content_of, path)
    except (OSError, ValueError, RuntimeError) as error:
        raise ToolException(f"不能撤销：{error}") from error
    saved = await records.last_edit(thread_id, path)
    if saved is None:
        raise ToolException("本会话没有用文件工具修改过这个文件，或已经全部撤销")
    if current != saved.edit.after:
        raise ToolException("文件在那次修改之后又有变化，不能撤销；请重新读取，再用 edit_file 修改")
    return saved


def undo_tool(machine: Machine, records: Records, thread_id: UUID) -> BaseTool:
    """创建撤销修改的工具。执行之前由 `ToolSupervision` 显示逆向的差异并请用户审批。

    Args:
        machine: 本机环境。
        records: 保存着修改前后的内容。
        thread_id: 会话。

    Returns:
        工具。
    """

    async def undo_edit(
        file_path: Annotated[str, Field(description="文件的绝对路径")],
    ) -> str:
        """撤销你在本会话中对一个文件的最近一次修改，恢复成修改之前的内容。再次调用会撤销更早的一次。

        Args:
            file_path: 文件。

        Returns:
            给模型的说明。
        """
        saved = await undoing(machine, records, thread_id, file_path)
        path, before = str(saved.edit.path), saved.edit.before
        if before is None:
            error = (await asyncio.to_thread(machine.delete, path)).error
        else:
            error = (await asyncio.to_thread(machine.write, path, before)).error
        if error:
            raise ToolException(error)
        await records.forget_edit(saved.call_id)
        return f"已经把 {path} 恢复到修改之前" if before is not None else f"已经删除新建的 {path}"

    return StructuredTool.from_function(coroutine=undo_edit, name=UNDO, handle_tool_error=True)
