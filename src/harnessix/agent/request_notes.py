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
非职责：不做预算准入（仍由Runtime与Reducer负责），不改变可执行集合，不替模型收尾；
本模块只判定并构造说明事件，把它们写入Session的是`host_notices.HostNoticePublisher`。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from enum import IntEnum
from uuid import UUID, uuid5

from harnessix.agent.completion_guard import host_notice_events
from harnessix.agent.ports import ModelToolSelection, ModelToolView
from harnessix.domain.models import ToolDescriptor
from harnessix.models._history import tool_catalog_update
from harnessix.thread.models import EventDraft, TextContent, Turn

# 请求说明的版本名，是派生上限、预算与目录说明Item身份的前缀；改动它会让已持久说明的身份对不上。
REQUEST_NOTES_VERSION = "harnessix.request-notes/v1"
# “最后十次调用”关口：留给收尾（落实改动、验证、可能的一次修复、最终答复）的调用数。
FINAL_CALLS = 10
# 时间上的“最后十次”：剩余时间不足时间预算的这一份之一。
FINAL_TIME_DIVISOR = 10
# 全部宿主说明正文的开头标记（含末尾空格），模型与界面据此认出这是宿主写的说明而不是用户发言。
_HOST_NOTICE = "[Harnessix host notice] "


class BudgetLevel(IntEnum):
    """预算关口，数值越大越紧；一个Turn内每个关口至多提醒一次，且只向更紧的关口推进。"""

    # 预算用掉一半：剩余调用数、剩余Token或剩余时间之一不超过对应预算的1/2。
    HALF = 1
    # 预算剩四分之一：剩余调用数、剩余Token或剩余时间之一不超过对应预算的1/4。
    QUARTER = 2
    # 最后十次：已过四分之一关口，且剩余调用数不超过`FINAL_CALLS`、剩余Token按最近一次完整请求的
    # 尺寸只够再发不超过`FINAL_CALLS`次，或剩余时间不超过时间预算的1/`FINAL_TIME_DIVISOR`。
    FINAL = 3


# 每个预算关口说明末尾给模型的英文建议，键是关口；正文原样发给模型。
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


def budget_note_item_id(turn_id: UUID, level: BudgetLevel) -> UUID:
    """派生本Turn某个预算关口说明的稳定身份。

    Args:
        turn_id: 说明所在Turn的身份。
        level: 预算关口。

    Returns:
        `uuid5(turn_id, "harnessix.request-notes/v1:budget:<关口名小写>")`；同一Turn同一关口总是
        得到同一身份，所以每个关口在一个Turn里至多落账一次。
    """
    return uuid5(turn_id, f"{REQUEST_NOTES_VERSION}:budget:{level.name.lower()}")


def catalog_note_item_id(turn_id: UUID, ordinal: int) -> UUID:
    """派生本Turn第ordinal条（从0起）目录说明的稳定身份。

    Args:
        turn_id: 说明所在Turn的身份。
        ordinal: 目录说明在本Turn内的序号，从0开始，每发一条加1。

    Returns:
        `uuid5(turn_id, "harnessix.request-notes/v1:catalog:<序号>")`。
    """
    return uuid5(turn_id, f"{REQUEST_NOTES_VERSION}:catalog:{ordinal}")


def limits_note_item_id(turn_id: UUID) -> UUID:
    """派生本Turn上限说明的稳定身份；每个Turn至多一条。

    Args:
        turn_id: 说明所在Turn的身份。

    Returns:
        `uuid5(turn_id, "harnessix.request-notes/v1:limits")`。
    """
    return uuid5(turn_id, f"{REQUEST_NOTES_VERSION}:limits")


