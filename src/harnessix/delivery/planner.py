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
from typing import Literal, NoReturn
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
    WorkspaceSnapshot,
)
from harnessix.workspace.native_observation_io import NativeReadOperation, UpstreamCheckpointError
from harnessix.workspace.paths import (
    has_windows_short_name,
    normalize_workspace_path,
    path_comparison_key,
)
from harnessix.workspace.snapshot import capture_workspace_snapshot, verify_workspace_snapshot

# 打开Workspace路径时允许的最大UTF-8字节数；与计划合同`path`字段的长度上限（4096）相同。
_PATH_MAX_BYTES = 4096
# 打开Workspace路径时允许的最大路径段数；与快照捕获（`workspace/snapshot.py`）使用的取值相同。
_PATH_MAX_PARTS = 128
# 读取现有文件时每次`os.read`最多读取的字节数（64 KiB）。
_READ_CHUNK_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class DesiredWorkspaceFile:
    """目标文件；mode可以是现有文件的真实普通权限（edit保留、回滚恢复），新建由输入合同限定。

    由补丁规划（`trusted_action._desired_file`）、回滚规划与宿主API构造，作为规划器的输入；不可变。
    """

    # 目标的完整正文；`None`表示删除该文件。不出现在`repr`里，避免正文进入日志。
    content: bytes | None = field(repr=False)
    # 目标权限位（0～0o777）；删除时必须为`None`，有正文时必填。
    mode: int | None = None

    def __post_init__(self) -> None:
        """校验正文与权限的组合。

        Raises:
            ValueError: 删除却给了权限；或有正文但正文不是`bytes`、权限不在0～0o777。
        """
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

    流程：
    1. 校验参数：时间带时区、`request_id`为1～128个字符、目标非空。
    2. 规范化路径并拒绝根、重复与保护路径（`_normalized_targets`）。
    3. 整批拒绝互相冲突的路径（`reject_path_conflicts`）。
    4. 捕获目标（写）与各级父目录（读）的快照。
    5. 逐个目标读出前像、算出后像（`_prepare_mutations`），第一个失败即停止。
    6. 再核对一次快照未变，防止规划期间来源漂移。
    7. 组装计划并计算指纹（`_build_plan`）。
    任何一步失败都只抛错：没有写入任何文件，也没有保存任何东西。

    Args:
        root: Workspace根目录。
        desired: 目标状态，键是相对根的路径；内容为None表示删除该文件。
        request_id: 调用方的幂等键（1～128个字符），Store以它识别重复请求。
        transaction_id: 事务ID，缺省随机生成。
        now: 计划的创建时间，须带时区；缺省取当前UTC时间。
        platform: 路径语义所属的平台，缺省为本机平台。

    Returns:
        计划与它引用的全部Blob（只读映射）；都只在内存里，交给Store保存之后才可恢复。

    Raises:
        KernelError: `delivery_plan_invalid`参数无效；
            `delivery_path_denied`路径是根、重复或受保护，或目标是目录；
            `delivery_path_case_conflict`同批路径互相冲突，或与磁盘上的名称只差大小写；
            `delivery_metadata_unsupported`现有文件带特殊权限位，或在Windows上要求可执行权限；
            `delivery_source_changed`规划期间文件发生变化；
            `delivery_plan_limit`文件超过大小上限；`delivery_no_change`某一项不产生变化；
            `workspace_platform_unsupported`平台与宿主不符。
            快照捕获与核对自身的错误原样抛出。
        ReadToolError: 读取现有文件时路径被拒绝或类型不符（`path_denied`、`wrong_file_type`）。
    """
    # 第1步：参数。
    selected_platform = platform or _native_platform()
    checked_now = now or datetime.now(UTC)
    if checked_now.tzinfo is None or not 1 <= len(request_id) <= 128 or not desired:
        raise KernelError("delivery_plan_invalid", "Workspace事务规划参数无效")
    # 第2–3步：路径。
    normalized = _normalized_targets(desired, selected_platform)
    reject_path_conflicts(root, normalized, selected_platform)
    # 第4步：快照。
    snapshot = capture_workspace_snapshot(
        root,
        resources=_snapshot_requests(normalized),
        platform=selected_platform,
        patch_targets=True,
    )
    observations = {
        (item.path, item.access): item
        for item in snapshot.resources
        if item.location == "workspace"
    }
    # 第5步：前像与后像。
    mutations, blobs = _prepare_mutations(Path(root), normalized, observations, selected_platform)
    # 第6步：规划结束前快照必须仍然成立。
    verify_workspace_snapshot(snapshot, root, patch_targets=True)
    # 第7步：计划与指纹。
    plan = _build_plan(
        transaction_id or uuid4(), request_id, snapshot, mutations, created_at=checked_now
    )
    return PreparedWorkspaceTransaction(plan=plan, blobs=MappingProxyType(blobs))


def _snapshot_requests(
    normalized: Mapping[str, DesiredWorkspaceFile],
) -> tuple[WorkspaceResourceRequest, ...]:
    """列出规划要捕获的快照资源：每个目标路径（写），以及它的每一级父目录直到根（读）。

    同一路径与访问方式只列一次；结果按(路径, 访问方式)排序，快照因此与目标的给出顺序无关。
    例如目标`a/b/c.txt`产生`a/b/c.txt`（写）与`.`、`a`、`a/b`（读）。

    Args:
        normalized: 以规范路径为键的目标。

    Returns:
        去重并排序后的快照资源请求。
    """
    resources: dict[tuple[str, str], WorkspaceResourceRequest] = {}
    for path in normalized:
        resources[(path, "write")] = WorkspaceResourceRequest(path=path, access="write")
        parts = path.split("/")[:-1]
        for index in range(len(parts) + 1):
            parent = "/".join(parts[:index]) or "."
            resources[(parent, "read")] = WorkspaceResourceRequest(path=parent, access="read")
    return tuple(resources[key] for key in sorted(resources))


def _build_plan(
    transaction_id: UUID,
    request_id: str,
    snapshot: WorkspaceSnapshot,
    mutations: tuple[WorkspaceMutation, ...],
    *,
    created_at: datetime,
) -> WorkspaceTransactionPlan:
    """组装事务计划并写入指纹；成员是保留权限代际时生成保留权限代际的计划。

    指纹覆盖除`fingerprint`外的全部字段：先用占位指纹构造一份不经校验的候选计划算出指纹，
    再构造经过完整校验的正式计划。

    Args:
        transaction_id: 事务ID。
        request_id: 幂等请求ID。
        snapshot: 规划时捕获的来源快照。
        mutations: 按比较键排序的成员，至少一个；全部是同一代际。
        created_at: 计划创建时间，带时区。

    Returns:
        完整校验过的计划；成员是`WorkspaceMutationV2`时是`WorkspaceTransactionPlanV3`。

    Raises:
        pydantic.ValidationError: 计划不合合同（路径、顺序、容量或指纹）。
    """
    plan_type: type[WorkspaceTransactionPlan] = (
        WorkspaceTransactionPlanV3
        if type(mutations[0]) is WorkspaceMutationV2
        else WorkspaceTransactionPlan
    )
    candidate = plan_type.model_construct(
        _fields_set=None,
        transaction_id=transaction_id,
        request_id=request_id,
        source=snapshot,
        mutations=tuple(mutations),
        created_at=created_at,
        fingerprint="0" * 64,
    )
    return plan_type(
        transaction_id=candidate.transaction_id,
        request_id=request_id,
        source=snapshot,
        mutations=tuple(mutations),
        created_at=created_at,
        fingerprint=workspace_transaction_plan_fingerprint(candidate),
    )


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

    逐个目标（按平台比较键排序）：先调用检查点；目标在快照里是目录则拒绝；读出前像
    （`_before_image`）；算出后像（`_after_image`）；前后像相同则拒绝（`_raise_no_change`）。
    第一个被拒绝的目标即停止，后续目标不读取。

    Args:
        root: Workspace根目录。
        normalized: 以规范路径为键的目标。
        observations: 快照里Workspace资源的观察，键是`(路径, 访问方式)`。
        selected_platform: 路径语义所属的平台。
        checkpoint: 每个目标之前与读文件期间调用的检查点；`None`表示不检查。

    Returns:
        `(成员, Blob)`：成员按比较键排序，代际统一；Blob以SHA-256为键，含全部前像与后像正文。

    Raises:
        KernelError: `delivery_path_denied`目标是目录；`delivery_no_change`某项没有变化
            （现有文件正文相同时是`WorkspacePatchNoChangeError`）；其余见`_before_image`与
            `_after_image`。
    """
    mutations: list[WorkspaceMutationV2] = []
    # 本次规划产生的全部Blob：前像与后像正文，按摘要去重。
    blobs: dict[str, bytes] = {}
    for path, target in sorted(
        normalized.items(), key=lambda item: path_comparison_key(item[0], selected_platform)
    ):
        if checkpoint is not None:
            checkpoint()
        observed = observations[(path, "write")]
        if observed.kind == "directory":
            raise KernelError("delivery_path_denied", "Workspace事务目标不能是目录")
        before, before_body = _before_image(
            root, path, observed, selected_platform, blobs, checkpoint=checkpoint
        )
        after = _after_image(target, blobs)
        if before == after:
            _raise_no_change(path, before, before_body, target)
        mutations.append(WorkspaceMutationV2(path=path, before=before, after=after))
    if needs_preserved_modes([v.mode for item in mutations for v in (item.before, item.after)]):
        return tuple(mutations), blobs
    return tuple(_original_mutation(item) for item in mutations), blobs


