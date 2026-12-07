"""MCP Server明确报告的错误结果经真实Runtime交给模型，本轮继续（ADR 0127第3版）。"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel, JsonValue

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.domain.models import (
    ApprovalDecision,
    ApprovalOutcome,
    EffectClass,
    RiskLevel,
    ToolDescriptor,
)
from harnessix.execution.contracts import canonical_digest
from harnessix.mcp.schema import McpToolArguments
from harnessix.models.contracts import ResponseCompleted, ResponseStarted, ToolCallCompleted
from harnessix.models.scripted import ScriptedProvider
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.models import ToolResultContent, TurnStatus
from harnessix.trusted_actions.agent_gateway import RouterBackedAgentActionGateway
from harnessix.trusted_actions.contracts import (
    ActionExecutionOutcome,
    ActionRoutePlan,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import (
    ResolvedAction,
    TrustedActionDefinition,
    canonical_action_resource,
)
from tests.agent.helpers import answer
from tests.agent.test_trusted_action_runtime import approval
from tests.trusted_actions.test_agent_gateway import runtime_context
from tests.trusted_actions.test_router import router


def error_body(*, is_error: bool = True) -> dict[str, JsonValue]:
    return {
        "spec_version": "harnessix.mcp-tool-call-output/v1",
        "content": [{"type": "text", "text": "branch main is protected"}],
        "structured_content": None,
        "is_error": is_error,
    }


class ServerError:
    """像MCP执行器那样交回Server明确报告的错误；Server明确报错后不得对账。"""

    def __init__(self, body: dict[str, JsonValue]) -> None:
        self.body = body
        self.calls = 0
        self.reconciliations = 0
        self.plan_id = None

    async def execute(self, plan: ActionRoutePlan, arguments: BaseModel) -> ActionExecutionOutcome:
        assert isinstance(arguments, McpToolArguments)
        self.calls += 1
        self.plan_id = plan.execution.plan_id
        return ActionExecutionOutcome(
            kind="failed",
            output=self.body,
            external_action_id=plan.external_action_id,
            error_code="mcp_tool_error",
        )

    async def reconcile(self, *_args: object) -> ActionExecutionOutcome:
        self.reconciliations += 1
        raise AssertionError("Server明确报错是确定的结论，不得对账")


def mcp_gateway(root: Path, executor: ServerError, *, read_only: bool):
    descriptor = ToolDescriptor(
        name="mcp.push",
        version="1",
        description="把提交推送到远端",
        input_schema=McpToolArguments.model_json_schema(),
        effect_class=EffectClass.READ_ONLY if read_only else EffectClass.IDEMPOTENT_WRITE,
        risk_level=RiskLevel.LOW if read_only else RiskLevel.HIGH,
        requires_idempotency=False,
        requires_approval=not read_only,
        supports_reconciliation=not read_only,
    )
    binding = build_trusted_tool_binding(
        source="mcp",
        source_id="test-server",
        tool=descriptor.name,
        tool_version=descriptor.version,
        tool_fingerprint=tool_fingerprint(descriptor),
        input_schema_sha256=canonical_digest(descriptor.input_schema),
        effect_class=descriptor.effect_class,
        risk_level=descriptor.risk_level,
        recovery_mode="none" if read_only else "external_reconcile",
        executor_id="mcp." + "a" * 32,
    )
    actions, plans, audit = router(root)
    actions.register(
        TrustedActionDefinition(
            binding,
            McpToolArguments,
            lambda *_: ResolvedAction(
                resources=(
                    canonical_action_resource(
                        kind="external",
                        access="read" if read_only else "write",
                        identifier={"service": "test"},
                    ),
                )
            ),
            executor,
        )
    )
    gateway = RouterBackedAgentActionGateway(
        actions,
        (descriptor,),
        lambda *_: runtime_context(root),
        source="mcp",
        source_id="test-server",
    )
    return descriptor, gateway, actions, plans, audit


@pytest.mark.parametrize("read_only", [True, False])
@pytest.mark.parametrize("is_error", [True, False])
async def test_server_error_result_reaches_the_model_and_the_turn_continues(
    tmp_path: Path, read_only: bool, is_error: bool
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    executor = ServerError(error_body(is_error=is_error))
    descriptor, gateway, actions, plans, audit = mcp_gateway(root, executor, read_only=read_only)
    store = SQLiteSessionStore(tmp_path / "session.db")
    provider = ScriptedProvider(
        [
            [
                ResponseStarted(response_id="mcp-response"),
                ToolCallCompleted(
                    call_id="mcp-call", tool=descriptor.name, arguments={"branch": "main"}
                ),
                ResponseCompleted(finish_reason="tool_calls"),
            ],
            answer("处理结束"),
        ]
    )
    try:
        async with AgentRuntime(store, provider, ToolGateway(governed=gateway)) as runtime:
            thread = await runtime.create_thread(str(root))
            turn = await runtime.run_turn(thread.thread_id, "推送提交", request_id="mcp-error")
            if not read_only:
                request = approval(turn)
                await runtime.reply_approval(
                    thread.thread_id,
                    turn.turn_id,
                    request.approval_id,
                    fingerprint=request.request_fingerprint,
                    decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="mcp-test"),
                )
                turn = await runtime.resume_turn(thread.thread_id, turn.turn_id)
            results = [
                item.content for item in turn.items if isinstance(item.content, ToolResultContent)
            ]
            assert len(results) == 1 and results[0].error is not None
            assert results[0].outcome == "failed"
            assert results[0].trusted_action.state == "failed"
            if is_error:
                # 错误结果原样交给模型，说明告诉模型去看output。
                assert results[0].error.code == "mcp_tool_error"
                assert results[0].output == error_body()
                assert "error result is in output" in results[0].error.message
            else:
                # 带着正文却不是错误结果：正文不公开，只剩内容错误码。
                assert results[0].error.code == "action_failure_output_invalid"
                assert results[0].output is None
            # 确定的失败：本轮继续，模型在下一次请求里看到这条结果。
            assert turn.status is TurnStatus.COMPLETED
            assert len(provider.requests) == 2
            assert any(
                isinstance(item.content, ToolResultContent) and item.content == results[0]
                for item in provider.requests[-1].history
            )
            assert executor.calls == 1 and executor.reconciliations == 0
            assert executor.plan_id is not None
            assert actions.status(executor.plan_id).state == "failed"
    finally:
        plans.close()
        audit.close()
