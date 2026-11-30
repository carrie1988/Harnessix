"""Agent Event各历史版本的语义边界：旧`schema_version`的事件不得携带之后才引入的语义。

`EventDraft`的校验器调用`validate_event_boundary`；新增事件版本时在`_FEATURE_RULES`里补上新语义所需的
最低版本。`EventDraft.serialize_event`导出旧版本事件时按`PAYLOAD_FIELDS_BY_VERSION`与
`drop_failure_categories`去掉该版本之后才新增的字段。

旧事件的读取与导出是对称的：
- 读取：旧事件没有的字段由合同默认值补上（`TurnStateChanged.reason`为`normal`，
  `TurnStarted.execution_mode`为`immediate`，`retry_of_turn_id`与`ModelUsageObserved.billing`为
  None，v1的Tool Call的`requires_approval`为False、`tool_fingerprint`为None）；没有`category`的
  失败由`AgentFailure`的校验器按错误码补出分类。
- 校验：补上的默认值不算用到新语义；旧版本事件一旦真的携带新语义，`validate_event_boundary`拒绝它。
- 导出：再去掉这些补上的字段，使旧事件的导出仍符合当时冻结的JSON Schema（`spec/`）。

不负责：Reducer里按版本区分的归约规则（`turn_reducer`、`item_reducer`）。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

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
    ItemContent,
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

    按`_FEATURE_RULES`的顺序逐条检查：事件的`schema_version`低于某项语义的引入版本，且事件用到了
    这项语义时，以这条规则的消息拒绝。这一检查保证每个事件只使用它声明的版本已经有的语义。

    Args:
        event: 待校验的事件草稿或事件。

    Raises:
        ValueError: schema_version低于事件所携带语义需要的版本；在`EventDraft`校验中表现为
            pydantic.ValidationError。
    """
    for introduced_in, uses_feature, message in _FEATURE_RULES:
        if event.schema_version < introduced_in and uses_feature(event):
            raise ValueError(message)


def _item_content(event: EventDraft) -> ItemContent | None:
    """ItemStarted或ItemFinished携带的Item内容；其他事件返回None。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        Item内容；不是Item事件时为None。
    """
    if isinstance(event.payload, ItemStarted | ItemFinished):
        return event.payload.content
    return None


def _result_content(event: EventDraft) -> ToolResultContent | None:
    """事件携带的Tool Result内容；不是Tool Result的Item事件或其他事件返回None。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        Tool Result内容；其他情况为None。
    """
    content = _item_content(event)
    return content if isinstance(content, ToolResultContent) else None


def _uses_working_set_view(event: EventDraft) -> bool:
    """v22：模型历史检查记录是带工作集保留组的第三版。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(event.payload, ModelHistoryPrepared) and isinstance(
        event.payload.inspection, ModelHistoryInspectionV3
    )


def _uses_tool_rejection(event: EventDraft) -> bool:
    """v21：目录拒绝Item、以目录拒绝为原因的模型重入，或带拒绝事实的第二版Fork快照。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return (
        isinstance(_item_content(event), ToolCallRejectionContent)
        or (isinstance(payload, TurnStateChanged) and payload.reason == "tool_rejection")
        or (
            isinstance(payload, ThreadForked) and isinstance(payload.snapshot, ThreadForkSnapshotV2)
        )
    )


def _uses_trusted_action(event: EventDraft) -> bool:
    """v20：Trusted Action审批请求，或带Trusted Action效果的Tool Result。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    result = _result_content(event)
    return isinstance(_item_content(event), TrustedActionApprovalRequestContent) or (
        result is not None and result.trusted_action is not None
    )


def _uses_persistent_question(event: EventDraft) -> bool:
    """v19：持久提问或回答Item。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(_item_content(event), QuestionRequestContent | QuestionAnswerContent)


def _uses_interaction_state(event: EventDraft) -> bool:
    """v19：带重入原因的状态迁移，或进入`WAITING_INPUT`。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, TurnStateChanged) and (
        payload.reason != "normal" or payload.status == TurnStatus.WAITING_INPUT
    )


def _uses_deferred_turn(event: EventDraft) -> bool:
    """v18：不是立即执行的TurnStarted。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, TurnStarted) and payload.execution_mode != "immediate"


