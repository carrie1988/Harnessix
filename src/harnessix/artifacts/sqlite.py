"""事务Artifact存储：以SQLite事务实现对应持久化端口。

Artifact是放不进Tool Result的完整工具输出（有界的UTF-8 JSONL）。正文与Manifest存放在Session库的
`agent_artifacts`表，和引用它的Session事件在同一个事务里提交：结果不会引用不存在的正文，没有被
Session引用的正文也读不出来。

读取与引用校验每次都重新证明：行属于给定的Thread与Workspace作用域、被Session里已提交的结果或审批
引用、带有匹配的保护或来源证明、没有过期、正文与Manifest一致，并且正文此刻仍通过公开输出保护。

本模块不负责：差异Artifact的发布（`batch_diff.py`）、Action审批材料与输出的发布规则
（`action_review_store.py`、`action_output_store.py`）、过期回收的调度（`reclaim.py`）。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from uuid import UUID

import aiosqlite

from harnessix.artifacts.action_output_store import (
    ActionOutputArtifactMixin,
    validate_action_output_body,
)
from harnessix.artifacts.collection import collect_expired
from harnessix.artifacts.contracts import (
    ARTIFACT_PROTECTION_LIMIT,
    ARTIFACT_STORAGE_FULL,
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACT_RECORDS,
    MAX_PAGE_BYTES,
    ArtifactOmittedField,
    ArtifactPage,
    ArtifactPolicy,
    ArtifactRef,
    ArtifactToolResult,
    CollectionReport,
    HistoryArtifactPurpose,
    ReadArtifactInput,
    artifact_store_contract,
)
from harnessix.artifacts.persistence import ARTIFACT_READ_SELECT, insert_artifact
from harnessix.artifacts.publication import ArtifactPublicationGuard
from harnessix.artifacts.result_batches import result_batches
from harnessix.domain.artifact_pagination import paginate_artifact_lines
from harnessix.domain.errors import KernelError
from harnessix.domain.ids import new_id
from harnessix.domain.models import ApprovalOutcome, EffectClass

# 显式导出：批量核对用同一个时钟判断过期，测试替换它时两条路径一致。
from harnessix.domain.models import utc_now as utc_now
from harnessix.domain.publication import PROTECTION_LIMIT_FAILURES, PublicOutputProtection
from harnessix.processes.output_artifact import parse_process_output_document
from harnessix.session.sqlite import SQLiteSessionStore
from harnessix.thread.approvals import approval_for, request_fingerprint
from harnessix.thread.execution_scope import ToolExecutionScope
from harnessix.thread.models import (
    ApprovalRequestContent,
    ItemStatus,
    Thread,
    ToolCallContent,
    ToolResultContent,
    Turn,
)
from harnessix.thread.reducer import get_turn

# 运行时核对`HistoryArtifactPurpose`取值用的集合，须与该类型的字面量保持一致。
_HISTORY_ARTIFACT_PURPOSES: frozenset[str] = frozenset(
    {
        "tool_result",
        "batch_effect",
        "process_output",
        "action_review",
        "action_output",
        "artifact_page",
    }
)


def _reject_constant(value: str) -> None:
    """作为`json.loads`的`parse_constant`钩子，拒绝`NaN`、`Infinity`与`-Infinity`。

    Args:
        value: 解析器遇到的常量文本。

    Raises:
        ValueError: 总是抛出；调用方把它归为`artifact_invalid`。
    """
    raise ValueError("JSON 不允许非有限数字")


def records(body: bytes) -> list[str]:
    """把Artifact正文拆成记录，并核对它是受支持的有界JSONL。

    要求：UTF-8；非空时以换行结束；记录数不超过`MAX_ARTIFACT_RECORDS`；每条记录连同换行不超过
    `MAX_PAGE_BYTES`，保证任何一条都放得进一页；每条都是合法JSON且不含NaN或Infinity。

    Args:
        body: 正文字节；类型必须恰好是`bytes`，长度不超过`MAX_ARTIFACT_BYTES`（1 MiB）。
            空正文合法，得到空列表。

    Returns:
        各条记录，不含行尾换行。

    Raises:
        KernelError: `artifact_invalid`。
    """
    if type(body) is not bytes or len(body) > MAX_ARTIFACT_BYTES:
        raise KernelError("artifact_invalid", "Artifact 正文类型或大小不符合契约")
    try:
        text = body.decode("utf-8")
        if text and not text.endswith("\n"):
            raise ValueError("记录未终止")
        lines = text.split("\n")[:-1] if text else []
        if len(lines) > MAX_ARTIFACT_RECORDS:
            raise ValueError("记录过多")
        for line in lines:
            if len(line.encode()) + 1 > MAX_PAGE_BYTES:
                raise ValueError("记录超过页上限")
            json.loads(line, parse_constant=_reject_constant)
        return lines
    except (ValueError, RecursionError):
        raise KernelError("artifact_invalid", "Artifact 不是受支持的有界 UTF-8 JSONL") from None


def _validate_process_output_body(
    row: aiosqlite.Row,
    thread: Thread,
    ref: ArtifactRef,
    body: bytes,
) -> None:
    """核对历史Process归档正文与Session中已提交的公共流摘要（只读兼容旧`process_output`）。

    要求：正文能解析为Process输出文档；同一Turn里有这次调用已完成、带Process效果的结果；结果
    输出里stdout与stderr的公共摘要（捕获字节数、观察字节数、观察摘要、是否截断、是否EOF）等于
    文档摘要；文档的完整性等于Manifest的`complete`。

    Args:
        row: 存档行，提供`turn_id`与`call_id`。
        thread: 同一读事务内取得的Thread快照。
        ref: 已核对的Manifest。
        body: 已核对摘要的正文字节。

    Raises:
        KernelError: `artifact_corrupt`，任一项不符。
    """

    try:
        document = parse_process_output_document(body)
        turn = get_turn(thread, UUID(row["turn_id"]))
        result = next(
            item.content
            for item in turn.items
            if isinstance(item.content, ToolResultContent)
            and item.status == ItemStatus.COMPLETED
            and str(item.content.call_id) == row["call_id"]
            and item.content.process is not None
        )
        if not isinstance(result.output, dict):
            raise ValueError("结果类型不匹配")
        for name in ("stdout", "stderr"):
            public = result.output[name]
            stream = getattr(document.summary, name)
            if not isinstance(public, dict) or public != {
                "captured_bytes": stream.captured_bytes,
                "observed_bytes": stream.observed_bytes,
                "observed_sha256": stream.observed_sha256,
                "truncated": stream.truncated,
                "eof": stream.eof,
            }:
                raise ValueError("流摘要不匹配")
        if document.summary.complete != ref.complete:
            raise ValueError("完整性不匹配")
    except (KeyError, StopIteration, ValueError):
        raise KernelError("artifact_corrupt", "Process Artifact正文与结果不一致") from None


def _require_archivable_result(
    call: ToolCallContent, output: ArtifactToolResult, result: ToolResultContent
) -> None:
    """只有成功的只读调用结果才能存档。

    `result`必须属于`call`这次调用，`call`是只读调用，`output.workspace_scope`是 64 位小写十六进制的
    SHA-256摘要，`output.complete`的类型恰好是`bool`。

    Args:
        call: 产生输出的工具调用。
        output: Scoped Tool的捕获结果。
        result: 经JSON往返重新校验的结果。

    Raises:
        KernelError: `artifact_invalid`。
    """
    if (
        result.outcome != "succeeded"
        or result.call_id != call.call_id
        or call.effect_class != EffectClass.READ_ONLY
        or not isinstance(output.workspace_scope, str)
        or not re.fullmatch(r"[0-9a-f]{64}", output.workspace_scope)
        or type(output.complete) is not bool
    ):
        raise KernelError("artifact_invalid", "Artifact 与只读调用结果不匹配")


def _require_matching_approval(thread: Thread, turn: Turn, call: ToolCallContent) -> None:
    """要求`call`的审批Item已完成且结论为批准，并且批准记录的请求指纹等于这次请求的指纹。

    Args:
        thread: 发布事务内的Thread快照。
        turn: 调用所在的Turn。
        call: 需要审批的工具调用。

    Raises:
        KernelError: `approval_mismatch`。
    """
    item = approval_for(turn, call)
    if (
        item is None
        or item.status != ItemStatus.COMPLETED
        or not isinstance(item.content, ApprovalRequestContent)
        or item.content.decision is None
        or item.content.decision.outcome != ApprovalOutcome.APPROVED
        or item.content.request_fingerprint != request_fingerprint(thread, turn, call)
    ):
        raise KernelError("approval_mismatch", "Artifact 发布缺少匹配的批准")


def _is_row_published_by(row: aiosqlite.Row, call_id: UUID, purpose: str) -> bool:
    """判断存档行是否由`call_id`这次调用以`purpose`用途发布。

    Args:
        row: 存档行。
        call_id: 引用声明的调用。
        purpose: 引用声明的用途。

    Returns:
        行的`call_id`与`purpose`两列都相同时为True。
    """
    stored_call_id: str = row["call_id"]
    if stored_call_id != str(call_id):
        return False
    stored_purpose: str = row["purpose"]
    return stored_purpose == purpose


def _iter_completed_results(thread: Thread, call_id: UUID) -> Iterator[ToolResultContent]:
    """按Thread历史顺序逐个给出`call_id`这次调用状态为已完成的Tool Result。

    Args:
        thread: Thread快照。
        call_id: 调用ID。

    Returns:
        惰性迭代器；没有匹配的结果时立即耗尽。
    """
    return (
        item.content
        for turn in thread.turns
        for item in turn.items
        if isinstance(item.content, ToolResultContent)
        and item.content.call_id == call_id
        and item.status == ItemStatus.COMPLETED
    )


def _parse_committed_page(
    calls: list[ToolCallContent], results: list[ToolResultContent], ref: ArtifactRef
) -> tuple[ReadArtifactInput, ArtifactPage]:
    """解析唯一一次`read_artifact`调用的参数与该调用已提交的分页结果，并确认被读的Artifact就是`ref`。

    Args:
        calls: Thread里`call_id`对应的全部工具调用。
        results: 该调用已完成的全部结果。
        ref: 引用声明的Artifact。

    Returns:
        (分页调用的参数, 已提交的分页结果)。

    Raises:
        ValueError: 调用或结果不是恰好一个、调用的工具不是`read_artifact`、读的是另一个Artifact、
            结果没有成功；参数或结果解析失败时抛出pydantic的`ValidationError`（`ValueError`的子类）。
    """
    if len(calls) != 1 or len(results) != 1 or calls[0].tool != "read_artifact":
        raise ValueError("分页调用缺失")
    args = ReadArtifactInput.model_validate_json(json.dumps(calls[0].arguments))
    if args.artifact_id != ref.artifact_id or results[0].outcome != "succeeded":
        raise ValueError("分页引用错绑")
    page = ArtifactPage.model_validate_json(json.dumps(results[0].output, allow_nan=False))
    return args, page


def _encode_canonical_json(value: object) -> str:
    """把值编码成覆盖比较用的规范JSON文本（键排序、紧凑分隔符、拒绝NaN与Infinity）。

    比较文本而不是比较Python值：JSON类型必须一致，而Python里`True == 1`成立，按值比较会把布尔值
    与整数误判为相同，不能证明存档覆盖了被省略的字段。

    Args:
        value: 只含JSON可表示类型的值。

    Returns:
        规范JSON文本（不转义非ASCII）。

    Raises:
        ValueError: 值含NaN或Infinity。
        TypeError: 值含不能编码为JSON的对象。
    """
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    )


def _is_preview_covered(preview: object, values: list[object], *, is_whole_preview: bool) -> bool:
    """判断结果里保留的预览是否没有丢失存档之外的信息。

    Args:
        preview: 结果里保留下来的预览值。
        values: 完整正文的各条记录（已解析）。
        is_whole_preview: 被省略的是整个`preview`字段，而不是其中的某个子字段。

    Returns:
        True表示满足下列任一条件：`preview`是列表且是`values`的前缀；或者被省略的是整个`preview`，
        正文恰好只有一条记录，且`preview`整体等于这条记录。
    """
    is_record_prefix = (
        isinstance(preview, list)
        and len(preview) <= len(values)
        and _encode_canonical_json(preview) == _encode_canonical_json(values[: len(preview)])
    )
    if is_record_prefix:
        return True
    return (
        is_whole_preview
        and len(values) == 1
        and _encode_canonical_json(preview) == _encode_canonical_json(values[0])
    )


class SQLiteArtifactStore(ActionOutputArtifactMixin):
    """同一 Session 数据库内发布；正文不通过外部文件进行双写。

    本对象不持有连接，借用`session`的连接、快照与同事务追加；发布要求Session已有活跃的Runtime
    宿主，并在提交前确认宿主没有更换。构造时确定本实例的发布保护（见`ArtifactPublicationGuard`）：
    Session没有来源认证时，只有本实例发布的行能通过读取前的证明检查。
    """

    def __init__(
        self,
        session: SQLiteSessionStore,
        *,
        policy: ArtifactPolicy | None = None,
        fault: Callable[[str], None] | None = None,
        public_output_protection: PublicOutputProtection | None = None,
    ) -> None:
        """绑定Session库与发布策略；不触碰磁盘。

        Args:
            session: Artifact所在的Session Store；它带来源认证Binding时本Store签发并验证Seal。
            policy: 保留期与配额；缺省用`ArtifactPolicy()`的默认值。
            fault: 故障注入钩子，在发布与回收的各阶段以阶段名调用；只供崩溃恢复测试使用。
            public_output_protection: 公开输出保护；`None`表示不检查正文。

        Raises:
            KernelError: `publication_scope_unavailable`——Session带认证却没有给出保护。
        """
        self._session = session
        self._policy = policy or ArtifactPolicy()
        self._fault = fault or (lambda _: None)
        self._publication = ArtifactPublicationGuard(public_output_protection, session._publication)

    @property
    def session(self) -> SQLiteSessionStore:
        """本Store所依附的Session Store；Artifact与它同库、同事务。"""
        return self._session

    @property
    def policy(self) -> ArtifactPolicy:
        """生效的保留期与配额。"""
        return self._policy

    def contract(self) -> dict[str, object]:
        """返回本存储的能力合同（版本、配额、分页上限、引用与分页的Schema），供工具目录引用。

        Returns:
            `artifact_store_contract(self.policy)`的结果；同一策略总是得到同一份合同。
        """
        return artifact_store_contract(self.policy)

    async def publish(
        self,
        thread_id: UUID,
        turn_id: UUID,
        call: ToolCallContent,
        output: ArtifactToolResult,
        *,
        expected_sequence: int,
        max_output_chars: int,
    ) -> Thread:
        """实现`ArtifactPublisher.publish`：存档只读工具的完整输出，并在同一事务里提交带引用的结果。

        事务内依次：核对Thread序号（CAS）、确认调用仍待执行且需要审批时已有匹配的批准、检查配额并
        插入正文、追加Tool Result事件。配额不足，或正文太大、保护检查做不完时不存正文，结果照常
        提交，并以`artifact_omitted`说明原因。返回时结果事件已经持久。

        步骤：

        1. 事务外：确认载荷属于本Store、Session有活跃宿主；校验正文是有界JSONL、结果属于这次
           成功的只读调用；生成Manifest，并预先算好正文存不下时改用的各个替代结果。
        2. `BEGIN IMMEDIATE`后核对Thread序号（不等于`expected_sequence`即`sequence_conflict`）、
           调用仍待执行、需要审批时已有匹配的批准。
        3. 存档正文；配额不足或保护检查做不完时，不写正文，改用对应原因的替代结果，发布照常继续。
        4. 同一事务追加Tool Result事件；提交前再确认宿主没有更换，然后提交。

        第 2 步起的任何失败都在提交前抛出；异常离开Session连接时事务被回滚，正文与结果都不写入。

        Args:
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            call: 产生这份输出的只读工具调用。
            output: 结果与完整记录流；它的`publisher`必须是本Store。
            expected_sequence: 调用方读到的Thread序号。
            max_output_chars: 带引用的结果JSON允许的最大Unicode字符数；三种结果（带引用、两种
                不带存档的原因）都在事务前按它核对。

        Returns:
            追加结果之后的Thread。

        Raises:
            KernelError: `artifact_store_mismatch`、`artifact_runtime_required`（没有活跃宿主，或
                发布期间宿主已更换）、`artifact_invalid`、`tool_output_too_large`、
                `sequence_conflict`、`tool_scope_mismatch`、`approval_mismatch`，以及公开输出
                保护拒绝正文时的错误码。
        """
        if output.publisher is not self:
            raise KernelError("artifact_store_mismatch", "Artifact 载荷绑定了不同的发布器")
        owner = self.session._runtime_owner_token
        if owner is None:
            raise KernelError("artifact_runtime_required", "Artifact 发布需要活跃的 Session 宿主")
        # 事务外的准备：校验正文与结果，生成Manifest，预先算好正文存不下时改用的替代结果。
        lines = records(output.body)
        result = ToolResultContent.model_validate_json(output.result.model_dump_json())
        _require_archivable_result(call, output, result)
        # 发布时刻：既是行的`created_at`，也是过期时间的起点。
        now = utc_now()
        ref = ArtifactRef(
            artifact_id=new_id(),
            sha256=hashlib.sha256(output.body).hexdigest(),
            size_bytes=len(output.body),
            records=len(lines),
            complete=output.complete,
            expires_at=now + timedelta(seconds=self.policy.ttl_seconds),
        )
        batch, omitted = result_batches(
            self.session._freeze_batch, turn_id, result, ref, max_output_chars
        )
        # 写事务：序号CAS、调用与批准核对、配额与插入、追加结果在同一事务内完成。
        async with self.session._connection() as database:
            await database.execute("BEGIN IMMEDIATE")
            thread = await self.session._snapshot(database, thread_id)
            if thread is None or thread.sequence != expected_sequence:
                raise KernelError("sequence_conflict", "Artifact 发布时会话已变化")
            ToolExecutionScope.for_pending_call(thread, turn_id, call)
            turn = get_turn(thread, turn_id)
            if call.requires_approval:
                _require_matching_approval(thread, turn, call)
            unsaved = await self._archive(
                database, ref, output, call, thread_id=thread_id, turn_id=turn_id, created_at=now
            )
            if unsaved is not None:
                batch = omitted[unsaved]
            updated, _ = await self.session._append_in_transaction(
                database, thread_id, batch, expected_sequence=expected_sequence
            )
            self._fault("artifact.before_commit")
            if self.session._runtime_owner_token is not owner:
                raise KernelError("artifact_runtime_required", "Artifact 发布期间宿主已关闭")
            await database.commit()
            self._fault("artifact.after_commit")
            return updated

    async def publish_action_review(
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
        """查询优先发布审批Review；孤儿正文不可读，重放必须复用同一收据。

        先校验正文是有界JSONL，再交给`action_review_store.publish_action_review`在一个写事务内
        发布（配额检查用本Store的`_check_quota`）。本方法不追加Session事件：引用这份Review的审批
        请求由调用方随后提交，在那之前正文读不出来。

        Args:
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            call: 需要审批的写调用。
            body: Review正文（有界JSONL）。
            artifact_id: 调用方给定的稳定Artifact ID；重试必须用同一个值。
            workspace_scope: 受信Workspace能力给出的Scope（64位小写十六进制摘要）。
            expected_sequence: 调用方读到的Thread序号。

        Returns:
            新发布或已存在的Review收据（`complete`恒为True）。

        Raises:
            KernelError: `artifact_invalid`正文不是有界JSONL；其余见
                `action_review_store.publish_action_review`。
        """

        from harnessix.artifacts.action_review_store import publish_action_review

        lines = records(body)
        return await publish_action_review(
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
            record_count=len(lines),
            publication=self._publication,
        )

    async def _archive(
        self,
        database: aiosqlite.Connection,
        ref: ArtifactRef,
        output: ArtifactToolResult,
        call: ToolCallContent,
        *,
        thread_id: UUID,
        turn_id: UUID,
        created_at: datetime,
    ) -> str | None:
        """在发布事务内插入存档；存不下（ADR 0163）或检查做不完（ADR 0174）时返回不保存的原因。

        正文在插入前检查，检查做不完时什么都没写入，已单独通过检查的预览照常提交。

        Args:
            database: 发布事务的连接（已`BEGIN IMMEDIATE`）。
            ref: 本次的Manifest。
            output: Scoped Tool的捕获结果，提供正文与Workspace Scope。
            call: 产生输出的调用。
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            created_at: 发布时刻，写入行的`created_at`。

        Returns:
            已插入时为None；配额不足时为`storage_full`；保护检查超出资源上限或期限时为
            `protection_limit`。

        Raises:
            KernelError: 保护检查的其他拒绝（例如发现Secret泄漏），以及插入失败。
        """
        if not await self._has_room(database, thread_id, turn_id, ref.size_bytes):
            return ARTIFACT_STORAGE_FULL
        try:
            await insert_artifact(
                database,
                ref,
                thread_id=thread_id,
                turn_id=turn_id,
                call_id=call.call_id,
                workspace_scope=output.workspace_scope,
                body=output.body,
                purpose="tool_result",
                created_at=created_at,
                publication=self._publication,
            )
        except KernelError as error:
            if error.code not in PROTECTION_LIMIT_FAILURES:
                raise
            return ARTIFACT_PROTECTION_LIMIT
        self._fault("artifact.after_insert")
        return None

    async def _check_quota(
        self, database: aiosqlite.Connection, thread_id: UUID, turn_id: UUID, size: int
    ) -> None:
        """配额不足时按`artifact_quota_exceeded`失败；Action Artifact的发布事务用它做配额检查。

        Args:
            database: 发布事务的连接。
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            size: 待插入正文的字节数。

        Raises:
            KernelError: `artifact_quota_exceeded`，四项配额中任一项不足。
        """
        if not await self._has_room(database, thread_id, turn_id, size):
            raise KernelError("artifact_quota_exceeded", "Artifact 配额不足，未发布正文或结果")

    async def _has_room(
        self, database: aiosqlite.Connection, thread_id: UUID, turn_id: UUID, size: int
    ) -> bool:
        """在发布事务内判断再存`size`字节是否仍在四项配额之内。

        全库两项只计仍有正文的行；单Turn两项按该Turn的全部行累计，已回收的也算。
        统计与随后的插入在同一个`BEGIN IMMEDIATE`写事务里，并发发布不能基于旧总量同时通过。

        判定（任一成立即没有空间）：已有正文件数 ≥ `max_manifests`；已有正文字节数 + `size` >
        `max_live_bytes`；该Turn累计字节数 + `size` > `max_turn_bytes`；该Turn累计件数 ≥
        `max_turn_count`。

        Args:
            database: 发布事务的连接。
            thread_id: 调用所属的Thread。
            turn_id: 调用所属的Turn。
            size: 待插入正文的字节数。

        Returns:
            四项配额都还容得下时为True。
        """
        # 全局件数只计仍有正文的Manifest：回收后的Tombstone不再占名额（ADR 0164）。
        cursor = await database.execute(
            "SELECT COALESCE(SUM(state = 'published'), 0), COALESCE(SUM(length(body)), 0), "
            "COALESCE(SUM(CASE WHEN thread_id = ? AND turn_id = ? THEN size_bytes ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN thread_id = ? AND turn_id = ? THEN 1 ELSE 0 END), 0) "
            "FROM agent_artifacts",
            (str(thread_id), str(turn_id), str(thread_id), str(turn_id)),
        )
        row = await cursor.fetchone()
        assert row is not None
        return not (
            row[0] >= self.policy.max_manifests
            or row[1] + size > self.policy.max_live_bytes
            or row[2] + size > self.policy.max_turn_bytes
            or row[3] >= self.policy.max_turn_count
        )

    @staticmethod
    def _body(row: aiosqlite.Row, thread: Thread, ref: ArtifactRef) -> list[str]:
        """返回一行的正文记录，并证明它仍然可读。

        要求：状态为published且未过期（否则`artifact_expired`）；正文长度、SHA-256与记录数等于
        Manifest；Process与Action输出的正文摘要等于Session里已提交的结果（否则`artifact_corrupt`）。

        Args:
            row: 存档行。
            thread: 同一读事务内取得的Thread快照。
            ref: 已证明被Session引用的Manifest。

        Returns:
            正文的各条记录，不含行尾换行。

        Raises:
            KernelError: `artifact_expired`行已回收或已到过期时间；`artifact_corrupt`正文缺失、
                长度、摘要、记录数或用途特有的校验不符。
        """
        body = row["body"]
        if (
            row["state"] != "published"
            or ref.expires_at <= utc_now()
            or not isinstance(body, bytes)
        ):
            if row["state"] == "expired" or ref.expires_at <= utc_now():
                raise KernelError("artifact_expired", "Artifact 已过期")
            raise KernelError("artifact_corrupt", "Artifact状态或正文不存在")
        if len(body) != ref.size_bytes or hashlib.sha256(body).hexdigest() != ref.sha256:
            raise KernelError("artifact_corrupt", "Artifact 正文校验失败")
        try:
            lines = records(body)
        except KernelError:
            raise KernelError("artifact_corrupt", "Artifact 记录损坏") from None
        if len(lines) != ref.records:
            raise KernelError("artifact_corrupt", "Artifact 记录数不一致")
        if row["purpose"] == "process_output":
            _validate_process_output_body(row, thread, ref, body)
        if row["purpose"] == "action_output":
            validate_action_output_body(row, thread, ref, body)
        return lines

    @staticmethod
    def _reference(row: aiosqlite.Row, thread: Thread) -> ArtifactRef:
        """解析行内Manifest并证明它被Session里已提交的内容引用（见`validate_artifact_reference`）。

        Args:
            row: 存档行。
            thread: 同一事务内取得的Thread快照。

        Returns:
            行内的Manifest。

        Raises:
            KernelError: `artifact_unreferenced`尚未被Session引用；`artifact_corrupt`Manifest与行
                或引用不一致。
        """
        from harnessix.artifacts.reference import validate_artifact_reference

        return validate_artifact_reference(row, thread)

    async def read(
        self,
        thread_id: UUID,
        workspace_scope: str,
        artifact_id: UUID,
        *,
        offset: int = 0,
        limit: int = 100,
        read_only: bool = False,
    ) -> ArtifactPage:
        """读取一页Artifact正文。

        只有同时满足这些条件才交付：Artifact属于`thread_id`与`workspace_scope`、被Session里已提交
        的结果或审批引用、带有匹配的保护或来源证明、没有过期、正文与Manifest一致，且正文此刻仍
        通过公开输出保护。全部核对在一个读事务内完成。

        Args:
            thread_id: Artifact所属的Thread。
            workspace_scope: 调用方当前Workspace的作用域摘要；与发布时不同即视为不存在。
            artifact_id: 要读取的Artifact。
            offset: 起始记录序号（0起）；等于记录总数时返回空页。
            limit: 最多返回的记录数，1到200；一页另受`MAX_PAGE_BYTES`限制。
            read_only: 为真时改用只读连接（URI `mode=ro`，不创建缺失的主数据库）；为假时用
                原默认连接。

        Returns:
            一页完整记录：从`offset`起，记录数不超过`limit`、UTF-8字节数不超过`MAX_PAGE_BYTES`；
            `next_offset`是下一页起点，读到最后一条时为None。

        Raises:
            KernelError: `artifact_invalid_cursor`、`artifact_not_found`（不存在、不属于该作用域，
                或尚未被Session引用）、`artifact_expired`、`artifact_corrupt`、
                `artifact_publication_unproven`，以及保护检查拒绝正文时的错误码。
        """
        # 游标的类型与范围先于任何读库检查；布尔值不能冒充整数。
        if (
            type(offset) is not int
            or type(limit) is not int
            or not 0 <= offset <= MAX_ARTIFACT_RECORDS
            or not 1 <= limit <= 200
        ):
            raise KernelError("artifact_invalid_cursor", "Artifact 分页参数不合法")
        connection = self.session._connection
        # 一个读事务内同时取得存档行与Thread快照，归属与引用核对不跨快照。
        async with connection(read_only=True) if read_only else connection() as database:
            await database.execute("BEGIN")
            # 按ID、Thread与Scope三者同时查询：其他Thread或Scope的行与不存在的行一样，
            # 都报`artifact_not_found`，不泄露归属差异。
            cursor = await database.execute(
                ARTIFACT_READ_SELECT + " WHERE artifact_id = ? "
                "AND thread_id = ? AND workspace_scope = ?",
                (str(artifact_id), str(thread_id), workspace_scope),
            )
            row = await cursor.fetchone()
            if row is None:
                raise KernelError("artifact_not_found", "Artifact 不存在或不属于当前作用域")
            thread = await self.session._snapshot(database, thread_id)
            if thread is None:
                raise KernelError("artifact_corrupt", "Artifact 归属不存在")
            ref = self._prove_reference(row, thread)
            lines = self._body(row, thread, ref)
            await self._publication.check_body(row["body"], purpose=row["purpose"])
        # 分页在事务外进行：只按完整记录切页，不截断记录、Unicode字符或JSON结构。
        if offset > len(lines):
            raise KernelError("artifact_invalid_cursor", "Artifact 偏移超过记录范围")
        text, end = paginate_artifact_lines(lines, offset, limit)
        return ArtifactPage(
            artifact=ref,
            offset=offset,
            text=text,
            next_offset=end if end < len(lines) else None,
        )

    async def verify_reference(
        self,
        thread_id: UUID,
        call_id: UUID,
        reference: ArtifactRef,
        *,
        workspace_scope: str,
        purpose: HistoryArtifactPurpose,
        omitted_field: ArtifactOmittedField | None = None,
        read_only: bool = False,
    ) -> None:
        """实现`ArtifactReferenceVerifier.verify_reference`：证明模型历史里的一条引用仍然成立。

        在`read`的全部核对之上还要求：`reference`与库中Manifest逐字段相同；`purpose`和`call_id`
        与存档行一致（`artifact_page`例外，它核对`call_id`是一次read_artifact调用，且其分页结果
        确实取自该正文）；给出`omitted_field`时，完整的tool_result正文必须覆盖结果里被省略的字段。
        成立时没有返回值。

        在一个读事务内依次核对，第一处不成立即抛错：

        1. 存档行属于`thread_id`与`workspace_scope`；`purpose`不是`artifact_page`时，存档行还必须
           由`call_id`以`purpose`发布。
        2. 存档行带有匹配的证明，行内Manifest被Session引用，且与`reference`逐字段相同。
        3. 正文可读且与Manifest一致，并且此刻仍通过公开输出保护。
        4. 按用途补充证明（见`_verify_purpose_proofs`）。

        Args:
            thread_id: 拥有该Artifact的Thread；Fork继承的历史传原Owner Thread。
            call_id: 引用所在的Tool Call。
            reference: 模型历史里记录的Artifact引用。
            workspace_scope: 当前Workspace能力给出的Scope。
            purpose: 引用声明的用途，取值见`HistoryArtifactPurpose`。
            omitted_field: 模型视图省略、需要完整正文覆盖证明的字段；None表示不需要。
            read_only: 为真时改用只读连接；为假时用原默认连接。

        Raises:
            KernelError: `artifact_invalid`（用途不在合同内）、`artifact_not_found`、
                `artifact_expired`、`artifact_corrupt`、`artifact_publication_unproven`，以及保护
                检查拒绝正文时的错误码。
        """
        if purpose not in _HISTORY_ARTIFACT_PURPOSES:
            raise KernelError("artifact_invalid", "Artifact用途不符合契约")
        connection = self.session._connection
        async with connection(read_only=True) if read_only else connection() as database:
            await database.execute("BEGIN")
            cursor = await database.execute(
                ARTIFACT_READ_SELECT + " WHERE artifact_id = ? AND thread_id = ? "
                "AND workspace_scope = ?",
                (str(reference.artifact_id), str(thread_id), workspace_scope),
            )
            row = await cursor.fetchone()
            if row is None:
                raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域")
            # `artifact_page`引用的是`read_artifact`所读的那份存档，存档行记录的是原发布调用，
            # 所以这里不比较`call_id`与用途，改由`_verify_page`核对分页调用。
            if purpose != "artifact_page" and not _is_row_published_by(row, call_id, purpose):
                raise KernelError("artifact_not_found", "Artifact不存在或不属于当前作用域")
            thread = await self.session._snapshot(database, thread_id)
            if thread is None:
                raise KernelError("artifact_corrupt", "Artifact归属不存在")
            stored = self._prove_reference(row, thread)
            if stored != reference:
                raise KernelError("artifact_corrupt", "Artifact引用与已提交manifest不一致")
            lines = self._body(row, thread, stored)
            await self._publication.check_body(row["body"], purpose=row["purpose"])
            self._verify_purpose_proofs(thread, call_id, purpose, stored, lines, omitted_field)

    def _prove_reference(self, row: aiosqlite.Row, thread: Thread) -> ArtifactRef:
        """先要求存档行带有匹配的保护或来源证明，再解析行内Manifest并证明Session已引用它。

        尚未被Session引用的存档行按`artifact_not_found`报告，调用方看到的与行不存在时相同。

        Args:
            row: 存档行。
            thread: 同一读事务内取得的Thread快照。

        Returns:
            已证明被Session引用的Manifest。

        Raises:
            KernelError: `artifact_publication_unproven`、`artifact_not_found`（未被引用），以及
                Manifest校验的其他错误码。
        """
        self._publication.require_proof(row)
        try:
            return self._reference(row, thread)
        except KernelError as error:
            if error.code == "artifact_unreferenced":
                raise KernelError(
                    "artifact_not_found", "Artifact不存在或不属于当前作用域"
                ) from None
            raise

    def _verify_purpose_proofs(
        self,
        thread: Thread,
        call_id: UUID,
        purpose: HistoryArtifactPurpose,
        stored: ArtifactRef,
        lines: list[str],
        omitted_field: ArtifactOmittedField | None,
    ) -> None:
        """按引用的用途补充证明：`artifact_page`引用核对分页结果；给出`omitted_field`时核对完整正文
        覆盖了被省略的字段。

        Args:
            thread: 读事务内的Thread快照。
            call_id: 引用所在的Tool Call。
            purpose: 引用声明的用途。
            stored: 库中的Manifest。
            lines: 已核对的正文记录。
            omitted_field: 需要覆盖证明的字段；None表示不需要。

        Raises:
            KernelError: `artifact_corrupt`。
        """
        if purpose == "artifact_page":
            self._verify_page(thread, call_id, stored, lines)
        if omitted_field is None:
            return
        # 只有完整（`complete`为True）的`tool_result`正文才能证明被省略的字段没有丢失信息。
        if purpose != "tool_result" or not stored.complete:
            raise KernelError("artifact_corrupt", "局部Artifact不能证明结果省略")
        self._verify_coverage(thread, call_id, lines, omitted_field)

    @staticmethod
    def _verify_page(thread: Thread, call_id: UUID, ref: ArtifactRef, lines: list[str]) -> None:
        """核对`call_id`是一次成功的read_artifact调用，且它已提交的分页结果等于按同样的偏移与上限
        从完整正文重新裁切出的那一页。

        重新裁切与`read`分页调用同一个`paginate_artifact_lines`，两处得到的页边界因此相同。

        Args:
            thread: 读事务内的Thread快照。
            call_id: `read_artifact`调用的ID。
            ref: 被读Artifact的Manifest。
            lines: 完整正文的记录。

        Raises:
            KernelError: `artifact_corrupt`，调用或结果缺失、读的是另一个Artifact、或分页不一致。
        """
        calls = [
            item.content
            for turn in thread.turns
            for item in turn.items
            if isinstance(item.content, ToolCallContent) and item.content.call_id == call_id
        ]
        results = list(_iter_completed_results(thread, call_id))
        try:
            args, page = _parse_committed_page(calls, results, ref)
            text, end = paginate_artifact_lines(lines, args.offset, args.limit)
            if (
                page.artifact != ref
                or page.offset != args.offset
                or args.offset > len(lines)
                or page.text != text
                or page.next_offset != (end if end < len(lines) else None)
            ):
                raise ValueError("分页正文不匹配")
        except (ValueError, TypeError):
            raise KernelError("artifact_corrupt", "Artifact分页结果与完整正文不一致") from None

    @staticmethod
    def _verify_coverage(
        thread: Thread, call_id: UUID, lines: list[str], field: ArtifactOmittedField
    ) -> None:
        """核对结果里保留的预览是完整正文记录的前缀，或`preview`整体等于正文唯一的一条记录。

        只有这样，模型视图里省略该字段才没有丢失存档之外的信息。比较用规范JSON文本。

        Args:
            thread: 读事务内的Thread快照。
            call_id: 发布这份`tool_result`存档的调用。
            lines: 完整正文的记录。
            field: 被省略的字段：`preview`整体，或预览里的`matches`、`paths`列表。

        Raises:
            KernelError: `artifact_corrupt`，预览没有被正文覆盖。
        """
        result = next(_iter_completed_results(thread, call_id))
        assert isinstance(result.output, dict)
        preview = result.output.get("preview")
        values = [json.loads(line) for line in lines]
        if field != "preview":
            preview = preview.get(field) if isinstance(preview, dict) else None
        if not _is_preview_covered(preview, values, is_whole_preview=field == "preview"):
            raise KernelError("artifact_corrupt", "Artifact正文未覆盖被省略的结果字段")

    async def collect(self, *, limit: int = 100, after: UUID | None = None) -> CollectionReport:
        """回收一批已过期的正文：清空正文、把行标为expired，保留Manifest作为Tombstone。

        所属Thread有活跃Turn的行，以及归属或Manifest无法核对的行保留不动。一批在一个写事务内完成。

        Args:
            limit: 本批最多扫描的行数，1到1000。
            after: 上一批返回的`next_after`；`None`从头扫描。

        Returns:
            本批的扫描、回收与保护计数，以及下一批的游标。

        Raises:
            KernelError: `artifact_invalid_cursor`（`limit`不合法）。
        """
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise KernelError("artifact_invalid_cursor", "清理批次大小不合法")
        return await collect_expired(
            self.session, self._reference, self._fault, now=utc_now(), limit=limit, after=after
        )
