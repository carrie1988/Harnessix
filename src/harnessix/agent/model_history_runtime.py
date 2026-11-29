"""模型历史运行边界：在可并发Steering下验证并原子冻结下一步模型输入。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from copy import deepcopy
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from harnessix.agent.compaction_calibration import (
    SKIPPED_COMPACTION_GROWTH,
    backoff_ceiling,
    calibrated_compaction,
    relaxed_target_limit,
)
from harnessix.agent.compaction_input_budget import (
    CompactionInputBudget,
    prepare_compaction_input_budget,
)
from harnessix.agent.compaction_summary_request import SUMMARY_TOOL_CALL
from harnessix.agent.model_input_budget import estimate_model_input_tokens
from harnessix.agent.models import (
    EventDraft,
    ModelHistoryPrepared,
    Thread,
    Turn,
    TurnStatus,
)
from harnessix.agent.planning import planning_history_anchors
from harnessix.agent.ports import ModelToolSelection
from harnessix.agent.reducer import get_turn
from harnessix.agent.turn_budget_compaction import (
    STOP_ON_UNKNOWN_USAGE,
    closing_reserve,
    pressure_history_allocation,
    pressure_policies,
    pressure_summary_instructions,
    require_request_slots,
    summary_horizon,
    summary_output_limit,
    summary_request_item,
    summary_requested,
)
from harnessix.artifacts.ports import BatchDiffPublisher
from harnessix.context.compaction import PreparedCompaction, plan_compaction
from harnessix.context.compaction_contracts import CompactionPolicy
from harnessix.context.compaction_runtime_contracts import (
    CompactionRuntimeConfig,
    CompactionTokenWindow,
)
from harnessix.context.contracts import PreparedContext
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.context.tool_result_view import PreparedModelHistory, history_document
from harnessix.context.working_set_view import prepare_model_view
from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.models.contracts import ModelProvider
from harnessix.session.ports import SessionStore

# 摘要输出被截断：用量已对账、窗口未激活。
SUMMARY_TRUNCATED = "provider_summary_truncated"
# 摘要请求正常结束却没有正文（思考模型只推理、不作答）：同样用量已对账、窗口未激活。
SUMMARY_EMPTY = "provider_summary_empty"
# 规划阶段判定本次无法压缩（尚未写入任何压缩记录）。
_PLANNING_INFEASIBLE = frozenset(
    {
        "context_compaction_retained_overflow",
        "context_compaction_no_progress",
        "context_compaction_source_overflow",
    }
)
# 主动压缩遇到以下失败时，不压缩的原请求仍在窗口内：本步保留原历史继续，
# 历史再增长 1/4 前不再触发；超窗触发的被动压缩仍按原错误终止。
# 例外：本Turn第一次摘要截断不退避，下一步换成写短的请求再试一次（ADR 0182）。
_PROACTIVE_SKIPPABLE = _PLANNING_INFEASIBLE | {SUMMARY_TRUNCATED, SUMMARY_EMPTY, SUMMARY_TOOL_CALL}
_BACKOFF_GROWTH_NUMERATOR, _BACKOFF_GROWTH_DENOMINATOR = SKIPPED_COMPACTION_GROWTH


@dataclass(frozen=True, slots=True)
class PreparedHistoryStep:
    thread: Thread
    prepared: PreparedModelHistory
    reactive_compaction_required: bool
    budget_context: PreparedContext | None = None
    budget_tool_selection: ModelToolSelection | None = None


class ModelHistoryHost(Protocol):
    store: SessionStore
    provider: ModelProvider
    _summary_provider: ModelProvider | None
    _batch_diffs: BatchDiffPublisher | None
    _tool_result_view_policy: ToolResultViewPolicy
    _working_set_result_groups: int | None
    _compaction: CompactionRuntimeConfig | None
    _token_window: CompactionTokenWindow | None
    _budget_pressure_compaction: bool
    _compaction_backoff: dict[UUID, int]
    # 共用前缀的摘要请求里模型调用过工具的Turn：本轮之后的压缩改用独立请求（ADR 0167）。
    _isolated_summary_turns: set[UUID]
    # 有摘要被输出上限截断过的Turn：本轮之后的摘要请求写明容量并要求写短（ADR 0182）。
    _concise_summary_turns: set[UUID]
    _fault: Callable[[str], None]

    def _model_tools_for_turn(self, turn: Turn) -> ModelToolSelection: ...

    def _lock(self, thread_id: UUID) -> AbstractAsyncContextManager[None]: ...

    async def _run_compaction(
        self,
        thread: Thread,
        turn: Turn,
        prepared: PreparedModelHistory,
        token: CancelToken,
        planned: PreparedCompaction | None = None,
        *,
        shared_prefix: bool = False,
        concise: bool = False,
    ) -> Thread: ...

    async def _prepare_budget_context(
        self,
        thread: Thread,
        prepared: PreparedModelHistory,
        token: CancelToken,
        selection: ModelToolSelection,
    ) -> PreparedContext | None: ...

    async def _verify_history_artifacts(
        self,
        thread: Thread,
        prepared: PreparedModelHistory,
        token: CancelToken,
    ) -> None: ...


def _requires_compaction(
    host: ModelHistoryHost,
    thread: Thread,
    prepared: PreparedModelHistory,
    reactive_compaction_required: bool,
) -> bool:
    """超窗后的被动压缩，或历史超过触发点；声明窗口且已有真实用量时触发点按真实Token校准。"""
    if host._compaction is None:
        return False
    compaction = calibrated_compaction(host._compaction, host._token_window, thread)
    return (
        reactive_compaction_required
        or _history_utf8_bytes(prepared) > compaction.trigger_history_tokens
    )


def _history_utf8_bytes(prepared: PreparedModelHistory) -> int:
    return sum(len(history_document(item).encode()) for item in prepared.history)


def _compaction_backed_off(
    host: ModelHistoryHost, thread: Thread, turn_id: UUID, prepared: PreparedModelHistory
) -> bool:
    """被跳过的主动压缩在历史再增长四分之一前不重试，但历史越过校准的退避上限后必须重试。"""
    failed_at = host._compaction_backoff.get(turn_id)
    if failed_at is None:
        return False
    history = _history_utf8_bytes(prepared)
    ceiling = backoff_ceiling(host._token_window, thread)
    if ceiling is not None and history > ceiling:
        return False
    return history * _BACKOFF_GROWTH_DENOMINATOR < failed_at * _BACKOFF_GROWTH_NUMERATOR


def _proactive_compaction_paused(
    host: ModelHistoryHost, thread: Thread, turn: Turn, prepared: PreparedModelHistory
) -> bool:
    """主动压缩本步暂不规划：按历史增长的退避仍然有效，或写短的重试要等到下一步（ADR 0182）。

    每个主步骤之前至多一次摘要请求（require_summary_slot与Reducer都这样核对），摘要第一次被截断后
    的重试因此不在同一步发出。那一次不记退避点，这里挡住同一步里因Session变化而重新准备时的再次规划。
    """
    return _compaction_backed_off(host, thread, turn.turn_id, prepared) or (
        turn.turn_id in host._concise_summary_turns and summary_requested(turn)
    )


def _record_skipped_compaction(
    host: ModelHistoryHost,
    turn_id: UUID,
    code: str,
    prepared: PreparedModelHistory,
    *,
    capacity_stated: bool,
) -> None:
    """主动压缩被跳过后记下调度事实（只在内存里）：之后的摘要请求形态，以及何时再试。

    - 摘要请求里调用了工具：本Turn之后改用独立请求（ADR 0167）。
    - 摘要被输出上限截断：本Turn之后的摘要请求写明容量并要求写短（ADR 0182）。被截断的请求没写明容量
      时（本Turn第一次截断的历史阈值压缩）不记退避点，下一步就再试；请求已经写明容量
      （capacity_stated：预算压力压缩的指令，或已经写短的请求）时与其余情况一样退避。
    - 其余情况：历史再增长四分之一前不再规划。
    """
    if code == SUMMARY_TOOL_CALL:
        host._isolated_summary_turns.add(turn_id)
    if code == SUMMARY_TRUNCATED:
        first = turn_id not in host._concise_summary_turns
        host._concise_summary_turns.add(turn_id)
        if first and not capacity_stated:
            # 更早的退避点已被这次规划越过；清掉它，下一步只按触发点判断。
            host._compaction_backoff.pop(turn_id, None)
            return
    host._compaction_backoff[turn_id] = _history_utf8_bytes(prepared)


async def _budget_plan(
    host: ModelHistoryHost,
    thread: Thread,
    turn: Turn,
    prepared: PreparedModelHistory,
    token: CancelToken,
    summary_instructions: str,
) -> tuple[PreparedCompaction | None, PreparedContext | None, ModelToolSelection | None]:
    assert host._compaction is not None
    selection = deepcopy(host._model_tools_for_turn(turn))
    context = await host._prepare_budget_context(thread, prepared, token, selection)
    fixed = estimate_model_input_tokens(
        (), selection.tools, context.instructions if context else None
    )
    # 默认策略下费用未知即停止；无人值守宿主按预留额继续，由摘要槽位检查兜底。
    if not getattr(host, "_unknown_usage", STOP_ON_UNKNOWN_USAGE).continues(turn):
        require_request_slots(turn)
    policies = pressure_policies(
        turn, host._compaction, fixed, estimate_model_input_tokens(prepared.history, (), None)
    )
    if not policies:
        return None, None, None
    wire_budget = prepare_compaction_input_budget(
        getattr(host, "provider", None),
        getattr(host, "_summary_provider", None),
        thread,
        turn,
        prepared,
        selection,
        context,
    )
    # 缩小摘要容量可能让贪心窗口回填旧组，反而失去wire摊销收益。先保留全部
    # 原候选的选择顺序；只有它们均不成立，再试最紧合法窗口，固定组仍完整保留。
    preferences = (None, 512) if pressure_history_allocation(turn, fixed) > 512 else (None,)
    for preference in preferences:
        for policy in policies:
            planned = await _prepaid_pressure_plan(
                host,
                thread,
                turn,
                token,
                policy,
                fixed,
                summary_instructions,
                wire_budget=wire_budget,
                preferred_history_tokens=preference,
            )
            if planned is not None:
                return planned, context, selection
    return None, None, None


async def _prepaid_pressure_plan(
    host: ModelHistoryHost,
    thread: Thread,
    turn: Turn,
    token: CancelToken,
    policy: CompactionPolicy,
    fixed: int,
    summary_instructions: str,
    *,
    wire_budget: CompactionInputBudget | None = None,
    preferred_history_tokens: int | None = None,
) -> PreparedCompaction | None:
    """每个纯候选都必须满足原完整组、摊销和摘要/下一请求/收尾预付边界。"""
    assert host._compaction is not None
    try:
        planned = await plan_compaction(
            thread,
            turn.model_steps + 1,
            host._tool_result_view_policy,
            policy,
            token,
            compaction_id=new_id(),
            anchors=planning_history_anchors(thread),
            preferred_history_tokens=(
                preferred_history_tokens
                if preferred_history_tokens is not None
                else min(
                    policy.target_history_tokens,
                    max(512, pressure_history_allocation(turn, fixed)),
                )
            ),
        )
    except KernelError as error:
        if error.code not in _PLANNING_INFEASIBLE:
            raise
        return None
    if (
        summary_output_limit(host._compaction, planned) == 0
        or len(planned.summary_source) > 1_000_000
    ):
        return None
    if wire_budget is not None:
        costs = wire_budget.estimate_costs(planned, host._compaction, summary_instructions)
        if costs is None:
            return None
        summary_cost, source_input, successor_input = costs
        savings = source_input - successor_input
    else:
        instructions = pressure_summary_instructions(
            summary_instructions, host._compaction, planned
        )
        summary_cost = estimate_model_input_tokens(
            (summary_request_item(planned),), (), instructions
        )
        summary_cost += summary_output_limit(host._compaction, planned)
        savings = (
            planned.plan.source_history_tokens
            - planned.plan.retained_history_tokens
            - planned.plan.policy.summary_reserve_tokens
        )
        successor_input = (
            planned.plan.retained_history_tokens
            + planned.plan.policy.summary_reserve_tokens
            + fixed
        )
    # 同一保守估算尺度判断摊销价值，不把微小窗口缩减当成值得额外付费的压缩。
    future_requests = summary_horizon(turn) - 1
    if summary_cost > savings * future_requests:
        return None
    cost = summary_cost + successor_input + closing_reserve(turn)
    if cost > turn.budget.max_tokens - turn.usage.total_tokens:
        return None
    return planned


async def plan_history_compaction(
    host: ModelHistoryHost,
    thread: Thread,
    model_step: int,
    token: CancelToken,
    compaction_id: UUID,
) -> PreparedCompaction:
    """按校准后的策略规划历史压缩；近期完整组超过目标时，目标至多放宽到目标与触发点的中点。"""
    assert host._compaction is not None
    calibrated = calibrated_compaction(host._compaction, host._token_window, thread)
    return await plan_compaction(
        thread,
        model_step,
        host._tool_result_view_policy,
        calibrated.policy,
        token,
        compaction_id=compaction_id,
        anchors=planning_history_anchors(thread),
        relaxed_target_limit=relaxed_target_limit(calibrated),
    )


def _model_view(
    host: ModelHistoryHost, thread: Thread, model_step: int, *, detached: bool = True
) -> PreparedModelHistory:
    return prepare_model_view(
        thread,
        model_step,
        host._tool_result_view_policy,
        host._working_set_result_groups,
        detached=detached,
    )


async def _commit_if_current(
    host: ModelHistoryHost,
    thread_id: UUID,
    turn_id: UUID,
    model_step: int,
    prepared: PreparedModelHistory,
    token: CancelToken,
) -> Thread | None:
    async with host._lock(thread_id):
        token.checkpoint()
        thread = await host.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        if turn.status in {TurnStatus.CANCELLING, TurnStatus.CANCELLED}:
            raise TurnCancelled
        # 只用来确认Session在准备之后没有变化，比对完即丢弃。
        current = _model_view(host, thread, model_step, detached=False)
        if current != prepared:
            return None
        return await (host._batch_diffs or host.store).append(
            thread_id,
            [
                EventDraft(
                    turn_id=turn_id,
                    payload=ModelHistoryPrepared(
                        inspection=prepared.inspection,
                        decisions=prepared.new_decisions,
                    ),
                )
            ],
            expected_sequence=thread.sequence,
        )


async def prepare_and_commit_model_history(
    host: ModelHistoryHost,
    thread_id: UUID,
    turn_id: UUID,
    model_step: int,
    token: CancelToken,
    *,
    reactive_compaction_required: bool,
    summary_instructions: str,
) -> PreparedHistoryStep:
    """验证后若Session发生变化则重备，直到同一快照完成原子提交。"""

    while True:
        token.checkpoint()
        thread = await host.store.get_thread(thread_id)
        turn = get_turn(thread, turn_id)
        prepared = _model_view(host, thread, model_step)
        budget_context = None
        budget_selection = None
        planned = None
        backed_off = not reactive_compaction_required and _proactive_compaction_paused(
            host, thread, turn, prepared
        )
        required = not backed_off and _requires_compaction(
            host, thread, prepared, reactive_compaction_required
        )
        if (
            not required
            and not backed_off
            and host._compaction is not None
            and host._budget_pressure_compaction
            and not summary_requested(turn)
        ):
            planned, budget_context, budget_selection = await _budget_plan(
                host, thread, turn, prepared, token, summary_instructions
            )
        if required or planned is not None:
            try:
                thread = await host._run_compaction(
                    thread,
                    turn,
                    prepared,
                    token,
                    planned,
                    shared_prefix=not reactive_compaction_required
                    and turn_id not in host._isolated_summary_turns,
                    concise=turn_id in host._concise_summary_turns,
                )
            except KernelError as error:
                if reactive_compaction_required or error.code not in _PROACTIVE_SKIPPABLE:
                    raise
                # 规划失败不留记录；摘要截断或没有正文的记录已按失败关闭且用量已记账。
                # 本步保留原历史继续，不重复规划同一步。
                _record_skipped_compaction(
                    host, turn_id, error.code, prepared, capacity_stated=planned is not None
                )
                thread = await host.store.get_thread(thread_id)
                budget_context = budget_selection = None
            else:
                reactive_compaction_required = False
                # 退避记录的是被跳过时的旧历史；新窗口生效后它不再成立，按新历史重新判断。
                host._compaction_backoff.pop(turn_id, None)
            prepared = _model_view(host, thread, model_step)
        await host._verify_history_artifacts(thread, prepared, token)
        host._fault("runtime.after_history_artifacts_verified")
        committed = await _commit_if_current(host, thread_id, turn_id, model_step, prepared, token)
        if committed is not None:
            host._fault("runtime.after_model_history_prepared")
            return PreparedHistoryStep(
                committed,
                prepared,
                reactive_compaction_required,
                budget_context,
                budget_selection,
            )
