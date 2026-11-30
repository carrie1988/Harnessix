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
# 一次被审计访问的结果：`succeeded`表示内容已核对并返回给调用方，`failed`表示以错误码结束。
SkillAccessOutcome = Literal["succeeded", "failed"]


# 一次发现时一个来源根目录的快照，由SkillRegistry.discover产生。
# root_sha256是根目录路径与对象身份的摘要，读取Skill时凭它确认根目录还是发现时的那个；
# source_revision是该来源全部有效清单与问题的摘要；source_sha256是其余字段的摘要，由校验器核对。
class SkillSourceSnapshot(ExecutionContract):
    # 合同版本标识，固定为v1；结构变化时换新版本号。
    spec_version: Literal["harnessix.skill-source-snapshot/v1"] = (
        "harnessix.skill-source-snapshot/v1"
    )
    # 来源标识，小写字母开头，最长 64 个字符；与`SkillSource.source_id`相同。
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 来源种类：`bundled`、`user`或`workspace`。
    kind: SkillSourceKind
    # 根目录的规范化绝对路径与对象身份的规范JSON摘要（64 位小写十六进制）。
    root_sha256: Revision
    # 本来源全部有效清单摘要与发现问题（路径摘要，错误码）的规范JSON摘要。
    source_revision: Revision
    # 本来源有效Skill的个数，0 到 2048。
    skill_count: int = Field(ge=0, le=2048)
    # 除本字段之外全部字段的规范JSON摘要，由`valid_digest`核对。
    source_sha256: Revision

    @model_validator(mode="after")
    def valid_digest(self) -> Self:
        """`source_sha256`必须等于其余字段的规范摘要。"""
        if self.source_sha256 != skill_source_snapshot_digest(self):
            raise ValueError("Skill来源快照摘要不一致")
        return self


