"""依据版本化价格快照核算模型尝试成本。"""

from __future__ import annotations

from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, TypeAdapter, model_validator

from harnessix.context.compaction_ledger_contracts import COMPACTION_OPEN
from harnessix.domain.models import ContractModel
from harnessix.domain.usage import ModelAttempt, ModelIdentifier, TokenCount, UsageObservation
from harnessix.thread.models import TERMINAL_TURNS, Turn, TurnStatus, TurnStatusV18
from harnessix_evals.billing import resolve_billing_context
from harnessix_evals.pricing import (
    Amount,
    BillingContext,
    Currency,
    Digest,
    FlatInputPrice,
    PriceSnapshot,
    Rate,
    amount_units,
    content_digest,
    format_amount,
    rate_units,
)

# 成本明细的类别：`input`统一单价下的全部输入；`uncached_input`、`cache_read_input`、
# `cache_creation_input`分项单价下的未缓存输入、缓存读取与缓存写入；`output`输出（含推理 Token）。
CostCategory = Literal[
    "input", "uncached_input", "cache_read_input", "cache_creation_input", "output"
]
# 计费上下文与价格快照必须逐项相等的四个范围字段；计费上下文缺任一项时结果为`context_missing`。
_SCOPE_FIELDS = ("billing_provider", "region", "service_tier", "inference_mode")


# 计价用的模型请求快照，只保留重算需要的字段，内嵌在`AttemptCost.attempt`里；价格绑定保存它的摘要，
# 用来证明绑定属于这次请求。
class CostAttempt(ContractModel):
    """只保留重算所需尝试事实；不复制错误原文、Prompt 或 HTTP 信息。"""

    # 模型请求 ID。
    attempt_id: UUID
    # 请求所属的模型步数序号，1 到 1000；Compaction 摘要请求取其计划的目标步数。
    step: int = Field(ge=1, le=1000, strict=True)
    # 同一步内的重试序号，1 到 32。
    index: int = Field(ge=1, le=32, strict=True)
    # Provider 报告的实际模型；`None`表示没有报告，计价结果为`model_unknown`。
    actual_model: ModelIdentifier | None
    # 请求的用量观测，Token 数都是 Provider 报告的 Token 数；`completeness`不是`complete`时无法计
    # 价。
    usage: UsageObservation
    # 请求状态；`running`时无法计价，失败、取消或中断的请求只要用量完整仍按用量计价。
    status: Literal["running", "completed", "failed", "cancelled", "interrupted"]
    # 请求开始时间，带时区。
    started_at: AwareDatetime
    # 请求结束时间，带时区；当且仅当状态为`running`时为`None`，不能早于开始时间。
    finished_at: AwareDatetime | None

    @model_validator(mode="after")
    def validate_time(self) -> Self:
        """校验结束时间与状态一致。

        `running`当且仅当没有结束时间，否则报“尝试结束时间与状态不一致”；结束不早于开始，否则报
        “尝试结束时间早于开始时间”。
        """
        if (self.status == "running") != (self.finished_at is None):
            raise ValueError("尝试结束时间与状态不一致")
        if self.finished_at is not None and self.finished_at < self.started_at:
            raise ValueError("尝试结束时间早于开始时间")
        return self

    @classmethod
    def from_attempt(cls, attempt: ModelAttempt) -> Self:
        """从持久的模型请求记录中取出计价需要的字段。

        Args:
            attempt: Turn 里的一次模型请求记录。

        Returns:
            只含本合同字段的请求快照。

        Raises:
            pydantic.ValidationError: 记录的字段不满足本合同时抛出，例如步数超过 1000。
        """
        return cls.model_validate(attempt.model_dump(include=set(cls.model_fields)))


# 一次模型请求与价格快照、计费上下文的绑定，内嵌在`AttemptCost.binding`里。
# `attempt_id`：被绑定的请求 ID。`attempt_sha256`：请求快照（`CostAttempt`）的内容摘要。
# `price_sha256`：价格快照的内容摘要，必须等于`price.digest`。`price`：完整的价格快照。
# `context`：用响应计费事实补全并核对后的计费上下文。
class PriceBinding(ContractModel):
    attempt_id: UUID
    attempt_sha256: Digest
    price_sha256: Digest
    price: PriceSnapshot
    context: BillingContext

    @model_validator(mode="after")
    def validate_price(self) -> Self:
        """校验`price_sha256`等于价格快照的内容摘要；否则报“价格内容与绑定哈希不一致”。"""
        if self.price_sha256 != self.price.digest:
            raise ValueError("价格内容与绑定哈希不一致")
        return self


