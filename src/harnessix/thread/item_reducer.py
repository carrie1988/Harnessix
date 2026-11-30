"""Item事件的归约规则：ItemStarted与ItemFinished。

`_start_item`按Item类型核对它与Turn阶段、未结算调用、审批及效果证据的绑定；`_finish_item`核对终态
迁移与内容的可变范围（文本可变，审批只能补上决定，其余不可变）。不满足规则时以
`KernelError("invalid_event")`拒绝。只由`reducer.apply_event`调用。

Item状态机：`ItemStarted`创建`STARTED`状态的Item；`ItemFinished`把它落到`COMPLETED`、`FAILED`或
`CANCELLED`之一。三个终态都不可再改写，也没有从终态回到`STARTED`的迁移。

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

# 接受运行中Steering输入的Turn状态：除`FINALIZING`、`CANCELLING`与终态外，Turn在任何状态下都可以
# 插入新的用户消息。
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

# 成功结果可以对应的Patch效果状态：`applied`（执行时已应用）
# 或`observed_after`（恢复时观察到改动之后）。
_PATCH_SUCCESS_STATES = frozenset({"applied", "observed_after"})

# 已知失败可以对应的Patch效果状态：停在审批阶段（`pending`、`approved`、`rejected`）、执行失败
# （`failed`），或恢复时观察到改动之前（`observed_before`）。其余状态（`started`、`uncertain`、
# `diverged`、`missing`、`unavailable`）既不能作为成功证据，也不能作为已知失败证据，
# 只能配`unknown`结论。
_PATCH_FAILURE_STATES = frozenset({"pending", "approved", "rejected", "failed", "observed_before"})


def _append_step_item_before_pending_steering(
    thread: Thread, turn: Turn, item: Item
) -> tuple[Item, ...]:
    """把模型输出Item插到本步骤内新到的Steering输入之前，返回新的Item序列。

    本步骤模型历史冻结之后才到的用户消息模型还没看到；输出放在第一条这样的消息之前，Item顺序才与
    模型实际所见一致。

    流程：
    1. 找到本步骤（`turn.model_steps`）唯一的模型历史检查记录；没有或不唯一时直接追加在末尾。
    2. 取检查记录冻结时的原始历史Item数（v2起取`raw_history_items`，更早取`history_items`）；它超过
       当前模型历史长度时（记录与历史不一致）直接追加在末尾。
    3. 当前模型历史里排在冻结位置之后的用户消息，就是模型还没看到的Steering输入。
    4. 在`turn.items`里找到第一条这样的消息，把新Item插在它前面；找不到时追加在末尾。

    Args:
        thread: 归约到上一条事件的Thread，用来取当前模型历史。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        item: 要加入的模型输出Item，状态为`STARTED`。

    Returns:
        加入`item`之后的完整Item序列；Turn本身不被修改。
    """

    inspections = [
        inspection
        for inspection in turn.model_history_inspections
        if inspection.model_step == turn.model_steps
    ]
    if len(inspections) != 1:
        return (*turn.items, item)
    inspection = inspections[0]
    # 本步骤冻结模型历史时已经交给模型的原始历史Item数。
    consumed = (
        inspection.raw_history_items
        if isinstance(inspection, ModelHistoryInspectionV2)
        else inspection.history_items
    )
    current_history = history_items(thread)
    if consumed > len(current_history):
        return (*turn.items, item)
    # 冻结之后才进入模型历史的用户消息的Item ID，即模型本步骤还没看到的Steering输入。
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
    """校验ItemStarted并把新Item以`STARTED`状态加入Turn。

    Item状态机：ItemStarted创建`STARTED`状态的Item；ItemFinished把它落到`COMPLETED`、`FAILED`或
    `CANCELLED`之一，终态不可改写（见`_finish_item`）。

    步骤：1. Item ID在本Turn内唯一（Thread范围的唯一性由`reducer`检查）；2. 按Item类型检查它与Turn
    阶段、未结算调用、审批及效果证据的绑定；3. 把Item放到正确位置。任何一步不满足时以
    `KernelError("invalid_event")`拒绝，Turn保持原状。

    模型步骤的输出（模型文本、Tool Call、目录拒绝与Tool Result）插在本步骤新到的Steering输入之前，
    其余Item追加在末尾。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: ItemStarted载荷。

    Returns:
        加入了`STARTED`状态新Item的Turn。

    Raises:
        KernelError: `invalid_event`，Item ID重复或Item与Turn当前状态的绑定不合法。
    """
    # 本Turn内的第二道防线；Thread范围（含Fork继承历史）的唯一性已由`reducer`检查。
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
    """`content`是否由模型步骤产生：模型文本、Tool Call、目录拒绝或Tool Result。

    Args:
        content: 新Item的内容。

    Returns:
        由模型步骤产生时为True。
    """
    is_model_text = isinstance(content, TextContent) and content.kind != "user_message"
    return is_model_text or isinstance(
        content, ToolCallContent | ToolCallRejectionContent | ToolResultContent
    )


def _require_item_binding(
    thread: Thread, turn: Turn, event: AgentEvent, content: ItemContent
) -> None:
    """按Item类型检查新Item与Turn阶段、未结算调用、审批及效果证据的绑定；
    Error Item在任何活跃阶段都可以开始。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: 新Item的内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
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
    # 剩下的只有`ToolResultContent`：配对已完成目录拒绝的固定结果走拒绝规则，其余是普通结果。
    elif _is_rejection_result(turn, content):
        _require_rejection_result_start(turn, event, content)
    else:
        _require_tool_result_start(thread, turn, content)


