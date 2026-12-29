"""把 Harnessix 的公开事件转换成评测的步骤。

`harnessix exec --events-file` 与 Harbor 协议运行器都会边运行边写入公开事件，每行一个。
"""

from datetime import datetime
from pathlib import Path
from uuid import UUID

from agentweft_eval import Step

from harnessix.protocol.contracts import (
    ItemPublicEvent,
    PublicEvent,
    PublicToolCallContent,
    PublicToolResultContent,
    TurnStartedPublicEvent,
    UsagePublicEvent,
)

# 模型服务的临时故障，责任不在 Agent，可以重跑。`provider_provider_internal` 只出现在旧版本中。
SERVICE_FAILURES = {"provider_provider_internal", "provider_rate_limit", "provider_transport"}


def read_events(path: Path) -> list[PublicEvent]:
    """读取事件文件。

    Args:
        path: 事件文件；任务没有启动时可能不存在。

    Returns:
        按发生顺序排列的事件。
    """
    if not path.exists():
        return []
    # 不用 splitlines：正文中的 U+2028 等字符在 JSON 里不转义，会被它当成换行。
    lines = path.read_text(encoding="utf-8").split("\n")
    events = [PublicEvent.model_validate_json(line) for line in lines if line]
    return sorted(events, key=lambda event: event.cursor)


def steps_of(events: list[PublicEvent]) -> tuple[Step, ...]:
    """按发生顺序列出模型调用与工具调用。

    公开事件不含请求发出的时刻，所以模型调用从上一步结束时开始计时。没有结束的调用不列出。

    Args:
        events: 一轮对话的事件。

    Returns:
        步骤。
    """
    steps: list[Step] = []
    calls: dict[UUID, tuple[datetime, PublicToolCallContent]] = {}
    previous: datetime | None = None
    for event in events:
        data, now = event.data, event.occurred_at
        if isinstance(data, TurnStartedPublicEvent):
            previous = now
        elif isinstance(data, UsagePublicEvent):
            steps.append(_step("model", "model", "ok", previous or now, now))
            previous = now
        elif isinstance(data, ItemPublicEvent) and data.type == "item_finished":
            content = data.item.content
            if isinstance(content, PublicToolCallContent):
                calls[content.call_id] = (now, content)
            elif isinstance(content, PublicToolResultContent) and content.call_id in calls:
                started, call = calls.pop(content.call_id)
                outcome = content.error.code if content.error else "ok"
                steps.append(_step("tool", call.tool, outcome, started, now, call))
                previous = now
    return tuple(steps)


def _step(
    kind: str,
    name: str,
    outcome: str,
    started: datetime,
    finished: datetime,
    call: PublicToolCallContent | None = None,
) -> Step:
    """生成一个步骤。

    Args:
        kind: 步骤类型。
        name: 工具名称；模型调用固定为 `model`。
        outcome: `ok` 或错误码。
        started: 开始时刻。
        finished: 结束时刻。
        call: 工具调用，取其中的参数。

    Returns:
        步骤。
    """
    elapsed_ms = max((finished - started).total_seconds() * 1000, 0.0)
    arguments = call.arguments if call else None
    return Step(kind=kind, name=name, outcome=outcome, duration_ms=elapsed_ms, arguments=arguments)
