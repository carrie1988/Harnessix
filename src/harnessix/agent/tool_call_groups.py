"""仅宿主可见的单响应工具互斥约束；不修改模型或Session合同。"""

from __future__ import annotations

from collections.abc import Collection, Iterable

from harnessix.domain.errors import KernelError


def validate_exclusive_tool_groups(
    groups: tuple[tuple[str, ...], ...], advertised_names: Collection[str]
) -> None:
    """校验工具视图声明的互斥组合法：每组至少两个不同的已广告工具名，组之间不重复。

    本函数不隐式转换或修正规则；两个组的成员集合相同即视为重复，与成员的声明顺序无关。
    任何一项不合格都整体拒绝，不跳过个别组。

    Args:
        groups: 工具视图在`ModelToolSelection.exclusive_tool_groups`里声明的互斥组；必须是
            `tuple`，每组也必须是`tuple`，且至少有 2 个成员；空元组表示没有互斥约束。
        advertised_names: 本步向模型广告的工具名集合；组内每个名字都必须在其中，长度为
            1 到 256 个 Unicode 字符。

    Raises:
        KernelError: 错误码`model_tool_view_invalid`。当`groups`或某个组不是`tuple`、某组少于
            2 个成员、成员不是字符串、名字长度不在 1 到 256 之间、名字不在`advertised_names`里、
            组内有重复名字，或两个组的成员集合相同时抛出。
    """
    if type(groups) is not tuple:
        raise KernelError("model_tool_view_invalid", "模型工具互斥组契约无效")
    seen: set[frozenset[str]] = set()
    for group in groups:
        if (
            type(group) is not tuple
            or len(group) < 2
            or any(
                type(name) is not str or not 1 <= len(name) <= 256 or name not in advertised_names
                for name in group
            )
        ):
            raise KernelError("model_tool_view_invalid", "模型工具互斥组契约无效")
        members = frozenset(group)
        if len(members) != len(group) or members in seen:
            raise KernelError("model_tool_view_invalid", "模型工具互斥组契约无效")
        seen.add(members)


def require_exclusive_tool_calls(
    tool_names: Iterable[str], groups: tuple[tuple[str, ...], ...]
) -> None:
    """拒绝一次模型响应里同时调用同一互斥组中两个及以上不同工具的情况。

    调用方在完整流关闭、费用落账之后，任何工具调用持久化之前调用一次。同一个工具被调用多次
    不构成冲突，只有同一组里出现两个及以上不同的工具名才拒绝。

    Args:
        tool_names: 本步全部已完成调用提案的工具名，按提案顺序给出；只迭代一次。
        groups: 本步工具选择声明的互斥组（已由`validate_exclusive_tool_groups`校验）；
            空元组时直接返回，不迭代`tool_names`。

    Raises:
        KernelError: 错误码`invalid_provider_output`。当任一互斥组与本步调用的工具名集合
            交集超过 1 个名字时抛出；调用方据此让本步整体失败，冲突的调用都不会落账或执行。
    """
    if not groups:
        return
    proposed = set(tool_names)
    if any(len(proposed.intersection(group)) > 1 for group in groups):
        raise KernelError("invalid_provider_output", "模型响应包含互斥工具调用")
