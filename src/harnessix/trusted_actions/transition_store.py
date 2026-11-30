"""可信Action状态迁移存储：以CAS推进Route投影，并在同一事务里追加连续的哈希链审计事件。

合法迁移只由`contracts.ALLOWED_ROUTE_TRANSITIONS`决定。一次迁移有三重保护：调用方声明的预期
当前状态、状态机表、以及以(状态, 序号, 最后事件摘要)为条件的CAS更新。任何一项不成立都抛出
`KernelError`并回滚事务，Route投影与事件表保持迁移前的样子。
"""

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
    """在调用方已开启的事务里迁移Route状态并追加审计事件；由`SQLiteActionAuditStore`组合。

    本类不开启、不提交事务，因此迁移可以与Operation记录的写入放进同一事务
    （见`operation_store.py`）。
    """

    # 审计库的SQLite连接，由组合类在`__init__`里打开。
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

        流程：
        1. 读出并核对当前投影；
        2. 当前状态不在`expected`内时以`action_route_conflict`失败（防止调用方在过时的状态上
           作决定）；`target`不在状态机表允许的集合里时以`action_route_transition`失败
           （防止终态被离开、`unknown`被重新执行）；
        3. 构造序号加一、接在最后一条事件之后的审计事件；
        4. 以CAS更新投影，再追加事件；
        5. 读回迁移后的投影。
        任一步失败都由调用方回滚整个事务。

        Args:
            plan_id: 计划ID。
            expected: 允许的当前状态集合。
            target: 目标状态。
            approval_outcome: 审批结果；只有审批迁移传入，须与`approval_actor`成对。
            approval_actor: 审批人标识原文；事件只保存其摘要。
            executor_id: 写入事件的执行器身份；None表示本次迁移不涉及执行器。
            output_sha256: 结论输出的规范JSON摘要；没有输出时为None。
            artifact_sha256: 执行器声明的输出存档摘要；没有存档时为None。
            external_action_id: 计划的外部Action身份；不是外部对账Tool时为None。
            error_code: 迁移的原因码；成功、批准与Claim迁移为None。
            reconciliation: 由对账得出的结论；其余迁移为None。
            occurred_at: 迁移时间；None时取当前UTC时间。该时间同时写入投影的`updated_at`。

        Returns:
            迁移后的Route投影（同一事务内读回，尚未提交）。

        Raises:
            KernelError: `action_route_not_found`；`action_audit_store_corrupt`记录损坏；
                `action_route_conflict`状态不在预期内或并发变化；
                `action_route_transition`该迁移不被状态机允许。
        """
        current = self.load(plan_id)
        if current.state not in expected:
            raise KernelError("action_route_conflict", "Action状态与预期不一致")
        if target not in ALLOWED_ROUTE_TRANSITIONS[current.state]:
            raise KernelError("action_route_transition", "Action状态迁移不合法")
        # 事件时间与投影更新时间取同一个值。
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

        Args:
            plan_id: 计划ID。
            current: 迁移前读出的投影，提供CAS条件。
            event: 本次迁移的审计事件，提供新的状态、序号与摘要。
            now: 写入`updated_at`的时间（带时区）。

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
        """把审计事件追加到哈希链末尾；`(plan_id, sequence)`与摘要的唯一约束拒绝重复追加。

        Args:
            plan_id: 计划ID。
            event: 已构造并通过校验的审计事件。

        Raises:
            sqlite3.IntegrityError: 同一计划同一序号或同一摘要的事件已存在。
        """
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
    """提供自带事务的Route迁移入口`transition`；由`SQLiteActionAuditStore`组合。"""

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

        流程：`BEGIN IMMEDIATE`取得写锁，核对宿主所有权，调用`_transition_in_transaction`，提交；
        任一步失败都回滚，Route状态不变；提交后读回投影。

        Args:
            plan_id: 计划ID。
            expected: 允许的当前状态；Route不在其中则拒绝。
            target: 目标状态。
            approval_outcome: 审批结果；只有审批迁移传入，须与`approval_actor`成对。
            approval_actor: 审批人标识原文；事件只保存其摘要。
            executor_id: 写入事件的执行器身份；None表示本次迁移不涉及执行器。
            output_sha256: 结论输出的规范JSON摘要；没有输出时为None。
            artifact_sha256: 执行器声明的输出存档摘要；没有存档时为None。
            external_action_id: 计划的外部Action身份；不是外部对账Tool时为None。
            error_code: 迁移的原因码；批准迁移为None。
            reconciliation: 由对账得出的结论；其余迁移为None。
            occurred_at: 迁移时间；None时取当前UTC时间。

        Returns:
            提交后读回的Route投影。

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
