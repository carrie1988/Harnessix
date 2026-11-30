"""Turn级事件的归约规则：状态迁移、模型尝试记账、Context与模型历史检查记录。

各函数接收当前Thread、Turn与一条已通过Thread级校验的事件，返回更新后的Turn；不满足规则时以
`KernelError("invalid_event")`拒绝。只由`reducer.apply_event`调用。

Turn状态机的全部迁移规则集中在`_change_state`的文档字符串里；模型尝试的状态（`running`到
`completed`、`failed`、`cancelled`或`interrupted`）见`_apply_model_attempt_event`。

不负责：Item事件（`item_reducer`）、Compaction账本（`compaction_reducer`）与驱动Turn的运行时编排。
"""

from __future__ import annotations

from harnessix.context.compaction_ledger_contracts import COMPACTION_OPEN
from harnessix.context.contracts import ContextPrepared
from harnessix.context.tool_result_contracts import (
    ModelHistoryInspectionV2,
    ModelHistoryInspectionV3,
)
from harnessix.context.tool_result_view import history_items
from harnessix.context.working_set_view import prepare_model_view
from harnessix.domain.errors import KernelError
from harnessix.domain.usage import (
    ModelAttempt,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
)
from harnessix.thread.approvals import approval_for
from harnessix.thread.attempt_accounting import settle_observation
from harnessix.thread.models import (
    PROCESS_RESOLVED_STATUSES,
    TERMINAL_TURNS,
    TURN_TRANSITIONS,
    AgentEvent,
    ErrorContent,
    Item,
    ItemStatus,
    ModelHistoryPrepared,
    ProcessApprovalRequestContent,
    QuestionAnswerContent,
    QuestionRequestContent,
    TextContent,
    Thread,
    ToolCallRejectionContent,
    ToolResultContent,
    Turn,
    TurnStateChanged,
    TurnStatus,
    Usage,
)
from harnessix.thread.reducer_support import (
    _find_process_approval,
    _list_process_effects,
    has_unknown_effect,
    is_before_turn_deadline,
    is_recovery_effect,
    pending_calls,
    require,
)
from harnessix.thread.tool_rejections import require_closed_rejection_items

# 除`CANCELLING`外的非终态在`TURN_TRANSITIONS`之外还能随时转入的三个状态：
# 取消、失败与中断不受正常推进顺序限制。
_ALWAYS_ALLOWED_TARGETS = frozenset(
    {TurnStatus.CANCELLING, TurnStatus.FAILED, TurnStatus.INTERRUPTED}
)


