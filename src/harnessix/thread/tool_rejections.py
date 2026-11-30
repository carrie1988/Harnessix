"""目录拒绝的固定结果与闭合配对规则。

模型调用了本次请求里没有的工具，或参数不是合法JSON对象时，Runtime不执行它，而是记一条
`ToolCallRejectionContent`，并在同一模型步骤内配上该原因唯一允许的固定失败结果。本模块给出固定
结果、给模型的反馈文本，以及“每个拒绝恰好配对一个固定结果”的校验；只验证事实，不签发执行或重试权限。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal
from uuid import UUID

from harnessix.domain.errors import AgentFailure, FailureCategory, KernelError
from harnessix.thread.models import (
    Item,
    ItemStatus,
    Thread,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
)

# 目录拒绝的原因，与ToolCallRejectionContent.reason取值相同。
RejectionReason = Literal["unregistered_tool", "invalid_arguments_json"]
# 每种拒绝原因唯一允许的固定结果；文本只陈述合同，不含调用名称或参数值。
_REJECTION_FAILURES: dict[str, tuple[str, str]] = {
    "unregistered_tool": ("unknown_tool", "工具未注册"),
    "invalid_arguments_json": (
        "tool_arguments_invalid_json",
        "工具参数不是合法JSON对象，调用未执行；请重发完整、正确转义的JSON参数",
    ),
}


# 模型线协议视图中替换固定结果message的英文反馈。只陈述调用未执行与下一步做法，不含调用名称、
# 参数或当前目录内容：历史正文因此不随目录变化；可调用的名字由本次请求的工具定义与目录说明给出。
_MODEL_FEEDBACK: dict[RejectionReason, str] = {
    "unregistered_tool": (
        "This call used a tool name that is not callable in the current request, so nothing "
        "was executed. The original name and arguments are not kept in history. Send the call "
        "again with the exact name of a tool offered in the current request and its full "
        "arguments."
    ),
    "invalid_arguments_json": (
        "The arguments of this call were not a valid JSON object, so nothing was executed. "
        "The original arguments are not kept in history. Send the call again with complete, "
        "correctly escaped JSON arguments. If the call was long, the reply probably reached the "
        "output token limit and cut it off: split the work into smaller calls instead of "
        "sending it unchanged."
    ),
}


def rejection_feedback(reason: RejectionReason) -> str:
    """该拒绝原因给模型的说明；持久结果仍是rejection_result的固定文本。"""
    return _MODEL_FEEDBACK[reason]


def rejection_result(
    call_id: UUID, reason: RejectionReason = "unregistered_tool"
) -> ToolResultContent:
    """该原因唯一允许的拒绝结果；所有效果字段由原合同默认保持为空。"""
    code, message = _REJECTION_FAILURES[reason]
    return ToolResultContent(
        call_id=call_id,
        outcome="failed",
        error=AgentFailure(
            code=code,
            message=message,
            category=FailureCategory.TOOL,
            retryable=False,
        ),
    )


def require_rejection_result(
    content: ToolResultContent, reason: RejectionReason | None = None
) -> None:
    """给定原因时须逐字等于该原因的固定结果；未知配对时须属于固定结果集合。

    Raises:
        KernelError: `invalid_event`，结果不是允许的固定结果。
    """
    reasons: tuple[RejectionReason, ...] = (
        ("unregistered_tool", "invalid_arguments_json") if reason is None else (reason,)
    )
    if not any(content == rejection_result(content.call_id, item) for item in reasons):
        raise KernelError("invalid_event", "目录拒绝只能配对固定无效果失败结果")


def require_closed_rejection_items(items: Iterable[Item]) -> None:
    """校验一组Item里的目录拒绝全部闭合：每个拒绝唯一、已完成，且恰好配对一个固定结果。

    只在完整提交、重放结束、Turn重入或终态以及快照消费时调用；逐条归约时允许暂未配对的前缀。

    Raises:
        KernelError: `invalid_event`，拒绝重复、未完成、复用了普通调用身份或缺少固定结果。
    """
    rejected: dict[UUID, RejectionReason] = {}
    settled: set[UUID] = set()
    ordinary: set[UUID] = set()
    result_ids: set[UUID] = set()
    for item in items:
        content = item.content
        if isinstance(content, ToolCallRejectionContent):
            if (
                content.call_id in rejected
                or content.call_id in ordinary
                or content.call_id in result_ids
                or item.status != ItemStatus.COMPLETED
                or item.error is not None
            ):
                raise KernelError("invalid_event", "目录拒绝事实必须唯一且完整")
            rejected[content.call_id] = content.reason
        elif isinstance(content, ToolCallContent):
            if content.call_id in rejected:
                raise KernelError("invalid_event", "拒绝事实不能复用普通工具调用身份")
            ordinary.add(content.call_id)
        elif isinstance(content, ToolResultContent):
            if content.call_id in rejected:
                if (
                    content.call_id in result_ids
                    or item.status != ItemStatus.COMPLETED
                    or item.error is not None
                ):
                    raise KernelError("invalid_event", "目录拒绝结果必须唯一且完整")
                require_rejection_result(content, rejected[content.call_id])
                settled.add(content.call_id)
            result_ids.add(content.call_id)
    if set(rejected) != settled:
        raise KernelError("invalid_event", "目录拒绝事实缺少配对结果")


def require_closed_rejections(thread: Thread) -> None:
    """对Fork继承的历史与每个Turn分别校验目录拒绝闭合（见`require_closed_rejection_items`）。

    拒绝不得跨Turn结算；继承历史保持闭合，不转换为待执行调用。
    """
    if thread.fork_snapshot is not None:
        require_closed_rejection_items(thread.fork_snapshot.items)
    for turn in thread.turns:
        require_closed_rejection_items(turn.items)
