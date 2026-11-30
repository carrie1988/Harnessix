"""Trusted Action公开错误合同：任何内部异常在公开边界只产生稳定码与固定消息。

约束：不读取异常消息、参数值、路径或Secret。KernelError只是内部载体，
只有当前回调阶段已登记的错误码才能选择固定公开消息；绝不返回原异常。
"""

from __future__ import annotations

import asyncio
from typing import Literal, cast

from harnessix.domain.errors import KernelError, UncertainEffectError
from harnessix.domain.models import EffectClass
from harnessix.trusted_actions.outcome_validation import (
    OutcomeRejectionReason,
    OutcomeValidationError,
)

# 异常发生在哪个回调阶段；每个阶段有各自允许公开的错误码表。
PublicActionStage = Literal["execute", "reconcile"]
# 公开结论种类，与`ReconciliationConclusion`取值相同。
PublicOutcomeKind = Literal["succeeded", "failed", "unknown", "manual_intervention"]
# 规划期的回调阶段：`decode`参数解码，`resolve`资源解析，`policy`策略判定，`preparation`Agent可信
# 准备；`sanitize_plan_exception`按阶段选码表，`policy`阶段没有可公开的码。
PublicPlanningStage = Literal["decode", "resolve", "policy", "preparation"]
# 网关的回调阶段：`context`规划上下文工厂，`review`审批Review，`output`终态输出投影。
PublicGatewayStage = Literal["context", "review", "output"]

# 首次执行拿不到确定结论时的错误码：每对前者给只读Tool（结论`failed`），后者给有副作用的Tool
# （结论`unknown`）。超时：
_EXECUTE_TIMEOUT_FAILURE = "executor_timeout"
# 有副作用的Tool执行超时，效果未知。
_EXECUTE_TIMEOUT_UNKNOWN = "write_effect_timeout_unknown"
# 只读Tool执行被取消。
_EXECUTE_CANCEL_FAILURE = "executor_cancelled"
# 有副作用的Tool执行被取消，效果未知。
_EXECUTE_CANCEL_UNKNOWN = "cancelled_write_effect_unknown"
# 只读Tool执行时抛出其他异常。
_EXECUTE_FAILURE = "executor_error"
# 有副作用的Tool执行时抛出其他异常，效果未知。
_EXECUTE_WRITE_UNKNOWN = "unexpected_write_error"
# 执行器主动抛出`UncertainEffectError`：不论效果类别都是`unknown`。
_UNCERTAIN_EFFECT = "uncertain_external_effect"

# 对账拿不到确定结论时的错误码（Route留在`unknown`）：超时。
_RECONCILE_TIMEOUT = "reconciliation_timeout"
# 对账被取消。
_RECONCILE_CANCELLED = "reconciliation_cancelled"
# 对账时抛出其他异常。
_RECONCILE_ERROR = "reconciliation_error"

# 规划期未登记的异常一律归一为这个错误码与固定消息，不公开内部原因。
_PLAN_FAILED = "action_plan_failed"
# `_PLAN_FAILED`的固定公开消息。
_PLAN_MESSAGE = "Action计划阶段失败；内部原因不公开"

