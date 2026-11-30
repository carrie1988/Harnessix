"""多仓库 Coding Eval Suite、Transcript 证据与聚合报告契约。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from harnessix.domain.models import ContractModel
from harnessix.thread.models import TurnStatusV18
from harnessix_evals.campaign_contracts import (
    CodingEvalCampaignReport,
    CodingEvalCampaignTrial,
    CostCompleteness,
)
from harnessix_evals.contracts import CodingEvalEnvironment, EvalRepository
from harnessix_evals.pricing import (
    Amount,
    Currency,
    amount_units,
    content_digest,
    format_amount,
)

# 任务类别：缺陷修复、新功能、重构、补测试、代码评审。一个 Suite 必须五类全部覆盖。
EvalTaskKind = Literal["bug_fix", "feature", "refactor", "test", "review"]
# 全部任务类别，顺序固定；Suite 计划校验其 Case 的类别集合恰等于它。
EVAL_TASK_KINDS: tuple[EvalTaskKind, ...] = (
    "bug_fix",
    "feature",
    "refactor",
    "test",
    "review",
)
# 一个 Trial 的测试结论：`passed`表示任务的全部行为与回归检查在最终观测里恰好出现且全部通过；
# `failed`表示其余情况；`not_applicable`表示该 Trial 没有可适用的检查，是合同保留的取值，
# 本包的 Case 报告构造不产生它。
EvalTestOutcome = Literal["passed", "failed", "not_applicable"]


# 本模块全部 Suite 合同的基类：拒绝未知字段、实例不可变、不做类型强转、拒绝 NaN 与无穷大。
# 子类的 JSON Schema 由`scripts/generate_specs.py`生成到`spec/`。
class SuiteContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


# Suite 汇总里的一个比率；读取时由`rate_is_recomputable`按分子、分母重新核对基点。
class CodingEvalRate(SuiteContract):
    """以分子、分母和四舍五入基点同时保存可重算比率。"""

    # 分子，不小于 0 且不超过分母。
    numerator: int = Field(ge=0)
    # 分母，至少为 1。
    denominator: int = Field(ge=1)
    # 比率的基点值（1 基点 = 0.01%），0 到 10000，等于`(分子 × 10000 + 分母 // 2) // 分母`，
    # 即四舍五入到整数基点。
    basis_points: int = Field(ge=0, le=10_000)

    @model_validator(mode="after")
    def rate_is_recomputable(self) -> Self:
        """校验分子不超过分母，且基点等于四舍五入的重算值。

        分子超过分母时报“Eval比率分子不能超过分母”；基点不等于`(分子 × 10000 + 分母 // 2) // 分母`时
        报“Eval比率基点与分子分母不一致”。
        """
        if self.numerator > self.denominator:
            raise ValueError("Eval比率分子不能超过分母")
        expected = (self.numerator * 10_000 + self.denominator // 2) // self.denominator
        if self.basis_points != expected:
            raise ValueError("Eval比率基点与分子分母不一致")
        return self


def eval_rate(numerator: int, denominator: int) -> CodingEvalRate:
    """由分子与分母构造比率，基点按整数运算四舍五入。

    Args:
        numerator: 分子，不小于 0 且不超过`denominator`。
        denominator: 分母，至少为 1。

    Returns:
        比率对象，`basis_points = (numerator × 10000 + denominator // 2) // denominator`。

    Raises:
        ZeroDivisionError: `denominator`为 0 时由整数除法抛出。
        pydantic.ValidationError: 分子为负、分子超过分母或分母小于 1 时抛出。
    """
    return CodingEvalRate(
        numerator=numerator,
        denominator=denominator,
        basis_points=(numerator * 10_000 + denominator // 2) // denominator,
    )


# Suite 计划里的一个 Case：冻结任务身份、任务类别、仓库身份与该 Case 的 Campaign 计划指纹。
# 执行时 Case 端口提供的任务与 Campaign 计划必须与这里完全一致。
class CodingEvalSuiteCasePlan(SuiteContract):
    """Suite冻结的单个任务、仓库和Campaign身份。"""

    # Case ID：1 到 128 个字符，首字符是字母或数字，其余只能是字母、数字、`_`、`.`、`-`。
    case_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 任务类别，取值见`EvalTaskKind`。
    task_kind: EvalTaskKind
    # 任务 ID，格式同`case_id`。
    task_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 任务版本，从 1 开始。
    task_version: int = Field(ge=1)
    # 任务指纹（`CodingEvalTask.fingerprint`），64 位小写十六进制。
    task_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 任务所用仓库的身份，必须等于任务定义里的仓库。
    repository: EvalRepository
    # 该 Case 的 Campaign 计划指纹（`CodingEvalCampaignPlan.fingerprint`），64 位小写十六进制。
    campaign_plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


# Suite 计划（Schema 为`spec/coding-eval-suite-plan-v1.schema.json`），在第一次模型请求之前确定，
# 以 0600 权限写在 Suite 运行根目录的`suite-plan.json`（读取上限 512 KiB）；重开时必须与配置里的
# 计划完全相等。Suite 报告内嵌它并保存其指纹。
class CodingEvalSuitePlan(SuiteContract):
    """首个模型请求前固定的多任务、多仓库基线计划。"""

    # Suite 计划合同版本，固定为`harnessix.coding-eval-suite-plan/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-plan/v1"] = (
        "harnessix.coding-eval-suite-plan/v1"
    )
    # Suite ID；离线 Suite 由它派生全部 Campaign ID 与 Run ID。
    suite_id: UUID
    # Suite 计划的版本，从 1 开始；离线 Suite 固定为 1。
    suite_version: int = Field(ge=1)
    # 全部 Trial 共用的执行环境身份；每个 Campaign 计划的环境必须与它相等。
    environment: CodingEvalEnvironment
    # Case 计划，5 到 50 个，按执行顺序排列；Case ID、任务身份与 Campaign 计划指纹各自不重复，
    # 任务类别覆盖全部五类，仓库（来源与提交）至少两个。
    cases: tuple[CodingEvalSuiteCasePlan, ...] = Field(min_length=5, max_length=50)
    # 计划创建时间，带时区；任何 Campaign 计划的创建时间都不能晚于它。
    created_at: AwareDatetime

    @model_validator(mode="after")
    def complete_multi_repository_scope(self) -> Self:
        """校验 Suite 覆盖面：Case、任务与 Campaign 计划不重复，五类任务全覆盖，至少两个仓库版本。

        依次报：“Suite Case ID必须唯一”“Suite任务ID与版本必须唯一”“Suite Campaign计划必须唯一”
        “Suite必须覆盖Bug Fix、Feature、Refactor、Test和Review”“Suite必须覆盖至少两个固定仓
        库Revision”（仓库按来源地址与提交 ID 的组合计数）。
        """
        case_ids = [case.case_id for case in self.cases]
        tasks = [(case.task_id, case.task_version) for case in self.cases]
        campaigns = [case.campaign_plan_fingerprint for case in self.cases]
        if len(case_ids) != len(set(case_ids)):
            raise ValueError("Suite Case ID必须唯一")
        if len(tasks) != len(set(tasks)):
            raise ValueError("Suite任务ID与版本必须唯一")
        if len(campaigns) != len(set(campaigns)):
            raise ValueError("Suite Campaign计划必须唯一")
        if set(case.task_kind for case in self.cases) != set(EVAL_TASK_KINDS):
            raise ValueError("Suite必须覆盖Bug Fix、Feature、Refactor、Test和Review")
        repositories = {
            (case.repository.origin, case.repository.source_revision) for case in self.cases
        }
        if len(repositories) < 2:
            raise ValueError("Suite必须覆盖至少两个固定仓库Revision")
        return self

    @property
    def fingerprint(self) -> str:
        """计划指纹：整个计划按 JSON 模式导出后键排序、无空白编码的 SHA-256，64 位小写十六进制。"""
        return content_digest(self)


# 一个 Trial 的 Transcript 证据（Schema 为`spec/coding-eval-transcript-evidence-v1.schema.json`），
# 由`suite.build_transcript_evidence`从终态 Turn 计算，内嵌在 Case 报告里。只保存结构计数与摘要，
# 不复制 Prompt、回答、参数、输出或路径。决定人为`harnessix-eval-runner`的审批算自动决定，
# 未决定或由其他人决定的审批算人工干预。
class CodingEvalTranscriptEvidence(SuiteContract):
    """从持久Turn重算的脱敏Transcript结构和人工干预证据。"""

    # Transcript 证据合同版本，固定为`harnessix.coding-eval-transcript-evidence/v1`。
    spec_version: Literal["harnessix.coding-eval-transcript-evidence/v1"] = (
        "harnessix.coding-eval-transcript-evidence/v1"
    )
    # Trial 的 Run ID。
    run_id: UUID
    # Run 里唯一的 Turn ID。
    turn_id: UUID
    # Turn 的终态，取值限于 Agent Event v18 冻结的 Turn 状态集合。
    turn_status: TurnStatusV18
    # 整个 Turn 按 JSON 模式导出后键排序、无空白编码的 SHA-256。
    transcript_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 状态为`completed`的 Item 数。
    completed_items: int = Field(ge=0)
    # Turn 发起的模型步数。
    model_steps: int = Field(ge=0)
    # 需要记账的模型请求次数：各模型步骤的尝试加上 Compaction 摘要请求的尝试。
    model_attempts: int = Field(ge=0)
    # Turn 累计的输入 Token 数，是 Provider 报告的 Token 数（含 Compaction 摘要请求）。
    input_tokens: int = Field(ge=0)
    # Turn 累计的输出 Token 数，是 Provider 报告的 Token 数（含 Compaction 摘要请求）。
    output_tokens: int = Field(ge=0)
    # 审批请求 Item 数（通用、补丁、补丁批次、Process 与 Trusted Action 五类），不论 Item 状态。
    approval_requests: int = Field(ge=0)
    # 决定人属于自动审批者集合的审批决定数。
    automated_approval_decisions: int = Field(ge=0)
    # 未决定或由自动审批者以外的人决定的审批请求数。
    human_approval_interventions: int = Field(ge=0)
    # 向用户提问的 Item 数。
    question_requests: int = Field(ge=0)
    # 用户回答问题的 Item 数，不超过`question_requests`。
    question_answers: int = Field(ge=0)
    # 追加的用户消息数：已完成的用户消息数减 1（第一条是任务 Prompt），不小于 0。
    steering_messages: int = Field(ge=0)
    # 进入人工处置状态（`manual_intervention`）的工具调用数，按调用 ID 去重。
    manual_recovery_results: int = Field(ge=0)

    @model_validator(mode="after")
    def intervention_counts_are_possible(self) -> Self:
        """校验审批决定数不超过审批请求数，问题回答数不超过问题请求数。

        前者不满足时报“审批决定数量超过审批请求”，后者不满足时报“问题回答数量超过问题请求”。
        """
        if (
            self.automated_approval_decisions + self.human_approval_interventions
            > self.approval_requests
        ):
            raise ValueError("审批决定数量超过审批请求")
        if self.question_answers > self.question_requests:
            raise ValueError("问题回答数量超过问题请求")
        return self

    @property
    def human_intervention_count(self) -> int:
        """人工干预的总次数：人工审批、提问、追加消息与人工处置结果之和；

        大于 0 的 Trial 计为有人工干预。
        """
        return (
            self.human_approval_interventions
            + self.question_requests
            + self.steering_messages
            + self.manual_recovery_results
        )


# 一个 Trial 的测试证据，内嵌在 Case 报告的`tests`字段，按 Campaign 计划的 Run ID 顺序排列。
# `run_id`：Trial 的 Run ID。`outcome`：测试结论，取值见`EvalTestOutcome`。
# `total_checks`：任务的行为检查与回归检查总数，0 到 64；`not_applicable`时必须为 0。
# `passed_checks`：最终观测里属于这些检查且通过的个数，0 到 64，不超过`total_checks`；
# 结论为`passed`当且仅当它等于`total_checks`。
class CodingEvalTrialTestEvidence(SuiteContract):
    run_id: UUID
    outcome: EvalTestOutcome
    total_checks: int = Field(ge=0, le=64)
    passed_checks: int = Field(ge=0, le=64)

    @model_validator(mode="after")
    def outcome_matches_checks(self) -> Self:
        """校验测试结论与检查计数一致。

        `not_applicable`携带非零计数时报“不适用测试不能携带检查计数”；其他结论的`total_checks`为 0
        或`passed_checks`超过它时报“测试结论缺少有效检查计数”；结论为`passed`与“通过数等于总数”不一致时
        报“测试结论与检查计数不一致”。
        """
        if self.outcome == "not_applicable":
            if self.total_checks or self.passed_checks:
                raise ValueError("不适用测试不能携带检查计数")
        elif self.total_checks == 0 or self.passed_checks > self.total_checks:
            raise ValueError("测试结论缺少有效检查计数")
        elif (self.outcome == "passed") != (self.passed_checks == self.total_checks):
            raise ValueError("测试结论与检查计数不一致")
        return self


# 一个 Case 的报告：Campaign 报告加上每个 Trial 的 Transcript 证据与测试证据。由 Suite 执行器以
# 0600 权限写在 Case 目录的`case-report.json`（读取上限 2 MiB），并内嵌在 Suite 报告里。
class CodingEvalSuiteCaseReport(SuiteContract):
    # Case ID，格式同`CodingEvalSuiteCasePlan.case_id`。
    case_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    # 该 Case 的 Campaign 报告。
    campaign: CodingEvalCampaignReport
    # Campaign 报告按 JSON 模式导出后键排序、无空白编码的 SHA-256。
    campaign_report_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 每个 Trial 的 Transcript 证据，2 到 20 个，顺序与 Campaign 计划的 Run ID 相同。
    transcripts: tuple[CodingEvalTranscriptEvidence, ...] = Field(min_length=2, max_length=20)
    # 每个 Trial 的测试证据，2 到 20 个，顺序与 Campaign 计划的 Run ID 相同。
    tests: tuple[CodingEvalTrialTestEvidence, ...] = Field(min_length=2, max_length=20)

    @model_validator(mode="after")
    def evidence_matches_campaign(self) -> Self:
        """校验 Case 报告的各部分属于同一个 Campaign。

        Campaign 报告指纹不符时报“Suite Campaign报告指纹不匹配”；Transcript 或测试证据的 Run ID 顺序
        与 Campaign 计划不同时分别报“Suite Transcript证据顺序与Campaign不一致”
        “Suite测试证据顺序与Campaign不一致”；任一 Trial 的 Turn ID、Turn 状态、模型请求次数、
        输入或输出 Token 数与 Transcript 证据不同时报“Suite Transcript证据与Campaign试验不一致”。
        """
        run_ids = self.campaign.plan.run_ids
        if self.campaign_report_fingerprint != content_digest(self.campaign):
            raise ValueError("Suite Campaign报告指纹不匹配")
        if tuple(item.run_id for item in self.transcripts) != run_ids:
            raise ValueError("Suite Transcript证据顺序与Campaign不一致")
        if tuple(item.run_id for item in self.tests) != run_ids:
            raise ValueError("Suite测试证据顺序与Campaign不一致")
        for trial, transcript in zip(self.campaign.trials, self.transcripts, strict=True):
            if (
                trial.turn_id != transcript.turn_id
                or trial.turn_status != transcript.turn_status
                or trial.model_attempts != transcript.model_attempts
                or trial.input_tokens != transcript.input_tokens
                or trial.output_tokens != transcript.output_tokens
            ):
                raise ValueError("Suite Transcript证据与Campaign试验不一致")
        return self


# Suite 汇总，内嵌在 Suite 报告里；读取 Suite 报告时由全部 Case 报告重新计算并要求完全相等。
class CodingEvalSuiteSummary(SuiteContract):
    # Case 数，5 到 50。
    scheduled_cases: int = Field(ge=5, le=50)
    # 不同仓库版本（来源地址与提交 ID 的组合）的个数，2 到 50。
    repositories: int = Field(ge=2, le=50)
    # Trial 总数，10 到 1000。
    scheduled_trials: int = Field(ge=10, le=1000)
    # 主分类为`passed`的 Trial 数。
    passed_trials: int = Field(ge=0)
    # 测试结论不是`not_applicable`的 Trial 数，至少为 1。
    tests_applicable_trials: int = Field(ge=1)
    # 其中测试结论为`passed`的 Trial 数。
    tests_passed_trials: int = Field(ge=0)
    # 有人工干预（`human_intervention_count`大于 0）的 Trial 数。
    human_intervention_trials: int = Field(ge=0)
    # 任务成功率：`passed_trials / scheduled_trials`。
    task_success_rate: CodingEvalRate
    # 测试通过率：`tests_passed_trials / tests_applicable_trials`。
    test_pass_rate: CodingEvalRate
    # 人工干预率：`human_intervention_trials / scheduled_trials`。
    human_intervention_rate: CodingEvalRate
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
    # 成本完整性：全部 Trial 成本完整为`complete`；部分已知为`partial`；全部未知为`unknown`。
    cost_completeness: CostCompleteness
    # 已知金额的币种；`unknown`时为`None`，其余情况必须有值。
    known_cost_currency: Currency | None = None
    # 全部 Trial 已知金额之和，十进制金额字符串；`unknown`时为`None`，其余情况必须有值。
    known_cost_amount: Amount | None = None
    # 成本不完整的 Trial 的 Run ID，不重复，最多 1000 个；`complete`时为空，
    # `unknown`时覆盖全部 Trial，
    # `partial`时非空。
    incomplete_cost_run_ids: tuple[UUID, ...] = Field(max_length=1000)

    @model_validator(mode="after")
    def totals_are_consistent(self) -> Self:
        """校验汇总计数、比率与成本字段互相一致。

        依次检查：成本不完整的 Run ID 不重复（“Suite成本不完整Run ID必须唯一”）且个数不超过 Trial 数
        （“Suite成本不完整Run数量超过计划试验数”）；通过数、测试计数与人工干预数不超过对应总数
        （“Suite汇总计数超过计划试验数”）；三个比率等于按计数重算的值（“Suite汇总比率与计数不一致”）；
        `unknown`不带金额且覆盖全部 Trial，`complete`不带不完整 Run 且带金额，
        `partial`带金额且带不完整 Run，不满足时分别报对应消息。
        """
        if len(self.incomplete_cost_run_ids) != len(set(self.incomplete_cost_run_ids)):
            raise ValueError("Suite成本不完整Run ID必须唯一")
        if len(self.incomplete_cost_run_ids) > self.scheduled_trials:
            raise ValueError("Suite成本不完整Run数量超过计划试验数")
        if not (
            self.passed_trials <= self.scheduled_trials
            and self.tests_passed_trials <= self.tests_applicable_trials <= self.scheduled_trials
            and self.human_intervention_trials <= self.scheduled_trials
        ):
            raise ValueError("Suite汇总计数超过计划试验数")
        expected_rates = (
            eval_rate(self.passed_trials, self.scheduled_trials),
            eval_rate(self.tests_passed_trials, self.tests_applicable_trials),
            eval_rate(self.human_intervention_trials, self.scheduled_trials),
        )
        if (
            self.task_success_rate,
            self.test_pass_rate,
            self.human_intervention_rate,
        ) != expected_rates:
            raise ValueError("Suite汇总比率与计数不一致")
        has_cost = self.known_cost_currency is not None or self.known_cost_amount is not None
        if self.cost_completeness == "unknown":
            if has_cost or len(self.incomplete_cost_run_ids) != self.scheduled_trials:
                raise ValueError("未知成本不能携带金额且必须覆盖全部试验")
        elif self.cost_completeness == "complete":
            if self.incomplete_cost_run_ids:
                raise ValueError("完整成本不能携带不完整Run")
            if self.known_cost_currency is None or self.known_cost_amount is None:
                raise ValueError("完整成本必须携带已知金额")
        elif self.known_cost_currency is None or self.known_cost_amount is None:
            raise ValueError("完整或部分成本必须携带已知金额")
        elif not self.incomplete_cost_run_ids:
            raise ValueError("部分成本必须携带不完整Run")
        return self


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


@dataclass(frozen=True, slots=True)
class _SuiteCostSummary:
    """Suite 成本汇总的中间结果，只在本模块内部使用。

    Attributes:
        completeness: 成本完整性，取值见`CostCompleteness`。
        currency: 已知金额的币种；没有任何已知金额时为`None`。
        amount: 已知金额之和，十进制金额字符串；没有任何已知金额时为`None`。
        incomplete_run_ids: 成本不完整的 Trial 的 Run ID，按 Trial 顺序排列。
    """

    completeness: CostCompleteness
    currency: Currency | None
    amount: Amount | None
    incomplete_run_ids: tuple[UUID, ...]


def _summarize_suite_costs(
    trials: tuple[CodingEvalCampaignTrial, ...],
) -> _SuiteCostSummary:
    """汇总全部 Trial 的已知成本与完整性。

    流程：
    1. 逐个 Trial 收集已知金额与币种，二者必须同时有或同时没有；
    2. 已知金额必须使用同一币种；
    3. 成本不是`complete`的 Trial 记为不完整；没有不完整 Trial 为`complete`，有不完整 Trial 但存在
       已知金额为`partial`，否则为`unknown`；
    4. 已知金额换算为 10^-18 货币单位的整数后求和，再格式化为十进制金额字符串。

    Args:
        trials: 全部 Case 的全部 Trial，按 Suite 计划顺序排列。

    Returns:
        成本汇总。

    Raises:
        ValueError: 某个 Trial 只有金额或只有币种时报“Suite已知成本缺少金额或币种”；已知金额的币种
            不止一种时报“Suite已知成本必须使用同一币种”。
    """
    known_amounts: list[Amount] = []
    known_currencies: list[Currency] = []
    for trial in trials:
        amount = trial.known_cost_amount
        currency = trial.known_cost_currency
        if (amount is None) != (currency is None):
            raise ValueError("Suite已知成本缺少金额或币种")
        if amount is not None and currency is not None:
            known_amounts.append(amount)
            known_currencies.append(currency)
    currencies = set(known_currencies)
    if len(currencies) > 1:
        raise ValueError("Suite已知成本必须使用同一币种")
    incomplete = tuple(trial.run_id for trial in trials if trial.cost_completeness != "complete")
    completeness: CostCompleteness = (
        "complete" if not incomplete else "partial" if known_amounts else "unknown"
    )
    amount = (
        format_amount(sum((amount_units(value) for value in known_amounts), start=0))
        if known_amounts
        else None
    )
    return _SuiteCostSummary(
        completeness=completeness,
        currency=next(iter(currencies)) if known_amounts else None,
        amount=amount,
        incomplete_run_ids=incomplete,
    )


def _summarize_suite_tests(
    tests: tuple[CodingEvalTrialTestEvidence, ...],
) -> tuple[int, int]:
    """统计适用测试的 Trial 数与其中测试通过的 Trial 数。

    Args:
        tests: 全部 Case 的测试证据。

    Returns:
        二元组（结论不是`not_applicable`的个数，其中结论为`passed`的个数）。

    Raises:
        ValueError: 没有任何适用测试的 Trial 时抛出，消息为“Suite至少需要一个适用的测试试验”。
    """
    applicable = tuple(test for test in tests if test.outcome != "not_applicable")
    if not applicable:
        raise ValueError("Suite至少需要一个适用的测试试验")
    return len(applicable), sum(test.outcome == "passed" for test in applicable)


def summarize_suite_cases(
    plan: CodingEvalSuitePlan,
    cases: tuple[CodingEvalSuiteCaseReport, ...],
) -> CodingEvalSuiteSummary:
    """由计划与全部 Case 报告计算 Suite 汇总。

    汇总 Trial 的主分类、测试结论、人工干预、模型请求次数、Token、耗时与成本；三个比率按计数计算，
    耗时的 P50 与 P95 用最近秩法。

    Args:
        plan: Suite 计划，用来统计仓库版本数。
        cases: 按计划顺序排列的全部 Case 报告，不能为空。

    Returns:
        Suite 汇总。

    Raises:
        ValueError: 成本或测试证据无法汇总时抛出，消息见`_summarize_suite_costs`与
            `_summarize_suite_tests`；`cases`为空时由`min`抛出。
        pydantic.ValidationError: 汇总不满足合同时抛出，例如 Case 数少于 5。
    """
    trials = tuple(trial for case in cases for trial in case.campaign.trials)
    tests = tuple(test for case in cases for test in case.tests)
    transcripts = tuple(item for case in cases for item in case.transcripts)
    elapsed = tuple(trial.elapsed_seconds for trial in trials)
    costs = _summarize_suite_costs(trials)
    applicable_tests, passed_tests = _summarize_suite_tests(tests)
    passed_trials = sum(trial.classification == "passed" for trial in trials)
    human = sum(1 for item in transcripts if item.human_intervention_count > 0)
    repositories = {
        (case.repository.origin, case.repository.source_revision) for case in plan.cases
    }
    return CodingEvalSuiteSummary(
        scheduled_cases=len(cases),
        repositories=len(repositories),
        scheduled_trials=len(trials),
        passed_trials=passed_trials,
        tests_applicable_trials=applicable_tests,
        tests_passed_trials=passed_tests,
        human_intervention_trials=human,
        task_success_rate=eval_rate(passed_trials, len(trials)),
        test_pass_rate=eval_rate(passed_tests, applicable_tests),
        human_intervention_rate=eval_rate(human, len(trials)),
        model_attempts=sum(trial.model_attempts for trial in trials),
        input_tokens=sum(trial.input_tokens for trial in trials),
        output_tokens=sum(trial.output_tokens for trial in trials),
        elapsed_min_seconds=min(elapsed),
        elapsed_p50_seconds=_nearest_rank(elapsed, 50, 100),
        elapsed_p95_seconds=_nearest_rank(elapsed, 95, 100),
        elapsed_max_seconds=max(elapsed),
        cost_completeness=costs.completeness,
        known_cost_currency=costs.currency,
        known_cost_amount=costs.amount,
        incomplete_cost_run_ids=costs.incomplete_run_ids,
    )


# Suite 报告（Schema 为`spec/coding-eval-suite-report-v1.schema.json`），全部 Case 完成后由 Suite
# 执行器以 0600 权限写在运行根目录的`suite-report.json`（读取上限 8 MiB）。读取时按内嵌的计划与
# Case 报告重新计算汇总，不一致即拒绝。
class CodingEvalSuiteReport(SuiteContract):
    # Suite 报告合同版本，固定为`harnessix.coding-eval-suite-report/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-report/v1"] = (
        "harnessix.coding-eval-suite-report/v1"
    )
    # 内嵌的 Suite 计划。
    plan: CodingEvalSuitePlan
    # 计划指纹，必须等于`plan.fingerprint`。
    plan_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 全部 Case 报告，5 到 50 个，顺序与计划的 Case 相同。
    cases: tuple[CodingEvalSuiteCaseReport, ...] = Field(min_length=5, max_length=50)
    # Suite 汇总，必须等于由`cases`重算的结果。
    summary: CodingEvalSuiteSummary
    # 完成时间，带时区，等于各 Campaign 报告完成时间的最大值。
    completed_at: AwareDatetime

    @model_validator(mode="after")
    def report_is_recomputable(self) -> Self:
        """校验报告可以从内嵌证据完整重算。

        计划指纹不符时报“Suite计划指纹不匹配”；Case 顺序与计划不同时报“Suite Case报告顺序与计划不一
        致”；任一 Case 的 Campaign 计划指纹、任务身份、环境与计划不符，或 Campaign 计划创建时间晚于
        Suite 计划时报“Suite Case与任务、环境或Campaign计划不一致”；汇总不等于重算结果时报“Suite汇总
        与Case证据不一致”；完成时间不等于各 Campaign 完成时间的最大值时报“Suite完成时间与Campaign证
        据不一致”。
        """
        if self.plan_fingerprint != self.plan.fingerprint:
            raise ValueError("Suite计划指纹不匹配")
        if tuple(case.case_id for case in self.cases) != tuple(
            case.case_id for case in self.plan.cases
        ):
            raise ValueError("Suite Case报告顺序与计划不一致")
        for expected, actual in zip(self.plan.cases, self.cases, strict=True):
            campaign = actual.campaign.plan
            if (
                expected.campaign_plan_fingerprint != campaign.fingerprint
                or expected.task_id != campaign.task_id
                or expected.task_version != campaign.task_version
                or expected.task_fingerprint != campaign.task_fingerprint
                or campaign.environment != self.plan.environment
                or campaign.created_at > self.plan.created_at
            ):
                raise ValueError("Suite Case与任务、环境或Campaign计划不一致")
        expected_summary = summarize_suite_cases(self.plan, self.cases)
        if self.summary != expected_summary:
            raise ValueError("Suite汇总与Case证据不一致")
        if self.completed_at != max(case.campaign.completed_at for case in self.cases):
            raise ValueError("Suite完成时间与Campaign证据不一致")
        return self
