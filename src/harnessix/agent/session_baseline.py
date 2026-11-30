"""会话基线：会话开始前工作区已有的未提交改动由宿主记录、告知模型，并在Turn完成前复核。

用户常带着未提交的修改开始会话，任务环境也可能在开始前改过工作区。模型在git status里看到这些
改动时无从判断来历，曾在收尾“清理”时把它们还原（一次评测中模型还原了环境预先改好的测试配置，
源码修复正确却整题失败；同批另有11次没有后果的误还原）。哪些改动先于会话存在，是宿主在第一个
模型步骤之前就能确定的事实，由宿主直接告知，不留给模型猜：

- Thread的第一个模型步骤之前，经git_status所用的同一Git只读端口观察一次工作区，把已有的未提交
  改动与未跟踪文件写成一条宿主说明（用户消息Item），随初始输入进入模型上下文；
- 说明的末行是一条JSON记录，宿主此后只读这一行：基线随Thread历史持久、重放确定，不另设存储，
  也不向Git对象库写入快照；
- git_status、git_review结果里属于基线的条目标记pre_existing；
- Turn将要完成时复核基线条目，已被还原或删除的补发一次宿主说明，让模型恢复。每个Turn至多一次，
  每个路径在整个Thread里只提示一次：用户明确要求的改动只多花一步，不循环、不逐轮重复。

不是Git仓库、未绑定Git、读取失败或工作区干净时不落任何事件，行为与未启用时相同。基线只记录
路径与状态码，不保存文件内容；宿主不替模型恢复文件。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Literal, Protocol
from uuid import UUID, uuid5

from pydantic import JsonValue

from harnessix.agent.completion_guard import host_notice_events
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel
from harnessix.thread.models import (
    EventDraft,
    TextContent,
    Thread,
    ToolResultContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer_support import get_turn
from harnessix.tools.contracts import MAX_RESULT_BYTES, ReadToolError
from harnessix.tools.git_contracts import GitStatusEntry, GitStatusOutput

# 基线记录（`SessionBaseline`）的版本号，同时是派生基线说明Item身份的名字
# （`uuid5(turn_id, SESSION_BASELINE_VERSION)`）；改动它会让已持久的记录与身份都对不上。
SESSION_BASELINE_VERSION: Literal["harnessix.session-baseline/v1"] = "harnessix.session-baseline/v1"
# 丢失补发记录（`BaselineLoss`）的版本号，同时是派生补发说明Item身份的名字
# （`uuid5(turn_id, BASELINE_LOSS_VERSION)`）。
BASELINE_LOSS_VERSION: Literal["harnessix.session-baseline-loss/v1"] = (
    "harnessix.session-baseline-loss/v1"
)
# 记录进入模型上下文，压缩时又作为当前Turn的用户消息整条保留（计入小窗口模型的保留预算），
# 复核时这些路径还要全部放进一条Git命令行，条目数和字节数都必须有界。
# Git先列已跟踪文件的改动、后列未跟踪文件，截断时留下的是无法重新生成的那一部分。
# 基线记录至多保留的条目数（ADR 0131决策4）。
MAX_BASELINE_ENTRIES = 64
# 基线记录里`changes`各条按JSON字符串编码后的UTF-8字节数之和（每条另加1字节分隔）的上限，
# 单位是字节，取值4 KiB（ADR 0131决策4）。
MAX_BASELINE_RECORD_BYTES = 4 * 1024
# 结果里要给基线条目加`pre_existing`标记的Git只读工具名；
# `git_diff`返回文本，不标记（ADR 0131决策5）。
MARKED_GIT_TOOLS = ("git_status", "git_review")

# 以下英文正文都会原样发给模型，属于提示词。
# 开场说明：基线完整列出时的正文，即末行JSON记录之前的全部文字。
_ANNOUNCEMENT = (
    "[Harnessix host notice] Before this session started, the workspace already had the "
    "uncommitted changes recorded below (git status --short codes; ?? is an untracked file). "
    "They are not your changes. Leave these files as they are: do not revert, delete or clean "
    "them up, unless the user asks you to change them."
)
# 开场说明的补充句：基线被截断时接在`_ANNOUNCEMENT`之后，`{listed}`是实际列出的条目数。
_ANNOUNCEMENT_INCOMPLETE = (
    " The record lists only the first {listed} entries: treat any other modified or untracked "
    "file that you did not create or change yourself as pre-existing too."
)
# 开场说明的另一种正文：改动多到Git状态读取超出上限、一条都列不出时使用。
_ANNOUNCEMENT_UNLISTED = (
    "[Harnessix host notice] Before this session started, the workspace already had uncommitted "
    "changes, too many to list. They are not your changes. Leave every modified or untracked "
    "file that you did not create or change yourself as it is: do not revert, delete or clean "
    "it up, unless the user asks you to change it."
)
# 完成前复核发现基线改动丢失时补发说明的正文，末行另接`BaselineLoss`记录。
_LOSS_NOTICE = (
    "[Harnessix host notice] Your last response had no tool call, so it would end the task, but "
    "the files recorded below had uncommitted changes before this session started and those "
    "changes are gone now: the files were reverted or deleted. If you did that, restore each "
    "file to the content it had before the session (for example re-apply the diff you saw, or "
    "run git stash pop if you stashed it), then reply with your final summary. If the user "
    "asked for this change, or a file cannot be restored, leave it and say so in the summary."
)
# Git工具结果里至少一个条目被标记`pre_existing`时写入`pre_existing_note`的说明句。
_PRE_EXISTING_NOTE = (
    "Entries with pre_existing=true already had uncommitted changes before this session "
    "started. They are not your changes: leave them as they are unless the user asks. A diff "
    "of such a file also shows those earlier changes."
)
# 基线记录不完整（`truncated`为真）时写入`pre_existing_note`的说明句：
# 未标记的条目也可能先于会话存在。
_PRE_EXISTING_INCOMPLETE = (
    "The host's record of changes that existed before this session is incomplete: an entry "
    "that you did not create or change yourself may be pre-existing too, so leave it as it is "
    "unless the user asks."
)


class WorkspaceChangeObserver(Protocol):
    """宿主观察Workspace未提交改动的只读端口。

    产品由`CodingToolRuntime`经`git_status`所用的同一Git只读端口实现（同样的仓库根校验、配置守卫、
    命令行与解析器）；`AgentRuntime(session_baseline=...)`注入后会话基线机制才生效，未注入时为None，
    行为与未启用相同。端口只读Workspace，不向Git对象库写任何内容。
    """

    async def workspace_changes(
        self, cancel: CancelToken, *, paths: tuple[str, ...] = ()
    ) -> GitStatusOutput | None:
        """读取Workspace相对HEAD的未提交改动与未跟踪文件。

        Args:
            cancel: 当前Turn的取消令牌；令牌触发时实现应停止读取。
            paths: 只观察这些路径（相对仓库根，按字面pathspec匹配）；空元组表示观察整个Workspace。
                路径只来自宿主先前的状态观察，不接受模型输入。

        Returns:
            与`git_status`结果同形的状态观察；没有可用的Git（未绑定git可执行文件）时为None。

        Raises:
            ReadToolError: Git只读端口拒绝或读取失败；改动多到超出Git状态读取上限时错误码是
                `limit_exceeded`。
            KernelError: 实现报告的其他读取失败，例如产品实现在工具运行时已关闭时报
                `tool_runtime_closed`。
            OSError: 启动或读取Git进程失败。
        """
        ...


# 会话基线记录：基线宿主说明（用户消息Item，身份`session_baseline_item_id(turn_id)`）
# 正文的末行JSON。
# 由`baseline_announcement`在Thread第一个模型步骤之前写入一次，随Thread历史持久、重放确定；
# `recorded_baseline`读回，供Git工具结果标记（`mark_pre_existing`）与完成前复核
# （`baseline_loss_notice`）使用。版本号`spec_version`变化时旧记录读不回，按“没有基线”处理。
class SessionBaseline(ContractModel):
    """宿主说明末行的记录：changes逐条是“XY 路径”，即git status --short的写法。"""

    # 记录格式版本，固定为`harnessix.session-baseline/v1`。
    spec_version: Literal["harnessix.session-baseline/v1"] = SESSION_BASELINE_VERSION
    # 观察时的HEAD提交号；仓库还没有提交或改动多到列不出时为None。复核时HEAD不同则不判断丢失。
    head_oid: str | None = None
    # 列出的基线条目，每条是两位`git status --short`状态码、一个空格和相对仓库根的路径；
    # 至多`MAX_BASELINE_ENTRIES`条且总量不超过`MAX_BASELINE_RECORD_BYTES`；列不出时为空元组。
    changes: tuple[str, ...] = ()
    # None表示改动多到状态读取超限，总数未知。
    total_entries: int | None = None
    # 为真表示`changes`没有列全：状态观察本身被截断，或超出条目数、字节数上限，或一条都列不出。
    truncated: bool = False

    @property
    def codes(self) -> dict[str, str]:
        """路径到两位状态码的映射；键是`changes`每条去掉前3个字符后的路径，值是前2个字符的状态码。"""
        return {change[3:]: change[:2] for change in self.changes}


# 基线丢失补发记录：补发说明（用户消息Item，身份`baseline_loss_item_id(turn_id)`）正文的末行JSON。
# 由`baseline_loss_notice`写入，每个Turn至多一条；后续复核读回全部Turn的记录，已提示过的路径
# 在整个Thread里不再提示。
class BaselineLoss(ContractModel):
    """补发说明末行的记录：本次提示的路径；后续Turn据此不再重复提示。"""

    # 记录格式版本，固定为`harnessix.session-baseline-loss/v1`。
    spec_version: Literal["harnessix.session-baseline-loss/v1"] = BASELINE_LOSS_VERSION
    # 本次提示为已丢失的基线路径（相对仓库根），按基线记录中的顺序排列，非空。
    paths: tuple[str, ...]


# 开始前的告知与完成前的复核签名相同，Runtime用同一方式落账。
# 参数依次是观察端口、当前Thread、当前Turn的身份与取消令牌；返回要提交的事件草稿，为空表示不落账。
BaselineNotice = Callable[
    [WorkspaceChangeObserver, Thread, UUID, CancelToken], Awaitable[list[EventDraft]]
]


def session_baseline_item_id(turn_id: UUID) -> UUID:
    """派生记录基线的宿主说明在其所在Turn内的稳定身份。

    Args:
        turn_id: 基线说明所在Turn的身份，即Thread中第一个运行模型步骤的Turn。

    Returns:
        `uuid5(turn_id, SESSION_BASELINE_VERSION)`；同一Turn总是得到同一身份，
        重放与恢复时可据此查找。
    """
    return uuid5(turn_id, SESSION_BASELINE_VERSION)


def baseline_loss_item_id(turn_id: UUID) -> UUID:
    """派生基线改动丢失时补发说明的稳定身份；每个Turn至多一条。

    Args:
        turn_id: 补发说明所在Turn的身份。

    Returns:
        `uuid5(turn_id, BASELINE_LOSS_VERSION)`；同一Turn总是得到同一身份，
        `baseline_loss_notice`据此判断本Turn是否已经补发过。
    """
    return uuid5(turn_id, BASELINE_LOSS_VERSION)


def is_session_baseline_notice(turn_id: UUID, item_id: UUID) -> bool:
    """判断一个Item是否为会话基线的两种宿主说明之一。

    这两条说明只给模型看；Product UI据此不把它们显示成用户发言。

    Args:
        turn_id: Item所在Turn的身份。
        item_id: 要判断的Item身份。

    Returns:
        `item_id`等于该Turn的基线说明身份或丢失补发说明身份时为True，否则为False。
    """
    return item_id in (session_baseline_item_id(turn_id), baseline_loss_item_id(turn_id))


def recorded_baseline(thread: Thread) -> SessionBaseline | None:
    """从Thread历史中读回会话基线记录。

    按Turn顺序查找第一条基线说明并解析其末行；基线只在Thread第一个模型步骤之前记录一次，
    所以至多找到一条。

    Args:
        thread: 当前Thread的持久投影。

    Returns:
        找到并能解析的基线记录；Thread没有基线说明，或说明末行不是合法记录时为None。
    """
    for turn in thread.turns:
        baseline = _record(turn, session_baseline_item_id(turn.turn_id), SessionBaseline)
        if baseline is not None:
            return baseline
    return None


async def baseline_announcement(
    observer: WorkspaceChangeObserver, thread: Thread, turn_id: UUID, cancel: CancelToken
) -> list[EventDraft]:
    """会话尚未改动Workspace时观察一次，返回告知已有改动的说明事件；无可告知时为空。

    流程：
    1. 只有`_session_untouched`成立（非Fork、当前Turn仍是`accepted`、Thread没有运行过模型步骤且
       没有基线记录）才继续，否则返回空列表；
    2. 经`_observed_changes`观察整个Workspace：读不到（不是仓库、Git不可用、其他读取失败）时
       返回空列表；
       超出读取上限时记成一条列不出条目的截断基线；
    3. 把观察收成有界记录（`_bounded_baseline`），Workspace干净时返回空列表；
    4. 生成一条已完成的用户消息宿主说明（英文正文加末行JSON记录）的两条事件草稿。
    本函数不提交事件，由调用方（`HostNoticePublisher.publish_session_baseline_notice`）落账。

    Args:
        observer: Workspace改动观察端口。
        thread: 当前Thread的持久投影，用于判断会话是否已动过Workspace。
        turn_id: 当前Turn的身份；说明落在这个Turn里，身份由它派生。
        cancel: 当前Turn的取消令牌，传给观察端口。

    Returns:
        `ItemStarted`与`ItemFinished`两条事件草稿；不满足记录条件、读不到或Workspace干净时为空列表。
    """
    if not _session_untouched(thread, turn_id):
        return []
    try:
        status = await _observed_changes(observer, cancel)
    except ReadToolError:
        # 改动多到超出Git状态读取上限：列不出条目，但“开始前已有大量未提交改动”仍是确定的事实。
        baseline: SessionBaseline | None = SessionBaseline(truncated=True)
    else:
        baseline = None if status is None else _bounded_baseline(status)
    if baseline is None:
        return []
    return host_notice_events(turn_id, session_baseline_item_id(turn_id), _announcement(baseline))


async def baseline_loss_notice(
    observer: WorkspaceChangeObserver, thread: Thread, turn_id: UUID, cancel: CancelToken
) -> list[EventDraft]:
    """Turn将要完成时复核基线：有未提示过的条目被还原或删除则返回补发说明事件，否则为空。

    流程：
    1. 读回基线记录；没有记录、记录里没有列出条目、本Turn已补发过、模型步骤数或已记账的Token
       总量已达Turn预算时返回空列表；
    2. 只对基线路径做一次限定路径的状态观察；超出读取上限或读不到时返回空列表（不判断）；
    3. 用`lost_changes`找出丢失路径，去掉任何Turn的补发说明里已提示过的路径；
    4. 仍有路径时生成一条用户消息宿主说明（英文正文加末行`BaselineLoss`记录）的事件草稿。
    本函数不提交事件；调用方落账后该说明像Steering一样使本步重入。

    Args:
        observer: Workspace改动观察端口。
        thread: 当前Thread的持久投影。
        turn_id: 将要完成的当前Turn的身份。
        cancel: 当前Turn的取消令牌，传给观察端口。

    Returns:
        补发说明的`ItemStarted`与`ItemFinished`两条事件草稿；无需补发时为空列表。
    """
    baseline = recorded_baseline(thread)
    turn = get_turn(thread, turn_id)
    # 第1步：没有可复核的基线、本Turn已补发过或预算已用尽时不复核。
    if (
        baseline is None
        or not baseline.changes
        or _item_text(turn, baseline_loss_item_id(turn_id)) is not None
        # 预算用尽时Turn无法再走一步，补发只会把完成变成失败。
        or turn.model_steps >= turn.budget.max_steps
        or turn.usage.total_tokens >= turn.budget.max_tokens
    ):
        return []
    # 第2步：只观察基线路径；超出读取上限与读不到一样不判断。
    try:
        status = await _observed_changes(observer, cancel, tuple(baseline.codes))
    except ReadToolError:
        return []
    if status is None:
        return []
    # 第3步：整个Thread里提示过的路径不再提示，用户要求的还原只多花一步。
    reported = {path for earlier in thread.turns for path in _reported_losses(earlier)}
    lost = tuple(path for path in lost_changes(baseline, status) if path not in reported)
    if not lost:
        return []
    notice = f"{_LOSS_NOTICE}\n{BaselineLoss(paths=lost).model_dump_json()}"
    return host_notice_events(turn_id, baseline_loss_item_id(turn_id), notice)


def lost_changes(baseline: SessionBaseline, current: GitStatusOutput) -> tuple[str, ...]:
    """基线条目中改动已不在（路径不再出现在状态里）或文件在会话中被删除的路径。

    HEAD已移动（提交、切换分支）或当前状态不完整时，无法据状态判断改动去向，返回空。

    判定规则：路径不再出现在当前状态里（已还原，或未跟踪文件已删除），或当前状态码含`D`而
    基线状态码不含`D`（开始前不是删除，现在被删除），都算丢失。改动被改写成别的内容不算丢失。

    Args:
        baseline: 读回的会话基线记录。
        current: 对基线路径的一次当前状态观察。

    Returns:
        丢失的路径，按基线记录中的顺序排列；HEAD不同、观察被截断或没有丢失时为空元组。
    """
    if current.head_oid != baseline.head_oid or current.truncated:
        return ()
    present = {entry.path: _short_code(entry) for entry in current.entries}
    return tuple(
        path
        for path, code in baseline.codes.items()
        if path not in present or ("D" in present[path] and "D" not in code)
    )


def mark_pre_existing(
    tool: str, result: ToolResultContent, baseline: SessionBaseline | None, *, max_chars: int
) -> ToolResultContent:
    """给git_status、git_review结果中属于会话基线的条目加pre_existing标记，并附一句说明。

    结果形状不符、没有可说明的内容，或标记后超出结果上限时原样返回：标记不得让有效结果失效。

    流程：
    1. 没有基线、工具不在`MARKED_GIT_TOOLS`或结果不是`succeeded`时原样返回；
    2. 找到状态对象（`git_status`是结果本身，`git_review`是结果的`status`字段）与其`entries`列表，
       形状不符时原样返回；
    3. 路径属于基线的条目加`pre_existing: true`；有条目被标记时附`_PRE_EXISTING_NOTE`，基线被截断时
       附`_PRE_EXISTING_INCOMPLETE`，两句都没有时原样返回；
    4. 标记后的输出超过`MAX_RESULT_BYTES`字节或整个结果的JSON超过`max_chars`个字符时原样返回，
       否则返回标记后的新结果。

    Args:
        tool: 工具名；只有`git_status`与`git_review`会被标记。
        result: 工具返回的结果，尚未经`validate_tool_result`校验。
        baseline: 读回的会话基线；None表示Thread没有基线，不标记。
        max_chars: 整个结果序列化为JSON后允许的Unicode字符数上限，调用方传入Turn预算的
            `max_output_chars`。

    Returns:
        标记后的新结果；不需要或不能标记时返回原`result`对象本身。
    """
    if baseline is None or tool not in MARKED_GIT_TOOLS or result.outcome != "succeeded":
        return result
    # 第2步：git_review把状态对象放在status字段里，git_status的输出本身就是状态对象。
    output = result.output
    status = output.get("status") if tool == "git_review" and isinstance(output, dict) else output
    entries = status.get("entries") if isinstance(status, dict) else None
    if (
        not isinstance(output, dict)
        or not isinstance(status, dict)
        or not isinstance(entries, list)
    ):
        return result
    # 第3步：逐条标记并决定附哪几句说明。
    codes = baseline.codes
    marked: list[JsonValue] = [
        {**entry, "pre_existing": True}
        if isinstance(entry, dict) and entry.get("path") in codes
        else entry
        for entry in entries
    ]
    notes = [
        *((_PRE_EXISTING_NOTE,) if marked != entries else ()),
        *((_PRE_EXISTING_INCOMPLETE,) if baseline.truncated else ()),
    ]
    if not notes:
        return result
    marked_status = {**status, "entries": marked, "pre_existing_note": " ".join(notes)}
    marked_output = {**output, "status": marked_status} if tool == "git_review" else marked_status
    candidate = result.model_copy(update={"output": marked_output})
    # 第4步：标记让结果超限时宁可不标记，避免有效结果因附加字段被判超限而失效。
    if (
        len(json.dumps(marked_output, ensure_ascii=False).encode()) > MAX_RESULT_BYTES
        or len(candidate.model_dump_json()) > max_chars
    ):
        return result
    return candidate


async def _observed_changes(
    observer: WorkspaceChangeObserver, cancel: CancelToken, paths: tuple[str, ...] = ()
) -> GitStatusOutput | None:
    """一次观察；读不到（不是仓库、Git不可用、超时）按没有观察处理，不影响Turn。

    只有超出读取上限照原样上抛：那是“改动多到列不出”，与“读不到”含义不同。

    Args:
        observer: Workspace改动观察端口。
        cancel: 当前Turn的取消令牌。
        paths: 只观察这些路径；空元组表示观察整个Workspace。

    Returns:
        状态观察；端口返回None，或读取失败（错误码不是`limit_exceeded`的`ReadToolError`、
        `KernelError`、`OSError`）时为None。

    Raises:
        ReadToolError: 端口报告错误码`limit_exceeded`（改动多到超出读取上限）时原样上抛。
    """
    try:
        return await observer.workspace_changes(cancel, paths=paths)
    except ReadToolError as error:
        if error.code == "limit_exceeded":
            raise
        return None
    except (KernelError, OSError):
        return None


def _session_untouched(thread: Thread, turn_id: UUID) -> bool:
    """本Thread还没有运行过模型步骤、也没有记录过基线：此刻的工作区里没有本会话的改动。

    Fork继承的历史里已有来源会话的改动，子Thread开始时的工作区不是“会话之前”的状态，不记录。

    Args:
        thread: 当前Thread的持久投影。
        turn_id: 当前Turn的身份。

    Returns:
        Thread不是Fork、当前Turn仍处于`accepted`、全部Turn的模型步骤数都为0、且没有任何Turn
        记录过基线时为True，否则为False。
    """
    return (
        thread.fork_snapshot is None
        and get_turn(thread, turn_id).status == TurnStatus.ACCEPTED
        and all(turn.model_steps == 0 for turn in thread.turns)
        and all(
            _item_text(turn, session_baseline_item_id(turn.turn_id)) is None
            for turn in thread.turns
        )
    )


def _bounded_baseline(status: GitStatusOutput) -> SessionBaseline | None:
    """把一次状态观察收成有界记录；工作区干净时为None。

    按状态中的顺序取前`MAX_BASELINE_ENTRIES`条，逐条累加其JSON字符串编码的UTF-8字节数（每条另加
    1字节分隔），加上一条就超过`MAX_BASELINE_RECORD_BYTES`时停止。

    Args:
        status: 对整个Workspace的一次状态观察。

    Returns:
        有界的基线记录，`truncated`在列出的条目少于状态总数时为真；`total_entries`为0时为None。
    """
    if not status.total_entries:
        return None
    changes: list[str] = []
    # 已列出条目的累计字节数，与MAX_BASELINE_RECORD_BYTES比较。
    size = 0
    for entry in status.entries[:MAX_BASELINE_ENTRIES]:
        change = f"{_short_code(entry)} {entry.path}"
        size += len(json.dumps(change, ensure_ascii=False).encode()) + 1
        if size > MAX_BASELINE_RECORD_BYTES:
            break
        changes.append(change)
    return SessionBaseline(
        head_oid=status.head_oid,
        changes=tuple(changes),
        total_entries=status.total_entries,
        truncated=status.total_entries > len(changes),
    )


def _short_code(entry: GitStatusEntry) -> str:
    """把一条状态条目的索引与工作区状态拼成两位`git status --short`状态码。

    porcelain v2用“.”表示未改动；换成模型在git status --short里见到的空格。

    Args:
        entry: Git状态观察中的一个条目。

    Returns:
        两个字符的状态码，例如`" M"`、`"??"`。
    """
    return (entry.index_status + entry.worktree_status).replace(".", " ")


def _announcement(baseline: SessionBaseline) -> str:
    """告知正文加末行记录；列不出条目或记录不完整时照实说明，并让模型按“不是自己改的”推断其余文件。

    Args:
        baseline: 要告知的基线记录。

    Returns:
        英文说明与换行加记录JSON组成的正文：没有条目时用`_ANNOUNCEMENT_UNLISTED`，被截断时用
        `_ANNOUNCEMENT`加`_ANNOUNCEMENT_INCOMPLETE`，完整时用`_ANNOUNCEMENT`。
    """
    if not baseline.changes:
        prose = _ANNOUNCEMENT_UNLISTED
    elif baseline.truncated:
        prose = _ANNOUNCEMENT + _ANNOUNCEMENT_INCOMPLETE.format(listed=len(baseline.changes))
    else:
        prose = _ANNOUNCEMENT
    return f"{prose}\n{baseline.model_dump_json()}"


def _item_text(turn: Turn, item_id: UUID) -> str | None:
    """读取Turn内指定身份的文本Item正文。

    Args:
        turn: 要查找的Turn。
        item_id: 要查找的Item身份。

    Returns:
        该Item的文本正文；Turn里没有这个身份的Item，或它的内容不是文本时为None。
    """
    for item in turn.items:
        if item.item_id == item_id and isinstance(item.content, TextContent):
            return item.content.text
    return None


def _record[Record: ContractModel](turn: Turn, item_id: UUID, model: type[Record]) -> Record | None:
    """读回宿主说明末行的记录；说明不存在或末行不是该记录时为None。

    Args:
        turn: 说明所在的Turn。
        item_id: 说明Item的身份。
        model: 末行记录的合同类型（`SessionBaseline`或`BaselineLoss`）。

    Returns:
        解析成功的记录；说明不存在，或最后一个换行之后的文字不能按`model`解析时为None。
    """
    text = _item_text(turn, item_id)
    if text is None:
        return None
    try:
        return model.model_validate_json(text.rsplit("\n", 1)[-1])
    except ValueError:
        return None


def _reported_losses(turn: Turn) -> tuple[str, ...]:
    """读取一个Turn的丢失补发说明已提示过的路径。

    Args:
        turn: 要读取的Turn。

    Returns:
        该Turn补发记录中的路径；该Turn没有补发说明或记录不能解析时为空元组。
    """
    loss = _record(turn, baseline_loss_item_id(turn.turn_id), BaselineLoss)
    return () if loss is None else loss.paths