# 这里只登记实际内置解码器/Resolver可能抛出的码，不接受扩展动态注册消息。
# 同一码的多个内部拒绝原因合并为固定公开消息，避免未来拼接路径时越界。
_DECODER_ERRORS = {
    "tool_invalid_arguments": "Action参数不符合Trusted Tool契约",
    "trusted_tool_schema_invalid": "Trusted Tool Schema不是规范JSON对象",
}
# `preparation`阶段可公开的错误码与固定消息：准备结果不合合同、准备后Workspace已变化。
_PREPARATION_ERRORS = {
    "action_preparation_invalid": "Action可信准备结果不符合契约",
    "action_preparation_workspace_changed": "可信准备后Workspace完整观察已变化",
}
# `resolve`阶段可公开的错误码与固定消息（中文，界面按错误码显示）；内置Patch规划期可修正拒绝的码
# 必须全部登记在这里，`tests/trusted_actions/test_plan_error_boundaries.py`约束两张表的一致性。
_RESOLVER_ERRORS = {
    "action_resource_invalid": "Action规范资源无效",
    "workspace_path_denied": "Workspace路径不允许访问",
    "workspace_platform_unsupported": "Workspace平台不受支持",
    "workspace_rollback_arguments_invalid": "Patch回滚参数不符合契约",
    "workspace_rollback_source_invalid": "Patch回滚来源不符合条件",
    "workspace_patch_arguments_invalid": "Workspace Patch参数类型不一致",
    "workspace_patch_cwd_unsupported": "Workspace Patch只支持根级cwd",
    "delivery_path_denied": "Workspace Patch路径不允许写入",
    # Windows没有可执行权限位；保留原码，这次拒绝才能作为可修正的失败返回而不是中断整轮。
    "delivery_metadata_unsupported": "本平台不支持请求的文件权限；Windows上请省略mode或用420",
    # 内置Patch的父路径拒绝（ADR 0137）：首句是界面显示的原因，其后是模型的下一步。
    "workspace_parent_missing": (
        "缺失资源的父目录不存在。本平台不会自动创建目录；"
        "请先用命令工具创建该目录（例如mkdir），再原样重发本次调用"
    ),
    "workspace_wrong_file_type": (
        "路径中已有的父级不是目录，无法在其下创建文件。例如a.txt/b.py中a.txt是已有文件；"
        "请改用已有父级都是目录的路径，缺失的父目录会自动创建"
    ),
    "process_profile_arguments_invalid": "Process Profile参数类型不一致",
    "process_profile_context_mismatch": "Process Profile规划上下文不匹配",
}

# 只保留实际Owner的固定发布分类；Provider不能用Resolver码扩大公开权限。
_ARTIFACT_PUBLICATION_ERRORS = {
    "artifact_invalid": "Action Artifact不符合公开契约",
    "artifact_corrupt": "Action Artifact校验失败",
    "artifact_quota_exceeded": "Action Artifact配额不足",
    "artifact_runtime_required": "Action Artifact发布需要活跃Session",
    "artifact_store_mismatch": "Action Artifact发布器绑定不一致",
    "sequence_conflict": "Action Artifact发布时Session已变化",
    "approval_mismatch": "Action Artifact发布缺少匹配批准",
    "tool_output_too_large": "Action Artifact引用超过输出上限",
}
# 仅固定公开保护拒绝码可在效果已验真的恢复中省略正文；不授权任何Artifact。
PUBLIC_OUTPUT_REJECTIONS = frozenset(
    (
        "public_output_secret_leak",
        "public_output_secret_unavailable",
        "public_output_limit",
        "public_output_timeout",
        "public_output_protection_failed",
        "public_output_binary_capability_missing",
    )
)
# 网关各阶段可公开的错误码与固定消息：`context`只有内置回滚的归属、参数与旧版本记录拒绝；
# `review`含Artifact发布拒绝、回滚冲突与Review检查做不完（ADR 0174）；`output`含Artifact发布拒绝、
# 公开保护拒绝、投影预算与Secret拒绝、Process终态输出错误。
_GATEWAY_ERRORS: dict[PublicGatewayStage, dict[str, str]] = {
    "context": {
        "workspace_rollback_not_owned": "该Patch不属于本会话的成功修改",
        "workspace_rollback_arguments_invalid": "Patch回滚参数不符合契约",
        # 0.10.0b40及更早版本记录的修改，当前版本无法复核（ADR 0200）。
        "workspace_patch_recorded_by_old_version": (
            "这次修改由 0.10.0b40 或更早的版本记录，当前版本无法复核，不能回滚"
        ),
    },
    "review": {
        **_ARTIFACT_PUBLICATION_ERRORS,
        "workspace_rollback_conflict": "Patch回滚目标存在后续改动",
        "workspace_rollback_source_invalid": "Patch回滚来源不符合条件",
        "trusted_action_review_invalid": "Action审批预览不符合契约",
        "action_review_limit": "Action审批预览超过上限",
        # Review存档的保护检查做不完时动作没有执行，保留码以便只让这一次调用失败（ADR 0174）。
        "public_output_limit": "公开结果未通过保护校验",
        "public_output_timeout": "公开结果未通过保护校验",
    },
    "output": {
        **_ARTIFACT_PUBLICATION_ERRORS,
        **dict.fromkeys(PUBLIC_OUTPUT_REJECTIONS, "公开结果未通过保护校验"),
        "trusted_action_output_mismatch": "Action输出与审计终态不匹配",
        "trusted_action_output_limit": "Action输出投影超过资源上限",
        "trusted_action_output_timeout": "Action输出投影超时",
        "trusted_action_secret_unavailable": "Action输出缺少匹配的Secret保护能力",
        "trusted_action_secret_leak": "Action输出包含受保护Secret",
        "process_not_terminal": "Action Process尚未形成终态输出",
        "process_output_corrupt": "Action Process终态输出校验失败",
    },
}
# 网关各阶段未登记异常的固定消息；错误码为`trusted_action_<阶段>_failed`。
_GATEWAY_DEFAULT_MESSAGES: dict[PublicGatewayStage, str] = {
    "context": "Action规划上下文构造失败；内部原因不公开",
    "review": "Action审批预览生成失败；内部原因不公开",
    "output": "Action终态输出投影失败；内部原因不公开",
}


