"""模型服务：失败的分类与重试。"""

import json
from collections.abc import Callable
from uuid import uuid4

import httpx2
import pytest
from agentweft.adapters.langchain_models import LangChainModel
from agentweft.contracts import AgentWeftError, ErrorCode, ModelRequest, Phase

from harnessix.coding.chat import LiveChat
from harnessix.coding.claude_chat import ClaudeChat
from harnessix.coding.compatible_chat import CompatibleChat
from harnessix.coding.desk import Desk
from harnessix.coding.previews import Preview, current_preview
from harnessix.protocol.live_streams import generation_progress_item_id, latest_counts

type Handler = Callable[[httpx2.Request], httpx2.Response]


def _compatible(handler: Handler, **options: object) -> LiveChat:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return CompatibleChat(
        model="m", api_key="k", base_url="http://model/v1", http_async_client=client,
        max_retries=0, retry_delay_s=0.001, **options,
    )  # fmt: skip


def _claude(handler: Handler, **options: object) -> LiveChat:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return ClaudeChat(
        model="m", api_key="k", base_url="http://model", http_async_client=client,
        max_retries=0, retry_delay_s=0.001, max_tokens_to_sample=100, **options,
    )  # fmt: skip


@pytest.fixture(params=[_compatible, _claude], ids=["openai", "anthropic"])
def created(request: pytest.FixtureRequest) -> Callable[..., LiveChat]:
    return request.param