def bind_price(
    attempt: ModelAttempt, price: PriceSnapshot, context: BillingContext
) -> PriceBinding:
    """把一次模型请求绑定到价格快照与计费上下文。

    Args:
        attempt: Turn 里的一次模型请求记录。
        price: 价格快照；先导出为 JSON 再重新解析得到独立副本。
        context: 宿主声明的计费上下文；按`billing.resolve_billing_context`用响应事实补全并核对。

    Returns:
        价格绑定，含请求快照摘要、价格摘要、价格快照与核对后的计费上下文。

    Raises:
        ValueError: 计费上下文与响应事实冲突时抛出，消息见`billing.resolve_billing_context`。
    """
    price = PriceSnapshot.model_validate_json(price.model_dump_json())
    context = resolve_billing_context(attempt, context)
    return PriceBinding(
        attempt_id=attempt.attempt_id,
        attempt_sha256=content_digest(CostAttempt.from_attempt(attempt)),
        price_sha256=price.digest,
        price=price,
        context=context,
    )


# 一条成本明细。`category`：明细类别，见`CostCategory`。`tokens`：计价的 Token 数（Provider 报告）。
# `per_million`：每百万 Token 单价。`amount`：`tokens × 单价 / 10^6`的精确金额，不舍入。
class CostLine(ContractModel):
    category: CostCategory
    tokens: TokenCount
    per_million: Rate
    amount: Amount


# 一次模型请求的计价结果。`status`为`estimated`时带币种、金额与明细；为`unknown`时只带原因。
class CostResult(ContractModel):
    # 计价状态：`estimated`已按价格快照算出金额；`unknown`无法计价。
    status: Literal["estimated", "unknown"]
    # `unknown`的原因：`price_unbound`没有价格绑定；`attempt_running`请求未结束；
    # `usage_incomplete`用量不完整；`model_unknown`没有实际模型；`context_missing`计费范围字段缺失；
    # `scope_mismatch`实际模型或计费范围与价格快照不符；`outside_price_period`请求开始或结束不在生效
    # 区间内；
    # `outside_input_band`输入 Token 不在价格阶梯内；`usage_details_missing`分项单价缺少用量分项；
    # `cache_ttl_missing`有缓存写入但上下文没有缓存写入时长；`cache_ttl_mismatch`缓存写入时长与价格
    # 快照不同。
    # `estimated`时为`None`。
    reason: (
        Literal[
            "price_unbound",
            "attempt_running",
            "usage_incomplete",
            "model_unknown",
            "context_missing",
            "scope_mismatch",
            "outside_price_period",
            "outside_input_band",
            "usage_details_missing",
            "cache_ttl_missing",
            "cache_ttl_mismatch",
        ]
        | None
    ) = None
    # 金额的币种；`unknown`时为`None`。
    currency: Currency | None = None
    # 各明细金额之和；`unknown`时为`None`。
    amount: Amount | None = None
    # 成本明细，按输入类别在前、输出在后排列；`unknown`时为空元组。
    lines: tuple[CostLine, ...] = ()


