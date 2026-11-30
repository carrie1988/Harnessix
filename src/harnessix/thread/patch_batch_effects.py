"""历史整组Patch效果的事件校验。

受管副本Patch的专用端口已删除，现行产品不再产生`patch_batch`效果；Session历史里已有的这类
Tool Result在归约时仍按原规则校验（见`item_reducer`），本模块只保留这一校验。
"""

from __future__ import annotations

import json

from pydantic import JsonValue, ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalOutcome
from harnessix.patches.batch_approval_contracts import ManagedPatchBatchPlan
from harnessix.patches.batch_bridge_contracts import ManagedPatchBatchOutput
from harnessix.patches.batch_run_contracts import BatchExecutionResult
from harnessix.thread.approvals import approval_for, approval_matches
from harnessix.thread.models import (
    ItemStatus,
    PatchBatchApprovalRequestContent,
    PatchBatchEffect,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer_support import require

# 以`execution`来源发布的效果里，成员可以处于的`PatchState`。其余状态（`rejected`与恢复观察的
# `observed_before`、`observed_after`、`diverged`、`missing`、`unavailable`）不能出现在执行路径上。
_EXECUTION_MEMBER_STATES = frozenset(
    {"pending", "approved", "started", "applied", "failed", "uncertain"}
)


def validate_effect(
    thread: Thread, turn: Turn, call: ToolCallContent, content: ToolResultContent
) -> None:
    """校验历史整组Patch结果：效果证据、完整批准、终止运行、结论与公开摘要彼此一致。

    依次检查：
    1. 私有效果仍符合合同，且结果不同时带单文件效果。
    2. 当前调用有已完成、已决定且仍与调用匹配的整组审批；效果的Workspace、批次、请求与审批指纹都
       与审批计划相同。
    3. 不是恢复路径时，效果只能在`EXECUTING_TOOLS`发布。
    4. 带运行事实时，运行已结束、属于同一批次与审批，成员顺序与计划相同，且审批是批准；执行路径
       不能带恢复观察（见`_require_execution_matches`）。
    5. 结果结论由汇总效果决定：`applied`对应`succeeded`，`unknown`对应`unknown`，其余对应`failed`；
       没有运行事实时汇总效果按`not_applied`计。
    6. 有公开输出时，它与私有证据一致（见`_require_public_output_matches`）。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。
        content: 带整组效果证据的Tool Result内容。

    Raises:
        KernelError: `invalid_event`，任一处不一致或私有效果、公开输出不符合合同。
    """
    # 1. 私有效果按合同重新校验；整组结果不能同时带单文件效果。
    effect = _copy_effect(content)
    # 防止同一结果同时声明整组与单文件两种效果，使结论无法确定由哪份证据决定。
    require(content.patch is None, "整组证据不能混入单文件效果")
    # 2. 找到已决定且仍匹配的整组审批，效果身份必须与审批计划相同。
    request = _require_batch_approval(thread, turn, call)
    plan, backend = request.plan, request.plan.backend
    # 防止把另一个批次或另一个审批的效果挪到这个调用上。
    require(
        (effect.workspace_id, effect.batch_id, effect.request_id, effect.approval_fingerprint)
        == (backend.workspace_id, backend.batch_id, backend.request_id, plan.approval_fingerprint),
        "整组效果与调用计划错绑",
    )
    # 3. 执行路径的效果只能在执行工具阶段产生；恢复路径的效果不受此限制。
    require(
        effect.origin == "recovery" or turn.status == TurnStatus.EXECUTING_TOOLS,
        "执行效果只能在执行状态发布",
    )
    # 4. 带运行事实时核对运行属于这次批准的批次。
    execution = effect.execution
    if execution is not None:
        _require_execution_matches(effect, execution, request)
    # 5. 汇总效果（`BatchEffect`）决定结论；没有运行事实表示整组没有开始运行，按`not_applied`计。
    aggregate = execution.effect if execution else "not_applied"
    # 防止把部分应用或未应用的整组记成成功，或把效果未知的整组记成确定的结论。
    require(content.outcome == _outcome_for_aggregate(aggregate), "整组结果与私有效果不一致")
    # 6. 公开输出（发给模型的结果正文）必须与私有证据一致。
    if content.output is not None:
        _require_public_output_matches(content.output, aggregate, execution, backend)


def _copy_effect(content: ToolResultContent) -> PatchBatchEffect:
    """按合同重新校验并复制结果里的整组私有效果。

    Args:
        content: 带整组效果证据的Tool Result内容。

    Returns:
        重新校验后的整组效果副本。

    Raises:
        KernelError: `invalid_event`，私有效果不再符合合同。
    """
    effect = content.patch_batch
    assert effect is not None
    try:
        return PatchBatchEffect.model_validate_json(effect.model_dump_json())
    except ValidationError:
        raise KernelError("invalid_event", "整组私有效果契约损坏") from None


def _require_batch_approval(
    thread: Thread, turn: Turn, call: ToolCallContent
) -> PatchBatchApprovalRequestContent:
    """返回当前调用已完成、已决定且仍与调用匹配的整组审批请求。

    Args:
        thread: 归约到上一条事件的Thread。
        turn: 当前活跃Turn，事件已通过Thread级校验。
        call: 当前第一个未结算的工具调用。

    Returns:
        整组审批请求内容。

    Raises:
        KernelError: `invalid_event`，没有这样的审批。
    """
    item = approval_for(turn, call)
    # 防止没有整组审批、审批还没决定或审批指纹已不匹配当前调用时发布整组效果。
    require(
        item is not None
        and item.status == ItemStatus.COMPLETED
        and isinstance(item.content, PatchBatchApprovalRequestContent)
        and item.content.decision is not None
        and approval_matches(thread, turn, call, item.content),
        "整组效果缺少当前调用的完整持久批准",
    )
    assert item is not None and isinstance(item.content, PatchBatchApprovalRequestContent)
    return item.content


def _require_execution_matches(
    effect: PatchBatchEffect,
    execution: BatchExecutionResult,
    request: PatchBatchApprovalRequestContent,
) -> None:
    """运行事实必须属于这次批准的批次：运行已结束，Workspace、批次与审批指纹相同，成员顺序与计划
    相同，审批结论是批准；执行路径发布的运行没有被中断，成员也不处于恢复观察才有的状态。

    Args:
        effect: 整组效果证据。
        execution: 效果里的运行事实。
        request: 整组审批请求内容。

    Raises:
        KernelError: `invalid_event`，任一项不一致。
    """
    backend = request.plan.backend
    run = execution.run
    # 防止未结束的运行、别的批次或别的审批的运行，以及成员顺序与计划不同的运行被当作本次执行。
    require(
        run.phase == "finished"
        and run.workspace_id == backend.workspace_id
        and run.batch_id == backend.batch_id
        and run.approval_fingerprint == backend.approval_fingerprint
        and tuple(m.plan_id for m in execution.members)
        == tuple(m.plan_id for m in backend.members),
        "整组运行或有序成员与完整批准不一致",
    )
    # 被拒绝的整组不应有任何运行事实。
    require(
        request.decision is not None and request.decision.outcome == ApprovalOutcome.APPROVED,
        "未批准组不能带执行事实",
    )
    if effect.origin == "execution":
        # 执行路径不能报告被中断的运行或恢复观察才有的成员状态，这些只能来自恢复路径。
        require(
            run.stop_reason != "interrupted"
            and all(m.state in _EXECUTION_MEMBER_STATES for m in execution.members),
            "执行不能伪造恢复观察",
        )


def _outcome_for_aggregate(aggregate: str) -> str:
    """汇总效果对应的结果结论：`applied`为`succeeded`，`unknown`为`unknown`，其余为`failed`。

    Args:
        aggregate: 汇总效果，取`BatchEffect`的值：`not_applied`、`applied`、`partial`或`unknown`。

    Returns:
        `applied`返回`succeeded`；`unknown`返回`unknown`；`not_applied`与`partial`返回`failed`。
    """
    if aggregate == "applied":
        return "succeeded"
    if aggregate == "unknown":
        return "unknown"
    return "failed"


def _require_public_output_matches(
    output_value: JsonValue,
    aggregate: str,
    execution: BatchExecutionResult | None,
    backend: ManagedPatchBatchPlan,
) -> None:
    """公开输出必须符合合同，且汇总效果、阶段、停止原因与逐个文件都与私有证据一致。

    没有运行事实时，阶段按`not_started`、停止原因按None、每个文件的状态按`pending`比较。

    Args:
        output_value: 结果的公开输出（JSON值），应符合`ManagedPatchBatchOutput`。
        aggregate: 汇总效果，取`BatchEffect`的值。
        execution: 运行事实；None表示没有运行。
        backend: 审批计划里的整组计划。

    Raises:
        KernelError: `invalid_event`，输出不符合合同或与私有证据不一致。
    """
    # 公开输出是任意JSON值，先按公开输出合同解析；不符合合同时拒绝。
    try:
        output = ManagedPatchBatchOutput.model_validate_json(
            json.dumps(output_value, allow_nan=False)
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("invalid_event", "整组公开输出不符合契约") from None
    # 汇总效果、阶段、停止原因与文件数必须与私有证据一致，防止公开摘要与实际效果不符。
    require(
        output.effect == aggregate
        and output.phase == (execution.run.phase if execution else "not_started")
        and output.stop_reason == (execution.run.stop_reason if execution else None)
        and len(output.files) == len(backend.members),
        "整组公开摘要与私有证据不一致",
    )
    # 逐个文件核对路径、前后内容摘要与状态；成员数与清单文件数相等由计划合同保证。
    for index, (file, manifest) in enumerate(
        zip(output.files, backend.manifest.files, strict=True)
    ):
        require(
            (file.path, file.before_sha256, file.after_sha256, file.state)
            == (
                manifest.path,
                manifest.before_sha256,
                manifest.after_sha256,
                execution.members[index].state if execution else "pending",
            ),
            "整组公开成员与完整计划不一致",
        )
