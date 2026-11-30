"""Task Pack Case经正式Agent、Trusted Action、Campaign与Suite端口执行。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Never
from uuid import UUID, uuid5

from harnessix.agent.runtime import AgentRuntime
from harnessix.domain.cancellation import CancelToken
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome, utc_now
from harnessix.models.contracts import ModelProvider
from harnessix.observability import NoOpObservability, Observability
from harnessix.product_config.action_contracts import build_product_action_config
from harnessix.product_config.action_runtime import open_default_product_action_runtime
from harnessix.product_config.agent_context import build_product_agent_context
from harnessix.product_config.coding_tool_view import CodingWorkflowToolView
from harnessix.product_config.process_action import decode_run_profile
from harnessix.product_config.state_backup.files import PrivateStateTree
from harnessix.product_config.state_owner.owner import product_state_owner
from harnessix.product_config.workspace_patch_review import decode_workspace_patch_input
from harnessix.secrets.publication import SecretPublicationScope
from harnessix.thread.approvals import remaining_seconds
from harnessix.thread.models import (
    TERMINAL_TURNS,
    ItemStatus,
    Thread,
    ToolCallContent,
    TrustedActionApprovalRequestContent,
    Turn,
    TurnStatus,
)
from harnessix.thread.reducer import get_turn
from harnessix.tools.runtime import CodingToolRuntime
from harnessix_evals.contracts import (
    CodingEvalEnvironment,
    CodingEvalReport,
    CodingEvalRunState,
)
from harnessix_evals.execution_fs import (
    path_present,
)
from harnessix_evals.git_evidence import collect_git_evidence
from harnessix_evals.grader import grade_coding_eval
from harnessix_evals.report import (
    eval_report_sha256,
    read_eval_report,
    write_eval_report,
)
from harnessix_evals.run_state import read_eval_run_state, write_eval_run_state
from harnessix_evals.task_pack import (
    LoadedCodingEvalTaskPack,
    build_task_pack_product_profile,
)
from harnessix_evals.task_pack_contracts import CodingEvalTaskPackCase
from harnessix_evals.task_pack_materializer import (
    MaterializedCodingEvalTaskPackCase,
    materialize_task_pack_case,
)
from harnessix_evals.task_pack_observations import profile_observations as _profile_observations
from harnessix_evals.task_pack_publication import (
    TaskPackHistoryReadControl,
    TaskPackPublicationOwner,
    open_task_pack_publication,
)

# Provider 工厂：参数是（Case，Run ID），返回一个异步上下文管理器，进入时得到本次 Trial 使用的模型
# Provider，退出时释放它。只有在 Session 历史认证通过、且需要驱动 Turn 时才会被调用；同一个 Provider
# 也用于 Compaction 摘要请求。离线 Suite 传入录制的 Provider。
TaskPackProviderFactory = Callable[
    [CodingEvalTaskPackCase, UUID], AbstractAsyncContextManager[ModelProvider]
]
# 故障注入回调：在落盘窗口之后以固定的注入点名称调用一次，测试借它在指定位置模拟宿主崩溃。
Fault = Callable[[str], None]

# Run 目录里的运行状态文件名。
_RUN_STATE_FILE = "run-state.json"
# Run 目录里的单次报告文件名。
_RUN_REPORT_FILE = "report.json"
# 派生`execution_workspace_id`的 UUID5 命名空间：同一 Run ID 总是得到同一个 Workspace 身份。
_WORKSPACE_NAMESPACE = UUID("4a82127c-3d31-4c92-8981-9a1f47f2ff39")
# 固定审批策略回复审批时使用的决定人；Suite 的 Transcript 证据把它的决定计为自动决定。
_AUTOMATED_APPROVAL_ACTOR = "harnessix-eval-runner"


def _fault(_: str) -> None:
    """默认的故障注入回调，不做任何事。

    Args:
        _: 注入点名称，被忽略。
    """
    return None


class _NoSecrets:
    """离线Task Pack Profile不允许解析任何Secret。"""

    def resolve(self, name: str) -> Never:
        """拒绝解析任何 Secret。

        Args:
            name: 被请求的 Secret 名称，写进错误消息。

        Raises:
            KernelError: 总是抛出，错误码`eval_task_pack_secret_denied`。
        """
        raise KernelError("eval_task_pack_secret_denied", f"Task Pack禁止Secret：{name}")


@dataclass(frozen=True, slots=True)
class TaskPackCodingEvalResult:
    """一个Task Pack Trial的完整内部证据，不作为公开报告序列化。

    由`run_task_pack_coding_eval`或重新装载已完成 Run 时创建，交给 Case 执行器组成 Campaign 证据；
    实例不可变。

    Attributes:
        state: `completed`运行状态。
        report: 单次报告。
        turn: 从已认证 Session 历史读取的终态 Turn。
        workspace: Run 的 Workspace 目录，可能含 Agent 的未提交修改。
    """

    state: CodingEvalRunState
    report: CodingEvalReport
    turn: Turn
    workspace: Path


def _request_turn(thread: Thread, request_id: str) -> Turn | None:
    """在 Thread 里找到本 Run 计划的 Turn。

    一个 Run 只允许一个 Turn，请求 ID 固定为`coding-eval:<run_id>`。

    Args:
        thread: Run 里唯一的 Thread。
        request_id: 计划的请求 ID。

    Returns:
        请求 ID 相等的唯一 Turn；Thread 里还没有任何 Turn 时返回`None`。

    Raises:
        KernelError: 有多个 Turn 使用该请求 ID，或 Thread 里有其他请求 ID 的 Turn 时抛出，错误码
            `eval_run_projection_invalid`。
    """
    matches = tuple(turn for turn in thread.turns if turn.request_id == request_id)
    if len(matches) > 1:
        raise KernelError("eval_run_projection_invalid", "Task Pack请求绑定多个Turn")
    if matches:
        return matches[0]
    if thread.turns:
        raise KernelError("eval_run_projection_invalid", "Task Pack Session包含非计划Turn")
    return None


def _pending_approval(turn: Turn) -> TrustedActionApprovalRequestContent | None:
    """取出 Turn 里唯一一个尚未决定的 Trusted Action 审批请求。

    Args:
        turn: 处于等待审批状态的 Turn。

    Returns:
        Item 状态为`started`且没有决定的审批请求；没有时返回`None`。

    Raises:
        KernelError: 同时有多个待审批请求时抛出，错误码`eval_approval_projection_invalid`。
    """
    pending = tuple(
        item.content
        for item in turn.items
        if item.status is ItemStatus.STARTED
        and isinstance(item.content, TrustedActionApprovalRequestContent)
        and item.content.decision is None
    )
    if len(pending) > 1:
        raise KernelError("eval_approval_projection_invalid", "Task Pack存在多个待审批Action")
    return pending[0] if pending else None


def _approval_call(turn: Turn, approval: TrustedActionApprovalRequestContent) -> ToolCallContent:
    """找到审批请求对应的工具调用。

    Args:
        turn: 当前 Turn。
        approval: 待审批的请求。

    Returns:
        调用 ID 与审批相同、状态为`completed`的唯一工具调用。

    Raises:
        KernelError: 找不到或找到多个时抛出，错误码`eval_approval_projection_invalid`。
    """
    calls = tuple(
        item.content
        for item in turn.items
        if item.status is ItemStatus.COMPLETED
        and isinstance(item.content, ToolCallContent)
        and item.content.call_id == approval.call_id
    )
    if len(calls) != 1:
        raise KernelError("eval_approval_projection_invalid", "Task Pack审批缺少唯一工具调用")
    return calls[0]


def _require_failed_baseline(turn: Turn, case: CodingEvalTaskPackCase) -> None:
    """要求同一 Turn 里已有可信且失败的固定 Profile 基线，才允许批准写入。

    写审批只接受同一Turn中可信且失败的固定Profile基线。

    Args:
        turn: 当前 Turn。
        case: 当前 Case。

    Raises:
        KernelError: 没有基线观测或基线通过时为`eval_failed_baseline_required`；
            固定 Profile 调用缺少可信终态时为`eval_baseline_invalid`。
    """

    baseline, _ = _profile_observations(turn, case)
    if not baseline or baseline[0].passed:
        raise KernelError(
            "eval_failed_baseline_required",
            "Task Pack要求修改前先运行固定Profile并观察失败基线",
        )


def _require_allowed_approval(
    turn: Turn,
    approval: TrustedActionApprovalRequestContent,
    case: CodingEvalTaskPackCase,
) -> str:
    """按固定审批边界判断一个待审批请求能否批准，并返回请求的类别。

    规则：
    1. 工具是`run_profile.<profile_id>`：审批呈现类型必须是`process`，参数必须能被产品解码器按“无
       选择器”（`none`）策略解码，满足时返回`profile`；
    2. 工具是`apply_patch_batch`且呈现类型是`patch_batch`：参数必须能被产品解码器解码；修改的文件数
       不超过`max_changed_files`，路径都在`allowed_changed_paths`内，没有删除操作；
       同一 Turn 里必须已有可信且失败的基线检查，满足时返回`patch`；
    3. 其他工具一律拒绝。

    Args:
        turn: 当前 Turn。
        approval: 待审批的请求。
        case: 当前 Case，提供 Profile 与任务边界。

    Returns:
        `profile`或`patch`。

    Raises:
        KernelError: 不满足第 1 到 3 条时为`eval_approval_denied`；缺少失败基线时为
            `eval_failed_baseline_required`；找不到对应调用时为`eval_approval_projection_invalid`；
            基线观测缺少可信终态时为`eval_baseline_invalid`。
    """
    call = _approval_call(turn, approval)
    profile_tool = f"run_profile.{case.profile_id}"
    # 1. 固定检查 Profile：只批准产品解码器认可的无选择器调用。
    if call.tool == profile_tool:
        if approval.presentation != "process":
            raise KernelError("eval_approval_denied", "Task Pack只批准固定无参数检查Profile")
        try:
            # 产品Schema允许省略selectors；用同一正式解码器落实空默认值和零选择器策略。
            # 不按原始JSON字段名单判断语义，也不允许额外程序、环境或其他Profile。
            decode_run_profile(case.profile_id, "none", call.arguments)
        except ValueError:
            raise KernelError(
                "eval_approval_denied", "Task Pack只批准固定无参数检查Profile"
            ) from None
        return "profile"
    # 2. Workspace Patch：只批准受限路径内、不删除、数量不超限的修改，且必须先观察到失败基线。
    if call.tool != "apply_patch_batch" or approval.presentation != "patch_batch":
        raise KernelError("eval_approval_denied", "Task Pack只批准固定Profile和受限Workspace Patch")
    try:
        proposal = decode_workspace_patch_input(call.arguments)
    except KernelError:
        raise KernelError("eval_approval_denied", "Task Pack Patch参数不符合正式合同") from None
    paths = tuple(sorted(item.path for item in proposal.files))
    if (
        len(paths) > case.task.max_changed_files
        or not set(paths) <= set(case.task.allowed_changed_paths)
        or any(item.operation == "delete" for item in proposal.files)
    ):
        raise KernelError("eval_approval_denied", "Task Pack Patch超出任务允许变更边界")
    _require_failed_baseline(turn, case)
    return "patch"


def _approval_decision(
    turn: Turn,
    approval: TrustedActionApprovalRequestContent,
    case: CodingEvalTaskPackCase,
) -> tuple[str, ApprovalDecision]:
    """按固定审批边界给出审批决定。

    固定策略拒绝经原Runtime持久结算；身份/投影错误仍中止，不扩大允许项。决定人固定为
    `harnessix-eval-runner`。

    Args:
        turn: 当前 Turn。
        approval: 待审批的请求。
        case: 当前 Case。

    Returns:
        二元组（类别，审批决定）：批准时类别为`profile`或`patch`；请求超出固定边界或缺少失败基线时
        类别为`rejected`，决定为拒绝并附带原因。

    Raises:
        KernelError: `eval_approval_denied`与`eval_failed_baseline_required`以外的错误原样传出，例如
            `eval_approval_projection_invalid`与`eval_baseline_invalid`；Trial 因此中止。
    """
    try:
        kind = _require_allowed_approval(turn, approval, case)
    except KernelError as error:
        if error.code == "eval_failed_baseline_required":
            reason = "Task Pack要求修改前先运行固定Profile并观察失败基线"
        elif error.code == "eval_approval_denied":
            reason = "Task Pack固定审批边界拒绝该请求"
        else:
            raise
        return "rejected", ApprovalDecision(
            outcome=ApprovalOutcome.REJECTED,
            actor=_AUTOMATED_APPROVAL_ACTOR,
            reason=reason,
        )
    return kind, ApprovalDecision(
        outcome=ApprovalOutcome.APPROVED,
        actor=_AUTOMATED_APPROVAL_ACTOR,
        reason="Task Pack固定边界内的自动评测审批",
    )


async def _await_cancel[T](operation: Awaitable[T], cancel: CancelToken) -> T:
    """在取消令牌的控制下等待一个异步操作。

    Args:
        operation: 要等待的操作，通常是 Agent Runtime 的调用。
        cancel: 取消令牌。

    Returns:
        操作的结果。

    Raises:
        TurnCancelled: 取消令牌在等待期间触发时由令牌抛出。
    """
    return await cancel.run(operation)


async def _drive_turn(
    runtime: AgentRuntime,
    owner: TaskPackPublicationOwner,
    case: CodingEvalTaskPackCase,
    workspace: Path,
    run_id: UUID,
    cancel: CancelToken,
    fault: Fault,
) -> tuple[UUID, Turn]:
    """创建或续跑本 Run 的唯一 Turn，直到它进入终态，期间按固定策略自动回复审批。

    流程：
    1. 认证 Session 历史：没有 Thread 时以 Workspace 创建一个（注入
       点`task_pack_runner.after_thread`），已有 Thread 时其 Workspace 必须是本 Run 的 Workspace；
    2. 找到请求 ID 为`coding-eval:<run_id>`的 Turn；没有时以任务的 Prompt 与预算创建并运行它（注入点
       `task_pack_runner.after_turn`）；
    3. 循环直到 Turn 进入终态：每轮先检查取消；Turn 剩余时间不大于 0 时交给 Runtime 续跑并收尾；等待
       审批时按`_approval_decision`回复（注入点`task_pack_runner.after_<类别>_approval`）再续跑，
       没有待审批请求时直接续跑；处于`accepted`、`executing_tools`或`waiting_action`时续跑；
       其他非终态拒绝。

    Args:
        runtime: 已装配好的 Agent Runtime。
        owner: 当前 Run 的认证宿主。
        case: 当前 Case。
        workspace: Run 的 Workspace 目录。
        run_id: Run ID。
        cancel: 取消令牌。
        fault: 故障注入回调。

    Returns:
        二元组（Thread ID，终态 Turn）。

    Raises:
        KernelError: Thread 的 Workspace 不符、Turn 投影异常或 Turn 停在不可续跑的状态时为
            `eval_run_projection_invalid`；审批投影异常时为`eval_approval_projection_invalid`；
            其余错误码见 Agent Runtime 与`_approval_decision`。
        TurnCancelled: 取消令牌已触发时抛出。
    """
    # Runtime 入口可能已恢复开放 Turn；这是新的只读阶段，不沿用入口前的旧投影。
    thread = await owner.authenticated_single_thread(TaskPackHistoryReadControl.begin(cancel))
    # 1. 取得或创建本 Run 唯一的 Thread。
    if thread is None:
        thread = await runtime.create_thread(str(workspace))
        thread_id = thread.thread_id
        fault("task_pack_runner.after_thread")
    else:
        thread_id = thread.thread_id
        if thread.workspace != str(workspace):
            raise KernelError("eval_run_projection_invalid", "Task Pack Thread与Workspace不一致")
    # 2. 取得或创建本 Run 唯一的 Turn。
    request_id = f"coding-eval:{run_id}"
    turn = _request_turn(thread, request_id)
    if turn is None:
        turn = await _await_cancel(
            runtime.run_turn(
                thread_id,
                case.task.prompt,
                request_id=request_id,
                budget=case.task.budget,
            ),
            cancel,
        )
        fault("task_pack_runner.after_turn")
    assert turn is not None

    # 3. 推进到终态：超时收尾、自动回复审批、续跑可恢复状态。
    while turn.status not in TERMINAL_TURNS:
        cancel.checkpoint()
        if remaining_seconds(turn) <= 0:
            turn = await _await_cancel(runtime.resume_turn(thread_id, turn.turn_id), cancel)
            continue
        if turn.status is TurnStatus.WAITING_APPROVAL:
            approval = _pending_approval(turn)
            if approval is None:
                turn = await _await_cancel(runtime.resume_turn(thread_id, turn.turn_id), cancel)
                continue
            kind, decision = _approval_decision(turn, approval, case)
            turn = await _await_cancel(
                runtime.reply_approval(
                    thread_id,
                    turn.turn_id,
                    approval.approval_id,
                    fingerprint=approval.request_fingerprint,
                    decision=decision,
                ),
                cancel,
            )
            fault(f"task_pack_runner.after_{kind}_approval")
            turn = await _await_cancel(runtime.resume_turn(thread_id, turn.turn_id), cancel)
            continue
        if turn.status in {
            TurnStatus.ACCEPTED,
            TurnStatus.EXECUTING_TOOLS,
            TurnStatus.WAITING_ACTION,
        }:
            turn = await _await_cancel(runtime.resume_turn(thread_id, turn.turn_id), cancel)
            continue
        raise KernelError("eval_run_projection_invalid", "Task Pack Turn停留在不可恢复状态")
    return thread_id, turn


def _require_completed_trial(
    state: CodingEvalRunState,
    report: CodingEvalReport,
    turn: Turn,
    case: CodingEvalTaskPackCase,
    environment: CodingEvalEnvironment,
    expected_run_id: UUID,
) -> None:
    """核对已完成 Run 的运行状态、单次报告与 Session 里的 Turn 互相一致。

    逐项比较：运行状态为`completed`；状态与报告的 Run ID、任务身份等于 Case；状态与报告 Git 证据里的
    基线提交与基线树摘要等于任务仓库声明；两者的环境等于`environment`；状态绑定了 Thread，
    Turn ID 等于 Session 里的 Turn；报告摘要等于报告的实际摘要；基线观测与开始时间在状态与报告之间一
    致。

    Args:
        state: Run 目录里的运行状态。
        report: Run 目录里的单次报告。
        turn: 从已认证 Session 历史读取的 Turn。
        case: 当前 Case。
        environment: 计划里的执行环境身份。
        expected_run_id: 期望的 Run ID。

    Raises:
        KernelError: 任一项不相等时抛出，错误码`eval_run_mismatch`。
    """
    repository = case.task.repository
    observed = (
        state.status,
        state.run_id,
        report.run_id,
        state.task_id,
        report.task_id,
        state.task_version,
        report.task_version,
        state.task_fingerprint,
        report.task_fingerprint,
        state.baseline_revision,
        state.baseline_tree_sha256,
        report.git.baseline_revision,
        report.git.baseline_tree_sha256,
        state.environment,
        report.environment,
        state.thread_id is not None,
        state.turn_id,
        state.report_sha256,
        state.baseline_observations,
        report.started_at,
    )
    expected = (
        "completed",
        expected_run_id,
        expected_run_id,
        case.task.task_id,
        case.task.task_id,
        case.task.task_version,
        case.task.task_version,
        case.task.fingerprint,
        case.task.fingerprint,
        repository.source_revision,
        repository.baseline_tree_sha256,
        repository.source_revision,
        repository.baseline_tree_sha256,
        environment,
        environment,
        True,
        turn.turn_id,
        eval_report_sha256(report),
        report.baseline_observations,
        state.started_at,
    )
    if observed != expected:
        raise KernelError("eval_run_mismatch", "Task Pack运行状态、报告或Session不一致")


async def _load_completed_run(
    run_root: Path,
    case: CodingEvalTaskPackCase,
    environment: CodingEvalEnvironment,
    expected_run_id: UUID,
    *,
    publication_scope: SecretPublicationScope | None = None,
    owner: TaskPackPublicationOwner | None = None,
    history_read: TaskPackHistoryReadControl | None = None,
) -> TaskPackCodingEvalResult:
    """重新装载一个已完成的 Run：读取运行状态与报告，并从已认证的 Session 历史读出 Turn。

    流程：
    1. 没有传入认证宿主时，以只允许已有 Session 的方式打开一个，再递归调用本函数；
    2. 复核宿主并检查只读认证阶段；读取`run-state.json`与`report.json`；
    3. 运行状态必须绑定 Thread 与 Turn；读取并认证该 Thread 的历史，取出 Turn；
    4. 核对三者一致。

    Args:
        run_root: Run 目录。
        case: 当前 Case。
        environment: 计划里的执行环境身份。
        expected_run_id: 期望的 Run ID。
        publication_scope: 打开 Session 时使用的公开输出保护 Scope；为`None`时使用空 Scope。只在需要
            自行打开宿主时使用。
        owner: 已打开的认证宿主；为`None`时在这里打开。
        history_read: 只读认证阶段；为`None`时新建一个不可取消、期限 120 秒的阶段。

    Returns:
        Run 的运行状态、单次报告、Turn 与 Workspace 路径。

    Raises:
        KernelError: 运行状态或报告无效时为`eval_run_state_invalid`或`eval_report_invalid`；
            缺少 Thread 或 Turn、或三者不一致时为`eval_run_mismatch`；打开宿主与认证历史的错误码见
            `task_pack_publication`。
    """
    control = history_read or TaskPackHistoryReadControl.begin(CancelToken())
    if owner is None:
        async with open_task_pack_publication(
            run_root, publication_scope, existing_only=True, history_read=control
        ) as opened:
            return await _load_completed_run(
                run_root, case, environment, expected_run_id, owner=opened, history_read=control
            )
    # 2. 复核宿主后读取 Run 目录里的两份文件。
    owner.require_ready(run_root)
    control.checkpoint(owner)
    state = read_eval_run_state(run_root / _RUN_STATE_FILE)
    report = read_eval_report(run_root / _RUN_REPORT_FILE)
    if state.thread_id is None or state.turn_id is None:
        raise KernelError("eval_run_mismatch", "Task Pack完成状态缺少Thread或Turn")
    # 3. 从已认证的 Session 历史读出 Turn，4. 并核对三者一致。
    history = await owner.authenticated_thread_history(state.thread_id, control)
    turn = get_turn(history.thread, state.turn_id)
    _require_completed_trial(state, report, turn, case, environment, expected_run_id)
    return TaskPackCodingEvalResult(state, report, turn, run_root / "workspace")


async def _completed_session_turn(
    owner: TaskPackPublicationOwner,
    workspace: Path,
    run_id: UUID,
    *,
    history_read: TaskPackHistoryReadControl | None = None,
) -> tuple[UUID, Turn] | None:
    """从持久Session识别已完成Turn，避免报告窗口恢复时重新打开Provider。

    Args:
        owner: 当前 Run 的认证宿主。
        workspace: Run 的 Workspace 目录。
        run_id: Run ID，用来定位请求 ID 为`coding-eval:<run_id>`的 Turn。
        history_read: 只读认证阶段；为`None`时新建一个不可取消、期限 120 秒的阶段。

    Returns:
        Session 里有本 Run 的终态 Turn 时返回（Thread ID，Turn）；没有 Thread、没有该 Turn 或 Turn
        尚未终止时返回`None`。

    Raises:
        KernelError: Session 里有多个 Thread、Thread 的 Workspace 不符或 Turn 投影异常时为
            `eval_run_projection_invalid`；认证历史的错误码见`task_pack_publication`。
    """

    control = history_read or TaskPackHistoryReadControl.begin(CancelToken())
    thread = await owner.authenticated_single_thread(control)
    if thread is None:
        return None
    if thread.workspace != str(workspace):
        raise KernelError("eval_run_projection_invalid", "Task Pack Thread与Workspace不一致")
    turn = _request_turn(thread, f"coding-eval:{run_id}")
    if turn is None or turn.status not in TERMINAL_TURNS:
        return None
    return thread.thread_id, turn


def _review_findings(case: CodingEvalTaskPackCase) -> tuple[str, ...]:
    """取出 Review 任务必须在最终回答里提到的 Finding ID。

    Args:
        case: 当前 Case。

    Returns:
        Review Oracle 里全部 Finding 的 ID，顺序与 Oracle 相同（已按 ID 排序）；
        非 Review 任务为空元组。
    """
    oracle = case.review_oracle
    return () if oracle is None else tuple(item.finding_id for item in oracle.required_findings)


async def _run_agent(
    loaded: LoadedCodingEvalTaskPack,
    materialized: MaterializedCodingEvalTaskPackCase,
    git_executable: Path,
    container_engine: Path,
    provider_factory: TaskPackProviderFactory,
    token: CancelToken,
    observer: Observability,
    fail: Fault,
    owner: TaskPackPublicationOwner,
    *,
    history_read: TaskPackHistoryReadControl | None = None,
) -> tuple[UUID, Turn]:
    """装配产品主链并驱动本 Run 的 Turn 进入终态。

    只装配产品已有的组件；评测一侧只决定三件事：Action 配置里只登记当前 Case 的一个 Process
    Profile，Secret 来源拒绝任何解析，审批由固定策略自动回复。

    流程：
    1. 复核宿主，先认证全部原有 Session 历史，再创建 Provider、Action 运行时和会主动恢复 Turn 的
       Agent Runtime；
    2. 把 Case 的检查 Profile 投影为产品 Process Profile；
    3. 依次打开 Provider、Coding 工具运行时与产品 Action 运行时；
    4. 核对 Action 网关确实登记了`run_profile.<profile_id>`，没有登记时拒绝，不降级为宿主执行；
    5. 构造产品 Agent 上下文与 Agent Runtime，调用`_drive_turn`。
    退出时按相反顺序关闭全部组件。

    Args:
        loaded: 已加载的 Pack。
        materialized: 已物化的 Run。
        git_executable: Git 可执行文件的路径。
        container_engine: Container Engine 可执行文件的路径。
        provider_factory: Provider 工厂。
        token: 取消令牌。
        observer: 交给 Agent Runtime 的可观测性端口。
        fail: 故障注入回调，同时交给 Agent Runtime。
        owner: 当前 Run 的认证宿主。
        history_read: 只读认证阶段；为`None`时新建一个响应`token`、期限 120 秒的阶段。

    Returns:
        二元组（Thread ID，终态 Turn）。

    Raises:
        KernelError: 固定 Profile 没有登记时为`eval_task_pack_action_unavailable`；
            Profile 投影的错误码见`task_pack.build_task_pack_product_profile`；
            驱动 Turn 的错误码见`_drive_turn`。
        TurnCancelled: 取消令牌已触发时抛出。
    """
    case = materialized.case
    owner.require_ready(materialized.run_root)
    control = history_read or TaskPackHistoryReadControl.begin(token)
    # 先认证全部原历史，后创建 Provider、Action 和会主动恢复 Turn 的 Runtime。
    await owner.authenticated_single_thread(control)
    sessions, artifacts = owner.sessions, owner.artifacts
    # 2. 只登记当前 Case 的一个固定 Process Profile。
    profile = build_task_pack_product_profile(loaded, case.profile_id, container_engine)
    control.checkpoint(owner)
    # 3. 依次打开 Provider、Coding 工具运行时与产品 Action 运行时（Secret 解析一律拒绝）。
    async with provider_factory(case, materialized.manifest.run_id) as provider:
        async with CodingToolRuntime(
            materialized.workspace,
            artifacts=artifacts,
            git_executable=git_executable,
            git_state_directory=materialized.run_root,
            git_output_redaction=owner.scope,
        ) as tools:
            async with open_default_product_action_runtime(
                materialized.run_root,
                materialized.workspace,
                artifacts,
                _NoSecrets(),
                build_product_action_config(process_profiles=(profile,)),
                artifact_workspace_scope=tools.workspace_scope,
                output_redaction=owner.scope,
                root_owner=owner.root_owner,
            ) as actions:
                # Patch网关存在不代表固定容器Profile已通过能力探测。
                # 在AgentRuntime/模型IO之前核对实际注册项，缺失时拒绝，不降级宿主执行。
                if actions.gateway is None or not any(
                    item.name == f"run_profile.{case.profile_id}"
                    for item in actions.gateway.definitions()
                ):
                    raise KernelError(
                        "eval_task_pack_action_unavailable",
                        "Task Pack固定Profile或Workspace Patch能力不可用",
                    )
                # 5. 产品 Agent 上下文与 Agent Runtime，然后驱动 Turn。
                context = build_product_agent_context(tools.workspace_root)
                async with AgentRuntime(
                    sessions,
                    provider,
                    scoped_tools=tools,
                    trusted_actions=actions.gateway,
                    artifacts=artifacts,
                    public_output_protection=owner.scope,
                    observability=observer,
                    fault=fail,
                    async_context=context.context,
                    compaction=context.compaction,
                    summary_provider=provider,
                    model_tool_view=CodingWorkflowToolView(),
                ) as runtime:
                    return await _drive_turn(
                        runtime,
                        owner,
                        case,
                        materialized.workspace,
                        materialized.manifest.run_id,
                        token,
                        fail,
                    )


async def _grade_and_publish(
    materialized: MaterializedCodingEvalTaskPackCase,
    git_executable: Path,
    environment: CodingEvalEnvironment,
    thread_id: UUID,
    turn: Turn,
    token: CancelToken,
    fail: Fault,
    owner: TaskPackPublicationOwner,
) -> TaskPackCodingEvalResult:
    """对终态 Turn 评分，先发布单次报告，再写运行状态。

    流程：
    1. 复核宿主，从 Turn 取得固定 Profile 的基线与最终观测；
    2. 经产品 Git 只读端口采集 Workspace 的 Git 证据；
    3. 评分：开始时间是 Turn 创建时间，完成时间是 Turn 完成时间（没有时取当前时间）；
    4. `report.json`已存在时（写报告之后、写状态之前崩溃）要求它与本次评分完全相等；不存在时写入它
       并触发注入点`task_pack_runner.after_report`；
    5. 构造`completed`运行状态并写入`run-state.json`。
    证据先于状态：任何一步之后崩溃，重开时都能从 Session 事实重新评分并补齐。

    Args:
        materialized: 已物化的 Run。
        git_executable: Git 可执行文件的路径。
        environment: 计划里的执行环境身份。
        thread_id: Run 唯一的 Thread ID。
        turn: 终态 Turn。
        token: 取消令牌，交给 Git 证据采集。
        fail: 故障注入回调。
        owner: 当前 Run 的认证宿主。

    Returns:
        Run 的运行状态、单次报告、Turn 与 Workspace 路径。

    Raises:
        KernelError: 固定 Profile 调用缺少可信终态时为`eval_baseline_invalid`；
            已发布报告与本次评分不同时为`eval_report_mismatch`；Git 证据与文件写入的错误码
            见`git_evidence`、`report`与`run_state`模块。
    """
    owner.require_ready(materialized.run_root)
    # 1. 固定 Profile 的观测，2. Git 证据。
    case = materialized.case
    baseline, final = _profile_observations(turn, case)
    git = await collect_git_evidence(
        materialized.workspace,
        git_executable,
        baseline_revision=materialized.manifest.baseline_revision,
        baseline_tree_sha256=materialized.manifest.baseline_tree_sha256,
        cancel=token,
    )
    owner.require_ready(materialized.run_root)
    # 3. 评分。
    completed_at = turn.completed_at or utc_now()
    report = grade_coding_eval(
        case.task,
        turn,
        run_id=materialized.manifest.run_id,
        environment=environment,
        started_at=turn.created_at,
        completed_at=completed_at,
        baseline_observations=baseline,
        final_observations=final,
        git=git,
        required_review_finding_ids=_review_findings(case),
    )
    # 4. 证据先落盘：已有报告必须与重新评分的结果完全相等。
    report_path = materialized.run_root / _RUN_REPORT_FILE
    owner.require_ready(materialized.run_root)
    if path_present(report_path):
        if read_eval_report(report_path) != report:
            raise KernelError("eval_report_mismatch", "Task Pack已发布报告与Session证据不一致")
    else:
        write_eval_report(report_path, report)
        fail("task_pack_runner.after_report")
    # 5. 最后写运行状态，作为该 Run 已完成的锚点。
    state = CodingEvalRunState(
        run_id=materialized.manifest.run_id,
        task_id=case.task.task_id,
        task_version=case.task.task_version,
        task_fingerprint=case.task.fingerprint,
        baseline_revision=materialized.manifest.baseline_revision,
        baseline_tree_sha256=materialized.manifest.baseline_tree_sha256,
        execution_workspace_id=uuid5(
            _WORKSPACE_NAMESPACE,
            str(materialized.manifest.run_id),
        ),
        status="completed",
        thread_id=thread_id,
        turn_id=turn.turn_id,
        baseline_observations=baseline,
        environment=environment,
        report_sha256=eval_report_sha256(report),
        started_at=turn.created_at,
        updated_at=completed_at,
    )
    owner.require_ready(materialized.run_root)
    write_eval_run_state(materialized.run_root / _RUN_STATE_FILE, state)
    return TaskPackCodingEvalResult(state, report, turn, materialized.workspace)


def _task_pack_run_root(runs_root: Path, run_id: UUID) -> Path:
    """计算 Run 目录的固定地址。

    固定既有运行父目录地址，不因取得 Owner 而创建一个原本不存在的父目录。

    Args:
        runs_root: 存放 Run 目录的父目录，必须已存在。
        run_id: Run ID，作为 Run 目录名。

    Returns:
        `runs_root`的真实路径下名为 Run ID 的子路径（不要求已存在）。

    Raises:
        KernelError: `runs_root`不存在或无法解析时抛出，错误码
            `eval_task_pack_materialization_path_invalid`。
    """
    try:
        return runs_root.resolve(strict=True) / str(run_id)
    except (OSError, RuntimeError):
        raise KernelError(
            "eval_task_pack_materialization_path_invalid", "Task Pack运行根无效"
        ) from None


async def run_task_pack_coding_eval(
    loaded: LoadedCodingEvalTaskPack,
    runs_root: Path,
    git_executable: Path,
    container_engine: Path,
    case_id: str,
    run_id: UUID,
    provider_factory: TaskPackProviderFactory,
    environment: CodingEvalEnvironment,
    cancel: CancelToken | None = None,
    *,
    observability: Observability | None = None,
    fault: Fault | None = None,
    publication_scope: SecretPublicationScope | None = None,
) -> TaskPackCodingEvalResult:
    """执行或从Session事实恢复一个Task Pack Trial；完成后才发布标准Run状态。

    一个 Run 只有一个 Thread 与一个 Turn。任何时刻崩溃后以同样参数重开，都从已落盘的证据与 Session
    事实继续，不重复请求模型。流程与 Evals 模块设计第 6 节一致。

    流程：
    1. 固定 Run 目录地址并取得产品状态 Owner；Run 目录已存在时固定其原目录身份；
    2. 物化 Case，或严格重开已存在的 Run 目录；
    3. 打开认证宿主：已有 Session 状态时只加载原密钥并认证既有历史；
    4. 已有`run-state.json`时只重新装载并核对已完成的 Run（缺少`report.json`时拒绝）；
    5. Session 里已有终态 Turn 时直接评分，否则装配产品主链并驱动 Turn 进入终态；
    6. 评分，先写`report.json`再写`run-state.json`。

    Args:
        loaded: 已加载的内置 Pack；物化与 Profile 投影时都会重新核验。
        runs_root: 存放 Run 目录的已存在父目录（Case 目录下的`runs`）。
        git_executable: Git 可执行文件的路径。
        container_engine: Container Engine 可执行文件的路径。
        case_id: Case ID。
        run_id: Run ID，来自 Campaign 计划。
        provider_factory: Provider 工厂；只有需要驱动 Turn 时才被调用。
        environment: 计划里的执行环境身份，写入报告与运行状态。
        cancel: 取消令牌；为`None`时使用一个不会被取消的新令牌。
        observability: 交给 Agent Runtime 的可观测性端口；为`None`时使用空实现。
        fault: 故障注入回调；为`None`时不注入。
        publication_scope: 打开 Session 时使用的公开输出保护 Scope；为`None`时使用不含任何密钥的
            空 Scope。

    Returns:
        Run 的运行状态、单次报告、终态 Turn 与 Workspace 路径。

    Raises:
        KernelError: 已有活跃宿主时为`product_state_busy`；状态已写而报告缺失或报告不一致时为
            `eval_report_mismatch`；固定 Profile 调用缺少可信终态时为`eval_baseline_invalid`；
            其余错误码见物化、认证宿主、驱动 Turn 与评分各步调用的函数。
        TurnCancelled: 取消令牌已触发时抛出，已落盘的证据保留。
    """

    # 1. 固定 Run 目录地址并取得 Owner；已有 Run 目录时固定其原目录身份，物化前后都要一致。
    token = cancel or CancelToken()
    fail = fault or _fault
    expected_root = _task_pack_run_root(runs_root, run_id)
    with product_state_owner(expected_root) as root_owner, ExitStack() as roots:
        root_owner.require_ready(expected_root)
        # 既有 Run 的原 inode 必须跨固定物化读取保持；新 Run 在创建后取得原目录 FD。
        original_tree = (
            roots.enter_context(PrivateStateTree(expected_root))
            if path_present(expected_root)
            else None
        )
        # 2. 物化或严格重开 Run 目录。
        materialized = materialize_task_pack_case(
            loaded,
            runs_root,
            git_executable,
            case_id,
            run_id,
        )
        root_owner.require_ready(materialized.run_root)
        if original_tree is not None:
            original_tree.checkpoint()
        case = materialized.case
        run_root = materialized.run_root
        state_path = run_root / _RUN_STATE_FILE
        report_path = run_root / _RUN_REPORT_FILE
        # 3. 打开认证宿主（已有 Session 时只加载原密钥），整个 Trial 共用一个只读认证阶段。
        history_read = TaskPackHistoryReadControl.begin(token)
        async with open_task_pack_publication(
            run_root, publication_scope, root_owner=root_owner, history_read=history_read
        ) as owner:
            # 4. 已有运行状态：Run 已完成，只重新装载并核对。
            if path_present(state_path):
                if not path_present(report_path):
                    raise KernelError("eval_report_mismatch", "Task Pack完成状态缺少报告")
                return await _load_completed_run(
                    run_root, case, environment, run_id, owner=owner, history_read=history_read
                )
            # 5. Session 里已有终态 Turn 时直接评分，不重新打开 Provider；否则驱动 Agent。
            recovered = await _completed_session_turn(
                owner, materialized.workspace, run_id, history_read=history_read
            )
            if recovered is None:
                thread_id, turn = await _run_agent(
                    loaded,
                    materialized,
                    git_executable,
                    container_engine,
                    provider_factory,
                    token,
                    observability or NoOpObservability(),
                    fail,
                    owner,
                    history_read=history_read,
                )
            else:
                thread_id, turn = recovered
            # 6. 评分并发布报告与运行状态。
            return await _grade_and_publish(
                materialized,
                git_executable,
                environment,
                thread_id,
                turn,
                token,
                fail,
                owner,
            )
