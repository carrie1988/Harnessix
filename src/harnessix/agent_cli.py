"""实现驱动公共Agent Protocol的薄命令行客户端。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Literal, Protocol, cast
from uuid import UUID

from pydantic import JsonValue

from harnessix.protocol.contracts import (
    ApprovalRespondParams,
    EventsNextResult,
    ItemPublicEvent,
    PublicApprovalDecision,
    PublicApprovalRequestContent,
    PublicBudget,
    PublicEvent,
    PublicItem,
    PublicItemDelta,
    PublicPlanContent,
    PublicQuestionAnswerContent,
    PublicQuestionRequestContent,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolResultContent,
    QuestionRespondParams,
    ThreadView,
    TurnStatePublicEvent,
    TurnView,
)
from harnessix.protocol.delta_streams import is_reasoning_delta
from harnessix.sdk.agent_client import AgentClient, AgentSDKError, SubprocessAgentTransport
from harnessix.sdk.approval_response import respond_approval_or_close_expired
from harnessix.sdk.event_pages import read_event_page

# Turn的终态；最新Turn到达其中之一时停止跟随。
_TERMINAL_TURN_STATUSES = {"completed", "failed", "cancelled", "interrupted"}

# 审批决定：`approved`批准，`rejected`拒绝；与协议`PublicApprovalDecision.outcome`取值相同。
ApprovalOutcome = Literal["approved", "rejected"]
# 按审批内容与对应工具名给出决定；返回None表示交给人工交互确认。
ApprovalPolicy = Callable[[PublicApprovalRequestContent, str | None], ApprovalOutcome | None]


# 宿主系统策略（如本机沙箱内命令）在审批发布后随即自动决定；先等这段时间再交给人，避免抢答。
# 单位秒：3 秒。
SYSTEM_DECISION_GRACE_SECONDS = 3.0


def _is_in_grace_period(pending_since: dict[UUID, float], approval_id: UUID) -> bool:
    """首次看到该待审批项后的宽限期内返回True。

    Args:
        pending_since: 审批标识到首次看到它的单调时钟时刻（秒）；本函数在首次调用时登记。
        approval_id: 待审批项的标识。

    Returns:
        距首次看到不足`SYSTEM_DECISION_GRACE_SECONDS`秒时返回True，否则返回False。
    """
    seen = pending_since.setdefault(approval_id, time.monotonic())
    return time.monotonic() - seen < SYSTEM_DECISION_GRACE_SECONDS


def _choose_event_wait_milliseconds(turn: object) -> int:
    """等待人工或系统决定时缩短事件等待，以便宽限期结束后及时提示。

    Args:
        turn: 最新Turn的视图；只读取它的`status`属性。

    Returns:
        `status`是`waiting_approval`或`waiting_input`时为 1000 毫秒，否则为 30000 毫秒。
    """
    return (
        1_000 if getattr(turn, "status", None) in {"waiting_approval", "waiting_input"} else 30_000
    )


# 审批提示里其余参数的JSON最多显示的字符数（Unicode字符数）：2000；命令与理由总是完整显示。
_APPROVAL_ARGUMENTS_CHARS = 2000


def approval_prompt(items: Mapping[UUID, PublicItem], request: PublicApprovalRequestContent) -> str:
    """审批提示本身写明要批准什么：工具、完整命令与理由、要修改的文件（Beta Issue #26）。

    此前提示只有“批准该操作？[y/N]”，`--quiet`下终端完全看不到将在沙箱外执行的命令。
    这些文本来自模型，控制字符与双向排版字符转成可见的转义，不能借此隐藏或改写显示的命令。

    Args:
        items: 本连接已收到的全部Item，用来找到审批对应的工具调用。
        request: 待审批请求的内容。

    Returns:
        以“批准该操作？[y/N] ”结尾的多行提示；还没有收到对应工具调用时只说明审批种类。
    """
    call = _find_tool_call(items, request.call_id)
    if call is None:
        return f"需要你批准一项操作（{request.approval_type}）。\n批准该操作？[y/N] "
    lines = [
        f"需要你批准：{_escape_invisible_characters(call.tool)}",
        *_build_argument_lines(dict(call.arguments)),
    ]
    return "\n".join(lines) + "\n批准该操作？[y/N] "


def _find_tool_call(
    items: Mapping[UUID, PublicItem], call_id: UUID
) -> PublicToolCallContent | None:
    """在已收到的Item里找到`call_id`对应的工具调用内容；还没有收到该调用时返回None。

    Args:
        items: 本连接已收到的全部Item。
        call_id: 工具调用标识。

    Returns:
        第一个`call_id`相同的工具调用内容；没有时为`None`。
    """
    return next(
        (
            item.content
            for item in items.values()
            if isinstance(item.content, PublicToolCallContent) and item.content.call_id == call_id
        ),
        None,
    )


# 审批提示里总是完整显示的文本参数：每项是（参数名，显示标签），按显示顺序排列。
_LABELLED_ARGUMENTS = (("cmd", "命令"), ("reason", "理由"), ("profile", "Profile"))


def _build_argument_lines(arguments: dict[str, JsonValue]) -> list[str]:
    """生成审批提示里列出工具参数的各行；已显示的参数会从`arguments`里逐项取走。

    显示顺序：先是`cmd`、`reason`、`profile`中值为非空字符串的项，完整显示，多行文本的续行缩进
    4 个空格；其次是`files`列表里各项的`path`；剩下的参数合成一行JSON，超过
    `_APPROVAL_ARGUMENTS_CHARS`个字符时截断。所有文本都先经过`_escape_invisible_characters`。

    Args:
        arguments: 工具调用参数的副本；本函数会从中取走已显示的键。

    Returns:
        各行文本，每行以两个空格缩进；没有可显示的参数时为空列表。
    """
    lines = []
    for key, label in _LABELLED_ARGUMENTS:
        value = arguments.pop(key, None)
        if isinstance(value, str) and value:
            lines.append(
                f"  {label}：" + _escape_invisible_characters(value).replace("\n", "\n    ")
            )
    files = arguments.pop("files", None)
    if isinstance(files, list):
        paths = [str(item.get("path")) for item in files if isinstance(item, dict)]
        lines.append("  文件：" + _escape_invisible_characters("、".join(paths)))
    if arguments:
        lines.append(
            "  参数：" + _escape_invisible_characters(_format_remaining_arguments(arguments))
        )
    return lines


def _format_remaining_arguments(arguments: dict[str, JsonValue]) -> str:
    """把其余参数格式化为按键排序的JSON文本。

    文本超过`_APPROVAL_ARGUMENTS_CHARS`个字符时，只保留前`_APPROVAL_ARGUMENTS_CHARS`个字符，
    并在末尾注明完整参数见事件记录。

    Args:
        arguments: 尚未显示的参数。

    Returns:
        JSON文本（保留非ASCII字符），必要时截断。
    """
    text = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    if len(text) <= _APPROVAL_ARGUMENTS_CHARS:
        return text
    return text[:_APPROVAL_ARGUMENTS_CHARS] + "…（完整参数见事件记录）"


def _escape_invisible_characters(text: str) -> str:
    """把控制字符与格式字符（Unicode类别Cc、Cf）换成可见的`\\uXXXX`转义；换行与制表符保留。

    Args:
        text: 来自模型的文本。

    Returns:
        转义后的文本。
    """
    return "".join(
        character
        if character in "\n\t" or unicodedata.category(character) not in {"Cc", "Cf"}
        else f"\\u{ord(character):04x}"
        for character in text
    )


def _read_page_limit(client: AgentClient) -> int:
    """每页读取的事件数：不超过256，也不超过服务端协商的重放上限。

    Args:
        client: SDK客户端；尚未初始化时只按 256 计。

    Returns:
        每页事件数。
    """
    initialized = client.initialized
    return 256 if initialized is None else min(256, initialized.limits.max_replay_events)


class AgentConsole(Protocol):
    """薄CLI的输入输出端口：输出一段文本，或向用户提问并等待一行回答。

    实现有`StandardAgentConsole`（终端）、`LabelledThinkingConsole`（包装思考标注）以及
    `exec_cli`的无头Console。
    """

    def write(self, text: str, *, end: str = "\n") -> None:
        """输出`text`，以`end`结尾。

        Args:
            text: 要输出的文本。
            end: 结尾字符串，默认换行。
        """
        ...

    async def prompt(self, text: str) -> str:
        """显示提示`text`并等待用户输入一行；返回输入内容。无法取得输入时可以抛出异常。

        Args:
            text: 提示文本。

        Returns:
            用户输入的一行，不含换行符。
        """
        ...


class StandardAgentConsole:
    """用标准输出与标准输入实现的Console。"""

    def write(self, text: str, *, end: str = "\n") -> None:
        """实现`AgentConsole.write`：写到stdout并立即刷新。

        Args:
            text: 要输出的文本。
            end: 结尾字符串，默认换行。
        """
        print(text, end=end, flush=True)

    async def prompt(self, text: str) -> str:
        """实现`AgentConsole.prompt`：在线程里读取一行输入，不阻塞事件循环。

        Args:
            text: 提示文本。

        Returns:
            用户输入的一行。

        Raises:
            EOFError: 标准输入已关闭时由`input`抛出。
        """
        return await asyncio.to_thread(input, text)


# 思考预览每一行开头加的标注。
THINKING_LABEL = "思考："


class LabelledThinkingConsole:
    """给思考预览逐行加“思考：”标注的Console；其后的任何输出之前先结束未写完的思考行。

    思考预览没有对应的Item，不像正文那样由Item结束事件换行；不在这里收尾，下一条输出会接在同一行。
    """

    def __init__(self, console: AgentConsole) -> None:
        """包装一个Console。

        Args:
            console: 实际负责输入输出的Console。
        """
        self._console = console
        # 当前是否有一行思考预览已经开始、尚未换行。
        self._thinking_line_open = False

    def write(self, text: str, *, end: str = "\n") -> None:
        """实现`AgentConsole.write`；先结束未写完的思考行。

        Args:
            text: 要输出的文本。
            end: 结尾字符串，默认换行。
        """
        self._end_thinking_line()
        self._console.write(text, end=end)

    async def prompt(self, text: str) -> str:
        """实现`AgentConsole.prompt`；先结束未写完的思考行。

        Args:
            text: 提示文本。

        Returns:
            被包装Console返回的输入。
        """
        self._end_thinking_line()
        return await self._console.prompt(text)

    def stream(self, delta: PublicItemDelta) -> None:
        """写出一段实时增量：正文原样接续；思考的每一行以标注开头，空行不输出。

        Args:
            delta: 一段实时增量；按`is_reasoning_delta`区分思考与正文。
        """
        if not is_reasoning_delta(delta):
            self.write(delta.delta, end="")
            return
        for index, line in enumerate(delta.delta.split("\n")):
            if index:
                self._end_thinking_line()
            if line:
                labelled = line if self._thinking_line_open else THINKING_LABEL + line
                self._console.write(labelled, end="")
                self._thinking_line_open = True

    def _end_thinking_line(self) -> None:
        """有未写完的思考行时输出一个换行把它结束；没有时什么也不做。"""
        if self._thinking_line_open:
            self._console.write("")
            self._thinking_line_open = False


def _derive_actors(actor: str, policy: ApprovalPolicy | None) -> tuple[str, str]:
    """审批主体：策略做的决定记actor；配了策略时，人在提示处输入的决定另记来源（Beta Issue #23）。

    此前两者都记actor，`harnessix exec`里手工批准与拒绝都显示为harnessix-exec:auto。

    Args:
        actor: 调用方给的审批主体名。
        policy: 自动审批策略；为`None`时人工决定也记为`actor`。

    Returns:
        二元组（策略决定使用的主体，人工决定使用的主体）；有策略时后者为`<actor>:interactive`。

    Raises:
        ValueError: `actor`为空，或人工主体名超过 256 个字符时抛出。
    """
    human = actor if policy is None else f"{actor}:interactive"
    if not actor or len(human) > 256:
        raise ValueError("CLI actor长度必须为1到256")
    return actor, human


def _parse_typed_decision(reply: str) -> ApprovalOutcome:
    """把用户的输入解释为审批决定：只有`y`或`yes`（不分大小写）是批准，其余一律拒绝。

    Args:
        reply: 用户输入的一行，首尾空白会被忽略。

    Returns:
        `approved`或`rejected`；空输入也是`rejected`。
    """
    return "approved" if reply.strip().lower() in {"y", "yes"} else "rejected"


def _write_item_summary(console: AgentConsole, data: ItemPublicEvent) -> None:
    """为一个非正文Item输出概要。

    计划先输出“计划：”，再每步一行；工具调用、审批请求与提问各输出一行；工具结果只在
    `item_finished`事件里输出一行；其余种类的Item不输出。

    Args:
        console: 输出目标。
        data: 一个Item事件。
    """
    content = data.item.content
    if isinstance(content, PublicPlanContent):
        console.write("计划：")
        for step in content.steps:
            console.write(f"- [{step.status}] {step.description}")
    elif isinstance(content, PublicToolCallContent):
        console.write(f"工具开始：{content.tool}")
    elif isinstance(content, PublicToolResultContent) and data.type == "item_finished":
        console.write(f"工具结果：{content.outcome}")
    elif isinstance(content, PublicApprovalRequestContent):
        console.write("需要审批。")
    elif isinstance(content, PublicQuestionRequestContent):
        console.write(f"需要输入：{content.question}")


def _find_pending_approval_item(
    items: Mapping[UUID, PublicItem], submitted_approvals: set[UUID]
) -> PublicItem | None:
    """找到最近收到、尚未决定、且不在`submitted_approvals`里的审批请求Item；没有时返回None。

    Args:
        items: 本连接已收到的全部Item，按收到顺序排列。
        submitted_approvals: 本连接已经提交过回应的审批标识。

    Returns:
        符合条件的最后一个审批请求Item；没有时为`None`。
    """
    return next(
        (
            item
            for item in reversed(tuple(items.values()))
            if isinstance(item.content, PublicApprovalRequestContent)
            and item.content.decision is None
            and item.content.approval_id not in submitted_approvals
        ),
        None,
    )


def _find_pending_question(
    items: Mapping[UUID, PublicItem], submitted_questions: set[UUID]
) -> PublicQuestionRequestContent | None:
    """找到最近收到、还没有回答、且不在`submitted_questions`里的提问；没有时返回None。

    Args:
        items: 本连接已收到的全部Item，按收到顺序排列。
        submitted_questions: 本连接已经提交过回答的提问标识。

    Returns:
        符合条件的最后一个提问内容；没有时为`None`。
    """
    answered = {
        item.content.question_id
        for item in items.values()
        if isinstance(item.content, PublicQuestionAnswerContent)
    }
    return next(
        (
            item.content
            for item in reversed(tuple(items.values()))
            if isinstance(item.content, PublicQuestionRequestContent)
            and item.content.question_id not in answered
            and item.content.question_id not in submitted_questions
        ),
        None,
    )


def _resolve_option_number(question: PublicQuestionRequestContent, reply: str) -> str:
    """当用户输入的是有效的选项序号（从 1 开始）时，换成对应的选项文本；否则原样作为回答。

    Args:
        question: 提问内容，可能带选项。
        reply: 用户输入（已去掉首尾空白）。

    Returns:
        选项文本或原样的输入。
    """
    options = question.options
    if options and reply.isdecimal():
        index = int(reply)
        if 1 <= index <= len(options):
            return options[index - 1]
    return reply


class ThinAgentCLI:
    """只消费Agent SDK的薄交互层；Session和Agent状态机仍归App Server。

    一个实例对应一条客户端连接。它记住已经显示过的Item、已经提交过的审批与回答，因此
    重放历史或重复跟随同一个Thread时不会重复输出或重复提交。`client`由调用方创建、
    初始化并关闭。
    """

    def __init__(
        self,
        client: AgentClient,
        *,
        console: AgentConsole | None = None,
        actor: str = "local-user",
        approval_policy: ApprovalPolicy | None = None,
        on_event: Callable[[PublicEvent], None] | None = None,
    ) -> None:
        """绑定客户端与输入输出。

        Args:
            client: 已连接App Server的SDK客户端。
            console: 输入输出端口；缺省用标准输入输出。
            actor: 写入审批审计的主体名。
            approval_policy: 自动决定审批的策略；None时全部询问用户。
            on_event: 每个持久事件到达时调用一次的回调（按游标去重）。

        Raises:
            ValueError: `actor`为空，或派生的人工审批主体名超过256个字符。
        """
        self.actor, self.human_actor = _derive_actors(actor, approval_policy)
        self.client = client
        self.console = LabelledThinkingConsole(console or StandardAgentConsole())
        self.approval_policy = approval_policy
        # 回放会从头重读事件；按游标去重后每个持久事件只交给回调一次。
        self._on_event = on_event
        # 已交给`on_event`的最大游标；-1 表示还没有交出任何事件。
        self._emitted_cursor = -1
        # 已收到的全部Item，按首次收到的顺序，同一Item以最新事件里的内容为准。
        self._items: dict[UUID, PublicItem] = {}
        # 已输出过概要的非正文Item。
        self._rendered: set[UUID] = set()
        # 已经通过实时增量输出过内容的正文Item。
        self._streamed_text: set[UUID] = set()
        # 实时流出现过缺口、改由持久事件输出全文的正文Item。
        self._gapped_text: set[UUID] = set()
        # 已在结束时输出过的正文Item。
        self._completed_text: set[UUID] = set()
        # 本连接已提交过回应的审批标识。
        self._submitted_approvals: set[UUID] = set()
        # 审批标识到首次看到它的单调时钟时刻（秒），用于宽限期。
        self._pending_since: dict[UUID, float] = {}
        # 本连接已提交过回答的提问标识。
        self._submitted_questions: set[UUID] = set()
        # 事件页因公开投影超限被拒后缩小的页长；None表示用协议协商的页长。
        self._page_limit: int | None = None

    async def _render_artifact(self, thread_id: UUID, item: PublicItem) -> None:
        """把审批请求附带的diff Artifact分页读出、逐条输出，供用户在回答之前查看。

        每页最多 100 条记录；每条能解析为JSON时缩进 2 格输出，否则原样输出。不是审批请求或
        没有diff Artifact时什么也不输出。

        Args:
            thread_id: 审批所在的Thread。
            item: 审批请求Item。

        Raises:
            AgentSDKError: 读取Artifact失败时由SDK抛出。
        """
        content = item.content
        if not isinstance(content, PublicApprovalRequestContent):
            return
        reference = content.diff_artifact
        if reference is None:
            return
        self.console.write(f"差异 Artifact {reference.artifact_id}，{reference.records} 条记录：")
        offset = 0
        while True:
            page = await self.client.read_artifact(
                thread_id,
                reference.artifact_id,
                offset=offset,
                limit=100,
            )
            for line in page.text.splitlines():
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    value = line
                self.console.write(json.dumps(value, ensure_ascii=False, indent=2))
            if page.next_offset is None:
                break
            offset = page.next_offset

    def _record_event(self, event: PublicEvent, *, render: bool) -> None:
        """处理一个持久事件：交给事件回调、记下Item，`render`为True时输出它。

        助手正文结束时，已经由实时增量完整输出过的只补一个换行，否则输出全文；其余Item
        每个只输出一次。

        Args:
            event: 一个持久事件。
            render: 是否输出；重放时游标不大于`display_after`的历史事件传False，只更新状态。
        """
        self._emit_event(event)
        data = event.data
        if isinstance(data, ItemPublicEvent):
            self._items[data.item.item_id] = data.item
            if render:
                self._render_item(data)
        elif render and isinstance(data, TurnStatePublicEvent):
            self.console.write(f"Turn状态：{data.status}")

    def _emit_event(self, event: PublicEvent) -> None:
        """把游标大于已交出游标的持久事件交给事件回调；回放重读到的旧事件不再交出。

        Args:
            event: 一个持久事件。
        """
        if self._on_event is not None and event.cursor > self._emitted_cursor:
            self._emitted_cursor = event.cursor
            self._on_event(event)

    def _render_item(self, data: ItemPublicEvent) -> None:
        """输出一个Item事件：正文按`_render_text`的规则输出；其他Item只在第一次收到时输出概要。

        Args:
            data: 一个Item事件。
        """
        content = data.item.content
        if isinstance(content, PublicTextContent):
            self._render_text(data, content)
            return
        if data.item.item_id in self._rendered:
            return
        _write_item_summary(self.console, data)
        self._rendered.add(data.item.item_id)

    def _render_text(self, data: ItemPublicEvent, content: PublicTextContent) -> None:
        """在助手正文第一次结束时输出它。

        正文已经由实时增量完整输出过时只补一个换行，否则输出全文；其他种类的文本、未结束的
        正文和已经输出过的正文都不输出。

        Args:
            data: 正文Item的事件。
            content: 该Item的文本内容。
        """
        item_id = data.item.item_id
        is_first_finish = (
            content.kind == "assistant_message"
            and data.type == "item_finished"
            and item_id not in self._completed_text
        )
        if not is_first_finish:
            return
        # 实时流出现过缺口时，已经输出的增量不完整，所以改为输出持久事件里的全文。
        is_fully_streamed = item_id in self._streamed_text and item_id not in self._gapped_text
        self.console.write("" if is_fully_streamed else content.text)
        self._completed_text.add(item_id)

    async def _paged[PageT](
        self, fetch: Callable[..., Awaitable[PageT]], /, *args: object, **kwargs: object
    ) -> PageT:
        """服务端拒绝超限的事件页时减半页长重读；页长随后保持缩小。

        Args:
            fetch: SDK的读页方法，如`replay_events`或`next_events`；本方法另传`limit`。
            *args: 原样传给`fetch`的位置参数。
            **kwargs: 原样传给`fetch`的关键字参数。

        Returns:
            读到的一页。

        Raises:
            AgentSDKError: 页长减到 1 仍被拒绝，或其他错误时原样抛出。
        """

        negotiated = self._page_limit or _read_page_limit(self.client)
        page, used = await read_event_page(
            lambda limit: fetch(*args, **kwargs, limit=limit), negotiated
        )
        if used != negotiated:
            self._page_limit = used
        return page

    async def _load_replay(self, thread_id: UUID, *, display_after: int) -> int:
        """从头重放Thread的持久事件以重建本地状态；只显示游标大于`display_after`的事件。

        Args:
            thread_id: 要重放的Thread。
            display_after: 只输出游标大于它的事件；0 表示全部输出。

        Returns:
            已读到的游标。
        """
        cursor = 0
        while True:
            page = await self._paged(self.client.replay_events, thread_id, after_cursor=cursor)
            for event in page.events:
                self._record_event(event, render=event.cursor > display_after)
            cursor = page.scanned_through
            if not page.has_more:
                return cursor

    async def _answer_pending(self, thread: ThreadView) -> bool:
        """回应最新Turn正在等待的审批或提问；提交了回应时返回True。

        审批先交给策略；策略不决定时，过了宽限期才显示内容并询问用户。提问则列出选项并
        读取回答，输入序号时换成对应的选项文本，空回答不提交。

        Args:
            thread: 当前Thread视图。

        Returns:
            提交了审批或回答时返回True；没有最新Turn、Turn不在等待、或本轮没有提交时返回False。
        """
        turn = thread.latest_turn
        if turn is None:
            return False
        if turn.status == "waiting_approval":
            return await self._answer_approval(thread, turn)
        if turn.status == "waiting_input":
            return await self._answer_question(thread, turn)
        return False

    async def _answer_approval(self, thread: ThreadView, turn: TurnView) -> bool:
        """回应最新的待处理审批；提交了回应时返回True。

        步骤：
        1. 找到最近收到、尚未决定、本连接也还没提交过回应的审批请求；没有时返回False。
        2. 审批策略做出决定时，以`actor`的名义提交。
        3. 策略不决定时，首次看到该请求后的`SYSTEM_DECISION_GRACE_SECONDS`秒内返回False，
           留给宿主系统策略自动决定；过了宽限期才输出diff与审批提示，按用户的输入以
           `human_actor`的名义提交。
        4. 提交后记下该审批，之后不再重复提交。服务端以`approval_expired`拒绝时，
           `respond_approval_or_close_expired`续跑同一Turn，使它以时限失败结束。

        Args:
            thread: 当前Thread视图。
            turn: 正在等待审批的最新Turn。

        Returns:
            提交了回应（含过期后续跑）时返回True，否则返回False。

        Raises:
            AgentSDKError: 提交失败且不是`approval_expired`时抛出。
        """
        approval_item = _find_pending_approval_item(self._items, self._submitted_approvals)
        if approval_item is None:
            return False
        content = cast(PublicApprovalRequestContent, approval_item.content)  # 已按类型筛选
        outcome, actor = self._policy_decision(content), self.actor
        if outcome is None:
            if _is_in_grace_period(self._pending_since, content.approval_id):
                return False
            await self._render_artifact(thread.thread_id, approval_item)
            reply = await self.console.prompt(approval_prompt(self._items, content))
            outcome, actor = _parse_typed_decision(reply), self.human_actor
        await respond_approval_or_close_expired(
            self.client,
            ApprovalRespondParams(
                request_id=f"cli-approval-{content.approval_id}",
                thread_id=thread.thread_id,
                turn_id=turn.turn_id,
                approval_id=content.approval_id,
                fingerprint=content.request_fingerprint,
                decision=PublicApprovalDecision(outcome=outcome, actor=actor),
            ),
        )
        self._submitted_approvals.add(content.approval_id)
        return True

    async def _answer_question(self, thread: ThreadView, turn: TurnView) -> bool:
        """列出选项、读取用户的回答并提交；提交了回答时返回True。

        没有待回答的提问时返回False；用户的回答去掉首尾空白后为空时，提示“回答不能为空。”并
        返回False，下一轮跟随时再问一次。

        Args:
            thread: 当前Thread视图。
            turn: 正在等待输入的最新Turn。

        Returns:
            提交了回答时返回True，否则返回False。

        Raises:
            AgentSDKError: 提交回答失败时抛出。
        """
        question = _find_pending_question(self._items, self._submitted_questions)
        if question is None:
            return False
        if question.options:
            for index, option in enumerate(question.options, 1):
                self.console.write(f"{index}. {option}")
        reply = (await self.console.prompt(f"{question.question} ")).strip()
        if not reply:
            self.console.write("回答不能为空。")
            return False
        await self.client.respond_question(
            QuestionRespondParams(
                request_id=f"cli-question-{question.question_id}",
                thread_id=thread.thread_id,
                turn_id=turn.turn_id,
                question_id=question.question_id,
                answer=_resolve_option_number(question, reply),
            )
        )
        self._submitted_questions.add(question.question_id)
        return True

    def recorded_items(self) -> tuple[PublicItem, ...]:
        """按记录顺序返回已接收的公开Item（供无头调用方汇总结果）。

        Returns:
            全部Item的元组，按首次收到的顺序；同一Item只出现一次，内容是最新的。
        """
        return tuple(self._items.values())

    def _policy_decision(self, content: PublicApprovalRequestContent) -> ApprovalOutcome | None:
        """让审批策略决定一个请求；没有策略，或策略把它留给人时返回None。

        Args:
            content: 审批请求内容。

        Returns:
            策略的决定；策略收到的工具名在还没有收到对应工具调用时为`None`。
        """
        if self.approval_policy is None:
            return None
        call = _find_tool_call(self._items, content.call_id)
        return self.approval_policy(content, call.tool if call is not None else None)

    async def follow(self, thread_id: UUID, *, display_after: int = 0) -> ThreadView:
        """恢复并跟随一个Thread，直到它的最新Turn进入终态。

        先重放历史重建本地状态，然后循环：回应待处理的审批与提问，等待并输出新事件与实时
        文本。Thread还没有任何Turn时立即返回。

        Args:
            thread_id: 要跟随的Thread。
            display_after: 只显示游标大于它的历史事件；0表示显示全部历史。

        Returns:
            最新Turn到达终态后的Thread视图。

        Raises:
            AgentSDKError: 与App Server的通信或请求失败。
            Console的`prompt`抛出的异常原样传播（无头运行用它表示需要人工输入）。
        """
        await self.client.resume_thread(thread_id)
        cursor = await self._load_replay(thread_id, display_after=display_after)
        while True:
            thread = await self.client.get_thread(thread_id)
            latest = thread.latest_turn
            if latest is None:
                return thread
            if latest.status in _TERMINAL_TURN_STATUSES:
                await self._load_replay(thread_id, display_after=cursor)
                return await self.client.get_thread(thread_id)
            if await self._answer_pending(thread):
                continue
            page = await self._paged(
                self.client.next_events,
                thread_id,
                after_cursor=cursor,
                wait_ms=_choose_event_wait_milliseconds(latest),
            )
            self._render_page(page)
            cursor = max(cursor, page.replay.scanned_through)

    def _render_page(self, page: EventsNextResult) -> None:
        """输出一页新事件与实时增量。

        实时流有缺口时，本页增量所属的正文改由随后的持久事件输出全文，这些正文的增量全部丢弃。

        Args:
            page: `next_events`返回的一页。
        """
        for event in page.replay.events:
            self._record_event(event, render=True)
        if page.live_gap:
            self._gapped_text.update(delta.item_id for delta in page.deltas)
            self.console.write("实时文本存在缺口，正在以持久事件恢复。")
        for delta in page.deltas:
            self.render_delta(delta)

    def render_delta(self, delta: PublicItemDelta) -> None:
        """输出一段实时文本增量。

        所属Item已经完整输出过，或它的实时流出现过缺口时丢弃这段增量——那种情况下以随后
        到达的持久事件为准。

        Args:
            delta: 一段实时增量。
        """
        if delta.item_id in self._gapped_text or delta.item_id in self._completed_text:
            return
        self._streamed_text.add(delta.item_id)
        self.console.stream(delta)

    async def run_turn(
        self,
        thread_id: UUID,
        prompt: str,
        *,
        request_id: str,
        budget: PublicBudget | None = None,
    ) -> ThreadView:
        """开始一个新Turn并跟随到终态；只显示这个Turn产生的事件。

        Args:
            thread_id: 目标Thread。
            prompt: 用户输入。
            request_id: 幂等键；同一个键重复提交不会开始第二个Turn。
            budget: 本Turn的预算；None时用服务端默认值。

        Returns:
            Turn到达终态后的Thread视图。
        """
        before = await self.client.get_thread(thread_id)
        await self.client.start_turn(thread_id, prompt, request_id=request_id, budget=budget)
        return await self.follow(thread_id, display_after=before.cursor)

    async def retry_turn(
        self,
        thread_id: UUID,
        source_turn_id: UUID,
        *,
        request_id: str,
    ) -> ThreadView:
        """重试一个已经结束的Turn并跟随到终态；只显示重试产生的事件。

        Args:
            thread_id: 目标Thread。
            source_turn_id: 要重试的终态Turn。
            request_id: 幂等键；同一个键重复提交不会开始第二次重试。

        Returns:
            重试产生的Turn到达终态后的Thread视图。

        Raises:
            AgentSDKError: 重试请求被拒绝（例如`turn_retry_not_latest`）或通信失败时抛出。
        """
        before = await self.client.get_thread(thread_id)
        await self.client.retry_turn(
            thread_id,
            source_turn_id,
            request_id=request_id,
        )
        return await self.follow(thread_id, display_after=before.cursor)

    async def list_threads(self) -> None:
        """分页列出全部未归档的Thread，每行输出ID与工作区。

        Raises:
            AgentSDKError: `pagination_stalled`，服务端返回的分页游标没有前进。
        """
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            page = await self.client.list_threads(cursor=cursor, limit=200)
            for thread in page.threads:
                self.console.write(f"{thread.thread_id}\t{thread.workspace}")
            cursor = page.next_cursor
            if cursor is None:
                return
            if cursor in seen_cursors:
                raise AgentSDKError("pagination_stalled", "Thread列表游标没有前进")
            seen_cursors.add(cursor)


def _parser() -> argparse.ArgumentParser:
    """构造`harnessix agent`的参数解析器。

    全局选项：`--server-program`（必填）、可重复的`--server-arg`、`--client-instance-id`（必填，
    UUID）、`--actor`（默认`local-user`）；子命令：`create`、`list`、`run`、`follow`、`resume`、
    `fork`、`archive`、`retry`、`steer`、`cancel`，除`list`、`follow`、`resume`外都要求
    `--request-id`幂等键。

    Returns:
        新建的解析器；参数无效时`parse_args`以退出码 2 结束。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix agent", description="Harnessix Code薄Agent CLI"
    )
    parser.add_argument("--server-program", required=True, help="Agent Protocol stdio服务程序")
    parser.add_argument(
        "--server-arg",
        action="append",
        default=[],
        help="传给服务程序的单个argv；可重复，短横线参数使用--server-arg=VALUE",
    )
    parser.add_argument(
        "--client-instance-id",
        type=UUID,
        required=True,
        help="跨重连保持不变的客户端实例UUID",
    )
    parser.add_argument("--actor", default="local-user", help="审批审计主体")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create", help="创建Thread")
    create.add_argument("workspace")
    create.add_argument("--request-id", required=True)
    commands.add_parser("list", help="分页列出全部未归档Thread")
    run = commands.add_parser("run", help="开始Turn并持续跟随")
    run.add_argument("thread_id", type=UUID)
    run.add_argument("prompt")
    run.add_argument("--request-id", required=True)
    follow = commands.add_parser("follow", help="恢复并跟随Thread")
    follow.add_argument("thread_id", type=UUID)
    resume = commands.add_parser("resume", help="恢复并跟随Thread")
    resume.add_argument("thread_id", type=UUID)
    fork = commands.add_parser("fork", help="分叉Thread")
    fork.add_argument("source_thread_id", type=UUID)
    fork.add_argument("--through-turn-id", type=UUID)
    fork.add_argument("--request-id", required=True)
    archive = commands.add_parser("archive", help="归档Thread")
    archive.add_argument("thread_id", type=UUID)
    archive.add_argument("--reason")
    archive.add_argument("--request-id", required=True)
    retry = commands.add_parser("retry", help="重试终态Turn并跟随")
    retry.add_argument("thread_id", type=UUID)
    retry.add_argument("source_turn_id", type=UUID)
    retry.add_argument("--request-id", required=True)
    steer = commands.add_parser("steer", help="向活动Turn追加输入")
    steer.add_argument("thread_id", type=UUID)
    steer.add_argument("turn_id", type=UUID)
    steer.add_argument("text")
    steer.add_argument("--request-id", required=True)
    cancel = commands.add_parser("cancel", help="取消活动Turn")
    cancel.add_argument("thread_id", type=UUID)
    cancel.add_argument("turn_id", type=UUID)
    cancel.add_argument("--request-id", required=True)
    return parser


