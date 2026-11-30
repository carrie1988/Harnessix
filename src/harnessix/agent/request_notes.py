"""请求只追加：预算与可执行工具的宿主说明落为历史Item，不再逐请求附在末尾（ADR 0132）。

逐请求附加的说明每次都不同，下一请求又要把旧的去掉：服务端前缀缓存只能复用到旧说明之前，
模型刚生成的回复也得重算。显式开启后（AgentRuntime的history_notes）：

- 预算说明只在跨过关口时各发一次：剩一半、剩四分之一、最后十次调用；每个关口都同时按步数、
  累计Token与Turn时间预算判断，“最后十次”的Token等价是“按上一请求的尺寸只够再发十次”，
  时间等价是“剩余不足十分之一”；
- 目录说明只在配置了工具视图时发：每个Turn的首个请求一条，此后本步可执行集合或选择约束与
  本Turn上一条目录说明不同时再发一条；没有工具视图时可执行集合整轮不变，不发；
- 说明是已完成的用户消息Item，之后一直留在历史里，请求因而等于“上一请求＋新内容”。

告知上限（AgentRuntime的limits_notice，ADR 0180，无人值守运行开启）：Turn的首个请求之前写一条
上限说明（时限、调用上限、到上限即中止且没有最终答复）；预算关口说明即使没有开启history_notes
也照样落为历史Item，否则这类运行的模型自始至终收不到任何预算或时间信息。未开启history_notes时
目录说明仍由Provider映射逐请求附加。

判定只读本Turn已持久化的事实与当前时刻；说明Item的身份由Turn与关口（或目录说明序号）派生，
说明一经写入即是持久事实，重放不再读时钟。
非职责：不做预算准入（仍由Runtime与Reducer负责），不改变可执行集合，不替模型收尾。
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timedelta
from enum import IntEnum
from typing import Protocol
from uuid import UUID, uuid5

from harnessix.agent.completion_guard import host_notice_events
from harnessix.agent.ports import ModelToolSelection, ModelToolView
from harnessix.domain.models import ToolDescriptor, utc_now
from harnessix.models._history import tool_catalog_update
from harnessix.session.ports import SessionStore
from harnessix.thread.models import EventDraft, TextContent, Turn, TurnStatus
from harnessix.thread.reducer import get_turn

REQUEST_NOTES_VERSION = "harnessix.request-notes/v1"
# “最后十次调用”关口：留给收尾（落实改动、验证、可能的一次修复、最终答复）的调用数。
FINAL_CALLS = 10
# 时间上的“最后十次”：剩余时间不足时间预算的这一份之一。
FINAL_TIME_DIVISOR = 10
_HOST_NOTICE = "[Harnessix host notice] "


class BudgetLevel(IntEnum):
    """预算关口，数值越大越紧；一个Turn内每个关口至多提醒一次，且只向更紧的关口推进。"""

    HALF = 1
    QUARTER = 2
    FINAL = 3


_ADVICE = {
    BudgetLevel.HALF: (
        "About half of the budget is used. Decide what is still needed to finish and verify "
        "the work, and leave out the rest."
    ),
    BudgetLevel.QUARTER: (
        "About a quarter of the budget is left. Finish the work now and verify it."
    ),
    BudgetLevel.FINAL: (
        "When the budget runs out the task is cut off at once and ends as failed, without a "
        "final answer. Stop exploring: make sure your work is in place, check it once with the "
        "most relevant test or command, then reply with your final summary."
    ),
}


class RequestNotesHost(Protocol):
    store: SessionStore
    _history_notes: bool
    _limits_notice: bool
    _model_tool_view: ModelToolView | None

    def _model_tools_for_turn(self, turn: Turn) -> ModelToolSelection: ...

    def _model_facing_definitions(self) -> tuple[ToolDescriptor, ...]: ...

    def _lock(self, thread_id: UUID) -> AbstractAsyncContextManager[None]: ...


def budget_note_item_id(turn_id: UUID, level: BudgetLevel) -> UUID:
    """本Turn某个预算关口说明的稳定身份。"""
    return uuid5(turn_id, f"{REQUEST_NOTES_VERSION}:budget:{level.name.lower()}")


def catalog_note_item_id(turn_id: UUID, ordinal: int) -> UUID:
    """本Turn第ordinal条（从0起）目录说明的稳定身份。"""
    return uuid5(turn_id, f"{REQUEST_NOTES_VERSION}:catalog:{ordinal}")


def limits_note_item_id(turn_id: UUID) -> UUID:
    """本Turn上限说明的稳定身份；每个Turn至多一条。"""
    return uuid5(turn_id, f"{REQUEST_NOTES_VERSION}:limits")


def request_note_ids(turn_id: UUID, item_ids: Iterable[UUID]) -> frozenset[UUID]:
    """item_ids（本Turn的Item，按持久顺序）中属于上限、预算或目录说明的身份。

    目录说明按序号递增识别，所以要求顺序完整；界面与工具视图据此把说明与真实用户输入分开。
    """
    budget = {budget_note_item_id(turn_id, level) for level in BudgetLevel}
    budget.add(limits_note_item_id(turn_id))
    ordinal = 0
    next_catalog = catalog_note_item_id(turn_id, ordinal)
    found: set[UUID] = set()
    for item_id in item_ids:
        if item_id in budget:
            found.add(item_id)
        elif item_id == next_catalog:
            found.add(item_id)
            ordinal += 1
            next_catalog = catalog_note_item_id(turn_id, ordinal)
    return frozenset(found)


def without_request_notes(turn: Turn, *, detached: bool = True) -> Turn:
    """给工具视图的Turn：说明不是用户的新输入，不应改变视图对“最近一次用户输入”的判断。

    默认是独立的深拷贝；detached为False时是共享其余对象的浅副本，只能交给不修改、不保留它的读取方。
    """
    notes = request_note_ids(turn.turn_id, (item.item_id for item in turn.items))
    kept = tuple(item for item in turn.items if item.item_id not in notes)
    visible = turn.model_copy(update={"items": kept})
    return visible.model_copy(deep=True) if detached else visible


def tool_view_turn(view: ModelToolView, turn: Turn) -> Turn:
    """交给视图select的Turn：只有声明reads_turn_in_place为True的视图拿浅副本（ADR 0168）。"""
    in_place = getattr(view, "reads_turn_in_place", False) is True
    return without_request_notes(turn, detached=not in_place)


def calls_left(turn: Turn) -> int:
    """还能发起的主模型请求数（含即将发起的这一次）；失败重试与主步骤共用步数预算。"""
    attempts = turn.model_attempts
    retries = len(attempts) - len({attempt.step for attempt in attempts})
    return max(0, turn.budget.max_steps - turn.model_steps - retries)


def affordable_calls(turn: Turn) -> int | None:
    """剩余Token按最近一次完整请求的实际输入＋输出折算还能发几次；没有完整用量时不折算。"""
    last = next((a.usage for a in reversed(turn.model_attempts) if a.status == "completed"), None)
    if last is None or not last.input_tokens:
        return None
    size = last.input_tokens + (last.output_tokens or 0)
    return _tokens_left(turn) // size


def seconds_left(turn: Turn, now: datetime) -> float:
    """Turn时间预算在now时刻还剩多少秒；期限与Reducer一致，从Turn创建时起算。"""
    deadline = turn.created_at + timedelta(seconds=turn.budget.timeout_seconds)
    return max(0.0, (deadline - now).total_seconds())


def budget_level(turn: Turn, now: datetime | None = None) -> BudgetLevel | None:
    """当前所处的最紧关口；预算用掉不到一半时为None。

    “最后十次”只在剩余不足四分之一时成立：步数预算本来就小的任务，不在刚开始时就催促收尾。
    now为None时只看账本（步数与Token），不看时间预算。
    """
    calls, tokens, budget = calls_left(turn), _tokens_left(turn), turn.budget
    seconds = None if now is None else seconds_left(turn, now)

    def within(divisor: int) -> bool:
        return (
            calls * divisor <= budget.max_steps
            or tokens * divisor <= budget.max_tokens
            or (seconds is not None and seconds * divisor <= budget.timeout_seconds)
        )

    if not within(2):
        return None
    if not within(4):
        return BudgetLevel.HALF
    affordable = affordable_calls(turn)
    if (
        calls <= FINAL_CALLS
        or (affordable is not None and affordable <= FINAL_CALLS)
        or (seconds is not None and seconds * FINAL_TIME_DIVISOR <= budget.timeout_seconds)
    ):
        return BudgetLevel.FINAL
    return BudgetLevel.QUARTER


def budget_note(turn: Turn, level: BudgetLevel, now: datetime | None = None) -> str:
    """关口说明正文：先给宿主账本里的事实，再给一句下一步建议。

    Token与时间只在用掉一半以上时才写出：没有用紧的那一项写出来只是干扰。
    """
    budget, tokens = turn.budget, _tokens_left(turn)
    facts = f"{calls_left(turn)} of {budget.max_steps} model calls are left"
    if tokens * 2 <= budget.max_tokens:
        facts += f"; {tokens:,} of {budget.max_tokens:,} tokens are left"
        affordable = affordable_calls(turn)
        if affordable is not None:
            facts += f", enough for about {affordable} more calls at the current request size"
    if now is not None and (seconds := seconds_left(turn, now)) * 2 <= budget.timeout_seconds:
        facts += f"; {_time_left(seconds, budget.timeout_seconds)}"
    return f"{_HOST_NOTICE}Budget checkpoint: {facts}. {_ADVICE[level]}"


def _time_left(seconds: float, timeout: float) -> str:
    if timeout >= 120:
        return f"about {round(seconds / 60)} of {round(timeout / 60)} minutes are left"
    return f"about {round(seconds)} of {round(timeout)} seconds are left"


def limits_note(turn: Turn) -> str:
    """上限说明正文：本Turn的时限与调用上限、到上限的后果，以及之后还会有剩余量的说明。

    只写整轮不变的预算事实，不读时钟。累计Token上限只提一句：数值对模型没有可操作的含义，
    用紧时由关口说明给出剩余量。
    """
    timeout = turn.budget.timeout_seconds
    duration = f"{round(timeout / 60)} minutes" if timeout >= 120 else f"{round(timeout)} seconds"
    return (
        f"{_HOST_NOTICE}This run has fixed limits: about {duration} and "
        f"{turn.budget.max_steps} model calls (a token budget also applies). When a limit is "
        "reached the run is cut off at once and ends as failed, without a final answer. Have "
        "your work in place and give your final answer before then. Later notices will tell "
        "you how much is left."
    )


def request_note_events(
    turn: Turn, catalog: str | None, now: datetime | None = None, *, limits: bool = False
) -> list[EventDraft]:
    """下一步模型请求之前到期的说明事件；没有到期的说明时为空。

    catalog是本步目录说明的完整正文（不需要说明时为None，见_catalog_note）：与本Turn上一条不同才发。
    更紧的预算关口已提醒过时，不再补发较松的关口。now为None时不看时间预算。
    limits为真时，本Turn还没有发起过模型请求且没有上限说明，就先写一条：只在Turn开头写，
    中途才开启（例如升级后续跑的Turn）不补发。
    """
    turn_id = turn.turn_id
    present = {item.item_id for item in turn.items}
    events: list[EventDraft] = []
    if limits and turn.model_steps == 0 and limits_note_item_id(turn_id) not in present:
        events += host_notice_events(turn_id, limits_note_item_id(turn_id), limits_note(turn))
    level = budget_level(turn, now)
    if level is not None and not any(
        budget_note_item_id(turn_id, seen) in present for seen in BudgetLevel if seen >= level
    ):
        events += host_notice_events(
            turn_id, budget_note_item_id(turn_id, level), budget_note(turn, level, now)
        )
    if catalog is not None:
        sent = _catalog_notes(turn)
        if not sent or sent[-1] != catalog:
            events += host_notice_events(turn_id, catalog_note_item_id(turn_id, len(sent)), catalog)
    return events


async def append_request_notes(host: RequestNotesHost, thread_id: UUID, turn: Turn) -> None:
    """为下一步模型请求补记到期的说明；宿主两个开关（history_notes、limits_notice）都没开时不做任何事。

    先用调用方手里的Turn快照判断，绝大多数步骤没有到期的说明，不加锁也不读Session；
    有到期的说明时在线程CAS内重读并重判后追加。Turn已离开准备阶段（如正在取消）时不写。
    """
    now = utc_now()
    if not _due_notes(host, turn, now):
        return
    async with host._lock(thread_id):
        thread = await host.store.get_thread(thread_id)
        current = get_turn(thread, turn.turn_id)
        if current.status != TurnStatus.PREPARING_CONTEXT:
            return
        events = _due_notes(host, current, now)
        if events:
            await host.store.append(thread_id, events, expected_sequence=thread.sequence)


def _due_notes(host: RequestNotesHost, turn: Turn, now: datetime) -> list[EventDraft]:
    """按宿主开关判断本步到期的说明；只开limits_notice时不写目录说明（仍由Provider映射附加）。"""
    if host._history_notes:
        catalog = _catalog_note(host, turn)
        return request_note_events(turn, catalog, now, limits=host._limits_notice)
    if host._limits_notice:
        return request_note_events(turn, None, now, limits=True)
    return []


def _tokens_left(turn: Turn) -> int:
    return max(0, turn.budget.max_tokens - turn.usage.total_tokens)


def _catalog_notes(turn: Turn) -> list[str]:
    """本Turn已发出的目录说明正文，按发出顺序。"""
    texts: list[str] = []
    expected = catalog_note_item_id(turn.turn_id, 0)
    for item in turn.items:
        if item.item_id == expected:
            assert isinstance(item.content, TextContent)
            texts.append(item.content.text)
            expected = catalog_note_item_id(turn.turn_id, len(texts))
    return texts


def _catalog_note(host: RequestNotesHost, turn: Turn) -> str | None:
    """本步的目录说明正文；可执行集合与选择约束在本Turn还没有变过时不需要说明。

    没有工具视图，或视图至今没有收窄任何东西（例如只在用户要求收尾之后才收走工具的视图）：
    请求里的工具定义就是全部可调用的工具。收窄之后的每次变化（包括恢复为全部）都说明。
    """
    if host._model_tool_view is None:
        return None
    selection = host._model_tools_for_turn(turn)
    if _unrestricted(host, selection) and not _catalog_notes(turn):
        return None
    return _HOST_NOTICE + tool_catalog_update(
        (tool.name for tool in selection.tools),
        tool_choice=selection.choice,
        forced_tool=selection.forced_tool,
        notice=selection.notice,
    )


def _unrestricted(host: RequestNotesHost, selection: ModelToolSelection) -> bool:
    """视图的选择与没有视图时相同：全部可广告的工具、自由选择、没有附带说明。"""
    constraints = (
        selection.choice,
        selection.forced_tool,
        selection.notice,
        selection.exclusive_tool_groups,
    )
    return constraints == ("auto", None, None, ()) and [tool.name for tool in selection.tools] == [
        tool.name for tool in host._model_facing_definitions()
    ]
