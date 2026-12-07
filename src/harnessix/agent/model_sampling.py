"""模型采样：发出一个模型步骤的请求，按契约消费Provider流，把正文、模型尝试与工具调用提案落账。

`ModelSampler`承担`AgentRuntime`原先内联的这部分流程：对请求做公开输出检查；逐个校验Provider事件的
顺序、身份、数量与预算；随流提交模型尝试事实与正文；响应终态之后修复并核对本步的工具调用提案，
把调用组与拒绝反馈原子提交。本步没有工具调用时，`ModelStepCloser.close_model_step`在Thread锁内关闭
这一步：Turn进入`finalizing`，或者因补发宿主说明、运行中Steering、调用被拒绝而回到
`preparing_context`。

本模块不负责：组装模型请求（模型历史、Context、工具选择与预算预付由`TurnDriver.drive`完成）、
执行工具、终结Turn，也不决定Context Overflow之后如何重入；`TurnDriver.drive`按本模块抛出的错误码
处理这些情况。正文的公开投影在`model_text`模块，模型尝试事实的提交时机在`attempt_fact_commits`模块。

一个模型步骤内Provider事件必须满足以下顺序；违反任一条时，本步以`KernelError`结束，错误码见各条：

1. 报告模型尝试的Provider先发`ModelAttemptStarted`，之后才能发`ResponseStarted`；同一步骤可以有多次
   尝试。新尝试开始时，上一尝试已开始但未完成的正文被作废（见`model_text.restart_attempt`）；上一
   尝试已经交付完整正文或工具调用时，新尝试被拒绝（`invalid_provider_output`）。
2. 每次尝试只有一个`ResponseStarted`；重复出现时报`invalid_provider_output`。`ResponseStarted`之前
   只允许出现模型尝试事实与结构化失败（`ResponseFailed`）。
3. 正文块、工具调用提案与思考预览出现在`ResponseStarted`之后；`ResponseCompleted`是最后一个事件，
   其后再有任何事件时报`invalid_provider_output`。
4. 流在`ResponseCompleted`之前结束时报`provider_stream_incomplete`。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from harnessix.agent.argument_normalization import normalize_proposal
from harnessix.agent.attempt_fact_commits import AttemptFact, AttemptFactCommits
from harnessix.agent.call_repair import fill_patch_preconditions, repair_proposal
from harnessix.agent.completion_guard import (
    completion_notice,
    completion_notice_events,
    step_reply,
)
from harnessix.agent.kernel_services import KernelServices
from harnessix.agent.model_text import ModelTextPublication, protect_request, restart_attempt
from harnessix.agent.planning import plan_calls_last
from harnessix.agent.provider_stop import service_failure_stop
from harnessix.agent.telemetry import AccountedUsage
from harnessix.agent.tool_call_groups import require_exclusive_tool_calls
from harnessix.agent.tool_catalog import ToolCatalog
from harnessix.agent.truncation_recovery import (
    RecoverableReply,
    recovery_notice_events,
    settle_reply,
)
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.models import ToolDescriptor
from harnessix.domain.publication import PublicTextStep, begin_text_step, close_text_step
from harnessix.domain.usage import (
    ModelAttempt,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
)
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseFailed,
    ResponseStarted,
    TextCompleted,
    TextDelta,
    TextStarted,
    ToolCallCompleted,
    ToolCallRejected,
)
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.models import (
    EventDraft,
    EventPayload,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    TextContent,
    Thread,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    Turn,
    TurnStateChanged,
    TurnStatus,
    UsageRecorded,
)
from harnessix.thread.reducer import get_turn, pending_calls
from harnessix.thread.tool_rejections import rejection_result
from harnessix.tools.runtime import CodingToolRuntime

# 一个模型步骤收到的工具调用提案：结构完整的调用（`ToolCallCompleted`），或Provider已判定无法执行的
# 拒绝（`ToolCallRejected`）。
type _ToolCallProposal = ToolCallCompleted | ToolCallRejected

# 一次采样最多接受的Provider事件数（10000 个）。计数从步骤开始累计；只有当上一尝试已经开始响应、
# 新尝试又开始时，计数才重置为 1（只计新尝试的开始事件）。超过上限时本步以`provider_event_limit`
# 结束，防止失控的流无限占用内存与提交次数。
_MAX_STEP_EVENT_COUNT = 10000


@dataclass(slots=True, kw_only=True)
class _StepStreamState:
    """一次采样消费Provider流期间的可变状态，以及只读写这些状态的事件校验。

    生命周期：`ModelSampler._consume_stream`为每次采样新建一个实例；流关闭之后，调用方只读取
    `proposals`、`recoverable_reply`与`accounted_usage`三个字段。
    所有权与并发：实例只属于那一次采样，不跨模型步骤共享，也不跨Task共享。
    """

    # 本步的正式模型请求（已提交`calling_model`）。
    request: ModelRequest
    # 本步正文的公开投影与输出字符计量；提案的大小也计入它（见`add_proposal`）。
    text_publication: ModelTextPublication
    # 已经上报遥测的Turn用量；收到用量事实或响应终态时前进。
    accounted_usage: AccountedUsage
    # 一次尝试的保守预留：输入 Token 上界加本次请求允许的最大输出（`request.remaining_tokens`）。
    # 输入部分是混合单位的上界（见`agent.model_input_budget`），不小于Provider将报告的真实Token数，
    # 所以整个预留可以直接与`Budget.max_tokens`和Provider报告的用量相加减。
    request_reservation_token_upper_bound: int
    # 故障注入点（见`KernelServices.fault`）。
    fault: Callable[[str], None]
    # 当前尝试是否已经收到`ResponseStarted`。
    is_response_started: bool = False
    # 响应终态判定出的可恢复情况（取值见`RecoverableReply`）；回复正常可用时为None。
    recoverable_reply: RecoverableReply | None = None
    # 已经收到的响应终态；收到之后Provider不得再输出任何事件。
    completed_response: ResponseCompleted | None = None
    # 本步已经收到的Provider调用ID，用于查重与核对每步调用数上限。
    provider_call_ids: set[str] = field(default_factory=set)
    # 本步按到达顺序收到的工具调用提案（含Provider已拒绝的提案）；响应终态之后才修复与提交。
    proposals: list[_ToolCallProposal] = field(default_factory=list)
    # 本次采样已收到的事件数；重置规则见`_MAX_STEP_EVENT_COUNT`。
    step_event_count: int = 0
    # Provider是否以模型尝试事实报告本步；一旦报告过，`ResponseStarted`必须落在一个开放的尝试里。
    has_attempt_facts: bool = False
    # 当前开放（已开始、尚未结束）的尝试ID；没有开放的尝试时为None。
    open_attempt_id: UUID | None = None
    # 当前尝试的用量事实声明的响应ID；`ResponseStarted`的响应ID必须与它一致。
    usage_response_id: str | None = None
    # 当前尝试`ResponseStarted`给出的响应ID；之后用量事实的响应ID必须与它一致。
    started_response_id: str | None = None
    # 已结束但没有完整报回用量的尝试，按“该尝试的保守预留减去已知用量”累计的预留之和；
    # 单位与`request_reservation_token_upper_bound`相同，可直接与`Budget.max_tokens`比较。
    unreported_reservation_token_upper_bound: int = 0
    # 本次采样中已结束但没有完整报回用量的尝试，按结束顺序排列；超预算时用来归因服务方故障。
    unreported_attempts: list[ModelAttempt] = field(default_factory=list)

    def apply_committed_attempt_fact(self, fact: AttemptFact, snapshot: Thread) -> None:
        """在一个模型尝试事实落盘之后更新尝试状态、上报用量，并经过该事实对应的故障注入点。

        `AttemptFactCommits`按事实顺序逐个调用本方法；`snapshot`是已经包含该事实的Thread投影。
        当一次尝试结束而用量没有完整报回时，本方法把“该尝试的保守预留减去已知用量”（不小于 0）
        计入`unreported_reservation_token_upper_bound`：服务方对这次尝试的计费未知，后续尝试的
        预算核对按最坏情况计算。

        Args:
            fact: 刚落盘的尝试事实：`ModelAttemptStarted`、`ModelUsageObserved`或
                `ModelAttemptFinished`。
            snapshot: 已经包含该事实的Thread投影。

        Raises:
            Exception: 测试配置的故障注入点（`runtime.after_model_attempt_started`、
                `runtime.after_model_usage_observed`、`runtime.after_model_attempt_finished`）
                抛出的异常原样传出；生产环境不抛出。
        """
        if isinstance(fact, ModelAttemptStarted):
            self.has_attempt_facts = True
            self.open_attempt_id = fact.attempt_id
            self.usage_response_id = None
            # “尝试开始”提交之后才继续消费流：Provider只在下一次`anext`时才发起HTTP请求，
            # 因此每一次付费请求之前都有一条已落盘的“尝试开始”。
            self.fault("runtime.after_model_attempt_started")
        elif isinstance(fact, ModelUsageObserved):
            self.usage_response_id = fact.response_id or self.usage_response_id
            self.accounted_usage.record(get_turn(snapshot, self.request.turn_id))
            self.fault("runtime.after_model_usage_observed")
        else:
            self.open_attempt_id = None
            attempt = next(
                attempt
                for attempt in get_turn(snapshot, self.request.turn_id).model_attempts
                if attempt.attempt_id == fact.attempt_id
            )
            if attempt.usage.completeness != "complete":
                # 这次尝试已知的部分用量（Provider报告的Token数），没有报告的项按0计。
                known_tokens = (attempt.usage.input_tokens or 0) + (
                    attempt.usage.output_tokens or 0
                )
                self.unreported_reservation_token_upper_bound += max(
                    0, self.request_reservation_token_upper_bound - known_tokens
                )
                self.unreported_attempts.append(attempt)
            self.fault("runtime.after_model_attempt_finished")

    def start_response(self, event: ResponseStarted) -> None:
        """接受当前尝试的`ResponseStarted`，记下它的响应ID。

        Args:
            event: Provider给出的响应开始事件。

        Raises:
            KernelError: `invalid_provider_output`。当本尝试已经开始过响应、Provider报告了尝试
                却没有开放的尝试，或者响应ID与用量事实声明的响应ID不一致时抛出。
        """
        if self.is_response_started or (self.has_attempt_facts and self.open_attempt_id is None):
            raise KernelError("invalid_provider_output", "Provider 重复开始响应")
        if self.usage_response_id is not None and event.response_id != self.usage_response_id:
            raise KernelError("invalid_provider_output", "当前响应与尝试身份不一致")
        self.started_response_id = event.response_id
        self.is_response_started = True

    def add_proposal(self, event: _ToolCallProposal) -> None:
        """收下一个工具调用提案，并把它计入本步的输出字符数。

        提案事件的JSON长度计入输出字符；被拒绝的提案另外计入其原始参数的字符数
        （`argument_chars`），因为拒绝事件本身不携带参数正文。

        Args:
            event: `ResponseStarted`之后收到的工具调用提案。

        Raises:
            KernelError: `invalid_provider_output`，Provider调用ID在本步重复；`tool_call_limit`，
                本步调用数超过`Budget.max_tool_calls_per_step`；`model_output_too_large`，
                输出字符数超过`Budget.max_output_chars`。
        """
        if event.call_id in self.provider_call_ids:
            raise KernelError("invalid_provider_output", "Provider Tool Call ID 重复")
        self.provider_call_ids.add(event.call_id)
        if len(self.provider_call_ids) > self.request.budget.max_tool_calls_per_step:
            raise KernelError("tool_call_limit", "单步骤 Tool Call 数量超过上限")
        self.text_publication.account(len(event.model_dump_json()))
        if isinstance(event, ToolCallRejected):
            self.text_publication.account(event.argument_chars)
        self.proposals.append(event)


def _has_steering_after(turn: Turn, history_item_ids: set[UUID]) -> bool:
    """判断本步请求发出之后是否又有用户消息落账（运行中Steering）。

    判定条件：Turn里存在一条已完成的`user_message`文本Item，且它的ID不在本步请求的模型历史里。

    Args:
        turn: 在Thread锁内重读的当前Turn。
        history_item_ids: 本步请求模型历史中全部Item的ID。

    Returns:
        存在这样的用户消息时为True，否则为False。
    """
    return any(
        item.item_id not in history_item_ids
        and item.status == ItemStatus.COMPLETED
        and isinstance(item.content, TextContent)
        and item.content.kind == "user_message"
        for item in turn.items
    )


def _has_rejected_calls(turn: Turn, model_step: int) -> bool:
    """判断第`model_step`步是否有被拒绝的调用提案（`ToolCallRejectionContent`）。

    有被拒绝的提案时，Turn必须重入下一步，让模型在原预算内纠正。

    Args:
        turn: 在Thread锁内重读的当前Turn。
        model_step: 要检查的模型步骤序号。

    Returns:
        该步骤至少有一条拒绝记录时为True，否则为False。
    """
    return any(
        isinstance(item.content, ToolCallRejectionContent) and item.content.model_step == model_step
        for item in turn.items
    )


def _select_call_definitions(
    catalog: ToolCatalog, request: ModelRequest
) -> Mapping[str, ToolDescriptor]:
    """选出本步修复与解析提案所用的工具契约，按工具名索引。

    有宿主工具视图或按需加载的工具时，只认本步向模型广告的工具（`request.tools`）：未加载的按需工具
    也要先用`tool_search`加载（ADR 0209）；否则认全部已注册工具（`ToolCatalog.definitions`）。

    Args:
        catalog: Runtime的工具目录。
        request: 本步的正式模型请求。

    Returns:
        工具名到工具契约的映射；提案的工具名不在其中时，提案会被记为`unregistered_tool`拒绝。
    """
    if catalog.view is not None or catalog.deferred is not None:
        return {definition.name: definition for definition in request.tools}
    return catalog.definitions


def _require_tool_choice_followed(
    request: ModelRequest,
    proposals: Sequence[_ToolCallProposal],
    completed_calls: Sequence[ToolCallCompleted],
) -> None:
    """核对本步提案遵守请求的工具选择约束。

    当请求要求调用工具（`tool_choice="required"`）时，本步至少要有一个提案；结构完整的目录拒绝
    也算提案，它只换来无执行权的失败反馈，让模型在原预算内纠正。当请求强制选择某个工具时，每个
    结构完整的调用都必须调用那个工具。

    Args:
        request: 本步的正式模型请求，提供`tool_choice`与`forced_tool`。
        proposals: 修复后的全部提案（含拒绝）。
        completed_calls: `proposals`中结构完整的调用。

    Raises:
        KernelError: `invalid_provider_output`，以上任一条不满足。
    """
    if request.tool_choice == "required" and not proposals:
        raise KernelError("invalid_provider_output", "Provider 未返回要求的工具调用")
    if request.forced_tool is not None and any(
        proposal.tool != request.forced_tool for proposal in completed_calls
    ):
        raise KernelError("invalid_provider_output", "Provider 未遵守强制工具选择")


def _validate_proposals(
    request: ModelRequest,
    proposals: Sequence[_ToolCallProposal],
    call_definitions: Mapping[str, ToolDescriptor],
    accounted_usage: AccountedUsage,
    exclusive_tool_groups: tuple[tuple[str, ...], ...],
) -> None:
    """核对本步提案符合请求的工具选择约束与剩余预算；不符合时抛错，不提交任何调用。

    Args:
        request: 本步的正式模型请求。
        proposals: 修复后的全部提案（含拒绝）。
        call_definitions: 本步解析提案所用的工具契约（见`_select_call_definitions`）。
        accounted_usage: 已上报遥测的Turn用量，即已落账的已知用量（Provider报告的Token数）。
        exclusive_tool_groups: 宿主工具视图为本步声明的互斥工具组；空元组表示没有互斥约束。

    Raises:
        KernelError: `invalid_provider_output`，请求要求调用工具（`tool_choice="required"`）
            却没有任何提案，或有调用没有遵守强制选择的工具；`budget_exceeded`，已知用量
            已达到`Budget.max_tokens`而仍有调用已注册工具的提案；互斥工具组冲突时的错误见
            `require_exclusive_tool_calls`。
    """
    completed_calls = tuple(
        proposal for proposal in proposals if isinstance(proposal, ToolCallCompleted)
    )
    _require_tool_choice_followed(request, proposals, completed_calls)
    has_registered_call = any(
        isinstance(proposal, ToolCallCompleted) and proposal.tool in call_definitions
        for proposal in proposals
    )
    if has_registered_call and accounted_usage.total_tokens >= request.budget.max_tokens:
        # 已知用量已经落账；预算耗尽时，尚未调度的提案不得成为可恢复执行的写入调用。
        raise KernelError("budget_exceeded", "Token 预算耗尽，未发布本步工具调用")
    # 互斥规则属于本次请求的宿主选择；冲突时已知用量照常保留，冲突的调用不得落账。
    require_exclusive_tool_calls(
        (proposal.tool for proposal in completed_calls), exclusive_tool_groups
    )


class ModelSampler:
    """为Turn循环执行一个模型步骤的采样：发出请求、消费Provider流、提交正文、尝试事实与调用组。

    生命周期：`AgentRuntime.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有跨模型步骤的状态；一次采样的流状态（`_StepStreamState`）只存在于那一次调用中，
    持久事实全部在Session里。
    并发：同一Turn的模型步骤由驱动该Turn的单个Task顺序调用，不同Turn可以并发调用。事实经
    `KernelServices`提交，提交方法在内部取Thread锁。调用方在调用本类任何方法时不得已持有该Thread的
    锁，因为锁不可重入。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: 本Runtime实例的内核共用依赖，由`AgentRuntime.__init__`创建。
        """
        self._services = services

    async def sample(
        self,
        request: ModelRequest,
        token: CancelToken,
        input_token_upper_bound: int,
        *,
        exclusive_tool_groups: tuple[tuple[str, ...], ...] = (),
    ) -> RecoverableReply | None:
        """在一个`model`遥测区间内检查请求、开启公开文本步骤，并消费本步的Provider流。

        步骤：
        1. 对整个请求做公开输出检查（`protect_request`）；检查不通过时抛出`KernelError`，
           Provider不会收到请求。
        2. 开启公开文本步骤（`begin_text_step`），正文增量在发布前经它做Secret扫描。
        3. 消费并落账本步的Provider流（`_sample_events`）。
        4. 无论第 3 步成功与否都关闭公开文本步骤；第 3 步失败时按失败关闭，尚未发布的正文尾部
           被丢弃。

        Args:
            request: 已经提交`calling_model`状态的正式请求。
            token: 本Turn的取消令牌。
            input_token_upper_bound: 正式请求的输入 Token 上界（混合单位，口径见
                `request_input_token_upper_bound`），用于每次尝试的预算预留。
            exclusive_tool_groups: 宿主工具视图为本步声明的互斥工具组；空元组表示没有互斥约束。

        Returns:
            可恢复的回复情况（取值见`RecoverableReply`，例如回复被输出上限截断）；回复正常可用时
            为None。

        Raises:
            KernelError: 请求未通过公开检查、Provider输出不合契约或超出预算，见`_sample_events`。
            TurnCancelled: 采样期间Turn被取消。
        """
        with self._services.telemetry.operation(
            "model",
            thread_id=request.thread_id,
            turn_id=request.turn_id,
            step=request.step,
        ):
            # 第 1、2 步：请求检查不通过时Provider不会收到请求，也不会开启公开文本步骤。
            await protect_request(request, self._services.public_output_protection, token)
            protection = await begin_text_step(self._services.public_output_protection, token)
            # 第 3 步是否失败（含取消）；`finally`据此决定关闭文本步骤时是否吞掉关闭异常。
            failed = True
            try:
                recoverable_reply = await self._sample_events(
                    request,
                    token,
                    protection,
                    input_token_upper_bound,
                    exclusive_tool_groups=exclusive_tool_groups,
                )
                failed = False
            finally:
                close_text_step(protection, failed=failed)
            return recoverable_reply

    async def _sample_events(
        self,
        request: ModelRequest,
        token: CancelToken,
        protection: PublicTextStep | None,
        input_token_upper_bound: int,
        *,
        exclusive_tool_groups: tuple[tuple[str, ...], ...] = (),
    ) -> RecoverableReply | None:
        """验证Provider事件顺序和预算并持久投影；开放尝试在异常或取消时保守结算。

        步骤与失败去向：
        1. 消费Provider流直到响应终态（`_consume_stream`），正文、模型尝试事实与用量随流提交。
           本步失败或被取消时，已提交的事实保留；仍开放的尝试由Turn终结时按终态结算
           （`TurnFinisher.finish`）。
        2. 选出解析提案所用的工具契约（`_select_call_definitions`），按它修复提案
           （`_repair_proposals`）；修复是确定性的，不写Session。
        3. 核对提案符合请求的工具选择约束与剩余预算（`_validate_proposals`）；不符合时抛出
           `KernelError`，任何提案都不会成为待执行调用。
        4. 原子提交调用组与拒绝反馈（`_commit_call_group`）；提交失败时没有任何调用落账。

        任一步抛出的错误都交给`TurnDriver.drive`：错误码为`provider_context_overflow`且启用了
        自动压缩时Turn重入并先做被动压缩，其余情况由调用方终结Turn。

        Args:
            request: 已经提交`calling_model`状态的正式请求。
            token: 本Turn的取消令牌。
            protection: 本步的公开文本保护步骤；None表示宿主未开启保护。
            input_token_upper_bound: 正式请求的输入 Token 上界，用于每次尝试的预算预留。
            exclusive_tool_groups: 宿主工具视图为本步声明的互斥工具组。

        Returns:
            可恢复的回复情况；回复正常可用时为None。

        Raises:
            KernelError: Provider输出不合契约、超出预算，或提案违反本步的工具选择约束。
            TurnCancelled: 消费期间Turn被取消。
        """
        stream_state = await self._consume_stream(
            request, token, protection, input_token_upper_bound
        )
        call_definitions = _select_call_definitions(self._services.catalog, request)
        proposals = await self._repair_proposals(request, stream_state.proposals, call_definitions)
        _validate_proposals(
            request,
            proposals,
            call_definitions,
            stream_state.accounted_usage,
            exclusive_tool_groups,
        )
        await self._commit_call_group(request, proposals, call_definitions)
        return stream_state.recoverable_reply

    async def _consume_stream(
        self,
        request: ModelRequest,
        token: CancelToken,
        protection: PublicTextStep | None,
        input_token_upper_bound: int,
    ) -> _StepStreamState:
        """消费本步的Provider流直到流正常结束，逐个校验事件并随流落账，返回流的最终状态。

        模型尝试事实、正文与响应终态在收到时提交，合并提交的时机见`AttemptFactCommits`。
        取消与异常的处理：当取消令牌被取消时，`token.run`抛出`TurnCancelled`；当所在Task被取消时，
        `await`抛出`CancelledError`。这两种情况以及任何校验失败都会离开`aclosing`块，
        `AttemptFactCommits.flushing`先提交留存的尝试事实，再关闭Provider的流，Provider在关闭时
        断开网络连接。

        Args:
            request: 已经提交`calling_model`状态的正式请求。
            token: 本Turn的取消令牌；每读一个事件之前检查一次。
            protection: 本步的公开文本保护步骤；None表示宿主未开启保护。
            input_token_upper_bound: 正式请求的输入 Token 上界，与`request.remaining_tokens`相加得到
                每次尝试的保守预留。

        Returns:
            流正常结束后的流状态：`proposals`是本步全部提案，`recoverable_reply`是终态判定的可恢复
            情况，`accounted_usage`是已上报的用量。

        Raises:
            KernelError: 事件不合契约或超出预算；`provider_stream_incomplete`，流在
                `ResponseCompleted`之前结束。
            TurnCancelled: 消费期间Turn被取消。
        """
        # 准备本次采样的流状态：已上报用量从本步开始时Session里的Turn用量算起。
        text_publication = ModelTextPublication(
            request, token, protection, self._services.commit, self._services.emit_delta
        )
        accounted_usage = AccountedUsage(
            self._services.telemetry,
            get_turn(
                await self._services.store.get_thread(request.thread_id), request.turn_id
            ).usage,
        )
        assert request.remaining_tokens is not None
        stream_state = _StepStreamState(
            request=request,
            text_publication=text_publication,
            accounted_usage=accounted_usage,
            request_reservation_token_upper_bound=input_token_upper_bound
            + request.remaining_tokens,
            fault=self._services.fault,
        )
        # 成功尝试的完整用量与“尝试完成”事实，同响应终态在同一事务中提交（ADR 0168 D3）。
        attempt_facts = AttemptFactCommits(
            lambda payloads: self._services.protect_payloads(request.turn_id, payloads),
            lambda payloads: self._services.append_payloads(
                request.thread_id, request.turn_id, payloads
            ),
            stream_state.apply_committed_attempt_fact,
        )
        events = attempt_facts.flushing(
            text_publication.watch(self._services.provider.stream(request, token))
        )
        # 逐个读取并处理事件；离开`aclosing`块（正常、异常或取消）时先补提交留存事实再关闭流。
        async with aclosing(events) as stream:
            while True:
                token.checkpoint()
                try:
                    event = await token.run(anext(stream))
                except StopAsyncIteration:
                    break
                await self._accept_event(stream_state, attempt_facts, event)
        # 流已正常结束：必须见过`ResponseStarted`与`ResponseCompleted`，否则视为不完整。
        if not stream_state.is_response_started or stream_state.completed_response is None:
            raise KernelError("provider_stream_incomplete", "Provider 流缺少完整终态")
        return stream_state

    async def _accept_event(
        self,
        stream_state: _StepStreamState,
        attempt_facts: AttemptFactCommits,
        event: ProviderEvent,
    ) -> None:
        """校验并处理Provider流里的一个事件；事件不合契约时抛出`KernelError`，由流的关闭路径收尾。

        分派顺序：模型尝试事实、结构化失败、`ResponseStarted`、思考预览与生成进度、正文块、
        工具调用提案、`ResponseCompleted`。顺序规则见模块文档。

        Args:
            stream_state: 本次采样的流状态。
            attempt_facts: 本次采样的尝试事实提交器。
            event: Provider流中的下一个事件。

        Raises:
            KernelError: `invalid_provider_output`，终态之后仍有输出、响应尚未开始或事件类型不受
                支持；`provider_event_limit`，事件数超过`_MAX_STEP_EVENT_COUNT`；
                `provider_<code>`，Provider返回结构化失败。
        """
        if stream_state.completed_response is not None:
            raise KernelError("invalid_provider_output", "Provider 在终态之后继续输出")
        stream_state.step_event_count += 1
        if stream_state.step_event_count > _MAX_STEP_EVENT_COUNT:
            raise KernelError("provider_event_limit", "模型步骤事件数超过上限")
        # 留存的成功尝试事实只与响应终态合并提交；当下一个事件不能越过它们时，先把它们落盘。
        await attempt_facts.before(event)
        if isinstance(event, ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished):
            await self._accept_attempt_fact(stream_state, attempt_facts, event)
            return
        if isinstance(event, ResponseFailed):
            raise KernelError(
                "provider_" + event.code,
                "Provider 返回结构化失败",
                retryable=event.retryable,
            )
        if isinstance(event, ResponseStarted):
            stream_state.start_response(event)
            return
        if not stream_state.is_response_started:
            raise KernelError("invalid_provider_output", "Provider 尚未开始响应")
        if await stream_state.text_publication.preview(event):
            return
        if isinstance(event, TextStarted | TextDelta | TextCompleted):
            await stream_state.text_publication.accept(event)
        elif isinstance(event, ToolCallCompleted | ToolCallRejected):
            stream_state.add_proposal(event)
        elif isinstance(event, ResponseCompleted):
            await self._complete_response(stream_state, attempt_facts, event)
        else:
            raise KernelError("invalid_provider_output", "不支持的 Provider 事件")

    async def _accept_attempt_fact(
        self,
        stream_state: _StepStreamState,
        attempt_facts: AttemptFactCommits,
        event: AttemptFact,
    ) -> None:
        """核对并提交一个模型尝试事实；事实是`ModelAttemptStarted`时先做尝试准入（`_begin_attempt`）。

        Args:
            stream_state: 本次采样的流状态。
            attempt_facts: 本次采样的尝试事实提交器；成功尝试的终态事实可能被留存到响应终态。
            event: 尝试开始、用量观测或尝试结束事实。

        Raises:
            KernelError: 新尝试未通过准入（见`_begin_attempt`）；`invalid_provider_output`，用量事实
                的响应ID与当前`ResponseStarted`的响应ID不一致。
        """
        if isinstance(event, ModelAttemptStarted):
            await self._begin_attempt(stream_state)
        if isinstance(event, ModelUsageObserved) and (
            stream_state.started_response_id is not None
            and event.response_id is not None
            and event.response_id != stream_state.started_response_id
        ):
            raise KernelError("invalid_provider_output", "用量响应身份与当前响应不一致")
        await attempt_facts.record(event)

    async def _begin_attempt(self, stream_state: _StepStreamState) -> None:
        """在同一步骤的新尝试开始之前做准入：核对请求额度，作废上一尝试的正文，核对Token预算。

        步骤：
        1. 启用了自动压缩时，按未知用量策略核对还能发起的付费请求次数（`request_slots`），额度
           耗尽时抛出`KernelError`。
        2. 上一尝试已经开始响应时，作废它未完成的正文（`restart_attempt`），并清空响应状态。
        3. 按最坏情况核对Token预算：已知用量 + 未报回用量的已结束尝试的保守预留 + 本次尝试的
           保守预留，若大于`Budget.max_tokens`则不再发起本次尝试。

        Args:
            stream_state: 本次采样的流状态；第 2 步会清空它的响应状态并把事件计数重置为1。

        Raises:
            KernelError: 第 1 步额度耗尽；第 2 步上一尝试已经交付完整正文或工具调用
                （`invalid_provider_output`）；第 3 步超出预算——若去掉未报回尝试的预留就不超出，
                且这些尝试中最近一次是用量未知的服务方故障，则按该尝试的原故障码抛出；否则抛出
                `budget_exceeded`。
        """
        request = stream_state.request
        if self._services.compaction is not None:
            current = get_turn(
                await self._services.store.get_thread(request.thread_id), request.turn_id
            )
            self._services.options.unknown_usage.request_slots(current)
        if stream_state.is_response_started:
            await restart_attempt(stream_state.text_publication, stream_state.proposals)
            stream_state.is_response_started = False
            stream_state.started_response_id = None
            stream_state.step_event_count = 1
        # 第 3 步：已落账的已知用量（Provider报告的Token数）与本次尝试的保守预留。
        known_tokens = stream_state.accounted_usage.total_tokens
        # 本次尝试的保守预留，即`request_reservation_token_upper_bound`：输入 Token 上界加本次请求
        # 允许的最大输出，单位与`Budget.max_tokens`相同。
        reservation = stream_state.request_reservation_token_upper_bound
        if (
            known_tokens + stream_state.unreported_reservation_token_upper_bound + reservation
            > request.budget.max_tokens
        ):
            # 只因未报回尝试的保守预留而超出预算时，把停止如实归因于那次服务方故障。
            exceeds_only_by_unreported = known_tokens + reservation <= request.budget.max_tokens
            stop = (
                service_failure_stop(stream_state.unreported_attempts)
                if exceeds_only_by_unreported
                else None
            )
            raise stop or KernelError(
                "budget_exceeded",
                "下一模型尝试的保守输入与最大输出超过剩余Token预算",
            )

    async def _complete_response(
        self,
        stream_state: _StepStreamState,
        attempt_facts: AttemptFactCommits,
        event: ResponseCompleted,
    ) -> None:
        """把响应终态与留存的尝试事实在同一事务中提交，并判定本步回复可用、可恢复还是失败。

        报告模型尝试的Provider，其用量已经随尝试事实上报遥测；只有不报告尝试的Provider，才由
        本方法按响应终态上报用量，避免同一用量被计两次。

        流程：
        1. 仍有未结束的正文块时抛出`invalid_provider_output`，不提交终态；
        2. 把`UsageRecorded`与留存的成功尝试事实在同一事务中提交；Session以`invalid_event`拒绝
           且Provider报告过尝试事实时，换成`invalid_provider_output`，其他提交错误原样抛出；
        3. Provider不报告尝试时，按提交后的Turn上报用量遥测；
        4. 判定回复可用、可恢复还是失败（`settle_reply`），并记下响应终态。

        Args:
            stream_state: 本次采样的流状态。
            attempt_facts: 本次采样的尝试事实提交器。
            event: Provider给出的响应终态。

        Raises:
            KernelError: `invalid_provider_output`，仍有未完成的文本块，或响应用量与尝试事实不一致
                （Session以`invalid_event`拒绝合并批次）；回复不可用时的错误见`settle_reply`。
        """
        request = stream_state.request
        if not stream_state.text_publication.all_completed:
            raise KernelError("invalid_provider_output", "响应结束时文本块尚未完成")
        try:
            terminal = UsageRecorded(step=request.step, usage=event.usage)
            snapshot = await attempt_facts.commit_with_terminal(terminal)
        except KernelError as error:
            if stream_state.has_attempt_facts and error.code == "invalid_event":
                raise KernelError("invalid_provider_output", "响应用量与尝试事实不一致") from None
            raise
        if not stream_state.has_attempt_facts:
            stream_state.accounted_usage.record(get_turn(snapshot, request.turn_id))
        stream_state.recoverable_reply = settle_reply(
            event,
            stream_state.provider_call_ids,
            stream_state.text_publication,
            self._services.options.recover_truncated_replies,
        )
        stream_state.completed_response = event

    async def _repair_proposals(
        self,
        request: ModelRequest,
        proposals: list[_ToolCallProposal],
        call_definitions: Mapping[str, ToolDescriptor],
    ) -> list[_ToolCallProposal]:
        """按本步可执行的工具对提案做确定性修复，返回修复后的提案列表。

        修复依次是：开启`normalize_stringified_arguments`时还原被字符串化的数组与对象参数；结构
        修复（`repair_proposal`）；工具入口是`CodingToolRuntime`时补全补丁调用缺失的前置条件。
        请求强制选择某个工具时，结构修复不改写工具名。本方法不读写Session，补全前置条件时只读
        Workspace文件。

        Args:
            request: 本步的正式模型请求；`forced_tool`决定能否改写工具名，`history`供补全前置条件
                查找各文件在历史中最近一次完整内容的摘要。
            proposals: 本步按到达顺序收到的提案。
            call_definitions: 本步解析提案所用的工具契约。

        Returns:
            与`proposals`等长、顺序相同的修复后提案；无需修复的提案原样返回。
        """
        may_reroute = request.forced_tool is None
        if self._services.options.normalize_stringified_arguments:
            # 先还原字符串化的容器，结构修复与前置条件补全才能看到真实的数组与对象。
            proposals = [normalize_proposal(p, call_definitions) for p in proposals]
        proposals = [repair_proposal(p, call_definitions, reroute=may_reroute) for p in proposals]
        if isinstance(self._services.direct_tools, CodingToolRuntime):
            files, seen = self._services.direct_tools, request.history
            proposals = [
                await fill_patch_preconditions(p, call_definitions, files, seen) for p in proposals
            ]
        return proposals

    async def _commit_call_group(
        self,
        request: ModelRequest,
        proposals: Sequence[_ToolCallProposal],
        call_definitions: Mapping[str, ToolDescriptor],
    ) -> None:
        """把本步的调用组原子提交：调用与拒绝记录按计划顺序在前，拒绝对应的失败结果在后。

        提案调用的工具不在`call_definitions`里，或Provider已经拒绝该提案时，提案记为
        `ToolCallRejectionContent`，并配一条无执行权的失败结果。计划更新调用排在其余调用之后
        （`plan_calls_last`）。没有任何提案时不提交。提交之后，每个提案经过一次
        `runtime.after_tool_call`故障注入点。

        Args:
            request: 本步的正式模型请求，提供Thread、Turn身份与步骤号。
            proposals: 修复并核对后的提案。
            call_definitions: 本步解析提案所用的工具契约。

        Raises:
            KernelError: 公开保护拒绝或提交失败（见`KernelServices.commit`）；此时没有任何调用落账。
        """
        # 调用组只在流正常关闭后一次性形成；用量已经另行落账，被拒绝的提案没有执行权。
        payloads: list[EventPayload] = []
        rejected_results: list[ToolResultContent] = []
        for proposal in plan_calls_last(proposals, self._services.options.planning_enabled):
            definition = (
                call_definitions.get(proposal.tool)
                if isinstance(proposal, ToolCallCompleted)
                else None
            )
            content: ToolCallContent | ToolCallRejectionContent
            if isinstance(proposal, ToolCallRejected) or definition is None:
                content = ToolCallRejectionContent(
                    call_id=new_id(),
                    provider_call_id=proposal.call_id,
                    model_step=request.step,
                    reason=(
                        proposal.reason
                        if isinstance(proposal, ToolCallRejected)
                        else "unregistered_tool"
                    ),
                )
                rejected_results.append(rejection_result(content.call_id, content.reason))
            else:
                assert isinstance(proposal, ToolCallCompleted)
                content = ToolCallContent(
                    call_id=new_id(),
                    provider_call_id=proposal.call_id,
                    tool=proposal.tool,
                    tool_version=definition.version,
                    effect_class=definition.effect_class,
                    arguments=proposal.arguments,
                    requires_approval=definition.requires_approval,
                    tool_fingerprint=tool_fingerprint(definition),
                )
            item_id = new_id()
            payloads.extend(
                [
                    ItemStarted(item_id=item_id, content=content),
                    ItemFinished(item_id=item_id, status=ItemStatus.COMPLETED, content=content),
                ]
            )
        for result in rejected_results:
            item_id = new_id()
            payloads.extend(
                [
                    ItemStarted(item_id=item_id, content=result),
                    ItemFinished(item_id=item_id, status=ItemStatus.COMPLETED, content=result),
                ]
            )
        if payloads:
            await self._services.commit(request.thread_id, request.turn_id, payloads)
            for _proposal in proposals:
                self._services.fault("runtime.after_tool_call")


class ModelStepCloser:
    """关闭一个没有工具调用的模型步骤：决定Turn进入`finalizing`，还是回到`preparing_context`重入下一步。

    生命周期：`AgentRuntime.__init__`创建一个实例，实例随Runtime存续。
    所有权：本类没有状态；判定只依据锁内重读的Turn与刚完成的模型请求。
    并发：`close_model_step`自己取Thread锁，判定与提交在同一把锁内完成；调用方不得已持有该锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。

        Args:
            services: 本Runtime实例的内核共用依赖，由`AgentRuntime.__init__`创建。
        """
        self._services = services

    async def close_model_step(
        self, request: ModelRequest, *, recovery: RecoverableReply | None = None
    ) -> TurnStatus:
        """在线程CAS内决定完成或消费运行中Steering，避免终结竞态。

        本方法在Thread锁内重读Turn，按以下顺序决定补发的宿主说明与下一状态；宿主说明与状态迁移
        在同一批事件中提交：

        1. 本步请求之后又有用户消息落账（Steering）时，不补发说明，Turn进入`preparing_context`
           （原因`steering`）。
        2. 否则若`recovery`不为None，补发恢复说明（`recovery_notice_events`），Turn进入
           `preparing_context`（原因`steering`）；该情况的补发次数或预算已经用尽时，
           `recovery_notice_events`按该情况原有的错误码抛出`KernelError`，不写入任何事件。
        3. 否则若完成守卫开启且本步没有被拒绝的调用，由完成守卫判定是否补发继续提示；补发了提示
           时Turn进入`preparing_context`（原因`steering`）。
        4. 以上都没有补发说明时：本步有被拒绝的调用则进入`preparing_context`（原因
           `tool_rejection`），否则进入`finalizing`（原因`normal`）。

        判定与提交在同一把Thread锁内完成：并发到达的Steering要么在判定之前落账并被第 1 步看到，
        要么在提交之后落账并由下一步消费，不会在“决定完成”与“写入状态”之间丢失。

        前置条件：本步没有待执行的工具调用；调用方未持有该Thread的锁。

        Args:
            request: 刚完成采样的模型请求；它的模型历史用于区分新到达的用户消息。
            recovery: 采样判定的可恢复情况；回复正常可用时为None。

        Returns:
            迁移后的Turn状态：`preparing_context`（重入下一步）或`finalizing`。

        Raises:
            KernelError: `model_step_not_settled`，Turn仍有待执行的工具调用；第 2 步的恢复次数或
                预算用尽；或者提交失败。
        """

        history_item_ids = {item.item_id for item in request.history}
        # 持有Thread锁直到状态提交完成：判定所依据的Turn与写入时的序号是同一个快照（CAS）。
        async with self._services.thread_lock(request.thread_id):
            thread = await self._services.store.get_thread(request.thread_id)
            turn = get_turn(thread, request.turn_id)
            if pending_calls(turn):
                raise KernelError("model_step_not_settled", "存在Tool Call时不能终结模型步骤")
            is_steered = _has_steering_after(turn, history_item_ids)
            has_rejected_calls = _has_rejected_calls(turn, request.step)
            notice_events = self._build_closing_notices(
                turn,
                request.step,
                history_item_ids,
                recovery,
                is_steered=is_steered,
                has_rejected_calls=has_rejected_calls,
            )
            # 宿主补发的说明与用户Steering同样是新的用户输入，按Steering语义重入下一步。
            is_steered = is_steered or bool(notice_events)
            next_status = (
                TurnStatus.PREPARING_CONTEXT
                if is_steered or has_rejected_calls
                else TurnStatus.FINALIZING
            )
            reason: Literal["normal", "steering", "tool_rejection"] = (
                "steering" if is_steered else "tool_rejection" if has_rejected_calls else "normal"
            )
            updated = await self._services.store.append(
                request.thread_id,
                [
                    *notice_events,
                    EventDraft(
                        turn_id=request.turn_id,
                        payload=TurnStateChanged(status=next_status, reason=reason),
                    ),
                ],
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, request.turn_id).status

    def _build_closing_notices(
        self,
        turn: Turn,
        model_step: int,
        history_item_ids: set[UUID],
        recovery: RecoverableReply | None,
        *,
        is_steered: bool,
        has_rejected_calls: bool,
    ) -> list[EventDraft]:
        """生成关闭第`model_step`步时要补发的宿主说明事件；不需要补发时返回空列表。

        规则见`close_model_step`的第 1 至 3 步：有Steering时不补发；`recovery`不为None时补发恢复
        说明；否则当完成守卫开启且本步没有被拒绝的调用时，由`completion_notice`判定是否补发继续
        提示（它在剩余步数为 0、Token预算耗尽或补发次数达到上限时不补发）。

        Args:
            turn: 在Thread锁内重读的当前Turn。
            model_step: 正在关闭的模型步骤序号。
            history_item_ids: 本步请求模型历史中全部Item的ID，用于找出本步的回复。
            recovery: 采样判定的可恢复情况；None表示回复正常可用。
            is_steered: 本步请求之后是否又有用户消息落账。
            has_rejected_calls: 本步是否有被拒绝的调用提案。

        Returns:
            要与状态迁移同批提交的宿主说明事件；不补发时为空列表。

        Raises:
            KernelError: 恢复说明的补发次数或预算已经用尽（见`recovery_notice_events`）。
        """
        if recovery and not is_steered:
            return recovery_notice_events(turn, model_step, recovery)
        if (
            self._services.options.completion_guard != "off"
            and not is_steered
            and not has_rejected_calls
        ):
            notice = completion_notice(
                turn,
                model_step,
                step_reply(turn.items, history_item_ids),
                self._services.options.completion_guard,
            )
            return completion_notice_events(turn.turn_id, model_step, notice)
        return []
