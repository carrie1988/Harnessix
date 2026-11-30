"""Compaction 关键工程语义保持评测的严格契约。"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix_evals.contracts import EvalContract

# Compaction 必须保留的六类关键工程语义：目标、约束、未完成工作、文件版本、测试结果、效果不确定性
# （例如已发起但结果未知的操作）。
CompactionSemanticCategory = Literal[
    "objective",
    "constraint",
    "unresolved_work",
    "file_revision",
    "test_result",
    "effect_uncertainty",
]
# 全部语义类别；每个评测用例的期望必须覆盖这六类。
COMPACTION_SEMANTIC_CATEGORIES: tuple[CompactionSemanticCategory, ...] = (
    "objective",
    "constraint",
    "unresolved_work",
    "file_revision",
    "test_result",
    "effect_uncertainty",
)


def _phrases(values: tuple[str, ...], name: str) -> tuple[str, ...]:
    """校验一组评测短语唯一、按字节序排序，且每条都是不含 NUL 的非空文本。

    Args:
        values: 来源标记、可接受表述、禁用表述或被压缩历史标记。
        name: 写进错误消息的字段名，由校验器传入 Pydantic 的字段名。

    Returns:
        校验通过时返回原元组。

    Raises:
        ValueError: 重复或未排序时消息为“<name>必须唯一并按字节序排序”；不能编码为 UTF-8 时为
            “<name>必须是合法UTF-8”；去掉首尾空白后为空、UTF-8 超过 1024 字节或含 NUL 时为
            “<name>为空、过长或包含NUL”。
    """
    if list(values) != sorted(set(values)):
        raise ValueError(f"{name}必须唯一并按字节序排序")
    for value in values:
        try:
            encoded = value.encode("utf-8")
        except UnicodeError:
            raise ValueError(f"{name}必须是合法UTF-8") from None
        if not value.strip() or len(encoded) > 1024 or "\x00" in value:
            raise ValueError(f"{name}为空、过长或包含NUL")
    return values


# 一条人工编写的语义期望，内嵌在评测用例里：来源历史里必须出现的标记，以及摘要里可接受的表述。
class CompactionSemanticExpectation(EvalContract):
    """由评测语料人工绑定的来源事实及可接受等价表述。"""

    # 期望 ID：1 到 128 个字符，首字符是字母或数字，其余只能是字母、数字、`_`、`.`、`-`。
    expectation_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 期望所属的语义类别。
    category: CompactionSemanticCategory
    # 摘要来源里必须全部出现的标记，1 到 8 条；用来证明用例与语料匹配。
    source_markers: tuple[str, ...] = Field(min_length=1, max_length=8)
    # 摘要里只要出现其中任一条即视为保留了该语义，1 到 8 条。
    accepted_summary_phrases: tuple[str, ...] = Field(min_length=1, max_length=8)

    @field_validator("source_markers", "accepted_summary_phrases")
    @classmethod
    def valid_phrases(cls, value: tuple[str, ...], info: object) -> tuple[str, ...]:
        """校验来源标记与可接受表述；规则与错误消息见`_phrases`。"""
        name = getattr(info, "field_name", "评测短语")
        return _phrases(value, name)


# Compaction 语义评测用例（Schema 为`spec/compaction-semantic-eval-case-v1.schema.json`），由测试
# 人工编写后交给`compaction.grade_compaction_semantics`。
class CompactionSemanticEvalCase(EvalContract):
    """覆盖全部关键类别的版本化语义保持评测用例。"""

    # 用例合同版本，固定为`harnessix.compaction-semantic-eval-case/v1`。
    spec_version: Literal["harnessix.compaction-semantic-eval-case/v1"] = (
        "harnessix.compaction-semantic-eval-case/v1"
    )
    # 用例 ID，格式同`CompactionSemanticExpectation.expectation_id`。
    case_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 语义期望，6 到 64 条，按期望 ID 唯一排序，必须覆盖全部六类语义。
    expectations: tuple[CompactionSemanticExpectation, ...] = Field(min_length=6, max_length=64)
    # 摘要里不能出现的表述，1 到 32 条。
    forbidden_summary_phrases: tuple[str, ...] = Field(min_length=1, max_length=32)
    # 被压缩掉的历史里的标记，1 到 32 条：必须出现在摘要来源里，且不能再出现在压缩后保留的历史里。
    omitted_history_markers: tuple[str, ...] = Field(min_length=1, max_length=32)

    @field_validator("forbidden_summary_phrases", "omitted_history_markers")
    @classmethod
    def valid_phrases(cls, value: tuple[str, ...], info: object) -> tuple[str, ...]:
        """校验禁用表述与被压缩历史标记；规则与错误消息见`_phrases`。"""
        name = getattr(info, "field_name", "评测短语")
        return _phrases(value, name)

    @model_validator(mode="after")
    def complete_oracle(self) -> Self:
        """校验期望 ID 唯一排序（“语义期望身份必须唯一并按字节序排序”），且类别覆盖全部六类
        （“语义评测必须覆盖全部关键工程语义类别”）。"""
        identities = [expectation.expectation_id for expectation in self.expectations]
        if identities != sorted(set(identities)):
            raise ValueError("语义期望身份必须唯一并按字节序排序")
        if {expectation.category for expectation in self.expectations} != set(
            COMPACTION_SEMANTIC_CATEGORIES
        ):
            raise ValueError("语义评测必须覆盖全部关键工程语义类别")
        return self


# 一条期望的评测结论。`expectation_id`：期望 ID。`category`：语义类别。
# `source_bound`：期望的全部来源标记都出现在摘要来源里。`preserved`：摘要里出现了任一可接受表述。
class CompactionSemanticCheck(EvalContract):
    expectation_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    category: CompactionSemanticCategory
    source_bound: bool
    preserved: bool


# Compaction 语义评测报告（Schema 为`spec/compaction-semantic-eval-report-v1.schema.json`），只保存
# 摘要值与逐条结论，不保存来源、摘要或历史正文。
class CompactionSemanticEvalReport(EvalContract):
    """不保存来源或摘要正文的确定性评测报告。"""

    # 报告合同版本，固定为`harnessix.compaction-semantic-eval-report/v1`。
    spec_version: Literal["harnessix.compaction-semantic-eval-report/v1"] = (
        "harnessix.compaction-semantic-eval-report/v1"
    )
    # 用例 ID。
    case_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 被评测的 Compaction ID。
    compaction_id: UUID
    # 结论：语料不匹配为`invalid`；全部期望保留、摘要不含禁用表述、被压缩标记不在保留历史里为
    # `passed`；其余为`failed`。
    outcome: Literal["passed", "failed", "invalid"]
    # Compaction 计划的规范 JSON（键排序、无空白、保留非 ASCII 字符）的 SHA-256。
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 摘要来源文本的 SHA-256，取自计划。
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 摘要文本的 SHA-256，取自已验证候选。
    summary_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 压缩后历史的 SHA-256，取自已验证候选。
    history_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 压缩后历史的估算大小，1 到 8388608，单位是上下文估算器的 Token（`utf8-bytes/v1`，
    # 1 Token = 1 个 UTF-8 字节）。
    history_tokens: int = Field(ge=1, le=8_388_608, strict=True)
    # 语料是否匹配：每条期望的来源标记都在摘要来源里，且全部被压缩历史标记也在摘要来源里。
    corpus_bound: bool
    # 摘要是否不含任何禁用表述。
    forbidden_summary_clean: bool
    # 被压缩历史标记是否都不再出现在保留的历史里。
    covered_history_omitted: bool
    # 逐条期望的结论，6 到 64 条，按期望 ID 唯一排序。
    checks: tuple[CompactionSemanticCheck, ...] = Field(min_length=6, max_length=64)
    # 没有保留的期望 ID，顺序与`checks`相同，最多 64 个。
    failed_expectation_ids: tuple[str, ...] = Field(max_length=64)

    @model_validator(mode="after")
    def result_is_consistent(self) -> Self:
        """校验报告内部一致。

        检查结论的期望 ID 重复或未排序时报“语义检查身份必须唯一并按字节序排序”；
        失败集合与逐条结论不符时报“语义失败集合与检查结果不一致”；结论与语料匹配、失败集合、
        禁用表述、被压缩标记四项推出的结论不同时报“语义评测结论与证据不一致”。
        """
        identities = [check.expectation_id for check in self.checks]
        if identities != sorted(set(identities)):
            raise ValueError("语义检查身份必须唯一并按字节序排序")
        failed = tuple(check.expectation_id for check in self.checks if not check.preserved)
        if self.failed_expectation_ids != failed:
            raise ValueError("语义失败集合与检查结果不一致")
        expected = (
            "invalid"
            if not self.corpus_bound
            else "passed"
            if not failed and self.forbidden_summary_clean and self.covered_history_omitted
            else "failed"
        )
        if self.outcome != expected:
            raise ValueError("语义评测结论与证据不一致")
        return self
