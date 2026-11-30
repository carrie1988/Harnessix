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
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, cast
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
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
from harnessix.trusted_actions.recovery_contracts import ClaimedActionOperation

if TYPE_CHECKING:
    from harnessix.trusted_actions.router import TrustedActionRouter


async def execute_action(router: TrustedActionRouter, plan_id: UUID) -> ActionExecutionOutcome:
    """`TrustedActionRouter.execute`的实现：复核、Claim，在Operation期限内调用执行器一次并提交结论。

    执行器返回后，返回值的校验、公开失败码归一与摘要计算仍受期限约束（Operation期限与输出预算
    期限中较早的一个）。拿不到确定结论时按`execute_exception_outcome`归类，不重试。
    被取消时先把结论提交进审计库，再重新抛出取消。

    流程：
    1. 执行前复核（`router._prepare_execution`）：失败时Route状态不变、异常原样抛出；唯一例外是
       计划过期（`execution_plan_stale`：Workspace或冻结的执行事实已变化）且Route仍为`ready`，
       此时Route以`ready→failed`结束并返回失败结论，执行器没有被调用；
    2. Claim：把Route原子迁入`running`并写下带期限的Operation；Route不在`ready`时以
       `action_route_conflict`失败，没有效果；
    3. 在期限内调用一次执行器并校验返回值（`_run_claimed_operation`），得到要提交的结论；
    4. `complete_operation`把结论、摘要与Route新状态同事务提交；提交失败（例如宿主所有权已被
       取代）时异常向上抛出，Route停在`running`，由后来的宿主恢复为`unknown`；
    5. 执行期间被取消时，在提交之后重新抛出取消。

    Args:
        router: 发起执行的Router，提供审计库、注册表与执行期限。
        plan_id: 计划ID。

    Returns:
        已提交的结论；其`kind`就是Route的新状态（`succeeded`、`failed`或`unknown`）。

    Raises:
        KernelError: 执行前复核或Claim失败（Route状态不变），或提交结论失败。
        asyncio.CancelledError: 执行期间被取消；结论已提交后重新抛出。
    """
    # 1. 执行前复核；计划过期时以确定失败结束，不调用执行器。
    try:
        current, definition, arguments = router._prepare_execution(plan_id)
    except KernelError as error:
        rejected = _reject_stale_plan(router, plan_id, error)
        if rejected is None:
            raise
        return rejected
    plan = current.plan
    # 2. Claim：此后执行器就可能产生效果，拿不到确定结论的写Tool只能记为`unknown`。
    claim = router._audit.claim_operation(
        plan_id,
        phase="execute",
        timeout_seconds=router._execute_timeout_seconds,
    )
    # 3. 在Operation期限内调用一次执行器；取消作为返回值带出，留到提交之后再抛。
    outcome, output_sha256, cancelled = await _run_claimed_operation(
        router,
        plan,
        claim,
        "execute",
        lambda: definition.executor.execute(plan, arguments),
        build_failure_outcome=partial(_build_execute_failure_outcome, plan),
    )
    # 4. 结论与Route新状态同事务提交。
    router._audit.complete_operation(
        claim,
        target=cast(ActionRouteState, outcome.kind),
        executor_id=plan.binding.executor_id,
        output_sha256=output_sha256,
        artifact_sha256=outcome.artifact_sha256,
        external_action_id=outcome.external_action_id,
        error_code=outcome.error_code,
    )
    # 5. 提交之后才把取消交还给调用方。
    if cancelled is not None:
        raise cancelled
    return outcome


def _build_execute_failure_outcome(
    plan: ActionRoutePlan, error: BaseException
) -> ActionExecutionOutcome:
    """执行器没有给出确定结论（超时、取消、异常或返回值不合合同）时，构造要提交的结论。

    只读Tool记为`failed`，有副作用的Tool记为`unknown`；错误码的选择见`execute_exception_outcome`。

    Args:
        plan: 正在执行的Route计划，提供效果类别与外部Action身份。
        error: 执行期间捕获的异常。

    Returns:
        不带输出的结论：`kind`为`failed`或`unknown`，带公开错误码与计划的外部Action身份。
    """
    kind, code = execute_exception_outcome(error, plan.binding.effect_class)
    return ActionExecutionOutcome(
        kind=kind,
        external_action_id=plan.external_action_id,
        error_code=code,
    )