def _uses_turn_retry(event: EventDraft) -> bool:
    """v17：带重试来源的TurnStarted。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, TurnStarted) and payload.retry_of_turn_id is not None


def _uses_thread_lifecycle(event: EventDraft) -> bool:
    """v16：ThreadForked或ThreadArchived。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(event.payload, ThreadForked | ThreadArchived)


def _uses_active_window(event: EventDraft) -> bool:
    """v15：发布活动Compaction窗口，或第二版模型历史检查记录。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, CompactionWindowActivated) or (
        isinstance(payload, ModelHistoryPrepared)
        and isinstance(payload.inspection, ModelHistoryInspectionV2)
    )


def _uses_compaction_ledger(event: EventDraft) -> bool:
    """v14：任何Compaction账本事件。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(event.payload, CompactionEvent)


def _uses_model_history_inspection(event: EventDraft) -> bool:
    """v13：任何ModelHistoryPrepared。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(event.payload, ModelHistoryPrepared)


def _uses_context_snapshot_v3(event: EventDraft) -> bool:
    """v12：第三版Context检查（多来源一致性快照）。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, ContextPrepared) and isinstance(
        payload.inspection, ContextInspectionV3
    )


def _uses_context_snapshot_v2(event: EventDraft) -> bool:
    """v11：第二版Context检查（Context Source快照）。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, ContextPrepared) and isinstance(
        payload.inspection, ContextInspectionV2
    )


def _uses_context_inspection(event: EventDraft) -> bool:
    """v10：任何ContextPrepared。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(event.payload, ContextPrepared)


def _uses_action_wait(event: EventDraft) -> bool:
    """v9：进入`WAITING_ACTION`。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, TurnStateChanged) and payload.status == TurnStatus.WAITING_ACTION


def _uses_process_action(event: EventDraft) -> bool:
    """v9：Process审批、Process Action状态观察，或带Process效果的Tool Result。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    result = _result_content(event)
    return isinstance(
        _item_content(event), ProcessApprovalRequestContent | ProcessActionStateContent
    ) or (result is not None and result.process is not None)


def _uses_diff_artifact(event: EventDraft) -> bool:
    """v8：Tool Result或整组Patch审批带有差异归档引用。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    content = _item_content(event)
    return (
        isinstance(content, ToolResultContent | PatchBatchApprovalRequestContent)
        and content.diff_artifact is not None
    )


def _uses_patch_batch(event: EventDraft) -> bool:
    """v7：整组Patch审批，或带整组效果的Tool Result。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    result = _result_content(event)
    return isinstance(_item_content(event), PatchBatchApprovalRequestContent) or (
        result is not None and result.patch_batch is not None
    )


def _uses_single_patch(event: EventDraft) -> bool:
    """v6：单文件Patch审批，或带单文件效果的Tool Result。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    result = _result_content(event)
    return isinstance(_item_content(event), PatchApprovalRequestContent) or (
        result is not None and result.patch is not None
    )


def _uses_billing_metadata(event: EventDraft) -> bool:
    """v5：带计费元数据的用量观测。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return isinstance(payload, ModelUsageObserved) and payload.billing is not None


def _uses_model_attempts(event: EventDraft) -> bool:
    """v4：任何模型尝试或用量观测事件。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(
        event.payload, ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished
    )


def _uses_plan_compaction_or_error(event: EventDraft) -> bool:
    """v3：Plan、Compaction或Error Item。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    return isinstance(_item_content(event), PlanContent | CompactionContent | ErrorContent)


