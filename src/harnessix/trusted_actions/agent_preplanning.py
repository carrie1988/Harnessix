"""Agent调用首次建立Route之前的可信异步准备，之后复用同步规划的规范化、查询、策略与快照捕获。

只有注册了`agent_prepare`的Tool走准备流程；准备器只能给出资源、Workspace请求与预期快照，
策略判定、快照捕获与持久化仍由`planning._plan_normalized_action`完成。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

from pydantic import BaseModel

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass
from harnessix.thread.models import Thread, ToolCallContent, Turn
from harnessix.trusted_actions.agent_gateway_invocation import (
    AgentActionPreparer,
    build_agent_action_invocation,
)
from harnessix.trusted_actions.contracts import (
    ActionRouteSnapshot,
    CodingActionInvocation,
    TrustedToolBinding,
)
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
from harnessix.trusted_actions.router import (
    ActionPlanningContext,
    ResolvedAction,
    TrustedActionRouter,
)

# 非幂等写（`NON_IDEMPOTENT_WRITE`）与破坏性（`DESTRUCTIVE`）Tool的调用必须携带幂等键，否则规划以
# `idempotency_key_required`拒绝。
_IDEMPOTENCY_KEY_REQUIRED_EFFECTS = frozenset(
    {EffectClass.NON_IDEMPOTENT_WRITE, EffectClass.DESTRUCTIVE}
)


class _PreparationCheckpoint:
    """准备期间反复调用的检查点。

    每次调用先运行规划上下文的`checkpoint`（宿主提供时），再运行本轮的`CancelToken.checkpoint`。
    实例把自己最后一次抛出的异常记在`raised_error`里。准备器把这个异常原样传出时，
    `_run_preparer`原样重新抛出它，而不是归一成`stage="preparation"`的固定错误：取消与宿主期限
    异常因此保留原身份。

    Attributes:
        raised_error: 本检查点最后一次抛出的异常；还没有抛出过时为None。
    """

    def __init__(self, context: ActionPlanningContext, cancel: CancelToken) -> None:
        """保存宿主上下文与本轮取消令牌。

        Args:
            context: 规划上下文；其`checkpoint`为None时只检查取消。
            cancel: 本轮的取消令牌。
        """
        self._context = context
        self._cancel = cancel
        self.raised_error: BaseException | None = None

    def __call__(self) -> None:
        """依次运行宿主检查与取消检查；任一检查抛出异常时，先记进`raised_error`再原样抛出。"""
        try:
            if self._context.checkpoint is not None:
                self._context.checkpoint()
            self._cancel.checkpoint()
        except BaseException as error:
            self.raised_error = error
            raise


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

    流程（有准备器时）：
    1. 运行检查点；要求调用就是这次Agent调用导出的那一份；规范化调用；
    2. 已有Route：补写Execution Plan并返回，不运行准备器；
    3. 非幂等写或破坏性Tool没有幂等键时拒绝（在准备之前，避免先做观察再被拒绝）；
    4. 在Router执行期限内运行准备器，重建并校验其结果；
    5. 以准备结果规划；再核对落库的计划绑定的正是这次准备的资源与快照。
    每一步之间运行检查点；检查点抛出的取消与期限异常保留原身份向上传播。

    Args:
        router: Router，提供注册表、Store、策略与执行期限。
        invocation: 由`build_agent_action_invocation`导出的调用请求。
        context: 规划上下文；其`checkpoint`已接上本轮的取消。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        cancel: 本轮的取消令牌。

    Returns:
        新建或已存在的Route投影。

    Raises:
        KernelError: `trusted_action_plan_mismatch`调用不是由这次Agent调用导出；
            `idempotency_key_required`非幂等写或破坏性Tool没有幂等键；
            `action_preparation_invalid`准备结果不合合同；
            `action_invocation_conflict`已落库的计划与这次准备不一致；
            准备器抛出的其余异常按固定码表归一。其余见`TrustedActionRouter.plan`。
        TurnCancelled: 本轮被取消。
    """
    definition = router._definition(invocation.source, invocation.source_id, invocation.tool)
    preparer = definition.agent_prepare
    if preparer is None:
        return router.plan(invocation, context)
    check = _PreparationCheckpoint(context, cancel)
    check()
    _require_agent_derived_invocation(invocation, definition.binding, thread, turn, call)
    original = CodingActionInvocation.model_validate_json(invocation.model_dump_json())
    checked, arguments = _normalize_invocation(original, definition)
    existing = _load_existing_route(router._audit, checked, definition.binding)
    if existing is not None:
        check()
        router._plans.save_plan(existing.plan.execution)
        check()
        return existing
    # 私有观察前先满足原非幂等调用约束，不能先运行准备再由同步路径拒绝。
    is_idempotency_key_required = (
        definition.binding.effect_class in _IDEMPOTENCY_KEY_REQUIRED_EFFECTS
    )
    if is_idempotency_key_required and checked.idempotency_key is None:
        raise KernelError("idempotency_key_required", "该Action必须携带幂等键")
    result = await _run_preparer(
        router, preparer, checked, arguments, context, thread, turn, call, cancel, check
    )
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


