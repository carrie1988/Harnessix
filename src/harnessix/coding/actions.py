"""工具的性质：对外显示的名称、会产生什么影响、是否需要用户审批。"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.tools import BaseTool

from harnessix.protocol.tool_names import EDITS, EXECUTE, RUN_IN_CONTAINER, RUN_ON_HOST

# 访问网络的工具。
_WEB = frozenset({"fetch_url", "web_search"})

type Effect = Literal["read_only", "idempotent_write", "non_idempotent_write", "destructive"]
type Approval = Literal["tool", "patch_batch", "process"]


@dataclass(frozen=True, slots=True)
class Nature:
    """一个工具的性质。

    Attributes:
        name: 对外显示的名称。
        effect: 影响。
        approval: 审批类型；None 表示自动执行。
        failure: 工具报告失败时记录的原因码。
    """

    name: str
    effect: Effect
    approval: Approval | None = None
    failure: str = "tool_failed"

    @property
    def once(self) -> bool:
        """重复执行是否可能造成不同的结果。这样的调用中断后不自动重做。"""
        return self.effect in {"non_idempotent_write", "destructive"}


class Rules:
    """得出每个工具的性质。"""

    def __init__(self, mcp_tools: Collection[BaseTool], *, trusted: bool) -> None:
        """指定本机的情况。

        Args:
            mcp_tools: 已经连接的 MCP 工具。
            trusted: 命令是否不经审批直接执行，因为它在沙箱中，或整个进程已经在隔离的容器中。
        """
        self._trusted = trusted
        self._special: Mapping[str, Nature] = {
            **{name: Nature(name, "idempotent_write", "patch_batch") for name in EDITS},
            "delete": Nature("delete", "destructive", "patch_batch"),
            RUN_IN_CONTAINER: Nature(RUN_IN_CONTAINER, "non_idempotent_write", "process"),
            **{name: Nature(name, "read_only", "tool") for name in _WEB},
            # 服务可以声明工具只读，但无法核实，因此都要审批，中断后也不自动重做。
            **{
                item.name: Nature(item.name, "non_idempotent_write", "tool", "mcp_tool_error")
                for item in mcp_tools
            },
        }

    def of(self, tool: str) -> Nature:
        """查询一个工具。

        Args:
            tool: 工具名。

        Returns:
            性质。没有特别说明的工具只读取内容或只影响对话本身，自动执行。
        """
        if tool == EXECUTE and self._trusted:
            return Nature(EXECUTE, "non_idempotent_write")
        if tool in {EXECUTE, RUN_ON_HOST}:
            return Nature(RUN_ON_HOST, "non_idempotent_write", "process")
        return self._special.get(tool) or Nature(tool, "read_only")


def shown_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """整理要显示的参数。

    Args:
        arguments: 模型给出的参数。

    Returns:
        去掉没有填写的可选参数。
    """
    return {name: value for name, value in arguments.items() if value is not None}
