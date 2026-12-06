"""产品Action启动恢复扫描：核对跨Store引用并保守收敛孤儿Process。"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from harnessix.artifacts.sqlite import SQLiteArtifactStore
from harnessix.domain.errors import KernelError
from harnessix.domain.models import utc_now
from harnessix.execution.store import SQLiteExecutionPlanStore
from harnessix.product_actions.action_runtime_types import ProductProcessSupervisor
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.models import (
    Item,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
)
from harnessix.trusted_actions.contracts import ActionRouteSnapshot
from harnessix.trusted_actions.recovery_contracts import (
    ActionRecoveryScanReport,
    ActionRuntimeFence,
    action_recovery_scan_report_digest,
)
from harnessix.trusted_actions.store import SQLiteActionAuditStore


@dataclass(frozen=True, slots=True)
class _SessionActionReferences:
    """全部会话里对Action的引用，供恢复扫描与Audit、Artifact两边对照。

    Attributes:
        plan_ids: 审批请求或Action结果里出现过的计划标识。
        review_call_ids: 带审批请求的调用标识，对应审批Diff Artifact。
        output_call_ids: 带Action结果的调用标识，对应命令输出Artifact。
    """

    plan_ids: frozenset[UUID]
    review_call_ids: frozenset[UUID]
    output_call_ids: frozenset[UUID]


async def scan_product_action_recovery(
    *,
    plans: SQLiteExecutionPlanStore,
    audit: SQLiteActionAuditStore,
    sessions: SQLiteSessionStore,
    artifacts: SQLiteArtifactStore,
    supervisor: ProductProcessSupervisor | None,
    fence: ActionRuntimeFence,
) -> ActionRecoveryScanReport:
    """扫描Plan/Audit、Session、Process和Artifact；不会重放任何Action效果。

    扫描有两处写入：Audit里有Route而执行计划库缺少对应计划时，补存该计划；Process Owner里还有
    未终结的Lease、却没有处于运行、未知或对账中的命令Route与之对应时，对该Lease对账，使它
    收敛到终态。其余只计数：计划内容不一致、会话引用了不存在的Route、产品Route没有会话引用、
    没有会话引用的审批与输出Artifact、仍然活动及已过期的操作。

    Args:
        plans: 执行计划库。
        audit: Action审计库，Route的事实来源。
        sessions: 会话库；扫描遍历其中全部会话。
        artifacts: Artifact库。
        supervisor: Process Owner；没有命令Profile时为None，跳过Process核对。
        fence: 本次启动取得的Action Runtime所有权，它的代次写入报告。

    Returns:
        带摘要的完整性汇总，只有计数；是否据此拒绝启动由调用方决定。

    Raises:
        KernelError: 读取各库时除“计划不存在”以外的错误原样抛出。
    """

    # 依次：补存缺失的计划、收集会话引用、统计两个方向的断链与孤儿Artifact、收敛孤儿Lease。
    routes = audit.routes()
    repaired, invalid = _restore_missing_plans(plans, routes)
    session_refs = await _session_action_references(sessions)
    session_orphans, routes_without_session = _count_route_reference_gaps(routes, session_refs)
    artifact_orphans = await _count_artifact_orphans(artifacts, session_refs)
    process_orphans = 0
    if supervisor is not None:
        process_orphans = await _reconcile_orphan_leases(supervisor, routes)

    # 仍活动的操作；其中期限不晚于当前时间的计为已过期。
    operations = audit.operations(active_only=True)
    now = utc_now()
    candidate = ActionRecoveryScanReport.model_construct(
        _fields_set=None,
        owner_generation=fence.generation,
        scanned_routes=len(routes),
        repaired_execution_plans=repaired,
        invalid_execution_plans=invalid,
        active_operations=len(operations),
        expired_operations=sum(item.deadline <= now for item in operations),
        process_orphan_leases=process_orphans,
        session_orphan_references=session_orphans,
        routes_without_session_reference=routes_without_session,
        artifact_orphans=artifact_orphans,
        created_at=now,
        report_sha256="0" * 64,
    )
    return ActionRecoveryScanReport(
        **candidate.model_dump(exclude={"report_sha256"}),
        report_sha256=action_recovery_scan_report_digest(candidate),
    )


def _restore_missing_plans(
    plans: SQLiteExecutionPlanStore, routes: tuple[ActionRouteSnapshot, ...]
) -> tuple[int, int]:
    """把每条Route里的执行计划与执行计划库对照：库里缺失的计划按Route补存，内容不同的只计数。

    Args:
        plans: 执行计划库。
        routes: Audit里的全部Route。

    Returns:
        补存的计划数与内容不一致的计划数。

    Raises:
        KernelError: 读取计划时除`execution_plan_not_found`以外的错误。
    """
    repaired = 0
    invalid = 0
    for route in routes:
        plan_id = route.plan.execution.plan_id
        try:
            persisted = plans.load_plan(plan_id)
        except KernelError as error:
            if error.code != "execution_plan_not_found":
                raise
            plans.save_plan(route.plan.execution)
            repaired += 1
        else:
            if persisted != route.plan.execution:
                invalid += 1
    return repaired, invalid


def _count_route_reference_gaps(
    routes: tuple[ActionRouteSnapshot, ...], session_refs: _SessionActionReferences
) -> tuple[int, int]:
    """统计会话与Route之间两个方向的断链。

    Args:
        routes: Audit里的全部Route。
        session_refs: 全部会话里对Action的引用。

    Returns:
        二元组：会话引用了、但Audit里没有Route的计划个数；产品内置来源（`binding.source ==
        "builtin"`且`source_id == "harnessix.product"`）的Route中，没有被任何会话引用的个数。
    """
    route_ids = frozenset(route.plan.execution.plan_id for route in routes)
    product_route_ids = frozenset(
        route.plan.execution.plan_id
        for route in routes
        if route.plan.binding.source == "builtin"
        and route.plan.binding.source_id == "harnessix.product"
    )
    session_orphans = len(session_refs.plan_ids - route_ids)
    routes_without_session = len(product_route_ids - session_refs.plan_ids)
    return session_orphans, routes_without_session


async def _count_artifact_orphans(
    artifacts: SQLiteArtifactStore, session_refs: _SessionActionReferences
) -> int:
    """统计没有会话引用的Action Artifact个数。

    用途为`action_review`的审批Diff Artifact，对照会话里审批请求的调用标识；其余用途（命令输出）
    对照会话里Action结果的调用标识。

    Args:
        artifacts: Artifact库，提供（用途，调用标识）清单。
        session_refs: 全部会话里对Action的引用。

    Returns:
        没有会话引用的Action Artifact个数。
    """
    artifact_orphans = 0
    for purpose, call_id in await artifacts.action_recovery_inventory():
        referenced = (
            call_id in session_refs.review_call_ids
            if purpose == "action_review"
            else call_id in session_refs.output_call_ids
        )
        artifact_orphans += not referenced
    return artifact_orphans


# 由Process Owner执行的三类产品Action（进程Profile、命令Profile、宿主命令）的执行器标识前缀。
_PROCESS_EXECUTOR_PREFIXES = (
    "product.process-profile.",
    "product.command-profile.",
    "product.host-command.",
)
# 命令Route处于这三种状态之一时，启动扫描不对它的Lease对账；没有对应Route、或Route处于其他
# 状态的未终结Lease才算孤儿。
_LIVE_PROCESS_ROUTE_STATES = frozenset({"running", "unknown", "reconciling"})


async def _reconcile_orphan_leases(
    supervisor: ProductProcessSupervisor, routes: tuple[ActionRouteSnapshot, ...]
) -> int:
    """对孤儿Lease逐个调用`supervisor.reconcile`，使其收敛到终态，返回对账的Lease个数。

    孤儿Lease指Process Owner里尚未终结、且没有处于`_LIVE_PROCESS_ROUTE_STATES`的命令Route对应的
    Lease。对账按`supervisor.active_leases()`返回的顺序逐个等待完成。

    Args:
        supervisor: Process Owner。
        routes: Audit里的全部Route；只看执行器标识以`_PROCESS_EXECUTOR_PREFIXES`开头的命令Route。

    Returns:
        对账过的孤儿Lease个数。

    Raises:
        KernelError: 某次对账失败时抛出，后面的Lease不再对账。
    """
    process_routes = {
        route.plan.execution.plan_id: route
        for route in routes
        if route.plan.binding.executor_id.startswith(_PROCESS_EXECUTOR_PREFIXES)
    }
    process_orphans = 0
    for lease in supervisor.active_leases():
        process_route = process_routes.get(lease.plan_id)
        if process_route is None or process_route.state not in _LIVE_PROCESS_ROUTE_STATES:
            process_orphans += 1
            await supervisor.reconcile(lease.process_id)
    return process_orphans


async def _session_action_references(
    sessions: SQLiteSessionStore,
) -> _SessionActionReferences:
    """遍历全部会话的Turn（以及Fork继承的快照）收集对Action的引用。

    审批请求Item贡献计划标识与审批调用标识；带Trusted Action效果的工具结果Item贡献计划标识与
    输出调用标识。

    Args:
        sessions: 会话库。

    Returns:
        全部会话里的计划标识、审批调用标识与输出调用标识。

    Raises:
        KernelError: 读取会话时由会话库抛出。
    """
    plan_ids: set[UUID] = set()
    review_calls: set[UUID] = set()
    output_calls: set[UUID] = set()
    for thread_id in await sessions.thread_ids():
        thread = await sessions.get_thread(thread_id)
        collections: list[Iterable[Item]] = [turn.items for turn in thread.turns]
        if thread.fork_snapshot is not None:
            collections.append(thread.fork_snapshot.items)
        for items in collections:
            for item in items:
                content = item.content
                if isinstance(content, TrustedActionApprovalRequestContent):
                    plan_ids.add(content.plan_id)
                    review_calls.add(content.call_id)
                elif isinstance(content, ToolResultContent) and content.trusted_action is not None:
                    plan_ids.add(content.trusted_action.plan_id)
                    output_calls.add(content.call_id)
    return _SessionActionReferences(
        plan_ids=frozenset(plan_ids),
        review_call_ids=frozenset(review_calls),
        output_call_ids=frozenset(output_calls),
    )
