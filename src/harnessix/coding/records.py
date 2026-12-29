"""编程 Agent 需要保存的内容，由宿主写入本机数据库。"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from harnessix.coding.edits import Edit
from harnessix.protocol.contracts import PublicArtifactRef


@dataclass(frozen=True, slots=True)
class Note:
    """用户在执行过程中追加的说明。

    Attributes:
        note_id: 编号，同时用作记录中这条消息的编号。
        text: 内容。
    """

    note_id: UUID
    text: str


@dataclass(frozen=True, slots=True)
class SavedEdit:
    """已经写入文件的一次修改。

    Attributes:
        call_id: 执行修改的调用。
        edit: 修改前后的内容。
    """

    call_id: UUID
    edit: Edit


class Records(Protocol):
    """保存与读取一轮对话的附属内容。"""

    async def notes(self, turn_id: UUID) -> Sequence[Note]:
        """读取用户追加的说明。

        Args:
            turn_id: 一轮对话。

        Returns:
            全部说明，按提交顺序排列。
        """
        ...

    async def seal(self, turn_id: UUID, heard: int) -> bool:
        """模型准备结束时调用，此后不再接受说明。

        Args:
            turn_id: 一轮对话。
            heard: 模型已经读过的说明数。

        Returns:
            还有没读过的说明时为 False，此时模型应当继续。
        """
        ...

    async def begin(self, turn_id: UUID, call_id: UUID) -> bool:
        """在执行有副作用的调用之前登记。

        Args:
            turn_id: 一轮对话。
            call_id: 工具调用。

        Returns:
            首次登记为 True；为 False 说明上次执行中断，结果不明。
        """
        ...

    async def save_edit(self, turn_id: UUID, call_id: UUID, edit: Edit) -> None:
        """保存一次修改前后的内容，供撤销使用。

        Args:
            turn_id: 一轮对话。
            call_id: 工具调用。
            edit: 修改。
        """
        ...

    async def last_edit(self, thread_id: UUID, path: Path) -> SavedEdit | None:
        """读取一个会话中对一个文件最近的一次修改。

        Args:
            thread_id: 会话。
            path: 文件的绝对路径。

        Returns:
            修改；没有修改过，或已经全部撤销时为 None。
        """
        ...

    async def forget_edit(self, call_id: UUID) -> None:
        """去掉一次已经撤销的修改，下次撤销的是更早的一次。

        Args:
            call_id: 执行修改的调用。
        """
        ...

    async def save_diff(self, thread_id: UUID, edit: Edit, workspace: Path) -> PublicArtifactRef:
        """保存差异，供用户审批时查看。

        Args:
            thread_id: 会话。
            edit: 修改。
            workspace: 工作区，差异中显示相对它的路径。

        Returns:
            附件引用。
        """
        ...
