"""Reducer共用的查询与守卫：未结算调用、Turn查找、事件拒绝，以及旧Process Action投影的一致性校验。

`require`是全部归约器表达“事件不满足规则”的唯一出口：条件不成立时抛出`KernelError("invalid_event")`，
调用方原样传出，不修补、不跳过事件。`pending_calls`给出“下一个结果必须属于谁”的顺序约束，供Turn与
Item归约器共用。旧Process Action（v9起，现行产品不再产生）的状态观察与结果校验也放在这里，因为Turn
归约器与Item归约器都要用到。

本模块的函数只读Thread投影，不提交状态，也不执行外部副作用。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.domain.models import (
    ALLOWED_ACTION_TRANSITIONS,
    ActionStatus,
    ApprovalOutcome,
)
from harnessix.thread.approvals import approval_for, approval_matches
from harnessix.thread.models import (
    PROCESS_RESOLVED_STATUSES,
    Item,
    ItemStatus,
    ProcessActionEffect,
    ProcessActionStateContent,
    ProcessApprovalRequestContent,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)


def require(condition: bool, message: str) -> None:
    """断言一条归约前提；条件不成立时以`KernelError("invalid_event", message)`拒绝当前事件。

    归约器只读入参、返回新对象，所以拒绝发生时调用方手里的Thread仍是归约前的状态。

    Args:
        condition: 前提是否成立；为False时拒绝事件。
        message: 拒绝时写入`KernelError`的中文说明，指出事件违反了哪条规则。

    Raises:
        KernelError: `condition`为False时抛出，错误码`invalid_event`，消息为`message`。
    """
    if not condition:
        raise KernelError("invalid_event", message)


def is_recovery_effect(content: ToolResultContent) -> bool:
    """判断Tool Result携带的效果证据是否来自恢复路径（`origin == "recovery"`）。

    只看三类效果证据：单个Patch（`patch`）、历史整组Patch（`patch_batch`）与Trusted Action
    （`trusted_action`）。恢复路径的证据是进程重启后观察到的结果，不是本次执行产生的：Item归约器允许它在
    `EXECUTING_TOOLS`之外写入成功结果，Turn归约器不允许带它的Turn以`COMPLETED`结束。

    Args:
        content: 要检查的Tool Result内容；三类效果证据都可以为None。

    Returns:
        任一非空效果证据的`origin`为`recovery`时为True；三者都为None或都来自`execution`时为False。
    """

    return (
        (content.patch is not None and content.patch.origin == "recovery")
        or (content.patch_batch is not None and content.patch_batch.origin == "recovery")
        or (content.trusted_action is not None and content.trusted_action.origin == "recovery")
    )


def has_unknown_effect(items: Iterable[Item]) -> bool:
    """判断`items`里是否有效果未知（`outcome == "unknown"`）的Tool Result。

    效果未知表示工具可能已经产生副作用，但结果不确定。含这类结果的Turn不能以`COMPLETED`或
    `CANCELLED`结束（`turn_reducer`），也不能作为Turn Retry的来源
    （`reducer._require_retry_source`），以免重复执行已经生效的副作用。

    Args:
        items: 要检查的Item序列，通常是一个Turn的全部Item；任何状态的Item都参与判断。

    Returns:
        至少有一个内容为`ToolResultContent`且`outcome`为`unknown`的Item时为True；空序列返回False。
    """
    return any(
        isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
        for item in items
    )


def is_before_turn_deadline(turn: Turn, moment: datetime) -> bool:
    """判断`moment`是否早于Turn的时间预算截止点。

    截止点 = `turn.created_at` + `turn.budget.timeout_seconds` 秒。

    Args:
        turn: 提供创建时间与时间预算的Turn。
        moment: 要比较的带时区时刻，通常是正在归约的事件的`occurred_at`。

    Returns:
        `moment`严格早于截止点时为True；恰好等于或晚于截止点时为False。
    """
    return moment < turn.created_at + timedelta(seconds=turn.budget.timeout_seconds)


def get_turn(thread: Thread, turn_id: UUID) -> Turn:
    """按Turn ID在Thread里查找Turn。

    Args:
        thread: 要查找的Thread。
        turn_id: 要找的Turn ID。

    Returns:
        `thread.turns`里`turn_id`相同的那个Turn（Turn ID在Thread内唯一）。

    Raises:
        KernelError: Thread里没有该Turn时抛出，错误码`turn_not_found`。
    """
    for turn in thread.turns:
        if turn.turn_id == turn_id:
            return turn
    raise KernelError("turn_not_found", "Turn 不存在")


def pending_calls(turn: Turn) -> list[ToolCallContent]:
    """返回Turn里已完成、但还没有已结束结果的普通工具调用，按调用在Turn里的顺序排列。

    “普通工具调用”指`ToolCallContent` Item，且Item状态为`COMPLETED`（仍在`STARTED`的调用不算）；
    目录拒绝（`ToolCallRejectionContent`）不在其中。调用的Tool Result Item已经以`COMPLETED`、
    `FAILED`或`CANCELLED`结束时算已结算；结果只开始、仍在`STARTED`时调用仍算未结算。Reducer要求结果按这个
    顺序写入：下一个普通Tool Result、审批请求、提问或Process观察只能属于返回列表的第一个调用。

    Args:
        turn: 要检查的Turn。

    Returns:
        未结算的普通工具调用内容列表；全部已结算或没有调用时为空列表。
    """
    settled = {
        item.content.call_id
        for item in turn.items
        if isinstance(item.content, ToolResultContent) and item.status != ItemStatus.STARTED
    }
    return [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolCallContent)
        and item.status == ItemStatus.COMPLETED
        and item.content.call_id not in settled
    ]


def _find_process_approval(turn: Turn, call: ToolCallContent) -> Item | None:
    """返回调用的审批Item，只有它是旧Process审批（`ProcessApprovalRequestContent`）时才返回。

    Args:
        turn: 要查找的Turn。
        call: 要找审批的工具调用。

    Returns:
        调用的Process审批Item（任何Item状态）；调用没有审批，或审批是其他类型时为None。
    """
    item = approval_for(turn, call)
    return (
        item
        if item is not None and isinstance(item.content, ProcessApprovalRequestContent)
        else None
    )


def _list_process_effects(turn: Turn, call: ToolCallContent) -> list[ProcessActionEffect]:
    """按Item顺序列出一个调用已完成的Process Action状态观察里的效果。

    Args:
        turn: 要查找的Turn。
        call: 观察所属的工具调用，按`call_id`匹配。

    Returns:
        已完成（`COMPLETED`）观察的效果列表，最后一个是最新观察；没有观察时为空列表。
    """
    return [
        item.content.effect
        for item in turn.items
        if isinstance(item.content, ProcessActionStateContent)
        and item.content.call_id == call.call_id
        and item.status == ItemStatus.COMPLETED
    ]


def _is_action_status_reachable(source: ActionStatus, target: ActionStatus) -> bool:
    """判断`target`能否从`source`沿`ALLOWED_ACTION_TRANSITIONS`经一步或多步到达。

    算法：从`source`的直接后继出发做深度优先遍历，`visited`记录已经入栈的状态，每个状态最多访问一次；
    遇到`target`即返回True，遍历结束仍未遇到则返回False。`source`自身不算可达，除非迁移表里有一条
    回到`source`的路径。

    Args:
        source: 起点状态，即上一条观察（或审批投影）的Action状态。
        target: 新观察的Action状态。

    Returns:
        可以经一步或多步到达时为True；终态（没有后继的状态）出发时总是False。
    """
    pending = list(ALLOWED_ACTION_TRANSITIONS.get(source, frozenset()))
    visited = set(pending)
    while pending:
        current = pending.pop()
        if current == target:
            return True
        for following in ALLOWED_ACTION_TRANSITIONS.get(current, frozenset()):
            if following not in visited:
                visited.add(following)
                pending.append(following)
    return False


def _validate_process_state(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    content: ProcessActionStateContent,
) -> None:
    """校验一条旧Process Action状态观察（v9起的历史合同）。

    检查顺序，任何一步不满足时以`KernelError("invalid_event")`拒绝：
    1. Turn在`WAITING_ACTION`，调用的Process审批Item已完成；
    2. 审批带有决定，且审批指纹仍与当前Thread、Turn和调用匹配；
    3. 观察的`call_id`、计划指纹、Action ID与Action指纹都等于审批计划里的值；
    4. 审批被拒绝时观察状态必须是`DENIED`，审批被批准时观察状态不能是`DENIED`；
    5. 上一条观察还不是结论状态（`PROCESS_RESOLVED_STATUSES`）；
    6. 新状态能从上一条观察的状态到达；首条观察从审批投影的`action_status`出发，并允许直接重复这个
       状态，前提是它已经是结论状态。

    Args:
        thread: 归约到上一条事件的Thread，用于核对审批指纹。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用（调用方已核对观察属于它）。
        content: 要开始的Process Action状态观察内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    approval = _find_process_approval(turn, call)
    # 防止在审批决定持久化之前、或Turn不在等待Action结论时追加Action状态观察。
    require(
        turn.status == TurnStatus.WAITING_ACTION
        and approval is not None
        and approval.status == ItemStatus.COMPLETED,
        "Process状态只能观察已决定的等待Action",
    )
    assert approval is not None and isinstance(approval.content, ProcessApprovalRequestContent)
    # 审批Item里的Process审批内容：计划身份、审批时投影的Action状态与决定。
    projection = approval.content
    # 防止观察挂在一个没有决定、或指纹已经不再匹配当前调用的审批上。
    require(
        projection.decision is not None and approval_matches(thread, turn, call, projection),
        "Process状态缺少匹配的Action审批投影",
    )
    effect = content.effect
    # 防止把另一个计划或另一个Action的状态观察记到当前调用名下。
    require(
        content.call_id == call.call_id
        and (
            effect.plan_fingerprint,
            effect.action_id,
            effect.action_fingerprint,
        )
        == (
            projection.plan.approval_fingerprint,
            projection.plan.action_id,
            projection.plan.action_fingerprint,
        ),
        "Process状态与调用计划不匹配",
    )
    assert projection.decision is not None
    # 防止被拒绝的Action出现`DENIED`以外的状态，或被批准的Action被记成`DENIED`。
    require(
        (projection.decision.outcome == ApprovalOutcome.REJECTED)
        == (effect.status is ActionStatus.DENIED),
        "Process状态与Action审批决定不一致",
    )
    # 本调用此前已完成的观察效果，按时间顺序；最后一个是当前已知的Action状态。
    previous = _list_process_effects(turn, call)
    # 防止Action已有结论后再追加观察，改写已经确定的结论。
    require(
        not previous or previous[-1].status not in PROCESS_RESOLVED_STATUSES,
        "Process终止状态不可追加观察",
    )
    # 可达性检查的起点：上一条观察的状态；还没有观察时取审批投影的`action_status`。
    source = previous[-1].status if previous else projection.action_status
    # 防止状态倒退（例如从`RUNNING`回到`READY`）或跳到迁移表到达不了的状态。
    require(
        _is_action_status_reachable(source, effect.status)
        or (
            not previous and source == effect.status and effect.status in PROCESS_RESOLVED_STATUSES
        ),
        "Process状态观察倒退、重复或不属于原Action生命周期",
    )


