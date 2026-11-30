"""Session共库容量扫描的低敏合同：只有计数、时间范围和字节水位，不含业务身份或正文。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

StoreKind = Literal["session", "protocol_request", "artifact"]


# 容量合同的公共基类：拒绝未知字段，实例不可变。
class _CapacityContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class StoreCapacitySnapshot(_CapacityContract):
    """单类持久事实的计数水位；禁止携带业务身份或正文。"""

    spec_version: Literal["harnessix.store-capacity/v1"] = "harnessix.store-capacity/v1"
    store_kind: StoreKind
    # 细分计数，键由各类Store的扫描函数固定（如threads/events）。
    logical_rows_by_kind: dict[str, int]
    oldest_created_at: AwareDatetime | None = None
    newest_created_at: AwareDatetime | None = None
    # active/terminal/unknown的含义随store_kind而定，见session/capacity.py里各类Store的扫描函数。
    active_rows: int = Field(ge=0)
    terminal_rows: int = Field(ge=0)
    unknown_rows: int = Field(ge=0)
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


class StoreCapacityReport(_CapacityContract):
    """Session共库物理水位和三类逻辑容量的同一读事务快照。"""

    spec_version: Literal["harnessix.store-capacity-report/v1"] = (
        "harnessix.store-capacity-report/v1"
    )
    schema_version: int = Field(ge=1)
    database_bytes: int = Field(ge=0)
    wal_bytes: int = Field(ge=0)
    captured_at: AwareDatetime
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
