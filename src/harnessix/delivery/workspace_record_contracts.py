"""Workspace记录的物理引用合同；与原完整领域记录及其摘要分别版本化。"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from harnessix.delivery.contracts import (
    MAX_TRANSACTION_FILE_BYTES,
    MAX_TRANSACTION_FILES,
    DeliveryContract,
    TransactionState,
)
from harnessix.tools.contracts import Revision

# 账本行里一条物理记录（壳）的UTF-8字节上限；超过时编码报`delivery_record_invalid`，
# 解码报`delivery_store_corrupt`。
MAX_STORED_RECORD_BYTES = 512 * 1024


class WorkspacePlanReference(DeliveryContract):
    """同时绑定完整Plan原字节与领域指纹；摘要地址不授予执行权限。"""

    # 计划Blob（计划的JSON正文）的SHA-256，也是它在CAS里的文件名。
    sha256: Revision
    # 计划Blob的字节数，大于0且不超过8 MiB（单个Blob的上限）。
    size: int = Field(gt=0, le=MAX_TRANSACTION_FILE_BYTES)
    # 计划自身的`fingerprint`；解码时与解出的计划比对，防止换入另一份摘要合法的计划。
    fingerprint: Revision


# 账本行里的物理壳：领域记录的全部状态字段，加计划Blob的引用（代替内联的完整计划）；解引用后
# 必须再验证领域记录。本类是第2版壳（装领域v1记录），只作为当前v3、v4壳的基类：v2壳不再写入或
# 读取（ADR 0200），字段由子类继承。
class WorkspaceStoredRecord(DeliveryContract):
    # 物理壳的版本；解码按它选择壳类型（见`workspace_record_codec._ENVELOPE_TYPES`）。
    spec_version: Literal["harnessix.workspace-stored-record/v2"] = (
        "harnessix.workspace-stored-record/v2"
    )
    # 壳里装的领域记录版本；子类各自限定为它承载的那一代。
    domain_spec_version: Literal["harnessix.workspace-transaction-record/v1"] = (
        "harnessix.workspace-transaction-record/v1"
    )
    # 以下字段与领域记录`WorkspaceTransactionRecord`的同名字段相同，原样保存：事务ID。
    transaction_id: UUID
    # 计划Blob的引用，代替领域记录里内联的完整计划。
    plan_ref: WorkspacePlanReference
    # 事务状态。
    state: TransactionState
    # 事件序号，从0开始，每次状态变化加1。
    sequence: int = Field(ge=0, le=4096)
    # 已确认写入的成员数。
    cursor: int = Field(ge=0, le=MAX_TRANSACTION_FILES)
    # 首次离开`prepared`的时间；`prepared`时为`None`。
    started_at: AwareDatetime | None = None
    # 进入终态的时间；未结束时为`None`。
    finished_at: AwareDatetime | None = None
    # 进入`diverged`或`unknown`的原因码；其他状态为`None`。
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,127}$")
    # 领域记录的`record_digest`；解码重建领域记录后由领域校验器复核。
    record_digest: Revision
