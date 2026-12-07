"""一次性无头执行：按产品配置启动App Server，运行单个Turn，输出机器可读的结果摘要。

审批模式只决定由谁回应审批请求；每个决定仍经App Server写入可信动作审计。沙箱、网络与凭据边界
由产品与Action配置决定，审批模式不能放宽它们。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

from harnessix.agent_cli import ApprovalOutcome, ApprovalPolicy, ThinAgentCLI
from harnessix.product_config.cli_json import print_json
from harnessix.product_runtime.preflight.runner import run_product_preflight
from harnessix.product_ui.cli import (
    _action_config,
    _chain_pricing,
    _cleanup_command,
    _default_config,
    _default_state_directory,
    _preflight_request,
    _server_command,
    _workspace,
)
from harnessix.product_ui.cost_estimate import (
    ListPrice,
    chain_list_price,
    cost_upper_bound,
    tokens_for_cost,
)
from harnessix.product_ui.git_detection import detected_git_executable
from harnessix.product_ui.preflight_text import sandbox_status_line
from harnessix.product_ui.startup_failure import startup_failure_text, workspace_in_use_text
from harnessix.product_ui.state_in_use import state_in_use
from harnessix.product_ui.turn_budget import turn_budget_for
from harnessix.product_ui.verification import verification_summary
from harnessix.product_ui.workspace_trust import confirm_workspace_trust
from harnessix.protocol.contracts import (
    PublicApprovalRequestContent,
    PublicBudget,
    PublicEvent,
    PublicItem,
    PublicTextContent,
    PublicToolCallContent,
    PublicToolResultContent,
    ThreadView,
    TurnView,
)
from harnessix.sdk import AgentClient, AgentSDKError, SubprocessAgentTransport

# 审批由谁回应：manual全部交给人；auto-edit自动批准工作区补丁；auto再自动批准沙箱内的进程调用。
ApprovalMode = Literal["manual", "auto-edit", "auto"]
# 只在容器沙箱内执行的进程类工具；其他工具始终需要人工确认。
_SANDBOXED_PROCESS_TOOL_PREFIXES = ("exec_command.", "run_profile.")
# 摘要列出的命令：沙箱内外的命令都以`cmd`给出命令文本；run_profile按Profile名运行，不列。
_LISTED_COMMAND_PREFIXES = ("exec_command.", "host_command.")

# 进程退出码：Turn完成；Turn以其他状态结束；需要人工输入而无法继续；启动前未就绪
# （工作区未受信、预检不通过或参数不可用）；与App Server的SDK层错误。
# 退出码 0：最新Turn以`completed`结束。
EXIT_COMPLETED = 0
# 退出码 1：最新Turn以`completed`以外的状态结束（失败、取消、中断），或Thread没有Turn。
EXIT_TURN_FAILED = 1
# 退出码 2：非交互运行遇到只能由人回答的审批或提问，活动Turn已被取消，摘要状态为`needs_input`。
EXIT_NEEDS_INPUT = 2
# 退出码 3：启动前未就绪（工作区未受信、预检不通过或`--max-cost`无法换算），不写摘要。
EXIT_NOT_READY = 3
# 退出码 4：与App Server通信时出现SDK层错误，摘要只含`status`与错误码。
EXIT_INTERNAL = 4


def approval_policy(mode: ApprovalMode) -> ApprovalPolicy:
    """manual全部交给人；auto-edit自动批准工作区补丁；auto再自动批准沙箱内进程调用。

    Args:
        mode: 审批模式。

    Returns:
        审批策略：返回`approved`表示自动批准，返回`None`表示交给人；本策略从不自动拒绝。
    """

    def decide(content: PublicApprovalRequestContent, tool: str | None) -> ApprovalOutcome | None:
        """按审批模式、审批种类与工具名决定一个请求；`tool`为`None`时不视为沙箱内进程。"""
        if mode == "manual":
            return None
        if content.approval_type == "patch_batch":
            return "approved"
        sandboxed = tool is not None and tool.startswith(_SANDBOXED_PROCESS_TOOL_PREFIXES)
        if mode == "auto" and content.approval_type == "process" and sandboxed:
            return "approved"
        return None

    return decide


class NeedsHumanInput(Exception):
    """非交互运行遇到只能由人回答的审批或问题。

    由`HeadlessConsole.prompt`抛出，异常参数是提示文本；`_run_turn`捕获后取消活动Turn，
    `exec_main`以`EXIT_NEEDS_INPUT`退出。
    """


class HeadlessConsole:
    """过程文本写到stderr（可静默）；非交互时把人工提示转为NeedsHumanInput。"""

    def __init__(self, *, quiet: bool, interactive: bool) -> None:
        """记下输出与交互方式。

        Args:
            quiet: 为真时`write`不输出（对应`--quiet`）；提示仍会输出。
            interactive: 标准输入是否是终端；为假时任何提示都转为`NeedsHumanInput`。
        """
        self._quiet = quiet
        self._interactive = interactive

    def write(self, text: str, *, end: str = "\n") -> None:
        """实现`AgentConsole.write`：写到stderr；`--quiet`时不输出。

        Args:
            text: 要输出的文本。
            end: 结尾字符串，默认换行。
        """
        if not self._quiet:
            print(text, end=end, file=sys.stderr, flush=True)

    async def prompt(self, text: str) -> str:
        """实现`AgentConsole.prompt`：交互终端下把提示写到stderr并读取一行。

        Args:
            text: 提示文本。

        Returns:
            用户输入的一行。

        Raises:
            NeedsHumanInput: 标准输入不是终端，或读到了输入结尾。
        """
        if not self._interactive:
            raise NeedsHumanInput(text)
        # 提示写到stderr，不受--quiet影响：stdout只留给JSON摘要，`exec ... > summary.json`时
        # 提示不能混进摘要；审批内容必须看得见（Beta Issue #26）。
        print(text, end="", file=sys.stderr, flush=True)
        try:
            return await asyncio.to_thread(input)
        except EOFError:
            # 标准输入是终端却读到结尾（Windows控制台的某些启动方式，或在提示处按Ctrl+D/Ctrl+Z）：
            # 与非交互相同，以“需要人工输入”结束：退出码2并写出摘要，
            # 不留下Traceback（Beta Issue #18）。
            raise NeedsHumanInput(text) from None


def _parser() -> argparse.ArgumentParser:
    """构造`harnessix exec`的参数解析器。

    `--prompt`、`--prompt-file`、`--resume-thread`三选一且必选；预算项（`--max-cost`、
    `--max-steps`、`--max-tokens`、`--timeout-seconds`、`--max-output-chars`、
    `--max-tool-calls-per-step`）未给出时取产品默认；`--approval-mode`默认`manual`。

    Returns:
        新建的解析器；参数无效时`parse_args`以退出码 2 结束（与`EXIT_NEEDS_INPUT`同值）。
    """
    parser = argparse.ArgumentParser(
        prog="harnessix exec", description="无头运行一个Coding Agent任务并输出JSON摘要"
    )
    task = parser.add_mutually_exclusive_group(required=True)
    task.add_argument("--prompt", help="任务描述")
    task.add_argument("--prompt-file", help="从UTF-8文件读取任务描述")
    task.add_argument(
        "--resume-thread",
        type=UUID,
        help="宿主或进程中断后，用同一--state-directory恢复该Thread并跟随其Turn到终态",
    )
    parser.add_argument("--workspace", default=".", help="工作区目录")
    parser.add_argument(
        "--trust-workspace",
        action="store_true",
        help="本次运行信任工作区（不记录）；用于CI等无法交互确认的场景",
    )
    parser.add_argument("--config", help="产品配置路径")
    parser.add_argument("--profile", help="模型Profile")
    parser.add_argument("--action-config", help="Action配置路径（启用容器命令等）")
    parser.add_argument("--state-directory", help="产品状态目录")
    parser.add_argument("--git-executable", help="git可执行文件")
    parser.add_argument(
        "--approval-mode", choices=("manual", "auto-edit", "auto"), default="manual"
    )
    # 未指定的预算项取产品默认；活动Profile链全为本地免费端点时累计token上限更高。
    parser.add_argument(
        "--max-cost",
        type=_positive_decimal,
        help="费用上限，单位是人民币（元）；只支持已核对牌价的模型，按输入单价折算成Token上限",
    )
    parser.add_argument("--max-steps", type=int)
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--timeout-seconds", type=float)
    parser.add_argument("--max-output-chars", type=int)
    parser.add_argument("--max-tool-calls-per-step", type=int)
    parser.add_argument("--summary-file", help="把JSON摘要写入该文件（默认写到stdout）")
    parser.add_argument("--events-file", help="按发生顺序把公开事件逐行写成JSONL")
    parser.add_argument("--quiet", action="store_true", help="不输出过程文本")
    return parser


def _prompt(arguments: argparse.Namespace) -> str | None:
    """任务文本，来自`--prompt`或`--prompt-file`；恢复既有Thread时没有任务文本，返回None。

    Args:
        arguments: 解析后的命令行参数。

    Returns:
        任务文本；`--prompt-file`按UTF-8读取文件全文。

    Raises:
        OSError: `--prompt-file`指定的文件无法读取时抛出。
        UnicodeDecodeError: 文件不是有效UTF-8时抛出。
    """
    if arguments.prompt is not None:
        return str(arguments.prompt)
    if arguments.prompt_file is not None:
        return Path(arguments.prompt_file).read_text(encoding="utf-8")
    return None


def _changed_paths(workspace: Path, git_executable: str | None) -> list[str] | None:
    """工作区相对HEAD的变更路径；不是Git仓库时为None。不获取可选锁，不改写index。

    运行`git status --porcelain=v1 -z`（最多等 60 秒），取每条记录第 4 个字符起的路径，
    包括未跟踪文件。

    Args:
        workspace: 工作区目录。
        git_executable: Git可执行文件；为`None`时用`PATH`里的`git`。

    Returns:
        去重并升序的路径列表；Git无法启动、超时或返回非零退出码（如不是仓库）时为`None`。
    """

    command = [git_executable or "git", "-C", str(workspace), "status", "--porcelain=v1", "-z"]
    environment = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}
    try:
        completed = subprocess.run(
            command, capture_output=True, check=False, env=environment, timeout=60
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    entries = completed.stdout.decode("utf-8", errors="replace").split("\0")
    return sorted({entry[3:] for entry in entries if len(entry) > 3})


def _commands(items: Sequence[PublicItem]) -> list[dict[str, Any]]:
    """按调用顺序列出运行过的命令及其结果（沙箱内外都列），供外层编排复用候选自己的检查命令。

    沙箱不可用时每条命令都是沙箱外命令；此前只列沙箱内命令，这时`commands`为空。

    Args:
        items: 本次运行收到的全部Item，按收到顺序。

    Returns:
        每条命令一个字典：`tool`、`cmd`、`outcome`（还没有结果时为`None`）、`returncode`（结果
        输出里没有时为`None`）。
    """

    results = {
        item.content.call_id: item.content
        for item in items
        if isinstance(item.content, PublicToolResultContent)
    }
    commands = []
    for item in items:
        call = item.content
        if not isinstance(call, PublicToolCallContent) or not call.tool.startswith(
            _LISTED_COMMAND_PREFIXES
        ):
            continue
        result = results.get(call.call_id)
        output = result.output if result is not None else None
        commands.append(
            {
                "tool": call.tool,
                "cmd": call.arguments.get("cmd"),
                "outcome": None if result is None else result.outcome,
                "returncode": output.get("returncode") if isinstance(output, dict) else None,
            }
        )
    return commands


def _cost_summary(
    turn: TurnView | None, pricing: str, list_price: ListPrice | None
) -> dict[str, Any]:
    """本地端点计0元；已核对牌价的模型附带上限估算，其余费用未知，不报零。

    Args:
        turn: 最新Turn；为`None`时不估算上限。
        pricing: `free`表示活动Profile链全是本地端点，`unknown`表示费用未知。
        list_price: 已核对的牌价；为`None`时不估算上限。

    Returns:
        `{"pricing", "amount_cny"}`，`amount_cny`在`free`时为 0、否则为`None`；有牌价且不是
        `free`时另含`upper_bound`（币种与金额文本）。
    """

    cost: dict[str, Any] = {"pricing": pricing, "amount_cny": 0 if pricing == "free" else None}
    if turn is not None and list_price is not None and pricing != "free":
        bound = cost_upper_bound(
            list_price,
            input_tokens=turn.usage.input_tokens,
            output_tokens=turn.usage.output_tokens,
        )
        cost["upper_bound"] = {"currency": bound.currency, "amount": str(bound.amount)}
    return cost


def _summary(
    cli: ThinAgentCLI,
    thread: ThreadView,
    *,
    mode: ApprovalMode,
    needs_input: bool,
    elapsed_seconds: float,
    changed: list[str] | None,
    pricing: Literal["free", "unknown"] = "unknown",
    list_price: ListPrice | None = None,
) -> dict[str, Any]:
    """组装`harnessix.exec-summary/v1`摘要。

    内容：Turn的状态、错误、步数与用量，费用，审批记录，最终回答，工作区变更路径，运行过的
    命令，以及验证结果。`needs_input`为True时状态写`needs_input`，不写Turn的原状态。

    Args:
        cli: 本次运行的薄CLI，提供已收到的Item。
        thread: 运行结束时的Thread视图。
        mode: 审批模式。
        needs_input: 是否因需要人工输入而结束。
        elapsed_seconds: 运行耗时，单位秒，摘要里保留 3 位小数。
        changed: 工作区变更路径；不是Git仓库时为`None`。
        pricing: 计价方式，见`_cost_summary`。
        list_price: 已核对的牌价。

    Returns:
        可以直接序列化为JSON的摘要字典，字段顺序固定。
    """
    turn = thread.latest_turn
    items = cli.recorded_items()
    final_answer = _find_final_answer(items)
    approvals = _list_approvals(items)
    return {
        "spec_version": "harnessix.exec-summary/v1",
        "thread_id": str(thread.thread_id),
        # 键的顺序就是摘要JSON里字段的顺序：Turn的五个字段排在`thread_id`之后。
        **_summarize_turn(turn, needs_input=needs_input),
        # 本地自托管端点计0元；其他端点不公开价格，费用未知。
        "cost": _cost_summary(turn, pricing, list_price),
        "approval_mode": mode,
        "approvals": approvals,
        "final_answer": final_answer,
        "changed_paths": changed,
        "commands": _commands(items),
        "verification": verification_summary(items),
        "elapsed_seconds": round(elapsed_seconds, 3),
    }


def _summarize_turn(turn: TurnView | None, *, needs_input: bool) -> dict[str, Any]:
    """摘要里描述Turn的五个字段：`turn_id`、`status`、`error`、`model_steps`、`usage`。

    Thread还没有Turn时五个字段都是None；`needs_input`为True时`status`写`needs_input`，
    不写Turn的原状态。

    Args:
        turn: 最新Turn；可以为`None`。
        needs_input: 是否因需要人工输入而结束。

    Returns:
        五个键的字典。
    """
    if needs_input:
        status: str | None = "needs_input"
    else:
        status = None if turn is None else turn.status
    return {
        "turn_id": None if turn is None else str(turn.turn_id),
        "status": status,
        "error": None if turn is None or turn.error is None else turn.error.model_dump(),
        "model_steps": None if turn is None else turn.model_steps,
        "usage": None if turn is None else turn.usage.model_dump(),
    }


def _find_final_answer(items: Sequence[PublicItem]) -> str | None:
    """找出最后一段助手正文作为最终回答；Turn没有助手正文时返回None。

    Args:
        items: 本次运行收到的全部Item。

    Returns:
        最后一个`assistant_message`文本，或`None`。
    """
    answers = [
        item.content.text
        for item in items
        if isinstance(item.content, PublicTextContent) and item.content.kind == "assistant_message"
    ]
    return answers[-1] if answers else None


def _list_approvals(items: Sequence[PublicItem]) -> list[dict[str, Any]]:
    """按出现顺序列出每个审批请求的种类、决定与决定者；尚未决定的请求后两项为None。

    Args:
        items: 本次运行收到的全部Item。

    Returns:
        每个审批请求一个字典：`type`、`outcome`、`actor`。
    """
    return [
        {
            "type": item.content.approval_type,
            "outcome": None if item.content.decision is None else item.content.decision.outcome,
            "actor": None if item.content.decision is None else item.content.decision.actor,
        }
        for item in items
        if isinstance(item.content, PublicApprovalRequestContent)
    ]


@dataclass(frozen=True)
class _Launch:
    """一次无头运行的启动参数，由`_prepare`从命令行与产品配置解析得到。

    Attributes:
        command: 启动App Server子进程的argv。
        workspace: 工作区目录。
        prompt: 任务文本；None表示恢复`resume_thread`并跟随它已有的Turn。
        budget: 本Turn的预算。
        mode: 审批模式。
        quiet: 是否不输出过程文本。
        pricing: `free`表示活动Profile链全是本地端点，费用计0；否则未知。
        list_price: 已核对的牌价；有它才能给出费用上限。
        events: 公开事件JSONL的输出路径。
        resume_thread: 要恢复的Thread。
        sandbox: 启动时显示的沙箱状态说明。
    """

    command: tuple[str, ...]
    workspace: Path
    prompt: str | None
    budget: PublicBudget
    mode: ApprovalMode
    quiet: bool
    pricing: Literal["free", "unknown"] = "unknown"
    list_price: ListPrice | None = None
    events: Path | None = None
    resume_thread: UUID | None = None
    sandbox: str | None = None


def _positive_decimal(value: str) -> Decimal:
    """`--max-cost`的参数类型：把文本解析为有限的正十进制数。

    Args:
        value: 命令行给出的文本。

    Returns:
        解析出的金额。

    Raises:
        argparse.ArgumentTypeError: 不是数字、不是有限值或不大于 0 时抛出，argparse据此报错退出。
    """
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("必须是正数") from None
    if not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError("必须是正数")
    return amount


def _or[T](value: T | None, default: T) -> T:
    """返回`value`；它为`None`时返回`default`（0 与空值不会被替换）。

    Args:
        value: 命令行给出的值，可能为`None`。
        default: 缺省值。

    Returns:
        `value`或`default`。
    """
    return default if value is None else value


def _prepare(arguments: argparse.Namespace) -> _Launch | None:
    """同步完成启动预检与参数解析；未就绪时打印预检报告并返回None。

    流程：
    1. 运行启动预检；不通过时把失败说明写到stderr并返回`None`；
    2. 解析工作区与状态目录（缺省按工作区推出）；会话正被另一个Harnessix使用时写出说明并返回
       `None`（否则服务端启动即退出，只剩`server_closed`）；构造无人值守的App Server命令行；
    3. 按活动Profile链确定计价方式、默认预算与牌价，组成本Turn预算；`--max-cost`无法换算时
       返回`None`。

    Args:
        arguments: 解析后的命令行参数（`git_executable`已按探测结果改写）。

    Returns:
        启动参数；未就绪时为`None`，调用方以`EXIT_NOT_READY`退出。
    """

    request = _preflight_request(arguments, mode="startup", require_tui=False)
    preflight = run_product_preflight(request)
    config = Path(arguments.config).absolute() if arguments.config else _default_config()
    if not preflight.ready:
        cleanup = _cleanup_command(arguments, request)
        print(startup_failure_text(preflight, config, cleanup_command=cleanup), file=sys.stderr)
        return None
    workspace = _workspace(arguments.workspace)
    state_root = (
        Path(arguments.state_directory).absolute()
        if arguments.state_directory
        else _default_state_directory(workspace)
    )
    if state_in_use(state_root / "runtime"):
        print(workspace_in_use_text(), file=sys.stderr)
        return None
    command = _server_command(
        unattended=True,
        config=config,
        action_config=_action_config(arguments.action_config),
        profile=arguments.profile,
        workspace=workspace,
        runtime_state=state_root / "runtime",
        git_executable=arguments.git_executable,
    )
    pricing = _chain_pricing(config, arguments.profile)
    defaults = turn_budget_for(pricing)
    list_price = chain_list_price(config, arguments.profile)
    budget = _build_budget(arguments, defaults, list_price)
    if budget is None:
        return None
    return _Launch(
        command=command,
        workspace=workspace,
        prompt=_prompt(arguments),
        budget=budget,
        mode=arguments.approval_mode,
        quiet=arguments.quiet,
        pricing=pricing,
        list_price=list_price,
        events=Path(arguments.events_file).absolute() if arguments.events_file else None,
        resume_thread=arguments.resume_thread,
        sandbox=sandbox_status_line(preflight),
    )


def _build_budget(
    arguments: argparse.Namespace, defaults: PublicBudget, list_price: ListPrice | None
) -> PublicBudget | None:
    """由命令行参数与按计价方式给出的默认值组成本Turn的预算。

    命令行没有给出的项取`defaults`。给出`--max-cost`时，把金额按牌价换算成Token上限，与
    `--max-tokens`同时给出时取两者中较小的一个。模型没有已核对的牌价时，`--max-cost`无法
    换算：在stderr提示改用`--max-tokens`并返回None，调用方按未就绪退出。

    Args:
        arguments: 解析后的命令行参数。
        defaults: 按计价方式给出的默认预算。
        list_price: 已核对的牌价；为`None`时`--max-cost`不可用。

    Returns:
        本Turn的预算；`--max-cost`无法换算时为`None`。
    """
    max_tokens = arguments.max_tokens
    if arguments.max_cost is not None:
        if list_price is None:
            print("--max-cost 只支持已核对牌价的模型，请改用 --max-tokens", file=sys.stderr)
            return None
        from_cost = tokens_for_cost(list_price, arguments.max_cost)
        max_tokens = from_cost if max_tokens is None else min(max_tokens, from_cost)
    return PublicBudget(
        max_steps=_or(arguments.max_steps, defaults.max_steps),
        max_tokens=_or(max_tokens, defaults.max_tokens),
        timeout_seconds=_or(arguments.timeout_seconds, defaults.timeout_seconds),
        max_output_chars=_or(arguments.max_output_chars, defaults.max_output_chars),
        max_tool_calls_per_step=_or(
            arguments.max_tool_calls_per_step, defaults.max_tool_calls_per_step
        ),
    )


async def _run_turn(launch: _Launch) -> tuple[ThinAgentCLI, ThreadView, bool]:
    """运行单个Turn；非交互遇到人工输入时取消活动Turn并标记needs_input。

    流程：
    1. 创建Console与SDK客户端；给了`--events-file`时打开它，每个持久事件写一行JSON；
    2. 初始化连接，选定Thread（恢复指定的，或新建一个）；
    3. 有任务文本时开始新Turn并跟随到终态，否则跟随已有Turn到终态；
    4. 跟随中抛出`NeedsHumanInput`时取消活动Turn；
    5. 无论成败都关闭连接与事件文件。

    Args:
        launch: 启动参数。

    Returns:
        三元组（薄CLI，结束时的Thread视图，是否因需要人工输入而结束）。

    Raises:
        AgentSDKError: 初始化、建Thread或跟随时的SDK错误原样抛出。
    """

    console = HeadlessConsole(quiet=launch.quiet, interactive=sys.stdin.isatty())
    client = AgentClient(SubprocessAgentTransport(launch.command), client_name="harnessix-exec")
    events = None if launch.events is None else launch.events.open("w", encoding="utf-8")

    def emit(event: PublicEvent) -> None:
        """把一个持久事件按协议别名序列化为一行JSON写入事件文件，并立即刷新。"""
        assert events is not None
        events.write(event.model_dump_json(by_alias=True) + "\n")
        events.flush()

    if launch.sandbox is not None:
        console.write(launch.sandbox)
    try:
        await client.initialize()
        cli = ThinAgentCLI(
            client,
            console=console,
            actor=f"harnessix-exec:{launch.mode}",
            approval_policy=approval_policy(launch.mode),
            on_event=None if events is None else emit,
        )
        thread_id = await _select_thread(client, launch)
        try:
            if launch.prompt is None:
                # 恢复：App Server启动时先对账未决效果，再跟随原Turn到终态，不重放未知效果。
                return cli, await cli.follow(thread_id), False
            thread = await cli.run_turn(
                thread_id, launch.prompt, request_id=f"exec-{uuid4()}", budget=launch.budget
            )
            return cli, thread, False
        except NeedsHumanInput:
            return cli, await _cancel_active_turn(client, thread_id), True
    finally:
        await client.close()
        if events is not None:
            events.close()


async def _select_thread(client: AgentClient, launch: _Launch) -> UUID:
    """返回本次运行使用的Thread：恢复运行时是指定的Thread，否则在工作区新建一个。

    Args:
        client: 已初始化的SDK客户端。
        launch: 启动参数。

    Returns:
        Thread标识。

    Raises:
        AgentSDKError: 新建Thread失败时抛出。
    """
    if launch.resume_thread is not None:
        return launch.resume_thread
    created = await client.create_thread(str(launch.workspace), request_id=f"exec-{uuid4()}")
    return created.thread_id


async def _cancel_active_turn(client: AgentClient, thread_id: UUID) -> ThreadView:
    """无头运行遇到需要人工输入时，取消仍在活动的Turn，返回取消后的Thread视图。

    Thread已经没有活动Turn时不取消，直接返回当前视图。

    Args:
        client: 已初始化的SDK客户端。
        thread_id: 本次运行的Thread。

    Returns:
        取消请求之后的Thread视图。

    Raises:
        AgentSDKError: 查询或取消失败时抛出。
    """
    thread = await client.get_thread(thread_id)
    if thread.active_turn_id is not None:
        await client.cancel_turn(thread_id, thread.active_turn_id, request_id=f"exec-{uuid4()}")
        thread = await client.get_thread(thread_id)
    return thread


def _exit_code(thread: ThreadView, *, needs_input: bool) -> int:
    """按运行结果选择退出码：需要人工输入、Turn正常完成、Turn没有正常完成三种情况。

    Args:
        thread: 结束时的Thread视图。
        needs_input: 是否因需要人工输入而结束。

    Returns:
        `EXIT_NEEDS_INPUT`、`EXIT_COMPLETED`或`EXIT_TURN_FAILED`。
    """
    if needs_input:
        return EXIT_NEEDS_INPUT
    completed = thread.latest_turn is not None and thread.latest_turn.status == "completed"
    return EXIT_COMPLETED if completed else EXIT_TURN_FAILED


def exec_main(argv: Sequence[str] | None = None) -> None:
    """`harnessix exec`入口：无头运行（或恢复）一个任务到终态，输出JSON摘要。

    流程：确认工作区受信 → 探测Git → 启动预检 → 启动App Server子进程，运行或恢复一个
    Turn并按审批模式回应审批 → 写摘要。摘要写到`--summary-file`或stdout；过程文本与提示
    写到stderr。启动前未就绪时不写摘要。

    Args:
        argv: 不含程序名的参数列表；缺省取`sys.argv[1:]`。

    Raises:
        SystemExit: 总是抛出，退出码见`EXIT_*`常量。
    """
    arguments = _parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if not confirm_workspace_trust(
        Path(arguments.workspace).absolute(), assume_trusted=arguments.trust_workspace
    ):
        raise SystemExit(EXIT_NOT_READY)
    arguments.git_executable = detected_git_executable(
        arguments.git_executable, Path(arguments.workspace).absolute()
    )
    summary: dict[str, Any] | None = None
    try:
        launch = _prepare(arguments)
        if launch is None:
            raise SystemExit(EXIT_NOT_READY)
        started = time.monotonic()
        cli, thread, needs_input = asyncio.run(_run_turn(launch))
        summary = _summary(
            cli,
            thread,
            mode=launch.mode,
            needs_input=needs_input,
            elapsed_seconds=time.monotonic() - started,
            changed=_changed_paths(launch.workspace, arguments.git_executable),
            pricing=launch.pricing,
            list_price=launch.list_price,
        )
        code = _exit_code(thread, needs_input=needs_input)
    except AgentSDKError as error:
        # 与Turn失败时的`error`同形。只给错误码时，App Server启动失败只剩一个server_closed，
        # 看不出原因。
        reason = {"code": error.code, "message": error.message, "retryable": error.retryable}
        code, summary = EXIT_INTERNAL, {"status": "error", "error": reason}
    if summary is not None:
        _write_summary(summary, arguments.summary_file)
    raise SystemExit(code)


def _write_summary(summary: dict[str, Any], summary_file: str | None) -> None:
    """摘要文件按UTF-8写原文；标准输出不是终端时只写ASCII（Issue #26的Windows复测发现）。

    Args:
        summary: 摘要字典。
        summary_file: `--summary-file`给出的路径；为`None`或空串时写到stdout（缩进 2 格）。

    Raises:
        OSError: 摘要文件无法写入时抛出。
    """
    if summary_file:
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        Path(summary_file).write_text(text + "\n", encoding="utf-8")
    else:
        print_json(summary, indent=2)
