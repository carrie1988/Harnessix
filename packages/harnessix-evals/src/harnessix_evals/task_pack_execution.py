"""Task Pack Case到现有Campaign和Suite端口的可恢复适配器。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from harnessix.domain.cancellation import CancelToken
from harnessix.domain.digests import digest
from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.observability import Observability
from harnessix.secrets.publication import SecretPublicationScope
from harnessix_evals.campaign import CompletedCodingEvalTrial, build_coding_eval_campaign_report
from harnessix_evals.campaign_contracts import CodingEvalCampaignPlan
from harnessix_evals.campaign_execution_contracts import (
    CampaignStopReason,
    CodingEvalCampaignExecutionState,
)
from harnessix_evals.costs import bind_price, build_cost_report
from harnessix_evals.execution_fs import (
    ensure_private_directory,
    exclusive_execution_lock,
    path_present,
)
from harnessix_evals.pricing import amount_units, format_amount
from harnessix_evals.report import (
    eval_campaign_report_sha256,
    read_eval_campaign_execution_state,
    read_eval_campaign_plan,
    read_eval_campaign_report,
    write_eval_campaign_execution_state,
    write_eval_campaign_plan,
    write_eval_campaign_report,
)
from harnessix_evals.suite import CompletedCodingEvalSuiteCase, build_coding_eval_suite_case_report
from harnessix_evals.suite_contracts import CodingEvalSuiteCasePlan
from harnessix_evals.suite_execution_contracts import CodingEvalSuiteCaseRunResult
from harnessix_evals.task_pack import LoadedCodingEvalTaskPack
from harnessix_evals.task_pack_contracts import CodingEvalTaskPackCase
from harnessix_evals.task_pack_publication import TaskPackHistoryReadControl
from harnessix_evals.task_pack_trial import (
    Fault,
    TaskPackProviderFactory,
    _load_completed_run,
    run_task_pack_coding_eval,
)

# Case 目录下的 Campaign 计划文件名。
_PLAN_FILE = "campaign-plan.json"
# Case 目录下的 Campaign 进度账本文件名。
_STATE_FILE = "campaign-state.json"
# Case 目录下的 Campaign 报告文件名，全部 Trial 完成后发布。
_REPORT_FILE = "campaign-report.json"
# Case 目录下存放各 Run 目录的子目录名，Run 目录名是 Run ID。
_RUNS_DIRECTORY = "runs"
# Run 目录里的运行状态文件名；与报告文件同时存在才算该 Trial 已完成。
_RUN_STATE_FILE = "run-state.json"
# Run 目录里的单次报告文件名。
_RUN_REPORT_FILE = "report.json"
# Case 目录下的单写者锁文件名。
_LOCK_FILE = ".task-pack-case.lock"


def _fault(_: str) -> None:
    """默认的故障注入回调，不做任何事。

    Args:
        _: 注入点名称，被忽略。
    """
    return None


def _execution_fingerprint(
    loaded: LoadedCodingEvalTaskPack,
    case: CodingEvalTaskPackCase,
    campaign: CodingEvalCampaignPlan,
    provider_binding_sha256: str | None,
) -> str:
    """计算 Case 执行的恢复身份。

    Args:
        loaded: 已加载的 Pack，提供 Pack 身份、摘要与 Profile。
        case: 当前 Case。
        campaign: 当前 Case 的 Campaign 计划。
        provider_binding_sha256: 调用方可选提供的 Provider 配置摘要；为`None`时不进入绑定对象。

    Returns:
        由版本`harnessix.task-pack-case-execution-binding/v1`、Pack ID、版本与摘要、Case ID、
        任务指纹、Profile 摘要、Campaign 计划指纹（以及提供时的 Provider 绑定摘要）
        组成的对象的规范 JSON SHA-256。

    Raises:
        KeyError: Case 引用的 Profile 不在 Pack 里时抛出，消息为“Task Pack Profile不存在”。
    """
    profile = loaded.manifest.profile(case.profile_id)
    binding = {
        "spec_version": "harnessix.task-pack-case-execution-binding/v1",
        "pack_id": loaded.manifest.pack_id,
        "pack_version": loaded.manifest.pack_version,
        "pack_sha256": loaded.manifest.pack_sha256,
        "case_id": case.case_id,
        "task_fingerprint": case.task.fingerprint,
        "profile_sha256": profile.profile_sha256,
        "campaign_plan_fingerprint": campaign.fingerprint,
    }
    if provider_binding_sha256 is not None:
        binding["provider_binding_sha256"] = provider_binding_sha256
    return digest(binding)


def _require_case_scope(
    loaded: LoadedCodingEvalTaskPack,
    expected: CodingEvalSuiteCasePlan,
    campaign: CodingEvalCampaignPlan,
) -> CodingEvalTaskPackCase:
    """核对 Suite 的 Case 计划、Campaign 计划与 Pack 里的 Case 三者一致，并取出该 Case。

    Args:
        loaded: 已加载的 Pack。
        expected: Suite 计划里的 Case 计划。
        campaign: 该 Case 的 Campaign 计划。

    Returns:
        Pack 里 ID 等于`expected.case_id`的 Case。

    Raises:
        KernelError: Pack 里没有该 Case 时为`eval_task_pack_case_not_found`；任务类别、任务身份、
            仓库、Campaign 计划指纹或 Campaign 计划的任务身份任一不一致时
            为`eval_suite_case_mismatch`。
    """
    try:
        case = loaded.manifest.case(expected.case_id)
    except KeyError:
        raise KernelError(
            "eval_task_pack_case_not_found", "Suite引用的Task Pack Case不存在"
        ) from None
    task = case.task
    if (
        expected.task_kind != case.task_kind
        or expected.task_id != task.task_id
        or expected.task_version != task.task_version
        or expected.task_fingerprint != task.fingerprint
        or expected.repository != task.repository
        or expected.campaign_plan_fingerprint != campaign.fingerprint
        or campaign.task_id != task.task_id
        or campaign.task_version != task.task_version
        or campaign.task_fingerprint != task.fingerprint
    ):
        raise KernelError("eval_suite_case_mismatch", "Task Pack Case、Suite与Campaign身份不一致")
    return case


async def _completed_trial(
    case_root: Path,
    case: CodingEvalTaskPackCase,
    campaign: CodingEvalCampaignPlan,
    run_id: UUID,
    publication_scope: SecretPublicationScope | None = None,
    *,
    history_read: TaskPackHistoryReadControl | None = None,
) -> CompletedCodingEvalTrial:
    """重新装载一个已完成的 Trial，并用计划里的价格快照重算它的成本。

    Args:
        case_root: Case 目录。
        case: 当前 Case。
        campaign: 当前 Case 的 Campaign 计划，提供环境、价格快照与计费上下文。
        run_id: 要装载的 Run ID。
        publication_scope: 打开 Session 时使用的公开输出保护 Scope；为`None`时使用不含任何密钥的
            空 Scope。
        history_read: 只读认证阶段的取消与绝对期限；为`None`时为本次装载新建一个 120 秒的期限。

    Returns:
        Trial 的运行状态、单次报告、Turn 与重算的成本报告。

    Raises:
        KernelError: Run 状态、报告或 Session 与 Case 不一致时为`eval_run_mismatch`；成本无法从 Turn
            计价时为`eval_campaign_cost_invalid`；Session 认证失败或超时的错误码见
            `task_pack_publication`。
    """
    run = await _load_completed_run(
        case_root / _RUNS_DIRECTORY / str(run_id),
        case,
        campaign.environment,
        run_id,
        publication_scope=publication_scope,
        history_read=history_read,
    )
    try:
        bindings = tuple(
            bind_price(attempt, campaign.price, campaign.billing_context)
            for attempt in run.turn.accounted_attempts
        )
        cost = build_cost_report(run.turn, bindings)
    except ValueError:
        raise KernelError("eval_campaign_cost_invalid", "Task Pack Trial成本无法安全重算") from None
    return CompletedCodingEvalTrial(run.state, run.report, run.turn, cost)


def _known_cost(trial: CompletedCodingEvalTrial, currency: str) -> tuple[int, bool]:
    """取出一个 Trial 的已知金额与成本是否完整。

    Args:
        trial: 已重新装载的 Trial。
        currency: 价格快照的币种。

    Returns:
        二元组：已知金额换算成的整数（单位为 10^-18 个货币单位，没有已知金额时为 0），以及成本报告的
        完整性是否为`complete`。

    Raises:
        KernelError: 成本报告有多个币种，或唯一币种不等于`currency`时抛出，错误码
            `eval_campaign_cost_invalid`。
    """
    totals = trial.cost.summary.totals
    if len(totals) > 1 or (totals and totals[0].currency != currency):
        raise KernelError("eval_campaign_cost_invalid", "Task Pack Trial成本币种不一致")
    units = amount_units(totals[0].known_amount) if totals else 0
    return units, trial.cost.summary.completeness == "complete"


@dataclass(frozen=True, slots=True)
class _CaseExecution:
    """一次 Case 执行在持锁期间共用的参数，只在本模块内部使用。

    由`TaskPackCaseExecutor.__call__`在取得 Case 锁之后创建，锁释放后丢弃；实例不可变。

    Attributes:
        loaded: 已加载的 Pack。
        git_executable: Git 可执行文件的路径。
        container_engine: Container Engine 可执行文件的路径。
        provider_factory: 为每个 Trial 打开 Provider 的工厂。
        provider_binding_sha256: 可选的 Provider 配置摘要，参与执行指纹。
        observability: 交给 Agent Runtime 的可观测性端口；为`None`时 Trial 使用空实现。
        fault: 故障注入回调。
        expected: Suite 计划里的 Case 计划。
        campaign: 该 Case 的 Campaign 计划。
        root: Case 目录，权限 0700。
        case: Pack 里的 Case。
        publication_scope: 打开 Session 时使用的公开输出保护 Scope；为`None`时使用空 Scope。
    """

    loaded: LoadedCodingEvalTaskPack
    git_executable: Path
    container_engine: Path
    provider_factory: TaskPackProviderFactory
    provider_binding_sha256: str | None
    observability: Observability | None
    fault: Fault
    expected: CodingEvalSuiteCasePlan
    campaign: CodingEvalCampaignPlan
    root: Path
    case: CodingEvalTaskPackCase
    publication_scope: SecretPublicationScope | None

    @property
    def state_path(self) -> Path:
        """Campaign 进度账本`campaign-state.json`的路径。"""
        return self.root / _STATE_FILE


def _require_plan(context: _CaseExecution) -> None:
    """写入 Campaign 计划，或核对已写入的计划与本次计划相同，然后触发注入
    点`task_pack_case.after_plan`。

    Args:
        context: 本次 Case 执行的参数。

    Raises:
        KernelError: 已有计划与本次计划不相等时为`eval_campaign_plan_mismatch`；读写失败时错误码见
            `report`模块的读写函数。
    """
    path = context.root / _PLAN_FILE
    if path_present(path):
        if read_eval_campaign_plan(path) != context.campaign:
            raise KernelError("eval_campaign_plan_mismatch", "Task Pack Campaign计划漂移")
    else:
        write_eval_campaign_plan(path, context.campaign)
    context.fault("task_pack_case.after_plan")


def _load_state(context: _CaseExecution) -> CodingEvalCampaignExecutionState:
    """读取 Campaign 进度账本，不存在时新建并写盘，然后核对它属于本次执行。

    Args:
        context: 本次 Case 执行的参数。

    Returns:
        读取到的或新建的账本；新建的账本状态为`ready`，已知金额为`0`。

    Raises:
        KernelError: Campaign ID、计划指纹、执行指纹或币种不一致，或已完成 Run 不是计划顺序的前缀时
            为`eval_campaign_execution_mismatch`；读写失败时错误码见`report`模块的读写函数。
    """
    fingerprint = _execution_fingerprint(
        context.loaded,
        context.case,
        context.campaign,
        context.provider_binding_sha256,
    )
    if path_present(context.state_path):
        state = read_eval_campaign_execution_state(context.state_path)
    else:
        now = utc_now()
        state = CodingEvalCampaignExecutionState(
            campaign_id=context.campaign.campaign_id,
            plan_fingerprint=context.campaign.fingerprint,
            execution_config_fingerprint=fingerprint,
            status="ready",
            completed_run_ids=(),
            known_cost_currency=context.campaign.price.currency,
            known_cost_amount="0",
            started_at=now,
            updated_at=now,
        )
        write_eval_campaign_execution_state(context.state_path, state)
    # 账本必须属于同一计划与执行身份，且完成前缀与计划顺序一致。
    if (
        state.campaign_id != context.campaign.campaign_id
        or state.plan_fingerprint != context.campaign.fingerprint
        or state.execution_config_fingerprint != fingerprint
        or state.completed_run_ids != context.campaign.run_ids[: len(state.completed_run_ids)]
        or state.known_cost_currency != context.campaign.price.currency
    ):
        raise KernelError("eval_campaign_execution_mismatch", "Task Pack Campaign状态漂移")
    return state


async def _load_prefix(
    context: _CaseExecution,
    state: CodingEvalCampaignExecutionState,
    cancel: CancelToken,
) -> tuple[CodingEvalCampaignExecutionState, list[CompletedCodingEvalTrial], int, bool]:
    """重新装载已完成 Trial 的连续前缀，核对并补齐进度账本。

    流程：
    1. 按计划顺序检查每个 Run 目录是否同时有`run-state.json`与`report.json`；出现缺口后又出现完成的
       Run 时拒绝；
    2. 对每个完成的 Run 经认证的 Session 历史重读 Turn，并用价格快照重算成本；全部 Run 共用一个
       120 秒的只读认证期限；
    3. 账本声明的完成数多于证据时拒绝；账本里的已知金额必须等于按声明前缀重算的金额；
    4. 证据多于账本声明时（Trial 发布报告后、账本推进前崩溃），把账本推进到证据的位置并写盘。

    Args:
        context: 本次 Case 执行的参数。
        state: 已核对的账本。
        cancel: 取消令牌，用于只读认证阶段。

    Returns:
        四元组：可能已推进的账本、已完成 Trial 列表、全部已完成 Trial 的已知金额之和（单位为 10^-18
        个货币单位）、它们的成本是否都完整。

    Raises:
        KernelError: 证据不连续时为`eval_campaign_evidence_order_invalid`；账本声明的证据缺失时为
            `eval_campaign_evidence_missing`；金额不符时为`eval_campaign_cost_mismatch`；
            装载单个 Trial 的错误码见`_completed_trial`。
    """
    history_read = TaskPackHistoryReadControl.begin(cancel)
    # 已完成 Trial、它们的累计已知金额与成本是否都完整；`gap`表示已遇到第一个未完成的 Run。
    completed: list[CompletedCodingEvalTrial] = []
    known_units = 0
    all_costs_complete = True
    gap = False
    for run_id in context.campaign.run_ids:
        run_root = context.root / _RUNS_DIRECTORY / str(run_id)
        present = path_present(run_root / _RUN_STATE_FILE) and path_present(
            run_root / _RUN_REPORT_FILE
        )
        if not present:
            gap = True
            continue
        if gap:
            raise KernelError(
                "eval_campaign_evidence_order_invalid", "Task Pack Trial证据不是连续前缀"
            )
        trial = await _completed_trial(
            context.root,
            context.case,
            context.campaign,
            run_id,
            context.publication_scope,
            history_read=history_read,
        )
        units, complete = _known_cost(trial, context.campaign.price.currency)
        completed.append(trial)
        known_units += units
        all_costs_complete = all_costs_complete and complete
    # 账本只对它声明的前缀负责，金额按这一段重算比较。
    if len(state.completed_run_ids) > len(completed):
        raise KernelError("eval_campaign_evidence_missing", "Task Pack Campaign已完成证据缺失")
    claimed_units = sum(
        _known_cost(trial, context.campaign.price.currency)[0]
        for trial in completed[: len(state.completed_run_ids)]
    )
    if format_amount(claimed_units) != state.known_cost_amount:
        raise KernelError("eval_campaign_cost_mismatch", "Task Pack Campaign成本前缀不一致")
    # 证据多于账本声明：把账本推进到证据的位置。
    if len(completed) > len(state.completed_run_ids):
        state = state.model_copy(
            update={
                "completed_run_ids": context.campaign.run_ids[: len(completed)],
                "known_cost_amount": format_amount(known_units),
                "updated_at": utc_now(),
            }
        )
        write_eval_campaign_execution_state(context.state_path, state)
    return state, completed, known_units, all_costs_complete


def _case_result(
    context: _CaseExecution,
    completed: list[CompletedCodingEvalTrial],
) -> CodingEvalSuiteCaseRunResult:
    """把已完成的全部 Trial 组成 Case 报告，作为完成结果返回给 Suite 执行器。

    Args:
        context: 本次 Case 执行的参数。
        completed: 按计划顺序排列的全部已完成 Trial。

    Returns:
        原因为`completed`、带 Case 报告的结果。

    Raises:
        KernelError: 构造 Case 报告失败时抛出，错误码见`suite.build_coding_eval_suite_case_report`。
    """
    report = build_coding_eval_suite_case_report(
        context.expected,
        CompletedCodingEvalSuiteCase(
            case_id=context.case.case_id,
            task=context.case.task,
            campaign_plan=context.campaign,
            trials=tuple(completed),
        ),
    )
    return CodingEvalSuiteCaseRunResult(
        case_id=context.case.case_id,
        reason="completed",
        report=report,
    )


def _recover_campaign_report(
    context: _CaseExecution,
    state: CodingEvalCampaignExecutionState,
    completed: list[CompletedCodingEvalTrial],
) -> CodingEvalSuiteCaseRunResult | None:
    """从已发布的 Campaign 报告恢复 Case 结果；没有已发布报告时返回`None`。

    流程：
    1. `campaign-report.json`不存在时：账本已是`completed`则拒绝，否则返回`None`；
    2. 报告存在时要求全部 Trial 都已完成，从 Trial 证据重建报告并与已发布报告完全相等；
    3. 账本不是`completed`时（发布报告后、标记完成前崩溃）补写完成状态；已是`completed`时要求报告
       摘要一致；
    4. 返回由 Trial 证据组成的 Case 结果。

    Args:
        context: 本次 Case 执行的参数。
        state: 已补齐的账本。
        completed: 已完成 Trial 的连续前缀。

    Returns:
        已发布报告存在时返回完成结果，否则返回`None`。

    Raises:
        KernelError: 上述任一核对不通过时为`eval_campaign_report_mismatch`。
    """
    path = context.root / _REPORT_FILE
    if not path_present(path):
        if state.status == "completed":
            raise KernelError("eval_campaign_report_mismatch", "Task Pack Campaign完成状态缺少报告")
        return None
    if len(completed) != len(context.campaign.run_ids):
        raise KernelError("eval_campaign_report_mismatch", "Task Pack Campaign报告早于完整证据")
    report = read_eval_campaign_report(path)
    expected = build_coding_eval_campaign_report(context.campaign, tuple(completed))
    if report != expected:
        raise KernelError("eval_campaign_report_mismatch", "Task Pack Campaign报告不一致")
    digest = eval_campaign_report_sha256(report)
    if state.status != "completed":
        state = state.model_copy(
            update={"status": "completed", "report_sha256": digest, "updated_at": utc_now()}
        )
        write_eval_campaign_execution_state(context.state_path, state)
    elif state.report_sha256 != digest:
        raise KernelError("eval_campaign_report_mismatch", "Task Pack Campaign摘要不一致")
    return _case_result(context, completed)


def _stop_case(
    context: _CaseExecution,
    state: CodingEvalCampaignExecutionState,
    reason: CampaignStopReason,
) -> CodingEvalSuiteCaseRunResult:
    """把 Case 停止原因写入进度账本，并返回对应的停止结果。

    持久化有限停止原因，不把执行证据缺失改写为费用未知：账本已是同一原因的`stopped`时不再写盘。

    Args:
        context: 本次 Case 执行的参数。
        state: 当前账本。
        reason: 停止原因，`cost_unknown`或`evidence_missing`。

    Returns:
        原因为`reason`、不带报告的 Case 结果。

    Raises:
        KernelError: 写入账本失败时抛出，错误码见`report.write_eval_campaign_execution_state`。
    """
    if state.status != "stopped" or state.stop_reason != reason:
        state = state.model_copy(
            update={"status": "stopped", "stop_reason": reason, "updated_at": utc_now()}
        )
        write_eval_campaign_execution_state(context.state_path, state)
    return CodingEvalSuiteCaseRunResult(case_id=context.case.case_id, reason=reason)


async def _execute_remaining(
    context: _CaseExecution,
    state: CodingEvalCampaignExecutionState,
    completed: list[CompletedCodingEvalTrial],
    known_units: int,
    cancel: CancelToken,
) -> tuple[CodingEvalCampaignExecutionState, CodingEvalSuiteCaseRunResult | None]:
    """按计划顺序执行剩余的 Trial，每完成一个就推进进度账本。

    每个 Trial：检查取消；把账本标为`running`并写盘；调用`run_task_pack_coding_eval`；
    重新装载该 Trial 并重算成本；推进完成前缀与已知金额并写盘，触发注入
    点`task_pack_case.after_trial`；成本不完整时停止为`cost_unknown`。

    Args:
        context: 本次 Case 执行的参数。
        state: 当前账本。
        completed: 已完成 Trial 列表，原地追加。
        known_units: 已完成 Trial 的累计已知金额，单位为 10^-18 个货币单位。
        cancel: 取消令牌。

    Returns:
        二元组：最新的账本，以及停止结果（全部 Trial 完成时为`None`）。固定 Profile 调用缺少可信终态
        （`eval_baseline_invalid`）时停止为`evidence_missing`，不发布该 Trial 的报告。

    Raises:
        TurnCancelled: 取消令牌已触发时抛出，账本停在`running`，由 Suite 执行器转换为`cancelled`。
        KernelError: `eval_baseline_invalid`以外的 Trial 错误原样传出，账本停在`running`；以同样参数
            重开时以原 Run ID 续跑。
    """
    for run_id in context.campaign.run_ids[len(completed) :]:
        cancel.checkpoint()
        state = state.model_copy(update={"status": "running", "updated_at": utc_now()})
        write_eval_campaign_execution_state(context.state_path, state)
        try:
            await run_task_pack_coding_eval(
                context.loaded,
                context.root / _RUNS_DIRECTORY,
                context.git_executable,
                context.container_engine,
                context.case.case_id,
                run_id,
                context.provider_factory,
                context.campaign.environment,
                cancel,
                observability=context.observability,
                fault=context.fault,
                publication_scope=context.publication_scope,
            )
        except KernelError as error:
            # 只收敛明确的Profile证据缺失；取消、存储故障和崩溃注入仍按原边界传播。
            if error.code != "eval_baseline_invalid":
                raise
            return state, _stop_case(context, state, "evidence_missing")
        # 重新装载刚完成的 Trial（新的 120 秒只读认证期限），用价格快照重算成本并推进账本。
        trial = await _completed_trial(
            context.root,
            context.case,
            context.campaign,
            run_id,
            context.publication_scope,
            history_read=TaskPackHistoryReadControl.begin(cancel),
        )
        units, complete = _known_cost(trial, context.campaign.price.currency)
        completed.append(trial)
        known_units += units
        state = state.model_copy(
            update={
                "completed_run_ids": context.campaign.run_ids[: len(completed)],
                "known_cost_amount": format_amount(known_units),
                "updated_at": utc_now(),
            }
        )
        write_eval_campaign_execution_state(context.state_path, state)
        context.fault("task_pack_case.after_trial")
        # 成本不完整时停止，不执行后续 Trial。
        if not complete:
            return state, _stop_case(context, state, "cost_unknown")
    return state, None


def _publish_campaign(
    context: _CaseExecution,
    state: CodingEvalCampaignExecutionState,
    completed: list[CompletedCodingEvalTrial],
) -> CodingEvalSuiteCaseRunResult:
    """生成并发布 Campaign 报告，再把账本标为完成。

    先写`campaign-report.json`并触发注入点`task_pack_case.after_campaign_report`，
    再写`completed`账本；宿主在两步之间崩溃时，下次进入由`_recover_campaign_report`补写完成状态。

    Args:
        context: 本次 Case 执行的参数。
        state: 当前账本。
        completed: 按计划顺序排列的全部已完成 Trial。

    Returns:
        原因为`completed`、带 Case 报告的结果。

    Raises:
        KernelError: 生成报告失败时错误码见`campaign.build_coding_eval_campaign_report`；
            写盘失败时错误码见`report`模块的写函数。
    """
    report = build_coding_eval_campaign_report(context.campaign, tuple(completed))
    write_eval_campaign_report(context.root / _REPORT_FILE, report)
    context.fault("task_pack_case.after_campaign_report")
    state = state.model_copy(
        update={
            "status": "completed",
            "report_sha256": eval_campaign_report_sha256(report),
            "updated_at": utc_now(),
        }
    )
    write_eval_campaign_execution_state(context.state_path, state)
    return _case_result(context, completed)


async def _run_locked_case(
    context: _CaseExecution,
    cancel: CancelToken,
) -> CodingEvalSuiteCaseRunResult:
    """在持有 Case 锁的前提下，核对已落盘的事实并继续执行 Case。

    流程：
    1. 写入或核对 Campaign 计划；
    2. 读取或新建进度账本并核对执行身份；
    3. 重新装载已完成 Trial 的连续前缀，补齐账本；
    4. Campaign 报告已发布时直接恢复结果，不再执行 Trial；
    5. 账本为`stopped`时返回原停止原因，不再执行（Case 内的停止不可在原目录继续）；
    6. 已完成 Trial 的成本不全部完整时停止为`cost_unknown`；
    7. 执行剩余 Trial；没有停止时发布 Campaign 报告。

    Args:
        context: 本次 Case 执行的参数。
        cancel: 取消令牌。

    Returns:
        Case 结果：完成并带 Case 报告，或停止原因。

    Raises:
        KernelError: 错误码见各步骤调用的函数。
        TurnCancelled: 执行 Trial 时取消令牌已触发。
    """
    _require_plan(context)
    state = _load_state(context)
    state, completed, known_units, costs_complete = await _load_prefix(context, state, cancel)
    recovered = _recover_campaign_report(context, state, completed)
    if recovered is not None:
        return recovered
    if state.status == "stopped":
        assert state.stop_reason is not None
        return CodingEvalSuiteCaseRunResult(case_id=context.case.case_id, reason=state.stop_reason)
    if not costs_complete:
        return _stop_case(context, state, "cost_unknown")
    state, stopped = await _execute_remaining(context, state, completed, known_units, cancel)
    return stopped or _publish_campaign(context, state, completed)


@dataclass(slots=True)
class TaskPackCaseExecutor:
    """Suite Case端口：以固定Run ID复用正式Agent和Campaign证据合同。

    由离线 Suite 脚本或测试创建，交给`suite_execution.run_coding_eval_suite`作为`SuiteCaseExecutor`
    逐个 Case 调用。同一 Case 目录同时只允许一个执行者，由 Case 目录里的锁文件保证。

    Attributes:
        loaded: 已加载的内置 Pack；Trial 物化与 Profile 投影时都会重新核验。
        git_executable: Git 可执行文件的路径，用于物化与采集 Git 证据。
        container_engine: Container Engine 可执行文件的路径，用于固定检查 Profile。
        provider_factory: 为每个 Trial 打开 Provider 的工厂，参数是 Case 与 Run ID。
        provider_binding_sha256: 可选的 Provider 配置摘要，64 位小写十六进制；提供后进入执行指纹，
            摘要变化的重开被拒绝。为`None`表示不绑定，离线 Suite 不传。
        observability: 交给 Agent Runtime 的可观测性端口；为`None`时使用空实现。
        fault: 故障注入回调，默认不做任何事；测试用它在落盘窗口之后模拟崩溃。
        publication_scope: 打开 Session 时使用的公开输出保护 Scope；为`None`时使用不含任何密钥的
            空 Scope。
    """

    loaded: LoadedCodingEvalTaskPack
    git_executable: Path
    container_engine: Path
    provider_factory: TaskPackProviderFactory
    provider_binding_sha256: str | None = None
    observability: Observability | None = None
    fault: Fault = _fault
    publication_scope: SecretPublicationScope | None = None

    async def __call__(
        self,
        expected: CodingEvalSuiteCasePlan,
        campaign: CodingEvalCampaignPlan,
        case_root: Path,
        cancel: CancelToken,
    ) -> CodingEvalSuiteCaseRunResult:
        """执行一个 Suite Case：在 Case 目录里按 Campaign 计划的 Run ID 顺序执行或恢复全部 Trial。

        流程：
        1. 核对 Suite 的 Case 计划、Campaign 计划与 Pack 里的 Case 一致；
        2. 创建或核对 0700 的 Case 目录与`runs`子目录；
        3. 取得 Case 目录的`.task-pack-case.lock`非阻塞独占锁，在锁内执行`_run_locked_case`；
           锁在返回或抛出异常时释放。

        Args:
            expected: Suite 计划里的 Case 计划。
            campaign: 该 Case 的 Campaign 计划。
            case_root: Case 目录，由 Suite 执行器按 Case 顺序编号。
            cancel: 取消令牌；Trial 执行中触发时抛出`TurnCancelled`。

        Returns:
            Case 结果：完成并带 Case 报告，或停止原因（`cost_unknown`、`evidence_missing`）。

        Raises:
            KernelError: Case 身份不一致时
                为`eval_task_pack_case_not_found`或`eval_suite_case_mismatch`；
                目录不安全时为`eval_task_pack_case_root_invalid`；已有活跃宿主时
                为`eval_task_pack_case_busy`；锁文件不可用时为`eval_task_pack_case_lock_invalid`；
                其余错误码见`_run_locked_case`。
            TurnCancelled: 取消令牌在 Trial 执行中触发时抛出。
        """
        case = _require_case_scope(self.loaded, expected, campaign)
        ensure_private_directory(
            case_root,
            error_code="eval_task_pack_case_root_invalid",
            label="Task Pack Case目录",
        )
        ensure_private_directory(
            case_root / _RUNS_DIRECTORY,
            error_code="eval_task_pack_case_root_invalid",
            label="Task Pack Run目录",
        )
        with exclusive_execution_lock(
            case_root,
            _LOCK_FILE,
            busy_code="eval_task_pack_case_busy",
            invalid_code="eval_task_pack_case_lock_invalid",
            label="Task Pack Case",
        ):
            context = _CaseExecution(
                self.loaded,
                self.git_executable,
                self.container_engine,
                self.provider_factory,
                self.provider_binding_sha256,
                self.observability,
                self.fault,
                expected,
                campaign,
                case_root,
                case,
                self.publication_scope,
            )
            return await _run_locked_case(context, cancel)
