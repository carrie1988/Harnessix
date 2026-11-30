"""工具结果提交前的两道检查：形状与大小（`validate_tool_result`）、公开保护（`protect_tool_result`）。

公开保护检查做不完时，只让那一次只读调用失败（ADR 0174，Beta Issue #37）：
检查超出资源上限或期限不等于发现Secret：结果正文不公开，换成一条说明原因、可由模型调整请求的失败结果，
本轮与同批其他调用照常继续。发现Secret、保护能力缺失等其他拒绝，以及带副作用的结果，照旧失败关闭。
"""

from __future__ import annotations

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import EffectClass
from harnessix.domain.publication import (
    PROTECTION_LIMIT_FAILURES,
    PublicOutputProtection,
    protect_json,
)
from harnessix.thread.models import ToolCallContent, ToolResultContent

PROTECTION_LIMIT_FEEDBACK = (
    "The result of this call was too large to check for protected values before it could be "
    "shown, so it was not shown and nothing else was affected. Retry with a narrower request, "
    "for example a more specific path or pattern, or fewer results."
)


def validate_tool_result(
    result: ToolResultContent, call: ToolCallContent, max_chars: int
) -> ToolResultContent:
    """按契约重新解析工具结果，核对它属于这次调用且公开部分不超过输出上限。

    结果先序列化再解析一遍：工具入口返回的对象可能绕过了模型校验，持久化之前必须重新校验。
    类型化效果（补丁、进程、Trusted Action）是固定有界的Session私有元数据，不计入上限。

    Args:
        result: 工具入口返回的结果。
        call: 结果应当对应的调用。
        max_chars: 本Turn的单个工具结果字符上限。

    Returns:
        重新解析后的结果。

    Raises:
        KernelError: `tool_result_mismatch`（调用ID不符）或`tool_output_too_large`。
        ValidationError: 结果不符合`ToolResultContent`契约。
    """
    content = ToolResultContent.model_validate_json(result.model_dump_json())
    if content.call_id != call.call_id:
        raise KernelError("tool_result_mismatch", "工具结果与调用 ID 不匹配")
    # 类型化效果是固定有界的 Session 私有元数据，不挤占模型公开结果预算。
    if (
        len(content.model_dump_json(exclude={"patch", "patch_batch", "process", "trusted_action"}))
        > max_chars
    ):
        raise KernelError("tool_output_too_large", "工具输出超过当前 Kernel 上限")
    return content


async def protect_tool_result(
    protection: PublicOutputProtection | None,
    call: ToolCallContent,
    result: ToolResultContent,
) -> ToolResultContent:
    """返回可提交的结果：通过检查时原样返回，只读调用检查做不完时换成这一次调用的失败结果。"""
    try:
        await protect_json(protection, result.model_dump(mode="json"), CancelToken())
    except KernelError as error:
        if error.code not in PROTECTION_LIMIT_FAILURES or not _without_effects(call, result):
            raise
        return ToolResultContent(
            call_id=call.call_id,
            outcome="failed",
            error=AgentFailure(code=error.code, message=PROTECTION_LIMIT_FEEDBACK),
        )
    return result


def _without_effects(call: ToolCallContent, result: ToolResultContent) -> bool:
    effects = (result.patch, result.patch_batch, result.process, result.trusted_action)
    return (
        call.effect_class is EffectClass.READ_ONLY
        and result.diff_artifact is None
        and all(effect is None for effect in effects)
    )
