"""监督 dcode 的每一步：记录模型调用与工具调用，执行本轮限额，在需要时请用户审批。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from agentweft.adapters.governed import delegate_name
from agentweft.contracts import AgentWeftError, ErrorCode, Phase
from deepagents_code._constants import THREAD_ID_MESSAGE_SOURCE
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.tool_search import DISPATCH_TOOL_NAME
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, ToolCall, ToolMessage
from langchain_core.tools import ToolException
from langgraph.config import get_config
from langgraph.types import Command

from harnessix.coding.actions import Nature, Rules, shown_arguments
from harnessix.coding.arguments import repaired_object
from harnessix.coding.deadline import Deadline
from harnessix.coding.desk import Desk
from harnessix.coding.edits import Edit, preview
from harnessix.coding.machine import Machine
from harnessix.coding.previews import Preview, current_preview
from harnessix.coding.records import Records
from harnessix.coding.results import hide_secrets, plan_of, public_result, succeeded
from harnessix.coding.tool_paths import from_tool_path, to_tool_path
from harnessix.coding.transcript import Transcript, fingerprint
from harnessix.coding.undo import undoing
from harnessix.protocol.contracts import (
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicTextContent,
    PublicToolCallContent,
)
from harnessix.protocol.tool_names import EDITS, READS, UNDO

# 审批规则的版本，规则变化时更新，写入每个审批请求。
POLICY_VERSION = "harnessix.approval/v3"
# 工具接口的版本，写入每次工具调用。
_TOOL_VERSION = "dcode"
# 上次执行中断、结果不明时告诉模型的内容。
_INTERRUPTED = "上次执行在中途中断，不确定是否已经完成。请先检查现状，再决定是否重做。"
# 模型调用了没有提供给它的工具。不能请用户批准一次无法执行的调用。
_NOT_OFFERED = "现在没有这个工具，不要再调用它，请改用提供的工具。"
# 文件工具中表示路径的参数。
_PATHS = ("file_path", "path")
# 用户要求收尾后仍然提出的修改与命令得到的结果。
_WRAPPING_UP = "用户已要求收尾，这次调用没有执行；请直接给出最终总结"

type ModelHandler = Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]]
type ToolHandler = Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]]


def in_main_agent() -> bool:
    """判断当前代码是否由主 Agent 执行。中间件同时装在子 Agent 上，有些行为只属于主 Agent。

    Returns:
        不在子 Agent 中为 True。
    """
    return delegate_name(get_config().get("metadata", {})) is None


@dataclass(frozen=True, slots=True)
class Turn:
    """一轮对话执行期间共用的对象。

    Attributes:
        transcript: 记录。
        deadline: 执行时限。
        desk: 进程内登记处。
        records: 需要保存的附属内容。
        machine: 本机环境。
        rules: 工具的性质。
    """

    transcript: Transcript
    deadline: Deadline
    desk: Desk
    records: Records
    machine: Machine
    rules: Rules


class ModelSupervision(AgentMiddleware[Any, Any, Any]):
    """记录每次模型调用，并限制次数。子 Agent 的调用也计入次数与用量。"""

    def __init__(self, turn: Turn) -> None:
        """指定所属的一轮对话。

        Args:
            turn: 共用对象。
        """
        self.turn = turn

    async def awrap_model_call(
        self, request: ModelRequest[Any], handler: ModelHandler
    ) -> ModelResponse[Any]:
        """执行一次模型调用，前后写入记录。

        Args:
            request: 模型调用。
            handler: 执行模型调用。

        Returns:
            模型的回复。

        Raises:
            AgentWeftError: 模型调用次数已经达到上限，或一次给出的工具调用过多。
        """
        transcript, limits = self.turn.transcript, self.turn.transcript.task.limits
        if transcript.steps >= limits.max_steps:
            raise _exhausted(f"模型调用次数达到上限 {limits.max_steps}")
        transcript.steps += 1
        step, main = transcript.steps, in_main_agent()
        reply_id = transcript.identify(f"reply:{step}")
        if main:
            await transcript.state("calling_model")
        task = transcript.task
        shown = Preview(self.turn.desk, task.thread_id, task.turn_id, step, reply_id)
        token = current_preview.set(shown if main else None)
        try:
            response = await handler(_without_thread_id(request))
        finally:
            shown.close()
            current_preview.reset(token)
        for message in response.result:
            if isinstance(message, AIMessage):
                await self._record(message, reply_id if main else None)
        await transcript.usage(step)
        return response

    async def _record(self, message: AIMessage, reply_id: UUID | None) -> None:
        """写入模型的回复与它要求的工具调用。

        Args:
            message: 模型的回复。
            reply_id: 正文的编号；为 None 时不写入正文，用于子 Agent。
        """
        transcript = self.turn.transcript
        calls = [_forwarded(call) for call in message.tool_calls]
        if reply_id and (text := message.text):
            content = PublicTextContent(kind="assistant_message", text=text)
            await transcript.item(reply_id, content)
        limit = transcript.task.limits.max_tool_calls_per_step
        if len(calls) > limit:
            raise _exhausted(f"模型一次给出 {len(calls)} 个工具调用，超过上限 {limit}")
        for call in calls:
            nature = self.turn.rules.of(call["name"])
            await transcript.call(
                PublicToolCallContent(
                    call_id=call_id_of(transcript, message, call["id"]),
                    tool=nature.name,
                    tool_version=_TOOL_VERSION,
                    effect_class=nature.effect,
                    arguments=shown_arguments(call["args"]),
                    requires_approval=nature.approval is not None,
                )
            )
        if calls and reply_id:
            await transcript.state("executing_tools")


def _forwarded(call: ToolCall) -> ToolCall:
    """还原经转发工具调用的 MCP 工具，让用户看到真正的工具与参数。

    dcode 让模型先查找 MCP 工具，再用转发工具调用；执行之前由它换回真正的工具。

    Args:
        call: 模型要求的调用。

    Returns:
        对 MCP 工具的调用；不是转发，或参数无法读取时原样返回。
    """
    if call["name"] != DISPATCH_TOOL_NAME:
        return call
    name, given = call["args"].get("name"), call["args"].get("arguments") or {}
    arguments = repaired_object(given) if isinstance(given, str) else given
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return call
    return ToolCall(name=name, args=arguments, id=call["id"])


def _without_thread_id(request: ModelRequest[Any]) -> ModelRequest[Any]:
    """去掉 dcode 加在对话最前面的线程编号。

    框架每轮使用不同的线程，编号一变，模型服务就无法复用整段历史的缓存；编号对模型也没有用处。

    Args:
        request: 模型请求。

    Returns:
        去掉编号的请求。
    """
    kept = [
        message
        for message in request.messages
        if message.additional_kwargs.get("lc_source") != THREAD_ID_MESSAGE_SOURCE
    ]
    return request.override(messages=kept)


def call_id_of(transcript: Transcript, message: AIMessage, tool_call_id: str | None) -> UUID:
    """推导一次工具调用的编号。有的模型服务在不同回复中使用相同的调用编号，因此加上消息编号。

    Args:
        transcript: 本轮记录。
        message: 要求这次调用的回复。
        tool_call_id: 模型给出的调用编号。

    Returns:
        编号，重新执行时相同。
    """
    return transcript.identify(f"{message.id}:{tool_call_id}")


class ToolSupervision(AgentMiddleware[Any, Any, Any]):
    """记录每次工具调用的结果，在执行前请用户审批，并保证有副作用的调用不会自动重做。"""

    def __init__(self, turn: Turn, *, read_timeout_s: int | None) -> None:
        """指定所属的一轮对话。

        Args:
            turn: 共用对象。
            read_timeout_s: 一次读取或搜索最多多久；None 表示不另外限制。
        """
        self.turn = turn
        self._read_timeout_s = read_timeout_s
        # 一次只请用户决定一件事；修改文件时还保证预览、审批与写入之间没有其他修改。
        self._deciding = asyncio.Lock()

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: ToolHandler
    ) -> ToolMessage | Command[Any]:
        """执行一次工具调用，前后写入记录。

        Args:
            request: 工具调用。
            handler: 执行工具。

        Returns:
            工具的结果；被拒绝时为给模型的说明。
        """
        name, transcript = request.tool_call["name"], self.turn.transcript
        if name in READS | EDITS:
            request = _in_workspace(request, self.turn.machine.boundary.workspace)
        call = _Call(request, _requested_by(transcript, request), self.turn.rules.of(name))
        if request.tool is None and call.nature.approval:
            result: ToolMessage | Command[Any] = call.refused(_NOT_OFFERED, "tool_unavailable")
        elif name in EDITS:
            async with self._deciding:
                result = await self._edit(call, handler)
        elif call.nature.approval:
            async with self._deciding:
                refusal = await self._ask(call, None)
            result = refusal or await self._execute(call, handler)
        else:
            result = await self._execute(call, handler)
        hide_secrets(result, self.turn.transcript.redact)
        await self._record(call, result)
        return result

    async def _edit(self, call: _Call, handler: ToolHandler) -> ToolMessage | Command[Any]:
        """修改一个文件：先给用户看差异，批准后再写入。

        Args:
            call: 调用。
            handler: 执行工具。

        Returns:
            工具结果。
        """
        edit = await _planned(self.turn, call)
        if edit and (refusal := await self._ask(call, edit)):
            return refusal
        if await _planned(self.turn, call) != edit:
            return call.refused("文件在审批期间被修改过，请重新读取再修改", "stale_edit")
        result = await self._execute(call, handler)
        if edit and succeeded(result) and call.nature.name != UNDO:
            await self.turn.records.save_edit(self.turn.transcript.task.turn_id, call.id, edit)
        return result

    async def _execute(self, call: _Call, handler: ToolHandler) -> ToolMessage | Command[Any]:
        """执行工具。有副作用的调用先登记，任务中断后重新执行时不再重做。

        MCP 调用发出后，取消只是不再等待，服务可能已经执行，因此记为结果不明；命令则会被终止。

        Args:
            call: 调用。
            handler: 执行工具。

        Returns:
            工具结果。
        """
        if self.turn.transcript.wrapping_up and (call.nature.once or call.nature.approval):
            return call.refused(_WRAPPING_UP, "tool_wrap_up_requested")
        turn_id = self.turn.transcript.task.turn_id
        if call.nature.once and not await self.turn.records.begin(turn_id, call.id):
            return call.refused(_INTERRUPTED, "unknown")
        limit = asyncio.timeout(self._read_timeout_s if call.nature.name in READS else None)
        try:
            async with limit:
                return await handler(call.request)
        except asyncio.CancelledError:
            if call.nature.once and call.nature.approval == "tool":
                self.turn.transcript.uncertain.add(call.id)
            raise
        except TimeoutError:
            if not limit.expired():
                raise
            advice = f"超过 {self._read_timeout_s} 秒没有完成，请缩小范围后再试"
            return call.refused(advice, "tool_timeout")

    async def _ask(self, call: _Call, edit: Edit | None) -> ToolMessage | None:
        """请用户审批，等待期间不计执行时长。

        Args:
            call: 调用。
            edit: 修改文件时的改动。

        Returns:
            用户拒绝或已经要求收尾时，返回给模型的结果；批准时为 None。
        """
        transcript = self.turn.transcript
        if transcript.wrapping_up:
            return call.refused(_WRAPPING_UP, "tool_wrap_up_requested")
        assert call.nature.approval is not None
        subject = {
            "tool": call.nature.name,
            "arguments": call.request.tool_call["args"],
            "before": edit.before if edit else None,
        }
        workspace = self.turn.machine.boundary.workspace
        thread_id = transcript.task.thread_id
        content = PublicApprovalRequestContent(
            approval_type=call.nature.approval,
            approval_id=transcript.identify(f"approval:{call.id}"),
            call_id=call.id,
            request_fingerprint=fingerprint(subject),
            policy_version=POLICY_VERSION,
            diff_artifact=await self.turn.records.save_diff(thread_id, edit, workspace)
            if edit
            else None,
        )
        decision = await self._decision(content)
        if decision.outcome == "approved":
            return None
        reason = f"：{decision.reason}" if decision.reason else "，没有说明原因"
        return call.refused(f"用户拒绝了这次调用{reason}", "approval_rejected")

    async def _decision(self, content: PublicApprovalRequestContent) -> PublicApprovalDecision:
        """发出审批请求并等待决定。

        Args:
            content: 审批请求。

        Returns:
            用户的决定。
        """
        transcript, item_id = self.turn.transcript, content.approval_id
        # 先登记再公布，客户端看到请求时一定可以回答。
        with self.turn.desk.asking(content.approval_id, content.request_fingerprint) as answer:
            await transcript.started(item_id, content)
            await transcript.state("waiting_approval")
            with self.turn.deadline.paused():
                decision = await answer
            await transcript.item(item_id, content.model_copy(update={"decision": decision}))
            await transcript.state("executing_tools")
        return decision

    async def _record(self, call: _Call, result: ToolMessage | Command[Any]) -> None:
        """写入工具结果；计划另外写成一条计划记录。

        Args:
            call: 调用。
            result: 工具结果。
        """
        transcript = self.turn.transcript
        limit = transcript.task.limits.max_output_chars
        content = public_result(call.id, call.nature, result, limit)
        await transcript.result(content, status="failed" if content.error else "completed")
        if in_main_agent() and (plan := plan_of(result)):
            await transcript.item(transcript.identify(f"plan:{call.id}"), plan)


@dataclass(frozen=True, slots=True)
class _Call:
    """一次工具调用。

    Attributes:
        request: dcode 的调用请求。
        id: 在记录中的编号。
        nature: 工具的性质。
    """

    request: ToolCallRequest
    id: UUID
    nature: Nature

    def refused(self, reason: str, code: str) -> ToolMessage:
        """生成“没有执行”的结果。

        Args:
            reason: 告诉模型的原因。
            code: 写入记录的错误码。

        Returns:
            工具结果。
        """
        call = self.request.tool_call
        return ToolMessage(
            reason,
            name=call["name"],
            tool_call_id=str(call["id"]),
            status="error",
            artifact={"failure": code},
        )


def _in_workspace(request: ToolCallRequest, workspace: Path) -> ToolCallRequest:
    """把路径改为文件工具接受的绝对路径。dcode 会把 `src/a.py` 当作 `/src/a.py`。

    Args:
        request: 文件工具的调用请求。
        workspace: 工作区。

    Returns:
        调用请求；其他参数不变。
    """
    call, arguments = request.tool_call, request.tool_call["args"]
    paths = {
        name: to_tool_path(workspace / from_tool_path(value))
        for name in _PATHS
        if isinstance(value := arguments.get(name), str) and not value.startswith("~")
    }
    return request.override(tool_call={**call, "args": {**arguments, **paths}})


def _requested_by(transcript: Transcript, request: ToolCallRequest) -> UUID:
    """找到要求这次调用的回复，得出调用的编号。

    Args:
        transcript: 本轮记录。
        request: 调用请求。

    Returns:
        编号，与模型回复时写入的相同。
    """
    wanted = request.tool_call["id"]
    for message in reversed(request.state["messages"]):
        if isinstance(message, AIMessage) and any(
            call["id"] == wanted for call in message.tool_calls
        ):
            return call_id_of(transcript, message, wanted)
    raise RuntimeError("工具调用没有对应的模型回复")


async def _planned(turn: Turn, call: _Call) -> Edit | None:
    """算出一次修改文件的调用会带来的改动，不写入文件。

    Args:
        turn: 本轮共用的对象。
        call: 调用。

    Returns:
        改动；为 None 的含义见 `preview`。
    """
    arguments = call.request.tool_call["args"]
    if call.nature.name != UNDO:
        return await asyncio.to_thread(preview, turn.machine, call.nature.name, arguments)
    path, thread_id = str(arguments.get("file_path", "")), turn.transcript.task.thread_id
    try:
        saved = await undoing(turn.machine, turn.records, thread_id, path)
    except ToolException:
        return None
    return saved.edit.reversed()


def _exhausted(message: str) -> AgentWeftError:
    """生成限额用完的错误。

    Args:
        message: 说明。

    Returns:
        错误。
    """
    return AgentWeftError(ErrorCode.BUDGET_EXHAUSTED, message, phase=Phase.RESULT)
