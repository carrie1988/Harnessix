"""工具执行作用域：把一个未结算调用绑定到它所属的Thread、Turn与Workspace。

Kernel在执行准入时构造`ToolExecutionScope`，工具运行时执行前用它核对调用没有被替换；宿主核对
未结算调用时用`inspection_scope`。作用域只表达调用归属，不是文件系统能力或密码学凭证。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import execution_fingerprint, request_fingerprint
from harnessix.thread.models import Thread, ToolCallContent, Turn, TurnStatus
from harnessix.thread.reducer import get_turn, pending_calls


@dataclass(frozen=True, slots=True)
class ToolExecutionScope:
    """Kernel 注入的调用归属；不是模型参数、文件系统能力或密码学凭证。

    由`for_pending_call`（执行准入，`agent.tool_execution`与Artifact存储使用）或`inspection_scope`
    （只读核对）构造；不可变，可以在协程之间共享。工具运行时执行前调用`validate_call`，确认要执行的
    调用就是作用域绑定的那一个。

    Attributes:
        thread_id: 调用所属Thread的ID。
        turn_id: 调用所属Turn的ID。
        call_id: 绑定的工具调用ID。
        workspace: 构造作用域时Thread的Workspace绝对路径。
        request_fingerprint: 构造作用域时按只读策略版本算出的调用执行指纹（64位小写十六进制），
            等于`approvals.request_fingerprint`的结果。
    """

    thread_id: UUID
    turn_id: UUID
    call_id: UUID
    workspace: str
    request_fingerprint: str

    @classmethod
    def for_pending_call(
        cls, thread: Thread, turn_id: UUID, call: ToolCallContent
    ) -> ToolExecutionScope:
        """为活跃Turn在EXECUTING_TOOLS状态下的一个未结算调用构造执行作用域。

        Args:
            thread: 调用所属的Thread的当前投影。
            turn_id: 调用所属Turn的ID，必须是Thread的活跃Turn。
            call: 要执行的工具调用，必须与该Turn的某个未结算调用完全相等。

        Returns:
            绑定该调用、Thread、Turn与Workspace的执行作用域。

        Raises:
            KernelError: `tool_scope_mismatch`，Turn不是活跃Turn、不在执行工具状态，或调用不是它的
                未结算调用；`turn_not_found`，Thread里没有该Turn。
        """
        turn = get_turn(thread, turn_id)
        if (
            thread.active_turn_id != turn_id
            or turn.status != TurnStatus.EXECUTING_TOOLS
            or not any(pending == call for pending in pending_calls(turn))
        ):
            raise KernelError("tool_scope_mismatch", "工具调用不属于当前活跃执行作用域")
        return cls(
            thread_id=thread.thread_id,
            turn_id=turn_id,
            call_id=call.call_id,
            workspace=thread.workspace,
            request_fingerprint=request_fingerprint(thread, turn, call),
        )

    def validate_call(self, call: ToolCallContent) -> None:
        """核对调用就是作用域绑定的那一个：call_id相同，且按作用域重算的执行指纹一致。

        执行指纹覆盖整个调用（含参数与工具契约指纹），所以调用的任何字段被替换都会被发现。

        Args:
            call: 即将执行的工具调用。

        Raises:
            KernelError: `tool_scope_mismatch`，调用与作用域不匹配。
        """
        if self.call_id != call.call_id or self.request_fingerprint != execution_fingerprint(
            self.thread_id, self.turn_id, self.workspace, call
        ):
            raise KernelError("tool_scope_mismatch", "执行作用域与工具调用不匹配")


def inspection_scope(thread: Thread, turn: Turn, call: ToolCallContent) -> ToolExecutionScope:
    """为宿主核对一个未结算调用构造作用域；不授予执行许可。

    与`ToolExecutionScope.for_pending_call`的区别：不要求Turn处于工具执行状态，因此只能用于
    读取和核对（例如审批前复核、读取调用所属的输出），不能作为执行准入。

    Args:
        thread: 调用所属的Thread的当前投影。
        turn: 调用所属的Turn，必须是Thread的活跃Turn。
        call: 要核对的工具调用，必须是该Turn的未结算调用。

    Returns:
        绑定该调用的作用域，只用于读取与核对。

    Raises:
        KernelError: `tool_scope_mismatch`，Turn不是当前活跃Turn，或调用已经结算。
    """
    if thread.active_turn_id != turn.turn_id or call not in pending_calls(turn):
        raise KernelError("tool_scope_mismatch", "核对对象不属于当前未结算调用")
    return ToolExecutionScope(
        thread.thread_id,
        turn.turn_id,
        call.call_id,
        thread.workspace,
        request_fingerprint(thread, turn, call),
    )
