"""公开协议事件 → evalkit逐步记录。

事件由Harbor侧协议运行器边运行边写入，是逐步记录的唯一来源：
- 工具调用从模型提出到得到结果，即tool_call与tool_result两次item_finished的发生时间。
- 模型调用结束于该步的用量记录，开始取上一步工具结果全部完成的时刻（首步为Turn开始），与
  mini-swe-agent相邻消息窗口同一口径；协议不公开请求发出时刻，不另行估算。用量只有输入、输出Token，
  记为partial；这一步之前若压缩过上下文，写摘要的用量与时间也计在其中。

没有结束的调用不生成步骤。正文写入步骤，是否导出由运行计划的内容级别决定：工具调用为参数与输出；
模型调用为本次新增的输入与回复、发出的工具调用。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from uuid import UUID

from evalkit.contracts import ArmTrials, Usage
from evalkit.files import read_artifact, read_model, write_model
from evalkit.steps import Step, StepTrace, step_text

from harnessix.protocol.contracts import (
    ItemPublicEvent,
    PublicEvent,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolResultContent,
    TurnStartedPublicEvent,
    UsagePublicEvent,
)
from integrations.harnessix_eval.harbor_parser import EVENTS_ARTIFACT

_MAX_EVENTS_BYTES = 32 * 1024 * 1024
_MAX_RECORD_BYTES = 64 * 1024 * 1024


def protocol_turn_steps(events: Sequence[PublicEvent], *, model: str | None) -> tuple[Step, ...]:
    """一个Turn的公开事件 → 逐步记录（窗口口径见模块说明）。

    两次用量记录之间，模型的回复与提出的工具调用是后一次调用的输出；用户消息与工具结果是再后一次
    调用的输入，格式与mini-swe-agent相同（evalkit.steps.step_text）。
    """
    steps: list[Step] = []
    calls: dict[UUID, tuple[datetime, PublicToolCallContent]] = {}
    received: list[tuple[str, str]] = []
    replied: list[tuple[str, str]] = []
    boundary: datetime | None = None
    for event in sorted(events, key=lambda item: item.cursor):
        data, moment = event.data, event.occurred_at
        if isinstance(data, TurnStartedPublicEvent):
            boundary = moment
        elif isinstance(data, UsagePublicEvent):
            if boundary is not None:
                steps.append(_generation(event, data, boundary, model, received, replied))
            received, replied, boundary = [], [], moment
        elif isinstance(data, ItemPublicEvent) and data.type == "item_finished":
            content = data.item.content
            if isinstance(content, PublicTextContent):
                target = received if content.kind == "user_message" else replied
                target.append((content.kind, content.text))
            elif isinstance(content, PublicToolCallContent):
                calls[content.call_id] = (moment, content)
                replied.append((f"tool_call {content.tool}", _json(content.arguments)))
            elif isinstance(content, PublicToolResultContent) and content.call_id in calls:
                boundary = moment
                step = _tool(content, *calls.pop(content.call_id), moment)
                received.append((f"tool_result {step.name}", step.output_text or ""))
                steps.append(step)
    return tuple(sorted(steps, key=lambda step: step.started_at))


def _generation(
    event: PublicEvent,
    data: UsagePublicEvent,
    started_at: datetime,
    model: str | None,
    received: Sequence[tuple[str, str]],
    replied: Sequence[tuple[str, str]],
) -> Step:
    return Step(
        step_id=f"model-{event.turn_id}-{data.step}",
        kind="generation",
        name="model",
        started_at=started_at,
        completed_at=max(event.occurred_at, started_at),
        status="ok",
        model=model,
        usage=Usage(
            completeness="partial",
            model_calls=1,
            input_tokens=data.usage.input_tokens,
            output_tokens=data.usage.output_tokens,
        ),
        input_text=step_text(received),
        output_text=step_text(replied),
        metadata={"step": str(data.step), "window": "protocol_events"},
    )


def _tool(
    result: PublicToolResultContent,
    started_at: datetime,
    call: PublicToolCallContent,
    completed_at: datetime,
) -> Step:
    error = result.error and result.error.model_dump(mode="json")
    return Step(
        step_id=str(call.call_id),
        kind="tool",
        name=call.tool,
        started_at=started_at,
        completed_at=max(completed_at, started_at),
        status="ok" if result.outcome == "succeeded" else "error",
        input_text=_json(call.arguments),
        output_text=_json({"output": result.output, "error": error} if error else result.output),
        metadata={"outcome": result.outcome, "effect": call.effect_class},
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def parse_protocol_events(body: bytes) -> tuple[PublicEvent, ...]:
    # 不用splitlines：正文中的U+2028等字符在JSON里不转义，会被它当成换行。
    lines = body.decode("utf-8").split("\n")
    return tuple(PublicEvent.model_validate_json(line) for line in lines if line)


def export_protocol_steps(
    run_dir: Path, trials_path: Path, output: Path, *, model: str | None
) -> int:
    """按试次登记的事件制品（核对摘要）生成逐步记录，每个试次一个0600文件。"""
    group = read_model(trials_path, ArmTrials, _MAX_RECORD_BYTES, require_private=True)
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    written = 0
    for trial in group.trials:
        ref = next((a for a in trial.artifacts if a.name == EVENTS_ARTIFACT), None)
        if ref is None:
            continue
        events = parse_protocol_events(read_artifact(ref, run_dir, _MAX_EVENTS_BYTES))
        steps = protocol_turn_steps(events, model=model)
        if not steps:
            continue
        trace = StepTrace(plan_digest=group.plan_digest, slot=trial.slot, steps=steps)
        write_model(output / f"{group.arm_id}-slot{trial.slot}.json", trace, _MAX_RECORD_BYTES)
        written += 1
    return written