def _before_image(
    root: Path,
    path: str,
    observed: WorkspaceResourceObservation,
    platform: PlatformKind,
    blobs: dict[str, bytes],
    *,
    checkpoint: Callable[[], None] | None,
) -> tuple[WorkspaceFileVersionV2, bytes | None]:
    """给出一个目标的前像及其正文；现有文件的正文登记进`blobs`。

    快照里不存在的目标，前像是“不存在”，正文为None。现有文件经`_read_existing_file`读出正文与
    真实权限，必须与快照记录的摘要和大小一致。

    Args:
        root: Workspace根目录。
        path: 规范路径。
        observed: 快照对该目标（写访问）的观察。
        platform: 路径语义所属的平台。
        blobs: 本次规划的Blob登记表，现有文件的正文登记进来。
        checkpoint: 读文件期间调用的检查点；`None`表示不检查。

    Returns:
        `(前像, 前像正文)`；目标不存在时正文为`None`。

    Raises:
        KernelError: `delivery_source_changed`，读出的内容与快照不一致，或摘要缺失；
            其余见`_read_existing_file`与`_file_version`。
    """
    if observed.kind != "file":
        return WorkspaceFileVersionV2(presence="absent", size=0), None
    body, mode = _read_existing_file(
        root, path, platform, checkpoint=checkpoint, patch_targets=True
    )
    before = _file_version(body, mode)
    if before.sha256 != observed.content_sha256 or before.size != observed.size:
        raise KernelError("delivery_source_changed", "Workspace事务来源读取期间变化")
    if before.sha256 is None:
        raise KernelError("delivery_source_changed", "Workspace事务来源摘要缺失")
    blobs[before.sha256] = body
    return before, body


