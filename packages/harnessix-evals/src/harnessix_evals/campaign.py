"""从已持久化的独立Eval与模型成本事实生成多试验报告。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from harnessix.domain.errors import FailureCategory, KernelError
from harnessix.models.contracts import ResponseFailed
from harnessix.thread.models import TERMINAL_TURNS, Turn, TurnStatusV18
from harnessix_evals.campaign_contracts import (
    CodingEvalCampaignPlan,
    CodingEvalCampaignReport,
    CodingEvalCampaignTrial,
    expected_classification,
    summarize_campaign_trials,
)
from harnessix_evals.contracts import CodingEvalReport, CodingEvalRunState
from harnessix_evals.costs import COST_REPORT_ADAPTER, CostReportRecord, build_cost_report
from harnessix_evals.report import eval_report_sha256


@dataclass(frozen=True, slots=True)
class CompletedCodingEvalTrial:
    """一个已完成 Trial 的完整内部证据：运行状态、单次报告、Turn 与成本报告。

    由 Case 执行器从 Run 目录与 Session 重新装载后创建，交给`build_coding_eval_campaign_report`
    核对与汇总；实例不可变，含完整 Turn，不直接持久化。

    Attributes:
        state: Run 目录里的`run-state.json`，状态必须为`completed`。
        report: Run 目录里的`report.json`。
        turn: 从已认证的 Session 历史读取的终态 Turn。
        cost: 用计划里的价格快照从 Turn 重算的成本报告。
    """

    state: CodingEvalRunState
    report: CodingEvalReport
    turn: Turn
    cost: CostReportRecord


def _provider_failure(turn: Turn, *, allowed: bool) -> ResponseFailed | None:
    """把 Provider 类的 Turn 错误规范化为 Campaign 记录的 Provider 失败。

    Args:
        turn: Run 里唯一的终态 Turn。
        allowed: 是否允许记录 Provider 失败；调用方在评分结论为`invalid`时传假。

    Returns:
        `allowed`为真且 Turn 错误类别是 Provider 时，返回代码为错误码去掉`provider_`前缀、可重试标记
        取自 Turn 错误的`ResponseFailed`；代码不在`ResponseFailed`的已知集合时代码记为`unknown`。
        其余情况返回`None`。
    """
    if not allowed or turn.error is None or turn.error.category is not FailureCategory.PROVIDER:
        return None
    code = turn.error.code.removeprefix("provider_")
    try:
        return ResponseFailed.model_validate({"code": code, "retryable": turn.error.retryable})
    except ValueError:
        return ResponseFailed(code="unknown", retryable=turn.error.retryable)


def _require_evidence(
    plan: CodingEvalCampaignPlan,
    run_id: UUID,
    evidence: CompletedCodingEvalTrial,
) -> CodingEvalCampaignTrial:
    """逐项核对一个 Trial 的运行状态、报告、Turn 与成本属于同一个 Run，并生成 Trial 摘要。

    流程：
    1. 四份证据都导出后按严格模式重新解析，绕过校验构造的对象在这里被拒绝；
    2. 核对身份与指标：运行状态为`completed`；Run ID、任务身份、环境与计划一致；运行状态记录的报告
       摘要等于报告的摘要；Turn ID 一致；报告的开始时间、基线观测、模型步数与 Token 与运行状态和
       Turn 一致；Turn 已终止且至少有一次模型请求；时间顺序为运行开始 ≤ Turn 创建 ≤ Turn 完成 ≤
       报告完成；
    3. 成本报告的每个条目都绑定计划里的价格快照与计费上下文；从 Turn 重算的成本报告必须与之完全相
       等，且只有一个币种并等于价格快照的币种；
    4. 规范化 Provider 失败，按固定优先级得出主分类，组装 Trial 摘要。

    Args:
        plan: 已严格解析的 Campaign 计划。
        run_id: 计划里该 Trial 的 Run ID。
        evidence: Case 执行器重新装载的 Trial 证据。

    Returns:
        Trial 摘要。

    Raises:
        KernelError: 第 1、2 步不满足时为`eval_campaign_evidence_invalid`；第 3 步不满足时为
            `eval_campaign_cost_invalid`。
        pydantic.ValidationError: 摘要不满足合同时抛出，例如 Turn 以 Provider 类错误失败而评分结论为
            `invalid`（见 Evals 模块设计第 19 节的已知限制）。
    """
    # 1. 严格重新解析四份证据。
    try:
        state = CodingEvalRunState.model_validate_json(
            evidence.state.model_dump_json(), strict=True
        )
        report = CodingEvalReport.model_validate_json(
            evidence.report.model_dump_json(), strict=True
        )
        turn = Turn.model_validate_json(evidence.turn.model_dump_json(), strict=True)
        cost = COST_REPORT_ADAPTER.validate_json(evidence.cost.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_campaign_evidence_invalid", "Campaign单次证据契约无效") from None
    # 2. 时间顺序：运行开始 ≤ Turn 创建 ≤ Turn 完成 ≤ 报告完成；时间不可比较时视为不成立。
    temporal_valid = False
    if turn.completed_at is not None:
        try:
            temporal_valid = (
                state.started_at <= turn.created_at <= turn.completed_at <= report.completed_at
            )
        except TypeError:
            pass
    # 身份与指标必须逐项一致。
    if (
        state.status != "completed"
        or state.run_id != run_id
        or report.run_id != run_id
        or state.task_id != plan.task_id
        or report.task_id != plan.task_id
        or state.task_version != plan.task_version
        or report.task_version != plan.task_version
        or state.task_fingerprint != plan.task_fingerprint
        or report.task_fingerprint != plan.task_fingerprint
        or state.environment != plan.environment
        or report.environment != plan.environment
        or state.report_sha256 is None
        or state.report_sha256 != eval_report_sha256(report)
        or state.turn_id != turn.turn_id
        or cost.turn_id != turn.turn_id
        or report.started_at != state.started_at
        or report.baseline_observations != state.baseline_observations
        or report.metrics.model_steps != turn.model_steps
        or report.metrics.input_tokens != turn.usage.input_tokens
        or report.metrics.output_tokens != turn.usage.output_tokens
        or report.completed_at < state.started_at
        or turn.completed_at is None
        or turn.status not in TERMINAL_TURNS
        or not temporal_valid
        or not turn.model_attempts
    ):
        raise KernelError("eval_campaign_evidence_invalid", "Campaign单次运行身份或指标不一致")
    # 3. 成本条目必须绑定计划里的价格快照与计费上下文，并能从 Turn 原样重算。
    bindings = []
    for entry in cost.entries:
        binding = entry.binding
        if (
            binding is None
            or binding.price != plan.price
            or binding.context != plan.billing_context
        ):
            raise KernelError("eval_campaign_cost_invalid", "Campaign成本未绑定固定价格与上下文")
        bindings.append(binding)
    try:
        expected_cost = build_cost_report(turn, tuple(bindings))
    except ValueError:
        raise KernelError("eval_campaign_cost_invalid", "Campaign成本报告无法从Turn重算") from None
    if expected_cost != cost:
        raise KernelError("eval_campaign_cost_invalid", "Campaign成本报告与Turn事实不一致")
    if len(cost.summary.totals) > 1 or (
        cost.summary.totals and cost.summary.totals[0].currency != plan.price.currency
    ):
        raise KernelError("eval_campaign_cost_invalid", "Campaign成本币种与固定价格不一致")
    # 4. 评分结论为`invalid`时不记录 Provider 失败，再按固定优先级得出主分类。
    provider_failure = _provider_failure(turn, allowed=report.outcome != "invalid")
    classification = expected_classification(
        report.outcome,
        report.failure_categories,
        turn.error.category if turn.error else None,
        provider_failure,
    )
    subtotal = cost.summary.totals[0] if cost.summary.totals else None
    return CodingEvalCampaignTrial(
        run_id=run_id,
        eval_report_sha256=state.report_sha256,
        turn_id=turn.turn_id,
        turn_status=TurnStatusV18(turn.status),
        classification=classification,
        eval_outcome=report.outcome,
        failure_categories=report.failure_categories,
        agent_failure_category=turn.error.category if turn.error else None,
        provider_failure=provider_failure,
        actual_models=tuple(
            sorted(
                {
                    attempt.actual_model
                    for attempt in turn.accounted_attempts
                    if attempt.actual_model is not None
                }
            )
        ),
        model_attempts=len(turn.accounted_attempts),
        input_tokens=report.metrics.input_tokens,
        output_tokens=report.metrics.output_tokens,
        elapsed_seconds=report.metrics.elapsed_seconds,
        cost_completeness=cost.summary.completeness,
        known_cost_currency=subtotal.currency if subtotal else None,
        known_cost_amount=subtotal.known_amount if subtotal else None,
        started_at=report.started_at,
        completed_at=report.completed_at,
    )


def build_coding_eval_campaign_report(
    plan: CodingEvalCampaignPlan,
    completed: tuple[CompletedCodingEvalTrial, ...],
) -> CodingEvalCampaignReport:
    """由全部 Trial 的证据生成 Campaign 报告。

    只汇总完整计划；单次账本缺失或身份漂移时拒绝发布部分成功。

    Args:
        plan: Campaign 计划；先导出为 JSON 再按严格模式重新解析。
        completed: 按计划 Run ID 顺序排列的全部 Trial 证据，个数必须等于计划的 Run ID 数。

    Returns:
        Campaign 报告，完成时间取各 Trial 完成时间的最大值。

    Raises:
        KernelError: 计划无效时为`eval_campaign_plan_invalid`；证据个数与计划不等时为
            `eval_campaign_incomplete`；单个 Trial 的错误码见`_require_evidence`。
        ValueError: 汇总时发现已知金额币种与价格快照不一致时抛出。
        pydantic.ValidationError: 报告不满足合同时抛出。
    """

    try:
        plan = CodingEvalCampaignPlan.model_validate_json(plan.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_campaign_plan_invalid", "Campaign计划无效") from None
    if len(completed) != len(plan.run_ids):
        raise KernelError("eval_campaign_incomplete", "Campaign尚未具备全部计划试验证据")
    trials = tuple(
        _require_evidence(plan, run_id, evidence)
        for run_id, evidence in zip(plan.run_ids, completed, strict=True)
    )
    completed_at = max(trial.completed_at for trial in trials)
    return CodingEvalCampaignReport(
        plan=plan,
        plan_fingerprint=plan.fingerprint,
        trials=trials,
        summary=summarize_campaign_trials(trials, plan.price.currency),
        completed_at=completed_at,
    )
