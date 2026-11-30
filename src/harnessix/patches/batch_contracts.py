"""多文件只读计划契约；不代表已批准或已执行。"""

from dataclasses import dataclass, field
from typing import Literal, Self

from pydantic import Field, model_validator

from harnessix.domain.digests import digest
from harnessix.patches.contracts import PatchManifest, PatchProposal, PreparedPatch
from harnessix.tools.contracts import ReadContract, Revision

# 整组Patch的文件数、提案UTF-8总量与全部前后镜像总字节上限。
# 一组最多的文件数。
MAX_BATCH_FILES = 16
# 一组全部编辑old_text与new_text的UTF-8字节合计上限（512 KiB）。
MAX_BATCH_PROPOSAL_BYTES = 512 * 1024
# 一组全部前镜像与后镜像的字节合计上限（8 MiB）。
MAX_BATCH_IMAGE_BYTES = 8 * 1024 * 1024


# 历史整组Patch的提案（apply_patch_batch的参数）：至多MAX_BATCH_FILES个路径互不相同的单文件提案。
class PatchBatchProposal(ReadContract):
    # 各文件的单文件提案，1～16个，路径互不相同。
    files: tuple[PatchProposal, ...] = Field(min_length=1, max_length=MAX_BATCH_FILES)

    @model_validator(mode="after")
    def bounded_files(self) -> Self:
        """路径不能重复，全部编辑的UTF-8总量不超过MAX_BATCH_PROPOSAL_BYTES。"""
        if len({p.path for p in self.files}) != len(self.files):
            raise ValueError("整组提案不能重复定位同一路径")
        if (
            sum(
                len(edit.old_text.encode()) + len(edit.new_text.encode())
                for proposal in self.files
                for edit in proposal.edits
            )
            > MAX_BATCH_PROPOSAL_BYTES
        ):
            raise ValueError("整组提案 UTF-8 总量超限")
        return self


# 整组Patch的计划清单：同一工作区内各文件的单文件清单与提案摘要；fingerprint是其余字段的摘要。
class PatchBatchManifest(ReadContract):
    # 清单格式版本。
    version: Literal["patch-batch-plan/v1"] = "patch-batch-plan/v1"
    # 整组所属Workspace的`scope`；每个文件清单的`workspace_scope`都必须等于它。
    workspace_scope: Revision
    # 整组提案的摘要。
    proposal_sha256: Revision
    # 各文件的单文件清单，1～16个，路径互不相同。
    files: tuple[PatchManifest, ...] = Field(min_length=1, max_length=MAX_BATCH_FILES)
    # 除自身外全部字段的摘要。
    fingerprint: Revision

    @model_validator(mode="after")
    def bound_files(self) -> Self:
        """路径不重复、同属一个工作区、前后镜像总量不超限，且fingerprint等于其余字段的摘要。"""
        if len({m.path for m in self.files}) != len(self.files):
            raise ValueError("整组计划不能重复定位同一路径")
        if any(m.workspace_scope != self.workspace_scope for m in self.files):
            raise ValueError("整组计划必须属于同一工作区")
        if sum(m.before_bytes + m.after_bytes for m in self.files) > MAX_BATCH_IMAGE_BYTES:
            raise ValueError("整组完整镜像总量超限")
        if self.fingerprint != digest(self.model_dump(mode="json", exclude={"fingerprint"})):
            raise ValueError("整组计划指纹不一致")
        return self


@dataclass(frozen=True, slots=True)
class PreparedPatchBatch:
    """整组Patch的准备结果：清单、提案与各文件的准备结果；宿主私有，不是审批凭证。

    现行代码里没有构造它的地方，只为历史合同保留。

    Attributes:
        manifest: 整组计划清单。
        proposal: 整组提案（不出现在`repr`里）。
        patches: 各文件的准备结果，顺序与清单相同（不出现在`repr`里）。
    """

    manifest: PatchBatchManifest
    proposal: PatchBatchProposal = field(repr=False)
    patches: tuple[PreparedPatch, ...] = field(repr=False)
