"""历史受管副本Patch的记录合同：Patch状态词汇、单个Patch记录与受管副本清单。

现行产品不再写入这些记录；Schema仍随`scripts/generate_specs.py`导出，`PatchState`仍用于旧事件的效果证据。
"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from harnessix.domain.models import ApprovalDecision
from harnessix.patches.contracts import PatchManifest, patch_path
from harnessix.tools.contracts import ReadContract, Revision

# 受管副本清单的文件数与总字节上限。
# 一份受管副本清单最多列出的文件数。
MAX_COPY_FILES = 256
# 一份受管副本清单全部文件的字节合计上限（32 MiB）。
MAX_COPY_BYTES = 32 * 1024 * 1024
# 受管副本的计划个数上限（64）；本包与产品代码里已没有引用。
MAX_COPY_PLANS = 64
# 受管副本计划的字节上限（32 MiB）；本包与产品代码里已没有引用。
MAX_PLAN_BYTES = 32 * 1024 * 1024
# 单个受管Patch的状态：审批（pending、approved、rejected）、执行（started、applied、failed、
# uncertain）与恢复时的观察（observed_before、observed_after、diverged、missing、unavailable）。
PatchState = Literal[
    "pending",
    "approved",
    "rejected",
    "started",
    "applied",
    "failed",
    "uncertain",
    "observed_before",
    "observed_after",
    "diverged",
    "missing",
    "unavailable",
]


# 历史受管Patch的一条记录：计划身份、工作区、请求、清单、审批指纹、状态与决定。
class PatchRecord(ReadContract):
    # 记录格式版本。
    version: Literal["managed-patch-record/v1"] = "managed-patch-record/v1"
    # 受管Patch计划ID。
    plan_id: UUID
    # 计划所属的Workspace ID。
    workspace_id: UUID
    # 幂等请求ID，1～128个字符。
    request_id: str = Field(min_length=1, max_length=128)
    # 单文件计划清单。
    manifest: PatchManifest
    # 审批绑定的指纹。
    approval_fingerprint: Revision
    # 当前状态，取值见`PatchState`。
    state: PatchState
    # 审批决定；尚未决定时为`None`。
    decision: ApprovalDecision | None = None
    # 失败原因码（小写字母、数字与下划线，至多128个字符）；没有失败时为`None`。
    error_code: str | None = Field(default=None, max_length=128, pattern=r"^[a-z0-9_]+$")


# 受管副本里的一个文件：路径、源revision、内容摘要、大小与权限。
class CopyFile(ReadContract):
    # 相对路径，语法见`patch_path`。
    path: str = Field(min_length=1, max_length=1024)
    # 复制时源文件的revision。
    source_revision: Revision
    # 文件内容的SHA-256。
    sha256: Revision
    # 文件字节数，0～1 MiB。
    size_bytes: int = Field(ge=0, le=1024 * 1024)
    # 权限位，0～0o777。
    mode: int = Field(ge=0, le=0o777)

    # `path`字段的校验器，见`patch_path`。
    _path = field_validator("path")(patch_path)


# 受管副本清单：工作区身份与范围，以及按路径排序、互不重复的副本文件。
class CopyManifest(ReadContract):
    # 清单格式版本。
    version: Literal["managed-patch/v1"] = "managed-patch/v1"
    # 受管副本的Workspace ID。
    workspace_id: UUID
    # 源Workspace的`scope`摘要。
    source_scope: Revision
    # 受管副本Workspace的`scope`摘要。
    workspace_scope: Revision
    # 副本文件，1～256个，按路径升序且不重复。
    files: tuple[CopyFile, ...] = Field(min_length=1, max_length=MAX_COPY_FILES)

    @model_validator(mode="after")
    def bounded_files(self) -> Self:
        """文件路径必须唯一且有序，总大小不超过MAX_COPY_BYTES。"""
        paths = [entry.path for entry in self.files]
        if paths != sorted(set(paths)) or sum(e.size_bytes for e in self.files) > MAX_COPY_BYTES:
            raise ValueError("副本清单必须唯一有序且总量不超限")
        return self
