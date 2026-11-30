"""Agent调用到Trusted Action的稳定身份映射；不接受模型提供计划或幂等身份。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel

from harnessix.domain.cancellation import CancelToken
from harnessix.execution.contracts import canonical_digest
from harnessix.thread.approvals import trusted_action_invocation_id
from harnessix.thread.models import Thread, ToolCallContent, Turn
from harnessix.trusted_actions.contracts import CodingActionInvocation, TrustedToolBinding

if TYPE_CHECKING:
    from harnessix.trusted_actions.router import ActionPlanningContext, ResolvedAction


class AgentActionPreparer(Protocol):
    """注册宿主在首次规划前观察材料；只返回资源，不拥有策略或执行入口。"""

    async def prepare(
        self,
        invocation: CodingActionInvocation,
        arguments: BaseModel,
        context: ActionPlanningContext,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        cancel: CancelToken,
    ) -> ResolvedAction:
        """在首次规划前异步观察这次调用需要的材料，返回资源解析结果。

        只在该调用还没有Route时调用；收到的调用、参数、线程、轮次与Tool Call都是副本。
        返回值必须是`ResolvedAction`本身：Router重建并校验它之后，照常判定策略、捕获快照并规划。

        Args:
            invocation: 已规范化的调用。
            arguments: 解码后的参数。
            context: 规划上下文；其`checkpoint`已接上本轮的取消与期限。
            thread: 调用所在线程。
            turn: 调用所在轮次。
            call: 模型发出的Tool Call。
            cancel: 本轮的取消令牌。

        Returns:
            资源解析结果；可带`expected_workspace`，规划重新捕获的快照必须与它相同。
        """
        ...


def build_agent_action_invocation(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    binding: TrustedToolBinding,
    *,
    requires_idempotency: bool,
) -> CodingActionInvocation:
    """由Agent持久的调用身份构造Router调用请求；计划ID与幂等键都不取自模型。

    计划ID由线程ID、轮次ID、调用ID与Tool指纹确定性导出：进程重启后重放同一调用得到同一份计划，
    不会产生第二个效果。幂等键（需要时）由同一组身份导出。

    Args:
        thread: 调用所在线程。
        turn: 调用所在轮次。
        call: 模型发出的Tool Call。
        binding: Router里该Tool的绑定；来源、版本与指纹取自它。
        requires_idempotency: 该Tool是否必须携带幂等键。

    Returns:
        调用请求：`invocation_id`为导出的计划ID，参数原样取自`call.arguments`（规划时再规范化）；
        需要幂等键时为`harnessix.agent-trusted-action-idempotency/v1`身份对象的规范JSON摘要，
        否则为None。
    """
    plan_id = trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
    idempotency_key = None
    if requires_idempotency:
        idempotency_key = canonical_digest(
            {
                "spec_version": "harnessix.agent-trusted-action-idempotency/v1",
                "thread_id": str(thread.thread_id),
                "turn_id": str(turn.turn_id),
                "call_id": str(call.call_id),
                "tool_fingerprint": call.tool_fingerprint,
            }
        )
    return CodingActionInvocation(
        invocation_id=plan_id,
        source=binding.source,
        source_id=binding.source_id,
        tool=binding.tool,
        tool_version=binding.tool_version,
        tool_fingerprint=binding.tool_fingerprint,
        arguments=call.arguments,
        idempotency_key=idempotency_key,
    )
