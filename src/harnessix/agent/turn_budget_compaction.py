"""Turn 剩余额度派生窗口策略；不调用模型或改变原预算。

本模块是一组纯函数，按Turn的持久投影回答四类问题：
- 付费请求的准入：已有尝试用量未知时能否继续（`UnknownUsagePolicy`、`require_request_slots`、
  `require_reserved_unknown_usage`），还剩几个主请求槽位（`remaining_request_slots`），
  下一主步骤之前能否发摘要请求（`require_summary_slot`）；
- 摘要正文前的时点说明（`summary_stamp`、`summary_stamp_bytes`、`covered_through_step`）；
- 摘要请求的来源Item（`summary_request_item`）；
- 预算压力压缩的策略派生（`pressure_policy`、`pressure_summary_instructions`等）。当前产品代码
  不调用预算压力这一组函数，只有`tests/context/test_turn_budget_compaction.py`使用。

单位：`Budget.max_tokens`、`Usage`与尝试用量是Provider报告的 Token 数；压缩策略里以`_tokens`
结尾的字段是上下文估算器的 Token（`utf8-bytes/v1`，1 Token = 1 个 UTF-8 字节）。
"""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from uuid import UUID, uuid5

from harnessix.agent.provider_stop import service_failures_within, unknown_usage_stop
from harnessix.context.compaction import PreparedCompaction
from harnessix.context.compaction_contracts import CompactionPolicy, CompactionSummary
from harnessix.context.compaction_projection import (
    SUMMARY_PROJECTION_HEADER,
    compaction_summary_item,
)
from harnessix.context.compaction_runtime_contracts import CompactionRuntimeConfig
from harnessix.context.tool_result_view import history_document
from harnessix.domain.errors import KernelError
from harnessix.domain.usage import ModelAttemptStarted
from harnessix.thread.models import (
    AgentEvent,
    Item,
    ItemStarted,
    ItemStatus,
    TextContent,
    Turn,
    TurnStatus,
)


@dataclass(frozen=True, slots=True)
class UnknownUsagePolicy:
    """已有尝试未完整报回用量时，是否还允许发起下一次付费请求（ADR 0123、0144）。

    always：一律按预留额继续，用于无人值守运行和不计费的本地端点。
    service_failure_retries：用量未知只因服务方故障（5xx、429、连接与超时）时，最近连续不超过这么多次
    失败仍按预留额继续；0表示一次也不允许。两者都不满足时停止，交给用户决定。
    """

    # 为True时无论用量为何未知都按预留额继续；默认False。
    always: bool = False
    # 只因服务方故障而用量未知时，允许的最近连续失败次数，0到32；默认0，一次也不放行。
    service_failure_retries: int = 0

    def __post_init__(self) -> None:
        """校验两个字段的类型与取值范围；构造时由dataclass自动调用。

        Raises:
            KernelError: `invalid_runtime_configuration`，`always`不是`bool`、
                `service_failure_retries`不是`int`（`bool`也拒绝），或后者不在0到32之间。
        """
        retries = self.service_failure_retries
        if type(self.always) is not bool or type(retries) is not int or not 0 <= retries <= 32:
            raise KernelError("invalid_runtime_configuration", "未知用量策略无效")

    def continues(self, turn: Turn) -> bool:
        """判断本策略是否允许在已有用量未知的尝试时继续发起付费请求。

        Args:
            turn: 当前Turn的持久投影。

        Returns:
            `always`为True时恒为True；否则当本Turn的用量未知全部来自服务方故障、且最近连续的
            服务方故障不超过`service_failure_retries`次时为True（见`service_failures_within`），
            其余情况为False。没有任何用量未知的尝试时，`always`为False的策略返回False。
        """
        return self.always or service_failures_within(turn, self.service_failure_retries)

    def request_slots(self, turn: Turn) -> int:
        """按本策略检查下一次付费请求的额度，返回还能发起的主请求数。

        策略不允许继续时沿用默认规则（已有尝试用量未知即停止）；允许继续时改为核对
        未知用量的预留是否已耗尽Token预算。

        流程：
        1. `continues(turn)`为False：交给`require_request_slots`，有未知费用即抛错；
        2. 否则先由`require_reserved_unknown_usage`核对“已用量 + 未知用量预留”未达预算，
           再由`remaining_request_slots`核对步数。

        Args:
            turn: 当前Turn的持久投影。

        Returns:
            还能发起的主请求数（含本次），大于 0。

        Raises:
            KernelError: 存在未知费用而策略不允许继续（服务方故障的原错误码或`budget_exceeded`），
                或请求次数、预留后的Token预算已耗尽（`budget_exceeded`）。
        """
        if not self.continues(turn):
            return require_request_slots(turn)
        require_reserved_unknown_usage(turn)
        return remaining_request_slots(turn)