def _require_text_start(turn: Turn, event: AgentEvent, content: TextContent) -> None:
    """检查文本Item：用户消息是Turn的初始输入或运行中的Steering，其他文本只能在`CALLING_MODEL`开始。

    初始输入是`ACCEPTED`状态下的第一个Item；其余用户消息都是Steering，需要v19起的事件，且Turn处于
    `_STEERING_STATUSES`之一。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: 文本Item内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    if content.kind != "user_message":
        # 助手回复与推理摘要只能由模型调用产生，防止在其他阶段伪造模型输出。
        require(turn.status == TurnStatus.CALLING_MODEL, "模型 Item 只能在模型步骤内开始")
        return
    if turn.status == TurnStatus.ACCEPTED and not turn.items:
        # 外层`if`已保证`turn.items`为空，这项检查总是成立。
        require(not turn.items, "Turn初始输入必须是首个Item")
        return
    # v19之前的事件格式没有运行中Steering，旧版本事件不能携带这项语义。
    require(event.schema_version >= 19, "运行中Steering需要Agent Event v19")
    # 收尾、取消中与终态的Turn不再接受新的用户输入。
    require(turn.status in _STEERING_STATUSES, "当前Turn状态不接受Steering")


def _require_tool_call_start(
    thread: Thread,
    turn: Turn,
    event: AgentEvent,
    content: ToolCallContent | ToolCallRejectionContent,
) -> None:
    """检查Tool Call或目录拒绝：只能在`CALLING_MODEL`产生，`call_id`在Thread模型历史内唯一；
    目录拒绝需要v21起的事件且属于当前模型步骤。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: Tool Call或目录拒绝内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 工具调用只能来自模型输出，防止在其他阶段伪造调用。
    require(turn.status == TurnStatus.CALLING_MODEL, "Tool Call 只能由模型步骤产生")
    if isinstance(content, ToolCallRejectionContent):
        # v21之前的事件格式没有目录拒绝，旧版本事件不能携带这项语义。
        require(event.schema_version >= 21, "目录拒绝需要Agent Event v21")
        # 拒绝事实必须记在产生它的模型步骤上，重入检查按步骤查找拒绝。
        require(content.model_step == turn.model_steps, "目录拒绝不属于当前模型步骤")
    is_call_id_unused = all(
        not isinstance(item.content, ToolCallContent | ToolCallRejectionContent)
        or item.content.call_id != content.call_id
        for item in history_items(thread)
    )
    # `call_id`在模型历史内唯一，回放给模型的调用ID由它导出，重复会让调用与结果配错。
    require(is_call_id_unused, "Tool Call ID 在Thread模型历史内重复")


