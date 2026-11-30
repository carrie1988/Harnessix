"""Tool Result模型视图与模型历史检查的合同。

每个Tool Result首次进入模型历史时冻结一条视图决定：公开字段的规范JSON不超过`max_inline_utf8_bytes`
的原样放入（inline），超过的换成预览加完整Artifact引用（artifact_reference）。决定写入Session后不再
改变，之后的步骤与重放都按它得出相同的视图。每个模型步骤另记一份模型历史检查（`ModelHistoryPrepared`），
记录视图的计数、大小与摘要。已发布版本冻结在`spec/`。

不负责：生成与核对决定（`context.tool_result_view`）。
"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, model_validator

from harnessix.artifacts.contracts import ArtifactRef
from harnessix.domain.models import ContractModel

# 各合同的spec_version取值。TOOL_RESULT_OMISSION_VERSION标记替换正文里的省略说明，
# STALE_TOOL_RESULT_VERSION标记工作集视图里旧结果的占位。
# 视图策略与视图决定的版本（`ToolResultViewPolicy`、`ToolResultViewDecision`）。
TOOL_RESULT_VIEW_VERSION: Literal["harnessix.tool-result-model-view/v1"] = (
    "harnessix.tool-result-model-view/v1"
)
# 替换正文里`model_view`省略说明的版本，发给模型，也由`_validate_omission`逐字核对。
TOOL_RESULT_OMISSION_VERSION: Literal["harnessix.tool-result-omission/v1"] = (
    "harnessix.tool-result-omission/v1"
)
# 模型历史检查v1：没有活动摘要窗口、没有工作集遮蔽的视图。
MODEL_HISTORY_INSPECTION_VERSION: Literal["harnessix.model-history-inspection/v1"] = (
    "harnessix.model-history-inspection/v1"
)
# 模型历史检查v2：视图来自活动摘要窗口，另记窗口身份。
MODEL_HISTORY_INSPECTION_V2_VERSION: Literal["harnessix.model-history-inspection/v2"] = (
    "harnessix.model-history-inspection/v2"
)
# 模型历史检查v3：在v1视图上叠加工作集遮蔽，另记保留组数与占位数。
MODEL_HISTORY_INSPECTION_V3_VERSION: Literal["harnessix.model-history-inspection/v3"] = (
    "harnessix.model-history-inspection/v3"
)
# 工作集视图里旧结果占位的版本，写在占位的`spec_version`里发给模型。
STALE_TOOL_RESULT_VERSION: Literal["harnessix.stale-tool-result/v1"] = (
    "harnessix.stale-tool-result/v1"
)


# Tool Result模型视图策略：公开字段的规范JSON不超过max_inline_utf8_bytes时原样放入，否则换成引用。
class ToolResultViewPolicy(ContractModel):
    # 策略版本，固定为`harnessix.tool-result-model-view/v1`。
    spec_version: Literal["harnessix.tool-result-model-view/v1"] = TOOL_RESULT_VIEW_VERSION
    # 内联上限：结果公开字段规范JSON的UTF-8字节数，默认64 KiB，1024到1,000,000。
    max_inline_utf8_bytes: int = Field(default=64 * 1024, ge=1024, le=1_000_000, strict=True)


# Tool Result引用的一个Artifact及其用途：tool_result是完整结果，process_output与action_output是命令
# 或Action的输出，batch_effect与action_review是差异，artifact_page是read_artifact返回的一页。
class ToolResultArtifactBinding(ContractModel):
    # Artifact的用途，判定规则见`tool_result_view._bindings`；同一决定里每种用途至多一次。
    purpose: Literal[
        "tool_result",
        "process_output",
        "batch_effect",
        "action_review",
        "action_output",
        "artifact_page",
    ]
    # 被引用的Artifact；同一决定里每个Artifact至多绑定一次。
    artifact: ArtifactRef


# 对一个Tool Result冻结的模型视图决定：策略、冻结时的上限、原正文与视图的摘要和字节数、引用的
# Artifact，以及artifact_reference时的替换输出。inline时视图与原正文相同；artifact_reference时原正文
# 必须超过上限，并恰有一个完整的tool_result Artifact。
class ToolResultViewDecision(ContractModel):
    # 决定版本，固定为`harnessix.tool-result-model-view/v1`。
    spec_version: Literal["harnessix.tool-result-model-view/v1"] = TOOL_RESULT_VIEW_VERSION
    # 被决定的Tool Result Item。
    item_id: UUID
    # 该结果对应的调用ID。
    call_id: UUID
    # `inline`：视图就是原结果；`artifact_reference`：输出换成预览、省略说明与Artifact引用。
    strategy: Literal["inline", "artifact_reference"]
    # 冻结时策略的内联上限（UTF-8字节）；之后提交的新决定必须与当前策略的上限相同。
    limit_utf8_bytes: int = Field(ge=1024, le=1_000_000, strict=True)
    # 原结果公开字段规范JSON的SHA-256。
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 原结果公开字段规范JSON的UTF-8字节数，1到8 MiB。
    source_utf8_bytes: int = Field(ge=1, le=8_388_608)
    # 视图公开字段规范JSON的SHA-256；`inline`时等于`source_sha256`。
    view_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 视图公开字段规范JSON的UTF-8字节数，不超过`limit_utf8_bytes`。
    view_utf8_bytes: int = Field(ge=1, le=1_000_000)
    # 结果引用的Artifact，至多2个（输出Artifact与diff_artifact）。
    references: tuple[ToolResultArtifactBinding, ...] = Field(default_factory=tuple, max_length=2)
    # `artifact_reference`时冻结的替换输出（`preview`、`artifact`、`model_view`三项）；
    # `inline`时为None。
    replacement_output: JsonValue = None

    @model_validator(mode="after")
    def strategy_is_consistent(self) -> Self:
        """校验决定自洽，任一不满足即校验失败。

        引用的用途与Artifact不重复，视图不超过上限；inline没有替换且摘要相同；artifact_reference的
        替换正文只含预览、Artifact与省略说明，并与决定的字段一致。

        Raises:
            ValueError: “Tool Result Artifact绑定重复”、“Tool Result模型视图超过冻结上限”、
                “Inline Tool Result不得包含替换且摘要必须一致”，或`_validate_reference_replacement`
                的消息。
        """
        _validate_unique_bindings(self.references)
        if self.view_utf8_bytes > self.limit_utf8_bytes:
            raise ValueError("Tool Result模型视图超过冻结上限")
        if self.strategy == "inline":
            if (
                self.replacement_output is not None
                or self.source_sha256 != self.view_sha256
                or self.source_utf8_bytes != self.view_utf8_bytes
            ):
                raise ValueError("Inline Tool Result不得包含替换且摘要必须一致")
            return self
        _validate_reference_replacement(self)
        return self


def _validate_unique_bindings(references: tuple[ToolResultArtifactBinding, ...]) -> None:
    """校验同一决定里每种用途、每个Artifact都只绑定一次。

    Args:
        references: 决定里的Artifact绑定。

    Raises:
        ValueError: 用途或Artifact重复，消息为“Tool Result Artifact绑定重复”。
    """
    purposes = [binding.purpose for binding in references]
    artifact_ids = [binding.artifact.artifact_id for binding in references]
    if len(set(purposes)) != len(purposes) or len(set(artifact_ids)) != len(artifact_ids):
        raise ValueError("Tool Result Artifact绑定重复")


def _validate_reference_replacement(decision: ToolResultViewDecision) -> None:
    """校验`artifact_reference`决定：原正文超过上限，恰有一个完整的`tool_result` Artifact，替换正文
    恰好由`preview`、`artifact`与`model_view`三项组成，其中`artifact`等于绑定的Artifact，
    `model_view`是与决定一致的省略说明（`_validate_omission`）。

    Args:
        decision: 策略为`artifact_reference`的决定。

    Raises:
        ValueError: “Artifact Tool Result替换缺少完整引用或未超过上限”，或“Tool Result替换正文与
            冻结决定不一致”。
    """
    bindings = [binding for binding in decision.references if binding.purpose == "tool_result"]
    replacement = decision.replacement_output
    if (
        decision.source_utf8_bytes <= decision.limit_utf8_bytes
        or len(bindings) != 1
        or not bindings[0].artifact.complete
        or not isinstance(replacement, dict)
    ):
        raise ValueError("Artifact Tool Result替换缺少完整引用或未超过上限")
    preview = replacement.get("preview")
    if (
        set(replacement) != {"preview", "artifact", "model_view"}
        or replacement.get("artifact") != bindings[0].artifact.model_dump(mode="json")
        or not isinstance(replacement.get("model_view"), dict)
    ):
        raise ValueError("Tool Result替换正文与冻结决定不一致")
    omission = replacement["model_view"]
    assert isinstance(omission, dict)
    _validate_omission(omission, preview, decision)


# 替换正文可以省略的输出字段：整段预览，或预览里的匹配列表、路径列表。
_OMITTABLE_FIELDS = frozenset({"preview", "matches", "paths"})


def _validate_omission(
    omission: dict[str, JsonValue], preview: JsonValue, decision: ToolResultViewDecision
) -> None:
    """省略说明必须与决定一致。

    省略字段只能是`_OMITTABLE_FIELDS`之一：省略整段`preview`时替换正文里的预览为None；省略
    `matches`或`paths`时预览是不含该字段的字典。说明本身逐字等于由决定的来源字节数与摘要构造的说明。

    Args:
        omission: 替换正文里的`model_view`省略说明。
        preview: 替换正文里的`preview`值；不存在时为None。
        decision: 所属的决定，提供来源字节数与摘要。

    Raises:
        ValueError: 省略说明与决定不一致，消息为“Tool Result替换正文与冻结决定不一致”。
    """
    field = omission.get("omitted_field")
    expected_omission = {
        "spec_version": TOOL_RESULT_OMISSION_VERSION,
        "reason": "inline_budget_exceeded",
        "source_utf8_bytes": decision.source_utf8_bytes,
        "source_sha256": decision.source_sha256,
        "omitted_field": field,
    }
    if (
        not isinstance(field, str)
        or field not in _OMITTABLE_FIELDS
        or (field == "preview" and preview is not None)
        or (field != "preview" and (not isinstance(preview, dict) or field in preview))
        or omission != expected_omission
    ):
        raise ValueError("Tool Result替换正文与冻结决定不一致")


# 一个模型步骤的模型历史检查v1（v13起）：历史Item数、两种策略的结果数、Artifact引用数、结果原正文与
# 视图的总字节，以及原历史、视图历史与所用决定的摘要。
class ModelHistoryInspection(ContractModel):
    # 检查记录版本，固定为`harnessix.model-history-inspection/v1`。
    spec_version: Literal["harnessix.model-history-inspection/v1"] = (
        MODEL_HISTORY_INSPECTION_VERSION
    )
    # 本Turn内的模型步骤序号，1到1000。
    model_step: int = Field(ge=1, le=1000)
    # 准备视图所用的视图策略。
    policy: ToolResultViewPolicy
    # 视图来源历史的Item数，1到8192。
    history_items: int = Field(ge=1, le=8192)
    # 来源历史里的Tool Result数，等于`inline_results` + `artifact_reference_results`。
    tool_results: int = Field(ge=0, le=8192)
    # 取`inline`策略的结果数。
    inline_results: int = Field(ge=0, le=8192)
    # 取`artifact_reference`策略的结果数。
    artifact_reference_results: int = Field(ge=0, le=8192)
    # 视图引用的Artifact绑定总数。
    artifact_bindings: int = Field(ge=0, le=16384)
    # 各结果原公开字段规范JSON的UTF-8字节数之和。
    source_tool_result_utf8_bytes: int = Field(ge=0, le=8_388_608)
    # 各结果视图公开字段规范JSON的UTF-8字节数之和，不超过原字节数之和。
    view_tool_result_utf8_bytes: int = Field(ge=0, le=8_388_608)
    # 来源历史各Item规范JSON数组的SHA-256。
    source_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 实际发给模型的视图历史各Item规范JSON数组的SHA-256。
    view_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 所用决定（按结果顺序）规范JSON数组的SHA-256。
    decisions_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def counts_are_consistent(self) -> Self:
        """两种策略的结果数之和等于结果数且不超过Item数，视图总字节不超过原正文。

        Raises:
            ValueError: “Tool Result模型视图策略计数不一致”、“Tool Result数量超过历史Item数量”或
                “Tool Result模型视图不得扩大正文”。
        """
        if self.tool_results != self.inline_results + self.artifact_reference_results:
            raise ValueError("Tool Result模型视图策略计数不一致")
        if self.tool_results > self.history_items:
            raise ValueError("Tool Result数量超过历史Item数量")
        if self.view_tool_result_utf8_bytes > self.source_tool_result_utf8_bytes:
            raise ValueError("Tool Result模型视图不得扩大正文")
        return self


class ModelHistoryInspectionV2(ContractModel):
    """绑定已发布活动窗口；原v1字段继续描述本次实际模型历史。"""

    # 检查记录版本，固定为`harnessix.model-history-inspection/v2`。
    spec_version: Literal["harnessix.model-history-inspection/v2"] = (
        MODEL_HISTORY_INSPECTION_V2_VERSION
    )
    # 本Turn内的模型步骤序号，1到1000。
    model_step: int = Field(ge=1, le=1000)
    # 准备视图所用的视图策略。
    policy: ToolResultViewPolicy
    # 视图来源历史的Item数，1到8192。
    history_items: int = Field(ge=1, le=8192)
    # 来源历史里的Tool Result数，等于`inline_results` + `artifact_reference_results`。
    tool_results: int = Field(ge=0, le=8192)
    # 取`inline`策略的结果数。
    inline_results: int = Field(ge=0, le=8192)
    # 取`artifact_reference`策略的结果数。
    artifact_reference_results: int = Field(ge=0, le=8192)
    # 视图引用的Artifact绑定总数。
    artifact_bindings: int = Field(ge=0, le=16384)
    # 各结果原公开字段规范JSON的UTF-8字节数之和。
    source_tool_result_utf8_bytes: int = Field(ge=0, le=8_388_608)
    # 各结果视图公开字段规范JSON的UTF-8字节数之和，不超过原字节数之和。
    view_tool_result_utf8_bytes: int = Field(ge=0, le=8_388_608)
    # 来源历史各Item规范JSON数组的SHA-256。
    source_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 实际发给模型的视图历史各Item规范JSON数组的SHA-256。
    view_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 所用决定（按结果顺序）规范JSON数组的SHA-256。
    decisions_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 视图所依据的活动窗口ID。
    window_id: UUID
    # 该窗口发布时记录的窗口历史摘要（`CompactionWindow.history_sha256`）。
    window_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 准备本视图时Thread原始模型历史的Item数（含窗口覆盖掉的部分）。
    raw_history_items: int = Field(ge=1, le=8_388_608, strict=True)

    @model_validator(mode="after")
    def counts_are_consistent(self) -> Self:
        """两种策略的结果数之和等于结果数且不超过Item数，视图总字节不超过原正文。

        Raises:
            ValueError: “Tool Result模型视图策略计数不一致”、“Tool Result数量超过历史Item数量”或
                “Tool Result模型视图不得扩大正文”。
        """
        if self.tool_results != self.inline_results + self.artifact_reference_results:
            raise ValueError("Tool Result模型视图策略计数不一致")
        if self.tool_results > self.history_items:
            raise ValueError("Tool Result数量超过历史Item数量")
        if self.view_tool_result_utf8_bytes > self.source_tool_result_utf8_bytes:
            raise ValueError("Tool Result模型视图不得扩大正文")
        return self


class ModelHistoryInspectionV3(ContractModel):
    """工作集视图：v1字段描述按决定准备的基础视图，view摘要绑定遮蔽后实际模型历史。

    只保留最近若干工具调用组的结果正文；更早结果的输出换成固定占位，Native事实不变。
    """

    # 检查记录版本，固定为`harnessix.model-history-inspection/v3`。
    spec_version: Literal["harnessix.model-history-inspection/v3"] = (
        MODEL_HISTORY_INSPECTION_V3_VERSION
    )
    # 本Turn内的模型步骤序号，1到1000。
    model_step: int = Field(ge=1, le=1000)
    # 准备视图所用的视图策略。
    policy: ToolResultViewPolicy
    # 视图来源历史的Item数，1到8192。
    history_items: int = Field(ge=1, le=8192)
    # 来源历史里的Tool Result数，等于`inline_results` + `artifact_reference_results`。
    tool_results: int = Field(ge=0, le=8192)
    # 取`inline`策略的结果数。
    inline_results: int = Field(ge=0, le=8192)
    # 取`artifact_reference`策略的结果数。
    artifact_reference_results: int = Field(ge=0, le=8192)
    # 视图引用的Artifact绑定总数。
    artifact_bindings: int = Field(ge=0, le=16384)
    # 各结果原公开字段规范JSON的UTF-8字节数之和。
    source_tool_result_utf8_bytes: int = Field(ge=0, le=8_388_608)
    # 各结果视图公开字段规范JSON的UTF-8字节数之和，不超过原字节数之和。
    view_tool_result_utf8_bytes: int = Field(ge=0, le=8_388_608)
    # 来源历史各Item规范JSON数组的SHA-256。
    source_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 实际发给模型的视图历史（遮蔽之后）各Item规范JSON数组的SHA-256。
    view_history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 所用决定（按结果顺序）规范JSON数组的SHA-256。
    decisions_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 保留结果正文的最近工具调用组数，1到64。
    retain_recent_result_groups: int = Field(ge=1, le=64, strict=True)
    # 输出被换成旧结果占位的结果数，不超过`tool_results`。
    stale_results: int = Field(ge=0, le=8192, strict=True)

    @model_validator(mode="after")
    def counts_are_consistent(self) -> Self:
        """同v1，另外旧结果占位数不超过结果数。

        Raises:
            ValueError: 同v1；占位数超过结果数时消息也是“Tool Result数量超过历史Item数量”。
        """
        if self.tool_results != self.inline_results + self.artifact_reference_results:
            raise ValueError("Tool Result模型视图策略计数不一致")
        if self.tool_results > self.history_items or self.stale_results > self.tool_results:
            raise ValueError("Tool Result数量超过历史Item数量")
        if self.view_tool_result_utf8_bytes > self.source_tool_result_utf8_bytes:
            raise ValueError("Tool Result模型视图不得扩大正文")
        return self


# 三版模型历史检查。这是普通联合类型（没有`discriminator`）；三版的`spec_version`是互不相同的
# 字面量，校验时只有对应版本能通过。
ModelHistoryInspectionRecord = (
    ModelHistoryInspection | ModelHistoryInspectionV2 | ModelHistoryInspectionV3
)
