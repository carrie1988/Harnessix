"""Agent Event各历史版本的语义边界：旧`schema_version`的事件不得携带之后才引入的语义。

`EventDraft`的校验器调用`validate_event_boundary`；新增事件版本时在这里补上新语义所需的最低版本。
序列化时去掉新字段的规则在`EventDraft.serialize_event`。

不负责：Reducer里按版本区分的归约规则（`turn_reducer`、`item_reducer`）。
"""

from __future__ import annotations

from harnessix.context.compaction_ledger_contracts import CompactionEvent
from harnessix.context.contracts import (
    ContextInspectionV2,
    ContextInspectionV3,
    ContextPrepared,
)
from harnessix.context.tool_result_contracts import (
    ModelHistoryInspectionV2,
    ModelHistoryInspectionV3,
)
from harnessix.domain.usage import (
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
)
from harnessix.thread.models import (
    ApprovalRequestContent,
    CompactionContent,
    CompactionWindowActivated,
    ErrorContent,
    EventDraft,
    ItemFinished,
    ItemStarted,
    ModelHistoryPrepared,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    PlanContent,
    ProcessActionStateContent,
    ProcessApprovalRequestContent,
    QuestionAnswerContent,
    QuestionRequestContent,
    ThreadArchived,
    ThreadForked,
    ThreadForkSnapshotV2,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    TurnStarted,
    TurnStateChanged,
    TurnStatus,
)


def validate_event_boundary(event: EventDraft) -> None:
    """拒绝把新语义伪装成旧版本事件。

    Raises:
        ValueError: schema_version低于事件所携带语义需要的版本；在`EventDraft`校验中表现为
            pydantic.ValidationError。
    """

    if (
        event.schema_version < 22
        and isinstance(event.payload, ModelHistoryPrepared)
        and isinstance(event.payload.inspection, ModelHistoryInspectionV3)
    ):
        raise ValueError("工作集模型视图需要Agent Event v22")
    if event.schema_version < 21 and (
        (
            isinstance(event.payload, ItemStarted | ItemFinished)
            and isinstance(event.payload.content, ToolCallRejectionContent)
        )
        or (
            isinstance(event.payload, TurnStateChanged) and event.payload.reason == "tool_rejection"
        )
        or (
            isinstance(event.payload, ThreadForked)
            and isinstance(event.payload.snapshot, ThreadForkSnapshotV2)
        )
    ):
        raise ValueError("工具拒绝事实及重入需要Agent Event v21")
    _validate_v20_to_v18(event)
    _validate_v17_to_v15(event)
    _validate_v14_to_v9(event)
    _validate_v8_to_v4(event)
    _validate_v3_to_v1(event)


def _validate_v20_to_v18(event: EventDraft) -> None:
    """Trusted Action投影（v20）、持久提问与交互状态（v19）、延迟驱动Turn（v18）。"""
    if event.schema_version < 20 and isinstance(event.payload, ItemStarted | ItemFinished):
        content = event.payload.content
        if isinstance(content, TrustedActionApprovalRequestContent) or (
            isinstance(content, ToolResultContent) and content.trusted_action is not None
        ):
            raise ValueError("Trusted Action投影需要Agent Event v20")
    if event.schema_version < 19 and isinstance(event.payload, ItemStarted | ItemFinished):
        if isinstance(event.payload.content, QuestionRequestContent | QuestionAnswerContent):
            raise ValueError("持久提问需要Agent Event v19")
    if (
        event.schema_version < 19
        and isinstance(event.payload, TurnStateChanged)
        and (event.payload.reason != "normal" or event.payload.status == TurnStatus.WAITING_INPUT)
    ):
        raise ValueError("交互状态需要Agent Event v19")
    if (
        event.schema_version < 18
        and isinstance(event.payload, TurnStarted)
        and event.payload.execution_mode != "immediate"
    ):
        raise ValueError("延迟驱动Turn需要Agent Event v18")


def _validate_v17_to_v15(event: EventDraft) -> None:
    """Turn重试来源（v17）、Fork与归档事件（v16）、活动Compaction窗口（v15）。"""
    if (
        event.schema_version < 17
        and isinstance(event.payload, TurnStarted)
        and event.payload.retry_of_turn_id is not None
    ):
        raise ValueError("Turn Retry来源需要Agent Event v17")
    if event.schema_version < 16 and isinstance(event.payload, ThreadForked | ThreadArchived):
        raise ValueError("Thread生命周期事件需要Agent Event v16")
    if event.schema_version < 15 and (
        isinstance(event.payload, CompactionWindowActivated)
        or (
            isinstance(event.payload, ModelHistoryPrepared)
            and isinstance(event.payload.inspection, ModelHistoryInspectionV2)
        )
    ):
        raise ValueError("活动Compaction窗口需要Agent Event v15")


