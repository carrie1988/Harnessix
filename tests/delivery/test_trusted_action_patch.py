from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.artifacts.contracts import ArtifactRef
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.delivery.contracts import WorkspaceTransactionRecord
from harnessix.delivery.planner import _target_kind
from harnessix.delivery.rollback_action import (
    WorkspaceRollbackInput,
    build_workspace_rollback_definition,
)
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.trusted_action import (
    PRODUCT_ACTION_SOURCE,
    WORKSPACE_PATCH_TOOL,
    WorkspacePatchActionExecutor,
    WorkspacePatchTransactionPlanner,
    WorkspaceRootResolver,
    build_workspace_patch_definition,
    workspace_patch_descriptor,
)
from harnessix.delivery.trusted_action_contracts import (
    MAX_WORKSPACE_PATCH_INPUT_BYTES,
    WorkspaceActionReviewRecord,
    WorkspacePatchFile,
    WorkspacePatchInput,
    parse_workspace_action_review,
)
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome, ToolDescriptor
from harnessix.execution.contracts import canonical_digest
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.models.contracts import (
    ProviderEvent,
    ResponseCompleted,
    ResponseStarted,
    ToolCallCompleted,
)
from harnessix.models.scripted import ScriptedProvider
from harnessix.patches.contracts import ExactEdit
from harnessix.product_actions.action_composition import (
    build_fixed_product_action_environment,
    build_product_action_composition,
)
from harnessix.product_config.action_contracts import build_product_action_config
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.approvals import tool_fingerprint
from harnessix.thread.models import (
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix.tools.runtime import CodingToolRuntime
from harnessix.trusted_actions.contracts import (
    ActionRouteSnapshot,
    CodingActionInvocation,
    build_trusted_tool_binding,
)
from harnessix.trusted_actions.router import TrustedActionDefinition, TrustedActionRouter
from harnessix.trusted_actions.store import SQLiteActionAuditStore
from harnessix.workspace.contracts import WorkspaceLease
from harnessix.workspace.leases import WorkspaceLeaseStore
from tests.agent.helpers import answer
from tests.support.workspace_transactions import history_reader, patch_context, snapshot_ports


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _proposal() -> WorkspacePatchInput:
    return WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="replace",
                path="src/modified.py",
                expected_sha256=_sha("old\n"),
                content="new\n",
                mode=0o644,
            ),
            WorkspacePatchFile(
                operation="create",
                path="src/新增.py",
                content="print('新增')\n",
                mode=0o644,
            ),
            WorkspacePatchFile(
                operation="delete",
                path="tests/deleted.txt",
                expected_sha256=_sha("remove\n"),
            ),
        )
    )


def _action_step(proposal: WorkspacePatchInput) -> list[ProviderEvent]:
    return [
        ResponseStarted(response_id="patch-response"),
        ToolCallCompleted(
            call_id="patch-call",
            tool=WORKSPACE_PATCH_TOOL,
            arguments=proposal.model_dump(mode="json"),
        ),
        ResponseCompleted(finish_reason="tool_calls"),
    ]


def _approval(turn: Turn) -> TrustedActionApprovalRequestContent:
    return next(
        item.content
        for item in turn.items
        if isinstance(item.content, TrustedActionApprovalRequestContent)
    )


