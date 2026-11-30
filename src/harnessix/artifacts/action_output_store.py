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
    """把Trusted Process输出发布职责从通用SQLite Store中隔离；由`SQLiteArtifactStore`继承。

    组合类必须提供`session`、`policy`与`_check_quota`的实现，以及下列两个属性。
    """

    # 故障注入钩子，在发布的各阶段以阶段名调用；只供崩溃恢复测试使用。
    _fault: FaultInjector
    # 本Store的发布保护：插入前检查正文并签发来源证明，读取前核对证明。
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
        """读取Action专用Artifact的Purpose与Call身份；不返回正文、路径或摘要。

        启动恢复扫描用它统计没有被任何Session引用的Review或输出Artifact。

        Returns:
            (用途, 调用ID)元组，用途为`action_review`或`action_output`，按用途与调用ID排序；
            没有这类行时为空元组。

        Raises:
            KernelError: `artifact_corrupt`，调用ID列不是合法UUID。
        """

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
        """发布事务内的配额检查；由具体的Artifact存储提供。

        Args:
            database: 发布事务的连接。
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            size: 待插入正文的字节数。

        Raises:
            KernelError: `artifact_quota_exceeded`，配额不足（由实现抛出）。
            NotImplementedError: 组合类没有提供实现。
        """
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
        """查询优先发布可信Process终态输出；结果提交前正文保持不可读。

        先按有界JSONL拆出记录数，再交给模块函数`publish_action_output`。

        Args:
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            call: 已批准的Process写调用。
            body: 可信Process输出正文（有界JSONL）。
            artifact_id: 调用方给定的稳定Artifact ID；重试必须用同一个值。
            workspace_scope: 受信Workspace能力给出的Scope（64位小写十六进制摘要）。
            expected_sequence: 调用方读到的Thread序号。

        Returns:
            新发布或已存在的输出收据。

        Raises:
            KernelError: `artifact_invalid`正文不是有界JSONL；其余见模块函数
                `publish_action_output`。
        """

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
        """返回公开输出的存档字段；命令已经执行，存不下或检查做不完时结果照常提交、不带存档。

        Args:
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            call: 已批准的Process写调用。
            body: 可信Process输出正文。
            artifact_id: 稳定Artifact ID。
            workspace_scope: 受信Workspace能力给出的Scope。
            expected_sequence: 调用方读到的Thread序号。

        Returns:
            发布成功时为`{"artifact": 收据JSON}`；错误码为`artifact_quota_exceeded`时为
            `{"artifact_omitted": "storage_full"}`；为`public_output_limit`时为
            `{"artifact_omitted": "protection_limit"}`。

        Raises:
            KernelError: 其余发布错误原样抛出（包括保护检查超时`public_output_timeout`）。
        """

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
    """校验可信输出正文、写调用和Workspace，并生成待发布收据。

    Args:
        policy: 保留期策略，决定过期时间。
        call: 产生输出的调用；必须是需要审批的写调用。
        body: 可信Process输出正文。
        artifact_id: 稳定Artifact ID。
        workspace_scope: Workspace Scope，必须是64位小写十六进制。
        record_count: 正文记录数。

    Returns:
        (候选收据, 正文摘要里的Process ID)；收据的`complete`取正文摘要的值，过期时间为当前UTC
        时间加`ttl_seconds`。

    Raises:
        KernelError: `artifact_invalid`，正文不符合可信Process合同，或调用、Scope不合要求。
    """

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
    """要求输出绑定同一Session中已批准且未漂移的Process计划。

    条件：调用有已完成的Trusted Action审批项，呈现方式为`process`，决定为批准，审批仍与调用匹配
    （`approval_matches`），且审批的计划ID等于正文里的Process ID。

    Args:
        thread: 发布事务内的Thread快照。
        turn_id: 调用所属的Turn。
        call: 产生输出的调用。
        process_id: 正文摘要里的Process ID（即计划ID的字符串）。

    Raises:
        KernelError: `approval_mismatch`，任一条件不成立。
    """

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

    Args:
        session: Artifact所在的Session Store。
        policy: 保留期与配额策略。
        fault: 故障注入钩子。
        check_quota: 发布事务内的配额检查。
        thread_id: 调用所属的Thread。
        turn_id: 调用所属的Turn。
        call: 已批准的Process写调用。
        body: 可信Process输出正文。
        artifact_id: 稳定Artifact ID；重试必须用同一个值。
        workspace_scope: 受信Workspace能力给出的Scope。
        expected_sequence: 调用方读到的Thread序号。
        record_count: 正文记录数。
        publication: 发布保护；None表示不检查正文、不签发证明。

    Returns:
        新发布的候选收据，或同一调用已存在的原收据。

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
    # 由过期时间倒推发布时刻，使行的`created_at`与收据的过期时间来自同一个时钟读数。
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
    """查询同一调用已存的输出行；没有时返回None。

    Args:
        database: 已打开的连接。
        call_id: 调用ID；`UNIQUE(call_id, purpose)`保证至多一行。

    Returns:
        该调用用途为`action_output`的行；没有时为None。
    """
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
    """精确匹配稳定身份、作用域、正文、完整性和原始TTL。

    原始TTL：返回的是行里保存的原收据，过期时间不随重试刷新。

    Args:
        row: 同一调用已存的输出行。
        thread_id: 本次请求的Thread。
        turn_id: 本次请求的Turn。
        call_id: 本次请求的调用。
        artifact_id: 本次请求的Artifact ID。
        workspace_scope: 本次请求的Workspace Scope。
        body: 本次请求的正文。
        record_count: 本次正文的记录数。
        complete: 本次正文摘要声明的完整性。
        publication: 发布保护；给出时先核对行的来源证明。

    Returns:
        行里保存的原收据。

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
    """核对归档正文摘要与已提交Session Tool Result完全一致。

    用正文重新生成公开输出（按结果记录的版本决定是否带预览），要求它等于结果输出去掉`artifact`后的
    部分；结果的`artifact`字段等于`ref`；正文的完整性等于`ref.complete`。

    Args:
        row: 存档行，提供`turn_id`与`call_id`。
        thread: 读事务内的Thread快照。
        ref: 已核对的Manifest。
        body: 已核对摘要的正文。

    Raises:
        KernelError: `artifact_corrupt`，任一项不符或该调用没有唯一的终态结果。
    """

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
    """取该调用唯一一个已完成且带Trusted Action效果的结果。

    Args:
        turn: 调用所在的Turn。
        call_id: 调用ID的字符串形式（取自存档行）。

    Returns:
        唯一的结果。

    Raises:
        ValueError: 符合条件的结果不是恰好一个。
    """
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
    """取该调用唯一一个已完成的Trusted Action审批请求。

    Args:
        turn: 调用所在的Turn。
        call_id: 调用ID的字符串形式。

    Returns:
        唯一的审批请求。

    Raises:
        ValueError: 符合条件的审批请求不是恰好一个。
    """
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
    """仅同一已批准Process Route的唯一终态结果可授权输出正文。

    输出行在结果提交之前就已写入；只有Session里出现引用它的终态结果之后，正文才可读。

    Args:
        row: 存档行，提供`call_id`。
        thread: 读事务内的Thread快照。
        turn: 存档行所属的Turn。
        ref: 行内的Manifest。

    Returns:
        通过核对的`ref`。

    Raises:
        KernelError: `artifact_unreferenced`还没有唯一的终态结果（调用方据此报
            `artifact_not_found`）；`artifact_corrupt`审批请求不是恰好一个、不是已批准的Process
            审批，或结果没有绑定这份输出。
    """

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
    """判断审批请求是否是已批准的Process审批，且仍与这次调用绑定（见`approval_matches`）。

    Args:
        thread: Thread快照。
        turn: 调用所在的Turn。
        call_id: 调用ID的字符串形式。
        request: 该调用唯一的审批请求。

    Returns:
        全部条件成立时为True。

    Raises:
        KernelError: `artifact_corrupt`，Turn里该调用的Tool Call不是恰好一个。
    """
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

    Args:
        result: 该调用唯一的终态结果。
        request: 该调用唯一的审批请求。
        ref: 存档的Manifest。

    Returns:
        全部条件成立时为True。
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
    """取Turn里该调用唯一的Tool Call。

    Args:
        turn: 调用所在的Turn。
        call_id: 调用ID的字符串形式。

    Returns:
        唯一的Tool Call。

    Raises:
        KernelError: `artifact_corrupt`，匹配的Tool Call不是恰好一个。
    """
    matches = [
        item.content
        for item in turn.items
        if isinstance(item.content, ToolCallContent) and str(item.content.call_id) == call_id
    ]
    if len(matches) != 1:
        raise KernelError("artifact_corrupt", "Action输出缺少唯一Tool Call")
    return matches[0]
