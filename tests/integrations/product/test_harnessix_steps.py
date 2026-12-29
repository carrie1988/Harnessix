"""公开协议事件转逐步记录：真实执行一轮对话，模型调用与工具调用都有真实的时间与正文。"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest
from agentweft.testing.models import call_tool
from evalkit.contracts import ArmTrials, Usage
from evalkit.errors import EvalkitError
from evalkit.files import read_model, write_model
from evalkit.harbor import import_harbor_job
from evalkit.steps import Step, StepTrace

from harnessix.protocol.contracts import PublicBudget, PublicEvent
from integrations.harbor.protocol_runner import drive_protocol_trial
from integrations.harnessix_eval.harbor_parser import EVENTS_ARTIFACT, EVENTS_FILE
from integrations.harnessix_eval.steps import (
    export_protocol_steps,
    parse_protocol_events,
    protocol_turn_steps,
)
from tests.evalkit.builders import Trial, harbor_job, harbor_plan
from tests.integrations.harbor_results import PARSERS, native


@pytest.fixture
async def events(product, model) -> list[PublicEvent]:
    """一轮对话的事件：读取一个文件、读取一个不存在的文件，再回答。"""
    (product.workspace / "note.txt").write_text("第一行\u2028第二行", encoding="utf-8")
    model.steps = [
        call_tool("read_file", file_path=str(product.workspace / "note.txt")),
        call_tool("read_file", file_path=str(product.workspace / "missing.txt")),
        "读完了",
    ]
    collected: list[PublicEvent] = []
    async with product.connected() as client:
        receipt = await drive_protocol_trial(
            client,
            workspace=str(product.workspace),
            instruction="读取笔记",
            budget=PublicBudget(
                max_steps=4,
                max_tokens=50_000,
                timeout_seconds=15.0,
                max_output_chars=4096,
                max_tool_calls_per_step=4,
            ),
            trial_id=uuid4(),
            save=collected.append,
        )
    assert receipt["reason"] == "completed"
    return collected


def of_kind(steps: tuple[Step, ...], kind: str) -> list[Step]:
    return [step for step in steps if step.kind == kind]


def test_each_model_call_covers_the_time_since_the_last_result(events) -> None:
    steps = protocol_turn_steps(events, model="qwen")
    generations, tools = of_kind(steps, "generation"), of_kind(steps, "tool")
    assert [step.metadata["step"] for step in generations] == ["1", "2", "3"]
    assert [step.name for step in tools] == ["read_file", "read_file"]
    assert all(step.model == "qwen" for step in generations)
    assert all(
        step.usage == Usage(completeness="partial", model_calls=1, input_tokens=10, output_tokens=5)
        for step in generations
    )
    assert all(step.completed_at >= step.started_at for step in steps)
    # 每次模型调用从上一个工具结果开始，首次从Turn开始。
    assert generations[0].started_at == events[0].occurred_at
    assert [step.started_at for step in generations[1:]] == [step.completed_at for step in tools]


def test_steps_carry_the_new_input_and_the_reply(events) -> None:
    steps = protocol_turn_steps(events, model="qwen")
    (first, second, third), (found, missing) = of_kind(steps, "generation"), of_kind(steps, "tool")
    assert first.input_text == "[user_message]\n读取笔记"
    assert first.output_text == f"[tool_call read_file]\n{found.input_text}"
    assert second.input_text == f"[tool_result read_file]\n{found.output_text}"
    assert third.output_text == "[assistant_message]\n读完了"
    assert "note.txt" in found.input_text and "第二行" in found.output_text
    assert (found.status, found.metadata["outcome"]) == ("ok", "succeeded")
    assert missing.metadata["effect"] == "read_only"


def test_an_unfinished_call_is_not_a_step(events) -> None:
    result = next(
        index
        for index, event in enumerate(events)
        if event.data.type == "item_finished" and event.data.item.content.kind == "tool_result"
    )
    steps = protocol_turn_steps(events[:result], model=None)
    assert [step.kind for step in steps] == ["generation"]
    assert steps[0].model is None


def test_line_separators_inside_the_text_do_not_split_an_event(events) -> None:
    body = "".join(event.model_dump_json() + "\n" for event in events)
    assert "\u2028" in body
    assert parse_protocol_events(body.encode()) == tuple(events)


def test_exported_events_become_step_traces_bound_to_artifact_digest(
    events, tmp_path: Path
) -> None:
    run_dir = tmp_path / "run"
    job = harbor_job(
        run_dir / "job", [Trial(reward=1.0, metadata=native())], agent_name="harnessix"
    )
    agent = next(job.glob("trial-*")) / "agent"
    agent.mkdir(exist_ok=True)
    body = "".join(event.model_dump_json() + "\n" for event in events)
    (agent / EVENTS_FILE).write_text(body)
    plan = harbor_plan(1, system="harnessix")
    trials = import_harbor_job(job, plan, "A", PARSERS, run_dir)
    assert {a.name for a in trials[0].artifacts} >= {EVENTS_ARTIFACT}
    trials_path = run_dir / "trials-A.json"
    write_model(trials_path, ArmTrials(plan_digest=plan.digest, arm_id="A", trials=trials), 1 << 20)

    assert export_protocol_steps(run_dir, trials_path, run_dir / "steps", model="qwen") == 1
    trace = read_model(run_dir / "steps" / "A-slot0.json", StepTrace, 1 << 20)
    assert trace.plan_digest == plan.digest and trace.slot == 0
    assert trace.steps == protocol_turn_steps(events, model="qwen")

    (agent / EVENTS_FILE).write_text(body.replace("读取笔记", "改过的要求", 1))
    with pytest.raises(EvalkitError, match="摘要"):
        export_protocol_steps(run_dir, trials_path, run_dir / "steps-again", model="qwen")
