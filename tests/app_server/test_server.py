"""一个连接从握手到执行请求的行为，服务与数据库都是真实的。"""

import asyncio
import base64
from urllib.parse import quote
from uuid import uuid4

import pytest
from agentweft.testing.models import call_tool

from harnessix.app_server import service as service_module
from harnessix.app_server.server import ConnectionState
from harnessix.domain.errors import KernelError
from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    EventsNextParams,
    PublicApprovalDecision,
    PublicItemDelta,
    QuestionRespondParams,
    ThreadCreateParams,
)
from harnessix.sdk.agent_client import AgentClient, AgentSDKError, InProcessAgentTransport
from tests.app_server.wire import INITIALIZED, error_code, exchange, handshake, make_ready, request
from tests.helpers import wait_for_turn_status
from tests.product_ui.driving import SlowModel

SECRET = 'sk-登记"密钥/0001'


async def test_handshake_enforces_state_version_and_params(product) -> None:
    server = product.server()
    assert error_code(await exchange(server, request("thread/list", {}))) == "not_initialized"
    assert error_code(await exchange(server, handshake(unknown=True))) == "invalid_params"
    assert server.state is ConnectionState.NEW

    accepted = (await exchange(server, handshake()))["result"]
    assert accepted["protocolVersion"] == "2.0"
    assert not accepted["capabilities"]["itemDeltas"]
    assert server.state is ConnectionState.INITIALIZED_PENDING_ACK
    assert await server.process_frame(INITIALIZED) == ()
    assert server.state is ConnectionState.READY
    assert error_code(await exchange(server, handshake())) == "already_initialized"
    assert error_code(await exchange(server, request("no/such", {}))) == "method_not_found"


async def test_sdk_serializes_concurrent_initialize_calls(product) -> None:
    client = AgentClient(product.transport())
    first, second = await asyncio.gather(client.initialize(), client.initialize())
    assert first is second
    await client.close()


async def test_a_closed_connection_answers_that_it_is_closing(product) -> None:
    server = product.server()
    await make_ready(server)
    await server.close()
    assert server.state is ConnectionState.CLOSED
    assert error_code(await exchange(server, request("thread/list", {}))) == "server_closing"


async def test_internal_validation_failure_is_not_reported_as_invalid_params(
    product, monkeypatch
) -> None:
    """服务端自己构造的无效对象是内部错误，不能让客户端以为参数有问题。"""
    server = product.server()

    async def broken(*_: object, **__: object) -> None:
        ThreadCreateParams(request_id="", workspace="/")

    monkeypatch.setattr(server.service, "create_thread", broken)
    async with AgentClient(InProcessAgentTransport(server)) as client:
        with pytest.raises(AgentSDKError) as error:
            await client.create_thread(str(product.workspace), request_id="create")
    assert error.value.code == "internal_error"


async def test_a_command_repeated_on_a_new_connection_is_not_executed_again(product, model) -> None:
    model.steps = ["完成"]
    client_id = uuid4()
    async with product.connected(client_instance_id=client_id) as first:
        thread = await first.create_thread(str(product.workspace), request_id="create")
        accepted = await first.start_turn(thread.thread_id, "做一件事", request_id="turn")
        await wait_for_turn_status(first, thread.thread_id, "completed")
    async with product.connected(client_instance_id=client_id) as second:
        same = await second.create_thread(str(product.workspace), request_id="create")
        assert same.thread_id == thread.thread_id
        repeated = await second.start_turn(thread.thread_id, "做一件事", request_id="turn")
        assert (repeated.turn_id, repeated.status) == (accepted.turn_id, "completed")
        with pytest.raises(AgentSDKError) as conflict:
            await second.start_turn(thread.thread_id, "做另一件事", request_id="turn")
        assert conflict.value.code == "idempotency_conflict"
        current = await second.get_thread(thread.thread_id)
        replay = await second.replay_events(thread.thread_id, limit=100)
        assert replay.scanned_through == current.cursor == replay.events[-1].cursor
    assert len(model.requests) == 1


