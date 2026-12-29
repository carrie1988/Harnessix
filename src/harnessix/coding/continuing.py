"""模型没有做完就停下时，提示它继续。

没有调用工具的回复会结束一轮对话，但它不一定是答复：可能被截断、没有内容、把工具调用写成了文字，或者
只宣布了下一步。不处理的话，界面会显示“已完成”，实际什么也没有做。
"""

import json
import re
from collections.abc import Sequence
from typing import Any

from agentweft.adapters.conversation import this_turn
from agentweft.contracts import AgentWeftError, ErrorCode, Phase, Run
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import hook_config
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage

from harnessix.coding.chat import was_cut_off
from harnessix.coding.supervision import Turn, in_main_agent
from harnessix.protocol.tool_names import COMMANDS, EDITS, READS

# 提示的开头，据此识别已经发出的提示。
_MARK = "[Harnessix host notice] "
# 最后一次回复会作为本轮的结果，因此要求它是完整的答复，并保持用户指定的格式。
_FULL_ANSWER = "give your complete final answer in the format the user asked for"
# 回复达到输出上限而被截断。
_TRUNCATED = (
    f"{_MARK}Your last response reached the output token limit and was cut off, so nothing in it"
    " ran. Do not repeat it. Keep each response short, and split a large file or command into"
    " several smaller tool calls."
)
# 回复没有文字也没有工具调用。
_EMPTY = (
    f"{_MARK}Your last response had no text and no tool call, so nothing ran. If the task is"
    f" finished, {_FULL_ANSWER}. Otherwise continue with the next tool call."
)
# 把工具调用写成了正文。
_CALL_AS_TEXT = (
    f"{_MARK}Your last response was a tool call or a data record written as text, so nothing ran."
    " Make the call now through the tool interface. If the task is already complete,"
    f" {_FULL_ANSWER}."
)
# 只宣布了下一步，没有调用工具。
_ANNOUNCED = (
    f"{_MARK}Your last response announced a next step but had no tool call, so nothing ran and it"
    " would end the task. Make the tool calls for that step now. If the task is already complete,"
    f" {_FULL_ANSWER}."
)
# 准备结束，但还没有修改过文件。
_NOTHING_CHANGED = (
    f"{_MARK}Your last response had no tool call, so it would end the task, but the file tools have"
    " not changed any file yet. If the task still needs a code change, continue with tool calls. If"
    f" it is already complete, {_FULL_ANSWER}."
)
# 连续几次没有给出可用的回复后放弃。
_MAX_UNUSABLE = 2
# 一轮最多提示几次。没有用户时，提前结束会使整个任务作废，因此多提示几次。
_MAX_NOTICES, _MAX_NOTICES_STRICT = 2, 6

# 写在行首的工具调用标记；行内提到标记不算。
_CALL_MARKUP = re.compile(
    r"^[ \t]*(?:<\|?(?:tool_calls?|function_calls?|tool_use|invoke\b|function=)|\[TOOL_CALLS\])",
    re.MULTILINE | re.IGNORECASE,
)
# 整段正文以工具名称作标签；模型常把执行命令的工具写成 bash 或 shell。
_NAMED_TAG = re.compile(
    rf"<(?:{'|'.join(sorted(COMMANDS | READS | EDITS | {'bash', 'shell'}))})>", re.IGNORECASE
)
# JSON 记录中表示工具参数的字段。
_ARGUMENTS = frozenset({"arguments", "parameters", "input"})
# 包住整段正文的代码围栏。
_FENCE = re.compile(r"\A```[\w-]*[ \t]*\n|\n?```\Z")
# JSON 记录的开头，有的模型使用单引号。
_RECORD = re.compile(r"\[?\s*\{\s*[\"']")

# 宣布下一步时常见的开头，已转为小写。
_OPENINGS = (
    *("next step", "next,", "next i", "let me", "let's", "i'll", "i will", "i need to"),
    *("now i", "now let", "下一步", "接下来", "让我", "我将", "我先", "我需要", "现在我"),
)
# 首句中的破折号，后面的分句也可能宣布下一步。
_DASH = re.compile(r"——|\s[—–-]\s")
# 结尾句中第一人称的打算；“Let me know”等给用户的建议不算。
_INTENT = re.compile(
    r"\b(?:my next step|next,? i\b|let me(?! know)|let's|i'll|i will|i(?: a|')m going to"
    r"|i (?:(?:just|still|now|first|also|only) )*need\b)|让我|我将|我先|我需要|接下来我|下一步我",
    re.IGNORECASE,
)
# 正文以 JSON 结尾，是按要求给出的结果。
_ENDS_WITH_RECORD = re.compile(r"[}\]]\s*(?:```)?\Z")
# 句子之间的分隔。
_SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s+|\n+")


