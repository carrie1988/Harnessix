"""产品成功Patch归属：从认证Thread的原调用和成功结果核对原Route与事务。"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from harnessix.delivery.contracts import WorkspaceTransactionRecord
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.trusted_action import WORKSPACE_PATCH_TOOL, WorkspacePatchTransactionPlanner
from harnessix.delivery.trusted_action_contracts import WorkspacePatchInput
from harnessix.domain.errors import KernelError
from harnessix.product_actions.workspace_patch_source_contracts import WorkspacePatchSourceReference
from harnessix.thread.approvals import trusted_action_invocation_id
from harnessix.thread.models import ItemStatus, Thread, ToolCallContent, ToolResultContent, Turn
from harnessix.trusted_actions.contracts import ActionRouteSnapshot
from harnessix.trusted_actions.router import TrustedActionRouter
from harnessix.workspace.snapshot_ports import WorkspacePureProgressFactory


class WorkspacePatchOwnershipError(KernelError):
    """仅本 Reader 的归属／发布事实拒绝；同码宿主控制异常不是该领域事实。

    由`load_owned_workspace_patch`与`_require_single_owned_patch`抛出，错误码是
    `workspace_patch_source_not_owned`（本会话没有恰好一次对应的成功修改，或成功结果、调用参数
    与Route不一致）或`workspace_patch_source_not_published`（原事务没有完成发布）。
    """


@dataclass(frozen=True, slots=True)
class CompletedWorkspacePatch:
    """本Thread持久成功结果的引用；尚未核对Router和Transaction，不构成授权。

    由`completed_workspace_patches`创建。

    Attributes:
        turn_id: 调用与结果所在的Turn。
        call: 已完成、带工具指纹的Workspace Patch调用。
        result: 与调用配对、结果与效果状态都为`succeeded`的工具结果。
        transaction_id: 按Thread、Turn与调用算出的调用标识，等于效果的计划标识与事务标识。
    """

    turn_id: UUID
    call: ToolCallContent
    result: ToolResultContent
    transaction_id: UUID


@dataclass(frozen=True, slots=True)
class OwnedWorkspacePatch:
    """沿原完整Reader验证成功来源；不读取当前文件或新增业务事实。

    由`load_owned_workspace_patch`在全部核对通过后创建。

    Attributes:
        reference: 原调用与两条计划指纹组成的来源引用。
        record: 状态为`published`的原Patch事务记录。
    """

    reference: WorkspacePatchSourceReference
    record: WorkspaceTransactionRecord


def completed_workspace_patches(thread: Thread) -> tuple[CompletedWorkspacePatch, ...]:
    """列出本Thread里成功的Workspace Patch，按成功结果在Turn里的持久顺序排列。

    只遍历本Thread自己的Turn，不接纳Fork继承的快照。一条结果算作成功的Patch，要求：结果Item已完成、
    结果为`succeeded`、带Trusted Action效果且效果状态为`succeeded`；同一Turn里有对应的已完成Patch
    调用（`_completed_patch_calls`）；效果的计划标识等于按Thread、Turn与调用算出的调用标识。
    返回的引用尚未核对Router与事务，不构成授权。

    Args:
        thread: 已认证的会话。

    Returns:
        成功Patch的引用，按Turn顺序、Turn内按结果Item的顺序排列；没有时为空元组。
    """
    completed = []
    for turn in thread.turns:
        calls = _completed_patch_calls(turn)
        for item in turn.items:
            result = item.content
            if (
                not isinstance(result, ToolResultContent)
                or item.status is not ItemStatus.COMPLETED
                or result.outcome != "succeeded"
                or result.trusted_action is None
                or result.trusted_action.state != "succeeded"
                or (call := calls.get(result.call_id)) is None
            ):
                continue
            target = trusted_action_invocation_id(thread.thread_id, turn.turn_id, call)
            if result.trusted_action.plan_id == target:
                completed.append(CompletedWorkspacePatch(turn.turn_id, call, result, target))
    return tuple(completed)


def _completed_patch_calls(turn: Turn) -> dict[UUID, ToolCallContent]:
    """返回一个Turn里已完成、带工具指纹的Workspace Patch调用，按调用标识索引。

    Args:
        turn: 一个Turn。

    Returns:
        调用标识到调用内容的字典；没有符合条件的调用时为空字典。
    """
    return {
        item.content.call_id: item.content
        for item in turn.items
        if isinstance(item.content, ToolCallContent)
        and item.status is ItemStatus.COMPLETED
        and item.content.tool == WORKSPACE_PATCH_TOOL
        and item.content.tool_fingerprint is not None
    }


def load_owned_workspace_patch(
    thread: Thread,
    target: UUID,
    router: TrustedActionRouter,
    transactions: SQLiteWorkspaceTransactionStore,
    *,
    checkpoint: Callable[[], None] | None = None,
    pure_progress: WorkspacePureProgressFactory | None = None,
) -> OwnedWorkspacePatch:
    """先确定本认证Thread的成功归属，再核对精确Route和published事务。

    Args:
        thread: 已认证的会话；只在它自己的Turn里找成功的Patch。
        target: 要核对的事务标识（即原调用的计划标识）。
        router: 读取原Route的Action Router。
        transactions: 读取原事务的Store。
        checkpoint: 核对过程中的取消检查点，原样传给Router和事务读取。
        pure_progress: 只读核对用的进度检查点工厂；给出时与`checkpoint`一起传下去。

    Returns:
        原调用的引用（含Route与事务指纹）和已发布的事务记录。

    Raises:
        WorkspacePatchOwnershipError: `workspace_patch_source_not_owned`，本会话没有恰好一次
            对应的成功修改，或成功结果、调用参数与Route不一致；
            `workspace_patch_source_not_published`，原事务没有完成发布。
        KernelError: 读取Route或事务时的其他错误原样抛出。

    流程：
    1. 要求本Thread里恰好有一次计划标识为`target`的成功Patch；
    2. 读取原Route：Route必须是`succeeded`，且结果里记录的计划指纹等于Route的计划指纹；
    3. 原调用参数按严格合同解析后必须与Route记录的调用参数相同；
    4. 加载Route对应的事务，状态必须是`published`；
    5. 返回来源引用与事务记录。
    """
    # 第 1 步：先确定归属，再读取任何Route与事务内容。
    completed = _require_single_owned_patch(thread, target)
    # 第 2 步：Route与成功结果必须指向同一份计划。
    route = _read_route_status(router, target, checkpoint, pure_progress)
    effect = completed.result.trusted_action
    if (
        effect is None
        or route.state != "succeeded"
        or effect.plan_fingerprint != route.plan.fingerprint
    ):
        raise WorkspacePatchOwnershipError(
            "workspace_patch_source_not_owned", "原Patch成功来源不一致"
        )
    # 第 3 步：原调用参数与Route记录一致。
    proposal = WorkspacePatchInput.model_validate_json(json.dumps(completed.call.arguments))
    if route.plan.invocation.arguments != proposal.model_dump(mode="json"):
        raise WorkspacePatchOwnershipError(
            "workspace_patch_source_not_owned", "原Patch调用与Route不一致"
        )
    # 第 4 步：事务已完成发布；Planner的工作区根取会话记录的工作区。
    planner = WorkspacePatchTransactionPlanner(transactions, lambda _: Path(thread.workspace))
    record = _load_transaction(planner, route, proposal, checkpoint, pure_progress)
    if record.state != "published":
        raise WorkspacePatchOwnershipError(
            "workspace_patch_source_not_published", "原Patch事务未完成发布"
        )
    return OwnedWorkspacePatch(
        WorkspacePatchSourceReference(
            turn_id=completed.turn_id,
            call_id=completed.call.call_id,
            transaction_id=target,
            route_fingerprint=route.plan.fingerprint,
            transaction_fingerprint=record.plan.fingerprint,
        ),
        record,
    )


def _require_single_owned_patch(thread: Thread, target: UUID) -> CompletedWorkspacePatch:
    """要求本Thread里恰好有一次计划标识为`target`的成功Patch，并返回它。

    Args:
        thread: 已认证的会话。
        target: 要核对的事务标识。

    Returns:
        唯一匹配的成功Patch引用。

    Raises:
        WorkspacePatchOwnershipError: `workspace_patch_source_not_owned`，没有或有多于一次。
    """
    matching = [
        item for item in completed_workspace_patches(thread) if item.transaction_id == target
    ]
    if len(matching) != 1:
        raise WorkspacePatchOwnershipError(
            "workspace_patch_source_not_owned", "Patch不属于本会话的成功修改"
        )
    return matching[0]


def _read_route_status(
    router: TrustedActionRouter,
    target: UUID,
    checkpoint: Callable[[], None] | None,
    pure_progress: WorkspacePureProgressFactory | None,
) -> ActionRouteSnapshot:
    """读取`target`的Route，只把调用方实际给出的检查点作为关键字参数传给`router.status`。

    给出`pure_progress`时同时传`checkpoint`与`pure_progress`；只给出`checkpoint`时只传它；都没有
    时不传。

    Args:
        router: Action Router。
        target: 计划标识。
        checkpoint: 取消检查点；`None`表示不传。
        pure_progress: 只读核对用的进度检查点工厂；`None`表示不传。

    Returns:
        Router给出的Route快照。

    Raises:
        KernelError: Router读取Route时的错误（例如Route不存在），原样传出。
    """
    if pure_progress is not None:
        return router.status(target, checkpoint=checkpoint, pure_progress=pure_progress)
    if checkpoint is None:
        return router.status(target)
    return router.status(target, checkpoint=checkpoint)


def _load_transaction(
    planner: WorkspacePatchTransactionPlanner,
    route: ActionRouteSnapshot,
    proposal: WorkspacePatchInput,
    checkpoint: Callable[[], None] | None,
    pure_progress: WorkspacePureProgressFactory | None,
) -> WorkspaceTransactionRecord:
    """加载Route对应的已保存事务，检查点参数的传法与`_read_route_status`相同。

    Args:
        planner: 以会话工作区为根的Patch事务Planner。
        route: 原Route快照，提供计划。
        proposal: 原调用参数。
        checkpoint: 取消检查点；`None`表示不传。
        pure_progress: 只读核对用的进度检查点工厂；`None`表示不传。

    Returns:
        已保存的事务记录（状态由调用方检查）。

    Raises:
        KernelError: 事务读取失败时由Planner抛出，原样传出。
    """
    if pure_progress is not None:
        return planner.load(
            route.plan, proposal, checkpoint=checkpoint, pure_progress=pure_progress
        )
    if checkpoint is None:
        return planner.load(route.plan, proposal)
    return planner.load(route.plan, proposal, checkpoint=checkpoint)