def _planned_action(
    root: Path,
    parent: Path,
    proposal: WorkspacePatchInput,
    *,
    descriptor: ToolDescriptor | None = None,
) -> tuple[
    TrustedActionRouter,
    WorkspacePatchActionExecutor,
    WorkspacePatchTransactionPlanner,
    SQLiteExecutionPlanStore,
    SQLiteActionAuditStore,
    SQLiteWorkspaceTransactionStore,
    WorkspaceLeaseStore,
    ActionRouteSnapshot,
]:
    environment = build_fixed_product_action_environment(root)
    transactions = SQLiteWorkspaceTransactionStore(parent / "delivery")
    plans = SQLiteExecutionPlanStore(parent / "plans.db", read_blob=history_reader(transactions))
    audit = SQLiteActionAuditStore(parent / "audit.db", read_blob=history_reader(transactions))
    leases = WorkspaceLeaseStore(parent / "leases.db")
    router = TrustedActionRouter(
        plans=plans,
        audit=audit,
        workspace_root=environment.workspace_root,
        snapshot_ports=snapshot_ports(transactions),
    )
    definition = build_workspace_patch_definition(
        transactions,
        leases,
        environment.workspace_root,
    )
    if descriptor is not None:
        # 用既有成对Schema/Decoder端口登记冻结旧合同，不绕过原注册摘要校验。
        original = definition.binding
        definition = replace(
            definition,
            input_schema=descriptor.input_schema,
            decode_arguments=lambda value: WorkspacePatchInput.model_validate_json(
                json.dumps(value)
            ),
            binding=build_trusted_tool_binding(
                source=original.source,
                source_id=original.source_id,
                tool=descriptor.name,
                tool_version=descriptor.version,
                tool_fingerprint=tool_fingerprint(descriptor),
                input_schema_sha256=canonical_digest(descriptor.input_schema),
                effect_class=original.effect_class,
                risk_level=original.risk_level,
                recovery_mode=original.recovery_mode,
                executor_id=original.executor_id,
            ),
        )
    assert isinstance(definition.executor, WorkspacePatchActionExecutor)
    router.register(definition)
    descriptor = descriptor or workspace_patch_descriptor()
    route = router.plan(
        CodingActionInvocation(
            invocation_id=uuid4(),
            source="builtin",
            source_id=PRODUCT_ACTION_SOURCE,
            tool=descriptor.name,
            tool_version=descriptor.version,
            tool_fingerprint=tool_fingerprint(descriptor),
            arguments=proposal.model_dump(mode="json"),
            idempotency_key=_sha("planned-action" + str(parent)),
        ),
        patch_context(environment.context(str(root)), transactions),
    )
    planner = WorkspacePatchTransactionPlanner(transactions, environment.workspace_root)
    planner.prepare(route.plan, proposal)
    router.decide(
        route.plan.execution.plan_id,
        ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="reviewer"),
    )
    return (
        router,
        definition.executor,
        planner,
        plans,
        audit,
        transactions,
        leases,
        route,
    )


def test_workspace_patch_input_rejects_ambiguous_operations_and_total_budget() -> None:
    with pytest.raises(ValidationError):
        WorkspacePatchFile(operation="create", path="a.py", expected_sha256="0" * 64)
    with pytest.raises(ValidationError):
        WorkspacePatchFile(
            operation="delete",
            path="a.py",
            expected_sha256="0" * 64,
            content="unexpected",
        )
    with pytest.raises(ValidationError):
        WorkspacePatchInput(
            files=(
                WorkspacePatchFile(operation="create", path="a.py", content="a", mode=0o644),
                WorkspacePatchFile(operation="create", path="a.py", content="b", mode=0o644),
            )
        )
    with pytest.raises(ValidationError):
        WorkspacePatchInput(
            files=(
                WorkspacePatchFile(
                    operation="create",
                    path="large.py",
                    content="界" * (MAX_WORKSPACE_PATCH_INPUT_BYTES // 3 + 1),
                    mode=0o644,
                ),
            )
        )


async def test_exact_edit_preserves_unread_file_content_and_mode(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "app.py"
    # 按原样写入：Windows文本模式会把换行改成CRLF，与期望摘要不一致。
    target.write_text("prefix\nold = True\nsuffix\n", encoding="utf-8", newline="")
    mode = target.stat().st_mode & 0o777
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="edit",
                path="app.py",
                expected_sha256=_sha("prefix\nold = True\nsuffix\n"),
                edits=(ExactEdit(old_text="old = True", new_text="old = False"),),
            ),
        )
    )
    router, _, _, plans, audit, transactions, leases, route = _planned_action(
        root, tmp_path, proposal
    )

    outcome = await router.execute(route.plan.execution.plan_id)

    assert outcome.kind == "succeeded"
    assert target.read_text(encoding="utf-8") == "prefix\nold = False\nsuffix\n"
    assert target.stat().st_mode & 0o777 == mode
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


