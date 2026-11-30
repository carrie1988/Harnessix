"""Item事件的归约规则：ItemStarted与ItemFinished。

`_start_item`按Item类型核对它与Turn阶段、未结算调用、审批及效果证据的绑定；`_finish_item`核对终态
迁移与内容的可变范围（文本可变，审批只能补上决定，其余不可变）。不满足规则时以
`KernelError("invalid_event")`拒绝。只由`reducer.apply_event`调用。

不负责：持久化事件、执行工具或作出审批。
"""

from __future__ import annotations

from harnessix.context.tool_result_contracts import ModelHistoryInspectionV2
from harnessix.context.tool_result_view import history_items
from harnessix.domain.models import (
    ApprovalOutcome,
    ApprovalRecord,
    EffectClass,
)
from harnessix.patches.bridge_contracts import call_request_id
from harnessix.thread.approvals import (
    approval_for,
    approval_matches,
    approval_type_matches,
    request_fingerprint,
)
from harnessix.thread.models import (
    TERMINAL_TURNS,
    AgentEvent,
    ApprovalContent,
    CompactionContent,
    ErrorContent,
    Item,
    ItemContent,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    PatchEffect,
    PlanContent,
    ProcessActionStateContent,
    ProcessApprovalRequestContent,
    QuestionAnswerContent,
    QuestionRequestContent,
    TextContent,
    Thread,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.patch_batch_effects import validate_effect
from harnessix.thread.reducer_support import (
    _validate_process_result,
    _validate_process_state,
    is_before_turn_deadline,
    is_recovery_effect,
    pending_calls,
    require,
)
from harnessix.thread.tool_rejections import require_rejection_result
from harnessix.thread.trusted_action_reducer import validate_trusted_action_effect

# 接受运行中Steering输入的Turn状态：收尾、取消与终态之外的阶段都可以插入新的用户消息。
_STEERING_STATUSES = frozenset(
    {
        TurnStatus.ACCEPTED,
        TurnStatus.PREPARING_CONTEXT,
        TurnStatus.CALLING_MODEL,
        TurnStatus.EXECUTING_TOOLS,
        TurnStatus.WAITING_APPROVAL,
        TurnStatus.WAITING_ACTION,
        TurnStatus.WAITING_INPUT,
    }
)

# 成功结果可以对应的Patch效果状态：执行时已应用，或恢复时观察到已应用。
_PATCH_SUCCESS_STATES = frozenset({"applied", "observed_after"})

# 已知失败可以对应的Patch效果状态：停在审批阶段（pending、approved、rejected）、执行失败，或恢复时
# 观察到改动之前；started、uncertain等无法确定文件是否改动的状态不算已知失败。
_PATCH_FAILURE_STATES = frozenset({"pending", "approved", "rejected", "failed", "observed_before"})


def _append_step_item_before_pending_steering(
    thread: Thread, turn: Turn, item: Item
) -> tuple[Item, ...]:
    """把模型输出Item插到本步骤内新到的Steering输入之前，返回新的Item序列。

    本步骤模型历史冻结之后才到的用户消息模型还没看到；输出放在第一条这样的消息之前，Item顺序才与
    模型实际所见一致。本步骤没有唯一的模型历史检查时直接追加在末尾。
    """

    inspections = [
        inspection
        for inspection in turn.model_history_inspections
        if inspection.model_step == turn.model_steps
    ]
    if len(inspections) != 1:
        return (*turn.items, item)
    inspection = inspections[0]
    consumed = (
        inspection.raw_history_items
        if isinstance(inspection, ModelHistoryInspectionV2)
        else inspection.history_items
    )
    current_history = history_items(thread)
    if consumed > len(current_history):
        return (*turn.items, item)
    pending_steering = {
        candidate.item_id
        for candidate in current_history[consumed:]
        if isinstance(candidate.content, TextContent) and candidate.content.kind == "user_message"
    }
    for index, candidate in enumerate(turn.items):
        if candidate.item_id in pending_steering:
            return (*turn.items[:index], item, *turn.items[index:])
    return (*turn.items, item)


def _start_item(thread: Thread, turn: Turn, event: AgentEvent, payload: ItemStarted) -> Turn:
    """校验Item与当前Turn阶段、调用及审批事实的绑定后追加开始态投影。

    模型步骤的输出（模型文本、Tool Call、目录拒绝与Tool Result）插在本步骤新到的Steering输入之前，
    其余Item追加在末尾。
    """
    require(all(i.item_id != payload.item_id for i in turn.items), "Item ID 已存在")
    content = payload.content
    _require_item_binding(thread, turn, event, content)
    item = Item(item_id=payload.item_id, status=ItemStatus.STARTED, content=content)
    items = (
        _append_step_item_before_pending_steering(thread, turn, item)
        if _is_model_step_output(content)
        else (*turn.items, item)
    )
    return turn.model_copy(update={"items": items})


def _is_model_step_output(content: ItemContent) -> bool:
    """content是否由模型步骤产生：模型文本、Tool Call、目录拒绝或Tool Result。"""
    is_model_text = isinstance(content, TextContent) and content.kind != "user_message"
    return is_model_text or isinstance(
        content, ToolCallContent | ToolCallRejectionContent | ToolResultContent
    )


def _require_item_binding(
    thread: Thread, turn: Turn, event: AgentEvent, content: ItemContent
) -> None:
    """按Item类型检查它与Turn阶段、未结算调用、审批及效果证据的绑定。"""
    if isinstance(content, TextContent):
        _require_text_start(turn, event, content)
    elif isinstance(content, ToolCallContent | ToolCallRejectionContent):
        _require_tool_call_start(thread, turn, event, content)
    elif isinstance(content, ApprovalContent):
        _require_approval_start(thread, turn, event, content)
    elif isinstance(content, ProcessActionStateContent):
        _require_process_state_start(thread, turn, content)
    elif isinstance(content, QuestionRequestContent):
        _require_question_start(turn, event, content)
    elif isinstance(content, QuestionAnswerContent):
        _require_answer_start(turn, event, content)
    elif isinstance(content, PlanContent | CompactionContent):
        _require_plan_or_compaction_start(thread, turn, content)
    elif isinstance(content, ErrorContent):
        pass  # 失败可发生于任意活跃阶段；终态校验要求错误事实与终态一致。
    elif _is_rejection_result(turn, content):
        _require_rejection_result_start(turn, event, content)
    else:
        _require_tool_result_start(thread, turn, content)


def _require_text_start(turn: Turn, event: AgentEvent, content: TextContent) -> None:
    """文本Item：用户消息是初始输入或运行中Steering，其他文本只能在模型步骤内开始。"""
    if content.kind != "user_message":
        require(turn.status == TurnStatus.CALLING_MODEL, "模型 Item 只能在模型步骤内开始")
        return
    if turn.status == TurnStatus.ACCEPTED and not turn.items:
        require(not turn.items, "Turn初始输入必须是首个Item")
        return
    require(event.schema_version >= 19, "运行中Steering需要Agent Event v19")
    require(turn.status in _STEERING_STATUSES, "当前Turn状态不接受Steering")


def _require_tool_call_start(
    thread: Thread,
    turn: Turn,
    event: AgentEvent,
    content: ToolCallContent | ToolCallRejectionContent,
) -> None:
    """Tool Call或目录拒绝：只能由当前模型步骤产生，call_id在Thread模型历史内唯一。"""
    require(turn.status == TurnStatus.CALLING_MODEL, "Tool Call 只能由模型步骤产生")
    if isinstance(content, ToolCallRejectionContent):
        require(event.schema_version >= 21, "目录拒绝需要Agent Event v21")
        require(content.model_step == turn.model_steps, "目录拒绝不属于当前模型步骤")
    is_call_id_unused = all(
        not isinstance(item.content, ToolCallContent | ToolCallRejectionContent)
        or item.content.call_id != content.call_id
        for item in history_items(thread)
    )
    require(is_call_id_unused, "Tool Call ID 在Thread模型历史内重复")


def _require_approval_start(
    thread: Thread, turn: Turn, event: AgentEvent, content: ApprovalContent
) -> None:
    """审批请求：在执行边界为第一个未结算调用生成，类型与指纹匹配、ID唯一且不预置决定。"""
    calls = pending_calls(turn)
    require(turn.status == TurnStatus.EXECUTING_TOOLS, "审批请求只能在执行边界生成")
    require(bool(calls) and calls[0].call_id == content.call_id, "审批与当前调用不匹配")
    call = calls[0]
    require(approval_type_matches(call, content), "审批类型与工具效果不匹配")
    require(call.tool_fingerprint is not None, "审批缺少工具契约指纹")
    require(approval_for(turn, call) is None, "调用已存在审批请求")
    is_approval_id_unused = all(
        not isinstance(i.content, ApprovalContent) or i.content.approval_id != content.approval_id
        for i in turn.items
    )
    require(is_approval_id_unused, "审批 ID 重复")
    require(content.decision is None, "审批请求不能预置决定")
    if isinstance(content, TrustedActionApprovalRequestContent):
        require(event.schema_version >= 20, "Trusted Action审批需要Agent Event v20")
    require(approval_matches(thread, turn, call, content), "审批指纹不匹配")


def _require_process_state_start(
    thread: Thread, turn: Turn, content: ProcessActionStateContent
) -> None:
    """旧Process Action状态观察：属于第一个未结算调用，没有开放Item，并与Action生命周期一致。"""
    calls = pending_calls(turn)
    require(bool(calls) and calls[0].call_id == content.call_id, "Process状态与当前调用不匹配")
    require(all(i.status != ItemStatus.STARTED for i in turn.items), "存在未结算 Item")
    _validate_process_state(thread, turn, calls[0], content)


def _require_question_start(turn: Turn, event: AgentEvent, content: QuestionRequestContent) -> None:
    """持久提问：在执行边界由第一个未结算的ask_user调用生成，每个调用只问一次。"""
    calls = pending_calls(turn)
    require(event.schema_version >= 19, "持久提问需要Agent Event v19")
    require(turn.status == TurnStatus.EXECUTING_TOOLS, "提问只能在工具执行边界生成")
    require(bool(calls) and calls[0].call_id == content.call_id, "提问与当前调用不匹配")
    require(calls[0].tool == "ask_user", "提问只能来自ask_user工具")
    is_already_asked = any(
        isinstance(item.content, QuestionRequestContent) and item.content.call_id == content.call_id
        for item in turn.items
    )
    require(not is_already_asked, "当前调用已经生成提问")


def _require_answer_start(turn: Turn, event: AgentEvent, content: QuestionAnswerContent) -> None:
    """持久回答：在WAITING_INPUT答复当前调用唯一的已完成提问，每个提问只答一次。"""
    calls = pending_calls(turn)
    questions = [
        item.content
        for item in turn.items
        if isinstance(item.content, QuestionRequestContent)
        and item.status == ItemStatus.COMPLETED
        and item.content.question_id == content.question_id
    ]
    require(event.schema_version >= 19, "持久回答需要Agent Event v19")
    require(turn.status == TurnStatus.WAITING_INPUT, "回答只能在等待输入状态提交")
    require(len(questions) == 1, "回答缺少唯一提问")
    require(
        bool(calls)
        and calls[0].call_id == content.call_id
        and questions[0].call_id == content.call_id,
        "回答与当前调用不匹配",
    )
    is_already_answered = any(
        isinstance(item.content, QuestionAnswerContent)
        and item.content.question_id == content.question_id
        for item in turn.items
    )
    require(not is_already_answered, "提问已经答复")


def _require_plan_or_compaction_start(
    thread: Thread, turn: Turn, content: PlanContent | CompactionContent
) -> None:
    """Plan与Compaction Item：只能在PREPARING_CONTEXT且没有开放Item时记录。"""
    require(turn.status == TurnStatus.PREPARING_CONTEXT, "Plan/Compaction 只能在准备上下文时记录")
    require(all(i.status != ItemStatus.STARTED for i in turn.items), "存在未结算 Item")
    if isinstance(content, PlanContent):
        _require_plan_supersedes_latest(thread, content)
    else:
        _require_compaction_sources(thread, content)


def _require_plan_supersedes_latest(thread: Thread, content: PlanContent) -> None:
    """新计划必须引用Thread里最新完成的计划；还没有计划时不引用。"""
    plans = [
        i
        for t in thread.turns
        for i in t.items
        if isinstance(i.content, PlanContent) and i.status == ItemStatus.COMPLETED
    ]
    latest_plan_id = plans[-1].item_id if plans else None
    require(content.supersedes == latest_plan_id, "Plan 必须引用最新完成的计划")


def _require_compaction_sources(thread: Thread, content: CompactionContent) -> None:
    """Compaction来源只能是已终结Turn里完成的消息或工具Item，且不拆散工具调用与其结果。"""
    sources = {
        i.item_id: i
        for t in thread.turns
        if t.status in TERMINAL_TURNS
        for i in t.items
        if i.status == ItemStatus.COMPLETED
        and isinstance(
            i.content,
            TextContent | ToolCallContent | ToolCallRejectionContent | ToolResultContent,
        )
    }
    require(
        all(item_id in sources for item_id in content.source_item_ids),
        "Compaction 来源必须属于已终结 Turn 的完成消息或工具 Item",
    )
    selected = [sources[item_id].content for item_id in content.source_item_ids]
    selected_calls = {
        c.call_id for c in selected if isinstance(c, ToolCallContent | ToolCallRejectionContent)
    }
    results = {c.call_id for c in selected if isinstance(c, ToolResultContent)}
    require(selected_calls == results, "Compaction 不能拆散工具调用与结果")


def _is_rejection_result(turn: Turn, content: ItemContent) -> bool:
    """content是否为某条已完成目录拒绝的配对结果。"""
    return isinstance(content, ToolResultContent) and any(
        isinstance(item.content, ToolCallRejectionContent)
        and item.status == ItemStatus.COMPLETED
        and item.content.call_id == content.call_id
        for item in turn.items
    )


def _require_rejection_result_start(
    turn: Turn, event: AgentEvent, content: ToolResultContent
) -> None:
    """目录拒绝的配对结果：随完整模型步骤提交，形状符合拒绝结果，且每个拒绝只开始一次。"""
    require(event.schema_version >= 21, "目录拒绝结果需要Agent Event v21")
    require(turn.status == TurnStatus.CALLING_MODEL, "拒绝结果只能随完整模型步骤提交")
    require_rejection_result(content)
    is_already_started = any(
        isinstance(item.content, ToolResultContent) and item.content.call_id == content.call_id
        for item in turn.items
    )
    require(not is_already_started, "目录拒绝结果已经开始")


def _require_tool_result_start(thread: Thread, turn: Turn, content: ToolResultContent) -> None:
    """普通Tool Result：属于第一个未结算调用且尚未开始，各类效果证据与调用及审批一致。"""
    calls = pending_calls(turn)
    require(bool(calls) and calls[0].call_id == content.call_id, "Tool Result 缺失、重复或乱序")
    is_already_started = any(
        isinstance(i.content, ToolResultContent) and i.content.call_id == content.call_id
        for i in turn.items
    )
    require(not is_already_started, "Tool Result 已开始")
    call = calls[0]
    if content.patch_batch is not None:
        validate_effect(thread, turn, call, content)
    _validate_process_result(turn, call, content)
    validate_trusted_action_effect(thread, turn, call, content)
    if content.patch is not None:
        _require_patch_effect(thread, turn, call, content, content.patch)
    if content.outcome == "succeeded":
        _require_success_allowed(turn, call, content)


def _require_patch_effect(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    content: ToolResultContent,
    patch_effect: PatchEffect,
) -> None:
    """单个Patch的效果证据：只属于强制审批的apply_patch调用，与审批计划和结果结论一致。"""
    is_approved_patch_call = (
        call.tool == "apply_patch"
        and call.effect_class == EffectClass.NON_IDEMPOTENT_WRITE
        and call.requires_approval
        and call.tool_fingerprint is not None
    )
    require(is_approved_patch_call, "效果证据仅适用于强制审批的 Patch 调用")
    expected_request_id = call_request_id(
        thread.thread_id, turn.turn_id, call.call_id, request_fingerprint(thread, turn, call)
    )
    require(patch_effect.request_id == expected_request_id, "效果证据调用归属错误")
    approval = approval_for(turn, call)
    if approval is not None:
        _require_patch_plan_matches(approval, patch_effect)
    require(
        patch_effect.origin == "recovery" or turn.status == TurnStatus.EXECUTING_TOOLS,
        "执行证据只能在执行状态发布",
    )
    _require_patch_state_matches_outcome(content, patch_effect)


def _require_patch_plan_matches(approval: Item, patch_effect: PatchEffect) -> None:
    """Patch证据必须来自Patch审批，且Workspace、计划、请求与审批指纹都与审批计划相同。"""
    require(
        isinstance(approval.content, PatchApprovalRequestContent),
        "Patch 证据不能复用只读审批",
    )
    assert isinstance(approval.content, PatchApprovalRequestContent)
    plan = approval.content.plan
    effect_identity = (
        patch_effect.workspace_id,
        patch_effect.plan_id,
        patch_effect.request_id,
        patch_effect.approval_fingerprint,
    )
    plan_identity = (plan.workspace_id, plan.plan_id, plan.request_id, plan.approval_fingerprint)
    require(effect_identity == plan_identity, "效果证据与审批计划不匹配")


def _require_patch_state_matches_outcome(
    content: ToolResultContent, patch_effect: PatchEffect
) -> None:
    """结果结论与Patch效果状态一致；取消不等于文件效果被取消，只能记为未知。"""
    if content.outcome == "succeeded":
        require(patch_effect.state in _PATCH_SUCCESS_STATES, "成功结果缺少已应用证据")
        require(
            patch_effect.origin == "recovery" or patch_effect.state == "applied",
            "执行不能伪造恢复观察",
        )
    elif content.outcome == "failed":
        require(patch_effect.state in _PATCH_FAILURE_STATES, "已知失败与效果状态不一致")
    else:
        require(content.outcome == "unknown", "Patch 取消不等于文件效果取消")


def _require_success_allowed(turn: Turn, call: ToolCallContent, content: ToolResultContent) -> None:
    """成功结果：只在执行阶段或来自恢复路径；需要审批的调用必须已批准并带上对应类型的效果证据。"""
    require(
        turn.status == TurnStatus.EXECUTING_TOOLS or is_recovery_effect(content),
        "执行阶段之外不能记录普通成功结果",
    )
    if not call.requires_approval:
        return
    approval = approval_for(turn, call)
    require(
        approval is not None and approval.status == ItemStatus.COMPLETED,
        "成功结果之前必须持久记录审批决定",
    )
    assert approval is not None and isinstance(approval.content, ApprovalContent)
    _require_typed_success_evidence(approval.content, content)
    decision = approval.content.decision
    require(
        decision is not None and decision.outcome == ApprovalOutcome.APPROVED,
        "未经批准的调用不能成功",
    )


def _require_typed_success_evidence(
    approval_content: ApprovalContent, content: ToolResultContent
) -> None:
    """受管效果的审批类型决定成功结果必须携带哪一种类型化证据；只读审批不要求证据。"""
    if isinstance(approval_content, PatchBatchApprovalRequestContent):
        require(content.patch_batch is not None, "整组成功必须有类型化效果证据")
    if isinstance(approval_content, PatchApprovalRequestContent):
        require(content.patch is not None, "Patch 成功必须有类型化效果证据")
    if isinstance(approval_content, ProcessApprovalRequestContent):
        require(content.process is not None, "Process成功必须有Action终止证据")
    if isinstance(approval_content, TrustedActionApprovalRequestContent):
        require(content.trusted_action is not None, "Trusted Action成功必须有类型化效果证据")


def _finish_item(turn: Turn, event: AgentEvent, payload: ItemFinished) -> Turn:
    """校验Item完成事件，并把该Item替换为终态投影。

    审批Item以COMPLETED结束时必须处于WAITING_APPROVAL，写入指纹匹配、时间等于事件时间且未超过Turn
    时限的决定（旧Process审批不检查时限）；以失败或取消结束时不能带决定。目录拒绝及其结果只能无错误
    地完成。
    """
    original = next((i for i in turn.items if i.item_id == payload.item_id), None)
    require(original is not None, "Item 必须先开始")
    assert original is not None
    require(original.status == ItemStatus.STARTED, "Item 终态不可改写")
    require(original.content.kind == payload.content.kind, "Item 类型不可改变")
    if _is_rejection_fact(turn, original):
        require(
            payload.status == ItemStatus.COMPLETED and payload.error is None,
            "拒绝配对事实必须完整提交且无Item终止错误",
        )
    if isinstance(original.content, ApprovalContent):
        _require_approval_finish(turn, event, original.content, payload)
    elif not isinstance(original.content, TextContent):
        require(original.content == payload.content, "Tool Call/Result 身份与内容不可变")
    finished = Item(
        item_id=payload.item_id,
        status=payload.status,
        content=payload.content,
        error=payload.error,
    )
    return turn.model_copy(
        update={
            "items": tuple(finished if i.item_id == finished.item_id else i for i in turn.items)
        }
    )


def _is_rejection_fact(turn: Turn, item: Item) -> bool:
    """item是目录拒绝本身，或某条目录拒绝的配对结果。"""
    if isinstance(item.content, ToolCallRejectionContent):
        return True
    if not isinstance(item.content, ToolResultContent):
        return False
    call_id = item.content.call_id
    return any(
        isinstance(i.content, ToolCallRejectionContent) and i.content.call_id == call_id
        for i in turn.items
    )


def _require_approval_finish(
    turn: Turn, event: AgentEvent, original: ApprovalContent, payload: ItemFinished
) -> None:
    """审批Item完成：请求本身不可变；COMPLETED必须带合法决定，失败或取消不能带决定。"""
    require(isinstance(payload.content, ApprovalContent), "审批 Item 类型不可改变")
    assert isinstance(payload.content, ApprovalContent)
    restored_request = payload.content.model_copy(update=_build_request_restore_update(original))
    require(original == restored_request, "审批请求身份与指纹不可变")
    decision = payload.content.decision
    if payload.status == ItemStatus.COMPLETED:
        _require_approval_decision(turn, event, original, decision)
    else:
        require(decision is None, "取消或失败不能伪造审批决定")


def _build_request_restore_update(original: ApprovalContent) -> dict[str, object]:
    """完成时允许改变的审批字段在请求时的取值，用来比较其余字段是否不变。

    决定在请求时为空；旧Process审批的Action状态与Trusted Action审批的路由状态随决定一起推进。
    """
    fields: dict[str, object] = {"decision": None}
    if isinstance(original, ProcessApprovalRequestContent):
        fields["action_status"] = original.action_status
    if isinstance(original, TrustedActionApprovalRequestContent):
        fields["route_state"] = original.route_state
    return fields


def _require_approval_decision(
    turn: Turn, event: AgentEvent, original: ApprovalContent, decision: ApprovalRecord | None
) -> None:
    """审批答复：在WAITING_APPROVAL提交，指纹与请求一致，时间等于事件时间并落在Turn时限内。

    旧Process审批按Action指纹匹配，也不检查Turn时限。
    """
    require(turn.status == TurnStatus.WAITING_APPROVAL, "审批答复只能在等待状态提交")
    require(decision is not None, "审批答复缺少决定")
    assert decision is not None
    is_process_approval = isinstance(original, ProcessApprovalRequestContent)
    expected_fingerprint = (
        original.plan.action_fingerprint
        if isinstance(original, ProcessApprovalRequestContent)
        else original.request_fingerprint
    )
    require(decision.request_fingerprint == expected_fingerprint, "审批决定指纹不匹配")
    require(decision.decided_at == event.occurred_at, "审批决定时间必须与事件一致")
    require(turn.created_at <= event.occurred_at, "审批决定早于 Turn 创建时间")
    if not is_process_approval:
        require(is_before_turn_deadline(turn, event.occurred_at), "审批答复超过 Turn 时间预算")