def _reject_stale_plan(
    router: TrustedActionRouter, plan_id: UUID, error: KernelError
) -> ActionExecutionOutcome | None:
    """批准后、Claim前计划绑定的事实已变化：计划以确定失败结束，不留在ready，也不算未知效果。

    变化的可能是Workspace，也可能是计划冻结的执行事实（升级改变了Owner实现、沙箱或容器引擎
    变化等，由定义的`verify_plan_current`发现）。此时没有Operation、没有调用Executor，确定没有
    任何效果。旧批准绑定的事实已不成立，不能刷新后复用；调用方按当前内容重新发起，重新规划并
    重新审批（ADR 0142）。

    Args:
        router: 发起执行的Router。
        plan_id: 计划ID。
        error: 执行前复核抛出的错误。

    Returns:
        错误码为`execution_plan_stale`且Route仍为`ready`时，迁移到`failed`后返回失败结论；
        其他错误码或Route已不在`ready`时返回None，调用方原样抛出`error`。

    Raises:
        KernelError: 迁移Route失败，例如`action_route_conflict`（并发变化）。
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
    由`preparation_rejection.close_unstarted_route`在本轮结束时调用。

    Args:
        router: Route所属的Router。
        plan_id: 计划ID。

    Returns:
        迁移后的Route投影，状态为`failed`，错误码`action_not_started`。

    Raises:
        KernelError: `action_route_not_found`；`action_route_conflict`Route已不在`ready`
            （例如已被Claim）。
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

    流程：
    1. 读出计划，取注册表里与计划绑定完全相同的定义；
    2. `recovery_mode`为`none`时把Route从`unknown`迁到`manual_intervention`并返回；
    3. 用注册的解码器还原持久化的参数，失败时以`action_audit_store_corrupt`失败，Route不变；
    4. Claim对账Operation（Route迁入`reconciling`）；尝试已用尽时转`manual_intervention`并返回；
       Route不在`unknown`时以`action_route_conflict`失败；
    5. 在期限内调用一次执行器的`reconcile`并校验返回值；
    6. 提交结论：`succeeded`、`failed`、`manual_intervention`进入对应终态，`unknown`回到`unknown`；
    7. 对账期间被取消时，在提交之后重新抛出取消。

    Args:
        router: 发起对账的Router，提供注册表、对账期限与尝试上限。
        plan_id: 计划ID。

    Returns:
        已提交的对账结论；其`kind`就是Route的新状态。

    Raises:
        KernelError: `action_route_not_found`；`trusted_tool_not_registered`、
            `trusted_tool_contract_changed`注册表里已没有计划冻结的绑定；
            `action_audit_store_corrupt`持久参数无法解码；`action_route_conflict`Route不在`unknown`。
        asyncio.CancelledError: 对账期间被取消；Route回到`unknown`之后重新抛出。
    """
    current = router._audit.load(plan_id)
    plan = current.plan
    definition = router._matching_definition(plan)
    if plan.binding.recovery_mode == "none":
        return _escalate_unsupported_reconciliation(router, plan_id)
    try:
        arguments = decode_action_arguments(definition, plan.invocation.arguments)
    except (KernelError, ValidationError, ValueError, TypeError):
        raise KernelError("action_audit_store_corrupt", "持久Action参数不再可解析") from None
    # Claim对账Operation；尝试用尽时不调用执行器，直接交人工处置。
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
        return _escalate_exhausted_reconciliation(router, plan_id, plan)
    outcome, output_sha256, cancelled = await _run_claimed_operation(
        router,
        plan,
        claim,
        "reconcile",
        lambda: definition.executor.reconcile(plan, arguments),
        build_failure_outcome=partial(_build_reconcile_failure_outcome, plan),
    )
    router._audit.complete_operation(
        claim,
        target=cast(ActionRouteState, outcome.kind),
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


def _escalate_unsupported_reconciliation(
    router: TrustedActionRouter, plan_id: UUID
) -> ActionExecutionOutcome:
    """绑定的`recovery_mode`为`none`时不调用执行器，把Route从`unknown`迁到`manual_intervention`。

    原因码是`reconciliation_not_supported`；Route不在`unknown`时迁移以`action_route_conflict`失败。

    Args:
        router: 发起对账的Router。
        plan_id: 计划ID。

    Returns:
        `manual_intervention`结论，错误码`reconciliation_not_supported`。

    Raises:
        KernelError: `action_route_conflict`，Route不在`unknown`。
    """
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


def _escalate_exhausted_reconciliation(
    router: TrustedActionRouter, plan_id: UUID, plan: ActionRoutePlan
) -> ActionExecutionOutcome:
    """对账尝试已达上限时不调用执行器，把Route从`unknown`迁到`manual_intervention`。

    `claim_operation`抛出`action_reconciliation_exhausted`时调用；原因码是
    `reconciliation_attempts_exhausted`。

    Args:
        router: 发起对账的Router。
        plan_id: 计划ID。
        plan: 该计划，提供执行器身份与外部Action身份。

    Returns:
        `manual_intervention`结论，错误码`reconciliation_attempts_exhausted`。

    Raises:
        KernelError: `action_route_conflict`Route不在`unknown`。
    """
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


def _build_reconcile_failure_outcome(
    plan: ActionRoutePlan, error: BaseException
) -> ActionExecutionOutcome:
    """对账没有给出确定结论（超时、取消、异常或返回值不合合同）时，构造要提交的结论。

    结论是`unknown`：Route留在`unknown`，原因码由`reconcile_exception_code`给出。

    Args:
        plan: 正在对账的Route计划，提供外部Action身份。
        error: 对账期间捕获的异常。

    Returns:
        不带输出的`unknown`结论。
    """
    return ActionExecutionOutcome(
        kind="unknown",
        external_action_id=plan.external_action_id,
        error_code=reconcile_exception_code(error),
    )


# 一次执行器调用的结果：结论、要写入审计的正文摘要，以及须在结论提交后重新抛出的取消。
type _ClaimedOperationResult = tuple[
    ActionExecutionOutcome, str | None, asyncio.CancelledError | None
]


async def _run_claimed_operation(
    router: TrustedActionRouter,
    plan: ActionRoutePlan,
    claim: ClaimedActionOperation,
    stage: PublicActionStage,
    call_executor: Callable[[], Awaitable[object]],
    *,
    build_failure_outcome: Callable[[BaseException], ActionExecutionOutcome],
) -> _ClaimedOperationResult:
    """在已Claim的Operation期限内调用一次执行器并校验返回值，返回要提交的结论。

    步骤：
    1. 由持久化的Operation期限算出剩余秒数；期限已过时`remaining_action_seconds`抛出`TimeoutError`。
    2. 在剩余秒数的`asyncio.timeout`内调用`call_executor`。
    3. 执行器返回后，返回值的校验、公开失败码归一与摘要计算受另一个期限约束：Operation期限与
       “返回时刻 + `DEFAULT_OUTPUT_BUDGET.timeout_seconds`秒”中较早的一个。
    4. 让出一次事件循环，使父Task的取消能够到达，再确认期限未过。

    任一步抛出异常（超时、取消、执行器异常、返回值不合合同）时，由`build_failure_outcome`给出
    结论，不重试。取消不在这里抛出，而是作为返回值的第三项交给调用方：调用方先把结论提交进
    审计库，再重新抛出这个取消。

    Args:
        router: 发起调用的Router，用于核对外部Action身份。
        plan: 已Claim的Route计划。
        claim: 本次Operation，提供持久化的绝对期限。
        stage: `execute`或`reconcile`；决定公开失败码的归一规则，以及是否允许
            `manual_intervention`（首次执行不允许）。
        call_executor: 无参的协程工厂，调用一次执行器的`execute`或`reconcile`。
        build_failure_outcome: 由捕获的异常构造结论的函数；执行与对账各有一份。

    Returns:
        (结论, 要写入审计的正文摘要, 须在提交后重新抛出的取消)；结论不带正文时摘要为None。
    """
    # 第三项返回值：执行期间收到的取消，提交结论之后由调用方重新抛出。
    cancelled: asyncio.CancelledError | None = None
    output_sha256: str | None = None
    try:
        # 剩余秒数由持久化的绝对期限算出；`operation_deadline`是同一期限在单调时钟上的位置。
        seconds = remaining_action_seconds(claim.operation.deadline)
        operation_deadline = monotonic() + seconds
        async with asyncio.timeout(seconds):
            raw = await call_executor()
            # 返回值处理期限（单调时钟秒）：Operation期限与“现在 + 输出预算时限”中较早的一个。
            deadline = min(operation_deadline, monotonic() + DEFAULT_OUTPUT_BUDGET.timeout_seconds)
            outcome, output_sha256 = _validated_output(router, plan, raw, stage, deadline)
            # 返回后的校验也必须允许父Task取消到达；确认期限后才提交终态。
            await asyncio.sleep(0)
            outcome_checkpoint(deadline)
    except asyncio.CancelledError as error:
        cancelled = error
        outcome = build_failure_outcome(error)
    except Exception as error:
        # 超时（`TimeoutError`）、执行器确认效果未知（`UncertainEffectError`）与其余异常
        # 都在这里处理。
        outcome = build_failure_outcome(error)
    # 返回值校验通过后才超时或被取消时，结论已换成不带正文的失败或未知，先前算出的摘要随之作废。
    if outcome.output is None:
        output_sha256 = None
    return outcome, output_sha256, cancelled


def _validated_output(
    router: TrustedActionRouter,
    plan: ActionRoutePlan,
    raw: object,
    stage: PublicActionStage,
    deadline: float,
) -> tuple[ActionExecutionOutcome, str | None]:
    """校验执行器的返回值并归一公开失败码，算出输出摘要；全部步骤共用返回值处理期限。

    流程：
    1. `validate_executor_outcome`只读精确合同实例的原生字段，经有界预检后重建结论；
    2. 要求结论的外部Action身份等于计划里的值；
    3. 首次执行（`stage`为`execute`）不允许返回`manual_intervention`；
    4. `normalize_failure_outcome`按公开失败策略归一失败与未知结论；
    5. 计算输出的规范JSON摘要；步骤4、5之后各核对一次期限。
    任一步失败都抛出异常，由调用方按`build_failure_outcome`归类，不重试。

    Args:
        router: 提供外部Action身份核对的Router。
        plan: 正在执行或对账的Route计划。
        raw: 执行器返回的原始对象，尚未信任。
        stage: `execute`或`reconcile`。
        deadline: 返回值处理期限，`time.monotonic()`时钟上的秒数。

    Returns:
        (归一后的结论, 输出的规范JSON摘要)；结论不带输出时摘要为None。

    Raises:
        OutcomeValidationError: 返回值不是精确合同实例、超出输出预算或处理超过期限。
        KernelError: `external_action_identity_mismatch`外部Action身份不符；
            `action_outcome_invalid`首次执行返回了`manual_intervention`；
            `normalize_failure_outcome`拒绝时抛出的错误。
    """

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

    宿主冷启动时调用：上一个宿主留下的执行中Route的执行器可能已经产生效果，也可能没有，
    因此一律记为`unknown`（错误码`host_interrupted`），之后只能对账，不会被重新执行。
    逐条处理；某条失败时异常向上抛出，已处理的Route保持已提交的结果。

    Args:
        router: 已取得宿主所有权的Router。

    Returns:
        本次被收敛的计划ID，按计划ID排序；没有遗留执行态时为空元组。

    Raises:
        KernelError: 读取或迁移失败，例如`action_audit_store_corrupt`、`action_runtime_fence_lost`。
    """
    recovered: list[UUID] = []
    for current in router._audit.active():
        was_interrupted = current.state in {"running", "reconciling"}
        recovered_route = recover_interrupted_action(router, current.plan.execution.plan_id)
        if was_interrupted and recovered_route.state == "unknown":
            recovered.append(current.plan.execution.plan_id)
    return tuple(recovered)


def recover_interrupted_action(router: TrustedActionRouter, plan_id: UUID) -> ActionRouteSnapshot:
    """把单个失去执行Owner的Route保守收敛为unknown，不触发Executor。

    Args:
        router: 已取得宿主所有权的Router。
        plan_id: 计划ID。

    Returns:
        Route在`running`或`reconciling`时返回中断后的投影（状态`unknown`，错误码
        `host_interrupted`）；其他状态原样返回当前投影。

    Raises:
        KernelError: `action_route_not_found`；迁移失败时见`interrupt_operation`。
    """

    current = router._audit.load(plan_id)
    if current.state not in {"running", "reconciling"}:
        return current
    return router._audit.interrupt_operation(plan_id, error_code="host_interrupted")


def remaining_action_seconds(deadline: datetime) -> float:
    """返回距持久化的Operation期限还剩的秒数。

    Args:
        deadline: Operation的绝对期限（带时区的UTC时间）。

    Returns:
        大于0的剩余秒数，按当前UTC墙钟计算。

    Raises:
        TimeoutError: 期限已过（剩余秒数不大于0）。
    """
    remaining = (deadline - utc_now()).total_seconds()
    if remaining <= 0:
        raise TimeoutError
    return remaining
