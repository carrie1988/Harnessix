"""把会话、各轮对话与任务事件转换成公开协议的结构。"""

import json
from typing import Any
from uuid import UUID, uuid5

from agentweft.contracts import ErrorCode, EventKind, RunEvent

from harnessix.host.store import Row
from harnessix.protocol.contracts import (
    ProtocolModel,
    PublicBudget,
    PublicEvent,
    PublicFailure,
    PublicUsage,
    ThreadArchiveView,
    ThreadPublicEvent,
    ThreadView,
    TurnStartedPublicEvent,
    TurnStatePublicEvent,
    TurnView,
)

# 会话创建事件的游标；第一轮的事件从它之后开始。
FIRST_CURSOR = 1
# 任务终态与公开状态的对应关系。
_FINAL = {
    "succeeded": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}
# 框架错误码与公开错误码、类别的对应关系；界面按公开错误码给出处理建议。
_FAILURES = {
    ErrorCode.UPSTREAM_REJECTED: ("provider_invalid_request", "provider"),
    ErrorCode.UPSTREAM_THROTTLED: ("provider_rate_limit", "provider"),
    ErrorCode.UPSTREAM_UNAVAILABLE: ("provider_transport", "provider"),
    ErrorCode.UPSTREAM_TIMEOUT: ("provider_transport", "provider"),
    ErrorCode.UPSTREAM_INVALID: ("provider_invalid_provider_output", "provider"),
    ErrorCode.INVALID_INPUT: ("provider_context_overflow", "provider"),
    ErrorCode.BUDGET_EXHAUSTED: ("budget_exceeded", "budget"),
    ErrorCode.DEADLINE_EXCEEDED: ("time_budget_exceeded", "budget"),
}
# 模型服务拒绝密钥时的状态码。
_AUTHENTICATION = frozenset({401, 403})
# 从这个状态码开始是模型服务自身的故障，与用户的网络和代理无关。
_SERVER_ERROR = 500


def last_cursor(thread: Row, turn: Row | None) -> int:
    """得出会话最后一个事件的游标。

    Args:
        thread: 会话。
        turn: 最后一轮与它的执行情况。

    Returns:
        游标。
    """
    ended = turn["first_cursor"] + turn["last_seq"] if turn else FIRST_CURSOR
    return int(ended) + (thread["archived_at"] is not None)


def thread_view(thread: Row, turn: Row | None) -> ThreadView:
    """转换会话。

    Args:
        thread: 会话。
        turn: 最后一轮与它的执行情况。

    Returns:
        公开结构。
    """
    archived_at = thread["archived_at"]
    times = (thread["created_at"], archived_at, turn["updated_at"] if turn else None)
    return ThreadView(
        thread_id=thread["thread_id"],
        workspace=thread["workspace"],
        cursor=last_cursor(thread, turn),
        active_turn_id=turn["turn_id"] if turn and not is_finished(turn) else None,
        turn_count=turn["position"] if turn else 0,
        latest_turn=turn_view(turn) if turn else None,
        forked_from_thread_id=thread["forked_from"],
        archive=ThreadArchiveView(archived_at=archived_at, reason=thread["archive_reason"])
        if archived_at
        else None,
        created_at=thread["created_at"],
        updated_at=max(time for time in times if time),
    )


def turn_view(turn: Row) -> TurnView:
    """转换一轮对话。

    Args:
        turn: 一轮与它的执行情况。

    Returns:
        公开结构。
    """
    spent = turn["input_tokens"], turn["output_tokens"]
    return TurnView(
        turn_id=turn["turn_id"],
        request_id=turn["request_id"],
        retry_of_turn_id=turn["retry_of"],
        status=status_of(turn),
        budget=budget_of(turn),
        usage=PublicUsage(input_tokens=spent[0], output_tokens=spent[1], total_tokens=sum(spent)),
        model_steps=turn["steps"],
        error=failure(turn["error"]) if turn["error"] else None,
        created_at=turn["created_at"],
        completed_at=turn["finished_at"],
    )