async def _run(arguments: argparse.Namespace) -> int:
    """启动服务程序子进程并建立连接，执行一个子命令，最后关闭连接；返回进程退出码。

    Args:
        arguments: 解析后的命令行参数。

    Returns:
        子命令正常完成时为 0。

    Raises:
        AgentSDKError: 初始化或子命令请求失败时原样抛出；无论成败连接都会关闭。
    """
    command = (arguments.server_program, *arguments.server_arg)
    client = AgentClient(
        SubprocessAgentTransport(command),
        client_instance_id=arguments.client_instance_id,
        client_name="harnessix-thin-cli",
    )
    console = StandardAgentConsole()
    cli = ThinAgentCLI(client, console=console, actor=arguments.actor)
    try:
        await client.initialize()
        if arguments.command in _THREAD_COMMANDS:
            await _run_thread_command(arguments, client, cli, console)
        else:
            await _run_turn_command(arguments, client, cli)
        return 0
    finally:
        await client.close()


# 管理Thread本身的子命令；其余子命令（`run`、`follow`、`resume`、`retry`、`steer`、`cancel`）
# 作用于Turn。
_THREAD_COMMANDS = frozenset({"create", "list", "fork", "archive"})


async def _run_thread_command(
    arguments: argparse.Namespace, client: AgentClient, cli: ThinAgentCLI, console: AgentConsole
) -> None:
    """执行管理Thread的子命令；`create`、`fork`与`archive`完成后输出所得Thread的ID。

    Args:
        arguments: 解析后的命令行参数。
        client: 已初始化的SDK客户端。
        cli: 薄CLI，`list`用它分页输出。
        console: 输出目标。
    """
    if arguments.command == "create":
        value = await client.create_thread(arguments.workspace, request_id=arguments.request_id)
        console.write(str(value.thread_id))
    elif arguments.command == "list":
        await cli.list_threads()
    elif arguments.command == "fork":
        value = await client.fork_thread(
            arguments.source_thread_id,
            request_id=arguments.request_id,
            through_turn_id=arguments.through_turn_id,
        )
        console.write(str(value.thread_id))
    elif arguments.command == "archive":
        value = await client.archive_thread(
            arguments.thread_id,
            request_id=arguments.request_id,
            reason=arguments.reason,
        )
        console.write(str(value.thread_id))


