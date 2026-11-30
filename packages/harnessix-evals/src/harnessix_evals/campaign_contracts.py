"""Coding Eval多试验计划、单次摘要与聚合报告契约。"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from harnessix.domain.errors import FailureCategory
from harnessix.domain.models import ContractModel
from harnessix.domain.usage import ModelIdentifier
from harnessix.models.contracts import ResponseFailed
from harnessix.thread.models import TurnStatusV18
from harnessix_evals.contracts import CodingEvalEnvironment, EvalFailureCategory, EvalOutcome
from harnessix_evals.pricing import (
    Amount,
    BillingContext,
    Currency,
    PartitionedInputPrice,
    PriceSnapshot,
    amount_units,
    content_digest,
    format_amount,
)

# 一个 Trial 在 Campaign 里的主分类，按`expected_classification`的顺序取第一个命中的：`passed`通过；
# `eval_infrastructure`评测基础设施或任务基线无效；`provider`Turn 以 Provider 类错误失败；`budget`
# 超出预算；`runtime`Turn 的其他错误或无法归入任务失败的情况；`task`正确性、回归、越界修改或最终
# 回答不合格。
CampaignClassification = Literal[
    "passed",
    "provider",
    "eval_infrastructure",
    "runtime",
    "task",
    "budget",
]
# 全部主分类，顺序固定；Campaign 汇总按它为每个分类计数。
CAMPAIGN_CLASSIFICATIONS: tuple[CampaignClassification, ...] = (
    "passed",
    "provider",
    "eval_infrastructure",
    "runtime",
    "task",
    "budget",
)
# 成本完整性：`complete`表示全部模型请求都能按价格快照计价；`partial`表示部分请求的金额已知；
# `unknown`表示没有任何已知金额。
CostCompleteness = Literal["complete", "partial", "unknown"]
# 归为`task`主分类的失败分类：正确性、回归、越界修改与最终回答。
_TASK_FAILURES = {"correctness", "regression", "forbidden_edit", "final_answer"}


# 本模块全部 Campaign 合同的基类：拒绝未知字段、实例不可变、不做类型强转、拒绝 NaN 与无穷大。
# 子类的 JSON Schema 由`scripts/generate_specs.py`生成到`spec/`。
class CampaignContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# Campaign 计划（Schema 为`spec/coding-eval-campaign-plan-v1.schema.json`）：同一个任务的 2 到 20 次
# Trial 的固定 Run ID、环境、价格快照与计费上下文，在第一次模型请求之前确定。Case 执行器以 0600
# 权限把它写在 Case 目录的`campaign-plan.json`（读取上限 256 KiB），Campaign 报告内嵌它。
class CodingEvalCampaignPlan(CampaignContract):
    """在任何真实请求前固定的可比较试验集合与计价上下文。"""

    # Campaign 计划合同版本，固定为`harnessix.coding-eval-campaign-plan/v1`。
    spec_version: Literal["harnessix.coding-eval-campaign-plan/v1"] = (
        "harnessix.coding-eval-campaign-plan/v1"
    )
    # Campaign ID，不能与任何 Run ID 相同。
    campaign_id: UUID
    # 任务 ID：1 到 128 个字符，首字符是字母或数字，其余只能是字母、数字、`_`、`.`、`-`。
    task_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 任务版本，从 1 开始。
    task_version: int = Field(ge=1)
    # 任务指纹（`CodingEvalTask.fingerprint`），64 位小写十六进制。
    task_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 全部 Trial 共用的执行环境身份；其模型必须等于价格快照的模型。
    environment: CodingEvalEnvironment
    # 按执行顺序排列的 Run ID，2 到 20 个，互不相同。
    run_ids: tuple[UUID, ...] = Field(min_length=2, max_length=20)
    # 计价使用的价格快照；计划创建时间必须在它的有效期内。
    price: PriceSnapshot
    # 计费上下文；计费 Provider、区域、服务等级、推理模式与缓存写入时长必须与价格快照一致。
    billing_context: BillingContext
    # 计划创建时间，带时区；任何 Trial 的开始时间都不能早于它。
    created_at: AwareDatetime

    @model_validator(mode="after")
    def fixed_comparable_scope(self) -> Self:
        """校验计划的 Trial 集合固定、可比较，且价格快照适用。

        Run ID 重复或与 Campaign ID 相同时报“Campaign运行ID必须唯一”；环境模型与价格快照不同时
        报“Campaign必须使用与价格快照一致的固定模型”；计费 Provider、区域、服务等级或推理模式不同时
        报“Campaign计费上下文与价格快照范围不一致”；缓存写入时长与价格快照不一致（分段输入价格取
        其`cache_write_ttl`，其他价格要求为`None`）时报“Campaign缓存计费上下文与价格快照不一致”；
        创建时间不在`[valid_from, valid_until)`内时报“Campaign创建时间不在价格快照有效期内”。
        """
        if len(set(self.run_ids)) != len(self.run_ids) or self.campaign_id in self.run_ids:
            raise ValueError("Campaign运行ID必须唯一")
        if self.environment.model != self.price.model:
            raise ValueError("Campaign必须使用与价格快照一致的固定模型")
        for name in ("billing_provider", "region", "service_tier", "inference_mode"):
            if getattr(self.billing_context, name) != getattr(self.price, name):
                raise ValueError("Campaign计费上下文与价格快照范围不一致")
        expected_ttl = (
            self.price.input_price.cache_write_ttl
            if isinstance(self.price.input_price, PartitionedInputPrice)
            else None
        )
        if self.billing_context.cache_write_ttl != expected_ttl:
            raise ValueError("Campaign缓存计费上下文与价格快照不一致")
        if not self.price.valid_from <= self.created_at < self.price.valid_until:
            raise ValueError("Campaign创建时间不在价格快照有效期内")
        return self

    @property
    def fingerprint(self) -> str:
        """计划指纹：整个计划按 JSON 模式导出后键排序、无空白编码的 SHA-256，64 位小写十六进制。"""
        return content_digest(self)


def expected_classification(
    outcome: EvalOutcome,
    failures: tuple[EvalFailureCategory, ...],
    agent_failure_category: FailureCategory | None,
    provider_failure: ResponseFailed | None,
) -> CampaignClassification:
    """按固定优先级为一个 Trial 选出主分类。

    按顺序取第一个命中的：
    1. 评分结论为`passed` → `passed`；
    2. 失败分类含`eval_infrastructure` → `eval_infrastructure`；
    3. Turn 错误类别是 Provider → `provider`；
    4. Turn 错误类别是预算，或失败分类含`budget` → `budget`；
    5. Turn 带有其他错误 → `runtime`；
    6. 失败分类含正确性、回归、越界修改或最终回答 → `task`；
    7. 其余 → `runtime`。

    Args:
        outcome: 单次报告的评分结论。
        failures: 单次报告的失败分类。
        agent_failure_category: Turn 错误的类别；Turn 没有错误时为`None`。
        provider_failure: 规范化后的 Provider 失败；当前规则不使用这个参数。

    Returns:
        主分类。
    """
    if outcome == "passed":
        return "passed"
    if "eval_infrastructure" in failures:
        return "eval_infrastructure"
    if agent_failure_category is FailureCategory.PROVIDER:
        return "provider"
    if agent_failure_category is FailureCategory.BUDGET or "budget" in failures:
        return "budget"
    if agent_failure_category is not None:
        return "runtime"
    if _TASK_FAILURES.intersection(failures):
        return "task"
    return "runtime"


# Campaign 报告里的一个 Trial 摘要，由`campaign.build_coding_eval_campaign_report`从运行状态、
# 单次报告、Turn 与成本报告逐项核对后生成；只保存摘要、分类、计数与金额。
class CodingEvalCampaignTrial(CampaignContract):
    # Trial 的 Run ID。
    run_id: UUID
    # 单次报告的 SHA-256（`report.eval_report_sha256`）。
    eval_report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Run 里唯一的 Turn ID。
    turn_id: UUID
    # Turn 的终态，取值限于 Agent Event v18 冻结的 Turn 状态集合；主分类为`passed`时必须
    # 是`completed`。
    turn_status: TurnStatusV18
    # 主分类，必须等于`expected_classification`按本摘要各字段算出的结果。
    classification: CampaignClassification
    # 单次报告的评分结论；为`passed`当且仅当失败分类为空，为`invalid`当且仅当失败分类含
    # `eval_infrastructure`。
    eval_outcome: EvalOutcome
    # 单次报告的失败分类，唯一并按字母序排列。
    failure_categories: tuple[EvalFailureCategory, ...]
    # Turn 错误的类别；Turn 没有错误时为`None`；主分类为`passed`时必须为`None`。
    agent_failure_category: FailureCategory | None = None
    # 规范化后的 Provider 失败：Turn 错误码去掉`provider_`前缀后的代码与是否可重试，
    # 代码不在已知集合时记为`unknown`。只有 Turn 错误类别是 Provider 时才有值；
    # 评分结论为`invalid`时 Campaign 汇总不生成这个值，与 Provider 类错误同时出现会使本合同校验失
    # 败。
    provider_failure: ResponseFailed | None = None
    # Provider 实际报告的模型标识，去重后排序，最多 32 个；没有报告时为空元组。
    actual_models: tuple[ModelIdentifier, ...] = Field(max_length=32)
    # 需要记账的模型请求次数（含 Compaction 摘要请求），1 到 32000。
    model_attempts: int = Field(ge=1, le=32_000)
    # Turn 累计的输入 Token 数，是 Provider 报告的 Token 数。
    input_tokens: int = Field(ge=0)
    # Turn 累计的输出 Token 数，是 Provider 报告的 Token 数。
    output_tokens: int = Field(ge=0)
    # 单次报告记录的 Turn 耗时，单位为秒，0 到 86400。
    elapsed_seconds: float = Field(ge=0, le=86_400)
    # 成本报告的完整性，取值见`CostCompleteness`。
    cost_completeness: CostCompleteness
    # 已知金额的币种；`unknown`时为`None`，其余情况必须有值。
    known_cost_currency: Currency | None = None
    # 已知金额小计，十进制金额字符串；`unknown`时为`None`，其余情况必须有值。
    known_cost_amount: Amount | None = None
    # 单次报告的开始时间（Turn 创建时间），带时区。
    started_at: AwareDatetime
    # 单次报告的完成时间，带时区，不早于`started_at`。
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def evidence_is_consistent(self) -> Self:
        """校验摘要内部一致。

        依次拒绝：失败分类不唯一或未排序（“Campaign失败分类必须唯一并排序”）；实际模型不唯一或未排序
        （“Campaign实际模型必须唯一并排序”）；完成早于开始（“Campaign试验完成时间早于开始时间”）；
        主分类与重算结果不同（“Campaign主失败分类与Eval证据不一致”）；评分结论与失败分类不一
        致（“Campaign Eval结论与失败集合不一致”）；Provider 类错误与 Provider 失败的存在性不一
        致（“Campaign Provider分类与规范失败不一致”）；`passed`带 Agent 失败（“Campaign通过试验不能
        携带Agent失败”）或 Turn 不是`completed`（“Campaign通过试验必须由完成Turn产生”）；
        `unknown`带金额（“未知成本不能携带已知金额”）；`complete`或`partial`缺金额或币种（“完整或部
        分成本必须携带已知小计”）。
        """
        if list(self.failure_categories) != sorted(set(self.failure_categories)):
            raise ValueError("Campaign失败分类必须唯一并排序")
        if list(self.actual_models) != sorted(set(self.actual_models)):
            raise ValueError("Campaign实际模型必须唯一并排序")
        if self.completed_at < self.started_at:
            raise ValueError("Campaign试验完成时间早于开始时间")
        if self.classification != expected_classification(
            self.eval_outcome,
            self.failure_categories,
            self.agent_failure_category,
            self.provider_failure,
        ):
            raise ValueError("Campaign主失败分类与Eval证据不一致")
        if (self.eval_outcome == "passed") != (not self.failure_categories) or (
            (self.eval_outcome == "invalid") != ("eval_infrastructure" in self.failure_categories)
        ):
            raise ValueError("Campaign Eval结论与失败集合不一致")
        if (self.agent_failure_category is FailureCategory.PROVIDER) != (
            self.provider_failure is not None
        ):
            raise ValueError("Campaign Provider分类与规范失败不一致")
        if self.classification == "passed" and self.agent_failure_category is not None:
            raise ValueError("Campaign通过试验不能携带Agent失败")
        if self.classification == "passed" and self.turn_status != TurnStatusV18.COMPLETED:
            raise ValueError("Campaign通过试验必须由完成Turn产生")
        has_known_cost = self.known_cost_currency is not None or self.known_cost_amount is not None
        if self.cost_completeness == "unknown":
            if has_known_cost:
                raise ValueError("未知成本不能携带已知金额")
        elif self.known_cost_currency is None or self.known_cost_amount is None:
            raise ValueError("完整或部分成本必须携带已知小计")
        return self


# Campaign 汇总，内嵌在 Campaign 报告里；读取报告时由全部 Trial 摘要重新计算并要求完全相等。
class CodingEvalCampaignSummary(CampaignContract):
    # Trial 数，2 到 20。
    scheduled_trials: int = Field(ge=2, le=20)
    # 主分类为`passed`的 Trial 数。
    passed_trials: int = Field(ge=0)
    # 主分类为`provider`的 Trial 数。
    provider_failed_trials: int = Field(ge=0)
    # 主分类为`eval_infrastructure`的 Trial 数。
    eval_infrastructure_failed_trials: int = Field(ge=0)
    # 主分类为`runtime`的 Trial 数。
    runtime_failed_trials: int = Field(ge=0)
    # 主分类为`task`的 Trial 数。
    task_failed_trials: int = Field(ge=0)
    # 主分类为`budget`的 Trial 数。
    budget_failed_trials: int = Field(ge=0)
    # 全部 Trial 的模型请求次数之和（含 Compaction 摘要请求）。
    model_attempts: int = Field(ge=0)
    # 全部 Trial 的输入 Token 数之和，是 Provider 报告的 Token 数。
    input_tokens: int = Field(ge=0)
    # 全部 Trial 的输出 Token 数之和，是 Provider 报告的 Token 数。
    output_tokens: int = Field(ge=0)
    # Trial 耗时的最小值，单位为秒，0 到 86400。
    elapsed_min_seconds: float = Field(ge=0, le=86_400)
    # Trial 耗时的中位数（最近秩法），单位为秒。
    elapsed_p50_seconds: float = Field(ge=0, le=86_400)
    # Trial 耗时的第 95 百分位数（最近秩法），单位为秒。
    elapsed_p95_seconds: float = Field(ge=0, le=86_400)
    # Trial 耗时的最大值，单位为秒。
    elapsed_max_seconds: float = Field(ge=0, le=86_400)
    # 成本完整性：全部 Trial 完整为`complete`；有不完整 Trial 但存在已知金额为`partial`；
    # 否则`unknown`。
    cost_completeness: CostCompleteness
    # 已知金额的币种，等于价格快照币种；没有任何已知金额时为`None`。
    known_cost_currency: Currency | None = None
    # 全部 Trial 已知金额之和，十进制金额字符串；没有任何已知金额时为`None`。
    known_cost_amount: Amount | None = None
    # 成本不是`complete`的 Trial 的 Run ID，按计划顺序排列，最多 20 个。
    incomplete_cost_run_ids: tuple[UUID, ...] = Field(max_length=20)


def _nearest_rank(values: tuple[float, ...], numerator: int, denominator: int) -> float:
    """按最近秩法取百分位数。

    秩 = ⌈元素个数 × numerator / denominator⌉，取升序排列后的第“秩”个元素；秩小于 1 时取最小值。

    Args:
        values: 样本值，不能为空。
        numerator: 百分位的分子，例如 95。
        denominator: 百分位的分母，例如 100。

    Returns:
        选中的样本值。

    Raises:
        IndexError: `values`为空时抛出。
    """
    ordered = sorted(values)
    index = (len(ordered) * numerator + denominator - 1) // denominator - 1
    return ordered[max(index, 0)]


def summarize_campaign_trials(
    trials: tuple[CodingEvalCampaignTrial, ...], currency: Currency
) -> CodingEvalCampaignSummary:
    """由全部 Trial 摘要计算 Campaign 汇总。

    各主分类计数，模型请求次数与 Token 求和，耗时取最小值、P50、P95（最近秩法）与最大值；已知金额
    换算为 10^-18 货币单位的整数求和后再格式化为十进制金额字符串。

    Args:
        trials: 按计划顺序排列的全部 Trial 摘要，不能为空。
        currency: 价格快照的币种；每个已知金额的币种都必须等于它。

    Returns:
        Campaign 汇总。

    Raises:
        ValueError: 某个 Trial 的已知金额币种不等于`currency`时抛出，消息为“Campaign已知成本币种与
            固定价格快照不一致”；`trials`为空时由`min`抛出。
        pydantic.ValidationError: 汇总不满足合同时抛出，例如 Trial 数少于 2。
    """
    elapsed = tuple(trial.elapsed_seconds for trial in trials)
    known = tuple(trial for trial in trials if trial.known_cost_amount is not None)
    if any(trial.known_cost_currency != currency for trial in known):
        raise ValueError("Campaign已知成本币种与固定价格快照不一致")
    amounts = tuple(
        trial.known_cost_amount for trial in trials if trial.known_cost_amount is not None
    )
    amount = format_amount(sum(amount_units(value) for value in amounts))
    incomplete = tuple(trial.run_id for trial in trials if trial.cost_completeness != "complete")
    completeness: CostCompleteness = (
        "complete" if not incomplete else "partial" if known else "unknown"
    )
    counts = {name: 0 for name in CAMPAIGN_CLASSIFICATIONS}
    for trial in trials:
        counts[trial.classification] += 1
    return CodingEvalCampaignSummary(
        scheduled_trials=len(trials),
        passed_trials=counts["passed"],
        provider_failed_trials=counts["provider"],
        eval_infrastructure_failed_trials=counts["eval_infrastructure"],
        runtime_failed_trials=counts["runtime"],
        task_failed_trials=counts["task"],
        budget_failed_trials=counts["budget"],
        model_attempts=sum(trial.model_attempts for trial in trials),
        input_tokens=sum(trial.input_tokens for trial in trials),
        output_tokens=sum(trial.output_tokens for trial in trials),
        elapsed_min_seconds=min(elapsed),
        elapsed_p50_seconds=_nearest_rank(elapsed, 50, 100),
        elapsed_p95_seconds=_nearest_rank(elapsed, 95, 100),
        elapsed_max_seconds=max(elapsed),
        cost_completeness=completeness,
        known_cost_currency=currency if known else None,
        known_cost_amount=amount if known else None,
        incomplete_cost_run_ids=incomplete,
    )


# Campaign 报告（Schema 为`spec/coding-eval-campaign-report-v1.schema.json`）：一个 Case 全部 Trial
# 的摘要与汇总。Case 执行器以 0600 权限写在 Case 目录的`campaign-report.json`（读取上限 1 MiB），
# Case 报告内嵌它。读取时按内嵌计划与 Trial 摘要重新计算汇总，不一致即拒绝。
class CodingEvalCampaignReport(CampaignContract):
    # Campaign 报告合同版本，固定为`harnessix.coding-eval-campaign-report/v1`。
    spec_version: Literal["harnessix.coding-eval-campaign-report/v1"] = (
        "harnessix.coding-eval-campaign-report/v1"
    )
    # 内嵌的 Campaign 计划。
    plan: CodingEvalCampaignPlan
    # 计划指纹，必须等于`plan.fingerprint`。
    plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 全部 Trial 摘要，2 到 20 个，顺序与计划的 Run ID 相同。
    trials: tuple[CodingEvalCampaignTrial, ...] = Field(min_length=2, max_length=20)
    # Campaign 汇总，必须等于由`trials`重算的结果。
    summary: CodingEvalCampaignSummary
    # 完成时间，带时区，等于各 Trial 完成时间的最大值。
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def report_is_recomputable(self) -> Self:
        """校验报告可以从内嵌证据完整重算。

        计划指纹不符时报“Campaign计划指纹不匹配”；Trial 的 Run ID 顺序与计划不同时报“Campaign试验顺
        序或运行ID与计划不一致”；任一 Trial 开始早于计划创建时间、或完成时间不等于各 Trial 完成时间
        的最大值时报“Campaign报告完成时间无效”；汇总不等于重算结果时报“Campaign汇总与单次证据不一
        致”。
        """
        if self.plan_fingerprint != self.plan.fingerprint:
            raise ValueError("Campaign计划指纹不匹配")
        if tuple(trial.run_id for trial in self.trials) != self.plan.run_ids:
            raise ValueError("Campaign试验顺序或运行ID与计划不一致")
        if any(
            trial.started_at < self.plan.created_at for trial in self.trials
        ) or self.completed_at != max(trial.completed_at for trial in self.trials):
            raise ValueError("Campaign报告完成时间无效")
        expected = summarize_campaign_trials(self.trials, self.plan.price.currency)
        if self.summary != expected:
            raise ValueError("Campaign汇总与单次证据不一致")
        return self
