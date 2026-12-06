"""升级前规划、升级后批准的命令：不执行，以“计划已过期”结束（ADR 0142修订2）。

247上的真实复现（0.10.0b63→b64候选，bwrap与真实终端界面）：b63规划的host_command停在待审批时
界面被关掉；升级后批准它，执行器在Claim之后才发现Owner实现摘要变了，Route由`running`进入
`unknown`，界面显示“操作结果无法确认”，而命令根本没有运行。

这里用两段“进程生命”模拟升级：同一状态目录先由旧Owner规划并停在待审批，再把Owner实现摘要换成
另一个值（相当于升级改了Owner源码）重新装配产品后批准。命令经真实POSIX Process Owner执行；
沙箱变体用只透传参数的假bubblewrap，任何POSIX宿主都能运行。
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import AsyncIterator, Sequence
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest

from harnessix.agent.runtime import AgentRuntime
from harnessix.agent.tool_gateway import ToolGateway
from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome
from harnessix.execution.contracts import canonical_digest
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.models.contracts import ResponseCompleted, ResponseStarted, ToolCallCompleted
from harnessix.models.scripted import ScriptedProvider
from harnessix.processes import supervisor_capabilities
from harnessix.processes.supervision_planner import build_process_capability
from harnessix.processes.supervisor import PosixProcessSupervisor
from harnessix.product_actions.action_composition import (
    build_fixed_product_action_environment,
    build_product_action_composition,
)
from harnessix.product_actions.native_process import native_tool_name, probe_native_process_profile
from harnessix.product_actions.native_sandbox import NativeSandboxSite
from harnessix.product_actions.process_action import build_product_process_definition
from harnessix.product_actions.process_profile import probe_product_process_profile
from harnessix.product_config.action_contracts import (
    ProductNativeProcessProfile,
    build_product_action_config,
)
from harnessix.sandbox.native_contracts import HostSandboxProbeV2
from harnessix.sandbox.native_probe import probe_native_sandbox
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import (
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix.tools.runtime import CodingToolRuntime
from harnessix.trusted_actions.contracts import CodingActionInvocation
from harnessix.trusted_actions.router import ActionPlanningContext, TrustedActionRouter
from harnessix.trusted_actions.store import SQLiteActionAuditStore
from harnessix.workspace.leases import WorkspaceLeaseStore
from tests.agent.helpers import answer
from tests.product_actions.test_native_process_profile import native_profile
from tests.product_actions.test_native_sandbox_profile import _PASSTHROUGH
from tests.product_actions.test_process_action import (
    _fake_engine,
    _NoSecrets,
    _probe_runner,
    _profile,
    _TerminalRuntime,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="使用POSIX Process Owner")
_UPGRADED_OWNER = canonical_digest("owner-implementation-after-upgrade")


@dataclass
class _Lifetime:
    agent: AgentRuntime
    router: TrustedActionRouter
    owner_digest: str


def _command_step(call_id: str, profile: ProductNativeProcessProfile, cmd: str) -> list[Any]:
    reason = {"reason": "测试：需要在沙箱外执行"} if profile.backend == "host" else {}
    return [
        ResponseStarted(response_id=f"{call_id}-response"),
        ToolCallCompleted(
            call_id=call_id,
            tool=native_tool_name(profile),
            arguments={"profile": profile.profile_id, "cmd": cmd} | reason,
        ),
        ResponseCompleted(finish_reason="tool_calls"),
    ]


@asynccontextmanager
async def _lifetime(
    root: Path,
    profile: ProductNativeProcessProfile,
    steps: list[list[Any]],
    *,
    responder: bool = True,
    **probe_options: Any,
) -> AsyncIterator[_Lifetime]:
    """一次进程生命：同一状态目录上装配Owner、产品Action与Agent Runtime，退出时全部关闭。"""
    workspace = root / "workspace"
    async with PosixProcessSupervisor(root / "owner") as supervisor:
        if callable(probe_options.get("site")):
            probe_options["site"] = probe_options["site"](workspace)
        probe = probe_native_process_profile(profile, supervisor, **probe_options)
        assert probe.verified is not None
        with ExitStack() as cleanup:
            sessions = SQLiteSessionStore(root / "sessions.db")
            artifacts = SQLiteArtifactStore(sessions)
            environment = build_fixed_product_action_environment(workspace)
            plans = SQLiteExecutionPlanStore(root / "plans.db")
            audit = SQLiteActionAuditStore(root / "audit.db")
            transactions = SQLiteWorkspaceTransactionStore(root / "delivery")
            leases = WorkspaceLeaseStore(root / "leases.db")
            for store in (plans, audit, transactions, leases):
                cleanup.callback(store.close)
            router = TrustedActionRouter(
                plans=plans, audit=audit, workspace_root=environment.workspace_root
            )
            async with CodingToolRuntime(workspace, artifacts=artifacts) as tools:
                composition = build_product_action_composition(
                    build_product_action_config(
                        workspace_patch_enabled=False, native_process_profiles=(profile,)
                    ),
                    environment,
                    router,
                    transactions,
                    leases,
                    artifacts,
                    artifact_workspace_scope=tools.workspace_scope,
                    native_probes=(probe,),
                )
                assert composition.gateway is not None
                async with AgentRuntime(
                    sessions,
                    ScriptedProvider(steps),
                    ToolGateway(direct=tools, governed=composition.gateway),
                    artifacts=artifacts,
                    approval_responder=composition.approval_responder if responder else None,
                ) as agent:
                    yield _Lifetime(agent, router, supervisor.capability.digest)


def _approvals(turn: Turn) -> list[TrustedActionApprovalRequestContent]:
    return [
        item.content
        for item in turn.items
        if isinstance(item.content, TrustedActionApprovalRequestContent)
    ]


def _results(turn: Turn) -> list[ToolResultContent]:
    return [item.content for item in turn.items if isinstance(item.content, ToolResultContent)]


async def _approve(
    life: _Lifetime, thread_id: UUID, turn: Turn, approval: TrustedActionApprovalRequestContent
) -> Turn:
    await life.agent.reply_approval(
        thread_id,
        turn.turn_id,
        approval.approval_id,
        fingerprint=approval.request_fingerprint,
        decision=ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="reviewer"),
    )
    return await life.agent.resume_turn(thread_id, turn.turn_id)


def _upgrade_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    """模拟升级改了Owner源码：此后探测得到的Owner实现摘要换成另一个值。"""
    monkeypatch.setattr(
        supervisor_capabilities, "posix_process_implementation_digest", lambda: _UPGRADED_OWNER
    )


def _assert_stale_without_effect(life: _Lifetime, result: ToolResultContent) -> None:
    assert result.outcome == "failed"
    assert result.error is not None and result.error.code == "execution_plan_stale"
    assert result.trusted_action is not None and result.trusted_action.state == "failed"
    events = life.router.events(result.trusted_action.plan_id)
    assert [event.to_state for event in events][-2:] == ["ready", "failed"]
    # 没有Claim过Operation：确定没有执行，而不是未知效果。
    assert all(event.executor_id is None for event in events)
    assert life.router.status(result.trusted_action.plan_id).state == "failed"


async def test_a_host_command_approved_after_an_upgrade_is_not_run_and_ends_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "workspace").mkdir()
    profile = native_profile(backend="host", profile_id="host-shell")
    environ = {"environ": {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}}

    # 旧版本：规划后停在待审批，界面被关掉。
    old_step = _command_step("before-upgrade", profile, "echo old > old.txt")
    async with _lifetime(tmp_path, profile, [old_step], **environ) as life:
        thread = await life.agent.create_thread(str(tmp_path / "workspace"))
        waiting = await life.agent.run_turn(thread.thread_id, "运行命令", request_id="upgrade")
        assert waiting.status is TurnStatus.WAITING_APPROVAL
        (pending,) = _approvals(waiting)
        old_digest = life.owner_digest

    _upgrade_owner(monkeypatch)
    # 脚本按Turn内的模型步骤编号取事件：第 1 步已在升级前用掉，升级后从第 2 步继续。
    steps = [
        old_step,
        _command_step("after-upgrade", profile, "echo new > new.txt"),
        answer("命令执行完成"),
    ]
    async with _lifetime(tmp_path, profile, steps, **environ) as life:
        assert life.owner_digest != old_digest
        # 升级后批准恢复出来的旧审批：命令不执行，本轮继续，模型重新发起。
        again = await _approve(life, thread.thread_id, waiting, pending)
        assert again.status is TurnStatus.WAITING_APPROVAL and again.error is None
        stale = _results(again)[0]
        _assert_stale_without_effect(life, stale)
        assert not (tmp_path / "workspace/old.txt").exists()

        fresh = _approvals(again)[-1]
        assert fresh.plan_id != pending.plan_id and fresh.decision is None
        completed = await _approve(life, thread.thread_id, again, fresh)

        assert completed.status is TurnStatus.COMPLETED and completed.error is None
        assert [item.outcome for item in _results(completed)] == ["failed", "succeeded"]
        assert (tmp_path / "workspace/new.txt").read_text(encoding="utf-8") == "new\n"
        assert not (tmp_path / "workspace/old.txt").exists()


def _passthrough_bubblewrap(root: Path):
    """只透传命令的假bubblewrap探测：不提供隔离，验证计划与启动绑定一致。"""
    executable = root / "bin" / "bwrap"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\n" + _PASSTHROUGH["linux"])
    executable.chmod(0o755)

    def probe() -> HostSandboxProbeV2:
        def run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
            return subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)

        return probe_native_sandbox(
            platform="linux", runner=run, nested=lambda: False, bubblewrap_candidates=(executable,)
        )

    return probe


async def test_a_sandboxed_command_approved_after_an_upgrade_is_not_run_and_ends_as_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "workspace").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    profile = native_profile(backend="bubblewrap")
    options: dict[str, Any] = {
        "environ": {"HOME": str(home), "PATH": "/usr/bin:/bin"},
        "site": lambda root: NativeSandboxSite(workspace_root=root),
        "sandbox_probe": _passthrough_bubblewrap(tmp_path),
    }

    # 旧版本：审批请求已落盘、系统批准尚未落盘时进程退出（沙箱内命令由系统当场批准）。
    old_step = _command_step("before-upgrade", profile, "echo old > old.txt")
    async with _lifetime(tmp_path, profile, [old_step], responder=False, **options) as life:
        thread = await life.agent.create_thread(str(tmp_path / "workspace"))
        waiting = await life.agent.run_turn(thread.thread_id, "运行命令", request_id="upgrade")
        (pending,) = _approvals(waiting)
        assert pending.decision is None

    _upgrade_owner(monkeypatch)
    # 脚本按Turn内的模型步骤编号取事件：第 1 步已在升级前用掉，升级后从第 2 步继续。
    steps = [
        old_step,
        _command_step("after-upgrade", profile, "echo new > new.txt"),
        answer("命令执行完成"),
    ]
    async with _lifetime(tmp_path, profile, steps, **options) as life:
        # 续跑时系统补上批准；旧计划不执行，模型重新发起的命令在当前证明下照常运行。
        completed = await life.agent.resume_turn(thread.thread_id, waiting.turn_id)

        assert completed.status is TurnStatus.COMPLETED and completed.error is None
        stale, fresh = _results(completed)
        _assert_stale_without_effect(life, stale)
        assert fresh.outcome == "succeeded"
        assert (tmp_path / "workspace/new.txt").read_text(encoding="utf-8") == "new\n"
        assert not (tmp_path / "workspace/old.txt").exists()


async def test_a_container_command_planned_before_an_upgrade_never_reaches_the_runtime(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    profile = _profile(_fake_engine(tmp_path))
    secrets = _NoSecrets()
    async with PosixProcessSupervisor(tmp_path / "process-state") as supervisor:
        probe = probe_product_process_profile(
            profile, supervisor, secrets, probe_runner=_probe_runner
        )
        assert probe.verified is not None
        before = _TerminalRuntime(probe.verified.runtime.capability)
        upgraded = build_process_capability(
            platform="posix", supports_pty=True, implementation_digest=_UPGRADED_OWNER
        )
        after = _TerminalRuntime(upgraded)
        plans = SQLiteExecutionPlanStore(tmp_path / "plans.db")
        audit = SQLiteActionAuditStore(tmp_path / "audit.db")

        def compose(runtime: _TerminalRuntime):
            owner = replace(probe.verified, runtime=cast(Any, runtime))
            router = TrustedActionRouter(
                plans=plans, audit=audit, workspace_root=lambda _: workspace
            )
            definition, _, descriptor = build_product_process_definition(
                owner, router, lambda _: workspace, secrets
            )
            router.register(definition)
            context = ActionPlanningContext(
                workspace_root=workspace,
                sandbox=owner.sandbox,
                capabilities=owner.capabilities,
                environment=owner.environment,
                secrets=owner.secret_bindings,
            )
            return router, definition, descriptor, context

        def invocation(definition: Any, descriptor: Any) -> CodingActionInvocation:
            return CodingActionInvocation(
                invocation_id=uuid4(),
                source="builtin",
                source_id="harnessix.product",
                tool=descriptor.name,
                tool_version=descriptor.version,
                tool_fingerprint=definition.binding.tool_fingerprint,
                arguments={"profile": "unit-tests", "selectors": []},
                idempotency_key=f"upgrade-{uuid4()}",
            )

        old_router, definition, descriptor, context = compose(before)
        planned = old_router.plan(invocation(definition, descriptor), context)
        plan_id = planned.plan.execution.plan_id
        assert planned.state == "pending_approval"

        # 升级后的进程：同一状态库，新Owner能力；批准后执行前就发现计划已过期。
        router, definition, descriptor, context = compose(after)
        router.decide(plan_id, ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="ut"))
        outcome = await router.execute(plan_id)

        assert (outcome.kind, outcome.error_code) == ("failed", "execution_plan_stale")
        assert after.run_calls == 0 and before.run_calls == 0 and audit.operations() == ()
        assert router.status(plan_id).state == "failed"

        fresh = router.plan(invocation(definition, descriptor), context).plan.execution.plan_id
        router.decide(fresh, ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="ut"))
        assert (await router.execute(fresh)).kind == "succeeded" and after.run_calls == 1
        plans.close()
        audit.close()