CRLF_SOURCE = "def f():\r\n    a = 1\r\n    b = 2\r\n"


def _crlf_edit(root: Path, old_text: str, new_text: str) -> WorkspacePatchInput:
    """在CRLF文件上的一处edit；expected_sha256按文件的真实字节计算。"""
    root.mkdir()
    (root / "app.py").write_text(CRLF_SOURCE, encoding="utf-8", newline="")
    return WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="edit",
                path="app.py",
                expected_sha256=_sha(CRLF_SOURCE),
                edits=(ExactEdit(old_text=old_text, new_text=new_text),),
            ),
        )
    )


async def test_exact_edit_on_a_crlf_file_matches_lf_text_and_keeps_crlf(tmp_path: Path) -> None:
    # 回归（Beta RT-06）：模型发回的多行old_text是LF换行；事务的前后像摘要仍绑定真实字节。
    root = tmp_path / "workspace"
    proposal = _crlf_edit(root, "    a = 1\n    b = 2\n", "    a = 10\n    b = 20\n    c = 30\n")
    router, _, _, plans, audit, transactions, leases, route = _planned_action(
        root, tmp_path, proposal
    )
    after = "def f():\r\n    a = 10\r\n    b = 20\r\n    c = 30\r\n"
    [mutation] = transactions.load(route.plan.execution.plan_id).plan.mutations
    assert (mutation.before.sha256, mutation.after.sha256) == (_sha(CRLF_SOURCE), _sha(after))

    outcome = await router.execute(route.plan.execution.plan_id)

    assert outcome.kind == "succeeded"
    assert (root / "app.py").read_bytes() == after.encode()
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


def test_exact_edit_rejects_ambiguous_anchor_without_preparing_effect(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "app.py"
    target.write_text("same\nsame\n", encoding="utf-8", newline="")
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="edit",
                path="app.py",
                expected_sha256=_sha("same\nsame\n"),
                edits=(ExactEdit(old_text="same", new_text="changed"),),
            ),
        )
    )

    with pytest.raises(KernelError) as ambiguous:
        _planned_action(root, tmp_path, proposal)

    assert ambiguous.value.code == "patch_ambiguous_context"
    assert target.read_text(encoding="utf-8") == "same\nsame\n"


@pytest.mark.parametrize("size", [64, 1023, 1024])
def test_full_replace_rejects_unexplained_truncation_at_all_file_sizes(
    tmp_path: Path, size: int
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    before = "a" * size
    target = root / "app.py"
    target.write_text(before, encoding="utf-8", newline="")
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="replace",
                path="app.py",
                expected_sha256=_sha(before),
                content="class Partial:\n    pass\n",
                mode=0o644,
            ),
        )
    )

    with pytest.raises(KernelError) as unsafe:
        _planned_action(root, tmp_path, proposal)

    assert unsafe.value.code == "workspace_patch_unsafe_full_replace"
    assert target.read_text(encoding="utf-8") == before


def test_exact_edit_supports_files_above_managed_patch_limit(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    before = "a" * 1_100_000 + "\nneedle\n"
    (root / "large.py").write_text(before, encoding="utf-8", newline="")
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="edit",
                path="large.py",
                expected_sha256=_sha(before),
                edits=(ExactEdit(old_text="needle", new_text="changed"),),
            ),
        )
    )

    _, _, _, plans, audit, transactions, leases, _ = _planned_action(root, tmp_path, proposal)

    assert len(transactions.blob(_sha(before.replace("needle", "changed")))) == len(before) + 1
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


