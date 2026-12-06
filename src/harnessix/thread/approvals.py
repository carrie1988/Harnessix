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

from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalOutcome,
    EffectClass,
    ToolDescriptor,
    utc_now,
)
from harnessix.thread.models import (
    ApprovalContent,
    Item,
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
    """计算一个JSON值的规范JSON（键排序、紧凑分隔、保留非ASCII、拒绝NaN）的SHA-256十六进制摘要。

    Args:
        value: 由字典、列表、字符串、数字、布尔与None组成的JSON值。

    Returns:
        64位小写十六进制的SHA-256摘要；同一值总是得到同一摘要。

    Raises:
        ValueError: 值里含NaN或无穷浮点数。
        TypeError: 值里含不能JSON序列化的对象。
    """
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    ).hexdigest()


def tool_fingerprint(definition: ToolDescriptor) -> str:
    """计算工具定义的契约指纹，即ToolDescriptor规范JSON的摘要。

    调用发起时写入ToolCallContent；执行前与当前定义比对，任何字段变化都使旧调用不能执行
    （tools.runtime以`tool_contract_changed`拒绝）。

    Args:
        definition: 发起调用时的工具定义，`ToolDescriptor`的全部字段都参与摘要。

    Returns:
        64位小写十六进制的SHA-256摘要。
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

    Args:
        thread: 调用所属的Thread，提供Thread ID与Workspace路径。
        turn: 调用所属的Turn，提供Turn ID。
        call: 完整的工具调用，全部字段参与摘要。
        policy_version: 策略版本，默认`READ_ONLY_POLICY_VERSION`；只读审批请求按自己的
            `policy_version`重算。

    Returns:
        64位小写十六进制的SHA-256摘要。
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
    """计算一次调用的执行指纹：策略版本、Thread、Turn、Workspace与完整调用的规范JSON摘要。

    审批请求与进程内执行作用域（`ToolExecutionScope`）共用这一格式，不引入第二套权限。

    Args:
        thread_id: 调用所属Thread的ID。
        turn_id: 调用所属Turn的ID。
        workspace: Thread的Workspace绝对路径，原样参与摘要。
        call: 完整的工具调用，全部字段参与摘要。
        policy_version: 策略版本，默认`READ_ONLY_POLICY_VERSION`。

    Returns:
        64位小写十六进制的SHA-256摘要；上述任一输入变化，摘要随之变化。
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
    """从持久调用身份导出稳定的Trusted Action Plan ID。

    重启后再次导出得到同一个ID，因此同一调用不会产生第二个副作用计划。

    Plan ID是`_TRUSTED_ACTION_NAMESPACE`下以“Thread ID:Turn ID:调用ID:工具契约指纹”为名字的UUIDv5。

    Args:
        thread_id: 调用所属Thread的ID。
        turn_id: 调用所属Turn的ID。
        call: 已持久化的工具调用，必须带`tool_fingerprint`。

    Returns:
        稳定的Plan ID。

    Raises:
        ValueError: 调用没有tool_fingerprint，消息为`Trusted Action调用缺少Tool Fingerprint`。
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
    """计算Trusted Action审批请求的指纹，绑定Session归属、完整调用、Router计划及可见Review证据。

    摘要输入是固定的`spec_version`（`harnessix.agent-trusted-action-approval/v1`）加上下列参数；任一项
    变化后，已记录的审批请求与决定都不再匹配。

    Args:
        thread: 调用所属的Thread，提供Thread ID与Workspace路径。
        turn: 调用所属的Turn，提供Turn ID。
        call: 完整的工具调用。
        plan_id: Router计划的执行Plan ID。
        plan_fingerprint: Router计划的指纹。
        execution_fingerprint: Router计划执行部分的指纹。
        policy_id: 作出路由决定的策略ID。
        policy_version: 该策略的版本。
        presentation: 审批的呈现方式：`tool`、`patch_batch`或`process`。
        diff_sha256: 供审批人查看的Diff Artifact的SHA-256；没有Diff Artifact时为None。

    Returns:
        64位小写十六进制的SHA-256摘要。
    """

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
    """返回Turn里属于该调用的审批请求Item（任一审批类型）；每个调用至多一个。

    Args:
        turn: 要查找的Turn。
        call: 工具调用，按`call_id`匹配。

    Returns:
        第一个`call_id`相同的审批请求Item（不论状态）；没有时返回None。
    """
    return next(
        (
            item
            for item in turn.items
            if isinstance(item.content, ApprovalContent) and item.content.call_id == call.call_id
        ),
        None,
    )


def approval_action_id(turn: Turn, call: ToolCallContent) -> UUID | None:
    """返回调用的审批所绑定的稳定执行身份，Turn收尾时写入补写结果的`action_id`。

    Args:
        turn: 调用所属的Turn。
        call: 工具调用。

    Returns:
        Trusted Action审批为计划的`plan_id`；没有审批或审批是只读审批时为None。
    """

    item = approval_for(turn, call)
    if item is None:
        return None
    if isinstance(item.content, TrustedActionApprovalRequestContent):
        return item.content.plan_id
    return None


# 宿主以系统身份作出的决定（如本机沙箱内命令的自动批准，ADR 0113）使用该前缀。
SYSTEM_APPROVAL_ACTOR_PREFIX = "harnessix:"


def approval_was_decided(content: ApprovalContent, decision: ApprovalDecision) -> bool:
    """判断一次审批答复是否已经落账：同语义决定幂等返回，冲突决定失败关闭。

    系统身份已作出决定后，客户端可能在看到审批请求的瞬间再回复一次（自动批准模式或人工）。
    判断规则：
    1. 请求还没有决定时返回False，调用方继续记录这次答复。
    2. 已有决定的`actor`以`SYSTEM_APPROVAL_ACTOR_PREFIX`开头且结论相同时返回True，不比较
       审批人与原因。
    3. 其余情况下结论、审批人与原因都相同才返回True，任一项不同即抛出`approval_conflict`。

    Args:
        content: 审批请求的当前内容，`decision`为已记录的决定或None。
        decision: 本次收到的审批答复。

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
    """判断一种审批请求能否用于这次调用。

    规则：
    1. 调用不要求审批（`requires_approval`为False）时，任何审批类型都不适用。
    2. Trusted Action审批适用于所有要求审批的调用。
    3. 只读审批只适用于`read_only`调用。

    Args:
        call: 要审批的工具调用。
        content: 待生成的审批请求内容。

    Returns:
        审批类型与调用匹配时为True。
    """

    if not call.requires_approval:
        return False
    if isinstance(content, TrustedActionApprovalRequestContent):
        return True
    return call.effect_class is EffectClass.READ_ONLY