def _validate_v14_to_v9(event: EventDraft) -> None:
    """Compaction账本（v14）、模型历史检查（v13）、Context检查（v10–v12）、Process Action（v9）。"""
    if event.schema_version < 14 and isinstance(event.payload, CompactionEvent):
        raise ValueError("摘要尝试账本需要Agent Event v14")
    if event.schema_version < 13 and isinstance(event.payload, ModelHistoryPrepared):
        raise ValueError("Tool Result模型历史检查需要Agent Event v13")
    if (
        event.schema_version < 12
        and isinstance(event.payload, ContextPrepared)
        and isinstance(event.payload.inspection, ContextInspectionV3)
    ):
        raise ValueError("Context 多来源一致性快照需要 Agent Event v12")
    if (
        event.schema_version < 11
        and isinstance(event.payload, ContextPrepared)
        and isinstance(event.payload.inspection, ContextInspectionV2)
    ):
        raise ValueError("Context Source 快照需要 Agent Event v11")
    if event.schema_version < 10 and isinstance(event.payload, ContextPrepared):
        raise ValueError("Context 检查记录需要 Agent Event v10")
    if event.schema_version < 9:
        if (
            isinstance(event.payload, TurnStateChanged)
            and event.payload.status == TurnStatus.WAITING_ACTION
        ):
            raise ValueError("Process Action等待状态需要Agent Event v9")
        if isinstance(event.payload, ItemStarted | ItemFinished):
            content = event.payload.content
            if isinstance(content, ProcessApprovalRequestContent | ProcessActionStateContent) or (
                isinstance(content, ToolResultContent) and content.process is not None
            ):
                raise ValueError("Process Action投影需要Agent Event v9")


def _validate_v8_to_v4(event: EventDraft) -> None:
    """差异归档引用（v8）、整组与单文件Patch审批（v7、v6）、计费元数据（v5）、模型尝试账本（v4）。"""
    if event.schema_version < 8 and isinstance(event.payload, ItemStarted | ItemFinished):
        content = event.payload.content
        if isinstance(content, ToolResultContent | PatchBatchApprovalRequestContent):
            if content.diff_artifact is not None:
                raise ValueError("差异归档引用需要 Agent Event v8")
    if event.schema_version < 7 and isinstance(event.payload, ItemStarted | ItemFinished):
        content = event.payload.content
        if isinstance(content, PatchBatchApprovalRequestContent) or (
            isinstance(content, ToolResultContent) and content.patch_batch is not None
        ):
            raise ValueError("整组审批与效果需要 Agent Event v7")
    if event.schema_version < 6 and isinstance(event.payload, ItemStarted | ItemFinished):
        content = event.payload.content
        if isinstance(content, PatchApprovalRequestContent) or (
            isinstance(content, ToolResultContent) and content.patch is not None
        ):
            raise ValueError("写审批和效果证据需要 Agent Event v6")
    if (
        event.schema_version < 5
        and isinstance(event.payload, ModelUsageObserved)
        and event.payload.billing is not None
    ):
        raise ValueError("响应计费元数据需要 Agent Event v5")
    if event.schema_version < 4 and isinstance(
        event.payload, ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished
    ):
        raise ValueError("模型尝试和用量观测需要 Agent Event v4")


def _validate_v3_to_v1(event: EventDraft) -> None:
    """Plan、Compaction与Error Item（v3），以及审批契约与审批等待状态（v2）。"""
    if event.schema_version < 3 and isinstance(event.payload, ItemStarted | ItemFinished):
        if isinstance(event.payload.content, PlanContent | CompactionContent | ErrorContent):
            raise ValueError("Plan/Compaction/Error Item 需要 Agent Event v3")
    if event.schema_version != 1:
        return
    payload = event.payload
    if isinstance(payload, TurnStateChanged) and payload.status == TurnStatus.WAITING_APPROVAL:
        raise ValueError("审批状态需要 Agent Event v2")
    if isinstance(payload, ItemStarted | ItemFinished):
        content = payload.content
        if isinstance(content, ApprovalRequestContent) or (
            isinstance(content, ToolCallContent)
            and (content.requires_approval or content.tool_fingerprint is not None)
        ):
            raise ValueError("审批契约需要 Agent Event v2")