def _require_approval_start(
    thread: Thread, turn: Turn, event: AgentEvent, content: ApprovalContent
) -> None:
    """检查审批请求：在`EXECUTING_TOOLS`为第一个未结算调用生成，审批类型与工具效果匹配、
    调用带工具契约指纹、调用还没有审批、审批ID唯一、不预置决定，且审批指纹与调用匹配。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: 审批请求内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 审批请求只在执行工具阶段、执行调用之前生成。
    require(turn.status == TurnStatus.EXECUTING_TOOLS, "审批请求只能在执行边界生成")
    # 审批只能属于第一个未结算调用，防止为其他调用或已结算的调用生成审批。
    require(bool(calls) and calls[0].call_id == content.call_id, "审批与当前调用不匹配")
    call = calls[0]
    # 防止用只读审批批准写操作，或给不需要审批的调用生成审批。
    require(approval_type_matches(call, content), "审批类型与工具效果不匹配")
    # 审批绑定调用时的工具契约；没有契约指纹就无法确认批准的是哪个工具定义。
    require(call.tool_fingerprint is not None, "审批缺少工具契约指纹")
    # 每个调用至多一条审批请求，防止用第二条审批绕过第一条的决定。
    require(approval_for(turn, call) is None, "调用已存在审批请求")
    is_approval_id_unused = all(
        not isinstance(i.content, ApprovalContent) or i.content.approval_id != content.approval_id
        for i in turn.items
    )
    # 审批ID在Turn内唯一，防止两条审批请求被混淆。
    require(is_approval_id_unused, "审批 ID 重复")
    # 决定只能在`WAITING_APPROVAL`期间由完成事件写入，防止请求自带批准。
    require(content.decision is None, "审批请求不能预置决定")
    if isinstance(content, TrustedActionApprovalRequestContent):
        # v20之前的事件格式没有Trusted Action，旧版本事件不能携带这项语义。
        require(event.schema_version >= 20, "Trusted Action审批需要Agent Event v20")
    # 审批指纹必须由当前Thread、Turn与调用重算得出，防止审批被挪用到另一个调用上。
    require(approval_matches(thread, turn, call, content), "审批指纹不匹配")


def _require_process_state_start(
    thread: Thread, turn: Turn, content: ProcessActionStateContent
) -> None:
    """检查旧Process Action状态观察：属于第一个未结算调用，没有开放Item，
    并与Action生命周期一致（见`_validate_process_state`）。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        content: Process Action状态观察内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 观察只能属于第一个未结算调用。
    require(bool(calls) and calls[0].call_id == content.call_id, "Process状态与当前调用不匹配")
    # 观察开始前不能有其他开放Item。
    require(all(i.status != ItemStatus.STARTED for i in turn.items), "存在未结算 Item")
    _validate_process_state(thread, turn, calls[0], content)


