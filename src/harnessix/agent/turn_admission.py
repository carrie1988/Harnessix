"""Turn的接纳：接纳入口（`TurnAdmission`），以及请求指纹、同一请求的幂等核对、Retry来源核对与显式续跑前的
状态核对。

`TurnAdmission`承担`AgentRuntime.accept_turn`与`accept_retry_turn`两个公共入口，并为`TurnRunner`、
`TurnRetrier`提供共用的接纳步骤（`TurnAdmission.accept`）：在Thread锁内以请求指纹幂等地写入
`TurnStarted`与用户消息。

模块级函数都是纯函数：它们读取调用方给出的Thread或Turn投影，条件不满足时抛出`KernelError`，不读写
Session。`TurnAdmission.accept`与`TurnResumer._resume_turn`在Thread锁内调用其中的核对函数
（`require_*`），检查与随后的提交之间不会插入其他写入；请求指纹在取锁之前计算。

本模块不负责：登记正在执行的Turn、驱动Turn（`turn_running`、`turn_bounded_run`）。
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal
from uuid import UUID, uuid5

from harnessix.agent.cancelled_turn_notice import cancelled_turn_notice_payloads
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.public_boundary import PublicBoundary
from harnessix.agent.runtime_recovery import result_resume_safe
from harnessix.agent.runtime_state import RuntimeState
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.models import TraceContext
from harnessix.thread.models import (
    Budget,
    EventDraft,
    EventPayload,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    TextContent,
    Thread,
    ToolResultContent,
    Turn,
    TurnStarted,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn

# Retry Turn的用户消息正文：`retry_turn`与`accept_retry_turn`把它作为新Turn的输入落账，并计入
# 请求指纹。正文要求模型先核对Workspace与持久效果事实，避免重复执行来源Turn已经完成的副作用。
# 这段文字会发给模型，属于提示词，不得改动。
RETRY_INSTRUCTIONS = (
    "继续完成上一轮未完成的请求。不要重复已完成的副作用；先核对当前Workspace与持久效果事实。"
)

# 只有以这些状态结束的Turn可以Retry；`completed`的Turn不重试（docs/modules/agent.md §15.1）。
_RETRYABLE_TURN_STATUSES = frozenset(
    {TurnStatus.FAILED, TurnStatus.CANCELLED, TurnStatus.INTERRUPTED}
)
# 显式续跑（`resume_turn`）只接受停在这些持久边界的Turn；`waiting_input`另行判断（未过期时
# `TurnResumer._resume_turn`原样返回）。
_RESUMABLE_TURN_STATUSES = frozenset(
    {
        TurnStatus.ACCEPTED,
        TurnStatus.EXECUTING_TOOLS,
        TurnStatus.WAITING_APPROVAL,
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


def require_resumable_turn(turn: Turn, expire_waiting_input: bool) -> None:
    """核对一个未终结的Turn可以显式续跑（`resume_turn`）。

    `expire_waiting_input`为True表示Turn停在等待边界且已超过时间预算，续跑只会把它以
    `time_budget_exceeded`终结；此时只核对状态属于等待或续跑边界。为False时另外核对：停在
    `executing_tools`的Turn必须有安全的续跑边界（`result_resume_safe`）。调用方已经先处理了未过期的
    `waiting_input`。

    Args:
        turn: 在Thread锁内读取、尚未终结的Turn投影。
        expire_waiting_input: `thread.approvals.overdue_wait(turn)`的结果：Turn停在
            `waiting_input`或`waiting_approval`且剩余时间不大于 0 秒时为True。

    Raises:
        KernelError: `turn_not_resumable`，状态不是`waiting_input`或`_RESUMABLE_TURN_STATUSES`之一，
            或`executing_tools`没有安全边界。
    """
    if turn.status != TurnStatus.WAITING_INPUT and turn.status not in _RESUMABLE_TURN_STATUSES:
        raise KernelError("turn_not_resumable", "仅可从持久接受或等待边界继续")
    if expire_waiting_input:
        return
    if turn.status == TurnStatus.EXECUTING_TOOLS and not result_resume_safe(turn):
        raise KernelError("turn_not_resumable", "工具执行状态缺少安全的提问回答边界")


class TurnAdmission:
    """以请求指纹幂等地接纳Turn：把`TurnStarted`与用户消息写入Session。

    生命周期：`assemble_runtime`创建一个实例，随Runtime存续。
    所有权：本类没有状态。
    并发：接纳在Thread锁内读取与提交；调用方不得已持有该Thread的锁（锁不可重入）。
    """

    def __init__(
        self, services: KernelServices, state: RuntimeState, boundary: PublicBoundary
    ) -> None:
        """记下共用依赖、调度状态与入站保护。

        Args:
            services: Runtime的共用依赖；本类只用其中的Session。
            state: Runtime的调度状态；本类用它核对Runtime已经打开并取得Thread锁。
            boundary: 公共边界的保护检查；写入之前检查`TurnStarted`与用户消息。
        """
        self._services = services
        self._state = state
        self._boundary = boundary

    async def accept(
        self,
        thread_id: UUID,
        turn_id: UUID,
        prompt: str,
        request_id: str,
        budget: Budget,
        trace_context: TraceContext | None,
        retry_of_turn_id: UUID | None = None,
        execution_mode: Literal["immediate", "deferred"] = "immediate",
    ) -> tuple[Turn, bool]:
        """以请求指纹幂等接纳Turn；冲突重用失败，deferred模式仅持久化不执行。

        步骤：
        1. 计算请求指纹（`turn_request_fingerprint`），对`TurnStarted`与用户消息做入站保护检查。
        2. 在Thread锁内：归档的Thread拒绝新Turn（`thread_archived`）；同一`request_id`已接纳过时，
           核对是同一请求（`require_same_turn_request`）并原样返回已有Turn；Retry时核对来源Turn
           （`require_retryable_source`）。
        3. 把`TurnStarted`、用户消息Item与取消说明（`cancelled_turn_notice_payloads`）在同一事务中
           以CAS追加。

        Args:
            thread_id: 接纳Turn的Thread。
            turn_id: 新Turn的ID：`run_turn`、`retry_turn`传入随机ID，`accept_turn`、
                `accept_retry_turn`传入由`request_id`派生的确定ID。重复请求时不使用它。
            prompt: 用户消息正文；Retry时是`RETRY_INSTRUCTIONS`。
            request_id: 调用方给出的请求身份；同一Thread内同一`request_id`只接纳一次。
            budget: 新Turn的资源预算，随`TurnStarted`持久化后不再改变。
            trace_context: 随`TurnStarted`持久化的Trace Context；None表示不记录。
            retry_of_turn_id: Retry的来源Turn；None表示普通Turn。
            execution_mode: `"immediate"`表示调用方随后立即驱动；`"deferred"`表示只持久化接受
                边界，由之后的`resume_turn`驱动，启动恢复也保留这类Turn。

        Returns:
            Turn，以及它是否由本次调用新建（重复请求返回已有Turn时为False）。

        Raises:
            KernelError: 入站保护拒绝、`thread_archived`、`request_conflict`、Retry来源不可重试，
                或提交失败；失败时不写入任何事件。
        """
        content = TextContent(kind="user_message", text=prompt)
        fingerprint = turn_request_fingerprint(prompt, budget, retry_of_turn_id, execution_mode)
        start = TurnStarted(
            request_id=request_id,
            request_fingerprint=fingerprint,
            retry_of_turn_id=retry_of_turn_id,
            execution_mode=execution_mode,
            budget=budget,
            trace_context=trace_context,
        )
        await self._boundary.validate_input(
            {"start": start.model_dump(mode="json"), "content": content.model_dump(mode="json")}
        )
        async with self._state.lock(thread_id):
            thread = await self._services.store.get_thread(thread_id)
            if thread.archive is not None:
                raise KernelError("thread_archived", "归档Thread不能接受新Turn")
            existing = next((t for t in thread.turns if t.request_id == request_id), None)
            if existing is not None:
                require_same_turn_request(existing, fingerprint, retry_of_turn_id, execution_mode)
                return existing, False
            if retry_of_turn_id is not None:
                require_retryable_source(thread, retry_of_turn_id)
            item_id = new_id()
            payloads: list[EventPayload] = [
                start,
                ItemStarted(item_id=item_id, content=content),
                ItemFinished(item_id=item_id, content=content, status=ItemStatus.COMPLETED),
                *cancelled_turn_notice_payloads(thread, turn_id, retry_of_turn_id=retry_of_turn_id),
            ]
            thread = await self._services.store.append(
                thread_id,
                [EventDraft(turn_id=turn_id, payload=p) for p in payloads],
                expected_sequence=thread.sequence,
            )
            return get_turn(thread, turn_id), True

    async def accept_turn(
        self,
        thread_id: UUID,
        prompt: str,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """只提交Turn接受边界；供产品服务在响应前持久化用户输入。

        Turn以执行方式`deferred`接纳：不打开Provider流，也不执行工具。App Server先调用本方法
        并响应客户端，再在后台任务中以`resume_turn`驱动；宿主在驱动之前退出时，启动恢复保留
        这个`accepted`边界，之后仍可安全续跑。

        Args:
            thread_id: 见`AgentRuntime.accept_turn`的同名参数。
            prompt: 见`AgentRuntime.accept_turn`的同名参数。
            request_id: 见`AgentRuntime.accept_turn`的同名参数。
            budget: 见`AgentRuntime.accept_turn`的同名参数。
            trace_context: 见`AgentRuntime.accept_turn`的同名参数。

        Returns:
            见`AgentRuntime.accept_turn`。

        Raises:
            KernelError: 见`AgentRuntime.accept_turn`。
        """

        self._state.ensure_open()
        turn_id = uuid5(thread_id, f"harnessix.turn/v1:{request_id}")
        turn, _ = await self.accept(
            thread_id,
            turn_id,
            prompt,
            request_id,
            budget or Budget(),
            trace_context,
            execution_mode="deferred",
        )
        return turn

    async def accept_retry_turn(
        self,
        thread_id: UUID,
        source_turn_id: UUID,
        *,
        request_id: str,
        budget: Budget | None = None,
        trace_context: TraceContext | None = None,
    ) -> Turn:
        """只提交Retry Turn接受边界；执行由显式resume继续。

        与`accept_turn`相同地以`deferred`方式接纳，用户消息是`RETRY_INSTRUCTIONS`，并核对来源
        Turn可以重试。

        Args:
            thread_id: 见`AgentRuntime.accept_retry_turn`的同名参数。
            source_turn_id: 见`AgentRuntime.accept_retry_turn`的同名参数。
            request_id: 见`AgentRuntime.accept_retry_turn`的同名参数。
            budget: 见`AgentRuntime.accept_retry_turn`的同名参数。
            trace_context: 见`AgentRuntime.accept_retry_turn`的同名参数。

        Returns:
            见`AgentRuntime.accept_retry_turn`。

        Raises:
            KernelError: 见`AgentRuntime.accept_retry_turn`。
        """

        self._state.ensure_open()
        turn_id = uuid5(thread_id, f"harnessix.turn-retry/v1:{request_id}")
        turn, _ = await self.accept(
            thread_id,
            turn_id,
            RETRY_INSTRUCTIONS,
            request_id,
            budget or Budget(),
            trace_context,
            retry_of_turn_id=source_turn_id,
            execution_mode="deferred",
        )
        return turn
