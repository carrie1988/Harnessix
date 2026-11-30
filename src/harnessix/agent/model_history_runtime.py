"""下一步模型历史的准备规则：模型视图、何时压缩、跳过后的退避，以及压缩规划的参数。

这里只有无状态的规则，输入全部由参数给出。把规则串成“准备→必要时压缩→验证→原子冻结”的流程、
保存调度状态并写入Session的是`compaction_runner.CompactionCoordinator`。

本模块不负责：读写Session、调用Provider、保存任何跨步骤的状态。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from harnessix.agent.compaction_calibration import (
    SKIPPED_COMPACTION_GROWTH,
    backoff_ceiling,
    calibrated_compaction,
    relaxed_target_limit,
)
from harnessix.agent.compaction_summary_request import SUMMARY_TOOL_CALL
from harnessix.agent.planning import planning_history_anchors
from harnessix.context.compaction import PreparedCompaction, plan_compaction
from harnessix.context.compaction_runtime_contracts import (
    CompactionRuntimeConfig,
    CompactionTokenWindow,
)
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.context.tool_result_view import PreparedModelHistory, history_document
from harnessix.context.working_set_view import prepare_model_view
from harnessix.domain.cancellation import CancelToken
from harnessix.thread.models import Thread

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
PROACTIVE_SKIPPABLE = _PLANNING_INFEASIBLE | {SUMMARY_TRUNCATED, SUMMARY_EMPTY, SUMMARY_TOOL_CALL}
_BACKOFF_GROWTH_NUMERATOR, _BACKOFF_GROWTH_DENOMINATOR = SKIPPED_COMPACTION_GROWTH


@dataclass(frozen=True, slots=True)
class PreparedHistoryStep:
    """一次历史准备的结果。

    `thread`是已提交`ModelHistoryPrepared`之后的投影，`prepared`是冻结的模型历史，
    `reactive_compaction_required`说明超窗触发的被动压缩是否仍待完成。
    """

    thread: Thread
    prepared: PreparedModelHistory
    reactive_compaction_required: bool


def requires_compaction(
    compaction: CompactionRuntimeConfig | None,
    token_window: CompactionTokenWindow | None,
    thread: Thread,
    prepared: PreparedModelHistory,
    reactive_compaction_required: bool,
) -> bool:
    """判断本步是否要压缩：超窗后的被动压缩，或历史超过触发点。

    声明了窗口且已有真实用量时，触发点按真实Token校准。未配置压缩时恒为False。
    """
    if compaction is None:
        return False
    calibrated = calibrated_compaction(compaction, token_window, thread)
    return (
        reactive_compaction_required
        or history_utf8_bytes(prepared) > calibrated.trigger_history_tokens
    )


def history_utf8_bytes(prepared: PreparedModelHistory) -> int:
    """模型历史各文档的UTF-8字节总数；触发点与退避点都按这个口径比较。"""
    return sum(len(history_document(item).encode()) for item in prepared.history)


def compaction_backed_off(
    backoff: Mapping[UUID, int],
    token_window: CompactionTokenWindow | None,
    thread: Thread,
    turn_id: UUID,
    prepared: PreparedModelHistory,
) -> bool:
    """判断被跳过的主动压缩是否仍在退避中。

    历史再增长四分之一前不重试；但历史越过校准的退避上限后必须重试，否则会一直退避到放不下。

    Args:
        backoff: 各Turn上次跳过压缩时的历史字节数。
        token_window: 模型窗口的Token声明；None时退避不设上限。
        thread: 当前Thread，用于按真实用量校准上限。
        turn_id: 当前Turn。
        prepared: 本步的模型历史。
    """
    failed_at = backoff.get(turn_id)
    if failed_at is None:
        return False
    history = history_utf8_bytes(prepared)
    ceiling = backoff_ceiling(token_window, thread)
    if ceiling is not None and history > ceiling:
        return False
    return history * _BACKOFF_GROWTH_DENOMINATOR < failed_at * _BACKOFF_GROWTH_NUMERATOR


async def plan_history_compaction(
    compaction: CompactionRuntimeConfig,
    token_window: CompactionTokenWindow | None,
    policy: ToolResultViewPolicy,
    thread: Thread,
    model_step: int,
    token: CancelToken,
    compaction_id: UUID,
) -> PreparedCompaction:
    """按校准后的策略规划历史压缩；近期完整组超过目标时，目标至多放宽到目标与触发点的中点。

    只做规划，不写入Session。

    Raises:
        KernelError: 规划判定本次无法压缩（保留部分仍超限、没有进展等）。
        TurnCancelled: 规划期间Turn被取消。
    """
    calibrated = calibrated_compaction(compaction, token_window, thread)
    return await plan_compaction(
        thread,
        model_step,
        policy,
        calibrated.policy,
        token,
        compaction_id=compaction_id,
        anchors=planning_history_anchors(thread),
        relaxed_target_limit=relaxed_target_limit(calibrated),
    )


def model_view(
    policy: ToolResultViewPolicy, thread: Thread, model_step: int, *, detached: bool = True
) -> PreparedModelHistory:
    """按工具结果视图策略生成第`model_step`步的模型历史视图。

    `detached`为False时结果与Thread共享对象，只能用于比对后丢弃。
    """
    return prepare_model_view(
        thread,
        model_step,
        policy,
        None,
        detached=detached,
    )