def _require_question_start(turn: Turn, event: AgentEvent, content: QuestionRequestContent) -> None:
    """检查持久提问（v19起）：在`EXECUTING_TOOLS`由第一个未结算的`ask_user`调用生成，
    每个调用只能提问一次。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: 持久提问内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # v19之前的事件格式没有持久提问，旧版本事件不能携带这项语义。
    require(event.schema_version >= 19, "持久提问需要Agent Event v19")
    # 提问是`ask_user`调用的执行结果，只能在执行工具阶段生成。
    require(turn.status == TurnStatus.EXECUTING_TOOLS, "提问只能在工具执行边界生成")
    # 提问只能属于第一个未结算调用。
    require(bool(calls) and calls[0].call_id == content.call_id, "提问与当前调用不匹配")
    # 只有`ask_user`工具可以向用户提问，防止其他工具借提问暂停Turn。
    require(calls[0].tool == "ask_user", "提问只能来自ask_user工具")
    is_already_asked = any(
        isinstance(item.content, QuestionRequestContent) and item.content.call_id == content.call_id
        for item in turn.items
    )
    # 每个`ask_user`调用只提问一次。
    require(not is_already_asked, "当前调用已经生成提问")


def _require_answer_start(turn: Turn, event: AgentEvent, content: QuestionAnswerContent) -> None:
    """检查持久回答（v19起）：在`WAITING_INPUT`答复第一个未结算调用唯一的已完成提问，
    每个提问只能答复一次。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: 持久回答内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    questions = [
        item.content
        for item in turn.items
        if isinstance(item.content, QuestionRequestContent)
        and item.status == ItemStatus.COMPLETED
        and item.content.question_id == content.question_id
    ]
    # v19之前的事件格式没有持久回答，旧版本事件不能携带这项语义。
    require(event.schema_version >= 19, "持久回答需要Agent Event v19")
    # 防止在Turn没有等待用户回答时写入回答。
    require(turn.status == TurnStatus.WAITING_INPUT, "回答只能在等待输入状态提交")
    # 回答必须对应一条已完成的提问，且`question_id`不能有歧义。
    require(len(questions) == 1, "回答缺少唯一提问")
    # 回答、提问与第一个未结算调用必须是同一个调用。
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
    # 每个提问只答复一次，防止第二条回答改写第一条。
    require(not is_already_answered, "提问已经答复")


def _require_plan_or_compaction_start(
    thread: Thread, turn: Turn, content: PlanContent | CompactionContent
) -> None:
    """检查Plan与Compaction Item：只能在`PREPARING_CONTEXT`且没有开放Item时记录。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        content: Plan或Compaction内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # Plan与Compaction Item影响下一次模型调用的输入，只能在准备阶段记录。
    require(turn.status == TurnStatus.PREPARING_CONTEXT, "Plan/Compaction 只能在准备上下文时记录")
    # 防止开放Item跨过准备阶段遗留。
    require(all(i.status != ItemStatus.STARTED for i in turn.items), "存在未结算 Item")
    if isinstance(content, PlanContent):
        _require_plan_supersedes_latest(thread, content)
    else:
        _require_compaction_sources(thread, content)


def _require_plan_supersedes_latest(thread: Thread, content: PlanContent) -> None:
    """检查新计划的`supersedes`：必须等于Thread里最新完成的计划的Item ID。

    Thread里还没有完成的计划时，`supersedes`必须为None。

    Args:
        thread: 归约到上一条事件的Thread。
        content: 新计划内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    plans = [
        i
        for t in thread.turns
        for i in t.items
        if isinstance(i.content, PlanContent) and i.status == ItemStatus.COMPLETED
    ]
    latest_plan_id = plans[-1].item_id if plans else None
    # 计划链必须线性：新计划只能替代最新完成的计划，防止分叉或引用过期计划。
    require(content.supersedes == latest_plan_id, "Plan 必须引用最新完成的计划")


