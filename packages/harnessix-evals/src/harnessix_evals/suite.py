"""从单任务Campaign与持久Turn构建多仓库Eval Suite报告。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ActionStatus
from harnessix.thread.models import (
    TERMINAL_TURNS,
    ApprovalRequestContent,
    ItemStatus,
    PatchApprovalRequestContent,
    PatchBatchApprovalRequestContent,
    ProcessActionStateContent,
    ProcessApprovalRequestContent,
    QuestionAnswerContent,
    QuestionRequestContent,
    TextContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatusV18,
)
from harnessix_evals.campaign import (
    CompletedCodingEvalTrial,
    build_coding_eval_campaign_report,
)
from harnessix_evals.campaign_contracts import CodingEvalCampaignPlan
from harnessix_evals.contracts import CodingEvalTask
from harnessix_evals.pricing import content_digest
from harnessix_evals.suite_contracts import (
    CodingEvalSuiteCasePlan,
    CodingEvalSuiteCaseReport,
    CodingEvalSuitePlan,
    CodingEvalSuiteReport,
    CodingEvalTranscriptEvidence,
    CodingEvalTrialTestEvidence,
    summarize_suite_cases,
)

# 视为自动审批的决定人：Task Pack Trial 的固定审批策略以`harnessix-eval-runner`的身份回复审批，
# 其他决定人（或尚未决定）都计为人工干预。
_AUTOMATED_APPROVAL_ACTORS = frozenset({"harnessix-eval-runner"})


@dataclass(frozen=True, slots=True)
class CompletedCodingEvalSuiteCase:
    """一个Suite Case的固定任务、Campaign计划和完整试验证据。

    由 Case 执行器在全部 Trial 完成后创建，交给`build_coding_eval_suite_case_report`投影为可持久化的
    Case 报告；实例不可变，`trials`里含完整 Turn，不直接持久化。

    Attributes:
        case_id: Case ID，必须等于 Suite 计划里对应 Case 的 ID。
        task: Case 的任务定义。
        campaign_plan: Case 的 Campaign 计划。
        trials: 按 Campaign 计划 Run ID 顺序排列的全部已完成 Trial。
    """

    case_id: str
    task: CodingEvalTask
    campaign_plan: CodingEvalCampaignPlan
    trials: tuple[CompletedCodingEvalTrial, ...]


def build_transcript_evidence(
    run_id: UUID,
    turn: Turn,
    *,
    automated_approval_actors: frozenset[str] = _AUTOMATED_APPROVAL_ACTORS,
) -> CodingEvalTranscriptEvidence:
    """从终态 Turn 计算一个 Trial 的 Transcript 证据。

    只发布结构计数和摘要，不复制Prompt、回答、参数、输出或路径。

    计数规则：五类审批请求都计入`approval_requests`，决定人属于`automated_approval_actors`的计为
    自动决定，未决定或由其他人决定的计为人工干预；提问与回答分别计数；已完成的用户消息减去第一条
    （任务 Prompt）计为追加消息；Trusted Action 或 Process 结果、Process Action 状态进入
    `manual_intervention`的调用按调用 ID 去重计为人工处置。

    Args:
        run_id: Trial 的 Run ID。
        turn: Run 里唯一的 Turn，必须已处于终态。
        automated_approval_actors: 视为自动审批的决定人集合，默认只有`harnessix-eval-runner`。

    Returns:
        Transcript 证据；`transcript_sha256`是整个 Turn 的规范 JSON SHA-256，Token 数是 Provider
        报告的 Token 数。

    Raises:
        KernelError: Turn 不是终态，或终态不在 Agent Event v18 冻结的状态集合里时抛出，错误码
            `eval_transcript_status_invalid`。
    """

    # 1. 只接受终态 Turn，且状态必须在 Agent Event v18 冻结的状态集合里。
    if turn.status not in TERMINAL_TURNS:
        raise KernelError("eval_transcript_status_invalid", "Eval Transcript不是冻结终态")
    try:
        status = TurnStatusV18(turn.status.value)
    except ValueError:
        raise KernelError("eval_transcript_status_invalid", "Eval Transcript不是冻结终态") from None
    # 2. 逐个 Item 计数；`manual_calls`按调用 ID 去重，同一调用的多个人工处置记录只计一次。
    approval_requests = 0
    automated_decisions = 0
    human_approvals = 0
    question_requests = 0
    question_answers = 0
    user_messages = 0
    manual_calls: set[UUID] = set()
    approval_types = (
        ApprovalRequestContent,
        PatchApprovalRequestContent,
        PatchBatchApprovalRequestContent,
        ProcessApprovalRequestContent,
        TrustedActionApprovalRequestContent,
    )
    for item in turn.items:
        content = item.content
        if isinstance(content, approval_types):
            approval_requests += 1
            if content.decision is None:
                human_approvals += 1
            elif content.decision.actor in automated_approval_actors:
                automated_decisions += 1
            else:
                human_approvals += 1
        elif isinstance(content, QuestionRequestContent):
            question_requests += 1
        elif isinstance(content, QuestionAnswerContent):
            question_answers += 1
        elif (
            item.status is ItemStatus.COMPLETED
            and isinstance(content, TextContent)
            and content.kind == "user_message"
        ):
            user_messages += 1
        elif isinstance(content, ToolResultContent):
            if (
                content.trusted_action is not None
                and content.trusted_action.state == "manual_intervention"
            ) or (
                content.process is not None
                and content.process.status is ActionStatus.MANUAL_INTERVENTION
            ):
                manual_calls.add(content.call_id)
        elif (
            isinstance(content, ProcessActionStateContent)
            and content.effect.status is ActionStatus.MANUAL_INTERVENTION
        ):
            manual_calls.add(content.call_id)
    # 3. 组装证据：追加消息数不含第一条用户消息（任务 Prompt）。
    return CodingEvalTranscriptEvidence(
        run_id=run_id,
        turn_id=turn.turn_id,
        turn_status=status,
        transcript_sha256=content_digest(turn),
        completed_items=sum(item.status is ItemStatus.COMPLETED for item in turn.items),
        model_steps=turn.model_steps,
        model_attempts=len(turn.accounted_attempts),
        input_tokens=turn.usage.input_tokens,
        output_tokens=turn.usage.output_tokens,
        approval_requests=approval_requests,
        automated_approval_decisions=automated_decisions,
        human_approval_interventions=human_approvals,
        question_requests=question_requests,
        question_answers=question_answers,
        steering_messages=max(0, user_messages - 1),
        manual_recovery_results=len(manual_calls),
    )


def build_coding_eval_suite_case_report(
    expected: CodingEvalSuiteCasePlan,
    completed: CompletedCodingEvalSuiteCase,
) -> CodingEvalSuiteCaseReport:
    """把单个Case的完整内部证据投影为可持久化脱敏报告。

    流程：
    1. Case ID、任务身份与仓库、Campaign 计划指纹必须与 Suite 计划一致，Campaign 计划的任务身份
       必须与任务一致；
    2. 构造 Campaign 报告；
    3. 为每个 Trial 计算 Transcript 证据；
    4. 为每个 Trial 计算测试证据；
    5. 组装 Case 报告。

    Args:
        expected: Suite 计划里对应位置的 Case 计划。
        completed: Case 执行器给出的完整 Case 证据。

    Returns:
        Case 报告，可写入`case-report.json`。

    Raises:
        KernelError: 第 1 步不一致时错误码为`eval_suite_case_mismatch`；Campaign 汇总与 Transcript
            证据的错误码
            见`campaign.build_coding_eval_campaign_report`与`build_transcript_evidence`。
        pydantic.ValidationError: 测试证据或 Case 报告不满足合同时抛出。
    """

    task = completed.task
    campaign_plan = completed.campaign_plan
    # 1. Case 的任务与 Campaign 计划必须与 Suite 计划冻结的身份一致。
    if (
        completed.case_id != expected.case_id
        or task.task_id != expected.task_id
        or task.task_version != expected.task_version
        or task.fingerprint != expected.task_fingerprint
        or task.repository != expected.repository
        or campaign_plan.fingerprint != expected.campaign_plan_fingerprint
        or campaign_plan.task_id != task.task_id
        or campaign_plan.task_version != task.task_version
        or campaign_plan.task_fingerprint != task.fingerprint
    ):
        raise KernelError("eval_suite_case_mismatch", "Suite Case任务或Campaign身份不匹配")
    # 2. 汇总 Campaign 报告（内部逐个核对 Trial 的运行状态、报告、Turn 与成本）。
    campaign = build_coding_eval_campaign_report(campaign_plan, completed.trials)
    # 3. 每个 Trial 的 Transcript 证据。
    transcripts = tuple(
        build_transcript_evidence(trial.state.run_id, trial.turn) for trial in completed.trials
    )
    # 4. 每个 Trial 的测试证据：最终观测恰为任务的行为与回归检查且全部通过时为`passed`，
    # 否则为`failed`。
    expected_checks = tuple(sorted((*task.behavior_checks, *task.regression_checks)))
    tests = tuple(
        CodingEvalTrialTestEvidence(
            run_id=trial.state.run_id,
            outcome=(
                "passed"
                if tuple(item.check_id for item in trial.report.final_observations)
                == expected_checks
                and all(item.passed for item in trial.report.final_observations)
                else "failed"
            ),
            total_checks=len(expected_checks),
            passed_checks=sum(
                item.passed
                for item in trial.report.final_observations
                if item.check_id in expected_checks
            ),
        )
        for trial in completed.trials
    )
    # 5. 组装 Case 报告，Campaign 报告指纹在这里计算并在构造时复核。
    return CodingEvalSuiteCaseReport(
        case_id=expected.case_id,
        campaign=campaign,
        campaign_report_fingerprint=content_digest(campaign),
        transcripts=transcripts,
        tests=tests,
    )


def build_coding_eval_suite_report_from_cases(
    plan: CodingEvalSuitePlan,
    cases: tuple[CodingEvalSuiteCaseReport, ...],
) -> CodingEvalSuiteReport:
    """从按计划持久化的完整Case报告重建Suite报告。

    Suite 执行器在全部 Case 完成后用它发布报告，重开时也用它从`case-report.json`重建报告并与已发布
    的报告比较。

    Args:
        plan: Suite 计划；先导出为 JSON 再按严格模式重新解析，绕过校验构造的计划在这里被拒绝。
        cases: 按计划顺序排列的全部 Case 报告，个数必须等于计划的 Case 数。

    Returns:
        Suite 报告，完成时间取各 Campaign 报告完成时间的最大值。

    Raises:
        KernelError: 计划无效时为`eval_suite_plan_invalid`；Case 报告数与计划不等时为
            `eval_suite_incomplete`；汇总失败或报告不满足合同时为`eval_suite_evidence_invalid`。
    """

    try:
        plan = CodingEvalSuitePlan.model_validate_json(plan.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_suite_plan_invalid", "Eval Suite计划无效") from None
    if len(cases) != len(plan.cases):
        raise KernelError("eval_suite_incomplete", "Eval Suite尚未具备全部Case证据")
    try:
        return CodingEvalSuiteReport(
            plan=plan,
            plan_fingerprint=plan.fingerprint,
            cases=cases,
            summary=summarize_suite_cases(plan, cases),
            completed_at=max(case.campaign.completed_at for case in cases),
        )
    except ValueError:
        raise KernelError("eval_suite_evidence_invalid", "Eval Suite证据无法一致聚合") from None


def build_coding_eval_suite_report(
    plan: CodingEvalSuitePlan,
    completed: tuple[CompletedCodingEvalSuiteCase, ...],
) -> CodingEvalSuiteReport:
    """由全部 Case 的完整内部证据构造 Suite 报告。

    完整证据才发布Suite；缺项、越序、跨任务或跨环境均失败关闭。先把每个 Case 投影为 Case 报告，
    再交给`build_coding_eval_suite_report_from_cases`。

    Args:
        plan: Suite 计划，会被严格重新解析。
        completed: 按计划顺序排列的全部 Case 证据，个数必须等于计划的 Case 数。

    Returns:
        Suite 报告。

    Raises:
        KernelError: 计划无效时为`eval_suite_plan_invalid`；Case 数与计划不等时为
            `eval_suite_incomplete`；其余错误码见`build_coding_eval_suite_case_report`与
            `build_coding_eval_suite_report_from_cases`。
    """

    try:
        plan = CodingEvalSuitePlan.model_validate_json(plan.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_suite_plan_invalid", "Eval Suite计划无效") from None
    if len(completed) != len(plan.cases):
        raise KernelError("eval_suite_incomplete", "Eval Suite尚未具备全部Case证据")
    cases = tuple(
        build_coding_eval_suite_case_report(expected, actual)
        for expected, actual in zip(plan.cases, completed, strict=True)
    )
    return build_coding_eval_suite_report_from_cases(plan, cases)
