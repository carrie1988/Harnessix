"""可信Action状态迁移存储：以CAS追加连续Hash链审计。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalOutcome, utc_now
from harnessix.trusted_actions.contracts import (
    ALLOWED_ROUTE_TRANSITIONS,
    ActionAuditEvent,
    ActionRouteSnapshot,
    ActionRouteState,
    ReconciliationConclusion,
    build_audit_event,
)
from harnessix.trusted_actions.recovery_contracts import ActionRuntimeFence


class ActionTransitionCommitMixin:
    """在调用方事务内提交Route状态与连续审计事件。"""

    _db: sqlite3.Connection

    if TYPE_CHECKING:

        def load(self, plan_id: UUID) -> ActionRouteSnapshot: ...

        def _assert_runtime_owner(self) -> ActionRuntimeFence | None: ...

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
    ) -> ActionRouteSnapshot:
        """在调用方已开启的事务里把Route从`expected`之一迁到`target`，并追加一条审计事件。

        三重保护：当前状态必须在`expected`内；迁移必须在`ALLOWED_ROUTE_TRANSITIONS`里；
        更新语句以状态、序号与最后事件摘要为条件（CAS），期间被别的连接改过则影响0行。
        事务的开启、提交与回滚由调用方负责，迁移因此可以与Operation记录同事务提交。

        Raises:
            KernelError: `action_route_conflict`状态不在预期内或并发变化；
                `action_route_transition`该迁移不被状态机允许。
        """
        current = self.load(plan_id)
        if current.state not in expected:
            raise KernelError("action_route_conflict", "Action状态与预期不一致")
        if target not in ALLOWED_ROUTE_TRANSITIONS[current.state]:
            raise KernelError("action_route_transition", "Action状态迁移不合法")
        now = occurred_at or utc_now()
        event = build_audit_event(
            current.plan,
            sequence=current.sequence + 1,
            from_state=current.state,
            to_state=target,
            previous_digest=current.last_event_digest,
            approval_outcome=approval_outcome,
            approval_actor=approval_actor,
            executor_id=executor_id,
            output_sha256=output_sha256,
            artifact_sha256=artifact_sha256,
            external_action_id=external_action_id,
            error_code=error_code,
            reconciliation=reconciliation,
            occurred_at=now,
        )
        self._advance_projection(plan_id, current, event, now)
        self._append_event(plan_id, event)
        return self.load(plan_id)

    def _advance_projection(
        self,
        plan_id: UUID,
        current: ActionRouteSnapshot,
        event: ActionAuditEvent,
        now: datetime,
    ) -> None:
        """以CAS把Route投影改成`event`之后的状态、序号与最后事件摘要。

        更新语句以投影当前的状态、序号与最后事件摘要为条件：读出`current`之后别的连接改过这一行
        时，语句影响0行，迁移整体失败，不会覆盖别人的进度。

        Raises:
            KernelError: `action_route_conflict`，更新影响的行数不是1。
        """
        updated = self._db.execute(
            "UPDATE action_route_snapshots SET state = ?, sequence = ?, "
            "last_event_digest = ?, updated_at = ? "
            "WHERE plan_id = ? AND state = ? AND sequence = ? AND last_event_digest = ?",
            (
                event.to_state,
                event.sequence,
                event.digest,
                now.isoformat(),
                str(plan_id),
                current.state,
                current.sequence,
                current.last_event_digest,
            ),
        )
        if updated.rowcount != 1:
            raise KernelError("action_route_conflict", "Action状态并发变化")

    def _append_event(self, plan_id: UUID, event: ActionAuditEvent) -> None:
        """把审计事件追加到哈希链末尾；`(plan_id, sequence)`与摘要的唯一约束拒绝重复追加。"""
        self._db.execute(
            "INSERT INTO action_audit_events VALUES (?, ?, ?, ?)",
            (
                str(plan_id),
                event.sequence,
                event.digest,
                event.model_dump_json(warnings="error"),
            ),
        )


class ActionTransitionStoreMixin(ActionTransitionCommitMixin):
    """集中Route状态CAS与审计事件同事务提交。"""

    def transition(
        self,
        plan_id: UUID,
        *,
        expected: Iterable[ActionRouteState],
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
    ) -> ActionRouteSnapshot:
        """在独立事务里做一次Route状态迁移并追加审计事件，返回迁移后的投影。

        用于不涉及Operation的迁移（审批决定、未开始计划的结束、转人工处置）；执行与对账的迁移经
        `claim_operation`和`complete_operation`，与Operation记录同事务提交。审批、执行器、摘要与
        错误码等参数原样写入审计事件。

        Args:
            plan_id: 计划ID。
            expected: 允许的当前状态；Route不在其中则拒绝。
            target: 目标状态。

        Raises:
            KernelError: `action_route_not_found`；`action_route_conflict`当前状态不在`expected`内
                或并发变化；`action_route_transition`该迁移不被状态机允许；
                宿主所有权失效时见`runtime_owner`。
        """
        expected_set = frozenset(expected)
        try:
            self._db.execute("BEGIN IMMEDIATE")
            self._assert_runtime_owner()
            self._transition_in_transaction(
                plan_id,
                expected=expected_set,
                target=target,
                approval_outcome=approval_outcome,
                approval_actor=approval_actor,
                executor_id=executor_id,
                output_sha256=output_sha256,
                artifact_sha256=artifact_sha256,
                external_action_id=external_action_id,
                error_code=error_code,
                reconciliation=reconciliation,
                occurred_at=occurred_at,
            )
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        return self.load(plan_id)