def _change_state(thread: Thread, turn: Turn, event: AgentEvent, payload: TurnStateChanged) -> Turn:
    """执行Turn状态迁移守卫并返回迁移后的Turn；非法倒退、未结算副作用和超预算迁移均失败关闭。

    Turn状态机（`TURN_TRANSITIONS`）的正常推进：
    - `ACCEPTED` → `PREPARING_CONTEXT` → `CALLING_MODEL`；
    - `CALLING_MODEL` → `EXECUTING_TOOLS`（有工具调用）、`FINALIZING`（没有工具调用）或回到
      `PREPARING_CONTEXT`（模型重入）；
    - `EXECUTING_TOOLS` → `WAITING_APPROVAL`、`WAITING_INPUT`或回到`PREPARING_CONTEXT`
      （下一模型步骤）；
    - `WAITING_APPROVAL` → `EXECUTING_TOOLS`或`WAITING_ACTION`；`WAITING_ACTION`与`WAITING_INPUT`
      → `EXECUTING_TOOLS`；
    - `FINALIZING` → `COMPLETED`；`CANCELLING` → `CANCELLED`或`INTERRUPTED`。

    表外还有两条规则：除`CANCELLING`外的非终态随时可以转入`CANCELLING`、`FAILED`或`INTERRUPTED`；
    `CALLING_MODEL`回到`PREPARING_CONTEXT`是模型重入，`reason`必须是`context_overflow`、
    `tool_rejection`或`steering`之一，其他迁移的`reason`必须是`normal`。

    检查按以下顺序进行，任何一步不满足时以`KernelError("invalid_event")`拒绝，Turn保持原状：
    1. 目标状态在当前状态允许迁入的集合里。
    2. 模型重入满足所给原因的前提；普通迁移不携带重入原因。
    3. 目标是终态时，所有事实已结算且终态与错误事实一致；通过后写入`completed_at`并返回。
    4. 目标是非终态时，满足进入该状态的前提。
    5. 从等待状态回到`EXECUTING_TOOLS`时，等待的外部结果已经持久记录。
    6. 进入`CALLING_MODEL`时步骤与Token预算都有余量，`model_steps`加 1；进入`FINALIZING`时
       没有尚未执行的工具调用。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 事件里的Turn状态迁移载荷。

    Returns:
        迁移后的Turn：`status`为目标状态；终态另写入`error`与`completed_at`；进入`CALLING_MODEL`时
        `model_steps`加 1。

    Raises:
        KernelError: `invalid_event`，任一步检查不满足。
    """
    target = payload.status
    # 1. 目标状态必须在当前状态允许迁入的集合里。
    # 防止跳过阶段（例如`ACCEPTED`直接到`EXECUTING_TOOLS`）、倒退或从`CANCELLING`回到正常推进。
    require(
        target in _list_allowed_targets(turn.status),
        f"非法 Turn 状态转换：{turn.status} → {target}",
    )
    # 2. 模型重入按原因检查前提；其他迁移只能带`normal`原因。
    is_model_reentry = (
        turn.status == TurnStatus.CALLING_MODEL and target == TurnStatus.PREPARING_CONTEXT
    )
    if is_model_reentry:
        _require_model_reentry(thread, turn, event, payload)
    else:
        # 重入原因只描述`CALLING_MODEL`回到`PREPARING_CONTEXT`；其他迁移带上它会让原因失去意义。
        require(payload.reason == "normal", "普通状态转换不能携带模型重入原因")
    # 3. 进入终态：全部事实已结算后写入错误与完成时间。
    if target in TERMINAL_TURNS:
        _require_terminal_preconditions(turn, event, payload)
        return turn.model_copy(
            update={"status": target, "error": payload.error, "completed_at": event.occurred_at}
        )
    # 4. 进入非终态的前提。
    _require_target_preconditions(turn, event, target)
    # 5. 从等待状态回到执行：等待的外部结果必须已持久记录。
    if target == TurnStatus.EXECUTING_TOOLS:
        _require_wait_resolved(turn, event)
    # 6. 进入调用模型检查预算并开始新的模型步骤；进入收尾要求没有未执行的调用。
    if target == TurnStatus.CALLING_MODEL:
        _require_model_step_budget(turn)
        return turn.model_copy(update={"status": target, "model_steps": turn.model_steps + 1})
    if target == TurnStatus.FINALIZING:
        # 防止模型要求的工具调用还没执行就进入收尾，丢失调用结果。
        require(not pending_calls(turn), "存在尚未执行的 Tool Call")
    return turn.model_copy(update={"status": target})


def _list_allowed_targets(status: TurnStatus) -> set[TurnStatus]:
    """列出`status`可以迁入的状态：`TURN_TRANSITIONS`里的正常推进，非`CANCELLING`状态再加取消、
    失败与中断。

    Args:
        status: Turn的当前状态。

    Returns:
        允许迁入的状态集合（新建的可变集合）；终态在`TURN_TRANSITIONS`里没有条目，但因为不是
        `CANCELLING`，也会得到取消、失败与中断三项，终态Turn由`reducer`先行拒绝，不会走到这里。
    """
    allowed = set(TURN_TRANSITIONS.get(status, set()))
    if status != TurnStatus.CANCELLING:
        allowed.update(_ALWAYS_ALLOWED_TARGETS)
    return allowed


def _has_no_open_items(turn: Turn) -> bool:
    """Turn里没有仍处于`STARTED`状态的Item。

    Args:
        turn: 要检查的Turn。

    Returns:
        没有开放Item时为True。
    """
    return all(item.status != ItemStatus.STARTED for item in turn.items)


def _has_no_running_attempts(turn: Turn) -> bool:
    """Turn里需要记账的模型请求（含Compaction摘要请求）都已结算，没有`running`的尝试。

    Args:
        turn: 要检查的Turn。

    Returns:
        没有`running`尝试时为True。
    """
    return all(attempt.status != "running" for attempt in turn.accounted_attempts)


def _has_no_open_compactions(turn: Turn) -> bool:
    """Turn里没有状态属于`COMPACTION_OPEN`的Compaction记录。

    Args:
        turn: 要检查的Turn。

    Returns:
        没有开放Compaction时为True。
    """
    return all(compaction.status not in COMPACTION_OPEN for compaction in turn.compactions)


def _is_user_message(item: Item) -> bool:
    """`item`是否为用户输入的文本消息（Turn的初始输入或运行中的Steering）。

    Args:
        item: 任一Item。

    Returns:
        是用户文本消息时为True。
    """
    return isinstance(item.content, TextContent) and item.content.kind == "user_message"


def _history_item_count_before_step(turn: Turn) -> int:
    """返回当前模型步骤冻结模型历史时已有的原始历史Item数；当前步骤没有唯一检查记录时返回 -1。

    v2起的检查记录分开记原始与视图Item数，这里取原始数；更早的记录只有`history_items`。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。

    Returns:
        原始历史Item数；当前步骤没有唯一检查记录时为 -1。
    """
    inspections = [
        inspection
        for inspection in turn.model_history_inspections
        if inspection.model_step == turn.model_steps
    ]
    if len(inspections) != 1:
        return -1
    inspection = inspections[0]
    if isinstance(inspection, ModelHistoryInspectionV2):
        return inspection.raw_history_items
    return inspection.history_items


