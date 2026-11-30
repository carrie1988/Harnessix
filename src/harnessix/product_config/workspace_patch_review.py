"""Trusted Workspace Patch审批Review：物化Delivery计划并发布可分页Diff。"""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid5

from pydantic import ValidationError

from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.delivery.contracts import WorkspaceTransactionRecord
from harnessix.delivery.diff import build_workspace_diff
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.trusted_action import WorkspacePatchTransactionPlanner
from harnessix.delivery.trusted_action_contracts import (
    WorkspacePatchInput,
    build_workspace_action_review,
)
from harnessix.delivery.workspace_patch_errors import (
    WorkspacePatchNoChangeError,
    WorkspacePatchPreconditionError,
    WorkspacePatchPreparationError,
    is_workspace_patch_no_change,
    is_workspace_patch_preparation_error,
    is_workspace_patch_sha_mismatch,
)
from harnessix.domain.cancellation import CancelToken, parent_cancel_checkpointer
from harnessix.domain.errors import KernelError
from harnessix.thread.approvals import trusted_action_invocation_id
from harnessix.thread.models import Thread, ToolCallContent, Turn
from harnessix.thread.trusted_action_contracts import TrustedActionReview
from harnessix.trusted_actions.contracts import ActionRouteSnapshot
from harnessix.trusted_actions.preparation_rejection import OfficialWorkspacePatchReview
from harnessix.workspace.paths import normalize_workspace_path

# 审批Artifact标识的UUIDv5命名空间：同一计划重复发布得到同一个Artifact标识。
_ACTION_REVIEW_NAMESPACE = UUID("2beb71e9-794e-4ffb-a789-f1d19fecc9f9")


def decode_workspace_patch_input(arguments: object) -> WorkspacePatchInput:
    """以产品Action使用的同一严格合同解析Workspace Patch公共参数。

    参数先序列化成JSON（不转义非ASCII，拒绝NaN与无穷大）再严格校验。

    Args:
        arguments: Route里持久化的调用参数。

    Returns:
        校验通过的Workspace Patch参数。

    Raises:
        KernelError: `trusted_action_review_invalid`，参数无法序列化或不符合合同。
    """

    try:
        return WorkspacePatchInput.model_validate_json(
            json.dumps(arguments, ensure_ascii=False, allow_nan=False),
        )
    except (ValidationError, ValueError, TypeError):
        raise KernelError("trusted_action_review_invalid", "Action Review参数不符合契约") from None


class WorkspacePatchReviewProvider(OfficialWorkspacePatchReview):
    """先保存精确事务，再按稳定身份查询优先发布同一完整Review。

    由`action_composition`为工作区Patch工具创建，Agent Gateway在模型调用该工具、进入审批前
    调用`review`。实例只保存构造时的引用，不保存每次调用的状态。
    """

    def __init__(
        self,
        planner: WorkspacePatchTransactionPlanner,
        artifacts: SQLiteArtifactStore,
        *,
        workspace_scope: str,
    ) -> None:
        """绑定事务Planner与审批Artifact的发布位置。

        Args:
            planner: 准备并保存Patch事务的Planner，也提供事务库。
            artifacts: 发布审批Diff Artifact的Store。
            workspace_scope: 审批Artifact所属的工作区范围标识。
        """
        self._planner = planner
        self._artifacts = artifacts
        self._workspace_scope = workspace_scope

    async def review(
        self,
        route: ActionRouteSnapshot,
        thread: Thread,
        turn: Turn,
        call: ToolCallContent,
        cancel: CancelToken,
    ) -> TrustedActionReview:
        """实现`TrustedActionReviewProvider.review`：保存Patch事务，把完整Diff发布为审批Artifact。

        步骤：
        1. 检查取消，再要求Route处于`pending_approval`、工具与调用一致、计划标识就是本次调用的
           计划标识（`_require_route_of_call`）；
        2. 按严格合同解析调用参数；
        3. 让Planner准备并保存精确事务；
        4. 发布完整Diff（`publish_workspace_review`）。
        第 3 步被拒绝（基准摘要不符、没有变化或其他准备错误）时，只有拒绝确实来自原准备路径
        （由`is_workspace_patch_*`判断），才在异常上记下本计划的标识（无变化时再记下文件序号），
        然后原样抛出；上层据此确认这次拒绝来自本计划的准备阶段、调用没有执行。

        Args:
            route: 待批准的Action Route快照。
            thread: 调用所在的Thread。
            turn: 调用所在的Turn。
            call: 模型发出的Patch工具调用。
            cancel: 取消令牌；在开始、准备事务期间与发布前后检查。

        Returns:
            指向已发布Diff Artifact的Review。

        Raises:
            KernelError: `trusted_action_review_invalid`，Route不在待批准状态、与本次调用不是
                同一计划，或调用参数不符合契约；`action_review_limit`，完整Diff超过审批上限；
                准备事务被拒绝时是其子类`WorkspacePatchPreconditionError`、
                `WorkspacePatchNoChangeError`或`WorkspacePatchPreparationError`。
        """
        cancel.checkpoint()
        _require_route_of_call(route, thread, turn, call)
        proposal = decode_workspace_patch_input(route.plan.invocation.arguments)
        try:
            record = self._planner.prepare(
                route.plan, proposal, checkpoint=parent_cancel_checkpointer(cancel.checkpoint)
            )
        except WorkspacePatchPreconditionError as error:
            if is_workspace_patch_sha_mismatch(error):
                # 只绑定原纯校验路径；Artifact发布或扩展回调不能借同码宣称未执行。
                error.review_plan_id = route.plan.execution.plan_id
            raise
        except WorkspacePatchNoChangeError as error:
            if is_workspace_patch_no_change(error):
                _bind_unchanged_replace(error, proposal, route)
            raise
        except WorkspacePatchPreparationError as error:
            if is_workspace_patch_preparation_error(error):
                error.review_plan_id = route.plan.execution.plan_id
            raise
        return await publish_workspace_review(
            route,
            thread,
            turn,
            call,
            cancel,
            record,
            self._planner.transactions,
            self._artifacts,
            self._workspace_scope,
        )


