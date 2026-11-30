"""尚未进入Executor的正式拒绝：保留稳定错误并关闭不可再批准的Route。

这里的拒绝都发生在执行器被调用之前，因此可以确定没有效果，调用以`failed`或`cancelled`结束，
Turn继续，而不是按未知效果中断。涉及已有Route时先在Router里关闭它：
- `pending_approval`：以系统身份拒绝（`system.validation`用于准备期拒绝，`system.cancel`用于本轮
  结束），Route迁到`denied`，之后不能再被批准；
- `ready`（已批准未Claim）：经`end_unstarted_plan`以`ready→failed`结束，错误码`action_not_started`。
只有Router里的关闭确实生效后，才返回失败结果。
"""

from __future__ import annotations

import os
from typing import cast

from harnessix.delivery.patch_path_denial import denied_patch_entries
from harnessix.delivery.workspace_patch_errors import (
    WorkspacePatchNoChangeError,
    WorkspacePatchPreconditionError,
    WorkspacePatchPreparationError,
    is_workspace_patch_no_change,
    is_workspace_patch_preparation_error,
    is_workspace_patch_sha_mismatch,
    located_patch_message,
    unapplied_batch_notice,
)
from harnessix.domain.errors import AgentFailure, KernelError
from harnessix.domain.models import ApprovalDecision, ApprovalOutcome, EffectClass
from harnessix.domain.publication import PROTECTION_LIMIT_FAILURES
from harnessix.thread.approvals import remaining_seconds
from harnessix.thread.models import ToolCallContent, ToolResultContent, Turn, TurnStatus
from harnessix.tools.contracts import ReadToolError
from harnessix.trusted_actions.contracts import (
    UNSTARTED_PLAN_CODE,
    ActionRouteSnapshot,
    TrustedToolBinding,
)
from harnessix.trusted_actions.operation_router import end_unstarted_plan
from harnessix.trusted_actions.router import TrustedActionRouter
from harnessix.workspace.contracts import PlatformKind

# 规划期的确定性边界拒绝及其写给模型的英文说明；Router已按固定码表归一，这里不读取内部消息。
_WORKSPACE_PATCH_PLANNING_FAILURES = {
    "delivery_metadata_unsupported": (
        "A file mode in files is not supported on this platform (Windows has no executable "
        "mode); use mode 420"
    ),
    "delivery_path_denied": (
        "A path in files cannot be written by a patch: it is the workspace root, repeats "
        "another entry, or is protected (for example .git, .env, .ssh or id_rsa), or on "
        "Windows is an 8.3 short name such as GIT~1 (use the full name). Fix that path and "
        "resend"
    ),
    "workspace_patch_cwd_unsupported": "apply_patch_batch only runs from the workspace root",
    # create会补建缺失的父目录（POSIX自ADR 0137，Windows自其第2版）；
    # 这个码只剩没有补建能力的端口会出现。
    "workspace_parent_missing": (
        "A parent directory of a path in files does not exist, and on this platform "
        "apply_patch_batch does not create directories. Create the directory with the command "
        "tool (for example mkdir), then resend this call unchanged"
    ),
    "workspace_wrong_file_type": (
        "A path in files passes through an existing entry that is not a directory (for example "
        "a.txt/b.py where a.txt is a file), so nothing can be created below it. Use a path "
        "whose existing parents are directories; missing parent directories are created for you"
    ),
    "workspace_path_denied": (
        "A path in files is not a workspace path. apply_patch_batch only writes files inside "
        "the workspace, addressed relative to its root (for example src/app.py, never an "
        "absolute path, one containing .., or one that goes through a symbolic link); write "
        "files elsewhere, such as temporary directories, with the command tool"
    ),
    "workspace_platform_unsupported": "apply_patch_batch is not supported on this platform",
}


# 产品内置补丁Tool的绑定身份：(来源, 来源ID, Tool名称, 执行器ID)。只有这个Tool的确定性拒绝才
# 投影为可修正的Tool Result；同名的扩展Tool或其他执行器不走这里。
_BUILTIN_PATCH_IDENTITY = (
    "builtin",
    "harnessix.product",
    "apply_patch_batch",
    "product.workspace-patch",
)


