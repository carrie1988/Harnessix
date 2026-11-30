"""事务记录在账本里的物理编码：把领域记录拆成“壳加计划引用”存取，读取时逐层验真。

写入：计划正文单独存成CAS里的一个Blob，账本行里只放一个有界的壳（全部状态字段，加计划的摘要、
大小与指纹）。读取：按壳的版本确定领域代际，回读计划Blob并核对摘要、大小与指纹，再重建并完整
校验领域记录；带父目录历史的代际还要把整份历史读一遍。最早的记录整条内联在行里、没有壳，
仍按原样读取。

各代际互不降级解析：不认识的版本直接报损坏。解码成功只说明记录自洽，不授予执行权限。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass

from pydantic import ValidationError

from harnessix.delivery.contracts import WorkspaceTransactionPlan, WorkspaceTransactionRecord
from harnessix.delivery.preserved_mode_contracts import (
    WorkspaceStoredRecordV4,
    WorkspaceTransactionPlanV3,
    WorkspaceTransactionPlanV4,
    WorkspaceTransactionRecordV3,
    WorkspaceTransactionRecordV4,
)
from harnessix.delivery.workspace_record_contracts import (
    MAX_STORED_RECORD_BYTES,
    WorkspacePlanReference,
    WorkspaceStoredRecord,
)
from harnessix.delivery.workspace_record_v3_contracts import WorkspaceStoredRecordV3
from harnessix.delivery.workspace_v2_contracts import (
    WorkspaceTransactionPlanV2,
    WorkspaceTransactionRecordV2,
)
from harnessix.domain.errors import KernelError
from harnessix.workspace.blob_read_control import read_workspace_blob
from harnessix.workspace.native_observation_io import UpstreamCheckpointError
from harnessix.workspace.parent_closure_codec import read_workspace_parent_closure
from harnessix.workspace.parent_closure_contracts import (
    WorkspaceParentChunkReference,
    WorkspaceParentClosureManifest,
    WorkspaceParentClosureReference,
)
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2
from harnessix.workspace.snapshot_ports import (
    WorkspacePureProgressFactory,
    protected_workspace_pure_progress,
)

# 解码时实际验证过的一项物理引用：计划Blob引用、父目录历史清单引用或父目录历史分块引用。
# 状态备份据此知道一条记录依赖哪些Blob。
WorkspaceRecordReference = (
    WorkspacePlanReference | WorkspaceParentClosureReference | WorkspaceParentChunkReference
)
# 编解码时视为“数据无效”的异常类型；统一转成固定的无效或损坏错误，不外传原异常。
_INVALID_DATA = (ValidationError, ValueError, TypeError, UnicodeError, RecursionError)
# 一个领域代际的(计划类型, 记录类型)。
_DomainTypes = tuple[type[WorkspaceTransactionPlan], type[WorkspaceTransactionRecord]]
# 领域记录版本到精确Plan/Record类型；各代际互不降级解析。v1原代际，v2带父目录历史，
# v3、v4是保留真实权限的代际（见`preserved_mode_contracts.py`）。
_DOMAIN_TYPES: dict[str, _DomainTypes] = {
    "harnessix.workspace-transaction-record/v1": (
        WorkspaceTransactionPlan,
        WorkspaceTransactionRecord,
    ),
    "harnessix.workspace-transaction-record/v2": (
        WorkspaceTransactionPlanV2,
        WorkspaceTransactionRecordV2,
    ),
    "harnessix.workspace-transaction-record/v3": (
        WorkspaceTransactionPlanV3,
        WorkspaceTransactionRecordV3,
    ),
    "harnessix.workspace-transaction-record/v4": (
        WorkspaceTransactionPlanV4,
        WorkspaceTransactionRecordV4,
    ),
}
# 物理壳的版本到壳类型：v2壳装领域v1，v3壳装领域v2，v4壳装领域v3与v4。
_ENVELOPE_TYPES: dict[str, type[WorkspaceStoredRecord]] = {
    "harnessix.workspace-stored-record/v2": WorkspaceStoredRecord,
    "harnessix.workspace-stored-record/v3": WorkspaceStoredRecordV3,
    "harnessix.workspace-stored-record/v4": WorkspaceStoredRecordV4,
}


@dataclass(frozen=True, slots=True)
class DecodedWorkspaceRecord:
    """完整领域事实及实际验证过的物理引用，供Store和备份共同消费。

    由`decode_workspace_record`构造，不可变。

    Attributes:
        record: 完整校验过的领域记录（实际代际的类型）。
        references: 解码时读过并核对过的全部物理引用：计划引用在前，带父目录历史的代际
            再跟上清单引用与各分块引用；第1版内联记录为空元组。
    """

    record: WorkspaceTransactionRecord
    references: tuple[WorkspaceRecordReference, ...]


def encode_workspace_record(
    record: WorkspaceTransactionRecord,
    write_blob: Callable[[str, bytes], None],
    *,
    read_blob: Callable[[str], bytes] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> str:
    """先耐久确认完整Plan，再产生满足原读限额的物理壳；不登记业务状态。

    返回要写进账本行的JSON文本。计划正文（以及带父目录历史的代际的全部历史Blob）经`write_blob`
    写入并确认落盘之后才返回，账本行引用的Blob因此一定已经存在。

    Args:
        record: 要保存的领域记录。
        write_blob: 耐久写入一个Blob；必须是Store的`put_blob`。
        read_blob: 按摘要回读Blob；带父目录历史的代际必须提供。
        checkpoint: 编码期间调用的取消与期限检查；它抛出的异常原样传出。

    Returns:
        物理壳的JSON文本，UTF-8不超过`MAX_STORED_RECORD_BYTES`（512 KiB）。

    Raises:
        KernelError: `delivery_record_invalid`记录不合合同、壳超过大小上限，或缺少`read_blob`；
            `delivery_store_corrupt`父目录历史损坏。
    """

    check = _protected_checkpoint(checkpoint)
    try:
        return _encode(record, write_blob, read_blob, check)
    except UpstreamCheckpointError as error:
        raise error.error from None


def _encode(
    record: WorkspaceTransactionRecord,
    write_blob: Callable[[str, bytes], None],
    read_blob: Callable[[str], bytes] | None,
    check: Callable[[], None],
) -> str:
    """编码的主体。

    流程：
    1. 按精确代际校验记录。
    2. 把计划序列化为JSON字节，生成计划引用（摘要、大小、指纹）；其余状态字段放进对应代际的壳，
       v4壳另记领域版本；壳的JSON不得超过 512 KiB。
    3. 带父目录历史的代际必须有`read_blob`。
    4. 经`write_blob`耐久写入计划Blob。
    5. 带父目录历史的代际把整份历史读一遍，并把每个历史Blob再耐久写一遍。
    每一步前后调用`check`；任何一步失败都不返回壳，已写入的Blob保留。

    Args:
        record: 要保存的领域记录。
        write_blob: 耐久写入一个Blob。
        read_blob: 按摘要回读Blob；带父目录历史的代际必须提供。
        check: 已包装的检查点（异常以`UpstreamCheckpointError`抛出）。

    Returns:
        物理壳的JSON文本。

    Raises:
        KernelError: 见`encode_workspace_record`。
        UpstreamCheckpointError: 检查点或写入端口抛出的异常的包装。
    """
    # 第1步：按精确代际校验。
    check()
    checked = validate_workspace_record(record)
    # 第2步：生成计划引用与有界的壳。
    try:
        body = checked.plan.model_dump_json(warnings="error").encode("utf-8")
        reference = WorkspacePlanReference(
            sha256=hashlib.sha256(body).hexdigest(),
            size=len(body),
            fingerprint=checked.plan.fingerprint,
        )
        metadata = checked.model_dump(exclude={"spec_version", "plan"}, warnings="error")
        envelope_type = _envelope_type(checked)
        if envelope_type is WorkspaceStoredRecordV4:
            metadata["domain_spec_version"] = checked.spec_version
        envelope = envelope_type(**metadata, plan_ref=reference)
        payload = envelope.model_dump_json(warnings="error")
        _bounded_payload(payload)
    except _INVALID_DATA:
        raise KernelError("delivery_record_invalid", "Workspace事务记录无效") from None
    # 第3步：带父目录历史的代际需要读端口。
    if isinstance(checked, WorkspaceTransactionRecordV2) and read_blob is None:
        raise KernelError("delivery_record_invalid", "新Workspace事务缺少完整父历史读端口")
    # 写入端口必须是原Store.put_blob：已有Blob也须重新刷盘并完整回读。
    # 第4步：计划Blob先于账本行落盘。
    check()
    write_blob(reference.sha256, body)
    check()
    # 第5步：确认父目录历史的每个Blob都已落盘。
    if isinstance(checked, WorkspaceTransactionRecordV2):
        assert read_blob is not None
        _closure_references(checked.plan.source, read_blob, check, write_blob=write_blob)
    check()
    return payload


def decode_workspace_record(
    payload: str,
    read_blob: Callable[[str], bytes],
    *,
    checkpoint: Callable[[], None] | None = None,
    pure_progress: WorkspacePureProgressFactory | None = None,
) -> DecodedWorkspaceRecord:
    """严格版本分派、完整CAS回读和领域摘要核验；未知版本不降级解析。

    Args:
        payload: 账本行里的JSON文本。
        read_blob: 按摘要回读Blob。
        checkpoint: 解码期间调用的取消与期限检查。
        pure_progress: 解码父目录历史时纯计算阶段使用的进度检查点工厂。

    Returns:
        领域记录，以及解码时实际验证过的全部物理引用（计划引用、父目录历史清单及其分块）。

    Raises:
        KernelError: `delivery_store_corrupt`，壳、计划Blob或父目录历史损坏，或彼此不一致。
            检查点与读端口抛出的其他异常原样传出，不会被改判为损坏。
    """

    # 本次调用自己包装的控制异常；只有这些在出口处解包，外来的`UpstreamCheckpointError`原样传出。
    owned_errors: list[UpstreamCheckpointError] = []

    def mark(error: BaseException) -> UpstreamCheckpointError:
        """把一个控制异常包装为本次调用拥有的`UpstreamCheckpointError`并登记。"""
        marked = UpstreamCheckpointError(error)
        owned_errors.append(marked)
        return marked

    def read(digest: str) -> bytes:
        """读取一个Blob：Blob损坏或摘要无效原样传出（随后归为账本损坏），其他异常包装为控制异常。"""
        try:
            return read_workspace_blob(read_blob, digest, mark)
        except KernelError as error:
            if error.code in {"delivery_blob_corrupt", "delivery_blob_invalid"}:
                raise
            raise mark(error) from None
        except BaseException as error:
            if any(error is marked for marked in owned_errors):
                raise
            raise mark(error) from None

    check = _protected_checkpoint(checkpoint, mark_error=mark)
    try:
        if pure_progress is None:
            return _decode(payload, read, check)
        return _decode(
            payload,
            read,
            check,
            pure_progress=protected_workspace_pure_progress(pure_progress, mark_error=mark),
        )
    except UpstreamCheckpointError as error:
        if not any(error is marked for marked in owned_errors):
            raise
        raise error.error from None


def _decode(
    payload: str,
    read_blob: Callable[[str], bytes],
    check: Callable[[], None],
    *,
    pure_progress: WorkspacePureProgressFactory | None = None,
) -> DecodedWorkspaceRecord:
    """解码的主体：读壳，回读并核对计划Blob，重建领域记录，再读完父目录历史。

    步骤：
    1. 解析行里存的JSON（`_parse_stored_payload`）：第1版记录本身就是完整记录，直接返回，
       不引用任何Blob；其余版本是只引用计划Blob的壳。
    2. 按壳里的引用读出计划Blob（`_read_plan_blob`）。
    3. 核对Blob的大小、摘要与计划指纹，把壳的字段与计划合成领域记录（`_rebuild_record`）。
    4. 带父目录历史的记录（`WorkspaceTransactionRecordV2`）再读完父目录历史，收集它引用的Blob。

    每一步之前与最后都调用`check`。数据本身损坏时抛出`delivery_store_corrupt`；`check`与读端口
    抛出的其他异常原样传出。

    Args:
        payload: 账本行里的JSON文本。
        read_blob: 按摘要回读Blob。
        check: 已包装的检查点。
        pure_progress: 解码父目录历史时纯计算阶段的进度检查点工厂；`None`表示不使用。

    Returns:
        领域记录与解码时验证过的物理引用。
    """
    check()
    stored = _parse_stored_payload(payload)
    if isinstance(stored, WorkspaceTransactionRecord):
        return DecodedWorkspaceRecord(stored, ())
    reference = stored.plan_ref
    check()
    body = _read_plan_blob(read_blob, reference.sha256)
    check()
    record = _rebuild_record(stored, body)
    references: tuple[WorkspaceRecordReference, ...] = (reference,)
    if isinstance(record, WorkspaceTransactionRecordV2):
        if pure_progress is None:
            references += _closure_references(record.plan.source, read_blob, check)
        else:
            references += _closure_references(
                record.plan.source, read_blob, check, pure_progress=pure_progress
            )
    check()
    return DecodedWorkspaceRecord(record, references)


def _parse_stored_payload(payload: str) -> WorkspaceTransactionRecord | WorkspaceStoredRecord:
    """解析账本行里存的JSON：第1版是完整记录，其余版本按`spec_version`解析成对应的壳。

    没有`spec_version`的JSON按第1版处理。

    Args:
        payload: 账本行里的JSON文本。

    Returns:
        第1版时是完整领域记录，其余版本是对应类型的壳。

    Raises:
        KernelError: `delivery_store_corrupt`，超过大小上限、不是JSON对象、版本未登记，
            或内容不合该版本的合同。
    """
    try:
        _bounded_payload(payload)
        value = json.loads(payload)
        if not isinstance(value, dict):
            raise ValueError
        version = value.get("spec_version", "harnessix.workspace-transaction-record/v1")
        if version == "harnessix.workspace-transaction-record/v1":
            return WorkspaceTransactionRecord.model_validate_json(payload, strict=True)
        envelope_type = _ENVELOPE_TYPES.get(version)
        if envelope_type is None:
            raise ValueError
        return envelope_type.model_validate_json(payload, strict=True)
    except _INVALID_DATA:
        raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏") from None


def _read_plan_blob(read_blob: Callable[[str], bytes], digest: str) -> bytes:
    """按摘要读出计划Blob；Blob损坏或摘要不合法时按账本损坏报告。

    Args:
        read_blob: 按摘要回读Blob的函数。
        digest: 计划Blob的摘要。

    Returns:
        计划Blob的完整正文。

    Raises:
        KernelError: `delivery_store_corrupt`，读端口报出`delivery_blob_corrupt`或
            `delivery_blob_invalid`。读端口的其他异常原样传出。
    """
    try:
        return read_blob(digest)
    except KernelError as error:
        if error.code in {"delivery_blob_corrupt", "delivery_blob_invalid"}:
            raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏") from None
        raise


def _rebuild_record(envelope: WorkspaceStoredRecord, body: bytes) -> WorkspaceTransactionRecord:
    """核对计划Blob并把壳的字段与计划合成领域记录。

    计划Blob的类型必须是bytes，大小与摘要等于壳里引用记录的值，解出的计划指纹也等于引用记录的
    指纹。领域记录的`spec_version`取壳的`domain_spec_version`，其余字段（除壳自己的版本与计划
    引用）原样取自壳。

    Args:
        envelope: 已解析的壳。
        body: 读到的计划Blob正文。

    Returns:
        合成并严格校验后的领域记录（壳的`domain_spec_version`对应的记录类型）。

    Raises:
        KernelError: `delivery_store_corrupt`，Blob与引用不符，或合成的记录不合合同。
        KeyError: 壳的`domain_spec_version`不在`_DOMAIN_TYPES`里；各版本壳合同只允许登记过的值，
            所以实际不会发生。
    """
    reference = envelope.plan_ref
    try:
        if (
            type(body) is not bytes
            or len(body) != reference.size
            or hashlib.sha256(body).hexdigest() != reference.sha256
        ):
            raise ValueError
        plan_type, record_type = _DOMAIN_TYPES[envelope.domain_spec_version]
        plan = plan_type.model_validate_json(body, strict=True)
        if plan.fingerprint != reference.fingerprint:
            raise ValueError
        metadata = envelope.model_dump(
            mode="json",
            exclude={"spec_version", "domain_spec_version", "plan_ref"},
            warnings="error",
        )
        metadata["spec_version"] = envelope.domain_spec_version
        metadata["plan"] = plan.model_dump(mode="json", warnings="error")
        return record_type.model_validate_json(
            json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            strict=True,
        )
    except _INVALID_DATA:
        raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏") from None


def validate_workspace_record(record: WorkspaceTransactionRecord) -> WorkspaceTransactionRecord:
    """使用实际新旧类型完整验真输入；不经旧 Record 丢弃新父引用。

    记录的Python类型必须恰好是它`spec_version`登记的类型（不接受子类或别的代际），
    再经JSON往返严格校验一次，使绕过校验构造的对象也会被发现。

    Args:
        record: 待校验的领域记录。

    Returns:
        重新严格校验得到的同代际记录。

    Raises:
        KernelError: `delivery_record_invalid`，版本未登记、类型不符或内容不合合同。
    """
    try:
        _, model = _DOMAIN_TYPES[record.spec_version]
        if type(record) is not model:
            raise ValueError
        return model.model_validate_json(record.model_dump_json(warnings="error"), strict=True)
    except (*_INVALID_DATA, KeyError):
        raise KernelError("delivery_record_invalid", "Workspace事务记录无效") from None


def _envelope_type(record: WorkspaceTransactionRecord) -> type[WorkspaceStoredRecord]:
    """按领域记录的代际选择物理壳的类型。

    Args:
        record: 已校验的领域记录。

    Returns:
        保留权限代际（v3、v4）用v4壳；带父目录历史的v2用v3壳；原代际v1用v2壳。
    """
    if isinstance(record, WorkspaceTransactionRecordV3 | WorkspaceTransactionRecordV4):
        return WorkspaceStoredRecordV4
    if isinstance(record, WorkspaceTransactionRecordV2):
        return WorkspaceStoredRecordV3
    return WorkspaceStoredRecord


def _closure_references(
    snapshot: WorkspaceSnapshotV2,
    read_blob: Callable[[str], bytes],
    check: Callable[[], None],
    *,
    write_blob: Callable[[str, bytes], None] | None = None,
    pure_progress: WorkspacePureProgressFactory | None = None,
) -> tuple[WorkspaceRecordReference, ...]:
    """完整读一遍快照的父目录历史，返回它的引用：清单加各分块。

    给了`write_blob`时把读到的每个Blob再耐久写一遍：保存记录之前确认这些历史Blob确已落盘。

    Args:
        snapshot: 带父目录历史引用的来源快照。
        read_blob: 按摘要回读Blob。
        check: 已包装的检查点。
        write_blob: 保存时传入的耐久写入函数；解码时为`None`。
        pure_progress: 纯计算阶段的进度检查点工厂；`None`表示不使用。

    Returns:
        清单引用加清单里列出的全部分块引用。

    Raises:
        KernelError: `delivery_store_corrupt`，历史损坏（包括历史Blob缺失或与摘要不符，
            由`read_workspace_parent_closure`报为`workspace_closure_corrupt`）或清单无法解析。
        UpstreamCheckpointError: 读端口的其他错误、写入端口或检查点抛出的异常的包装。
    """
    # 历史清单Blob的正文；读取过程中遇到清单摘要时记下，最后解析出分块列表。
    manifest_body = b""

    def read(digest: str) -> bytes:
        """读取一个历史Blob，需要时再耐久写一遍；非损坏类错误包装为控制异常。"""
        nonlocal manifest_body
        try:
            body = read_blob(digest)
        except KernelError as error:
            if error.code in {"delivery_blob_corrupt", "delivery_blob_invalid"}:
                raise
            raise UpstreamCheckpointError(error) from None
        if digest == snapshot.parent_closure.sha256:
            manifest_body = body
        if write_blob is not None:
            check()
            try:
                write_blob(digest, body)
            except BaseException as error:
                # 耐久写端口和父控制失败不归类为历史损坏。
                raise UpstreamCheckpointError(error) from None
            check()
        return body

    try:
        if pure_progress is None:
            read_workspace_parent_closure(snapshot, read, checkpoint=check)
        else:
            read_workspace_parent_closure(
                snapshot, read, checkpoint=check, pure_progress=pure_progress
            )
    except KernelError as error:
        if error.code == "workspace_closure_corrupt":
            raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏") from None
        raise
    try:
        manifest = WorkspaceParentClosureManifest.model_validate_json(manifest_body, strict=True)
    except _INVALID_DATA:
        raise KernelError("delivery_store_corrupt", "Workspace事务账本损坏") from None
    return (snapshot.parent_closure, *manifest.chunks)


def _protected_checkpoint(
    checkpoint: Callable[[], None] | None,
    *,
    mark_error: Callable[[BaseException], UpstreamCheckpointError] = UpstreamCheckpointError,
) -> Callable[[], None]:
    """把检查点抛出的异常包装成上游控制异常，使它穿过编解码层时不被当成数据损坏。

    Args:
        checkpoint: 调用方的检查点；`None`时返回的函数什么也不做。
        mark_error: 包装函数，默认直接构造`UpstreamCheckpointError`。

    Returns:
        包装后的无参检查函数。
    """

    def check() -> None:
        """调用检查点，把它抛出的异常经`mark_error`包装后抛出。"""
        if checkpoint is not None:
            try:
                checkpoint()
            except BaseException as error:
                raise mark_error(error) from None

    return check


def _bounded_payload(payload: str) -> None:
    """要求物理记录是`str`且UTF-8编码不超过`MAX_STORED_RECORD_BYTES`（512 KiB）。

    Args:
        payload: 物理记录的JSON文本。

    Raises:
        ValueError: 类型不是`str`或超过上限；编码时调用方转换为`delivery_record_invalid`，
            解码时转换为`delivery_store_corrupt`。
    """
    if type(payload) is not str or len(payload.encode("utf-8")) > MAX_STORED_RECORD_BYTES:
        raise ValueError