def _calculate(attempt: CostAttempt, binding: PriceBinding | None) -> CostResult:
    """按价格绑定计算一次模型请求的成本。

    流程（任一条件不满足即返回`unknown`及对应原因，不抛异常）：
    1. 没有价格绑定 → `price_unbound`；绑定的请求 ID 或请求摘要与本请求不符时抛错（错绑是非法输
       入）；
    2. 请求仍在进行 → `attempt_running`；用量不完整 → `usage_incomplete`；没有实际模型 →
       `model_unknown`；
    3. 计费范围字段缺失 → `context_missing`；实际模型或计费范围与价格快照不符 → `scope_mismatch`；
    4. 请求开始早于生效起点、或结束不早于生效终点 → `outside_price_period`；
    5. 输入 Token 不在阶梯`[input_tokens_min, input_tokens_max]`内 → `outside_input_band`；
    6. 统一单价：全部输入 Token 按一个单价计价；分项单价：三项用量都必须存在，有缓存写入且价格快照
       指定了缓存写入时长时，上下文的时长必须存在且相等，然后分三项计价；
    7. 输出 Token（含推理 Token）按输出单价计价；金额 = Token 数 × 单价的 12 位定点值，单位 10^-18
       个货币单位，各项相加后格式化，不舍入。

    Args:
        attempt: 请求快照。
        binding: 价格绑定；`None`表示没有绑定。

    Returns:
        计价结果。

    Raises:
        ValueError: 绑定不属于本请求时抛出，消息为“价格绑定不属于当前尝试快照”。
    """
    if binding is None:
        return CostResult(status="unknown", reason="price_unbound")
    if binding.attempt_id != attempt.attempt_id or binding.attempt_sha256 != content_digest(
        attempt
    ):
        raise ValueError("价格绑定不属于当前尝试快照")
    price, context, usage = binding.price, binding.context, attempt.usage
    # 2. 请求本身的可计价条件。
    if attempt.status == "running":
        return CostResult(status="unknown", reason="attempt_running")
    if usage.completeness != "complete":
        return CostResult(status="unknown", reason="usage_incomplete")
    if attempt.actual_model is None:
        return CostResult(status="unknown", reason="model_unknown")
    # 3. 计费范围必须完整，并与价格快照逐项相等。
    if any(getattr(context, field) is None for field in _SCOPE_FIELDS):
        return CostResult(status="unknown", reason="context_missing")
    if attempt.actual_model != price.model or any(
        getattr(context, field) != getattr(price, field) for field in _SCOPE_FIELDS
    ):
        return CostResult(status="unknown", reason="scope_mismatch")
    # 4. 请求的开始与结束都在价格生效区间内。
    if (
        attempt.started_at < price.valid_from
        or attempt.finished_at is None
        or attempt.finished_at >= price.valid_until
    ):
        return CostResult(status="unknown", reason="outside_price_period")
    assert usage.input_tokens is not None and usage.output_tokens is not None
    # 5. 输入阶梯按完整输入 Token 判断。
    if usage.input_tokens < price.input_tokens_min or (
        price.input_tokens_max is not None and usage.input_tokens > price.input_tokens_max
    ):
        return CostResult(status="unknown", reason="outside_input_band")
    lines: list[CostLine] = []

    def add(category: CostCategory, tokens: int, rate: str) -> None:
        """追加一条成本明细，金额为`tokens × rate_units(rate)`个 10^-18 货币单位格式化后的字符串。

        Args:
            category: 明细类别。
            tokens: 计价的 Token 数（Provider 报告）。
            rate: 每百万 Token 单价。
        """
        lines.append(
            CostLine(
                category=category,
                tokens=tokens,
                per_million=rate,
                amount=format_amount(tokens * rate_units(rate)),
            )
        )

    # 6. 输入部分：统一单价或分项单价。
    inputs = price.input_price
    if isinstance(inputs, FlatInputPrice):
        add("input", usage.input_tokens, inputs.per_million)
    else:
        if (
            usage.uncached_input_tokens is None
            or usage.cache_read_input_tokens is None
            or usage.cache_creation_input_tokens is None
        ):
            return CostResult(status="unknown", reason="usage_details_missing")
        if usage.cache_creation_input_tokens > 0 and inputs.cache_write_ttl is not None:
            if context.cache_write_ttl is None:
                return CostResult(status="unknown", reason="cache_ttl_missing")
            if context.cache_write_ttl != inputs.cache_write_ttl:
                return CostResult(status="unknown", reason="cache_ttl_mismatch")
        add("uncached_input", usage.uncached_input_tokens, inputs.uncached_per_million)
        add("cache_read_input", usage.cache_read_input_tokens, inputs.cache_read_per_million)
        add(
            "cache_creation_input",
            usage.cache_creation_input_tokens,
            inputs.cache_creation_per_million,
        )
    # 7. 输出部分，再汇总金额。
    add("output", usage.output_tokens, price.output_per_million)
    return CostResult(
        status="estimated",
        currency=price.currency,
        lines=tuple(lines),
        amount=format_amount(sum(amount_units(line.amount) for line in lines)),
    )