def _binding_identity(binding: TrustedToolBinding) -> tuple[str, str, str, str]:
    """取出绑定的(来源, 来源ID, Tool名称, 执行器ID)，用于与内置Tool的身份比较。

    Args:
        binding: Tool绑定。

    Returns:
        四元组(来源, 来源ID, Tool名称, 执行器ID)。
    """
    return (binding.source, binding.source_id, binding.tool, binding.executor_id)


class OfficialWorkspacePatchReview:
    """标记产品内置Patch Review；只有它的预检失败才能关闭计划，下层无需导入产品组合。"""


def workspace_patch_planning_rejection(
    binding: TrustedToolBinding,
    call: ToolCallContent,
    rejection: Exception,
) -> ToolResultContent | None:
    """把内置Patch规划期的确定性边界拒绝投影为可修正Tool Result；其他可信操作与其他异常返回None。

    规划期拒绝发生在Route建立之前，不需要关闭Route；整批没有写入。

    Args:
        binding: 调用的Tool绑定；只有内置补丁Tool（`_BUILTIN_PATCH_IDENTITY`）才转换。
        call: 模型的Tool Call，用于定位出错的文件项与统计文件数。
        rejection: 规划抛出的异常。

    Returns:
        错误码在`_WORKSPACE_PATCH_PLANNING_FAILURES`里时，返回`failed`的Tool Result：说明是定位到
        具体文件项的说明或码表里的通用说明，后接整批未应用的事实；否则为None。
    """

    code = _planning_failure_code(rejection)
    is_builtin_patch = _binding_identity(binding) == _BUILTIN_PATCH_IDENTITY
    if not is_builtin_patch or code not in _WORKSPACE_PATCH_PLANNING_FAILURES:
        return None
    # 码表不含出错的是哪一项（见上）：路径类拒绝按模型所发参数重新定位；整批未应用是确定的事实，
    # 一并告诉模型。
    message = _located_path_denial(code, call) or _WORKSPACE_PATCH_PLANNING_FAILURES[code]
    return ToolResultContent(
        call_id=call.call_id,
        outcome="failed",
        error=AgentFailure(
            code=code, message=f"{message}. {unapplied_batch_notice(_file_count(call))}"
        ),
    )


# 路径类规划拒绝定位到具体文件项之后的改法；定位不到时沿用码表里的通用说明。
_LOCATED_PATH_ADVICE = {
    "delivery_path_denied": (
        "Correct or remove the listed entries and resend the others; a protected file cannot be "
        "written by a patch at all, so if the task needs one, say so in your final answer"
    ),
    "workspace_path_denied": (
        "Correct the listed entries and resend; write files outside the workspace, such as "
        "temporary directories, with the command tool"
    ),
}


def _located_path_denial(code: str, call: ToolCallContent) -> str | None:
    """路径不能写的文件项及其原因；不是路径类拒绝、平台未知或定位不到时为None。

    Args:
        code: 规划失败的公开码。
        call: 模型的Tool Call；从其`files`参数重新定位不能写的文件项。

    Returns:
        “被拒文件项；…”加上`_LOCATED_PATH_ADVICE`里的改法；`code`不是路径类拒绝、当前平台不是
        POSIX或Windows、或一项都定位不到时为None。
    """
    advice = _LOCATED_PATH_ADVICE.get(code)
    platform = {"posix": "posix", "nt": "windows"}.get(os.name)
    if advice is None or platform is None:
        return None
    denied = denied_patch_entries(call.arguments.get("files"), cast(PlatformKind, platform))
    return f"{'; '.join(denied)}. {advice}" if denied else None


