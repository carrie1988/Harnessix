"""Snapshot v2 将显式资源与完整派生父历史分别承载，不扩张旧 v1。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import (
    ExternalRoot,
    PlatformKind,
    WorkspaceContract,
    WorkspaceResourceObservation,
    WorkspaceResourceRequest,
)
from harnessix.workspace.parent_closure_contracts import WorkspaceParentClosureReference
from harnessix.workspace.parent_closure_paths import parent_paths, target_set_payload
from harnessix.workspace.parent_closure_wire import canonical_digest
from harnessix.workspace.snapshot_fields import validate_snapshot_resources


# 第2代Workspace快照：在第1代的根、cwd与资源观察之外，用parent_closure引用全部父目录的完整观察
# 历史（正文存放在宿主的CAS里）。由capture_workspace_snapshot_v2产生，verify_workspace_snapshot_v2
# 复核。校验器保证：资源事实合规；被资源用到的外部根都授予了read（父目录按read观察）；workspace_id
# 由平台与根的两项摘要导出；父目录引用绑定了由资源集合导出的目标集合与父目录个数；revision等于
# 其余字段的规范摘要。
class WorkspaceSnapshotV2(WorkspaceContract):
    # 合同版本，固定为`harnessix.workspace-snapshot/v2`。
    spec_version: Literal["harnessix.workspace-snapshot/v2"] = "harnessix.workspace-snapshot/v2"
    # 路径语义所属的平台。
    platform: PlatformKind
    # Workspace标识：平台、根路径摘要与根身份摘要的规范摘要（校验器重算核对）。
    workspace_id: Revision
    # Workspace根路径的规范摘要（Windows先按大小写折叠）。
    root_path_digest: Revision
    # Workspace根目录对象身份的规范摘要。
    root_identity: Revision
    # 规范化的工作目录；必须作为一项read目录资源出现在`resources`里。
    cwd: str = Field(min_length=1, max_length=4096)
    # 登记的外部根，至多 16 个，按名称升序；被资源用到的必须授予read。
    external_roots: tuple[ExternalRoot, ...] = Field(default=(), max_length=16)
    # 显式资源的观察，至多 256 项，按根、路径比较键与访问方式升序；父目录不在这里，
    # 在`parent_closure`里。
    resources: tuple[WorkspaceResourceObservation, ...] = Field(default=(), max_length=256)
    # 指向CAS里父目录完整观察历史的引用；目标集合摘要与父目录个数由`resources`重新导出后核对。
    parent_closure: WorkspaceParentClosureReference
    # 快照算法名，固定为`selected-resources-parent-closure-sha256/v2`。
    algorithm: Literal["selected-resources-parent-closure-sha256/v2"] = (
        "selected-resources-parent-closure-sha256/v2"
    )
    # 除`spec_version`与本字段外全部字段的规范摘要。
    revision: Revision

    @model_validator(mode="after")
    def complete_resource_binding(self) -> Self:
        """核对资源事实、外部根的read授权、Workspace标识、父目录引用与`revision`的自洽。"""
        validate_snapshot_resources(self)
        # 父目录按read观察，因此被资源用到的外部根必须授予read。
        used = {item.location for item in self.resources}
        if any(root.location in used and "read" not in root.access for root in self.external_roots):
            raise ValueError("派生父目录未获外部根read授权")
        # Workspace标识必须由平台与根的两项摘要导出。
        identity = canonical_digest(
            {
                "platform": self.platform,
                "root_path_digest": self.root_path_digest,
                "root_identity": self.root_identity,
            }
        )
        requests = snapshot_requests(self)
        if self.workspace_id != identity:
            raise ValueError("Workspace根身份摘要不一致")
        # 父目录引用必须绑定由资源集合重新导出的目标集合与父目录个数。
        if self.parent_closure.target_set_digest != canonical_digest(
            target_set_payload(requests, self.platform),
        ) or self.parent_closure.parent_count != len(parent_paths(requests, self.platform)):
            raise ValueError("父目录引用未绑定完整目标集合")
        # `revision`必须等于其余字段的摘要。
        if self.revision != canonical_digest(
            self.model_dump(
                mode="json",
                exclude={"spec_version", "revision"},
                warnings="error",
            )
        ):
            raise ValueError("Workspace Snapshot revision不一致")
        return self


def snapshot_requests(snapshot: WorkspaceSnapshotV2) -> tuple[WorkspaceResourceRequest, ...]:
    """还原快照所绑定的资源请求（根、路径、访问方式），顺序与`resources`相同。

    Args:
        snapshot: 第2代快照。

    Returns:
        每项资源一条请求；含捕获时自动补入的cwd读取项。
    """
    return tuple(
        WorkspaceResourceRequest(location=item.location, path=item.path, access=item.access)
        for item in snapshot.resources
    )
