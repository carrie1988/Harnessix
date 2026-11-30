"""完成守卫：无人值守时，不像完成的纯文本回复不终结Turn，改由宿主补发继续提示。

模型一步没有工具调用即被视为最终答复（ModelStepCloser.close_model_step）。评测中小模型偶尔只写一句
进展、照抄上下文摘要、输出一段截断的JSON或把工具调用写进正文就停下，整题以空补丁结束。显式开启后
（产品配置completion_guard），这类回复改为由宿主以用户消息补发提示、按Steering重入下一步：

- 回复形态不是答复（reply_shape：空、宿主记录、截断或写坏的结构化片段、写成文本的工具调用）：
  按形态补发对应提示；只包着文本的线上外壳先去壳再判定；
- 上一步是对补发的回应：照常完成。以下两条靠措辞与状态推断，问一次即止，不循环；
- 回复宣布还要继续（开头或结尾句说了自己的下一步，或以冒号结尾）：说明漏了工具调用，补发提示；
- 本Turn尚无成功的补丁（apply_patch_batch/apply_patch）：补发提示；用其他方式改过文件或确实无需
  修改的任务只多花一步。

补发次数随可观察状态变化：还看得出没做完（尚无成功补丁、计划有未完成步骤、最近一次工具结果失败）
时放宽到硬上限，否则为基础值；步骤或Token预算已用尽时不补发。每条提示写明剩余模型调用次数。

交互模式（interactive，产品终端界面的默认值，ADR 0147）只保留“宣布还要继续”这一条：用户就在屏幕前，
问答类的回复本来就没有工具调用，不能按“还没有补丁”催促；但模型说了“我先……然后写文件”就停下时，
用户只能再输入一次“继续”。这一模式下首句破折号之后的分句同样算宣布，向用户提问的回复不算；
补发次数取基础值（没有补丁不算未完成迹象），提示不附剩余调用次数。

判定只读本Turn已持久化的事实与本步回复正文，重放确定；补发Item的身份由Turn与步骤派生。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Literal
from uuid import UUID, uuid5

from harnessix.agent.reply_shape import (
    HOST_RECORD_MARKERS,
    ReplyShape,
    announces_next_step,
    leaves_a_step_undone,
    reply_shape,
    reply_text,
)
from harnessix.domain.errors import KernelError
from harnessix.thread.models import (
    EventDraft,
    Item,
    ItemFinished,
    ItemStarted,
    ItemStatus,
    PlanContent,
    TextContent,
    ToolResultContent,
    Turn,
)
from harnessix.thread.trusted_action_contracts import TrustedActionApprovalRequestContent

# 补发提示Item身份的派生名：身份 = `uuid5(turn_id, "<本常量>:<step>")`。改动它会使旧会话里的
# 补发提示不再被识别（次数统计、界面与`host_notice_identity`都按身份判定），所以只能随版本升级改。
COMPLETION_GUARD_VERSION = "harnessix.completion-guard/v1"
# 完成守卫模式：`off`不补发，没有工具调用的回复照常结束Turn；`interactive`只在回复宣布了下一步却
# 没有动作时补发（产品终端界面的默认值，ADR 0147）；`full`启用全部规则（无人值守运行，产品配置
# `completion_guard`开启或`harnessix exec`）。由`completion_guard_mode`归一后存入`RuntimeOptions`。
CompletionGuardMode = Literal["off", "interactive", "full"]
# 看不出未完成迹象时每Turn的补发次数。
BASE_COMPLETION_NOTICES = 2
# 硬上限：任何状态下每Turn的补发都不超过此数，守卫因此必然终止，与步骤预算无关。
MAX_COMPLETION_NOTICES = 6

# 完整模式下回复形态为`empty`或`host_record`（空回复、照抄宿主记录、整条回复是一个JSON对象）时
# 补发的提示：说明这不是最终答复，请继续用工具，做完后给出简短的纯文本总结。
NOT_A_REPLY_NOTICE = (
    "[Harnessix host notice] Your last response had no tool call, so it would end the task, "
    "but it was not a final answer: it was empty or a JSON record (context summaries and tool "
    "errors are host records, not replies). The task is not finished. Continue with tool "
    "calls; when the work is done and verified, reply with a short plain-text summary."
)
# 完整模式下回复形态为`cut_off`（截断或写坏的JSON记录、没写完的工具调用标记）时补发的提示：
# 说明什么都没有执行，请经工具接口把调用改小后重发。
CUT_OFF_REPLY_NOTICE = (
    "[Harnessix host notice] Your last response had no tool call, so it would end the task, "
    "but its text was an unfinished tool call or JSON record: it was cut off or malformed, so "
    "nothing ran. The task is not finished. Send the call again through the tool interface in "
    "a smaller form: one short call at a time, splitting a large edit or command into several "
    "calls."
)
# 完整模式下回复形态为`call_as_text`（把工具调用写成了正文）时补发的提示：说明宿主只执行经
# 工具接口发出的调用，从不执行正文里的调用，请改用真正的工具调用。
CALL_AS_TEXT_NOTICE = (
    "[Harnessix host notice] Your last response wrote a tool call as text instead of calling "
    "the tool, so nothing ran and it would end the task. The host runs only calls made through "
    "the tool interface, never calls found in text. Make that call now as a real tool call; if "
    "the task is already complete and verified, reply with a short plain-text summary without "
    "call markup."
)
# 完整模式下回复是答复、但本Turn还没有成功补丁（`workspace_patched`为False）时补发的提示；
# 模型再次给出纯文本结论即照常完成（上一步是对补发的回应时不再判定）。
NO_CHANGE_NOTICE = (
    "[Harnessix host notice] Your last response had no tool call, so it would end the task, "
    "but no apply_patch_batch change has been made in this task yet. If the task needs a "
    "code change, continue with tool calls. If it is already complete, reply with your final "
    "summary again."
)
# 回复宣布了下一步却没有工具调用时补发的提示；完整模式与交互模式共用。
UNFINISHED_STEP_NOTICE = (
    "[Harnessix host notice] Your last response announced a next step but had no tool call, so "
    "nothing ran and it would end the task. Make the tool calls for that step now; if the task "
    "is already complete and verified, reply with a short plain-text summary instead."
)
# 不是答复的回复形态到补发提示的映射（`answer`不在表中）。`_continue_reason`按形态取提示；
# `_is_non_answer_notice`以这些提示开头识别历史里的“不是答复”类提示，`NO_CHANGE_NOTICE`与
# `UNFINISHED_STEP_NOTICE`不在其中，紧跟它们的回复不会被`without_non_answers`替换。
_NON_ANSWER_NOTICES: dict[ReplyShape, str] = {
    "empty": NOT_A_REPLY_NOTICE,
    "host_record": NOT_A_REPLY_NOTICE,
    "cut_off": CUT_OFF_REPLY_NOTICE,
    "call_as_text": CALL_AS_TEXT_NOTICE,
}
# 模型历史里替换结构化乱码的占位；开头属于HOST_RECORD_MARKERS，模型照抄它同样不算答复。
NON_ANSWER_PLACEHOLDER = (
    "[Harnessix host placeholder] The host removed a response here: it was a JSON record or "
    "an unfinished tool call written as text, not an answer."
)


def completion_notice_item_id(turn_id: UUID, step: int) -> UUID:
    """派生第`step`个模型步骤之后补发提示的稳定身份。

    产品界面（`product_ui.rendering`）与宿主说明身份登记（`host_notice_identity`）都用本函数识别
    补发提示。

    Args:
        turn_id: 补发提示所在Turn的身份。
        step: 被关闭的模型步骤序号，从 1 开始。

    Returns:
        `uuid5(turn_id, "harnessix.completion-guard/v1:<step>")`；同一Turn同一步骤总是同一身份。
    """
    return uuid5(turn_id, f"{COMPLETION_GUARD_VERSION}:{step}")


def completion_guard_mode(value: object) -> CompletionGuardMode:
    """把完成守卫的运行时开关归一为模式名。

    运行时开关是布尔值（True为完整守卫）或模式名；其他取值按配置错误拒绝。

    Args:
        value: `AgentRuntime(completion_guard=...)`收到的原值。允许True、False，以及字符串
            `"off"`、`"interactive"`、`"full"`。

    Returns:
        True或`"full"`为`"full"`；False或`"off"`为`"off"`；类型恰好是`str`的`"interactive"`为
        `"interactive"`。

    Raises:
        KernelError: `invalid_runtime_configuration`，`value`不是以上任一取值。
    """
    if value is True or value == "full":
        return "full"
    if value is False or value == "off":
        return "off"
    if value == "interactive" and type(value) is str:
        return "interactive"
    raise KernelError("invalid_runtime_configuration", "完成守卫开关必须是布尔值或已定义的模式")


def completion_notice(
    turn: Turn, step: int, reply: str, mode: CompletionGuardMode = "full"
) -> str | None:
    """判定第`step`步无工具调用、正文为`reply`时应补发的提示；None表示照常完成。

    `ModelStepCloser`在Thread锁内关闭本步时调用，只在完成守卫不是`off`、本步没有Steering、
    没有被拒绝的调用提案时调用。

    流程：
    1. 计算剩余模型调用数与本Turn允许的补发次数（完整模式按`notice_allowance`随状态放宽，
       交互模式固定为`BASE_COMPLETION_NOTICES`）；
    2. 剩余调用数不大于 0、Turn累计用量达到`Budget.max_tokens`，或此前各步已补发的次数达到
       允许次数时，返回None；
    3. 去掉回复的线上文本外壳后，由`_continue_reason`给出补发原因；没有原因时返回None；
    4. 完整模式在提示末尾写明剩余模型调用次数；交互模式原样返回提示。

    Args:
        turn: 调用方在Thread锁内重读的当前Turn。
        step: 正在关闭的模型步骤序号，从 1 开始。
        reply: 本步模型输出的助手正文（`step_reply`的结果），可以为空字符串。
        mode: 守卫模式；`"full"`为完整模式，其他取值（调用方只会传`"interactive"`）按交互模式判定。

    Returns:
        要补发的提示正文；照常完成时为None。
    """
    full = mode == "full"
    # 剩余的模型调用数 = 步骤上限 − 已开始的模型步骤数；不扣除同一步骤的重试，提示里写作“至多”。
    remaining_calls = turn.budget.max_steps - turn.model_steps
    # 交互模式的问答本来就没有补丁，不按未完成迹象放宽次数。
    allowance = notice_allowance(turn.items) if full else BASE_COMPLETION_NOTICES
    if (
        remaining_calls <= 0
        or turn.usage.total_tokens >= turn.budget.max_tokens
        or _notices_sent(turn, step) >= allowance
    ):
        return None
    reason = _continue_reason(turn, step, reply_text(reply), full=full)
    if reason is None or not full:
        return reason
    # 剩余步数是宿主已知的事实；写进提示，不依赖Provider是否支持逐请求的预算说明。
    return f"{reason} Model calls left in this task: at most {remaining_calls}."


def _continue_reason(turn: Turn, step: int, text: str, *, full: bool) -> str | None:
    """给出去壳后的正文不足以结束Turn的原因；None表示它是可以接受的答复。

    交互模式（full为False）只看“宣布还要继续”：不是答复的形态由回复恢复负责，没有补丁不算未完成。

    判定顺序（取第一条成立的）：
    1. 完整模式下形态不是`answer`：返回该形态对应的提示，每次都补发；
    2. 上一步（`step - 1`）已补发过提示：本步是对补发的回应，返回None；
    3. 回复宣布了下一步（完整模式用`announces_next_step`，交互模式用`leaves_a_step_undone`）：
       返回`UNFINISHED_STEP_NOTICE`；
    4. 完整模式下本Turn还没有成功补丁：返回`NO_CHANGE_NOTICE`；
    5. 其余返回None。

    Args:
        turn: 当前Turn。
        step: 正在关闭的模型步骤序号，从 1 开始。
        text: 去掉线上文本外壳后的回复正文。
        full: 是否为完整模式。

    Returns:
        要补发的提示正文（不含剩余调用次数）；可以照常完成时为None。
    """
    if full:
        shape = reply_shape(text)
        if shape != "answer":
            return _NON_ANSWER_NOTICES[shape]
    previous_notice = completion_notice_item_id(turn.turn_id, step - 1)
    if any(item.item_id == previous_notice for item in turn.items):
        return None
    if announces_next_step(text) if full else leaves_a_step_undone(text):
        return UNFINISHED_STEP_NOTICE
    if full and not workspace_patched(turn.items):
        return NO_CHANGE_NOTICE
    return None


def _notices_sent(turn: Turn, step: int) -> int:
    """统计本Turn在第 1 步到第`step - 1`步之后已补发的完成守卫提示条数。

    Args:
        turn: 当前Turn。
        step: 正在关闭的模型步骤序号；本步的提示尚未落账，不计入。

    Returns:
        已落账的补发提示条数，按提示的派生身份判定。
    """
    item_ids = {item.item_id for item in turn.items}
    return sum(
        completion_notice_item_id(turn.turn_id, earlier) in item_ids for earlier in range(1, step)
    )


def notice_allowance(items: Sequence[Item]) -> int:
    """本Turn可补发的次数：还看得出没做完时放宽到硬上限，否则为基础值。

    提前结束不可逆（整题作废），多问一次只花一步；因此有未完成迹象时宁可多问，但次数始终有界。

    未完成迹象指以下任一成立：本Turn还没有成功补丁、最新计划有未完成步骤、最近一次工具结果
    不是成功。只在完整模式下使用。

    Args:
        items: 当前Turn的全部Item，按持久顺序排列。

    Returns:
        有未完成迹象时为`MAX_COMPLETION_NOTICES`（6），否则为`BASE_COMPLETION_NOTICES`（2）。
    """
    unfinished = (
        not workspace_patched(items) or plan_unfinished(items) or last_tool_call_failed(items)
    )
    return MAX_COMPLETION_NOTICES if unfinished else BASE_COMPLETION_NOTICES


def completion_notice_events(turn_id: UUID, step: int, notice: str | None) -> list[EventDraft]:
    """生成补发提示的用户消息Item事件；notice为None时为空。

    Args:
        turn_id: 当前Turn的身份。
        step: 正在关闭的模型步骤序号，用于派生提示Item的身份。
        notice: `completion_notice`的结果；None表示不补发。

    Returns:
        `notice`为None时为空列表；否则为一条已完成用户消息Item的开始与结束两个事件草稿，
        由调用方与`TurnStateChanged(reason="steering")`同批提交。
    """
    if notice is None:
        return []
    return host_notice_events(turn_id, completion_notice_item_id(turn_id, step), notice)


def host_notice_events(turn_id: UUID, item_id: UUID, notice: str) -> list[EventDraft]:
    """把宿主补发提示落为一条已完成的用户消息Item；身份由调用方按Turn与步骤派生，重放确定。

    完成守卫、回复恢复、Session基线、工具步骤说明与请求说明共用本函数。新增调用本函数的模块时，
    必须在`host_notice_identity`登记它的身份派生规则。

    Args:
        turn_id: 说明所在Turn的身份。
        item_id: 调用方派生的说明Item身份；同一身份重复提交会被Reducer拒绝。
        notice: 说明正文，原样写入`TextContent(kind="user_message")`。

    Returns:
        两个事件草稿：`ItemStarted`与状态为`completed`的`ItemFinished`，携带同一内容。
    """
    content = TextContent(kind="user_message", text=notice)
    return [
        EventDraft(turn_id=turn_id, payload=ItemStarted(item_id=item_id, content=content)),
        EventDraft(
            turn_id=turn_id,
            payload=ItemFinished(item_id=item_id, content=content, status=ItemStatus.COMPLETED),
        ),
    ]


def step_reply(items: Iterable[Item], history_ids: set[UUID]) -> str:
    """取出本步模型输出的助手正文：位于本次模型历史最后一项之后的assistant_message。

    Args:
        items: 当前Turn的全部Item，按持久顺序排列。
        history_ids: 本步请求的模型历史中全部Item的身份。

    Returns:
        `items`中最后一个属于`history_ids`的Item之后、全部`assistant_message`正文按顺序直接拼接
        的结果；`items`里没有任何历史Item时取整个Turn的助手正文；本步没有助手正文时为空字符串。
    """
    ordered = tuple(items)
    last_history = max(
        (index for index, item in enumerate(ordered) if item.item_id in history_ids), default=-1
    )
    return "".join(
        item.content.text
        for item in ordered[last_history + 1 :]
        if isinstance(item.content, TextContent) and item.content.kind == "assistant_message"
    )


def workspace_patched(items: Iterable[Item]) -> bool:
    """判断本Turn是否有成功的补丁：Trusted Action补丁组（产品路径）或旧补丁服务的效果。

    Trusted Action补丁组按审批请求的`presentation == "patch_batch"`找出对应调用，所以只计入
    带审批请求Item的补丁调用。

    Args:
        items: 当前Turn的全部Item。

    Returns:
        存在`succeeded`的工具结果，且它属于带`patch_batch`审批请求的调用、或带旧补丁效果
        （`patch`或`patch_batch`字段）时为True；否则为False。
    """
    contents = [item.content for item in items]
    patch_calls = {
        content.call_id
        for content in contents
        if isinstance(content, TrustedActionApprovalRequestContent)
        and content.presentation == "patch_batch"
    }
    return any(
        isinstance(content, ToolResultContent)
        and content.outcome == "succeeded"
        and (
            content.call_id in patch_calls
            or content.patch is not None
            or content.patch_batch is not None
        )
        for content in contents
    )


def plan_unfinished(items: Iterable[Item]) -> bool:
    """判断本Turn最新的计划是否还有未完成的步骤；本Turn没有更新过计划时为False。

    Args:
        items: 当前Turn的全部Item，按持久顺序排列；只看其中最后一个`PlanContent`。

    Returns:
        最新计划存在且有步骤的状态不是`completed`时为True；否则为False。
    """
    plans = [item.content for item in items if isinstance(item.content, PlanContent)]
    return bool(plans) and any(step.status != "completed" for step in plans[-1].steps)


def last_tool_call_failed(items: Iterable[Item]) -> bool:
    """判断本Turn最近一次工具结果是否不是成功；还没有工具结果时为False。

    Args:
        items: 当前Turn的全部Item，按持久顺序排列。

    Returns:
        最后一个工具结果的`outcome`是`failed`、`cancelled`或`unknown`时为True；否则为False。
    """
    results = [item.content for item in items if isinstance(item.content, ToolResultContent)]
    return bool(results) and results[-1].outcome != "succeeded"


def without_non_answers(history: Sequence[Item]) -> tuple[Item, ...]:
    """发给模型的历史：守卫已判为不是答复的结构化乱码换成短占位，持久Item不变。

    乱码留在历史里会被模型当成自己的上一条回复再抄一遍。只替换紧跟“不是答复”类提示、形态仍是
    结构化片段且比占位长的助手消息：提示证明守卫在此判定过，形态与长度保证不丢正文、不增加输入。
    照抄宿主记录的回复不替换，它与宿主自己投影的上下文摘要无法区分。

    `models._history.messages_for`在把模型历史映射为出站消息时调用；持久Item、模型历史检查记录
    与重放都不受影响。判定只看相邻两条历史，对较早Turn与Fork继承的历史同样生效。

    Args:
        history: 本次请求的模型历史Item，按顺序排列。

    Returns:
        与`history`等长的元组：被替换的位置是内容换成`NON_ANSWER_PLACEHOLDER`的Item副本（身份与
        状态不变），其余位置是原Item对象本身。
    """
    visible = list(history)
    for index, item in enumerate(visible[:-1]):
        # 先看后一条是不是提示：每次出站映射都会走到这里，形态判定只留给极少数候选。
        if _is_non_answer_notice(visible[index + 1]) and _is_structured_non_answer(item):
            placeholder = TextContent(kind="assistant_message", text=NON_ANSWER_PLACEHOLDER)
            visible[index] = item.model_copy(update={"content": placeholder})
    return tuple(visible)


def _is_non_answer_notice(item: Item) -> bool:
    """判断一个历史Item是否是“不是答复”类补发提示。

    Args:
        item: 模型历史中的一个Item。

    Returns:
        是`user_message`且正文以`_NON_ANSWER_NOTICES`中的任一提示开头时为True（完整模式附加的
        剩余调用次数在提示末尾，不影响开头匹配）；否则为False。
    """
    return (
        isinstance(item.content, TextContent)
        and item.content.kind == "user_message"
        and item.content.text.startswith(tuple(_NON_ANSWER_NOTICES.values()))
    )


def _is_structured_non_answer(item: Item) -> bool:
    """判断一个历史Item是否是可以换成占位的结构化乱码回复。

    Args:
        item: 模型历史中紧挨在“不是答复”类提示之前的Item。

    Returns:
        同时满足以下条件时为True：是`assistant_message`；正文比`NON_ANSWER_PLACEHOLDER`长（按
        Unicode 字符数），替换后出站输入只减不增；正文不含`HOST_RECORD_MARKERS`中的标记；去壳后的
        形态是`host_record`、`cut_off`或`call_as_text`。否则为False。
    """
    content = item.content
    if not isinstance(content, TextContent) or content.kind != "assistant_message":
        return False
    return (
        len(content.text) > len(NON_ANSWER_PLACEHOLDER)
        and not any(marker in content.text for marker in HOST_RECORD_MARKERS)
        and reply_shape(reply_text(content.text)) in ("host_record", "cut_off", "call_as_text")
    )