def _require_model_reentry(
    thread: Thread, turn: Turn, event: AgentEvent, payload: TurnStateChanged
) -> None:
    """检查模型重入（`CALLING_MODEL`回到`PREPARING_CONTEXT`）的前提；前提按`reason`分别检查。

    `reason`为`context_overflow`与`tool_rejection`时分别交给对应函数；其余取值（包括误传的
    `normal`）都交给`_require_steering_reentry`，它要求`reason`为`steering`，否则拒绝。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 事件里的Turn状态迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    if payload.reason == "context_overflow":
        _require_context_overflow_reentry(thread, turn, event, payload)
    elif payload.reason == "tool_rejection":
        _require_tool_rejection_reentry(turn, event, payload)
    else:
        _require_steering_reentry(thread, turn, event, payload)


def _require_context_overflow_reentry(
    thread: Thread, turn: Turn, event: AgentEvent, payload: TurnStateChanged
) -> None:
    """检查Context Overflow恢复的前提。

    要求（v15起）：重入不携带终止错误；当前步骤最后一次尝试以`provider_context_overflow`失败并
    已记账，这一步没有`running`的尝试，也还没有记下完整响应用量；模型还没有输出进入模型历史的Item；
    没有未结算的工具调用与开放的Compaction。通过后Turn回到`PREPARING_CONTEXT`，压缩历史后再调用
    模型。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 事件里的Turn状态迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 当前模型步骤的全部尝试，按开始顺序。
    step_attempts = [attempt for attempt in turn.model_attempts if attempt.step == turn.model_steps]
    # 本步骤冻结模型历史时已有的原始历史Item数；没有唯一检查记录时为 -1，下面的比较必然不成立。
    history_count_before_step = _history_item_count_before_step(turn)
    # v15之前的事件格式没有活动窗口与压缩重试，旧版本事件不能携带这项语义。
    require(event.schema_version >= 15, "Context Overflow恢复需要Agent Event v15")
    # 恢复不是失败结束，携带终止错误会与之后的正常推进矛盾。
    require(payload.error is None, "Context Overflow恢复状态不能携带终止错误")
    # 防止没有真实溢出失败（或失败还没记账）就借溢出名义压缩并重试。
    require(
        _is_last_attempt_context_overflow(step_attempts),
        "只有已记账的Context Overflow才能进入压缩恢复",
    )
    # 防止仍在运行的尝试被丢下：它的用量与结论必须先记账。
    require(all(attempt.status != "running" for attempt in step_attempts), "模型尝试尚未结算")
    # 本步骤已记下完整响应用量，说明模型已成功回复，不是溢出。
    require(turn.usage_step < turn.model_steps, "已完成响应不能进入Context Overflow恢复")
    # 历史Item数仍等于本步骤冻结模型历史时的数目，才说明模型还没有输出进入模型历史的Item；已有输出时
    # 重试会让同一步骤产生两份输出。
    require(
        len(history_items(thread)) == history_count_before_step, "模型已输出语义Item，禁止压缩重试"
    )
    # 防止丢下未执行的工具调用去重新调用模型。
    require(not pending_calls(turn), "Context Overflow恢复时存在未结算调用")
    # 同一时刻至多一次开放的Compaction；已有开放压缩时不能再进入新的压缩恢复。
    require(_has_no_open_compactions(turn), "存在开放压缩")


def _is_last_attempt_context_overflow(step_attempts: list[ModelAttempt]) -> bool:
    """当前步骤是否有尝试，且最后一次尝试以错误码`provider_context_overflow`失败并已记账。

    Args:
        step_attempts: 当前模型步骤的尝试，按序号排列。

    Returns:
        最后一次尝试是已记账的溢出失败时为True。
    """
    if not step_attempts:
        return False
    last = step_attempts[-1]
    return (
        last.status == "failed"
        and last.error is not None
        and last.error.code == "provider_context_overflow"
    )