def test_exact_edit_rejects_files_beyond_model_digest_limit(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    before = "a" * 2_100_000 + "\nneedle\n"
    (root / "large.py").write_text(before, encoding="utf-8", newline="")
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="edit",
                path="large.py",
                expected_sha256=_sha(before),
                edits=(ExactEdit(old_text="needle", new_text="changed"),),
            ),
        )
    )

    with pytest.raises(KernelError) as too_large:
        _planned_action(root, tmp_path, proposal)

    assert too_large.value.code == "patch_limit_exceeded"


def test_workspace_patch_public_schemas_match_runtime_contracts() -> None:
    root = Path(__file__).parents[2] / "spec"
    assert (
        json.loads((root / "workspace-patch-input-v2.schema.json").read_text(encoding="utf-8"))
        == WorkspacePatchInput.model_json_schema()
    )
    assert (
        json.loads(
            (root / "workspace-action-review-record-v1.schema.json").read_text(encoding="utf-8")
        )
        == TypeAdapter(WorkspaceActionReviewRecord).json_schema()
    )


async def test_workspace_patch_approval_under_another_contract_is_not_rebound_or_executed(
    tmp_path: Path,
) -> None:
    """另一个工具合同版本下真实持久的批准，不能被当前Descriptor重绑定或执行。"""

    root = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/modified.py").write_bytes(b"old\n")
    (root / "tests/deleted.txt").write_bytes(b"remove\n")
    # 只换版本号的同名Descriptor：工具指纹随之不同，代表批准之后工具合同发生了变化。
    other_contract = workspace_patch_descriptor().model_copy(
        update={"version": "harnessix.workspace-patch/other-contract"}
    )
    assert tool_fingerprint(other_contract) != tool_fingerprint(workspace_patch_descriptor())
    old, _, _, plans, audit, transactions, leases, route = _planned_action(
        root, tmp_path, _proposal(), descriptor=other_contract
    )
    plan_id = route.plan.execution.plan_id
    approval = old.approval(plan_id)
    original_route = old.status(plan_id)
    original_events = old.events(plan_id)
    original_transaction = transactions.load(plan_id)
    environment = build_fixed_product_action_environment(root)
    current = TrustedActionRouter(
        plans=plans,
        audit=audit,
        workspace_root=environment.workspace_root,
        snapshot_ports=snapshot_ports(transactions),
    )
    current.register(
        build_workspace_patch_definition(transactions, leases, environment.workspace_root)
    )
    with pytest.raises(KernelError, match="绑定已经变化") as changed:
        await current.execute(plan_id)
    assert changed.value.code == "trusted_tool_contract_changed"
    with pytest.raises(KernelError) as old_invocation:
        current.plan(
            route.plan.invocation, patch_context(environment.context(str(root)), transactions)
        )
    assert old_invocation.value.code == "trusted_tool_contract_changed"
    # 保持原Invocation ID但换成新指纹，仍不能覆盖已持久的旧批准与计划。
    with pytest.raises(KernelError) as rebound:
        current.plan(
            route.plan.invocation.model_copy(
                update={
                    "tool_version": workspace_patch_descriptor().version,
                    "tool_fingerprint": tool_fingerprint(workspace_patch_descriptor()),
                }
            ),
            patch_context(environment.context(str(root)), transactions),
        )
    assert rebound.value.code == "action_invocation_conflict"
    assert current.status(plan_id) == original_route
    assert current.events(plan_id) == original_events
    assert current.approval(plan_id) == approval
    assert transactions.load(plan_id) == original_transaction
    assert (root / "src/modified.py").read_bytes() == b"old\n"
    assert (root / "tests/deleted.txt").read_bytes() == b"remove\n"
    assert not (root / "src/新增.py").exists()