def _uses_approval_wait(event: EventDraft) -> bool:
    """v2：v1事件进入`WAITING_APPROVAL`。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    payload = event.payload
    return (
        event.schema_version == 1
        and isinstance(payload, TurnStateChanged)
        and payload.status == TurnStatus.WAITING_APPROVAL
    )


def _uses_approval_contract(event: EventDraft) -> bool:
    """v2：v1事件带审批请求，或带需要审批、带工具契约指纹的Tool Call。

    Args:
        event: 待检查的事件草稿或事件（`EventDraft`或其子类`AgentEvent`）。

    Returns:
        事件用到这项语义时为True，否则为False。
    """
    content = _item_content(event)
    return event.schema_version == 1 and (
        isinstance(content, ApprovalRequestContent)
        or (
            isinstance(content, ToolCallContent)
            and (content.requires_approval or content.tool_fingerprint is not None)
        )
    )


# 每条规则：(引入该语义的事件版本, 事件是否用到该语义, 拒绝消息)。规则从新到旧排列，
# `validate_event_boundary`按这个顺序检查，一个事件同时违反多条时报告排在前面的那条。
# 新增事件版本时，在表头补上新语义的规则。v2的两条规则只适用于v1事件，谓词里直接比较版本。
_FEATURE_RULES: tuple[tuple[int, Callable[[EventDraft], bool], str], ...] = (
    (22, _uses_working_set_view, "工作集模型视图需要Agent Event v22"),
    (21, _uses_tool_rejection, "工具拒绝事实及重入需要Agent Event v21"),
    (20, _uses_trusted_action, "Trusted Action投影需要Agent Event v20"),
    (19, _uses_persistent_question, "持久提问需要Agent Event v19"),
    (19, _uses_interaction_state, "交互状态需要Agent Event v19"),
    (18, _uses_deferred_turn, "延迟驱动Turn需要Agent Event v18"),
    (17, _uses_turn_retry, "Turn Retry来源需要Agent Event v17"),
    (16, _uses_thread_lifecycle, "Thread生命周期事件需要Agent Event v16"),
    (15, _uses_active_window, "活动Compaction窗口需要Agent Event v15"),
    (14, _uses_compaction_ledger, "摘要尝试账本需要Agent Event v14"),
    (13, _uses_model_history_inspection, "Tool Result模型历史检查需要Agent Event v13"),
    (12, _uses_context_snapshot_v3, "Context 多来源一致性快照需要 Agent Event v12"),
    (11, _uses_context_snapshot_v2, "Context Source 快照需要 Agent Event v11"),
    (10, _uses_context_inspection, "Context 检查记录需要 Agent Event v10"),
    (9, _uses_action_wait, "Process Action等待状态需要Agent Event v9"),
    (9, _uses_process_action, "Process Action投影需要Agent Event v9"),
    (8, _uses_diff_artifact, "差异归档引用需要 Agent Event v8"),
    (7, _uses_patch_batch, "整组审批与效果需要 Agent Event v7"),
    (6, _uses_single_patch, "写审批和效果证据需要 Agent Event v6"),
    (5, _uses_billing_metadata, "响应计费元数据需要 Agent Event v5"),
    (4, _uses_model_attempts, "模型尝试和用量观测需要 Agent Event v4"),
    (3, _uses_plan_compaction_or_error, "Plan/Compaction/Error Item 需要 Agent Event v3"),
    (2, _uses_approval_wait, "审批状态需要 Agent Event v2"),
    (2, _uses_approval_contract, "审批契约需要 Agent Event v2"),
)


# 导出旧版本事件时去掉的载荷字段：(引入该字段的事件版本, 载荷类型, 字段名)。事件的`schema_version`
# 低于引入版本、且载荷是该类型时去掉这个字段。读取这类旧事件时字段缺失，由合同默认值补上：
# `reason`为`normal`、`execution_mode`为`immediate`、`retry_of_turn_id`与`billing`为None。
# 只由`EventDraft.serialize_event`使用；v1 Tool Call的两个字段与v3之前的失败分类另有专门处理。
PAYLOAD_FIELDS_BY_VERSION: tuple[tuple[int, type, str], ...] = (
    (19, TurnStateChanged, "reason"),
    (18, TurnStarted, "execution_mode"),
    (17, TurnStarted, "retry_of_turn_id"),
    (5, ModelUsageObserved, "billing"),
)


def drop_failure_categories(data: dict[str, Any]) -> None:
    """去掉v3之前没有的失败分类：载荷的`error`与载荷内容的`error`里的`category`字段。

    `EventDraft.serialize_event`只对`schema_version`小于 3 的事件调用它。读取这类旧事件时，
    `AgentFailure`的校验器按错误码补出分类；导出时在这里去掉，使输出符合v1、v2的冻结Schema。
    载荷没有`error`、或`error`不是对象时不做任何修改。

    Args:
        data: 事件按旧版本导出的JSON字典，原地修改。
    """
    payload = data.get("payload", {})
    for failure in (payload.get("error"), payload.get("content", {}).get("error")):
        if isinstance(failure, dict):
            failure.pop("category", None)
