"""Harnessix的错误词汇：错误基类、Kernel错误、失败分类与可持久化的失败记录。

各层都从这里抛出和识别错误。本模块只依赖`domain.models`，不依赖任何运行时，因此任何包都可以导入它。

约定：
- 错误用稳定的`code`（小写蛇形）标识，调用方按`code`分支，不解析`message`；
- `message`是可以展示给用户的说明，不包含第三方异常原文、路径或凭据；
- 新增`code`时检查`failure_category`的归类是否符合预期。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import Field, model_validator

from harnessix.domain.models import ContractModel


class HarnessixError(RuntimeError):
    """全部Harnessix错误的基类。

    Attributes:
        code: 稳定的机器可读标识；调用方据此判断错误种类。
        message: 可以直接展示给用户的说明。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class UncertainEffectError(RuntimeError):
    """执行器确认外部副作用可能已提交，但无法给出确定结果。

    它不是失败：调用方必须把该效果记为“未知”，不得自动重试，也不得当作未执行。
    """


# 失败的粗分类，随AgentFailure一起持久化并显示在界面与评测报告里。
# 分类回答“谁该处理”：INPUT由调用方修正输入，PROVIDER与模型服务有关，TOOL来自工具执行，
# APPROVAL是审批结果，BUDGET是预算或限额耗尽，CANCELLED是用户取消，INTERRUPTED是进程中断或
# 效果未知，STORAGE是状态库，CONFLICT是并发或顺序冲突，INTERNAL是未归类的内部错误。
class FailureCategory(StrEnum):
    INPUT = "input"
    PROVIDER = "provider"
    TOOL = "tool"
    APPROVAL = "approval"
    BUDGET = "budget"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    STORAGE = "storage"
    CONFLICT = "conflict"
    INTERNAL = "internal"


@dataclass(frozen=True)
class _CategoryRule:
    """一条归类规则：当`code`属于`codes`，或以`prefixes`中任一前缀开头时，归入`category`。"""

    category: FailureCategory
    codes: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()

    def applies_to(self, code: str) -> bool:
        """判断`code`是否属于本规则的精确集合，或以本规则的某个前缀开头。"""
        return code.startswith(self.prefixes) or code in self.codes


# `failure_category`使用的规则表：自上而下匹配，第一条命中的规则生效。顺序有意义：精确的`code`
# 集合在前，前缀在后。例如`context_budget_exceeded`必须先由`BUDGET`行的精确集合命中，才不会落到
# `context_`前缀的`INPUT`行。
_CATEGORY_RULES = (
    _CategoryRule(FailureCategory.CANCELLED, codes=frozenset({"cancelled", "provider_cancelled"})),
    _CategoryRule(
        FailureCategory.INTERRUPTED,
        codes=frozenset({"process_interrupted", "uncertain_effect", "retry_unsafe_effect"}),
    ),
    _CategoryRule(
        FailureCategory.BUDGET,
        codes=frozenset(
            {
                "public_input_limit",
                "public_input_timeout",
                "budget_exceeded",
                "time_budget_exceeded",
                "model_output_too_large",
                "tool_output_too_large",
                "context_budget_exceeded",
                "context_compaction_retained_overflow",
                "context_compaction_source_overflow",
                "context_compaction_summary_overflow",
                "context_compaction_no_progress",
            }
        ),
    ),
    _CategoryRule(
        FailureCategory.CONFLICT,
        codes=frozenset(
            {
                "request_conflict",
                "sequence_conflict",
                "event_conflict",
                "runtime_busy",
                "turn_busy",
                "turn_retry_not_latest",
                "context_compaction_source_changed",
            }
        ),
    ),
    _CategoryRule(
        FailureCategory.STORAGE,
        prefixes=("storage_", "projection_", "event_corrupt", "database_", "schema_", "migration_"),
        codes=frozenset({"wrong_database", "invalid_migration"}),
    ),
    _CategoryRule(FailureCategory.APPROVAL, prefixes=("approval_",)),
    _CategoryRule(
        FailureCategory.PROVIDER,
        prefixes=("provider_",),
        codes=frozenset({"invalid_provider_output"}),
    ),
    _CategoryRule(FailureCategory.INPUT, prefixes=("context_",)),
    _CategoryRule(
        FailureCategory.TOOL,
        prefixes=(
            "tool_",
            "patch_",
            "process_",
            "artifact_",
            "test_",
            "git_",
            "workspace_",
            "mcp_",
        ),
        codes=frozenset({"unknown_tool", "duplicate_tool"}),
    ),
    _CategoryRule(
        FailureCategory.INPUT,
        codes=frozenset(
            {
                "public_input_secret_leak",
                "invalid_event",
                "invalid_batch",
                "invalid_cursor",
                "invalid_history_request",
                "thread_not_found",
                "turn_not_found",
                "turn_not_retryable",
                "empty_transcript",
            }
        ),
    ),
)


def failure_category(code: str) -> FailureCategory:
    """按错误`code`给出失败分类。

    按`_CATEGORY_RULES`自上而下匹配，第一条命中的规则生效：先是精确的`code`集合，再是前缀。
    顺序有意义：例如`context_budget_exceeded`必须先归入`BUDGET`，才轮到`context_`前缀的`INPUT`。

    Args:
        code: 错误的稳定标识。

    Returns:
        对应的分类；没有任何规则命中时是`FailureCategory.INTERNAL`。
    """
    for rule in _CATEGORY_RULES:
        if rule.applies_to(code):
            return rule.category
    return FailureCategory.INTERNAL


# 写入事件日志的失败记录：Turn、模型尝试和工具调用的失败都用这一形状持久化。
# 旧事件没有category字段，读取时按code补出分类，因此历史数据无需迁移。
class AgentFailure(ContractModel):
    code: str = Field(min_length=1, max_length=128)
    message: str = Field(max_length=2000)
    retryable: bool = False
    category: FailureCategory = FailureCategory.INTERNAL

    @model_validator(mode="before")
    @classmethod
    def classify_missing_category(cls, value: Any) -> Any:
        """读取没有`category`字段的旧记录时按`code`补出分类；已带该字段的输入原样通过。"""
        if isinstance(value, dict) and "category" not in value:
            return {**value, "category": failure_category(str(value.get("code", "")))}
        return value


class KernelError(HarnessixError):
    """各层抛出的领域错误：只携带可公开的分类和消息，不携带第三方异常原文。

    捕获第三方异常后应转成`KernelError`再向上传播（`raise KernelError(...) from None`），
    这样错误可以安全地写入事件日志并展示给用户。

    Attributes:
        retryable: 原样重试同一操作是否可能成功；由抛出方判断，调用方据此决定是否重试。
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(code, message)
        self.retryable = retryable

    def to_failure(self) -> AgentFailure:
        """转成可持久化的失败记录；分类由`code`推出。"""
        return AgentFailure(code=self.code, message=self.message, retryable=self.retryable)
