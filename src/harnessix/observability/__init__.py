"""可观测性：汇总并导出受支持的公共入口，不承载运行时编排。"""

from __future__ import annotations

from harnessix.observability.core import (
    NoOpObservability,
    Observability,
    ObservabilitySpan,
    SpanKind,
)
from harnessix.observability.logging import bind_log_context, configure_logging, trace_log_fields


def build_observability(
    *,
    service_name: str,
    endpoint: str | None,
    export_interval_millis: int,
) -> Observability:
    """根据配置构造No-op或OpenTelemetry实现。

    Args:
        service_name: 遥测里的服务名。
        endpoint: OTLP/HTTP接收端地址；None表示不导出，返回`NoOpObservability`。
        export_interval_millis: 指标的周期导出间隔（毫秒）。

    Returns:
        归调用方所有的实现；调用方在退出前`close()`。

    Raises:
        RuntimeError: 给出了`endpoint`但没有安装可选依赖`harnessix[observability]`。
        ValueError: 给出了`endpoint`，且服务名为空或导出间隔不是正数；`endpoint`为None时
            不校验这两个参数。
    """
    if endpoint is None:
        return NoOpObservability()
    try:
        from harnessix.observability.opentelemetry import OpenTelemetryObservability
    except ImportError as error:
        raise RuntimeError("启用 OpenTelemetry 需要安装 harnessix[observability]") from error
    return OpenTelemetryObservability(
        service_name=service_name,
        endpoint=endpoint,
        export_interval_millis=export_interval_millis,
    )


__all__ = [
    "NoOpObservability",
    "Observability",
    "ObservabilitySpan",
    "SpanKind",
    "bind_log_context",
    "build_observability",
    "configure_logging",
    "trace_log_fields",
]