def _require_compaction_sources(thread: Thread, content: CompactionContent) -> None:
    """检查Compaction来源：只能是已终结Turn里完成的消息或工具Item，
    且选中的工具调用与其结果必须同时选中。

    Args:
        thread: 归约到上一条事件的Thread。
        content: Compaction内容，列出被摘要的来源Item。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 可以作为摘要来源的Item，按Item ID索引：已终结Turn里已完成的文本、调用、拒绝与结果。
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
    # 只能摘要已经定型的历史：仍在进行的Turn、未完成的Item，以及文本、调用、拒绝与结果以外的Item
    # 都不能作为来源。
    require(
        all(item_id in sources for item_id in content.source_item_ids),
        "Compaction 来源必须属于已终结 Turn 的完成消息或工具 Item",
    )
    selected = [sources[item_id].content for item_id in content.source_item_ids]
    selected_calls = {
        c.call_id for c in selected if isinstance(c, ToolCallContent | ToolCallRejectionContent)
    }
    results = {c.call_id for c in selected if isinstance(c, ToolResultContent)}
    # 选中的调用与结果必须成对，防止摘要后模型历史里留下没有结果的调用或没有调用的结果。
    require(selected_calls == results, "Compaction 不能拆散工具调用与结果")


def _is_rejection_result(turn: Turn, content: ItemContent) -> bool:
    """`content`是否为某条已完成目录拒绝的配对结果。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        content: 新Item的内容。

    Returns:
        是已完成目录拒绝的配对结果时为True。
    """
    return isinstance(content, ToolResultContent) and any(
        isinstance(item.content, ToolCallRejectionContent)
        and item.status == ItemStatus.COMPLETED
        and item.content.call_id == content.call_id
        for item in turn.items
    )


def _require_rejection_result_start(
    turn: Turn, event: AgentEvent, content: ToolResultContent
) -> None:
    """检查目录拒绝的配对结果（v21起）：在`CALLING_MODEL`随模型步骤提交，形状符合拒绝结果，
    且每个拒绝只开始一次结果。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        content: 要开始的Tool Result内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # v21之前的事件格式没有目录拒绝，旧版本事件不能携带这项语义。
    require(event.schema_version >= 21, "目录拒绝结果需要Agent Event v21")
    # 拒绝结果与拒绝在同一模型步骤内提交，Turn此时仍在`CALLING_MODEL`。
    require(turn.status == TurnStatus.CALLING_MODEL, "拒绝结果只能随完整模型步骤提交")
    require_rejection_result(content)
    is_already_started = any(
        isinstance(item.content, ToolResultContent) and item.content.call_id == content.call_id
        for item in turn.items
    )
    # 每个目录拒绝只配一个结果。
    require(not is_already_started, "目录拒绝结果已经开始")


def _require_tool_result_start(thread: Thread, turn: Turn, content: ToolResultContent) -> None:
    """检查普通Tool Result：属于第一个未结算调用且尚未开始，各类效果证据与调用及审批一致。

    依次检查：组运行证据（`validate_effect`）、旧Process结果（`_validate_process_result`）、
    Trusted Action证据（`validate_trusted_action_effect`）、单个Patch证据，最后检查成功结论的前提。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        content: 要开始的Tool Result内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
        ValueError: 结果带Trusted Action效果、而调用没有`tool_fingerprint`时，由
            `validate_trusted_action_effect`原样传出（不是`KernelError`）。
    """
    # 1. 结果属于第一个未结算调用，且这个调用还没有开始过结果。
    calls = pending_calls(turn)
    # 结果必须按调用顺序写入，且属于第一个未结算调用。
    require(bool(calls) and calls[0].call_id == content.call_id, "Tool Result 缺失、重复或乱序")
    is_already_started = any(
        isinstance(i.content, ToolResultContent) and i.content.call_id == content.call_id
        for i in turn.items
    )
    # 防止同一调用开始第二个结果。
    require(not is_already_started, "Tool Result 已开始")
    call = calls[0]
    # 2. 逐类核对效果证据；结果不带某类证据时，对应的检查直接通过。
    if content.patch_batch is not None:
        validate_effect(thread, turn, call, content)
    _validate_process_result(turn, call, content)
    validate_trusted_action_effect(thread, turn, call, content)
    if content.patch is not None:
        _require_patch_effect(thread, turn, call, content, content.patch)
    # 3. 成功结论另有前提：阶段、审批决定与类型化证据。
    if content.outcome == "succeeded":
        _require_success_allowed(turn, call, content)


