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
from harnessix.artifacts.persistence import ARTIFACT_READ_SELECT, insert_artifact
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

    Raises:
        KernelError: `artifact_runtime_required`（没有活跃宿主，或发布期间宿主已更换）、
            `artifact_invalid`、`artifact_conflict`（该调用已绑定另一份正文）、`sequence_conflict`、
            `tool_scope_mismatch`、`approval_mismatch`（该调用已有审批）、
            `artifact_quota_exceeded`，以及公开输出保护拒绝正文时的错误码。
    """

    owner = session._runtime_owner_token
    if owner is None:
        raise KernelError("artifact_runtime_required", "Action Review发布需要活跃Session宿主")
    if (
        not call.requires_approval
        or call.effect_class is EffectClass.READ_ONLY
        or not re.fullmatch(r"[0-9a-f]{64}", workspace_scope)
    ):
        raise KernelError("artifact_invalid", "Action Review与写调用或Workspace不匹配")
    published_at = utc_now()
    candidate = ArtifactRef(
        artifact_id=artifact_id,
        sha256=hashlib.sha256(body).hexdigest(),
        size_bytes=len(body),
        records=record_count,
        complete=True,
        expires_at=published_at + timedelta(seconds=policy.ttl_seconds),
    )
    try:
        async with session._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            existing = await _stored_review(database, call.call_id)
            if existing is not None:
                matched = matching_action_review(
                    existing,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    call_id=call.call_id,
                    artifact_id=artifact_id,
                    workspace_scope=workspace_scope,
                    body=body,
                    record_count=record_count,
                    publication=publication,
                )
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
                return matching_action_review(
                    existing,
                    thread_id=thread_id,
                    turn_id=turn_id,
                    call_id=call.call_id,
                    artifact_id=artifact_id,
                    workspace_scope=workspace_scope,
                    body=body,
                    record_count=record_count,
                    publication=publication,
                )
        raise


async def _stored_review(
    database: aiosqlite.Connection,
    call_id: UUID,
) -> aiosqlite.Row | None:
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
    """精确匹配稳定身份、作用域、正文和原始TTL。"""

    try:
        if publication is not None:
            publication.require_proof(row)
        ref = ArtifactRef.model_validate_json(row["manifest_json"])
        if (
            row["state"] != "published"
            or row["purpose"] != "action_review"
            or row["thread_id"] != str(thread_id)
            or row["turn_id"] != str(turn_id)
            or row["call_id"] != str(call_id)
            or row["workspace_scope"] != workspace_scope
            or row["artifact_id"] != str(artifact_id)
            or ref.artifact_id != artifact_id
            or ref.sha256 != hashlib.sha256(body).hexdigest()
            or ref.size_bytes != len(body)
            or ref.records != record_count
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
    """只有Session中的唯一Patch审批可使暂存Review对外可读。"""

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