async def test_agent_patch_review_approval_delivery_and_artifact_are_one_bound_chain(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/modified.py").write_bytes(b"old\n")
    (root / "tests/deleted.txt").write_bytes(b"remove\n")
    proposal = _proposal()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    confirmation_lost = False

    def lose_first_review_confirmation(point: str) -> None:
        nonlocal confirmation_lost
        if point == "action_review.after_commit" and not confirmation_lost:
            confirmation_lost = True
            raise OSError("模拟Action Review提交确认丢失")

    artifacts = SQLiteArtifactStore(sessions, fault=lose_first_review_confirmation)
    environment = build_fixed_product_action_environment(root)
    transactions = SQLiteWorkspaceTransactionStore(tmp_path / "delivery")
    plans = SQLiteExecutionPlanStore(tmp_path / "plans.db", read_blob=history_reader(transactions))
    audit = SQLiteActionAuditStore(tmp_path / "audit.db", read_blob=history_reader(transactions))
    leases = WorkspaceLeaseStore(tmp_path / "leases.db")
    router = TrustedActionRouter(
        plans=plans,
        audit=audit,
        workspace_root=environment.workspace_root,
        snapshot_ports=snapshot_ports(transactions),
    )
    provider = ScriptedProvider([_action_step(proposal), answer("修改完成")])

    async with CodingToolRuntime(root, artifacts=artifacts) as tools:
        composition = build_product_action_composition(
            build_product_action_config(),
            environment,
            router,
            transactions,
            leases,
            artifacts,
            artifact_workspace_scope=tools.workspace_scope,
        )
        assert composition.gateway is not None
        assert [item.name for item in composition.catalog.definitions()] == [
            WORKSPACE_PATCH_TOOL,
            "rollback_workspace_patch",
        ]
        async with AgentRuntime(
            sessions,
            provider,
            ToolGateway(direct=tools, governed=composition.gateway),
            artifacts=artifacts,
        ) as runtime:
            thread = await runtime.create_thread(str(root))
            waiting = await runtime.run_turn(
                thread.thread_id,
                "完成三个文件变更",
                request_id="trusted-patch",
            )
            request = _approval(waiting)
            assert waiting.status is TurnStatus.WAITING_APPROVAL
            assert request.presentation == "patch_batch"
            assert request.diff_artifact is not None and request.diff_artifact.complete
            page = await artifacts.read(
                thread.thread_id,
                tools.workspace_scope,
                request.diff_artifact.artifact_id,
                limit=200,
            )
            assert page.next_offset is None
            call = next(
                item.content for item in waiting.items if isinstance(item.content, ToolCallContent)
            )
            replayed = await artifacts.publish_action_review(
                thread.thread_id,
                waiting.turn_id,
                call,
                page.text.encode(),
                artifact_id=request.diff_artifact.artifact_id,
                workspace_scope=tools.workspace_scope,
                expected_sequence=(await sessions.get_thread(thread.thread_id)).sequence,
            )
            assert replayed == request.diff_artifact
            with pytest.raises(KernelError) as conflict:
                await artifacts.publish_action_review(
                    thread.thread_id,
                    waiting.turn_id,
                    call,
                    b'{"different":true}\n',
                    artifact_id=request.diff_artifact.artifact_id,
                    workspace_scope=tools.workspace_scope,
                    expected_sequence=(await sessions.get_thread(thread.thread_id)).sequence,
                )
            assert conflict.value.code == "artifact_conflict"
            review = parse_workspace_action_review(page.text.encode())
            assert review.summary.file_count == 3
            assert {item.entry.kind for item in review.entries} == {
                "added",
                "modified",
                "deleted",
            }
            assert "新增.py" in "".join(item.text for item in review.chunks)

            await runtime.reply_approval(
                thread.thread_id,
                waiting.turn_id,
                request.approval_id,
                fingerprint=request.request_fingerprint,
                decision=ApprovalDecision(
                    outcome=ApprovalOutcome.APPROVED,
                    actor="reviewer",
                ),
            )
            completed = await runtime.resume_turn(thread.thread_id, waiting.turn_id)

    result = next(
        item.content for item in completed.items if isinstance(item.content, ToolResultContent)
    )
    assert completed.status is TurnStatus.COMPLETED
    assert confirmation_lost
    assert result.outcome == "succeeded"
    assert result.trusted_action is not None
    assert result.trusted_action.artifact_sha256 == request.diff_artifact.sha256
    assert result.diff_artifact == request.diff_artifact
    assert (root / "src/modified.py").read_text(encoding="utf-8") == "new\n"
    assert (root / "src/新增.py").read_text(encoding="utf-8") == "print('新增')\n"
    assert not (root / "tests/deleted.txt").exists()
    record = transactions.load(request.plan_id)
    assert record.state == "published"
    assert record.plan.source == router.status(request.plan_id).plan.execution.workspace
    assert json.loads(page.text.splitlines()[0])["plan_fingerprint"] == record.plan.fingerprint
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


async def test_review_committed_before_session_approval_is_not_readable(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "app.py").write_bytes(b"old\n")
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="replace",
                path="app.py",
                expected_sha256=_sha("old\n"),
                content="new\n",
                mode=0o644,
            ),
        )
    )
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    artifacts = SQLiteArtifactStore(sessions)
    environment = build_fixed_product_action_environment(root)
    transactions = SQLiteWorkspaceTransactionStore(tmp_path / "delivery")
    plans = SQLiteExecutionPlanStore(tmp_path / "plans.db", read_blob=history_reader(transactions))
    audit = SQLiteActionAuditStore(tmp_path / "audit.db", read_blob=history_reader(transactions))
    leases = WorkspaceLeaseStore(tmp_path / "leases.db")
    router = TrustedActionRouter(
        plans=plans,
        audit=audit,
        workspace_root=environment.workspace_root,
        snapshot_ports=snapshot_ports(transactions),
    )
    injected = False

    def stop_after_review(point: str) -> None:
        nonlocal injected
        if point == "runtime.after_trusted_action_prepare" and not injected:
            injected = True
            raise RuntimeError("模拟Review提交后Session提交前退出")

    async with CodingToolRuntime(root, artifacts=artifacts) as tools:
        composition = build_product_action_composition(
            build_product_action_config(),
            environment,
            router,
            transactions,
            leases,
            artifacts,
            artifact_workspace_scope=tools.workspace_scope,
        )
        assert composition.gateway is not None
        async with AgentRuntime(
            sessions,
            ScriptedProvider([_action_step(proposal)]),
            ToolGateway(direct=tools, governed=composition.gateway),
            artifacts=artifacts,
            fault=stop_after_review,
        ) as runtime:
            thread = await runtime.create_thread(str(root))
            failed = await runtime.run_turn(
                thread.thread_id,
                "修改文件",
                request_id="orphan-review",
            )
            # 改动从未开始，收尾记为未执行（ADR 0175）；孤儿Review照旧不可读。
            assert failed.status is TurnStatus.FAILED
            with sqlite3.connect(sessions.path) as database:
                row = database.execute(
                    "SELECT manifest_json FROM agent_artifacts WHERE purpose='action_review'"
                ).fetchone()
            assert row is not None
            orphan = ArtifactRef.model_validate_json(row[0])
            with pytest.raises(KernelError) as hidden:
                await artifacts.read(
                    thread.thread_id,
                    tools.workspace_scope,
                    orphan.artifact_id,
                )
            assert hidden.value.code == "artifact_not_found"
            assert (root / "app.py").read_text(encoding="utf-8") == "old\n"
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