def _require_tool_rejection_reentry(
    turn: Turn, event: AgentEvent, payload: TurnStateChanged
) -> None:
    """检查目录拒绝重入的前提。

    要求（v21起）：重入不携带终止错误；当前步骤（`model_steps`大于 0）的完整响应用量已记账，且这一步
    至少有一条目录拒绝；每条目录拒绝都已配对完成的拒绝结果；没有未结算的普通调用、开放Item、
    `running`的模型尝试或开放的Compaction。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 事件里的Turn状态迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # v21之前的事件格式没有目录拒绝，旧版本事件不能携带这项语义。
    require(event.schema_version >= 21, "目录拒绝重入需要Agent Event v21")
    # 重入后Turn继续推进，携带终止错误会与之后的正常推进矛盾。
    require(payload.error is None, "目录拒绝重入不能携带终止错误")
    # 拒绝事实随完整模型步骤提交；响应还没完整记账时不能据此重入。
    require(
        turn.usage_step == turn.model_steps and turn.model_steps > 0,
        "拒绝重入缺少当前完整响应记账",
    )
    has_rejection_in_step = any(
        isinstance(item.content, ToolCallRejectionContent)
        and item.content.model_step == turn.model_steps
        for item in turn.items
    )
    # 防止没有目录拒绝却以`tool_rejection`为由重入。
    require(has_rejection_in_step, "拒绝重入缺少当前步骤拒绝事实")
    # 每条目录拒绝都必须已配对完成的固定结果，重入后的模型历史里不能出现没有结果的拒绝。
    require_closed_rejection_items(turn.items)
    # 同一步骤还有普通调用时应先执行它们，不能提前重入丢下调用。
    require(not pending_calls(turn), "拒绝重入存在普通未结算调用")
    # 重入前本步骤的全部Item必须已结束，防止开放Item跨步骤遗留。
    require(_has_no_open_items(turn), "拒绝重入存在开放Item")
    # 防止仍在运行的模型尝试被丢下而漏记用量。
    require(_has_no_running_attempts(turn), "拒绝重入存在开放模型尝试")
    # 开放的Compaction冻结了来源历史，期间不能开始新的模型步骤。
    require(_has_no_open_compactions(turn), "拒绝重入存在开放压缩")


def _require_steering_reentry(
    thread: Thread, turn: Turn, event: AgentEvent, payload: TurnStateChanged
) -> None:
    """检查Steering重入的前提：`reason`为`steering`（v19起），本步骤冻结模型历史之后到了新的
    用户输入，并且没有尚未执行的工具调用。

    当前步骤没有唯一检查记录时`_history_item_count_before_step`返回 -1，切片只取最后一条历史Item。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 事件里的Turn状态迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # 到这里只剩`steering`一种原因；v19之前的事件或其他原因都不是合法的模型重入。
    require(event.schema_version >= 19 and payload.reason == "steering", "模型重入原因无效")
    new_history = history_items(thread)[_history_item_count_before_step(turn) :]
    # 防止没有新的用户消息却以`steering`为由打断当前模型步骤。
    require(any(_is_user_message(item) for item in new_history), "Steering重入缺少新用户输入")
    # 模型已经要求的工具调用先执行，新输入在下一模型步骤再交给模型。
    require(not pending_calls(turn), "存在工具调用时不提前Steering重入")


def _require_terminal_preconditions(
    turn: Turn, event: AgentEvent, payload: TurnStateChanged
) -> None:
    """检查进入终态的前提：所有事实已结算，终态与错误事实一致。

    1. 所有目录拒绝已配对结果；没有`running`的模型尝试、开放的Compaction、`STARTED`状态的Item或
       未配对结果的工具调用。
    2. `COMPLETED`不能携带错误，也不能掩盖非正常结束的组运行或来自恢复路径的效果。
    3. `COMPLETED`与`CANCELLED`都不能留下效果未知（`outcome="unknown"`）的工具结果。
    4. `FAILED`、`CANCELLED`、`INTERRUPTED`必须携带结构化错误。
    5. v3起，`COMPLETED`没有已完成的Error Item；其他终态的错误等于最后一条已完成Error Item的失败。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        payload: 目标是终态的迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    target = payload.status
    # 1. 全部事实已结算：目录拒绝都已配对固定结果，下面四项也都没有遗留。
    require_closed_rejection_items(turn.items)
    # 防止Turn结束后还有运行中的模型尝试，用量永远无法结算。
    require(_has_no_running_attempts(turn), "存在未结算模型尝试")
    # 防止Turn结束时留下开放的Compaction记录，账本永远无法闭合。
    require(_has_no_open_compactions(turn), "存在开放压缩")
    # 防止Turn结束时还有`STARTED`的Item，它们之后再也无法结束。
    require(_has_no_open_items(turn), "存在未结算 Item")
    # 防止Turn结束时还有没有结果的工具调用。
    require(not pending_calls(turn), "存在未配对 Tool Call")
    # 2. 成功结束不能掩盖错误、非正常结束的组运行或恢复效果。
    if target == TurnStatus.COMPLETED:
        _require_clean_completion(turn, payload)
    # 3. 完成与已取消都不能留下效果未知的结果。
    if target in {TurnStatus.COMPLETED, TurnStatus.CANCELLED}:
        # 效果未知的副作用可能已经生效：记成完成会掩盖不确定性，记成已取消会暗示副作用没有发生。
        require(not has_unknown_effect(turn.items), "未知效果不能标记为完成或已取消")
    # 4. 非成功终态必须带错误。
    if target != TurnStatus.COMPLETED:
        # 失败、取消与中断都必须以结构化错误说明Turn为什么没有成功结束。
        require(payload.error is not None, "非成功终态必须携带结构化错误")
    # 5. Error Item从v3起才有，只对v3起的事件核对终态与Error Item一致。
    if event.schema_version >= 3:
        _require_error_items_agree(turn, payload)


def _require_clean_completion(turn: Turn, payload: TurnStateChanged) -> None:
    """检查`COMPLETED`的额外前提：不携带错误，没有非正常结束的组运行，也没有来自恢复路径的效果。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        payload: 目标是`COMPLETED`的迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    results = [item.content for item in turn.items if isinstance(item.content, ToolResultContent)]
    # `COMPLETED`表示正常完成，带错误会让结论自相矛盾。
    require(payload.error is None, "成功终态不能携带错误")
    # 历史整组Patch运行被取消、超时或中断时，Turn不能报告成功。
    require(
        not any(_is_patch_batch_stopped_early(result) for result in results),
        "组运行非正常终止不能冒充成功 Turn",
    )
    # 恢复路径的效果说明执行被中断过；即使恢复后观察到改动，Turn也不能报告成功。
    require(
        not any(is_recovery_effect(result) for result in results),
        "恢复效果不能把中断执行冒充成功 Turn",
    )


