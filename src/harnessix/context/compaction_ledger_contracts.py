"""Compaction账本的合同：Turn里的账本记录，以及推进它的六种账本事件（Agent Event v14起）。

记录如何随事件变化见`thread.compaction_reducer`；本模块只定义形状与记录自身的一致性。
"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from harnessix.context.compaction_contracts import CompactionPlan, CompactionSummary
from harnessix.context.contracts import Digest
from harnessix.context.tool_result_contracts import ToolResultViewDecision
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ContractModel
from harnessix.domain.usage import (
    ModelAttempt,
    ModelAttemptFinished,
    ModelAttemptStarted,
    ModelUsageObserved,
    TokenCount,
)

# 尚未结束的Compaction状态。Turn里有这样的记录时，只能推进账本或取消（thread.reducer.apply_event），
# Turn也不能结束。
COMPACTION_OPEN = frozenset({"planned", "sampling"})


# 一次Compaction在Turn里的账本记录：planned；发起摘要请求后sampling；最后summarized，或failed、
# cancelled、interrupted之一。input/output_tokens_before记规划时的Turn用量，核对候选时据此还原来源
# 状态。unaccounted_request_possible表示摘要请求可能已发出却没有尝试记录。
class CompactionRecord(ContractModel):
    # 本次Compaction的计划，来自`CompactionPlanned`事件。
    plan: CompactionPlan
    # 账本状态：`planned`、`sampling`为开放状态，其余四个为终态；迁移规则见`coherent_state`。
    status: Literal["planned", "sampling", "summarized", "failed", "cancelled", "interrupted"]
    # 规划时Turn已知的输入用量，单位是Provider报告的Token数（`turn.usage.input_tokens`）。
    input_tokens_before: TokenCount
    # 规划时Turn已知的输出用量，单位是Provider报告的Token数（`turn.usage.output_tokens`）。
    output_tokens_before: TokenCount
    # 唯一的一次摘要请求尝试：`planned`时为None，`sampling`与`summarized`时必须存在；终态记录在
    # 请求开始之前就结束时为None。
    attempt: ModelAttempt | None = None
    # 摘要Provider返回的摘要；只有`summarized`时存在。
    summary: CompactionSummary | None = None
    # 候选窗口的历史摘要（`ValidatedCompaction.history_sha256`）；只有`summarized`时存在。
    candidate_history_sha256: Digest | None = None
    # 候选窗口的估算大小，1到8 MiB，单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token =
    # 1 个 UTF-8 字节）；只有`summarized`时存在。
    candidate_history_tokens: int | None = Field(default=None, ge=1, le=8_388_608, strict=True)
    # 失败事实；`failed`、`cancelled`、`interrupted`时必须存在，其余状态为None。
    failure: AgentFailure | None = None
    # 为真表示摘要请求可能已经发出却没有尝试记录（费用未知），禁止自动重试；只出现在没有尝试的
    # `failed`或`interrupted`记录上。
    unaccounted_request_possible: bool = False
    # `CompactionPlanned`事件的序号，等于计划来源事件序号 + 1。
    created_event_sequence: int = Field(ge=2, strict=True)
    # 结束事件（`CompactionSummarized`或`CompactionRejected`）的序号；开放状态时为None。
    finished_event_sequence: int | None = Field(default=None, ge=3, strict=True)
    # 计划事件的时间。
    created_at: AwareDatetime
    # 结束事件的时间；开放状态时为None。
    finished_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def coherent_state(self) -> Self:
        """校验记录的阶段与各字段一致，任一项不满足即以`ValueError`使校验失败。

        Compaction记录的状态机（推进规则见`thread.compaction_reducer`）：
        `planned` → `sampling`（发起摘要请求）→ `summarized`；任何开放阶段（`planned`、
        `sampling`）都可以转入`failed`、`cancelled`或`interrupted`，所以拒绝也可以发生在发起请求之前。

        检查分三组，按以下顺序进行：
        1. 尝试绑定：有尝试时，它属于计划的目标模型步骤且索引为 1（每次Compaction只允许一次请求）。
        2. 时间线（`_validate_timeline`）：开放阶段没有结束时间与结束序号；计划事件紧跟来源快照；
           计划、请求开始、请求结束与记录结束的时间和序号依次排列。
        3. 阶段内容（`_validate_phase_contents`）：各阶段必须有、或不能有的尝试、摘要、候选与
           失败事实。

        Raises:
            ValueError: “摘要尝试必须绑定计划目标步骤且索引为1”，或两个辅助函数的消息。
        """
        if self.attempt is not None and (
            self.attempt.step != self.plan.model_step or self.attempt.index != 1
        ):
            raise ValueError("摘要尝试必须绑定计划目标步骤且索引为1")
        _validate_timeline(self)
        _validate_phase_contents(self)
        return self


def _validate_timeline(record: CompactionRecord) -> None:
    """校验记录的结束标记、事件序号与时间先后。

    - 开放阶段当且仅当没有`finished_at`，也当且仅当没有`finished_event_sequence`。
    - `created_event_sequence`等于计划来源事件序号加 1：计划事件必须紧跟它所依据的Session快照。
    - 结束事件序号晚于计划事件序号；结束时间不早于计划时间。
    - 有尝试时：请求开始不早于计划；请求结束不早于请求开始，也不晚于记录结束。

    Args:
        record: 待校验的Compaction记录。

    Raises:
        ValueError: “压缩运行阶段与结束时间不一致”、“压缩运行阶段与结束事件序号不一致”、“压缩计划
            事件没有紧邻来源快照”、“压缩结束事件序号不晚于计划”、“压缩结束时间早于计划”或
            “摘要请求时间不属于压缩运行”。
    """
    is_open = record.status in COMPACTION_OPEN
    if is_open != (record.finished_at is None):
        raise ValueError("压缩运行阶段与结束时间不一致")
    if is_open != (record.finished_event_sequence is None):
        raise ValueError("压缩运行阶段与结束事件序号不一致")
    if record.created_event_sequence != record.plan.source_event_sequence + 1:
        raise ValueError("压缩计划事件没有紧邻来源快照")
    if (
        record.finished_event_sequence is not None
        and record.finished_event_sequence <= record.created_event_sequence
    ):
        raise ValueError("压缩结束事件序号不晚于计划")
    if record.finished_at is not None and record.finished_at < record.created_at:
        raise ValueError("压缩结束时间早于计划")
    if record.attempt is not None and not _is_attempt_within_record(record, record.attempt):
        raise ValueError("摘要请求时间不属于压缩运行")


def _is_attempt_within_record(record: CompactionRecord, attempt: ModelAttempt) -> bool:
    """摘要请求的开始不早于计划；已结束时，结束不早于开始，且不晚于记录结束（记录已结束时）。

    Args:
        record: Compaction记录。
        attempt: 记录里的摘要请求尝试。

    Returns:
        时间区间满足要求时为True。
    """
    if attempt.started_at < record.created_at:
        return False
    if attempt.finished_at is None:
        return True
    if attempt.finished_at < attempt.started_at:
        return False
    return record.finished_at is None or record.finished_at >= attempt.finished_at


def _validate_phase_contents(record: CompactionRecord) -> None:
    """校验各阶段必须有或不能有的字段：先查尝试（`_validate_attempt_phase`），再查结果字段。

    - `summarized`必须有成功结束的尝试、属于本次Compaction的摘要与候选的摘要和大小，且没有失败事实；
      其他状态都不能带摘要或候选。
    - `failed`、`cancelled`、`interrupted`当且仅当带失败事实。
    - `unaccounted_request_possible`只能出现在没有尝试记录的`failed`或`interrupted`记录上。

    Args:
        record: 待校验的Compaction记录。

    Raises:
        ValueError: `_validate_attempt_phase`的消息，或“已生成摘要缺少成功请求和候选证据”、
            “非摘要完成状态不可预置候选”、“压缩失败阶段缺少一致的失败事实”、“未记账请求风险只能
            绑定无Attempt的失败或中断压缩”。
    """
    _validate_attempt_phase(record)
    if record.status == "summarized":
        if not _has_summary_evidence(record):
            raise ValueError("已生成摘要缺少成功请求和候选证据")
    elif any(
        value is not None
        for value in (
            record.summary,
            record.candidate_history_sha256,
            record.candidate_history_tokens,
        )
    ):
        raise ValueError("非摘要完成状态不可预置候选")
    if (record.status in {"failed", "cancelled", "interrupted"}) != (record.failure is not None):
        raise ValueError("压缩失败阶段缺少一致的失败事实")
    if record.unaccounted_request_possible and (
        record.status not in {"failed", "interrupted"} or record.attempt is not None
    ):
        raise ValueError("未记账请求风险只能绑定无Attempt的失败或中断压缩")


def _validate_attempt_phase(record: CompactionRecord) -> None:
    """`planned`没有尝试，`sampling`必须有尝试；记录进入终态时尝试不能仍在`running`。

    Args:
        record: 待校验的Compaction记录。

    Raises:
        ValueError: “未采样计划不可预置尝试”、“摘要采样缺少尝试”或“压缩终态之前必须结算请求”。
    """
    if record.status == "planned" and record.attempt is not None:
        raise ValueError("未采样计划不可预置尝试")
    if record.status == "sampling" and record.attempt is None:
        raise ValueError("摘要采样缺少尝试")
    is_open = record.status in COMPACTION_OPEN
    if not is_open and record.attempt is not None and record.attempt.status == "running":
        raise ValueError("压缩终态之前必须结算请求")


def _has_summary_evidence(record: CompactionRecord) -> bool:
    """`summarized`记录是否带齐证据：尝试已成功结束，摘要属于本次Compaction，候选摘要和大小都在，
    且没有失败事实。

    Args:
        record: 状态为`summarized`的记录。

    Returns:
        证据齐全时为True。
    """
    return (
        record.attempt is not None
        and record.attempt.status == "completed"
        and record.summary is not None
        and record.summary.compaction_id == record.plan.compaction_id
        and record.candidate_history_sha256 is not None
        and record.candidate_history_tokens is not None
        and record.failure is None
    )


# 规划一次Compaction：计划与随之新冻结的Tool Result视图决定。事件序号必须紧跟计划的来源事件序号。
class CompactionPlanned(ContractModel):
    # 事件类型判别值。
    type: Literal["compaction_planned"] = "compaction_planned"
    # 压缩计划；Reducer按来源快照重算并逐字比对。
    plan: CompactionPlan
    # 规划时新冻结的Tool Result视图决定，至多8192条；写入Turn，但不提交模型历史检查。
    decisions: tuple[ToolResultViewDecision, ...] = Field(default_factory=tuple, max_length=8192)


# 以下三种是摘要请求的尝试账本事件，内嵌普通模型尝试的同名事件；每次Compaction只允许一次请求。
class CompactionAttemptStarted(ContractModel):
    # 事件类型判别值。
    type: Literal["compaction_attempt_started"] = "compaction_attempt_started"
    # 所属Compaction的计划ID。
    compaction_id: UUID
    # 摘要请求的尝试开始事实；步骤等于计划的目标步骤，索引为1。
    event: ModelAttemptStarted


# 摘要请求的累计用量观测。
class CompactionUsageObserved(ContractModel):
    # 事件类型判别值。
    type: Literal["compaction_usage_observed"] = "compaction_usage_observed"
    # 所属Compaction的计划ID。
    compaction_id: UUID
    # 累计用量观测；与上一次观测的差额计入Turn用量。
    event: ModelUsageObserved


# 摘要请求的结束。
class CompactionAttemptFinished(ContractModel):
    # 事件类型判别值。
    type: Literal["compaction_attempt_finished"] = "compaction_attempt_finished"
    # 所属Compaction的计划ID。
    compaction_id: UUID
    # 摘要请求的结束事实；成功结束时必须带完整用量与响应身份。
    event: ModelAttemptFinished


# 提交摘要候选：摘要正文与候选窗口的摘要和大小；Reducer从计划与摘要重算候选并比对。
class CompactionSummarized(ContractModel):
    # 事件类型判别值。
    type: Literal["compaction_summarized"] = "compaction_summarized"
    # 所属Compaction的计划ID，必须等于`summary.compaction_id`。
    compaction_id: UUID
    # 摘要Provider返回的低信任摘要。
    summary: CompactionSummary
    # 候选窗口的历史摘要。
    candidate_history_sha256: Digest
    # 候选窗口的估算大小，1到8 MiB，单位是上下文估算器的Token（`utf8-bytes/v1`，1 Token =
    # 1 个 UTF-8 字节）。
    candidate_history_tokens: int = Field(ge=1, le=8_388_608, strict=True)

    @model_validator(mode="after")
    def matching_identity(self) -> Self:
        """摘要必须属于本次Compaction。

        Raises:
            ValueError: “摘要与压缩运行身份不一致”。
        """
        if self.summary.compaction_id != self.compaction_id:
            raise ValueError("摘要与压缩运行身份不一致")
        return self


# Compaction以失败、取消或中断结束并附上失败事实；摘要请求必须已经结算。
class CompactionRejected(ContractModel):
    # 事件类型判别值。
    type: Literal["compaction_rejected"] = "compaction_rejected"
    # 所属Compaction的计划ID。
    compaction_id: UUID
    # 记录进入的终态：`failed`失败；`cancelled`随Turn取消而结束；`interrupted`随Turn中断而结束
    # （例如进程重启后的恢复收尾）。
    outcome: Literal["failed", "cancelled", "interrupted"]
    # 公开的失败事实。
    failure: AgentFailure
    # 为真表示摘要请求可能已发出却没有尝试记录；含义同`CompactionRecord`的同名字段。
    unaccounted_request_possible: bool = False


# 全部Compaction账本事件，作为Agent事件载荷联合的一部分，按`type`区分。
CompactionEvent = (
    CompactionPlanned
    | CompactionAttemptStarted
    | CompactionUsageObserved
    | CompactionAttemptFinished
    | CompactionSummarized
    | CompactionRejected
)
