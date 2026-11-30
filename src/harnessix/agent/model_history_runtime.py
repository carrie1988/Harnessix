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
    backoff_ceiling_utf8_bytes,
    calibrated_compaction,
    relaxed_target_limit_utf8_bytes,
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
# 摘要写得超过字节预留：正文的UTF-8字节超过预留（`summary_stream`读完流后在响应终态处报出），或
# 完整投影（JSON转义与摘要Item封套）超过预留（`context.compaction.validate_compaction`）。两处都在
# 摘要尝试结束、用量已对账之后报出，窗口未激活。
SUMMARY_OVERFLOW = "context_compaction_summary_overflow"
# 模型把摘要写得太长的两种结果：被输出上限截断，或超过字节预留。主动压缩遇到它们时按ADR 0182处理：
# 本Turn第一次不退避、下一步改用写明容量的请求，之后再遇到才按历史增长退避。
SUMMARY_TOO_LONG = frozenset({SUMMARY_TRUNCATED, SUMMARY_OVERFLOW})
# 规划阶段判定本次无法压缩（尚未写入任何压缩记录）的错误码：固定项与近期完整组超过保留预算、
# 没有可压缩前缀或缩减量不足、摘要来源超过摘要请求的输入预算。
_PLANNING_INFEASIBLE = frozenset(
    {
        "context_compaction_retained_overflow",
        "context_compaction_no_progress",
        "context_compaction_source_overflow",
    }
)
# 主动压缩遇到以下失败时，不压缩的原请求仍在窗口内：本步保留原历史继续，
# 历史再增长 1/4 前不再触发；超窗触发的被动压缩仍按原错误终止。
# 例外：本Turn第一次摘要写得太长（`SUMMARY_TOO_LONG`）不退避，下一步换成写短的请求再试一次
# （ADR 0182）。
PROACTIVE_SKIPPABLE = _PLANNING_INFEASIBLE | SUMMARY_TOO_LONG | {SUMMARY_EMPTY, SUMMARY_TOOL_CALL}
# 退避增长比例的分子与分母（取自`SKIPPED_COMPACTION_GROWTH`，即 5/4）：历史达到跳过时的 5/4，
# 也就是再增长四分之一之后，被跳过的主动压缩才重新规划。
_BACKOFF_GROWTH_NUMERATOR, _BACKOFF_GROWTH_DENOMINATOR = SKIPPED_COMPACTION_GROWTH


@dataclass(frozen=True, slots=True)
class PreparedHistoryStep:
    """一次历史准备的结果。

    由`CompactionCoordinator.prepare_model_history`在提交`ModelHistoryPrepared`之后创建并返回给
    `AgentRuntime._drive`；不可变。
    """

    # 已提交`ModelHistoryPrepared`之后的Thread投影。
    thread: Thread
    # 本步冻结的模型历史（独立副本），随后放进模型请求。
    prepared: PreparedModelHistory
    # 超窗触发的被动压缩是否仍待完成：压缩成功后为False；未配置压缩时保持调用方传入的值。
    reactive_compaction_required: bool


def requires_compaction(
    compaction: CompactionRuntimeConfig | None,
    token_window: CompactionTokenWindow | None,
    thread: Thread,
    prepared: PreparedModelHistory,
    reactive_compaction_required: bool,
) -> bool:
    """判断本步是否要压缩：超窗后的被动压缩，或历史超过触发点。

    触发点与历史大小都以上下文估算器的UTF-8字节数计（`utf8-bytes/v1`）。声明了窗口且已有真实用量时，
    触发点按最近一次已完成主请求的“估算字节/真实输入Token”比例从真实窗口换算而来（方法见
    `calibrated_compaction`），换算后的触发点仍是UTF-8字节数，不是真实Token数。未配置压缩时恒为False。

    Args:
        compaction: 自动压缩配置；None表示未配置压缩。
        token_window: 模型窗口的Token声明；None表示不校准，直接用配置的触发点。
        thread: 当前Thread，用于读取最近一次真实输入用量做校准。
        prepared: 本步的模型历史视图。
        reactive_compaction_required: Provider报告上下文超窗后是否要求本步先做被动压缩。

    Returns:
        已配置压缩，且要求被动压缩或历史大小（UTF-8字节数）超过校准后的`trigger_history_tokens`
        时为True；否则为False。
    """
    if compaction is None:
        return False
    calibrated = calibrated_compaction(compaction, token_window, thread)
    return (
        reactive_compaction_required
        or history_utf8_bytes(prepared) > calibrated.trigger_history_tokens
    )


