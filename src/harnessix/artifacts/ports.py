"""事务Artifact存储：定义依赖倒置端口，不提供具体基础设施实现。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

from harnessix.artifacts.contracts import (
    ArtifactOmittedField,
    ArtifactRef,
    ArtifactToolResult,
    HistoryArtifactPurpose,
)
from harnessix.session.ports import SessionStore
from harnessix.thread.models import Thread, ToolCallContent

if TYPE_CHECKING:
    from harnessix.domain.cancellation import CancelToken


@runtime_checkable
class ArtifactAccessScope(Protocol):
    """把Thread记录的工作区换成当前读取能力的`scope`；存档的发布与读取都限定在这个范围内。

    由持有工作区读取能力的一方实现（如`CodingToolRuntime`）。可在运行时用`isinstance`判断。
    """

    async def artifact_workspace_scope(self, workspace: str, cancel: CancelToken) -> str:
        """确认`workspace`就是已绑定且仍可访问的工作区，返回其`scope`；不符时以`KernelError`失败。

        Args:
            workspace: Thread记录的Workspace标识。
            cancel: 本轮的取消令牌。

        Returns:
            当前读取能力的Scope，64位小写十六进制摘要；发布与读取都以它限定Artifact归属。
        """
        ...


class ArtifactReferenceVerifier(Protocol):
    """证明模型历史里的存档引用仍然成立；在把历史引用放进模型请求之前调用。"""

    @property
    def session(self) -> SessionStore:
        """存档所依附的Session Store。"""
        ...

    async def verify_reference(
        self,
        thread_id: UUID,
        call_id: UUID,
        reference: ArtifactRef,
        *,
        workspace_scope: str,
        purpose: HistoryArtifactPurpose,
        omitted_field: ArtifactOmittedField | None = None,
    ) -> None:
        """核对一条引用：存档存在、未过期、未损坏，且与调用、用途和工作区范围一致。

        Args:
            thread_id: 引用所属的Thread。
            call_id: 产生（或读取）该存档的工具调用。
            reference: 历史里记录的存档引用。
            workspace_scope: 当前工作区读取能力的`scope`。
            purpose: 引用在历史里的用途。
            omitted_field: 结果里被存档替代而省略的字段；给出时存档正文必须覆盖它。

        Raises:
            KernelError: 引用不成立；错误码由实现给出。
        """
        ...


class ArtifactPublisher(ArtifactReferenceVerifier, Protocol):
    """存档只读工具的完整输出，并把带引用的结果追加到Thread。"""

    async def publish(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        output: ArtifactToolResult,
        *,
        expected_sequence: int,
        max_output_chars: int,
    ) -> Thread:
        """在一个事务里存档`output`的完整记录并追加带引用的Tool Result，返回追加后的Thread。

        存档放不下时结果照常提交并说明省略原因；`expected_sequence`与Thread当前序号不符时失败。

        Args:
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            call: 产生输出的只读工具调用。
            output: Scoped Tool的捕获结果；它的`publisher`必须是本发布器。
            expected_sequence: 调用方读到的Thread序号。
            max_output_chars: 带引用的结果JSON允许的最大Unicode字符数。

        Returns:
            追加结果之后的Thread。

        Raises:
            KernelError: 发布失败；错误码由实现给出。
        """
        ...
