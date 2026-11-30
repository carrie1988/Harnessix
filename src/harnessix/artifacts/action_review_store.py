"""Action Review Artifact的查询优先发布与Session引用校验。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID

import aiosqlite

from harnessix.artifacts.action_publication_snapshot import action_publication_snapshot
from harnessix.artifacts.contracts import ArtifactPolicy, ArtifactRef
from harnessix.artifacts.persistence import (
    ARTIFACT_READ_SELECT,
    insert_artifact,
    is_manifest_of_body,
    is_stored_action_row,
)
from harnessix.artifacts.publication import ArtifactPublicationGuard
from harnessix.domain.errors import KernelError
from harnessix.domain.models import EffectClass, utc_now
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.approvals import approval_for
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import (
    ToolCallContent,
    TrustedActionApprovalRequestContent,
    Turn,
)
from harnessix.thread.reducer import get_turn

# 发布事务内的配额检查：(连接, thread_id, turn_id, 正文字节数)，不足时抛`artifact_quota_exceeded`。
QuotaCheck = Callable[[aiosqlite.Connection, UUID, UUID, int], Awaitable[None]]
# 故障注入钩子：在发布的各阶段以阶段名调用，只供崩溃恢复测试使用。
FaultInjector = Callable[[str], None]


async def publish_action_review(
    session: SQLiteSessionStore,
    policy: ArtifactPolicy,
    fault: FaultInjector,
    check_quota: QuotaCheck,
    thread_id: UUID,
    turn_id: UUID,
    call: ToolCallContent,
    body: bytes,
    *,
    artifact_id: UUID,
    workspace_scope: str,
    expected_sequence: int,
    record_count: int,
    publication: ArtifactPublicationGuard | None = None,
) -> ArtifactRef:
    """发布或查询同一Review收据；提交确认丢失时不得生成新身份。

    查询优先：同一`call_id`已有Review行时不再写入，只核对它与本次请求的身份、作用域和正文完全
    相同，然后返回原收据；重试因此是幂等的，不刷新过期时间。首次发布在一个写事务内核对Session
    快照、调用仍待执行且还没有审批，以及配额，再插入正文。本函数不追加Session事件：引用这份
    Review的审批请求由调用方随后提交，在那之前正文读不出来。

    步骤：

    1. 事务外：确认Session有活跃宿主、调用是需要审批的写调用、Workspace作用域是SHA-256摘要，
       并生成候选收据。
    2. `BEGIN IMMEDIATE`后查询同一调用的Review行；已有时核对后提交并返回原收据。
    3. 否则核对Session快照与序号、调用仍待执行且还没有审批、配额，插入正文；提交前再确认宿主
       没有更换。
    4. 上述任一步抛出异常（包括提交确认丢失）时，用新连接再查询一次同一调用的Review行：已经
       存在就按第2步核对并返回原收据，否则原样抛出异常。

    Args:
        session: Artifact所在的Session Store。
        policy: 保留期与配额策略。
        fault: 故障注入钩子。
        check_quota: 发布事务内的配额检查。
        thread_id: 调用所属的Thread。
        turn_id: 调用所属的Turn。
        call: 需要审批的写调用。
        body: Review正文（有界JSONL，调用方已校验）。
        artifact_id: 稳定Artifact ID；重试必须用同一个值。
        workspace_scope: 受信Workspace能力给出的Scope（64位小写十六进制摘要）。
        expected_sequence: 调用方读到的Thread序号。
        record_count: 正文记录数。
        publication: 发布保护；None表示不检查正文、不签发证明。

    Returns:
        新发布的候选收据（`complete`为True），或同一调用已存在的原收据。

    Raises:
        KernelError: `artifact_runtime_required`（没有活跃宿主，或发布期间宿主已更换）、
            `artifact_invalid`、`artifact_conflict`（该调用已绑定另一份正文）、`sequence_conflict`、
            `tool_scope_mismatch`、`approval_mismatch`（该调用已有审批）、
            `artifact_quota_exceeded`，以及公开输出保护拒绝正文时的错误码。
    """

    owner = session._runtime_owner_token
    if owner is None:
        raise KernelError("artifact_runtime_required", "Action Review发布需要活跃Session宿主")
    _require_reviewable_call(call, workspace_scope)
    published_at = utc_now()
    candidate = ArtifactRef(
        artifact_id=artifact_id,
        sha256=hashlib.sha256(body).hexdigest(),
        size_bytes=len(body),
        records=record_count,
        complete=True,
        expires_at=published_at + timedelta(seconds=policy.ttl_seconds),
    )

    def match_stored(row: aiosqlite.Row) -> ArtifactRef:
        """核对已存的Review行与本次请求完全相同，返回原收据。"""
        return matching_action_review(
            row,
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call.call_id,
            artifact_id=artifact_id,
            workspace_scope=workspace_scope,
            body=body,
            record_count=record_count,
            publication=publication,
        )

    try:
        async with session._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            existing = await _stored_review(database, call.call_id)
            if existing is not None:
                matched = match_stored(existing)
                await database.commit()
                return matched
            thread = await action_publication_snapshot(
                session, database, thread_id, turn_id, expected_sequence, subject="Action Review"
            )
            ToolExecutionScope.for_pending_call(thread, turn_id, call)
            if approval_for(get_turn(thread, turn_id), call) is not None:
                raise KernelError("approval_mismatch", "Action Review不能替换已有审批")
            await check_quota(database, thread_id, turn_id, candidate.size_bytes)
            await insert_artifact(
                database,
                candidate,
                thread_id=thread_id,
                turn_id=turn_id,
                call_id=call.call_id,
                workspace_scope=workspace_scope,
                body=body,
                purpose="action_review",
                created_at=published_at,
                publication=publication,
            )
            fault("action_review.after_insert")
            if session._runtime_owner_token is not owner:
                raise KernelError("artifact_runtime_required", "Action Review发布期间宿主已关闭")
            await database.commit()
            fault("action_review.after_commit")
            return candidate
    except Exception:
        # COMMIT确认丢失时只查询原身份；不生成新Artifact或刷新TTL。
        async with session._connection() as database:
            existing = await _stored_review(database, call.call_id)
            if existing is not None:
                return match_stored(existing)
        raise


def _require_reviewable_call(call: ToolCallContent, workspace_scope: str) -> None:
    """要求调用是需要审批的写调用，且Workspace作用域是 64 位小写十六进制的SHA-256摘要。

    Args:
        call: 要发布Review的调用。
        workspace_scope: Workspace Scope。

    Raises:
        KernelError: `artifact_invalid`。
    """
    if (
        not call.requires_approval
        or call.effect_class is EffectClass.READ_ONLY
        or not re.fullmatch(r"[0-9a-f]{64}", workspace_scope)
    ):
        raise KernelError("artifact_invalid", "Action Review与写调用或Workspace不匹配")


async def _stored_review(
    database: aiosqlite.Connection,
    call_id: UUID,
) -> aiosqlite.Row | None:
    """查询同一调用已存的Review行；没有时返回None。

    Args:
        database: 已打开的连接。
        call_id: 调用ID；`UNIQUE(call_id, purpose)`保证至多一行。

    Returns:
        该调用用途为`action_review`的行；没有时为None。
    """
    cursor = await database.execute(
        ARTIFACT_READ_SELECT + " WHERE call_id = ? AND purpose = 'action_review'",
        (str(call_id),),
    )
    return await cursor.fetchone()


def matching_action_review(
    row: aiosqlite.Row,
    *,
    thread_id: UUID,
    turn_id: UUID,
    call_id: UUID,
    artifact_id: UUID,
    workspace_scope: str,
    body: bytes,
    record_count: int,
    publication: ArtifactPublicationGuard | None = None,
) -> ArtifactRef:
    """精确匹配稳定身份、作用域、正文和原始TTL。

    `publish_action_review`在同一调用已有Review行时用它核对重试与原发布完全相同。Review必须是
    完整的（`complete`为True）。

    Args:
        row: 同一调用已存的Review行。
        thread_id: 期望的Thread。
        turn_id: 期望的Turn。
        call_id: 期望的调用。
        artifact_id: 期望的Artifact ID。
        workspace_scope: 期望的Workspace Scope。
        body: 期望的正文。
        record_count: 期望的记录数。
        publication: 发布保护；给出时先核对行的来源证明。

    Returns:
        行里保存的原收据（过期时间不刷新）。

    Raises:
        KernelError: `artifact_conflict`，任一项不同或Manifest无法解析；`publication`核对证明
            失败时的错误码（例如`artifact_publication_unproven`）。
    """

    try:
        if publication is not None:
            publication.require_proof(row)
        ref = ArtifactRef.model_validate_json(row["manifest_json"])
        is_same_row = is_stored_action_row(
            row,
            purpose="action_review",
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call_id,
            workspace_scope=workspace_scope,
            artifact_id=artifact_id,
        )
        if (
            not is_same_row
            or not is_manifest_of_body(
                ref, artifact_id=artifact_id, body=body, record_count=record_count
            )
            or not ref.complete
            or row["body"] != body
        ):
            raise ValueError
        return ref
    except (ValueError, TypeError):
        raise KernelError("artifact_conflict", "Action Review身份已经绑定其他正文") from None


def validate_action_review_reference(
    row: aiosqlite.Row,
    turn: Turn,
    ref: ArtifactRef,
) -> ArtifactRef:
    """只有Session中的唯一Patch审批可使暂存Review对外可读。

    Args:
        row: 存档行，提供`call_id`。
        turn: 存档行所属的Turn。
        ref: 行内的Manifest。

    Returns:
        通过核对的`ref`。

    Raises:
        KernelError: `artifact_unreferenced`该调用还没有Trusted Action审批请求（调用方据此报
            `artifact_not_found`）；`artifact_corrupt`审批请求不是恰好一个、呈现方式不是
            `patch_batch`、引用的Diff Artifact不是`ref`，或`ref`不完整。
    """

    requests = [
        item.content
        for item in turn.items
        if isinstance(item.content, TrustedActionApprovalRequestContent)
        and str(item.content.call_id) == row["call_id"]
    ]
    if not requests:
        raise KernelError("artifact_unreferenced", "Action Review尚未绑定Session审批")
    if (
        len(requests) != 1
        or requests[0].presentation != "patch_batch"
        or requests[0].diff_artifact != ref
        or not ref.complete
    ):
        raise KernelError("artifact_corrupt", "Action Review引用不匹配")
    return ref
