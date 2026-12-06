"""宿主应答器的系统审批：Turn停在宿主可以当场决定的Trusted Action审批时批准并继续（ADR 0113）。

宿主构造`AgentRuntime`时可以给出一个应答器（`ApprovalResponder`）。`AutomaticApprovals`在Turn每次
执行或续跑之后检查结果：Turn停在仍待决定的Trusted Action审批、且应答器给出决定时，经公开审批入口
（`ApprovalReplies.reply_approval`）落账，再续跑Turn；应答器返回None的审批照常交给人工。

本模块不负责：决定的核对与持久化（`approval_replies`）、续跑时的时间预算与结局（`turn_bounded_run`）。
"""

from __future__ import annotations

from uuid import UUID

from harnessix.agent.approval_replies import ApprovalReplies
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.ports import (
    ApprovalResponder,
)
from harnessix.agent.trusted_action_runtime import (
    resume_after_approval,
)
from harnessix.agent.turn_bounded_run import BoundedTurnRun
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import (
    approval_for,
)
from harnessix.thread.models import (
    ItemStatus,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls


class AutomaticApprovals:
    """用宿主应答器当场决定Trusted Action审批，并在决定落账之后续跑Turn。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类只持有宿主给出的应答器。
    并发：两个方法都由执行该Turn的Task在Thread锁外调用；决定的落账在`ApprovalReplies`内取锁。

    Attributes:
        responder: 宿主以系统身份当场决定审批的应答器；None表示全部审批交给人工。
    """

    def __init__(
        self,
        services: KernelServices,
        responder: ApprovalResponder | None,
        replies: ApprovalReplies,
        bounded_run: BoundedTurnRun,
    ) -> None:
        """记下共用依赖、宿主应答器、审批答复入口与Turn的执行外壳。

        Args:
            services: Runtime的共用依赖；本类用到其中的Session与Trusted Action协调器。
            responder: 宿主应答器；None表示全部审批交给人工。
            replies: 审批答复入口；系统决定经它落账。
            bounded_run: Turn的执行外壳；决定落账之后经它续跑Turn。
        """
        self._services = services
        self.responder = responder
        self._replies = replies
        self._bounded_run = bounded_run

    async def settle(
        self, thread_id: UUID, turn_id: UUID, token: CancelToken, result: Turn
    ) -> Turn:
        """执行停在可由宿主决定的审批时，当场批准并继续；其余审批照常交给人工。

        循环：Turn停在`waiting_approval`且`approve`提交了决定时，续跑Turn
        （`resume_after_approval`）并检查新的结果；Turn不再等待审批，或应答器不决定（没有
        应答器、审批不是仍待决定的Trusted Action审批、应答器返回None）时结束。调用方不得持有
        该Thread的锁。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 刚执行或续跑过的Turn。
            token: 本次执行的取消令牌，续跑时沿用。
            result: 执行或续跑得到的Turn。

        Returns:
            不再能由宿主当场决定时的Turn；`result`不在等待审批时原样返回。

        Raises:
            KernelError: 读取Turn失败，或提交决定失败（`approval_conflict`、`approval_closed`
                除外，见`approve`）；续跑中的错误见`BoundedTurnRun.run`。
        """

        while result.status == TurnStatus.WAITING_APPROVAL and await self.approve(
            thread_id, turn_id
        ):
            result = await resume_after_approval(
                self._services.trusted_actions, thread_id, turn_id, token, self._bounded_run.run
            )
        return result

    async def approve(self, thread_id: UUID, turn_id: UUID) -> bool:
        """当前待批审批由宿主应答器认可时，经公开审批入口落盘决定；调用时不得持有Thread锁。

        流程：
        1. 没有宿主应答器时返回False。
        2. 读取Turn；只有Turn停在`waiting_approval`、第一个待执行调用的审批Item仍是`started`、
           且审批内容是Trusted Action审批时才继续，否则返回False。
        3. 应答器返回None（交给人工）时返回False；否则以审批记录的ID与请求指纹调用
           `reply_approval`提交决定。人工恰好先作出决定（`approval_conflict`或
           `approval_closed`）时以已落盘的决定为准，同样返回True。

        Args:
            thread_id: Turn所在的Thread。
            turn_id: 要检查是否停在审批的Turn。

        Returns:
            提交了决定，或审批已被他人决定时为True；没有可由宿主决定的审批时为False。

        Raises:
            KernelError: 读取Turn失败，或`reply_approval`以其他错误码拒绝。
        """

        if self.responder is None:
            return False
        turn = get_turn(await self._services.store.get_thread(thread_id), turn_id)
        calls = pending_calls(turn)
        item = approval_for(turn, calls[0]) if calls else None
        if (
            turn.status != TurnStatus.WAITING_APPROVAL
            or item is None
            or item.status != ItemStatus.STARTED
            or not isinstance(item.content, TrustedActionApprovalRequestContent)
        ):
            return False
        decision = self.responder(item.content)
        if decision is None:
            return False
        try:
            await self._replies.reply_approval(
                thread_id,
                turn_id,
                item.content.approval_id,
                fingerprint=item.content.request_fingerprint,
                decision=decision,
            )
        except KernelError as error:
            # 人工恰好先作出决定时，以已落盘的决定为准继续推进。
            if error.code not in {"approval_conflict", "approval_closed"}:
                raise
        return True