def _is_patch_batch_stopped_early(result: ToolResultContent) -> bool:
    """`result`是否带有组运行证据，且组运行的`stop_reason`不是`completed`。

    Args:
        result: Tool Result内容。

    Returns:
        组运行没有以`completed`结束时为True。
    """
    batch = result.patch_batch
    return (
        batch is not None
        and batch.execution is not None
        and batch.execution.run.stop_reason != "completed"
    )


def _require_error_items_agree(turn: Turn, payload: TurnStateChanged) -> None:
    """检查终态与已完成的Error Item一致：`COMPLETED`没有Error Item，
    其他终态的错误等于最后一条的失败。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        payload: 目标是终态的迁移载荷。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    errors = [
        item.content
        for item in turn.items
        if isinstance(item.content, ErrorContent) and item.status == ItemStatus.COMPLETED
    ]
    if payload.status == TurnStatus.COMPLETED:
        # 已经记录了Error Item的Turn不能再以`COMPLETED`结束。
        require(not errors, "存在终止错误事实的 Turn 不能成功完成")
    else:
        # 终态错误必须先以Error Item持久记录，且两者相同，防止只在状态里出现、历史里查不到的错误。
        require(
            bool(errors) and errors[-1].failure == payload.error,
            "非成功终态必须先记录一致的 Error Item",
        )


def _require_target_preconditions(turn: Turn, event: AgentEvent, target: TurnStatus) -> None:
    """检查进入非终态目标的前提；各分支的目标集合互不重叠，`CANCELLING`没有额外前提。

    - `PREPARING_CONTEXT`、`CALLING_MODEL`：用户输入已经持久接受，没有开放Item。
    - `EXECUTING_TOOLS`、`FINALIZING`：当前模型步骤的完整响应用量已记账，没有开放Item。
    - 三个等待状态：见`_require_approval_requested`、`_require_action_decided`、
      `_require_question_asked`。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。
        target: 非终态的目标状态。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    if target in {TurnStatus.PREPARING_CONTEXT, TurnStatus.CALLING_MODEL}:
        is_user_input_accepted = any(
            _is_user_message(item) and item.status == ItemStatus.COMPLETED for item in turn.items
        )
        # Turn的用户输入还没有以完成的Item持久化时不能开始调用模型。
        require(is_user_input_accepted, "模型循环开始前必须持久接受用户输入")
        # 防止开放Item跨过准备与调用阶段遗留。
        require(_has_no_open_items(turn), "存在未结算 Item")
    elif target in {TurnStatus.EXECUTING_TOOLS, TurnStatus.FINALIZING}:
        # 执行工具或收尾之前，本步骤的完整响应用量必须已经记账。
        require(turn.usage_step == turn.model_steps, "模型响应未完整结束")
        # 防止模型输出Item还没结束就开始执行工具或收尾。
        require(_has_no_open_items(turn), "存在未结算 Item")
    elif target == TurnStatus.WAITING_APPROVAL:
        _require_approval_requested(turn)
    elif target == TurnStatus.WAITING_ACTION:
        _require_action_decided(turn)
    elif target == TurnStatus.WAITING_INPUT:
        _require_question_asked(turn, event)


