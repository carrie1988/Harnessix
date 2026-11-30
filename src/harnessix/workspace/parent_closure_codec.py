"""原 CAS 的完整父历史编码与严格 Reader；摘要校验不授予执行权限。

编码把快照所需的全部父目录观察切成不超过`MAX_CLOSURE_BLOB_BYTES`的分块，连同路径字典写成一个
Manifest，返回待写入CAS的Blob与快照要持有的引用；纯内存计算，不访问CAS。读取按引用回读Manifest
与每个分块，逐个核对摘要、大小、规范编码、范围字段、目标集合与索引，全部成立才返回完整的观察；
任何一处不符都报`workspace_closure_corrupt`，不返回已读的前缀。

本模块不负责：CAS的读写（由调用方以`read_blob`传入）、父目录的实际观察（见
`workspace.snapshot_capture`）以及快照本身的复核（见`workspace.snapshot_v2`）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import WorkspaceContract, WorkspaceResourceObservation
from harnessix.workspace.parent_closure_contracts import (
    WorkspaceParentChunkReference,
    WorkspaceParentClosureManifest,
    WorkspaceParentClosureReference,
    WorkspaceParentObservation,
    WorkspaceParentObservationChunk,
)
from harnessix.workspace.parent_closure_paths import (
    decode_path_nodes,
    parent_paths,
    path_node_payloads,
)
from harnessix.workspace.parent_closure_wire import (
    MAX_CLOSURE_BLOB_BYTES,
    MAX_CLOSURE_TOTAL_BYTES,
    canonical_bytes,
    observations_digest,
)
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2, snapshot_requests
from harnessix.workspace.snapshot_ports import WorkspacePureProgressFactory, open_pure_progress


@dataclass(frozen=True, slots=True)
class EncodedParentClosure:
    """编码结果：快照要持有的引用，以及待写入CAS的`(摘要, 正文)`，各分块在前、Manifest最后。

    由`encode_parent_closure`创建，交给第2代快照的捕获流程写入CAS；不可变。先写分块后写Manifest，
    CAS里出现Manifest时它引用的分块都已存在。

    Attributes:
        reference: 快照持有的闭包引用（Manifest的摘要、大小、父目录个数与目标集合摘要）。
        blobs: 待写入CAS的（SHA-256，正文）列表，分块按下标顺序在前，Manifest在最后。
    """

    reference: WorkspaceParentClosureReference
    blobs: tuple[tuple[str, bytes], ...]


def encode_parent_closure(
    scope: Mapping[str, object],
    parents: Sequence[WorkspaceResourceObservation],
    target_digest: str,
    *,
    checkpoint: Callable[[], None],
) -> EncodedParentClosure:
    """把全部父目录观察编码成分块Blob与Manifest Blob，纯内存计算，先块后Manifest。

    流程：
    1. 把观察切成分块，每块不超过单Blob上限（`_encode_chunks`）；根的观察必须是目录；
    2. 检查平台，生成路径字典；
    3. 组装Manifest并严格解析一遍（合同校验字典与分块覆盖）；
    4. Manifest正文不超过单Blob上限、全部Blob合计不超过闭包上限；
    5. 生成引用。

    Args:
        scope: 快照的范围字段（见`snapshot_scope`），原样写入Manifest。
        parents: 全部父目录观察，顺序须与`parent_paths`给出的顺序一致。
        target_digest: 资源请求集合的规范摘要。
        checkpoint: 取消与时限检查。

    Returns:
        编码结果；分块数至少为 1。

    Raises:
        KernelError: `workspace_platform_unsupported`、`workspace_snapshot_limit`（超过单Blob
            或整个闭包的字节上限）、`workspace_closure_corrupt`（根的观察不是目录）。
        ValidationError: 观察或Manifest不满足合同（调用方传入的顺序或内容不对）。
    """
    # 第1步：切分观察。
    chunks, blobs = _encode_chunks(parents, checkpoint)
    # 第2步：检查平台并生成路径字典。
    platform = scope["platform"]
    if platform != "posix" and platform != "windows":
        raise KernelError("workspace_platform_unsupported", "Workspace平台不受支持")
    nodes = path_node_payloads([(item.location, item.path) for item in parents], platform)
    # 第3步：组装Manifest并严格解析，合同校验字典与分块覆盖。
    manifest = WorkspaceParentClosureManifest.model_validate_json(
        canonical_bytes(
            {
                **scope,
                "spec_version": "harnessix.workspace-parent-closure/v1",
                "target_set_digest": target_digest,
                "nodes": nodes,
                "chunks": [item.model_dump(mode="json") for item in chunks],
                "observations_digest": observations_digest(parents, checkpoint),
            }
        ),
        strict=True,
    )
    # 第4步：Manifest的规范正文；检查单Blob与整个闭包的字节上限。
    body = canonical_bytes(manifest.model_dump(mode="json", warnings="error"))
    if (
        len(body) > MAX_CLOSURE_BLOB_BYTES
        or len(body) + sum(len(raw) for _, raw in blobs) > MAX_CLOSURE_TOTAL_BYTES
    ):
        raise KernelError("workspace_snapshot_limit", "Workspace父目录闭包超过原字节上限")
    # 第5步：快照持有的引用。
    reference = WorkspaceParentClosureReference(
        sha256=hashlib.sha256(body).hexdigest(),
        size=len(body),
        parent_count=len(parents),
        target_set_digest=target_digest,
    )
    return EncodedParentClosure(reference, (*blobs, (reference.sha256, body)))


def _encode_chunks(
    parents: Sequence[WorkspaceResourceObservation],
    checkpoint: Callable[[], None],
) -> tuple[list[WorkspaceParentChunkReference], list[tuple[str, bytes]]]:
    """按顺序把观察装进分块，加入下一条会使分块超过单Blob上限时另起一块。

    观察去掉位置、路径与访问方式后存放（它们由路径字典给出）；累计大小计入条目之间的逗号。

    Args:
        parents: 全部父目录观察。
        checkpoint: 每条观察之前调用的检查点。

    Returns:
        （分块引用列表，（摘要，正文）列表），两者按分块顺序一一对应；`parents`为空时都为空。

    Raises:
        KernelError: `workspace_closure_corrupt`，根（`.`）的观察不是目录。
    """
    entries: list[WorkspaceParentObservation] = []
    chunks: list[WorkspaceParentChunkReference] = []
    blobs: list[tuple[str, bytes]] = []
    start = 0
    # 当前分块已累计的正文字节数，从空分块的正文长度起算。
    size = len(_chunk_body(start, []))
    for parent in parents:
        if parent.path == "." and parent.kind != "directory":
            raise KernelError("workspace_closure_corrupt", "父目录历史根不是目录")
        checkpoint()
        entry = WorkspaceParentObservation.model_validate_json(
            canonical_bytes(parent.model_dump(mode="json", exclude={"location", "path", "access"})),
            strict=True,
        )
        # 加入这一条会增加的字节数：条目的编码长度，加上非首条时的一个逗号。
        increment = len(canonical_bytes(entry.model_dump(mode="json"))) + bool(entries)
        if entries and size + increment > MAX_CLOSURE_BLOB_BYTES:
            _append_chunk(start, entries, chunks, blobs)
            start += len(entries)
            entries = []
            size = len(_chunk_body(start, []))
            # 新分块的首条不需要逗号。
            increment -= 1
        entries.append(entry)
        size += increment
    if entries:
        _append_chunk(start, entries, chunks, blobs)
    return chunks, blobs


def _chunk_body(start: int, entries: Sequence[WorkspaceParentObservation]) -> bytes:
    """返回一个观察分块的规范JSON正文。

    Args:
        start: 分块第一个条目的字典下标。
        entries: 分块的条目；空列表用于计算空分块的长度。

    Returns:
        规范JSON字节。
    """
    return canonical_bytes(
        {
            "spec_version": "harnessix.workspace-parent-observations/v1",
            "start_index": start,
            "entries": [item.model_dump(mode="json", warnings="error") for item in entries],
        }
    )


def _append_chunk(
    start: int,
    entries: Sequence[WorkspaceParentObservation],
    chunks: list[WorkspaceParentChunkReference],
    blobs: list[tuple[str, bytes]],
) -> None:
    """封装一个分块，把它的引用与`(摘要, 正文)`分别追加到`chunks`与`blobs`。

    Args:
        start: 分块第一个条目的字典下标。
        entries: 分块的条目，至少 1 个。
        chunks: 分块引用列表，原地追加。
        blobs: （摘要，正文）列表，原地追加。
    """
    body = _chunk_body(start, entries)
    digest = hashlib.sha256(body).hexdigest()
    chunks.append(
        WorkspaceParentChunkReference(
            sha256=digest,
            size=len(body),
            start_index=start,
            count=len(entries),
        )
    )
    blobs.append((digest, body))


def _read_model[T: WorkspaceContract](
    digest: str,
    size: int,
    model: type[T],
    read_blob: Callable[[str], bytes],
    checkpoint: Callable[[], None],
) -> T:
    """回读并严格解析一个Blob，且要求正文就是该对象的规范编码；否则报`workspace_closure_corrupt`。

    要求正文等于规范编码，使同一内容只有一种字节表示，Blob不能夹带多余的空白或字段顺序变化。

    Args:
        digest: Blob的SHA-256。
        size: Blob的字节数。
        model: 要解析成的合同类。
        read_blob: 按摘要从CAS读取正文。
        checkpoint: 取消与时限检查。

    Returns:
        解析得到的合同对象。

    Raises:
        KernelError: `workspace_closure_corrupt`，正文不符或解析失败。`read_blob`
            的其他错误原样上抛。
    """
    body = read_verified_body(digest, size, read_blob, checkpoint)
    try:
        parsed = model.model_validate_json(body, strict=True)
        if canonical_bytes(parsed.model_dump(mode="json", warnings="error")) != body:
            raise ValueError
        return parsed
    except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError):
        raise KernelError("workspace_closure_corrupt", "Workspace父目录历史损坏") from None


def read_verified_body(
    digest: str,
    size: int,
    read_blob: Callable[[str], bytes],
    checkpoint: Callable[[], None],
) -> bytes:
    """从CAS完整回读一个Blob并核对；上游控制异常（取消、超时）不落入数据错误的转换分支。

    正文必须是`bytes`、长度等于`size`、不超过单Blob上限且SHA-256等于`digest`。

    Args:
        digest: 期望的SHA-256。
        size: 期望的字节数。
        read_blob: 按摘要从CAS读取正文。
        checkpoint: 读取前后各调用一次的检查点。

    Returns:
        核对通过的正文。

    Raises:
        KernelError: `workspace_closure_corrupt`（正文不符，或CAS报告Blob损坏、无效）。`read_blob`
            抛出的其他错误原样上抛。
    """
    checkpoint()
    try:
        body = read_blob(digest)
    except KernelError as error:
        if error.code in {"delivery_blob_corrupt", "delivery_blob_invalid"}:
            raise KernelError("workspace_closure_corrupt", "Workspace父目录历史损坏") from None
        raise
    checkpoint()
    try:
        if (
            type(body) is not bytes
            or len(body) != size
            or size > MAX_CLOSURE_BLOB_BYTES
            or hashlib.sha256(body).hexdigest() != digest
        ):
            raise ValueError
        return body
    except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError):
        raise KernelError("workspace_closure_corrupt", "Workspace父目录历史损坏") from None


def snapshot_scope(snapshot: WorkspaceSnapshotV2) -> dict[str, object]:
    """返回快照与Manifest共有的范围字段（平台、Workspace标识、根、cwd、外部根）的JSON形式。

    Args:
        snapshot: 第2代快照。

    Returns:
        只含上述六个键的字典。
    """
    return snapshot.model_dump(
        mode="json",
        include={
            "platform",
            "workspace_id",
            "root_path_digest",
            "root_identity",
            "cwd",
            "external_roots",
        },
        warnings="error",
    )


def read_workspace_parent_closure(
    snapshot: WorkspaceSnapshotV2,
    read_blob: Callable[[str], bytes],
    *,
    checkpoint: Callable[[], None],
    pure_progress: WorkspacePureProgressFactory | None = None,
) -> tuple[WorkspaceResourceObservation, ...]:
    """按快照持有的引用读回并核对完整的父目录闭包；所有分块都核对通过才返回，任何坏块都不返回已读前缀。

    依次核对：快照本身合同有效；Manifest的范围字段、目标集合摘要与路径字典都与快照一致；
    父目录个数与总字节数符合引用和上限；每个分块的下标连续；还原出的全部观察的摘要等于Manifest
    记录的摘要；同时是快照显式读资源的父目录，其观察与显式资源相同。

    步骤如下；任一步不成立都抛出`workspace_closure_corrupt`，不返回已还原的前缀：

    1. 严格重新解析快照，确认快照合同有效。
    2. 按快照持有的引用回读Manifest（摘要、大小与规范编码都必须相符）。
    3. 解码路径字典，并核对Manifest绑定的是这个快照（见`_decode_bound_paths`）。
    4. 逐个回读分块，核对分块的起始下标与条目数，再把条目与路径字典拼回完整观察。
    5. 核对全部观察的摘要等于Manifest记录的摘要，并核对根与显式读资源的观察。

    第2、4步的CAS读取在纯计算段之外进行；给出`pure_progress`时，
    第4步的拼接与第5步的核对在`pure_progress`提供的检查点下进行。

    Args:
        snapshot: 持有闭包引用的快照。
        read_blob: 按摘要从CAS读取正文。
        checkpoint: 取消与时限检查。
        pure_progress: 给出时，纯计算段（展开分块、计算摘要）改用它提供的检查点。

    Returns:
        全部父目录观察，顺序同`parent_paths`，访问方式都是read。

    Raises:
        KernelError: `workspace_closure_corrupt`，任何一项核对不成立。`read_blob`
            的其他错误原样上抛。
    """
    checkpoint()
    snapshot = _revalidate_snapshot(snapshot)
    checkpoint()
    reference = snapshot.parent_closure
    manifest = _read_model(
        reference.sha256, reference.size, WorkspaceParentClosureManifest, read_blob, checkpoint
    )
    paths = _decode_bound_paths(snapshot, manifest)
    parents: list[WorkspaceResourceObservation] = []
    for chunk_ref in manifest.chunks:
        chunk = _read_model(
            chunk_ref.sha256, chunk_ref.size, WorkspaceParentObservationChunk, read_blob, checkpoint
        )
        if chunk.start_index != chunk_ref.start_index or len(chunk.entries) != chunk_ref.count:
            raise KernelError("workspace_closure_corrupt", "Workspace父目录历史索引无效")
        # 分块的CAS摘要、规范正文与下标都核对通过后，才在纯计算段里展开条目；
        # 下一个分块的CAS读取仍在纯计算段之外。
        with open_pure_progress(pure_progress, checkpoint) as check:
            _append_chunk_observations(chunk, paths, check, parents)
    with open_pure_progress(pure_progress, checkpoint) as check:
        if observations_digest(parents, check) != manifest.observations_digest:
            raise KernelError("workspace_closure_corrupt", "Workspace父目录完整观察摘要无效")
        _validate_shared_observations(snapshot, parents)
    return tuple(parents)


def _revalidate_snapshot(snapshot: WorkspaceSnapshotV2) -> WorkspaceSnapshotV2:
    """把快照重新序列化后严格解析一遍，返回解析得到的新对象。

    重新解析的结果只取决于序列化后的字段值，与传入对象是否经过pydantic构造校验无关。

    Args:
        snapshot: 第2代快照，可能是`model_construct`构造、未经校验的对象。

    Returns:
        严格解析得到的新快照对象。

    Raises:
        KernelError: `workspace_closure_corrupt`，快照不满足合同。
    """
    try:
        return WorkspaceSnapshotV2.model_validate_json(
            snapshot.model_dump_json(warnings="error"), strict=True
        )
    except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError):
        raise KernelError("workspace_closure_corrupt", "Workspace父目录引用合同无效") from None


def _decode_bound_paths(
    snapshot: WorkspaceSnapshotV2, manifest: WorkspaceParentClosureManifest
) -> tuple[tuple[str, str], ...]:
    """解码Manifest的路径字典，并核对这份Manifest绑定的正是`snapshot`。

    只有下列条件全部成立才返回解码出的`(location, path)`列表：Manifest
    的范围字段等于快照的范围字段；目标集合摘要等于快照引用里的摘要；
    路径字典还原出的路径等于由快照的资源请求重新派生的全部父目录；
    父目录个数等于引用记录的个数；Manifest与全部分块的字节数之和不超过`MAX_CLOSURE_TOTAL_BYTES`。

    Args:
        snapshot: 已重新校验的第2代快照。
        manifest: 已核对摘要与规范编码的Manifest。

    Returns:
        每个字典节点对应的（根名称，路径），顺序同字典。

    Raises:
        KernelError: `workspace_closure_corrupt`，任何一项不成立，或路径字典本身无法解码。
    """
    reference = snapshot.parent_closure
    try:
        actual_scope = manifest.model_dump(mode="json", include=set(snapshot_scope(snapshot)))
        paths = decode_path_nodes(manifest.nodes, snapshot.platform)
        if (
            actual_scope != snapshot_scope(snapshot)
            or manifest.target_set_digest != reference.target_set_digest
            or paths != parent_paths(snapshot_requests(snapshot), snapshot.platform)
        ):
            raise ValueError
        closure_bytes = reference.size + sum(item.size for item in manifest.chunks)
        if len(paths) != reference.parent_count or closure_bytes > MAX_CLOSURE_TOTAL_BYTES:
            raise ValueError
    except (ValueError, TypeError, KernelError):
        raise KernelError("workspace_closure_corrupt", "Workspace父目录历史绑定无效") from None
    return paths


def _append_chunk_observations(
    chunk: WorkspaceParentObservationChunk,
    paths: Sequence[tuple[str, str]],
    check: Callable[[], None],
    parents: list[WorkspaceResourceObservation],
) -> None:
    """把一个分块的条目与路径字典拼成完整的read观察，按下标顺序追加到`parents`。

    第`i`个条目（`i`从`chunk.start_index`起算）的根与路径取自`paths[i]`；
    每拼一条之前先调用一次`check`。

    Args:
        chunk: 已核对下标与条目数的分块。
        paths: 解码后的路径字典。
        check: 纯计算段的检查点。
        parents: 已还原的观察列表，原地追加。
    """
    for index, entry in enumerate(chunk.entries, start=chunk.start_index):
        check()
        location, path = paths[index]
        parents.append(
            WorkspaceResourceObservation(
                location=location,
                path=path,
                access="read",
                **entry.model_dump(),
            )
        )


def _validate_shared_observations(
    snapshot: WorkspaceSnapshotV2,
    parents: Sequence[WorkspaceResourceObservation],
) -> None:
    """核对根与显式读资源：根的观察必须是目录；同时是显式读资源的父目录，
    其观察除路径拼写外必须与该资源相同。

    同一目录既作为父目录又作为显式资源时，两处记录必须一致，否则快照对同一对象给出了两种事实。

    Args:
        snapshot: 第2代快照。
        parents: 还原出的全部父目录观察。

    Raises:
        KernelError: `workspace_closure_corrupt`，根不是目录，或显式资源与父目录历史不一致。
    """
    from harnessix.workspace.paths import path_comparison_key

    explicit = {
        (item.location, path_comparison_key(item.path, snapshot.platform)): item
        for item in snapshot.resources
        if item.access == "read"
    }
    for parent in parents:
        shared = explicit.get(
            (parent.location, path_comparison_key(parent.path, snapshot.platform))
        )
        if parent.path == "." and parent.kind != "directory":
            raise KernelError("workspace_closure_corrupt", "父目录历史根不是目录")
        if shared is not None and shared.model_dump(exclude={"path"}) != parent.model_dump(
            exclude={"path"}
        ):
            raise KernelError("workspace_closure_corrupt", "显式资源与父目录历史不一致")
