"""Harnessix在Harbor结果中自报的协议摘要如何归因。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agentweft.contracts import ErrorCode
from evalkit.errors import EvalkitError
from evalkit.harbor import import_harbor_job
from evalkit.langfuse import build_export

from harnessix.host.timeline import failure
from integrations.harnessix_eval.harbor_parser import SERVICE_FAILURE_CODES
from tests.evalkit.builders import Trial, change_result, harbor_job, harbor_plan
from tests.integrations.harbor_results import PARSERS, harbor_report, native

AGENT_EXIT = "NonZeroAgentExitCodeError"
MATRIX = [
    Trial(reward=1.0, metadata=native()),
    Trial(reward=0.0, metadata=native()),
    Trial(reward=0.0, exception=AGENT_EXIT, metadata=native("deadline_exceeded")),
    Trial(reward=0.0, exception=AGENT_EXIT, metadata=native("intervention_required")),
    Trial(reward=0.0, exception=AGENT_EXIT, metadata=native("failed", "provider")),
    None,
]


def test_native_matrix_keeps_attribution_denominator_and_unknown_billing(tmp_path: Path) -> None:
    report = harbor_report(harbor_job(tmp_path / "job", MATRIX, agent_name="harnessix"), 6)
    assert [(t.status, t.reason) for t in report.trials] == [
        ("completed", "completed"),
        ("completed", "completed"),
        ("timeout", "deadline_exceeded"),
        ("system_error", "intervention_required"),
        ("system_error", "provider_failed"),
        ("missing", "missing_result"),
    ]
    summary = report.summary[0]
    assert (summary.scheduled, summary.passed, summary.failed, summary.invalid) == (6, 1, 4, 1)
    assert report.trials[0].system_refs["protocol_evidence_complete"] == "true"
    assert report.trials[0].usage.input_tokens == 200
    assert all(t.cost.completeness == "unknown" for t in report.trials)
    assert "PRIVATE-EXCEPTION" not in report.model_dump_json()
    export = build_export(report)
    assert export == build_export(report)
    assert "generation" not in export.model_dump_json()


def test_harnessix_thread_is_the_langfuse_session(tmp_path: Path) -> None:
    report = harbor_report(harbor_job(tmp_path / "job", MATRIX, agent_name="harnessix"), 6)
    threads = [trial.system_refs.get("thread_id") for trial in report.trials]
    assert all(threads[:-1]) and threads[-1] is None
    assert [trial.system_refs.get("session_id") for trial in report.trials] == threads
    raw = json.loads(build_export(report).model_dump_json())
    sessions = [
        {
            item["key"]: item["value"]["stringValue"]
            for item in span["attributes"]
            if "stringValue" in item["value"]
        }.get("langfuse.session.id")
        for span in raw["resource_spans"][0]["scopeSpans"][0]["spans"]
    ]
    assert sessions == threads


def test_runner_error_reaches_system_refs(tmp_path: Path) -> None:
    trials = [
        Trial(
            reward=0.0,
            exception=AGENT_EXIT,
            metadata=native("protocol_error", runner_error="AgentSDKError:server_closed"),
        )
    ]
    report = harbor_report(harbor_job(tmp_path / "job", trials, agent_name="harnessix"), 1)
    trial = report.trials[0]
    assert (trial.status, trial.reason) == ("system_error", "agent_failed")
    assert trial.system_refs["runner_error"] == "AgentSDKError:server_closed"


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (Trial(metadata=None), ("infra_error", "protocol_missing")),
        (Trial(metadata=native("failed", "tool")), ("infra_error", "protocol_incomplete")),
        (
            Trial(exception=AGENT_EXIT, metadata=native("failed", "tool")),
            ("system_error", "agent_failed"),
        ),
        (Trial(exception=AGENT_EXIT, metadata=native()), ("system_error", "agent_failed")),
        (Trial(metadata=native("failed", "budget")), ("system_error", "budget_exhausted")),
        # 产品未能启动不是智能体失败：环境或安装问题，判无效。
        (
            Trial(exception=AGENT_EXIT, metadata=native("server_unavailable")),
            ("infra_error", "server_unavailable"),
        ),
        # 服务方临时故障判基础设施失败（ADR 0123）；其他Provider失败仍算系统失败。
        (
            Trial(
                exception=AGENT_EXIT,
                metadata=native(
                    "failed", "provider", native_failure_code="provider_provider_internal"
                ),
            ),
            ("infra_error", "provider_unavailable"),
        ),
        (
            Trial(
                exception=AGENT_EXIT,
                metadata=native(
                    "failed", "provider", native_failure_code="provider_authentication"
                ),
            ),
            ("system_error", "provider_failed"),
        ),
    ],
)
def test_incomplete_protocol_evidence_is_never_a_pass(
    tmp_path: Path, spec: Trial, expected: tuple[str, str]
) -> None:
    report = harbor_report(harbor_job(tmp_path / "job", [spec], agent_name="harnessix"), 1)
    assert (report.trials[0].status, report.trials[0].reason) == expected
    assert report.summary[0].passed == 0


@pytest.mark.parametrize("field", ["trial_id", "duplicate_turn"])
def test_native_identity_must_bind_to_its_own_trial(tmp_path: Path, field: str) -> None:
    job = harbor_job(tmp_path / "job", [Trial(metadata=native())] * 2, agent_name="harnessix")
    if field == "trial_id":
        native_of = lambda d: d["agent_result"]["metadata"]["harnessix"]  # noqa: E731
        change_result(job, lambda d: native_of(d).update(trial_id="x"), "trial-0-0")
    else:
        turn = json.loads((job / "trial-0-0/result.json").read_text(encoding="utf-8"))[
            "agent_result"
        ]["metadata"]
        change_result(
            job,
            lambda d: d["agent_result"]["metadata"]["harnessix"].update(
                turn_id=turn["harnessix"]["turn_id"]
            ),
            "trial-1-0",
        )
    with pytest.raises(EvalkitError) as error:
        import_harbor_job(job, harbor_plan(2, system="harnessix"), "A", PARSERS, tmp_path)
    assert error.value.code == "harbor_source_invalid"


@pytest.mark.parametrize(
    ("reported", "temporary"),
    [
        (ErrorCode.UPSTREAM_THROTTLED, True),
        (ErrorCode.UPSTREAM_UNAVAILABLE, True),
        (ErrorCode.UPSTREAM_TIMEOUT, True),
        (ErrorCode.UPSTREAM_REJECTED, False),
        (ErrorCode.UPSTREAM_INVALID, False),
    ],
)
def test_only_temporary_service_failures_are_rerunnable(
    reported: ErrorCode, temporary: bool
) -> None:
    """归因依据的故障码与产品对外给出的一致。"""
    code = failure({"code": reported, "message": "x"}).code
    assert (code in SERVICE_FAILURE_CODES) is temporary