def _require_approval_requested(turn: Turn) -> None:
    """检查进入`WAITING_APPROVAL`的前提：第一个未结算调用的审批请求已持久记录，且是唯一开放的Item。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 防止没有要审批的调用却进入等待审批。
    require(bool(calls), "等待审批必须有未结算调用")
    approval = approval_for(turn, calls[0])
    # 审批请求必须先持久记录且仍在等待决定，界面与恢复流程才能找到它。
    require(
        approval is not None and approval.status == ItemStatus.STARTED,
        "等待审批必须先持久记录请求",
    )
    # 等待期间除这条审批请求外不能有其他开放Item，防止等待掩盖未结束的Item。
    require(
        all(item.status != ItemStatus.STARTED or item == approval for item in turn.items),
        "等待审批时存在其他未完成 Item",
    )


def _require_action_decided(turn: Turn) -> None:
    """检查进入`WAITING_ACTION`的前提：第一个未结算调用的Process审批已完成并带有决定，
    且没有开放Item。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 防止没有对应调用却进入等待Action。
    require(bool(calls), "等待Action必须有未结算调用")
    approval = _find_process_approval(turn, calls[0])
    # 只有已决定的Process审批才会产生要等待的Action结论。
    require(
        approval is not None
        and approval.status == ItemStatus.COMPLETED
        and isinstance(approval.content, ProcessApprovalRequestContent)
        and approval.content.decision is not None,
        "等待Action必须先投影唯一Action审批决定",
    )
    # 防止等待掩盖未结束的Item。
    require(_has_no_open_items(turn), "等待Action时存在未完成 Item")


def _require_question_asked(turn: Turn, event: AgentEvent) -> None:
    """检查进入`WAITING_INPUT`的前提（v19起）：第一个未结算调用是`ask_user`，它唯一的提问已完成，
    且没有开放Item。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # v19之前的事件格式没有`WAITING_INPUT`，旧版本事件不能携带这项语义。
    require(event.schema_version >= 19, "等待输入需要Agent Event v19")
    # 只有`ask_user`工具调用可以让Turn等待用户回答。
    require(bool(calls) and calls[0].tool == "ask_user", "等待输入缺少ask_user调用")
    questions = [
        item
        for item in turn.items
        if isinstance(item.content, QuestionRequestContent)
        and item.content.call_id == calls[0].call_id
    ]
    # 提问必须唯一且已持久完成，界面才能展示并收集回答。
    require(
        len(questions) == 1 and questions[0].status == ItemStatus.COMPLETED,
        "等待输入缺少完成的提问",
    )
    # 防止等待掩盖未结束的Item。
    require(_has_no_open_items(turn), "等待输入时存在未完成Item")


def _require_wait_resolved(turn: Turn, event: AgentEvent) -> None:
    """检查从等待状态回到`EXECUTING_TOOLS`的前提：等待的外部结果已经持久记录；其他来源状态不检查。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    if turn.status == TurnStatus.WAITING_INPUT:
        _require_question_answered(turn)
    elif turn.status == TurnStatus.WAITING_APPROVAL:
        _require_approval_decided(turn, event)
    elif turn.status == TurnStatus.WAITING_ACTION:
        _require_action_resolved(turn)


def _require_question_answered(turn: Turn) -> None:
    """检查离开`WAITING_INPUT`的前提：第一个未结算调用恰好有一条提问和一条回答。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 离开等待输入时必须还有等待回答的`ask_user`调用。
    require(bool(calls), "回答之后缺少当前调用")
    call_id = calls[0].call_id
    question_contents = [
        item.content
        for item in turn.items
        if isinstance(item.content, QuestionRequestContent) and item.content.call_id == call_id
    ]
    answers = [
        item.content
        for item in turn.items
        if isinstance(item.content, QuestionAnswerContent) and item.content.call_id == call_id
    ]
    # 防止回答还没持久记录、或同一调用出现多次提问或回答时就继续执行。
    require(len(question_contents) == len(answers) == 1, "等待输入没有唯一回答")


def _require_approval_decided(turn: Turn, event: AgentEvent) -> None:
    """检查离开`WAITING_APPROVAL`的前提：审批决定已持久化、不是Process审批，且事件时间早于Turn时限。

    Process审批之后必须先进入`WAITING_ACTION`等待Action结论，不能直接回到`EXECUTING_TOOLS`。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 正在归约的事件，提供`schema_version`、序号与发生时间。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 离开等待审批时必须还有等待审批的调用。
    require(bool(calls), "审批之后缺少当前调用")
    approval = approval_for(turn, calls[0])
    # 防止在决定持久化之前继续执行，崩溃恢复后无法得知决定。
    require(
        approval is not None and approval.status == ItemStatus.COMPLETED,
        "审批决定持久化前不能离开等待状态",
    )
    assert approval is not None
    # 旧Process审批之后必须进入`WAITING_ACTION`等待Action结论，不能直接回到执行。
    require(
        not isinstance(approval.content, ProcessApprovalRequestContent),
        "Process审批后必须先进入持久Action等待",
    )
    # 防止在Turn时限之后才根据审批继续执行工具。
    require(is_before_turn_deadline(turn, event.occurred_at), "Turn 时间预算已耗尽")


