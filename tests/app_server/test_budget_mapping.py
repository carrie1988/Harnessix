"""客户端给出的限额原样保存，并在这一轮执行时生效。"""

from uuid import uuid4

import pytest
from agentweft.contracts import AgentWeftError, ErrorCode, Phase

from harnessix.app_server.service import _limits
from harnessix.coding.contracts import Limits
from harnessix.protocol.contracts import PublicBudget
from harnessix.sdk.agent_client import AgentSDKError
from tests.app_server.wire import exchange, make_ready, request
from tests.helpers import wait_for_turn_status

BUDGET = PublicBudget(
    max_steps=8,
    max_tokens=32_000,
    timeout_seconds=120.0,
    max_output_chars=32_000,
    max_tool_calls_per_step=1,
)


@pytest.mark.parametrize(
    "values",
    [
        (1, 1, 0.5, 1, 1),
        (8, 32_000, 120.0, 32_000, 1),
        (1000, 1_000_000, 86_400.0, 1_000_000, 128),
    ],
)
def test_every_field_is_carried_over(values: tuple) -> None:
    public = PublicBudget(**dict(zip(PublicBudget.model_fields, values, strict=True)))
    assert {*public.model_dump()} == {
        "maxSteps",
        "maxTokens",
        "timeoutSeconds",
        "maxOutputChars",
        "maxToolCallsPerStep",
    }
    assert _limits(public).model_dump() == public.model_dump(by_alias=False)


def test_the_default_is_used_when_no_budget_is_given() -> None:
    assert _limits(None) == Limits()


async def test_the_budget_is_stored_and_part_of_the_request_identity(launch, model) -> None:
    model.steps = ["完成"]
    client_id = uuid4()
    async with launch() as product, product.connected(client_instance_id=client_id) as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        started = await client.start_turn(
            thread.thread_id, "检查限额", request_id="turn", budget=BUDGET
        )
        assert started.budget == BUDGET
        await wait_for_turn_status(client, thread.thread_id, "completed")
    async with launch() as product, product.connected(client_instance_id=client_id) as client:
        assert (await client.get_thread(thread.thread_id)).latest_turn.budget == BUDGET
        changed = BUDGET.model_copy(update={"max_tokens": 32_001})
        with pytest.raises(AgentSDKError) as conflict:
            await client.start_turn(thread.thread_id, "检查限额", request_id="turn", budget=changed)
    assert conflict.value.code == "idempotency_conflict"
    assert len(model.requests) == 1


async def test_a_retry_has_its_own_budget_and_keeps_the_source_turn(product, model) -> None:
    refused = AgentWeftError(ErrorCode.UPSTREAM_REJECTED, "密钥无效", phase=Phase.UPSTREAM)
    model.steps = [refused, "重试完成"]
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        source = await client.start_turn(thread.thread_id, "会失败", request_id="source")
        await wait_for_turn_status(client, thread.thread_id, "failed")
        retried = [
            await client.retry_turn(
                thread.thread_id, source.turn_id, request_id="retry", budget=BUDGET
            )
            for _ in range(2)
        ]
        assert retried[0].turn_id == retried[1].turn_id != source.turn_id
        done = await wait_for_turn_status(client, thread.thread_id, "completed")
    assert done.latest_turn.budget == BUDGET
    assert done.latest_turn.retry_of_turn_id == source.turn_id
    assert len(model.requests) == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("maxSteps", 0),
        ("maxTokens", True),
        ("timeoutSeconds", 0),
        ("maxOutputChars", 1_000_001),
        ("maxToolCallsPerStep", 129),
    ],
)
async def test_an_invalid_budget_is_refused_before_the_turn_starts(
    product, model, field, value
) -> None:
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        server = product.server()
        await make_ready(server)
        params = {
            "requestId": "turn",
            "threadId": str(thread.thread_id),
            "prompt": "不能执行",
            "budget": BUDGET.model_dump(mode="json") | {field: value},
        }
        error = (await exchange(server, request("turn/start", params)))["error"]["data"]
        assert (error["code"], error["path"]) == ("invalid_params", ["budget", field])
        assert (await client.get_thread(thread.thread_id)).latest_turn is None
    assert model.requests == []