def _require_patch_effect(
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    content: ToolResultContent,
    patch_effect: PatchEffect,
) -> None:
    """检查单个Patch的效果证据：只属于强制审批的`apply_patch`调用，归属本调用，
    与审批计划和结果结论一致；不是恢复路径时只能在`EXECUTING_TOOLS`发布。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。
        content: 要开始的Tool Result内容。
        patch_effect: 结果里的单个Patch效果证据。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    is_approved_patch_call = (
        call.tool == "apply_patch"
        and call.effect_class == EffectClass.NON_IDEMPOTENT_WRITE
        and call.requires_approval
        and call.tool_fingerprint is not None
    )
    # 单个Patch效果证据只能出现在需要审批的非幂等`apply_patch`调用上。
    require(is_approved_patch_call, "效果证据仅适用于强制审批的 Patch 调用")
    expected_request_id = call_request_id(
        thread.thread_id, turn.turn_id, call.call_id, request_fingerprint(thread, turn, call)
    )
    # 证据的`request_id`必须由当前Thread、Turn、调用与请求指纹导出，防止把别的调用的效果挪到这里。
    require(patch_effect.request_id == expected_request_id, "效果证据调用归属错误")
    approval = approval_for(turn, call)
    if approval is not None:
        _require_patch_plan_matches(approval, patch_effect)
    # 执行路径的证据只能在执行工具阶段产生；恢复路径的证据不受此限制。
    require(
        patch_effect.origin == "recovery" or turn.status == TurnStatus.EXECUTING_TOOLS,
        "执行证据只能在执行状态发布",
    )
    _require_patch_state_matches_outcome(content, patch_effect)


def _require_patch_plan_matches(approval: Item, patch_effect: PatchEffect) -> None:
    """检查Patch证据与审批计划一致：审批必须是Patch审批，Workspace、计划、
    请求ID与审批指纹都与计划相同。

    Args:
        approval: 调用的审批Item。
        patch_effect: 结果里的单个Patch效果证据。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 带Patch证据的调用，其审批必须是Patch审批。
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
    # 证据的Workspace、计划、请求与审批指纹必须都与被批准的计划相同。
    require(effect_identity == plan_identity, "效果证据与审批计划不匹配")


def _require_patch_state_matches_outcome(
    content: ToolResultContent, patch_effect: PatchEffect
) -> None:
    """检查结果结论与Patch效果状态一致；带Patch证据的结果不能记为`cancelled`，只能记为`unknown`，
    因为调用被取消不等于文件效果被取消。

    Args:
        content: 要开始的Tool Result内容。
        patch_effect: 结果里的单个Patch效果证据。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    if content.outcome == "succeeded":
        # 成功结论只能对应已应用（`applied`）或恢复时观察到已改动（`observed_after`）的效果。
        require(patch_effect.state in _PATCH_SUCCESS_STATES, "成功结果缺少已应用证据")
        # `observed_after`只能来自恢复路径，执行路径的成功必须是`applied`。
        require(
            patch_effect.origin == "recovery" or patch_effect.state == "applied",
            "执行不能伪造恢复观察",
        )
    elif content.outcome == "failed":
        # 失败结论只能对应`_PATCH_FAILURE_STATES`里的状态：停在审批阶段、执行失败，或恢复时观察到
        # 改动之前。
        require(patch_effect.state in _PATCH_FAILURE_STATES, "已知失败与效果状态不一致")
    else:
        # 带Patch证据的结果只剩`unknown`可选；调用被取消不代表文件改动没有发生。
        require(content.outcome == "unknown", "Patch 取消不等于文件效果取消")


def _require_success_allowed(turn: Turn, call: ToolCallContent, content: ToolResultContent) -> None:
    """检查成功结果：只能在`EXECUTING_TOOLS`记录或来自恢复路径；需要审批的调用必须已批准，
    并带上与审批类型对应的效果证据。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。
        content: 结论为`succeeded`的Tool Result内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 执行路径的成功只能在执行工具阶段记录；恢复路径的效果不受此限制。
    require(
        turn.status == TurnStatus.EXECUTING_TOOLS or is_recovery_effect(content),
        "执行阶段之外不能记录普通成功结果",
    )
    if not call.requires_approval:
        return
    approval = approval_for(turn, call)
    # 需要审批的调用，在审批决定持久化之前不能成功。
    require(
        approval is not None and approval.status == ItemStatus.COMPLETED,
        "成功结果之前必须持久记录审批决定",
    )
    assert approval is not None and isinstance(approval.content, ApprovalContent)
    _require_typed_success_evidence(approval.content, content)
    decision = approval.content.decision
    # 审批被拒绝的调用不能产生成功结果。
    require(
        decision is not None and decision.outcome == ApprovalOutcome.APPROVED,
        "未经批准的调用不能成功",
    )


