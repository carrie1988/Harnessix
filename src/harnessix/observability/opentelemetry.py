"""可观测性：把内部可观测端口接入OpenTelemetry SDK。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import Meter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span as OtelSpan
from opentelemetry.trace import SpanKind as OtelSpanKind
from opentelemetry.trace import StatusCode, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from harnessix.domain.models import TraceContext
from harnessix.observability.core import (
    AttributeValue,
    MetricAttributes,
    ObservabilitySpan,
    SpanKind,
)

# 内部 Span 种类到 OpenTelemetry Span 种类的一一映射。
_SPAN_KINDS = {
    SpanKind.INTERNAL: OtelSpanKind.INTERNAL,
    SpanKind.SERVER: OtelSpanKind.SERVER,
    SpanKind.CONSUMER: OtelSpanKind.CONSUMER,
}


class _OpenTelemetrySpan:
    """把`ObservabilitySpan`端口转接到一个OpenTelemetry Span；不拥有它，也不负责结束它。"""

    def __init__(self, span: OtelSpan) -> None:
        """包装一个已开始的 OpenTelemetry Span。

        Args:
            span: 由 `OpenTelemetryObservability.span` 开始的 Span，由它负责结束。
        """
        self._span = span

    def set_attribute(self, name: str, value: AttributeValue) -> None:
        """实现`ObservabilitySpan.set_attribute`。

        Args:
            name: 属性名。
            value: 标量属性值。
        """
        self._span.set_attribute(name, value)

    def set_error(self, category: str) -> None:
        """实现`ObservabilitySpan.set_error`：写入`error.type`属性并把状态设为ERROR。

        Args:
            category: 稳定的失败分类名，不是异常文本。
        """
        self._span.set_attribute("error.type", category)
        self._span.set_status(StatusCode.ERROR)


class OpenTelemetryObservability:
    """不侵入领域层的 OpenTelemetry Trace 与 Metrics 适配器。

    实例拥有自己的TracerProvider与MeterProvider，不注册为进程全局Provider；`close()`关闭
    它们。给出`endpoint`时经OTLP/HTTP导出到`{endpoint}/v1/traces`与`{endpoint}/v1/metrics`。
    Counter、Histogram与Gauge按名称在首次使用时创建并复用。
    """

    def __init__(
        self,
        *,
        service_name: str,
        endpoint: str | None = None,
        export_interval_millis: int = 10_000,
        span_exporter: SpanExporter | None = None,
        metric_reader: MetricReader | None = None,
    ) -> None:
        """建立Provider与导出管线。

        Args:
            service_name: 写入资源属性`service.name`的服务名。
            endpoint: OTLP/HTTP接收端的基础地址；None时不建立网络导出。
            export_interval_millis: 指标的周期导出间隔（毫秒）。
            span_exporter: 额外的Span导出器，每个Span结束时同步导出；主要供测试注入。
            metric_reader: 额外的指标Reader；主要供测试注入。

        Raises:
            ValueError: `service_name`为空，或导出间隔不是正数。
        """
        if not service_name:
            raise ValueError("service_name 不能为空")
        if export_interval_millis <= 0:
            raise ValueError("export_interval_millis 必须大于 0")

        resource = Resource.create({"service.name": service_name})
        self._tracer_provider = TracerProvider(resource=resource)
        if span_exporter is not None:
            self._tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))
        metric_readers: list[MetricReader] = [metric_reader] if metric_reader is not None else []
        if endpoint is not None:
            base_endpoint = endpoint.rstrip("/")
            self._tracer_provider.add_span_processor(
                BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base_endpoint}/v1/traces"))
            )
            metric_readers.append(
                PeriodicExportingMetricReader(
                    OTLPMetricExporter(endpoint=f"{base_endpoint}/v1/metrics"),
                    export_interval_millis=export_interval_millis,
                )
            )

        self._meter_provider = MeterProvider(resource=resource, metric_readers=metric_readers)
        self._tracer: Tracer = self._tracer_provider.get_tracer("harnessix")
        self._meter: Meter = self._meter_provider.get_meter("harnessix")
        self._propagator = TraceContextTextMapPropagator()
        # 按名称缓存的指标仪表：首次使用时创建，之后复用同一个对象。
        self._counters: dict[str, Any] = {}
        self._histograms: dict[str, Any] = {}
        self._gauges: dict[str, Any] = {}
        self._closed = False

    @contextmanager
    def span(
        self,
        name: str,
        *,
        kind: SpanKind = SpanKind.INTERNAL,
        trace_context: TraceContext | None = None,
        attributes: MetricAttributes | None = None,
    ) -> Iterator[ObservabilitySpan]:
        """实现`Observability.span`；`trace_context`无法解析时开始一条新Trace。

        Args:
            name: Span 名称。
            kind: Span 种类，默认 `INTERNAL`。
            trace_context: 上游的 W3C Trace Context；None 时接在当前 Span 之下。
            attributes: 创建时附带的属性；None 表示不带属性。

        Yields:
            本 Span 的端口对象。
        """
        parent = self._extract(trace_context)
        with self._tracer.start_as_current_span(
            name,
            context=parent,
            kind=_SPAN_KINDS[kind],
            attributes=dict(attributes or {}),
        ) as span:
            yield _OpenTelemetrySpan(span)

    def current_trace_context(self) -> TraceContext | None:
        """实现`Observability.current_trace_context`：按W3C格式导出当前Span的上下文。

        Returns:
            当前 Span 的 `traceparent` 与 `tracestate`（没有 `tracestate` 时为 None）；当前没有
            有效 Span、传播器不产出 `traceparent` 时为 None。
        """
        carrier: dict[str, str] = {}
        self._propagator.inject(carrier)
        traceparent = carrier.get("traceparent")
        if traceparent is None:
            return None
        return TraceContext(traceparent=traceparent, tracestate=carrier.get("tracestate"))

    def increment(
        self,
        name: str,
        value: int = 1,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """实现`Observability.increment`；同名 Counter 在首次使用时创建并复用。

        Args:
            name: Counter 名称，低基数的固定字符串。
            value: 累加值，默认 1。
            attributes: 本次累加附带的标签；None 表示不带标签。不得放路径、查询等私有内容。
        """
        counter = self._counters.get(name)
        if counter is None:
            counter = self._meter.create_counter(name)
            self._counters[name] = counter
        counter.add(value, dict(attributes or {}))

    def record(
        self,
        name: str,
        value: float,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """实现`Observability.record`；每个Histogram的单位都声明为秒。

        Args:
            name: Histogram 名称，低基数的固定字符串。
            value: 观测值；OpenTelemetry 实现把单位声明为秒。
            attributes: 本次观测附带的标签；None 表示不带标签。
        """
        histogram = self._histograms.get(name)
        if histogram is None:
            histogram = self._meter.create_histogram(name, unit="s")
            self._histograms[name] = histogram
        histogram.record(value, dict(attributes or {}))

    def set_gauge(
        self,
        name: str,
        value: int | float,
        *,
        attributes: MetricAttributes | None = None,
    ) -> None:
        """实现`Observability.set_gauge`；同名 Gauge 在首次使用时创建并复用。

        Args:
            name: Gauge 名称，低基数的固定字符串。
            value: 新的取值。
            attributes: 本次取值附带的标签；None 表示不带标签。
        """
        gauge = self._gauges.get(name)
        if gauge is None:
            gauge = self._meter.create_gauge(name)
            self._gauges[name] = gauge
        gauge.set(value, dict(attributes or {}))

    def close(self) -> None:
        """实现`Observability.close`：关闭两个Provider，由SDK完成最后一次导出；可重复调用。"""
        if self._closed:
            return
        self._closed = True
        self._tracer_provider.shutdown()
        self._meter_provider.shutdown()

    def _extract(self, trace_context: TraceContext | None) -> Context | None:
        """把上游 W3C Trace Context 解析为 OpenTelemetry 的父上下文。

        Args:
            trace_context: 上游的 `traceparent` 与可选 `tracestate`；None 表示没有上游。

        Returns:
            解析得到的上下文；`trace_context` 为 None 时为 None（新 Span 接在当前 Span 之下）。
            `traceparent` 格式无效时传播器返回不含 Span 的上下文，新 Span 开始一条新 Trace。
        """
        if trace_context is None:
            return None
        carrier = {"traceparent": trace_context.traceparent}
        if trace_context.tracestate is not None:
            carrier["tracestate"] = trace_context.tracestate
        return self._propagator.extract(carrier)
