"""用户答复的前置核对：提问的回答与审批的决定落账之前，找到对应的请求Item并核对它仍可答复。

`AgentRuntime.reply_question`与`AgentRuntime._reply_approval`在Thread锁内调用本模块的纯函数：它们只读
调用方给出的Thread或Turn投影，条件不满足时抛出`KernelError`，不读写Session。核对通过后，调用方再
核对工具契约并提交答复。

本模块不负责：取Thread锁、提交回答或决定、把决定交给Trusted Action协调器、续跑Turn。
"""

from __future__ import annotations

from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import approval_matches, remaining_seconds
from harnessix.thread.models import (
    ApprovalContent,
    Item,
    ItemStatus,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    ProcessApprovalRequestContent,
    QuestionAnswerContent,
    QuestionRequestContent,
    Thread,
    ToolCallContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import pending_calls


def find_question(turn: Turn, question_id: UUID) -> Item:
    """返回`question_id`对应的提问Item。

    Raises:
        KernelError: `question_not_found`，Turn里没有这个提问。
    """
    question_item = next(
        (
            item
            for item in turn.items
            if isinstance(item.content, QuestionRequestContent)
            and item.content.question_id == question_id
        ),
        None,
    )
    if question_item is None:
        raise KernelError("question_not_found", "提问请求不存在")
    return question_item


def find_question_answer(turn: Turn, question_id: UUID) -> QuestionAnswerContent | None:
    """返回`question_id`已经落账的回答；还没有回答时返回None。"""
    return next(
        (
            item.content
            for item in turn.items
            if isinstance(item.content, QuestionAnswerContent)
            and item.content.question_id == question_id
        ),
        None,
    )


def require_answerable_question(turn: Turn, question_item: Item) -> ToolCallContent:
    """核对提问仍可回答，并返回它对应的待执行`ask_user`调用。

    条件依次是：Turn停在`waiting_input`且提问Item已完成；Turn的时间预算还没有用完；第一个待执行
    调用就是这个提问的调用。

    Raises:
        KernelError: `question_closed`、`question_expired`、`question_mismatch`，依次对应以上三条。
    """
    assert isinstance(question_item.content, QuestionRequestContent)
    if turn.status != TurnStatus.WAITING_INPUT or question_item.status != ItemStatus.COMPLETED:
        raise KernelError("question_closed", "提问请求已经关闭")
    if remaining_seconds(turn) <= 0:
        raise KernelError("question_expired", "提问已经超过Turn时间预算")
    calls = pending_calls(turn)
    if not calls or calls[0].call_id != question_item.content.call_id:
        raise KernelError("question_mismatch", "提问与当前Tool Call不匹配")
    return calls[0]


def find_approval(turn: Turn, approval_id: UUID) -> tuple[Item, ApprovalContent]:
    """返回`approval_id`对应的审批Item及其内容。

    Raises:
        KernelError: `approval_not_found`，Turn里没有这个审批。
    """
    approval_item = next(
        (
            item
            for item in turn.items
            if isinstance(item.content, ApprovalContent) and item.content.approval_id == approval_id
        ),
        None,
    )
    if approval_item is None:
        raise KernelError("approval_not_found", "审批请求不存在")
    assert isinstance(approval_item.content, ApprovalContent)
    return approval_item, approval_item.content


def require_open_approval(
    thread: Thread, turn: Turn, approval_item: Item, content: ApprovalContent
) -> ToolCallContent:
    """核对审批仍可作出决定，并返回它对应的待执行调用。

    条件依次是：Turn停在`waiting_approval`且审批Item仍是`started`；Turn的时间预算还没有用完；第一个
    待执行调用就是这个审批的调用，且审批的请求指纹与当前调用匹配（`approval_matches`）；审批不是
    0.5时期的Process Action审批（那类审批只供读取）。

    Raises:
        KernelError: `approval_closed`、`approval_expired`、`approval_mismatch`、
            `legacy_process_state_archived`，依次对应以上四条。
    """
    if turn.status != TurnStatus.WAITING_APPROVAL or approval_item.status != ItemStatus.STARTED:
        raise KernelError("approval_closed", "审批请求已关闭")
    if remaining_seconds(turn) <= 0:
        raise KernelError("approval_expired", "审批已超过 Turn 时间预算")
    call = pending_calls(turn)[0]
    if call.call_id != content.call_id or not approval_matches(thread, turn, call, content):
        raise KernelError("approval_mismatch", "审批与当前调用不匹配")
    if isinstance(content, ProcessApprovalRequestContent):
        raise KernelError(
            "legacy_process_state_archived",
            "历史Process Action审批仅供读取，不能在当前版本作出决定",
        )
    return call


def require_decidable_by_kernel(content: ApprovalContent) -> None:
    """核对一个不属于Trusted Action的审批可以由内核直接记录决定。

    受管副本Patch的专用端口已经删除：历史会话里遗留的单文件Patch审批与整组Patch审批只供读取，
    不能再作出决定。

    Raises:
        KernelError: `patch_batch_not_enabled`（整组Patch审批）或`patch_not_enabled`（单文件
            Patch审批）。
    """
    if isinstance(content, PatchBatchApprovalRequestContent):
        raise KernelError("patch_batch_not_enabled", "未配置原整组 Patch 端口")
    if isinstance(content, PatchApprovalRequestContent):
        raise KernelError("patch_not_enabled", "未配置原 Patch 专用入口")