def test_disabled_patch_is_omitted_without_router_binding(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    sessions = SQLiteSessionStore(tmp_path / "sessions.db")
    artifacts = SQLiteArtifactStore(sessions)
    environment = build_fixed_product_action_environment(root)
    transactions = SQLiteWorkspaceTransactionStore(tmp_path / "delivery")
    plans = SQLiteExecutionPlanStore(tmp_path / "plans.db", read_blob=history_reader(transactions))
    audit = SQLiteActionAuditStore(tmp_path / "audit.db", read_blob=history_reader(transactions))
    leases = WorkspaceLeaseStore(tmp_path / "leases.db")
    router = TrustedActionRouter(
        plans=plans,
        audit=audit,
        workspace_root=environment.workspace_root,
        snapshot_ports=snapshot_ports(transactions),
    )

    composition = build_product_action_composition(
        build_product_action_config(workspace_patch_enabled=False),
        environment,
        router,
        transactions,
        leases,
        artifacts,
        artifact_workspace_scope="0" * 64,
    )

    assert composition.gateway is None
    assert composition.report.capabilities[0].status == "omitted"
    assert composition.report.capabilities[0].reason_code == "disabled"
    assert router.bindings() == ()
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


@pytest.mark.parametrize(
    ("build_definition", "arguments"),
    [
        (build_workspace_patch_definition, _proposal()),
        (build_workspace_rollback_definition, WorkspaceRollbackInput(transaction_id=uuid4())),
    ],
    ids=["patch", "rollback"],
)
def test_resolution_without_parent_history_port_is_refused(
    tmp_path: Path,
    build_definition: Callable[
        [SQLiteWorkspaceTransactionStore, WorkspaceLeaseStore, WorkspaceRootResolver],
        TrustedActionDefinition,
    ],
    arguments: BaseModel,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    environment = build_fixed_product_action_environment(root)
    transactions = SQLiteWorkspaceTransactionStore(tmp_path / "delivery")
    leases = WorkspaceLeaseStore(tmp_path / "leases.db")
    definition = build_definition(transactions, leases, environment.workspace_root)

    with pytest.raises(KernelError) as refused:
        definition.resolve(arguments, environment.context(str(root)))

    assert refused.value.code == "workspace_closure_unavailable"
    transactions.close()
    leases.close()


def test_router_without_parent_history_port_saves_no_patch_route(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    environment = build_fixed_product_action_environment(root)
    transactions = SQLiteWorkspaceTransactionStore(tmp_path / "delivery")
    plans = SQLiteExecutionPlanStore(tmp_path / "plans.db", read_blob=history_reader(transactions))
    audit = SQLiteActionAuditStore(tmp_path / "audit.db", read_blob=history_reader(transactions))
    leases = WorkspaceLeaseStore(tmp_path / "leases.db")
    router = TrustedActionRouter(
        plans=plans, audit=audit, workspace_root=environment.workspace_root
    )
    router.register(
        build_workspace_patch_definition(transactions, leases, environment.workspace_root)
    )
    descriptor = workspace_patch_descriptor()
    invocation = CodingActionInvocation(
        invocation_id=uuid4(),
        source="builtin",
        source_id=PRODUCT_ACTION_SOURCE,
        tool=descriptor.name,
        tool_version=descriptor.version,
        tool_fingerprint=tool_fingerprint(descriptor),
        arguments=_proposal().model_dump(mode="json"),
        idempotency_key=_sha("no-parent-history"),
    )

    with pytest.raises(KernelError) as refused:
        router.plan(invocation, environment.context(str(root)))

    # Resolver的内部码不在公开码表里，Router按固定合同公开为action_plan_failed。
    assert refused.value.code == "action_plan_failed"
    with pytest.raises(KernelError) as missing:
        audit.load(invocation.invocation_id)
    assert missing.value.code == "action_route_not_found"
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


async def test_workspace_lease_contention_never_starts_effect_and_reconciles_failed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="create",
                path="created.txt",
                content="content\n",
                mode=0o644,
            ),
        )
    )
    router, _, planner, plans, audit, transactions, leases, route = _planned_action(
        root, tmp_path, proposal
    )
    record = planner.load(route.plan, proposal)
    competing = leases.acquire(record.plan.source.workspace_id, "other-owner", ttl_seconds=60)

    outcome = await router.execute(record.transaction_id)

    assert outcome.kind == "unknown"
    assert transactions.load(record.transaction_id).state == "prepared"
    assert not (root / "created.txt").exists()
    leases.release(competing)
    reconciled = await router.reconcile(record.transaction_id)
    assert reconciled.kind == "failed"
    assert reconciled.error_code == "delivery_not_applied"
    assert router.status(record.transaction_id).state == "failed"
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