async def test_a_turn_accepted_just_before_a_crash_is_executed_after_restart(launch, model) -> None:
    """登记之后、提交之前进程退出，重新启动后仍会执行，重发请求也只得到同一轮。"""
    model.steps = ["恢复后完成"]
    client_id = uuid4()
    async with launch() as product:
        engine = product.service.engine

        async def crash(_turn) -> None:
            raise KernelError("crashed", "模拟进程退出")

        engine.submit = crash
        async with product.connected(client_instance_id=client_id) as client:
            thread = await client.create_thread(str(product.workspace), request_id="create")
            with pytest.raises(AgentSDKError):
                await client.start_turn(thread.thread_id, "做一件事", request_id="turn")
    assert model.requests == []
    async with launch() as product, product.connected(client_instance_id=client_id) as client:
        repeated = await client.start_turn(thread.thread_id, "做一件事", request_id="turn")
        current = await wait_for_turn_status(client, thread.thread_id, "completed")
        assert current.latest_turn.turn_id == repeated.turn_id
    assert len(model.requests) == 1


async def test_thread_list_filters_before_pagination(product) -> None:
    async with product.connected() as client:
        workspace = str(product.workspace)
        threads = [await client.create_thread(workspace, request_id=str(n)) for n in range(3)]
        await client.archive_thread(threads[0].thread_id, request_id="archive")
        first = await client.list_threads(archived=False, limit=1)
        second = await client.list_threads(archived=False, limit=1, cursor=first.next_cursor)
        archived = await client.list_threads(archived=True, limit=1)
        with pytest.raises(AgentSDKError) as invalid:
            await client.list_threads(cursor="不是游标")
    listed = {item.thread_id for page in (first, second) for item in page.threads}
    assert listed == {thread.thread_id for thread in threads[1:]}
    assert second.next_cursor is None
    assert [item.thread_id for item in archived.threads] == [threads[0].thread_id]
    assert archived.next_cursor is None
    assert invalid.value.code == "invalid_cursor"


async def test_a_thread_belongs_to_the_workspace_of_the_server(product, tmp_path) -> None:
    async with product.connected() as client:
        with pytest.raises(AgentSDKError) as refused:
            await client.create_thread(str(tmp_path), request_id="create")
    assert refused.value.code == "workspace_not_configured"


async def test_approval_only_accepts_a_person(product, model) -> None:
    """客户端不能冒用系统身份；拒绝之后审批仍在等待。"""
    path = product.workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="内容"), "写好了"]
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        turn = await client.start_turn(thread.thread_id, "写文件", request_id="turn")
        await wait_for_turn_status(client, thread.thread_id, "waiting_approval")
        asked = await _asked(client, thread.thread_id)

        def answer(actor: str, **changes: object) -> ApprovalRespondParams:
            values = {
                "request_id": uuid4().hex,
                "thread_id": thread.thread_id,
                "turn_id": turn.turn_id,
                "approval_id": asked.approval_id,
                "fingerprint": asked.request_fingerprint,
                "decision": PublicApprovalDecision(outcome="approved", actor=actor),
            }
            return ApprovalRespondParams(**(values | changes))

        for params, code in (
            (answer("harnessix:sandbox-policy"), "invalid_params"),
            (answer("user", fingerprint="0" * 64), "approval_mismatch"),
            (answer("user", approval_id=uuid4()), "approval_not_found"),
        ):
            with pytest.raises(AgentSDKError) as refused:
                await client.respond_approval(params)
            assert refused.value.code == code
        assert not path.exists()
        current = await client.get_thread(thread.thread_id)
        assert current.latest_turn.status == "waiting_approval"
        # 只保留带冒号的前缀；评测适配器使用的“harnessix-harbor:”照常接受。
        await client.respond_approval(answer("harnessix-harbor:auto"))
        await wait_for_turn_status(client, thread.thread_id, "completed")
    assert path.read_text(encoding="utf-8") == "内容"


