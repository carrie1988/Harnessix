"""公开失败策略来源与阶段选择；已登记码不等于任意JSON的公开资格。"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from harnessix.domain.models import EffectClass, RiskLevel
from harnessix.execution.contracts import canonical_digest
from harnessix.trusted_actions.contracts import ActionExecutionOutcome, build_trusted_tool_binding
from harnessix.trusted_actions.public_outcomes import normalize_failure_outcome
from tests.trusted_actions.test_public_error_leakage import _payload
from tests.trusted_actions.test_router import (
    FakeExecutor,
    FileInput,
    context,
    definition,
    invocation,
    router,
)


@pytest.mark.parametrize(
    "source,source_id,tool,executor,stage,code,accepted",
    [
        (
            "builtin",
            "harnessix.product",
            "apply_patch_batch",
            "product.workspace-patch",
            "execute",
            "delivery_not_applied",
            True,
        ),
        (
            "builtin",
            "harnessix.product",
            "apply_patch_batch",
            "product.workspace-patch",
            "reconcile",
            "delivery_partial_effect",
            True,
        ),
        (
            "builtin",
            "harnessix.product",
            "apply_patch_batch",
            "product.workspace-patch",
            "execute",
            "delivery_partial_effect",
            False,
        ),
        (
            "builtin",
            "custom",
            "apply_patch_batch",
            "product.workspace-patch",
            "execute",
            "delivery_not_applied",
            False,
        ),
        (
            "builtin",
            "harnessix.product",
            "apply_patch_batch",
            "custom.patch",
            "execute",
            "delivery_not_applied",
            False,
        ),
        (
            "mcp",
            "bounded-server",
            "mcp.test",
            "mcp." + "a" * 32,
            "execute",
            "mcp_result_invalid",
            True,
        ),
        (
            "mcp",
            "bounded-server",
            "mcp.test",
            "mcp." + "a" * 32,
            "execute",
            "mcp_result_secret_canary",
            False,
        ),
        (
            "mcp",
            "bounded-server",
            "mcp.test",
            "mcp." + "a" * 32,
            "reconcile",
            "mcp_result_invalid",
            False,
        ),
        ("mcp", "bounded-server", "mcp.test", "mcp.bad", "execute", "mcp_result_invalid", False),
        (
            "builtin",
            "bounded-server",
            "mcp.test",
            "mcp." + "a" * 32,
            "execute",
            "mcp_result_invalid",
            False,
        ),
        (
            "skill",
            "bounded-catalog",
            "skill.load",
            "skill.load",
            "execute",
            "skill_content_changed",
            True,
        ),
        (
            "skill",
            "bounded-catalog",
            "skill.read_resource",
            "skill.read_resource",
            "execute",
            "skill_resource_not_found",
            True,
        ),
        (
            "skill",
            "bounded-catalog",
            "skill.load",
            "skill.load",
            "execute",
            "secret_redaction_failed",
            True,
        ),
        (
            "skill",
            "bounded-catalog",
            "skill.load",
            "custom.skill",
            "execute",
            "skill_content_changed",
            False,
        ),
        (
            "skill",
            "bounded-catalog",
            "skill.load",
            "skill.load",
            "reconcile",
            "skill_content_changed",
            False,
        ),
    ],
)
def test_source_and_stage_contract_selects_finite_code_but_never_generic_body(
    tmp_path: Path, source, source_id, tool, executor, stage, code, accepted
):
    root = tmp_path / "workspace"
    root.mkdir()
    binding = build_trusted_tool_binding(
        source=source,
        source_id=source_id,
        tool=tool,
        tool_version="1",
        tool_fingerprint=canonical_digest(tool),
        input_schema_sha256=canonical_digest(FileInput.model_json_schema()),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        recovery_mode="none",
        executor_id=executor,
    )
    actions, plans, audit = router(
        root, definition(binding, FakeExecutor(ActionExecutionOutcome(kind="succeeded")))
    )
    try:
        route = actions.plan(invocation(binding), context(root))
        external_id = uuid4()
        raw = ActionExecutionOutcome(
            kind="failed",
            error_code=code,
            output={"diagnostic": _payload()},
            artifact_sha256="b" * 64,
            external_action_id=external_id,
        )
        safe = normalize_failure_outcome(route.plan, raw, stage=stage)
        assert safe.error_code == (code if accepted else "action_failed")
        assert safe.kind == "failed" and safe.external_action_id == external_id
        assert safe.output is None and safe.artifact_sha256 is None
    finally:
        plans.close()
        audit.close()


def _mcp_error_body(*, is_error: bool = True) -> dict[str, object]:
    return {
        "spec_version": "harnessix.mcp-tool-call-output/v1",
        "content": [{"type": "text", "text": "branch main is protected"}],
        "structured_content": None,
        "is_error": is_error,
    }


@pytest.mark.parametrize(
    "kind,code,output,artifact,stage,expected_code,keeps_output",
    [
        # Server明确报错：错误结果随失败公开给模型（ADR 0127第3版）。
        ("failed", "mcp_tool_error", _mcp_error_body(), None, "execute", "mcp_tool_error", True),
        ("failed", "mcp_tool_error", _mcp_error_body(), None, None, "mcp_tool_error", True),
        # 恢复路径只有错误码：原样保留，不当作内容错误。
        ("failed", "mcp_tool_error", None, None, "execute", "mcp_tool_error", False),
        # 正文不是错误结果、带了存档摘要或不是failed：都不公开，换成内容错误码。
        (
            "failed",
            "mcp_tool_error",
            _mcp_error_body(is_error=False),
            None,
            "execute",
            "action_failure_output_invalid",
            False,
        ),
        (
            "failed",
            "mcp_tool_error",
            {"diagnostic": _payload()},
            None,
            "execute",
            "action_failure_output_invalid",
            False,
        ),
        (
            "failed",
            "mcp_tool_error",
            _mcp_error_body(),
            "b" * 64,
            "execute",
            "action_failure_output_invalid",
            False,
        ),
        (
            "unknown",
            "mcp_tool_error",
            _mcp_error_body(),
            None,
            "execute",
            "action_failure_output_invalid",
            False,
        ),
        # 其他MCP失败码仍然只带码，正文丢弃。
        (
            "failed",
            "mcp_tool_timeout",
            _mcp_error_body(),
            None,
            "execute",
            "mcp_tool_timeout",
            False,
        ),
        # 对账阶段没有登记`mcp_tool_error`：换成通用码，正文丢弃。
        ("failed", "mcp_tool_error", _mcp_error_body(), None, "reconcile", "action_failed", False),
    ],
)
def test_mcp_tool_error_keeps_only_a_valid_server_error_result(
    tmp_path: Path, kind, code, output, artifact, stage, expected_code, keeps_output
):
    root = tmp_path / "workspace"
    root.mkdir()
    binding = build_trusted_tool_binding(
        source="mcp",
        source_id="bounded-server",
        tool="mcp.test",
        tool_version="1",
        tool_fingerprint=canonical_digest("mcp.test"),
        input_schema_sha256=canonical_digest(FileInput.model_json_schema()),
        effect_class=EffectClass.READ_ONLY,
        risk_level=RiskLevel.LOW,
        recovery_mode="none",
        executor_id="mcp." + "a" * 32,
    )
    actions, plans, audit = router(
        root, definition(binding, FakeExecutor(ActionExecutionOutcome(kind="succeeded")))
    )
    try:
        route = actions.plan(invocation(binding), context(root))
        raw = ActionExecutionOutcome(
            kind=kind,
            error_code=code,
            output=output,
            artifact_sha256=artifact,
            external_action_id=uuid4(),
        )
        safe = normalize_failure_outcome(route.plan, raw, stage=stage)
        assert safe.error_code == expected_code
        assert safe.kind == kind and safe.external_action_id == raw.external_action_id
        assert safe.output == (output if keeps_output else None)
        assert safe.artifact_sha256 is None
    finally:
        plans.close()
        audit.close()