# 一次模型请求的成本条目：请求快照、可选的价格绑定与计价结果。读取时重新计算结果并要求完全相等，
# 篡改已存的金额、请求或绑定会被拒绝。`attempt`：请求快照。`binding`：价格绑定，`None`表示未绑定。
# `result`：计价结果。
class AttemptCost(ContractModel):
    attempt: CostAttempt
    binding: PriceBinding | None
    result: CostResult

    @model_validator(mode="after")
    def validate_calculation(self) -> Self:
        """校验已存的计价结果等于按请求快照与绑定重算的结果。

        不相等时报“成本结果与价格/用量重算不一致”。
        """
        if self.result != _calculate(self.attempt, self.binding):
            raise ValueError("成本结果与价格/用量重算不一致")
        return self


def estimate_attempt(attempt: ModelAttempt, binding: PriceBinding | None = None) -> AttemptCost:
    """为一次模型请求生成成本条目。

    Args:
        attempt: Turn 里的一次模型请求记录。
        binding: 价格绑定；`None`表示未绑定，结果为`unknown`（`price_unbound`）。提供时先重新解析，
            并要求它的计费上下文已经纳入响应报告的计费事实。

    Returns:
        成本条目。

    Raises:
        ValueError: 绑定的计费上下文与按响应事实重新解析的结果不同时消息为“价格绑定未纳入已观测的
            计费上下文”；计费事实冲突时消息见`billing.resolve_billing_context`；
            绑定不属于本请求时消息为“价格绑定不属于当前尝试快照”。
    """
    source = CostAttempt.from_attempt(attempt)
    if binding is not None:
        binding = PriceBinding.model_validate_json(binding.model_dump_json())
        if resolve_billing_context(attempt, binding.context) != binding.context:
            raise ValueError("价格绑定未纳入已观测的计费上下文")
    return AttemptCost(attempt=source, binding=binding, result=_calculate(source, binding))


# 一个币种的已知金额小计。`currency`：币种。`known_amount`：该币种全部`estimated`结果的金额之和。
class CurrencySubtotal(ContractModel):
    currency: Currency
    known_amount: Amount


# 成本报告的汇总。`completeness`：`complete`表示 Turn 已终止、每个模型步都有请求、全部请求都已计价
# （v2、v3 还要求没有未结束的 Compaction、没有可能未记账的摘要请求）；`partial`表示不满足上述条件但
# 有已知金额；`unknown`表示没有任何已知金额。`uncovered_steps`：1 到`model_steps`中没有任何请求记录
# 的步数，升序。`totals`：各币种的已知金额小计，按币种排序。
class CostSummary(ContractModel):
    completeness: Literal["complete", "partial", "unknown"]
    uncovered_steps: tuple[int, ...]
    totals: tuple[CurrencySubtotal, ...]


