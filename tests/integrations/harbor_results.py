"""Harnessix写入Harbor结果的协议摘要，以及从Harbor结果得到运行报告。"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from evalkit.contracts import EvalRunReport
from evalkit.grading import build_report
from evalkit.harbor import HarborRewardGrader, import_harbor_job

from integrations.harnessix_eval.harbor_parser import HarnessixResultParser
from tests.evalkit.builders import HARBOR_REWARD, harbor_plan

PARSERS = {"harnessix": HarnessixResultParser()}
DONE = datetime(2026, 11, 5, 11, 0, tzinfo=UTC)


def native(reason: str = "completed", category: str | None = None, **extra: Any):
    def build(trial_id: str) -> dict[str, Any]:
        return {
            "harnessix": {
                "trial_id": trial_id,
                "thread_id": str(uuid4()),
                "turn_id": str(uuid4()),
                "protocol_reason": reason,
                "turn_status": "completed" if reason == "completed" else "failed",
                "native_failure_category": category,
                "protocol_evidence_complete": True,
                "observed_input_tokens": 200,
                "observed_output_tokens": 40,
                **extra,
            }
        }

    return build


def harbor_report(job: Path, tasks: int) -> EvalRunReport:
    plan = harbor_plan(tasks, system="harnessix")
    trials = import_harbor_job(job, plan, "A", PARSERS, job.parent)
    return build_report(plan, trials, (HarborRewardGrader(HARBOR_REWARD),), job.parent, DONE)
