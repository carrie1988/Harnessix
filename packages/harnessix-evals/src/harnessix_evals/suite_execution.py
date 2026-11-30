"""顺序、单写者且可从Case证据恢复的Coding Eval Suite执行器。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from pydantic import Field

from harnessix.domain.cancellation import CancelToken, TurnCancelled
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ContractModel, utc_now
from harnessix_evals.campaign_contracts import CodingEvalCampaignPlan
from harnessix_evals.execution_fs import (
    ensure_private_directory,
    exclusive_execution_lock,
    path_present,
)
from harnessix_evals.pricing import amount_units, content_digest, format_amount
from harnessix_evals.report import (
    eval_suite_report_sha256,
    read_eval_suite_case_report,
    read_eval_suite_execution_state,
    read_eval_suite_plan,
    read_eval_suite_report,
    write_eval_suite_case_report,
    write_eval_suite_execution_state,
    write_eval_suite_plan,
    write_eval_suite_report,
)
from harnessix_evals.suite import build_coding_eval_suite_report_from_cases
from harnessix_evals.suite_contracts import (
    CodingEvalSuiteCasePlan,
    CodingEvalSuiteCaseReport,
)
from harnessix_evals.suite_execution_contracts import (
    CodingEvalSuiteCaseRunResult,
    CodingEvalSuiteExecutionState,
    CodingEvalSuiteRunConfig,
    CodingEvalSuiteRunReport,
    SuiteRunReason,
    SuiteStopReason,
)

# Case 端口：异步调用（Case 计划，Campaign 计划，Case 目录，取消令牌），返回 Case 结果。Suite 执行器
# 按计划顺序逐个调用它；内置实现是`task_pack_execution.TaskPackCaseExecutor`。端口必须能以同样的
# 参数被重复调用，并从 Case 目录里的证据恢复，而不重复已完成的 Trial。
SuiteCaseExecutor = Callable[
    [CodingEvalSuiteCasePlan, CodingEvalCampaignPlan, Path, CancelToken],
    Awaitable[CodingEvalSuiteCaseRunResult],
]
# 故障注入回调：在每个落盘窗口之后以固定的注入点名称调用一次，测试借它在指定位置模拟宿主崩溃；
# 正式运行使用不做任何事的`_fault`。
Fault = Callable[[str], None]

# 运行根目录下的 Suite 计划文件名。
_PLAN_FILE = "suite-plan.json"
# 运行根目录下的 Suite 进度账本文件名。
_STATE_FILE = "suite-state.json"
# 运行根目录下的 Suite 报告文件名，全部 Case 完成后发布。
_REPORT_FILE = "suite-report.json"
# 运行根目录下存放各 Case 目录的子目录名。
_CASES_DIRECTORY = "cases"
# 每个 Case 目录下的 Case 报告文件名，由 Suite 执行器写入。
_CASE_REPORT_FILE = "case-report.json"
# 运行根目录下的单写者锁文件名。
_LOCK_FILE = ".suite.lock"


def _fault(_: str) -> None:
    """默认的故障注入回调，不做任何事。

    Args:
        _: 注入点名称，被忽略。
    """
    return None


def _case_root(root: Path, index: int) -> Path:
    """返回第`index`个 Case 的目录路径。

    Args:
        root: Suite 运行根目录。
        index: Case 在计划里的下标，从 0 开始。

    Returns:
        `<root>/cases/case-<三位十进制下标>`，例如第一个 Case 为`cases/case-000`。
    """
    return root / _CASES_DIRECTORY / f"case-{index:03d}"


def _require_plan(path: Path, config: CodingEvalSuiteRunConfig) -> None:
    """写入 Suite 计划，或核对已写入的计划与配置相同。

    Args:
        path: 运行根目录下的`suite-plan.json`。
        config: 本次执行配置。

    Raises:
        KernelError: 已有计划与配置里的计划不相等时为`eval_suite_plan_mismatch`；读取或写入失败时
            错误码见`report`模块的读写函数。
    """
    if path_present(path):
        if read_eval_suite_plan(path) != config.plan:
            raise KernelError("eval_suite_plan_mismatch", "已发布Suite计划与配置不一致")
        return
    write_eval_suite_plan(path, config.plan)


def suite_execution_fingerprint(
    config: CodingEvalSuiteRunConfig,
    execution_binding_sha256: str | None,
) -> str:
    """计算Suite配置与可选宿主绑定共同形成的恢复身份。

    Args:
        config: Suite 执行配置。
        execution_binding_sha256: 调用方可选提供的宿主或 Provider 配置摘要，64 位小写十六进制；
            为`None`表示不绑定宿主，离线 Suite 不传。

    Returns:
        不绑定宿主时返回配置指纹；否则返回由配置指纹与宿主摘要组成的绑定对象的规范 JSON SHA-256。
        同一配置在提供与不提供宿主摘要时得到不同的身份，因此重开时二者不能互换。
    """
    if execution_binding_sha256 is None:
        return config.fingerprint
    return content_digest(
        _SuiteExecutionBinding(
            suite_config_sha256=config.fingerprint,
            host_binding_sha256=execution_binding_sha256,
        )
    )


# Suite 执行指纹的组成对象，只用来计算摘要，不写盘也不进入`spec/`。
class _SuiteExecutionBinding(ContractModel):
    """把Suite计划配置与宿主/Provider配置摘要绑定为恢复身份。"""

    # 绑定对象的版本，固定为`harnessix.coding-eval-suite-execution-binding/v1`。
    spec_version: Literal["harnessix.coding-eval-suite-execution-binding/v1"] = (
        "harnessix.coding-eval-suite-execution-binding/v1"
    )
    # Suite 执行配置的指纹，64 位小写十六进制。
    suite_config_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # 调用方提供的宿主或 Provider 配置摘要，64 位小写十六进制。
    host_binding_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _initial_state(
    config: CodingEvalSuiteRunConfig,
    execution_binding_sha256: str | None,
) -> CodingEvalSuiteExecutionState:
    """构造一个尚未开始任何 Case 的进度账本。

    Args:
        config: Suite 执行配置。
        execution_binding_sha256: 可选的宿主绑定摘要，参与执行指纹。

    Returns:
        状态为`ready`、没有已完成 Case、已知金额为`0`、币种为停止线币种的账本；开始与更新时间为当前
        时刻。
    """
    now = utc_now()
    return CodingEvalSuiteExecutionState(
        suite_id=config.plan.suite_id,
        plan_fingerprint=config.plan.fingerprint,
        execution_config_fingerprint=suite_execution_fingerprint(config, execution_binding_sha256),
        status="ready",
        completed_case_ids=(),
        known_cost_currency=config.fee_stop_currency,
        known_cost_amount="0",
        started_at=now,
        updated_at=now,
    )


def _require_state(
    state: CodingEvalSuiteExecutionState,
    config: CodingEvalSuiteRunConfig,
    execution_binding_sha256: str | None,
) -> None:
    """核对进度账本属于本次配置，且进度只是计划顺序的前缀。

    Args:
        state: 从`suite-state.json`读取或新建的账本。
        config: 本次执行配置。
        execution_binding_sha256: 本次调用提供的宿主绑定摘要。

    Raises:
        KernelError: 以下任一项不满足时抛出，错误码`eval_suite_execution_mismatch`：Suite ID、计划
            指纹与执行指纹相等；已完成 Case 是计划顺序的前缀；币种等于停止线币种；当前 Case 为`None`
            或下一个未完成的 Case；`completed`状态下全部 Case 已完成。
    """
    case_ids = tuple(case.case_id for case in config.plan.cases)
    completed = state.completed_case_ids
    next_case = case_ids[len(completed)] if len(completed) < len(case_ids) else None
    if (
        state.suite_id != config.plan.suite_id
        or state.plan_fingerprint != config.plan.fingerprint
        or state.execution_config_fingerprint
        != suite_execution_fingerprint(config, execution_binding_sha256)
        or completed != case_ids[: len(completed)]
        or state.known_cost_currency != config.fee_stop_currency
        or state.current_case_id not in {None, next_case}
        or (state.status == "completed" and len(completed) != len(case_ids))
    ):
        raise KernelError("eval_suite_execution_mismatch", "Suite执行状态与固定配置不一致")


def _require_case_report(
    report: CodingEvalSuiteCaseReport,
    expected: CodingEvalSuiteCasePlan,
    config: CodingEvalSuiteRunConfig,
    index: int,
) -> None:
    """核对一份 Case 报告属于计划里第`index`个 Case 与其 Campaign 计划。

    Args:
        report: 从磁盘读取或 Case 端口返回的 Case 报告。
        expected: 计划里第`index`个 Case。
        config: 本次执行配置。
        index: Case 下标，从 0 开始。

    Raises:
        KernelError: Case ID、内嵌的 Campaign 计划或其指纹与固定计划不同时抛出，错误码
            `eval_suite_case_mismatch`。
    """
    campaign = config.campaign_plans[index]
    if (
        report.case_id != expected.case_id
        or report.campaign.plan != campaign
        or report.campaign.plan_fingerprint != expected.campaign_plan_fingerprint
    ):
        raise KernelError("eval_suite_case_mismatch", "Suite Case报告与固定计划不一致")


def _case_cost(report: CodingEvalSuiteCaseReport, currency: str) -> tuple[int, bool]:
    """取出一个 Case 的已知金额与成本是否完整。

    Args:
        report: Case 报告。
        currency: 费用停止线的币种。

    Returns:
        二元组：已知金额换算成的整数（单位为 10^-18 个货币单位，没有已知金额时为 0），以及 Campaign
        汇总的成本完整性是否为`complete`。

    Raises:
        KernelError: Case 已知金额的币种与停止线币种不同时抛出，错误码`eval_suite_cost_invalid`。
    """
    summary = report.campaign.summary
    if summary.known_cost_currency not in {None, currency}:
        raise KernelError("eval_suite_cost_invalid", "Suite Case成本币种与固定停止线不一致")
    units = amount_units(summary.known_cost_amount) if summary.known_cost_amount is not None else 0
    return units, summary.cost_completeness == "complete"


def _prefix_cost(reports: list[CodingEvalSuiteCaseReport], currency: str) -> tuple[int, bool]:
    """累计一组 Case 报告的已知金额，并判断成本是否全部完整。

    Args:
        reports: 按计划顺序排列的 Case 报告。
        currency: 费用停止线的币种。

    Returns:
        二元组：已知金额之和（单位为 10^-18 个货币单位），以及每个 Case 的成本是否都完整（空列表时为
        真）。

    Raises:
        KernelError: 任一 Case 的币种与停止线币种不同时抛出，错误码`eval_suite_cost_invalid`。
    """
    total = 0
    complete = True
    for report in reports:
        case_units, case_complete = _case_cost(report, currency)
        total += case_units
        complete = complete and case_complete
    return total, complete


def _load_contiguous_reports(
    root: Path,
    config: CodingEvalSuiteRunConfig,
) -> list[CodingEvalSuiteCaseReport]:
    """按计划顺序读取已落盘的 Case 报告，要求它们构成连续前缀。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。

    Returns:
        从第一个 Case 开始连续存在的 Case 报告；第一个 Case 没有报告时为空列表。

    Raises:
        KernelError: 缺口之后又出现 Case 报告时为`eval_suite_evidence_order_invalid`；报告与计划不符
            时为`eval_suite_case_mismatch`；读取失败时错误码见`report.read_eval_suite_case_report`。
    """
    reports: list[CodingEvalSuiteCaseReport] = []
    # 遇到第一个缺失的 Case 报告后置为真；此后再出现报告说明证据不是连续前缀。
    gap_seen = False
    for index, expected in enumerate(config.plan.cases):
        report_path = _case_root(root, index) / _CASE_REPORT_FILE
        if not path_present(report_path):
            gap_seen = True
            continue
        if gap_seen:
            raise KernelError("eval_suite_evidence_order_invalid", "Suite Case证据不是连续前缀")
        report = read_eval_suite_case_report(report_path)
        _require_case_report(report, expected, config, index)
        reports.append(report)
    return reports


def _reconcile_prefix(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
) -> tuple[CodingEvalSuiteExecutionState, list[CodingEvalSuiteCaseReport], int, bool]:
    """用已落盘的 Case 报告核对并补齐进度账本。

    流程：
    1. 读取连续前缀的 Case 报告；
    2. 账本声明的完成数多于报告数时拒绝；
    3. 账本里的已知金额必须等于按声明前缀重算的金额；
    4. `ready`账本不能已有 Case 报告；
    5. 报告多于账本声明时（宿主在写 Case 报告之后、推进账本之前崩溃），把账本推进到报告的位置并写
       盘。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        state: 已通过`_require_state`核对的账本。

    Returns:
        四元组：可能已推进的账本、Case 报告列表、全部报告的已知金额之和（单位为 10^-18 个货币单
        位）、全部报告的成本是否都完整。

    Raises:
        KernelError: 第 2 步为`eval_suite_evidence_missing`；第 3 步为`eval_suite_cost_mismatch`；
            第 4 步为`eval_suite_execution_mismatch`；读取报告的错误见`_load_contiguous_reports`。
    """
    reports = _load_contiguous_reports(root, config)
    # 账本声明已完成的 Case 数。
    claimed_count = len(state.completed_case_ids)
    if claimed_count > len(reports):
        raise KernelError("eval_suite_evidence_missing", "Suite状态声明的Case证据缺失")
    # 账本里的金额只对应它声明的前缀，所以只用这一段重算比较。
    claimed_units, _ = _prefix_cost(reports[:claimed_count], config.fee_stop_currency)
    if format_amount(claimed_units) != state.known_cost_amount:
        raise KernelError("eval_suite_cost_mismatch", "Suite已知成本与完成前缀不一致")
    if state.status == "ready" and reports:
        raise KernelError("eval_suite_execution_mismatch", "Suite ready状态出现Case证据")
    # 后续的边界检查使用全部已落盘报告的金额与完整性。
    known_units, all_complete = _prefix_cost(reports, config.fee_stop_currency)
    if len(reports) > claimed_count:
        state = state.model_copy(
            update={
                "completed_case_ids": tuple(
                    case.case_id for case in config.plan.cases[: len(reports)]
                ),
                "current_case_id": None,
                "known_cost_amount": format_amount(known_units),
                "updated_at": utc_now(),
            }
        )
        write_eval_suite_execution_state(root / _STATE_FILE, state)
    return state, reports, known_units, all_complete


def _run_report(
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
    reason: SuiteRunReason,
    *,
    published: bool = False,
) -> CodingEvalSuiteRunReport:
    """由账本构造返回给调用方的结果。

    Args:
        config: 本次执行配置。
        state: 当前账本。
        reason: 结果原因。
        published: Suite 报告是否已发布；只有原因为`completed`时可以为真。

    Returns:
        只含原因、Suite ID、计划与完成的 Case 数、当前 Case 与已知金额的结果。

    Raises:
        pydantic.ValidationError: 原因与发布状态或计数不一致时抛出。
    """
    return CodingEvalSuiteRunReport.model_validate(
        {
            "reason": reason,
            "suite_id": config.plan.suite_id,
            "scheduled_cases": len(config.plan.cases),
            "completed_cases": len(state.completed_case_ids),
            "current_case_id": state.current_case_id,
            "report_published": published,
            "known_cost_currency": state.known_cost_currency,
            "known_cost_amount": state.known_cost_amount,
        }
    )


def _stop(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
    reason: SuiteStopReason,
    *,
    current_case_id: str | None,
) -> CodingEvalSuiteRunReport:
    """把账本标为停止并写盘，返回对应原因的结果。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        state: 当前账本。
        reason: 停止原因。
        current_case_id: 停止所在的 Case；在 Case 之间停止时为`None`，Case 端口返回非完成原因时为
            该 Case 的 ID，以便重开后以原 Run ID 续跑这个 Case。

    Returns:
        原因为`reason`、未发布报告的结果。

    Raises:
        KernelError: 写入账本失败时抛出，错误码见`report.write_eval_suite_execution_state`。
    """
    state = state.model_copy(
        update={
            "status": "stopped",
            "current_case_id": current_case_id,
            "stop_reason": reason,
            "updated_at": utc_now(),
        }
    )
    write_eval_suite_execution_state(root / _STATE_FILE, state)
    return _run_report(config, state, reason)


def _recover_published_report(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
    cases: list[CodingEvalSuiteCaseReport],
) -> CodingEvalSuiteRunReport | None:
    """从已发布的 Suite 报告恢复完成状态；没有已发布报告时返回`None`。

    流程：
    1. `suite-report.json`不存在时返回`None`，由调用方继续执行；
    2. 报告存在时要求全部 Case 报告都已落盘，并从 Case 报告重建 Suite 报告，与已发布报告完全相等；
    3. 账本已是`completed`时要求其报告摘要等于已发布报告的摘要；
    4. 否则（宿主在写报告之后、标记完成之前崩溃）把账本标为`completed`并写盘。
    这条路径不调用 Case 端口。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        state: 已补齐的账本。
        cases: 已落盘的连续前缀 Case 报告。

    Returns:
        已发布报告存在时返回原因为`completed`、`report_published`为真的结果；否则返回`None`。

    Raises:
        KernelError: 报告早于全部 Case 完成、与 Case 证据不一致或摘要与账本不符时为
            `eval_suite_report_mismatch`；重建报告的错误码见
            `suite.build_coding_eval_suite_report_from_cases`。
    """
    report_path = root / _REPORT_FILE
    if not path_present(report_path):
        return None
    if len(cases) != len(config.plan.cases):
        raise KernelError("eval_suite_report_mismatch", "Suite报告早于全部Case完成")
    expected = build_coding_eval_suite_report_from_cases(config.plan, tuple(cases))
    report = read_eval_suite_report(report_path)
    if report != expected:
        raise KernelError("eval_suite_report_mismatch", "Suite报告与Case证据不一致")
    digest = eval_suite_report_sha256(report)
    if state.status == "completed":
        if state.report_sha256 != digest:
            raise KernelError("eval_suite_report_mismatch", "Suite报告摘要不一致")
        return _run_report(config, state, "completed", published=True)
    state = state.model_copy(
        update={
            "status": "completed",
            "current_case_id": None,
            "stop_reason": None,
            "report_sha256": digest,
            "updated_at": utc_now(),
        }
    )
    write_eval_suite_execution_state(root / _STATE_FILE, state)
    return _run_report(config, state, "completed", published=True)


def _prepare_case_roots(root: Path, count: int) -> None:
    """创建或核对`cases`目录与每个 Case 目录，权限都必须是 0700。

    Args:
        root: Suite 运行根目录。
        count: 计划的 Case 数。

    Raises:
        KernelError: 任一目录是符号链接、无法创建或权限不是 0700 时抛出，错误码
            `eval_suite_work_root_invalid`。
    """
    ensure_private_directory(
        root / _CASES_DIRECTORY,
        error_code="eval_suite_work_root_invalid",
        label="Suite Case目录",
    )
    for index in range(count):
        ensure_private_directory(
            _case_root(root, index),
            error_code="eval_suite_work_root_invalid",
            label="Suite Case目录",
        )


def _load_or_create_state(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    execution_binding_sha256: str | None,
) -> CodingEvalSuiteExecutionState:
    """读取进度账本；不存在时新建一个`ready`账本并写盘。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        execution_binding_sha256: 可选的宿主绑定摘要，只在新建账本时使用。

    Returns:
        读取到的或新建的账本；读取到的账本尚未核对，由调用方交给`_require_state`。

    Raises:
        KernelError: 读取或写入失败时抛出，错误码见`report`模块的读写函数。
    """
    state_path = root / _STATE_FILE
    if path_present(state_path):
        return read_eval_suite_execution_state(state_path)
    state = _initial_state(config, execution_binding_sha256)
    write_eval_suite_execution_state(state_path, state)
    return state


def _boundary_stop(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
    *,
    known_units: int,
    all_costs_complete: bool,
    completed_count: int,
) -> CodingEvalSuiteRunReport | None:
    """在 Case 之间检查是否必须停止，必须停止时写盘并返回结果。

    检查顺序：已落盘 Case 的成本不全部完整时停止为`cost_unknown`；累计已知金额不小于停止线且仍有
    未完成的 Case 时停止为`fee_limit_reached`。停止线只在 Case 之间生效，
    同一 Case 的 Trial 之间不比较。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        state: 当前账本。
        known_units: 已完成 Case 的累计已知金额，单位为 10^-18 个货币单位。
        all_costs_complete: 用来判断的 Case 成本是否都完整。
        completed_count: 已完成的 Case 数。

    Returns:
        需要停止时返回停止结果，当前 Case 为`None`；否则返回`None`。

    Raises:
        KernelError: 写入账本失败时抛出。
    """
    if not all_costs_complete:
        return _stop(root, config, state, "cost_unknown", current_case_id=None)
    if known_units >= amount_units(config.fee_stop_amount) and completed_count < len(
        config.plan.cases
    ):
        return _stop(root, config, state, "fee_limit_reached", current_case_id=None)
    return None


def _running_state(
    root: Path,
    state: CodingEvalSuiteExecutionState,
    case_id: str,
) -> CodingEvalSuiteExecutionState:
    """把账本标为正在执行某个 Case 并写盘，同时清除旧的停止原因。

    Args:
        root: Suite 运行根目录。
        state: 当前账本。
        case_id: 即将执行的 Case ID，必须是下一个未完成的 Case。

    Returns:
        写盘后的账本。

    Raises:
        KernelError: 写入账本失败时抛出。
    """
    state = state.model_copy(
        update={
            "status": "running",
            "current_case_id": case_id,
            "stop_reason": None,
            "updated_at": utc_now(),
        }
    )
    write_eval_suite_execution_state(root / _STATE_FILE, state)
    return state


async def _invoke_case(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    case_executor: SuiteCaseExecutor,
    token: CancelToken,
    index: int,
) -> CodingEvalSuiteCaseRunResult:
    """调用 Case 端口执行第`index`个 Case，并严格复核它的返回值。

    调用前先检查取消令牌；Case 端口执行期间抛出`TurnCancelled`时，转换为原因为`cancelled`的结果。
    返回值导出为 JSON 后按严格模式重新解析，防止端口返回绕过校验构造的对象。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        case_executor: Case 端口。
        token: 取消令牌，原样传给 Case 端口。
        index: Case 下标，从 0 开始。

    Returns:
        复核后的 Case 结果。

    Raises:
        KernelError: 返回值不是合法结果时为`eval_suite_case_result_invalid`；结果的 Case ID 与请求的
            不同时为`eval_suite_case_mismatch`。Case 端口抛出的其他异常原样传出，账本停在`running`。
    """
    expected = config.plan.cases[index]
    try:
        token.checkpoint()
        result = await case_executor(
            expected,
            config.campaign_plans[index],
            _case_root(root, index),
            token,
        )
    except TurnCancelled:
        return CodingEvalSuiteCaseRunResult(case_id=expected.case_id, reason="cancelled")
    # 端口返回的对象重新走一遍严格解析，不信任它的类型与内容。
    try:
        result = CodingEvalSuiteCaseRunResult.model_validate_json(
            result.model_dump_json(), strict=True
        )
    except (AttributeError, ValueError):
        raise KernelError("eval_suite_case_result_invalid", "Suite Case执行结果无效") from None
    if result.case_id != expected.case_id:
        raise KernelError("eval_suite_case_mismatch", "Suite Case执行结果身份不匹配")
    return result


def _commit_case_report(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
    completed: list[CodingEvalSuiteCaseReport],
    result: CodingEvalSuiteCaseRunResult,
    index: int,
    known_units: int,
    fail: Fault,
) -> tuple[CodingEvalSuiteExecutionState, int, bool]:
    """先写 Case 报告，再推进进度账本。

    证据先于状态：宿主在两步之间崩溃时，下次进入由`_reconcile_prefix`按 Case 报告补齐账本。

    流程：
    1. 核对 Case 报告属于第`index`个 Case 与其 Campaign 计划；
    2. 写入`case-report.json`，然后触发注入点`suite.after_case_evidence`；
    3. 累加该 Case 的已知金额，把账本的完成前缀推进到包含该 Case、清空当前 Case 并写盘，然后触发
       注入点`suite.after_case_state`。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        state: 当前账本。
        completed: 已完成的 Case 报告列表，原地追加本 Case 的报告。
        result: Case 端口返回的完成结果，必须带报告。
        index: Case 下标，从 0 开始。
        known_units: 本 Case 之前的累计已知金额，单位为 10^-18 个货币单位。
        fail: 故障注入回调。

    Returns:
        三元组：推进后的账本、包含本 Case 的累计已知金额、本 Case 的成本是否完整。

    Raises:
        KernelError: 报告与计划不符时为`eval_suite_case_mismatch`；币种不符时为
            `eval_suite_cost_invalid`；写盘失败时错误码见`report`模块的写函数。
    """
    assert result.report is not None
    _require_case_report(result.report, config.plan.cases[index], config, index)
    write_eval_suite_case_report(
        _case_root(root, index) / _CASE_REPORT_FILE,
        result.report,
    )
    fail("suite.after_case_evidence")
    completed.append(result.report)
    case_units, case_cost_complete = _case_cost(result.report, config.fee_stop_currency)
    known_units += case_units
    state = state.model_copy(
        update={
            "completed_case_ids": tuple(
                case.case_id for case in config.plan.cases[: len(completed)]
            ),
            "current_case_id": None,
            "known_cost_amount": format_amount(known_units),
            "updated_at": utc_now(),
        }
    )
    write_eval_suite_execution_state(root / _STATE_FILE, state)
    fail("suite.after_case_state")
    return state, known_units, case_cost_complete


def _publish_suite_report(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    state: CodingEvalSuiteExecutionState,
    completed: list[CodingEvalSuiteCaseReport],
    fail: Fault,
) -> CodingEvalSuiteRunReport:
    """由全部 Case 报告生成并发布 Suite 报告，再把账本标为完成。

    先写`suite-report.json`并触发注入点`suite.after_report`，再写`completed`账本；宿主在两步之间
    崩溃时，下次进入由`_recover_published_report`补写完成状态。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        state: 当前账本。
        completed: 全部 Case 报告，按计划顺序排列。
        fail: 故障注入回调。

    Returns:
        原因为`completed`、`report_published`为真的结果。

    Raises:
        KernelError: 生成报告失败时错误码见`suite.build_coding_eval_suite_report_from_cases`；
            写盘失败时错误码见`report`模块的写函数。
    """
    report = build_coding_eval_suite_report_from_cases(config.plan, tuple(completed))
    write_eval_suite_report(root / _REPORT_FILE, report)
    fail("suite.after_report")
    state = state.model_copy(
        update={
            "status": "completed",
            "current_case_id": None,
            "stop_reason": None,
            "report_sha256": eval_suite_report_sha256(report),
            "updated_at": utc_now(),
        }
    )
    write_eval_suite_execution_state(root / _STATE_FILE, state)
    return _run_report(config, state, "completed", published=True)


async def _execute_remaining_cases(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    case_executor: SuiteCaseExecutor,
    token: CancelToken,
    fail: Fault,
    state: CodingEvalSuiteExecutionState,
    completed: list[CodingEvalSuiteCaseReport],
    known_units: int,
) -> CodingEvalSuiteRunReport:
    """从第一个未完成的 Case 起顺序执行剩余 Case，全部完成后发布 Suite 报告。

    每个 Case：标为`running`并写盘；调用 Case 端口；端口返回非完成原因时以该原因停止，当前 Case
    保留为该 Case；完成时先写 Case 报告再推进账本；然后做边界检查，需要停止时返回停止结果。

    Args:
        root: Suite 运行根目录。
        config: 本次执行配置。
        case_executor: Case 端口。
        token: 取消令牌。
        fail: 故障注入回调。
        state: 已补齐并通过边界检查的账本。
        completed: 已完成的 Case 报告列表，原地追加。
        known_units: 已完成 Case 的累计已知金额，单位为 10^-18 个货币单位。

    Returns:
        停止结果，或 Suite 报告发布后的完成结果。

    Raises:
        KernelError: 错误码见`_invoke_case`、`_commit_case_report`与`_publish_suite_report`。
    """
    for index in range(len(completed), len(config.plan.cases)):
        expected = config.plan.cases[index]
        state = _running_state(root, state, expected.case_id)
        # Case 端口执行期间的取消被转换为`cancelled`结果，其他异常原样传出。
        result = await _invoke_case(root, config, case_executor, token, index)
        if result.reason != "completed":
            return _stop(
                root,
                config,
                state,
                result.reason,
                current_case_id=expected.case_id,
            )
        state, known_units, cost_complete = _commit_case_report(
            root,
            config,
            state,
            completed,
            result,
            index,
            known_units,
            fail,
        )
        # Case 之间的边界检查：本 Case 成本不完整或费用达到停止线时停止。
        stopped = _boundary_stop(
            root,
            config,
            state,
            known_units=known_units,
            all_costs_complete=cost_complete,
            completed_count=len(completed),
        )
        if stopped is not None:
            return stopped
    return _publish_suite_report(root, config, state, completed, fail)


async def _run_locked_suite(
    root: Path,
    config: CodingEvalSuiteRunConfig,
    case_executor: SuiteCaseExecutor,
    token: CancelToken,
    resume: bool,
    fail: Fault,
    execution_binding_sha256: str | None,
) -> CodingEvalSuiteRunReport:
    """在持有单写者锁的前提下，核对已落盘的事实并继续执行 Suite。

    流程：
    1. 写入或核对`suite-plan.json`（注入点`suite.after_plan`），创建或核对 Case 目录；
    2. 读取或新建进度账本（注入点`suite.after_state`），核对它属于本次配置；
    3. 用 Case 报告的连续前缀核对并补齐账本；
    4. `suite-report.json`已存在时从 Case 报告重建并核对，补写完成状态后返回，不调用 Case 端口；
    5. 账本为`completed`却没有报告时拒绝；账本为`stopped`且未要求恢复时原样返回原停止原因；
    6. 做一次边界检查，需要停止时返回；
    7. 从第一个未完成的 Case 继续执行。

    Args:
        root: 已核对为 0700 的 Suite 运行根目录。
        config: 已严格重新解析的执行配置。
        case_executor: Case 端口。
        token: 取消令牌。
        resume: 为真时`stopped`账本可以继续执行；为假时直接返回原停止原因。
        fail: 故障注入回调。
        execution_binding_sha256: 可选的宿主绑定摘要。

    Returns:
        本次进入结束时的结果。

    Raises:
        KernelError: 账本为`completed`却缺少报告时为`eval_suite_report_mismatch`；其余错误码见各步骤
            调用的函数。
    """
    # 1. 计划与 Case 目录。
    _require_plan(root / _PLAN_FILE, config)
    fail("suite.after_plan")
    _prepare_case_roots(root, len(config.plan.cases))
    # 2. 进度账本。
    state = _load_or_create_state(root, config, execution_binding_sha256)
    fail("suite.after_state")
    _require_state(state, config, execution_binding_sha256)
    # 3. 用 Case 证据补齐账本；4. 已发布报告直接恢复。
    state, completed, known_units, all_costs_complete = _reconcile_prefix(root, config, state)
    recovered = _recover_published_report(root, config, state, completed)
    if recovered is not None:
        return recovered
    # 5. 完成状态必须有报告；停止状态只有显式恢复才继续。
    if state.status == "completed":
        raise KernelError("eval_suite_report_mismatch", "Suite完成状态缺少报告")
    if state.status == "stopped" and not resume:
        assert state.stop_reason is not None
        return _run_report(config, state, state.stop_reason)
    # 6. 继续之前先做一次边界检查（成本未知或费用已达停止线时再次停止）。
    stopped = _boundary_stop(
        root,
        config,
        state,
        known_units=known_units,
        all_costs_complete=all_costs_complete,
        completed_count=len(completed),
    )
    if stopped is not None:
        return stopped
    # 7. 执行剩余 Case。
    return await _execute_remaining_cases(
        root,
        config,
        case_executor,
        token,
        fail,
        state,
        completed,
        known_units,
    )


async def run_coding_eval_suite(
    config: CodingEvalSuiteRunConfig,
    case_executor: SuiteCaseExecutor,
    *,
    cancel: CancelToken | None = None,
    resume: bool = False,
    fault: Fault | None = None,
    execution_binding_sha256: str | None = None,
) -> CodingEvalSuiteRunReport:
    """顺序执行固定Case；崩溃只重入当前Case，停止状态必须显式恢复。

    同一运行根目录同时只允许一个执行宿主。宿主在`running`状态下崩溃后，再次调用不需要`resume`：
    执行器重入当前 Case，Case 端口以原 Run ID 从 Session 事实恢复。状态机与停止原因见 Evals 模块设计
    第 8 节。

    流程：
    1. 把配置导出后按严格模式重新解析，并校验可选的宿主绑定摘要；
    2. 创建或核对 0700 的运行根目录，取得`.suite.lock`非阻塞独占锁；
    3. 在锁内执行`_run_locked_suite`：核对计划、账本与已落盘证据，然后继续执行或返回已有结论。
    锁在返回或抛出异常时释放。

    Args:
        config: Suite 执行配置。
        case_executor: Case 端口，按计划顺序逐个调用。
        cancel: 取消令牌；为`None`时使用一个不会被取消的新令牌。在 Case 执行中触发时，Suite 停止为
            `cancelled`，保留已完成前缀与已知金额。
        resume: 为真时继续执行`stopped`状态的 Suite；为假时对`stopped`状态只返回原停止原因。
        fault: 故障注入回调，测试用来在落盘窗口之后模拟崩溃；为`None`时不注入。
        execution_binding_sha256: 可选的宿主或 Provider 配置摘要，64 位小写十六进制；提供后它进入
            执行指纹，摘要变化的重开被拒绝。为`None`表示不绑定，离线 Suite 不传。

    Returns:
        本次进入结束时的结果：`completed`表示 Suite 报告已发布，其余原因表示停止。

    Raises:
        KernelError: 配置或绑定摘要无效时为`eval_suite_config_invalid`；运行根目录不安全时为
            `eval_suite_work_root_invalid`；已有活跃宿主时为`eval_suite_busy`；锁文件不可用时为
            `eval_suite_lock_invalid`；计划、账本、证据或报告与固定配置不一致时为对应的`*_mismatch`
            或证据类错误码。存储故障与 Case 端口抛出的其他异常原样传出，不写停止状态。
    """

    # 1. 配置导出后按严格模式重新解析，宿主绑定摘要必须是 64 位小写十六进制。
    try:
        config = CodingEvalSuiteRunConfig.model_validate_json(config.model_dump_json(), strict=True)
    except ValueError:
        raise KernelError("eval_suite_config_invalid", "Suite执行配置无效") from None
    if execution_binding_sha256 is not None and not re.fullmatch(
        r"[0-9a-f]{64}", execution_binding_sha256
    ):
        raise KernelError("eval_suite_config_invalid", "Suite执行绑定摘要无效")
    # 2. 运行根目录必须是 0700 且不是符号链接，然后以非阻塞方式取得单写者锁。
    root = Path(config.work_root)
    ensure_private_directory(
        root,
        error_code="eval_suite_work_root_invalid",
        label="Suite私有运行目录",
    )
    with exclusive_execution_lock(
        root,
        _LOCK_FILE,
        busy_code="eval_suite_busy",
        invalid_code="eval_suite_lock_invalid",
        label="Suite",
    ):
        return await _run_locked_suite(
            root,
            config,
            case_executor,
            cancel or CancelToken(),
            resume,
            fault or _fault,
            execution_binding_sha256,
        )
