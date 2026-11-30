"""Workspace事务Action共享执行器：单租约逐成员发布与只观察恢复。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel, JsonValue

from harnessix.delivery.contracts import WorkspaceDiffDocument, WorkspaceTransactionRecord
from harnessix.delivery.diff import build_workspace_diff
from harnessix.delivery.filesystem import WorkspaceTransactionRuntime
from harnessix.delivery.store import SQLiteWorkspaceTransactionStore
from harnessix.delivery.trusted_action_contracts import build_workspace_action_review
from harnessix.domain.errors import KernelError
from harnessix.execution.public_tool_contracts import (
    MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES,
    WORKSPACE_PATCH_DIFF_PREVIEW_MARKER,
    workspace_patch_notes,
)
from harnessix.trusted_actions.contracts import ActionExecutionOutcome, ActionRoutePlan
from harnessix.workspace.leases import WorkspaceLeaseStore


class WorkspaceTransactionActionExecutor:
    """以Workspace Lease逐成员发布；取消后由Router转UNKNOWN且不自动续写。

    补丁与回滚共用的`TrustedActionExecutor`。事务必须已在审批前由各自的Planner保存：执行与对账
    都只加载它，缺失时不重建。对账只凭磁盘观察给出结论，不写Workspace文件。
    """

    def __init__(
        self,
        transactions: SQLiteWorkspaceTransactionStore,
        leases: WorkspaceLeaseStore,
        workspace_root: Callable[[str], Path],
        record_loader: Callable[[ActionRoutePlan, BaseModel], WorkspaceTransactionRecord],
        *,
        lease_seconds: float = 300.0,
        after_publish: Callable[[ActionRoutePlan, BaseModel, Path], None] | None = None,
    ) -> None:
        """装配执行器；不打开也不关闭传入的Store。

        Args:
            transactions: 事务账本。
            leases: Workspace租约Store。
            workspace_root: 由Workspace ID解析根目录。
            record_loader: 按Route计划与参数加载并核对已保存的事务记录；事务不存在时抛出
                `delivery_transaction_not_found`。
            lease_seconds: 一次执行持有Workspace租约的时长（秒），不超过3600。
            after_publish: 全部成员发布之后、释放租约之前调用的收尾。

        Raises:
            ValueError: `lease_seconds`不合法。
        """
        if type(lease_seconds) not in {int, float} or not 0 < lease_seconds <= 3600:
            raise ValueError("Workspace Patch租约时长无效")
        self._transactions = transactions
        self._record_loader = record_loader
        self._runtime = WorkspaceTransactionRuntime(transactions, leases)
        self._leases = leases
        self._workspace_root = workspace_root
        self._lease_seconds = float(lease_seconds)
        self._after_publish = after_publish

    async def execute(
        self,
        plan: ActionRoutePlan,
        arguments: BaseModel,
    ) -> ActionExecutionOutcome:
        """发布该计划对应的事务；实现`TrustedActionExecutor.execute`。

        取得Workspace租约后逐个成员发布，成员之间让出事件循环以接受取消。全部发布后返回
        `succeeded`：输出是发布摘要（各文件发布后的摘要与Diff预览），`artifact_sha256`是Review
        JSONL的摘要。发布途中的错误原样抛出，由Router按有副作用的Tool归类为未知效果，之后经
        `reconcile`核对。租约在任何情况下都会释放。
        """
        record = self._record_loader(plan, arguments)
        root = self._workspace_root(plan.execution.workspace.workspace_id)
        lease = self._leases.acquire(
            record.plan.source.workspace_id,
            f"workspace-patch:{plan.execution.plan_id}",
            ttl_seconds=self._lease_seconds,
        )
        try:
            while record.state != "published":
                # Task取消只在尚未开始下一个原子成员时生效；已进入的单成员必须完成记账。
                await asyncio.sleep(0)
                record = self._runtime.publish_next(
                    record.transaction_id,
                    root,
                    approval_fingerprint=record.plan.fingerprint,
                    lease=lease,
                )
            if self._after_publish is not None:
                # 仍持有Workspace租约：发布后的收尾不会与另一笔事务的成员写入交错。
                self._after_publish(plan, arguments, root)
        finally:
            self._leases.release(lease)
        return self._outcome(record, plan, origin="execution")

    async def reconcile(
        self,
        plan: ActionRoutePlan,
        arguments: BaseModel,
    ) -> ActionExecutionOutcome:
        """只凭磁盘观察核对事务的实际进度；实现`TrustedActionExecutor.reconcile`。

        - 全部成员已是后像：`succeeded`，输出与执行成功时相同（`origin`为`recovery`）。
        - 没有任何成员被写入：`failed`（`delivery_not_applied`）。
        - 只写了一部分、磁盘与计划对不上，或事务记录不存在：`manual_intervention`。

        不取租约，不写Workspace文件。
        """
        try:
            record = self._record_loader(plan, arguments)
        except KernelError as error:
            if error.code == "delivery_transaction_not_found":
                return ActionExecutionOutcome(
                    kind="manual_intervention",
                    error_code="delivery_plan_missing",
                )
            raise
        root = self._workspace_root(plan.execution.workspace.workspace_id)
        record = self._runtime.reconcile(record.transaction_id, root)
        return self._outcome(record, plan, origin="recovery")

    def _outcome(
        self,
        record: WorkspaceTransactionRecord,
        plan: ActionRoutePlan,
        *,
        origin: str,
    ) -> ActionExecutionOutcome:
        """把事务记录的状态换成执行结论；`origin`区分首次执行（`execution`）与对账（`recovery`）。"""
        if record.state == "published":
            diff = build_workspace_diff(record.plan, self._transactions)
            review = build_workspace_action_review(record.plan, diff.entries, diff.text)
            # 说明由规范化参数唯一确定：执行与恢复得到相同的结果（回滚的参数没有编辑，恒为空）。
            notes = workspace_patch_notes(plan.invocation.arguments)
            return ActionExecutionOutcome(
                kind="succeeded",
                output=_published_output(record, diff, origin, notes),
                artifact_sha256=hashlib.sha256(review.to_jsonl()).hexdigest(),
            )
        if record.state == "prepared" or (record.state == "interrupted" and record.cursor == 0):
            return ActionExecutionOutcome(kind="failed", error_code="delivery_not_applied")
        if origin == "execution":
            return ActionExecutionOutcome(kind="unknown", error_code="delivery_effect_unknown")
        return ActionExecutionOutcome(
            kind="manual_intervention",
            error_code=(
                "delivery_partial_effect"
                if record.state == "interrupted"
                else record.error_code or "delivery_effect_unknown"
            ),
        )


def _published_output(
    record: WorkspaceTransactionRecord,
    diff: WorkspaceDiffDocument,
    origin: str,
    notes: tuple[str, ...] = (),
) -> dict[str, JsonValue]:
    """v2成功摘要：各文件发布后摘要与有界Diff预览，供下一次编辑直接作expected_sha256。

    published只在每个成员的磁盘观察（完整字节SHA、大小、权限）等于计划after版本后才会记录，
    因此after.sha256就是已发布字节的摘要，而不是前镜像或模型提交的正文。
    有说明时是v3（多一个notes字段，ADR 0179）；没有说明时仍是v2，字节不变。
    """
    output = _published_summary(record, diff, origin)
    if not notes:
        return output
    return {
        **output,
        "spec_version": "harnessix.workspace-patch-output/v3",
        "notes": list(notes),
    }


def _published_summary(
    record: WorkspaceTransactionRecord, diff: WorkspaceDiffDocument, origin: str
) -> dict[str, JsonValue]:
    return {
        "spec_version": "harnessix.workspace-patch-output/v2",
        "transaction_id": str(record.transaction_id),
        "files": len(record.plan.mutations),
        "state": record.state,
        "origin": origin,
        "diff_sha256": diff.sha256,
        "changes": [
            {"path": mutation.path, "content_sha256": mutation.after.sha256}
            for mutation in record.plan.mutations
        ],
        "diff_preview": _diff_preview(diff.text, diff.utf8_bytes),
    }


def _diff_preview(text: str, total_bytes: int) -> dict[str, JsonValue]:
    """完整Diff的有界前缀：尽量在行尾截断，未截断时即完整Diff本身。"""
    if total_bytes <= MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES:
        return {"text": text, "total_bytes": total_bytes, "truncated": False}
    marker = WORKSPACE_PATCH_DIFF_PREVIEW_MARKER
    limit = MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES - len(marker.encode())
    # 每个字符至少1字节：先按字符切片，避免为4 KiB前缀编码最多64 MiB的完整Diff。
    head = text[:limit].encode("utf-8")[:limit]
    line_end = head.rfind(b"\n")
    # 正文是严格UTF-8；无换行时ignore只丢弃边界上未完整的最后一个码点。
    shown = head[: line_end + 1].decode() if line_end >= 0 else head.decode(errors="ignore")
    return {"text": shown + marker, "total_bytes": total_bytes, "truncated": True}
