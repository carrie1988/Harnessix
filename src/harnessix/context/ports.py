"""模型Context规划：定义依赖倒置端口，不提供具体基础设施实现。"""

from typing import Protocol

from harnessix.context.contracts import ContextBuildInput, PreparedContext
from harnessix.domain.cancellation import CancelToken


class ContextPlanner(Protocol):
    """同步Context规划端口。"""

    def prepare(self, request: ContextBuildInput) -> PreparedContext:
        """为一个模型步骤规划Context；参考实现是`ContextEngine.prepare`。"""
        ...


class AsyncContextPlanner(Protocol):
    """异步Context规划端口。"""

    async def prepare(self, request: ContextBuildInput, cancel: CancelToken) -> PreparedContext:
        """可取消地为一个模型步骤规划Context；参考实现`SourcedContextEngine.prepare`先观测动态来源。"""
        ...
