"""审批与执行指纹的纯函数：计算指纹、查找审批Item、核对审批请求与调用的绑定和时效。

指纹是规范JSON（键排序、紧凑分隔、拒绝NaN）的SHA-256，把审批或执行准入绑定到确定的Thread、Turn、
Workspace与完整调用；调用或计划有任何变化，指纹就不再匹配。指纹不是密码学凭证，也不代表文件内容；
磁盘与宿主侧的事实由各桥接自行核对。

不负责：作出审批决定、执行工具、持久化事件。
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from uuid import UUID, uuid5

from pydantic import ValidationError

from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalOutcome,
    EffectClass,
    ToolDescriptor,
    utc_now,
)
from harnessix.patches.batch_bridge_contracts import ManagedPatchBatchCallPlan
from harnessix.patches.batch_contracts import PatchBatchProposal
from harnessix.patches.bridge_contracts import ManagedPatchCallPlan
from harnessix.patches.contracts import PatchProposal
from harnessix.processes.bridge_contracts import PROCESS_AGENT_FRONTENDS, AgentProcessCallPlan
from harnessix.processes.contracts import ProcessRequest
from harnessix.processes.test_contracts import RunTestsInput
from harnessix.thread.models import (
    ApprovalContent,
    ApprovalRequestContent,
    Item,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    ProcessApprovalRequestContent,
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)

# 只读审批与执行作用域指纹里的策略版本，与ApprovalRequestContent.policy_version取值相同。
READ_ONLY_POLICY_VERSION = "kernel-read-only/v1"
# 导出Trusted Action Plan ID的UUIDv5命名空间；改动它会让已持久化的调用导出不同的Plan ID。
_TRUSTED_ACTION_NAMESPACE = UUID("f5cc2cc0-5b13-4f37-bd6e-7b3111b10c03")


def _fingerprint(value: object) -> str:
    """规范JSON（键排序、紧凑分隔、保留非ASCII、拒绝NaN）的SHA-256十六进制摘要。"""
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


def tool_fingerprint(definition: ToolDescriptor) -> str:
    """工具定义的契约指纹，即ToolDescriptor规范JSON的摘要。

    调用发起时写入ToolCallContent；执行前与当前定义比对，任何字段变化都使旧调用不能执行
    （tools.runtime以`tool_contract_changed`拒绝）。
    """
    return _fingerprint(definition.model_dump(mode="json"))


def request_fingerprint(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    *,
    policy_version: str = READ_ONLY_POLICY_VERSION,
) -> str:
    """以Thread的身份与Workspace计算调用的审批与执行指纹（见`execution_fingerprint`）。

    绑定当前只读契约；不是Workspace内容哈希，也不是操作系统层面的授权凭证。
    """
    return execution_fingerprint(
        thread.thread_id, turn.turn_id, thread.workspace, call, policy_version=policy_version
    )


def execution_fingerprint(
    thread_id: UUID,
    turn_id: UUID,
    workspace: str,
    call: ToolCallContent,
    *,
    policy_version: str = READ_ONLY_POLICY_VERSION,
) -> str:
    """一次调用的执行指纹：策略版本、Thread、Turn、Workspace与完整调用的规范JSON摘要。

    审批请求与进程内执行作用域（`ToolExecutionScope`）共用这一格式，不引入第二套权限。
    """
    return _fingerprint(
        {
            "policy": policy_version,
            "thread_id": str(thread_id),
            "turn_id": str(turn_id),
            "workspace": workspace,
            "call": call.model_dump(mode="json"),
        }
    )


def trusted_action_invocation_id(
    thread_id: UUID,
    turn_id: UUID,
    call: ToolCallContent,
) -> UUID:
    """从持久调用身份导出稳定Plan ID，重启不得产生第二个副作用计划。

    Raises:
        ValueError: 调用没有tool_fingerprint。
    """

    if call.tool_fingerprint is None:
        raise ValueError("Trusted Action调用缺少Tool Fingerprint")
    return uuid5(
        _TRUSTED_ACTION_NAMESPACE,
        f"{thread_id}:{turn_id}:{call.call_id}:{call.tool_fingerprint}",
    )


def trusted_action_request_fingerprint(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    *,
    plan_id: UUID,
    plan_fingerprint: str,
    execution_fingerprint: str,
    policy_id: str,
    policy_version: str,
    presentation: str,
    diff_sha256: str | None,
) -> str:
    """绑定Session归属、完整调用、Router计划及可见Review证据。"""

    return _fingerprint(
        {
            "spec_version": "harnessix.agent-trusted-action-approval/v1",
            "thread_id": str(thread.thread_id),
            "turn_id": str(turn.turn_id),
            "workspace": thread.workspace,
            "call": call.model_dump(mode="json"),
            "plan_id": str(plan_id),
            "plan_fingerprint": plan_fingerprint,
            "execution_fingerprint": execution_fingerprint,
            "policy_id": policy_id,
            "policy_version": policy_version,
            "presentation": presentation,
            "diff_sha256": diff_sha256,
        }
    )


def approval_for(turn: Turn, call: ToolCallContent) -> Item | None:
    """返回Turn里属于该调用的审批请求Item（任一审批类型）；没有时返回None。每个调用至多一个。"""
    return next(
        (
            item
            for item in turn.items
            if isinstance(item.content, ApprovalContent) and item.content.call_id == call.call_id
        ),
        None,
    )


def approval_action_id(turn: Turn, call: ToolCallContent) -> UUID | None:
    """返回统一Action或旧Process审批绑定的稳定执行身份。"""

    item = approval_for(turn, call)
    if item is None:
        return None
    if isinstance(item.content, TrustedActionApprovalRequestContent):
        return item.content.plan_id
    if isinstance(item.content, ProcessApprovalRequestContent):
        return item.content.plan.action_id
    return None


# 宿主以系统身份作出的决定（如本机沙箱内命令的自动批准，ADR 0113）使用该前缀。
SYSTEM_APPROVAL_ACTOR_PREFIX = "harnessix:"


def approval_was_decided(content: ApprovalContent, decision: ApprovalDecision) -> bool:
    """同语义决定幂等返回；冲突重放失败关闭。

    系统身份已作出决定后，客户端可能在看到审批请求的瞬间再回复一次（自动批准模式或人工）。
    结论相同时视为同一决定幂等返回；结论相反仍失败关闭。

    Returns:
        True表示请求已有等价决定，调用方应幂等返回；False表示尚未决定。

    Raises:
        KernelError: `approval_conflict`，已记录的决定与本次答复不同。
    """

    recorded = content.decision
    if recorded is None:
        return False
    if recorded.actor.startswith(SYSTEM_APPROVAL_ACTOR_PREFIX) and (
        recorded.outcome == decision.outcome
    ):
        return True
    if (recorded.outcome, recorded.actor, recorded.reason) != (
        decision.outcome,
        decision.actor,
        decision.reason,
    ):
        raise KernelError("approval_conflict", "审批已绑定其他决定")
    return True


def approval_type_matches(call: ToolCallContent, content: ApprovalContent) -> bool:
    """校验审批投影是否适用于当前Tool前端及效果类别。"""

    if not call.requires_approval:
        return False
    if isinstance(content, TrustedActionApprovalRequestContent):
        return True
    if isinstance(content, ApprovalRequestContent):
        return call.effect_class is EffectClass.READ_ONLY
    if call.effect_class is not EffectClass.NON_IDEMPOTENT_WRITE:
        return False
    if isinstance(content, ProcessApprovalRequestContent):
        return call.tool in PROCESS_AGENT_FRONTENDS
    expected_tool = (
        "apply_patch_batch"
        if isinstance(content, PatchBatchApprovalRequestContent)
        else "apply_patch"
    )
    return call.tool == expected_tool


def validate_patch_plan(
    thread: Thread, turn: Turn, call: ToolCallContent, plan: ManagedPatchCallPlan
) -> bool:
    """核对历史受管Patch计划属于该apply_patch调用，且提案摘要与调用参数一致。

    只校验事件归属和提案一致性；磁盘事实由受管桥接核对。
    """
    try:
        checked = ManagedPatchCallPlan.model_validate_json(plan.model_dump_json())
        proposal = PatchProposal.model_validate_json(json.dumps(call.arguments, allow_nan=False))
    except (ValidationError, ValueError, TypeError):
        return False
    return (
        call.tool == "apply_patch"
        and call.effect_class == EffectClass.NON_IDEMPOTENT_WRITE
        and call.requires_approval
        and call.tool_fingerprint is not None
        and (checked.thread_id, checked.turn_id, checked.call_id)
        == (thread.thread_id, turn.turn_id, call.call_id)
        and checked.call_fingerprint == request_fingerprint(thread, turn, call)
        and checked.manifest.proposal_sha256 == _fingerprint(proposal.model_dump(mode="json"))
    )


def validate_batch_plan(
    thread: Thread, turn: Turn, call: ToolCallContent, plan: ManagedPatchBatchCallPlan
) -> bool:
    """`validate_patch_plan`的整组版本：计划属于该apply_patch_batch调用，提案摘要与参数一致。"""
    try:
        checked = ManagedPatchBatchCallPlan.model_validate_json(plan.model_dump_json())
        proposal = PatchBatchProposal.model_validate_json(
            json.dumps(call.arguments, allow_nan=False)
        )
    except (ValidationError, ValueError, TypeError):
        return False
    return (
        call.tool == "apply_patch_batch"
        and call.effect_class == EffectClass.NON_IDEMPOTENT_WRITE
        and call.requires_approval
        and call.tool_fingerprint is not None
        and (checked.thread_id, checked.turn_id, checked.call_id)
        == (thread.thread_id, turn.turn_id, call.call_id)
        and checked.call_fingerprint == request_fingerprint(thread, turn, call)
        and checked.backend.manifest.proposal_sha256
        == _fingerprint(proposal.model_dump(mode="json"))
    )


def validate_process_plan(
    thread: Thread, turn: Turn, call: ToolCallContent, plan: AgentProcessCallPlan
) -> bool:
    """校验Session调用归属和公开命令摘要；Action事实由宿主桥接另行核对。

    计划按合同重新校验后，必须属于这次需要审批的Process前端调用（`_is_owned_process_call`）。
    `run_tests`调用只要求参数符合`RunTestsInput`；其他调用的参数按`ProcessRequest`解析后，计划的
    工具版本、程序、参数摘要与超时必须与之相同。任一项不满足时返回False。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 需要审批的Process前端调用。
        plan: 审批请求里携带的调用计划。

    Returns:
        计划可以绑定到这次调用时为True；任一项不满足时为False。
    """
    try:
        checked = AgentProcessCallPlan.model_validate_json(plan.model_dump_json())
    except (ValidationError, ValueError, TypeError):
        return False
    if not _is_owned_process_call(thread, turn, call, checked):
        return False
    if call.tool == "run_tests":
        try:
            RunTestsInput.model_validate_json(json.dumps(call.arguments, allow_nan=False))
        except (ValidationError, ValueError, TypeError):
            return False
        return True
    try:
        process = ProcessRequest.model_validate_json(json.dumps(call.arguments, allow_nan=False))
    except (ValidationError, ValueError, TypeError):
        return False
    return (
        checked.action_tool_version == call.tool_version
        and checked.program == process.program
        and checked.arguments_sha256 == digest(process.arguments)
        and checked.timeout_seconds == process.timeout_seconds
    )


def _is_owned_process_call(
    thread: Thread, turn: Turn, call: ToolCallContent, checked: AgentProcessCallPlan
) -> bool:
    """计划是否属于这次调用：调用是需要审批、带工具契约指纹的非幂等写Process前端调用，计划绑定同一
    Thread、Turn、调用与Workspace，调用指纹与请求重算的指纹相同。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 需要审批的Process前端调用。
        checked: 已按合同重新校验的调用计划。

    Returns:
        计划属于这次调用时为True。
    """
    return (
        call.tool in PROCESS_AGENT_FRONTENDS
        and call.effect_class == EffectClass.NON_IDEMPOTENT_WRITE
        and call.requires_approval
        and call.tool_fingerprint is not None
        and (checked.thread_id, checked.turn_id, checked.call_id)
        == (thread.thread_id, turn.turn_id, call.call_id)
        and checked.workspace == thread.workspace
        and checked.call_fingerprint == request_fingerprint(thread, turn, call)
    )


def approval_matches(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    content: ApprovalContent,
) -> bool:
    """审批请求是否仍与该调用绑定：按审批类型重算指纹或核对计划，任何不一致都返回False。

    Trusted Action另核对Plan ID由调用身份导出。只使用Session内的事实，不访问磁盘或宿主。
    """
    if isinstance(content, TrustedActionApprovalRequestContent):
        try:
            expected_plan_id = trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
        except ValueError:
            return False
        return (
            call.requires_approval
            and content.plan_id == expected_plan_id
            and content.request_fingerprint
            == trusted_action_request_fingerprint(
                thread,
                turn,
                call,
                plan_id=content.plan_id,
                plan_fingerprint=content.plan_fingerprint,
                execution_fingerprint=content.execution_fingerprint,
                policy_id=content.policy_id,
                policy_version=content.policy_version,
                presentation=content.presentation,
                diff_sha256=(
                    content.diff_artifact.sha256 if content.diff_artifact is not None else None
                ),
            )
        )
    if isinstance(content, ProcessApprovalRequestContent):
        return (
            validate_process_plan(thread, turn, call, content.plan)
            and content.request_fingerprint == content.plan.approval_fingerprint
        )
    if isinstance(content, PatchBatchApprovalRequestContent):
        return (
            validate_batch_plan(thread, turn, call, content.plan)
            and content.request_fingerprint == content.plan.approval_fingerprint
        )
    if isinstance(content, PatchApprovalRequestContent):
        return (
            validate_patch_plan(thread, turn, call, content.plan)
            and content.request_fingerprint == content.plan.approval_fingerprint
        )
    return content.request_fingerprint == request_fingerprint(
        thread, turn, call, policy_version=content.policy_version
    )


def remaining_seconds(turn: Turn) -> float:
    """Turn时间预算的剩余秒数（可以为负），截止时间是Turn创建时间加timeout_seconds。"""
    # 持久墙钟截止时间：暂停、离线和重启均不刷新原 Turn 的预算。
    return (
        turn.created_at + timedelta(seconds=turn.budget.timeout_seconds) - utc_now()
    ).total_seconds()


def overdue_wait(turn: Turn) -> bool:
    """等待输入或审批且时限已过：续跑时以time_budget_exceeded收尾，与重启恢复相同。

    等待审批：决定晚于截止时间被拒绝（approval_expired）后客户端续跑。此前宿主命令审批在续跑里
    原样返回等待，exec一直跟随等待（Beta Issue #39）。
    """
    waiting = turn.status in {TurnStatus.WAITING_INPUT, TurnStatus.WAITING_APPROVAL}
    return waiting and remaining_seconds(turn) <= 0


def with_rejection_reason[ResultT](result: ResultT, approval: Item | None) -> ResultT:
    """用户拒绝并填写原因时附在错误信息后，模型据此调整做法，而不是只知道被拒绝。"""

    if not isinstance(result, ToolResultContent) or approval is None:
        return result
    assert isinstance(approval.content, ApprovalContent)
    decision, error = approval.content.decision, result.error
    if (
        decision is None
        or decision.outcome != ApprovalOutcome.REJECTED
        or not decision.reason
        or error is None
    ):
        return result
    message = f"{error.message}。用户说明：{decision.reason}"[:2000]
    return result.model_copy(update={"error": error.model_copy(update={"message": message})})
