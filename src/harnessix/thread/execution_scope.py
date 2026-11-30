"""持久Agent状态机：协调Tool调用的审批判定与Executor入口。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import execution_fingerprint, request_fingerprint
from harnessix.thread.models import Thread, ToolCallContent, Turn, TurnStatus
from harnessix.thread.reducer import get_turn, pending_calls


@dataclass(frozen=True, slots=True)
class ToolExecutionScope:
    """Kernel 注入的调用归属；不是模型参数、文件系统能力或密码学凭证。"""

    thread_id: UUID
    turn_id: UUID
    call_id: UUID
    workspace: str
    request_fingerprint: str

    @classmethod
    def for_pending_call(
        cls, thread: Thread, turn_id: UUID, call: ToolCallContent
    ) -> ToolExecutionScope:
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
        if self.call_id != call.call_id or self.request_fingerprint != execution_fingerprint(
            self.thread_id, self.turn_id, self.workspace, call
        ):
            raise KernelError("tool_scope_mismatch", "执行作用域与工具调用不匹配")


def inspection_scope(thread: Thread, turn: Turn, call: ToolCallContent) -> ToolExecutionScope:
    """为宿主核对一个未结算调用构造作用域；不授予执行许可。

    与`ToolExecutionScope.for_pending_call`的区别：不要求Turn处于工具执行状态，因此只能用于
    读取和核对（例如审批前复核、读取调用所属的输出），不能作为执行准入。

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