def sanitize_gateway_exception(error: Exception, *, stage: PublicGatewayStage) -> KernelError:
    """仅归一回调异常，不改变动作事实；调用方必须先传播取消信号。

    Args:
        error: 网关回调抛出的异常。
        stage: 回调阶段，决定使用哪张码表。

    Returns:
        新的`KernelError`：错误码登记在该阶段码表里时保留错误码、换成表里的固定消息；否则错误码为
        `trusted_action_<阶段>_failed`，消息为该阶段的默认消息。不继承原异常的消息与异常链。
    """

    if isinstance(error, KernelError) and type(error.code) is str:
        message = _GATEWAY_ERRORS[stage].get(error.code)
        if message is not None:
            return KernelError(error.code, message)
    return KernelError(f"trusted_action_{stage}_failed", _GATEWAY_DEFAULT_MESSAGES[stage])


def sanitize_plan_exception(
    error: BaseException, *, stage: PublicPlanningStage = "policy"
) -> KernelError:
    """按阶段的固定码表重建公开错误；未知码/Policy错误默认失败关闭。

    Args:
        error: 规划期回调（解码器、Resolver、策略、可信准备器）抛出的异常。
        stage: 回调阶段，缺省`policy`；`policy`阶段的码表为空，任何异常都归一为
            `action_plan_failed`。

    Returns:
        新的`KernelError`：错误码登记在该阶段码表里时保留错误码与表里的固定消息；否则为
        `action_plan_failed`与固定消息。
    """

    allowed = {
        "decode": _DECODER_ERRORS,
        "resolve": _RESOLVER_ERRORS,
        "preparation": _PREPARATION_ERRORS,
        "policy": {},
    }[stage]
    if isinstance(error, KernelError) and type(error.code) is str:
        message = allowed.get(error.code)
        if message is not None:
            # 不继承message、args、retryable、异常链或其他内部附加字段。
            return KernelError(error.code, message)
    return KernelError(_PLAN_FAILED, _PLAN_MESSAGE)