def _summarize(
    entries: tuple[AttemptCost, ...], model_steps: int, status: TurnStatus | TurnStatusV18
) -> CostSummary:
    """汇总普通生成请求的成本，并核对请求集合的结构。

    流程：
    1. 逐个条目检查请求 ID 不重复、（步数，重试序号）不重复、步数不超过`model_steps`，按币种累计
       已知金额；
    2. 每一步的重试序号必须从 1 开始连续，且只有最后一次之前的请求都是`failed`（成功后不能再重试）；
    3. 计算没有请求记录的步数；
    4. 判定完整性：Turn 已终止、至少有一个条目、没有未覆盖的步、全部条目都已计价时为`complete`，
       否则有已知金额为`partial`，没有为`unknown`。

    Args:
        entries: 普通生成请求的成本条目。
        model_steps: Turn 的模型步数。
        status: Turn 状态。

    Returns:
        成本汇总。

    Raises:
        ValueError: 第 1 步不满足时消息为“重复尝试或步骤不属于报告”；第 2 步不满足时消息为“尝试索引
            不连续或成功后发生重试”。
    """
    ids: set[UUID] = set()
    pairs: set[tuple[int, int]] = set()
    by_step: dict[int, list[CostAttempt]] = {}
    totals: dict[Currency, int] = {}
    for entry in entries:
        attempt, result = entry.attempt, entry.result
        pair = (attempt.step, attempt.index)
        if attempt.attempt_id in ids or pair in pairs or attempt.step > model_steps:
            raise ValueError("重复尝试或步骤不属于报告")
        ids.add(attempt.attempt_id)
        pairs.add(pair)
        by_step.setdefault(attempt.step, []).append(attempt)
        if result.status == "estimated":
            assert result.currency is not None and result.amount is not None
            totals[result.currency] = totals.get(result.currency, 0) + amount_units(result.amount)
    # 2. 每一步的重试序号连续，且只有失败后才会重试。
    for attempts in by_step.values():
        attempts.sort(key=lambda a: a.index)
        if [a.index for a in attempts] != list(range(1, len(attempts) + 1)) or any(
            a.status != "failed" for a in attempts[:-1]
        ):
            raise ValueError("尝试索引不连续或成功后发生重试")
    # 3. 没有任何请求记录的步数。
    uncovered = tuple(sorted(set(range(1, model_steps + 1)) - by_step.keys()))
    # 4. 完整性判定。
    complete = (
        status in TERMINAL_TURNS
        and bool(entries)
        and not uncovered
        and all(e.result.status == "estimated" for e in entries)
    )
    return CostSummary(
        completeness="complete" if complete else "partial" if totals else "unknown",
        uncovered_steps=uncovered,
        totals=tuple(
            CurrencySubtotal(currency=c, known_amount=format_amount(totals[c]))
            for c in sorted(totals)
        ),
    )


# 成本报告 v1（Schema 为`spec/cost-report-v1.schema.json`）：没有 Compaction 的终态 Turn 的普通生成
# 请求成本。读取时重新汇总并要求相等。
class CostReport(ContractModel):
    # 成本报告版本，固定为`harnessix.cost-report/v1`。
    spec_version: Literal["harnessix.cost-report/v1"] = "harnessix.cost-report/v1"
    # Turn ID。
    turn_id: UUID
    # Turn 状态，取值限于 Agent Event v18 冻结的状态集合。
    turn_status: TurnStatusV18
    # Turn 的模型步数，0 到 1000。
    model_steps: int = Field(ge=0, le=1000, strict=True)
    # 每个普通生成请求一个成本条目，最多 32000 个。
    entries: tuple[AttemptCost, ...] = Field(max_length=32000)
    # 成本汇总，必须等于由`entries`重算的结果。
    summary: CostSummary

    @model_validator(mode="after")
    def validate_summary(self) -> Self:
        """校验汇总等于按条目重算的结果；否则报“成本报告汇总与尝试不一致”。"""
        if self.summary != _summarize(self.entries, self.model_steps, self.turn_status):
            raise ValueError("成本报告汇总与尝试不一致")
        return self


# 带用途的成本条目，用于 v2、v3 报告。`purpose`：`generation`普通生成请求，`compaction`Compaction
# 摘要请求。`compaction_id`：摘要请求所属的 Compaction ID；当且仅当用途为`compaction`时有值。
class AccountedAttemptCost(AttemptCost):
    purpose: Literal["generation", "compaction"]
    compaction_id: UUID | None = None

    @model_validator(mode="after")
    def bound_purpose(self) -> Self:
        """校验摘要请求带 Compaction ID、普通生成请求不带；否则报“摘要费用必须绑定独立压缩身份”。"""
        if (self.purpose == "compaction") != (self.compaction_id is not None):
            raise ValueError("摘要费用必须绑定独立压缩身份")
        return self


# 一次 Compaction 在成本报告里的状态记录，取自 Turn 的 Compaction 账本。
# `compaction_id`：Compaction ID。`model_step`：摘要请求的目标模型步数，1 到 1000。
# `status`：账本状态，`planned`、`sampling`未结束，其余为结束状态。`attempt_id`：摘要请求 ID，
# 尚未发出请求时为`None`。`unaccounted_request_possible`：为真表示摘要请求可能已发出却没有请求记录，
# 此时成本不能判定为完整。
class CompactionCostState(ContractModel):
    compaction_id: UUID
    model_step: int = Field(ge=1, le=1000, strict=True)
    status: Literal["planned", "sampling", "summarized", "failed", "cancelled", "interrupted"]
    attempt_id: UUID | None
    unaccounted_request_possible: bool = False