def is_finished(turn: Row) -> bool:
    """判断一轮对话是否已经结束。

    Args:
        turn: 一轮与它的执行情况。

    Returns:
        已经到达终态为 True。
    """
    return turn["state"] in _FINAL


def status_of(turn: Row) -> str:
    """得出一轮对话的公开状态。

    Args:
        turn: 一轮与它的执行情况。

    Returns:
        状态。
    """
    if is_finished(turn):
        return _FINAL[turn["state"]]
    return "cancelling" if turn["cancelling"] else turn["status"] or "accepted"


def budget_of(turn: Row) -> PublicBudget:
    """得出一轮对话的限额。

    Args:
        turn: 一轮。

    Returns:
        公开结构。
    """
    return PublicBudget.model_validate_json(json.dumps(turn["limits"]))


def failure(error: Row) -> PublicFailure:
    """转换任务的失败原因。

    Args:
        error: 框架记录的错误。

    Returns:
        公开结构。
    """
    code, category = _FAILURES.get(error["code"], (error["code"], "internal"))
    status = error.get("upstream_status") or 0
    if status in _AUTHENTICATION:
        code = "provider_authentication"
    elif status >= _SERVER_ERROR:
        code = "provider_internal"
    details = {"code": code, "message": error["message"][:2000], "category": category}
    return PublicFailure.model_validate(details)


def thread_event(thread: Row, cursor: int) -> PublicEvent:
    """生成会话自己的事件：创建、分叉或归档。

    Args:
        thread: 会话。
        cursor: 游标；第一个事件是创建，其余是归档。

    Returns:
        公开事件。
    """
    if cursor > FIRST_CURSOR:
        data = ThreadPublicEvent(type="thread_archived", reason=thread["archive_reason"])
        return _event(thread["thread_id"], None, cursor, thread["archived_at"], data)
    source = thread["forked_from"]
    data = ThreadPublicEvent(
        type="thread_forked" if source else "thread_created",
        workspace=thread["workspace"],
        source_thread_id=source,
    )
    return _event(thread["thread_id"], None, cursor, thread["created_at"], data)


def turn_event(turn: Row, event: RunEvent) -> PublicEvent | None:
    """转换任务事件。

    Args:
        turn: 事件所属的一轮。
        event: 任务事件。

    Returns:
        公开事件；框架内部的事件不公开，为 None。
    """
    data: ProtocolModel | Any
    match event.kind:
        case EventKind.PROGRESS:
            data = event.payload["data"]
        case EventKind.ACCEPTED:
            data = TurnStartedPublicEvent(
                request_id=turn["request_id"],
                retry_of_turn_id=turn["retry_of"],
                budget=budget_of(turn),
            )
        case EventKind.SUCCEEDED | EventKind.CANCELLED:
            data = TurnStatePublicEvent(status=_FINAL[event.kind.removeprefix("run.")])
        case EventKind.FAILED:
            data = TurnStatePublicEvent(status="failed", error=failure(event.payload))
        case _:
            return None
    cursor = turn["first_cursor"] + event.seq
    return _event(turn["thread_id"], turn["turn_id"], cursor, event.created_at, data)


def _event(
    thread_id: UUID, turn_id: UUID | None, cursor: int, occurred_at: Any, data: Any
) -> PublicEvent:
    """组成公开事件。

    Args:
        thread_id: 会话。
        turn_id: 一轮对话；会话自己的事件为 None。
        cursor: 游标。
        occurred_at: 发生时间。
        data: 事件内容，可以是协议结构或它的 JSON 形式。

    Returns:
        公开事件。
    """
    content = data.model_dump(mode="json") if isinstance(data, ProtocolModel) else data
    event = {
        "eventId": str(uuid5(thread_id, f"event:{cursor}")),
        "threadId": str(thread_id),
        "turnId": str(turn_id) if turn_id else None,
        "cursor": cursor,
        "occurredAt": occurred_at.isoformat(),
        "data": content,
    }
    return PublicEvent.model_validate_json(json.dumps(event))
