"""可信Skill扩展：定义版本化数据合同及其跨字段一致性校验。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import AwareDatetime, Field, field_validator, model_validator

from harnessix.execution.contracts import ExecutionContract, canonical_digest
from harnessix.execution.public_tool_contracts import (
    SkillContent as SkillContent,
)
from harnessix.execution.public_tool_contracts import (
    SkillResourceContent as SkillResourceContent,
)
from harnessix.execution.public_tool_contracts import (
    skill_relative_path as _valid_relative_path,
)
from harnessix.tools.contracts import Revision

# Skill来源的种类：随产品内置、用户目录、Workspace之内。
SkillSourceKind = Literal["bundled", "user", "workspace"]
# 被审计的两种访问：加载Skill正文、读取Skill资源。
SkillAccessOperation = Literal["load", "read_resource"]
SkillAccessOutcome = Literal["succeeded", "failed"]


# 一次发现时一个来源根目录的快照，由SkillRegistry.discover产生。
# root_sha256是根目录路径与对象身份的摘要，读取Skill时凭它确认根目录还是发现时的那个；
# source_revision是该来源全部有效清单与问题的摘要；source_sha256是其余字段的摘要，由校验器核对。
class SkillSourceSnapshot(ExecutionContract):
    spec_version: Literal["harnessix.skill-source-snapshot/v1"] = (
        "harnessix.skill-source-snapshot/v1"
    )
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    kind: SkillSourceKind
    root_sha256: Revision
    source_revision: Revision
    skill_count: int = Field(ge=0, le=2048)
    source_sha256: Revision

    @model_validator(mode="after")
    def valid_digest(self) -> Self:
        """`source_sha256`必须等于其余字段的规范摘要。"""
        if self.source_sha256 != skill_source_snapshot_digest(self):
            raise ValueError("Skill来源快照摘要不一致")
        return self


def skill_source_snapshot_digest(source: SkillSourceSnapshot) -> str:
    """来源快照的摘要：除`source_sha256`之外全部字段的规范JSON摘要。"""
    return canonical_digest(source.model_dump(mode="json", exclude={"source_sha256"}))


# 一个Skill的清单，不含正文：来源、名称与限定名称（来源标识/名称）、描述、版本、SKILL.md相对
# 来源根的路径，以及该文件原字节的大小与SHA-256。发现时由解析SKILL.md产生；每次读取都重新解析，
# 并要求与它完全相同，否则视为内容在发现之后有变化。
# 校验器：路径是规范相对路径且文件名为SKILL.md；描述与版本是非空单行；限定名称与来源一致；
# 没有声明版本时有效版本取内容摘要的前16位；manifest_sha256与其余字段一致。
class SkillManifestSnapshot(ExecutionContract):
    spec_version: Literal["harnessix.skill-manifest-snapshot/v1"] = (
        "harnessix.skill-manifest-snapshot/v1"
    )
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    source_kind: SkillSourceKind
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    qualified_name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}$")
    description: str = Field(min_length=1, max_length=1024)
    declared_version: str | None = Field(default=None, min_length=1, max_length=128)
    effective_version: str = Field(min_length=1, max_length=128)
    relative_path: str = Field(min_length=8, max_length=4096)
    content_utf8_bytes: int = Field(ge=1, le=262_144)
    content_sha256: Revision
    metadata_sha256: Revision
    manifest_sha256: Revision

    @field_validator("relative_path")
    @classmethod
    def valid_relative_path(cls, value: str) -> str:
        """必须是规范相对路径，且文件名是`SKILL.md`。"""
        value = _valid_relative_path(value)
        if value.split("/")[-1] != "SKILL.md":
            raise ValueError("Skill清单文件必须命名为SKILL.md")
        return value

    @field_validator("description", "declared_version", "effective_version")
    @classmethod
    def single_line(cls, value: str | None) -> str | None:
        """描述与版本必须是非空的单行文本，不含NUL。"""
        if value is not None and (
            not value.strip() or "\x00" in value or "\n" in value or "\r" in value
        ):
            raise ValueError("Skill元数据必须是非空单行文本")
        return value

    @model_validator(mode="after")
    def valid_identity(self) -> Self:
        """限定名称、有效版本与`manifest_sha256`必须同其余字段一致。"""
        if self.qualified_name != f"{self.source_id}/{self.name}":
            raise ValueError("Skill限定名称与来源不一致")
        if self.effective_version != (
            self.declared_version or f"sha256:{self.content_sha256[:16]}"
        ):
            raise ValueError("Skill有效版本不一致")
        if self.manifest_sha256 != skill_manifest_snapshot_digest(self):
            raise ValueError("Skill清单摘要不一致")
        return self


def skill_manifest_snapshot_digest(skill: SkillManifestSnapshot) -> str:
    """清单的摘要：除`manifest_sha256`之外全部字段的规范JSON摘要。"""
    return canonical_digest(skill.model_dump(mode="json", exclude={"manifest_sha256"}))


# 发现时遇到的一个问题：哪个来源、哪条路径（只记路径的摘要，不记路径本身）、问题代码。
# 有问题的条目不进入目录，其余Skill不受影响。
class SkillDiscoveryIssue(ExecutionContract):
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    code: str = Field(pattern=r"^skill_[a-z0-9_]{1,119}$")
    path_sha256: Revision


# 多个来源出现同一个普通名称时的索引：列出全部限定名称，排序且不重复。
# 有冲突的名称只能用限定名称解析。
class SkillNameConflict(ExecutionContract):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    qualified_names: tuple[str, ...] = Field(min_length=2, max_length=64)

    @model_validator(mode="after")
    def canonical_names(self) -> Self:
        """限定名称必须升序排列且不重复。"""
        if list(self.qualified_names) != sorted(self.qualified_names) or len(
            set(self.qualified_names)
        ) != len(self.qualified_names):
            raise ValueError("Skill冲突名称必须规范排序且唯一")
        return self


# 一次发现得到的完整Skill目录，不可变；由SkillRegistry.discover产生，SQLiteSkillStore保存。
# catalog_sha256不含代次与捕获时间：内容没有变化的两次发现摘要相同。
# 校验器：来源、Skill、冲突、问题各自按规范顺序排列，来源与Skill不重复；每个Skill的来源都在
# sources里；冲突索引正好等于由skills推导出的同名集合；catalog_sha256与内容一致。
class SkillCatalogSnapshot(ExecutionContract):
    spec_version: Literal["harnessix.skill-catalog-snapshot/v1"] = (
        "harnessix.skill-catalog-snapshot/v1"
    )
    catalog_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    generation: int = Field(ge=1)
    captured_at: AwareDatetime
    sources: tuple[SkillSourceSnapshot, ...] = Field(max_length=32)
    skills: tuple[SkillManifestSnapshot, ...] = Field(max_length=2048)
    conflicts: tuple[SkillNameConflict, ...] = Field(max_length=512)
    issues: tuple[SkillDiscoveryIssue, ...] = Field(max_length=2048)
    catalog_sha256: Revision

    @model_validator(mode="after")
    def canonical_catalog(self) -> Self:
        """核对各列表的规范顺序与唯一性、Skill的来源归属、冲突索引以及`catalog_sha256`。"""
        if not _is_catalog_canonical(self):
            raise ValueError("Skill目录快照不规范")
        recorded_conflicts = {item.name: item.qualified_names for item in self.conflicts}
        if recorded_conflicts != _derive_expected_conflicts(self.skills):
            raise ValueError("Skill同名冲突索引不一致")
        return self


def _is_sorted_unique(values: list[str]) -> bool:
    """判断列表是否按升序排列且没有重复项。"""
    return values == sorted(values) and len(set(values)) == len(values)


def _is_catalog_canonical(catalog: SkillCatalogSnapshot) -> bool:
    """判断目录是否规范。

    规范指：来源与Skill按标识升序且不重复，冲突与问题按规范顺序排列，每个Skill的来源都在
    `sources`里，且`catalog_sha256`等于按内容重新计算的摘要。
    """
    source_ids = [item.source_id for item in catalog.sources]
    qualified = [item.qualified_name for item in catalog.skills]
    issues = [(item.source_id, item.path_sha256, item.code) for item in catalog.issues]
    conflict_names = [item.name for item in catalog.conflicts]
    return (
        _is_sorted_unique(source_ids)
        and _is_sorted_unique(qualified)
        and conflict_names == sorted(conflict_names)
        and issues == sorted(issues)
        and all(item.source_id in source_ids for item in catalog.skills)
        and catalog.catalog_sha256 == skill_catalog_snapshot_digest(catalog)
    )


def _derive_expected_conflicts(
    skills: tuple[SkillManifestSnapshot, ...],
) -> dict[str, tuple[str, ...]]:
    """由Skill列表推导同名冲突索引：键是出现不止一次的普通名称，值是该名称的全部限定名称（升序）。"""
    return {
        name: tuple(sorted(item.qualified_name for item in skills if item.name == name))
        for name in {item.name for item in skills}
        if sum(item.name == name for item in skills) > 1
    }


def skill_catalog_snapshot_digest(catalog: SkillCatalogSnapshot) -> str:
    """目录的摘要：不含代次、捕获时间与摘要自身。"""
    return canonical_digest(
        catalog.model_dump(
            mode="json",
            exclude={"generation", "captured_at", "catalog_sha256"},
            warnings="error",
        )
    )


# 加载一个Skill正文的完整请求：绑定目录摘要、名称（普通名称或限定名称）与期望的清单摘要。
# 目录或清单与请求不符时拒绝，不会改读新的内容。
class SkillLoadInput(ExecutionContract):
    catalog_sha256: Revision
    name: str = Field(min_length=1, max_length=128)
    expected_manifest_sha256: Revision


# 读取Skill目录下一个资源文件的完整请求：在SkillLoadInput之上加资源相对该Skill目录的路径；
# 校验器要求路径是规范相对路径。
class SkillResourceReadInput(SkillLoadInput):
    path: str = Field(min_length=1, max_length=4096)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        """必须是规范相对路径。"""
        return _valid_relative_path(value)


# 一次Skill访问（加载正文或读取资源）的审计事实，由SQLiteSkillStore.record_access写入，按目录
# 标识形成Hash链。只记摘要：资源路径与结果都不以原文出现。
# 校验器：首条事件没有前序摘要；只有read_resource带路径摘要；成功带结果摘要、失败带错误码；
# digest与内容一致。
class SkillAccessEvent(ExecutionContract):
    spec_version: Literal["harnessix.skill-access-event/v1"] = "harnessix.skill-access-event/v1"
    catalog_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    sequence: int = Field(ge=1)
    generation: int = Field(ge=1)
    catalog_sha256: Revision
    operation: SkillAccessOperation
    manifest_sha256: Revision
    resource_path_sha256: Revision | None = None
    outcome: SkillAccessOutcome
    result_sha256: Revision | None = None
    error_code: str | None = Field(default=None, pattern=r"^skill_[a-z0-9_]{1,119}$")
    occurred_at: AwareDatetime
    previous_digest: Revision | None = None
    digest: Revision

    @model_validator(mode="after")
    def valid_event(self) -> Self:
        """核对前序摘要、路径摘要、结果摘要与错误码同序号、操作、结果的搭配，以及`digest`。"""
        if (self.sequence == 1) != (self.previous_digest is None):
            raise ValueError("Skill访问事件前序摘要不一致")
        if (self.operation == "read_resource") != (self.resource_path_sha256 is not None):
            raise ValueError("Skill资源访问事件路径摘要不一致")
        if (self.outcome == "succeeded") != (self.result_sha256 is not None):
            raise ValueError("Skill访问结果摘要不一致")
        if (self.outcome == "failed") != (self.error_code is not None):
            raise ValueError("Skill访问错误码不一致")
        if self.digest != skill_access_event_digest(self):
            raise ValueError("Skill访问事件摘要不一致")
        return self


def skill_access_event_digest(event: SkillAccessEvent) -> str:
    """访问事件的摘要：除`digest`之外全部字段的规范JSON摘要。"""
    return canonical_digest(event.model_dump(mode="json", exclude={"digest"}, warnings="error"))


def build_skill_access_event(
    *,
    catalog_id: str,
    sequence: int,
    generation: int,
    catalog_sha256: str,
    operation: SkillAccessOperation,
    manifest_sha256: str,
    resource_path_sha256: str | None,
    outcome: SkillAccessOutcome,
    result_sha256: str | None,
    error_code: str | None,
    occurred_at: datetime,
    previous_digest: str | None,
) -> SkillAccessEvent:
    """构造一条访问事件并填入它的摘要；字段不满足事件合同时抛出pydantic的`ValidationError`。"""
    candidate = SkillAccessEvent.model_construct(
        _fields_set=None,
        catalog_id=catalog_id,
        sequence=sequence,
        generation=generation,
        catalog_sha256=catalog_sha256,
        operation=operation,
        manifest_sha256=manifest_sha256,
        resource_path_sha256=resource_path_sha256,
        outcome=outcome,
        result_sha256=result_sha256,
        error_code=error_code,
        occurred_at=occurred_at,
        previous_digest=previous_digest,
        digest="0" * 64,
    )
    return SkillAccessEvent(
        **candidate.model_dump(exclude={"digest"}),
        digest=skill_access_event_digest(candidate),
    )
