"""Agent 首次 Route 前的可信异步准备；复用原规范化、查询、策略和真实捕获。"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass
from harnessix.thread.models import Thread, ToolCallContent, Turn
from harnessix.trusted_actions.agent_gateway_invocation import build_agent_action_invocation
from harnessix.trusted_actions.contracts import ActionRouteSnapshot, CodingActionInvocation
from harnessix.trusted_actions.planning import (
    _load_existing_route,
    _normalize_invocation,
    _plan_normalized_action,
)
from harnessix.trusted_actions.prepared_resolution import (
    snapshot_prepared_resolution,
    validate_prepared_route_resolution,
)
from harnessix.trusted_actions.public_errors import sanitize_plan_exception
from harnessix.trusted_actions.router import ActionPlanningContext, TrustedActionRouter


async def plan_agent_action(
    router: TrustedActionRouter,
    invocation: CodingActionInvocation,
    context: ActionPlanningContext,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
) -> ActionRouteSnapshot:
    """Agent调用的规划入口：没有可信准备器的Tool直接规划，有的先异步准备再规划。

    有准备器时的顺序：核对调用确由这次Agent调用导出；已有Route则直接返回，不再准备；否则在Router
    的执行期限内运行准备器，重建并校验其结果，再以该结果规划。规划后还要核对落库的计划确实绑定
    这次准备的资源与快照：并发的另一个持有者可能先落了库，旧Route不能被新观察悄悄替换。

    Raises:
        KernelError: `trusted_action_plan_mismatch`调用不是由这次Agent调用导出；
            `idempotency_key_required`非幂等写或破坏性Tool没有幂等键；
            `action_preparation_invalid`准备结果不合合同；
            `action_invocation_conflict`已落库的计划与这次准备不一致；
            准备器抛出的其余异常按固定码表归一。其余见`TrustedActionRouter.plan`。
        TurnCancelled: 本轮被取消。
    """
    definition = router._definition(invocation.source, invocation.source_id, invocation.tool)
    if definition.agent_prepare is None:
        return router.plan(invocation, context)

    callback_error: BaseException | None = None

    def check() -> None:
        nonlocal callback_error
        try:
            if context.checkpoint is not None:
                context.checkpoint()
            cancel.checkpoint()
        except BaseException as error:
            callback_error = error
            raise

    check()
    expected = build_agent_action_invocation(
        thread,
        turn,
        call,
        definition.binding,
        requires_idempotency=definition.binding.effect_class
        in {
            EffectClass.NON_IDEMPOTENT_WRITE,
            EffectClass.DESTRUCTIVE,
        },
    )
    if invocation != expected:
        raise KernelError("trusted_action_plan_mismatch", "Router计划与Agent调用不匹配")
    original = CodingActionInvocation.model_validate_json(invocation.model_dump_json())
    checked, arguments = _normalize_invocation(original, definition)
    existing = _load_existing_route(router._audit, checked, definition.binding)
    if existing is not None:
        check()
        router._plans.save_plan(existing.plan.execution)
        check()
        return existing
    # 私有观察前先满足原非幂等调用约束，不能先运行准备再由同步路径拒绝。
    if (
        definition.binding.effect_class
        in {EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE}
        and checked.idempotency_key is None
    ):
        raise KernelError("idempotency_key_required", "该Action必须携带幂等键")
    try:
        # 使用原 Router 操作上限兜住等待；具体宿主仍消费其原更短绝对期限。
        async with asyncio.timeout(router._execute_timeout_seconds):
            result = await cancel.run(
                definition.agent_prepare.prepare(
                    checked.model_copy(deep=True),
                    arguments.model_copy(deep=True),
                    replace(context, checkpoint=check),
                    thread.model_copy(deep=True),
                    turn.model_copy(deep=True),
                    call.model_copy(deep=True),
                    cancel,
                ),
                preserve_failure=True,
            )
    except TurnCancelled:
        raise
    except Exception as error:
        if error is callback_error:
            raise
        raise sanitize_plan_exception(error, stage="preparation") from None
    # 检查点在错误映射外执行，取消或原绝对期限异常保留原身份。
    prepared = snapshot_prepared_resolution(result, checkpoint=check)
    check()
    route = _plan_normalized_action(
        checked,
        arguments,
        context,
        definition,
        policy=router._policy,
        plans=router._plans,
        audit=router._audit,
        prepared=prepared,
    )
    # 并发期间另一 owner 可先落库；旧 Route 永远不能被新观察静默替换。
    validate_prepared_route_resolution(route, prepared, context)
    check()
    return route
