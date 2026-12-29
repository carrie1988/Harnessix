"""把 dcode 的工具结果转换为对外的记录，并遮盖其中的密钥。"""

from collections.abc import Callable, Mapping
from typing import Any, Literal
from uuid import UUID

from langchain_core.messages import ToolMessage
from langgraph.types import Command

from harnessix.coding.actions import Nature
from harnessix.protocol.contracts import (
    PublicFailure,
    PublicPlanContent,
    PublicPlanStep,
    PublicToolResultContent,
)

# 错误说明与计划说明的字符上限，由协议规定。
_MAX_FAILURE, _MAX_PLAN_TEXT, _MAX_PLAN_STEPS = 2000, 2000, 32
# 命令超时后 deepagents 给出的退出码。
_TIMED_OUT = 124


def hide_secrets(result: ToolMessage | Command[Any], redact: Callable[[str], str]) -> None:
    """遮盖工具结果中的密钥，模型与记录都不会见到原文。

    Args:
        result: 工具结果，直接修改其中的消息。
        redact: 遮盖文字中的密钥。
    """
    if (message := _message_of(result)) is None:
        return
    if isinstance(message.content, str):
        message.content = redact(message.content)
        return
    for index, block in enumerate(message.content):
        if isinstance(block, str):
            message.content[index] = redact(block)
        elif isinstance(block.get("text"), str):
            message.content[index] = {**block, "text": redact(block["text"])}


def public_result(
    call_id: UUID, nature: Nature, result: ToolMessage | Command[Any], max_chars: int
) -> PublicToolResultContent:
    """生成一次调用的结果记录。

    Args:
        call_id: 调用在记录中的编号。
        nature: 工具的性质。
        result: 工具结果。
        max_chars: 输出最多保留多少字符。

    Returns:
        记录内容；命令的输出带有退出码。
    """
    message = _message_of(result)
    if message is None:
        return PublicToolResultContent(call_id=call_id, outcome="succeeded")
    text, code = message.text[:max_chars], _exit_code_of(message)
    failure = _failure_of(message, nature)
    return PublicToolResultContent(
        call_id=call_id,
        outcome=_outcome_of(failure),
        output=text if code is None else {"returncode": code, "output": text},
        error=failure,
    )


def _message_of(result: ToolMessage | Command[Any]) -> ToolMessage | None:
    """取出工具返回给模型的消息。

    Args:
        result: 工具结果；有的工具同时更新状态，消息在更新内容中。

    Returns:
        消息；没有消息时为 None。
    """
    if isinstance(result, ToolMessage):
        return result
    update = result.update if isinstance(result.update, Mapping) else {}
    found = [item for item in update.get("messages", []) if isinstance(item, ToolMessage)]
    return found[-1] if found else None


def succeeded(result: ToolMessage | Command[Any]) -> bool:
    """判断工具是否执行成功。

    Args:
        result: 工具结果。

    Returns:
        没有报告错误为 True。
    """
    message = _message_of(result)
    return message is None or message.status == "success"


def _exit_code_of(message: ToolMessage) -> int | None:
    """取出命令的退出码。

    Args:
        message: 工具结果。

    Returns:
        退出码；不是命令时为 None。
    """
    artifact = message.artifact
    code = artifact.get("exit_code") if isinstance(artifact, Mapping) else None
    return code if isinstance(code, int) else None


def _failure_of(message: ToolMessage, nature: Nature) -> PublicFailure | None:
    """得出调用失败的原因。命令的退出码不为 0 也算失败。

    Args:
        message: 工具结果。
        nature: 工具的性质。

    Returns:
        失败原因；成功时为 None。
    """
    artifact = message.artifact if isinstance(message.artifact, Mapping) else {}
    exit_code = _exit_code_of(message)
    if message.status == "success" and not exit_code:
        return None
    code = nature.failure
    if exit_code:
        code = "process_timeout" if exit_code == _TIMED_OUT else "process_nonzero_exit"
    code = str(artifact.get("failure", code))
    return PublicFailure(
        code=code,
        message=message.text[:_MAX_FAILURE],
        category="approval" if code == "approval_rejected" else "tool",
    )


def _outcome_of(failure: PublicFailure | None) -> Literal["succeeded", "failed", "unknown"]:
    """得出调用的结论。

    Args:
        failure: 失败原因。

    Returns:
        结论；不确定是否执行过时为 `unknown`。
    """
    if failure is None:
        return "succeeded"
    return "unknown" if failure.code == "unknown" else "failed"


def plan_of(result: ToolMessage | Command[Any]) -> PublicPlanContent | None:
    """从 `write_todos` 的结果取出计划。

    Args:
        result: 工具结果。

    Returns:
        计划；结果中没有计划时为 None。
    """
    update = result.update if isinstance(result, Command) else None
    todos = update.get("todos") if isinstance(update, Mapping) else None
    if not todos:
        return None
    steps = tuple(
        PublicPlanStep(
            step_id=str(index),
            description=item["content"][:_MAX_PLAN_TEXT] or "-",
            status=item["status"],
        )
        for index, item in enumerate(todos[:_MAX_PLAN_STEPS], start=1)
    )
    return PublicPlanContent(steps=steps)