# 默认策略：用量未知即停止（`always=False`、`service_failure_retries=0`）。它是`RuntimeOptions`
# 的默认值：不传策略时，内核在费用不明时不再发起付费请求。
STOP_ON_UNKNOWN_USAGE = UnknownUsagePolicy()


def unknown_usage_reservation(turn: Turn) -> int:
    """计算为用量未知的尝试保守预留的用量：每次按本Turn已知的单次最大消耗计。

    公式：预留 = 用量未知的已结束尝试次数 × max(用量完整的尝试的输入 + 输出)。主模型尝试与压缩
    摘要尝试都计入（`turn.accounted_attempts`）；仍在运行的尝试不算未知。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        预留量，单位是Provider报告的 Token 数；没有用量完整的尝试时无从估计，返回 0；
        没有用量未知的尝试时也返回 0。
    """

    attempts = turn.accounted_attempts
    known = (
        (a.usage.input_tokens or 0) + (a.usage.output_tokens or 0)
        for a in attempts
        if a.usage.completeness == "complete"
    )
    unknown = sum(a.status != "running" and a.usage.completeness != "complete" for a in attempts)
    return unknown * max(known, default=0)


def require_reserved_unknown_usage(turn: Turn) -> None:
    """允许继续时，未知用量的预留一旦耗尽Token预算就停止。

    停止的原因是预算（已用量加上为那次失败请求预留的用量），以`budget_exceeded`结束并在消息里
    给出已用量、预留量与上限三个数字，而不是沿用那次早已恢复的服务方故障的错误码；沿用原错误码
    会让用户误以为恢复被那次故障中断（Beta Issue #32）。

    Args:
        turn: 当前Turn的持久投影。

    Raises:
        KernelError: `budget_exceeded`，`turn.usage.total_tokens` + 预留（见
            `unknown_usage_reservation`）不小于`turn.budget.max_tokens`时抛出；单位都是Provider
            报告的 Token 数。
    """

    reservation = unknown_usage_reservation(turn)
    if turn.usage.total_tokens + reservation >= turn.budget.max_tokens:
        raise KernelError(
            "budget_exceeded",
            f"本轮Token预算将用完：已用{turn.usage.total_tokens}，另为用量未知的失败请求预留"
            f"{reservation}，合计达到上限{turn.budget.max_tokens}；提高预算后可在同一会话续做",
        )


def require_request_slots(turn: Turn, slots: int = 1) -> int:
    """按默认计费安全规则核对下一付费请求，返回剩余主请求槽位。

    任何请求（含摘要）存在未知费用时均禁止下一付费请求：已结束且用量不完整的尝试，或标记了
    `unaccounted_request_possible`（摘要Provider可能发出了请求却没有尝试记录）的压缩记录。

    Args:
        turn: 当前Turn的持久投影。
        slots: 本次要占用的主请求槽位数，默认 1。

    Returns:
        还剩的主请求槽位数（见`remaining_request_slots`）。

    Raises:
        KernelError: 存在未知费用时抛出`unknown_usage_stop`构造的错误（最近一次服务方故障的原
            错误码，否则`budget_exceeded`）；步数不够时`budget_exceeded`。
    """

    attempts = turn.accounted_attempts
    if any(a.status != "running" and a.usage.completeness != "complete" for a in attempts) or any(
        c.unaccounted_request_possible for c in turn.compactions
    ):
        raise unknown_usage_stop(turn, "已有未知模型费用，禁止下一付费请求")
    return remaining_request_slots(turn, slots)


def remaining_request_slots(turn: Turn, slots: int = 1) -> int:
    """只按步数计算剩余主请求：主模型步骤及其重试共享max_steps，摘要请求不占槽位。

    已用槽位 = 已开始的模型步骤数（`model_steps`）+ 重试次数（主模型尝试数 − 有尝试的不同步骤数）。
    Turn处于`CALLING_MODEL`且当前步骤还没有任何尝试时，当前步骤已计入`model_steps`，而即将发出的
    正是它的第一次尝试，因此减去 1，避免同一请求被计两次。

    Args:
        turn: 当前Turn的持久投影。
        slots: 本次要占用的主请求槽位数，默认 1。

    Returns:
        `max_steps`减去已用槽位，即包含本次在内还能发起的主请求数。

    Raises:
        KernelError: `budget_exceeded`，已用槽位加`slots`超过`turn.budget.max_steps`。
    """

    main = turn.model_attempts
    # 已用槽位：每个已开始的步骤一个，再加上每次重试一个。
    used = turn.model_steps + len(main) - len({a.step for a in main})
    if turn.status == TurnStatus.CALLING_MODEL and not any(
        a.step == turn.model_steps for a in main
    ):
        used -= 1
    if used + slots > turn.budget.max_steps:
        raise KernelError("budget_exceeded", "主模型及重试尝试的总请求预算耗尽")
    return turn.budget.max_steps - used