def _summarize_accounted(
    entries: tuple[AccountedAttemptCost, ...],
    compactions: tuple[CompactionCostState, ...],
    model_steps: int,
    status: TurnStatus | TurnStatusV18,
) -> CostSummary:
    """汇总普通生成与 Compaction 摘要请求的成本，并核对两类请求与 Compaction 账本的对应关系。

    流程：
    1. 对普通生成条目执行`_summarize`，取得未覆盖的步数并做结构检查；
    2. Compaction ID 与目标步数都不能重复；全部条目的请求 ID 不能重复；
    3. 摘要条目按 Compaction ID 一一对应，且都属于账本里的 Compaction；
    4. 逐个 Compaction 核对：目标步数不超过`model_steps + 1`；没有请求 ID 时不能有摘要条目，
       状态也不能是`sampling`或`summarized`；有请求 ID 时必须有对应条目，条目的请求 ID、步数一致、
       重试序号为 1，状态不能是`planned`，已结束的 Compaction 不能有进行中的请求，
       `summarized`的请求必须已完成；
    5. 按币种累计全部条目的已知金额；
    6. 判定完整性：在`_summarize`的条件之外，还要求全部 Compaction 已结束且都不可能有未记账的请求。

    Args:
        entries: 全部带用途的成本条目。
        compactions: Turn 的全部 Compaction 状态记录。
        model_steps: Turn 的模型步数。
        status: Turn 状态。

    Returns:
        成本汇总；未覆盖步数只按普通生成请求计算。

    Raises:
        ValueError: 第 2 步不满足时消息为“压缩身份或目标步骤重复”或“跨用途请求身份重复”；第 3 步为
            “摘要成本重复或不属于压缩记录”；第 4 步为“摘要目标超过当前或下一普通步骤”“摘要阶段与请求
            事实不一致”或“摘要费用缺失、归属或结算状态不一致”；第 1 步的消息见`_summarize`。
    """
    generation = tuple(e for e in entries if e.purpose == "generation")
    ordinary = _summarize(generation, model_steps, status)
    # 2. 身份唯一性。
    by_id = {c.compaction_id: c for c in compactions}
    if len(by_id) != len(compactions) or len({c.model_step for c in compactions}) != len(
        compactions
    ):
        raise ValueError("压缩身份或目标步骤重复")
    if len({e.attempt.attempt_id for e in entries}) != len(entries):
        raise ValueError("跨用途请求身份重复")
    # 3. 摘要条目与 Compaction 账本一一对应。
    summary_entries = {e.compaction_id: e for e in entries if e.purpose == "compaction"}
    if (
        len(summary_entries) != len(entries) - len(generation)
        or not set(summary_entries) <= by_id.keys()
    ):
        raise ValueError("摘要成本重复或不属于压缩记录")
    # 4. 逐个 Compaction 核对请求事实与账本状态。
    for compaction in compactions:
        if compaction.model_step > model_steps + 1:
            raise ValueError("摘要目标超过当前或下一普通步骤")
        entry = summary_entries.get(compaction.compaction_id)
        if compaction.attempt_id is None:
            if entry is not None or compaction.status in {"sampling", "summarized"}:
                raise ValueError("摘要阶段与请求事实不一致")
        elif (
            entry is None
            or entry.attempt.attempt_id != compaction.attempt_id
            or entry.attempt.step != compaction.model_step
            or entry.attempt.index != 1
            or compaction.status == "planned"
            or (compaction.status not in COMPACTION_OPEN and entry.attempt.status == "running")
            or (compaction.status == "summarized" and entry.attempt.status != "completed")
        ):
            raise ValueError("摘要费用缺失、归属或结算状态不一致")
    # 5. 按币种累计全部条目的已知金额。
    totals: dict[Currency, int] = {}
    for entry in entries:
        result = entry.result
        if result.status == "estimated":
            assert result.currency is not None and result.amount is not None
            totals[result.currency] = totals.get(result.currency, 0) + amount_units(result.amount)
    # 6. 完整性判定。
    complete = (
        status in TERMINAL_TURNS
        and bool(entries)
        and not ordinary.uncovered_steps
        and all(e.result.status == "estimated" for e in entries)
        and all(c.status not in COMPACTION_OPEN for c in compactions)
        and not any(c.unaccounted_request_possible for c in compactions)
    )
    return CostSummary(
        completeness="complete" if complete else "partial" if totals else "unknown",
        uncovered_steps=ordinary.uncovered_steps,
        totals=tuple(
            CurrencySubtotal(currency=c, known_amount=format_amount(totals[c]))
            for c in sorted(totals)
        ),
    )