def skill_source_snapshot_digest(source: SkillSourceSnapshot) -> str:
    """来源快照的摘要：除`source_sha256`之外全部字段的规范JSON摘要。

    Args:
        source: 来源快照；可以是用`model_construct`构造、`source_sha256`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
    return canonical_digest(source.model_dump(mode="json", exclude={"source_sha256"}))


# 一个Skill的清单，不含正文：来源、名称与限定名称（来源标识/名称）、描述、版本、SKILL.md相对
# 来源根的路径，以及该文件原字节的大小与SHA-256。发现时由解析SKILL.md产生；每次读取都重新解析，
# 并要求与它完全相同，否则视为内容在发现之后有变化。
# 校验器：路径是规范相对路径且文件名为SKILL.md；描述与版本是非空单行；限定名称与来源一致；
# 没有声明版本时有效版本取内容摘要的前16位；manifest_sha256与其余字段一致。
class SkillManifestSnapshot(ExecutionContract):
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.skill-manifest-snapshot/v1"] = (
        "harnessix.skill-manifest-snapshot/v1"
    )
    # 所属来源的标识。
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 所属来源的种类：`bundled`、`user`或`workspace`。
    source_kind: SkillSourceKind
    # 普通名称：小写字母或数字开头，其后是小写字母、数字、`.`、`_`、`-`，最长 64 个字符。
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    # 限定名称`<source_id>/<name>`，跨来源唯一，用于消除同名冲突。
    qualified_name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}$")
    # 非空单行描述，1 到 1024 个Unicode字符；模型据此选择Skill。
    description: str = Field(min_length=1, max_length=1024)
    # Frontmatter声明的版本，非空单行，最长 128 个Unicode字符；未声明时为`None`。
    declared_version: str | None = Field(default=None, min_length=1, max_length=128)
    # 实际使用的版本：有声明时等于`declared_version`，否则为`sha256:`加`content_sha256`前 16 位。
    effective_version: str = Field(min_length=1, max_length=128)
    # `SKILL.md`相对来源根的规范路径，以`/`分隔，文件名必须是`SKILL.md`。
    relative_path: str = Field(min_length=8, max_length=4096)
    # `SKILL.md`原字节的大小，单位是字节，1 到 262144（256 KiB）。
    content_utf8_bytes: int = Field(ge=1, le=262_144)
    # `SKILL.md`原字节的SHA-256。
    content_sha256: Revision
    # 名称、描述、版本三项的规范JSON摘要。
    metadata_sha256: Revision
    # 除本字段之外全部字段的规范JSON摘要，由`valid_identity`核对；模型调用时用它绑定清单。
    manifest_sha256: Revision

    @field_validator("relative_path")
    @classmethod
    def valid_relative_path(cls, value: str) -> str:
        """必须是规范相对路径，且文件名是`SKILL.md`。

        拒绝时的错误消息：路径不规范时为“Skill路径必须是规范相对路径”，文件名不对时为
        “Skill清单文件必须命名为SKILL.md”。
        """
        value = _valid_relative_path(value)
        if value.split("/")[-1] != "SKILL.md":
            raise ValueError("Skill清单文件必须命名为SKILL.md")
        return value

    @field_validator("description", "declared_version", "effective_version")
    @classmethod
    def single_line(cls, value: str | None) -> str | None:
        """描述与版本必须是非空的单行文本，不含NUL。

        `None`（未声明版本）直接通过。去掉空白后为空、含NUL、换行或回车时拒绝，错误消息为
        “Skill元数据必须是非空单行文本”。
        """
        if value is not None and (
            not value.strip() or "\x00" in value or "\n" in value or "\r" in value
        ):
            raise ValueError("Skill元数据必须是非空单行文本")
        return value

    @model_validator(mode="after")
    def valid_identity(self) -> Self:
        """限定名称、有效版本与`manifest_sha256`必须同其余字段一致。

        拒绝时的错误消息依次为“Skill限定名称与来源不一致”“Skill有效版本不一致”
        “Skill清单摘要不一致”。
        """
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
    """清单的摘要：除`manifest_sha256`之外全部字段的规范JSON摘要。

    Args:
        skill: 清单；可以是`manifest_sha256`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
    return canonical_digest(skill.model_dump(mode="json", exclude={"manifest_sha256"}))


# 发现时遇到的一个问题：哪个来源、哪条路径（只记路径的摘要，不记路径本身）、问题代码。
# 有问题的条目不进入目录，其余Skill不受影响。
class SkillDiscoveryIssue(ExecutionContract):
    # 问题所在来源的标识。
    source_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 问题码，以`skill_`开头，例如`skill_path_denied`、`skill_frontmatter_invalid`、
    # `skill_duplicate_qualified_name`；与对应的`KernelError`错误码相同。
    code: str = Field(pattern=r"^skill_[a-z0-9_]{1,119}$")
    # 问题路径（相对来源根）的规范JSON摘要；不保存路径原文。
    path_sha256: Revision


