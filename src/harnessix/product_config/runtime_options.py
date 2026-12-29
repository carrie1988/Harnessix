"""产品配置里的宿主运行选项：未设置时沿用产品默认值，且不写入配置文件。"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field


def _unset(value: object) -> bool:
    """判断可选字段是否未设置，供`exclude_if`使用：未设置的字段不写入配置文件。

    Args:
        value: 字段值。

    Returns:
        `value`为None时为真。
    """
    return value is None


# 读工具（读文件/搜索）单次时限，单位为秒；未设置时不另外限制，只受本轮时限约束。
WorkspaceReadTimeout = Annotated[int | None, Field(ge=1, le=60, strict=True, exclude_if=_unset)]

# 一次模型请求因网络中断、限流、服务端错误失败后最多自动重试的次数（ADR 0144）。
# 设置后一次请求最多尝试 N+1 次；未设置时由 `host.models` 按 Profile 的 max_attempts 决定。
# 0 表示不自动重试。
ServiceFailureRetries = Annotated[int | None, Field(ge=0, le=20, strict=True, exclude_if=_unset)]