def _planning_failure_code(rejection: Exception) -> str | None:
    """规划失败的公开码。POSIX规划按写目标策略观察要写的路径，保护名称（.ssh、.env.*、id_rsa等）
    以ReadToolError("path_denied")失败：它与Delivery层的保护路径同属“这个路径不能写”。
    此前未转换，整轮以runtime_error中断（2026-11-17 NL2RepoBench冒烟：wsgidav新建
    sample_bogo_server.key）。密钥与证书文件自ADR 0172起可写，不再走到这里。

    Args:
        rejection: 规划抛出的异常。

    Returns:
        `KernelError`的错误码；`ReadToolError("path_denied")`映射为`delivery_path_denied`；
        其他异常为None。
    """
    if isinstance(rejection, KernelError):
        return rejection.code
    if isinstance(rejection, ReadToolError) and rejection.code == "path_denied":
        return "delivery_path_denied"
    return None


def _file_count(call: ToolCallContent) -> int:
    """统计补丁调用的文件项数，用于“整批未应用”的说明。

    Args:
        call: 模型的Tool Call。

    Returns:
        参数`files`是列表时为它的长度；否则按1个计。
    """
    files = call.arguments.get("files")
    return len(files) if isinstance(files, list) else 1


def workspace_patch_preparation_rejection(
    router: TrustedActionRouter,
    binding: TrustedToolBinding,
    call: ToolCallContent,
    rejection: Exception,
    route: ActionRouteSnapshot,
    provider: object,
) -> ToolResultContent | None:
    """仅原内置Review的确定性Patch拒绝，关闭原Route后才报告failed。

    步骤：
    1. 只接受三类Patch拒绝的精确类型，且拒绝确由内置规划器给出（`_as_builtin_patch_rejection`）。
    2. 拒绝针对的正是这份待审批的计划，计划绑定的是内置补丁Tool
       （`_is_review_of_builtin_patch`），Review Provider是`OfficialWorkspacePatchReview`。
    3. Router里的计划仍是同一份、仍待审批，且还没有批准检查点（`_is_still_awaiting_approval`）。
    4. 生成写给模型的失败说明（`_patch_rejection_failure`），以`system.validation`身份拒绝计划。
    5. 只有拒绝后Route确实是`denied`且计划未变，才返回失败的Tool Result。

    第1到3步任一不满足时返回None，计划不被关闭，调用方按普通Review错误处理；第5步不满足时
    拒绝已经写入Router，同样返回None。

    Args:
        router: Router。
        binding: 调用的Tool绑定。
        call: 模型的Tool Call。
        rejection: Review Provider抛出的异常。
        route: 处于`pending_approval`的Route投影。
        provider: 抛出异常的Review Provider。

    Returns:
        计划已关闭时为`failed`的Tool Result（错误码与说明见`_patch_rejection_failure`）；
        否则为None。

    Raises:
        KernelError: `router.status`或`router.decide`失败时抛出的错误。
    """

    patch_rejection = _as_builtin_patch_rejection(rejection)
    if patch_rejection is None or not _is_review_of_builtin_patch(patch_rejection, route, binding):
        return None
    if not isinstance(provider, OfficialWorkspacePatchReview):
        return None
    if not _is_still_awaiting_approval(router, route):
        return None
    failure = _patch_rejection_failure(patch_rejection, call)
    plan_id = route.plan.execution.plan_id
    closed = router.decide(
        plan_id,
        ApprovalDecision(
            outcome=ApprovalOutcome.REJECTED,
            actor="system.validation",
            reason=failure.code,
        ),
    )
    if closed.state != "denied" or closed.plan != route.plan:
        return None
    return ToolResultContent(call_id=call.call_id, outcome="failed", error=failure)


# 内置Patch Review会抛出的三类确定性拒绝。
type _PatchReviewRejection = (
    WorkspacePatchPreconditionError | WorkspacePatchNoChangeError | WorkspacePatchPreparationError
)


