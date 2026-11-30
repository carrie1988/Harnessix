"""Trusted Process Action输出的查询优先发布与Session引用校验。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID

import aiosqlite
from pydantic import JsonValue

from harnessix.artifacts.action_publication_snapshot import action_publication_snapshot
from harnessix.artifacts.contracts import (
    ARTIFACT_OMITTED_KEY,
    ARTIFACT_PROTECTION_LIMIT,
    ARTIFACT_STORAGE_FULL,
    ArtifactPolicy,
    ArtifactRef,
)
from harnessix.artifacts.persistence import (
    ARTIFACT_READ_SELECT,
    insert_artifact,
    is_manifest_of_body,
    is_stored_action_row,
)
from harnessix.artifacts.publication import ArtifactPublicationGuard
from harnessix.domain.errors import KernelError
from harnessix.domain.models import ApprovalOutcome, EffectClass, utc_now
from harnessix.processes.trusted_output import (
    LEGACY_PREVIEW_VERSIONS,
    parse_trusted_process_output,
    trusted_process_public_output,
)
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.approvals import approval_for, approval_matches
from harnessix.thread.execution_scope import inspection_scope
from harnessix.thread.models import (
    ItemStatus,
    Thread,
    ToolCallContent,
    ToolResultContent,
    TrustedActionApprovalRequestContent,
    Turn,
)
from harnessix.thread.reducer import get_turn

# 发布事务内的配额检查：(连接, thread_id, turn_id, 正文字节数)，不足时抛`artifact_quota_exceeded`。
QuotaCheck = Callable[[aiosqlite.Connection, UUID, UUID, int], Awaitable[None]]
# 故障注入钩子：在发布的各阶段以阶段名调用，只供崩溃恢复测试使用。
FaultInjector = Callable[[str], None]
# 命令已经执行时完整输出不保存的原因：存不下（ADR 0163），或太大、保护检查超出资源上限（ADR 0174）。
# 检查超时同时用完了输出投影的期限，不在此列，仍按原样失败。
_UNSAVED_OUTPUT = {
    "artifact_quota_exceeded": ARTIFACT_STORAGE_FULL,
    "public_output_limit": ARTIFACT_PROTECTION_LIMIT,
}


class ActionOutputArtifactMixin:
    """把Trusted Process输出发布职责从通用SQLite Store中隔离。"""

    _fault: FaultInjector
    _publication: ArtifactPublicationGuard

    @property
    def session(self) -> SQLiteSessionStore:
        """Artifact所在的Session Store；由具体的Artifact存储提供。"""
        raise NotImplementedError

    @property
    def policy(self) -> ArtifactPolicy:
        """生效的保留期与配额；由具体的Artifact存储提供。"""
        raise NotImplementedError

    async def action_recovery_inventory(self) -> tuple[tuple[str, UUID], ...]:
        """读取Action专用Artifact的Purpose与Call身份；不返回正文、路径或摘要。"""

        async with self.session._connection() as database:
            cursor = await database.execute(
                "SELECT purpose, call_id FROM agent_artifacts "
                "WHERE purpose IN ('action_review', 'action_output') "
                "ORDER BY purpose, call_id"
            )
            rows = await cursor.fetchall()
        try:
            return tuple((row[0], UUID(row[1])) for row in rows)
        except (TypeError, ValueError):
            raise KernelError("artifact_corrupt", "Action Artifact索引损坏") from None

    async def _check_quota(
        self,
        database: aiosqlite.Connection,
        thread_id: UUID,
        turn_id: UUID,
        size: int,
    ) -> None:
        """发布事务内的配额检查；由具体的Artifact存储提供。"""
        raise NotImplementedError

    async def publish_action_output(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        body: bytes,
        *,
        artifact_id: UUID,
        workspace_scope: str,
        expected_sequence: int,
    ) -> ArtifactRef:
        """查询优先发布可信Process终态输出；结果提交前正文保持不可读。"""

        from harnessix.artifacts.sqlite import records

        return await publish_action_output(
            self.session,
            self.policy,
            self._fault,
            self._check_quota,
            thread_id,
            turn_id,
            call,
            body,
            artifact_id=artifact_id,
            workspace_scope=workspace_scope,
            expected_sequence=expected_sequence,
            record_count=len(records(body)),
            publication=self._publication,
        )

    async def archive_action_output(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        body: bytes,
        *,
        artifact_id: UUID,
        workspace_scope: str,
        expected_sequence: int,
    ) -> dict[str, JsonValue]:
        """返回公开输出的存档字段；命令已经执行，存不下或检查做不完时结果照常提交、不带存档。"""

        try:
            reference = await self.publish_action_output(
                thread_id,
                turn_id,
                call,
                body,
                artifact_id=artifact_id,
                workspace_scope=workspace_scope,
                expected_sequence=expected_sequence,
            )
        except KernelError as error:
            if error.code not in _UNSAVED_OUTPUT:
                raise
            return {ARTIFACT_OMITTED_KEY: _UNSAVED_OUTPUT[error.code]}
        return {"artifact": reference.model_dump(mode="json")}


def _validated_output_reference(
    policy: ArtifactPolicy,
    call: ToolCallContent,
    body: bytes,
    *,
    artifact_id: UUID,
    workspace_scope: str,
    record_count: int,
) -> tuple[ArtifactRef, str]:
    """校验可信输出正文、写调用和Workspace，并生成待发布收据。"""

    try:
        document = parse_trusted_process_output(body)
    except ValueError:
        raise KernelError("artifact_invalid", "Action输出正文不符合可信Process契约") from None
    if (
        not call.requires_approval
        or call.effect_class is EffectClass.READ_ONLY
        or not re.fullmatch(r"[0-9a-f]{64}", workspace_scope)
    ):
        raise KernelError("artifact_invalid", "Action输出与写调用或Workspace不匹配")
    return (
        ArtifactRef(
            artifact_id=artifact_id,
            sha256=hashlib.sha256(body).hexdigest(),
            size_bytes=len(body),
            records=record_count,
            complete=document.summary.complete,
            expires_at=utc_now() + timedelta(seconds=policy.ttl_seconds),
        ),
        document.summary.process_id,
    )


def _require_approved_process_output(
    thread: Thread,
    turn_id: UUID,
    call: ToolCallContent,
    process_id: str,
) -> None:
    """要求输出绑定同一Session中已批准且未漂移的Process计划。"""

    turn = get_turn(thread, turn_id)
    item = approval_for(turn, call)
    if (
        item is None
        or item.status is not ItemStatus.COMPLETED
        or not isinstance(item.content, TrustedActionApprovalRequestContent)
        or item.content.presentation != "process"
        or item.content.decision is None
        or item.content.decision.outcome is not ApprovalOutcome.APPROVED
        or not approval_matches(thread, turn, call, item.content)
        or str(item.content.plan_id) != process_id
    ):
        raise KernelError("approval_mismatch", "Action输出缺少匹配的Process批准")


async def publish_action_output(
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
    """发布或查询同一终态输出收据；Session结果提交前正文不可见。

    查询优先：同一`call_id`已有输出行时不再写入，只核对它与本次请求的身份、作用域和正文完全相同，
    然后返回原收据。因此提交确认丢失后的重试是幂等的，不产生第二份Artifact，也不刷新过期时间。
    首次发布在一个写事务内核对Session快照、调用仍待结算、Process计划已获批准以及配额，再插入
    正文。本函数不追加Session事件：引用这份输出的结果由调用方随后提交，在那之前正文读不出来。

    步骤：

    1. 事务外：确认Session有活跃宿主，校验正文与调用并生成候选收据
       （见`_validated_output_reference`）。
    2. `BEGIN IMMEDIATE`后查询同一调用的输出行；已有时核对后提交并返回原收据。
    3. 否则核对Session快照与序号、调用仍待结算、Process计划已获批准、配额，插入正文；提交前再
       确认宿主没有更换。
    4. 上述任一步抛出异常（包括提交确认丢失）时，用新连接再查询一次同一调用的输出行：已经存在
       就按第2步核对并返回原收据，否则原样抛出异常。

    Raises:
        KernelError: `artifact_runtime_required`（没有活跃宿主，或发布期间宿主已更换）、
            `artifact_invalid`、`artifact_conflict`（该调用已绑定另一份正文）、`sequence_conflict`、
            `tool_scope_mismatch`、`approval_mismatch`、`artifact_quota_exceeded`，以及公开输出
            保护拒绝正文时的错误码。
    """

    owner = session._runtime_owner_token
    if owner is None:
        raise KernelError("artifact_runtime_required", "Action输出发布需要活跃Session宿主")
    candidate, process_id = _validated_output_reference(
        policy,
        call,
        body,
        artifact_id=artifact_id,
        workspace_scope=workspace_scope,
        record_count=record_count,
    )
    published_at = candidate.expires_at - timedelta(seconds=policy.ttl_seconds)

    def match_stored(row: aiosqlite.Row) -> ArtifactRef:
        """核对已存的输出行与本次请求完全相同，返回原收据。"""
        return matching_action_output(
            row,
            thread_id=thread_id,
            turn_id=turn_id,
            call_id=call.call_id,
            artifact_id=artifact_id,
            workspace_scope=workspace_scope,
            body=body,
            record_count=record_count,
            complete=candidate.complete,
            publication=publication,
        )

    try:
        async with session._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            existing = await _stored_output(database, call.call_id)
            if existing is not None:
                matched = match_stored(existing)
                await database.commit()
                return matched
            thread = await action_publication_snapshot(
                session, database, thread_id, turn_id, expected_sequence, subject="Action输出"
            )
            # 只结算已执行Process的终态，不授予执行许可；取消收尾时调用仍待结算，对账终态同样发布。
            inspection_scope(thread, get_turn(thread, turn_id), call)
            _require_approved_process_output(thread, turn_id, call, process_id)
            await check_quota(database, thread_id, turn_id, candidate.size_bytes)
            await insert_artifact(
                database,
                candidate,
                thread_id=thread_id,
                turn_id=turn_id,
                call_id=call.call_id,
                workspace_scope=workspace_scope,
                body=body,
                purpose="action_output",
                created_at=published_at,
                publication=publication,
            )
            fault("action_output.after_insert")
            if session._runtime_owner_token is not owner:
                raise KernelError("artifact_runtime_required", "Action输出发布期间宿主已关闭")
            await database.commit()
            fault("action_output.after_commit")
            return candidate
    except Exception:
        # COMMIT确认丢失时只匹配原身份；不生成新Artifact或刷新TTL。
        async with session._connection() as database:
            existing = await _stored_output(database, call.call_id)
            if existing is not None:
                return match_stored(existing)
        raise


async def _stored_output(
    database: aiosqlite.Connection,
    call_id: UUID,
) -> aiosqlite.Row | None:
    """查询同一调用已存的输出行；没有时返回None。"""
    cursor = await database.execute(
        ARTIFACT_READ_SELECT + " WHERE call_id = ? AND purpose = 'action_output'",
        (str(call_id),),
    )
    return await cursor.fetchone()


def matching_action_output(
    row: aiosqlite.Row,
    *,
    thread_id: UUID,
    turn_id: UUID,
    call_id: UUID,
    artifact_id: UUID,
    workspace_scope: str,
    body: bytes,
    record_count: int,
    complete: bool,
    publication: ArtifactPublicationGuard | None = None,
) -> ArtifactRef:
    """精确匹配稳定身份、作用域、正文、完整性和原始TTL。"""

    try:
        if publication is not None:
            publication.require_proof(row)
        ref = ArtifactRef.model_validate_json(row["manifest_json"])
        is_same_row = is_stored_action_row(
            row,
            purpose="action_output",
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
            or ref.complete != complete
            or row["body"] != body
        ):
            raise ValueError
        return ref
    except (ValueError, TypeError):
        raise KernelError("artifact_conflict", "Action输出身份已经绑定其他正文") from None


def validate_action_output_body(
    row: aiosqlite.Row,
    thread: Thread,
    ref: ArtifactRef,
    body: bytes,
) -> None:
    """核对归档正文摘要与已提交Session Tool Result完全一致。"""

    try:
        document = parse_trusted_process_output(body)
        turn = get_turn(thread, UUID(row["turn_id"]))
        result = _single_result(turn, row["call_id"])
        if not isinstance(result.output, dict):
            raise ValueError
        public = {key: value for key, value in result.output.items() if key != "artifact"}
        version = public.get("version")
        expected = trusted_process_public_output(
            document,
            include_preview=version == "trusted-process-output/v4",
            legacy_preview=next(
                (item for item in LEGACY_PREVIEW_VERSIONS if item == version), None
            ),
        )
        if (
            public != expected
            or result.output.get("artifact") != ref.model_dump(mode="json")
            or document.summary.complete != ref.complete
        ):
            raise ValueError
    except (StopIteration, ValueError):
        raise KernelError("artifact_corrupt", "Trusted Action Artifact正文与结果不一致") from None


def _single_result(turn: Turn, call_id: str) -> ToolResultContent:
    """该调用唯一一个已完成且带Trusted Action效果的结果；不是恰好一个时抛`ValueError`。"""
    results = [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolResultContent)
        and item.status is ItemStatus.COMPLETED
        and str(item.content.call_id) == call_id
        and item.content.trusted_action is not None
    ]
    if len(results) != 1:
        raise ValueError
    return results[0]


def _single_request(turn: Turn, call_id: str) -> TrustedActionApprovalRequestContent:
    """该调用唯一一个已完成的Trusted Action审批请求；不是恰好一个时抛`ValueError`。"""
    requests = [
        item.content
        for item in turn.items
        if isinstance(item.content, TrustedActionApprovalRequestContent)
        and item.status is ItemStatus.COMPLETED
        and str(item.content.call_id) == call_id
    ]
    if len(requests) != 1:
        raise ValueError
    return requests[0]


def validate_action_output_reference(
    row: aiosqlite.Row,
    thread: Thread,
    turn: Turn,
    ref: ArtifactRef,
) -> ArtifactRef:
    """仅同一已批准Process Route的唯一终态结果可授权输出正文。"""

    try:
        result = _single_result(turn, row["call_id"])
    except ValueError:
        raise KernelError("artifact_unreferenced", "Action输出尚未绑定Session终态结果") from None
    try:
        request = _single_request(turn, row["call_id"])
    except ValueError:
        raise KernelError("artifact_corrupt", "Action输出结果或审批数量不匹配") from None
    if not _is_approved_process_request(thread, turn, row["call_id"], request):
        raise KernelError("artifact_corrupt", "Action输出引用与批准Route不匹配")
    if not _is_result_bound_to_request(result, request, ref):
        raise KernelError("artifact_corrupt", "Action输出引用与批准Route不匹配")
    return ref


def _is_approved_process_request(
    thread: Thread, turn: Turn, call_id: str, request: TrustedActionApprovalRequestContent
) -> bool:
    """判断审批请求是否是已批准的Process审批，且仍与这次调用绑定（见`approval_matches`）。"""
    return (
        request.presentation == "process"
        and request.decision is not None
        and request.decision.outcome is ApprovalOutcome.APPROVED
        and approval_matches(thread, turn, _call(turn, call_id), request)
    )


def _is_result_bound_to_request(
    result: ToolResultContent, request: TrustedActionApprovalRequestContent, ref: ArtifactRef
) -> bool:
    """判断终态结果是否来自获批的计划并引用这份输出。

    结果的Trusted Action效果必须带有与审批相同的计划身份与计划指纹，记录的输出摘要等于`ref`的
    SHA-256，且结果输出里的`artifact`字段等于`ref`。
    """
    effect = result.trusted_action
    return (
        effect is not None
        and effect.plan_id == request.plan_id
        and effect.plan_fingerprint == request.plan_fingerprint
        and effect.artifact_sha256 == ref.sha256
        and isinstance(result.output, dict)
        and result.output.get("artifact") == ref.model_dump(mode="json")
    )


def _call(turn: Turn, call_id: str) -> ToolCallContent:
    matches = [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolCallContent) and str(item.content.call_id) == call_id
    ]
    if len(matches) != 1:
        raise KernelError("artifact_corrupt", "Action输出缺少唯一Tool Call")
    return matches[0]