def summary_requested(turn: Turn) -> bool:
    """判断下一主步骤之前是否已发起过摘要请求（含失败与未知费用的记录）。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        本Turn存在`plan.model_step`等于`model_steps + 1`的压缩记录时为True，不论该记录的状态；
        否则为False。
    """
    step = turn.model_steps + 1
    return any(record.plan.model_step == step for record in turn.compactions)


def require_summary_slot(turn: Turn, *, allow_unknown_usage: bool = False) -> None:
    """核对下一主步骤之前还能发一次摘要请求：每个主步骤之前至多一次，摘要后仍须留有该步骤的主请求槽位。

    摘要不占max_steps，单Turn付费请求因此至多为max_steps次主请求（含重试）加max_steps次摘要。

    Args:
        turn: 当前Turn的持久投影。
        allow_unknown_usage: 为True时（未知用量策略允许继续，见`UnknownUsagePolicy.continues`）
            只核对未知用量预留与步数；为False时按默认规则，有未知费用即拒绝。

    Raises:
        KernelError: 未知费用、预留后预算或步数不允许下一付费请求（错误码同
            `require_request_slots`与`require_reserved_unknown_usage`）；或本主步骤之前已发起过
            摘要请求（`budget_exceeded`）。
    """
    if allow_unknown_usage:
        require_reserved_unknown_usage(turn)
        remaining_request_slots(turn)
    else:
        require_request_slots(turn)
    if summary_requested(turn):
        raise KernelError("budget_exceeded", "本主步骤之前已发起摘要请求")


def summary_horizon(turn: Turn) -> int:
    """计算摘要的摊销跨度：摘要本身与其后至多两次主请求。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        min(3, 剩余主请求槽位 + 1)，至少为 2（`remaining_request_slots`保证至少剩 1 个槽位）。

    Raises:
        KernelError: `budget_exceeded`，主请求槽位已耗尽（见`remaining_request_slots`）。
    """
    return min(3, remaining_request_slots(turn) + 1)