def _as_builtin_patch_rejection(rejection: Exception) -> _PatchReviewRejection | None:
    """拒绝是三类Patch拒绝之一（按精确类型，不含子类）且确由内置规划器给出时返回它，否则返回None。

    “确由内置规划器给出”由`is_workspace_patch_sha_mismatch`、`is_workspace_patch_no_change`与
    `is_workspace_patch_preparation_error`判定：三者核对实例上的来源标记；标记只由
    `workspace_patch_errors`模块里的构造函数设置，直接实例化异常类得到的实例不带标记。

    Args:
        rejection: Review Provider抛出的异常。

    Returns:
        符合条件时为同一个异常对象；否则为None。
    """
    if (
        type(rejection) is not WorkspacePatchPreconditionError
        and type(rejection) is not WorkspacePatchNoChangeError
        and type(rejection) is not WorkspacePatchPreparationError
    ):
        return None
    if not (
        is_workspace_patch_sha_mismatch(rejection)
        or is_workspace_patch_no_change(rejection)
        or is_workspace_patch_preparation_error(rejection)
    ):
        return None
    return rejection


def _is_review_of_builtin_patch(
    rejection: _PatchReviewRejection, route: ActionRouteSnapshot, binding: TrustedToolBinding
) -> bool:
    """判断拒绝是否针对这份待审批的内置补丁计划。

    条件全部成立才是：拒绝记录的`review_plan_id`等于计划ID；Route处于`pending_approval`；
    计划冻结的绑定就是当前绑定；当前绑定是内置补丁Tool。

    Args:
        rejection: 内置规划器给出的Patch拒绝。
        route: 待审批的Route投影。
        binding: 调用的Tool绑定。

    Returns:
        全部条件成立时为True。
    """
    return (
        rejection.review_plan_id == route.plan.execution.plan_id
        and route.state == "pending_approval"
        and route.plan.binding == binding
        and _binding_identity(binding) == _BUILTIN_PATCH_IDENTITY
    )


def _is_still_awaiting_approval(router: TrustedActionRouter, route: ActionRouteSnapshot) -> bool:
    """判断Router里的这份计划能否由系统拒绝关闭。

    条件全部成立才能关闭：Router当前的计划与`route`的计划相同；Route仍处于`pending_approval`；
    Router还没有这份计划的批准检查点。已有检查点说明这份计划已经记录了决定，再提交系统拒绝会与
    它冲突（`approval_conflict`）。

    Args:
        router: Router。
        route: 调用方持有的Route投影。

    Returns:
        可以由系统拒绝关闭时为True。

    Raises:
        KernelError: 读取Route或批准检查点失败。
    """
    plan_id = route.plan.execution.plan_id
    current = router.status(plan_id)
    return (
        current.plan == route.plan
        and current.state == "pending_approval"
        and router.approval(plan_id) is None
    )


def _patch_rejection_failure(
    rejection: _PatchReviewRejection, call: ToolCallContent
) -> AgentFailure:
    """生成写给模型的失败说明：固定正文，加上出错文件项的`files`下标与整批未应用的说明。

    SHA不符与无变化两类拒绝重建固定正文，不沿用异常实例上的消息；准备错误使用实例自己的
    错误码与正文（由内置规划器生成）。下标不是合同范围内的整数时，正文不加下标与说明。

    Args:
        rejection: 内置规划器给出的Patch拒绝。
        call: 模型的Tool Call，用于统计文件数。

    Returns:
        写给模型的失败：错误码与定位到文件项的说明。
    """
    reported: KernelError = rejection
    if is_workspace_patch_sha_mismatch(rejection):
        reported = WorkspacePatchPreconditionError()
    elif is_workspace_patch_no_change(rejection):
        reported = WorkspacePatchNoChangeError()
    return AgentFailure(
        code=reported.code,
        message=located_patch_message(reported.message, rejection.file_index, _file_count(call)),
    )


# Review存档存不下（ADR 0163）或太大、保护检查做不完（ADR 0174）时动作没有执行；写给模型的英文说明。
_UNSAVED_REVIEW = {
    "artifact_quota_exceeded": (
        "Artifact storage is full, so the review of this action could not be saved and the "
        "action was not run; nothing changed. Storage is freed as old archives expire"
    ),
    **dict.fromkeys(
        PROTECTION_LIMIT_FAILURES,
        "The review of this action was too large to check for protected values before it could "
        "be shown for approval, so the action was not run; nothing changed. Split it into "
        "smaller actions",
    ),
}