def _require_action_resolved(turn: Turn) -> None:
    """检查离开`WAITING_ACTION`的前提：第一个未结算调用的最后一条Action观察已是终止状态。

    终止状态即`PROCESS_RESOLVED_STATUSES`里的状态。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    calls = pending_calls(turn)
    # 离开等待Action时必须还有等待结论的调用。
    require(bool(calls), "Action终止后缺少当前调用")
    effects = _list_process_effects(turn, calls[0])
    # 防止Action结论持久化之前继续执行，崩溃恢复后无法得知结论。
    require(
        bool(effects) and effects[-1].status in PROCESS_RESOLVED_STATUSES,
        "Action终止事实持久化前不能离开等待状态",
    )


def _require_model_step_budget(turn: Turn) -> None:
    """检查进入`CALLING_MODEL`的预算前提：`model_steps`小于`max_steps`，已用Token小于`max_tokens`，
    所有工具调用都已有结果。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    # `model_steps`已达到`budget.max_steps`时不能再开始新的模型步骤。
    require(turn.model_steps < turn.budget.max_steps, "模型步骤预算耗尽")
    # 已记账的输入加输出Token（Provider报告的Token数）达到`budget.max_tokens`时不能再调用模型。
    require(turn.usage.total_tokens < turn.budget.max_tokens, "Token 预算耗尽")
    # 工具结果是下一步骤模型输入的一部分，必须先全部提交。
    require(not pending_calls(turn), "Tool Result 提交前不能开始下一模型步骤")


def _apply_model_attempt_event(turn: Turn, event: AgentEvent) -> Turn:
    """归约模型尝试的开始、用量观测与结束事件。

    模型尝试的状态：`ModelAttemptStarted`创建`running`的尝试；`ModelUsageObserved`只更新累计用量，
    状态不变；`ModelAttemptFinished`把它落到`completed`、`failed`、`cancelled`或`interrupted`之一，
    之后不再接受观测。

    开始：只能在`CALLING_MODEL`开始；尝试属于当前还没有完整响应的步骤，序号从 1 起连续，上一尝试
    已结束且以失败结束（重试只发生在失败之后），已用Token小于`max_tokens`。
    观测与结束：只能在`CALLING_MODEL`或`CANCELLING`；尝试必须已开始、仍在运行且属于当前步骤，按
    `settle_observation`算出的累计差额计入Turn用量。Turn用量是Provider报告的Token数。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        event: 携带模型尝试开始、用量观测或结束载荷的事件。

    Returns:
        更新了尝试与用量的Turn；开始事件只追加尝试，用量不变。

    Raises:
        KernelError: `invalid_event`，任一检查不满足，或`settle_observation`拒绝观测。
    """
    payload = event.payload
    # 开始：新建`running`的尝试。
    if isinstance(payload, ModelAttemptStarted):
        # 防止在调用模型以外的阶段发起模型请求。
        require(turn.status == TurnStatus.CALLING_MODEL, "模型尝试只能在调用状态开始")
        # 尝试必须属于当前步骤，且本步骤还没有记下完整响应。
        require(
            payload.step == turn.model_steps and payload.step > turn.usage_step,
            "尝试不属于当前开放步骤",
        )
        # 同一时刻只能有一个运行中的尝试，防止并发请求重复计费。
        require(all(a.status != "running" for a in turn.model_attempts), "上一尝试尚未结束")
        # 本步骤此前的尝试，按开始顺序。
        previous = [a for a in turn.model_attempts if a.step == payload.step]
        # 本步骤的尝试序号从 1 起连续，防止漏记或重复记尝试。
        require(payload.index == len(previous) + 1, "尝试序号不连续")
        # 上一尝试成功、取消或中断时不能再重试同一步骤。
        require(not previous or previous[-1].status == "failed", "只能在失败尝试后开始重试")
        # 已记账Token（Provider报告的Token数）达到`budget.max_tokens`时不能再发起请求。
        require(turn.usage.total_tokens < turn.budget.max_tokens, "模型尝试的已知 Token 预算耗尽")
        created = ModelAttempt(**payload.model_dump(exclude={"type"}), started_at=event.occurred_at)
        return turn.model_copy(update={"model_attempts": (*turn.model_attempts, created)})
    # 观测与结束：结算运行中的尝试，把累计差额加到Turn用量上。
    assert isinstance(payload, ModelUsageObserved | ModelAttemptFinished)
    # 观测与结束只能在调用模型或取消期间到达；取消期间仍允许结算已经发出的请求。
    require(
        turn.status in {TurnStatus.CALLING_MODEL, TurnStatus.CANCELLING}, "不在模型尝试结算状态"
    )
    attempt = next((a for a in turn.model_attempts if a.attempt_id == payload.attempt_id), None)
    # 防止结算从未开始的尝试。
    require(attempt is not None, "模型尝试尚未开始")
    assert attempt is not None
    # 防止已经结束的尝试再次记账。
    require(attempt.status == "running", "模型尝试已结算")
    # 防止把用量记到过去步骤的尝试上。
    require(attempt.step == turn.model_steps, "尝试不属于当前模型步骤")
    attempt, input_delta, output_delta = settle_observation(attempt, payload, event.occurred_at)
    usage = Usage(
        input_tokens=turn.usage.input_tokens + input_delta,
        output_tokens=turn.usage.output_tokens + output_delta,
    )
    return turn.model_copy(
        update={
            "usage": usage,
            "model_attempts": tuple(
                attempt if a.attempt_id == attempt.attempt_id else a for a in turn.model_attempts
            ),
        }
    )


