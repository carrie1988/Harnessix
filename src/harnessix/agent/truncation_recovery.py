"""不可用回复的恢复：回复没有工具调用、又不能当作答复时，宿主补发提示继续，而不是让Turn失败。

三种情况（ADR 0109第3、6、7版），显式开启后生效（产品默认开启）：

- 截断：回复在输出上限处中断。评测中模型偶尔在一步里写上万字的推导，用满输出上限后整题作废；
  思考模型也可能把输出额度全部用在推理上、正文一个字没有。
- 空回复：回复正常结束，却没有正文也没有工具调用。思考模型偶尔只推理、不作答就结束，
  往往发生在任务已经做完、只差一句总结的时候。
- 工具调用写成了正文：回复正常结束、没有工具调用，正文却是一次工具调用的文字形式
  （`<tool_call>`、`<function=…>`或带本步工具名的`{"name": …, "arguments": …}`）。此前它被当作
  最终答复，界面显示“已完成”，其实什么也没执行（Beta Issue #40）。

处理相同：

- 已有的正文照常作为助手消息落账（用量照常记账），本步不执行任何东西；
- 宿主以用户消息补发提示，说明发生了什么、要求继续，按Steering语义重入下一步；
- 连续最多补发两次（各情况合并计数）；第三次，或步骤与Token预算已用尽时，仍按原错误失败
  （工具调用写成正文时为`invalid_provider_output`，不再记为完成）。

被剩余预算压低的输出上限造成的截断仍归为预算耗尽（budget_capped_truncation），不在此恢复。
判定只读本Turn已持久化的补发Item，补发Item身份由Turn与步骤派生，重放确定；不新增事件类型。

另有一种情况单独处理（ADR 0171）：输出在工具调用中途用满上限。被截断的调用已按非法参数拒绝、
Turn照常继续（ADR 0109第5版），这里只补发一条说明：原因是输出上限，原样重发会再次被截断，
应拆成更小的调用。
它不计入连续补发次数，也从不使Turn失败；上面三种情况的补发计数与失败规则不受它影响。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID, uuid5

from harnessix.agent.completion_guard import host_notice_events
from harnessix.domain.errors import KernelError
from harnessix.models.contracts import ModelRequest, ResponseCompleted
from harnessix.thread.models import EventDraft, Turn

# 身份串沿用第3版的名字：已持久化的补发Item由它派生，改名会使重放得到不同的Item。
TRUNCATION_RECOVERY_VERSION = "harnessix.truncation-recovery/v1"
# “工具调用被输出上限截断”说明Item的身份串（ADR 0171）；与上面的身份串不同，两类Item互不相交。
# 已持久化的说明Item由它派生，改名会使重放得到不同的Item。
TRUNCATED_CALL_NOTICE_VERSION = "harnessix.truncated-tool-call-notice/v1"
# 截断、空回复、工具调用写成正文三种情况合并计数的连续补发上限（次）；前面连续两步都补发过时，
# 第三次按原错误失败，避免模型反复给出不可用的回复时无限补发（ADR 0109）。
MAX_CONSECUTIVE_RECOVERY_NOTICES = 2

# 可补发提示继续的回复情况：`truncated`在输出上限处中断；`empty`正常结束却没有正文和工具调用；
# `tool_call_text`正常结束、正文是一次工具调用的文字形式；`truncated_call`输出在工具调用中途用满
# 上限（只补发说明，不计入连续次数，也不使Turn失败）。由`settle_reply`给出，`ModelSampler`使用。
RecoverableReply = Literal["truncated", "empty", "tool_call_text", "truncated_call"]

# 发给模型的英文提示：回复被输出上限截断、什么都没执行，要求写短并把长内容经工具写进文件。
TRUNCATED_REPLY_NOTICE = (
    "[Harnessix host notice] Your last response reached the output token limit and was cut off "
    "before it finished, so nothing in it ran. Do not repeat it. Keep each response short: state "
    "your current hypothesis or next step in one or two lines, then make the tool calls, and put "
    "long material such as scripts into files through tool calls instead of the reply."
)
# 发给模型的英文提示：回复为空、什么都没执行；已完成就给出简短总结，否则继续调用工具。
EMPTY_REPLY_NOTICE = (
    "[Harnessix host notice] Your last response was empty: it had no text and no tool call, so "
    "nothing ran. If the task is finished, reply now with a short final summary of what you did "
    "and the result. Otherwise continue with the next tool call."
)
# 发给模型的英文说明：工具调用写到一半被输出上限截断、没有执行，不要原样重发，改成更小的调用。
TRUNCATED_CALL_NOTICE = (
    "[Harnessix host notice] Your last response reached the output token limit while it was "
    "still writing a tool call, so that call was cut off and not executed (its result says the "
    "arguments were not valid JSON). Do not send the same call again: it would be cut off again. "
    "Split the work into smaller calls, for example put fewer files in one patch call, or write a "
    "large file in several smaller edits."
)
# 发给模型的英文提示：工具调用被写成了正文、没有执行，请经工具调用接口重发。
TOOL_CALL_TEXT_NOTICE = (
    "[Harnessix host notice] Your last response wrote a tool call as plain text instead of "
    "calling the tool, so nothing ran. Do not repeat it as text. Make the call through the "
    "tool-calling interface. If the task is already finished, reply with a short final summary "
    "and no tool call text."
)
# 计入连续次数的三种情况 → 对应的补发提示；`truncated_call`不在其中，由`recovery_notice_events`
# 单独处理。
_NOTICES: dict[RecoverableReply, str] = {
    "truncated": TRUNCATED_REPLY_NOTICE,
    "empty": EMPTY_REPLY_NOTICE,
    "tool_call_text": TOOL_CALL_TEXT_NOTICE,
}
# 停止原因不是`completed`或`tool_calls`、且不可恢复时的错误消息；错误码是`provider_`加停止原因。
_NOT_COMPLETED = "模型未正常完成"
# 既没有工具调用也没有正文、且不可恢复时的错误码与消息。
_NO_CONTENT = ("invalid_provider_output", "模型响应没有语义内容")
# 补发次数或预算用尽时，三种情况各自按原有的错误失败：情况 → (错误码, 消息)。
_UNRECOVERED: dict[RecoverableReply, tuple[str, str]] = {
    "truncated": ("provider_max_output_tokens", _NOT_COMPLETED),
    "empty": _NO_CONTENT,
    "tool_call_text": ("invalid_provider_output", "模型把工具调用写成了正文，没有执行"),
}
# 工具调用的文字标记：Hermes/Qwen的<tool_call>（含<previous_tool_call>）、<function=…>与
# </function>、Anthropic的<invoke name=…>、部分模型的<|tool_call…|>。只在同时提到本步工具名时算数。
_TOOL_CALL_MARKUP = re.compile(
    r"<\s*/?\s*(?:previous_)?tool_call\b|<\s*function\s*=|<\s*/\s*function\s*>"
    r"|<\s*invoke\s+name\s*=|<\|tool_call",
    re.IGNORECASE,
)


class _Text(Protocol):
    """一个正文块：本模块只读取它的文本（`model_text`里的正文块满足这个协议）。"""

    @property
    def text(self) -> str:
        """正文块目前累计的文本。"""
        ...


class StepTexts(Protocol):
    """一个模型步骤已收到的正文块与请求（model_text.ModelTextPublication）。

    `settle_reply`通过它取得本步正文与本步可执行的工具，不依赖正文发布的其他细节。
    """

    @property
    def items(self) -> Mapping[str, _Text]:
        """本次尝试的正文块，按Provider的`content_id`索引，顺序即收到的顺序。"""
        ...

    @property
    def request(self) -> ModelRequest:
        """本步的模型请求；其中的`tools`是本步可执行的工具。"""
        ...


@dataclass(frozen=True, slots=True)
class Reply:
    """一个模型步骤的正文与本步可调用的工具名（用于认出写成正文的工具调用）。

    由`Reply.of`在响应终态时构造，只在一次判定内使用。
    """

    # 本步全部正文块按收到顺序拼接的文本；没有正文时为空串。
    text: str
    # 本步可执行工具的名字（原名，线上别名由`_wire_forms`推导）；默认空元组，
    # 此时不判定写成正文的调用。
    tool_names: tuple[str, ...] = ()

    @property
    def has_text(self) -> bool:
        """正文是否非空；只含空白的正文也算有正文。"""
        return bool(self.text)

    @classmethod
    def of(cls, texts: StepTexts) -> Reply:
        """从一个模型步骤已收到的正文块与请求构造回复。

        Args:
            texts: 本步的正文发布投影。

        Returns:
            正文是各正文块文本按顺序拼接的结果，工具名取自`texts.request.tools`。
        """
        text = "".join(item.text for item in texts.items.values())
        return cls(text, tuple(definition.name for definition in texts.request.tools))


def tool_call_written_as_text(reply: Reply) -> bool:
    """判断正文是否是一次工具调用的文字形式：带本步工具名的name/arguments对象，或工具调用标记加工具名。

    判定规则（任一成立即为True）：
    1. 正文里有`"name": "<工具名>", "arguments":`（或`"parameters":`）这样的片段，工具名是本步
       可执行工具的原名或线上别名；
    2. 正文里有`_TOOL_CALL_MARKUP`中的任一标记，并且出现了本步任一工具名。
    只提到工具名、没有调用结构的正文不算，避免把正常的说明文字误判为调用。

    Args:
        reply: 本步的回复。

    Returns:
        符合上述规则时为True；本步没有可执行工具或正文为空时为False。
    """
    names = _wire_forms(reply.tool_names)
    if not names or not reply.text:
        return False
    for name in names:
        call = r'"name"\s*:\s*"' + re.escape(name) + r'"\s*,\s*"(?:arguments|parameters)"\s*:'
        if re.search(call, reply.text):
            return True
    return bool(_TOOL_CALL_MARKUP.search(reply.text)) and any(n in reply.text for n in names)


def _wire_forms(names: Iterable[str]) -> set[str]:
    """列出工具名的原名与线上别名（不合法字符换成下划线，如exec_command.shell→exec_command_shell）。

    Args:
        names: 工具原名。

    Returns:
        原名与别名的集合；空串不放入集合。
    """
    return {form for name in names for form in (name, re.sub(r"[^A-Za-z0-9_-]", "_", name)) if form}


def recovery_notice_item_id(turn_id: UUID, step: int) -> UUID:
    """生成第step个模型步骤补发提示的稳定身份；一步至多补发一次，三种情况共用同一身份。

    Args:
        turn_id: 当前Turn。
        step: 回复不可用的模型步骤号。

    Returns:
        `uuid5(turn_id, "harnessix.truncation-recovery/v1:<step>")`；同一Turn与步骤总是得到
        同一身份。
    """
    return uuid5(turn_id, f"{TRUNCATION_RECOVERY_VERSION}:{step}")


def truncated_call_notice_item_id(turn_id: UUID, step: int) -> UUID:
    """生成第step步“工具调用被输出上限截断”说明的稳定身份；与补发身份互不相交，不计入连续次数。

    Args:
        turn_id: 当前Turn。
        step: 工具调用被截断的模型步骤号。

    Returns:
        `uuid5(turn_id, "harnessix.truncated-tool-call-notice/v1:<step>")`。
    """
    return uuid5(turn_id, f"{TRUNCATED_CALL_NOTICE_VERSION}:{step}")


def recovery_notice(turn: Turn, step: int, reply: RecoverableReply) -> str | None:
    """决定第step步的回复不可用时应补发的提示；None表示不再恢复，按原错误失败。

    流程：
    1. 从第`step - 1`步往前数，连续有补发Item（`recovery_notice_item_id`）的步骤数；
    2. 连续次数已达`MAX_CONSECUTIVE_RECOVERY_NOTICES`，或模型步骤数、累计Token用量已达预算时
       返回None；
    3. 否则返回该情况对应的提示。
    判定只读本Turn已持久化的Item，重放得到相同结论。

    Args:
        turn: 当前Turn的持久投影。
        step: 回复不可用的模型步骤号，从 1 开始。
        reply: 回复情况，取`truncated`、`empty`或`tool_call_text`之一。

    Returns:
        应补发的英文提示；不再恢复时为None。
    """
    item_ids = {item.item_id for item in turn.items}
    # 紧邻本步之前、连续补发过提示的步骤数。
    consecutive = 0
    while (
        consecutive < step - 1
        and recovery_notice_item_id(turn.turn_id, step - 1 - consecutive) in item_ids
    ):
        consecutive += 1
    if (
        consecutive >= MAX_CONSECUTIVE_RECOVERY_NOTICES
        or turn.model_steps >= turn.budget.max_steps
        or turn.usage.total_tokens >= turn.budget.max_tokens
    ):
        return None
    return _NOTICES[reply]


def recovery_notice_events(turn: Turn, step: int, reply: RecoverableReply) -> list[EventDraft]:
    """生成第step步补发提示的事件；补发次数或预算用尽时按该情况原有的错误失败。

    `truncated_call`总是补发`TRUNCATED_CALL_NOTICE`，不检查次数与预算；其余三种情况按
    `recovery_notice`判定。

    Args:
        turn: 当前Turn的持久投影。
        step: 回复不可用的模型步骤号。
        reply: 回复情况（`RecoverableReply`）。

    Returns:
        一条已完成用户消息Item的开始与结束两个事件草稿（见`host_notice_events`）。

    Raises:
        KernelError: 不再恢复时按该情况的原错误抛出：`truncated`为`provider_max_output_tokens`，
            `empty`与`tool_call_text`为`invalid_provider_output`。
    """
    if reply == "truncated_call":
        item_id = truncated_call_notice_item_id(turn.turn_id, step)
        return host_notice_events(turn.turn_id, item_id, TRUNCATED_CALL_NOTICE)
    notice = recovery_notice(turn, step, reply)
    if notice is None:
        raise KernelError(*_UNRECOVERED[reply])
    return host_notice_events(turn.turn_id, recovery_notice_item_id(turn.turn_id, step), notice)


def recovery_switch(value: object) -> bool:
    """校验截断恢复的运行时开关：只接受字面布尔值；默认关闭时不可用的回复仍按原错误失败。

    Args:
        value: `AgentRuntime`构造参数`recover_truncated_replies`的原值。

    Returns:
        原样返回的布尔值。

    Raises:
        KernelError: `invalid_runtime_configuration`，值不是`bool`（整数`0`、`1`也拒绝）。
    """
    if type(value) is not bool:
        raise KernelError("invalid_runtime_configuration", "截断恢复开关必须是布尔值")
    return value


def recoverable_reply(
    finish_reason: str, call_ids: object, reply: Reply, enabled: bool
) -> RecoverableReply | None:
    """没有任何工具调用的步骤里，可以补发提示继续的回复属于哪种情况（仅在开启时）。

    以输出上限结束的是截断，有没有正文都算；正常结束却没有正文的是空回复；正常结束、正文是
    一次工具调用的文字形式的是写成正文的工具调用。截断的工具调用仍按ADR 0109第2节处理。

    Args:
        finish_reason: 响应终态`ResponseCompleted.finish_reason`的停止原因，取值为`completed`、
            `tool_calls`、`max_output_tokens`、`content_filter`、`cancelled`、`unknown`之一。
        call_ids: 本步收到的Provider调用身份集合；非空表示本步有工具调用，此时不恢复。
        reply: 本步的回复。
        enabled: 截断恢复开关（`RuntimeOptions.recover_truncated_replies`）。

    Returns:
        `truncated`、`empty`或`tool_call_text`；开关关闭、本步有工具调用、停止原因是其他值，或
        回复可以正常作为答复时为None。
    """
    if not enabled or call_ids:
        return None
    if finish_reason == "max_output_tokens":
        return "truncated"
    if finish_reason != "completed":
        return None
    if not reply.has_text:
        return "empty"
    return "tool_call_text" if tool_call_written_as_text(reply) else None


def settle_reply(
    completed: ResponseCompleted, call_ids: object, texts: StepTexts, recovery_enabled: bool
) -> RecoverableReply | None:
    """判定一个模型步骤的终态：回复可用时返回None，可补发提示继续时返回其情况，否则失败。

    流程（依次检查，先成立的先生效）：
    1. 停止原因不是`completed`或`tool_calls`且不可恢复：抛出`provider_<停止原因>`；
    2. 有工具调用与停止原因是否为`tool_calls`不一致：抛出`invalid_provider_output`；
    3. 没有工具调用、没有正文且不可恢复：抛出`invalid_provider_output`；
    4. 恢复开启且响应标记了工具调用被输出上限截断：返回`truncated_call`；
    5. 否则返回`recoverable_reply`的判定（None表示回复可用）。

    Args:
        completed: Provider的响应终态。
        call_ids: 本步收到的Provider调用身份集合；按真值判断有没有工具调用。
        texts: 本步的正文发布投影。
        recovery_enabled: 截断恢复开关。

    Returns:
        None表示回复可用；否则是可补发提示继续的情况（`RecoverableReply`）。

    Raises:
        KernelError: 上述第 1 到 3 步的错误。
    """
    finish_reason = completed.finish_reason
    reply = Reply.of(texts)
    has_text = reply.has_text
    recovery = recoverable_reply(finish_reason, call_ids, reply, recovery_enabled)
    if finish_reason not in {"completed", "tool_calls"} and not recovery:
        raise KernelError("provider_" + finish_reason, _NOT_COMPLETED)
    if bool(call_ids) != (finish_reason == "tool_calls"):
        raise KernelError("invalid_provider_output", "停止原因与 Tool Call 不一致")
    if not call_ids and not has_text and not recovery:
        raise KernelError(*_NO_CONTENT)
    if recovery_enabled and completed.tool_call_truncated:
        return "truncated_call"
    return recovery
