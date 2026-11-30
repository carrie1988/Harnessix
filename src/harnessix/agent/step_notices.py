"""工具步骤说明：一步的工具结果全部落账后，把宿主已观察到的事实补发给模型。

模型改坏了原本通过的检查时，常把失败归咎于环境，而“哪条命令在哪次补丁之前通过、之后失败”
宿主早已落账。说明的内容由注入的来源（ToolStepNoticeSource）只读Thread持久事实推导，本模块
判定是否该发、给出身份与正文，写入Session由`host_notices.HostNoticePublisher`完成（ADR 0135）：

- 说明落为紧随该步工具结果的一条用户消息Item，与完成守卫共用host_notice_events，进入持久历史，
  后续请求只在末尾追加。不写进工具结果本身：命令结果的output与输出Artifact逐字段绑定，
  补丁结果与审计摘要绑定，追加字段会使它们校验失败。
- Item身份由Turn与步骤派生，恢复重入不重复发布。
- 当前Turn的用户消息在压缩时固定保留，所以每个Turn至多MAX_STEP_NOTICES_PER_TURN条、
  每条至多MAX_STEP_NOTICE_CHARS字符。
"""

from __future__ import annotations

from uuid import UUID, uuid5

from harnessix.agent.completion_guard import host_notice_events
from harnessix.agent.ports import ToolStepNoticeSource
from harnessix.thread.models import EventDraft, Thread, Turn, TurnStatus

# 工具步骤说明的版本名，是派生说明Item身份的前缀（`uuid5(turn_id, "<版本名>:<步骤号>")`）。
STEP_NOTICE_VERSION = "harnessix.tool-step-notice/v1"
# 每个Turn至多补发的工具步骤说明条数（ADR 0135）；当前Turn的用户消息在压缩时整组保留，条数必须有界。
MAX_STEP_NOTICES_PER_TURN = 6
# 每条说明（含开头标记）的Unicode字符数上限（ADR 0135），超出部分截掉；理由同上。
MAX_STEP_NOTICE_CHARS = 2000
# 说明正文的开头标记（含末尾空格），模型据此认出这是宿主写的说明。
_HOST_NOTICE_PREFIX = "[Harnessix host notice] "
# 工具结果落账后Turn只会停在这两个状态；取消等其他状态不再接受新的用户消息Item。
_OPEN_STATUSES = frozenset({TurnStatus.EXECUTING_TOOLS, TurnStatus.PREPARING_CONTEXT})


def step_notice_item_id(turn_id: UUID, step: int) -> UUID:
    """派生第step个模型步骤的工具结果之后补发说明的稳定身份。

    Args:
        turn_id: 说明所在Turn的身份。
        step: 模型步骤号，从1开始，即刚执行完工具的那一步的`Turn.model_steps`。

    Returns:
        `uuid5(turn_id, "harnessix.tool-step-notice/v1:<step>")`；同一Turn同一步骤总是同一身份。
    """
    return uuid5(turn_id, f"{STEP_NOTICE_VERSION}:{step}")


def step_notice_text(source: ToolStepNoticeSource, thread: Thread, turn: Turn) -> str | None:
    """当前步骤应补发的说明正文；本步已发布、达到每Turn上限或来源没有事实时为None。

    流程：
    1. 统计本Turn第1步到当前步已发布的说明条数；
    2. Turn不处于`executing_tools`或`preparing_context`、当前步已发布或已达到
       `MAX_STEP_NOTICES_PER_TURN`条时返回None，不询问来源；
    3. 询问来源；来源返回None或空字符串时返回None；
    4. 正文加开头标记后截到`MAX_STEP_NOTICE_CHARS`个字符。
    来源抛出的异常原样上抛，由调用方按Runtime错误结束Turn（docs/modules/agent.md第13.5节）。

    Args:
        source: 产品注入的说明来源，只读Thread持久事实。
        thread: 当前Thread的持久投影。
        turn: 当前Turn，刚落账完一步的全部工具结果。

    Returns:
        带开头标记、不超过`MAX_STEP_NOTICE_CHARS`个字符的说明正文；不需要补发时为None。
    """
    item_ids = {item.item_id for item in turn.items}
    # 本Turn已发布的说明条数，与每Turn上限比较。
    sent = sum(
        step_notice_item_id(turn.turn_id, step) in item_ids
        for step in range(1, turn.model_steps + 1)
    )
    if (
        turn.status not in _OPEN_STATUSES
        or step_notice_item_id(turn.turn_id, turn.model_steps) in item_ids
        or sent >= MAX_STEP_NOTICES_PER_TURN
    ):
        return None
    facts = source.step_notice(thread, turn)
    if not facts:
        return None
    return (_HOST_NOTICE_PREFIX + facts)[:MAX_STEP_NOTICE_CHARS]


def step_notice_events(
    source: ToolStepNoticeSource, thread: Thread, turn: Turn
) -> list[EventDraft]:
    """本步应发的工具步骤说明事件；没有可说的事实、本步已发过或达到上限时返回空列表。

    身份由Turn与当前步骤派生（`step_notice_item_id`），重放同一Thread得到同样的事件。

    Args:
        source: 产品注入的说明来源。
        thread: 当前Thread的持久投影。
        turn: 当前Turn，刚落账完一步的全部工具结果。

    Returns:
        一条已完成用户消息Item的`ItemStarted`与`ItemFinished`两条事件草稿；不需要补发时为空列表。
    """
    text = step_notice_text(source, thread, turn)
    if text is None:
        return []
    return host_notice_events(
        turn.turn_id, step_notice_item_id(turn.turn_id, turn.model_steps), text
    )