def request_note_ids(turn_id: UUID, item_ids: Iterable[UUID]) -> frozenset[UUID]:
    """item_ids（本Turn的Item，按持久顺序）中属于上限、预算或目录说明的身份。

    目录说明按序号递增识别，所以要求顺序完整；界面与工具视图据此把说明与真实用户输入分开。

    Args:
        turn_id: 这些Item所在Turn的身份。
        item_ids: 本Turn全部Item的身份，按持久顺序；只遍历一次。

    Returns:
        属于上限说明、任一预算关口说明或按序号0、1、2……连续出现的目录说明的身份集合；
        没有说明时为空集合。
    """
    budget = {budget_note_item_id(turn_id, level) for level in BudgetLevel}
    budget.add(limits_note_item_id(turn_id))
    # 下一条目录说明应有的序号与身份；只有按序号连续出现的目录说明才被认出。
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

    Args:
        turn: 当前Turn的持久投影；本函数不修改它。
        detached: 为True（默认）时返回深拷贝；为False时返回与`turn`共享Item对象的浅副本。

    Returns:
        去掉上限、预算与目录说明Item之后的Turn副本，其余字段与`turn`相同。
    """
    notes = request_note_ids(turn.turn_id, (item.item_id for item in turn.items))
    kept = tuple(item for item in turn.items if item.item_id not in notes)
    visible = turn.model_copy(update={"items": kept})
    return visible.model_copy(deep=True) if detached else visible


def tool_view_turn(view: ModelToolView, turn: Turn) -> Turn:
    """交给视图select的Turn：只有声明reads_turn_in_place为True的视图拿浅副本（ADR 0168）。

    Args:
        view: 产品注入的工具视图；属性`reads_turn_in_place`严格等于True时，视为该视图承诺
            不修改、不保留传入的Turn。
        turn: 当前Turn的持久投影。

    Returns:
        去掉请求说明的Turn：视图承诺只读时是浅副本，否则是深拷贝。
    """
    in_place = getattr(view, "reads_turn_in_place", False) is True
    return without_request_notes(turn, detached=not in_place)


def calls_left(turn: Turn) -> int:
    """还能发起的主模型请求数（含即将发起的这一次）；失败重试与主步骤共用步数预算。

    计算：剩余调用数 = `max_steps` − 已开始的模型步骤数（`model_steps`）− 重试次数；重试次数是
    模型尝试数减去不同步骤号的个数（同一步骤的第二次及以后的尝试）。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        剩余调用数，不小于0。
    """
    attempts = turn.model_attempts
    retries = len(attempts) - len({attempt.step for attempt in attempts})
    return max(0, turn.budget.max_steps - turn.model_steps - retries)


def affordable_calls(turn: Turn) -> int | None:
    """剩余Token按最近一次完整请求的实际输入＋输出折算还能发几次；没有完整用量时不折算。

    计算：可发次数 = 剩余Token ÷（最近一次`completed`尝试的输入Token + 输出Token），向下取整；
    输出Token缺失时按0计。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        折算出的请求次数；本Turn还没有`completed`的模型尝试，或那次尝试没有报告输入Token
        （为None或0）时为None。
    """
    last = next((a.usage for a in reversed(turn.model_attempts) if a.status == "completed"), None)
    if last is None or not last.input_tokens:
        return None
    size = last.input_tokens + (last.output_tokens or 0)
    return _tokens_left(turn) // size


def seconds_left(turn: Turn, now: datetime) -> float:
    """Turn时间预算在now时刻还剩多少秒；期限与Reducer一致，从Turn创建时起算。

    Args:
        turn: 当前Turn的持久投影；期限 = `created_at` + `budget.timeout_seconds`。
        now: 当前时刻，带时区。

    Returns:
        剩余秒数，不小于0.0；已过期限时为0.0。
    """
    deadline = turn.created_at + timedelta(seconds=turn.budget.timeout_seconds)
    return max(0.0, (deadline - now).total_seconds())


def budget_level(turn: Turn, now: datetime | None = None) -> BudgetLevel | None:
    """当前所处的最紧关口；预算用掉不到一半时为None。

    “最后十次”只在剩余不足四分之一时成立：步数预算本来就小的任务，不在刚开始时就催促收尾。
    now为None时只看账本（步数与Token），不看时间预算。

    流程：
    1. 剩余调用数、剩余Token、剩余时间都大于对应预算的1/2时返回None；
    2. 任一不超过1/2、但三者都大于1/4时返回`HALF`；
    3. 任一不超过1/4时，再按`BudgetLevel.FINAL`的条件判断，成立返回`FINAL`，否则返回`QUARTER`。

    Args:
        turn: 当前Turn的持久投影。
        now: 当前时刻；None表示不看时间预算。

    Returns:
        当前所处的最紧关口；预算用掉不到一半时为None。
    """
    # 剩余调用数、剩余Token（与`budget.max_tokens`同一记账口径）与剩余秒数。
    calls, tokens, budget = calls_left(turn), _tokens_left(turn), turn.budget
    seconds = None if now is None else seconds_left(turn, now)

    def within(divisor: int) -> bool:
        """判断三项剩余量中是否有一项不超过对应预算的1/divisor。

        Args:
            divisor: 预算的分母，2表示一半，4表示四分之一。

        Returns:
            剩余调用数、剩余Token或剩余秒数（`now`不为None时）任一乘以`divisor`后不超过对应预算
            时为True。
        """
        return (
            calls * divisor <= budget.max_steps
            or tokens * divisor <= budget.max_tokens
            or (seconds is not None and seconds * divisor <= budget.timeout_seconds)
        )

    if not within(2):
        return None
    if not within(4):
        return BudgetLevel.HALF
    # 已过四分之一关口：再看是否进入“最后十次”。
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

    Args:
        turn: 当前Turn的持久投影。
        level: 本次要说明的关口，决定末尾的建议句（`_ADVICE`）。
        now: 当前时刻；None表示不写剩余时间。

    Returns:
        以`[Harnessix host notice] Budget checkpoint:`开头的英文正文：总写剩余调用数；剩余Token
        不超过Token预算的一半时加写剩余Token与按当前请求尺寸折算的次数；剩余时间不超过时间预算的
        一半时加写剩余时间；最后接关口建议。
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


def _time_left(remaining_seconds: float, timeout_seconds: float) -> str:
    """把剩余时间写成给模型看的英文短语。

    Args:
        remaining_seconds: 剩余时间，单位秒，不小于0。
        timeout_seconds: Turn的时间预算，单位秒。

    Returns:
        时间预算不小于120秒时按分钟四舍五入（`about N of M minutes are left`），否则按秒四舍五入。
    """
    if timeout_seconds >= 120:
        return (
            f"about {round(remaining_seconds / 60)} of {round(timeout_seconds / 60)} "
            "minutes are left"
        )
    return f"about {round(remaining_seconds)} of {round(timeout_seconds)} seconds are left"


def limits_note(turn: Turn) -> str:
    """上限说明正文：本Turn的时限与调用上限、到上限的后果，以及之后还会有剩余量的说明。

    只写整轮不变的预算事实，不读时钟。累计Token上限只提一句：数值对模型没有可操作的含义，
    用紧时由关口说明给出剩余量。

    Args:
        turn: 当前Turn的持久投影，读取其时间预算与步数预算。

    Returns:
        以`[Harnessix host notice] `开头的英文正文；时间预算不小于120秒时按分钟四舍五入，否则按秒。
    """
    timeout_seconds = turn.budget.timeout_seconds
    duration_text = (
        f"{round(timeout_seconds / 60)} minutes"
        if timeout_seconds >= 120
        else f"{round(timeout_seconds)} seconds"
    )
    return (
        f"{_HOST_NOTICE}This run has fixed limits: about {duration_text} and "
        f"{turn.budget.max_steps} model calls (a token budget also applies). When a limit is "
        "reached the run is cut off at once and ends as failed, without a final answer. Have "
        "your work in place and give your final answer before then. Later notices will tell "
        "you how much is left."
    )


def request_note_events(
    turn: Turn, catalog: str | None, now: datetime | None = None, *, limits: bool = False
) -> list[EventDraft]:
    """下一步模型请求之前到期的说明事件；没有到期的说明时为空。

    catalog是本步目录说明的完整正文（不需要说明时为None，见catalog_note）：与本Turn上一条不同才发。
    更紧的预算关口已提醒过时，不再补发较松的关口。now为None时不看时间预算。
    limits为真时，本Turn还没有发起过模型请求且没有上限说明，就先写一条：只在Turn开头写，
    中途才开启（例如升级后续跑的Turn）不补发。

    流程（事件按此顺序排列）：
    1. 上限说明：`limits`为真、`model_steps`为0且本Turn没有上限说明时生成；
    2. 预算说明：`budget_level`给出关口，且本Turn还没有这个关口或更紧关口的说明时生成；
    3. 目录说明：`catalog`不为None，且本Turn还没有目录说明或最后一条目录说明的正文与`catalog`
       不同时，用下一个序号生成。
    本函数只构造事件，不提交；提交由`HostNoticePublisher`负责。

    Args:
        turn: 当前Turn的持久投影。
        catalog: 本步目录说明的完整正文；None表示本步不需要目录说明。
        now: 当前时刻；None表示预算判断不看时间预算。
        limits: 是否在Turn开头写上限说明（`RuntimeOptions.limits_notice`）。

    Returns:
        到期说明的事件草稿，每条说明是`ItemStarted`与`ItemFinished`两条；没有到期的说明时为空列表。
    """
    turn_id = turn.turn_id
    # 本Turn已持久的Item身份，用来判断某条说明是否已经发过。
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


def _tokens_left(turn: Turn) -> int:
    """计算Turn的Token预算还剩多少。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        `budget.max_tokens`减去已记账的输入加输出Token（`usage.total_tokens`），不小于0。
    """
    return max(0, turn.budget.max_tokens - turn.usage.total_tokens)


def _catalog_notes(turn: Turn) -> list[str]:
    """读取本Turn已发出的目录说明正文，按发出顺序。

    只认按序号0、1、2……连续出现的目录说明身份，与`request_note_ids`的识别方式相同。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        已发出的目录说明正文列表；没有时为空列表。
    """
    texts: list[str] = []
    expected = catalog_note_item_id(turn.turn_id, 0)
    for item in turn.items:
        if item.item_id == expected:
            assert isinstance(item.content, TextContent)
            texts.append(item.content.text)
            expected = catalog_note_item_id(turn.turn_id, len(texts))
    return texts


def catalog_note(
    turn: Turn, selection: ModelToolSelection, advertised: Sequence[ToolDescriptor]
) -> str | None:
    """本步的目录说明正文；可执行集合与选择约束在本Turn还没有变过时不需要说明，返回None。

    只在配置了工具视图时调用。视图至今没有收窄任何东西（例如只在用户要求收尾之后才收走工具的
    视图）时，请求里的工具定义就是全部可调用的工具，不发说明。收窄之后的每次变化（包括恢复为
    全部）都说明。

    Args:
        turn: 当前Turn，用于读取本Turn已发出的目录说明。
        selection: 视图为本步选出的工具与选择约束。
        advertised: 没有视图时会向模型广告的全部工具。

    Returns:
        以`[Harnessix host notice] `开头、由`tool_catalog_update`写出的目录说明正文（本步可执行的
        工具名、选择约束与视图附带的说明）；视图的选择与没有视图时相同、且本Turn还没有发过目录说明
        时为None。正文与本Turn上一条相同时仍返回正文，是否再发由`request_note_events`判断。
    """
    if _unrestricted(selection, advertised) and not _catalog_notes(turn):
        return None
    return _HOST_NOTICE + tool_catalog_update(
        (tool.name for tool in selection.tools),
        tool_choice=selection.choice,
        forced_tool=selection.forced_tool,
        notice=selection.notice,
    )


def _unrestricted(selection: ModelToolSelection, advertised: Sequence[ToolDescriptor]) -> bool:
    """判断视图的选择与没有视图时相同：全部可广告的工具、自由选择、没有附带说明。

    Args:
        selection: 视图为本步选出的工具与选择约束。
        advertised: 没有视图时会向模型广告的全部工具。

    Returns:
        选择约束为`auto`、没有强制工具、没有附带说明、没有互斥工具组，且选出的工具名与
        `advertised`的工具名按顺序完全相同时为True，否则为False。
    """
    constraints = (
        selection.choice,
        selection.forced_tool,
        selection.notice,
        selection.exclusive_tool_groups,
    )
    return constraints == ("auto", None, None, ()) and [tool.name for tool in selection.tools] == [
        tool.name for tool in advertised
    ]