class Continuing(AgentMiddleware[Any, Any, Any]):
    """检查没有调用工具的回复，需要时让 Agent 继续。

    也用于子 Agent：它没有做完就返回时，主 Agent 得到的是半截结果。
    """

    def __init__(self, run: Run, turn: Turn, *, strict: bool) -> None:
        """指定所属的一轮对话。

        Args:
            run: 运行接口。
            turn: 共用对象。
            strict: 对主 Agent 从严检查：结尾句有打算、或还没有修改过文件，都要确认一次。用于没有
                用户的任务。
        """
        self.run = run
        self.turn = turn
        self.strict = strict

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """回复不是答复时，加入提示并回到模型。

        Args:
            state: 对话状态。
            runtime: 上游传入，没有使用。

        Returns:
            加入的提示与跳转目标；不需要提示时为 None。
        """
        main = in_main_agent()
        messages = this_turn(self.run, state) if main else state["messages"]
        reply = messages[-1]
        if not isinstance(reply, AIMessage) or reply.tool_calls:
            return None
        transcript = self.turn.transcript
        if transcript.wrapping_up:
            return None
        notice = self._notice(messages, reply, strict=self.strict and main)
        if notice is None:
            return None
        notice_id = transcript.identify(f"notice:{reply.id}")
        if main:
            await transcript.said(notice_id, notice, origin="harnessix")
        return {"messages": [HumanMessage(notice, id=str(notice_id))], "jump_to": "model"}

    def _notice(
        self, messages: Sequence[AnyMessage], reply: AIMessage, *, strict: bool
    ) -> str | None:
        """得出应当给出的提示。

        Args:
            messages: 本轮的消息，最后一条是回复。
            reply: 没有调用工具的回复。
            strict: 是否从严检查。

        Returns:
            提示；可以结束时为 None。

        Raises:
            AgentWeftError: 模型连续几次没有给出可用的回复。
        """
        asked = _consecutive_notices(messages[:-1])
        if unusable := _unusable(reply):
            if asked >= _MAX_UNUSABLE:
                text = "模型连续多次没有给出可用的回复：被截断、没有内容，或把工具调用写成了文字"
                raise AgentWeftError(ErrorCode.UPSTREAM_INVALID, text, phase=Phase.RESULT)
            return unusable
        limit = _MAX_NOTICES_STRICT if strict else _MAX_NOTICES
        transcript = self.turn.transcript
        last_step = transcript.steps >= transcript.task.limits.max_steps
        if asked or last_step or sum(_is_notice(message) for message in messages) >= limit:
            return None
        if announces_next_step(reply.text, closing=strict):
            return _ANNOUNCED
        return _NOTHING_CHANGED if strict and not _has_edited(messages) else None


def _unusable(reply: AIMessage) -> str | None:
    """检查回复是否无法当作答复。

    Args:
        reply: 没有调用工具的回复。

    Returns:
        对应的提示；可以当作答复时为 None。
    """
    if was_cut_off(reply.response_metadata):
        return _TRUNCATED
    text = reply.text.strip()
    if not text:
        return _EMPTY
    return _CALL_AS_TEXT if is_call_as_text(text) else None


def is_call_as_text(text: str) -> bool:
    """判断正文是否是写成文字的工具调用，包括没有写完或格式有误的。

    Args:
        text: 正文，不为空。

    Returns:
        行首有调用标记，以工具名称的标签开头，整段 JSON 中有工具名与参数，或以 JSON 记录开头却
        不完整时为 True。
    """
    if _CALL_MARKUP.search(text) or _NAMED_TAG.match(text):
        return True
    record = _FENCE.sub("", text)
    try:
        return _has_call(json.loads(record, strict=False))
    except json.JSONDecodeError as error:
        # 完整的 JSON 之后还有说明文字，是给用户的答复。
        return _RECORD.match(record) is not None and error.msg != "Extra data"
    except RecursionError:
        return False


def _has_call(value: object) -> bool:
    """在 JSON 中寻找工具调用。各家接口的消息格式不同，调用可能在任意一层。

    Args:
        value: JSON 的值。

    Returns:
        有一个对象同时带有工具名与参数时为 True。
    """
    if isinstance(value, dict):
        return ("name" in value and bool(_ARGUMENTS & {*value})) or _has_call([*value.values()])
    return isinstance(value, list) and any(_has_call(item) for item in value)


def announces_next_step(text: str, *, closing: bool) -> bool:
    """判断回复是否宣布了下一步，后面本应有工具调用。向用户提问、以 JSON 结尾的回复不算。

    Args:
        text: 正文。
        closing: 是否也检查最后一句。给用户的答复常以建议结尾，因此只在没有用户时检查。

    Returns:
        宣布了下一步为 True。
    """
    text = text.strip().replace("’", "'")
    if text.endswith(("?", "？")) or _ENDS_WITH_RECORD.search(text):
        return False
    clauses = _DASH.split(text.partition("\n")[0])
    return (
        text.endswith((":", "："))
        or any(clause.strip("*#>-_` ").lower().startswith(_OPENINGS) for clause in clauses)
        or (closing and _INTENT.search(_SENTENCE_END.split(text)[-1]) is not None)
    )


def _is_notice(message: AnyMessage) -> bool:
    """判断一条消息是否是本模块给出的提示。

    Args:
        message: 消息。

    Returns:
        是提示为 True。
    """
    return isinstance(message, HumanMessage) and message.text.startswith(_MARK)


def _consecutive_notices(messages: Sequence[AnyMessage]) -> int:
    """数出最近连续给出的提示，中间只隔着没有调用工具的回复。

    Args:
        messages: 本轮在最后一次回复之前的消息。

    Returns:
        次数。
    """
    count = 0
    for message in reversed(messages):
        if _is_notice(message):
            count += 1
        elif not isinstance(message, AIMessage) or message.tool_calls:
            break
    return count


def _has_edited(messages: Sequence[AnyMessage]) -> bool:
    """判断本轮是否成功修改过文件。

    Args:
        messages: 本轮的消息。

    Returns:
        修改过为 True。
    """
    return any(
        isinstance(message, ToolMessage) and message.name in EDITS and message.status == "success"
        for message in messages
    )
