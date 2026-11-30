"""产品修改来源：冻结原成功调用引用与Git交付的当前版本投影，不签发执行授权。"""

from __future__ import annotations

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILES,
    MAX_TRANSACTION_IMAGE_BYTES,
    DeliveryContract,
    WorkspaceMutation,
)
from harnessix.execution.contracts import canonical_digest
from harnessix.tools.contracts import Revision
from harnessix.workspace.contracts import WorkspaceResourceObservation, WorkspaceSnapshot
from harnessix.workspace.paths import normalize_workspace_path, path_comparison_key


class WorkspacePatchSourceReference(DeliveryContract):
    """原会话调用及两条计划身份；引用本身不能替代Session认证或新批准。"""

    turn_id: UUID
    call_id: UUID
    transaction_id: UUID
    route_fingerprint: Revision
    transaction_fingerprint: Revision


class ProductGitDeliverySource(DeliveryContract):
    """只读投影的净变化与当前Snapshot；未绑定Git HEAD、对象或Ref。"""

    spec_version: Literal["harnessix.product-git-delivery-source/v1"] = (
        "harnessix.product-git-delivery-source/v1"
    )
    thread_id: UUID
    patches: tuple[WorkspacePatchSourceReference, ...] = Field(min_length=1, max_length=256)
    workspace: WorkspaceSnapshot
    mutations: tuple[WorkspaceMutation, ...] = Field(min_length=1, max_length=MAX_TRANSACTION_FILES)
    digest: Revision

    @model_validator(mode="after")
    def complete_source(self) -> Self:
        """核对来源自洽：引用、路径、容量、最终版本与摘要。

        要求：事务不重复；路径已规范化、按比较键升序且唯一、都在Snapshot的读取观察里；前后
        镜像总字节不超过事务上限；每个变化的最终版本与Snapshot观察到的一致；摘要与内容相符。
        """
        observations_by_path = _index_workspace_read_observations(self.workspace)
        if not _has_valid_identities_paths_and_size(self, observations_by_path):
            raise ValueError("Git交付来源身份、路径或容量无效")
        for mutation in self.mutations:
            if not _is_final_version_observed(mutation, observations_by_path[mutation.path]):
                raise ValueError("Git交付来源最终版本与Snapshot不一致")
        if self.digest != product_git_delivery_source_digest(self):
            raise ValueError("Git交付来源摘要不一致")
        return self


def _index_workspace_read_observations(
    workspace: WorkspaceSnapshot,
) -> dict[str, WorkspaceResourceObservation]:
    """返回Snapshot中位于Workspace内、访问方式为读取的观察（不含根目录`.`），按路径索引。"""
    return {
        item.path: item
        for item in workspace.resources
        if item.location == "workspace" and item.access == "read" and item.path != "."
    }


def _has_valid_identities_paths_and_size(
    source: ProductGitDeliverySource, observations_by_path: dict[str, WorkspaceResourceObservation]
) -> bool:
    """判断Git交付来源的事务身份、变化路径与镜像容量是否有效。

    要求：事务不重复；路径已按Snapshot的平台规范化，且比较键（Windows上大小写折叠）严格升序，
    因此不会有两条路径指向同一文件；每条路径都被Snapshot读取观察过；前后镜像总字节不超过事务上限。
    """
    platform = source.workspace.platform
    transaction_ids = [item.transaction_id for item in source.patches]
    paths = [item.path for item in source.mutations]
    normalized_paths = [normalize_workspace_path(path, platform) for path in paths]
    comparison_keys = [path_comparison_key(path, platform) for path in paths]
    has_unique_transactions = len(transaction_ids) == len(set(transaction_ids))
    is_sorted_without_duplicates = comparison_keys == sorted(set(comparison_keys))
    has_canonical_paths = paths == normalized_paths and is_sorted_without_duplicates
    is_every_path_observed = set(paths) <= observations_by_path.keys()
    image_bytes = sum(item.before.size + item.after.size for item in source.mutations)
    return (
        has_unique_transactions
        and has_canonical_paths
        and is_every_path_observed
        and image_bytes <= MAX_TRANSACTION_IMAGE_BYTES
    )


def _is_final_version_observed(
    mutation: WorkspaceMutation, observation: WorkspaceResourceObservation
) -> bool:
    """判断变化后的版本是否与Snapshot观察到的种类、SHA-256与大小都相同。

    变化后文件不存在（`presence == "absent"`）时，Snapshot应观察到种类`missing`；否则应观察到
    种类`file`。
    """
    after = mutation.after
    expected_kind = "missing" if after.presence == "absent" else "file"
    observed_version = (observation.kind, observation.content_sha256, observation.size)
    return observed_version == (expected_kind, after.sha256, after.size)


def product_git_delivery_source_digest(source: ProductGitDeliverySource) -> str:
    """Git交付来源除`digest`字段外全部内容的规范摘要；`digest`字段必须等于它。"""
    return canonical_digest(source.model_dump(mode="json", exclude={"digest"}, warnings="error"))