async def _failure(model: LiveChat) -> AgentWeftError:
    request = ModelRequest(
        model="m", messages=({"role": "user", "content": "hi"},), max_output_tokens=10, timeout_s=5
    )
    with pytest.raises(AgentWeftError) as caught:
        await LangChainModel(lambda _: model).complete(request)
    return caught.value


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx2.ConnectError("refused"), ErrorCode.UPSTREAM_UNAVAILABLE),
        (httpx2.ReadError("reset"), ErrorCode.UPSTREAM_UNAVAILABLE),
        (httpx2.ReadTimeout("slow"), ErrorCode.UPSTREAM_TIMEOUT),
    ],
)
async def test_connection_failures_are_retried_then_reported(
    created: Callable[..., LiveChat], error: Exception, code: ErrorCode
) -> None:
    """连接失败要重试；仍然失败时能改用备用模型，不会误报为返回格式不符。"""
    calls = 0

    def refuse(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        raise error

    failure = await _failure(created(refuse, attempts=3))
    assert (failure.code, failure.phase, calls) == (code, Phase.UPSTREAM, 3)


@pytest.mark.parametrize(
    ("status", "code", "attempts"),
    [
        (400, ErrorCode.UPSTREAM_REJECTED, 1),
        (401, ErrorCode.UPSTREAM_REJECTED, 1),
        (429, ErrorCode.UPSTREAM_THROTTLED, 3),
        (500, ErrorCode.UPSTREAM_UNAVAILABLE, 3),
    ],
)
async def test_only_temporary_statuses_are_retried(
    created: Callable[..., LiveChat], status: int, code: ErrorCode, attempts: int
) -> None:
    """服务拒绝请求时不重试，限流与服务端故障要重试。"""
    calls = 0

    def fail(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(status, json={"error": {"message": "no"}})

    failure = await _failure(created(fail, attempts=3))
    assert (failure.code, calls) == (code, attempts)


def _streamed(*events: dict[str, object]) -> httpx2.Response:
    """生成流式回复，两种接口都接受。"""
    text = "".join(f"event: {item.get('type')}\ndata: {json.dumps(item)}\n\n" for item in events)
    return httpx2.Response(200, text=text, headers={"content-type": "text/event-stream"})


def _openai_error(code: str) -> httpx2.Response:
    """在回复中途报告错误，OpenAI 格式。"""
    return _streamed({"error": {"message": "x", "type": "x", "code": code}})


def _anthropic_error(kind: str) -> httpx2.Response:
    """在回复中途报告错误，Anthropic 格式。"""
    return _streamed({"type": "error", "error": {"type": kind, "message": "x"}})


@pytest.mark.parametrize(
    ("create", "reply", "code", "attempts"),
    [
        (_compatible, _openai_error("internal_error"), ErrorCode.UPSTREAM_UNAVAILABLE, 3),
        (_compatible, _openai_error("insufficient_quota"), None, 1),
        (_claude, _anthropic_error("overloaded_error"), ErrorCode.UPSTREAM_UNAVAILABLE, 3),
        (_claude, _anthropic_error("rate_limit_error"), ErrorCode.UPSTREAM_THROTTLED, 3),
        (_claude, _anthropic_error("billing_error"), None, 1),
        (
            _compatible,
            httpx2.Response(429, json={"error": {"message": "x", "code": "insufficient_quota"}}),
            ErrorCode.UPSTREAM_THROTTLED,
            1,
        ),
    ],
    ids=["server", "quota", "overloaded", "throttled", "billing", "quota-429"],
)
async def test_errors_reported_by_the_service(
    create: Callable[..., LiveChat], reply: httpx2.Response, code: ErrorCode | None, attempts: int
) -> None:
    """服务接受请求之后也可能报错；暂时的错误要重试，仍失败时能改用备用模型，欠费不重试。"""
    calls = 0

    def answer(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(
            reply.status_code, content=reply.content, headers=dict(reply.headers)
        )

    failure = await _failure(create(answer, attempts=3))
    assert calls == attempts
    if code:
        assert (failure.code, failure.phase) == (code, Phase.UPSTREAM)


def _openai_reply(arguments: str, *, cut_off: bool) -> httpx2.Response:
    """回复一段文字与一个工具调用，OpenAI 格式。"""
    call = {"index": 0, "id": "c1", "function": {"name": "write_file", "arguments": arguments}}
    deltas = [({"content": "写文件"}, None), ({"tool_calls": [call]}, None)]
    deltas.append(({}, "length" if cut_off else "tool_calls"))
    common = {"id": "1", "object": "chat.completion.chunk", "created": 0, "model": "m"}
    return _streamed(
        *(
            common | {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            for delta, reason in deltas
        )
    )


def _anthropic_reply(arguments: str, *, cut_off: bool) -> httpx2.Response:
    """回复一段文字与一个工具调用，Anthropic 格式。"""
    message = {
        "id": "1", "type": "message", "role": "assistant", "content": [], "model": "m",
        "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }  # fmt: skip
    call = {"type": "tool_use", "id": "c1", "name": "write_file", "input": {}}
    blocks = [
        ({"type": "text", "text": ""}, {"type": "text_delta", "text": "写文件"}),
        (call, {"type": "input_json_delta", "partial_json": arguments}),
    ]
    events: list[dict[str, object]] = [{"type": "message_start", "message": message}]
    for index, (block, delta) in enumerate(blocks):
        events += [
            {"type": "content_block_start", "index": index, "content_block": block},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    reason = "max_tokens" if cut_off else "tool_use"
    stop = {"stop_reason": reason, "stop_sequence": None}
    return _streamed(
        *events,
        {"type": "message_delta", "delta": stop, "usage": {"output_tokens": 9}},
        {"type": "message_stop"},
    )


@pytest.mark.parametrize("cut_off", [False, True])
@pytest.mark.parametrize(
    ("create", "reply"), [(_compatible, _openai_reply), (_claude, _anthropic_reply)]
)
async def test_a_call_that_was_cut_off_is_not_executed(
    create: Callable[..., LiveChat], reply: Callable[..., httpx2.Response], cut_off: bool
) -> None:
    """达到输出上限时，参数往往只写了一半，执行会得到残缺的文件。"""
    arguments = '{"file_path": "/a.py", "content": "def a():' + ("" if cut_off else '"}')
    model = create(lambda _: reply(arguments, cut_off=cut_off))
    request = ModelRequest(
        model="m", messages=({"role": "user", "content": "hi"},), max_output_tokens=10, timeout_s=5
    )
    result = await LangChainModel(lambda _: model).complete(request)
    assert result.text == "写文件"
    assert len(result.tool_calls) == (0 if cut_off else 1)
    assert (result.finish_reason in {"length", "max_tokens"}) is cut_off


@pytest.mark.parametrize("enabled", [False, True])
async def test_mistaken_arguments_are_repaired_only_when_enabled(enabled: bool) -> None:
    broken = r'{"file_path": "/a.py", "content": "\d+"}'
    model = _compatible(lambda _: _openai_reply(broken, cut_off=False), repair_arguments=enabled)
    reply = await model.ainvoke("hi")
    repaired = {"file_path": "/a.py", "content": r"\d+"}
    assert [call["args"] for call in reply.tool_calls] == ([repaired] if enabled else [])
    assert len(reply.invalid_tool_calls) == (0 if enabled else 1)


@pytest.mark.parametrize("enabled", [False, True])
async def test_containers_written_as_text_are_decoded_only_when_enabled(enabled: bool) -> None:
    given = json.dumps({"file_path": '["不是数组"]', "tags": '["a"]'})
    schema = {
        "properties": {"file_path": {"type": "string"}, "tags": {"type": "array"}},
        "type": "object",
    }
    tool = {"type": "function", "function": {"name": "write_file", "parameters": schema}}
    model = _compatible(lambda _: _openai_reply(given, cut_off=False), unquote_arguments=enabled)
    (call,) = (await model.bind(tools=[tool]).ainvoke("hi")).tool_calls
    assert call["args"] == {"file_path": '["不是数组"]', "tags": ["a"] if enabled else '["a"]'}


async def test_the_preview_tells_the_user_about_a_retry() -> None:
    calls = 0

    def flaky(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(429, json={"error": {"message": "slow down"}})
        return _openai_reply('{"file_path": "/a.py"}', cut_off=False)

    desk, thread_id = Desk(), uuid4()
    preview = Preview(desk, thread_id, turn_id := uuid4(), 1, reply := uuid4())
    token = current_preview.set(preview)
    try:
        await _compatible(flaky, attempts=2).ainvoke("hi")
    finally:
        current_preview.reset(token)
        preview.close()

    shown, _, _ = desk.take(thread_id, 100)
    progress = generation_progress_item_id(turn_id, 1)
    counts = [latest_counts(item.delta) for item in shown if item.item_id == progress]
    assert (counts[0].attempt, counts[0].failure) == (2, "rate_limit")
    assert "".join(item.delta for item in shown if item.item_id == reply) == "写文件"


async def test_recovers_after_a_failure() -> None:
    """重试成功后得到正常的回复。"""
    calls = 0

    def flaky(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx2.ConnectError("refused")
        chunk = {
            "id": "1", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": {"content": "好"}, "finish_reason": "stop"}],
        }  # fmt: skip
        return _streamed(chunk)

    model = _compatible(flaky, attempts=2)
    assert (await model.ainvoke("hi")).text == "好"
    assert calls == 2