async def _run_turn_command(
    arguments: argparse.Namespace, client: AgentClient, cli: ThinAgentCLI
) -> None:
    """执行作用于Turn的子命令；`run`、`follow`、`resume`与`retry`会一直跟随到Turn的终态。

    `steer`与`cancel`只发出请求，不等待Turn结束。

    Args:
        arguments: 解析后的命令行参数。
        client: 已初始化的SDK客户端。
        cli: 薄CLI。
    """
    if arguments.command == "run":
        await cli.run_turn(
            arguments.thread_id,
            arguments.prompt,
            request_id=arguments.request_id,
        )
    elif arguments.command in {"follow", "resume"}:
        await cli.follow(arguments.thread_id)
    elif arguments.command == "retry":
        await cli.retry_turn(
            arguments.thread_id,
            arguments.source_turn_id,
            request_id=arguments.request_id,
        )
    elif arguments.command == "steer":
        await client.steer_turn(
            arguments.thread_id,
            arguments.turn_id,
            arguments.text,
            request_id=arguments.request_id,
        )
    elif arguments.command == "cancel":
        await client.cancel_turn(
            arguments.thread_id,
            arguments.turn_id,
            request_id=arguments.request_id,
        )


def main(argv: Sequence[str] | None = None) -> None:
    """`harnessix agent`入口：解析参数，经stdio连接指定的服务程序并执行一个子命令。

    Args:
        argv: 不含程序名的参数列表；缺省取`sys.argv[1:]`。

    Raises:
        SystemExit: 总是抛出；子命令完成时退出码为0。
    """
    arguments = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    raise SystemExit(asyncio.run(_run(arguments)))