async def test_questions_are_not_enabled(product) -> None:
    async with product.connected() as client:
        params = QuestionRespondParams(
            request_id="answer",
            thread_id=uuid4(),
            turn_id=uuid4(),
            question_id=uuid4(),
            answer="好",
        )
        with pytest.raises(AgentSDKError) as refused:
            await client.respond_question(params)
    assert refused.value.code == "question_not_enabled"


async def test_long_poll_is_woken_by_new_events(product, model, monkeypatch) -> None:
    """有新事件时立即返回，不依赖定时重读。"""
    monkeypatch.setattr(service_module, "_RECHECK_S", 3600.0)
    model.steps = [call_tool("write_file", file_path="a.txt", content="内容")]
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        waiting = asyncio.create_task(
            client.next_events(thread.thread_id, after_cursor=thread.cursor, wait_ms=30_000)
        )
        await asyncio.sleep(0.1)
        assert not waiting.done()
        turn = await client.start_turn(thread.thread_id, "写文件", request_id="turn")
        page = await asyncio.wait_for(waiting, 5)
        cursor, seen = page.replay.scanned_through, list(page.replay.events)
        async with asyncio.timeout(5):
            while getattr(seen[-1].data, "status", None) != "waiting_approval":
                page = await client.next_events(
                    thread.thread_id, after_cursor=cursor, wait_ms=30_000
                )
                cursor = page.replay.scanned_through
                seen.extend(page.replay.events)
        assert not page.timed_out
        await client.cancel_turn(thread.thread_id, turn.turn_id, request_id="cancel")


async def test_long_poll_times_out_and_closing_ends_it(product) -> None:
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        nothing = await client.next_events(thread.thread_id, after_cursor=thread.cursor, wait_ms=0)
        assert nothing.timed_out and nothing.replay.events == ()
        waiting = asyncio.create_task(
            client.next_events(thread.thread_id, after_cursor=thread.cursor, wait_ms=30_000)
        )
        await asyncio.sleep(0.1)
        await client.transport.server.service.close()
        assert (await asyncio.wait_for(waiting, 2)).timed_out


async def test_live_deltas_report_what_was_dropped(product) -> None:
    async with product.connected() as client:
        assert client.initialized.capabilities.item_deltas
        thread = await client.create_thread(str(product.workspace), request_id="create")
        for delta in _deltas(thread.thread_id, 1002):
            product.service.desk.show(delta)
        pages = [
            await client.next_events(
                thread.thread_id, after_cursor=thread.cursor, wait_ms=0, limit=10
            )
            for _ in range(2)
        ]
    assert [page.live_gap for page in pages] == [True, False]
    assert all(page.live_has_more for page in pages)
    sequences = [delta.stream_sequence for page in pages for delta in page.deltas]
    assert sequences == list(range(3, 23))


async def test_live_deltas_are_only_sent_to_clients_that_asked(product) -> None:
    server = product.server()
    await make_ready(server)
    async with product.connected() as other:
        thread = await other.create_thread(str(product.workspace), request_id="create")
        for delta in _deltas(thread.thread_id, 1):
            product.service.desk.show(delta)
        params = EventsNextParams(
            thread_id=thread.thread_id, after_cursor=thread.cursor, wait_ms=0
        ).model_dump(mode="json", by_alias=True)
        result = (await exchange(server, request("events/next", params)))["result"]
        assert (result["deltas"], result["timedOut"]) == ([], True)
        received = await other.next_events(thread.thread_id, after_cursor=thread.cursor, wait_ms=0)
    assert [delta.delta for delta in received.deltas] == ["1"]


