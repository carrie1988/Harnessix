"""工具调用被拒绝的公开合同：字段固定，不接受多余或无效的内容。"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest
from pydantic import ValidationError

from harnessix.protocol.contracts import (
    AGENT_PROTOCOL_VERSION,
    PublicEvent,
    PublicToolCallRejectionContent,
)


def rejection_wire() -> dict[str, object]:
    return {
        "kind": "tool_call_rejection",
        "callId": str(uuid4()),
        "modelStep": 1,
        "reason": "unregistered_tool",
    }


def test_v2_schema_exposes_only_the_four_public_rejection_fields() -> None:
    assert AGENT_PROTOCOL_VERSION == "2.0"
    schema = PublicToolCallRejectionContent.model_json_schema(by_alias=True)
    assert set(schema["properties"]) == {"kind", "callId", "modelStep", "reason"}
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == {"callId", "modelStep"}
    assert schema["properties"]["kind"]["const"] == "tool_call_rejection"
    assert schema["properties"]["callId"]["format"] == "uuid"
    assert schema["properties"]["modelStep"]["type"] == "integer"
    assert schema["properties"]["modelStep"]["minimum"] == 1
    assert schema["properties"]["modelStep"]["maximum"] == 1000
    assert schema["properties"]["reason"]["enum"] == ["unregistered_tool", "invalid_arguments_json"]
    assert schema["properties"]["reason"]["default"] == "unregistered_tool"
    event_schema = PublicEvent.model_json_schema(by_alias=True)
    assert event_schema["properties"]["specVersion"]["const"] == (
        "harnessix.agent-protocol-event/v2"
    )
    item_schema = event_schema["$defs"]["PublicItem"]["properties"]["content"]
    assert item_schema["discriminator"]["mapping"]["tool_call_rejection"] == (
        "#/$defs/PublicToolCallRejectionContent"
    )
    assert event_schema["$defs"]["PublicToolCallRejectionContent"] == schema


@pytest.mark.parametrize(
    "field",
    [
        "providerCallId",
        "provider_call_id",
        "name",
        "args",
        "chars",
        "Contract",
        "contract",
        "tool",
        "arguments",
        "requiresApproval",
        "toolVersion",
        "effectClass",
    ],
)
def test_public_rejection_rejects_private_or_executable_extra_fields(field: str) -> None:
    with pytest.raises(ValidationError) as caught:
        PublicToolCallRejectionContent.model_validate_json(
            json.dumps({**rejection_wire(), field: "private-value"})
        )
    assert caught.value.errors()[0]["type"] == "extra_forbidden"


@pytest.mark.parametrize("model_step", [0, -1, 1001, True, 1.0, "1", None])
def test_public_rejection_requires_a_strict_bounded_model_step(model_step: object) -> None:
    with pytest.raises(ValidationError):
        PublicToolCallRejectionContent.model_validate_json(
            json.dumps({**rejection_wire(), "modelStep": model_step})
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [("callId", "provider-id"), ("kind", "tool_call"), ("reason", "unknown_tool")],
)
def test_public_rejection_validates_uuid_and_fixed_literals(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        PublicToolCallRejectionContent.model_validate_json(
            json.dumps({**rejection_wire(), field: value})
        )