def preparation_rejection_result(
    router: TrustedActionRouter,
    binding: TrustedToolBinding,
    call: ToolCallContent,
    rejection: KernelError,
    route: ActionRouteSnapshot | None = None,
) -> ToolResultContent | None:
    """尚未执行的准备期拒绝：任意Action的Review存档存不下或检查做不完，或内置回滚的授权/版本拒绝。

    流程：
    1. 错误码不在`_UNSAVED_REVIEW`里或没有Route时，交给`rollback_preparation_rejection`；
    2. 要求调用方持有的Route与Router当前的Route是同一份计划、都处于`pending_approval`，且还没有
       批准检查点；任一不满足返回None，计划不被关闭；
    3. 以`system.validation`身份拒绝计划（原因为错误码），Route迁到`denied`；
    4. 只有拒绝后Route确实是`denied`且计划未变，才返回失败结果。

    Args:
        router: Router。
        binding: 调用的Tool绑定。
        call: 模型的Tool Call。
        rejection: 已归一的公开错误。
        route: 待审批的Route投影；规划上下文阶段的拒绝还没有Route，为None。

    Returns:
        `failed`的Tool Result（错误码不变，说明取`_UNSAVED_REVIEW`或回滚拒绝的消息）；不适用时
        为None，调用方原样抛出`rejection`。

    Raises:
        KernelError: 读取Route、检查点或提交拒绝失败。
    """

    message = _UNSAVED_REVIEW.get(rejection.code)
    if message is None or route is None:
        return rollback_preparation_rejection(router, binding, call, rejection, route)
    plan_id = route.plan.execution.plan_id
    current = router.status(plan_id)
    if (
        route.state != "pending_approval"
        or current.plan != route.plan
        or current.state != "pending_approval"
        or router.approval(plan_id) is not None
    ):
        return None
    closed = router.decide(
        plan_id,
        ApprovalDecision(
            outcome=ApprovalOutcome.REJECTED, actor="system.validation", reason=rejection.code
        ),
    )
    if closed.state != "denied" or closed.plan != route.plan:
        return None
    return ToolResultContent(
        call_id=call.call_id,
        outcome="failed",
        error=AgentFailure(code=rejection.code, message=message),
    )


def rollback_preparation_rejection(
    router: TrustedActionRouter,
    binding: TrustedToolBinding,
    call: ToolCallContent,
    rejection: KernelError,
    route: ActionRouteSnapshot | None = None,
) -> ToolResultContent | None:
    """只处理已知内置回滚的授权/版本拒绝；不泛化自定义回调或执行阶段异常。

    两种情况：没有Route（规划上下文阶段）时，`workspace_rollback_not_owned`与
    `workspace_rollback_arguments_invalid`直接返回失败结果；有Route（Review阶段）时，只有
    `workspace_rollback_conflict`且Route待审批才以`system.validation`身份拒绝计划后返回失败结果。

    Args:
        router: Router。
        binding: 调用的Tool绑定；不是内置回滚Tool时返回None。
        call: 模型的Tool Call。
        rejection: 已归一的公开错误。
        route: 待审批的Route投影；没有Route时为None。

    Returns:
        `failed`的Tool Result，错误码与消息取自`rejection`；不适用时为None。

    Raises:
        KernelError: 提交拒绝失败，例如`approval_conflict`。
    """

    if (binding.source, binding.source_id, binding.tool, binding.executor_id) != (
        "builtin",
        "harnessix.product",
        "rollback_workspace_patch",
        "product.workspace-patch-rollback",
    ):
        return None
    if route is None:
        if rejection.code not in {
            "workspace_rollback_not_owned",
            "workspace_rollback_arguments_invalid",
        }:
            return None
    else:
        if rejection.code != "workspace_rollback_conflict" or route.state != "pending_approval":
            return None
        router.decide(
            route.plan.execution.plan_id,
            ApprovalDecision(
                outcome=ApprovalOutcome.REJECTED,
                actor="system.validation",
                reason=rejection.code,
            ),
        )
    return ToolResultContent(
        call_id=call.call_id,
        outcome="failed",
        error=AgentFailure(
            code=rejection.code,
            message=rejection.message,
        ),
    )