def history_utf8_bytes(prepared: PreparedModelHistory) -> int:
    """计算模型历史各文档的UTF-8字节总数；触发点与退避点都按这个口径比较。

    这个数就是上下文估算器的 Token 数（`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节）。

    Args:
        prepared: 本步的模型历史视图。

    Returns:
        每个历史Item规范JSON文档（`history_document`）的UTF-8字节数之和；没有历史时为0。
    """
    return sum(len(history_document(item).encode()) for item in prepared.history)


def compaction_backed_off(
    backoff_utf8_bytes: Mapping[UUID, int],
    token_window: CompactionTokenWindow | None,
    thread: Thread,
    turn_id: UUID,
    prepared: PreparedModelHistory,
) -> bool:
    """判断被跳过的主动压缩是否仍在退避中。

    历史再增长四分之一前不重试；但历史越过校准的退避上限后必须重试，否则会一直退避到放不下。

    Args:
        backoff_utf8_bytes: 各Turn上次跳过压缩时的历史大小（退避点），单位是上下文估算器的
            UTF-8字节数（`history_utf8_bytes`）；没有登记的Turn不在退避中。
        token_window: 模型窗口的Token声明；None时退避不设上限。
        thread: 当前Thread，用于按真实用量校准上限。
        turn_id: 当前Turn。
        prepared: 本步的模型历史。

    Returns:
        True表示仍在退避、本步不规划主动压缩：该Turn有退避点，历史没有越过退避上限，且历史小于
        退避点的 5/4。False表示没有退避点、历史越过了退避上限，或历史已增长到退避点的 5/4 及以上。
    """
    # 退避点：该Turn上次跳过压缩时的历史UTF-8字节数；没有时不在退避中。
    failed_at_utf8_bytes = backoff_utf8_bytes.get(turn_id)
    if failed_at_utf8_bytes is None:
        return False
    current_history_utf8_bytes = history_utf8_bytes(prepared)
    # 退避上限（UTF-8字节数）：历史越过它时不再退避；None表示没有声明窗口或还没有观测，不设上限。
    ceiling_utf8_bytes = backoff_ceiling_utf8_bytes(token_window, thread)
    if ceiling_utf8_bytes is not None and current_history_utf8_bytes > ceiling_utf8_bytes:
        return False
    return (
        current_history_utf8_bytes * _BACKOFF_GROWTH_DENOMINATOR
        < failed_at_utf8_bytes * _BACKOFF_GROWTH_NUMERATOR
    )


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

    Args:
        compaction: 自动压缩配置。
        token_window: 模型窗口的Token声明；None表示不按真实用量校准。
        policy: 工具结果在模型历史中的视图策略。
        thread: 当前Thread。
        model_step: 压缩之后将要执行的模型步骤序号。
        token: 本Turn的取消令牌。
        compaction_id: 本次压缩记录的身份，由调用方生成。

    Returns:
        规划证据（见`PreparedCompaction`）：压缩计划、规划所用的模型历史、摘要来源正文与保留的
        历史Item；调用方仍须核对来源Artifact并持久化尝试。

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
        relaxed_target_limit_utf8_bytes=relaxed_target_limit_utf8_bytes(calibrated),
    )


def model_view(
    policy: ToolResultViewPolicy, thread: Thread, model_step: int, *, detached: bool = True
) -> PreparedModelHistory:
    """按工具结果视图策略生成第`model_step`步的模型历史视图。

    `detached`为False时结果与Thread共享对象，只能用于比对后丢弃。

    Args:
        policy: 工具结果在模型历史中的视图策略。
        thread: 当前Thread。
        model_step: 要生成视图的模型步骤序号。
        detached: 为True（默认）时返回独立副本，可以放进模型请求；为False时未改写的Item与Thread
            共享对象（ADR 0155），调用方不得修改或保留。

    Returns:
        第`model_step`步的模型历史视图：发给模型的Item、检查记录、新冻结的视图决定与引用的
        Artifact。
    """
    return prepare_model_view(
        thread,
        model_step,
        policy,
        None,
        detached=detached,
    )
