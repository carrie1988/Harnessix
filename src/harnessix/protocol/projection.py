"""公共Agent Protocol：把内部领域事实投影成公开协议视图（Thread、Turn、Item、事件）。

投影是单向的纯函数，不做I/O。它同时是脱敏边界：公开合同里没有的内部字段（供应商侧的调用标识、
工具契约指纹、压缩摘要正文、Patch与进程的执行细节等）在这里丢弃。投影结果仍要经App Server的
公开数据保护检查后才能发出。

本模块不负责：读取Session、确定分页与扫描边界（由调用方给出）、公开数据保护。
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from harnessix.agent.host_notice_identity import is_host_notice
from harnessix.artifacts.contracts import ArtifactRef
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ApprovalRecord
from harnessix.protocol.contracts import (
    EventsReplayResult,
    ItemPublicEvent,
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicArtifactRef,
    PublicBudget,
    PublicCompactionContent,
    PublicErrorContent,
    PublicEvent,
    PublicEventData,
    PublicFailure,
    PublicItem,
    PublicItemContent,
    PublicPlanContent,
    PublicPlanStep,
    PublicProcessStateContent,
    PublicQuestionAnswerContent,
    PublicQuestionRequestContent,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolCallRejectionContent,
    PublicToolResultContent,
    PublicUsage,
    ThreadArchiveView,
    ThreadPublicEvent,
    ThreadView,
    TurnStartedPublicEvent,
    TurnStatePublicEvent,
    TurnView,
    UsagePublicEvent,
)
from harnessix.thread.models import (
    AgentEvent,
    ApprovalRequestContent,
    Budget,
    CompactionContent,
    ErrorContent,
    Item,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    PlanContent,
    ProcessActionStateContent,
    ProcessApprovalRequestContent,
    QuestionAnswerContent,
    QuestionRequestContent,
    TextContent,
    Thread,
    ThreadArchived,
    ThreadCreated,
    ThreadForked,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStarted,
    TurnStateChanged,
    Usage,
    UsageRecorded,
)


def _failure(value: AgentFailure | None) -> PublicFailure | None:
    if value is None:
        return None
    return PublicFailure.model_validate(value.model_dump(mode="json"))


def _budget(value: Budget) -> PublicBudget:
    return PublicBudget.model_validate(value.model_dump(mode="json"))


def _usage(value: Usage) -> PublicUsage:
    """内部Usage的总数是计算属性，不在序列化结果里；公开合同要求显式给出total_tokens。"""
    data = value.model_dump(mode="json")
    return PublicUsage(**data, total_tokens=data["input_tokens"] + data["output_tokens"])


def _artifact(value: ArtifactRef | None) -> PublicArtifactRef | None:
    if value is None:
        return None
    return PublicArtifactRef.model_validate(value.model_dump())


def _decision(value: ApprovalRecord | None) -> PublicApprovalDecision | None:
    if value is None:
        return None
    return PublicApprovalDecision(
        outcome=value.outcome.value,
        actor=value.actor,
        reason=value.reason,
    )


def _approval(value: object) -> PublicApprovalRequestContent:
    """把五种内部审批内容归并成公开的四种approval_type。

    Trusted Action审批按它自己声明的presentation呈现；只有整组修改与Trusted Action带差异存档引用。
    内部的执行计划与策略细节不公开，只保留策略版本。
    """
    approval_type: Literal["tool", "patch", "patch_batch", "process"]
    policy_version: str
    if isinstance(value, ApprovalRequestContent):
        approval_type = "tool"
        policy_version = value.policy_version
        diff_artifact = None
    elif isinstance(value, PatchApprovalRequestContent):
        approval_type = "patch"
        policy_version = value.policy_version
        diff_artifact = None
    elif isinstance(value, PatchBatchApprovalRequestContent):
        approval_type = "patch_batch"
        policy_version = value.policy_version
        diff_artifact = _artifact(value.diff_artifact)
    elif isinstance(value, ProcessApprovalRequestContent):
        approval_type = "process"
        policy_version = value.policy_version
        diff_artifact = None
    elif isinstance(value, TrustedActionApprovalRequestContent):
        approval_type = value.presentation
        policy_version = value.policy_version
        diff_artifact = _artifact(value.diff_artifact)
    else:
        raise TypeError("不支持的审批内容")
    return PublicApprovalRequestContent(
        approval_type=approval_type,
        approval_id=value.approval_id,
        call_id=value.call_id,
        request_fingerprint=value.request_fingerprint,
        policy_version=policy_version,
        decision=_decision(value.decision),
        diff_artifact=diff_artifact,
    )


def _origin(item: Item, turn_id: UUID | None) -> Literal["user", "harnessix"] | None:
    """用户消息的来源：按身份认出Harnessix的自动说明（ADR 0173）；其他种类的文本不标。"""
    content = item.content
    if not isinstance(content, TextContent) or content.kind != "user_message":
        return None
    return "harnessix" if is_host_notice(turn_id, item.item_id) else "user"


def project_item(item: Item, turn_id: UUID | None = None) -> PublicItem:
    """把一个内部Item投影成公开Item，只保留公开合同里有的字段。

    Args:
        item: 内部Item。
        turn_id: Item所属的Turn，用来认出用户消息里由Harnessix自动补发的说明（`origin`）；
            省略时用户消息一律标为`user`。

    Returns:
        公开Item；`item_id`与状态原样保留。

    Raises:
        TypeError: Item内容是没有公开对应物的种类。
    """
    public = _project_content(item, turn_id)
    return PublicItem(
        item_id=item.item_id,
        status=item.status.value,
        content=public,
        error=_failure(item.error),
    )


def _project_content(item: Item, turn_id: UUID | None) -> PublicItemContent:
    """按内部内容的种类构造对应的公开内容，只保留公开合同里有的字段。

    Raises:
        TypeError: 内容是没有公开对应物的种类。
    """
    content = item.content
    if isinstance(content, TextContent):
        return PublicTextContent(
            kind=content.kind, text=content.text, origin=_origin(item, turn_id)
        )
    if isinstance(content, ToolCallRejectionContent):
        return _project_tool_call_rejection(content)
    if isinstance(content, ToolCallContent):
        return _project_tool_call(content)
    if isinstance(content, ToolResultContent):
        return _project_tool_result(content)
    if isinstance(
        content,
        ApprovalRequestContent
        | PatchApprovalRequestContent
        | PatchBatchApprovalRequestContent
        | ProcessApprovalRequestContent
        | TrustedActionApprovalRequestContent,
    ):
        return _approval(content)
    if isinstance(content, QuestionRequestContent):
        return _project_question(content)
    if isinstance(content, QuestionAnswerContent):
        return _project_answer(content)
    if isinstance(content, ProcessActionStateContent):
        return _project_process_state(content)
    if isinstance(content, PlanContent):
        return _project_plan(content)
    if isinstance(content, CompactionContent):
        return _project_compaction(content)
    if isinstance(content, ErrorContent):
        return _project_error(content)
    raise TypeError(f"不支持的Item内容：{type(content).__name__}")


def _project_tool_call_rejection(
    content: ToolCallRejectionContent,
) -> PublicToolCallRejectionContent:
    """被拒绝的工具调用：调用ID、所在模型步骤与拒绝原因。"""
    return PublicToolCallRejectionContent(
        call_id=content.call_id,
        model_step=content.model_step,
        reason=content.reason,
    )


def _project_tool_call(content: ToolCallContent) -> PublicToolCallContent:
    """工具调用：工具名与版本、效果类别、参数，以及是否需要审批。"""
    return PublicToolCallContent(
        call_id=content.call_id,
        tool=content.tool,
        tool_version=content.tool_version,
        effect_class=content.effect_class.value,
        arguments=content.arguments,
        requires_approval=content.requires_approval,
    )


def _project_tool_result(content: ToolResultContent) -> PublicToolResultContent:
    """工具结果：结局、输出、公开的失败原因、Trusted Action的ID与diff Artifact引用。"""
    return PublicToolResultContent(
        call_id=content.call_id,
        outcome=content.outcome,
        output=content.output,
        error=_failure(content.error),
        action_id=content.action_id,
        diff_artifact=_artifact(content.diff_artifact),
    )


def _project_question(content: QuestionRequestContent) -> PublicQuestionRequestContent:
    """向用户的提问：问题文本与可选项。"""
    return PublicQuestionRequestContent(
        question_id=content.question_id,
        call_id=content.call_id,
        question=content.question,
        options=content.options,
    )


def _project_answer(content: QuestionAnswerContent) -> PublicQuestionAnswerContent:
    """用户对提问的回答。"""
    return PublicQuestionAnswerContent(
        question_id=content.question_id,
        call_id=content.call_id,
        answer=content.answer,
    )


def _project_process_state(content: ProcessActionStateContent) -> PublicProcessStateContent:
    """进程Action的状态：Action ID、状态与来源；不含进程输出。"""
    return PublicProcessStateContent(
        call_id=content.call_id,
        action_id=content.effect.action_id,
        status=content.effect.status.value,
        origin=content.effect.origin,
    )


def _project_plan(content: PlanContent) -> PublicPlanContent:
    """计划：每一步的ID、描述与状态，以及它取代的旧计划。"""
    return PublicPlanContent(
        steps=tuple(
            PublicPlanStep(
                step_id=step.step_id,
                description=step.description,
                status=step.status,
            )
            for step in content.steps
        ),
        supersedes=content.supersedes,
    )


def _project_compaction(content: CompactionContent) -> PublicCompactionContent:
    """上下文压缩记录：被压缩的Item数、`tokens_before`、`tokens_after`与`tokenizer`。

    不含摘要原文。
    """
    return PublicCompactionContent(
        source_items=len(content.source_item_ids),
        tokens_before=content.tokens_before,
        tokens_after=content.tokens_after,
        tokenizer=content.tokenizer,
    )


def _project_error(content: ErrorContent) -> PublicErrorContent:
    """错误Item：公开的失败原因。`ErrorContent.failure`不可为空，所以`_failure`不会返回None。"""
    failure = _failure(content.failure)
    assert failure is not None
    return PublicErrorContent(failure=failure)


def project_turn(turn: Turn) -> TurnView:
    """把Turn投影成公开快照：状态、预算、用量、模型步骤数与失败原因；不含Item。"""
    return TurnView(
        turn_id=turn.turn_id,
        request_id=turn.request_id,
        retry_of_turn_id=turn.retry_of_turn_id,
        status=turn.status.value,
        budget=_budget(turn.budget),
        usage=_usage(turn.usage),
        model_steps=turn.model_steps,
        error=_failure(turn.error),
        created_at=turn.created_at,
        completed_at=turn.completed_at,
    )


def project_thread(thread: Thread) -> ThreadView:
    """把Thread聚合投影成公开快照。

    `cursor`取Thread当前的事件序号；Turn只带最近一个的摘要（`latest_turn`）与总数。
    """
    latest = project_turn(thread.turns[-1]) if thread.turns else None
    archive = (
        ThreadArchiveView(
            archived_at=thread.archive.archived_at,
            reason=thread.archive.reason,
        )
        if thread.archive is not None
        else None
    )
    return ThreadView(
        thread_id=thread.thread_id,
        workspace=thread.workspace,
        cursor=thread.sequence,
        active_turn_id=thread.active_turn_id,
        turn_count=len(thread.turns),
        latest_turn=latest,
        forked_from_thread_id=(
            thread.fork_snapshot.source_thread_id if thread.fork_snapshot is not None else None
        ),
        archive=archive,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
    )


def project_event(thread_id: UUID, event: AgentEvent) -> PublicEvent | None:
    """把一条内部Agent事件投影成公开事件。

    Args:
        thread_id: 事件所属的Thread。
        event: 内部事件；它的`sequence`成为公开事件的`cursor`。

    Returns:
        公开事件；事件种类没有公开对应物（只供内核使用的记录）时返回`None`。
    """
    data = _project_event_data(event)
    if data is None:
        return None
    return PublicEvent(
        event_id=event.event_id,
        thread_id=thread_id,
        turn_id=event.turn_id,
        cursor=event.sequence,
        occurred_at=event.occurred_at,
        data=data,
    )


def _project_event_data(event: AgentEvent) -> PublicEventData | None:
    """按内部事件的种类构造公开事件的`data`；只供内核使用的事件种类返回None。

    Item事件里的Item按事件所属的Turn投影（见`project_item`的`turn_id`）。
    """
    payload = event.payload
    if isinstance(payload, ThreadCreated):
        return ThreadPublicEvent(type="thread_created", workspace=payload.workspace)
    if isinstance(payload, ThreadForked):
        return ThreadPublicEvent(
            type="thread_forked",
            workspace=payload.workspace,
            source_thread_id=payload.snapshot.source_thread_id,
        )
    if isinstance(payload, ThreadArchived):
        return ThreadPublicEvent(type="thread_archived", reason=payload.reason)
    if isinstance(payload, TurnStarted):
        return TurnStartedPublicEvent(
            request_id=payload.request_id,
            retry_of_turn_id=payload.retry_of_turn_id,
            budget=_budget(payload.budget),
        )
    if isinstance(payload, TurnStateChanged):
        return TurnStatePublicEvent(status=payload.status.value, error=_failure(payload.error))
    if isinstance(payload, ItemStarted):
        started = Item(item_id=payload.item_id, status=ItemStatus.STARTED, content=payload.content)
        return ItemPublicEvent(type="item_started", item=project_item(started, event.turn_id))
    if isinstance(payload, ItemFinished):
        finished = Item(
            item_id=payload.item_id,
            status=payload.status,
            content=payload.content,
            error=payload.error,
        )
        return ItemPublicEvent(type="item_finished", item=project_item(finished, event.turn_id))
    if isinstance(payload, UsageRecorded):
        return UsagePublicEvent(step=payload.step, usage=_usage(payload.usage))
    return None


def project_replay(
    thread_id: UUID,
    events: list[AgentEvent],
    *,
    scanned_through: int,
    has_more: bool,
) -> EventsReplayResult:
    """把一页内部事件投影成公开的Replay页面；没有公开对应物的事件被跳过。

    Args:
        thread_id: 事件所属的Thread。
        events: 按序号递增的一页内部事件。
        scanned_through: 调用方已经扫描到的事件序号，不得小于本页最后一个事件的序号。
        has_more: 其后是否还有事件。

    Returns:
        公开页面。因为有事件被跳过，`events`可以为空而`scanned_through`仍然前进。

    Raises:
        ValueError: `scanned_through`落后于本页事件。
    """

    if events and events[-1].sequence > scanned_through:
        raise ValueError("扫描位置不能落后于页面事件")
    public = tuple(
        projected for event in events if (projected := project_event(thread_id, event)) is not None
    )
    return EventsReplayResult(
        thread_id=thread_id,
        events=public,
        scanned_through=scanned_through,
        has_more=has_more,
    )
