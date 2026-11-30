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
    _build_snapshot_requests,
    _digest,
    _native_platform,
    _NativeRoot,
    _open_native,
    _root_path_key,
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
    """重新读取Workspace根作用域（平台、根路径摘要、根身份摘要与Workspace标识），
    不读取与根身份无关的目录成员。

    流程：
    1. 非POSIX平台（或宿主不是POSIX）时走完整的事实捕获（cwd为`.`、没有资源），取其根作用域；
       这条路径会观察根目录本身（含成员枚举）；
    2. POSIX上只经no-follow描述符链打开根目录，取设备号与inode计算作用域；不枚举目录，
       也不缓存身份；退出时`Workspace.open`复核根路径仍指向同一对象。

    Args:
        root: Workspace根目录。
        platform: 路径语义所属的平台。
        checkpoint: 检查点；它抛出的异常原样传出。

    Returns:
        根作用域字典，键为`platform`、`workspace_id`、`root_path_digest`、`root_identity`（非POSIX
        路径另含`cwd`与`external_roots`）。

    Raises:
        KernelError: `workspace_binding_invalid`（根绑定失败）、`workspace_observation_failed`，
            以及`workspace_`加读取层错误码。
        BaseException: `checkpoint`抛出的异常，原样传出。
    """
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
    """计算根作用域的四项事实：平台、根路径摘要、根身份摘要，以及由这三者导出的Workspace标识。

    Args:
        path: 根目录的绝对路径。
        root_identity: 根目录对象身份（POSIX是设备号与inode）。
        platform: 路径语义所属的平台。

    Returns:
        含`platform`、`workspace_id`、`root_path_digest`、`root_identity`四个键的字典。
    """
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
    """一次捕获内的观察器：同一根、路径比较键与访问方式的请求只观察一次，并累计内容字节数。

    只有访问方式也相同才复用：不同访问方式的观察（例如`execute`检查可执行位）不能互相替代，
    否则会把一种权限事实当成另一种。由`capture_snapshot_facts`在打开根之后创建，捕获结束即丢弃。

    Attributes:
        roots: 根名称到已打开原生根的映射。
        platform: 路径语义所属的平台。
        grants: 外部根名称到授予的访问方式。
        checkpoint: 检查点，每次观察前后各调用一次，并传给原生观察。
        requests: 本次捕获的全部请求，父目录缺失时据此判定资源是否可新建。
        cache: 已观察的结果，键是（根名称，路径比较键，访问方式）。
        total_bytes: 已观察内容的累计字节数，不超过`MAX_SNAPSHOT_TOTAL_BYTES`。
    """

    def __init__(
        self,
        roots: Mapping[str, _NativeRoot],
        platform: PlatformKind,
        grants: Mapping[str, tuple[ResourceAccess, ...]],
        checkpoint: Callable[[], None],
        requests: Sequence[WorkspaceResourceRequest],
    ) -> None:
        """保存观察所需的根、授权与检查点，缓存与字节计数从空开始。

        Args:
            roots: 根名称到已打开原生根的映射。
            platform: 路径语义所属的平台。
            grants: 外部根名称到授予的访问方式。
            checkpoint: 检查点。
            requests: 本次捕获的全部请求。
        """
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

        Args:
            request: 资源请求；路径已规范化。

        Returns:
            观察记录：`identity`是计划绑定身份的摘要，`size`见`bound_size`，
            只有读到正文的文件有`content_sha256`。

        Raises:
            KernelError: `workspace_external_root_invalid`（未知的根）、
                `workspace_access_denied`（外部根没有授予该访问方式）、
                `workspace_snapshot_limit`，以及原生观察的错误码。
        """
        self.checkpoint()
        # 缓存键：同根、同比较键、同访问方式才复用。
        key = (request.location, path_comparison_key(request.path, self.platform), request.access)
        if key in self.cache:
            existing = self.cache[key]
            return WorkspaceResourceObservation(**{**existing.model_dump(), "path": request.path})
        # 确认根存在且授予了所需访问方式。
        root = self.roots.get(request.location)
        if root is None:
            raise KernelError("workspace_external_root_invalid", "资源引用未知外部根")
        if request.location != "workspace" and request.access not in self.grants[request.location]:
            raise KernelError("workspace_access_denied", "外部根未授予所需访问模式")
        # 原生观察；父目录缺失而资源可新建时改为缺失观察。
        try:
            native = root.observe(request.path, access=request.access, checkpoint=self.checkpoint)
        except KernelError as error:
            native = observe_creatable_resource(
                root, request, error, self.requests, self.platform, checkpoint=self.checkpoint
            )
        self.checkpoint()
        # 累计内容字节数，超过总量上限即失败。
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

    流程：
    1. 规范化cwd，补入cwd读取项、去重并排序请求；外部根至多 16 个；
    2. 打开Workspace根与外部根（`ExitStack`保证退出时全部关闭）；
    3. 观察cwd，它必须是目录；
    4. 逐项观察请求的资源；
    5. 派生全部请求的严格祖先，逐个按read观察（与显式read资源共用缓存）；
    6. 计算根作用域并返回事实。

    Args:
        root: Workspace根目录。
        cwd: 相对根的工作目录。
        resources: 计划要绑定的资源。
        external_roots: 外部根，名称到（根路径，授予的访问方式）；`None`表示没有。
        platform: 路径语义所属的平台；`None`表示取当前宿主的平台。
        checkpoint: 检查点，贯穿整个捕获。
        patch_targets: 只由补丁与回滚传真，见上文。

    Returns:
        捕获的事实。

    Raises:
        KernelError: `workspace_snapshot_limit`、`workspace_snapshot_duplicate`、
            `workspace_external_root_invalid`、`workspace_access_denied`、
            `workspace_cwd_invalid`，以及逐项观察的错误码；`checkpoint`抛出的异常原样传播。
    """
    checkpoint()
    # 第1步：规范化cwd与请求。
    selected = platform or _native_platform()
    cwd = normalize_workspace_path(cwd, selected)
    requested = _prepare_requests(resources, cwd, selected)
    if len(external_roots or {}) > 16:
        raise KernelError("workspace_snapshot_limit", "Workspace快照资源超过上限")
    # 第2步：打开根，退出时全部关闭。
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
        # 第3步：cwd必须是目录。
        cwd_fact = observer.observe(WorkspaceResourceRequest(path=cwd, access="read"))
        if cwd_fact.kind != "directory":
            raise KernelError("workspace_cwd_invalid", "Workspace cwd不是目录")
        # 第4、5步：先观察显式资源，再按read观察全部严格祖先。
        observations = tuple(observer.observe(item) for item in requested)
        paths = parent_paths(requested, selected)
        parents = tuple(
            observer.observe(WorkspaceResourceRequest(location=location, path=path, access="read"))
            for location, path in paths
        )
        # 第6步：根作用域。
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
    """补入cwd、规范化路径、按平台语义拒绝重复，再按根、路径比较键与访问方式排序。

    Args:
        resources: 调用方给出的资源请求。
        cwd: 已规范化的工作目录。
        platform: 路径语义所属的平台。

    Returns:
        规范化并排序后的请求。

    Raises:
        KernelError: `workspace_snapshot_limit`（补入cwd后超过 256 项）、`workspace_path_denied`
            （路径不规范）、`workspace_snapshot_duplicate`（按平台语义重复）。
    """
    requested = _build_snapshot_requests(resources, cwd, platform)
    normalized = tuple(
        WorkspaceResourceRequest(
            location=item.location,
            path=normalize_workspace_path(item.path, platform),
            access=item.access,
        )
        for item in requested
    )
    # 按平台比较键查重：Windows上大小写不同的同一路径算重复。
    keys = [
        (item.location, path_comparison_key(item.path, platform), item.access)
        for item in normalized
    ]
    if len(set(keys)) != len(keys):
        raise KernelError("workspace_snapshot_duplicate", "Workspace快照资源重复")
    # 按根、比较键与访问方式排序，与快照合同要求的顺序一致。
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

    Args:
        root: Workspace根目录。
        external_roots: 外部根配置。
        platform: 路径语义所属的平台。
        stack: 登记关闭回调的`ExitStack`。
        checkpoint: 每个外部根之前调用的检查点。
        patch_targets: 为真时Workspace根改用补丁写目标策略；外部根不受影响。

    Returns:
        （根名称到原生根的映射，按名称排序的外部根合同）。

    Raises:
        KernelError: `workspace_external_root_invalid`，以及打开根失败的错误码。
    """
    # Workspace根最先打开并登记关闭。
    workspace = _open_native(root, platform, patch_targets=patch_targets)
    stack.callback(workspace.close)
    roots: dict[str, _NativeRoot] = {"workspace": workspace}
    contracts: list[ExternalRoot] = []
    for location, (path, access) in sorted(external_roots.items()):
        checkpoint()
        # 外部根配置规则与第1代相同（见`snapshot._require_valid_external_root`）。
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
        # 名称不符合合同格式时合同构造失败，同样按配置无效报告。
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
