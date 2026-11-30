"""Session共库容量扫描的低敏合同：只有计数、时间范围和字节水位，不含业务身份或正文。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

# 容量快照所属的持久事实类别：session是事件与Thread投影，protocol_request是协议命令账本，
# artifact是Artifact。
StoreKind = Literal["session", "protocol_request", "artifact"]


# 容量合同的公共基类：拒绝未知字段，实例不可变。
class _CapacityContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# 单类持久事实的计数水位快照（ADR 0090）；由`session.capacity`的扫描函数创建，
# 放进`StoreCapacityReport`。只含计数、时间范围与字节数，禁止携带业务身份或正文。
class StoreCapacitySnapshot(_CapacityContract):
    """单类持久事实的计数水位；禁止携带业务身份或正文。"""

    # 快照格式版本，固定为"harnessix.store-capacity/v1"。
    spec_version: Literal["harnessix.store-capacity/v1"] = "harnessix.store-capacity/v1"
    # 快照所属的持久事实类别。
    store_kind: StoreKind
    # 细分计数，键由各类Store的扫描函数固定（如threads/events）。
    logical_rows_by_kind: dict[str, int]
    # 该类事实里最早的创建时间；没有任何行时为`None`。
    oldest_created_at: AwareDatetime | None = None
    # 该类事实里最晚的创建时间；没有任何行时为`None`。
    newest_created_at: AwareDatetime | None = None
    # active/terminal/unknown的含义随store_kind而定，见session/capacity.py里各类Store的扫描函数。
    active_rows: int = Field(ge=0)
    # 已结束的行数，含义见上方`active_rows`的说明。
    terminal_rows: int = Field(ge=0)
    # 效果不确定的行数；只有session类计数（含不确定效果的Thread），其余两类固定为0。
    unknown_rows: int = Field(ge=0)
    # Artifact正文的总字节数；只有artifact类计数，其余两类为0。
    artifact_body_bytes: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def bounded_counts(self) -> Self:
        """细分计数不得为空，键非空、值是非负整数；最早时间不得晚于最新时间。"""
        if not self.logical_rows_by_kind or any(
            not key or type(value) is not int or value < 0
            for key, value in self.logical_rows_by_kind.items()
        ):
            raise ValueError("容量快照行计数不合法")
        if (
            self.oldest_created_at is not None
            and self.newest_created_at is not None
            and self.oldest_created_at > self.newest_created_at
        ):
            raise ValueError("容量快照时间范围倒置")
        return self


# Session共库（sessions.db）的物理水位与三类逻辑容量，三类快照取自同一读事务（ADR 0090）；
# 由`capacity_report`创建。
class StoreCapacityReport(_CapacityContract):
    """Session共库物理水位和三类逻辑容量的同一读事务快照。"""

    # 报告格式版本，固定为"harnessix.store-capacity-report/v1"。
    spec_version: Literal["harnessix.store-capacity-report/v1"] = (
        "harnessix.store-capacity-report/v1"
    )
    # 已应用迁移的最高版本号，至少为1。
    schema_version: int = Field(ge=1)
    # 主库文件的字节数；文件不存在时为0。
    database_bytes: int = Field(ge=0)
    # `-wal`文件的字节数；文件不存在时为0。
    wal_bytes: int = Field(ge=0)
    # 报告的采集时刻（带时区）。
    captured_at: AwareDatetime
    # 三类快照，顺序固定为session、protocol_request、artifact。
    stores: tuple[StoreCapacitySnapshot, StoreCapacitySnapshot, StoreCapacitySnapshot]

    @model_validator(mode="after")
    def complete_store_set(self) -> Self:
        """`stores`必须依次是session、protocol_request、artifact三类，各一份。"""
        if tuple(item.store_kind for item in self.stores) != (
            "session",
            "protocol_request",
            "artifact",
        ):
            raise ValueError("容量报告必须按固定顺序包含三类Store")
        return self
