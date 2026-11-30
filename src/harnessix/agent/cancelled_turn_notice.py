"""上一轮被用户取消时，新一轮在用户输入之后补一条宿主说明。

模型历史收录每一轮已完成的Item，却不含轮次终态；被取消的请求在模型看来仍是“做到一半”，
用户接着问别的事时，模型会把两者混在一起或反问是否继续（2026-11-10 macOS实测）。
说明落为已完成的用户消息Item，身份由新Turn派生，重放确定；不改写任何既有Item或历史视图。
"""

from __future__ import annotations

from uuid import UUID, uuid5

from harnessix.thread.models import (
    EventPayload,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    TextContent,
    Thread,
    TurnStatus,
)

# 取消后说明的版本名，用来派生说明Item身份（`uuid5(turn_id, CANCELLED_TURN_NOTICE_VERSION)`）。
CANCELLED_TURN_NOTICE_VERSION = "harnessix.cancelled-turn-notice/v1"
# 取消后说明的英文正文，原样发给模型：上一轮已被用户取消，除非最新消息要求，否则不要接着做。
CANCELLED_TURN_NOTICE = (
    "[Harnessix host notice] The user cancelled the previous task before it finished. "
    "Do not resume it unless the latest message asks for that; respond to the latest message."
)


def cancelled_turn_notice_item_id(turn_id: UUID) -> UUID:
    """派生新Turn内这条说明的稳定身份；界面据此识别并不再重复显示。

    Args:
        turn_id: 新Turn的身份。

    Returns:
        `uuid5(turn_id, CANCELLED_TURN_NOTICE_VERSION)`。
    """

    return uuid5(turn_id, CANCELLED_TURN_NOTICE_VERSION)


def cancelled_turn_notice_payloads(
    thread: Thread, turn_id: UUID, *, retry_of_turn_id: UUID | None
) -> list[EventPayload]:
    """Thread最近一轮由用户取消、且新Turn不是重试它时返回说明事件；否则为空。

    调用方（`AgentRuntime._accept`）在追加新Turn之前调用，并把这些事件与`TurnStarted`、用户消息
    Item放在同一事务中追加，所以说明紧跟用户输入。

    Args:
        thread: 追加新Turn之前的Thread投影；`turns[-1]`是上一轮。
        turn_id: 新Turn的身份。
        retry_of_turn_id: 新Turn重试的来源Turn身份；不为None（Retry）时不补说明。

    Returns:
        已完成用户消息Item的`ItemStarted`与`ItemFinished`两条事件；新Turn是Retry、Thread还没有
        Turn，或上一轮不是`cancelled`时为空列表。
    """

    if retry_of_turn_id is not None or not thread.turns:
        return []
    if thread.turns[-1].status != TurnStatus.CANCELLED:
        return []
    content = TextContent(kind="user_message", text=CANCELLED_TURN_NOTICE)
    item_id = cancelled_turn_notice_item_id(turn_id)
    return [
        ItemStarted(item_id=item_id, content=content),
        ItemFinished(item_id=item_id, content=content, status=ItemStatus.COMPLETED),
    ]
