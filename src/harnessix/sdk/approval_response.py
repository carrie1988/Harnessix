"""提交审批决定；Turn时限已过时把这一轮收尾为time_budget_exceeded。终端界面与无人值守客户端共用。

审批超过Turn截止时间后，服务端拒绝新的决定（`approval_expired`），这一轮仍停在等待审批，
事件里没有终态；不收尾时`harnessix exec`的摘要只剩错误码，没有会话与Turn信息。服务端约定由
客户端续跑同一Turn，续跑时把它记为`time_budget_exceeded`失败（与重启后的恢复相同）；这里在收到
`approval_expired`后立即续跑，客户端随后照常跟随到终态。
"""

from __future__ import annotations

from typing import Protocol
from uuid import UUID

from harnessix.protocol.contracts import ApprovalRespondParams
from harnessix.sdk.errors import AgentSDKError


class _ApprovalClient(Protocol):
    """本模块对客户端的最小要求：能提交审批决定、能续跑Turn；`AgentClient`满足它。"""

    async def respond_approval(self, params: ApprovalRespondParams) -> object:
        """提交一次审批决定（见`AgentClient.respond_approval`）。

        Args:
            params: 完整的审批参数。

        Returns:
            记录决定后的Turn快照；本模块不使用返回值。
        """
        ...

    async def resume_turn(self, thread_id: UUID, turn_id: UUID, *, request_id: str) -> object:
        """在调用内继续执行一个Turn（见`AgentClient.resume_turn`）。

        Args:
            thread_id: Turn所属的Thread。
            turn_id: 要继续的Turn。
            request_id: 命令的幂等身份。

        Returns:
            Turn停下时的快照；本模块不使用返回值。
        """
        ...


async def respond_approval_or_close_expired(
    client: _ApprovalClient, params: ApprovalRespondParams
) -> bool:
    """提交审批决定；审批已过期时续跑同一Turn，使它以时限失败结束。

    流程：
    1. 调用`respond_approval`提交决定，成功即返回`True`；
    2. 服务端以`approval_expired`拒绝时，以由原`request_id`派生的身份（加`-expired`后缀）调用
       `resume_turn`，服务端把这一轮结算为`time_budget_exceeded`失败，返回`False`；
       重复调用时续跑命令按同一身份幂等，不会产生第二次续跑；
    3. 其他错误原样抛出。

    Args:
        client: 能提交审批决定、能续跑Turn的客户端，通常是`AgentClient`。
        params: 完整的审批参数。

    Returns:
        决定被接受时为`True`；审批已过期、已续跑收尾时为`False`。调用方随后照常跟随事件到终态。

    Raises:
        AgentSDKError: `approval_expired`以外的错误原样抛出；续跑自身的错误同样抛出。
    """

    try:
        await client.respond_approval(params)
    except AgentSDKError as error:
        if error.code != "approval_expired":
            raise
        await client.resume_turn(
            params.thread_id, params.turn_id, request_id=f"{params.request_id}-expired"
        )
        return False
    return True
