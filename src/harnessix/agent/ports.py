"""定义Agent可调用的Tool与Trusted Action端口。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from harnessix.artifacts.contracts import ArtifactToolResult
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ApprovalDecision, ToolDescriptor
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)


class ToolRuntime(Protocol):
    def definitions(self) -> tuple[ToolDescriptor, ...]: ...

    async def execute(self, call: ToolCallContent, cancel: CancelToken) -> ToolResultContent: ...


class ScopedToolRuntime(Protocol):
    def definitions(self) -> tuple[ToolDescriptor, ...]: ...

    async def execute_scoped(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ToolResultContent | ArtifactToolResult: ...


@dataclass(frozen=True, slots=True)
class ModelToolSelection:
    """Tools exposed for one model step and the required call behavior."""

    tools: tuple[ToolDescriptor, ...]
    choice: Literal["auto", "required"] = "auto"
    forced_tool: str | None = None
    exclusive_tool_groups: tuple[tuple[str, ...], ...] = ()
    # 视图对本步工具受限原因及解锁条件的说明；只是模型提示，不授予执行权限。
    notice: str | None = None


class ModelToolView(Protocol):
    """Select the exact registered tools advertised for the next model step."""

    def select(
        self,
        turn: Turn,
        definitions: tuple[ToolDescriptor, ...],
    ) -> ModelToolSelection | tuple[ToolDescriptor, ...]: ...


class InPlaceTurnToolView(ModelToolView, Protocol):
    """select只读取传入的Turn、不修改也不保留其中任何对象的视图（ADR 0168）。

    reads_turn_in_place为True时，Runtime把Session中的Turn（去掉请求说明的浅副本）直接交给select，
    不先深拷贝，与admit_call一样；为False或没有该属性的视图仍拿到独立的深拷贝。
    """

    @property
    def reads_turn_in_place(self) -> bool: ...


@runtime_checkable
class ModelToolCallAdmission(Protocol):
    """视图对已提出调用的准入判定：只能拒绝为可纠正的失败结果，不授予任何执行权限。

    判定只依赖持久Turn事实，恢复重放得到相同结论；拒绝的调用不请求审批、不执行。
    """

    def admit_call(self, turn: Turn, call: ToolCallContent) -> AgentFailure | None: ...


class ToolStepNoticeSource(Protocol):
    """一步的工具结果全部落账后，宿主要告诉模型的已观察事实；没有则为None。

    结论只依赖Thread持久事实（不读模型历史视图，压缩后不变），恢复重放得到相同结论；
    只是模型提示，不授予执行权限，也不改写已落账的工具结果。
    """

    def step_notice(self, thread: Thread, turn: Turn) -> str | None: ...


class NoTools:
    def definitions(self) -> tuple[ToolDescriptor, ...]:
        return ()

    async def execute(self, call: ToolCallContent, cancel: CancelToken) -> ToolResultContent:
        cancel.checkpoint()
        return ToolResultContent(call_id=call.call_id, outcome="failed")


class TrustedActionGateway(Protocol):
    """Agent统一高风险Action端口；批准与执行权由实现背后的Router持有。"""

    def definitions(self) -> tuple[ToolDescriptor, ...]: ...

    async def prepare(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        cancel: CancelToken,
    ) -> TrustedActionApprovalRequestContent | ToolResultContent: ...

    def decide(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        decision: ApprovalDecision,
    ) -> TrustedActionApprovalRequestContent: ...

    def sync_decision(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
    ) -> TrustedActionApprovalRequestContent | None: ...

    async def execute(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        cancel: CancelToken,
    ) -> ToolResultContent: ...

    async def recover(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent | None,
        cancel: CancelToken,
    ) -> ToolResultContent | None: ...

    def close(self) -> None: ...
