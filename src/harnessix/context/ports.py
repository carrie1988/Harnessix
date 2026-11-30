"""模型Context规划：定义依赖倒置端口，不提供具体基础设施实现。"""

from typing import Protocol

from harnessix.context.contracts import ContextBuildInput, PreparedContext
from harnessix.domain.cancellation import CancelToken


class ContextPlanner(Protocol):
    """同步Context规划端口：没有动态来源时Agent Runtime通过它为每个模型步骤规划指令与预算。"""

    def prepare(self, request: ContextBuildInput) -> PreparedContext:
        """为一个模型步骤规划Context；参考实现是`ContextEngine.prepare`。

        Args:
            request: 本步的规划输入。

        Returns:
            渲染后的指令与无正文检查记录。

        Raises:
            ContextPreparationError: `context_budget_exceeded`，输入放不进可用预算。
        """
        ...


class AsyncContextPlanner(Protocol):
    """异步Context规划端口：有动态来源时Agent Runtime通过它先观测来源再规划。"""

    async def prepare(self, request: ContextBuildInput, cancel: CancelToken) -> PreparedContext:
        """可取消地为一个模型步骤规划Context；参考实现`SourcedContextEngine.prepare`先观测动态来源。

        Args:
            request: 本步的规划输入。
            cancel: 当前Turn的取消令牌。

        Returns:
            渲染后的指令与无正文检查记录。

        Raises:
            ContextSourceError: 来源观测失败。
            ContextPreparationError: `context_budget_exceeded`。
            TurnCancelled: 调用方取消。
        """
        ...
