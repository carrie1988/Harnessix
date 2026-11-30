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
from contextlib import nullcontext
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
from harnessix.workspace.snapshot_ports import WorkspacePureProgressFactory


@dataclass(frozen=True, slots=True)
class EncodedParentClosure:
    """编码结果：快照要持有的引用，以及待写入CAS的`(摘要, 正文)`，各分块在前、Manifest最后。"""

    reference: WorkspaceParentClosureReference
    blobs: tuple[tuple[str, bytes], ...]


def encode_parent_closure(
    scope: Mapping[str, object],
    parents: Sequence[WorkspaceResourceObservation],
    target_digest: str,
    *,
    checkpoint: Callable[[], None],
) -> EncodedParentClosure:
    """纯内存编码，先块后 Manifest；上限同时约束单 Blob 和整个闭包。

    Args:
        scope: 快照的范围字段（见`snapshot_scope`），原样写入Manifest。
        parents: 全部父目录观察，顺序须与`parent_paths`给出的顺序一致。
        target_digest: 资源请求集合的规范摘要。
        checkpoint: 取消与时限检查。

    Raises:
        KernelError: `workspace_platform_unsupported`、`workspace_snapshot_limit`（超过单Blob或
            整个闭包的字节上限）、`workspace_closure_corrupt`（根的观察不是目录）。
    """
    chunks, blobs = _encode_chunks(parents, checkpoint)
    platform = scope["platform"]
    if platform != "posix" and platform != "windows":
        raise KernelError("workspace_platform_unsupported", "Workspace平台不受支持")
    nodes = path_node_payloads([(item.location, item.path) for item in parents], platform)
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
    body = canonical_bytes(manifest.model_dump(mode="json", warnings="error"))
    if (
        len(body) > MAX_CLOSURE_BLOB_BYTES
        or len(body) + sum(len(raw) for _, raw in blobs) > MAX_CLOSURE_TOTAL_BYTES
    ):
        raise KernelError("workspace_snapshot_limit", "Workspace父目录闭包超过原字节上限")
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
    """
    entries: list[WorkspaceParentObservation] = []
    chunks: list[WorkspaceParentChunkReference] = []
    blobs: list[tuple[str, bytes]] = []
    start = 0
    size = len(_chunk_body(start, []))
    for parent in parents:
        if parent.path == "." and parent.kind != "directory":
            raise KernelError("workspace_closure_corrupt", "父目录历史根不是目录")
        checkpoint()
        entry = WorkspaceParentObservation.model_validate_json(
            canonical_bytes(parent.model_dump(mode="json", exclude={"location", "path", "access"})),
            strict=True,
        )
        increment = len(canonical_bytes(entry.model_dump(mode="json"))) + bool(entries)
        if entries and size + increment > MAX_CLOSURE_BLOB_BYTES:
            _append_chunk(start, entries, chunks, blobs)
            start += len(entries)
            entries = []
            size = len(_chunk_body(start, []))
            increment -= 1
        entries.append(entry)
        size += increment
    if entries:
        _append_chunk(start, entries, chunks, blobs)
    return chunks, blobs


def _chunk_body(start: int, entries: Sequence[WorkspaceParentObservation]) -> bytes:
    """一个观察分块的规范JSON正文。"""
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
    """封装一个分块，把它的引用与`(摘要, 正文)`分别追加到`chunks`与`blobs`。"""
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
    """回读并严格解析一个Blob，且要求正文就是该对象的规范编码；否则报`workspace_closure_corrupt`。"""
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
    """原 CAS 完整回读；上游控制异常不落入数据错误转换分支。

    正文必须是`bytes`、长度等于`size`、不超过单Blob上限且SHA-256等于`digest`。

    Raises:
        KernelError: `workspace_closure_corrupt`（正文不符，或CAS报告Blob损坏、无效）。
            `read_blob`抛出的其他错误原样上抛。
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
    """快照与Manifest共有的范围字段（平台、Workspace标识、根、cwd、外部根）的JSON形式。"""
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
    """所有历史解引用完成才能返回；任何坏块都不能返回已读前缀。

    依次核对：快照本身合同有效；Manifest的范围字段、目标集合摘要与路径字典都与快照一致；
    父目录个数与总字节数符合引用和上限；每个分块的下标连续；还原出的全部观察的摘要等于Manifest
    记录的摘要；同时是快照显式读资源的父目录，其观察与显式资源相同。

    Args:
        snapshot: 持有闭包引用的快照。
        read_blob: 按摘要从CAS读取正文。
        checkpoint: 取消与时限检查。
        pure_progress: 给出时，纯计算段（展开分块、计算摘要）改用它提供的检查点。

    Returns:
        全部父目录观察，顺序同`parent_paths`，访问方式都是read。

    Raises:
        KernelError: `workspace_closure_corrupt`，任何一项核对不成立。`read_blob`的其他错误
            原样上抛。
    """
    checkpoint()
    try:
        snapshot = WorkspaceSnapshotV2.model_validate_json(
            snapshot.model_dump_json(warnings="error"), strict=True
        )
    except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError):
        raise KernelError("workspace_closure_corrupt", "Workspace父目录引用合同无效") from None
    checkpoint()
    reference = snapshot.parent_closure
    manifest = _read_model(
        reference.sha256, reference.size, WorkspaceParentClosureManifest, read_blob, checkpoint
    )
    try:
        actual_scope = manifest.model_dump(mode="json", include=set(snapshot_scope(snapshot)))
        paths = decode_path_nodes(manifest.nodes, snapshot.platform)
        if (
            actual_scope != snapshot_scope(snapshot)
            or manifest.target_set_digest != reference.target_set_digest
            or paths != parent_paths(snapshot_requests(snapshot), snapshot.platform)
        ):
            raise ValueError
        if (
            len(paths) != reference.parent_count
            or reference.size + sum(item.size for item in manifest.chunks) > MAX_CLOSURE_TOTAL_BYTES
        ):
            raise ValueError
    except (ValueError, TypeError, KernelError):
        raise KernelError("workspace_closure_corrupt", "Workspace父目录历史绑定无效") from None
    parents: list[WorkspaceResourceObservation] = []
    for chunk_ref in manifest.chunks:
        chunk = _read_model(
            chunk_ref.sha256, chunk_ref.size, WorkspaceParentObservationChunk, read_blob, checkpoint
        )
        if chunk.start_index != chunk_ref.start_index or len(chunk.entries) != chunk_ref.count:
            raise KernelError("workspace_closure_corrupt", "Workspace父目录历史索引无效")
        # 完整 CAS／规范正文／索引验真后才展开已解析事实；下块读取仍在段外。
        with pure_progress() if pure_progress is not None else nullcontext(checkpoint) as check:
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
    with pure_progress() if pure_progress is not None else nullcontext(checkpoint) as check:
        if observations_digest(parents, check) != manifest.observations_digest:
            raise KernelError("workspace_closure_corrupt", "Workspace父目录完整观察摘要无效")
        _validate_shared_observations(snapshot, parents)
    return tuple(parents)


def _validate_shared_observations(
    snapshot: WorkspaceSnapshotV2,
    parents: Sequence[WorkspaceResourceObservation],
) -> None:
    """根的观察必须是目录；同时是显式读资源的父目录，其观察除路径拼写外必须与该资源相同。"""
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
