from __future__ import annotations

import json
from pathlib import Path

from harnessix_evals.campaign_execution_contracts import CodingEvalCampaignExecutionState


def test_campaign_execution_state_schema_is_frozen() -> None:
    expected = json.loads(
        Path("spec/coding-eval-campaign-execution-state-v1.schema.json").read_text(encoding="utf-8")
    )
    assert expected == CodingEvalCampaignExecutionState.model_json_schema()
