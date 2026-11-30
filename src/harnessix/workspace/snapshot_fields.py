"""两代快照共用原资源事实校验；不参与摘要、代际分派或宿主 IO。"""

from __future__ import annotations

from typing import Protocol

from harnessix.domain.errors import KernelError
from harnessix.workspace.contracts import ExternalRoot, PlatformKind, WorkspaceResourceObservation
from harnessix.workspace.paths import normalize_workspace_path, path_comparison_key


class SnapshotResourceFields(Protocol):
    """两代快照合同（`WorkspaceSnapshot`与`WorkspaceSnapshotV2`）里参与资源校验的公共字段。

    两代合同的校验器都把自身交给`validate_snapshot_resources`，本协议只声明它读取的字段。

    Attributes:
        platform: 路径语义所属的平台，决定路径规范化与比较键。
        cwd: 快照声明的工作目录（相对Workspace根）。
        external_roots: 登记的外部根。
        resources: 资源观察。
    """

    platform: PlatformKind
    cwd: str
    external_roots: tuple[ExternalRoot, ...]
    resources: tuple[WorkspaceResourceObservation, ...]


def validate_snapshot_resources(snapshot: SnapshotResourceFields) -> None:
    """校验两代快照共用的资源事实：根排序、规范路径、平台去重、授权与 cwd 绑定。

    按下列顺序校验，第一项不成立即抛出`ValueError`（由调用方的pydantic校验器转成校验错误）：

    1. 外部根按名称升序且不重复，资源的`(location, path, access)`不重复。
    2. cwd与资源路径都是规范形式，且按平台比较键不重复（见`_validate_paths`）。
    3. 资源按根、路径比较键与访问方式排序。
    4. 资源只引用已登记的根，且访问方式在该根的授权之内（见`_validate_access`）。
    5. 恰好有一项cwd的read资源，且观察到的种类是目录。

    Args:
        snapshot: 待校验的快照合同（字段已通过类型校验）。

    Raises:
        ValueError: 任一项不成立。
    """
    roots = [root.location for root in snapshot.external_roots]
    _validate_unique_entries(snapshot, roots)
    _validate_paths(snapshot)
    _validate_resource_order(snapshot)
    _validate_access(snapshot, roots)
    _validate_cwd_binding(snapshot)


def _validate_unique_entries(snapshot: SnapshotResourceFields, roots: list[str]) -> None:
    """要求外部根名称升序排列且不重复，资源的`(location, path, access)`三元组不重复。

    Args:
        snapshot: 待校验的快照。
        roots: 外部根名称，按合同中的顺序。

    Raises:
        ValueError: 根无序或重复，或资源重复。
    """
    resources = [(item.location, item.path, item.access) for item in snapshot.resources]
    if (
        roots != sorted(roots)
        or len(set(roots)) != len(roots)
        or len(set(resources)) != len(resources)
    ):
        raise ValueError("Workspace Snapshot包含重复根或资源")


def _validate_resource_order(snapshot: SnapshotResourceFields) -> None:
    """要求资源按根、路径比较键与访问方式升序排列；Windows上的比较键不分大小写。

    规范顺序保证同一组资源只有一种编码，`revision`摘要因此确定。

    Args:
        snapshot: 待校验的快照。

    Raises:
        ValueError: 资源顺序不规范。
    """
    expected_order = sorted(
        snapshot.resources,
        key=lambda item: (
            item.location,
            path_comparison_key(item.path, snapshot.platform),
            item.access,
        ),
    )
    if list(snapshot.resources) != expected_order:
        raise ValueError("Workspace资源顺序不规范")


def _validate_cwd_binding(snapshot: SnapshotResourceFields) -> None:
    """要求快照恰好有一项cwd的read资源，且这项资源观察到的种类是目录。

    Args:
        snapshot: 待校验的快照。

    Raises:
        ValueError: 没有、或有多于一项cwd的read资源，或它不是目录。
    """
    cwd_observations = [
        item
        for item in snapshot.resources
        if item.location == "workspace" and item.path == snapshot.cwd and item.access == "read"
    ]
    if len(cwd_observations) != 1 or cwd_observations[0].kind != "directory":
        raise ValueError("Workspace Snapshot没有绑定cwd目录")


def _validate_paths(snapshot: SnapshotResourceFields) -> None:
    """要求cwd与各资源路径已经是规范形式，且按平台比较键不重复。

    Windows上`A.txt`与`a.txt`是同一个文件，按比较键去重防止同一资源以两种写法出现、绕过查重。

    Args:
        snapshot: 待校验的快照。

    Raises:
        ValueError: 路径非法、不是规范形式，或按平台语义重复。
    """
    try:
        normalized_cwd = normalize_workspace_path(snapshot.cwd, snapshot.platform)
        normalized_resources = [
            normalize_workspace_path(item.path, snapshot.platform) for item in snapshot.resources
        ]
    except KernelError:
        raise ValueError("Workspace包含非法逻辑路径") from None
    if snapshot.cwd != normalized_cwd or any(
        item.path != normalized
        for item, normalized in zip(snapshot.resources, normalized_resources, strict=True)
    ):
        raise ValueError("Workspace包含非规范逻辑路径")
    keys = [
        (item.location, path_comparison_key(item.path, snapshot.platform), item.access)
        for item in snapshot.resources
    ]
    if len(set(keys)) != len(keys):
        raise ValueError("Workspace资源按平台语义重复")


def _validate_access(snapshot: SnapshotResourceFields, roots: list[str]) -> None:
    """要求资源只引用`workspace`或已登记的外部根，且访问方式不超出该外部根的授权。

    Args:
        snapshot: 待校验的快照。
        roots: 已登记的外部根名称。

    Raises:
        ValueError: 资源引用了未登记的根，或访问方式超出授权。
    """
    allowed = {"workspace", *roots}
    if any(item.location not in allowed for item in snapshot.resources):
        raise ValueError("资源引用了未绑定的外部根")
    external_access = {root.location: set(root.access) for root in snapshot.external_roots}
    if any(
        item.location != "workspace" and item.access not in external_access[item.location]
        for item in snapshot.resources
    ):
        raise ValueError("资源访问模式超出外部根授权")
