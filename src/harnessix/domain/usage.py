"""模型用量词汇：一次模型尝试的生命周期事件、累计用量观测和投影后的尝试记录。

用量是“观测”而不是账单：数字来自Provider响应，可能未知、部分或完整，三种状态不能互相冒充
（未知不得填零）。同一次尝试的后续观测只能补充或增大，不能回退——这些规则由本模块的校验器保证，
计价与估算在`models/`里另做，不在这里。
"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from harnessix.domain.billing import ResponseBillingMetadata
from harnessix.domain.errors import AgentFailure
from harnessix.domain.models import ContractModel

# 非负的Token计数；strict表示只接受整数，不接受布尔值或字符串形式的数字。
TokenCount = Annotated[int, Field(ge=0, strict=True)]
# 模型名与响应ID共用的标识符形状。
ModelIdentifier = Annotated[
    str, Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.:/-]+$")
]
# UsageObservation的全部计数字段；校验器按这个列表遍历。
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "uncached_input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "reasoning_output_tokens",
)


class UsageObservation(ContractModel):
    """一次尝试的累计观测；输入含缓存、输出含推理，不是本次增量。"""

    completeness: Literal["unknown", "partial", "complete"] = "unknown"
    input_tokens: TokenCount | None = None
    output_tokens: TokenCount | None = None
    uncached_input_tokens: TokenCount | None = None
    cache_read_input_tokens: TokenCount | None = None
    cache_creation_input_tokens: TokenCount | None = None
    reasoning_output_tokens: TokenCount | None = None

    @model_validator(mode="after")
    def validate_counts(self) -> Self:
        """核对完整度与计数自洽。

        未知用量不得带任何计数；部分或完整用量至少有一项计数；完整用量必须有输入与输出总量。
        输入的三个分项之和不超过输入总量，三项齐全时必须相等；推理用量不超过输出总量。
        """
        _check_completeness(self)
        _check_input_partitions(self)
        if (
            self.output_tokens is not None
            and self.reasoning_output_tokens is not None
            and self.reasoning_output_tokens > self.output_tokens
        ):
            raise ValueError("推理用量超过输出总量")
        return self

    def validate_successor(self, previous: UsageObservation) -> None:
        """核对本次观测可以接在`previous`之后：已知计数不能丢失或减小，完整用量不能降级。

        `previous`已是完整用量时，已知数值不允许再变，只能补上原先未知的明细。

        Raises:
            ValueError: 违反以上任一条。
        """
        is_previous_final = previous.completeness == "complete"
        if is_previous_final and self.completeness != "complete":
            raise ValueError("完整用量不可降级")
        for field in TOKEN_FIELDS:
            before, after = getattr(previous, field), getattr(self, field)
            if before is None:
                continue
            # 已知计数变为未知或变小都是回退；`previous`是完整用量时它的计数是终值，增大也不允许。
            if after is None or after < before or (is_previous_final and after != before):
                raise ValueError("累计用量回退或修改了已知终值")


def _check_completeness(usage: UsageObservation) -> None:
    """检查完整度与计数相符，不符时抛出`ValueError`。

    `unknown`不带任何计数；`partial`与`complete`至少有一项计数；`complete`必须有输入与输出总量。
    """
    has_counts = any(getattr(usage, field) is not None for field in TOKEN_FIELDS)
    if usage.completeness == "unknown" and has_counts:
        raise ValueError("未知用量不得填零或其他计数")
    if usage.completeness != "unknown" and not has_counts:
        raise ValueError("部分/完整用量必须有观测")
    if usage.completeness == "complete" and (
        usage.input_tokens is None or usage.output_tokens is None
    ):
        raise ValueError("完整用量必须具备输入和输出总量")


def _check_input_partitions(usage: UsageObservation) -> None:
    """检查输入分项与输入总量一致，不一致时抛出`ValueError`；输入总量未知时不检查。

    已知的输入分项（未缓存、缓存读取、缓存写入）之和不超过输入总量；三项都已知时，三项之和
    必须等于输入总量。
    """
    if usage.input_tokens is None:
        return
    partitions = (
        usage.uncached_input_tokens,
        usage.cache_read_input_tokens,
        usage.cache_creation_input_tokens,
    )
    subtotal = sum(value for value in partitions if value is not None)
    if subtotal > usage.input_tokens:
        raise ValueError("输入子集超过输入总量")
    if all(value is not None for value in partitions) and subtotal != usage.input_tokens:
        raise ValueError("输入分项之和与总量不一致")


# 以下三个事件按顺序记录一次模型尝试：开始 → 零到多次用量观测 → 结束。
# 开始事件在发出HTTP请求之前写入，因此崩溃后仍能看到“可能已计费”的尝试。
class ModelAttemptStarted(ContractModel):
    type: Literal["model_attempt_started"] = "model_attempt_started"
    attempt_id: UUID
    step: int = Field(ge=1, strict=True)
    index: int = Field(ge=1, le=32, strict=True)
    provider: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    requested_model: ModelIdentifier


# 尝试期间的一次用量观测，可出现零到多次；usage是到此刻为止的累计值，不是增量。
# 同时带上Provider已经报告的实际模型、响应ID与计费属性。
class ModelUsageObserved(ContractModel):
    type: Literal["model_usage_observed"] = "model_usage_observed"
    attempt_id: UUID
    usage: UsageObservation
    actual_model: ModelIdentifier | None = None
    response_id: ModelIdentifier | None = None
    billing: ResponseBillingMetadata | None = None

    @model_validator(mode="after")
    def validate_billing(self) -> Self:
        """计费属性里的缓存写入分项不得超过用量里的缓存写入总量。"""
        if self.billing is not None:
            self.billing.validate_usage(self.usage)
        return self


# 尝试的结束事件，每次尝试恰好一个：completed不带错误，其余三种结局必须带错误。
class ModelAttemptFinished(ContractModel):
    type: Literal["model_attempt_finished"] = "model_attempt_finished"
    attempt_id: UUID
    outcome: Literal["completed", "failed", "cancelled", "interrupted"]
    error: AgentFailure | None = None

    @model_validator(mode="after")
    def validate_error(self) -> Self:
        """`completed`不得带错误；其余结局必须带错误。"""
        if (self.outcome == "completed") != (self.error is None):
            raise ValueError("失败尝试需要错误，成功尝试不能携带错误")
        return self


# 由上面三个事件归约出的尝试记录，保存在Turn里。成功的尝试必须有完整用量、实际模型和响应ID；
# 其他终态允许用量未知或部分，预算判断据此区分“确定没花钱”和“可能花了钱”。
class ModelAttempt(ContractModel):
    attempt_id: UUID
    step: int = Field(ge=1)
    index: int = Field(ge=1, le=32)
    provider: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    requested_model: ModelIdentifier
    actual_model: ModelIdentifier | None = None
    response_id: ModelIdentifier | None = None
    usage: UsageObservation = Field(default_factory=UsageObservation)
    billing: ResponseBillingMetadata = Field(default_factory=ResponseBillingMetadata)
    status: Literal["running", "completed", "failed", "cancelled", "interrupted"] = "running"
    error: AgentFailure | None = None
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        """核对尝试记录自洽。

        运行中不带错误与结束时间；终态必须有结束时间，且只有成功不带错误；成功还必须有完整用量、
        实际模型和响应ID。任何状态下计费分项都不得超过用量总量。
        """
        self.billing.validate_usage(self.usage)
        if self.status == "running":
            if self.error is not None or self.finished_at is not None:
                raise ValueError("运行中尝试不能预置终态")
        else:
            _check_finished_attempt(self)
        return self


def _check_finished_attempt(attempt: ModelAttempt) -> None:
    """检查终态尝试记录自洽，不自洽时抛出`ValueError`。

    终态尝试必须有结束时间；只有`completed`不带错误，其余终态必须带错误；`completed`还必须有
    完整用量、实际模型和响应ID。
    """
    is_completed = attempt.status == "completed"
    if attempt.finished_at is None or is_completed != (attempt.error is None):
        raise ValueError("模型尝试终态不完整")
    has_response_identity = attempt.actual_model is not None and attempt.response_id is not None
    if is_completed and (attempt.usage.completeness != "complete" or not has_response_identity):
        raise ValueError("成功尝试缺少完整用量或响应身份")
