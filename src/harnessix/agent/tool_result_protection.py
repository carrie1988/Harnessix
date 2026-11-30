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

# 只读调用的结果因公开保护检查超出资源上限或期限（`PROTECTION_LIMIT_FAILURES`）而不能公开时，
# 替代结果正文写给模型的英文说明：结果没有展示、没有其他影响，请缩小请求后重试（ADR 0174）。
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
        call: 结果应当对应的、已持久化的调用。
        max_chars: 本 Turn 的单个工具结果上限（`turn.budget.max_output_chars`），按结果去掉
            类型化效果字段后的 JSON 序列化文本长度计算，单位是 Unicode 字符数。

    Returns:
        重新解析后的结果副本，与入参不是同一对象。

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
    """对工具结果做公开保护检查，返回可以提交的结果。

    流程：
    1. 把结果的 JSON 形式交给公开输出保护检查；通过时原样返回`result`；
    2. 检查失败且错误码属于`PROTECTION_LIMIT_FAILURES`（检查超出资源上限或期限），并且这次调用
       是没有任何效果的只读调用时，换成一条`failed`结果，正文为`PROTECTION_LIMIT_FEEDBACK`；
    3. 其他失败（发现 Secret、保护能力缺失，或带副作用的调用）原样向上抛出，失败关闭。

    检查使用新建的`CancelToken`，Turn 的取消不会中断这次检查。

    Args:
        protection: 公开输出保护端口；None 表示宿主没有配置保护，此时不做检查，原样返回`result`。
        call: 结果对应的调用，用于判断效果类别。
        result: 已通过`validate_tool_result`的结果。

    Returns:
        通过检查时返回`result`本身；只读调用检查做不完时返回同一`call_id`的失败结果，错误码
        沿用检查给出的错误码。

    Raises:
        KernelError: `protect_json`抛出的、不满足第 2 步替换条件的错误，原样传出。
    """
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
    """判断一次调用与其结果都不带副作用，因而可以只让这一次调用失败而不失败关闭。

    Args:
        call: 结果对应的调用。
        result: 工具结果。

    Returns:
        调用的效果类别是`READ_ONLY`、结果没有差异 Artifact、也没有补丁、补丁批次、进程或
        Trusted Action 效果时返回 True；任一条件不满足返回 False。
    """
    effects = (result.patch, result.patch_batch, result.process, result.trusted_action)
    return (
        call.effect_class is EffectClass.READ_ONLY
        and result.diff_artifact is None
        and all(effect is None for effect in effects)
    )
