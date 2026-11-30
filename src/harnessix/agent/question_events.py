"""用户问答的确定性事件构造；不读写Store、不判定状态、不执行工具。"""

from uuid import UUID, uuid5

from harnessix.thread.models import (
    EventDraft,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    QuestionAnswerContent,
    ToolResultContent,
    TurnStateChanged,
    TurnStatus,
)


def question_answer_events(
    turn_id: UUID, question_id: UUID, call_id: UUID, answer: str
) -> list[EventDraft]:
    """生成结算一次`ask_user`提问所需的事件草稿，调用方以同一Session事务追加。

    本函数只构造事件，不读写Store、不判定状态。调用方（`AgentRuntime.reply_question`）必须
    先完成三项核对：问题存在且仍可回答、问题绑定的`ask_user`调用与`call_id`一致、`answer`已
    通过输入公开保护。

    生成的五个事件依次为：回答Item开始、回答Item完成、Turn从`waiting_input`切回
    `executing_tools`、`ask_user`调用的Tool Result Item开始、该Tool Result Item完成。两个Item
    的身份由`question_id`派生（`uuid5`），同一问题重复构造得到相同身份，因此重复结算会被Reducer
    以“Item ID 已存在”拒绝，而不会生成第二份回答。

    Args:
        turn_id: 提问所在Turn的身份，五个事件都归属这个Turn。
        question_id: 被回答的Question Item身份，也是两个派生Item身份的命名空间。
        call_id: 提问对应的`ask_user`工具调用身份，回答与Tool Result都绑定到它。
        answer: 用户的回答原文；调用方已校验长度为 1 到 4000 个 Unicode 字符。

    Returns:
        按上述顺序排列的五个`EventDraft`；Tool Result的`outcome`为`succeeded`，
        `output`为`{"answer": answer}`。
    """
    answer_content = QuestionAnswerContent(question_id=question_id, call_id=call_id, answer=answer)
    result = ToolResultContent(call_id=call_id, outcome="succeeded", output={"answer": answer})
    answer_item_id = uuid5(question_id, "harnessix.question-answer/v1")
    result_item_id = uuid5(question_id, "harnessix.question-result/v1")
    return [
        EventDraft(
            turn_id=turn_id, payload=ItemStarted(item_id=answer_item_id, content=answer_content)
        ),
        EventDraft(
            turn_id=turn_id,
            payload=ItemFinished(
                item_id=answer_item_id, content=answer_content, status=ItemStatus.COMPLETED
            ),
        ),
        EventDraft(turn_id=turn_id, payload=TurnStateChanged(status=TurnStatus.EXECUTING_TOOLS)),
        EventDraft(turn_id=turn_id, payload=ItemStarted(item_id=result_item_id, content=result)),
        EventDraft(
            turn_id=turn_id,
            payload=ItemFinished(
                item_id=result_item_id, content=result, status=ItemStatus.COMPLETED
            ),
        ),
    ]
