"""编程 Agent：用 dcode 完成一轮对话，加上审批、记录与限额。"""

import time
from dataclasses import dataclass, replace
from typing import Any

from agentweft.adapters.chat_model import kernel_model
from agentweft.adapters.conversation import this_turn
from agentweft.adapters.dcode import converse_with_dcode, dcode_agent
from agentweft.adapters.dcode_hosting import Workplace
from agentweft.adapters.langgraph import scope_of
from agentweft.adapters.redaction import Redactor
from agentweft.contracts import (
    AgentWeftError,
    Application,
    Budget,
    ErrorCode,
    Mode,
    ModelRole,
    Phase,
    Run,
)
from deepagents import FsToolName
from deepagents.backends.local_shell import LocalShellBackend
from deepagents_code._cli_context import CLIContextSchema
from deepagents_code.approval_mode import ApprovalMode
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelFallbackMiddleware,
    TodoListMiddleware,
)
from langchain_core.tools import BaseTool

from harnessix.coding.actions import Rules
from harnessix.coding.containers import Container, container_tool
from harnessix.coding.continuing import Continuing
from harnessix.coding.contracts import Report, Task
from harnessix.coding.deadline import Deadline
from harnessix.coding.desk import Desk
from harnessix.coding.machine import Machine
from harnessix.coding.notices import Notices
from harnessix.coding.prompts import Project, instructions
from harnessix.coding.records import Records
from harnessix.coding.steering import Steering
from harnessix.coding.supervision import ModelSupervision, ToolSupervision, Turn
from harnessix.coding.tools import McpTools, host_command_tool, web_tools
from harnessix.coding.transcript import Transcript
from harnessix.coding.undo import undo_tool
from harnessix.sandbox.confinement import host_environment

# 模型角色。输出上限由产品配置决定，这里的数值只用于声明。
CODER = ModelRole("coder", max_output_tokens=32_768)
# 主模型失败后依次使用的备用模型。数量固定，改变配置时不影响尚未完成的任务。
FALLBACKS = tuple(ModelRole(f"fallback-{n}", max_output_tokens=32_768) for n in range(1, 6))

