"""Workspace事务规划：把“这些路径应当变成这些内容”冻结为可审阅、可重放的事务计划。

规划只读工作区：规范化并检查目标路径，捕获目标与父目录的快照，读出每个现有文件的前像并与快照
核对，再算出后像。产出是不可变的计划加一组按摘要索引的Blob（前像与后像的正文）；保存、审批与
发布都在别处。

规划时拒绝：保护路径与凭据文件名，同批内互相冲突的路径，目录目标，超过大小上限的文件，
不产生任何变化的修改，以及带setuid、setgid或sticky位的现有文件。

带完整父目录历史的规划在`planner_v2.py`，它复用这里的路径检查与前后像计算。
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Literal
from uuid import UUID, uuid4

from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILE_BYTES,
    PROTECTED_COMPONENTS,
    WorkspaceFileVersion,
    WorkspaceMutation,
    WorkspaceTransactionPlan,
    workspace_transaction_plan_fingerprint,
)
from harnessix.delivery.file_modes import observed_permission_mode
from harnessix.delivery.path_case import reject_path_conflicts
from harnessix.delivery.preserved_mode_contracts import (
    WorkspaceFileVersionV2,
    WorkspaceMutationV2,
    WorkspaceTransactionPlanV3,
    needs_preserved_modes,
)
from harnessix.delivery.workspace_patch_errors import _no_change_error
from harnessix.domain.errors import KernelError
from harnessix.tools.contracts import ReadToolError
from harnessix.tools.workspace import _DENIED_NAMES, ReadOperation, Workspace
from harnessix.workspace.contracts import (
    PlatformKind,
    ResourceAccess,
    WorkspaceResourceObservation,
    WorkspaceResourceRequest,
)
from harnessix.workspace.native_observation_io import NativeReadOperation, UpstreamCheckpointError
from harnessix.workspace.paths import (
    has_windows_short_name,
    normalize_workspace_path,
    path_comparison_key,
)
from harnessix.workspace.snapshot import capture_workspace_snapshot, verify_workspace_snapshot


@dataclass(frozen=True, slots=True)
class DesiredWorkspaceFile:
    """目标文件；mode可以是现有文件的真实普通权限（edit保留、回滚恢复），新建由输入合同限定。"""

    content: bytes | None = field(repr=False)
    mode: int | None = None

    def __post_init__(self) -> None:
        if self.content is None:
            if self.mode is not None:
                raise ValueError("删除文件不能指定模式")
        elif type(self.content) is not bytes or not _permission_mode(self.mode):
            raise ValueError("目标文件必须是bytes且模式为普通权限位")


@dataclass(frozen=True, slots=True)
class PreparedWorkspaceTransaction:
    """规划的产出：不可变的事务计划，加上计划引用的全部Blob。

    Attributes:
        plan: 事务计划。
        blobs: 前像与后像的正文，按SHA-256索引，只读。交给Store保存之后，计划里的摘要才能
            解引用。
    """

    plan: WorkspaceTransactionPlan
    blobs: Mapping[str, bytes] = field(repr=False)


def prepare_workspace_transaction(
    root: str | Path,
    desired: Mapping[str, DesiredWorkspaceFile],
    *,
    request_id: str,
    transaction_id: UUID | None = None,
    now: datetime | None = None,
    platform: PlatformKind | None = None,
) -> PreparedWorkspaceTransaction:
    """规划一笔事务（原Snapshot代际）：只读工作区，返回计划与其Blob，不保存，不写任何文件。

    捕获全部目标（写）及其各级父目录（读）的快照，读出现有文件的前像并与快照核对，结束前再核对
    一次快照未变。涉及0644/0755以外的权限时生成保留权限代际的计划，否则是原代际。

    Args:
        root: Workspace根目录。
        desired: 目标状态，键是相对根的路径；内容为None表示删除该文件。
        request_id: 调用方的幂等键（1～128个字符），Store以它识别重复请求。
        transaction_id: 事务ID，缺省随机生成。
        now: 计划的创建时间，须带时区；缺省取当前UTC时间。
        platform: 路径语义所属的平台，缺省为本机平台。

    Raises:
        KernelError: `delivery_plan_invalid`参数无效；
            `delivery_path_denied`路径是根、重复或受保护，或目标是目录；
            `delivery_path_case_conflict`同批路径互相冲突，或与磁盘上的名称只差大小写；
            `delivery_metadata_unsupported`现有文件带特殊权限位，或在Windows上要求可执行权限；
            `delivery_source_changed`规划期间文件发生变化；
            `delivery_plan_limit`文件超过大小上限；`delivery_no_change`某一项不产生变化；
            `workspace_platform_unsupported`平台与宿主不符。
            快照捕获与核对自身的错误原样抛出。
    """
    selected_platform = platform or _native_platform()
    checked_now = now or datetime.now(UTC)
    if checked_now.tzinfo is None or not 1 <= len(request_id) <= 128 or not desired:
        raise KernelError("delivery_plan_invalid", "Workspace事务规划参数无效")
    normalized = _normalized_targets(desired, selected_platform)
    reject_path_conflicts(root, normalized, selected_platform)
    resources: dict[tuple[str, str], WorkspaceResourceRequest] = {}
    for path in normalized:
        resources[(path, "write")] = WorkspaceResourceRequest(path=path, access="write")
        parts = path.split("/")[:-1]
        for index in range(len(parts) + 1):
            parent = "/".join(parts[:index]) or "."
            resources[(parent, "read")] = WorkspaceResourceRequest(path=parent, access="read")
    snapshot = capture_workspace_snapshot(
        root,
        resources=tuple(resources[key] for key in sorted(resources)),
        platform=selected_platform,
        patch_targets=True,
    )
    observations = {
        (item.path, item.access): item
        for item in snapshot.resources
        if item.location == "workspace"
    }
    mutations, blobs = _prepare_mutations(Path(root), normalized, observations, selected_platform)
    verify_workspace_snapshot(snapshot, root, patch_targets=True)
    plan_type: type[WorkspaceTransactionPlan] = (
        WorkspaceTransactionPlanV3
        if type(mutations[0]) is WorkspaceMutationV2
        else WorkspaceTransactionPlan
    )
    candidate = plan_type.model_construct(
        _fields_set=None,
        transaction_id=transaction_id or uuid4(),
        request_id=request_id,
        source=snapshot,
        mutations=tuple(mutations),
        created_at=checked_now,
        fingerprint="0" * 64,
    )
    plan = plan_type(
        transaction_id=candidate.transaction_id,
        request_id=request_id,
        source=snapshot,
        mutations=tuple(mutations),
        created_at=checked_now,
        fingerprint=workspace_transaction_plan_fingerprint(candidate),
    )
    return PreparedWorkspaceTransaction(plan=plan, blobs=MappingProxyType(blobs))


def _prepare_mutations(
    root: Path,
    normalized: Mapping[str, DesiredWorkspaceFile],
    observations: Mapping[tuple[str, ResourceAccess], WorkspaceResourceObservation],
    selected_platform: PlatformKind,
    *,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[tuple[WorkspaceMutation, ...], dict[str, bytes]]:
    """各代计划复用原前后镜像、单文件上限与来源摘要核验，并保持原逐项fail-fast顺序。

    成员先按真实权限记录；只有涉及0644/0755以外的权限时整笔事务才使用保留权限代际，
    否则转换为原合同成员，字段与字节同第1版（ADR 0068第2版）。
    """
    mutations: list[WorkspaceMutationV2] = []
    blobs: dict[str, bytes] = {}
    for path, target in sorted(
        normalized.items(), key=lambda item: path_comparison_key(item[0], selected_platform)
    ):
        if checkpoint is not None:
            checkpoint()
        observed = observations[(path, "write")]
        before_body: bytes | None = None
        if observed.kind == "directory":
            raise KernelError("delivery_path_denied", "Workspace事务目标不能是目录")
        if observed.kind == "file":
            before_body, before_mode = _read_existing_file(
                root, path, selected_platform, checkpoint=checkpoint, patch_targets=True
            )
            before = _file_version(before_body, before_mode)
            if before.sha256 != observed.content_sha256 or before.size != observed.size:
                raise KernelError("delivery_source_changed", "Workspace事务来源读取期间变化")
            if before.sha256 is None:
                raise KernelError("delivery_source_changed", "Workspace事务来源摘要缺失")
            blobs[before.sha256] = before_body
        else:
            before = WorkspaceFileVersionV2(presence="absent", size=0)
        if target.content is None:
            after = WorkspaceFileVersionV2(presence="absent", size=0)
        else:
            after = _file_version(target.content, target.mode)
            if after.sha256 is None:
                raise KernelError("delivery_plan_invalid", "Workspace事务目标摘要缺失")
            blobs[after.sha256] = target.content
        if before == after:
            if (
                before.presence == "file"
                and before.sha256 is not None
                and before.mode is not None
                and before_body == target.content
            ):
                raise _no_change_error(path, before.sha256, before.mode)
            raise KernelError("delivery_no_change", "Workspace事务包含无变化文件")
        mutations.append(WorkspaceMutationV2(path=path, before=before, after=after))
    if needs_preserved_modes([v.mode for item in mutations for v in (item.before, item.after)]):
        return tuple(mutations), blobs
    return tuple(_original_mutation(item) for item in mutations), blobs


def _original_mutation(mutation: WorkspaceMutationV2) -> WorkspaceMutation:
    """权限都能用原合同表示时无损转换为第1版成员。"""
    return WorkspaceMutation(
        path=mutation.path,
        before=WorkspaceFileVersion.model_validate(mutation.before.model_dump()),
        after=WorkspaceFileVersion.model_validate(mutation.after.model_dump()),
    )


def _normalized_targets(
    desired: Mapping[str, DesiredWorkspaceFile], platform: PlatformKind
) -> dict[str, DesiredWorkspaceFile]:
    """冻结平台路径与目标模式，拒绝保护路径、折叠冲突和Windows伪可执行模式。"""

    normalized: dict[str, DesiredWorkspaceFile] = {}
    comparison: set[str] = set()
    for supplied, target in desired.items():
        if platform == "windows" and target.mode not in (None, 0o644):
            raise KernelError("delivery_metadata_unsupported", "Windows事务不模拟POSIX可执行模式")
        path = normalize_workspace_path(supplied, platform)
        key = path_comparison_key(path, platform)
        if path == "." or key in comparison or _protected(path, platform):
            raise KernelError("delivery_path_denied", "Workspace事务路径不允许写入")
        comparison.add(key)
        normalized[path] = target
    return normalized


def _permission_mode(mode: object) -> bool:
    return type(mode) is int and 0 <= mode <= 0o777


def _file_version(body: bytes, mode: int | None) -> WorkspaceFileVersionV2:
    """由正文与权限构造文件版本；正文超过单文件上限或权限不是普通权限位时拒绝。"""
    if (
        type(body) is not bytes
        or len(body) > MAX_TRANSACTION_FILE_BYTES
        or not _permission_mode(mode)
    ):
        raise KernelError("delivery_plan_limit", "Workspace事务文件镜像无效或超过上限")
    return WorkspaceFileVersionV2.model_validate(
        {
            "presence": "file",
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
            "mode": mode,
        }
    )


def _read_existing_file(
    root: Path,
    path: str,
    platform: PlatformKind,
    *,
    checkpoint: Callable[[], None] | None = None,
    patch_targets: bool = False,
) -> tuple[bytes, int]:
    """读取现有普通文件及其真实普通权限位；带setuid、setgid或sticky位的文件拒绝。

    patch_targets为True时按写目标策略打开：密钥与证书文件可以读出前镜像（ADR 0172）。
    补丁与回滚的规划都传True。
    """
    if platform == "posix" and os.name == "posix":
        try:
            with Workspace(
                root, path_max_bytes=4096, path_max_parts=128, patch_targets=patch_targets
            ) as workspace:
                operation = (
                    ReadOperation() if checkpoint is None else NativeReadOperation(checkpoint)
                )
                with workspace.open(path, operation, directory=False) as descriptor:
                    info = os.fstat(descriptor)
                    body = _read_all(
                        descriptor,
                        checkpoint=operation.checkpoint if checkpoint is not None else None,
                    )
                    return body, observed_permission_mode(info.st_mode)
        except UpstreamCheckpointError as error:
            raise error.error from None
        except OSError:
            raise KernelError("delivery_source_changed", "Workspace事务来源读取失败") from None
    if platform == "windows" and os.name == "nt":
        from harnessix.delivery.windows_filesystem import observe_windows_file
        from harnessix.workspace.windows import WindowsWorkspaceRoot

        # 写计划先验证原生文件元数据边界，不能把只读或带ADS的文件当作普通0644文件。
        if checkpoint is not None:
            checkpoint()
        version = observe_windows_file(root, path)
        native = WindowsWorkspaceRoot(root)
        try:
            observed = native.observe(path, access="write", checkpoint=checkpoint)
            if checkpoint is not None:
                checkpoint()
            if (
                observed.kind != "file"
                or observed.content is None
                or version.sha256 != hashlib.sha256(observed.content).hexdigest()
            ):
                raise KernelError("delivery_source_changed", "Windows事务来源不再是普通文件")
            return observed.content, 0o644
        finally:
            native.close()
    raise KernelError("workspace_platform_unsupported", "Workspace事务平台与宿主不一致")


def _target_kind(
    root: Path, path: str, platform: PlatformKind
) -> Literal["file", "directory", "missing"] | None:
    """补丁目标是普通文件、目录还是不存在；其他类型、被拒路径、观察失败或平台与宿主不一致时返回None。

    只有补丁规划调用，按写目标策略观察（ADR 0172）。
    """

    if platform == "posix" and os.name == "posix":
        try:
            with Workspace(
                root, path_max_bytes=4096, path_max_parts=128, patch_targets=True
            ) as workspace:
                try:
                    with workspace.open(path, ReadOperation(), directory=False):
                        return "file"
                except ReadToolError as error:
                    if error.code != "wrong_file_type":
                        return None
                with workspace.open(path, ReadOperation(), directory=True):
                    return "directory"
        except FileNotFoundError:
            return "missing"
        except (OSError, ReadToolError):
            return None
    if platform == "windows" and os.name == "nt":
        from harnessix.workspace.windows import WindowsWorkspaceRoot

        native = WindowsWorkspaceRoot(root)
        try:
            return native.observe(path, access="read", include_content=False).kind
        except KernelError as error:
            # 父目录不存在时目标同样不存在，与POSIX的FileNotFoundError一致。
            return "missing" if error.code == "workspace_parent_missing" else None
        except (OSError, ValueError):
            return None
        finally:
            native.close()
    return None


def _read_all(descriptor: int, *, checkpoint: Callable[[], None] | None = None) -> bytes:
    body = bytearray()
    while True:
        if checkpoint is not None:
            checkpoint()
        chunk = os.read(descriptor, min(65_536, MAX_TRANSACTION_FILE_BYTES + 1 - len(body)))
        if not chunk:
            return bytes(body)
        body.extend(chunk)
        if len(body) > MAX_TRANSACTION_FILE_BYTES:
            raise KernelError("delivery_plan_limit", "Workspace事务文件超过上限")


def _protected(path: str, platform: PlatformKind) -> bool:
    """补丁在两个平台上都不能写的路径：保护组件、凭据名称（.ssh、.aws、.gnupg、id_rsa等，与读取工具的
    敏感名称相同）与.env*；Windows上8.3短名称（GIT~1会落到.git，ADR 0170）也拒绝。

    POSIX的写目标策略同样拒绝凭据名称；Windows根不按文件名过滤，只靠这里（ADR 0172）。
    PROTECTED_COMPONENTS本身不改：计划合同的校验器在用，已保存的计划必须仍能加载。
    """
    return any(
        folded in PROTECTED_COMPONENTS or folded in _DENIED_NAMES or folded.startswith(".env")
        for folded in (component.casefold() for component in path.split("/"))
    ) or (platform == "windows" and has_windows_short_name(path))


def _native_platform() -> PlatformKind:
    if os.name == "posix":
        return "posix"
    if os.name == "nt":
        return "windows"
    raise KernelError("workspace_platform_unsupported", "Workspace事务平台不受支持")
