"""链路与指标的内容，以及对话不会发往其他地方。"""

import os
import subprocess
import sys
from collections.abc import Iterator

import pytest
from agentweft.adapters.observability import configure_export
from agentweft.testing.models import call_tool
from opentelemetry import trace
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_SECRET_TEXT = "只有我知道的内容"


@pytest.fixture(scope="module")
def spans() -> InMemorySpanExporter:
    """收集链路。每个进程只能配置一次。"""
    return InMemorySpanExporter()


@pytest.fixture(scope="module")
def measures() -> InMemoryMetricReader:
    """收集指标。"""
    return InMemoryMetricReader()


@pytest.fixture(scope="module", autouse=True)
def exporting(spans: InMemorySpanExporter, measures: InMemoryMetricReader) -> Iterator[None]:
    """像产品服务一样开始导出。"""
    finish = configure_export("harnessix", "test", spans=spans, measures=measures)
    yield
    finish()


async def test_a_turn_is_measured_without_its_content(
    session, model, workspace, spans, measures
) -> None:
    (workspace / "notes.txt").write_text(_SECRET_TEXT, encoding="utf-8")
    model.steps = [
        call_tool("read_file", file_path=str(workspace / "notes.txt")),
        f"文件内容是{_SECRET_TEXT}",
    ]
    turn = await session.ask(f"请读取{_SECRET_TEXT}")
    assert turn.status == "completed", turn

    trace.get_tracer_provider().force_flush()
    found = spans.get_finished_spans()
    recorded = " ".join(span.to_json() for span in found)
    assert sum("gen_ai.usage.input_tokens" in span.attributes for span in found) == 2, recorded
    assert "read_file" in recorded
    assert _SECRET_TEXT not in recorded
    assert _SECRET_TEXT.encode("unicode_escape").decode() not in recorded
    assert measures.get_metrics_data().resource_metrics


def test_the_users_langsmith_settings_are_ignored() -> None:
    """用户为自己的项目打开了 LangSmith。设置对整个进程有效，因此在新进程中检查。"""
    code = "import harnessix.coding, langsmith.utils as u; print(u.tracing_is_enabled())"
    done = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "placeholder"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "False"
