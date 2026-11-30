"""计费安全停止的原因归属（ADR 0123）：停止规则不变，服务方故障如实标注。

一次模型请求未完整报回用量时，产品不再发起新的付费请求。若触发停止的是服务方故障
（5xx、429、连接与超时）导致的失败尝试，以该故障的原错误码结束，否则仍为budget_exceeded。
"""

from __future__ import annotations

from collections.abc import Iterable

from harnessix.context.compaction_ledger_contracts import CompactionRecord
from harnessix.domain.errors import KernelError
from harnessix.domain.usage import ModelAttempt
from harnessix.thread.models import Turn

# 模型适配器标为可重试的服务端失败：尝试终态的错误码是`provider_`加适配器的失败分类
# （`models/_provider_io.finish_attempt`），分别对应服务端内部错误（5xx）、限流（429）与
# 连接或超时。只有这三类失败造成的用量未知才按服务方故障对待，其他原因一律按计费安全规则停止。
SERVICE_FAILURE_CODES = frozenset(
    {"provider_provider_internal", "provider_rate_limit", "provider_transport"}
)


def _unbilled_service_failure(attempt: ModelAttempt) -> bool:
    """判断一次尝试是否因服务方故障失败、且用量未完整报回。

    Args:
        attempt: 一次主模型或压缩摘要请求的尝试记录。

    Returns:
        尝试状态是`failed`、用量完整度不是`complete`、且错误码属于`SERVICE_FAILURE_CODES`时为True；
        任一条件不满足为False。
    """
    return (
        attempt.status == "failed"
        and attempt.usage.completeness != "complete"
        and attempt.error is not None
        and attempt.error.code in SERVICE_FAILURE_CODES
    )


def service_failure_stop(attempts: Iterable[ModelAttempt]) -> KernelError | None:
    """为最近一次因服务方故障失败且用量未知的尝试构造停止错误，沿用它的原故障码。

    Args:
        attempts: 待检查的尝试，按发生顺序排列；从最后一个往前找第一个符合条件的。

    Returns:
        找到时返回`KernelError`：错误码是那次尝试的原错误码，`retryable`沿用那次失败的标记；
        没有符合条件的尝试时返回None，调用方改用`budget_exceeded`等自己的停止错误。
    """
    for attempt in reversed(tuple(attempts)):
        if _unbilled_service_failure(attempt) and attempt.error is not None:
            return KernelError(
                attempt.error.code,
                "Provider服务失败且该次请求用量未知；按计费安全规则不再发起付费请求",
                retryable=attempt.error.retryable,
            )
    return None


def service_failures_within(turn: Turn, limit: int) -> bool:
    """本Turn用量未知的尝试是否全部来自服务方故障，且最近连续的此类失败不超过limit次（ADR 0144）。

    网络中断、限流和服务端错误是一时的；交互模式下允许在这个次数内继续请求。其他原因造成的用量未知
    （例如响应正常结束却没有报回用量）不在此列，仍按计费安全规则停止。

    流程：
    1. 收集本Turn用量未知的已结束尝试，以及标记了可能有未记账请求的压缩记录；
    2. `limit`不大于0或两者都为空时返回False（没有可放行的服务方故障）；
    3. 其中任何一条不是服务方故障时返回False；
    4. 从最近一次已结束的主模型尝试往前数连续的服务方故障，不超过`limit`时返回True。

    Args:
        turn: 当前Turn的持久投影。
        limit: 允许的最近连续服务方故障次数，来自`UnknownUsagePolicy.service_failure_retries`
            （0到32）；0表示一次也不放行。

    Returns:
        True表示本Turn的用量未知全部可归因于服务方故障，且连续失败次数在`limit`以内，可以继续
        发起付费请求；否则为False。
    """
    unknown, unaccounted = _unknown_usage_records(turn)
    if limit <= 0 or not (unknown or unaccounted):
        return False
    if not _all_from_service_failures(unknown, unaccounted):
        return False
    return _trailing_service_failure_count(turn) <= limit


def _unknown_usage_records(turn: Turn) -> tuple[list[ModelAttempt], list[CompactionRecord]]:
    """返回本Turn用量未知的已结束尝试，以及标记了“可能有未记账请求”的压缩记录。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        二元组：第一项是`turn.accounted_attempts`（主模型尝试加压缩摘要尝试）中状态不是`running`
        且用量完整度不是`complete`的尝试；第二项是`unaccounted_request_possible`为True的压缩记录。
        没有时对应项是空列表。
    """
    settled = [attempt for attempt in turn.accounted_attempts if attempt.status != "running"]
    unknown = [attempt for attempt in settled if attempt.usage.completeness != "complete"]
    unaccounted = [record for record in turn.compactions if record.unaccounted_request_possible]
    return unknown, unaccounted


def _all_from_service_failures(
    unknown: list[ModelAttempt], unaccounted: list[CompactionRecord]
) -> bool:
    """判断用量未知的尝试与压缩记录是否全部来自服务方故障（见`_unbilled_service_failure`）。

    压缩记录没有尝试时，无法确认故障来源，判为不是服务方故障。

    Args:
        unknown: 用量未知的已结束尝试。
        unaccounted: 可能有未记账请求的压缩记录。

    Returns:
        每个尝试与每条压缩记录的尝试都满足`_unbilled_service_failure`时为True，两者都为空时
        也是True；否则为False。
    """
    return all(map(_unbilled_service_failure, unknown)) and not any(
        record.attempt is None or not _unbilled_service_failure(record.attempt)
        for record in unaccounted
    )


def _trailing_service_failure_count(turn: Turn) -> int:
    """从最近一次已结束的主模型尝试往前数，连续因服务方故障失败且用量未知的尝试次数。

    只数主模型尝试（`turn.model_attempts`），不含压缩摘要尝试；遇到第一个不符合条件的尝试即停止。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        连续次数，0表示最近一次已结束的尝试不是服务方故障或本Turn没有已结束的尝试。
    """
    consecutive = 0
    for attempt in reversed([item for item in turn.model_attempts if item.status != "running"]):
        if not _unbilled_service_failure(attempt):
            break
        consecutive += 1
    return consecutive


def unknown_usage_stop(turn: Turn, message: str) -> KernelError:
    """构造已有用量未知的主模型或摘要尝试时的停止错误。

    按“`turn.accounted_attempts`中用量未知的已结束尝试（主模型尝试在前、压缩尝试在后），再接
    可能有未记账请求的压缩记录的尝试”的顺序组成列表交给`service_failure_stop`：列表里从后往前
    第一个服务方故障决定错误码；没有服务方故障时用`budget_exceeded`。

    Args:
        turn: 当前Turn的持久投影。
        message: 不是服务方故障时`budget_exceeded`错误的说明文字，由调用方给出。

    Returns:
        服务方故障的原错误码（见`service_failure_stop`），或错误码为`budget_exceeded`、
        说明为`message`的`KernelError`。调用方负责抛出。
    """
    attempts = [
        attempt
        for attempt in turn.accounted_attempts
        if attempt.status != "running" and attempt.usage.completeness != "complete"
    ]
    attempts += [
        record.attempt
        for record in turn.compactions
        if record.unaccounted_request_possible and record.attempt is not None
    ]
    return service_failure_stop(attempts) or KernelError("budget_exceeded", message)