def _require_typed_success_evidence(
    approval_content: ApprovalContent, content: ToolResultContent
) -> None:
    """检查成功结果带有与审批类型对应的类型化证据：整组Patch、单个Patch、
    Process与Trusted Action各一种；只读审批不要求证据。

    Args:
        approval_content: 调用已完成的审批内容。
        content: 结论为`succeeded`的Tool Result内容。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    if isinstance(approval_content, PatchBatchApprovalRequestContent):
        # 整组审批的成功必须附带整组效果证据。
        require(content.patch_batch is not None, "整组成功必须有类型化效果证据")
    if isinstance(approval_content, PatchApprovalRequestContent):
        # Patch审批的成功必须附带单个Patch效果证据。
        require(content.patch is not None, "Patch 成功必须有类型化效果证据")
    if isinstance(approval_content, ProcessApprovalRequestContent):
        # Process审批的成功必须附带Action终止证据。
        require(content.process is not None, "Process成功必须有Action终止证据")
    if isinstance(approval_content, TrustedActionApprovalRequestContent):
        # Trusted Action审批的成功必须附带Trusted Action效果证据。
        require(content.trusted_action is not None, "Trusted Action成功必须有类型化效果证据")


def _finish_item(turn: Turn, event: AgentEvent, payload: ItemFinished) -> Turn:
    """校验ItemFinished，并把对应Item替换为终态投影。

    要求：Item已开始且仍为`STARTED`（终态不可改写），`kind`不变。内容的可变范围：文本可以改写；
    审批Item只能补上决定（以及旧Process审批的Action状态、Trusted Action审批的路由状态）；其余类型
    内容不可变。审批Item以`COMPLETED`结束时必须处于`WAITING_APPROVAL`，写入指纹匹配、时间等于事件
    时间且早于Turn时限的决定（旧Process审批不检查时限）；以`FAILED`或`CANCELLED`结束时不能带决定。
    目录拒绝及其结果只能以`COMPLETED`且不带Item错误完成。不满足时以`KernelError("invalid_event")`
    拒绝。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: ItemFinished载荷。

    Returns:
        把对应Item替换为终态投影后的Turn；Item在`turn.items`里的位置不变。

    Raises:
        KernelError: `invalid_event`，任一检查不满足。
    """
    # 1. 找到仍在`STARTED`的原Item，类型不能改变。
    original = next((i for i in turn.items if i.item_id == payload.item_id), None)
    # 防止结束一个从未开始的Item。
    require(original is not None, "Item 必须先开始")
    assert original is not None
    # Item只能从`STARTED`结束一次，已结束的Item不能再改。
    require(original.status == ItemStatus.STARTED, "Item 终态不可改写")
    # 完成事件不能把Item换成另一种内容类型。
    require(original.content.kind == payload.content.kind, "Item 类型不可改变")
    # 2. 目录拒绝及其配对结果只能完整提交。
    if _is_rejection_fact(turn, original):
        # 目录拒绝及其固定结果是闭合的事实，不能以失败或取消结束。
        require(
            payload.status == ItemStatus.COMPLETED and payload.error is None,
            "拒绝配对事实必须完整提交且无Item终止错误",
        )
    # 3. 按类型限制内容的可变范围：审批只能补上决定，文本可以改写，其余类型不可变。
    if isinstance(original.content, ApprovalContent):
        _require_approval_finish(turn, event, original.content, payload)
    elif not isinstance(original.content, TextContent):
        # 除文本与审批外，Item内容在开始时已经确定，完成事件不能改写它。
        require(original.content == payload.content, "Tool Call/Result 身份与内容不可变")
    # 4. 用完成事件的内容、状态与错误替换原Item。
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
    """`item`是目录拒绝本身，或某条目录拒绝（不论状态）的配对结果。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        item: 要结束的Item。

    Returns:
        是目录拒绝或其配对结果时为True。
    """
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
    """检查审批Item的完成事件：请求本身不可变；`COMPLETED`必须带合法决定，
    `FAILED`或`CANCELLED`不能带决定。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        original: 审批Item开始时的内容。
        payload: ItemFinished载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 完成事件不能把审批Item换成其他内容类型。
    require(isinstance(payload.content, ApprovalContent), "审批 Item 类型不可改变")
    assert isinstance(payload.content, ApprovalContent)
    restored_request = payload.content.model_copy(update=_build_request_restore_update(original))
    # 完成时只能补上决定（及允许变化的状态字段），请求的其余字段必须与开始时逐字相同。
    require(original == restored_request, "审批请求身份与指纹不可变")
    decision = payload.content.decision
    if payload.status == ItemStatus.COMPLETED:
        _require_approval_decision(turn, event, original, decision)
    else:
        # 没有以`COMPLETED`结束的审批不能携带决定，防止被取消的审批看起来已被批准或拒绝。
        require(decision is None, "取消或失败不能伪造审批决定")


