"""执行前复核计划冻结的执行事实（ADR 0142修订2，0.10.0b63→b64升级复现）。

升级改变Process Owner实现摘要后，升级前规划、升级后才批准的计划不再与当前证明一致。复核必须在
Claim之前发现它：计划以`ready→failed`（`execution_plan_stale`）结束，执行器不被调用，不创建
Operation；此前执行器在Claim之后才发现，确定没有执行的命令被记成了未知效果。
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import BaseModel

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome, EffectClass, RiskLevel
from harnessix.execution.contracts import SandboxBindingV2, canonical_digest
from harnessix.execution.planner import build_capability_evidence_v2
from harnessix.trusted_actions.contracts import ActionExecutionOutcome, ActionRoutePlan
from harnessix.trusted_actions.router import ActionPlanningContext, TrustedActionDefinition
from tests.trusted_actions.test_router import (
    FakeExecutor,
    binding,
    definition,
    invocation,
    router,
)

_APPROVED = ApprovalDecision(outcome=ApprovalOutcome.APPROVED, actor="reviewer")
# 规划时声明的平台必须是当前宿主：Workspace快照按宿主平台捕获，平台不一致时规划以
# `workspace_platform_unsupported`失败。复核逻辑与平台无关，Windows Owner同样适用。
_HOST_PLATFORM = "windows" if os.name == "nt" else "posix"


def _context(root: Path, owner: str) -> ActionPlanningContext:
    """规划Context，能力证据绑定名为`owner`的Owner实现（与产品一样经provider_evidence_digest）。"""
    capabilities = build_capability_evidence_v2(
        platform=_HOST_PLATFORM,
        provider="host",
        provider_version="1",
        sandbox_levels=("host_guarded",),
        network_modes=("none",),
        supports_pty=False,
        supports_background=False,
        supports_process_tree=True,
        provider_evidence_digest=canonical_digest(owner),
    )
    sandbox = SandboxBindingV2(
        level="host_guarded",
        backend="host",
        backend_version="1",
        network="none",
        capability_digest=capabilities.evidence_digest,
        profile_digest=canonical_digest({"profile": "test", "owner": owner}),
    )
    return ActionPlanningContext(workspace_root=root, sandbox=sandbox, capabilities=capabilities)


def _attested(
    executor: FakeExecutor, current: dict[str, str], checked: list[str]
) -> TrustedActionDefinition:
    tool = binding(
        effect=EffectClass.NON_IDEMPOTENT_WRITE, risk=RiskLevel.HIGH, recovery="durable_ledger"
    )

    def verify(plan: ActionRoutePlan, arguments: BaseModel) -> None:
        checked.append(arguments.model_dump(mode="json")["path"])
        if current["error"]:
            raise KernelError(current["error"], "测试注入的复核错误")
        if plan.execution.capabilities.provider_evidence_digest != current["digest"]:
            raise KernelError("execution_plan_stale", "Owner能力已与当前证明不一致")

    return replace(definition(tool, executor), verify_plan_current=verify)


def _case(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "file.txt").write_text("before", encoding="utf-8")
    executor = FakeExecutor(ActionExecutionOutcome(kind="succeeded", output={"revision": "after"}))
    planning = _context(root, "owner-before-upgrade")
    current = {"digest": planning.capabilities.provider_evidence_digest, "error": ""}
    checked: list[str] = []
    actions, plans, audit = router(root, _attested(executor, current, checked))
    tool = binding(
        effect=EffectClass.NON_IDEMPOTENT_WRITE, risk=RiskLevel.HIGH, recovery="durable_ledger"
    )
    return actions, plans, audit, executor, planning, current, checked, tool


async def test_a_plan_bound_to_an_older_owner_ends_failed_before_claim(tmp_path: Path) -> None:
    actions, plans, audit, executor, planning, current, checked, tool = _case(tmp_path)
    plan_id = actions.plan(invocation(tool), planning).plan.execution.plan_id
    assert actions.status(plan_id).state == "pending_approval"

    # 升级：当前宿主证明的Owner能力摘要变了，旧计划等待审批期间并不知道。
    current["digest"] = canonical_digest("owner-after-upgrade")
    actions.decide(plan_id, _APPROVED)
    outcome = await actions.execute(plan_id)

    assert (outcome.kind, outcome.error_code) == ("failed", "execution_plan_stale")
    assert executor.calls == 0 and audit.operations() == ()
    assert checked == ["file.txt"]
    events = actions.events(plan_id)
    assert [event.to_state for event in events][-2:] == ["ready", "failed"]
    assert events[-1].error_code == "execution_plan_stale"
    assert all(event.executor_id is None for event in events)
    assert actions.status(plan_id).state == "failed"
    plans.close()
    audit.close()


async def test_a_new_call_under_the_current_attestation_runs_once(tmp_path: Path) -> None:
    actions, plans, audit, executor, planning, current, _, tool = _case(tmp_path)
    stale = actions.plan(invocation(tool), planning).plan.execution.plan_id
    current["digest"] = canonical_digest("owner-after-upgrade")
    actions.decide(stale, _APPROVED)
    assert (await actions.execute(stale)).error_code == "execution_plan_stale"

    # 重新规划时Context带的就是当前证明：新计划、新批准，照常执行一次。
    upgraded = _context(planning.workspace_root, "owner-after-upgrade")
    fresh = actions.plan(invocation(tool), upgraded).plan.execution.plan_id
    assert fresh != stale
    actions.decide(fresh, _APPROVED)
    assert (await actions.execute(fresh)).kind == "succeeded" and executor.calls == 1
    plans.close()
    audit.close()


async def test_an_unchanged_attestation_executes_as_before(tmp_path: Path) -> None:
    actions, plans, audit, executor, planning, _, checked, tool = _case(tmp_path)
    plan_id = actions.plan(invocation(tool), planning).plan.execution.plan_id
    actions.decide(plan_id, _APPROVED)

    outcome = await actions.execute(plan_id)

    assert (outcome.kind, outcome.error_code) == ("succeeded", None)
    assert executor.calls == 1 and checked == ["file.txt"]
    assert actions.status(plan_id).state == "succeeded"
    plans.close()
    audit.close()


async def test_other_errors_from_the_check_propagate_and_leave_the_route_ready(
    tmp_path: Path,
) -> None:
    actions, plans, audit, executor, planning, current, _, tool = _case(tmp_path)
    plan_id = actions.plan(invocation(tool), planning).plan.execution.plan_id
    actions.decide(plan_id, _APPROVED)
    current["error"] = "product_workspace_mismatch"

    with pytest.raises(KernelError) as raised:
        await actions.execute(plan_id)

    assert raised.value.code == "product_workspace_mismatch"
    assert executor.calls == 0 and audit.operations() == ()
    assert actions.status(plan_id).state == "ready"
    plans.close()
    audit.close()