# 框架按应用设定的预算。每轮的限额由用户给出，见 `Limits`，因此这里只防止失控。
_BUDGET = Budget(wall_s=30 * 86_400, tool_calls=1_000_000, model_tokens=2**50)
# 单次执行最多经过的步数。中间件也计入步数，实际次数由每轮的限额控制。
_MAX_STEPS = 50_000
# 改用备用模型的条件：主模型还没有输出内容就失败。
_MODEL_FAILURES = frozenset(
    {
        ErrorCode.UPSTREAM_REJECTED,
        ErrorCode.UPSTREAM_THROTTLED,
        ErrorCode.UPSTREAM_UNAVAILABLE,
        ErrorCode.UPSTREAM_TIMEOUT,
    }
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Abilities:
    """Agent 可以做什么，由用户的执行配置决定。

    Attributes:
        edits: 可以修改文件，每次由用户审批。
        commands: 可以执行命令。
        host_commands: 可以请用户批准在沙箱外执行命令。
        trusted: 命令不经审批直接执行，因为它在沙箱中，或整个进程已经在隔离的容器中。
    """

    edits: bool = True
    commands: bool = True
    host_commands: bool = True
    trusted: bool = False

    @property
    def file_tools(self) -> list[FsToolName]:
        """dcode 的文件与命令工具中，可以使用的部分。"""
        reading: list[FsToolName] = ["ls", "read_file", "glob", "grep"]
        editing: list[FsToolName] = ["write_file", "edit_file", "delete"]
        executing: list[FsToolName] = ["execute"]
        return reading + (editing if self.edits else []) + (executing if self.commands else [])


@dataclass(frozen=True, slots=True, kw_only=True)
class Workbench:
    """执行任务所需的对象，宿主启动时创建，全部任务共用。

    Attributes:
        machine: 本机环境。
        can: 可以做什么。
        desk: 进程内登记处。
        records: 需要保存的附属内容。
        containers: 用户配置的容器，可以在其中执行命令。
        mcp: 已经连接的 MCP 工具。
        secrets: 不能提供给模型，也不能出现在记录中的密钥。
        fallbacks: 备用模型的数量。
        context_tokens: 告诉 dcode 的上下文长度，决定何时压缩；None 表示由 dcode 按模型名判断。
        unattended: 没有用户可以审批或回答，例如评测。
        identity: 告诉模型它是谁。
        strict: 模型没有调用工具就结束时，是否从严检查任务有没有做完。
        read_timeout_s: 一次读取或搜索最多多久；None 表示只受 dcode 自己的限制。
    """

    machine: Machine
    can: Abilities
    desk: Desk
    records: Records
    containers: tuple[Container, ...]
    mcp: McpTools
    secrets: tuple[str, ...]
    fallbacks: int
    context_tokens: int | None
    unattended: bool
    identity: str
    strict: bool
    read_timeout_s: int | None


class CodingAgent:
    """编程 Agent 的业务逻辑。"""

    def __init__(self, bench: Workbench) -> None:
        """指定工作台。

        Args:
            bench: 执行任务所需的对象。
        """
        self.bench = bench

    async def code(self, run: Run, task: Task) -> Report:
        """完成一轮对话。进程重启之后会从头进入本方法，并从检查点继续。

        Args:
            run: 运行接口。
            task: 任务。

        Returns:
            报告。

        Raises:
            AgentWeftError: 模型失败或限额用完。
        """
        bench, meter = self.bench, scope_of(run).caller.meter
        meter.budget = replace(meter.budget, model_tokens=task.limits.max_tokens)
        transcript = await Transcript.resumed(run, task, Redactor(bench.secrets))
        turn = Turn(
            transcript,
            Deadline(task.limits.timeout_seconds),
            bench.desk,
            bench.records,
            bench.machine,
            Rules(bench.mcp.tools, trusted=bench.can.trusted),
        )
        await transcript.said(transcript.identify("prompt"), task.prompt)
        try:
            with bench.desk.hearing(task.turn_id, transcript.said):
                async with turn.deadline.enforced():
                    return Report(reply=await self._converse(run, turn))
        except AgentWeftError as error:
            # 模型的重试已经在本轮内完成，不再由框架重新执行整轮。
            error.retryable = False
            raise
        finally:
            if not bench.desk.closing:
                await transcript.abandon_calls()

    async def _converse(self, run: Run, turn: Turn) -> str:
        """装配 dcode 并对话。

        Args:
            run: 运行接口。
            turn: 本轮共用的对象。

        Returns:
            模型最后的回复。
        """
        bench, task = self.bench, turn.transcript.task
        output = bench.machine.boundary.private / "output"
        model = kernel_model(run, CODER, context_tokens=bench.context_tokens)
        async with dcode_agent(
            run,
            model,
            workplace=Workplace(bench.machine, output),
            middleware=self._middleware(run, turn),
            **self._building(task),
        ) as (agent, _):
            state = await converse_with_dcode(
                run,
                agent,
                task.prompt,
                # 审批由 `ToolSupervision` 负责，它能显示差异并在本轮内等待。
                mode=ApprovalMode.YOLO,
                context=_context(task, unattended=bench.unattended),
                continues=task.continues,
                max_steps=_MAX_STEPS,
            )
        return this_turn(run, state)[-1].text

    def _middleware(self, run: Run, turn: Turn) -> list[AgentMiddleware[Any, Any, Any]]:
        """得出加在主 Agent 与每个子 Agent 上的中间件，靠前的在外层。

        Args:
            run: 运行接口。
            turn: 本轮共用的对象。

        Returns:
            中间件。
        """
        context = self.bench.context_tokens
        roles = FALLBACKS[: self.bench.fallbacks]
        others = [kernel_model(run, role, context_tokens=context) for role in roles]
        switching = (
            [ModelFallbackMiddleware(*others, fallback_on=_can_switch_model)] if others else []
        )
        return [
            # 模型准备结束时从后往前检查；Steering 放在最前，它确认之后就不再接受追加的说明。
            Steering(turn),
            Notices(turn),
            Continuing(run, turn, strict=self.bench.strict),
            ModelSupervision(turn),
            ToolSupervision(turn, read_timeout_s=self.bench.read_timeout_s),
            TodoListMiddleware(),
            *switching,
        ]

    def _building(self, task: Task) -> dict[str, Any]:
        """得出传给 dcode 的参数。

        Args:
            task: 任务。

        Returns:
            `create_cli_agent` 的参数。
        """
        bench, machine, can = self.bench, self.bench.machine, self.bench.can
        cwd = machine.boundary.workspace
        # 以下工具都要审批，无人值守时不提供。
        web: list[BaseTool] = []
        on_host: list[BaseTool] = []
        if not bench.unattended:
            web = web_tools()
            if can.host_commands:
                environment = host_environment(machine.boundary)
                host = LocalShellBackend(cwd, virtual_mode=False, env=environment)
                on_host = [host_command_tool(host)]
        contained = [container_tool(bench.containers)] if bench.containers else []
        undo = [undo_tool(machine, bench.records, task.thread_id)] if can.edits else []
        return {
            "cwd": cwd,
            "project_context": Project(cwd, cwd),
            "system_prompt": instructions(
                cwd,
                identity=bench.identity,
                confined=machine.confined if can.commands else None,
                host_commands=bool(on_host),
                search=len(web) > 1,
                unattended_steps=task.limits.max_steps if bench.unattended else None,
            ),
            "tools": [*undo, *contained, *on_host, *web, *bench.mcp.tools],
            # 无人值守时 dcode 会拒绝会写入的 MCP 工具；这里由审批规则决定，因此不告诉它。
            "mcp_tools": None if bench.unattended else bench.mcp.tools,
            "mcp_server_info": bench.mcp.servers,
            "interactive": not bench.unattended,
            "auto_approve": True,
            "fs_tools": can.file_tools,
            "enable_ask_user": False,
            "memory_auto_save": False,
        }


def _context(task: Task, *, unattended: bool) -> CLIContextSchema:
    """得出随对话传入的参数。

    Args:
        task: 任务。
        unattended: 没有用户可以审批或回答。

    Returns:
        参数。无人值守时由 dcode 按时限提醒模型收尾。
    """
    if not unattended:
        return CLIContextSchema()
    return CLIContextSchema(
        headless_timeout_seconds=int(task.limits.timeout_seconds),
        headless_started_ns=time.monotonic_ns(),
    )


def _can_switch_model(error: Exception) -> bool:
    """判断主模型失败后能否改用备用模型。

    Args:
        error: 主模型的错误。

    Returns:
        还没有输出任何内容时可以；否则用户会看到两份不同的回复。
    """
    return (
        isinstance(error, AgentWeftError)
        and error.code in _MODEL_FAILURES
        and error.phase is not Phase.RESULT
    )


def coding_application(bench: Workbench) -> Application[Task, Report]:
    """创建编程应用的声明。

    Args:
        bench: 执行任务所需的对象。

    Returns:
        应用声明。
    """
    return Application(
        name="harnessix.coding",
        permission="harnessix.use",
        input=Task,
        output=Report,
        handler=CodingAgent(bench).code,
        mode=Mode.DURABLE,
        budget=_BUDGET,
        models=(CODER, *FALLBACKS),
    )
