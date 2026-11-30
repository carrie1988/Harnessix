import json
from pathlib import Path
from uuid import uuid4

import pytest
from harnessix_evals.compaction_contracts import (
    CompactionSemanticEvalCase,
    CompactionSemanticEvalReport,
)
from harnessix_evals.costs import CostReport, CostReportV2, CostReportV3
from harnessix_evals.pricing import PriceSnapshot
from pydantic import TypeAdapter, ValidationError

from harnessix.context import (
    ContextBuildInput,
    ContextConsistencySnapshot,
    ContextEngine,
    ContextFragment,
    ContextInspection,
    ContextInspectionV2,
    ContextInspectionV3,
    ContextLimits,
    ContextPrepared,
    ContextSourceDocument,
    ContextSourceObservation,
    ContextSourceSnapshot,
)
from harnessix.context.compaction_contracts import (
    CompactionAnchor,
    CompactionPlan,
    CompactionPolicy,
    CompactionSummary,
)
from harnessix.context.compaction_runtime_contracts import CompactionRuntimeConfig
from harnessix.context.tool_result_contracts import (
    ModelHistoryInspection,
    ModelHistoryInspectionV2,
    ToolResultViewDecision,
    ToolResultViewPolicy,
)
from harnessix.models.config import AnthropicConfig, OpenAIChatConfig
from harnessix.models.contracts import ProviderEvent
from harnessix.smoke.contracts import SmokeConfig, SmokeReport
from harnessix.thread.models import (
    AgentEvent,
    CompactionWindow,
    EventDraft,
    Thread,
    ThreadArchiveRecord,
    TurnStarted,
)


def test_generated_schemas_match_code() -> None:
    root = Path(__file__).parents[2] / "spec"
    expected = {
        "compaction-anchor-v1.schema.json": CompactionAnchor.model_json_schema(),
        "compaction-plan-v1.schema.json": CompactionPlan.model_json_schema(),
        "compaction-policy-v1.schema.json": CompactionPolicy.model_json_schema(),
        "compaction-runtime-v1.schema.json": CompactionRuntimeConfig.model_json_schema(),
        "compaction-summary-v1.schema.json": CompactionSummary.model_json_schema(),
        "model-history-inspection-v1.schema.json": ModelHistoryInspection.model_json_schema(),
        "model-history-inspection-v2.schema.json": ModelHistoryInspectionV2.model_json_schema(),
        "compaction-window-v1.schema.json": CompactionWindow.model_json_schema(),
        "thread-archive-v1.schema.json": ThreadArchiveRecord.model_json_schema(),
        "tool-result-view-decision-v1.schema.json": ToolResultViewDecision.model_json_schema(),
        "tool-result-view-policy-v1.schema.json": ToolResultViewPolicy.model_json_schema(),
        "agent-event-v22.schema.json": AgentEvent.model_json_schema(),
        "agent-thread-v22.schema.json": Thread.model_json_schema(),
        "context-fragment-v1.schema.json": ContextFragment.model_json_schema(),
        "context-limits-v1.schema.json": ContextLimits.model_json_schema(),
        "context-inspection-v1.schema.json": ContextInspection.model_json_schema(),
        "context-inspection-v2.schema.json": ContextInspectionV2.model_json_schema(),
        "context-inspection-v3.schema.json": ContextInspectionV3.model_json_schema(),
        "context-consistency-v1.schema.json": ContextConsistencySnapshot.model_json_schema(),
        "context-source-document-v1.schema.json": ContextSourceDocument.model_json_schema(),
        "context-source-observation-v1.schema.json": ContextSourceObservation.model_json_schema(),
        "context-source-snapshot-v1.schema.json": ContextSourceSnapshot.model_json_schema(),
        "provider-event-v4.schema.json": TypeAdapter(ProviderEvent).json_schema(),
        "openai-chat-config-v1.schema.json": OpenAIChatConfig.model_json_schema(),
        "anthropic-config-v1.schema.json": AnthropicConfig.model_json_schema(),
        "price-snapshot-v1.schema.json": PriceSnapshot.model_json_schema(),
        "cost-report-v1.schema.json": CostReport.model_json_schema(),
        "cost-report-v2.schema.json": CostReportV2.model_json_schema(),
        "cost-report-v3.schema.json": CostReportV3.model_json_schema(),
        "compaction-semantic-eval-case-v1.schema.json": (
            CompactionSemanticEvalCase.model_json_schema()
        ),
        "compaction-semantic-eval-report-v1.schema.json": (
            CompactionSemanticEvalReport.model_json_schema()
        ),
        "model-smoke-config-v1.schema.json": SmokeConfig.model_json_schema(),
        "model-smoke-report-v1.schema.json": SmokeReport.model_json_schema(),
    }
    for name, schema in expected.items():
        assert json.loads((root / name).read_text(encoding="utf-8")) == schema