def _require_agent_derived_invocation(
    invocation: CodingActionInvocation,
    binding: TrustedToolBinding,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
) -> None:
    """要求调用就是由这次Agent调用经`build_agent_action_invocation`导出的那一份。

    防止调用方绕过Agent身份导出、自选计划ID或幂等键后进入准备流程。

    Args:
        invocation: 待核对的调用请求。
        binding: 该Tool的绑定。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。

    Raises:
        KernelError: `trusted_action_plan_mismatch`，调用与导出结果不同。
    """
    expected = build_agent_action_invocation(
        thread,
        turn,
        call,
        binding,
        requires_idempotency=binding.effect_class in _IDEMPOTENCY_KEY_REQUIRED_EFFECTS,
    )
    if invocation != expected:
        raise KernelError("trusted_action_plan_mismatch", "Router计划与Agent调用不匹配")


async def _run_preparer(
    router: TrustedActionRouter,
    preparer: AgentActionPreparer,
    checked: CodingActionInvocation,
    arguments: BaseModel,
    context: ActionPlanningContext,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
    check: _PreparationCheckpoint,
) -> ResolvedAction:
    """在Router的执行期限（`_execute_timeout_seconds`秒）内运行一次准备器，返回资源解析结果。

    返回值尚未经`snapshot_prepared_resolution`重建与校验。准备器收到的调用、参数、Thread、Turn
    与Tool Call都是深拷贝，规划上下文的`checkpoint`换成`check`。

    Args:
        router: Router，提供执行期限`_execute_timeout_seconds`（秒）。
        preparer: 注册的可信准备器。
        checked: 参数已规范化的调用。
        arguments: 解码后的参数对象。
        context: 规划上下文。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型的Tool Call。
        cancel: 本轮的取消令牌；准备器在`cancel.run(preserve_failure=True)`下运行。
        check: 本次准备的检查点，记录自己抛出的异常。

    Returns:
        准备器返回的原始对象，尚未重建与校验。

    Raises:
        TurnCancelled: 本轮被取消。
        BaseException: 检查点自己抛出的异常原样传出。
        KernelError: 准备器的其余异常（含超过执行期限的`TimeoutError`）按固定码表归一
            （`stage="preparation"`），未登记的为`action_plan_failed`。
    """
    try:
        # 使用原 Router 操作上限兜住等待；具体宿主仍消费其原更短绝对期限。
        async with asyncio.timeout(router._execute_timeout_seconds):
            return await cancel.run(
                preparer.prepare(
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
        if error is check.raised_error:
            raise
        raise sanitize_plan_exception(error, stage="preparation") from None
