"""命令账本：从Thread持久工具事实推导三类宿主已经观察到、模型却常误判的事实（ADR 0135）。

- 回归：同一条Shell命令上一次运行以0退出，之后有补丁成功，这一次以非零退出；
- 补丁反复：同一份补丁内容第二次被回滚；
- 原地重复：同一条命令第三次得到相同退出码与逐字节相同的输出，其间没有补丁成功。

说明只陈述事实（哪一步通过、其间有哪些补丁），不判断因果，也不建议怎么修。推导只读本Thread
各Turn的原始Item，不读模型历史视图，压缩前后结论相同；每条事实只在它成立的那一步给出一次：
回归只看紧邻的上一次运行，所以命令重新通过之前不会重复；另两类只在次数恰好到阈值时给出。

非职责：不读取命令输出正文（退出码被管道或`; echo`掩盖的检查不在此判定），不观察Shell命令
自己对工作区的修改，不强制回滚。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple
from uuid import UUID

from harnessix.delivery.rollback_action import WORKSPACE_ROLLBACK_TOOL
from harnessix.delivery.trusted_action import WORKSPACE_PATCH_TOOL
from harnessix.thread.models import (
    ItemStatus,
    TextContent,
    Thread,
    ToolCallContent,
    ToolCallRejectionContent,
    ToolResultContent,
    Turn,
)

# 同一条命令连续得到相同结果、同一份补丁被回滚，恰好到这个次数时各给出一次说明。
REPEATED_RUN_THRESHOLD = 3
# 同一份补丁内容（按`diff_sha256`识别）在本Thread被回滚恰好 2 次时给出一次说明。
REPEATED_ROLLBACK_THRESHOLD = 2
# 视为Shell命令工具的工具名前缀：容器或本机命令`exec_command.*`与沙箱外命令`host_command.*`。
_SHELL_TOOL_PREFIXES = ("exec_command.", "host_command.")
# 以下四项限制说明的长度：列出的补丁数、每个补丁列出的路径数、路径与命令摘录的字符数。
_MAX_LISTED_PATCHES = 3
_MAX_LISTED_PATHS = 2  # 每个补丁最多列出的路径数，其余只报数量。
_MAX_PATH_CHARS = 60  # 单个路径最多显示的Unicode字符数，超出时只保留末尾并以`…`开头。
_MAX_COMMAND_CHARS = 200  # 命令摘录最多的Unicode字符数，超出时保留首尾。


def command_ledger_notices(verified_tools: Collection[str]) -> CommandLedgerNotices | None:
    """账本只对Shell命令成立：没有通过验证的命令工具时不启用（固定Profile流程另有门禁说明）。

    Args:
        verified_tools: 本次启动已验证、展示给模型的工具名。

    Returns:
        至少有一个Shell命令工具时返回账本说明来源（回滚工具也已验证时说明里会提到回滚）；
        否则返回`None`，表示不启用。
    """
    if not any(tool.startswith(_SHELL_TOOL_PREFIXES) for tool in verified_tools):
        return None
    return CommandLedgerNotices(rollback_available=WORKSPACE_ROLLBACK_TOOL in verified_tools)


class _Position(NamedTuple):
    """Turn在Thread中的序号，以及该Turn内模型第几次给出响应（没有任何Item的响应不计）。

    Attributes:
        turn: Turn在`thread.turns`中的下标，从 0 开始。
        response: 该Turn内模型响应的序号，从 1 开始；Turn里还没有模型响应时为 0。
    """

    turn: int
    response: int


class _Settled(NamedTuple):
    """一次已结算的工具调用：调用、它的结果，以及调用所在的位置。

    Attributes:
        position: 结果落账时所在的Turn与模型响应。
        call: 已完成的工具调用。
        result: 与调用`call_id`相同的已完成结果。
    """

    position: _Position
    call: ToolCallContent
    result: ToolResultContent


@dataclass(frozen=True, slots=True)
class _Patch:
    """一次成功的工作区补丁或回滚。

    Attributes:
        transaction_id: 结果输出里的事务标识（小写）；缺失或为空时为`None`。
        diff_sha256: 结果输出里补丁内容的摘要（小写），用来识别“同一份补丁”；缺失时为`None`。
        paths: 结果输出`changes`里各项的`path`，按原顺序；没有时为空元组。
    """

    transaction_id: str | None
    diff_sha256: str | None
    paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Run:
    """某条命令最近一次有退出码的运行。

    Attributes:
        position: 这次运行结果落账时的位置。
        returncode: 进程退出码。
        output_sha256: （stdout观察摘要，stderr观察摘要）；任一份缺失时为`None`，此时不参与
            “输出相同”的判断。
        patches_before: 这次运行落账时账本里已有的成功补丁与回滚总数，用来切出“其间的补丁”。
        identical_runs: 含本次在内，退出码与输出都相同、其间没有补丁的连续运行次数，至少为 1。
    """

    position: _Position
    returncode: int
    output_sha256: tuple[str, str] | None
    patches_before: int
    # 含本次在内，退出码与输出都相同、其间没有补丁的连续运行次数。
    identical_runs: int


@dataclass(frozen=True, slots=True)
class CommandLedgerNotices:
    """ToolStepNoticeSource的产品实现，由command_ledger_notices按已验证能力创建。

    无状态：每次调用都从Thread重新推导，可以在多个Turn间共用。

    Attributes:
        rollback_available: 回滚工具已验证可用时为真，回归说明才附上回滚提示。
    """

    # 回滚工具已验证可用时，回归说明才提到它。
    rollback_available: bool = False

    def step_notice(self, thread: Thread, turn: Turn) -> str | None:
        """实现`ToolStepNoticeSource.step_notice`：给出当前这一步的结果里成立的事实，没有则为None。

        每次都从Thread的持久Item重新推导整本账，不保留跨调用的状态；多条事实各占一行。

        Args:
            thread: 当前Thread（含当前Turn之前的全部Turn）。
            turn: 当前Turn；推导只读到这个Turn为止。

        Returns:
            当前这一步成立的事实，多条用换行连接；没有任何事实时返回`None`。
        """
        settled, current = _settled_calls(thread, turn)
        ledger = _Ledger(current, turn.model_steps, self.rollback_available)
        facts = [fact for each in settled if (fact := ledger.observe(each)) is not None]
        return "\n".join(facts) or None


def _settled_calls(thread: Thread, turn: Turn) -> tuple[list[_Settled], _Position]:
    """本Thread到当前Turn为止已结算的调用（按落账顺序）与当前步骤的位置。

    不含Fork继承的历史：分叉点之后源Thread对工作区的修改不在本Thread的账上。

    响应计数规则：工具调用、调用拒绝与非用户文本算模型输出；从非模型Item切换到模型Item时
    响应序号加 1。只看状态为`COMPLETED`的Item，调用必须出现在同一Turn的结果之前才能配对。

    Args:
        thread: 当前Thread。
        turn: 当前Turn；遍历到它为止（含它）。

    Returns:
        （按落账顺序的已结算调用，当前Turn最后一个响应的位置）。
    """
    settled: list[_Settled] = []
    # 遍历结束时停在当前Turn的最后一个响应上。
    current = _Position(0, 0)
    for turn_index, each in enumerate(thread.turns):
        calls: dict[UUID, ToolCallContent] = {}
        # `response`是本Turn当前的响应序号；`in_response`表示上一个已完成Item是否来自模型。
        response, in_response = 0, False
        for item in each.items:
            if item.status is not ItemStatus.COMPLETED:
                continue
            content = item.content
            from_model = isinstance(content, ToolCallContent | ToolCallRejectionContent) or (
                isinstance(content, TextContent) and content.kind != "user_message"
            )
            if from_model and not in_response:
                response += 1
            in_response = from_model
            if isinstance(content, ToolCallContent):
                calls[content.call_id] = content
            elif isinstance(content, ToolResultContent) and content.call_id in calls:
                settled.append(
                    _Settled(_Position(turn_index, response), calls[content.call_id], content)
                )
        current = _Position(turn_index, response)
        if each.turn_id == turn.turn_id:
            break
    return settled, current


@dataclass(slots=True)
class _Ledger:
    """按落账顺序逐个观察已结算调用；只为current这一步的结果生成说明。

    每次`step_notice`新建一个，用完即弃；不是线程安全的。

    Attributes:
        current: 当前这一步（当前Turn最后一个响应）的位置；只有落在这里的结果才生成说明。
        current_step: 当前Turn已进行的模型步数（`turn.model_steps`），说明里的步骤号以它为准。
        rollback_available: 回滚工具是否已验证可用。
        patches: 按落账顺序的全部成功补丁与回滚。
        applied: 事务标识到成功补丁，供回滚调用按`transaction_id`找到原补丁。
        rollbacks: 补丁内容摘要到被回滚的次数。
        runs: （工具名，规范化命令文本）到该命令最近一次有退出码的运行。
    """

    current: _Position
    current_step: int
    rollback_available: bool
    patches: list[_Patch] = field(default_factory=list)
    applied: dict[str, _Patch] = field(default_factory=dict)
    rollbacks: Counter[str] = field(default_factory=Counter)
    runs: dict[tuple[str, str], _Run] = field(default_factory=dict)

    def observe(self, settled: _Settled) -> str | None:
        """把一次已结算的调用记入账本；它属于当前这一步且构成三类事实之一时返回说明。

        必须按落账顺序逐个调用：补丁与命令的先后决定“其间有哪些补丁”。

        Args:
            settled: 下一条已结算调用。

        Returns:
            补丁、回滚或Shell命令在当前这一步构成事实时返回说明；其他工具与其他情况返回`None`。
        """
        if settled.call.tool in (WORKSPACE_PATCH_TOOL, WORKSPACE_ROLLBACK_TOOL):
            return self._patched(settled)
        if settled.call.tool.startswith(_SHELL_TOOL_PREFIXES):
            return self._ran(settled)
        return None

    def _patched(self, settled: _Settled) -> str | None:
        """记下一次成功的补丁或回滚；同一份补丁内容第二次被回滚且发生在当前这一步时返回说明。

        流程：
        1. 未成功或输出不是对象时忽略；
        2. 记入成功补丁列表；补丁调用再按事务标识登记，到此结束；
        3. 回滚调用按参数`transaction_id`找原补丁，找不到或原补丁没有内容摘要时结束；
        4. 原补丁内容的回滚次数加 1；发生在当前这一步且恰好等于阈值时返回说明。

        Args:
            settled: 一次补丁或回滚调用。

        Returns:
            “同一补丁被反复应用并回滚”的说明，或`None`。
        """
        position, call, result = settled
        output = result.output
        if result.outcome != "succeeded" or not isinstance(output, dict):
            return None
        patch = _Patch(
            _lowercase_text(output.get("transaction_id")),
            _lowercase_text(output.get("diff_sha256")),
            _changed_paths(output),
        )
        self.patches.append(patch)
        if call.tool == WORKSPACE_PATCH_TOOL:
            if patch.transaction_id is not None:
                self.applied[patch.transaction_id] = patch
            return None
        original = self.applied.get(_lowercase_text(call.arguments.get("transaction_id")) or "")
        if original is None or original.diff_sha256 is None:
            return None
        self.rollbacks[original.diff_sha256] += 1
        times = self.rollbacks[original.diff_sha256]
        if position != self.current or times != REPEATED_ROLLBACK_THRESHOLD:
            return None
        return (
            f"The same patch to {_listed_paths(original.paths)} has now been applied and rolled "
            f"back {times} times in this thread; its diff was identical each time."
        )

    def _ran(self, settled: _Settled) -> str | None:
        """记下一条命令有退出码的一次运行；当前这一步构成回归或原地重复时返回说明。

        同一条命令按（工具，规范化后的命令文本）识别；回归优先于原地重复。

        流程：
        1. 没有`cmd`参数或结果不是一次正常退出时忽略；
        2. 取同一命令的上一次运行，以及两次之间的补丁（`since`）；
        3. 计算连续相同结果的次数并记下这次运行；
        4. 不在当前这一步时结束；构成回归时返回回归说明；连续相同次数恰好等于阈值时返回原地
           重复说明。

        Args:
            settled: 一次Shell命令调用。

        Returns:
            回归或原地重复的说明，或`None`。
        """
        position, call, result = settled
        command = call.arguments.get("cmd")
        exited = _exit(result)
        if not isinstance(command, str) or exited is None:
            return None
        returncode, output_sha256 = exited
        key = (call.tool, _normalised(command))
        previous = self.runs.get(key)
        # 上一次运行之后成功的补丁与回滚；没有上一次运行时为空。
        since = self.patches[previous.patches_before :] if previous is not None else []
        identical_runs = _identical_run_count(previous, since, returncode, output_sha256)
        patches_before = len(self.patches)
        self.runs[key] = _Run(position, returncode, output_sha256, patches_before, identical_runs)
        if position != self.current:
            return None
        if previous is not None and _is_regression(previous, returncode, since):
            return self._regression(command, previous.position, returncode, since)
        if identical_runs == REPEATED_RUN_THRESHOLD:
            return (
                f"`{_excerpt(command)}` has now run {identical_runs} times with exit code "
                f"{returncode} and byte-identical output; no workspace patch was applied between "
                "these runs."
            )
        return None

    def _regression(
        self, command: str, passed: _Position, returncode: int, since: Sequence[_Patch]
    ) -> str:
        """构造“这条命令先前通过、补丁之后失败”的说明，可回滚时附上最新补丁的回滚提示。

        Args:
            command: 命令原文。
            passed: 上一次以 0 退出的运行位置。
            returncode: 这次的非零退出码。
            since: 两次运行之间的补丁与回滚，非空。

        Returns:
            给模型看的英文单段说明。
        """
        fact = (
            f"`{_excerpt(command)}` exited 0 {self._when(passed)} and exits {returncode} now "
            f"(step {self.current_step}). Workspace patches applied in between: "
            f"{_listed_patches(since)}."
        )
        latest = since[-1].transaction_id
        if self.rollback_available and latest is not None:
            fact += (
                " The latest one can be narrowed with another patch or undone with "
                f"{WORKSPACE_ROLLBACK_TOOL} (transaction_id={latest})."
            )
        return fact

    def _when(self, position: _Position) -> str:
        """把账本里的位置换成给模型看的说法：同一Turn内换算成步骤号，否则只说“更早的Turn”。

        步骤号 = 当前步数 −（当前响应序号 − 该位置的响应序号）。

        Args:
            position: 账本里的位置。

        Returns:
            `in an earlier turn`或`at step <步骤号>`。
        """
        if position.turn != self.current.turn:
            return "in an earlier turn"
        return f"at step {self.current_step - (self.current.response - position.response)}"


def _exit(result: ToolResultContent) -> tuple[int, tuple[str, str] | None] | None:
    """退出码与stdout/stderr观察摘要；超时、被终止或启动失败不是一次退出，返回None。

    Args:
        result: Shell命令的工具结果。

    Returns:
        输出的`stop_reason`为`exited`且`returncode`是整数时返回（退出码，输出摘要对）；
        输出摘要对在任一流缺少`observed_sha256`时为`None`。其余情况返回`None`。
    """
    output = result.output
    if not isinstance(output, dict) or output.get("stop_reason") != "exited":
        return None
    returncode = output.get("returncode")
    if type(returncode) is not int:
        return None
    stdout, stderr = (_stream_sha256(output.get(name)) for name in ("stdout", "stderr"))
    return returncode, (stdout, stderr) if stdout is not None and stderr is not None else None


def _stream_sha256(stream: object) -> str | None:
    """取一个输出流对象里的`observed_sha256`。

    Args:
        stream: 命令结果输出里的`stdout`或`stderr`值。

    Returns:
        小写的观察摘要；`stream`不是对象或摘要缺失、为空时返回`None`。
    """
    return _lowercase_text(stream.get("observed_sha256")) if isinstance(stream, dict) else None


def _lowercase_text(value: object) -> str | None:
    """把非空字符串转成小写，其他值一律视为缺失。

    Args:
        value: 任意值。

    Returns:
        `value`是非空字符串时返回它的小写形式，否则返回`None`。
    """
    return value.lower() if isinstance(value, str) and value else None


def _changed_paths(output: Mapping[str, object]) -> tuple[str, ...]:
    """取补丁或回滚结果输出`changes`里各项的路径。

    Args:
        output: 补丁或回滚的结果输出。

    Returns:
        `changes`各项中字符串`path`的元组，按原顺序；`changes`不是列表时为空元组。
    """
    changes = output.get("changes")
    if not isinstance(changes, list):
        return ()
    return tuple(
        path
        for change in changes
        if isinstance(change, dict) and isinstance(path := change.get("path"), str)
    )


def _normalised(command: str) -> str:
    """同一条命令的判定：忽略首尾空白、行尾空白与换行符差异；行内空白可能有语义，不折叠。

    Args:
        command: 命令原文。

    Returns:
        去掉首尾空白、每行去掉行尾空白、换行统一为`\\n`后的文本。
    """
    return "\n".join(line.rstrip() for line in command.strip().splitlines())


def _excerpt(command: str) -> str:
    """单行、有界的命令摘录；过长时保留首尾，检查本身通常写在命令末尾。

    Args:
        command: 命令原文。

    Returns:
        把连续空白折叠为一个空格的单行文本；超过 200 个Unicode字符时保留前 134 个与后 66 个，
        中间以` … `连接。
    """
    text = " ".join(command.split())
    if len(text) <= _MAX_COMMAND_CHARS:
        return text
    # 尾部保留上限的三分之一（66 个字符），其余留给开头。
    tail = _MAX_COMMAND_CHARS // 3
    return f"{text[: _MAX_COMMAND_CHARS - tail]} … {text[-tail:]}"


def _listed_paths(paths: Sequence[str]) -> str:
    """把补丁涉及的路径列成说明里的一段短文本。

    Args:
        paths: 补丁涉及的路径。

    Returns:
        最多 2 个路径（超过 60 个字符的只保留末尾 60 个并以`…`开头），其余以`+N more`表示，
        逗号分隔；没有路径时为`unknown files`。
    """
    shown = [
        path if len(path) <= _MAX_PATH_CHARS else "…" + path[-_MAX_PATH_CHARS:]
        for path in paths[:_MAX_LISTED_PATHS]
    ]
    if len(paths) > len(shown):
        shown.append(f"+{len(paths) - len(shown)} more")
    return ", ".join(shown) or "unknown files"


def _listed_patches(patches: Sequence[_Patch]) -> str:
    """按应用顺序列出最近几次补丁；更早的只报数量。

    Args:
        patches: 两次运行之间的补丁与回滚，按落账顺序。

    Returns:
        最近 3 次补丁各自的事务标识与路径，以分号分隔；更早的补丁以`N earlier, then`开头报数量。
    """
    shown = patches[-_MAX_LISTED_PATCHES:]
    listed = "; ".join(
        f"transaction_id={patch.transaction_id} ({_listed_paths(patch.paths)})"
        if patch.transaction_id is not None
        else f"({_listed_paths(patch.paths)})"
        for patch in shown
    )
    omitted = len(patches) - len(shown)
    return f"{omitted} earlier, then {listed}" if omitted else listed


def _identical_run_count(
    previous: _Run | None,
    since: Sequence[_Patch],
    returncode: int,
    output_sha256: tuple[str, str] | None,
) -> int:
    """返回这次运行连同紧挨在它之前、结果完全相同的运行一共几次。

    只有同一条命令上一次运行之后没有补丁（`since`为空）、这次有输出摘要（stdout与stderr两份摘要），
    且退出码与输出摘要都和上一次相同时，才在上一次的计数上加 1；否则从 1 重新计数。

    Args:
        previous: 同一命令的上一次运行；`None`表示第一次运行。
        since: 两次运行之间的补丁与回滚。
        returncode: 这次的退出码。
        output_sha256: 这次的输出摘要对；`None`表示缺失。

    Returns:
        连续相同结果的次数，至少为 1。
    """
    if previous is None or since or output_sha256 is None:
        return 1
    if (previous.returncode, previous.output_sha256) != (returncode, output_sha256):
        return 1
    return previous.identical_runs + 1


def _is_regression(previous: _Run, returncode: int, since: Sequence[_Patch]) -> bool:
    """判断这次运行是否构成回归：上一次退出码为 0，这次不为 0，且两次之间应用过补丁。

    Args:
        previous: 同一命令的上一次运行。
        returncode: 这次的退出码。
        since: 两次运行之间的补丁与回滚。

    Returns:
        三个条件都成立时返回真，否则返回假。
    """
    return previous.returncode == 0 and returncode != 0 and bool(since)
