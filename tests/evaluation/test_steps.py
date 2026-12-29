"""把公开事件转换成评测的步骤：真实执行一轮对话。"""

from pathlib import Path

import pytest
from agentweft.testing.models import call_tool

from benchmarks.steps import read_events, steps_of
from harnessix.agent_cli import ThinAgentCLI
from harnessix.exec_cli import HeadlessConsole
from harnessix.protocol.contracts import PublicEvent


@pytest.fixture
async def events(product, model, tmp_path) -> list[PublicEvent]:
    """一轮对话的事件：读取一个文件、执行失败的命令，再回答。"""
    (product.workspace / "note.txt").write_text("第一行\u2028第二行", encoding="utf-8")
    model.steps = [
        call_tool("read_file", file_path=str(product.workspace / "note.txt")),
        call_tool("execute", command="exit 3"),
        "读完了",
    ]
    path = tmp_path / "events.jsonl"
    async with product.connected() as client:
        with path.open("w", encoding="utf-8") as file:
            cli = ThinAgentCLI(
                client,
                console=HeadlessConsole(quiet=True, interactive=False),
                on_event=lambda event: file.write(event.model_dump_json(by_alias=True) + "\n"),
            )
            thread = await client.create_thread(str(product.workspace), request_id="start")
            await cli.run_turn(thread.thread_id, "读取笔记", request_id="turn")
    return read_events(path)


async def test_calls_are_listed_in_order_with_their_results(events) -> None:
    steps = steps_of(events)
    assert [(step.kind, step.name, step.outcome) for step in steps] == [
        ("model", "model", "ok"),
        ("tool", "read_file", "ok"),
        ("model", "model", "ok"),
        ("tool", "execute", "process_nonzero_exit"),
        ("model", "model", "ok"),
    ]
    assert steps[3].arguments == {"command": "exit 3"}


async def test_every_moment_belongs_to_one_step(events) -> None:
    """依次执行时，模型调用从上一步结束开始计时，各步相加就是整轮的时间。"""
    steps = steps_of(events)
    started = next(event for event in events if event.data.type == "turn_started")
    last = max(event.occurred_at for event in events if event.data.type == "usage_updated")
    elapsed = (last - started.occurred_at).total_seconds() * 1000
    assert sum(step.duration_ms for step in steps) == pytest.approx(elapsed, rel=0.2)


async def test_a_call_without_a_result_is_not_a_step(events) -> None:
    finished = [event for event in events if event.data.type == "item_finished"]
    call = next(event for event in finished if event.data.item.content.kind == "tool_call")
    before = [event for event in events if event.cursor <= call.cursor]
    assert [step.kind for step in steps_of(before)] in ([], ["model"])


def test_a_task_that_never_started_has_no_events(tmp_path: Path) -> None:
    assert steps_of(read_events(tmp_path / "missing.jsonl")) == ()