def _validate_process_result(turn: Turn, call: ToolCallContent, content: ToolResultContent) -> None:
    """校验旧Process调用的Tool Result与最后一条Action结论一致。

    流程：
    1. 调用没有Process审批、结果也不带Process证据时，调用与Process无关，直接通过。
    2. 调用有Process审批、Turn在`CANCELLING`且结果不带Process证据时，是取消等待写入的结果，交给
       `_require_cancelled_wait_result`检查后返回。
    3. 其余情况要求：Process审批已完成并带有决定；最后一条Action观察已是结论状态；结果带有Process
       证据，且证据与结果的`action_id`都等于这条观察；结果结论按`_PROCESS_OUTCOME_BY_STATUS`由Action
       状态决定。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。
        content: 要开始的Tool Result内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    approval = _find_process_approval(turn, call)
    # 1. 调用与Process无关：既没有Process审批，结果也不带Process证据。
    if approval is None and content.process is None:
        return
    # 2. 取消等待：Action还没有结论，结果只能保守地记为未知效果。
    if approval is not None and turn.status == TurnStatus.CANCELLING and content.process is None:
        _require_cancelled_wait_result(approval, content)
        return
    # 3. 正常结算：结果必须与最后一条Action结论观察逐项一致。
    # 防止没有已决定的Process审批就写入带Process证据的结果。
    require(
        approval is not None
        and approval.status == ItemStatus.COMPLETED
        and isinstance(approval.content, ProcessApprovalRequestContent)
        and approval.content.decision is not None,
        "Process结果缺少已决定的Action审批投影",
    )
    effects = _list_process_effects(turn, call)
    # 防止Action还没有结论时就提前结算调用。
    require(
        bool(effects) and effects[-1].status in PROCESS_RESOLVED_STATUSES, "Process结果缺少终止观察"
    )
    # 防止Process调用的结果省略Action证据，使结论无法与观察核对。
    require(content.process is not None, "Process结果缺少Action终止证据")
    assert effects and content.process is not None
    # 防止结果引用的Action证据与最后一条观察不同（伪造或过期的证据）。
    require(
        content.process == effects[-1] and content.action_id == effects[-1].action_id,
        "Process结果与Action终止观察不一致",
    )
    expected = _PROCESS_OUTCOME_BY_STATUS[effects[-1].status.value]
    # 防止把失败或效果未知的Action记成成功（结论由`_PROCESS_OUTCOME_BY_STATUS`决定）。
    require(content.outcome == expected, "Process结果结论与Action状态不一致")


# Action结论状态（`PROCESS_RESOLVED_STATUSES`的取值）对应的Tool Result结论：拒绝与失败都记为
# `failed`；`unknown`与需要人工介入的`manual_intervention`都表示副作用是否生效不确定，按未知效果
# 记为`unknown`。
# 键是`ActionStatus`的字符串值；调用前已校验最后一条观察是结论状态，所以查表不会缺键。
_PROCESS_OUTCOME_BY_STATUS = {
    "denied": "failed",
    "succeeded": "succeeded",
    "failed": "failed",
    "unknown": "unknown",
    "manual_intervention": "unknown",
}


def _require_cancelled_wait_result(approval: Item, content: ToolResultContent) -> None:
    """检查取消Process等待时写入的结果。

    取消发生时Action还没有结论，副作用是否已经发生无法确定，所以结果只能保守地记为未知效果：
    `action_id`等于审批计划的Action ID，`outcome`为`unknown`，错误码为`uncertain_effect`，且不带
    输出、单个Patch效果、整组效果或Diff Artifact。

    Args:
        approval: 调用的Process审批Item，内容必须是`ProcessApprovalRequestContent`。
        content: 要开始的Tool Result内容。

    Raises:
        KernelError: 结果不符合上述形状时抛出，错误码`invalid_event`。
    """
    assert isinstance(approval.content, ProcessApprovalRequestContent)
    # 防止取消时把可能已生效的Action记成确定的成功或失败，或丢掉Action身份。
    require(
        content.outcome == "unknown"
        and content.action_id == approval.content.plan.action_id
        and content.error is not None
        and content.error.code == "uncertain_effect"
        and content.output is None
        and content.patch is None
        and content.patch_batch is None
        and content.diff_artifact is None,
        "取消Process等待必须保留原Action身份并保守标记未知效果",
    )
