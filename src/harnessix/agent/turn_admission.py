"""Turn的接纳与续跑规则：请求指纹、同一请求的幂等核对、Retry来源核对，以及显式续跑前的状态核对。

本模块只包含纯函数：它们读取调用方给出的Thread或Turn投影，条件不满足时抛出`KernelError`，不读写
Session。`AgentRuntime._accept`与`AgentRuntime._resume_turn`在Thread锁内调用其中的核对函数
（`require_*`），检查与随后的提交之间不会插入其他写入；请求指纹在取锁之前计算。

本模块不负责：取Thread锁、写入`TurnStarted`、登记正在执行的Turn、驱动Turn（都由`AgentRuntime`负责）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal
from uuid import UUID

from harnessix.agent.runtime_recovery import result_resume_safe
from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import approval_for
from harnessix.thread.models import (
    Budget,
    ProcessApprovalRequestContent,
    Thread,
    ToolResultContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn, pending_calls

# 只有以这些状态结束的Turn可以Retry；`completed`的Turn不重试（docs/modules/agent.md §15.1）。
_RETRYABLE_TURN_STATUSES = frozenset(
    {TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
)
# 显式续跑（`resume_turn`）只接受停在这些持久边界的Turn；`waiting_input`另行判断（未过期时
# `AgentRuntime._resume_turn`原样返回）。`waiting_action`列在这里是为了让它通过第一道状态核对，
# 再由`require_resumable_turn`以`legacy_process_state_archived`拒绝。
_RESUMABLE_TURN_STATUSES = frozenset(
    {
        TurnStatus.ACCEPTED,
        TurnStatus.EXECUTING_TOOLS,
        TurnStatus.WAITING_APPROVAL,
        TurnStatus.WAITING_ACTION,
    }
)


def turn_request_fingerprint(
    prompt: str,
    budget: Budget,
    retry_of_turn_id: UUID | None,
    execution_mode: Literal["immediate", "deferred"],
) -> str:
    """计算一个Turn请求的指纹：输入正文、预算、执行方式与Retry来源的规范JSON的SHA-256十六进制串。

    `execution_mode`只有为`"deferred"`时才计入，`retry_of_turn_id`只有不为None时才计入；因此新增
    这两个字段之前的请求，指纹保持不变。JSON按键排序、紧凑分隔、不转义非ASCII字符，再按UTF-8编码
    后计算摘要。指纹写入`TurnStarted.request_fingerprint`，同一`request_id`再次提交时用它判断是不是
    同一请求（`require_same_turn_request`）。

    Args:
        prompt: 用户输入正文；Retry Turn是固定的重试说明（`RETRY_INSTRUCTIONS`）。
        budget: 本Turn的预算（步数、Token、时间、输出字符数、每步调用数），全部字段计入指纹。
        retry_of_turn_id: Retry的来源Turn；None表示不是Retry。
        execution_mode: `"immediate"`表示接纳后立即驱动；`"deferred"`表示只持久化接受边界，
            由之后的显式续跑驱动（`accept_turn`、`accept_retry_turn`）。

    Returns:
        64 个字符的小写十六进制SHA-256摘要。
    """
    fingerprint_input: dict[str, object] = {
        "prompt": prompt,
        "budget": budget.model_dump(),
    }
    if execution_mode == "deferred":
        fingerprint_input["execution_mode"] = execution_mode
    if retry_of_turn_id is not None:
        fingerprint_input["retry_of_turn_id"] = str(retry_of_turn_id)
    return hashlib.sha256(
        json.dumps(
            fingerprint_input,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()


def require_same_turn_request(
    existing: Turn,
    fingerprint: str,
    retry_of_turn_id: UUID | None,
    execution_mode: Literal["immediate", "deferred"],
) -> None:
    """核对重复使用的`request_id`携带的是同一请求：指纹、Retry来源与执行方式都相同。

    相同时调用方原样返回已接纳的Turn，不写入任何事件（请求幂等）。

    Args:
        existing: Thread里已用同一`request_id`接纳的Turn。
        fingerprint: 本次请求按`turn_request_fingerprint`算出的指纹。
        retry_of_turn_id: 本次请求的Retry来源；None表示不是Retry。
        execution_mode: 本次请求的执行方式，`"immediate"`或`"deferred"`。

    Raises:
        KernelError: `request_conflict`，三者中任一项与已接纳的Turn不同。
    """
    if (
        existing.request_fingerprint != fingerprint
        or existing.retry_of_turn_id != retry_of_turn_id
        or existing.execution_mode != execution_mode
    ):
        raise KernelError("request_conflict", "request_id 已绑定不同输入或预算")


def require_retryable_source(thread: Thread, retry_of_turn_id: UUID) -> None:
    """核对Retry的来源Turn可以重试。

    条件依次是：Thread没有正在进行的Turn；来源是Thread里最新的Turn；来源以`failed`、`cancelled`
    或`interrupted`结束；来源没有结果为`unknown`的Tool Result（重试可能重复一个已经发生的写入）。
    调用方在Thread锁内调用，检查与随后的接纳提交之间不会插入其他写入。

    Args:
        thread: 在Thread锁内读取的Thread投影。
        retry_of_turn_id: 要重试的来源Turn。

    Raises:
        KernelError: 依次为`thread_busy`、`turn_retry_not_latest`、`turn_not_retryable`、
            `retry_unsafe_effect`；来源Turn不存在时抛出`get_turn`的错误。
    """
    if thread.active_turn_id is not None:
        raise KernelError("thread_busy", "活跃Turn结束前不能创建Retry Turn")
    source = get_turn(thread, retry_of_turn_id)
    if not thread.turns or thread.turns[-1].turn_id != source.turn_id:
        raise KernelError("turn_retry_not_latest", "只能重试Thread中的最新Turn")
    if source.status not in _RETRYABLE_TURN_STATUSES:
        raise KernelError("turn_not_retryable", "仅失败、取消或中断Turn可重试")
    if any(
        isinstance(item.content, ToolResultContent) and item.content.outcome == "unknown"
        for item in source.items
    ):
        raise KernelError("retry_unsafe_effect", "来源Turn存在未知工具效果，禁止重试")


def require_no_legacy_process_approval(turn: Turn) -> None:
    """核对等待审批的Turn不是在等0.5时期的Process Action审批；那类审批只供读取，不能续跑。

    只看第一个待执行调用的审批：Reducer要求结果按调用顺序写入，Turn等待的总是第一个待执行调用的
    审批。Turn不在`waiting_approval`、没有待执行调用或该调用没有审批Item时直接通过。

    Args:
        turn: 在Thread锁内读取、尚未终结的Turn投影。

    Raises:
        KernelError: `legacy_process_state_archived`，Turn处于`waiting_approval`，且第一个待执行
            调用的审批是`ProcessApprovalRequestContent`。
    """
    calls = pending_calls(turn)
    historical_approval = approval_for(turn, calls[0]) if calls else None
    if (
        turn.status == TurnStatus.WAITING_APPROVAL
        and historical_approval is not None
        and isinstance(historical_approval.content, ProcessApprovalRequestContent)
    ):
        raise KernelError(
            "legacy_process_state_archived",
            "历史Process Action审批仅供读取，不能在当前版本恢复执行",
        )


def require_resumable_turn(turn: Turn, expire_waiting_input: bool) -> None:
    """核对一个未终结的Turn可以显式续跑（`resume_turn`）。

    `expire_waiting_input`为True表示Turn停在等待边界且已超过时间预算，续跑只会把它以
    `time_budget_exceeded`终结；此时只核对状态属于等待或续跑边界。为False时另外核对：停在
    `executing_tools`的Turn必须有安全的续跑边界（`result_resume_safe`）；停在`waiting_action`的
    Turn是0.5时期的历史状态，不能续跑。调用方已经先处理了未过期的`waiting_input`。

    Args:
        turn: 在Thread锁内读取、尚未终结的Turn投影。
        expire_waiting_input: `thread.approvals.overdue_wait(turn)`的结果：Turn停在
            `waiting_input`或`waiting_approval`且剩余时间不大于 0 秒时为True。

    Raises:
        KernelError: `turn_not_resumable`，状态不是`waiting_input`或`_RESUMABLE_TURN_STATUSES`之一，
            或`executing_tools`没有安全边界；`legacy_process_state_archived`，Turn停在`waiting_action`。
    """
    if turn.status != TurnStatus.WAITING_INPUT and turn.status not in _RESUMABLE_TURN_STATUSES:
        raise KernelError("turn_not_resumable", "仅可从持久接受或等待边界继续")
    if expire_waiting_input:
        return
    if turn.status == TurnStatus.EXECUTING_TOOLS and not result_resume_safe(turn):
        raise KernelError("turn_not_resumable", "工具执行状态缺少安全的提问回答边界")
    if turn.status == TurnStatus.WAITING_ACTION:
        raise KernelError(
            "legacy_process_state_archived",
            "历史Process Action状态仅供读取，不能在当前版本恢复执行",
        )