def _record_context_inspection(turn: Turn, payload: ContextPrepared) -> Turn:
    """记录下一模型步骤的Context检查；只能在`PREPARING_CONTEXT`记录，每个模型步骤只记一份。

    Args:
        turn: 当前活跃Turn，事件已通过Thread级校验。
        payload: ContextPrepared载荷。

    Returns:
        加入检查记录的Turn。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    inspection = payload.inspection
    # Context检查记录描述下一次模型调用的输入，只能在准备阶段写入。
    require(turn.status == TurnStatus.PREPARING_CONTEXT, "Context 只能在准备阶段记录")
    # 检查记录必须属于即将开始的步骤（`model_steps + 1`）。
    require(inspection.model_step == turn.model_steps + 1, "Context 不属于下一个模型步骤")
    # 防止同一步骤有两份相互矛盾的Context检查。
    require(
        all(existing.model_step != inspection.model_step for existing in turn.context_inspections),
        "同一模型步骤只能记录一份 Context",
    )
    return turn.model_copy(update={"context_inspections": (*turn.context_inspections, inspection)})


def _record_model_history_inspection(
    thread: Thread, turn: Turn, payload: ModelHistoryPrepared
) -> Turn:
    """记录下一模型步骤的模型历史检查与新冻结的视图决定。

    只能在`PREPARING_CONTEXT`记录，每个模型步骤只记一份；检查记录与新决定必须与从Session事实重算的
    结果逐字相同，重算失败或不一致时以`invalid_event`拒绝。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        payload: ModelHistoryPrepared载荷。

    Returns:
        加入检查记录与新决定的Turn。

    Raises:
        KernelError: 任一检查不满足时抛出，错误码`invalid_event`。
    """
    inspection = payload.inspection
    # 模型历史检查记录描述下一次模型调用的输入，只能在准备阶段写入。
    require(turn.status == TurnStatus.PREPARING_CONTEXT, "模型历史只能在准备阶段记录")
    # 检查记录必须属于即将开始的步骤（`model_steps + 1`）。
    require(inspection.model_step == turn.model_steps + 1, "模型历史不属于下一个模型步骤")
    # 防止同一步骤有两份相互矛盾的模型历史检查。
    require(
        all(
            existing.model_step != inspection.model_step
            for existing in turn.model_history_inspections
        ),
        "同一模型步骤只能记录一份模型历史检查",
    )
    # 从Session事实重算本步骤的模型视图，用重算结果核对事件里的检查记录与新决定。
    try:
        prepared = prepare_model_view(
            thread,
            inspection.model_step,
            inspection.policy,
            (
                inspection.retain_recent_result_groups
                if isinstance(inspection, ModelHistoryInspectionV3)
                else None
            ),
            decisions=payload.decisions,
            # 这里只比对检查记录与新决定，视图不离开本函数。
            detached=False,
        )
    except (KernelError, ValueError):
        raise KernelError("invalid_event", "模型历史决定无法由Session事实验证") from None
    # 检查记录必须能由Session事实逐字重算，防止伪造模型实际看到的历史。
    require(prepared.inspection == inspection, "模型历史检查与Session事实不一致")
    # 新冻结的视图决定必须与重算结果相同，防止伪造工具结果的模型视图。
    require(prepared.new_decisions == payload.decisions, "Tool Result新决定与Session事实不一致")
    return turn.model_copy(
        update={
            "tool_result_view_decisions": (
                *turn.tool_result_view_decisions,
                *payload.decisions,
            ),
            "model_history_inspections": (*turn.model_history_inspections, inspection),
        }
    )
