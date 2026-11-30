"""复用原生观察器，叶和全部父目录共享一次捕获的正文与取消预算。

第2代快照的事实捕获：在一次打开的根上观察cwd、全部请求的资源以及它们的每一级父目录，返回
尚未编码的观察事实（`SnapshotCapture`）。同一路径的同种访问只观察一次，整个捕获受调用方的
`checkpoint`约束。事实的编码、父目录历史的写入与回读在`snapshot_v2.py`。
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from harnessix.domain.errors import KernelError
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.workspace import Workspace
from harnessix.workspace.contracts import (
    ExternalRoot,
    PlatformKind,
    ResourceAccess,
    WorkspaceResourceObservation,
    WorkspaceResourceRequest,
)
from harnessix.workspace.native_observation_io import NativeReadOperation, UpstreamCheckpointError
from harnessix.workspace.parent_closure_paths import parent_paths
from harnessix.workspace.paths import normalize_workspace_path, path_comparison_key
from harnessix.workspace.snapshot import (
    _ACCESS_ORDER,
    MAX_SNAPSHOT_TOTAL_BYTES,
    _digest,
    _native_platform,
    _NativeRoot,
    _open_native,
    _root_path_key,
    _snapshot_resource_requests,
    bound_size,
    observe_creatable_resource,
)


@dataclass(frozen=True, slots=True)
class SnapshotCapture:
    """一次捕获得到的事实，尚未编码成快照合同。

    Attributes:
        scope: 根作用域：平台、Workspace标识、根路径摘要、根身份摘要、cwd与外部根。
        resources: 各项请求资源的观察，顺序与`requests`一致。
        parents: 请求资源的全部父目录按read访问的观察。
        requests: 规范化、去重并排序之后的请求，含自动补入的cwd。
    """

    scope: dict[str, object]
    resources: tuple[WorkspaceResourceObservation, ...]
    parents: tuple[WorkspaceResourceObservation, ...]
    requests: tuple[WorkspaceResourceRequest, ...]


def capture_workspace_binding(
    root: Path, *, platform: PlatformKind, checkpoint: Callable[[], None]
) -> dict[str, object]:
    """鲜读根作用域，不读取未参与根身份的成员；完整资源快照仍走原端口。"""
    if platform != "posix" or os.name != "posix":
        return capture_snapshot_facts(
            root,
            cwd=".",
            resources=(),
            external_roots=None,
            platform=platform,
            checkpoint=checkpoint,
        ).scope
    checkpoint()
    try:
        workspace = Workspace(root, path_max_bytes=4096, path_max_parts=128)
    except (OSError, ReadToolError, ValueError):
        raise KernelError("workspace_binding_invalid", "POSIX Workspace根绑定失败") from None
    with workspace:
        try:
            # 同一次完整 no-follow 链保留 FD；出口仍鲜读根路径及复核原 FD。
            # 不枚举目录，也不把本次身份缓存给后继检查点。
            with workspace.open(".", NativeReadOperation(checkpoint), directory=True) as descriptor:
                info = os.fstat(descriptor)
                return _binding_scope(workspace.root, (info.st_dev, info.st_ino), platform)
        except UpstreamCheckpointError as error:
            raise error.error from None
        except ReadToolError as error:
            raise KernelError(f"workspace_{error.code}", "Workspace资源观察失败") from None
        except OSError:
            raise KernelError("workspace_observation_failed", "Workspace资源观察失败") from None


def _binding_scope(
    path: Path, root_identity: tuple[object, ...], platform: PlatformKind
) -> dict[str, object]:
    """根作用域的四项事实：平台、根路径摘要、根身份摘要，以及由这三者导出的Workspace标识。"""
    root_path_digest = _digest(_root_path_key(path, platform))
    identity = _digest(root_identity)
    return {
        "platform": platform,
        "workspace_id": _digest(
            {
                "platform": platform,
                "root_path_digest": root_path_digest,
                "root_identity": identity,
            }
        ),
        "root_path_digest": root_path_digest,
        "root_identity": identity,
    }


class _Observations:
    """同次等价 read 观察只读取一次；其他 access 不得合并权限事实。"""

    def __init__(
        self,
        roots: Mapping[str, _NativeRoot],
        platform: PlatformKind,
        grants: Mapping[str, tuple[ResourceAccess, ...]],
        checkpoint: Callable[[], None],
        requests: Sequence[WorkspaceResourceRequest],
    ) -> None:
        self.roots, self.platform, self.grants, self.checkpoint = (
            roots,
            platform,
            grants,
            checkpoint,
        )
        # 父目录缺失时据此判定该资源是否可新建（写目标及其祖先）。
        self.requests = requests
        self.cache: dict[tuple[str, str, ResourceAccess], WorkspaceResourceObservation] = {}
        self.total_bytes = 0

    def observe(self, request: WorkspaceResourceRequest) -> WorkspaceResourceObservation:
        """观察一项请求并转成观察合同。

        同一个根、路径比较键与访问方式的请求复用第一次的结果，只把路径换回本次请求的拼写。
        观察内容计入本次捕获的总字节额度。

        Raises:
            KernelError: `workspace_external_root_invalid`（未知的根）、`workspace_access_denied`
                （外部根没有授予该访问方式）、`workspace_snapshot_limit`，以及原生观察的错误码。
        """
        self.checkpoint()
        key = (request.location, path_comparison_key(request.path, self.platform), request.access)
        if key in self.cache:
            existing = self.cache[key]
            return WorkspaceResourceObservation(**{**existing.model_dump(), "path": request.path})
        root = self.roots.get(request.location)
        if root is None:
            raise KernelError("workspace_external_root_invalid", "资源引用未知外部根")
        if request.location != "workspace" and request.access not in self.grants[request.location]:
            raise KernelError("workspace_access_denied", "外部根未授予所需访问模式")
        try:
            native = root.observe(request.path, access=request.access, checkpoint=self.checkpoint)
        except KernelError as error:
            native = observe_creatable_resource(
                root, request, error, self.requests, self.platform, checkpoint=self.checkpoint
            )
        self.checkpoint()
        self.total_bytes += len(native.content or b"")
        if self.total_bytes > MAX_SNAPSHOT_TOTAL_BYTES:
            raise KernelError("workspace_snapshot_limit", "Workspace快照总量超过上限")
        observation = WorkspaceResourceObservation(
            location=request.location,
            path=request.path,
            access=request.access,
            kind=native.kind,
            identity=_digest(native.binding),
            size=bound_size(native),
            content_sha256=(
                hashlib.sha256(native.content).hexdigest()
                if native.kind == "file" and native.content is not None
                else None
            ),
        )
        self.cache[key] = observation
        return observation


def capture_snapshot_facts(
    root: str | Path,
    *,
    cwd: str,
    resources: Sequence[WorkspaceResourceRequest],
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]] | None,
    platform: PlatformKind | None,
    checkpoint: Callable[[], None],
    patch_targets: bool = False,
) -> SnapshotCapture:
    """打开根与外部根，观察cwd、全部请求资源及其每一级父目录，返回尚未编码的事实。

    patch_targets只由补丁与回滚传True：工作区根用写目标策略（ADR 0172）。

    Raises:
        KernelError: `workspace_snapshot_limit`、`workspace_snapshot_duplicate`、
            `workspace_external_root_invalid`、`workspace_access_denied`、`workspace_cwd_invalid`，
            以及逐项观察的错误码；`checkpoint`抛出的异常原样传播。
    """
    checkpoint()
    selected = platform or _native_platform()
    cwd = normalize_workspace_path(cwd, selected)
    requested = _prepare_requests(resources, cwd, selected)
    if len(external_roots or {}) > 16:
        raise KernelError("workspace_snapshot_limit", "Workspace快照资源超过上限")
    with ExitStack() as stack:
        roots, contracts = _open_roots(
            Path(root), external_roots or {}, selected, stack, checkpoint, patch_targets
        )
        observer = _Observations(
            roots,
            selected,
            {item.location: item.access for item in contracts},
            checkpoint,
            requested,
        )
        cwd_fact = observer.observe(WorkspaceResourceRequest(path=cwd, access="read"))
        if cwd_fact.kind != "directory":
            raise KernelError("workspace_cwd_invalid", "Workspace cwd不是目录")
        observations = tuple(observer.observe(item) for item in requested)
        paths = parent_paths(requested, selected)
        parents = tuple(
            observer.observe(WorkspaceResourceRequest(location=location, path=path, access="read"))
            for location, path in paths
        )
        binding = _binding_scope(
            roots["workspace"].path, roots["workspace"].root_identity, selected
        )
        checkpoint()
        return SnapshotCapture(
            {
                **binding,
                "cwd": cwd,
                "external_roots": [item.model_dump(mode="json") for item in contracts],
            },
            observations,
            parents,
            requested,
        )


def _prepare_requests(
    resources: Sequence[WorkspaceResourceRequest],
    cwd: str,
    platform: PlatformKind,
) -> tuple[WorkspaceResourceRequest, ...]:
    """补入cwd、规范化路径、按平台语义拒绝重复，再按根、路径比较键与访问方式排序。"""
    requested = _snapshot_resource_requests(resources, cwd, platform)
    normalized = tuple(
        WorkspaceResourceRequest(
            location=item.location,
            path=normalize_workspace_path(item.path, platform),
            access=item.access,
        )
        for item in requested
    )
    keys = [
        (item.location, path_comparison_key(item.path, platform), item.access)
        for item in normalized
    ]
    if len(set(keys)) != len(keys):
        raise KernelError("workspace_snapshot_duplicate", "Workspace快照资源重复")
    return tuple(
        sorted(
            normalized,
            key=lambda item: (
                item.location,
                path_comparison_key(item.path, platform),
                item.access,
            ),
        )
    )


def _open_roots(
    root: Path,
    external_roots: Mapping[str, tuple[str | Path, tuple[ResourceAccess, ...]]],
    platform: PlatformKind,
    stack: ExitStack,
    checkpoint: Callable[[], None],
    patch_targets: bool,
) -> tuple[dict[str, _NativeRoot], tuple[ExternalRoot, ...]]:
    """打开Workspace根与各外部根，返回按名称索引的根句柄与外部根合同。

    每个打开的根都登记在`stack`上，由调用方退出时关闭。外部根的名称或访问方式不合规时按
    `workspace_external_root_invalid`失败。
    """
    workspace = _open_native(root, platform, patch_targets=patch_targets)
    stack.callback(workspace.close)
    roots: dict[str, _NativeRoot] = {"workspace": workspace}
    contracts: list[ExternalRoot] = []
    for location, (path, access) in sorted(external_roots.items()):
        checkpoint()
        if (
            location == "workspace"
            or not access
            or len(set(access)) != len(access)
            or any(item not in _ACCESS_ORDER for item in access)
            or tuple(sorted(access, key=_ACCESS_ORDER.__getitem__)) != access
        ):
            raise KernelError("workspace_external_root_invalid", "外部Workspace根配置无效")
        external = _open_native(Path(path), platform)
        stack.callback(external.close)
        roots[location] = external
        try:
            contracts.append(
                ExternalRoot(
                    location=location,
                    path_digest=_digest(_root_path_key(external.path, platform)),
                    identity=_digest(external.root_identity),
                    access=access,
                )
            )
        except ValidationError:
            raise KernelError(
                "workspace_external_root_invalid", "外部Workspace根配置无效"
            ) from None
    return roots, tuple(contracts)
