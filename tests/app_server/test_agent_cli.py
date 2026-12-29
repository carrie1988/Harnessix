"""命令行客户端：分页、跟随一轮对话到结束，以及在终端里回答审批。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from agentweft.testing.models import call_tool

from harnessix.agent_cli import ThinAgentCLI
from harnessix.sdk.agent_client import AgentSDKError
from tests.helpers import wait_for_turn_status


class ScriptedConsole:
    def __init__(self, replies: list[str]) -> None:
        self.replies = replies
        self.output: list[tuple[str, str]] = []

    def write(self, text: str, *, end: str = "\n") -> None:
        self.output.append((text, end))

    async def prompt(self, text: str) -> str:
        self.output.append((text, ""))
        return self.replies.pop(0)


async def test_thin_cli_lists_all_pages_and_rejects_stalled_cursor() -> None:
    first_id = uuid4()
    second_id = uuid4()
    client = SimpleNamespace(
        list_threads=AsyncMock(
            side_effect=[
                SimpleNamespace(
                    threads=(SimpleNamespace(thread_id=first_id, workspace="/first"),),
                    next_cursor="next",
                ),
                SimpleNamespace(
                    threads=(SimpleNamespace(thread_id=second_id, workspace="/second"),),
                    next_cursor=None,
                ),
            ]
        )
    )
    console = ScriptedConsole([])
    await ThinAgentCLI(client, console=console).list_threads()  # type: ignore[arg-type]
    assert [text for text, _ in console.output] == [f"{first_id}\t/first", f"{second_id}\t/second"]
    assert [call.kwargs["cursor"] for call in client.list_threads.await_args_list] == [None, "next"]

    stalled = SimpleNamespace(
        list_threads=AsyncMock(
            side_effect=[
                SimpleNamespace(threads=(), next_cursor="same"),
                SimpleNamespace(threads=(), next_cursor="same"),
            ]
        )
    )
    with pytest.raises(AgentSDKError) as error:
        await ThinAgentCLI(stalled).list_threads()  # type: ignore[arg-type]
    assert error.value.code == "pagination_stalled"


async def test_thin_cli_uses_negotiated_event_page_limit() -> None:
    client = SimpleNamespace(
        initialized=SimpleNamespace(limits=SimpleNamespace(max_replay_events=4)),
        replay_events=AsyncMock(
            return_value=SimpleNamespace(events=(), scanned_through=3, has_more=False)
        ),
    )

    cursor = await ThinAgentCLI(client)._load_replay(uuid4(), display_after=0)  # type: ignore[arg-type]

    assert cursor == 3
    assert client.replay_events.await_args.kwargs["limit"] == 4


@pytest.mark.parametrize("code", ["public_output_limit", "response_too_large"])
async def test_thin_cli_halves_event_pages_rejected_as_oversized(code: str) -> None:
    limits_seen: list[int] = []

    async def replay_events(thread_id, *, after_cursor, limit):  # type: ignore[no-untyped-def]
        limits_seen.append(limit)
        if limit > 64:
            raise AgentSDKError(code, "事件页超限")
        more = after_cursor == 0
        return SimpleNamespace(events=(), scanned_through=after_cursor + limit, has_more=more)

    client = SimpleNamespace(
        initialized=SimpleNamespace(limits=SimpleNamespace(max_replay_events=256)),
        replay_events=replay_events,
    )
    cli = ThinAgentCLI(client)  # type: ignore[arg-type]

    assert await cli._load_replay(uuid4(), display_after=0) == 128
    # 256与128被拒后降到64，后续页沿用缩小后的页长，不再重复试探。
    assert limits_seen == [256, 128, 64, 64]


async def test_thin_cli_does_not_retry_other_errors_or_single_event_pages() -> None:
    client = SimpleNamespace(
        initialized=SimpleNamespace(limits=SimpleNamespace(max_replay_events=1)),
        replay_events=AsyncMock(side_effect=AgentSDKError("public_output_limit", "超限")),
    )
    with pytest.raises(AgentSDKError, match="超限"):
        await ThinAgentCLI(client)._load_replay(uuid4(), display_after=0)  # type: ignore[arg-type]
    assert client.replay_events.await_count == 1

    client.initialized = SimpleNamespace(limits=SimpleNamespace(max_replay_events=8))
    client.replay_events = AsyncMock(side_effect=AgentSDKError("transport_closed", "断开"))
    with pytest.raises(AgentSDKError, match="断开"):
        await ThinAgentCLI(client)._load_replay(uuid4(), display_after=0)  # type: ignore[arg-type]
    assert client.replay_events.await_count == 1


async def test_the_reply_is_shown_when_the_turn_ended_before_following(product, model) -> None:
    model.steps = ["很快完成"]
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        await client.start_turn(thread.thread_id, "快速任务", request_id="turn")
        await wait_for_turn_status(client, thread.thread_id, "completed")
        console = ScriptedConsole([])
        result = await ThinAgentCLI(client, console=console).follow(thread.thread_id)
    assert result.latest_turn.status == "completed"
    assert [text for text, _ in console.output].count("很快完成") == 1


async def test_each_stored_event_is_handed_to_the_callback_once(product, model) -> None:
    model.steps = ["完成"]
    seen: list[int] = []
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        cli = ThinAgentCLI(
            client, console=ScriptedConsole([]), on_event=lambda event: seen.append(event.cursor)
        )
        result = await cli.run_turn(thread.thread_id, "任务", request_id="turn")
        replay = await client.replay_events(thread.thread_id, limit=256)
    assert result.latest_turn.status == "completed"
    assert seen == [event.cursor for event in replay.events]


@pytest.mark.parametrize(("reply", "written"), [("y", True), ("", False)])
async def test_a_person_decides_after_seeing_the_change(product, model, reply, written) -> None:
    path = product.workspace / "a.txt"
    model.steps = [call_tool("write_file", file_path=str(path), content="新的内容"), "知道了"]
    console = ScriptedConsole([reply])
    async with product.connected() as client:
        thread = await client.create_thread(str(product.workspace), request_id="create")
        cli = ThinAgentCLI(client, console=console)
        result = await cli.run_turn(thread.thread_id, "写文件", request_id="turn")
    assert result.latest_turn.status == "completed"
    assert path.exists() is written
    shown = "\n".join(text for text, _ in console.output)
    assert shown.index("新的内容") < shown.index("批准该操作？[y/N]")
    assert "write_file" in shown
