"""定义Agent可调用的Tool、Trusted Action与Patch端口。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from harnessix.agent.execution import ToolExecutionScope
from harnessix.agent.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)
from harnessix.artifacts.contracts import ArtifactToolResult
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ApprovalDecision, ApprovalRecord, ToolDescriptor
from harnessix.patches.batch_approval_contracts import ManagedPatchBatchApproval
from harnessix.patches.batch_bridge_contracts import ManagedPatchBatchCallPlan
from harnessix.patches.bridge_contracts import ManagedPatchCallPlan
from harnessix.patches.managed_contracts import PatchRecord

if TYPE_CHECKING:
    from harnessix.patches.agent_bridge import PatchCallResult
    from harnessix.patches.batch_agent_bridge import BatchCallResult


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


class PatchRuntime(Protocol):
    """显式受信 Patch 端口，不是任意写工具注册表。"""

    def definition(self) -> ToolDescriptor: ...

    async def prepare(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ManagedPatchCallPlan: ...

    async def review(
        self,
        call: ToolCallContent,
        scope: ToolExecutionScope,
        plan: ManagedPatchCallPlan,
        cancel: CancelToken,
        *,
        verify_source: bool = True,
    ) -> PatchRecord: ...

    async def execute(
        self,
        call: ToolCallContent,
        scope: ToolExecutionScope,
        plan: ManagedPatchCallPlan,
        approval: ApprovalRecord,
        cancel: CancelToken,
    ) -> PatchCallResult: ...

    async def recover(
        self,
        call: ToolCallContent,
        scope: ToolExecutionScope,
        cancel: CancelToken,
        *,
        plan: ManagedPatchCallPlan | None = None,
        approval: ApprovalRecord | None = None,
    ) -> PatchCallResult: ...


class PatchBatchRuntime(Protocol):
    """独立整组准入，不能由单文件批准或通用写注册替代。"""

    def definition(self) -> ToolDescriptor: ...

    async def prepare(
        self, call: ToolCallContent, scope: ToolExecutionScope, cancel: CancelToken
    ) -> ManagedPatchBatchCallPlan: ...

    async def review(
        self,
        call: ToolCallContent,
        scope: ToolExecutionScope,
        plan: ManagedPatchBatchCallPlan,
        cancel: CancelToken,
        *,
        verify_source: bool = True,
    ) -> ManagedPatchBatchApproval: ...

    async def execute(
        self,
        call: ToolCallContent,
        scope: ToolExecutionScope,
        plan: ManagedPatchBatchCallPlan,
        approval: ApprovalRecord,
        cancel: CancelToken,
    ) -> BatchCallResult: ...

    async def recover(
        self,
        call: ToolCallContent,
        scope: ToolExecutionScope,
        cancel: CancelToken,
        *,
        plan: ManagedPatchBatchCallPlan | None = None,
        approval: ApprovalRecord | None = None,
    ) -> BatchCallResult: ...
