"""历史整组Patch效果的事件校验。

受管副本Patch的专用端口已删除，现行产品不再产生`patch_batch`效果；Session历史里已有的这类
Tool Result在归约时仍按原规则校验（见`item_reducer`），本模块只保留这一校验。
"""

from __future__ import annotations

import json

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalOutcome
from harnessix.patches.batch_bridge_contracts import ManagedPatchBatchOutput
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


def validate_effect(
    thread: Thread, turn: Turn, call: ToolCallContent, content: ToolResultContent
) -> None:
    """校验历史整组Patch结果：效果证据、完整批准、终止运行、结论与公开摘要彼此一致。

    Raises:
        KernelError: `invalid_event`，任一处不一致或私有效果、公开输出不符合合同。
    """
    from harnessix.thread.reducer import require

    effect = content.patch_batch
    assert effect is not None
    try:
        effect = PatchBatchEffect.model_validate_json(effect.model_dump_json())
    except ValidationError:
        raise KernelError("invalid_event", "整组私有效果契约损坏") from None
    require(content.patch is None, "整组证据不能混入单文件效果")
    item = approval_for(turn, call)
    require(
        item is not None
        and item.status == ItemStatus.COMPLETED
        and isinstance(item.content, PatchBatchApprovalRequestContent)
        and item.content.decision is not None
        and approval_matches(thread, turn, call, item.content),
        "整组效果缺少当前调用的完整持久批准",
    )
    assert item is not None and isinstance(item.content, PatchBatchApprovalRequestContent)
    request = item.content
    plan, backend = request.plan, request.plan.backend
    require(
        (effect.workspace_id, effect.batch_id, effect.request_id, effect.approval_fingerprint)
        == (backend.workspace_id, backend.batch_id, backend.request_id, plan.approval_fingerprint),
        "整组效果与调用计划错绑",
    )
    require(
        effect.origin == "recovery" or turn.status == TurnStatus.EXECUTING_TOOLS,
        "执行效果只能在执行状态发布",
    )
    execution = effect.execution
    if execution is not None:
        require(
            execution.run.phase == "finished"
            and execution.run.workspace_id == backend.workspace_id
            and execution.run.batch_id == backend.batch_id
            and execution.run.approval_fingerprint == backend.approval_fingerprint
            and tuple(m.plan_id for m in execution.members)
            == tuple(m.plan_id for m in backend.members),
            "整组运行或有序成员与完整批准不一致",
        )
        require(
            request.decision is not None and request.decision.outcome == ApprovalOutcome.APPROVED,
            "未批准组不能带执行事实",
        )
        if effect.origin == "execution":
            require(
                execution.run.stop_reason != "interrupted"
                and all(
                    m.state in {"pending", "approved", "started", "applied", "failed", "uncertain"}
                    for m in execution.members
                ),
                "执行不能伪造恢复观察",
            )
    aggregate = execution.effect if execution else "not_applied"
    expected = (
        "succeeded" if aggregate == "applied" else "unknown" if aggregate == "unknown" else "failed"
    )
    require(content.outcome == expected, "整组结果与私有效果不一致")
    if content.output is not None:
        try:
            output = ManagedPatchBatchOutput.model_validate_json(
                json.dumps(content.output, allow_nan=False)
            )
        except (ValidationError, ValueError, TypeError):
            raise KernelError("invalid_event", "整组公开输出不符合契约") from None
        require(
            output.effect == aggregate
            and output.phase == (execution.run.phase if execution else "not_started")
            and output.stop_reason == (execution.run.stop_reason if execution else None)
            and len(output.files) == len(backend.members),
            "整组公开摘要与私有证据不一致",
        )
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