def test_event_version_and_unknown_fields_fail_closed() -> None:
    with pytest.raises(ValidationError):
        EventDraft.model_validate(
            {
                "schema_version": 23,
                "payload": {"type": "thread_created", "workspace": "/tmp"},
            }
        )
    with pytest.raises(ValidationError):
        EventDraft.model_validate({"payload": {"type": "unknown_event", "workspace": "/tmp"}})
    with pytest.raises(ValidationError):
        EventDraft.model_validate(
            {"payload": {"type": "thread_created", "workspace": "/tmp", "secret": "canary"}}
        )


def _context_inspection_payloads() -> list[ContextPrepared]:
    """三版Context检查记录都是当前写入的形状（按有无来源快照与一致性快照选择），各构造一个。"""
    legacy = (
        ContextEngine(ContextLimits(context_window_tokens=4096, reserved_output_tokens=1024))
        .prepare(
            ContextBuildInput(
                thread_id=uuid4(),
                turn_id=uuid4(),
                model_step=1,
                workspace="/tmp",
            )
        )
        .inspection
    )
    sources = tuple(
        ContextSourceSnapshot(
            source_id=f"environment/source-{index}",
            kind="environment",
            status="empty",
            workspace_scope="0" * 64,
            source_revision=str(index) * 64,
        )
        for index in (1, 2)
    )
    with_sources = ContextInspectionV2(
        **legacy.model_dump(exclude={"spec_version"}), sources=sources[:1]
    )
    consistent = ContextInspectionV3(
        **legacy.model_dump(exclude={"spec_version"}),
        sources=sources,
        consistency=ContextConsistencySnapshot(source_count=2, workspace_scope="0" * 64),
    )
    return [ContextPrepared(inspection=item) for item in (legacy, with_sources, consistent)]


def test_current_events_are_v22_and_older_versions_are_refused() -> None:
    """事件只有当前格式v22（ADR 0200）：各项现行语义都以v22写出，声明较早版本的事件解析失败。"""
    from harnessix.thread.models import (
        ApprovalRequestContent,
        ItemStarted,
        QuestionRequestContent,
        ToolResultContent,
        TrustedActionApprovalRequestContent,
        TrustedActionEffect,
        TurnStateChanged,
        TurnStatus,
    )

    plan_id = uuid4()
    trusted_approval = TrustedActionApprovalRequestContent(
        approval_id=uuid4(),
        call_id=uuid4(),
        presentation="tool",
        plan_id=plan_id,
        plan_fingerprint="1" * 64,
        execution_fingerprint="2" * 64,
        request_fingerprint="3" * 64,
        policy_id="test.policy",
        policy_version="1",
    )
    trusted_result = ToolResultContent(
        call_id=trusted_approval.call_id,
        outcome="failed",
        action_id=plan_id,
        trusted_action=TrustedActionEffect(
            plan_id=plan_id,
            plan_fingerprint=trusted_approval.plan_fingerprint,
            state="failed",
            origin="execution",
        ),
    )
    approval = ApprovalRequestContent(
        approval_id=uuid4(), call_id=uuid4(), request_fingerprint="0" * 64
    )
    question = QuestionRequestContent(
        question_id=uuid4(), call_id=uuid4(), question="选择环境", options=("测试", "生产")
    )
    budget = {"max_steps": 1}
    payloads = [
        TurnStateChanged(status=TurnStatus.WAITING_APPROVAL),
        TurnStateChanged(status=TurnStatus.PREPARING_CONTEXT, reason="steering"),
        TurnStarted(
            request_id="retry",
            request_fingerprint="0" * 64,
            retry_of_turn_id=uuid4(),
            budget=budget,
        ),
        TurnStarted(
            request_id="deferred",
            request_fingerprint="0" * 64,
            execution_mode="deferred",
            budget=budget,
        ),
        *(
            ItemStarted(item_id=uuid4(), content=content)
            for content in (approval, question, trusted_approval, trusted_result)
        ),
        *_context_inspection_payloads(),
    ]
    for payload in payloads:
        current = EventDraft(payload=payload)
        assert current.schema_version == 22
        assert current.model_dump(mode="json")["schema_version"] == 22
        assert EventDraft.model_validate_json(current.model_dump_json()) == current
        for older in (1, 19, 21):
            with pytest.raises(ValidationError):
                EventDraft(schema_version=older, payload=payload)


