"""显式宿主 Snapshot v2 API；默认执行、审批和事务仍由原代际约束。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import PlatformKind, ResourceAccess, WorkspaceResourceRequest
from harnessix.workspace.parent_closure_codec import (
    encode_parent_closure,
    read_verified_body,
    read_workspace_parent_closure,
)
from harnessix.workspace.parent_closure_paths import target_set_payload
from harnessix.workspace.parent_closure_wire import canonical_bytes, canonical_digest
from harnessix.workspace.snapshot_capture import SnapshotCapture, capture_snapshot_facts
from harnessix.workspace.snapshot_contracts import WorkspaceSnapshotV2, snapshot_requests
from harnessix.workspace.snapshot_ports import WorkspacePureProgressFactory


def _encode_snapshot(
    facts: SnapshotCapture,
    checkpoint: Callable[[], None],
) -> tuple[WorkspaceSnapshotV2, tuple[tuple[str, bytes], ...]]:
    """把捕获的事实编码成快照合同，并返回父目录历史待写入CAS的各块（摘要与正文）。

    纯计算：不读文件系统，也不访问CAS。
    """
    platform = facts.scope["platform"]
    if platform != "posix" and platform != "windows":
        raise KernelError("workspace_platform_unsupported", "Workspace平台不受支持")
    closure = encode_parent_closure(
        facts.scope,
        facts.parents,
        canonical_digest(target_set_payload(facts.requests, platform)),
        checkpoint=checkpoint,
    )
    payload = {
        **facts.scope,
        "resources": [item.model_dump(mode="json") for item in facts.resources],
        "parent_closure": closure.reference.model_dump(mode="json"),
        "algorithm": "selected-resources-parent-closure-sha256/v2",
    }
    snapshot = WorkspaceSnapshotV2.model_validate_json(
        canonical_bytes(
            {
                **payload,
                "revision": canonical_digest(payload),
                "spec_version": "harnessix.workspace-snapshot/v2",
            }
        ),
        strict=True,
    )
    checkpoint()
    return snapshot, closure.blobs


def capture_workspace_snapshot_v2(
    root: str | Path,
    *,
    checkpoint: Callable[[], None],
    write_blob: Callable[[str, bytes], None],
    read_blob: Callable[[str], bytes],
    cwd: str = ".",
    resources: Sequence[WorkspaceResourceRequest] = (),
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    platform: PlatformKind | None = None,
    native_progress: AbstractContextManager[Callable[[], None]] | None = None,
    pure_progress: WorkspacePureProgressFactory | None = None,
    patch_targets: bool = False,
) -> WorkspaceSnapshotV2:
    """原耐久写入后完整回读；取消或确认丢失不产生业务事务成功。

    patch_targets只由补丁与回滚传True（ADR 0172），见capture_snapshot_facts。

    顺序是：观察事实，编码，逐块写入父目录历史并立即回读核对，最后按快照里的引用把整份历史读回，
    与观察到的事实比对。只有全部通过才返回快照，因此返回的快照所引用的历史一定已经可读。

    Args:
        root: Workspace根目录。
        checkpoint: 贯穿整个操作的检查点（取消与期限）。
        write_blob: 把一块父目录历史按摘要耐久写入宿主的CAS。
        read_blob: 按摘要从CAS读回一块。
        cwd: 相对根的工作目录。
        resources: 计划要绑定的资源。
        external_roots: 外部根，名称到（根路径，授予的访问方式）的映射。
        platform: 路径语义所属的平台；缺省取当前宿主的平台。
        native_progress: 原生观察阶段专用的检查点上下文；缺省直接用`checkpoint`。
        pure_progress: 编码与解码等纯计算阶段的检查点工厂；缺省直接用`checkpoint`。

    Raises:
        KernelError: `workspace_closure_corrupt`——回读的块或整份父目录历史与刚捕获的事实不一致；
            以及事实捕获与父目录历史读取的错误码。
    """
    capture_progress = native_progress if native_progress is not None else nullcontext(checkpoint)
    with capture_progress as native_check:
        facts = capture_snapshot_facts(
            root,
            cwd=cwd,
            resources=resources,
            external_roots=external_roots,
            platform=platform,
            checkpoint=native_check,
            patch_targets=patch_targets,
        )
    with pure_progress() if pure_progress is not None else nullcontext(checkpoint) as pure_check:
        snapshot, blobs = _encode_snapshot(facts, pure_check)
    for digest, body in blobs:
        checkpoint()
        write_blob(digest, body)
        checkpoint()
        # 每块先耐久确认才能登记 Manifest；原 Store.put_blob 同时负责刷盘。
        if read_verified_body(digest, len(body), read_blob, checkpoint) != body:
            raise KernelError("workspace_closure_corrupt", "Workspace父目录历史回读不一致")
        checkpoint()
    if pure_progress is None:
        parents = read_workspace_parent_closure(snapshot, read_blob, checkpoint=checkpoint)
    else:
        parents = read_workspace_parent_closure(
            snapshot, read_blob, checkpoint=checkpoint, pure_progress=pure_progress
        )
    if parents != facts.parents:
        raise KernelError("workspace_closure_corrupt", "Workspace父目录历史回读不一致")
    checkpoint()
    return snapshot


def verify_workspace_snapshot_v2(
    expected: WorkspaceSnapshotV2,
    root: str | Path,
    *,
    checkpoint: Callable[[], None],
    read_blob: Callable[[str], bytes],
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None = None,
    native_progress: AbstractContextManager[Callable[[], None]] | None = None,
    pure_progress: WorkspacePureProgressFactory | None = None,
    patch_targets: bool = False,
) -> WorkspaceSnapshotV2:
    """先验证完整旧历史，再只观察当前事实；没有 CAS 写入或补签端口。

    Returns:
        按当前事实重新编码的快照，等于`expected`。

    Raises:
        KernelError: `execution_plan_stale`——根、cwd、任一资源或任一父目录自捕获以来有变化；
            以及父目录历史读取与事实捕获的错误码。
    """
    if pure_progress is None:
        historical = read_workspace_parent_closure(expected, read_blob, checkpoint=checkpoint)
    else:
        historical = read_workspace_parent_closure(
            expected, read_blob, checkpoint=checkpoint, pure_progress=pure_progress
        )
    capture_progress = native_progress if native_progress is not None else nullcontext(checkpoint)
    with capture_progress as native_check:
        facts = capture_snapshot_facts(
            root,
            cwd=expected.cwd,
            resources=snapshot_requests(expected),
            external_roots=external_roots,
            platform=expected.platform,
            checkpoint=native_check,
            patch_targets=patch_targets,
        )
    # 原生捕获已经结束；新纯段只重编码事实，不读取或追加 CAS。
    with pure_progress() if pure_progress is not None else nullcontext(checkpoint) as pure_check:
        current, _ = _encode_snapshot(facts, pure_check)
    if current != expected or facts.parents != historical:
        raise KernelError("execution_plan_stale", "Workspace Snapshot已变化")
    return current