@pytest.mark.parametrize(
    "encoded",
    [SECRET, base64.b64encode(SECRET.encode()).decode(), quote(SECRET, safe="")],
    ids=["raw", "base64", "percent"],
)
@pytest.mark.parametrize("place", ["id", "method", "value", "key", "list"])
async def test_input_containing_a_secret_is_refused_before_anything_else(
    product, encoded, place
) -> None:
    server = product.server(secrets=(SECRET,))
    params: dict[str, object] = {
        "value": {"unknown": encoded},
        "key": {"unknown": {encoded: "safe"}},
        "list": {"unknown": ["safe", encoded]},
    }.get(place, {})
    method = encoded if place == "method" else "thread/list"
    frame = request(method, params, request_id=encoded if place == "id" else 17)
    (raw,) = await server.process_frame(frame)
    assert b"public_input_secret_leak" in raw and encoded.encode() not in raw
    assert (b'"id":null' if place == "id" else b'"id":17') in raw
    assert server.state is ConnectionState.NEW


async def test_a_response_containing_a_secret_is_not_sent(product, model) -> None:
    """换了密钥之后，旧记录里可能有新密钥；这样的记录不公开，也不修改。"""
    model.steps = ["回复中有 token-12345678"]
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        await client.start_turn(thread.thread_id, "你好", request_id="turn")
        await wait_for_turn_status(client, thread.thread_id, "completed")
        server = product.server(secrets=("token-12345678",))
        await make_ready(server)
        params = {"threadId": str(thread.thread_id)}
        (raw,) = await server.process_frame(request("events/replay", params))
        assert b"public_output_secret_leak" in raw and b"token-12345678" not in raw
        kept = await client.replay_events(thread.thread_id, limit=100)
    assert "token-12345678" in kept.model_dump_json()


async def test_a_failure_does_not_reveal_its_original_text(product, monkeypatch) -> None:
    server = product.server(secrets=(SECRET,))
    await make_ready(server)
    for error, code in (
        (KernelError("some_error", f"路径 {SECRET}"), "public_output_secret_leak"),
        (KernelError("some_error", "可以公开"), "some_error"),
        (RuntimeError("内部细节"), "internal_error"),
    ):

        async def broken(*_: object, error: Exception = error) -> None:
            raise error

        monkeypatch.setattr(server, "_execute", broken)
        (raw,) = await server.process_frame(request("thread/list", {}))
        assert code.encode() in raw
        assert "内部细节".encode() not in raw and SECRET.encode() not in raw


async def test_a_response_over_the_negotiated_size_asks_for_a_smaller_page(product, model) -> None:
    model.steps = ["长" * 5000]
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        await client.start_turn(thread.thread_id, "你好", request_id="turn")
        await wait_for_turn_status(client, thread.thread_id, "completed")
    server = product.server()
    await make_ready(server, limits={"maxMessageBytes": 4096})
    params = {"threadId": str(thread.thread_id), "limit": 256}
    assert error_code(await exchange(server, request("events/replay", params))) == (
        "response_too_large"
    )
    one = await exchange(server, request("events/replay", {**params, "limit": 1}))
    assert len(one["result"]["events"]) == 1


async def test_closing_the_product_cancels_a_running_turn(launch, model) -> None:
    model.steps = ["来不及说完"]
    async with launch(model=SlowModel(model, 30)) as product:
        async with product.connected() as client:
            thread = await client.create_thread(str(product.workspace), request_id="create")
            await client.start_turn(thread.thread_id, "慢请求", request_id="turn")
            await wait_for_turn_status(client, thread.thread_id, "calling_model")
    async with launch() as product, product.connected() as client:
        current = await client.get_thread(thread.thread_id)
    assert current.latest_turn.status == "cancelled"


async def _asked(client: AgentClient, thread_id) -> object:
    """取出等待决定的审批。"""
    events = (await client.replay_events(thread_id, limit=100)).events
    return next(
        event.data.item.content
        for event in events
        if event.data.type == "item_started" and event.data.item.content.kind == "approval_request"
    )


def _deltas(thread_id, count: int) -> list[PublicItemDelta]:
    """生成一串预览片段，内容为序号。"""
    first = PublicItemDelta(
        thread_id=thread_id,
        turn_id=uuid4(),
        item_id=uuid4(),
        model_step=1,
        stream_sequence=1,
        delta="1",
    )
    return [
        first.model_copy(update={"stream_sequence": n, "delta": str(n)})
        for n in range(1, count + 1)
    ]
