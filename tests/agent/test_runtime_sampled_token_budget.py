"""离线验证已知用量门槛：工具提案取得执行权之前保持原预算与停止边界。"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from harnessix.agent import model_request as model_request_module
from harnessix.agent import turn_bounded_run as bounded_run_module
from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome
from harnessix.domain.usage import ModelAttemptFinished, ModelUsageObserved
from harnessix.models.contracts import (
    ModelRequest,
    ProviderEvent,
    ResponseCompleted,
    ResponseStarted,
    ToolCallCompleted,
    ToolCallRejected,
)
from harnessix.models.scripted import ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.approvals import trusted_action_invocation_id
from harnessix.thread.models import (
    ApprovalRequestContent,
    Budget,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
    Usage,
)
from harnessix.thread.reducer import pending_calls, replay
from harnessix.thread.tool_rejections import require_closed_rejections
from harnessix.trusted_actions.agent_gateway import RouterBackedAgentActionGateway
from harnessix.trusted_actions.contracts import ActionExecutionOutcome
from harnessix.trusted_actions.router import TrustedActionRouter
from tests.agent.attempt_helpers import accounted_answer, attempt_start, observed
from tests.agent.helpers import RecordingTools, answer
from tests.agent.test_runtime import assert_settled
from tests.agent.test_trusted_action_runtime import action_step, approval
from tests.deadlines import capture_deadlines
from tests.trusted_actions.test_agent_gateway import FakeExecutor, build_gateway

TURN_TOKEN_LIMIT = 50_000
REQUEST_OUTPUT_LIMIT = 1_024


def sampled_budget() -> Budget:
    return Budget(max_tokens=TURN_TOKEN_LIMIT, max_output_chars=REQUEST_OUTPUT_LIMIT)


@dataclass
class ActionHarness:
    root: Path
    store: SQLiteSessionStore
    gateway: RouterBackedAgentActionGateway
    router: TrustedActionRouter
    executor: FakeExecutor
    prepare: AsyncMock
    execute: AsyncMock


@pytest.fixture
def action_harness(tmp_path: Path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "file.txt").write_text("before", encoding="utf-8")
    executor = FakeExecutor(ActionExecutionOutcome(kind="succeeded"))
    gateway, router, plans, audit = build_gateway(root, executor)
    prepare = AsyncMock(wraps=gateway.prepare)
    execute = AsyncMock(wraps=gateway.execute)
    monkeypatch.setattr(gateway, "prepare", prepare)
    monkeypatch.setattr(gateway, "execute", execute)
    try:
        yield ActionHarness(
            root,
            SQLiteSessionStore(tmp_path / "session.db"),
            gateway,
            router,
            executor,
            prepare,
            execute,
        )
    finally:
        plans.close()
        audit.close()


def write_step(usage: Usage) -> list[ProviderEvent]:
    events = action_step()
    events[-1] = ResponseCompleted(finish_reason="tool_calls", usage=usage)
    return events


def accounted_read_step(*, input_tokens: int, output_tokens: int = 50) -> list[ProviderEvent]:
    start = attempt_start(step=1)
    return [
        start,
        ResponseStarted(response_id="response-1"),
        ToolCallCompleted(call_id="read", tool="test.read", arguments={}),
        observed(
            start,
            completeness="complete",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        ),
        ModelAttemptFinished(attempt_id=start.attempt_id, outcome="completed"),
        ResponseCompleted(
            finish_reason="tool_calls",
            usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
        ),
    ]


def assert_not_dispatched(harness: ActionHarness, turn: Turn) -> None:
    assert harness.prepare.await_count == harness.execute.await_count == 0
    assert harness.executor.calls == 0
    assert not any(
        isinstance(item.content, ToolCallContent | TrustedActionApprovalRequestContent)
        for item in turn.items
    )
    assert_settled(turn)


async def test_request_preflight_reserves_estimated_input_and_maximum_output(
    tmp_path: Path,
) -> None:
    provider = ScriptedProvider([answer()])
    store = SQLiteSessionStore(tmp_path / "session.db")
    budget = Budget(max_tokens=TURN_TOKEN_LIMIT, max_output_chars=4_096)
    async with AgentRuntime(store, provider) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(
            thread.thread_id, "offline preflight", request_id="preflight", budget=budget
        )

    assert turn.status is TurnStatus.COMPLETED
    request = provider.requests[0]
    estimated_input = model_request_module._model_input_token_upper_bound(
        request.history, request.tools, request.instructions
    )
    assert request.remaining_tokens == 4_096
    assert estimated_input + request.remaining_tokens <= TURN_TOKEN_LIMIT


async def test_oversized_input_is_rejected_before_provider_entry(tmp_path: Path) -> None:
    provider = ScriptedProvider([answer()])
    store = SQLiteSessionStore(tmp_path / "session.db")
    async with AgentRuntime(store, provider) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(
            thread.thread_id,
            "x" * TURN_TOKEN_LIMIT,
            request_id="oversized-input",
            budget=sampled_budget(),
        )

    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "budget_exceeded"
    assert turn.usage == Usage()
    assert provider.requests == [] and provider.closed_streams == 0


async def test_incremental_preflight_uses_persisted_usage_after_restart(tmp_path: Path) -> None:
    database = tmp_path / "session.db"
    first_provider = ScriptedProvider([accounted_read_step(input_tokens=22_000)])
    first_store = SQLiteSessionStore(database)
    async with AgentRuntime(
        first_store,
        first_provider,
        ToolGateway(direct=RecordingTools(approval=True)),
    ) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        waiting = await runtime.run_turn(
            thread.thread_id,
            "x" * 28_000,
            request_id="incremental-restart",
            budget=sampled_budget(),
        )
        approval = next(
            item.content
            for item in waiting.items
            if isinstance(item.content, ApprovalRequestContent)
        )
        await runtime.reply_approval(
            thread.thread_id,
            waiting.turn_id,
            approval.approval_id,
            fingerprint=approval.request_fingerprint,
            decision=ApprovalDecision(
                outcome=ApprovalOutcome.APPROVED,
                actor="offline-reviewer",
            ),
        )

    second_start = attempt_start(step=2)
    second_provider = ScriptedProvider([(), accounted_answer(start=second_start)])
    second_store = SQLiteSessionStore(database)
    async with AgentRuntime(
        second_store,
        second_provider,
        ToolGateway(direct=RecordingTools(approval=True)),
    ) as runtime:
        completed = await runtime.resume_turn(thread.thread_id, waiting.turn_id)

    assert completed.status is TurnStatus.COMPLETED
    assert completed.error is None
    assert completed.usage.input_tokens == 22_010
    assert len(second_provider.requests) == 1
    request = second_provider.requests[0]
    full_estimate = model_request_module._model_input_token_upper_bound(
        request.history,
        request.tools,
        request.instructions,
    )
    assert 22_050 + full_estimate > TURN_TOKEN_LIMIT
    assert request.remaining_tokens is not None and request.remaining_tokens > 0


async def test_incremental_preflight_rejects_large_new_tool_result(tmp_path: Path) -> None:
    class LargeResultTools(RecordingTools):
        async def execute(self, call, cancel):
            result = await super().execute(call, cancel)
            return result.model_copy(update={"output": {"value": "x" * 28_000}})

    provider = ScriptedProvider(
        [accounted_read_step(input_tokens=12_000, output_tokens=10), answer()]
    )
    store = SQLiteSessionStore(tmp_path / "large-result.db")
    async with AgentRuntime(store, provider, ToolGateway(direct=LargeResultTools())) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(
            thread.thread_id,
            "inspect",
            request_id="large-increment",
            budget=Budget(max_tokens=TURN_TOKEN_LIMIT, max_output_chars=30_000),
        )

    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "budget_exceeded"
    assert turn.usage == Usage(input_tokens=12_000, output_tokens=10)
    assert len(provider.requests) == provider.closed_streams == 1


async def test_missing_usage_reserves_attempt_before_retry(tmp_path: Path) -> None:
    store = SQLiteSessionStore(tmp_path / "session.db")
    sent: list[int] = []
    first, second = attempt_start(), attempt_start(index=2)

    class MissingUsageProvider:
        async def stream(self, request: ModelRequest, cancel: CancelToken):
            yield first
            sent.append(1)
            yield observed(first, completeness="unknown")
            yield ModelAttemptFinished(
                attempt_id=first.attempt_id,
                outcome="failed",
                error=AgentFailure(code="provider_transport", message="离线失败", retryable=True),
            )
            yield second
            sent.append(2)

    async with AgentRuntime(store, MissingUsageProvider()) as runtime:
        thread = await runtime.create_thread(str(tmp_path))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline missing usage",
            request_id="missing-usage",
            budget=Budget(max_tokens=TURN_TOKEN_LIMIT, max_output_chars=30_000),
        )

    assert sent == [1]
    assert len(turn.model_attempts) == 1
    assert turn.model_attempts[0].usage.completeness == "unknown"
    assert turn.status is TurnStatus.FAILED
    # 预留仍阻止了第二次请求；停止原因如实归于服务方故障（ADR 0123）。
    assert turn.error is not None and turn.error.code == "provider_transport"


@pytest.mark.parametrize(
    ("input_tokens", "include_rejection"),
    [(TURN_TOKEN_LIMIT + 1, False), (TURN_TOKEN_LIMIT, False), (TURN_TOKEN_LIMIT, True)],
    ids=["over-limit", "at-limit", "mixed-at-limit"],
)
async def test_registered_write_proposal_at_token_boundary(
    action_harness: ActionHarness, input_tokens: int, include_rejection: bool, record_property
) -> None:
    harness = action_harness
    events = write_step(Usage(input_tokens=input_tokens))
    if include_rejection:
        events.insert(1, ToolCallRejected(call_id="rejected-peer", argument_chars=0))
    provider = ScriptedProvider([events])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline token boundary",
            request_id="boundary",
            budget=sampled_budget(),
        )

    record_property("turn_status", turn.status.value)
    record_property("failure_code", turn.error.code if turn.error else None)
    record_property("known_tokens", turn.usage.total_tokens)
    record_property("gateway_prepare", harness.prepare.await_count)
    record_property("gateway_execute", harness.execute.await_count)
    record_property(
        "executable_calls", sum(isinstance(item.content, ToolCallContent) for item in turn.items)
    )
    assert turn.usage == Usage(input_tokens=input_tokens)
    assert harness.prepare.await_count == harness.execute.await_count == 0
    assert harness.executor.calls == 0
    assert provider.closed_streams == len(provider.requests) == 1
    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "budget_exceeded"
    assert_not_dispatched(harness, turn)
    assert not any(isinstance(item.content, ToolCallRejectionContent) for item in turn.items)
    assert not pending_calls(turn)
    assert replay(await harness.store.events(thread.thread_id)) == await harness.store.get_thread(
        thread.thread_id
    )


@pytest.mark.parametrize("last_input_tokens", [20_000, 20_001], ids=["at-limit", "over-limit"])
async def test_cumulative_retry_usage_blocks_registered_write(
    action_harness: ActionHarness, last_input_tokens: int
) -> None:
    harness = action_harness
    first, second = attempt_start(), attempt_start(index=2)
    step = write_step(Usage(input_tokens=last_input_tokens))
    step[0] = ResponseStarted(response_id="response-2")
    events = [
        first,
        observed(first, completeness="complete", input_tokens=30_000, output_tokens=0),
        ModelAttemptFinished(
            attempt_id=first.attempt_id,
            outcome="failed",
            error=AgentFailure(code="provider_transport", message="离线已知失败", retryable=True),
        ),
        second,
        *step[:-1],
        observed(second, completeness="complete", input_tokens=last_input_tokens, output_tokens=0),
        ModelAttemptFinished(attempt_id=second.attempt_id, outcome="completed"),
        step[-1],
    ]
    provider = ScriptedProvider([events])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline retry accounting",
            request_id="attempts",
            budget=sampled_budget(),
        )

    assert turn.usage == Usage(input_tokens=30_000 + last_input_tokens)
    assert turn.usage_is_complete and turn.usage_step == 1
    assert [attempt.status for attempt in turn.model_attempts] == ["failed", "completed"]
    assert turn.model_attempts[-1].usage.input_tokens == last_input_tokens
    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "budget_exceeded"
    assert_not_dispatched(harness, turn)
    assert provider.closed_streams == len(provider.requests) == 1
    assert replay(await harness.store.events(thread.thread_id)) == await harness.store.get_thread(
        thread.thread_id
    )


async def test_below_boundary_keeps_original_action_approval(
    action_harness: ActionHarness,
) -> None:
    harness = action_harness
    provider = ScriptedProvider([write_step(Usage(input_tokens=99)), answer()])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        waiting = await runtime.run_turn(
            thread.thread_id,
            "offline approval",
            request_id="below-boundary",
            budget=sampled_budget(),
        )
        request = approval(waiting)
        assert waiting.status is TurnStatus.WAITING_APPROVAL
        assert harness.prepare.await_count == 1 and harness.execute.await_count == 0
        assert harness.executor.calls == 0 and waiting.usage.total_tokens == 99
        assert harness.router.status(request.plan_id).state == "pending_approval"
        await runtime.reply_approval(
            thread.thread_id,
            waiting.turn_id,
            request.approval_id,
            fingerprint=request.request_fingerprint,
            decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="offline-reviewer"),
        )
        completed = await runtime.resume_turn(thread.thread_id, waiting.turn_id)

    assert completed.status is TurnStatus.COMPLETED and completed.error is None
    assert completed.usage == Usage(input_tokens=99)
    assert harness.prepare.await_count == harness.execute.await_count == harness.executor.calls == 1
    assert len(provider.requests) == provider.closed_streams == 2
    assert_settled(completed)


async def test_exact_budget_text_only_response_still_completes(
    action_harness: ActionHarness,
) -> None:
    harness = action_harness
    events = answer()
    events[-1] = ResponseCompleted(usage=Usage(input_tokens=TURN_TOKEN_LIMIT))
    provider = ScriptedProvider([events])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline final text",
            request_id="text-only",
            budget=sampled_budget(),
        )

    assert turn.status is TurnStatus.COMPLETED and turn.error is None
    assert turn.usage == Usage(input_tokens=TURN_TOKEN_LIMIT)
    assert_not_dispatched(harness, turn)
    assert provider.closed_streams == len(provider.requests) == 1


@pytest.mark.parametrize("proposal_kind", ["rejected", "unregistered"])
async def test_rejection_only_exact_budget_preserves_audit(
    action_harness: ActionHarness, proposal_kind: str
) -> None:
    harness = action_harness
    proposal = (
        ToolCallRejected(call_id="rejected", argument_chars=0)
        if proposal_kind == "rejected"
        else ToolCallCompleted(call_id="rejected", tool="unregistered.write")
    )
    provider = ScriptedProvider(
        [
            [
                ResponseStarted(response_id="rejection-response"),
                proposal,
                ResponseCompleted(
                    finish_reason="tool_calls", usage=Usage(input_tokens=TURN_TOKEN_LIMIT)
                ),
            ]
        ]
    )
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline rejection audit",
            request_id="rejection-only",
            budget=sampled_budget(),
        )

    rejections = [
        item.content for item in turn.items if isinstance(item.content, ToolCallRejectionContent)
    ]
    results = [item.content for item in turn.items if isinstance(item.content, ToolResultContent)]
    assert len(rejections) == len(results) == 1
    assert rejections[0].reason == "unregistered_tool" and rejections[0].model_step == 1
    assert results[0].call_id == rejections[0].call_id
    assert results[0].outcome == "failed"
    assert results[0].error is not None and results[0].error.code == "unknown_tool"
    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "budget_exceeded"
    assert turn.usage == Usage(input_tokens=TURN_TOKEN_LIMIT)
    assert_not_dispatched(harness, turn)
    snapshot = await harness.store.get_thread(thread.thread_id)
    require_closed_rejections(snapshot)
    assert replay(await harness.store.events(thread.thread_id)) == snapshot


async def test_actually_dispatched_unknown_remains_conservative(
    action_harness: ActionHarness,
) -> None:
    harness = action_harness
    harness.executor.outcome = ActionExecutionOutcome(kind="unknown", error_code="executor_unknown")
    provider = ScriptedProvider([write_step(Usage(input_tokens=1))])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        waiting = await runtime.run_turn(
            thread.thread_id,
            "offline actual unknown",
            request_id="executed-unknown",
            budget=sampled_budget(),
        )
        request = approval(waiting)
        await runtime.reply_approval(
            thread.thread_id,
            waiting.turn_id,
            request.approval_id,
            fingerprint=request.request_fingerprint,
            decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="offline-reviewer"),
        )
        turn = await runtime.resume_turn(thread.thread_id, waiting.turn_id)

    assert harness.prepare.await_count == harness.execute.await_count == harness.executor.calls == 1
    assert turn.status is TurnStatus.INTERRUPTED
    assert turn.error is not None and turn.error.code == "uncertain_effect"
    result = next(
        item.content for item in turn.items if isinstance(item.content, ToolResultContent)
    )
    assert result.outcome == "unknown" and result.action_id == request.plan_id
    assert result.trusted_action is not None and result.trusted_action.state == "unknown"
    assert harness.router.status(request.plan_id).state == "unknown"
    assert_settled(turn)
    assert len(provider.requests) == provider.closed_streams == 1


async def test_prepare_crash_before_session_approval_records_the_write_as_not_run(
    action_harness: ActionHarness, monkeypatch
) -> None:
    """Router已形成计划但Session尚无审批时，计划仍待审批、从未执行：收尾由系统拒绝并关闭它，
    调用记为未执行，Turn保留原失败码（ADR 0175；此前记为未知效果、以uncertain_effect中断）。"""
    harness = action_harness
    real_prepare = harness.gateway.prepare

    async def crash_after_prepare(*args, **kwargs):
        prepared = await real_prepare(*args, **kwargs)
        assert isinstance(prepared, TrustedActionApprovalRequestContent)
        raise RuntimeError("injected before Session approval")

    monkeypatch.setattr(harness.gateway, "prepare", crash_after_prepare)
    provider = ScriptedProvider([write_step(Usage(input_tokens=1))])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline prepare crash",
            request_id="prepare-crash",
            budget=sampled_budget(),
        )

    assert harness.prepare.await_count == 1
    assert harness.execute.await_count == harness.executor.calls == 0
    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "runtime_error"
    assert turn.usage == Usage(input_tokens=1)
    calls = [item.content for item in turn.items if isinstance(item.content, ToolCallContent)]
    results = [item.content for item in turn.items if isinstance(item.content, ToolResultContent)]
    assert len(calls) == len(results) == 1
    assert results[0].call_id == calls[0].call_id and results[0].outcome == "cancelled"
    assert results[0].error is not None and results[0].error.code == "action_not_started"
    assert not any(
        isinstance(item.content, TrustedActionApprovalRequestContent) for item in turn.items
    )
    plan_id = trusted_action_invocation_id(thread.thread_id, turn.turn_id, calls[0])
    assert harness.router.status(plan_id).state == "denied"
    assert_settled(turn)
    assert len(provider.requests) == provider.closed_streams == 1
    assert replay(await harness.store.events(thread.thread_id)) == await harness.store.get_thread(
        thread.thread_id
    )


def unfinished_attempt_write() -> list[ProviderEvent]:
    start = attempt_start()
    step = write_step(Usage(input_tokens=TURN_TOKEN_LIMIT + 1))
    step[0] = ResponseStarted(response_id="response-1")
    return [
        start,
        *step[:-1],
        observed(
            start,
            completeness="complete",
            input_tokens=TURN_TOKEN_LIMIT + 1,
            output_tokens=0,
        ),
    ]


async def test_incomplete_stream_keeps_provider_failure_and_known_usage(
    action_harness: ActionHarness,
) -> None:
    harness = action_harness
    provider = ScriptedProvider([unfinished_attempt_write()])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline incomplete stream",
            request_id="incomplete",
            budget=sampled_budget(),
        )

    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "provider_stream_incomplete"
    assert turn.usage == Usage(input_tokens=TURN_TOKEN_LIMIT + 1)
    assert turn.model_attempts[0].status == "failed"
    assert_not_dispatched(harness, turn)
    assert len(provider.requests) == provider.closed_streams == 1


async def test_malformed_tail_takes_priority_over_sampled_token_budget(
    action_harness: ActionHarness,
) -> None:
    harness = action_harness
    events = write_step(Usage(input_tokens=TURN_TOKEN_LIMIT + 1))
    events.append(ResponseStarted(response_id="invalid-after-terminal"))
    provider = ScriptedProvider([events])
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        turn = await runtime.run_turn(
            thread.thread_id,
            "offline malformed tail",
            request_id="malformed-tail",
            budget=sampled_budget(),
        )

    assert turn.status is TurnStatus.FAILED
    assert turn.error is not None and turn.error.code == "invalid_provider_output"
    assert turn.usage == Usage(input_tokens=TURN_TOKEN_LIMIT + 1)
    assert_not_dispatched(harness, turn)
    assert len(provider.requests) == provider.closed_streams == 1


class PausedAfterUsageProvider(ScriptedProvider):
    """在已知用量落账后阻塞流尾，让原取消与期限入口决定终态。"""

    def __init__(self) -> None:
        super().__init__([unfinished_attempt_write()])
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, request: ModelRequest, cancel: CancelToken):
        async with aclosing(super().stream(request, cancel)) as events:
            async for event in events:
                yield event
                if isinstance(event, ModelUsageObserved):
                    self.waiting.set()
                    await cancel.run(self.release.wait())


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
async def test_stop_before_stream_close_preserves_known_usage_and_no_dispatch(
    action_harness: ActionHarness, monkeypatch, stop: str
) -> None:
    harness = action_harness
    provider = PausedAfterUsageProvider()
    deadlines = capture_deadlines(monkeypatch, bounded_run_module)
    async with AgentRuntime(
        harness.store, provider, ToolGateway(governed=harness.gateway)
    ) as runtime:
        thread = await runtime.create_thread(str(harness.root))
        task = asyncio.create_task(
            runtime.run_turn(
                thread.thread_id,
                "offline stop conservation",
                request_id="stopped-stream",
                budget=sampled_budget(),
            )
        )
        await asyncio.wait_for(provider.waiting.wait(), 5)
        if stop == "cancel":
            active = (await harness.store.get_thread(thread.thread_id)).active_turn_id
            assert active is not None
            await runtime.cancel(thread.thread_id, active)
        else:
            deadlines[-1].reschedule(asyncio.get_running_loop().time())
        turn = await asyncio.wait_for(task, 5)

    assert turn.status is (TurnStatus.CANCELLED if stop == "cancel" else TurnStatus.FAILED)
    assert turn.error is not None
    assert turn.error.code == ("cancelled" if stop == "cancel" else "time_budget_exceeded")
    assert turn.usage == Usage(input_tokens=TURN_TOKEN_LIMIT + 1)
    assert all(attempt.status != "running" for attempt in turn.model_attempts)
    assert_not_dispatched(harness, turn)
    assert len(provider.requests) == provider.closed_streams == 1
    assert replay(await harness.store.events(thread.thread_id)) == await harness.store.get_thread(
        thread.thread_id
    )
