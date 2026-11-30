"""模型采样：发出一个模型步骤的请求，按契约消费Provider流，把正文、模型尝试与工具调用提案落账。

`ModelSampler`承担`AgentRuntime`原先内联的这部分流程：请求的公开检查→逐个校验Provider事件的
顺序、身份、数量与预算→随流提交模型尝试事实与正文→响应终态之后修复并核对本步的工具调用提案，
把调用组与拒绝反馈原子提交。本步没有工具调用时，它在Thread锁内关闭这一步：完成、补发宿主说明
后重入，或因运行中Steering、调用拒绝而重入（`close_model_step`）。

本模块不负责：组装模型请求（历史、Context、工具选择、预算预付由Turn循环完成）、执行工具、终结
Turn，也不决定Context Overflow之后如何重入——`AgentRuntime._drive`按本模块抛出的错误码处理。
正文的公开投影在`model_text`，模型尝试事实的提交时机在`attempt_fact_commits`。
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
    TurnStateChanged,
    TurnStatus,
    UsageRecorded,
)
from harnessix.thread.reducer import get_turn, pending_calls
from harnessix.thread.tool_rejections import rejection_result
from harnessix.tools.runtime import CodingToolRuntime

# 一个模型步骤收到的工具调用提案：结构完整的调用，或Provider已判定无法执行的拒绝。
type _Proposal = ToolCallCompleted | ToolCallRejected


@dataclass(slots=True, kw_only=True)
class _StepStream:
    """一个模型步骤消费Provider流期间的可变状态，以及只依赖这些状态的事件校验。

    生命周期：`ModelSampler._consume_stream`为每次采样新建一个；流关闭之后调用方只读取
    `proposals`、`recovery`与`accounted`。所有权与并发：只属于那一次采样，不跨步骤、不跨Task。
    """

    request: ModelRequest
    texts: ModelTextPublication
    # 已上报遥测的Turn用量；随用量事实与响应终态前进。
    accounted: AccountedUsage
    # 一次尝试的保守预留：估算输入加本次请求允许的最大输出。
    request_reservation: int
    fault: Callable[[str], None]
    # 当前尝试已收到`ResponseStarted`。
    started: bool = False
    # 响应终态判定出的可恢复情况（截断等）；正常结束时为None。
    recovery: RecoverableReply | None = None
    # 已收到的响应终态；此后Provider不得再输出任何事件。
    completed: ResponseCompleted | None = None
    # 本步已收到的Provider调用ID，用于查重与每步调用数上限。
    call_ids: set[str] = field(default_factory=set)
    proposals: list[_Proposal] = field(default_factory=list)
    # 当前尝试收到的事件数（新尝试从1重新计数）。
    event_count: int = 0
    # Provider是否以模型尝试事实报告本步；一旦报告，响应必须落在一个开放的尝试里。
    attempt_mode: bool = False
    open_attempt: UUID | None = None
    # 当前尝试的用量事实声明的响应身份；响应开始时必须与之一致。
    attempt_response_id: str | None = None
    response_id: str | None = None
    # 未完整报回用量的已结束尝试，按保守预留减去已知用量累计的Token。
    unreported_reservations: int = 0
    unreported_attempts: list[ModelAttempt] = field(default_factory=list)

    def attempt_fact_durable(self, fact: AttemptFact, snapshot: Thread) -> None:
        """一个模型尝试事实落盘之后更新尝试状态、上报用量，并经过对应的故障注入点。

        由`AttemptFactCommits`按事实顺序逐个调用；`snapshot`是包含该事实的Thread投影。
        """
        if isinstance(fact, ModelAttemptStarted):
            self.attempt_mode = True
            self.open_attempt = fact.attempt_id
            self.attempt_response_id = None
            # 提交后才继续消费：Provider 必须在下次 anext 才发起 HTTP。
            self.fault("runtime.after_model_attempt_started")
        elif isinstance(fact, ModelUsageObserved):
            self.attempt_response_id = fact.response_id or self.attempt_response_id
            self.accounted.record(get_turn(snapshot, self.request.turn_id))
            self.fault("runtime.after_model_usage_observed")
        else:
            self.open_attempt = None
            attempt = next(
                attempt
                for attempt in get_turn(snapshot, self.request.turn_id).model_attempts
                if attempt.attempt_id == fact.attempt_id
            )
            if attempt.usage.completeness != "complete":
                known_tokens = (attempt.usage.input_tokens or 0) + (
                    attempt.usage.output_tokens or 0
                )
                self.unreported_reservations += max(0, self.request_reservation - known_tokens)
                self.unreported_attempts.append(attempt)
            self.fault("runtime.after_model_attempt_finished")

    def start_response(self, event: ResponseStarted) -> None:
        """接受当前尝试的响应开始；重复开始、不在开放尝试里或身份与尝试不一致时拒绝。

        Raises:
            KernelError: `invalid_provider_output`。
        """
        if self.started or (self.attempt_mode and self.open_attempt is None):
            raise KernelError("invalid_provider_output", "Provider 重复开始响应")
        if self.attempt_response_id is not None and event.response_id != self.attempt_response_id:
            raise KernelError("invalid_provider_output", "当前响应与尝试身份不一致")
        self.response_id = event.response_id
        self.started = True

    def add_proposal(self, event: _Proposal) -> None:
        """收下一个工具调用提案，计入本步输出字符；调用ID重复或超过每步上限时拒绝。

        Raises:
            KernelError: `invalid_provider_output`（ID重复）、`tool_call_limit`，或输出超过上限。
        """
        if event.call_id in self.call_ids:
            raise KernelError("invalid_provider_output", "Provider Tool Call ID 重复")
        self.call_ids.add(event.call_id)
        if len(self.call_ids) > self.request.budget.max_tool_calls_per_step:
            raise KernelError("tool_call_limit", "单步骤 Tool Call 数量超过上限")
        self.texts.account(len(event.model_dump_json()))
        if isinstance(event, ToolCallRejected):
            self.texts.account(event.argument_chars)
        self.proposals.append(event)


class ModelSampler:
    """为Turn循环执行一个模型步骤的采样；本步没有工具调用时关闭这一步。

    生命周期：`AgentRuntime.__init__`创建一次，随Runtime存续。
    所有权：没有跨步骤的状态；一次采样的流状态（`_StepStream`）只活在那次调用里，持久事实
    都在Session里。
    并发：同一Turn的步骤由驱动该Turn的单个Task顺序调用，不同Turn可以并发。提交经
    `KernelServices`在内部取Thread锁，`close_model_step`自己取锁；调用方不得已持有该Thread的锁。
    """

    def __init__(self, services: KernelServices) -> None:
        """记下共用依赖。"""
        self._services = services

    async def sample(
        self,
        request: ModelRequest,
        token: CancelToken,
        estimated_input_tokens: int,
        *,
        exclusive_tool_groups: tuple[tuple[str, ...], ...] = (),
    ) -> RecoverableReply | None:
        """在一个`model`遥测区间内检查请求、开启公开文本步骤并消费本步的Provider流。

        公开文本步骤无论成败都会关闭；失败时按失败关闭，未发布的正文尾部随之丢弃。

        Args:
            request: 已提交`calling_model`状态的正式请求。
            token: 本Turn的取消令牌。
            estimated_input_tokens: 正式请求的保守输入估算，用于每次尝试的预算预留。
            exclusive_tool_groups: 宿主工具视图声明的本步互斥工具组。

        Returns:
            可恢复的回复情况（如被输出上限截断）；正常结束时为None。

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
            await protect_request(request, self._services.public_output_protection, token)
            protection = await begin_text_step(self._services.public_output_protection, token)
            failed = True
            try:
                recovery = await self._sample_events(
                    request,
                    token,
                    protection,
                    estimated_input_tokens,
                    exclusive_tool_groups=exclusive_tool_groups,
                )
                failed = False
            finally:
                close_text_step(protection, failed=failed)
            return recovery

    async def _sample_events(
        self,
        request: ModelRequest,
        token: CancelToken,
        protection: PublicTextStep | None,
        estimated_input_tokens: int,
        *,
        exclusive_tool_groups: tuple[tuple[str, ...], ...] = (),
    ) -> RecoverableReply | None:
        """验证Provider事件顺序和预算并持久投影；开放尝试在异常或取消时保守结算。

        分三段：消费Provider流直到响应终态（`_consume_stream`）；按本步可执行集修复提案并核对
        调用组（`_repaired_proposals`、`_proposal_definitions`）；把调用组与拒绝反馈原子提交
        （`_commit_call_group`）。任一段失败都不提交调用组：已落账的正文、尝试与用量保留，
        提案不会成为可恢复的待执行调用；开放的尝试由Turn终结时保守结算。

        Returns:
            可恢复的回复情况；正常结束时为None。

        Raises:
            KernelError: Provider输出不合契约、超出预算，或提案违反本步的工具选择约束。
            TurnCancelled: 消费期间Turn被取消。
        """
        step = await self._consume_stream(request, token, protection, estimated_input_tokens)
        proposals = await self._repaired_proposals(request, step.proposals)
        proposal_definitions = self._proposal_definitions(
            request, proposals, step.accounted, exclusive_tool_groups
        )
        await self._commit_call_group(request, proposals, proposal_definitions)
        return step.recovery

    async def _consume_stream(
        self,
        request: ModelRequest,
        token: CancelToken,
        protection: PublicTextStep | None,
        estimated_input_tokens: int,
    ) -> _StepStream:
        """消费本步的Provider流直到它正常结束，逐个校验事件并随流落账；返回流的最终状态。

        尝试事实、正文与响应终态在收到时提交（合并时机见`AttemptFactCommits`）。流因异常或取消
        离开时，先提交留存的尝试事实再关闭Provider的流。

        Raises:
            KernelError: 事件不合契约或超出预算；`provider_stream_incomplete`，流在响应终态
                之前结束。
            TurnCancelled: 消费期间Turn被取消。
        """
        texts = ModelTextPublication(
            request, token, protection, self._services.commit, self._services.emit_delta
        )
        accounted = AccountedUsage(
            self._services.telemetry,
            get_turn(
                await self._services.store.get_thread(request.thread_id), request.turn_id
            ).usage,
        )
        assert request.remaining_tokens is not None
        step = _StepStream(
            request=request,
            texts=texts,
            accounted=accounted,
            request_reservation=estimated_input_tokens + request.remaining_tokens,
            fault=self._services.fault,
        )
        # 成功尝试的完整用量与“尝试完成”与响应终态同一事务提交（ADR 0168 D3）。
        facts = AttemptFactCommits(
            lambda payloads: self._services.protect_payloads(request.turn_id, payloads),
            lambda payloads: self._services.append_payloads(
                request.thread_id, request.turn_id, payloads
            ),
            step.attempt_fact_durable,
        )
        events = facts.flushing(texts.watch(self._services.provider.stream(request, token)))
        async with aclosing(events) as stream:
            while True:
                token.checkpoint()
                try:
                    event = await token.run(anext(stream))
                except StopAsyncIteration:
                    break
                await self._accept_event(step, facts, event)
        if not step.started or step.completed is None:
            raise KernelError("provider_stream_incomplete", "Provider 流缺少完整终态")
        return step

    async def _accept_event(
        self, step: _StepStream, facts: AttemptFactCommits, event: ProviderEvent
    ) -> None:
        """校验并处理Provider流里的一个事件；不合契约时抛出，由流的关闭路径收尾。

        Raises:
            KernelError: 终态之后仍有输出、事件数超过上限、结构化失败、顺序或身份不符。
        """
        if step.completed is not None:
            raise KernelError("invalid_provider_output", "Provider 在终态之后继续输出")
        step.event_count += 1
        if step.event_count > 10000:
            raise KernelError("provider_event_limit", "模型步骤事件数超过上限")
        await facts.before(event)
        if isinstance(event, ModelAttemptStarted | ModelUsageObserved | ModelAttemptFinished):
            await self._accept_attempt_fact(step, facts, event)
            return
        if isinstance(event, ResponseFailed):
            raise KernelError(
                "provider_" + event.code,
                "Provider 返回结构化失败",
                retryable=event.retryable,
            )
        if isinstance(event, ResponseStarted):
            step.start_response(event)
            return
        if not step.started:
            raise KernelError("invalid_provider_output", "Provider 尚未开始响应")
        if await step.texts.preview(event):
            return
        if isinstance(event, TextStarted | TextDelta | TextCompleted):
            await step.texts.accept(event)
        elif isinstance(event, ToolCallCompleted | ToolCallRejected):
            step.add_proposal(event)
        elif isinstance(event, ResponseCompleted):
            await self._complete_response(step, facts, event)
        else:
            raise KernelError("invalid_provider_output", "不支持的 Provider 事件")

    async def _accept_attempt_fact(
        self, step: _StepStream, facts: AttemptFactCommits, event: AttemptFact
    ) -> None:
        """核对并提交一个模型尝试事实；新尝试开始前先做尝试准入（`_admit_attempt`）。

        Raises:
            KernelError: 尝试超出预算，或用量事实的响应身份与当前响应不一致。
        """
        if isinstance(event, ModelAttemptStarted):
            await self._admit_attempt(step)
        if isinstance(event, ModelUsageObserved) and (
            step.response_id is not None
            and event.response_id is not None
            and event.response_id != step.response_id
        ):
            raise KernelError("invalid_provider_output", "用量响应身份与当前响应不一致")
        await facts.record(event)

    async def _admit_attempt(self, step: _StepStream) -> None:
        """同一步骤的新尝试开始之前：核对请求槽位，作废上一尝试的正文，确认保守预留仍在预算内。

        Raises:
            KernelError: 请求槽位耗尽；上一尝试已完整交付回复；`budget_exceeded`，或只因失败
                尝试的保守预留而超限时归因于服务方故障的停止错误。
        """
        request = step.request
        if self._services.compaction is not None:
            current = get_turn(
                await self._services.store.get_thread(request.thread_id), request.turn_id
            )
            self._services.options.unknown_usage.request_slots(current)
        if step.started:
            await restart_attempt(step.texts, step.proposals)
            step.started, step.response_id, step.event_count = False, None, 1
        if (
            step.accounted.total_tokens + step.unreported_reservations + step.request_reservation
            > request.budget.max_tokens
        ):
            # 仅因失败尝试的保守预留而超限时，如实归因于该服务方故障。
            only_unreported = (
                step.accounted.total_tokens + step.request_reservation <= request.budget.max_tokens
            )
            stop = service_failure_stop(step.unreported_attempts) if only_unreported else None
            raise stop or KernelError(
                "budget_exceeded",
                "下一模型尝试的保守输入与最大输出超过剩余Token预算",
            )

    async def _complete_response(
        self, step: _StepStream, facts: AttemptFactCommits, event: ResponseCompleted
    ) -> None:
        """把响应终态与留存的尝试事实同一事务提交，并判定本步回复可用、可恢复还是失败。

        Raises:
            KernelError: 仍有未完成的文本块；响应用量与尝试事实不一致；回复不可用
                （见`settle_reply`）。
        """
        request = step.request
        if not step.texts.all_completed:
            raise KernelError("invalid_provider_output", "响应结束时文本块尚未完成")
        try:
            terminal = UsageRecorded(step=request.step, usage=event.usage)
            snapshot = await facts.commit_with_terminal(terminal)
        except KernelError as error:
            if step.attempt_mode and error.code == "invalid_event":
                raise KernelError("invalid_provider_output", "响应用量与尝试事实不一致") from None
            raise
        if not step.attempt_mode:
            step.accounted.record(get_turn(snapshot, request.turn_id))
        step.recovery = settle_reply(
            event, step.call_ids, step.texts, self._services.options.recover_truncated_replies
        )
        step.completed = event

    async def _repaired_proposals(
        self, request: ModelRequest, proposals: list[_Proposal]
    ) -> list[_Proposal]:
        """按本步可执行的工具对提案做确定性修复：还原字符串化参数、结构修复、补全补丁前置条件。

        强制选择某个工具时不改写工具名。修复不读写Session；补全前置条件只读工作区文件。
        """
        # 按本步可执行集做确定性修复；强制选择时不改写工具名。
        offered: Mapping[str, ToolDescriptor] = (
            {definition.name: definition for definition in request.tools}
            if self._services.catalog.view is not None
            else self._services.catalog.definitions
        )
        reroute = request.forced_tool is None
        if self._services.options.normalize_stringified_arguments:
            # 先还原字符串化容器，结构修复与前置条件补全才看得到真实的数组与对象。
            proposals = [normalize_proposal(p, offered) for p in proposals]
        proposals = [repair_proposal(p, offered, reroute=reroute) for p in proposals]
        if isinstance(self._services.scoped_tools, CodingToolRuntime):
            files, seen = self._services.scoped_tools, request.history
            proposals = [await fill_patch_preconditions(p, offered, files, seen) for p in proposals]
        return proposals

    def _proposal_definitions(
        self,
        request: ModelRequest,
        proposals: Sequence[_Proposal],
        accounted: AccountedUsage,
        exclusive_tool_groups: tuple[tuple[str, ...], ...],
    ) -> Mapping[str, ToolDescriptor]:
        """核对本步提案符合请求的工具选择约束与剩余预算，返回解析提案所用的工具契约。

        有宿主工具视图时只认本步广告的工具，否则认全部已注册工具。

        Raises:
            KernelError: `invalid_provider_output`（要求调用却没有提案、未遵守强制选择）；
                `budget_exceeded`（已知用量耗尽预算时仍有可执行调用）；互斥工具组冲突。
        """
        completed_calls = tuple(
            proposal for proposal in proposals if isinstance(proposal, ToolCallCompleted)
        )
        # 结构完整的目录拒绝也是调用提案；仅进入无执行权反馈和原预算内纠正。
        if request.tool_choice == "required" and not proposals:
            raise KernelError("invalid_provider_output", "Provider 未返回要求的工具调用")
        if request.forced_tool is not None and any(
            proposal.tool != request.forced_tool for proposal in completed_calls
        ):
            raise KernelError("invalid_provider_output", "Provider 未遵守强制工具选择")
        advertised = {definition.name: definition for definition in request.tools}
        proposal_definitions: Mapping[str, ToolDescriptor] = (
            advertised
            if self._services.catalog.view is not None
            else self._services.catalog.definitions
        )
        has_registered_call = any(
            isinstance(proposal, ToolCallCompleted) and proposal.tool in proposal_definitions
            for proposal in proposals
        )
        if has_registered_call and accounted.total_tokens >= request.budget.max_tokens:
            # 已知用量已落账；未调度提案不得成为可恢复的写入调用。
            raise KernelError("budget_exceeded", "Token 预算耗尽，未发布本步工具调用")
        # 规则属于本次请求的宿主选择；已知用量保留，冲突不得形成可恢复调用。
        require_exclusive_tool_calls(
            (proposal.tool for proposal in completed_calls), exclusive_tool_groups
        )
        return proposal_definitions

    async def _commit_call_group(
        self,
        request: ModelRequest,
        proposals: Sequence[_Proposal],
        proposal_definitions: Mapping[str, ToolDescriptor],
    ) -> None:
        """把本步的调用组原子提交：调用与拒绝记录按计划顺序在前，拒绝的失败结果在后。

        未注册或被Provider拒绝的提案记为`ToolCallRejectionContent`，并配一条无执行权的失败结果。
        没有提案时不提交。提交之后每个提案经过一次`runtime.after_tool_call`故障注入点。

        Raises:
            KernelError: 公开保护拒绝或提交失败（见`KernelServices.commit`）。
        """
        # 原用量路径独立保留；调用组仅在流正常关闭后原子形成，拒绝无执行权。
        payloads: list[EventPayload] = []
        rejected_results: list[ToolResultContent] = []
        for proposal in plan_calls_last(proposals, self._services.options.planning_enabled):
            definition = (
                proposal_definitions.get(proposal.tool)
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

    async def close_model_step(
        self, request: ModelRequest, *, recovery: RecoverableReply | None = None
    ) -> TurnStatus:
        """在线程CAS内决定完成或消费运行中Steering，避免终结竞态。

        锁内重读Turn：本步之后到达的用户消息（Steering）、本步的调用拒绝、可恢复的截断或完成
        守卫补发的宿主说明，都使Turn回到准备阶段重入下一步；否则进入`finalizing`。补发的宿主
        说明与状态迁移同一批提交。

        前置条件：本步没有待执行的工具调用；调用方未持有该Thread的锁。

        Args:
            request: 刚完成采样的模型请求；其历史用于区分新到达的用户消息。
            recovery: 采样判定的可恢复情况；有Steering时不补发恢复说明。

        Returns:
            迁移后的Turn状态：`preparing_context`（重入）或`finalizing`。

        Raises:
            KernelError: `model_step_not_settled`，仍有待执行的工具调用；或提交失败。
        """

        history_ids = {item.item_id for item in request.history}
        async with self._services.thread_lock(request.thread_id):
            thread = await self._services.store.get_thread(request.thread_id)
            turn = get_turn(thread, request.turn_id)
            if pending_calls(turn):
                raise KernelError("model_step_not_settled", "存在Tool Call时不能终结模型步骤")
            steered = any(
                item.item_id not in history_ids
                and item.status == ItemStatus.COMPLETED
                and isinstance(item.content, TextContent)
                and item.content.kind == "user_message"
                for item in turn.items
            )
            rejected = any(
                isinstance(item.content, ToolCallRejectionContent)
                and item.content.model_step == request.step
                for item in turn.items
            )
            notice_events: list[EventDraft] = []
            if recovery and not steered:
                notice_events = recovery_notice_events(turn, request.step, recovery)
            elif self._services.options.completion_guard != "off" and not steered and not rejected:
                notice = completion_notice(
                    turn,
                    request.step,
                    step_reply(turn.items, history_ids),
                    self._services.options.completion_guard,
                )
                notice_events = completion_notice_events(request.turn_id, request.step, notice)
            # 宿主补发与用户Steering同为新用户输入，按Steering语义重入下一步。
            steered = steered or bool(notice_events)
            target = TurnStatus.PREPARING_CONTEXT if steered or rejected else TurnStatus.FINALIZING
            reason: Literal["normal", "steering", "tool_rejection"] = (
                "steering" if steered else "tool_rejection" if rejected else "normal"
            )
            updated = await self._services.store.append(
                request.thread_id,
                [
                    *notice_events,
                    EventDraft(
                        turn_id=request.turn_id,
                        payload=TurnStateChanged(status=target, reason=reason),
                    ),
                ],
                expected_sequence=thread.sequence,
            )
            return get_turn(updated, request.turn_id).status
