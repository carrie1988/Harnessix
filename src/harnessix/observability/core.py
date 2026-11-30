"""可观测性：定义Trace、Span、Counter与Histogram抽象。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from enum import StrEnum
from typing import Protocol

from harnessix.domain.models import TraceContext

# Span属性与指标标签允许的值：只有标量。
AttributeValue = str | bool | int | float
# Span 属性或指标标签的集合：属性名到标量值的映射。
MetricAttributes = Mapping[str, AttributeValue]


class SpanKind(StrEnum):
    """区分内部、服务端、客户端和消费端Span种类。"""

    # 进程内部的操作，`Observability.span` 的默认种类；映射为 OpenTelemetry 的 INTERNAL。
    INTERNAL = "internal"
    # 处理外部同步请求的入口操作；映射为 OpenTelemetry 的 SERVER。
    SERVER = "server"
    # 处理异步消息或任务的操作；映射为 OpenTelemetry 的 CONSUMER。
    CONSUMER = "consumer"


class ObservabilitySpan(Protocol):
    """记录属性、异常和结束状态的Span端口。"""

    def set_attribute(self, name: str, value: AttributeValue) -> None:
        """给Span附加一个标量属性，随Span一起导出。

        Args:
            name: 属性名。
            value: 标量属性值。
        """
        ...

    def set_error(self, category: str) -> None:
        """把Span标记为失败；`category`是稳定的失败分类名，不是异常文本。

        Args:
            category: 稳定的失败分类名，不是异常文本。
        """
        ...


class Observability(Protocol):
    """创建Span、Counter和Histogram的可观测端口。

    运行时只依赖这个端口，不直接依赖任何遥测SDK。实现的方法可以抛出异常：调用方
    （`agent.telemetry.KernelTelemetry`）会捕获并降级为不再导出，业务结果不受影响。
    实例由创建它的宿主持有并在退出前`close()`。
    """

    def span(
        self,
        name: str,
        *,
        kind: SpanKind = SpanKind.INTERNAL,
        trace_context: TraceContext | None = None,
        attributes: MetricAttributes | None = None,
    ) -> AbstractContextManager[ObservabilitySpan]:
        """开启一个Span并在上下文内设为当前Span；退出上下文时结束它。

        Args:
            name: Span名称。
            kind: Span种类。
            trace_context: 上游的W3C Trace Context。给出时新Span接在它之下；否则接在当前
                Span之下，没有当前Span时开始一条新Trace。
            attributes: 创建时附带的属性。

        Returns:
            上下文管理器；进入时交出本 Span 的端口对象，退出时结束 Span。
        """
        ...

    def current_trace_context(self) -> TraceContext | None:
        """返回当前Span的W3C Trace Context，供跨进程或跨持久化边界接续；没有时返回None。

        Returns:
            当前 Span 的 `traceparent` 与 `tracestate`；没有当前 Span 时为 None。
        """
        ...

    def increment(
        self,
        name: str,
        value: int = 1,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """给名为`name`的Counter累加`value`。

        Args:
            name: Counter 名称，低基数的固定字符串。
            value: 累加值，默认 1。
            attributes: 本次累加附带的标签；None 表示不带标签。不得放路径、查询等私有内容。
        """
        ...

    def record(
        self,
        name: str,
        value: float,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """给名为`name`的Histogram记录一次观测值。

        Args:
            name: Histogram 名称，低基数的固定字符串。
            value: 观测值；OpenTelemetry 实现把单位声明为秒。
            attributes: 本次观测附带的标签；None 表示不带标签。
        """
        ...

    def set_gauge(
        self,
        name: str,
        value: int | float,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """把名为`name`的Gauge设为`value`。

        Args:
            name: Gauge 名称，低基数的固定字符串。
            value: 新的取值。
            attributes: 本次取值附带的标签；None 表示不带标签。
        """
        ...

    def close(self) -> None:
        """结束导出并释放资源；由创建它的宿主在退出前调用。"""
        ...


class _NoOpSpan:
    """什么都不记录的Span；`NoOpObservability`始终交出同一个实例。"""

    def set_attribute(self, name: str, value: AttributeValue) -> None:
        """实现`ObservabilitySpan.set_attribute`：丢弃。

        Args:
            name: 属性名。
            value: 标量属性值。
        """
        del name, value

    def set_error(self, category: str) -> None:
        """实现`ObservabilitySpan.set_error`：丢弃。

        Args:
            category: 稳定的失败分类名，不是异常文本。
        """
        del category


# 进程内唯一的空 Span 实例；它没有状态，可以被所有调用共享。
_NOOP_SPAN = _NoOpSpan()


class NoOpObservability:
    """不导出遥测数据的Observability实现。

    未配置遥测时的默认实现：无状态、不做IO，每个方法都立即返回。
    """

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: SpanKind = SpanKind.INTERNAL,
        trace_context: TraceContext | None = None,
        attributes: MetricAttributes | None = None,
    ) -> Iterator[ObservabilitySpan]:
        """实现`Observability.span`：不创建Span，交出共享的空Span。

        Args:
            name: Span 名称。
            kind: Span 种类，默认 `INTERNAL`。
            trace_context: 上游的 W3C Trace Context；None 时接在当前 Span 之下。
            attributes: 创建时附带的属性；None 表示不带属性。

        Yields:
            本 Span 的端口对象。
        """
        del name, kind, trace_context, attributes
        yield _NOOP_SPAN

    def current_trace_context(self) -> TraceContext | None:
        """实现`Observability.current_trace_context`：始终返回None。

        Returns:
            None。
        """
        return None

    def increment(
        self,
        name: str,
        value: int = 1,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """实现`Observability.increment`：丢弃。

        Args:
            name: Counter 名称，低基数的固定字符串。
            value: 累加值，默认 1。
            attributes: 本次累加附带的标签；None 表示不带标签。不得放路径、查询等私有内容。
        """
        del name, value, attributes

    def record(
        self,
        name: str,
        value: float,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """实现`Observability.record`：丢弃。

        Args:
            name: Histogram 名称，低基数的固定字符串。
            value: 观测值；OpenTelemetry 实现把单位声明为秒。
            attributes: 本次观测附带的标签；None 表示不带标签。
        """
        del name, value, attributes

    def set_gauge(
        self,
        name: str,
        value: int | float,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """实现`Observability.set_gauge`：丢弃。

        Args:
            name: Gauge 名称，低基数的固定字符串。
            value: 新的取值。
            attributes: 本次取值附带的标签；None 表示不带标签。
        """
        del name, value, attributes

    def close(self) -> None:
        """实现`Observability.close`：没有资源需要释放。"""
        return None
