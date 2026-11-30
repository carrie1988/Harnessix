"""内置规划控制：原子发布模型自报计划和配对结果，不授予工作区执行权限。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any
from uuid import UUID, uuid5

from pydantic import Field

from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.tool_result_protection import validate_tool_result
from harnessix.context.compaction_contracts import CompactionAnchor
from harnessix.context.tool_result_view import history_document, history_items
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import ContractModel, EffectClass, RiskLevel, ToolDescriptor
from harnessix.domain.publication import protect_json
from harnessix.models.contracts import ToolCallCompleted, ToolCallRejected
from harnessix.thread.approvals import remaining_seconds, tool_fingerprint
from harnessix.thread.models import (
    EventDraft,
    EventPayload,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    PlanContent,
    PlanStep,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStateChanged,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls

# 内置规划工具向模型广告的工具名；只有开启规划能力（`RuntimeOptions.planning_enabled`）时注册，
# `ToolCallExecutor`按此名截获调用并交给`execute_plan_update`，不经工具执行入口。
UPDATE_PLAN_TOOL = "update_plan"
# 内置规划工具的契约版本；与工具说明、Schema一起决定工具指纹，`planning_history_anchors`只认
# 这个版本的调用。
UPDATE_PLAN_VERSION = "harnessix.update-plan/v1"
# `update_plan`参数序列化为JSON（`ensure_ascii=False`）后的最大长度，单位是 UTF-8 字节；
# 工具说明里向模型声明了同一上限，超过时以`tool_invalid_arguments`拒绝并给出实际字节数。
MAX_PLAN_INPUT_BYTES = 4096
# 计划Item身份的`uuid5`名字：计划Item身份 = `uuid5(call_id, 本常量)`，同一调用重放得到同一身份，
# `planning_history_anchors`据此把最新计划对应回产生它的调用。
_PLAN_ITEM_NAMESPACE = "harnessix.plan-item/v1"
# 模型常只发单个步骤（如{"step_id": "verify", "status": "completed"}）或漏写description；
# 形状与字段错误附一份完整合法调用，说明每次都发送整份计划，而不是只发变化的步骤。
_WHOLE_PLAN_EXAMPLE = (
    "Send the whole plan (every step) on each call, not only the step that changed. Example: "
    '{"steps": [{"step_id": "reproduce", "description": "Reproduce the bug", '
    '"status": "completed"}, {"step_id": "fix", "description": "Fix the root cause", '
    '"status": "in_progress"}]}'
)
# 调用组发布时计划调用已排到末尾（plan_calls_last），其后仍有未结算调用只会是同一响应里更晚的
# 计划调用：每次调用都是整份计划，只有最后一份随准备阶段原子发布。
_SUPERSEDED_PLAN = (
    "This plan was not recorded: the same response contains a later update_plan call, and only "
    "the last one is recorded. Send update_plan once per response."
)
# 一次模型回复里的一个工具调用提案：结构完整的调用（`ToolCallCompleted`）或Provider已拒绝的
# 提案（`ToolCallRejected`）；`plan_calls_last`对这两种提案排序。
_Proposal = ToolCallCompleted | ToolCallRejected


# `update_plan`工具的参数契约：它的JSON Schema就是工具的`input_schema`，随工具说明发给模型并计入
# 工具指纹，所以本类不加文档字符串。`execute_plan_update`先按本契约解析参数，再用`PlanContent`复核
# 步骤ID唯一、至多一个`in_progress`步骤。
class UpdatePlanInput(ContractModel):
    # 整份计划的步骤，1 到 8 步；每步的`step_id`、`description`、`status`约束见`PlanStep`。
    steps: tuple[PlanStep, ...] = Field(min_length=1, max_length=8)


def planning_tool_descriptor() -> ToolDescriptor:
    """构造内置`update_plan`工具的契约。

    `runtime_configuration.builtin_tool_definitions`在开启规划能力时把它并入注册目录；
    `planning_history_anchors`用它重算工具指纹，只认与当前契约一致的计划调用。工具效果是
    `READ_ONLY`、风险低、不需要审批、不并行执行：计划只是模型自报的记录，不读写Workspace。

    Returns:
        每次调用新建的`ToolDescriptor`，内容固定；说明文字与`input_schema`决定工具指纹。
    """
    return ToolDescriptor(
        name=UPDATE_PLAN_TOOL,
        version=UPDATE_PLAN_VERSION,
        description=(
            "Record or revise a short work plan of at most 8 steps; the argument JSON is "
            "limited to 4096 UTF-8 bytes. Send the whole plan on every call. It may share a "
            "response with other tool calls, in any position; do not spend a request only to "
            "restate the plan. Step IDs are unique and at most one step is in_progress. "
            "completed is self-reported: it does not prove an edit, test or review and grants "
            "no permission."
        ),
        input_schema=UpdatePlanInput.model_json_schema(),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        requires_idempotency=False,
        requires_approval=False,
        supports_reconciliation=False,
        supports_parallel_calls=False,
    )


def _is_plan_call(proposal: _Proposal) -> bool:
    """判断一个提案是否是结构完整的`update_plan`调用。

    Args:
        proposal: 本步的一个调用提案。

    Returns:
        提案是`ToolCallCompleted`且工具名为`UPDATE_PLAN_TOOL`时为True；Provider已拒绝的提案
        即使同名也为False。
    """
    return isinstance(proposal, ToolCallCompleted) and proposal.tool == UPDATE_PLAN_TOOL


def plan_calls_last(proposals: Sequence[_Proposal], enabled: bool) -> list[_Proposal]:
    """返回持久调用组的顺序：其余调用保持模型给出的相对顺序，计划调用稳定移到其后。

    计划Item只能在整组调用结算后进入准备阶段时与其结果原子发布，而结果必须按调用顺序结算；
    因此模型可以把update_plan写在响应的任意位置，由宿主把它排到调用组末尾。计划只是自报记录，
    不读写工作区，后移不改变其他调用的输入与效果。未启用内置规划时同名工具不属于本模块，保持原序。

    `ModelSampler._commit_call_group`在提交调用组之前调用。排序使用稳定排序，计划调用之间、其余
    调用之间都保持模型给出的相对顺序（ADR 0136）。

    Args:
        proposals: 本步修复并核对后的全部提案，按模型给出的顺序排列。
        enabled: 是否开启内置规划能力（`RuntimeOptions.planning_enabled`）。

    Returns:
        新列表：`enabled`为True时计划调用移到末尾，否则与`proposals`顺序相同。
    """
    return sorted(proposals, key=_is_plan_call) if enabled else list(proposals)


def _with_step_ids(arguments: dict[str, Any]) -> dict[str, Any]:
    """为缺少`step_id`的步骤按位置补齐ID；模型常省略`step_id`，这是评测中计划被拒的主因。

    补齐规则：第 n 个步骤（从 1 开始）缺少`step_id`键时，候选ID为`"n"`；候选已被占用时反复加
    `step-`前缀（`"step-n"`、`"step-step-n"`……）直到不重复。已给出的ID不改动；`step_id`键存在但值
    不是字符串的步骤不补齐，留给契约校验拒绝。回放时同一参数补出同一结果，压缩固定计划仍能识别。

    Args:
        arguments: 模型给出的`update_plan`参数原样字典。

    Returns:
        `steps`不是列表或含非字典元素时原样返回`arguments`；否则返回替换了`steps`的新字典，
        不修改入参。
    """
    steps = arguments.get("steps")
    if not isinstance(steps, list) or not all(isinstance(step, dict) for step in steps):
        return arguments
    taken = {step["step_id"] for step in steps if isinstance(step.get("step_id"), str)}
    filled = []
    for index, step in enumerate(steps, start=1):
        if "step_id" not in step:
            candidate = str(index)
            while candidate in taken:
                candidate = f"step-{candidate}"
            taken.add(candidate)
            step = {"step_id": candidate, **step}
        filled.append(step)
    return {**arguments, "steps": filled}


def _plan_rule_violation(arguments: dict[str, Any], body: bytes) -> str:
    """生成给模型的英文失败说明，指出参数违反的第一条具体规则，模型据此修正而不是原样重发。

    按以下顺序取第一条成立的规则：参数超过`MAX_PLAN_INPUT_BYTES`；`steps`不是列表（附完整
    合法调用示例）；步骤数不在 1 到 8 之间；`step_id`重复；多于一个`in_progress`步骤。都不成立时
    说明步骤字段的要求并附示例（常见于只发单个步骤或漏写`description`）。说明不回显参数值。

    Args:
        arguments: 已补齐`step_id`的参数字典。
        body: `arguments`序列化后的 UTF-8 字节，用于比较字节上限。

    Returns:
        一段英文说明，作为失败结果的`message`发给模型。
    """
    if len(body) > MAX_PLAN_INPUT_BYTES:
        return (
            f"The argument JSON is {len(body)} bytes; the limit is {MAX_PLAN_INPUT_BYTES} bytes. "
            "Shorten the step descriptions."
        )
    steps = arguments.get("steps")
    if not isinstance(steps, list):
        return (
            'Arguments must be {"steps": [{"step_id", "description", "status"}, ...]}. '
            + _WHOLE_PLAN_EXAMPLE
        )
    if not 1 <= len(steps) <= 8:
        return f"A plan needs 1 to 8 steps; this one has {len(steps)}."
    ids = [step.get("step_id") for step in steps if isinstance(step, dict)]
    if len(set(ids)) != len(ids):
        return "step_id values repeat; give every step a different step_id."
    active = sum(isinstance(step, dict) and step.get("status") == "in_progress" for step in steps)
    if active > 1:
        return f"At most one step may be in_progress; this plan has {active}."
    return (
        "Each step takes only step_id, description (non-empty) and status "
        "(pending, in_progress or completed). " + _WHOLE_PLAN_EXAMPLE
    )


def _decode_plan(call: ToolCallContent) -> tuple[UpdatePlanInput | None, str]:
    """把`update_plan`调用的参数解析为计划，失败时给出发给模型的具体原因。

    流程：
    1. 按位置补齐缺少的`step_id`（`_with_step_ids`）；
    2. 序列化为JSON；无法序列化（含NaN、非JSON类型）时失败；
    3. 序列化结果超过`MAX_PLAN_INPUT_BYTES`时失败；
    4. 按`UpdatePlanInput`解析，并用`PlanContent`复核步骤ID唯一、至多一个`in_progress`步骤；
       任一不符时失败，原因由`_plan_rule_violation`给出；
    5. `step_id`或`description`含NUL字符时失败。

    Args:
        call: 已持久化的`update_plan`调用；不修改它。

    Returns:
        成功时为`(解析结果, "")`；失败时为`(None, 英文失败说明)`。本函数不抛出异常。
    """
    arguments = _with_step_ids(call.arguments)
    try:
        body = json.dumps(arguments, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError):
        return None, 'Arguments must be a JSON object {"steps": [...]}.'
    if len(body) > MAX_PLAN_INPUT_BYTES:
        return None, _plan_rule_violation(arguments, body)
    try:
        parsed = UpdatePlanInput.model_validate_json(body)
        # 复用领域校验；客户端不能提供计划身份或绕过版本链。
        PlanContent(steps=parsed.steps)
    except (TypeError, ValueError, UnicodeError):
        return None, _plan_rule_violation(arguments, body)
    if any("\x00" in step.step_id + step.description for step in parsed.steps):
        return None, "step_id and description must not contain NUL characters."
    return parsed, ""


def _require_active_call(turn: Turn, call: ToolCallContent, cancel: CancelToken) -> None:
    """核对计划调用此刻仍可结算：未取消、仍待结算、Turn期限与Token预算都未耗尽。

    Args:
        turn: 调用方在Thread锁内读取的当前Turn。
        call: 要结算的`update_plan`调用。
        cancel: 本Turn的取消令牌。

    Raises:
        TurnCancelled: 令牌已被置位，或Turn处于`cancelling`、`cancelled`。
        KernelError: `tool_call_not_pending`，Turn不在`executing_tools`或调用不在待结算调用中；
            `time_budget_exceeded`，Turn期限已过；`budget_exceeded`，Turn累计用量（Provider
            报告的Token数）已达到`Budget.max_tokens`。
    """
    cancel.checkpoint()
    if turn.status in {TurnStatus.CANCELLING, TurnStatus.CANCELLED}:
        raise TurnCancelled
    if turn.status != TurnStatus.EXECUTING_TOOLS or call not in pending_calls(turn):
        raise KernelError("tool_call_not_pending", "计划调用不属于当前待结算工具组")
    if remaining_seconds(turn) <= 0:
        raise KernelError("time_budget_exceeded", "原Turn期限已到，不发布计划")
    if turn.usage.total_tokens >= turn.budget.max_tokens:
        raise KernelError("budget_exceeded", "原Turn Token已耗尽，不发布计划")


def _latest_plan_id(thread: Thread) -> UUID | None:
    """找到Thread中最新一份已完成计划Item的身份，新计划以它作为`supersedes`形成线性链。

    Args:
        thread: 当前Thread投影；从最后一个Turn的最后一个Item向前查找。

    Returns:
        最新的`completed`状态`PlanContent` Item的身份；Thread里还没有计划时为None。
    """
    return next(
        (
            item.item_id
            for turn in reversed(thread.turns)
            for item in reversed(turn.items)
            if item.status == ItemStatus.COMPLETED and isinstance(item.content, PlanContent)
        ),
        None,
    )


def _completed_item(item_id: UUID, content: ToolResultContent | PlanContent) -> list[EventPayload]:
    """生成一个Item从开始到完成的两个事件载荷。

    Args:
        item_id: Item身份；由调用身份派生，重放得到同一身份。
        content: 计划调用的结果或计划内容。

    Returns:
        `[ItemStarted, ItemFinished(status=completed)]`，两者携带同一内容。
    """
    return [
        ItemStarted(item_id=item_id, content=content),
        ItemFinished(item_id=item_id, content=content, status=ItemStatus.COMPLETED),
    ]


async def execute_plan_update(
    services: KernelServices,
    thread_id: UUID,
    turn_id: UUID,
    call: ToolCallContent,
    cancel: CancelToken,
) -> None:
    """同一事务结算`update_plan`调用、进入准备阶段并追加计划；失败反馈不产生计划。

    整个过程持有Thread锁：读取最新Turn→确认调用仍待结算→构造结果（与计划）→公开保护检查→
    再次确认调用仍待结算、未取消、未超时→一次追加。保护检查可能耗时，所以检查之后还要复核。

    流程：
    1. 在锁外解析参数（`_decode_plan`），解析不涉及Session；
    2. 取Thread锁，读取Thread与Turn，`_require_active_call`核对；不通过时抛错，不写事件；
    3. 构造结果：参数无效，或同一响应里还有更晚的计划调用（本调用之后仍有待结算调用）时，结果为
       `tool_invalid_arguments`失败，说明分别是规则违反原因与`_SUPERSEDED_PLAN`；否则结果为成功，
       输出计划Item身份、步骤数与`self_reported: true`；
    4. 按输出上限校验结果；成功时再追加`preparing_context`状态迁移与计划Item（`supersedes`指向
       Thread中最新一份计划），计划JSON超过`max_output_chars`时抛出`tool_output_too_large`；
    5. 对整批载荷做公开保护检查，经过`runtime.before_plan_update_commit`故障注入点后再次
       `_require_active_call`（覆盖保护检查期间发生的取消与期限到达）；
    6. 以`expected_sequence`做CAS一次追加全部事件，释放锁后经过`runtime.after_plan_update_commit`。
    任何一步失败都不写入本函数的任何事件，Turn状态不变，调用仍待结算。

    Args:
        services: 内核共用依赖（Session、Thread锁、公开保护、故障注入点）。
        thread_id: 目标Thread。
        turn_id: 当前Turn。
        call: 已持久化、尚无结果的`update_plan`调用。
        cancel: 取消令牌。

    Raises:
        TurnCancelled: 令牌已取消或Turn正在取消；不写入任何事件。
        KernelError: 调用已不在待结算工具组（`tool_call_not_pending`）、Turn期限或Token已耗尽、
            计划或结果超过输出上限，或公开保护拒绝；不写入任何事件。
    """
    parsed, violation = _decode_plan(call)
    # 锁内读取与核对：持锁期间本Runtime的其他命令不能改写这个Thread。
    async with services.thread_lock(thread_id):
        thread = await services.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        _require_active_call(turn, call, cancel)
        plan_id = uuid5(call.call_id, _PLAN_ITEM_NAMESPACE)
        # 本调用之外仍待结算的调用数；计划调用已排在调用组末尾，非0说明同一响应里有更晚的计划调用。
        others = len(pending_calls(turn)) - 1
        if parsed is None or others:
            result = ToolResultContent(
                call_id=call.call_id,
                outcome="failed",
                error=AgentFailure(
                    code="tool_invalid_arguments", message=violation or _SUPERSEDED_PLAN
                ),
            )
        else:
            result = ToolResultContent(
                call_id=call.call_id,
                outcome="succeeded",
                output={
                    "plan_item_id": str(plan_id),
                    "step_count": len(parsed.steps),
                    "self_reported": True,
                },
            )
        # 结果与计划都按单个工具结果的上限（Unicode 字符数）校验。
        checked = validate_tool_result(result, call, turn.budget.max_output_chars)
        payloads = _completed_item(uuid5(call.call_id, "harnessix.plan-result/v1"), checked)
        if checked.outcome == "succeeded":
            assert parsed is not None
            plan = PlanContent(steps=parsed.steps, supersedes=_latest_plan_id(thread))
            if len(plan.model_dump_json()) > turn.budget.max_output_chars:
                raise KernelError("tool_output_too_large", "计划输出超过当前 Kernel 上限")
            payloads.extend(
                [
                    TurnStateChanged(status=TurnStatus.PREPARING_CONTEXT),
                    *_completed_item(plan_id, plan),
                ]
            )
        # 扫描实际发布批次，包括失败结果；保护后仍须在原锁内复核取消和期限。
        await protect_json(
            services.public_output_protection,
            [payload.model_dump(mode="json") for payload in payloads],
            cancel,
        )
        services.fault("runtime.before_plan_update_commit")
        _require_active_call(turn, call, cancel)
        await services.store.append(
            thread_id,
            [EventDraft(turn_id=turn_id, payload=payload) for payload in payloads],
            expected_sequence=thread.sequence,
        )
    services.fault("runtime.after_plan_update_commit")


def planning_history_anchors(thread: Thread) -> tuple[CompactionAnchor, ...]:
    """找出压缩时必须保留的最新计划调用，作为压缩规划的固定锚点。

    只固定与最新原生计划同身份的工具组；人工旧Plan不改变历史压缩。

    流程：
    1. 找到Thread中最新一份已完成计划；没有时返回空元组；
    2. 在模型历史中从后向前查找满足全部条件的`update_plan`调用：工具版本与工具指纹等于当前
       `planning_tool_descriptor`；由调用身份派生的计划Item身份等于最新计划；重新解析的步骤与
       最新计划相同；对应结果是成功且输出与`execute_plan_update`写出的内容逐字段相同；
    3. 找到时返回该调用Item的锚点（身份与模型历史文档的SHA-256），否则返回空元组。工具说明
       变化使指纹变化后，旧会话在模型再次更新计划之前不再固定旧的计划调用组（ADR 0136）。

    `model_history_runtime`在规划压缩时调用；压缩保留锚点所在的完整调用组。

    Args:
        thread: 当前Thread投影。

    Returns:
        至多一个`CompactionAnchor`的元组；没有可固定的计划调用时为空元组。
    """
    plan_id = _latest_plan_id(thread)
    if plan_id is None:
        return ()
    latest_plan = next(
        item.content
        for turn in thread.turns
        for item in turn.items
        if item.item_id == plan_id and isinstance(item.content, PlanContent)
    )
    history = history_items(thread)
    results = {
        item.content.call_id: item.content
        for item in history
        if isinstance(item.content, ToolResultContent)
    }
    descriptor = planning_tool_descriptor()
    for item in reversed(history):
        call = item.content
        if not isinstance(call, ToolCallContent) or call.tool != UPDATE_PLAN_TOOL:
            continue
        result = results.get(call.call_id)
        parsed, _ = _decode_plan(call)
        if (
            call.tool_version == UPDATE_PLAN_VERSION
            and call.tool_fingerprint == tool_fingerprint(descriptor)
            and plan_id == uuid5(call.call_id, _PLAN_ITEM_NAMESPACE)
            and parsed is not None
            and parsed.steps == latest_plan.steps
            and result is not None
            and result.outcome == "succeeded"
            and isinstance(result.output, dict)
            and result.output
            == {
                "plan_item_id": str(plan_id),
                "step_count": len(parsed.steps),
                "self_reported": True,
            }
        ):
            return (
                CompactionAnchor(
                    item_id=item.item_id,
                    source_sha256=hashlib.sha256(history_document(item).encode()).hexdigest(),
                ),
            )
    return ()
