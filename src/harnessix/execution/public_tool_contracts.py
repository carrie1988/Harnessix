"""执行链共享的纯公开正文合同；不导入Executor、Router或扩展装配入口。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, field_validator, model_validator

from harnessix.execution.contracts import ExecutionContract
from harnessix.tools.contracts import Revision

# 一次Workspace补丁最多涉及的文件数；补丁输入、Diff证据和公开结果的合同共用这个上限。
MAX_WORKSPACE_PATCH_FILES = 16


def skill_relative_path(value: str) -> str:
    """校验并原样返回Skill内的规范相对路径；供Skill相关合同的字段校验使用。

    规范指：非空、不以`/`开头、不含反斜杠与NUL，并且以`/`分段后没有空段、`.`或`..`。这样的路径无法指
    到Skill目录之外。

    Args:
        value: 待校验的路径，相对于Skill目录，以`/`分隔。

    Returns:
        原样的`value`。

    Raises:
        ValueError: 路径不规范；在pydantic校验器里会成为校验错误。
    """
    if (
        not value
        or value.startswith("/")
        or "\\" in value
        or "\x00" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError("Skill路径必须是规范相对路径")
    return value


# 五字段成功摘要：第1版Patch公开输出的形状。第1版输出自2026-11-08停写、不再接受（ADR 0200）；
# 本类只作为`PublicWorkspacePatchOutputV2`的基类保留，提供五个共用字段；它的文档字符串是pydantic
# 合同的Schema描述，按编码规范不为注释而修改。
class PublicWorkspacePatchOutput(ExecutionContract):
    """既有五字段成功摘要；只公开事务身份、成员数、固定终态及Diff摘要。"""

    transaction_id: UUID  # Workspace补丁事务的标识。
    files: int = Field(ge=1, le=MAX_WORKSPACE_PATCH_FILES)  # 补丁涉及的文件数，1～16。
    state: Literal["published"]  # 事务终态，成功结果固定为`published`。
    # 结果来源：`execution`是本次执行得到的，`recovery`是恢复时从已提交的事务读回的。
    origin: Literal["execution", "recovery"]
    diff_sha256: Revision  # 完整Diff正文的UTF-8字节的SHA-256。


# v2成功结果中完整Diff预览的UTF-8上限（含截断标记），单位字节。
MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES = 4096
# 预览被截断时附在末尾的固定标记；它的字节数计入`MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES`，
# 校验据它判断预览是否按规则截断。
WORKSPACE_PATCH_DIFF_PREVIEW_MARKER = "…[Diff预览已截断]\n"


class PublicWorkspacePatchFileChange(ExecutionContract):
    """发布后的单文件完整内容SHA-256，与read_file完整读取的content_sha256同义；删除为null。"""

    path: str = Field(min_length=1, max_length=4096)  # 文件在Workspace里的相对路径。
    # 发布后文件完整内容的SHA-256；文件被删除时为`None`。
    content_sha256: Revision | None


class PublicWorkspacePatchDiffPreview(ExecutionContract):
    """diff_sha256所指完整Diff的有界前缀，优先在行尾截断；截断时以固定标记结尾。"""

    # 预览正文；UTF-8字节数不超过 4096（由外层合同校验），截断时以固定标记结尾。
    text: str = Field(max_length=MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES)
    # 完整Diff的UTF-8字节数，1 字节到 64 MiB。
    total_bytes: int = Field(ge=1, le=64 * 1024 * 1024)
    truncated: bool  # 预览只是完整Diff的前缀时为真。


class PublicWorkspacePatchOutputV2(PublicWorkspacePatchOutput):
    """五字段之外给出各文件发布后的content_sha256与Diff预览，后续编辑不必只为取SHA重读。"""

    spec_version: Literal["harnessix.workspace-patch-output/v2"]  # 结果合同版本。
    # 每个文件一项，路径不重复，项数等于`files`。
    changes: tuple[PublicWorkspacePatchFileChange, ...] = Field(
        min_length=1, max_length=MAX_WORKSPACE_PATCH_FILES
    )
    diff_preview: PublicWorkspacePatchDiffPreview  # 完整Diff的有界预览。

    @model_validator(mode="after")
    def consistent_changes(self) -> Self:
        """校验逐文件摘要与`files`数量一致、路径不重复，并且Diff预览与`diff_sha256`互相吻合。

        预览未截断时，其字节数必须等于完整Diff的字节数、SHA-256等于`diff_sha256`；已截断时必须以固定
        标记结尾，并且标记之前的字节数小于完整Diff。
        """
        paths = [change.path for change in self.changes]
        preview = self.diff_preview
        body = preview.text.encode("utf-8")
        if (
            len(paths) != self.files
            or len(set(paths)) != len(paths)
            or len(body) > MAX_WORKSPACE_PATCH_DIFF_PREVIEW_BYTES
        ):
            raise ValueError("公开Patch文件摘要不一致")
        if preview.truncated:
            marker = WORKSPACE_PATCH_DIFF_PREVIEW_MARKER
            shown = len(body) - len(marker.encode("utf-8"))
            valid = preview.text.endswith(marker) and shown < preview.total_bytes
        else:
            valid = (
                len(body) == preview.total_bytes
                and hashlib.sha256(body).hexdigest() == self.diff_sha256
            )
        if not valid:
            raise ValueError("公开Patch Diff预览与完整Diff摘要不一致")
        return self


# v3结果里`notes`的条数上限；每条说明的长度上限见WorkspacePatchNote。
MAX_WORKSPACE_PATCH_NOTES = 4
# 说明里逐个点名的位置上限；其余只给个数。
_MAX_LISTED_UNCHANGED_EDITS = 6
# v3结果里的一条说明：1～600 个字符的英文文本，内容由`workspace_patch_notes`唯一确定。
WorkspacePatchNote = Annotated[str, Field(min_length=1, max_length=600)]


class PublicWorkspacePatchOutputV3(PublicWorkspacePatchOutputV2):
    """v2之外带notes：补丁已经写入，另有模型需要知道的事实（ADR 0179）。

    只在确有说明时使用，没有说明的结果仍是v2、字节不变。说明由规范化参数唯一确定
    （workspace_patch_notes），公开边界按同一函数核对，不接受任意正文。
    """

    spec_version: Literal["harnessix.workspace-patch-output/v3"]  # type: ignore[assignment]
    # 补丁已写入之外需要告诉模型的事实，1～4 条。
    notes: tuple[WorkspacePatchNote, ...] = Field(
        min_length=1, max_length=MAX_WORKSPACE_PATCH_NOTES
    )


def _edit_lists(files: JsonValue) -> list[tuple[int, list[JsonValue]]]:
    """各文件项的edits数组及其在files中的下标；形状不符的项跳过。

    Args:
        files: 补丁参数里的`files`值，期望是对象数组，每个对象可带`edits`数组。

    Returns:
        `(文件项下标, 该项的edits数组)`的列表，按下标升序；`files`不是数组时为空列表，
        不是对象或没有`edits`数组的项不出现。
    """
    if not isinstance(files, list):
        return []
    found: list[tuple[int, list[JsonValue]]] = []
    for index, entry in enumerate(files):
        edits = entry.get("edits") if isinstance(entry, dict) else None
        if isinstance(edits, list):
            found.append((index, edits))
    return found


def workspace_patch_notes(arguments: Mapping[str, JsonValue]) -> tuple[str, ...]:
    """补丁成功结果附带的说明；没有需要说明的事实时为空。

    目前只有一种：old_text与new_text相同的编辑不改变任何内容，规划时跳过。静默跳过会让模型以为
    改动已经生效（ADR 0129第2.3节的证据），所以按模型调用里的下标点名，并给出本想修改时的做法。
    只引用下标，不回显路径或文本。

    流程：
    1. 收集`old_text`是字符串且等于`new_text`的编辑位置，写成`files[i].edits[j]`；
    2. 没有时返回空元组；
    3. 最多点名前 6 个位置，其余写成`and N more`，组成一条英文说明。

    Args:
        arguments: 补丁工具的规范化参数（模型调用的`arguments`）。

    Returns:
        说明元组：没有未改变内容的编辑时为空，否则恰好一条说明。
    """
    # 未改变内容的编辑位置，按文件下标、编辑下标的顺序。
    unchanged = [
        f"files[{file_index}].edits[{edit_index}]"
        for file_index, edits in _edit_lists(arguments.get("files"))
        for edit_index, edit in enumerate(edits)
        if isinstance(edit, dict)
        and isinstance(edit.get("old_text"), str)
        and edit.get("old_text") == edit.get("new_text")
    ]
    if not unchanged:
        return ()
    listed = ", ".join(unchanged[:_MAX_LISTED_UNCHANGED_EDITS])
    more = len(unchanged) - _MAX_LISTED_UNCHANGED_EDITS
    where = f"{listed} and {more} more" if more > 0 else listed
    return (
        f"{where} changed nothing and "
        f"{'was' if len(unchanged) == 1 else 'were'} skipped: old_text and new_text are "
        "identical. The rest of the patch was applied. If you meant to change that text, send "
        "the edit again with the intended new_text.",
    )


# MCP公开结果封套；动态Tool Schema和Secret处理仍属于捕获接入点。
# 由`mcp.runtime`把SDK调用结果限界、抹去Secret值后构造。
class McpToolCallOutput(ExecutionContract):
    # 结果合同版本，固定为`harnessix.mcp-tool-call-output/v1`。
    spec_version: Literal["harnessix.mcp-tool-call-output/v1"] = "harnessix.mcp-tool-call-output/v1"
    content: tuple[JsonValue, ...] = Field(max_length=256)  # MCP内容块（JSON形式），最多 256 个。
    # MCP结构化结果；Tool没有返回结构化结果时为`None`。
    structured_content: JsonValue | None = None
    is_error: bool = False  # MCP服务端报告调用出错时为真。


# 已定位Skill正文及内容摘要；目录和清单绑定由消费者核对。
# 由`skills.runtime`的`load`在核对清单未变后构造。
class SkillContent(ExecutionContract):
    # 结果合同版本，固定为`harnessix.skill-content/v1`。
    spec_version: Literal["harnessix.skill-content/v1"] = "harnessix.skill-content/v1"
    catalog_sha256: Revision  # 读取时依据的Skill目录快照摘要。
    manifest_sha256: Revision  # 该Skill清单快照的摘要。
    # 限定名称`<来源标识>/<Skill名称>`，两段各 1～64 个字符。
    qualified_name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}$")
    # 有效版本：清单声明的版本，没有声明时取内容摘要的前 16 位；1～128 个字符。
    effective_version: str = Field(min_length=1, max_length=128)
    # Skill正文，非空，UTF-8字节数不超过 262144（256 KiB）。
    content: str = Field(min_length=1, max_length=262_144)
    content_sha256: Revision  # 正文UTF-8字节的SHA-256。
    # Skill目录内可读取的资源相对路径，最多 64 条，已排序且不重复。
    resources: tuple[str, ...] = Field(max_length=64)

    @field_validator("resources")
    @classmethod
    def canonical_resources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验资源路径已排序、不重复，并且每一条都是规范相对路径。"""
        if list(value) != sorted(value) or len(set(value)) != len(value):
            raise ValueError("Skill资源路径必须规范排序且唯一")
        for path in value:
            skill_relative_path(path)
        return value

    @model_validator(mode="after")
    def content_matches_digest(self) -> Self:
        """校验正文的UTF-8长度不超过262144字节，并且`content_sha256`是它的SHA-256。"""
        if (
            len(self.content.encode()) > 262_144
            or hashlib.sha256(self.content.encode()).hexdigest() != self.content_sha256
        ):
            raise ValueError("Skill正文摘要不一致")
        return self