# 成本报告 v2（Schema 为`spec/cost-report-v2.schema.json`）：在 v1 的基础上加入 Compaction 摘要请
# 求、请求用途与 Compaction 状态；用于有 Compaction 记录、状态在 Agent Event v18 集合内的 Turn。
class CostReportV2(ContractModel):
    # 成本报告版本，固定为`harnessix.cost-report/v2`。
    spec_version: Literal["harnessix.cost-report/v2"] = "harnessix.cost-report/v2"
    # Turn ID。
    turn_id: UUID
    # Turn 状态，取值限于 Agent Event v18 冻结的状态集合。
    turn_status: TurnStatusV18
    # Turn 的模型步数，0 到 1000。
    model_steps: int = Field(ge=0, le=1000, strict=True)
    # Turn 的 Compaction 状态记录，1 到 1000 个。
    compactions: tuple[CompactionCostState, ...] = Field(min_length=1, max_length=1000)
    # 全部普通生成与摘要请求的成本条目，最多 33000 个。
    entries: tuple[AccountedAttemptCost, ...] = Field(max_length=33000)
    # 成本汇总，必须等于重算结果。
    summary: CostSummary

    @model_validator(mode="after")
    def validate_summary(self) -> Self:
        """校验汇总等于按条目与 Compaction 状态重算的结果；否则报“成本汇总与全用途账本不一致”。"""
        expected = _summarize_accounted(
            self.entries, self.compactions, self.model_steps, self.turn_status
        )
        if self.summary != expected:
            raise ValueError("成本汇总与全用途账本不一致")
        return self


# 成本报告 v3（Schema 为`spec/cost-report-v3.schema.json`）：Turn 状态使用完整的`TurnStatus`（含
# `waiting_input`），Compaction 记录可以为空；`build_cost_report`只在 Turn 处于`waiting_input`时生成
# 它。
class CostReportV3(ContractModel):
    """支持0.8.3交互状态，并统一普通生成与压缩尝试。"""

    # 成本报告版本，固定为`harnessix.cost-report/v3`。
    spec_version: Literal["harnessix.cost-report/v3"] = "harnessix.cost-report/v3"
    # Turn ID。
    turn_id: UUID
    # Turn 状态，完整的`TurnStatus`取值。
    turn_status: TurnStatus
    # Turn 的模型步数，0 到 1000。
    model_steps: int = Field(ge=0, le=1000, strict=True)
    # Turn 的 Compaction 状态记录，0 到 1000 个，默认空元组。
    compactions: tuple[CompactionCostState, ...] = Field(default_factory=tuple, max_length=1000)
    # 全部普通生成与摘要请求的成本条目，最多 33000 个。
    entries: tuple[AccountedAttemptCost, ...] = Field(max_length=33000)
    # 成本汇总，必须等于重算结果。
    summary: CostSummary

    @model_validator(mode="after")
    def validate_summary(self) -> Self:
        """校验汇总等于按条目与 Compaction 状态重算的结果；否则报“成本汇总与全用途账本不一致”。"""
        expected = _summarize_accounted(
            self.entries, self.compactions, self.model_steps, self.turn_status
        )
        if self.summary != expected:
            raise ValueError("成本汇总与全用途账本不一致")
        return self


# 三个成本报告版本的联合类型，按`spec_version`区分；Campaign 汇总读取与核对任一版本。
CostReportRecord = Annotated[
    CostReport | CostReportV2 | CostReportV3, Field(discriminator="spec_version")
]
# `CostReportRecord`的类型适配器，用来按严格模式解析任一版本的成本报告。
COST_REPORT_ADAPTER: TypeAdapter[CostReportRecord] = TypeAdapter(CostReportRecord)


