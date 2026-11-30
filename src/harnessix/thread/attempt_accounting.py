"""模型尝试的结算规则：把Provider的用量观测与尝试结束事件归约到`ModelAttempt`上。

普通模型步骤（`turn_reducer`）与Compaction摘要请求（`compaction_reducer`）共用这一规则。

尝试的状态：开始时为`running`；用量观测只更新累计用量与响应身份，状态不变；结束事件把它落到
`completed`、`failed`、`cancelled`或`interrupted`之一，之后不再接受观测或结束。用量单位都是
Provider报告的Token数。
"""

from __future__ import annotations

from datetime import datetime

from harnessix.domain.errors import KernelError
from harnessix.domain.usage import ModelAttempt, ModelAttemptFinished, ModelUsageObserved


def settle_observation(
    attempt: ModelAttempt,
    payload: ModelUsageObserved | ModelAttemptFinished,
    occurred_at: datetime,
) -> tuple[ModelAttempt, int, int]:
    """把一次用量观测或尝试结束归约到运行中的尝试上，返回新尝试与应计入Turn的Token差额。

    用量观测是累计值：新观测必须是旧值的后继，差额为两者之差；响应身份（actual_model、response_id）
    出现后不能改变。尝试以completed结束时必须已有完整用量与响应身份。用途、Turn状态、预算与身份
    唯一性由调用方守卫。

    流程：
    1. 事件的`attempt_id`必须等于这次尝试，且尝试仍为`running`，否则拒绝。
    2. 用量观测交给`_settle_usage`，返回新尝试与差额。
    3. 结束事件交给`_settle_finish`，差额为 0（结束事件不携带用量）。

    Args:
        attempt: 仍在运行的模型尝试（普通模型步骤或Compaction摘要请求）。
        payload: 用量观测或尝试结束事件。
        occurred_at: 事件发生时间，结束时写入`finished_at`；用量观测不使用它。

    Returns:
        (更新后的尝试, 输入Token差额, 输出Token差额)；差额是Provider报告的Token数，不为负（后继
        校验保证累计值不减小）；结束事件的差额为 0。

    Raises:
        KernelError: `invalid_event`，尝试不在运行、用量或计费元数据冲突、响应身份变化，或成功结束
            时缺少完整用量与响应身份。
    """
    if attempt.attempt_id != payload.attempt_id or attempt.status != "running":
        raise KernelError("invalid_event", "模型尝试尚未开始或已结算")
    if isinstance(payload, ModelUsageObserved):
        return _settle_usage(attempt, payload)
    return _settle_finish(attempt, payload, occurred_at), 0, 0


def _settle_usage(
    attempt: ModelAttempt, payload: ModelUsageObserved
) -> tuple[ModelAttempt, int, int]:
    """归约一次累计用量观测，返回新尝试与输入、输出Token差额。

    差额 = 新观测的累计值 − 尝试上已记的累计值（缺失的计数按 0 算）。计费元数据缺省时沿用尝试上
    已有的元数据；响应身份只能从无到有，不能改变。

    Args:
        attempt: 仍在运行的模型尝试。
        payload: 累计用量观测。

    Returns:
        (更新后的尝试, 输入Token差额, 输出Token差额)；差额是Provider报告的Token数。

    Raises:
        KernelError: `invalid_event`，用量或计费元数据不是旧值的后继，或响应身份发生变化。
    """
    # 1. 新观测必须是旧观测的后继：已知计数不丢失、不减小，完整用量不降级；计费元数据（缺省时沿用
    # 尝试上的元数据）不能改写或丢失已知事实，缓存写入分项不超过用量总量。
    try:
        payload.usage.validate_successor(attempt.usage)
        billing = payload.billing if payload.billing is not None else attempt.billing
        billing.validate_successor(attempt.billing)
        billing.validate_usage(payload.usage)
    except ValueError:
        raise KernelError("invalid_event", "模型用量或计费元数据冲突") from None
    # 2. 响应身份只能从无到有。
    _require_same_response_identity(attempt, payload)
    # 3. 差额 = 新累计值 − 旧累计值，缺失的计数按 0 算；单位是Provider报告的Token数。
    input_delta = (payload.usage.input_tokens or 0) - (attempt.usage.input_tokens or 0)
    output_delta = (payload.usage.output_tokens or 0) - (attempt.usage.output_tokens or 0)
    settled = attempt.model_copy(
        update={
            "usage": payload.usage,
            "billing": billing,
            "actual_model": payload.actual_model or attempt.actual_model,
            "response_id": payload.response_id or attempt.response_id,
        }
    )
    return settled, input_delta, output_delta


def _require_same_response_identity(attempt: ModelAttempt, payload: ModelUsageObserved) -> None:
    """要求`actual_model`与`response_id`在尝试和观测两边都出现时相同；一边缺失时不比较。

    Args:
        attempt: 仍在运行的模型尝试。
        payload: 累计用量观测。

    Raises:
        KernelError: `invalid_event`，响应身份发生变化。
    """
    for field in ("actual_model", "response_id"):
        before, after = getattr(attempt, field), getattr(payload, field)
        if before is not None and after is not None and before != after:
            raise KernelError("invalid_event", "尝试响应身份发生变化")


def _settle_finish(
    attempt: ModelAttempt, payload: ModelAttemptFinished, occurred_at: datetime
) -> ModelAttempt:
    """归约尝试结束：写入结论、错误与结束时间；以`completed`结束时必须已有完整用量与响应身份。

    Args:
        attempt: 仍在运行的模型尝试。
        payload: 尝试结束事件。
        occurred_at: 事件发生时间，写入`finished_at`。

    Returns:
        以`payload.outcome`结束的尝试。

    Raises:
        KernelError: `invalid_event`，成功结束时用量不完整或缺少`actual_model`、`response_id`。
    """
    if payload.outcome == "completed":
        if attempt.usage.completeness != "complete":
            raise KernelError("invalid_event", "成功尝试需要完整用量")
        if attempt.actual_model is None or attempt.response_id is None:
            raise KernelError("invalid_event", "成功尝试缺少响应身份")
    return attempt.model_copy(
        update={
            "status": payload.outcome,
            "error": payload.error,
            "finished_at": occurred_at,
        }
    )
