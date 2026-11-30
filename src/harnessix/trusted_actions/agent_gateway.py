"""把Agent持久调用映射到唯一Trusted Action计划、审批和终态。"""

from __future__ import annotations

from collections.abc import Mapping

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ToolDescriptor
from harnessix.thread.models import (
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)
from harnessix.trusted_actions.agent_gateway_output import (
    SecretOutputProtection,
)
from harnessix.trusted_actions.agent_gateway_output import (
    TrustedActionOutputProvider as TrustedActionOutputProvider,
)
from harnessix.trusted_actions.agent_gateway_support import (
    PlanningContextFactory,
    TrustedActionPresentation,
    build_gateway_state,
    decide_action,
    execute_action,
    gateway_definitions,
    prepare_action,
    recover_action,
    sync_action_decision,
)
from harnessix.trusted_actions.agent_gateway_support import (
    TrustedActionReviewProvider as TrustedActionReviewProvider,
)
from harnessix.trusted_actions.router import TrustedActionRouter


class RouterBackedAgentActionGateway:
    """`TrustedActionGateway`端口的Router实现：一个来源的一组Tool经它进入Router。

    网关只做映射与核对：把Agent持久的线程、轮次与调用身份映射为稳定的计划ID，把Router的事实投影成
    审批请求与Tool Result。批准与执行权始终在Router；Session保存的审批内容只是投影，每次动作前
    都与Router里的计划逐项核对。

    构造后配置不再变化。网关不拥有Router与各Store，`close`只关闭本视图；关闭后的调用以
    `trusted_action_gateway_closed`拒绝。
    """

    def __init__(
        self,
        router: TrustedActionRouter,
        definitions: tuple[ToolDescriptor, ...],
        context: PlanningContextFactory,
        *,
        source: str = "builtin",
        source_id: str = "harnessix.product",
        presentations: Mapping[str, TrustedActionPresentation] | None = None,
        reviews: TrustedActionReviewProvider
        | Mapping[str, TrustedActionReviewProvider]
        | None = None,
        outputs: Mapping[str, TrustedActionOutputProvider] | None = None,
        secret_scope: SecretOutputProtection | None = None,
        owns_secret_scope: bool = False,
    ) -> None:
        """核对Tool目录与Router注册的绑定逐项一致后建立网关。

        Args:
            router: 已注册这些Tool的Router。
            definitions: 模型可见的Tool描述，须与Router里该来源的绑定一一对应。
            context: 为一次调用给出规划上下文的工厂。
            source: Tool来源种类。
            source_id: 来源ID。
            presentations: 各Tool的审批呈现方式，缺省为`tool`。
            reviews: 请求人工批准前生成Review的Provider，按Tool名称给出；网关只有一个Tool时
                也可以直接给一个。
            outputs: 终态时重建正文并发布输出Artifact的Provider，按Tool名称；只适用于
                `process`呈现的Tool。
            secret_scope: 公开输出前检查Secret泄漏的保护能力。
            owns_secret_scope: 为True时`close`一并关闭`secret_scope`。

        Raises:
            KernelError: `trusted_action_gateway_invalid`目录、呈现、Review或输出配置不自洽；
                `trusted_action_gateway_mismatch`Tool描述与Router注册的绑定不一致。
        """
        self._state = build_gateway_state(
            router,
            definitions,
            context,
            source=source,
            source_id=source_id,
            presentations=presentations,
            reviews=reviews,
            outputs=outputs,
            secret_scope=secret_scope,
        )
        self._owns_secret_scope = owns_secret_scope
        self._closed = False

    def definitions(self) -> tuple[ToolDescriptor, ...]:
        """返回本网关的Tool描述副本，按名称排序。

        Returns:
            Tool描述的深拷贝。

        Raises:
            KernelError: `trusted_action_gateway_closed`，网关已关闭。
        """
        self._ensure_open()
        return gateway_definitions(self._state)

    async def prepare(
        self, thread: Thread, turn: Turn, call: ToolCallContent, cancel: CancelToken
    ) -> TrustedActionApprovalRequestContent | ToolResultContent:
        """规划这次调用并走到第一个需要等待的点。

        策略要求审批时返回审批请求（不执行）；策略放行时立即执行并返回Tool Result；策略拒绝，
        或规划与Review阶段出现可由模型改正的确定性拒绝时，返回失败的Tool Result。
        同一调用重复进入得到同一份计划，不会产生第二个效果。见`prepare_action`。

        Args:
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            cancel: 本轮的取消令牌。

        Returns:
            审批请求内容，或终态Tool Result。

        Raises:
            KernelError: `trusted_action_gateway_closed`网关已关闭；其余见`prepare_action`。
            TurnCancelled: 本轮被取消。
        """
        self._ensure_open()
        return await prepare_action(self._state, thread, turn, call, cancel)

    def decide(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        decision: ApprovalDecision,
    ) -> TrustedActionApprovalRequestContent:
        """把审批决定提交给Router，返回带该决定的审批内容，供Session以同一时间戳保存。

        Args:
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            approval: Session里保存的审批请求内容。
            decision: 审批结果、审批人与原因。

        Returns:
            带Router决定与当前Route状态的审批内容副本。

        Raises:
            KernelError: `trusted_action_gateway_closed`网关已关闭；其余见`decide_action`。
        """
        self._ensure_open()
        return decide_action(self._state, thread, turn, call, approval, decision)

    def sync_decision(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
    ) -> TrustedActionApprovalRequestContent | None:
        """Router已有该计划的决定而Session还没有时，返回带该决定的审批内容；否则返回None。

        Args:
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            approval: Session里保存的审批请求内容。

        Returns:
            带Router决定的审批内容副本；Router还没有决定时为None。

        Raises:
            KernelError: `trusted_action_gateway_closed`网关已关闭；其余见`sync_action_decision`。
        """
        self._ensure_open()
        return sync_action_decision(self._state, thread, turn, call, approval)

    async def execute(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent,
        cancel: CancelToken,
    ) -> ToolResultContent:
        """按Session里已持久的决定推进这次调用，返回终态Tool Result。

        批准且Route就绪时执行；已拒绝时返回被拒的结果；Route停在执行中或未知时只对账，
        不重新执行。

        Args:
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            approval: 已保存决定的审批请求内容。
            cancel: 本轮的取消令牌。

        Returns:
            终态Tool Result。

        Raises:
            KernelError: `trusted_action_gateway_closed`网关已关闭；其余见`execute_action`。
            TurnCancelled: 本轮被取消。
        """
        self._ensure_open()
        return await execute_action(self._state, thread, turn, call, approval, cancel)

    async def recover(
        self,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        approval: TrustedActionApprovalRequestContent | None,
        cancel: CancelToken,
    ) -> ToolResultContent | None:
        """本轮收尾或重开时给一次未完成的调用定论：只观察与对账，不启动执行。

        尚未开始的计划（待审批、已批准未Claim）关闭并记为未执行；执行中或未知的Route经对账得出
        结论；已有终态的只补投影。返回None表示只读调用从未规划，由调用方按本轮错误收尾。

        Args:
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型的Tool Call。
            approval: Session里的审批请求内容；None表示没有审批项。
            cancel: 本轮的取消令牌。

        Returns:
            调用的定论Tool Result；只读调用从未规划时为None。

        Raises:
            KernelError: `trusted_action_gateway_closed`网关已关闭；其余见`recover_action`。
            TurnCancelled: 本轮被取消。
        """
        self._ensure_open()
        return await recover_action(self._state, thread, turn, call, approval, cancel)

    def close(self) -> None:
        """关闭能力视图；底层Router及Stores仍由产品组合Owner关闭。

        可重复调用；构造时`owns_secret_scope`为True时同时关闭Secret保护能力（每次调用都会关闭一次）。
        """

        self._closed = True
        if self._owns_secret_scope and self._state.secret_scope is not None:
            self._state.secret_scope.close()

    def _ensure_open(self) -> None:
        """要求网关未关闭。

        Raises:
            KernelError: `trusted_action_gateway_closed`，已调用过`close`。
        """
        if self._closed:
            raise KernelError("trusted_action_gateway_closed", "Trusted Action Gateway已关闭")
