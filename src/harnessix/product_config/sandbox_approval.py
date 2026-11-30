"""本机沙箱内命令的系统自动批准（ADR 0113第2.1节）。

策略v2把这类命令标记为default.approve-sandboxed-command；Agent内核要求写调用先有批准记录，
所以由宿主以系统身份当场批准。批准前按Router持久计划再核对一次，不只看审批上的策略ID。
"""

from __future__ import annotations

from harnessix.agent.runtime import ApprovalResponder
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome
from harnessix.thread.approvals import SYSTEM_APPROVAL_ACTOR_PREFIX
from harnessix.thread.models import TrustedActionApprovalRequestContent
from harnessix.trusted_actions.policy import SANDBOXED_COMMAND_POLICY_ID
from harnessix.trusted_actions.router import TrustedActionRouter

# 自动批准写入审批记录的批准者；带系统前缀，与人工批准区分。
SANDBOX_APPROVAL_ACTOR = SYSTEM_APPROVAL_ACTOR_PREFIX + "sandbox-policy"
# 算作本机沙箱的执行后端：macOS的Seatbelt与Linux的bubblewrap。
_SANDBOX_BACKENDS = frozenset({"seatbelt", "bubblewrap"})


def sandboxed_command_responder(router: TrustedActionRouter) -> ApprovalResponder:
    """构造自动批准本机沙箱命令的审批应答器；其余审批一律交给人工。

    Args:
        router: 可信Action Router，用来读取审批对应的持久计划。

    Returns:
        审批应答函数：对一项审批请求返回批准决定，或返回None交给人工。
    """

    def respond(content: TrustedActionApprovalRequestContent) -> ApprovalDecision | None:
        """对一项审批请求决定是否由系统自动批准。

        全部满足才批准：策略是`SANDBOXED_COMMAND_POLICY_ID`、展示类别是`process`；Router里的
        计划仍待批准、指纹与审批一致、计划的策略也是沙箱命令策略、沙箱级别是`host_sandboxed`
        且后端属于`_SANDBOX_BACKENDS`。只看审批上的策略ID不够，所以再按持久计划核对一次，
        防止把沙箱外命令当成沙箱内命令放行。

        Args:
            content: 审批请求的内容。

        Returns:
            批准决定（批准者`SANDBOX_APPROVAL_ACTOR`）；不满足条件或读取计划失败时为None。
        """
        if content.policy_id != SANDBOXED_COMMAND_POLICY_ID or content.presentation != "process":
            return None
        # 按Router里的持久计划再核对一次，读取失败时交给人工。
        try:
            route = router.status(content.plan_id)
        except KernelError:
            return None
        execution = route.plan.execution
        if (
            route.state != "pending_approval"
            or route.plan.fingerprint != content.plan_fingerprint
            or execution.policy.policy_id != SANDBOXED_COMMAND_POLICY_ID
            or execution.sandbox.level != "host_sandboxed"
            or execution.sandbox.backend not in _SANDBOX_BACKENDS
        ):
            return None
        return ApprovalDecision(
            outcome=ApprovalOutcome.APPROVED,
            actor=SANDBOX_APPROVAL_ACTOR,
            reason="本机沙箱内的命令自动执行（ADR 0113）",
        )

    return respond