# 多个来源出现同一个普通名称时的索引：列出全部限定名称，排序且不重复。
# 有冲突的名称只能用限定名称解析。
class SkillNameConflict(ExecutionContract):
    # 在多个来源里出现的普通名称。
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    # 使用该普通名称的全部限定名称，2 到 64 个，升序且不重复。
    qualified_names: tuple[str, ...] = Field(min_length=2, max_length=64)

    @model_validator(mode="after")
    def canonical_names(self) -> Self:
        """限定名称必须升序排列且不重复，否则以“Skill冲突名称必须规范排序且唯一”拒绝。"""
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
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.skill-catalog-snapshot/v1"] = (
        "harnessix.skill-catalog-snapshot/v1"
    )
    # 目录标识，与`SkillRegistry`的`catalog_id`相同。
    catalog_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 该目录标识下的代次，从 1 起，每次成功发现加 1；不计入`catalog_sha256`。
    generation: int = Field(ge=1)
    # 发现完成的时刻（带时区）；不计入`catalog_sha256`。
    captured_at: AwareDatetime
    # 各来源的快照，按来源标识升序，最多 32 个。
    sources: tuple[SkillSourceSnapshot, ...] = Field(max_length=32)
    # 全部有效Skill的清单，按限定名称升序，最多 2048 个。
    skills: tuple[SkillManifestSnapshot, ...] = Field(max_length=2048)
    # 同名冲突索引，按普通名称升序，最多 512 项；必须正好等于由`skills`推导出的冲突。
    conflicts: tuple[SkillNameConflict, ...] = Field(max_length=512)
    # 发现问题，按（来源标识，路径摘要，问题码）升序，最多 2048 项。
    issues: tuple[SkillDiscoveryIssue, ...] = Field(max_length=2048)
    # 不含代次、捕获时间与本字段的规范JSON摘要；加载请求用它绑定目录。
    catalog_sha256: Revision

    @model_validator(mode="after")
    def canonical_catalog(self) -> Self:
        """核对各列表的规范顺序与唯一性、Skill的来源归属、冲突索引以及`catalog_sha256`。

        顺序、归属或摘要不符时以“Skill目录快照不规范”拒绝；冲突索引与推导结果不同时以
        “Skill同名冲突索引不一致”拒绝。
        """
        if not _is_catalog_canonical(self):
            raise ValueError("Skill目录快照不规范")
        recorded_conflicts = {item.name: item.qualified_names for item in self.conflicts}
        if recorded_conflicts != _derive_expected_conflicts(self.skills):
            raise ValueError("Skill同名冲突索引不一致")
        return self


def _is_sorted_unique(values: list[str]) -> bool:
    """判断列表是否按升序排列且没有重复项。

    Args:
        values: 要检查的字符串列表。

    Returns:
        升序且无重复时返回True，否则返回False；空列表返回True。
    """
    return values == sorted(values) and len(set(values)) == len(values)


def _is_catalog_canonical(catalog: SkillCatalogSnapshot) -> bool:
    """判断目录是否规范。

    规范指：来源与Skill按标识升序且不重复，冲突与问题按规范顺序排列，每个Skill的来源都在
    `sources`里，且`catalog_sha256`等于按内容重新计算的摘要。

    Args:
        catalog: 要检查的目录快照。

    Returns:
        全部条件成立时返回True，否则返回False。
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
    """由Skill列表推导同名冲突索引：键是出现不止一次的普通名称，值是该名称的全部限定名称（升序）。

    Args:
        skills: 目录中的全部清单。

    Returns:
        冲突索引；没有同名时为空字典。
    """
    return {
        name: tuple(sorted(item.qualified_name for item in skills if item.name == name))
        for name in {item.name for item in skills}
        if sum(item.name == name for item in skills) > 1
    }


def skill_catalog_snapshot_digest(catalog: SkillCatalogSnapshot) -> str:
    """目录的摘要：不含代次、捕获时间与摘要自身。

    排除代次与捕获时间，使内容相同的两次发现得到相同摘要，加载请求绑定的摘要在重新发现后仍可用。

    Args:
        catalog: 目录快照；可以是`catalog_sha256`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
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
    # 目录快照的`catalog_sha256`。
    catalog_sha256: Revision
    # 普通名称或限定名称（含`/`），1 到 128 个字符。
    name: str = Field(min_length=1, max_length=128)
    # 期望的清单摘要；与目录中解析出的清单不同时以`skill_contract_changed`拒绝。
    expected_manifest_sha256: Revision


# 读取Skill目录下一个资源文件的完整请求：在SkillLoadInput之上加资源相对该Skill目录的路径；
# 校验器要求路径是规范相对路径。
class SkillResourceReadInput(SkillLoadInput):
    # 资源相对`SKILL.md`所在目录的规范路径，以`/`分隔，1 到 4096 个字符。
    path: str = Field(min_length=1, max_length=4096)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        """必须是规范相对路径，否则以“Skill路径必须是规范相对路径”拒绝。"""
        return _valid_relative_path(value)


