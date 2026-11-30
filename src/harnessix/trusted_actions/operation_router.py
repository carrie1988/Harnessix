"""可信Action的执行与对账：Claim、期限、取消、结果归类，以及宿主中断后的收敛。

本模块实现`TrustedActionRouter`的`execute`、`reconcile`与中断恢复。核心规则是“效果未知”：
Route一旦Claim进入`running`，执行器就可能已经产生效果。此后拿不到确定结论时（超时、取消、
执行器异常、返回值不合合同），只读Tool记为`failed`，有副作用的Tool记为`unknown`；宿主中断留下的
执行中Route一律收敛为`unknown`。`unknown`不会被重新执行，只能由执行器的`reconcile`核对，
核对不出结论的转人工处置。

确定没有效果的结束不算未知：执行前复核发现计划已过期，或本轮在Claim之前结束，都以`failed`结束。

本模块不负责：规划（`planning.py`），状态与Operation的持久化（`operation_store.py`），
把结论投影给Agent（`agent_gateway_output.py`）。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from time import monotonic
from typing import TYPE_CHECKING, cast
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.errors import KernelError, UncertainEffectError
from harnessix.domain.models import utc_now
from harnessix.execution.contracts import canonical_digest
from harnessix.trusted_actions.contracts import (
    STALE_PLAN_CODE,
    UNSTARTED_PLAN_CODE,
    ActionExecutionOutcome,
    ActionRoutePlan,
    ActionRouteSnapshot,
    ActionRouteState,
)
from harnessix.trusted_actions.outcome_validation import (
    outcome_checkpoint,
    validate_executor_outcome,
)
from harnessix.trusted_actions.output_budget import DEFAULT_OUTPUT_BUDGET
from harnessix.trusted_actions.planning import decode_action_arguments
from harnessix.trusted_actions.public_errors import (
    PublicActionStage,
    execute_exception_outcome,
    reconcile_exception_code,
)
from harnessix.trusted_actions.public_outcomes import normalize_failure_outcome

if TYPE_CHECKING:
    from harnessix.trusted_actions.router import TrustedActionRouter


async def execute_action(router: TrustedActionRouter, plan_id: UUID) -> ActionExecutionOutcome:
    """`TrustedActionRouter.execute`的实现：复核、Claim，在Operation期限内调用执行器一次并提交结论。

    执行器返回后，返回值的校验、公开失败码归一与摘要计算仍受期限约束（Operation期限与输出预算
    期限中较早的一个）。拿不到确定结论时按`execute_exception_outcome`归类，不重试。
    被取消时先把结论提交进审计库，再重新抛出取消。
    """
    try:
        current, definition, arguments = router._prepare_execution(plan_id)
    except KernelError as error:
        rejected = _reject_stale_plan(router, plan_id, error)
        if rejected is None:
            raise
        return rejected
    plan = current.plan
    claim = router._audit.claim_operation(
        plan_id,
        phase="execute",
        timeout_seconds=router._execute_timeout_seconds,
    )
    cancelled: asyncio.CancelledError | None = None
    output_sha256: str | None = None
    try:
        seconds = remaining_action_seconds(claim.operation.deadline)
        operation_deadline = monotonic() + seconds
        async with asyncio.timeout(seconds):
            raw = await definition.executor.execute(plan, arguments)
            deadline = min(operation_deadline, monotonic() + DEFAULT_OUTPUT_BUDGET.timeout_seconds)
            outcome, output_sha256 = _validated_output(router, plan, raw, "execute", deadline)
            # 返回后的校验也必须允许父Task取消到达；确认期限后才提交终态。
            await asyncio.sleep(0)
            outcome_checkpoint(deadline)
    except TimeoutError as error:
        kind, code = execute_exception_outcome(error, plan.binding.effect_class)
        outcome = ActionExecutionOutcome(
            kind=kind,
            external_action_id=plan.external_action_id,
            error_code=code,
        )
    except asyncio.CancelledError as error:
        cancelled = error
        kind, code = execute_exception_outcome(error, plan.binding.effect_class)
        outcome = ActionExecutionOutcome(
            kind=kind,
            external_action_id=plan.external_action_id,
            error_code=code,
        )
    except UncertainEffectError as error:
        kind, code = execute_exception_outcome(error, plan.binding.effect_class)
        outcome = ActionExecutionOutcome(
            kind=kind,
            external_action_id=plan.external_action_id,
            error_code=code,
        )
    except Exception as error:
        kind, code = execute_exception_outcome(error, plan.binding.effect_class)
        outcome = ActionExecutionOutcome(
            kind=kind,
            external_action_id=plan.external_action_id,
            error_code=code,
        )
    # 返回值校验通过后才超时或被取消时，结论已换成不带正文的失败或未知，先前算出的摘要随之作废。
    if outcome.output is None:
        output_sha256 = None
    target = cast(ActionRouteState, outcome.kind)
    router._audit.complete_operation(
        claim,
        target=target,
        executor_id=plan.binding.executor_id,
        output_sha256=output_sha256,
        artifact_sha256=outcome.artifact_sha256,
        external_action_id=outcome.external_action_id,
        error_code=outcome.error_code,
    )
    if cancelled is not None:
        raise cancelled
    return outcome


def _reject_stale_plan(
    router: TrustedActionRouter, plan_id: UUID, error: KernelError
) -> ActionExecutionOutcome | None:
    """批准后、Claim前Workspace事实已变化：计划以确定失败结束，不留在ready，也不算未知效果。

    此时没有Operation、没有调用Executor，确定没有任何效果。旧批准绑定的事实已不成立，
    不能刷新后复用；调用方按当前内容重新发起，重新规划并重新审批（ADR 0142）。
    """
    if error.code != STALE_PLAN_CODE:
        return None
    current = router._audit.load(plan_id)
    if current.state != "ready":
        return None
    identity = current.plan.external_action_id
    router._audit.transition(
        plan_id,
        expected={"ready"},
        target="failed",
        external_action_id=identity,
        error_code=STALE_PLAN_CODE,
    )
    return ActionExecutionOutcome(
        kind="failed", external_action_id=identity, error_code=STALE_PLAN_CODE
    )


def end_unstarted_plan(router: TrustedActionRouter, plan_id: UUID) -> ActionRouteSnapshot:
    """已批准但尚未Claim的计划随本轮结束：没有Operation、没有调用Executor，以确定失败结束。

    Claim在调用Executor之前原子提交running，ready即证明没有任何效果；结束后不能再被执行。
    """
    current = router._audit.load(plan_id)
    return router._audit.transition(
        plan_id,
        expected={"ready"},
        target="failed",
        external_action_id=current.plan.external_action_id,
        error_code=UNSTARTED_PLAN_CODE,
    )


async def reconcile_action(router: TrustedActionRouter, plan_id: UUID) -> ActionExecutionOutcome:
    """`TrustedActionRouter.reconcile`的实现：只调用执行器的`reconcile`，不调用`execute`。

    不支持对账的Tool与对账尝试已用尽的计划不调用执行器，直接转`manual_intervention`。
    对账期间的超时、取消、异常与不合合同的返回值都记为仍然`unknown`，并消耗一次尝试。
    被取消时先把结论提交进审计库，再重新抛出取消。
    """
    current = router._audit.load(plan_id)
    plan = current.plan
    definition = router._matching_definition(plan)
    if plan.binding.recovery_mode == "none":
        outcome = ActionExecutionOutcome(
            kind="manual_intervention", error_code="reconciliation_not_supported"
        )
        router._audit.transition(
            plan_id,
            expected={"unknown"},
            target="manual_intervention",
            error_code=outcome.error_code,
            reconciliation=outcome.kind,
        )
        return outcome
    try:
        arguments = decode_action_arguments(definition, plan.invocation.arguments)
    except (KernelError, ValidationError, ValueError, TypeError):
        raise KernelError("action_audit_store_corrupt", "持久Action参数不再可解析") from None
    try:
        claim = router._audit.claim_operation(
            plan_id,
            phase="reconcile",
            timeout_seconds=router._reconcile_timeout_seconds,
            max_attempts=router._max_reconciliation_attempts,
        )
    except KernelError as error:
        if error.code != "action_reconciliation_exhausted":
            raise
        outcome = ActionExecutionOutcome(
            kind="manual_intervention",
            external_action_id=plan.external_action_id,
            error_code="reconciliation_attempts_exhausted",
        )
        router._audit.transition(
            plan_id,
            expected={"unknown"},
            target="manual_intervention",
            executor_id=plan.binding.executor_id,
            external_action_id=plan.external_action_id,
            error_code=outcome.error_code,
            reconciliation=outcome.kind,
        )
        return outcome
    cancelled: asyncio.CancelledError | None = None
    output_sha256: str | None = None
    try:
        seconds = remaining_action_seconds(claim.operation.deadline)
        operation_deadline = monotonic() + seconds
        async with asyncio.timeout(seconds):
            raw = await definition.executor.reconcile(plan, arguments)
            deadline = min(operation_deadline, monotonic() + DEFAULT_OUTPUT_BUDGET.timeout_seconds)
            outcome, output_sha256 = _validated_output(router, plan, raw, "reconcile", deadline)
            await asyncio.sleep(0)
            outcome_checkpoint(deadline)
    except TimeoutError as error:
        outcome = ActionExecutionOutcome(
            kind="unknown",
            external_action_id=plan.external_action_id,
            error_code=reconcile_exception_code(error),
        )
    except asyncio.CancelledError as error:
        cancelled = error
        outcome = ActionExecutionOutcome(
            kind="unknown",
            external_action_id=plan.external_action_id,
            error_code=reconcile_exception_code(error),
        )
    except Exception as error:
        outcome = ActionExecutionOutcome(
            kind="unknown",
            external_action_id=plan.external_action_id,
            error_code=reconcile_exception_code(error),
        )
    if outcome.output is None:
        output_sha256 = None
    target = cast(ActionRouteState, outcome.kind)
    router._audit.complete_operation(
        claim,
        target=target,
        executor_id=plan.binding.executor_id,
        output_sha256=output_sha256,
        artifact_sha256=outcome.artifact_sha256,
        external_action_id=outcome.external_action_id,
        error_code=outcome.error_code,
        reconciliation=outcome.kind,
    )
    if cancelled is not None:
        raise cancelled
    return outcome


def _validated_output(
    router: TrustedActionRouter,
    plan: ActionRoutePlan,
    raw: object,
    stage: PublicActionStage,
    deadline: float,
) -> tuple[ActionExecutionOutcome, str | None]:
    """身份、阶段语义、公开失败策略及摘要共用返回处理期限，不先编码原值。"""

    outcome = validate_executor_outcome(raw, deadline=deadline)
    router._validate_outcome_identity(plan, outcome)
    if stage == "execute" and outcome.kind == "manual_intervention":
        raise KernelError("action_outcome_invalid", "首次执行不能直接进入人工处置终态")
    outcome = normalize_failure_outcome(plan, outcome, stage=stage)
    outcome_checkpoint(deadline)
    digest = canonical_digest(outcome.output) if outcome.output is not None else None
    outcome_checkpoint(deadline)
    return outcome, digest


def recover_interrupted_actions(router: TrustedActionRouter) -> tuple[UUID, ...]:
    """把全部停在`running`或`reconciling`的Route收敛为`unknown`，不调用执行器。

    Returns:
        本次被收敛的计划ID。
    """
    recovered: list[UUID] = []
    for current in router._audit.active():
        was_interrupted = current.state in {"running", "reconciling"}
        recovered_route = recover_interrupted_action(router, current.plan.execution.plan_id)
        if was_interrupted and recovered_route.state == "unknown":
            recovered.append(current.plan.execution.plan_id)
    return tuple(recovered)


def recover_interrupted_action(router: TrustedActionRouter, plan_id: UUID) -> ActionRouteSnapshot:
    """把单个失去执行Owner的Route保守收敛为unknown，不触发Executor。"""

    current = router._audit.load(plan_id)
    if current.state not in {"running", "reconciling"}:
        return current
    return router._audit.interrupt_operation(plan_id, error_code="host_interrupted")


def remaining_action_seconds(deadline: datetime) -> float:
    """返回距持久化的Operation期限还剩的秒数。

    Raises:
        TimeoutError: 期限已过。
    """
    remaining = (deadline - utc_now()).total_seconds()
    if remaining <= 0:
        raise TimeoutError
    return remaining