def _after_image(target: DesiredWorkspaceFile, blobs: dict[str, bytes]) -> WorkspaceFileVersionV2:
    """给出一个目标的后像；要写入的正文登记进`blobs`。内容为None（删除）时后像是“不存在”。

    Args:
        target: 目标内容与权限。
        blobs: 本次规划的Blob登记表。

    Returns:
        后像文件版本。

    Raises:
        KernelError: `delivery_plan_invalid`，后像缺少摘要；其余见`_file_version`。
    """
    if target.content is None:
        return WorkspaceFileVersionV2(presence="absent", size=0)
    after = _file_version(target.content, target.mode)
    if after.sha256 is None:
        raise KernelError("delivery_plan_invalid", "Workspace事务目标摘要缺失")
    blobs[after.sha256] = target.content
    return after


def _raise_no_change(
    path: str,
    before: WorkspaceFileVersionV2,
    before_body: bytes | None,
    target: DesiredWorkspaceFile,
) -> NoReturn:
    """前像等于后像时拒绝这一项：现有文件的内容不变时抛出带文件摘要与权限的无变化拒绝。

    Args:
        path: 规范路径。
        before: 前像（等于后像）。
        before_body: 前像正文；目标不存在时为`None`。
        target: 目标内容与权限。

    Raises:
        WorkspacePatchNoChangeError: 现有文件的正文与目标正文相同（由`_no_change_error`构造，
            错误码`delivery_no_change`，带文件的路径、摘要与权限）。
        KernelError: `delivery_no_change`，其余无变化的情况。
    """
    if (
        before.presence == "file"
        and before.sha256 is not None
        and before.mode is not None
        and before_body == target.content
    ):
        raise _no_change_error(path, before.sha256, before.mode)
    raise KernelError("delivery_no_change", "Workspace事务包含无变化文件")


def _original_mutation(mutation: WorkspaceMutationV2) -> WorkspaceMutation:
    """权限都能用原合同表示时无损转换为第1版成员。

    Args:
        mutation: 保留权限代际的成员，前后像的权限只能是0644、0755或`None`。

    Returns:
        字段相同的原代际成员。

    Raises:
        pydantic.ValidationError: 权限不是0644或0755（调用方已排除这种情况）。
    """
    return WorkspaceMutation(
        path=mutation.path,
        before=WorkspaceFileVersion.model_validate(mutation.before.model_dump()),
        after=WorkspaceFileVersion.model_validate(mutation.after.model_dump()),
    )