# 一次Skill访问（加载正文或读取资源）的审计事实，由SQLiteSkillStore.record_access写入，按目录
# 标识形成Hash链。只记摘要：资源路径与结果都不以原文出现。
# 校验器：首条事件没有前序摘要；只有read_resource带路径摘要；成功带结果摘要、失败带错误码；
# digest与内容一致。
class SkillAccessEvent(ExecutionContract):
    # 合同版本标识，固定为v1。
    spec_version: Literal["harnessix.skill-access-event/v1"] = "harnessix.skill-access-event/v1"
    # 事件所属的目录标识；每个目录标识一条Hash链。
    catalog_id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    # 链内序号，从 1 起连续递增。
    sequence: int = Field(ge=1)
    # 访问绑定的目录代次。
    generation: int = Field(ge=1)
    # 访问绑定的目录摘要（`SkillCatalogSnapshot.catalog_sha256`）。
    catalog_sha256: Revision
    # 访问种类：`load`或`read_resource`。
    operation: SkillAccessOperation
    # 访问绑定的清单摘要。
    manifest_sha256: Revision
    # 资源相对路径的规范JSON摘要；只有`read_resource`有，`load`时为`None`。
    resource_path_sha256: Revision | None = None
    # 访问结果：`succeeded`或`failed`。
    outcome: SkillAccessOutcome
    # 成功时为不含正文的结果对象的规范JSON摘要；失败时为`None`。
    result_sha256: Revision | None = None
    # 失败时的错误码，以`skill_`开头；成功时为`None`。
    error_code: str | None = Field(default=None, pattern=r"^skill_[a-z0-9_]{1,119}$")
    # 事件写入时刻（带时区）。
    occurred_at: AwareDatetime
    # 上一条事件的`digest`；第 1 条为`None`。
    previous_digest: Revision | None = None
    # 除本字段之外全部字段的规范JSON摘要。
    digest: Revision

    @model_validator(mode="after")
    def valid_event(self) -> Self:
        """核对前序摘要、路径摘要、结果摘要与错误码同序号、操作、结果的搭配，以及`digest`。

        搭配规则：只有序号为 1 时没有前序摘要；只有`read_resource`带路径摘要；只有成功带结果摘要；
        只有失败带错误码。任何一条不满足或`digest`不符时，以对应的“Skill访问……不一致”消息拒绝。
        """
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
    """访问事件的摘要：除`digest`之外全部字段的规范JSON摘要。

    Args:
        event: 访问事件；可以是`digest`尚为占位值的候选对象。

    Returns:
        64 位小写十六进制的SHA-256摘要。
    """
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
    """构造一条访问事件并填入它的摘要；字段不满足事件合同时抛出pydantic的`ValidationError`。

    Args:
        catalog_id: 事件所属的目录标识。
        sequence: 链内序号，从 1 起。
        generation: 访问绑定的目录代次。
        catalog_sha256: 访问绑定的目录摘要。
        operation: 访问种类，`load`或`read_resource`。
        manifest_sha256: 访问绑定的清单摘要。
        resource_path_sha256: 资源路径的摘要；`load`时必须为`None`。
        outcome: 访问结果，`succeeded`或`failed`。
        result_sha256: 成功时的结果摘要；失败时必须为`None`。
        error_code: 失败时的错误码；成功时必须为`None`。
        occurred_at: 事件时刻，必须带时区。
        previous_digest: 上一条事件的摘要；`sequence`为 1 时必须为`None`。

    Returns:
        已填入`digest`并通过合同校验的事件。

    Raises:
        pydantic.ValidationError: 字段格式或搭配不满足`SkillAccessEvent`的校验规则时抛出。
    """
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
