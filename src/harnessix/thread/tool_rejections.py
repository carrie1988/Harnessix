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

    Args:
        items: 一个Turn或Fork快照里的全部Item，按顺序。

    Raises:
        KernelError: `invalid_event`，拒绝重复、未完成、复用了普通调用身份或缺少固定结果。
    """
    pairing = _RejectionPairing()
    for item in items:
        pairing.add(item)
    pairing.require_all_settled()


class _RejectionPairing:
    """按Item顺序跟踪目录拒绝与其固定结果的配对。

    规则：每个目录拒绝的`call_id`唯一，不能与普通调用或已出现的结果重复，且拒绝Item已完成、不带错误；
    普通调用不能复用拒绝的`call_id`；拒绝的结果唯一、已完成、不带错误，并且是这条拒绝对应的固定
    结果（`require_rejection_result`）。最后每个拒绝都必须恰好配对一个结果。
    """

    def __init__(self) -> None:
        """建立空的配对状态。"""
        self._reasons_by_call_id: dict[UUID, RejectionReason] = {}
        self._settled_call_ids: set[UUID] = set()
        self._ordinary_call_ids: set[UUID] = set()
        self._result_call_ids: set[UUID] = set()

    def add(self, item: Item) -> None:
        """按Item类型记录一条拒绝、普通调用或结果；其他Item不影响配对。

        Args:
            item: 下一条Item。
        """
        content = item.content
        if isinstance(content, ToolCallRejectionContent):
            self._add_rejection(item, content)
        elif isinstance(content, ToolCallContent):
            if content.call_id in self._reasons_by_call_id:
                raise KernelError("invalid_event", "拒绝事实不能复用普通工具调用身份")
            self._ordinary_call_ids.add(content.call_id)
        elif isinstance(content, ToolResultContent):
            self._add_result(item, content)

    def require_all_settled(self) -> None:
        """每个目录拒绝都必须已经配对结果。"""
        if set(self._reasons_by_call_id) != self._settled_call_ids:
            raise KernelError("invalid_event", "目录拒绝事实缺少配对结果")

    def _add_rejection(self, item: Item, content: ToolCallRejectionContent) -> None:
        """记录一条目录拒绝：`call_id`没有被拒绝、普通调用或结果用过，且拒绝Item已完成、不带错误。

        Args:
            item: 目录拒绝Item。
            content: 目录拒绝内容。
        """
        call_id = content.call_id
        if (
            call_id in self._reasons_by_call_id
            or call_id in self._ordinary_call_ids
            or call_id in self._result_call_ids
            or not _is_completed_without_error(item)
        ):
            raise KernelError("invalid_event", "目录拒绝事实必须唯一且完整")
        self._reasons_by_call_id[call_id] = content.reason

    def _add_result(self, item: Item, content: ToolResultContent) -> None:
        """记录一条结果；属于目录拒绝时，它必须是第一条、已完成、不带错误的固定结果。

        Args:
            item: Tool Result Item。
            content: Tool Result内容。
        """
        call_id = content.call_id
        if call_id in self._reasons_by_call_id:
            if call_id in self._result_call_ids or not _is_completed_without_error(item):
                raise KernelError("invalid_event", "目录拒绝结果必须唯一且完整")
            require_rejection_result(content, self._reasons_by_call_id[call_id])
            self._settled_call_ids.add(call_id)
        self._result_call_ids.add(call_id)


def _is_completed_without_error(item: Item) -> bool:
    """`item`已以`COMPLETED`结束且不带Item错误。

    Args:
        item: 任一Item。

    Returns:
        已完成且不带错误时为True。
    """
    return item.status == ItemStatus.COMPLETED and item.error is None


def require_closed_rejections(thread: Thread) -> None:
    """对Fork继承的历史与每个Turn分别校验目录拒绝闭合（见`require_closed_rejection_items`）。

    拒绝不得跨Turn结算；继承历史保持闭合，不转换为待执行调用。
    """
    if thread.fork_snapshot is not None:
        require_closed_rejection_items(thread.fork_snapshot.items)
    for turn in thread.turns:
        require_closed_rejection_items(turn.items)