def _require_route_of_call(
    route: ActionRouteSnapshot, thread: Thread, turn: Turn, call: ToolCallContent
) -> None:
    """要求Route正等待批准，且就是这次工具调用的Route。

    条件：`route.state`是`pending_approval`；调用的工具与Route绑定的工具相同；Route的计划标识等于
    按Thread、Turn与调用算出的调用标识。任一条不成立时抛出`trusted_action_review_invalid`。

    Args:
        route: Action Route快照。
        thread: 调用所在的Thread。
        turn: 调用所在的Turn。
        call: 模型发出的工具调用。

    Raises:
        KernelError: `trusted_action_review_invalid`，见上。
    """
    if (
        route.state != "pending_approval"
        or call.tool != route.plan.binding.tool
        or route.plan.execution.plan_id
        != trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
    ):
        raise KernelError("trusted_action_review_invalid", "Action Review与Route不匹配")


def _bind_unchanged_replace(
    error: WorkspacePatchNoChangeError, proposal: WorkspacePatchInput, route: ActionRouteSnapshot
) -> None:
    """把“没有变化”的拒绝绑定到本计划里唯一对应的那一个`replace`文件项。

    只有同时满足以下条件才在`error`上记下计划标识与文件序号：规范化后路径等于
    `error.unchanged_path`的文件项恰好一个；它是`replace`；它声明的基准摘要、它的新内容的
    SHA-256都等于`error.unchanged_sha256`；它的权限等于`error.unchanged_mode`。否则不改动`error`。

    Args:
        error: 准备事务时抛出的“没有变化”拒绝；满足条件时就地写入`review_plan_id`与`file_index`。
        proposal: 本计划的Patch参数。
        route: Action Route快照，提供计划标识与平台（用于路径规范化）。
    """
    platform = route.plan.execution.workspace.platform
    matching = tuple(
        (index, item)
        for index, item in enumerate(proposal.files)
        if normalize_workspace_path(item.path, platform) == error.unchanged_path
    )
    if len(matching) != 1:
        return
    index, item = matching[0]
    is_rejected_replace = (
        item.operation == "replace"
        and item.expected_sha256 == error.unchanged_sha256
        and hashlib.sha256((item.content or "").encode("utf-8")).hexdigest()
        == error.unchanged_sha256
        and item.mode == error.unchanged_mode
    )
    if is_rejected_replace:
        # 只绑定原Mutation已拒绝的唯一replace，不推断批内其他项也无变化。
        error.review_plan_id = route.plan.execution.plan_id
        error.file_index = index


async def publish_workspace_review(
    route: ActionRouteSnapshot,
    thread: Thread,
    turn: Turn,
    call: ToolCallContent,
    cancel: CancelToken,
    record: WorkspaceTransactionRecord,
    transactions: SQLiteWorkspaceTransactionStore,
    artifacts: SQLiteArtifactStore,
    workspace_scope: str,
) -> TrustedActionReview:
    """Patch与回滚共享完整Diff发布，不复制分页、取消或稳定Artifact身份语义。

    流程：
    1. 检查取消，由事务计划与事务库生成完整Diff；
    2. 构建审批文档并序列化为JSONL，超出审批上限时抛错；
    3. 以“计划标识:action_review:v1”派生的UUIDv5作为Artifact标识发布（可被取消），同一计划
       重复发布得到同一Artifact；
    4. 再检查一次取消，返回Review。

    Args:
        route: Action Route快照，提供计划标识。
        thread: 调用所在的Thread；发布时以它的序号做乐观并发检查。
        turn: 调用所在的Turn。
        call: 模型发出的工具调用。
        cancel: 取消令牌。
        record: 已保存的事务（Patch或回滚），Diff由它的计划生成。
        transactions: 读取事务前后镜像的Store。
        artifacts: 发布审批Artifact的Store；写入要求会话仍在`thread.sequence`。
        workspace_scope: Artifact所属的工作区范围。

    Returns:
        指向已发布Diff Artifact的Review。

    Raises:
        KernelError: `action_review_limit`，完整Diff超过审批上限；发布Artifact的错误原样抛出。
    """

    cancel.checkpoint()
    diff = build_workspace_diff(record.plan, transactions)
    try:
        document = build_workspace_action_review(record.plan, diff.entries, diff.text)
        body = document.to_jsonl()
    except (UnicodeError, ValueError):
        raise KernelError("action_review_limit", "Workspace Patch完整Diff超过审批上限") from None
    ref = await cancel.run(
        artifacts.publish_action_review(
            thread.thread_id,
            turn.turn_id,
            call,
            body,
            artifact_id=uuid5(
                _ACTION_REVIEW_NAMESPACE,
                f"{route.plan.execution.plan_id}:action_review:v1",
            ),
            workspace_scope=workspace_scope,
            expected_sequence=thread.sequence,
        )
    )
    cancel.checkpoint()
    return TrustedActionReview(diff_artifact=ref)