# 单个相对路径资源及原文摘要；不授权读取请求之外的路径。
class SkillResourceContent(ExecutionContract):
    # 结果合同版本，固定为`harnessix.skill-resource-content/v1`。
    spec_version: Literal["harnessix.skill-resource-content/v1"] = (
        "harnessix.skill-resource-content/v1"
    )
    catalog_sha256: Revision  # 读取时依据的Skill目录快照摘要。
    manifest_sha256: Revision  # 所属Skill清单快照的摘要。
    # 所属Skill的限定名称，格式同`SkillContent.qualified_name`。
    qualified_name: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}/[a-z0-9][a-z0-9._-]{0,63}$")
    # 资源在Skill目录内的规范相对路径，1～4096 个字符。
    path: str = Field(min_length=1, max_length=4096)
    content: str = Field(max_length=65_536)  # 资源正文，UTF-8字节数不超过 65536（64 KiB）。
    content_sha256: Revision  # 资源正文UTF-8字节的SHA-256。

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        """校验`path`是Skill内的规范相对路径。"""
        return skill_relative_path(value)

    @model_validator(mode="after")
    def content_matches_digest(self) -> Self:
        """校验资源内容的UTF-8长度不超过65536字节，并且`content_sha256`是它的SHA-256。"""
        if (
            len(self.content.encode()) > 65_536
            or hashlib.sha256(self.content.encode()).hexdigest() != self.content_sha256
        ):
            raise ValueError("Skill资源摘要不一致")
        return self