def close_unstarted_route(
    router: TrustedActionRouter,
    route: ActionRouteSnapshot,
    turn: Turn,
    call: ToolCallContent,
) -> ToolResultContent | None:
    """本轮收尾时，Route证明尚未开始的调用记为未执行，并关闭Route，不留可再批准或可执行的计划。

    待审批：系统拒绝（用户取消、时限已过，或本轮因其他原因结束）；已批准未Claim：Executor从未
    调用，以确定失败结束。此前都记为未知效果，整轮以uncertain_effect中断（Beta Issue #39、#37）。
    其他状态返回None，由调用方照常核对。

    Args:
        router: Router。
        route: 当前Route投影。
        turn: 正在收尾的Turn；其状态与剩余时限决定拒绝原因与失败说明（见`_turn_ending`）。
        call: 模型的Tool Call。

    Returns:
        `pending_approval`或`ready`时为`cancelled`的Tool Result；`ready`的说明固定为“本轮在这次
        调用开始前结束，调用没有执行”。其他状态为None。

    Raises:
        KernelError: `action_route_conflict`，系统拒绝后Route不是`denied`，或`ready`已被Claim；
            其余见`TrustedActionRouter.decide`。
    """

    plan_id = route.plan.execution.plan_id
    reason, failure = _turn_ending(turn)
    if route.state == "pending_approval":
        decision = ApprovalDecision(
            outcome=ApprovalOutcome.REJECTED, actor="system.cancel", reason=reason
        )
        if router.decide(plan_id, decision).state != "denied":
            raise KernelError("action_route_conflict", "尚未批准的Action未能关闭")
    elif route.state == "ready":
        end_unstarted_plan(router, plan_id)
        failure = failure.model_copy(update={"message": _UNSTARTED_MESSAGE})
    else:
        return None
    return ToolResultContent(call_id=call.call_id, outcome="cancelled", error=failure)


# 未开始即结束的调用写给用户与模型的说明。
_UNSTARTED_MESSAGE = "本轮在这次调用开始前结束，调用没有执行"


def _turn_ending(turn: Turn) -> tuple[str, AgentFailure]:
    """判断本轮为什么结束：用户取消、时限已过，或其他原因（另一个调用失败、宿主中断等）。

    Args:
        turn: 正在收尾的Turn。

    Returns:
        (系统拒绝的原因, 调用结果的失败)：Turn处于`CANCELLING`时为(`turn_cancelled`, `cancelled`)；
        剩余时限不大于0时为(`turn_time_budget_exceeded`, `time_budget_exceeded`)；其余为
        (`turn_ended`, `action_not_started`)。
    """
    if turn.status is TurnStatus.CANCELLING:
        return "turn_cancelled", AgentFailure(
            code="cancelled", message="用户取消了尚未批准的Action"
        )
    if remaining_seconds(turn) <= 0:
        return "turn_time_budget_exceeded", AgentFailure(
            code="time_budget_exceeded", message="审批超过本轮时限，Action没有执行"
        )
    return "turn_ended", AgentFailure(code=UNSTARTED_PLAN_CODE, message=_UNSTARTED_MESSAGE)


def unplanned_result(call: ToolCallContent) -> ToolResultContent | None:
    """本轮收尾时写调用连Route都没有：从未规划，Executor不可能被调用，记为未执行（Issue #37）。

    只读调用不会被记为未知效果，照常按本轮错误收尾，返回None。

    Args:
        call: 模型的Tool Call。

    Returns:
        写调用为`cancelled`的Tool Result，错误码`action_not_started`；只读调用为None。
    """
    if call.effect_class is EffectClass.READ_ONLY:
        return None
    failure = AgentFailure(code=UNSTARTED_PLAN_CODE, message=_UNSTARTED_MESSAGE)
    return ToolResultContent(call_id=call.call_id, outcome="cancelled", error=failure)