def approval_matches(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    content: ApprovalContent,
) -> bool:
    """判断审批请求是否仍与该调用绑定：按审批类型重算指纹或核对计划，任何不一致都返回False。

    Trusted Action另核对Plan ID由调用身份导出。只使用Session内的事实，不访问磁盘或宿主。

    按审批类型分别核对：
    1. Trusted Action：调用要求审批，`plan_id`等于`trusted_action_invocation_id`导出的ID（调用没有
       工具契约指纹时直接返回False），且请求指纹等于`trusted_action_request_fingerprint`的重算值。
    2. 只读审批：请求指纹等于按请求的`policy_version`重算的`request_fingerprint`。

    Args:
        thread: 调用所属的Thread。
        turn: 调用所属的Turn。
        call: 被审批的工具调用。
        content: 审批请求内容。

    Returns:
        审批请求与调用一致时为True，否则为False。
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
    return content.request_fingerprint == request_fingerprint(
        thread, turn, call, policy_version=content.policy_version
    )


def remaining_seconds(turn: Turn) -> float:
    """计算Turn时间预算的剩余秒数，截止时间是Turn创建时间加`budget.timeout_seconds`。

    Args:
        turn: 要计算的Turn。

    Returns:
        截止时间减当前UTC时间的秒数；已过截止时间时为负数。
    """
    # 持久墙钟截止时间：暂停、离线和重启均不刷新原 Turn 的预算。
    return (
        turn.created_at + timedelta(seconds=turn.budget.timeout_seconds) - utc_now()
    ).total_seconds()


def overdue_wait(turn: Turn) -> bool:
    """判断Turn是否停在等待输入或等待审批、且时间预算已经用完。

    为True时，续跑以`time_budget_exceeded`收尾，与重启恢复的处理相同。等待审批的情形：审批决定晚于
    截止时间、以`approval_expired`被拒绝之后，客户端会再次续跑这个Turn；若续跑仍原样返回等待，
    客户端会一直停在等待上，所以这里把它判为已过期。

    Args:
        turn: 要判断的Turn。

    Returns:
        状态是`WAITING_INPUT`或`WAITING_APPROVAL`且剩余秒数不大于 0 时为True，否则为False。
    """
    waiting = turn.status in {TurnStatus.WAITING_INPUT, TurnStatus.WAITING_APPROVAL}
    return waiting and remaining_seconds(turn) <= 0


def with_rejection_reason[ResultT](result: ResultT, approval: Item | None) -> ResultT:
    """用户拒绝审批并填写原因时，把原因附在结果的错误信息后，模型据此调整做法，而不是只知道被拒绝。

    附加后的消息格式为“原消息。用户说明：原因”，截断到前 2000 个字符。

    Args:
        result: 调用的执行结果；只有`ToolResultContent`会被修改，其他类型原样返回。
        approval: 调用的审批Item；None表示调用没有审批。

    Returns:
        审批被拒绝、带非空原因且结果带错误时，返回错误消息附加了原因的结果副本；其余情况原样返回
        `result`。
    """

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
