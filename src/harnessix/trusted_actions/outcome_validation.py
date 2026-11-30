"""执行器返回合同的序列化前校验；尚未验证的效果声明不得直接完成Audit。"""

from __future__ import annotations

import json
from time import monotonic
from typing import Literal
from uuid import UUID

from pydantic import ValidationError

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.trusted_actions.contracts import ActionExecutionOutcome
from harnessix.trusted_actions.output_budget import DEFAULT_OUTPUT_BUDGET, bounded_projection

# 执行器返回值被拒的有限原因：不合合同、超出输出预算、超过处理期限。
OutcomeRejectionReason = Literal["invalid", "limit", "timeout"]


class OutcomeValidationError(Exception):
    """执行器返回值未通过校验时抛出；只携带有限的原因分类，不保留原值、路径、验证详情或异常消息。

    `public_errors.execute_exception_outcome`与`reconcile_exception_code`把`reason`拼进公开错误码，
    例如`executor_output_limit`、`write_output_timeout_unknown`、`reconciliation_output_invalid`。

    Attributes:
        reason: 拒绝原因：`invalid`不合合同，`limit`超出输出预算，`timeout`超过处理期限。
    """

    def __init__(self, reason: OutcomeRejectionReason) -> None:
        """以固定消息构造异常并记下原因分类。

        Args:
            reason: 拒绝原因，取值见`OutcomeRejectionReason`。
        """
        super().__init__("Action返回合同未通过校验")
        self.reason = reason


def outcome_checkpoint(deadline: float) -> None:
    """编码、归一和摘要之后仍核对期限，防止同步工作绕过asyncio超时。

    Args:
        deadline: 返回值处理期限，`time.monotonic()`时钟上的秒数。

    Raises:
        OutcomeValidationError: `timeout`，当前单调时钟已到达或超过期限。
    """

    if monotonic() >= deadline:
        raise OutcomeValidationError("timeout")


# 执行器返回的合同实例必须恰好带这些原生字段，不多不少。
_OUTCOME_FIELD_NAMES = frozenset(
    {"spec_version", "kind", "output", "artifact_sha256", "external_action_id", "error_code"}
)
# 字符串字段及其字符数上限：超长或非字符串的值在进入有界JSON预检之前就拒绝。
_STRING_FIELD_MAX_CHARS = (
    ("spec_version", 128),
    ("kind", 32),
    ("artifact_sha256", 64),
    ("error_code", 128),
)
# `_STRING_FIELD_MAX_CHARS`里允许取None的字段。
_OPTIONAL_STRING_FIELDS = frozenset({"artifact_sha256", "error_code"})


def _outcome_payload(raw: object) -> dict[str, object]:
    """只读精确合同实例的原生字段，不调用执行器提供的serializer或值转换。

    执行器可能返回子类或经`model_construct`、`model_copy`改过字段的实例，所以这里只接受类型恰好是
    `ActionExecutionOutcome`的对象，直接读实例字典。

    Args:
        raw: 执行器返回的原始对象。

    Returns:
        六个字段的原生值字典；`external_action_id`已转为字符串或None，`output`未经检查。

    Raises:
        OutcomeValidationError: `invalid`，不是精确的合同实例，字段集合不对，或字段类型与长度
            不合要求。
    """

    if type(raw) is not ActionExecutionOutcome:
        raise OutcomeValidationError("invalid")
    values = vars(raw)
    if not _has_exactly_outcome_fields(values):
        raise OutcomeValidationError("invalid")
    _validate_string_fields(values)
    external = values["external_action_id"]
    if external is not None and type(external) is not UUID:
        raise OutcomeValidationError("invalid")
    return {**values, "external_action_id": str(external) if external is not None else None}


def _has_exactly_outcome_fields(values: dict[str, object]) -> bool:
    """判断实例字典是原生dict，键都是原生字符串，且键集合正好是合同的字段集合。

    Args:
        values: 返回值实例的`vars()`结果。

    Returns:
        三项条件全部成立时为True。
    """
    return (
        type(values) is dict
        and len(values) == len(_OUTCOME_FIELD_NAMES)
        and all(type(key) is str for key in values)
        and set(values) == _OUTCOME_FIELD_NAMES
    )


def _validate_string_fields(values: dict[str, object]) -> None:
    """逐个检查字符串字段：必须是不超过上限的原生字符串，可选字段另外允许None。

    Args:
        values: 已确认字段集合正确的实例字典。

    Raises:
        OutcomeValidationError: `invalid`，任一字段不合要求。
    """
    for name, maximum in _STRING_FIELD_MAX_CHARS:
        value = values[name]
        if value is None and name in _OPTIONAL_STRING_FIELDS:
            continue
        if type(value) is not str or len(value) > maximum:
            raise OutcomeValidationError("invalid")


def validate_executor_outcome(raw: object, *, deadline: float) -> ActionExecutionOutcome:
    """校验执行器返回值并重建为可信的结论对象；不信任`model_copy`或`model_construct`构造的实例。

    流程：
    1. 核对期限；
    2. 只读精确合同实例的原生字段（`_outcome_payload`）；
    3. 整个结论按`DEFAULT_OUTPUT_BUDGET`做有界预检并复制为原生JSON（`bounded_projection`）；
       超出预算为`limit`，超时为`timeout`，其余为`invalid`；
    4. 由紧凑JSON文本经严格校验重建`ActionExecutionOutcome`，失败为`invalid`；
    5. 再核对一次期限。

    Args:
        raw: 执行器返回的原始对象。
        deadline: 处理期限，`time.monotonic()`时钟上的秒数。

    Returns:
        重建并通过全部合同校验的结论，与执行器持有的对象不共享可变状态。

    Raises:
        OutcomeValidationError: 任一步不通过，`reason`为`invalid`、`limit`或`timeout`。
    """

    outcome_checkpoint(deadline)
    payload = _outcome_payload(raw)
    try:
        bounded = bounded_projection(
            payload, budget=DEFAULT_OUTPUT_BUDGET, cancel=CancelToken(), deadline=deadline
        )
    except KernelError as error:
        reason: OutcomeRejectionReason = (
            "limit"
            if error.code == "trusted_action_output_limit"
            else "timeout"
            if error.code == "trusted_action_output_timeout"
            else "invalid"
        )
        raise OutcomeValidationError(reason) from None
    try:
        # UUID采用严格JSON模式；字符串和可选字段不作任意类型转换。
        outcome = ActionExecutionOutcome.model_validate_json(
            json.dumps(bounded, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        )
    except (ValidationError, ValueError, TypeError):
        raise OutcomeValidationError("invalid") from None
    outcome_checkpoint(deadline)
    return outcome