def build_cost_report(turn: Turn, bindings: tuple[PriceBinding, ...] = ()) -> CostReportRecord:
    """从 Turn 的模型请求记录与价格绑定生成成本报告。

    版本选择：Turn 处于`waiting_input`时生成 v3；否则 Turn 有 Compaction 记录时生成 v2；
    其余生成 v1。v2 与 v3 同时包含普通生成请求与 Compaction 摘要请求，v1 只包含普通生成请求。

    Args:
        turn: 要计价的 Turn。
        bindings: 价格绑定，每个请求最多一个；没有绑定的请求计价结果为`unknown`。

    Returns:
        成本报告。

    Raises:
        ValueError: 绑定的请求 ID 重复或不属于本 Turn 的记账请求时消息为“存在重复或不属于本 Turn 的
            价格绑定”；单个请求计价与汇总时的错误见`estimate_attempt`、`_summarize`与
            `_summarize_accounted`；Turn 状态不在 Agent Event v18 集合内且不是`waiting_input`时由
            `TurnStatusV18`抛出。
    """
    by_id = {binding.attempt_id: binding for binding in bindings}
    if len(by_id) != len(bindings) or not set(by_id).issubset(
        {a.attempt_id for a in turn.accounted_attempts}
    ):
        raise ValueError("存在重复或不属于本 Turn 的价格绑定")
    # 普通生成请求的成本条目。
    entries = tuple(estimate_attempt(a, by_id.get(a.attempt_id)) for a in turn.model_attempts)
    # v3：等待用户输入的 Turn，状态使用完整的`TurnStatus`。
    if turn.status == TurnStatus.WAITING_INPUT:
        accounted = tuple(
            AccountedAttemptCost(**entry.model_dump(), purpose="generation") for entry in entries
        ) + tuple(
            AccountedAttemptCost(
                **estimate_attempt(c.attempt, by_id.get(c.attempt.attempt_id)).model_dump(),
                purpose="compaction",
                compaction_id=c.plan.compaction_id,
            )
            for c in turn.compactions
            if c.attempt is not None
        )
        states = tuple(
            CompactionCostState(
                compaction_id=c.plan.compaction_id,
                model_step=c.plan.model_step,
                status=c.status,
                attempt_id=c.attempt.attempt_id if c.attempt is not None else None,
                unaccounted_request_possible=c.unaccounted_request_possible,
            )
            for c in turn.compactions
        )
        return CostReportV3(
            turn_id=turn.turn_id,
            turn_status=turn.status,
            model_steps=turn.model_steps,
            compactions=states,
            entries=accounted,
            summary=_summarize_accounted(accounted, states, turn.model_steps, turn.status),
        )
    # v2：有 Compaction 记录的 Turn。
    if turn.compactions:
        accounted = tuple(
            AccountedAttemptCost(**e.model_dump(), purpose="generation") for e in entries
        ) + tuple(
            AccountedAttemptCost(
                **estimate_attempt(c.attempt, by_id.get(c.attempt.attempt_id)).model_dump(),
                purpose="compaction",
                compaction_id=c.plan.compaction_id,
            )
            for c in turn.compactions
            if c.attempt is not None
        )
        states = tuple(
            CompactionCostState(
                compaction_id=c.plan.compaction_id,
                model_step=c.plan.model_step,
                status=c.status,
                attempt_id=c.attempt.attempt_id if c.attempt is not None else None,
                unaccounted_request_possible=c.unaccounted_request_possible,
            )
            for c in turn.compactions
        )
        return CostReportV2(
            turn_id=turn.turn_id,
            turn_status=TurnStatusV18(turn.status),
            model_steps=turn.model_steps,
            compactions=states,
            entries=accounted,
            summary=_summarize_accounted(accounted, states, turn.model_steps, turn.status),
        )
    # v1：没有 Compaction 记录的 Turn。
    return CostReport(
        turn_id=turn.turn_id,
        turn_status=TurnStatusV18(turn.status),
        model_steps=turn.model_steps,
        entries=entries,
        summary=_summarize(entries, turn.model_steps, turn.status),
    )