def execute_exception_outcome(
    error: BaseException, effect_class: EffectClass
) -> tuple[PublicOutcomeKind, str]:
    """把执行期异常映射为公开（kind, error_code）；不读取异常内容。

    这里定义了“效果未知”的归类规则：执行器已被调用，却没有给出可信的确定结论。超时、取消、
    未预期的异常和不合合同的返回值，只读Tool记为`failed`，有副作用的Tool记为`unknown`。
    执行器主动抛出的`UncertainEffectError`不论效果类别都是`unknown`。

    错误码：返回值校验失败（`OutcomeValidationError`）时只读为`executor_output_<原因>`，有副作用为
    `write_output_<原因>_unknown`，原因是`invalid`、`limit`或`timeout`；其余见`_execute_failure_codes`。

    Args:
        error: 执行期间捕获的异常，不读取其消息。
        effect_class: 计划绑定的效果类别。

    Returns:
        (结论种类, 公开错误码)。
    """

    is_read_only = effect_class is EffectClass.READ_ONLY
    # 只读Tool不产生效果，拿不到结论时记为失败；有副作用的Tool此时可能已经产生效果，
    # 只能记为效果未知。
    kind: PublicOutcomeKind = "failed" if is_read_only else "unknown"
    if type(error) is OutcomeValidationError:
        reason = _rejection_reason(error)
        code = f"executor_output_{reason}" if is_read_only else f"write_output_{reason}_unknown"
        return kind, code
    if isinstance(error, UncertainEffectError):
        return "unknown", _UNCERTAIN_EFFECT
    read_only_code, effect_code = _execute_failure_codes(error)
    return kind, read_only_code if is_read_only else effect_code


def _execute_failure_codes(error: BaseException) -> tuple[str, str]:
    """按异常类型给出(只读Tool的错误码, 有副作用Tool的错误码)。

    超时（`TimeoutError`）、取消（`asyncio.CancelledError`）各有一对专门的码，其余异常用通用的
    一对码。

    Args:
        error: 执行期间捕获的异常。

    Returns:
        超时为(`executor_timeout`, `write_effect_timeout_unknown`)；取消为(`executor_cancelled`,
        `cancelled_write_effect_unknown`)；其余为(`executor_error`, `unexpected_write_error`)。
    """
    if isinstance(error, TimeoutError):
        return _EXECUTE_TIMEOUT_FAILURE, _EXECUTE_TIMEOUT_UNKNOWN
    if isinstance(error, asyncio.CancelledError):
        return _EXECUTE_CANCEL_FAILURE, _EXECUTE_CANCEL_UNKNOWN
    return _EXECUTE_FAILURE, _EXECUTE_WRITE_UNKNOWN


def reconcile_exception_code(error: BaseException) -> str:
    """把对账期异常映射为公开error_code；不读取异常内容。

    对账失败不产生新的结论：调用方把Route留在`unknown`，这里只给出原因码。

    Args:
        error: 对账期间捕获的异常，不读取其消息。

    Returns:
        返回值校验失败为`reconciliation_output_<原因>`；超时为`reconciliation_timeout`；取消为
        `reconciliation_cancelled`；其余为`reconciliation_error`。
    """

    if type(error) is OutcomeValidationError:
        reason = _rejection_reason(error)
        return f"reconciliation_output_{reason}"
    if isinstance(error, TimeoutError):
        return _RECONCILE_TIMEOUT
    if isinstance(error, asyncio.CancelledError):
        return _RECONCILE_CANCELLED
    return _RECONCILE_ERROR


def _rejection_reason(error: OutcomeValidationError) -> OutcomeRejectionReason:
    """取出校验异常的原因分类；只接受三种内核原因，其余一律当作`invalid`。

    原因会被拼进公开错误码，所以不信任实例属性：属性被替换为其他类型或任意字符串时不使用它。

    Args:
        error: 返回值校验异常。

    Returns:
        `invalid`、`limit`或`timeout`。
    """

    values = vars(error)
    reason = values.get("reason") if type(values) is dict else None
    if type(reason) is not str or reason not in {"invalid", "limit", "timeout"}:
        return "invalid"
    return cast(OutcomeRejectionReason, reason)