async def test_cancel_between_members_keeps_prefix_and_reconcile_never_replays(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    proposal = WorkspacePatchInput(
        files=tuple(
            WorkspacePatchFile(
                operation="create",
                path=path,
                content=f"{path}\n",
                mode=0o644,
            )
            for path in ("a.txt", "b.txt")
        )
    )
    router, executor, planner, plans, audit, transactions, leases, route = _planned_action(
        root, tmp_path, proposal
    )
    record = planner.load(route.plan, proposal)
    original = executor._runtime.publish_next

    def cancel_after_first(
        transaction_id: UUID,
        workspace_root: str | Path,
        *,
        approval_fingerprint: str,
        lease: WorkspaceLease,
    ) -> WorkspaceTransactionRecord:
        current = original(
            transaction_id,
            workspace_root,
            approval_fingerprint=approval_fingerprint,
            lease=lease,
        )
        if current.cursor == 1:
            task = asyncio.current_task()
            assert task is not None
            task.cancel()
        return current

    monkeypatch.setattr(executor._runtime, "publish_next", cancel_after_first)
    with pytest.raises(asyncio.CancelledError):
        await router.execute(record.transaction_id)

    interrupted = transactions.load(record.transaction_id)
    assert interrupted.state == "publishing" and interrupted.cursor == 1
    assert (root / "a.txt").read_text(encoding="utf-8") == "a.txt\n"
    assert not (root / "b.txt").exists()
    reconciled = await router.reconcile(record.transaction_id)
    assert reconciled.kind == "manual_intervention"
    assert reconciled.error_code == "delivery_partial_effect"
    assert not (root / "b.txt").exists()
    assert router.status(record.transaction_id).state == "manual_intervention"
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


async def test_post_approval_source_drift_fails_before_router_claim_or_effect(
    tmp_path: Path,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    target = root / "target.txt"
    target.write_bytes(b"before\n")
    proposal = WorkspacePatchInput(
        files=(
            WorkspacePatchFile(
                operation="replace",
                path="target.txt",
                expected_sha256=_sha("before\n"),
                content="approved\n",
                mode=0o644,
            ),
        )
    )
    router, _, planner, plans, audit, transactions, leases, route = _planned_action(
        root, tmp_path, proposal
    )
    record = planner.load(route.plan, proposal)
    target.write_text("external\n", encoding="utf-8")

    stale = await router.execute(record.transaction_id)

    # 确定没有效果的失败：未Claim Operation、事务仍为prepared、目标保持外部编辑后的内容。
    assert (stale.kind, stale.error_code) == ("failed", "execution_plan_stale")
    assert router.status(record.transaction_id).state == "failed"
    assert audit.operations() == ()
    assert transactions.load(record.transaction_id).state == "prepared"
    assert target.read_text(encoding="utf-8") == "external\n"
    transactions.close()
    leases.close()
    plans.close()
    audit.close()


def test_target_kind_is_observed_the_same_way_on_every_host(tmp_path: Path) -> None:
    """规划前先看清目标是文件、目录还是不存在：与操作不符的都是可修正的拒绝。

    Windows以前不做这一步；目录在所有平台上都没有被认出来。两种情况下严格规划器的失败
    都被记为未知效果并停掉整轮（0.10.0b15、0.10.0b16修复）。
    """

    host = "windows" if os.name == "nt" else "posix"
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/app.py").write_bytes(b"x\n")
    assert _target_kind(tmp_path, "pkg/app.py", host) == "file"
    assert _target_kind(tmp_path, "pkg/missing.py", host) == "missing"
    assert _target_kind(tmp_path, "nodir/missing.py", host) == "missing"
    assert _target_kind(tmp_path, "pkg", host) == "directory"
    other = "posix" if host == "windows" else "windows"
    assert _target_kind(tmp_path, "pkg/app.py", other) is None