def _build_request_restore_update(original: ApprovalContent) -> dict[str, object]:
    """构造一份更新：把完成时允许改变的审批字段还原成请求时的取值，用来比较其余字段是否不变。

    `decision`在请求时为空；旧Process审批的`action_status`与Trusted Action审批的`route_state`
    在完成时也允许改变，比较时取请求时的值。

    Args:
        original: 审批Item开始时的内容。

    Returns:
        传给`model_copy(update=...)`的字段字典。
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
    """检查审批答复：在`WAITING_APPROVAL`提交，指纹与请求一致，
    决定时间等于事件时间并落在Turn创建与时限之间。

    旧Process审批按Action指纹匹配，也不检查Turn时限。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        original: 审批Item开始时的内容。
        decision: 完成事件写入的决定；None表示缺少决定。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 决定只能在Turn等待审批时写入。
    require(turn.status == TurnStatus.WAITING_APPROVAL, "审批答复只能在等待状态提交")
    # 以`COMPLETED`结束的审批必须带决定。
    require(decision is not None, "审批答复缺少决定")
    assert decision is not None
    is_process_approval = isinstance(original, ProcessApprovalRequestContent)
    expected_fingerprint = (
        original.plan.action_fingerprint
        if isinstance(original, ProcessApprovalRequestContent)
        else original.request_fingerprint
    )
    # 决定必须针对这条请求的指纹（旧Process审批针对Action指纹），防止把别的请求的决定挪过来。
    require(decision.request_fingerprint == expected_fingerprint, "审批决定指纹不匹配")
    # 决定时间就是事件发生时间，防止回填或预填决定时间。
    require(decision.decided_at == event.occurred_at, "审批决定时间必须与事件一致")
    # 决定不能早于Turn本身存在的时间。
    require(turn.created_at <= event.occurred_at, "审批决定早于 Turn 创建时间")
    if not is_process_approval:
        # 超过Turn时限的决定无效；旧Process审批不检查这一项。
        require(is_before_turn_deadline(turn, event.occurred_at), "审批答复超过 Turn 时间预算")
