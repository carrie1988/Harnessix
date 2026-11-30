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
# 每种拒绝原因唯一允许的固定结果：拒绝原因 → (错误码, 持久结果里的中文错误消息)。文本只陈述
# 合同，不含调用名称或参数值；这些文字写入Session，改动会让已有历史里的拒绝结果无法通过
# `require_rejection_result`的逐字比较。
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
    """返回发给模型的拒绝说明；持久结果里仍是`rejection_result`的固定中文消息。

    `models._history`构造模型请求时用它替换固定结果的`error.message`。

    Args:
        reason: 目录拒绝的原因。

    Returns:
        `_MODEL_FEEDBACK`里该原因对应的英文说明。
    """
    return _MODEL_FEEDBACK[reason]


def rejection_result(
    call_id: UUID, reason: RejectionReason = "unregistered_tool"
) -> ToolResultContent:
    """构造该拒绝原因唯一允许的固定结果。

    结果的`outcome`为`failed`，错误码与消息取自`_REJECTION_FAILURES`，分类为`TOOL`、不可重试；输出与
    全部效果字段保持合同默认的None。由`agent.model_sampling`为模型步骤里的目录拒绝配对结果，
    `agent.tool_execution`在执行时找不到工具定义时也用它返回结果。

    Args:
        call_id: 被拒绝调用的`call_id`，写入结果。
        reason: 拒绝原因；默认`unregistered_tool`。

    Returns:
        新建的固定失败结果。
    """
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
    """要求结果逐字等于某个拒绝原因的固定结果，否则拒绝。

    Args:
        content: 要核对的Tool Result内容。
        reason: 结果所配对的拒绝原因；None表示调用方不知道原因（例如只拿到结果），此时结果等于任一
            原因的固定结果即可。

    Raises:
        KernelError: 结果不是允许的固定结果时抛出，错误码`invalid_event`。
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
        # 已出现的目录拒绝：`call_id` → 拒绝原因。
        self._reasons_by_call_id: dict[UUID, RejectionReason] = {}
        # 已配上固定结果的目录拒绝的`call_id`。
        self._settled_call_ids: set[UUID] = set()
        # 已出现的普通工具调用的`call_id`。
        self._ordinary_call_ids: set[UUID] = set()
        # 已出现的全部结果（含普通结果）的`call_id`。
        self._result_call_ids: set[UUID] = set()

    def add(self, item: Item) -> None:
        """按Item类型记录一条拒绝、普通调用或结果；其他Item不影响配对。

        Args:
            item: 按顺序的下一条Item。

        Raises:
            KernelError: 普通调用复用了拒绝的`call_id`，或拒绝、结果不满足类文档里的规则时抛出，
                错误码`invalid_event`。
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
        """要求每个目录拒绝都已经配对结果；在全部Item加入之后调用。

        Raises:
            KernelError: 有拒绝没有配对结果时抛出，错误码`invalid_event`。
        """
        if set(self._reasons_by_call_id) != self._settled_call_ids:
            raise KernelError("invalid_event", "目录拒绝事实缺少配对结果")

    def _add_rejection(self, item: Item, content: ToolCallRejectionContent) -> None:
        """记录一条目录拒绝：`call_id`没有被拒绝、普通调用或结果用过，且拒绝Item已完成、不带错误。

        Args:
            item: 目录拒绝Item。
            content: 目录拒绝内容。

        Raises:
            KernelError: `call_id`已被用过，或拒绝Item没有以`COMPLETED`结束、带了错误时抛出，
                错误码`invalid_event`。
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

        Raises:
            KernelError: 拒绝已经有结果、结果Item没有以`COMPLETED`结束或带了错误，或结果不是固定
                结果时抛出，错误码`invalid_event`。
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

    拒绝不得跨Turn结算；继承历史保持闭合，不转换为待执行调用。由`reducer.replay`在重放结束时与
    `Thread`合同的校验器调用。

    Args:
        thread: 要检查的完整Thread。

    Raises:
        KernelError: 任一范围内的目录拒绝没有闭合时抛出，错误码`invalid_event`。
    """
    if thread.fork_snapshot is not None:
        require_closed_rejection_items(thread.fork_snapshot.items)
    for turn in thread.turns:
        require_closed_rejection_items(turn.items)
