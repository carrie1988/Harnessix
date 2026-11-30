"""模型Context规划：定义Compaction计划、锚点与摘要合同。

各合同类的文档字符串已进入冻结的`spec/`，字段说明写在`#`注释里。全部`*_tokens`字段的单位是上下文
估算器的Token（`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节），不是Provider的Token。
"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix.context.contracts import Digest
from harnessix.context.tool_result_contracts import ToolResultViewPolicy
from harnessix.domain.models import ContractModel


class CompactionPolicy(ContractModel):
    """窗口规划预算，不是开启自动压缩或发起付费请求的配置。"""

    # 策略版本，固定为`harnessix.compaction-policy/v1`。
    spec_version: Literal["harnessix.compaction-policy/v1"] = "harnessix.compaction-policy/v1"
    # 本类四个`*_tokens`字段的单位都是UTF-8字节（估算器`utf8-bytes/v1`）；字段名属于持久格式，
    # 沿用旧名。
    # 压缩后窗口（保留Item加摘要）的目标大小，512到8,388,608 字节；必须大于摘要预留。
    target_history_tokens: int = Field(ge=512, le=8_388_608, strict=True)
    # 目标里留给摘要Item的份额，默认4096，256到1,000,000 字节；摘要的完整投影（含封套与转义）不能
    # 超过它。
    summary_reserve_tokens: int = Field(default=4096, ge=256, le=1_000_000, strict=True)
    # 摘要请求的来源文档上限，512到8,388,608 字节；超过时规划失败，不截断重试。
    max_summary_input_tokens: int = Field(ge=512, le=8_388_608, strict=True)
    # 无论预算如何都原样保留的最近闭合组数，默认2，1到8192。
    retain_recent_groups: int = Field(default=2, ge=1, le=8192, strict=True)
    # 扣除摘要预留后至少要省下的量，默认256，1到8,388,608 字节；达不到就不压缩。
    min_savings_tokens: int = Field(default=256, ge=1, le=8_388_608, strict=True)

    @model_validator(mode="after")
    def leave_retained_budget(self) -> Self:
        """摘要预留必须小于目标历史预算，保留历史至少还有1个单位的空间。

        Raises:
            ValueError: “摘要预留必须小于目标历史预算”。
        """
        if self.summary_reserve_tokens >= self.target_history_tokens:
            raise ValueError("摘要预留必须小于目标历史预算")
        return self


class CompactionAnchor(ContractModel):
    """宿主固定的原始Item指纹；保留时扩展到完整闭合组。"""

    # 被固定的原始Item ID；该Item所在的整个闭合组都被保留。
    item_id: UUID
    # 该原始Item规范历史文档的SHA-256；必须与Session里的原始事实相同，不接受视图副本的指纹。
    source_sha256: Digest


class CompactionPlan(ContractModel):
    """无副作用的首窗口选择证据；不能作为活动窗口或执行授权。"""

    # 计划版本，固定为`harnessix.compaction-plan/v1`。
    spec_version: Literal["harnessix.compaction-plan/v1"] = "harnessix.compaction-plan/v1"
    # 选择算法：闭合组前缀由摘要替代，固定组与近期后缀保留（`context.compaction`）。
    strategy: Literal["closed-prefix-with-pins/v1"] = "closed-prefix-with-pins/v1"
    # 大小估算器，固定为`utf8-bytes/v1`。
    estimator: Literal["utf8-bytes/v1"] = "utf8-bytes/v1"
    # 本次Compaction的ID，在Thread内唯一。
    compaction_id: UUID
    # 规划时的Thread。
    thread_id: UUID
    # 规划时的活跃Turn。
    turn_id: UUID
    # 规划所依据的Session快照的事件序号；`CompactionPlanned`事件的序号必须等于它 + 1。
    source_event_sequence: int = Field(ge=1, strict=True)
    # 目标模型步骤，即活跃Turn的下一步骤，1到1000。
    model_step: int = Field(ge=1, le=1000, strict=True)
    # 有效压缩策略（已按优选预算或放宽上限调整）；重放按它重算。
    policy: CompactionPolicy
    # 准备模型历史所用的Tool Result视图策略。
    tool_result_view_policy: ToolResultViewPolicy
    # 宿主固定的锚点，至多64个，Item ID互不相同，都在`pinned_item_ids`里。
    anchors: tuple[CompactionAnchor, ...] = Field(default_factory=tuple, max_length=64)
    # 规划时的模型历史；covered（被摘要替代）与retained（原样保留）按原顺序把它分成两部分。
    source_item_ids: tuple[UUID, ...] = Field(min_length=2, max_length=8192)
    # 被摘要替代的Item ID，至少1个，按原顺序。
    covered_item_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8192)
    # 原样保留的Item ID，至少1个，按原顺序。
    retained_item_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8192)
    # 必须保留的Item：首条用户消息、当前Turn的用户消息与锚点所在闭合组的全部Item。
    pinned_item_ids: tuple[UUID, ...] = Field(min_length=1, max_length=8192)
    # 来源历史（未套用Tool Result视图）各Item规范JSON数组的SHA-256，取自模型历史检查。
    source_history_sha256: Digest
    # 模型视图历史各Item规范JSON数组的SHA-256，取自模型历史检查的`view_history_sha256`。
    model_history_sha256: Digest
    # 所用Tool Result视图决定规范JSON数组的SHA-256。
    decisions_sha256: Digest
    # 交给摘要Provider的摘要来源正文的SHA-256。
    summary_source_sha256: Digest
    # 保留Item规范历史文档数组的SHA-256。
    retained_history_sha256: Digest
    # 模型视图历史全部Item的历史文档大小之和，单位是UTF-8字节（字段名沿用旧名）。
    source_history_tokens: int = Field(ge=1, le=8_388_608, strict=True)
    # 保留Item的历史文档大小之和，单位是UTF-8字节；加摘要预留不超过目标。
    retained_history_tokens: int = Field(ge=1, le=8_388_608, strict=True)
    # 摘要来源正文的大小，单位是UTF-8字节，不超过`policy.max_summary_input_tokens`。
    summary_input_tokens: int = Field(ge=1, le=8_388_608, strict=True)

    @model_validator(mode="after")
    def partition_and_budgets(self) -> Self:
        """校验分区与预算，任一不满足即校验失败。

        覆盖集与保留集恰好划分来源且保持原顺序，固定集与锚点都在保留集里；保留量加摘要预留不超过
        目标，扣除后省下的不少于最小缩减量；摘要来源不超过输入上限。

        公式：预留后占用 = 保留大小 + 摘要预留 ≤ 目标；来源大小 − 预留后占用 ≥ 最小缩减量。

        Raises:
            ValueError: `_validate_partition`的消息，或“压缩锚点重复或未固定保留”、“保留历史与
                摘要预留超过目标预算”、“压缩计划没有达到最小缩减量”、“摘要来源超过输入预算”。
        """
        _validate_partition(self)
        pinned = set(self.pinned_item_ids)
        anchor_ids = [anchor.item_id for anchor in self.anchors]
        if len(set(anchor_ids)) != len(anchor_ids) or not set(anchor_ids) <= pinned:
            raise ValueError("压缩锚点重复或未固定保留")
        reserved = self.retained_history_tokens + self.policy.summary_reserve_tokens
        if reserved > self.policy.target_history_tokens:
            raise ValueError("保留历史与摘要预留超过目标预算")
        if self.source_history_tokens - reserved < self.policy.min_savings_tokens:
            raise ValueError("压缩计划没有达到最小缩减量")
        if self.summary_input_tokens > self.policy.max_summary_input_tokens:
            raise ValueError("摘要来源超过输入预算")
        return self


def _validate_partition(plan: CompactionPlan) -> None:
    """校验覆盖集、保留集与固定集：各自无重复，覆盖集与保留集恰好划分来源，固定集在保留集里，
    三者都保持来源中的原顺序。

    Args:
        plan: 待校验的压缩计划。

    Raises:
        ValueError: “压缩计划Item身份重复”、“压缩覆盖集、保留集和固定集不能构成来源分区”或
            “压缩分区必须维持原历史顺序”。
    """
    source = set(plan.source_item_ids)
    covered = set(plan.covered_item_ids)
    retained = set(plan.retained_item_ids)
    pinned = set(plan.pinned_item_ids)
    for ids in (
        plan.source_item_ids,
        plan.covered_item_ids,
        plan.retained_item_ids,
        plan.pinned_item_ids,
    ):
        if len(set(ids)) != len(ids):
            raise ValueError("压缩计划Item身份重复")
    if covered & retained or covered | retained != source or not pinned <= retained:
        raise ValueError("压缩覆盖集、保留集和固定集不能构成来源分区")
    for ids in (plan.covered_item_ids, plan.retained_item_ids, plan.pinned_item_ids):
        selected = set(ids)
        if tuple(item_id for item_id in plan.source_item_ids if item_id in selected) != ids:
            raise ValueError("压缩分区必须维持原历史顺序")


class CompactionSummary(ContractModel):
    """待验证的低信任摘要正文；不包含工具、审批或窗口发布权限。"""

    # 摘要版本，固定为`harnessix.compaction-summary/v1`。
    spec_version: Literal["harnessix.compaction-summary/v1"] = "harnessix.compaction-summary/v1"
    # 所属Compaction的ID，必须等于计划的`compaction_id`。
    compaction_id: UUID
    # 摘要正文，1到1,000,000个字符，不能全是空白或含NUL。
    text: str = Field(min_length=1, max_length=1_000_000)

    @field_validator("text")
    @classmethod
    def valid_text(cls, value: str) -> str:
        """摘要不能全是空白或含NUL，且必须能编码为UTF-8。

        Raises:
            ValueError: “摘要不允许空白或NUL”，或“摘要必须是有效UTF-8文本”。
        """
        if not value.strip() or "\x00" in value:
            raise ValueError("摘要不允许空白或NUL")
        try:
            value.encode()
        except UnicodeEncodeError:
            raise ValueError("摘要必须是有效UTF-8文本") from None
        return value