@pytest.mark.parametrize(
    "content",
    [
        {"kind": "context_compaction", "source_item_ids": [str(uuid4())], "summary": "s"},
        {"kind": "process_action_state", "call_id": str(uuid4())},
        {"kind": "patch_approval_request", "approval_id": str(uuid4())},
        {"kind": "patch_batch_approval_request", "approval_id": str(uuid4())},
        {"kind": "process_approval_request", "approval_id": str(uuid4())},
        {"kind": "tool_result", "call_id": str(uuid4()), "outcome": "succeeded", "patch": {}},
        {"kind": "tool_result", "call_id": str(uuid4()), "outcome": "succeeded", "process": {}},
    ],
)
def test_contents_of_removed_features_are_refused(content: dict[str, object]) -> None:
    """已删除功能的Item内容只由较早版本写入（ADR 0200），当前事件里出现即解析失败。"""
    with pytest.raises(ValidationError):
        EventDraft.model_validate(
            {
                "turn_id": str(uuid4()),
                "payload": {"type": "item_started", "item_id": str(uuid4()), "content": content},
            }
        )


def test_kept_historical_types_cannot_be_constructed() -> None:
    """为artifacts尚未删除的读取分支保留的历史类型一律拒绝构造，当前事件不可能携带它们。"""
    from harnessix.thread.models import (
        PatchBatchApprovalRequestContent,
        ProcessApprovalRequestContent,
        ToolResultContent,
    )

    for model in (PatchBatchApprovalRequestContent, ProcessApprovalRequestContent):
        with pytest.raises(ValueError, match="较早版本"):
            model.model_construct().refuse_historical()
    with pytest.raises(ValidationError):
        ToolResultContent.model_validate(
            {"call_id": str(uuid4()), "outcome": "succeeded", "patch_batch": {}}
        )


def test_historical_schemas_are_frozen() -> None:
    import hashlib

    root = Path(__file__).parents[2] / "spec"
    expected = {
        "provider-event-v1.schema.json": (
            "50f9652a58b75137240b8fd8d955d077947cd02a989b79dc94939c1b09905537"
        ),
        "provider-event-v2.schema.json": (
            "278d5032650328c24e0939011864e8928cddce5c0106b81bae1554bc9c9f0eb5"
        ),
        "provider-event-v3.schema.json": (
            "af529e302e99bd793737262054235fd5f3c9352fbdbef2f9d138220361bfd0d5"
        ),
        "context-fragment-v1.schema.json": (
            "7be23065910b021658379b6273e96bf8c31fca9ac630dc49745823ba42a7e48c"
        ),
        "context-limits-v1.schema.json": (
            "e5723af0c49ce8673477e074602e1018edbe8a78f7b584f2855df7d8808758da"
        ),
        "context-inspection-v1.schema.json": (
            "a89b5c2f8b99b0975c7339e08ea0d43dfeedfb218de7304cf3f8874f281fdf97"
        ),
        "context-inspection-v2.schema.json": (
            "d45ebeca167d458d0a932fe5512f10886d4dd1e1ededc803ad3337114c72dac1"
        ),
        "model-history-inspection-v1.schema.json": (
            "86c210a0e49e77a2fb45e5db1b1d9c8f8392e217115034db33f0a54c40a8852a"
        ),
        "cost-report-v1.schema.json": (
            "ad97a70268a9bc3df23274c6591c8e45af3ac26f3ade3838e0308802f828963e"
        ),
        "cost-report-v2.schema.json": (
            "17d97a6290f3bd4ea8af706d435637ac4c43ae29d122cd7e12fbf7c67c01d694"
        ),
    }
    for name, digest in expected.items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