def closing_reserve(turn: Turn) -> int:
    """计算预算压力规划里为收尾回复预留的量：单步输出字符上限与每步平均 Token 预算中较小的一个。

    公式：min(`budget.max_output_chars`, max(1, `budget.max_tokens` ÷ `budget.max_steps`))。两项的
    单位不同（前者是 Unicode 字符数，后者是Provider报告的 Token 数），这里按数值直接比较。

    Args:
        turn: 当前Turn的持久投影。

    Returns:
        预留量，至少为 1。
    """
    # 每步平均可用的Token预算，至少为 1。
    per_step = max(1, turn.budget.max_tokens // turn.budget.max_steps)
    return min(turn.budget.max_output_chars, per_step)


def pressure_history_allocation(turn: Turn, fixed_input: int) -> int:
    """计算剩余累计额度下每次请求可分给模型历史的量；只是规划偏好，不是丢弃固定历史的授权。

    公式：分配 = 剩余Token预算 ÷ 摊销跨度 − `fixed_input` − 收尾预留（`closing_reserve`）。
    剩余预算与收尾预留按Provider报告的 Token 数计，`fixed_input`由调用方按估算器口径给出，
    这里按数值直接相减。

    Args:
        turn: 当前Turn的持久投影。
        fixed_input: 每次请求固定携带、不随历史压缩变化的输入量（工具定义与指令）。

    Returns:
        每次请求可分给历史的量；剩余预算不足时可以为负数。

    Raises:
        KernelError: `budget_exceeded`，主请求槽位已耗尽（见`summary_horizon`）。
    """
    # 剩余的累计Token预算（Provider报告的 Token 数）。
    remaining = turn.budget.max_tokens - turn.usage.total_tokens
    horizon = summary_horizon(turn)
    return remaining // horizon - fixed_input - closing_reserve(turn)


def pressure_policy(
    turn: Turn, config: CompactionRuntimeConfig, fixed_input: int, history_input: int
) -> CompactionPolicy | None:
    """为预算压力压缩派生一份更紧的压缩策略；压缩不划算或不成立时返回None。

    流程：
    1. 目标 = min(配置目标, `history_input` − 最少节省量)；
    2. 摘要预留 = min(配置预留, max(256, 目标 ÷ 4))；
    3. 摊销跨度小于 2、目标小于 512、目标不大于预留，或历史已不超过均摊分配
       （`pressure_history_allocation`）时不压缩；
    4. 否则在原策略上替换目标与预留，并至少保留最近 2 个完整组。

    Args:
        turn: 当前Turn的持久投影。
        config: 自动压缩配置，取其中的基础策略。
        fixed_input: 每次请求固定携带的输入量，见`pressure_history_allocation`。
        history_input: 本步模型历史的估算大小，单位是上下文估算器的 Token（`utf8-bytes/v1`，
            1 Token = 1 个 UTF-8 字节）。

    Returns:
        派生的策略；不压缩时为None。

    Raises:
        KernelError: `budget_exceeded`，主请求槽位已耗尽（见`summary_horizon`）。
    """
    horizon = summary_horizon(turn)
    allocation = pressure_history_allocation(turn, fixed_input)
    # 先判断均摊压力；规划器再在用户锚点和近期完整组的保留边界上选择紧凑目标。
    target = min(
        config.policy.target_history_tokens, history_input - config.policy.min_savings_tokens
    )
    # 摘要预留至多占目标的四分之一，至少 256（`CompactionPolicy.summary_reserve_tokens`的下限）。
    reserve = min(config.policy.summary_reserve_tokens, max(256, target // 4))
    if horizon < 2 or target < 512 or target <= reserve or history_input <= allocation:
        return None
    return CompactionPolicy.model_validate(
        {
            **config.policy.model_dump(),
            "target_history_tokens": target,
            "summary_reserve_tokens": reserve,
            "retain_recent_groups": max(2, config.policy.retain_recent_groups),
        }
    )


def summary_request_item(planned: PreparedCompaction) -> Item:
    """构造摘要请求里携带摘要来源的用户消息Item。

    Item只进入摘要请求、不写入Thread；身份由压缩身份派生
    （`uuid5(compaction_id, "harnessix.compaction-request/v1")`），同一次压缩重建结果相同。

    Args:
        planned: 已规划的压缩，取其中的压缩身份与摘要来源文本（`summary_source`）。

    Returns:
        状态为`COMPLETED`、正文是摘要来源的`user_message` Item。
    """
    return Item(
        item_id=uuid5(planned.plan.compaction_id, "harnessix.compaction-request/v1"),
        status=ItemStatus.COMPLETED,
        content=TextContent(kind="user_message", text=planned.summary_source),
    )


# 摘要覆盖到当前Turn第`through`个主步骤时写在摘要正文前的英文时点说明；`before`是摘要写成时
# 即将发起的主步骤。文本进入模型历史，改动会改变摘要投影与历史字节。
_SUMMARY_STAMP = (
    "[Summary through step {through}, written before step {before}; "
    "later messages are newer and override it.]\n"
)
# 摘要只覆盖较早Turn（没有覆盖当前Turn里模型步骤产生的Item）时使用的时点说明。
_SUMMARY_STAMP_BEFORE_TURN = (
    "[Summary of earlier turns, written before step {before}; "
    "later messages are newer and override it.]\n"
)


def summary_stamp(through_step: int, before_step: int) -> str:
    """生成宿主写在摘要正文前的时点：摘要只代表其覆盖的较早历史，其后保留的对话更新。

    只用于触发式与被动压缩；预算压力压缩按精确预付的单段容量生成，不加时点。

    Args:
        through_step: 摘要覆盖的当前Turn Item最晚产生于哪个主步骤（见`covered_through_step`）；
            0表示只覆盖较早Turn的历史。
        before_step: 摘要写成时即将发起的主步骤号。

    Returns:
        以换行结尾的一行英文说明；`through_step`大于 0 时用`_SUMMARY_STAMP`，否则用
        `_SUMMARY_STAMP_BEFORE_TURN`。
    """
    template = _SUMMARY_STAMP if through_step > 0 else _SUMMARY_STAMP_BEFORE_TURN
    return template.format(through=through_step, before=before_step)


def summary_stamp_bytes(stamp: str) -> int:
    """计算时点在摘要JSON投影中占用的UTF-8字节（含转义），从摘要正文的预留中扣除。

    Args:
        stamp: 写在摘要正文前的文本（调用方传入说明头加时点）。

    Returns:
        `stamp`编码为JSON字符串（`ensure_ascii=False`）后的UTF-8字节数，减去两端引号的 2 字节；
        换行等字符按转义后的长度计。
    """
    return len(json.dumps(stamp, ensure_ascii=False).encode()) - 2


def covered_through_step(
    events: Sequence[AgentEvent], turn_id: UUID, covered_item_ids: Iterable[UUID]
) -> int:
    """找出摘要覆盖的当前Turn Item最晚产生于哪个主步骤；Item只经ItemStarted进入Turn。

    流程：按事件顺序扫描当前Turn的事件，`ModelAttemptStarted`更新当前步骤号；`ItemStarted`把
    Item记到当时的步骤（只记第一次）。第一次模型尝试之前开始的Item（例如用户输入）不记录。

    Args:
        events: Thread的完整事件序列，按序号排列。
        turn_id: 当前Turn。
        covered_item_ids: 摘要覆盖的Item身份（`CompactionPlan.covered_item_ids`）。

    Returns:
        覆盖的Item中最大的产生步骤号；没有任何覆盖的Item产生于模型步骤时为 0。
    """
    # 扫描到的最近一次主模型尝试的步骤号；0表示还没有遇到模型尝试。
    step = 0
    # Item身份 → 产生它的主步骤号。
    produced: dict[UUID, int] = {}
    for event in events:
        if event.turn_id != turn_id:
            continue
        payload = event.payload
        if isinstance(payload, ModelAttemptStarted):
            step = payload.step
        elif isinstance(payload, ItemStarted) and step:
            produced.setdefault(payload.item_id, step)
    return max((produced[item] for item in covered_item_ids if item in produced), default=0)


def _summary_wrapper_bytes(compaction_id: UUID) -> int:
    """计算摘要Item投影中正文以外的固定开销：说明头、Item封装与JSON转义。

    用一个正文为 1 字节（`"x"`）的样本摘要Item生成历史文档，再减去这 1 字节。

    Args:
        compaction_id: 压缩身份；封装里带着它，长度随之固定。

    Returns:
        固定开销的UTF-8字节数。
    """
    text = SUMMARY_PROJECTION_HEADER + "x"
    wrapper = compaction_summary_item(CompactionSummary(compaction_id=compaction_id, text=text))
    return len(history_document(wrapper).encode()) - 1


def summary_output_limit(config: CompactionRuntimeConfig, planned: PreparedCompaction) -> int:
    """计算预算压力压缩的摘要输出上限，保证完整的摘要Item投影放得进计划的摘要预留。

    公式：上限 = min(`max_summary_output_tokens`, max(0, (摘要预留 − 封装开销) ÷ 4))，
    其中“÷ 4”按每个输出 Token 至多 4 个 UTF-8 字节换算。

    Args:
        config: 自动压缩配置，取摘要输出上限（Provider 口径的输出 Token 数）。
        planned: 已规划的压缩，取计划策略里的摘要预留（UTF-8 字节）。

    Returns:
        摘要请求的输出上限，单位是Provider的输出 Token 数，不小于 0。
    """
    # 摘要Item投影中正文以外的固定开销（UTF-8 字节）。
    wrapper_bytes = _summary_wrapper_bytes(planned.plan.compaction_id)
    return min(
        config.max_summary_output_tokens,
        max(0, (planned.plan.policy.summary_reserve_tokens - wrapper_bytes) // 4),
    )


def pressure_summary_instructions(
    instructions: str, config: CompactionRuntimeConfig, planned: PreparedCompaction
) -> str:
    """把实际输出容量明确交给摘要模型；精确UTF-8与完整投影验证仍由Runtime执行。

    Args:
        instructions: 基础摘要指令（宿主可信文本）。
        config: 自动压缩配置。
        planned: 已规划的压缩。

    Returns:
        基础指令后接一段固定英文：输出容量（`summary_output_limit`的值，单位是输出 Token）、
        要求写成一段紧凑的事实短语并正常结束。
    """
    limit = summary_output_limit(config, planned)
    return (
        instructions
        + f"\nOutput capacity: at most {limit} tokens. Finish normally well before that limit. "
        "Use one compact paragraph of factual phrases, not headings or a narrative. "
        "Keep exact identifiers, observed outcomes, failed approaches and uncertain effects; "
        "no to-do list. "
        "Omit copied source code, repeated logs and speculation; do not invent absent facts."
    )
