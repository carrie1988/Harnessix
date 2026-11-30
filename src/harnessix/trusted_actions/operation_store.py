"""可信Action的Operation账本：一次执行或对账的租约、期限、尝试序号与结束方式。

Operation回答“谁在什么期限内负责这条执行中的Route”。Claim在把Route迁入`running`或`reconciling`
的同一事务里写下一条active记录，并把一次性Token交给调用方；提交结论时须出示该Token且宿主代次
未变，结论与Route迁移同事务提交。持有者消失后（进程退出、宿主更替），后来的宿主把记录标为
interrupted，同时把Route收敛为`unknown`。

本模块只提供Mixin，由`SQLiteActionAuditStore`组合；不调用执行器，也不解释结论的含义。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalOutcome, utc_now
from harnessix.trusted_actions.contracts import (
    ActionRouteSnapshot,
    ActionRouteState,
    ReconciliationConclusion,
)
from harnessix.trusted_actions.recovery_contracts import (
    ActionOperationPhase,
    ActionRouteOperation,
    ActionRuntimeFence,
    ClaimedActionOperation,
)


def initialize_action_operation_schema(database: sqlite3.Connection) -> None:
    """为Schema v1前向增加有期限的Route操作账本。"""

    database.executescript(
        """
        CREATE TABLE IF NOT EXISTS action_route_operations (
            operation_id TEXT PRIMARY KEY,
            plan_id TEXT NOT NULL,
            phase TEXT NOT NULL CHECK (phase IN ('execute', 'reconcile')),
            attempt INTEGER NOT NULL CHECK (attempt BETWEEN 1 AND 128),
            owner_generation INTEGER NOT NULL CHECK (owner_generation >= 1),
            owner_token_sha256 TEXT NOT NULL CHECK (length(owner_token_sha256) = 64),
            started_at TEXT NOT NULL,
            deadline TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN ('active', 'completed', 'interrupted')),
            completion_code TEXT,
            completed_at TEXT,
            UNIQUE(plan_id, phase, attempt),
            FOREIGN KEY(plan_id) REFERENCES action_route_plans(plan_id)
        ) STRICT;
        CREATE INDEX IF NOT EXISTS action_route_operations_active
            ON action_route_operations(state, deadline, plan_id);
        """
    )


# Operation期限的上限：自Claim起最多86400秒（24小时）。
_MAX_OPERATION_TIMEOUT_SECONDS = 86400
# 同一计划同一阶段的尝试上限；与`ActionRouteOperation.attempt`字段和表约束的上限128相同。
_MAX_OPERATION_ATTEMPT_COUNT = 128


class ActionOperationStoreSupport:
    """声明Operation切片依赖的Action Audit内部能力。"""

    _path: Path
    _db: sqlite3.Connection
    _require_runtime_owner: bool
    _runtime_fence: ActionRuntimeFence | None

    if TYPE_CHECKING:

        def load(self, plan_id: UUID) -> ActionRouteSnapshot: ...

        def _assert_runtime_owner(self) -> ActionRuntimeFence | None: ...

        @staticmethod
        def _token_digest(token: str) -> str: ...

        def _transition_in_transaction(
            self,
            plan_id: UUID,
            *,
            expected: frozenset[ActionRouteState],
            target: ActionRouteState,
            approval_outcome: ApprovalOutcome | None = None,
            approval_actor: str | None = None,
            executor_id: str | None = None,
            output_sha256: str | None = None,
            artifact_sha256: str | None = None,
            external_action_id: UUID | None = None,
            error_code: str | None = None,
            reconciliation: ReconciliationConclusion | None = None,
            occurred_at: datetime | None = None,
        ) -> ActionRouteSnapshot: ...


class ActionOperationClaimMixin(ActionOperationStoreSupport):
    """原子取得Execute或Reconcile操作租约。"""

    def claim_operation(
        self,
        plan_id: UUID,
        *,
        phase: ActionOperationPhase,
        timeout_seconds: float,
        max_attempts: int = _MAX_OPERATION_ATTEMPT_COUNT,
    ) -> ClaimedActionOperation:
        """为一次执行或对账取得Operation，并把Route原子迁入`running`或`reconciling`。

        同一事务里完成：核对宿主所有权、分配尝试序号、迁移Route并追加审计事件、写入active的
        Operation。Route不在预期状态（execute要求`ready`，reconcile要求`unknown`）时整体回滚，
        因此同一计划不会被两个调用方同时执行。

        Args:
            plan_id: 计划ID。
            phase: `execute`或`reconcile`。
            timeout_seconds: 自现在起的期限（秒），不超过86400。
            max_attempts: 该阶段的尝试上限。

        Returns:
            Operation记录与一次性Token；Token只在内存里，库中只存它的摘要。

        Raises:
            KernelError: `action_route_limits_invalid`期限或尝试上限超出范围；
                `action_reconciliation_exhausted`该阶段的尝试已达上限；
                `action_route_conflict`Route不在预期状态；宿主所有权失效时见`runtime_owner`。
        """

        is_timeout_valid = 0 < timeout_seconds <= _MAX_OPERATION_TIMEOUT_SECONDS
        is_attempt_limit_valid = 1 <= max_attempts <= _MAX_OPERATION_ATTEMPT_COUNT
        if not is_timeout_valid or not is_attempt_limit_valid:
            raise KernelError("action_route_limits_invalid", "Action Route期限或尝试上限无效")
        token = os.urandom(32).hex()
        now = utc_now()
        deadline = now + timedelta(seconds=timeout_seconds)
        expected: frozenset[ActionRouteState] = frozenset(
            {"ready"} if phase == "execute" else {"unknown"}
        )
        target: ActionRouteState = "running" if phase == "execute" else "reconciling"
        try:
            self._db.execute("BEGIN IMMEDIATE")
            fence = self._assert_runtime_owner()
            if fence is None:
                # 非产品测试Store仍获得可验证的进程内代次，不放宽操作租约合同。
                fence = ActionRuntimeFence(generation=1, token="0" * 64, acquired_at=now)
            attempt = self._next_attempt(plan_id, phase, max_attempts)
            current = self.load(plan_id)
            operation = ActionRouteOperation(
                operation_id=uuid4(),
                plan_id=plan_id,
                phase=phase,
                attempt=attempt,
                owner_generation=fence.generation,
                owner_token_sha256=self._token_digest(token),
                started_at=now,
                deadline=deadline,
            )
            self._transition_in_transaction(
                plan_id,
                expected=expected,
                target=target,
                executor_id=current.plan.binding.executor_id,
                external_action_id=current.plan.external_action_id,
            )
            self._insert_active_operation(operation)
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return ClaimedActionOperation(operation=operation, token=token)

    def _next_attempt(self, plan_id: UUID, phase: ActionOperationPhase, max_attempts: int) -> int:
        """在调用方的事务里分配该计划该阶段的下一个尝试序号（已用的最大序号加1，从1开始）。

        Raises:
            KernelError: `action_reconciliation_exhausted`，新序号超过`max_attempts`。
        """
        row = self._db.execute(
            "SELECT COALESCE(MAX(attempt), 0) FROM action_route_operations "
            "WHERE plan_id = ? AND phase = ?",
            (str(plan_id), phase),
        ).fetchone()
        attempt = int(row[0]) + 1
        if attempt > max_attempts:
            raise KernelError("action_reconciliation_exhausted", "Action对账尝试已经耗尽")
        return attempt

    def _insert_active_operation(self, operation: ActionRouteOperation) -> None:
        """在调用方的事务里写入一条`active`状态的Operation记录，完成码与完成时间为空。"""
        self._db.execute(
            "INSERT INTO action_route_operations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(operation.operation_id),
                str(operation.plan_id),
                operation.phase,
                operation.attempt,
                operation.owner_generation,
                operation.owner_token_sha256,
                operation.started_at.isoformat(),
                operation.deadline.isoformat(),
                "active",
                None,
                None,
            ),
        )


class ActionOperationCompleteMixin(ActionOperationStoreSupport):
    """校验Fence与能力Token后原子提交操作结果。"""

    def complete_operation(
        self,
        claim: ClaimedActionOperation,
        *,
        target: ActionRouteState,
        executor_id: str,
        output_sha256: str | None = None,
        artifact_sha256: str | None = None,
        external_action_id: UUID | None = None,
        error_code: str | None = None,
        reconciliation: ReconciliationConclusion | None = None,
    ) -> ActionRouteSnapshot:
        """提交一次Operation的结论：Route迁到`target`、追加审计事件、Operation标为completed。

        三者在同一事务里完成。只有Claim时的持有者能提交：宿主代次须未变，Operation须仍为active，
        出示的Token须与库中摘要相符。已被后来的宿主标为interrupted的Operation提交失败，
        Route保持`unknown`。

        Raises:
            KernelError: `action_runtime_fence_lost`宿主所有权已更替；
                `action_operation_stale`Operation已不是active，或Token不符；
                `action_route_conflict`、`action_route_transition`Route状态与预期不符或迁移不合法。
        """

        operation = claim.operation
        expected: frozenset[ActionRouteState] = frozenset(
            {"running"} if operation.phase == "execute" else {"reconciling"}
        )
        completion_code = error_code or target
        now = utc_now()
        try:
            self._db.execute("BEGIN IMMEDIATE")
            fence = self._assert_runtime_owner()
            if fence is not None and (operation.owner_generation != fence.generation):
                raise KernelError("action_runtime_fence_lost", "Action操作Owner已经失效")
            self._require_active_operation(claim)
            self._transition_in_transaction(
                operation.plan_id,
                expected=expected,
                target=target,
                executor_id=executor_id,
                output_sha256=output_sha256,
                artifact_sha256=artifact_sha256,
                external_action_id=external_action_id,
                error_code=error_code,
                reconciliation=reconciliation,
            )
            updated = self._db.execute(
                "UPDATE action_route_operations SET state = 'completed', completion_code = ?, "
                "completed_at = ? WHERE operation_id = ? AND state = 'active'",
                (completion_code, now.isoformat(), str(operation.operation_id)),
            )
            if updated.rowcount != 1:
                raise KernelError("action_operation_stale", "Action操作状态并发变化")
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return self.load(operation.plan_id)

    def _require_active_operation(self, claim: ClaimedActionOperation) -> None:
        """在调用方的事务里确认`claim`仍是这条Operation的有效能力。

        条件全部成立才有效：库里这条Operation（按ID、计划、阶段与尝试序号查找）存在，记录的Owner
        代次与Token摘要等于Claim时的值，状态仍是`active`；出示的Token的摘要等于记录的摘要。
        只有Claim的持有者拿得到Token，所以别的调用方无法提交这条Operation的结论。

        Raises:
            KernelError: `action_operation_stale`，任一条件不成立（例如Operation已被后来的宿主
                标为`interrupted`）。
        """
        operation = claim.operation
        row = self._db.execute(
            "SELECT owner_generation, owner_token_sha256, state FROM action_route_operations "
            "WHERE operation_id = ? AND plan_id = ? AND phase = ? AND attempt = ?",
            (
                str(operation.operation_id),
                str(operation.plan_id),
                operation.phase,
                operation.attempt,
            ),
        ).fetchone()
        if row != (
            operation.owner_generation,
            operation.owner_token_sha256,
            "active",
        ) or operation.owner_token_sha256 != self._token_digest(claim.token):
            raise KernelError("action_operation_stale", "Action操作能力已经失效")


class ActionOperationRecoveryMixin(ActionOperationStoreSupport):
    """中断遗留Operation并提供恢复扫描所需的只读清单。"""

    def interrupt_operation(self, plan_id: UUID, *, error_code: str) -> ActionRouteSnapshot:
        """新Owner将遗留执行原子标为UNKNOWN；不会调用Execute或伪造确定终态。

        Route不在`running`或`reconciling`时不做任何改动，原样返回。

        Args:
            plan_id: 计划ID。
            error_code: 中断原因，写入Operation与审计事件。
        """

        now = utc_now()
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._assert_runtime_owner()
            current = self.load(plan_id)
            if current.state not in {"running", "reconciling"}:
                self._db.execute("COMMIT")
                return current
            phase = "execute" if current.state == "running" else "reconcile"
            self._db.execute(
                "UPDATE action_route_operations SET state = 'interrupted', "
                "completion_code = ?, completed_at = ? "
                "WHERE operation_id = (SELECT operation_id FROM action_route_operations "
                "WHERE plan_id = ? AND phase = ? AND state = 'active' "
                "ORDER BY attempt DESC LIMIT 1) AND state = 'active'",
                (error_code, now.isoformat(), str(plan_id), phase),
            )
            self._transition_in_transaction(
                plan_id,
                expected=frozenset({current.state}),
                target="unknown",
                executor_id=current.plan.binding.executor_id,
                external_action_id=current.plan.external_action_id,
                error_code=error_code,
                reconciliation=("unknown" if current.state == "reconciling" else None),
                occurred_at=now,
            )
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return self.load(plan_id)

    def operations(self, *, active_only: bool = False) -> tuple[ActionRouteOperation, ...]:
        """按(计划ID, 阶段, 尝试序号)顺序返回Operation记录；`active_only`时只返回仍为active的。

        Raises:
            KernelError: `action_audit_store_corrupt`，记录无法解码。
        """
        where = "WHERE state = 'active'" if active_only else ""
        rows = self._db.execute(
            "SELECT operation_id, plan_id, phase, attempt, owner_generation, "
            "owner_token_sha256, started_at, deadline, state, completion_code, completed_at "
            f"FROM action_route_operations {where} ORDER BY plan_id, phase, attempt"
        ).fetchall()
        try:
            return tuple(
                ActionRouteOperation(
                    operation_id=UUID(row[0]),
                    plan_id=UUID(row[1]),
                    phase=row[2],
                    attempt=row[3],
                    owner_generation=row[4],
                    owner_token_sha256=row[5],
                    started_at=datetime.fromisoformat(row[6]),
                    deadline=datetime.fromisoformat(row[7]),
                    state=row[8],
                    completion_code=row[9],
                    completed_at=(datetime.fromisoformat(row[10]) if row[10] else None),
                )
                for row in rows
            )
        except (ValidationError, ValueError, TypeError):
            raise KernelError("action_audit_store_corrupt", "Action操作记录损坏") from None

    def routes(self) -> tuple[ActionRouteSnapshot, ...]:
        """按稳定Plan ID返回全部Route；用于有界启动完整性扫描。"""

        rows = self._db.execute(
            "SELECT plan_id FROM action_route_snapshots ORDER BY plan_id"
        ).fetchall()
        try:
            return tuple(self.load(UUID(row[0])) for row in rows)
        except (TypeError, ValueError):
            raise KernelError("action_audit_store_corrupt", "Action Route索引损坏") from None


class ActionOperationStoreMixin(
    ActionOperationClaimMixin,
    ActionOperationCompleteMixin,
    ActionOperationRecoveryMixin,
):
    """组合Action操作租约、完成与中断恢复能力。"""
