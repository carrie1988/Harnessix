"""模型尝试的结算规则：把Provider的用量观测与尝试结束事件归约到`ModelAttempt`上。

普通模型步骤（`turn_reducer`）与Compaction摘要请求（`compaction_reducer`）共用这一规则。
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

    Returns:
        (更新后的尝试, 输入Token差额, 输出Token差额)；结束事件的差额为0。

    Raises:
        KernelError: `invalid_event`，尝试不在运行、用量或计费元数据冲突、响应身份变化，或成功结束
            时缺少完整用量与响应身份。
    """
    if attempt.attempt_id != payload.attempt_id or attempt.status != "running":
        raise KernelError("invalid_event", "模型尝试尚未开始或已结算")
    if isinstance(payload, ModelUsageObserved):
        try:
            payload.usage.validate_successor(attempt.usage)
            billing = payload.billing if payload.billing is not None else attempt.billing
            billing.validate_successor(attempt.billing)
            billing.validate_usage(payload.usage)
        except ValueError:
            raise KernelError("invalid_event", "模型用量或计费元数据冲突") from None
        for field in ("actual_model", "response_id"):
            before, after = getattr(attempt, field), getattr(payload, field)
            if before is not None and after is not None and before != after:
                raise KernelError("invalid_event", "尝试响应身份发生变化")
        input_delta = (payload.usage.input_tokens or 0) - (attempt.usage.input_tokens or 0)
        output_delta = (payload.usage.output_tokens or 0) - (attempt.usage.output_tokens or 0)
        return (
            attempt.model_copy(
                update={
                    "usage": payload.usage,
                    "billing": billing,
                    "actual_model": payload.actual_model or attempt.actual_model,
                    "response_id": payload.response_id or attempt.response_id,
                }
            ),
            input_delta,
            output_delta,
        )
    if payload.outcome == "completed":
        if attempt.usage.completeness != "complete":
            raise KernelError("invalid_event", "成功尝试需要完整用量")
        if attempt.actual_model is None or attempt.response_id is None:
            raise KernelError("invalid_event", "成功尝试缺少响应身份")
    return (
        attempt.model_copy(
            update={
                "status": payload.outcome,
                "error": payload.error,
                "finished_at": occurred_at,
            }
        ),
        0,
        0,
    )