def _normalized_targets(
    desired: Mapping[str, DesiredWorkspaceFile], platform: PlatformKind
) -> dict[str, DesiredWorkspaceFile]:
    """冻结平台路径与目标模式，拒绝保护路径、折叠冲突和Windows伪可执行模式。

    Args:
        desired: 调用方给出的目标，键是相对路径。
        platform: 路径语义所属的平台。

    Returns:
        以规范路径为键的目标，保持输入顺序。

    Raises:
        KernelError: `delivery_metadata_unsupported`Windows上权限不是0644；`delivery_path_denied`
            路径是根、与另一项的比较键相同或命中保护路径；路径语法错误见`normalize_workspace_path`。
    """

    normalized: dict[str, DesiredWorkspaceFile] = {}
    # 已出现过的平台比较键，用于发现同批重复的路径（Windows不区分大小写）。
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
    """判断是否是普通权限位：`int`（不含`bool`等子类）且在0～0o777之间。

    Args:
        mode: 待检查的值。

    Returns:
        是普通权限位时为`True`。
    """
    return type(mode) is int and 0 <= mode <= 0o777


def _file_version(body: bytes, mode: int | None) -> WorkspaceFileVersionV2:
    """由正文与权限构造文件版本；正文超过单文件上限或权限不是普通权限位时拒绝。

    Args:
        body: 完整正文，不超过`MAX_TRANSACTION_FILE_BYTES`（8 MiB）。
        mode: 权限位（0～0o777）。

    Returns:
        保留权限代际的普通文件版本。

    Raises:
        KernelError: `delivery_plan_limit`，正文类型不对、超过上限或权限不合法。
    """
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

    Args:
        root: Workspace根目录。
        path: 规范路径。
        platform: 路径语义所属的平台，必须与宿主一致。
        checkpoint: 读取期间调用的检查点；`None`表示不检查。
        patch_targets: 是否按写目标策略打开（只影响POSIX）。

    Returns:
        `(完整正文, 权限位)`；Windows上权限固定为0o644。

    Raises:
        KernelError: `workspace_platform_unsupported`平台与宿主不一致；其余见两个平台的实现。
    """
    if platform == "posix" and os.name == "posix":
        return _read_existing_posix_file(
            root, path, checkpoint=checkpoint, patch_targets=patch_targets
        )
    if platform == "windows" and os.name == "nt":
        return _read_existing_windows_file(root, path, checkpoint=checkpoint)
    raise KernelError("workspace_platform_unsupported", "Workspace事务平台与宿主不一致")


def _read_existing_posix_file(
    root: Path,
    path: str,
    *,
    checkpoint: Callable[[], None] | None,
    patch_targets: bool,
) -> tuple[bytes, int]:
    """在POSIX上经`Workspace`无链接跟随地打开文件，读出正文与真实普通权限位。

    Args:
        root: Workspace根目录。
        path: 规范路径。
        checkpoint: 读取期间调用的检查点；给出时包装为`NativeReadOperation`，每块读取前检查。
        patch_targets: 是否按写目标策略打开。

    Returns:
        `(完整正文, 权限位)`。

    Raises:
        KernelError: `delivery_source_changed`，打开或读取时出现`OSError`；
            `delivery_plan_limit`，文件超过单文件上限；`delivery_metadata_unsupported`，
            文件带setuid、setgid或sticky位。检查点抛出的异常原样传出。
        ReadToolError: 路径被拒绝、是符号链接或硬链接、不是普通文件（由`Workspace.open`抛出）。
    """
    try:
        with Workspace(
            root,
            path_max_bytes=_PATH_MAX_BYTES,
            path_max_parts=_PATH_MAX_PARTS,
            patch_targets=patch_targets,
        ) as workspace:
            operation = ReadOperation() if checkpoint is None else NativeReadOperation(checkpoint)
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


def _read_existing_windows_file(
    root: Path, path: str, *, checkpoint: Callable[[], None] | None
) -> tuple[bytes, int]:
    """在Windows上读出文件正文；权限固定记为0644（Windows没有POSIX权限位）。

    先用`observe_windows_file`检查原生元数据边界，再经`WindowsWorkspaceRoot`读出正文，两次
    观察的摘要必须相同。

    Args:
        root: Workspace根目录。
        path: 规范路径。
        checkpoint: 读取前后调用的检查点；`None`表示不检查。

    Returns:
        `(完整正文, 0o644)`。

    Raises:
        KernelError: `delivery_source_changed`，对象已不是普通文件、没有正文，或两次观察的摘要不同；
            其余见`observe_windows_file`与`WindowsWorkspaceRoot.observe`。
    """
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


def _target_kind(
    root: Path, path: str, platform: PlatformKind
) -> Literal["file", "directory", "missing"] | None:
    """补丁目标是普通文件、目录还是不存在；其他类型、被拒路径、观察失败或平台与宿主不一致时返回None。

    只有补丁规划调用，按写目标策略观察（ADR 0172）。

    Args:
        root: Workspace根目录。
        path: 规范路径。
        platform: 路径语义所属的平台。

    Returns:
        `file`、`directory`、`missing`，或无法判定时的`None`（由严格规划器按原错误码处理）。
    """

    if platform == "posix" and os.name == "posix":
        return _posix_target_kind(root, path)
    if platform == "windows" and os.name == "nt":
        return _windows_target_kind(root, path)
    return None


# 补丁目标的种类：普通文件、目录、不存在；None表示无法判定（其他类型、被拒路径或观察失败）。
type _TargetKind = Literal["file", "directory", "missing"] | None


def _posix_target_kind(root: Path, path: str) -> _TargetKind:
    """在POSIX上先按文件打开目标，类型不是文件时再按目录打开，判断目标的种类。

    `FileNotFoundError`（目标或父目录不存在）判为`missing`；其余`OSError`、被拒路径与
    `wrong_file_type`以外的读取错误判为None。

    Args:
        root: Workspace根目录。
        path: 规范路径。

    Returns:
        目标种类，或无法判定时的`None`。
    """
    try:
        with Workspace(
            root,
            path_max_bytes=_PATH_MAX_BYTES,
            path_max_parts=_PATH_MAX_PARTS,
            patch_targets=True,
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


def _windows_target_kind(root: Path, path: str) -> _TargetKind:
    """在Windows上经`WindowsWorkspaceRoot`观察目标（不读正文），判断目标的种类。

    父目录不存在（`workspace_parent_missing`）判为`missing`；其余观察错误判为None。

    Args:
        root: Workspace根目录。
        path: 规范路径。

    Returns:
        观察到的种类（`file`、`directory`、`missing`），或无法判定时的`None`。
    """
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


def _read_all(descriptor: int, *, checkpoint: Callable[[], None] | None = None) -> bytes:
    """读到文件末尾，超过`MAX_TRANSACTION_FILE_BYTES`（8 MiB）时拒绝。

    Args:
        descriptor: 已打开的普通文件描述符。
        checkpoint: 每块读取前调用的检查点；`None`表示不检查。

    Returns:
        完整正文。

    Raises:
        KernelError: `delivery_plan_limit`，文件超过 8 MiB。
        OSError: 读取失败，由调用方转换。
    """
    body = bytearray()
    while True:
        if checkpoint is not None:
            checkpoint()
        # 最多比上限多读1字节：读到这1字节就说明文件超过上限，不必读完整个文件。
        chunk = os.read(
            descriptor, min(_READ_CHUNK_BYTES, MAX_TRANSACTION_FILE_BYTES + 1 - len(body))
        )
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

    这一检查防止补丁改写版本库元数据（`.git`）、Agent自身的状态与规则（`.harnessix`、
    `.codex`、`.agents`）、Git的属性与子模块配置以及凭据文件。比较前对每一段做`casefold`，
    所以`.GIT`同样被拒绝。

    Args:
        path: 规范路径（正斜杠分隔）。
        platform: 路径语义所属的平台；只有`windows`才检查8.3短名称。

    Returns:
        路径命中任一保护规则时为`True`。
    """
    return any(
        folded in PROTECTED_COMPONENTS or folded in _DENIED_NAMES or folded.startswith(".env")
        for folded in (component.casefold() for component in path.split("/"))
    ) or (platform == "windows" and has_windows_short_name(path))


def _native_platform() -> PlatformKind:
    """返回宿主的平台种类。

    Returns:
        `os.name`为`posix`时是`posix`，为`nt`时是`windows`。

    Raises:
        KernelError: `workspace_platform_unsupported`，其他系统。
    """
    if os.name == "posix":
        return "posix"
    if os.name == "nt":
        return "windows"
    raise KernelError("workspace_platform_unsupported", "Workspace事务平台不受支持")
