"""事务Artifact存储：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, ConfigDict, Field, model_validator

from harnessix.domain.artifact_pagination import (
    MAX_ARTIFACT_BYTES as MAX_ARTIFACT_BYTES,
)
from harnessix.domain.artifact_pagination import (
    MAX_ARTIFACT_RECORDS as MAX_ARTIFACT_RECORDS,
)
from harnessix.domain.artifact_pagination import (
    MAX_PAGE_BYTES as MAX_PAGE_BYTES,
)
from harnessix.domain.models import ContractModel

if TYPE_CHECKING:
    from harnessix.artifacts.ports import ArtifactPublisher
    from harnessix.thread.models import ToolResultContent

# 小写十六进制的SHA-256摘要。
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
# 模型历史里的Artifact引用可以声明的用途。`artifact_page`表示引用出现在read_artifact的分页结果里，
# 核对的是那一页确实取自该正文；其余取值必须等于Artifact行自身的用途。
type HistoryArtifactPurpose = Literal[
    "tool_result",
    "batch_effect",
    "process_output",
    "action_review",
    "action_output",
    "artifact_page",
]
# 模型视图里被省略、改由完整存档证明的结果字段：预览整体，或预览中的matches/paths列表。
type ArtifactOmittedField = Literal["preview", "matches", "paths"]

# 存储配额不足（ADR 0163）或完整正文太大、保护检查做不完（ADR 0174）时结果照常提交、不带完整存档：
# 公开输出用这个键代替"artifact"，值说明原因，告诉模型与客户端完整正文没有保存。
ARTIFACT_OMITTED_KEY = "artifact_omitted"
# `artifact_omitted`的取值：存储配额（单Turn或全库）不足，完整正文没有保存（ADR 0163）。
ARTIFACT_STORAGE_FULL = "storage_full"
# `artifact_omitted`的取值：完整正文太大，或插入前的保护检查超出资源上限或期限（ADR 0174）。
ARTIFACT_PROTECTION_LIMIT = "protection_limit"
# `artifact_omitted`允许的全部取值；公开投影校验拒绝其他值。
ARTIFACT_OMISSIONS = frozenset({ARTIFACT_STORAGE_FULL, ARTIFACT_PROTECTION_LIMIT})


# Artifact合同的公共基类：拒绝未知字段、不可变、严格类型（不做隐式转换）。
class ArtifactContract(ContractModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


# Artifact存储的保留期与配额：由宿主配置，Artifact存储在每个发布事务内执行。
# ttl_seconds是发布后正文可读的时长；max_turn_bytes与max_turn_count限制单个Turn累计发布的字节与
# 件数（已回收的也计入）；max_live_bytes与max_manifests限制全库仍存有正文的总字节与件数。
class ArtifactPolicy(ArtifactContract):
    # 单Turn默认配额取允许范围的上限：长任务每步约产生0.8～0.9件（命令输出与审批Review），
    # 单件最大1 MiB；128件/4 MiB会在约150步或五六次大输出时中断仍在步数预算内的Turn。
    # 存储总量仍由max_live_bytes与max_manifests约束。
    # 发布后正文可读的秒数，默认86400秒（1天），允许60～604800秒（7天）；发布时换算为绝对过期时间。
    ttl_seconds: int = Field(default=86400, ge=60, le=604800, strict=True)
    # 同一Thread同一Turn累计发布的正文字节数上限（`size_bytes`之和，已回收的也计入），
    # 默认与最大值都是32 MiB。
    max_turn_bytes: int = Field(
        default=32 * MAX_ARTIFACT_BYTES, ge=1, le=32 * MAX_ARTIFACT_BYTES, strict=True
    )
    # 同一Thread同一Turn累计发布的件数上限（已回收的Tombstone也计入），默认与最大值都是1000件。
    max_turn_count: int = Field(default=1000, ge=1, le=1000, strict=True)
    # 全库仍存有正文的Artifact的正文字节数之和上限，默认32 MiB，最大256 MiB。
    max_live_bytes: int = Field(
        default=32 * MAX_ARTIFACT_BYTES, ge=1, le=256 * MAX_ARTIFACT_BYTES, strict=True
    )
    # 全库仍存有正文的Artifact件数上限，默认10000件，最大100000件；
    # 回收后的Tombstone不计（ADR 0164）。
    max_manifests: int = Field(default=10000, ge=1, le=100000, strict=True)


# Artifact的公开引用，同时是入库的Manifest：标识、正文SHA-256、字节数、记录数、是否完整、过期时间。
# 由Artifact存储在发布时生成，写进Tool Result或审批内容；读取与历史校验要求它与库中Manifest
# 逐字段相同。
# complete为False表示正文没有包含来源的全部输出。
class ArtifactRef(ArtifactContract):
    # 宿主生成的Artifact ID，也是表主键；它只是标识，不是读取凭据。
    artifact_id: UUID
    # 完整正文的SHA-256（小写十六进制）；读取时逐字节复算。
    sha256: Digest
    # 完整正文的UTF-8字节数，0～1 MiB。
    size_bytes: int = Field(ge=0, le=MAX_ARTIFACT_BYTES)
    # 正文的JSONL记录（行）数，0～10000。
    records: int = Field(ge=0, le=MAX_ARTIFACT_RECORDS)
    # 正文格式，固定为`jsonl/v1`：每行一个JSON值，以换行结束。
    format: Literal["jsonl/v1"] = "jsonl/v1"
    # 用途定义的范围内正文是否完整；不代表命令成功或没有副作用。
    complete: bool
    # 绝对过期时间（带时区），发布时取当前UTC时间加`ttl_seconds`；到期后读取返回`artifact_expired`。
    expires_at: AwareDatetime


# read_artifact工具的入参：offset是起始记录序号（0起），limit是最多返回的记录数。
class ReadArtifactInput(ArtifactContract):
    # 要读取的Artifact；客户端唯一能选择的对象身份，归属与Workspace Scope由宿主补全。
    artifact_id: UUID
    # 起始记录序号（不是字节偏移），默认0，允许0～10000。
    offset: int = Field(default=0, ge=0, le=MAX_ARTIFACT_RECORDS, strict=True)
    # 本页最多返回的记录数，默认100，允许1～200；页面另受24 KiB字节上限约束。
    limit: int = Field(default=100, ge=1, le=200, strict=True)


# 一页Artifact正文，由Artifact存储的read产生，交给模型或客户端。text是从offset起连续的若干条完整
# 记录（每条以换行结束）；next_offset是下一页的起点，读到末尾时为None。
class ArtifactPage(ArtifactContract):
    # 被读取Artifact的公开引用。
    artifact: ArtifactRef
    # 本页第一条记录的序号。
    offset: int = Field(ge=0, le=MAX_ARTIFACT_RECORDS)
    # 本页的完整记录，UTF-8编码不超过24 KiB；空字符串表示本页没有记录。
    text: str
    # 下一页的起始序号，等于`offset`加本页记录数；已读到最后一条时为None。
    next_offset: int | None

    @model_validator(mode="after")
    def valid_page(self) -> Self:
        """页不超过`MAX_PAGE_BYTES`与200条记录，且条数、`next_offset`与引用的记录总数自洽。"""
        count = self.text.count("\n")
        end = self.offset + count
        if (
            len(self.text.encode()) > MAX_PAGE_BYTES
            or (self.text and not self.text.endswith("\n"))
            or count > 200
            or end > self.artifact.records
            or (
                self.next_offset is not None
                and (count == 0 or self.next_offset != end or end >= self.artifact.records)
            )
            or (self.next_offset is None and end != self.artifact.records)
        ):
            raise ValueError("Artifact 分页范围或字节数不一致")
        return self


@dataclass(frozen=True, slots=True)
class ArtifactToolResult:
    """Scoped只读Tool的捕获结果：模型可见的结果预览加上待发布的完整正文。

    只有宿主的Scoped Tool运行时（`tools/runtime.py`）构造它；Agent把它交给`publisher`在同一事务里
    发布正文并提交Tool Result。

    Attributes:
        result: 写进Session的Tool Result（含有界预览），发布时被包装为预览加Artifact引用。
        body: 完整JSONL正文（UTF-8字节，最多1 MiB、10000条记录），不是模型直接看到的内容。
        workspace_scope: 捕获时受信Workspace能力给出的Scope（64位小写十六进制摘要），
            读取时必须相同。
        complete: 正文是否包含了用途定义范围内的全部记录（例如搜索在扫描预算内是否收集完整）。
        publisher: 产生这份结果的Artifact发布器；发布时要求就是接收方自己，防止生产器与存储器错配。
            不参与`repr`与相等比较。
    """

    result: ToolResultContent
    body: bytes
    workspace_scope: str
    complete: bool
    publisher: ArtifactPublisher = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True)
class HistoryReferenceCheck:
    """单条模型历史Artifact引用的批量验证输入；字段与逐条实参一一对应。

    Attributes:
        owner_thread_id: 拥有该Artifact的Thread；Fork继承的历史为原Owner Thread。
        call_id: 引用所在的Tool Call。
        reference: 模型历史里记录的Artifact引用，须与库中Manifest逐字段相同。
        purpose: 引用声明的用途，取值见`HistoryArtifactPurpose`。
        omitted_field: 模型视图省略、改由完整存档证明的字段；None表示不需要覆盖证明。
    """

    owner_thread_id: UUID
    call_id: UUID
    reference: ArtifactRef
    purpose: HistoryArtifactPurpose
    omitted_field: ArtifactOmittedField | None = None


@dataclass(frozen=True, slots=True)
class CollectionReport:
    """一批过期回收的结果。

    Attributes:
        examined: 本批扫描到的到期行数。
        expired: 其中已清空正文、只留Tombstone的行数。
        protected: 其中保留未动的行数：所属Thread有活跃Turn，或归属、Manifest无法核对。
        collected_at: 判定过期所用的时刻。
        next_after: 下一批的游标；本批没有取满（一轮已扫完）时为`None`。
    """

    examined: int
    expired: int
    protected: int
    collected_at: datetime
    next_after: UUID | None


def artifact_store_contract(policy: ArtifactPolicy) -> dict[str, object]:
    """生成Artifact存储的能力合同；它进入只读Tool目录的规则（`tools/read_catalog.py`），影响Tool指纹。

    合同只含存储版本、策略、硬上限与两个公开合同的JSON Schema，不含运行期状态，因此同一策略
    重启后得到同一份合同，不会改变已有的Tool指纹或公开`ArtifactRef`。

    Args:
        policy: Artifact保留期与配额策略。

    Returns:
        JSON对象：`version`、`policy`、`max_bytes`、`max_records`、`page_bytes`、`reference`与
        `page`。
    """
    return {
        "version": "sqlite-artifact/v1",
        "policy": policy.model_dump(mode="json"),
        "max_bytes": MAX_ARTIFACT_BYTES,
        "max_records": MAX_ARTIFACT_RECORDS,
        "page_bytes": MAX_PAGE_BYTES,
        "reference": ArtifactRef.model_json_schema(),
        "page": ArtifactPage.model_json_schema(),
    }
